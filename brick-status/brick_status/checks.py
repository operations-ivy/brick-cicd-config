"""Turn Prometheus query results into board checks.

Each check has a state: ok, warn, fail, active (something in progress, like a
build or a wigle-sync upload), or unknown (no data).
"""

import base64
import json
import re
import time
import urllib.parse
import urllib.request
from collections.abc import Collection
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import structlog
import yaml

OK, WARN, FAIL, ACTIVE, UNKNOWN = "ok", "warn", "fail", "active", "unknown"
# Worst first, for rolling a group up into one state.
SEVERITY = [FAIL, WARN, UNKNOWN, ACTIVE, OK]


log = structlog.get_logger(__name__)

# A finished Jenkins build's result, as the board shows it.
JENKINS_RESULTS = {"SUCCESS": (OK, "passed"), "UNSTABLE": (WARN, "unstable"),
                   "FAILURE": (FAIL, "failed"), "ABORTED": (WARN, "aborted"),
                   "NOT_BUILT": (OK, "not built")}

# wigle-sync runs hourly and does nothing while the Pi is away, which is fine.
# Only errors that every run has hit for this long are worth flagging.
WIGLE_ERROR_WINDOW = "2h"

# Waiting reasons that only mean "couldn't reach the registry". While the
# internet is down the board says so on those rows.
IMAGE_PULL_REASONS = {"ImagePullBackOff", "ErrImagePull"}


@dataclass
class Check:
    group: str
    name: str
    state: str
    detail: str = ""
    # A running Jenkins build's stage kind, from the plasma library's mark
    # (jenkins/lib/plasma.groovy): the lights play that kind's pattern.
    stage: str = ""


def worst(states: list[str]) -> str:
    if not states:
        return UNKNOWN
    return min(states, key=SEVERITY.index)


class Prometheus:
    def __init__(self, url: str, timeout: float = 5.0):
        self.url = url
        self.timeout = timeout

    def query(self, promql: str) -> list[tuple[dict, float]]:
        qs = urllib.parse.urlencode({"query": promql})
        with urllib.request.urlopen(f"{self.url}/api/v1/query?{qs}", timeout=self.timeout) as resp:
            body = json.load(resp)
        if body.get("status") != "success":
            raise RuntimeError(body.get("error", "query failed"))
        return [(r["metric"], float(r["value"][1])) for r in body["data"]["result"]]


# What a Prometheus query can raise: no answer (URLError is an OSError), an error
# answer, or one shaped otherwise. The board's newer screens skip a source on these.
QUERY_ERRORS = (OSError, RuntimeError, ValueError, KeyError)


# Hosts outside the cluster that come and go, by their node-exporter job
# (scraped as instance <host>): the nodes' page shows them while they're on,
# and while they're off (that job down) none of their scrapes warn (the user,
# 2026-11-29). One of their services down while the host is up still does.
PART_TIME_HOSTS = {"brick1982": "brick1982-node", "lidlesseye": "lidlesseye-node"}


# Maintenance windows (jenkins/bin/maintenance, the maintenance-window job): one
# Pushgateway series per node, its end as a unix time (+Inf: until it's ended).
MAINTENANCE = "brick_maintenance_until_seconds > time()"
MAINTENANCE_PREFIX = "maintenance"  # every check a window calms starts its detail with this


def maintenance(prom: Prometheus) -> dict[str, float]:
    """Each node in a maintenance window now, and when it ends."""
    try:
        return {m["node"]: v for m, v in prom.query(MAINTENANCE) if "node" in m}
    except (OSError, RuntimeError, ValueError, KeyError):  # no answer, no windows: the board carries on
        return {}


def _runs_on(pods, namespace: str, workload: str) -> bool:
    """Any of these (namespace, pod) is one of the workload's: its pods are <workload>-<suffix>."""
    return any(ns == namespace and pod.startswith(f"{workload}-") for ns, pod in pods)


def until_text(end: float) -> str:
    if end == float("inf"):
        return f"{MAINTENANCE_PREFIX}, no end set"
    return f"{MAINTENANCE_PREFIX} until {datetime.fromtimestamp(end).strftime('%H:%M')}"


def cluster_checks(prom: Prometheus, internet: bool = True) -> list[Check]:
    checks = []
    # A node in maintenance, and everything on it, shows calm (OK): no amber, no red,
    # no page (notify.py only pages NotReady). The user, 2026-11-04.
    maint = maintenance(prom)
    on_maint = set()  # (namespace, pod) of pods on those nodes
    if maint:
        nodes = "|".join(re.escape(n) for n in sorted(maint))
        on_maint = {(m["namespace"], m["pod"]) for m, _ in prom.query(f'kube_pod_info{{node=~"{nodes}"}}')}
    for m, v in prom.query('kube_node_status_condition{condition="Ready",status="true"}'):
        if m["node"] in maint:
            checks.append(Check("cluster", m["node"], OK, until_text(maint[m["node"]])))
            continue
        checks.append(Check("cluster", m["node"], OK if v == 1 else FAIL,
                            "Ready" if v == 1 else "NotReady"))
    listed = {c.name for c in checks}
    for node in sorted(set(maint) - listed):  # a host outside the cluster (brick9000, brick1982)
        checks.append(Check("cluster", node, OK, until_text(maint[node])))
    # Prometheus (on brick2000) still scrapes the API server while it's down,
    # whereas node readiness comes through the API and goes stale with it.
    for _, v in prom.query('up{job="apiserver"}'):
        checks.append(Check("cluster", "control plane", OK if v == 1 else FAIL,
                            "API up" if v == 1 else "API down"))

    # Workload problems below are degraded, never down: one unhealthy service
    # isn't the cluster being down. Down is a NotReady node or the API above.
    stuck = prom.query('sum by (namespace, pod, reason) (kube_pod_container_status_waiting_reason'
                       '{reason=~"CrashLoopBackOff|ImagePullBackOff|ErrImagePull|CreateContainerConfigError"}) > 0')
    # Pods that can't start only because the registry is out of reach.
    offline = [] if internet else [(m["namespace"], m["pod"]) for m, _ in stuck
                                   if m["reason"] in IMAGE_PULL_REASONS]

    unavailable = prom.query("kube_deployment_status_replicas_unavailable > 0")
    unready_sts = prom.query(
        "kube_statefulset_replicas - kube_statefulset_status_replicas_ready > 0")
    for m, v in unavailable + unready_sts:
        name = m.get("deployment") or m.get("statefulset")
        if _runs_on(on_maint, m["namespace"], name):
            checks.append(Check("cluster", f"{m['namespace']}/{name}", OK,
                                f"{int(v)} not ready, {MAINTENANCE_PREFIX}"))
            continue
        # A workload's pods are named <workload>-<suffix>.
        if _runs_on(offline, m["namespace"], name):
            detail = f"{int(v)} not ready, internet down"
        else:
            detail = f"{int(v)} not ready"
        checks.append(Check("cluster", f"{m['namespace']}/{name}", WARN, detail))
    if not unavailable and not unready_sts:
        checks.append(Check("cluster", "workloads", OK, "all replicas ready"))

    for m, _ in stuck:
        if (m["namespace"], m["pod"]) in on_maint:
            continue
        offline_pod = (m["namespace"], m["pod"]) in offline
        checks.append(Check("cluster", f"{m['namespace']}/{m['pod']}", WARN,
                            f"{m['reason']}, internet down" if offline_pod else m["reason"]))

    # A finished Job's pod (wigle-sync-now, say) stays behind until the Job is
    # deleted, and Prometheus keeps trying to scrape it; it isn't down, it's done.
    hosts = {m["instance"]: m.get("nodename", "") for m, _ in prom.query("node_uname_info")} if maint else {}
    down = prom.query('up == 0 unless on (namespace, pod) '
                      '(kube_pod_status_phase{phase=~"Succeeded|Failed"} == 1)')
    # A part-time host whose own node-exporter is down is off: every scrape of it is.
    off = {inst for m, _ in down
           if (inst := m.get("instance")) in PART_TIME_HOSTS and PART_TIME_HOSTS[inst] == m.get("job")}
    for m, _ in down:
        instance = m.get("instance", "")
        # A node that's off has no node_uname_info; its kubelet's targets say which node.
        host = m.get("node") or hosts.get(instance) or instance.split(":")[0]
        if host in maint or (m.get("namespace"), m.get("pod")) in on_maint:
            continue  # its node is in maintenance
        if host in off:
            continue  # a part-time host that's off, not broken
        checks.append(Check("cluster", f"scrape {m.get('job', '?')}", WARN,
                            f"{m.get('instance', '')} down"))
    return checks


class Jenkins:
    """Jenkins on the cluster, read through its API (as brick-status' read-only
    user) rather than Prometheus, which only has build results by the minute."""

    TREE = "jobs[name,lastBuild[number,displayName,building,timestamp,description],lastCompletedBuild[result,timestamp]]"
    # Each job's last ten builds: the night shift's Jenkins timers, brick1982's
    # deploys for the shipped tile, and the recent builds (recent_jobs).
    RECENT_TREE = ("jobs[name,builds[number,result,timestamp,duration,building,"
                   "displayName,description]{0,10}]")

    def __init__(self, url: str, user: str, password: str, timeout: float = 5.0):
        self.url = url
        self.timeout = timeout
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.headers = {"Authorization": f"Basic {token}"}

    def jobs(self, tree: str = TREE) -> list[dict]:
        qs = urllib.parse.urlencode({"tree": tree})
        req = urllib.request.Request(f"{self.url}/api/json?{qs}", headers=self.headers)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.load(resp)["jobs"]


# The stage kinds the plasma library marks builds with (jenkins/lib/plasma.groovy).
PLASMA_STAGES = ("checkout", "install", "test", "build", "push", "deploy", "verify")


def plasma_stage(description: str | None) -> str:
    """The stage kind in a build's "plasma:<kind>" description, or ""."""
    if description and description.startswith("plasma:"):
        kind = description.removeprefix("plasma:").strip()
        return kind if kind in PLASMA_STAGES else ""
    return ""


def build_label(display_name: str | None) -> str:
    """What a build says it's working on: "overwatch:0.8.3" from "#15 overwatch:0.8.3", "" from a plain "#15"."""
    return (display_name or "").partition(" ")[2].strip()


# Run every couple of minutes to look for work: not a build to light up for.
POLLERS = {"build-branches"}


BOARD_FILE = Path(__file__).resolve().parent.parent / "board.yaml"


def board_config(path: str | Path | None = None) -> dict[str, Any]:
    """board.yaml (the checked-in one when path is None or "", BRICK_STATUS_BOARD_FILE
    unset), or {} if it can't be read or isn't a mapping."""
    try:
        data = yaml.safe_load(Path(path or BOARD_FILE).read_text())
    except (OSError, yaml.YAMLError) as e:
        log.warning("board file unreadable", error=str(e))
        return {}
    return data if isinstance(data, dict) else {}


def hidden_jobs(path: str | Path | None = None) -> set[str]:
    """The Jenkins jobs board.yaml hides from the board (none if it can't be read)."""
    return {str(j) for j in board_config(path).get("hidden_jobs") or []}


def recent_jobs(jenkins: Jenkins) -> list[dict] | None:
    """Every job with its last ten builds (Jenkins.RECENT_TREE), asked once a poll
    for the recent builds, the night shift and the shipped tile. None when
    Jenkins can't be asked (the builds group already says so)."""
    try:
        return jenkins.jobs(Jenkins.RECENT_TREE)
    except (OSError, ValueError, KeyError) as e:  # URLError is an OSError
        log.warning("recent builds unavailable", error=str(e))
        return None


def recent_builds(jobs: list[dict] | None, hidden: Collection[str] = frozenset(), limit: int = 15,
                  now: float | None = None) -> list[dict] | None:
    """The newest `limit` builds of every job but the hidden ones, newest first:
    job, number, state, what happened and when, how long it took. None when
    Jenkins couldn't be asked (recent_jobs). No longer on a button (#173): kept
    in /api/state for the page's recentPage, which is unused for now."""
    now = time.time() if now is None else now
    if jobs is None:
        return None
    builds = [(job["name"], b) for job in jobs if job["name"] not in hidden for b in job.get("builds") or []]
    builds.sort(key=lambda jb: jb[1].get("timestamp", 0), reverse=True)
    out = []
    for name, b in builds[:limit]:
        started = b.get("timestamp", 0) / 1000
        if b.get("building"):
            state, what = ACTIVE, f"running {ago(now - started)}"
            stage = plasma_stage(b.get("description"))
            if stage:
                what += f", {stage}"
        else:
            state, word = JENKINS_RESULTS.get(b.get("result"), (UNKNOWN, str(b.get("result")).lower()))
            what = f"{word} {ago(now - started)} ago"
        out.append({"job": name, "number": b.get("number"), "state": state, "what": what,
                    "took": "" if b.get("building") else ago((b.get("duration") or 0) / 1000),
                    "label": build_label(b.get("displayName"))})
    return out


def build_checks(jenkins: Jenkins, now: float | None = None) -> list[Check]:
    """One row per Jenkins job: running (with how long), or its last result and when."""
    now = time.time() if now is None else now
    try:
        jobs = jenkins.jobs()
    except Exception as e:
        # No data, not a failed build: Jenkins runs on the cluster, and the
        # cluster view already says when its pod or the cluster is down.
        return [Check("builds", "jenkins", UNKNOWN, f"unreachable: {e}")]

    checks = []
    for job in sorted(jobs, key=lambda j: j["name"]):
        last, done = job.get("lastBuild") or {}, job.get("lastCompletedBuild")
        if last.get("building") and job["name"] not in POLLERS:
            stage = plasma_stage(last.get("description"))
            label = build_label(last.get("displayName"))
            detail = [label] if label else []
            detail.append(f"running {ago(now - last['timestamp'] / 1000)}")
            if stage:
                detail.append(stage)
            checks.append(Check("builds", job["name"], ACTIVE, ", ".join(detail), stage))
        elif not done:
            checks.append(Check("builds", job["name"], OK, "not run yet"))
        else:
            state, word = JENKINS_RESULTS.get(done.get("result"), (UNKNOWN, str(done.get("result"))))
            checks.append(Check("builds", job["name"], state,
                                f"{word} {ago(now - done['timestamp'] / 1000)} ago"))
    if not checks:
        checks.append(Check("builds", "jenkins", OK, "up, no jobs yet"))
    return checks


def wigle_checks(prom: Prometheus, now: float | None = None) -> list[Check]:
    """Three rows: how the last sync with the Pi went, what it uploaded, and when the next one runs."""
    now = time.time() if now is None else now
    v = {m["__name__"].removeprefix("wigle_sync_"): val
         for m, val in prom.query('{__name__=~"wigle_sync_.+"}')}
    # Runs while the Pi is away don't touch last_sync_*; before wigle-sync 0.1.4
    # pushed them, the last run's own counts are the closest there is.
    uploaded = v.get("last_sync_files_uploaded", v.get("files_uploaded"))
    failed = v.get("last_sync_files_failed", v.get("files_failed", 0))
    deferred = v.get("last_sync_files_deferred", 0)
    last_at = v.get("last_pi_online_timestamp_seconds")
    when = f"{ago(now - last_at)} ago" if last_at else ""

    running = prom.query('sum(kube_job_status_active{namespace="wigle"})')
    # files_failed is 0 on runs where the Pi is away or the internet is down, so
    # this only fires on real errors that every run for the window has hit.
    stuck = prom.query(f"min_over_time(wigle_sync_files_failed[{WIGLE_ERROR_WINDOW}])")
    if running and running[0][1] > 0:
        last = Check("wigle", "last sync", ACTIVE, "uploading now")
    elif stuck and stuck[0][1] > 0:
        last = Check("wigle", "last sync", FAIL, f"failing for {WIGLE_ERROR_WINDOW}+")
    elif not last_at:
        last = Check("wigle", "last sync", OK, "none yet")
    elif failed:
        last = Check("wigle", "last sync", WARN, f"{int(failed)} failed, {when}")
    elif deferred:
        # The internet was down; the files wait on the Pi for the next run. Not a fault.
        last = Check("wigle", "last sync", OK, f"waiting for internet, {int(deferred)} held")
    else:
        last = Check("wigle", "last sync", OK, f"OK, {when}")

    checks = [last, Check("wigle", "files uploaded", OK, "—" if uploaded is None else str(int(uploaded)))]
    nxt = prom.query('kube_cronjob_next_schedule_time{namespace="wigle",cronjob="wigle-sync"}')
    if nxt:
        checks.append(Check("wigle", "next sync", OK, _clock(nxt[0][1], now)))
    return checks


def ratings_checks(prom: Prometheus) -> list[Check]:
    """One row per ratings source of brick-games' last scan
    (games_ratings_fetches{source,result}, counts of systems). A source that
    failed is amber: the scan kept last week's list and finished, so it's
    worth a look but never a page (the user, 2026-11-18). A source with no key
    isn't shown; nothing pushed yet, no rows."""
    counts: dict[str, dict[str, float]] = {}
    for m, v in prom.query("games_ratings_fetches"):
        counts.setdefault(m.get("source", "?"), {})[m.get("result", "?")] = v
    rows = []
    for source, c in sorted(counts.items()):
        name = f"{source} ratings"
        if c.get("error", 0) > 0:
            rows.append(Check("cluster", name, WARN, f"failed at the last scan, {int(c['error'])} systems on old lists"))
        elif c.get("fetched", 0) + c.get("cached", 0) > 0:
            rows.append(Check("cluster", name, OK, "OK at the last scan"))
    return rows


# timeline.brick's curated milestones are added by hand; the hourly
# timeline-feed job pushes the newest one's date beside the newest merged pull
# request's. Three weeks of merges with no milestone means they've lapsed
# (they did, 2026-11-09 to 12-06).
TIMELINE_LAG_DAYS = 21


def timeline_checks(prom: Prometheus) -> list[Check]:
    """One row: amber when the timeline's milestones are more than
    TIMELINE_LAG_DAYS behind the newest merge. Never a page. Nothing pushed
    yet, no row."""
    merge = prom.query("timeline_newest_merge_timestamp_seconds")
    milestone = prom.query("timeline_newest_milestone_timestamp_seconds")
    if not merge or not milestone:
        return []
    behind = int((merge[0][1] - milestone[0][1]) // 86400)
    if behind > TIMELINE_LAG_DAYS:
        return [Check("cluster", "timeline", WARN, f"milestones {behind} days behind the merges: add some")]
    return [Check("cluster", "timeline", OK, "milestones up to date")]


def upnp_checks(prom: Prometheus) -> list[Check]:
    """The router's UPnP port forwards, from overwatch's UPnP watch: a forward
    that isn't on overwatch's allowed list means something on the LAN opened a
    port to the internet. The details (port, device) stay on overwatch's page."""
    def value(promql: str) -> float | None:
        r = prom.query(promql)
        return r[0][1] if r else None

    unexpected = value("max(overwatch_upnp_unexpected)")
    reachable = value("max(overwatch_upnp_reachable)")
    forwards = value("max(overwatch_upnp_mappings)")
    if unexpected is None or reachable is None:
        check = Check("cluster", "upnp forwards", UNKNOWN, "no data from overwatch")
    elif unexpected > 0:
        n = int(unexpected)
        check = Check("cluster", "upnp forwards", FAIL, f"{n} unexpected forward{'s' if n != 1 else ''}: see overwatch")
    elif reachable < 1:
        check = Check("cluster", "upnp forwards", WARN, "router not answering UPnP")
    else:
        n = int(forwards or 0)
        check = Check("cluster", "upnp forwards", OK, "none" if n == 0 else f"{n} allowed")
    return [check]


# Argo CD, from its application controller's metrics in Prometheus (no login,
# and nothing new for brick9000 to depend on).
ARGO_OUT_OF_SYNC_MINUTES = 15  # longer than an auto-sync takes: stuck
ARGO_RECENT_SYNCS = 4
ARGO_HEALTH = {"Healthy": OK, "Suspended": OK, "Progressing": ACTIVE, "Degraded": FAIL,
               "Missing": FAIL, "Unknown": UNKNOWN}
# When each app's sync counter last moved, by result: a sync's time, to the
# minute, from the last day (the counters start again with the controller).
ARGO_LAST_SYNCS = ("max by (name, phase) (max_over_time("
                   "(timestamp(changes(argocd_app_sync_total[2m]) > 0))[24h:1m]))")


def argocd_checks(prom: Prometheus, now: float | None = None) -> list[Check]:
    """A summary, each app that isn't synced and healthy, and the last few syncs."""
    now = time.time() if now is None else now
    apps = {m["name"]: (m.get("sync_status", "Unknown"), m.get("health_status", "Unknown"))
            for m, _ in prom.query("argocd_app_info") if m.get("name")}
    if not apps:
        return [Check("argocd", "apps", UNKNOWN, "no data from Argo CD")]
    stuck = {m["name"] for m, _ in prom.query(
        f'argocd_app_info{{sync_status="OutOfSync"}} and on (name) '
        f'(argocd_app_info{{sync_status="OutOfSync"}} offset {ARGO_OUT_OF_SYNC_MINUTES}m)') if m.get("name")}
    last: dict[str, tuple[float, str]] = {}  # app -> (when, result) of its newest sync
    for m, ts in prom.query(ARGO_LAST_SYNCS):
        name = m.get("name")
        if name and (name not in last or ts > last[name][0]):
            last[name] = (ts, m.get("phase", ""))

    checks = []
    for name in sorted(apps):
        sync, health = apps[name]
        state = ARGO_HEALTH.get(health, UNKNOWN)
        if sync == "OutOfSync":
            state = worst([state, FAIL if name in stuck else ACTIVE])
        elif sync != "Synced":
            state = worst([state, UNKNOWN])
        if name in last and last[name][1] in ("Failed", "Error"):
            state = worst([state, WARN])
        if state == OK:
            continue
        detail = f"{sync}, {health}" + (f" for {ARGO_OUT_OF_SYNC_MINUTES}m+" if name in stuck else "")
        if name in last:
            detail += f", last sync {last[name][1].lower()} {ago(now - last[name][0])} ago"
        checks.append(Check("argocd", name, state, detail))

    good = sum(1 for sync, health in apps.values() if sync == "Synced" and ARGO_HEALTH.get(health) == OK)
    summary = Check("argocd", "apps", worst([c.state for c in checks]) if checks else OK,
                    f"{good}/{len(apps)} synced and healthy")
    recent = sorted(last.items(), key=lambda item: -item[1][0])[:ARGO_RECENT_SYNCS]
    updates = [Check("argocd", f"synced {name}", WARN if result in ("Failed", "Error") else OK,
                     f"{result.lower() or 'done'}, {ago(now - ts)} ago") for name, (ts, result) in recent]
    return [summary, *checks, *updates]


def collect(prom: Prometheus, jenkins: Jenkins, internet: bool = True) -> list[Check]:
    """Run every check. A group whose Prometheus queries fail becomes one unknown check."""
    checks = build_checks(jenkins)
    for group, fn in [("cluster", lambda p: cluster_checks(p, internet) + upnp_checks(p) + ratings_checks(p) + timeline_checks(p)),
                      ("wigle", wigle_checks), ("argocd", argocd_checks)]:
        try:
            checks.extend(fn(prom))
        except Exception as e:  # network errors, bad responses: show them, keep going
            checks.append(Check(group, "prometheus", UNKNOWN, f"unreachable: {e}"))
    return checks


def summarize(checks: list[Check]) -> dict:
    groups = {}
    for c in checks:
        groups.setdefault(c.group, []).append(c)
    return {
        "overall": worst([c.state for c in checks]),
        "groups": {g: {"state": worst([c.state for c in cs]), "checks": [asdict(c) for c in cs]}
                   for g, cs in groups.items()},
    }


def ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m"
    if seconds < 172800:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _clock(ts: float, now: float) -> str:
    """6:00 PM today, or Thu 6:00 PM on another day, in brick9000's local time."""
    at, today = datetime.fromtimestamp(ts), datetime.fromtimestamp(now)
    hm = at.strftime("%I:%M %p").lstrip("0")
    return hm if at.date() == today.date() else f"{at:%a} {hm}"


# The cluster's own node-exporter DaemonSet, and the part-time hosts' own
# node-exporter jobs. brick9000 reads its own vitals (LocalVitals, so they
# show when the cluster is down), and brick69, scraped as a host outside the
# cluster, wanders off wardriving.
NODE_JOBS = "|".join(["node-exporter", *PART_TIME_HOSTS.values()])
NODES = f'job=~"{NODE_JOBS}"'
VITALS_QUERIES = {
    "cpu": f'100 * (1 - avg by (instance) (rate(node_cpu_seconds_total{{{NODES},mode="idle"}}[2m])))',
    "mem": f"100 * (1 - node_memory_MemAvailable_bytes{{{NODES}}} / node_memory_MemTotal_bytes{{{NODES}}})",
    "temp": f'max by (instance) (node_thermal_zone_temp{{{NODES},type="cpu-thermal"}})',
    "disk": f'100 * (1 - node_filesystem_avail_bytes{{{NODES},mountpoint="/"}}'
            f' / node_filesystem_size_bytes{{{NODES},mountpoint="/"}})',
    # For the nodes' page (button 5): the 1-minute load as % of the cores, and uptime.
    "load": f'100 * max by (instance) (node_load1{{{NODES}}})'
            f' / count by (instance) (node_cpu_seconds_total{{{NODES},mode="idle"}})',
    "uptime": f"time() - max by (instance) (node_boot_time_seconds{{{NODES}}})",
}
# An x86 node (bricktop) has no Pi "cpu-thermal" zone: its CPU package comes
# from coretemp, with its own warn/fail limits (an i9 runs hotter than a Pi;
# the same as brick-k8s-config's BrickCPUHot and BrickCPUThrottling alerts).
CORETEMP = f'max by (instance) (node_hwmon_temp_celsius{{{NODES},chip="platform_coretemp_0"}})'
X86_TEMP_LIMITS = (85, 95)


def cluster_vitals(prom: Prometheus) -> list[dict]:
    """CPU %, memory %, CPU temperature and root disk % for each node_exporter host.

    A node whose temperature has its own limits says so in "temp_limits" (warn, fail)."""
    names = {m["instance"]: m.get("nodename", m["instance"]) for m, _ in prom.query(f"node_uname_info{{{NODES}}}")}
    nodes: dict[str, dict] = {}
    for key, promql in VITALS_QUERIES.items():
        for m, v in prom.query(promql):
            name = names.get(m.get("instance"), m.get("instance", "?"))
            nodes.setdefault(name, {"node": name})[key] = round(v, 1)
    for m, v in prom.query(CORETEMP):
        name = names.get(m.get("instance"), m.get("instance", "?"))
        node = nodes.setdefault(name, {"node": name})
        if "temp" not in node:  # a Pi's thermal zone wins if it has both
            node["temp"] = round(v, 1)
            node["temp_limits"] = list(X86_TEMP_LIMITS)
    # brick420 before brick2000: order by the number in the name, not as text.
    return sorted(nodes.values(), key=lambda n: (len(n["node"]), n["node"]))
