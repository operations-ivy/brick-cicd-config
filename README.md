# brick-cicd-config

CI/CD and the status board for the brick k3s cluster. Cluster-level
infrastructure (k3s, monitoring, the Sealed Secrets controller) lives in
[`brick-k8s-config`](https://github.com/operations-ivy/brick-k8s-config), and
the `SealedSecret` manifests themselves in the private
[`brick-k8s-secrets`](https://github.com/operations-ivy/brick-k8s-secrets); this
repo covers what builds and ships apps onto it, plus the wall display that
shows how that's going.

## Layout

| Where | What | Why there |
| --- | --- | --- |
| `brick9000` (standalone host) | Kiosk display, `brick-status` daemon | Needs the screen and GPIO buttons; must keep working when the cluster doesn't |
| `brick9000` (standalone host) | `brick-plasma`: the button lights' API | Drives this machine's GPIO pins |
| `brick9000` (Docker) | Caddy on ports 80 and 443: every app at `https://<name>.brick.nozdormu.cloud` | The front door for the whole homelab; the board stays reachable when the cluster is down |
| `brick9000` (systemd timer) | `brick-mirror`: offline copies of the brick repos | Material for rebuilding the cluster, kept outside it |
| cluster (`jenkins` namespace, on brick2000) | Jenkins: maintenance jobs, later builds and tests in agent pods | Nothing it does needs to work while the cluster is down; keeps compiling off brick9000 |
| `sprawl-control-1` (the control plane, systemd timer) | `control-plane-backup/`: the nightly encrypted backup of k3s' config, copied to sprawl-worker-3 | Has to work when the cluster doesn't, and the SD card is what it guards against |
| Every k3s node (host) | `netconsole/`: its kernel's warnings and errors, journaled on another node | Has to work when k3s and the node's own disk don't |
| `sprawl-worker-1`, `sprawl-worker-2`, `sprawl-worker-4` (hosts, k3s nodes in Pironman cases) | `pironman/`: the case LEDs in the theme's accents, in step on all three; pironman5 kept quiet | Case hardware, driven from the host like sprawl-worker-3's hub |
| `bricktop` (host, a k3s worker) | `bricktop-hub`: the NZXT hub's fan curve, the HUE 2 strip's colour by the board's state, hub metrics | Cooling has to work when the cluster doesn't (boot, k3s down) |
| `brick1982` (host) | 7" touchscreen: the neon panel (operations-ivy/brick-panel) or LCARS (operations-ivy/rpi_lcars); host tooling from here | Needs the screen; left the cluster 2026-10-14 to become a wall display |
| Any Pi on a PiSugar battery (torgo; brick69 has wigle-sync's own) | `pisugar/`: the battery's readings as metrics, node-exporter on localhost and vmagent shipping them to the cluster's Prometheus, queued on disk while away | The battery is on the Pi's I2C bus, and a Pi on a battery leaves Wi-Fi |
| `lidlesseye` (host) | The OctoCam (a Pi Zero W and its camera): MediaMTX streams it (`lidlesseye/`: RTSP :8554, WebRTC :8889, HLS :8888, metrics :9998) and node-exporter; `sh lidlesseye/install.sh` on the Pi sets it up (it asks for sudo). The cluster takes the snapshots (brick-k8s-config's `cameras/`) | The camera; a Zero W only encodes, in hardware |

### brick9000 is not a cluster node

`brick9000` (192.168.1.224, static DHCP lease, from its return; it was
192.168.1.221 until 2026-10-17, which is the front door's now) is a
Raspberry Pi with a screen and plasma buttons, from a repurposed Pimoroni
Picade. It deliberately does **not** join k3s:

- Its job is to report on the cluster, so it can't depend on the cluster. When
  the cluster is down, the board should say so instead of going dark.
- Everything it runs needs local hardware (display, GPIO buttons, screen
  blanking), which would run on the host even if it were a node.
- Unplugging or reimaging it never makes a node go `NotReady` or reschedules
  pods.

The cost: the cluster's node_exporter and Promtail DaemonSets don't cover it.
brick-status reads brick9000's own vitals directly (so the board shows them
when the cluster is down), and its logs stay in its own journal. It runs its
own node-exporter for Prometheus (below, "Metrics"); being scraped never
makes it depend on the cluster. The secrets it needs live in files on the host, never in git or
a SealedSecret. `~/.config/brick-jenkins/secrets/` there also keeps the
plaintext of Jenkins' secrets, which are sealed from it (below).

## Jenkins (on the cluster)

Jenkins runs on the cluster, a Helm release of the
[jenkinsci chart](https://github.com/jenkinsci/helm-charts) in the `jenkins`
namespace, pinned to brick2000 (`jenkins/values.yaml`). It's at
`https://jenkins.brick.nozdormu.cloud`, through brick9000's proxy and the
cluster's Traefik.

It ran on brick9000 in Docker from 2026-09-30 to 2026-10-08, so it could
rebuild the cluster from outside it. None of its jobs did, though: they all
work on a running cluster (or on brick9000 over SSH), so it moved back. The
offline repo copies, which a rebuild would need, stay on brick9000
(`brick-mirror.timer`). A recovery procedure, when there is one, should be a
script in git that runs from anywhere, not a Jenkins job.

- **Nothing at start-up needs the internet.** The image
  (`jenkins/Dockerfile`, `whitepatrick/brick-jenkins` on Docker Hub) has the
  plugins (`plugins.txt`), `kubectl`, `helm`, the Docker CLI, `ssh` and
  Python baked in, and so do the jobs and their scripts. The chart's own
  plugin download and config-reload sidecar are off. Agent pods
  (`jenkins/inbound-agent`) are the one exception, and only build jobs use them.
- **Configuration is code.** `values.yaml` holds the users, permissions and
  configuration as code; `seed.groovy` turns `jobs/<name>.groovy` into jobs
  at every start. Changes made in the UI are overwritten.
- **One file per job.** `jobs/<name>.groovy` is a declarative pipeline whose
  header comments give its description, parameters and schedule (see
  `seed.groovy`); the pipeline calls a script in `bin/`, where the logic lives.
  Maintenance jobs run on the controller (`agent { label 'built-in' }`), which
  has the tools and secrets; the controller takes nothing else, so build and
  test jobs get a throwaway agent pod: on sprawl-worker-3 (the amd64 i9), image
  builds always and tests when it can (else brick2000); build-bruce on
  brick2000. Each job's pod YAML says so (tolerations and affinity, or a
  nodeSelector): the agent template has no nodeSelector, since it would be
  added to every pod (2026-11-29).
- **Agent pods** run in the `jenkins-agents` namespace, where the controller
  may only manage pods. They run as a ServiceAccount with no token, so the
  repo code a test job runs can't call the cluster's API at all. Each test
  job's pod has the agent's `jnlp` container (it has git, and clones the
  repo) and one for the tests, with CPU and memory limits:
  `test-brick-cicd-config` uses this Jenkins image (multi-arch, with git,
  Python 3 and ssh; a test keeps its tag in step with
  `values.yaml`), the Poetry repos the same pinned `python:3.11` image and
  Poetry as their Dockerfiles. Those two images come from Docker Hub, so a
  node that hasn't pulled them can't start a test while the internet is
  down. chucks-wisdom's database tests need Docker, so they skip in a pod.
- **The plasma library drives the cabinet's buttons.** `jenkins/lib/*.groovy`
  is a shared library the seed puts ahead of every job's pipeline (no Jenkins
  library plugin source to fetch: it's baked into the image like the jobs).
  `steps { script { plasma('test') { ... } } }` tells
  [the plasma API](#the-plasma-api) what the build is doing for the block's
  length, at once, and marks the build's description `plasma:test` for the
  board's CRT and lights. Kinds:
  `checkout`, `install`, `test`, `verify`, `build`, `push`, `deploy`.
- **Reproducible images.** `build-image` and `verify-images` share one recipe
  (`lib/build.groovy`): rootless BuildKit pinned by digest,
  `SOURCE_DATE_EPOCH` = the commit's time with file timestamps rewritten to
  it, the `org.opencontainers.image.revision` and `.source` labels, no
  provenance or SBOM. A commit always builds the same digest (two `--no-cache`
  builds of wigle-sync matched on brick2000), so `verify-images` can check
  every published image against its source.
- **Multi-arch since 2026-11-29.** Every image is built for `linux/amd64` and
  `linux/arm64` as one tag, in a pod that must be on sprawl-worker-3: amd64
  natively, arm64 under QEMU (sprawl-worker-3's host registers `qemu-aarch64` with
  the fix-binary flag, `bricktop/install.sh`). Builds wait while sprawl-worker-3 is
  down. Older tags are arm64 alone; `hub-image-info` reports a tag's
  platforms, and `verify-images` rebuilds each tag for those. Pushes use the `dockerhub`
  credential (the Secret's `dockerhub-username` and `dockerhub-token`).
  `bin/hub-image-info` reads a tag's digest and labels from Docker Hub.
- **Webhooks from the LAN.** Every job can be started with
  `curl -X POST 'https://jenkins.brick.nozdormu.cloud/generic-webhook-trigger/invoke?token=<job>-<secret>'`,
  parameters in the query string (`&APPLY=false`). The secret is
  `~/.config/brick-jenkins/secrets/webhook_secret` on brick9000, the same as
  before the move, so existing webhook URLs still work.
- **Cluster access.** Jobs act on the cluster as the `jenkins`
  ServiceAccount, with Roles only in the namespaces they touch (`wigle`,
  `chuck`; `extraObjects` in `values.yaml`). They reach the hosts with
  Jenkins' own SSH key, which each host lets run only `jenkins-gate`
  (below, "Jenkins' SSH key"): no shell, no general `sudo`.
- **Offline copies of the repos.** `mirror-repos` keeps clones of
  brick-k8s-config, wigle-sync and chucks-wisdom in Jenkins' home every 2
  hours; the other jobs read manifests and scripts from those, so they work
  without GitHub. brick9000 keeps its own copies the same way
  (`~/.local/share/brick-mirrors`).
- **Metrics.** The chart's ServiceMonitor has Prometheus scrape Jenkins as
  `job="jenkins"`, the same job name it had on brick9000.

| Job | Does | Webhook parameters |
| --- | --- | --- |
| `mirror-repos` | Refreshes the local repo clones (also every 2 hours) | |
| `prune-images` | Keeps the newest two versions of each app image on Docker Hub, the nodes and brick9000 (its Docker, through `jenkins-gate`) (nightly) | `APPLY=false` for a dry run that only lists what would go |
| `wigle-sync-now` | Runs wigle-sync from its CronJob now | |
| `deploy-brick9000` | Points brick9000's deploy at a branch and starts it now instead of at its 2-hourly timer, which then keeps following that branch (returns at once; the deploy logs to `journalctl _SYSTEMD_USER_UNIT=brick-deploy.service` on brick9000) | `BRANCH=<branch>` to try a branch; without it, or empty, `main` |
| `deploy-brick-panel` | The same for brick1982's neon panel (brick-panel; `brick-panel-deploy.service`). It restarts the panel only if it's the one on the screen | `BRANCH=<branch>`; without it, `main` |
| `maintenance-window` | Puts a brick in maintenance for 1h/4h/12h/24h/indefinite (a `brick_maintenance_until_seconds` series in the Pushgateway, `bin/maintenance`), or takes it out (`END`). While it's in, the board shows the node and everything on it calm and nothing pages for it; the window ends by itself. The node dropdown lists every brick seen in the last 7 days, online or off (a node being moved is off), and any in maintenance, never sprawl-control-1 (the control plane) | `NODE`, `DURATION`, `END=true` |
| `maintenance-refresh` | Every 5 minutes: deletes ended windows and refreshes `maintenance-window`'s node list (`$JENKINS_HOME/choices/maintenance-nodes`, re-running the seed when it changes; seed `// choice NAME=@list` lines) | |
| `power-down` | Takes a brick out of service before it's powered down, and puts it back (`bin/power-down`). `down`: refuses while it's busy (apt, a game or a deploy on it, a Jenkins build on the node), opens a maintenance window, stops what resumes on its own (brick9000's ROM sync and mirrors), cordons a k3s node, restarts its single-copy Deployments so they move before the drain (not those pinned to its hardware, like overwatch's scanner), drains it and checks only DaemonSet pods are left (listing what's Pending), then powers it off and waits for it to leave the network. `up`: waits for SSH, uncordons, ends the window, runs smoke. `DRY_RUN` (default) prints the plan only. sprawl-worker-2, sprawl-worker-1, brick9000 and brick1982; brick2000 (Jenkins, every volume) and sprawl-control-1 (the control plane) are refused with the steps to do by hand. Its ClusterRole, `jenkins-power-down`, is in `values.yaml` | `NODE`, `ACTION=down/up`, `DURATION`, `SHUTDOWN`, `DRY_RUN` |
| `test-<repo>` | Runs a repo's tests in an agent pod: `test-brick-cicd-config` (`scripts/test`), `test-wigle-sync`, `test-chucks-wisdom`, `test-overwatch` (`poetry run pytest`) | `BRANCH=<branch>`; without it, `main` |
| `test-all` | Runs every `test-<repo>` on `main`, one at a time, and fails naming the repos that failed (nightly) | |
| `build-branches` | Every 2 minutes, builds what pushed branches ask for through `build-image`: `feature/*` as `dev-<commit>`, `release/*` as any `newTag` Docker Hub doesn't have (`bin/find-builds`). A failed build waits for a new commit; a release pinning a tag built from another commit goes unstable. Not shown as running on the board | |
| `prune-dev-images` | Deletes `dev-*` tags older than 3 days from Docker Hub and the nodes (nightly) | |
| `build-torgo-bubble` | Builds torgo's speech bubble firmware (operations-ivy/torgo's `bubble/`, an Arduino sketch for the ESP32-C6 on torgo's USB) from a branch, with the versions in its `bubble/build.yaml`, in a throwaway pod on sprawl-worker-3; keeps the image as an artifact, then flashes it through torgo (`jenkins-gate flash-bubble`) | `BRANCH=<branch>` (empty: `main`); `FLASH=false` to only build |
| `build-image` | Builds an app image (`lib/build.groovy`'s table: wigle-sync, wigle-console, joke-reader, joke-importer, overwatch, presto-photos, brick-games) from a commit of its repo, reproducibly, in a rootless BuildKit pod on brick2000, and pushes it to Docker Hub; refuses a tag Hub already has | `IMAGE=whitepatrick/<name>`, `REF=<full commit>`, `TAG=<version>`; `PUSH=false` to only build |
| `verify-images` | For each app image, rebuilds the commit its newest Hub tag's revision label names, from scratch, and fails naming any whose digest differs (nightly, after `test-all`) | |
| `chuck-importer` | Runs the chucks-wisdom joke importer (a Kubernetes Job) | `QUERY`, `CATEGORIES`, `JOKES`, `TRIES_PER_CATEGORY`, `MAX_DUPLICATES`, `SLEEP_SECONDS` (see chucks-wisdom's `CLUSTER_SETUP.md`), `WAIT=true` to wait for it |

### Secrets

The `brick-jenkins` Secret holds the admin and `brick-status` passwords, the
webhook secret and Jenkins' SSH key; every key is a file in
`/run/secrets/additional` in the pod. Its plaintext of record is
`~/.config/brick-jenkins/secrets/` on brick9000 (save the admin password in
KeePass too). `jenkins/seal-secrets`, run on the laptop, seals those files
into `brick-k8s-secrets` at `jenkins/brick-jenkins-sealedsecret.yaml`:

```bash
jenkins/seal-secrets
kubectl apply -f ~/code/brick-k8s-secrets/jenkins/brick-jenkins-sealedsecret.yaml
```

`prune-images` deletes Docker Hub tags only with an access token that has
delete scope: put one in `dockerhub_token` in that directory and seal again.
Without it, it prunes the nodes and brick9000, and only lists what it would
delete on Hub.

### Jenkins' SSH key

Jenkins' key can run one thing on a host: `jenkins-gate`
(`jenkins/gate/jenkins_gate.py`, installed root-owned as
`/usr/local/bin/jenkins-gate`), forced in `zaphod`'s `authorized_keys` with
`command="/usr/local/bin/jenkins-gate",restrict` (#133). The gate allows only
what the jobs do: `true`, `deploy <repo> <branch>`, `is-active`,
`board-state`, `busy`, `pause`, `poweroff`, `crictl-images`/`crictl-rmi`
(the k3s nodes), `docker-images`/`docker-rmi` (brick9000) and
`flash-bubble <sha256> <bytes>` (torgo: the image on stdin, checked, then
esptool on the bubble's own USB port, with `~/.cache/torgo/bubble-flashing`
in place meanwhile so torgo's daemon lets go of the port), each argument a plain name; anything
else is refused (exit 126). So no shell, no port
forwarding, no general `sudo`, and k3s' admin kubeconfig isn't reachable with
it (the jobs use their ServiceAccount). The callers run `jenkins-gate
<command>`, which also works from the laptop with your own key.

Install the gate and narrow the key, from the laptop (sudo may ask for your
password on each host; safe to run again, and after any change to the gate):

```bash
ssh-keygen -y -f ~/.config/brick-jenkins/secrets/ssh_key | sed 's/$/ jenkins@brick/' >/tmp/jenkins.pub
jenkins/gate/install /tmp/jenkins.pub sprawl-control-1 sprawl-worker-1 sprawl-worker-2 sprawl-worker-4 brick9000 brick1982 torgo
```

torgo also needs esptool for `flash-bubble`, in a venv in zaphod's home:
`python3 -m venv ~/esp-tools && ~/esp-tools/bin/pip install esptool`.

To rotate the key: make a new one (`ssh-keygen -t ed25519 -N '' -C
jenkins@brick -f ~/.config/brick-jenkins/secrets/ssh_key`, the old one moved
aside first), run `install` with its `.pub` (both keys now work), reseal and
apply the Secret (above) and restart Jenkins, then `install --only` with the
new `.pub` to drop the old key's line.

When reimaging a host, preload that key for `zaphod` (Raspberry Pi Imager can)
and run `install` for it, so Jenkins can reach it again.

### Releasing

Argo CD deploys Jenkins from `main` (brick-k8s-config's
`argocd/apps/jenkins.yaml` pins the chart; the values and `namespace.yaml`
come from here), so a merge is the deploy. Releasing a change under
`jenkins/` is: push the branch, wait for the check, merge.

```bash
jenkins/image-tag --write   # after changing jenkins/: the tests fail until you do
git push                    # build-branches builds that tag within a few minutes
# GitHub's "jenkins-image" check goes green; merge; Argo CD deploys it
```

- **The tag is worked out, never picked** (`jenkins/image-tag`): the Jenkins
  version, then a hash of every file the Dockerfile copies in. The same files
  give the same tag and any change gives a new one, so branches can't collide
  and a tag never names two different images.
- **Jenkins builds its own image.** `build-branches` looks at every
  brick-cicd-config branch every two minutes and builds the tag its
  `values.yaml` names if Docker Hub doesn't have it (`build-image`, the
  `whitepatrick/brick-jenkins` entry in `lib/build.groovy`; `verify-images`
  leaves it out, since `apt-get` and downloads don't rebuild byte for byte).
- **Each commit is marked on GitHub** as the status `jenkins-image`: pending
  while it builds, then success or failure (`bin/github-status`, with the
  fine-grained `github_token` in `jenkins/seal-secrets`). `main` requires it,
  so a PR can't merge before its image exists: merging first would deploy a
  tag nobody can pull and take Jenkins down, which then couldn't build it.
  Statuses that can't be posted (no token yet) wait in a queue.
- **Jobs load on the first start.** The seed runs again once Jenkins has
  loaded its jobs from disk (`seed-after-load.groovy`, an init hook), so the
  old restart for dropped jobs or unarmed cron timers isn't needed. After
  every sync, Argo CD's PostSync hook (`jenkins-check-jobs` in `values.yaml`)
  checks every job file in the deployed image is a job, and restarts Jenkins
  once if not; a failure shows as the jenkins app's sync failing.

**When Jenkins itself is broken** (it can't build its own fix), build the tag
from the laptop and mark the commit by hand. `main` requires `jenkins-image`
for admins too, so nothing merges without that mark:

```bash
jenkins/image-tag --write && git commit -am ... && git push   # the fix, on a branch
jenkins/release                    # build and push the tag: arm64 on brick2000, amd64 on the laptop
gh api repos/operations-ivy/brick-cicd-config/statuses/"$(git rev-parse HEAD)" \
    -f state=success -f context=jenkins-image -f description="built by hand (jenkins/release)"
# merge the PR; Argo CD deploys it
jenkins/release --check            # wait for it to run, check every job loaded
```

`jenkins/release` builds both architectures, each natively, with the
`brick-multi` builder: brick2000's BuildKit (as `brick2000-arm64`,
brick-k8s-config README) for arm64, and the laptop's own Docker for amd64.
One-time setup on the laptop:

```bash
docker buildx create --name brick-multi --driver docker-container --platform linux/arm64 \
  --buildkitd-config ~/code/brick-k8s-config/build/buildkitd.toml --bootstrap brick2000
docker buildx create --name brick-multi --append --driver docker-container --platform linux/amd64 \
  --bootstrap default
```

Mark only a commit whose tag `jenkins/release` just built or found on Docker
Hub: the check is what keeps a merge from deploying a tag nobody can pull. It's
the fallback, not the route. To try a values change before
merging: `scripts/trial-branch jenkins <branch>` in brick-k8s-config. Logs:
`kubectl -n jenkins logs statefulset/jenkins -c jenkins`.

### Ports 80 and 443: the proxy (retired from brick9000, 2026-10-17)

**brick9000's hardware failed on 2026-10-17 and the front door moved onto
the cluster**: brick-k8s-config `front-door/` runs this directory's image
(`whitepatrick/brick-proxy`) at brick9000's old address, 192.168.1.221,
held by kube-vip. brick9000 is now optional: the arcade and the board.
`brick9000/proxy/retire` (run by install.sh and deploy) stops its own Caddy;
`Dockerfile` here is still the image's source. What follows describes the
proxy as it ran on brick9000, which the cluster's copy follows.

#### When brick9000 comes back

Done on 2026-10-26 (new Picade X HAT; the wiring is in homelab-context's
`docs/hosts.md`). Kept for the next time.

1. **Before it boots**, move its DHCP reservation on the router from
   192.168.1.221 to **192.168.1.224** (.223 is the volume dial's).
   192.168.1.221 is the front door's for
   good (kube-vip, no DHCP lease): if brick9000 took it too, both would
   answer ARP for it and every `*.brick` name would flicker between them
   (brick-k8s-config's FrontDoorDown alert fires).
2. Boot it; its next deploy (or `brick9000/install.sh`) retires its Caddy.
   On the old SD card, Docker starts that Caddy once at boot first; on its
   own address that's harmless.
3. Nothing else needs its address: Jenkins (`jenkins/bin/lib.sh`), Prometheus'
   `brick9000-node` job and `scripts/smoke` all reach it as `brick9000`,
   which the router resolves from the lease. Jenkins' known_hosts has the
   host key under the old address only, so the first job by name accepts
   it.
4. The cluster Caddyfile's `status` and `volume` blocks (brick-k8s-config
   `front-door/caddy.yaml`) proxy to brick-status at 192.168.1.224:8765,
   which listens on the LAN (`BRICK_STATUS_HTTP_HOST=0.0.0.0`); while
   brick9000 is down they fall back to Grafana and a 503.
5. `scripts/smoke`: brick9000's lines turn from `warn` to `ok`.

Phone pages stay paused (`pages-paused`, "Alerts") until the user says
otherwise.

#### As it ran on brick9000

`brick9000/proxy/` runs Caddy (Docker, host networking, `caddy/Caddyfile`) as
the front door for every web UI in the homelab, each at its own name under
`brick.nozdormu.cloud`, over HTTPS:

| Name | Goes to |
| --- | --- |
| `status.brick.nozdormu.cloud` | the board's read-only mirror on `127.0.0.1:8765` |
| `volume.brick.nozdormu.cloud` | brick-status's volume page (`/volume`), the only name it takes volume changes through |
| `jenkins.`, `grafana.`, `prometheus.`, `wigle.`, `radar.`, `reader.`, `overwatch.`, `homeassistant.`, `argocd.brick.nozdormu.cloud` | Traefik on either node, port 80, which routes by the same name |
| `dashboard.brick.nozdormu.cloud` | Traefik's HTTPS entrypoint (the Dashboard's self-signed backend) |

Plain HTTP to any of them redirects to HTTPS. brick9000 is the front door
rather than the cluster's Traefik so that the board still answers when the
cluster is down. A node that stops answering is skipped for 30s.
Every app gets its own origin, so none of them needs to know it's behind a
proxy.

How the names work, and the hand-made parts outside git:

- **Public DNS** (Porkbun, which also registers `nozdormu.cloud`): one record,
  `A *.brick` to `192.168.1.221`. From outside the house it leads nowhere.
- **The router's DNS** drops public answers that point
  at private addresses (DNS rebinding protection), so each name also has an
  entry in its static DNS host table, pointing at
  `192.168.1.221`. It doesn't take wildcards: **a new app needs a new entry
  there**. These entries also keep the names working while the internet is
  down.
- **Certificates**: one Let's Encrypt wildcard for `*.brick.nozdormu.cloud`,
  through the DNS challenge (the image adds Caddy's Porkbun plugin; see
  `Dockerfile`), so nothing needs to be reachable from outside. Caddy renews it
  itself. The Porkbun API keys are in
  `~/.config/brick-proxy/secrets/porkbun_api_key` and `porkbun_secret_key`
  (mode 600, never in git), given to the container as Docker secrets. API
  access must be on for the domain in Porkbun's settings. Without them the
  proxy runs and only the HTTPS names wait for a certificate. Porkbun's keys can change every domain on the
  account, so treat them like any other secret.

The old names redirect (`308`, so a webhook's POST stays a POST, with
`curl -L`): `http://jenkins.local` to Jenkins, and anything else on port 80
(`brick-status.local`, `brick9000.local`, the bare address) to the board's
mirror. brick9000 still announces them with `mdns-alias@<name>` user units
(`jenkins`, `brick-status`) until they're retired.

`install.sh` starts it; deploy rebuilds the image (only when the `Dockerfile`
changes does that take long) and reloads it when `brick9000/proxy/` changes.
Logs: `journalctl CONTAINER_NAME=brick-proxy`.

## brick-status (the status board on brick9000)

`brick-status/` is a small Python daemon (standard library plus
`python3-evdev`) that runs as a systemd user service on brick9000:

- Every 15s it asks Jenkins, on the cluster, for each job's state (as the
  read-only `brick-status` user, `BRICK_STATUS_JENKINS_PASSWORD` in the env
  file). A passing build shows green, a running one amber, a failed one red.
  When Jenkins can't be reached its rows show no data (grey) rather
  than a failure: the Cluster view says why. The Builds tile shows
  the pixel-art Jenkins, or the horned one in flames when a job has failed
  (artwork from [jenkins.io](https://jenkins.io/), CC BY-SA 3.0, credited on the
  Builds view; see `static/vendor/jenkins/`). The other tiles have our own
  pixel art to match (`brick-status/tools/pixel_art.py` draws it into
  `static/art/`): a smiling server for the cluster, or one on fire when it's
  down, and two plugs for wigle-sync, connected while syncing is OK, pulled
  apart and sparking otherwise.
- It asks Prometheus (`https://prometheus.brick.nozdormu.cloud`, through
  brick9000's own proxy to an Ingress defined in `brick-k8s-config`) about the cluster (node
  readiness, workloads short of replicas, crash-looping pods, down scrape
  targets; only a NotReady node or the API being down makes the cluster
  "Down", while an unhealthy workload makes it "Degraded") and wigle-sync (Pushgateway metrics, plus a running CronJob pod
  meaning "uploading"). The wigle-sync view has three rows: how the last sync
  with the Pi went (OK, failed, or waiting for internet), how many files it
  uploaded, and when the next one runs. It only alerts when every run for 2
  hours has had errors; the pwnagotchi being away and syncs pausing are normal.
  The cluster view also has a row per brick-games ratings source ("igdb
  ratings", from the scan's pushed `games_ratings_fetches`): amber when the
  last nightly scan couldn't reach it (the scan kept last week's list and
  finished). It never pages (the user, 2026-11-18).
- **Services:** failed systemd units and timers that stopped firing, on
  every host (`brick_status/units.py`). brick9000's own system and user
  units are read straight from `systemctl`, so they still show when the
  cluster is down; the rest come from Prometheus: node-exporter's systemd
  collector for the other hosts' system units, and for user units (which that
  collector can't see) `brick-units.timer` on brick1982, which every 2
  minutes writes `brick_systemd_unit_problem` to node-exporter's textfile
  directory (`/var/lib/node-exporter-textfile`). A timer is a problem when
  its next run is more than 15 minutes overdue, or it's enabled with nothing
  scheduled; the report itself going 10 minutes stale is one too. A problem
  makes the Services view "Failing" (yellow, like a degraded workload: a
  failed job isn't the cluster down) and shows on the CRT label and the
  lights; it doesn't page. Units known to fail are listed with why in
  `units.EXPECTED` (brick2000's, which are hands off) and show green.
  brick69 isn't covered yet: it isn't a node, and it's often out driving.
- It also checks the internet itself, by opening a TCP connection to three
  public DNS anycast addresses (1.1.1.1, 8.8.8.8, 9.9.9.9); any one answering
  means it's up. An ISP outage is outside our control, so it isn't a failure:
  the header shows an orange "Internet Down", pods stuck in
  `ImagePullBackOff`/`ErrImagePull` (and the workloads they belong to) say
  "internet down", and wigle-sync counts uploads it couldn't make
  as deferred, not failed.
- It serves the board page on `127.0.0.1:8765`, which Chromium shows in
  kiosk mode (`brick9000/labwc-autostart`). The page polls it every second,
  and reloads itself when brick-status restarts, so a deploy updates the
  screen too.
- The same page is on the LAN, read-only, at
  `https://status.brick.nozdormu.cloud`: a plain mirror of what the cabinet shows, including which
  view is up. It changes nothing on the cabinet. Its CRT window stays empty
  apart from its label, since only the kiosk runs cmatrix: requests that come
  through the proxy (it adds `X-Forwarded-For`) can't start one, which would
  stop the kiosk's. While the cabinet is quiet the header says "Display Off"
  and the data keeps updating.
- The overview is a CRT window running a terminal program (below), the three area
  tiles, and a compact vitals strip for sprawl-worker-2 and brick2000 (from
  node_exporter) and brick9000 itself (read from `/proc` and `/sys`, so they
  show when the cluster is down). Each host gets a pie for root disk and LED segment
  bars for CPU, memory and temperature, green, yellow or red by level (CPU and
  memory turn yellow at 85% and red at 95%, temperature at 158°F and 176°F,
  disk at 85% and 95%), and its CPU temperature in °F beside the bar. The header shows a red
  "SSHD Down" if sshd stops on brick9000, and nothing while it's up.
- The CRT window plays cmatrix (since 2026-11-08, the only program by
  default). `BRICK_STATUS_CRT_PROGRAMS` can name more to play in turn, 6 hours
  each by the clock (`BRICK_STATUS_CRT_MINUTES`): `gallery` is a gallery of
  public-domain paintings drawn with chafa (`brick-status/art/paintings/`,
  credits in its `CREDITS.md`). While something
  is building or deploying it shows that instead (`crt_activity.py`), and the
  bezel says which. The window splits while it does: the title and details at
  font 15 on top, and below, in a terminal of its own at font 9, the newest
  job's log scrolls by (`crt_logs.py`, the `activity-log` program in matrix.py's
  `log` slot): a Jenkins build's console, read as brick-status' read-only user,
  or brick9000's own deploy from the journal. `--split` in the page's CSS sets
  where the window divides. Colour codes go, and
  anything that looks like a secret (`token=`, `password:`, `Authorization`,
  `user:pass@`, any blob of 32+ characters but an image digest) shows as
  `[hidden]`, on the screen and the mirror alike. The window is a
  square-ish CRT frame about a quarter of the screen, with the three tiles
  stacked beside it and the vitals below; each program names a font size
  (smaller shows more of the paintings). Only names in
  `matrix.PROGRAMS` run, and ones that aren't installed are skipped. Each
  runs in a pseudo-terminal sized to the window; its output streams to the
  page as server-sent events and xterm.js draws it with its WebGL renderer
  (the default DOM renderer kept Chromium above a full core on the Pi 4).
- The colour still means health: green when all is well, orange when
  degraded or building, red when failing. cmatrix colours itself (it has no
  orange, so the page's theme repaints its yellow); every other program is
  tinted by the page, which maps all 256 terminal colours to shades of the
  health colour by brightness. Measured on brick9000 at about 140x20 (whole
  machine, ~30% with the board idle): cmatrix adds about 1 point. It all runs
  only while the overview
  is on screen, and not overnight.
- It reads the front-panel buttons from the `gpio_keys` input device (grabbed,
  so presses don't reach Chromium) and drives the screen with `wlopm`. It
  tells [the plasma API](#the-plasma-api) what the button lights should show.

The board has three modes:

| Mode | When | Screen | Button lights |
| --- | --- | --- | --- |
| idle | no press in the last 2 minutes | overview | the most important event (below) |
| active | a button was pressed | the chosen view | each view's button in its area's health colour; the selected one pulses, and so does any area with a build or upload running (green) |
| quiet | the quiet schedule (below), or put to sleep by the side button | off | off; only the side button does anything (below) |

The six buttons are two rows of three. The top row picks Home (button 1),
Cluster (2) and Night Shift (3); the bottom row picks Anomalies (4) and
Nodes (5), and the third puts the CRT on the whole screen (6). Until #193
(2026-11-29) button 5 was the CRT and button 6 the check button; the check is
on the right side button now (below). Since #173 (2026-11-16, after a week of presses: Builds was
pressed once) the recent-builds screen is off the buttons; its page code and
`recent` in `/api/state` stay, unused, in case it's missed.

- **Home**'s big tile is **SHIPPED** (`shipped.py`): what reached the homelab
  lately, the newest five. Deployment rollouts come from kube-state-metrics
  (each Deployment's newest ReplicaSet, `kube_replicaset_created` joined to
  `kube_replicaset_owner{owner_kind="Deployment"}`, with the image tag its pods
  run from `kube_pod_container_info`'s `image_spec`; one image rolled out to
  several Deployments together is one row). Argo CD syncs of the last day
  (`argocd_app_sync_total`, as below) add merges that changed no image; a sync
  within 10 minutes of a rollout is that rollout. brick9000's own deploy is its
  checkout's commit and reflog time, brick1982's the `deploy-brick-panel` job's
  last success. Above them, a band for anything deploying (amber) or failing
  (red) now: the Jenkins work jobs and Argo CD apps that aren't synced and
  healthy. Below, one line: the test jobs as pips, Argo CD's count, and the
  housekeeping jobs.
- **Cluster** lists every check of the cluster, Argo CD, units and wigle-sync
  groups; its button's colour is the worst of the four.
- **Night Shift** (`night_shift.py`) is the scheduled work: every CronJob that
  isn't suspended (from kube-state-metrics: `kube_cronjob_*` for the last and
  next schedule and last success, `kube_job_*` for the newest Job's start,
  end and failures) and the Jenkins jobs on a timer that `board.yaml` lists
  (the next run is the last start plus the period given there). Each row has
  its last run, how long it took, and the next; running first, then failures,
  then by next run. `board.yaml` can add a `took` query for a CronJob whose Jobs
  a TTL removes, and a `progress` (brick-games-scan's box art, from its
  Pushgateway series).
- **Anomalies** is everything that isn't fine, worst first.
- **Nodes** (#193) is every node over the whole screen, a card each, two
  columns: whether it's Ready (a host outside the cluster says so), its
  uptime and 1-minute load as % of its cores, and disk, CPU, memory and
  temperature as full meters with the level each warns at. An x86 node's
  temperature is its CPU package from coretemp, with its own limits (85/95 °C,
  `temp_limits`; a Pi's are 70/80). Its button's colour is the worst reading
  of any node. Home's NODES strip is one line: how many nodes are fine, the
  fullest disk and the hottest node against its limits, with a row under it
  only for a node with a reading that's off.

Argo CD's checks come from its metrics in Prometheus (`argocd_checks`):
how many apps are synced and healthy, each app that isn't (out of sync is
"syncing" until it has lasted 15 minutes, then a failure; Degraded or Missing
health fails; a failed last sync warns), and the last four syncs. wigle-sync's
checks feed the Cluster screen (and its button's colour), the "uploading"
lights and the CRT label. The joystick left/right steps through the views. Pressing the right side
button (Enter, `KEY_ENTER`) twice within 1.5 seconds starts the `check-all` Jenkins job
(`scripts/smoke`, then `test-all`) through its webhook, with the webhook secret
from `~/.config/brick-jenkins/secrets/webhook_secret`. One press only arms it
(a white flash); the lights then answer blue (started) or amber (Jenkins
unreachable), show the job's stages, and end green (passed, 30 s) or red
(failed, 5 min). The front-left button (Coin, `KEY_I`) opens the movie player ("The movie
player", below) and, in it, goes back. While the player is open every key is
its own; the side button closes it and puts the board to sleep.
Under the speaker, the Ring cameras' batteries (`board.yaml`'s
`cameras`, `cameras.py`): amber under 25 %, red under 10 %. Home Assistant
writes each battery change to Kafka's `home-assistant.batteries`, and the board
reads it over the cluster's LAN listener (`bricktop.local:31090`, TLS and the
`brick-status` KafkaUser's SCRAM password), so a change shows at once. Run
`brick9000/kafka-credentials` on the laptop to put the password and the
cluster CA on brick9000 (again after Strimzi renews the CA, next October
2027). Without them, or while Kafka can't be reached, the board polls Home
Assistant every minute instead.
The front-right button (1UP, `KEY_O`) is the party button (`party.py`, #152):
twenty seconds of everything at once. The button lights play brick-plasma's
`party` display (priority 100, so it shows through quiet hours too), the board
page lays colour floods and pixel fireworks over itself with the party name in
the middle (`BRICK_STATUS_PARTY_NAME` in the env file, PARTY if unset), the
speaker plays a chiptune synthesized at start (`party_sound.py`, through
`pw-play` at the dial's volume). A press during a show starts it again from the top. It
works any time, quiet hours too (the screen comes on for it), but not while a
game is open.
The buttons bounce (a release
can be followed by a phantom press 16-120ms later), so presses within 150ms
of the same button's release are ignored. The other cabinet keys (Start,
joystick up/down) don't change the view but count as input. While a game
is open (brick-retro), the side, check and party buttons do nothing.

The quiet schedule is `BRICK_STATUS_QUIET` in the env file: daily windows
(`00:00-06:00`) or weekly ones (`Mon 00:00-Fri 16:00`), several per entry
separated by `,` (quiet inside any of them), and `;`-separated entries each
optionally starting on a date (`2026-10-09: ...`, from midnight). The latest
entry that has started applies, so a schedule change can be set up ahead of
time. brick9000's is off overnight (00:00-06:00) until 2026-10-09. From then
it's on weekday evenings, 16:00 to midnight, and all weekend from Friday 16:00
to Monday 00:01: off Monday 00:01-16:00 and Tuesday to Friday 00:00-16:00. While it's quiet the cabinet keys do nothing except the side button
(`KEY_ESC`), which toggles the board:

- **On** (the schedule's on hours, or a wake), pressed: on release, it goes to sleep until the
  schedule next turns it on, so a sleep at 6 PM Monday lasts until 4 PM
  Tuesday. A sleep ends by 08:00 at the latest (`BRICK_STATUS_SLEEP_MORNING`),
  so one on a Friday evening doesn't last the weekend, when nothing is quiet;
  if it's still quiet hours at 08:00, the schedule keeps it off. The header
  shows "Asleep until ...". The sleep is saved in
  `~/.local/state/brick-status/board.json`, so a deploy's restart doesn't end it.
- **Off after a sleep, in the on hours:** it's on again until the schedule
  turns it off.
- **Off in quiet hours:** it turns everything on for 30 minutes
  (`BRICK_STATUS_WAKE_SECONDS`), and the header shows "Awake until ..." until
  then.
- **On, held for 0.8 s** (`BRICK_STATUS_SIDE_LONG_SECONDS`): it stays on for
  12 hours from then instead (`BRICK_STATUS_LONG_WAKE_SECONDS`), through any
  quiet hours, never shortening a longer wake. It fires while still held. The
  press that wakes the board from off doesn't count as a hold. Wakes are saved
  in `board.json` too.

Idle light patterns, highest priority first:

| Pattern | Event |
| --- | --- |
| `nightly` | the show, while Jenkins' nightly `test-all` runs: each button's four LEDs spin a colour wheel, a white-hot comet sweeps the chain trailing the spectrum, fireworks burst on random buttons, and it all breathes (outranks a build's stages, for the few minutes it runs) |
| `alert` | red pulse: anything failing |
| `building` | amber chase: a Jenkins job is running that's told the lights nothing |
| `uploading` | green pulse: wigle-sync is uploading |
| `warn` | slow amber pulse: something degraded |
| `unknown` | grey pulse: no data (e.g. Prometheus unreachable) |
| `calm` | slow green (0 255 0) breathing: all good |

## The plasma API

`brick-plasma` owns the button lights: 40 APA102 LEDs, 10 slots of 4. It runs on
brick9000 and takes orders from anywhere on the LAN, at
`http://plasma.brick.nozdormu.cloud` through the cluster's front door (plain
HTTP, so a sender has no TLS handshake to wait for). There's no login: like
the volume dial's API it's LAN-only, and the worst a caller can do is change
a colour.

Each sender holds one signal under a name of its own. The highest priority
shows; among equals, the newest. It reaches the LEDs within a frame of
arriving (a sixtieth of a second).

```sh
# Show a pattern for up to 30 s, or until replaced.
curl -m 1 -X PUT http://plasma.brick.nozdormu.cloud/signals/my-job \
     -d '{"pattern": "stage-test", "ttl": 30}'
# Any colour, still or with an effect.
curl -m 1 -X PUT http://plasma.brick.nozdormu.cloud/signals/my-job \
     -d '{"color": "#ff8000", "effect": "chase", "seconds": 1.5, "priority": 60}'
# Done: whatever's underneath shows again.
curl -m 1 -X DELETE http://plasma.brick.nozdormu.cloud/signals/my-job
```

| Call | What it does |
| --- | --- |
| `PUT /signals/<source>` | Hold a signal. Exactly one of `pattern` (a display, below), `color` (`[r, g, b]` or `"#rrggbb"`, with `effect` and `seconds`) or `buttons`, plus `priority` (0-100) and `ttl` (seconds, at most 3600). Without those, a display's own apply, or 50 and 30. A repeat of the same signal only extends its time |
| `DELETE /signals/<source>` | Let it go |
| `GET /` | What's showing and every signal held, each with its `look` (`effect`, `color`, `seconds`; none for `buttons`), which other lights copy: the Presto's back LEDs |
| `GET /patterns` | Every display with its priority, time limit and file, the effects, and any file that failed to load |
| `GET /metrics`, `GET /healthz` | Prometheus' job `brick-plasma`; up or not |

**Every signal has a time limit**, so a sender that dies can't leave the lights
stuck. **Lights are never worth failing a job for**: give every call a short
timeout and ignore the result, since brick9000 is optional.

### Adding a source

Displays are drop-ins: one YAML file per source in `brick-plasma/displays/`,
and nothing else changes. A new source with special needs adds a file, merges
it, and calls the API by display name. A deploy that changes the directory
restarts brick-plasma.

```yaml
# brick-plasma/displays/garage.yaml
defaults:               # optional: for every display in this file
  priority: 40
  ttl: 120

displays:
  door-open:            # the name a sender asks for: must be new
    effect: chase       # see below
    color: "#ff0000"    # "#rrggbb" or [r, g, b]
    seconds: 1.0        # one loop
    tail: 2             # any setting the effect takes

  door-shut:
    effect: solid
    color: "#00ff00"
    priority: 45        # overrides defaults; a sender's own overrides this
    slots: [3, 4]       # only these buttons (0-9); the rest stay dark
```

Two things to quote: a colour, since `#` otherwise starts a comment, and a
display called `off`, `on`, `yes` or `no`, which YAML otherwise reads as true or
false. Both are reported if you forget.

| Effect | Settings besides `seconds` |
| --- | --- |
| `solid`, `flash`, `fill`, `stream`, `scanner`, `rush`, `converge`, `chase`, `pulse` | `color`; also `tail` on `stream`, `converge` and `chase`, `base` on `chase`, `width` on `scanner`, `low` and `high` on `pulse` |
| `rainbow`, `boil`, `nightly` | none in colour; `seed` on `boil` and `nightly` |

A new kind of animation is a function in `brick_plasma/patterns.py` and a line in
its `EFFECTS`; its keyword arguments become settings, so any file can then use it.

A broken file or display is skipped and logged, and everything else keeps
working (`GET /patterns` lists it, `brick_plasma_display_errors` counts it). The
tests load this directory, so `brick9000/deploy` refuses a bad one before it
goes live.

Who uses which priority:

| Priority | Sender | Shows |
| --- | --- | --- |
| 100 | `board` | off, in quiet hours (nothing else gets through) |
| 80 | `brick9000-deploy`, `brick9000-image` | a deploy or image build on brick9000 itself: `deploying` boils the buttons, at least 10 s so a quick one is seen; `image-building`, then `image-pushed` or `image-failed` for a minute |
| 70 | `board` | a button was pressed: each view's button in its health colour |
| 60 | `board` | `nightly` |
| 50 | `jenkins-<job>` | a stage of a build (below), and any sender that doesn't say |
| 10 | `board` | the idle patterns above |

The board repeats its signal every 10 s, so its 30 s limit only runs out if
brick-status dies; with no signal at all the lights are dark. A stage outranks
`alert` on purpose: the lights show what's happening now, and the alert is back
the moment the build ends.

Jenkins' stages, from `plasma('<kind>') { ... }` (`jenkins/lib/plasma.groovy`):

| Kind | Pattern |
| --- | --- |
| `checkout` | `stage-checkout`: a cyan comet streaming along the chain |
| `install` | `stage-install`: an amber bar filling |
| `test` | `stage-test`: a green scanner swinging end to end |
| `verify` | `stage-verify`: purple heads racing in from both ends to a white flash |
| `build` | `stage-build`: the rainbow |
| `push` | `stage-push`: blue waves rushing out |
| `deploy` | `stage-deploy`: the boil |

Why not a library: Pimoroni's `plasmalights` takes a call and a `time.sleep(0)`
for every clock edge, about 220 ms a frame and a third of a core. The Picade
wires the LEDs to GPIO 14 and 15, which no SPI peripheral reaches, so the
SPI-based APA102 libraries can't help either. `brick_plasma/apa102.py` claims
the two pins through libgpiod and writes the GPIO set and clear registers
directly, about 0.5 ms a frame. It replaces Pimoroni's `plasma.service`, which
install.sh disables.

### Alerts

**Paused (the user, 2026-10-26: nothing pages the phone until further
notice).** While `~/.config/brick-status/pages-paused` exists, brick-status
sends nothing whatever the topic file holds, drops pages instead of queueing
them (so resuming sends no backlog; `incidents.jsonl` still logs every
problem; `brick_status_pages_total{result="paused"}` counts them), and
install.sh makes no new topic. On 2026-10-16 an install made a fresh topic
while the old one was set aside as `ntfy_topic.paused`, which quietly turned
pages back on to a topic nobody followed. To resume: remove `pages-paused`
and put the subscribed topic back in `ntfy_topic`.

The board shows everything, but from 2026-10-09 it's dark all work week. So
brick-status also pages a phone, through [ntfy](https://ntfy.sh), for the few
problems that need a person and won't heal by themselves
(`brick_status/notify.py`). The aim is under one page a month. Everything else
(failed Jenkins jobs, crash-loops, degraded workloads) stays on the board.
Pages come from brick9000, outside the cluster, so they still go out when the
cluster is down.

| Page | After |
| --- | --- |
| Can't reach Prometheus, though the internet is up | 30 min |
| Control plane down (`up{job="apiserver"}`, also a row on the cluster view) | 30 min |
| A node `NotReady` | 30 min |
| wigle-sync failing (its check is red after 2h of failing runs; files pile up on brick69) | 12 h |
| A host's root disk over 85% | 1 h |

Each problem pages once when it has lasted that long and once more ("all
clear") when it's gone. A problem can't clear while its data is missing:
nodes aren't "back" just because the control plane took their readiness
with it. Open problems and unsent pages are kept in
`~/.local/state/brick-status/notify.json`, so a restart doesn't page twice and
a page that couldn't go out (no internet) goes out later. Every problem, paged
or not, is logged to `incidents.jsonl` next to it, for the weekly report.

Ol' Brick, the outfit's old prospector, writes the pages, and they carry the
board's pixel art (PNGs in `static/notify/`, drawn by
`tools/pixel_art.py`; iOS shows PNG attachments, not SVG).

**Privacy.** Pages go through the public ntfy.sh server (and Apple's push
service, to reach an iPhone). There is no end-to-end encryption, and the server
keeps messages for a few hours (the art too, at an unguessable public URL).
So pages hold only brick names, durations and
states: a test fails if any message could contain an IP, URL or `.local`
name. Under Ol' Brick's line, a page carries one line of numbers with fixed
labels, never log text: the host's disk, memory, CPU and temperature for a
full disk; how the other nodes are coping for a node or the control plane
down; the last sync's state for wigle-sync. A line that could leak anything
is dropped rather than sent. `notify --test` shows brick9000's own numbers
that way. The one exception is where tapping a page goes, which ntfy sends
separately from the message (`BRICK_STATUS_NTFY_CLICK`, by default the
board's mirror at `https://status.brick.nozdormu.cloud`). That name is already
in public DNS and only opens on the home network; set it empty to send no
link. The topic name works as the password: anyone who knows it can read and
send pages. `install.sh` makes a long random one in
`~/.config/brick-status/ntfy_topic` (mode 600; never in git or the env file).
To self-host ntfy later, point `BRICK_STATUS_NTFY_URL` at it.

Subscribe on the phone: install the ntfy app, add a subscription to the
topic in that file (server `ntfy.sh`), then on brick9000:

```bash
cd ~/brick-cicd-config/brick-status && python3 -m brick_status notify --test
```

### Notification bus

Beside the pages, and changing nothing about them, brick-status puts the same
problems on the cluster's notification bus (brick-k8s-config#46): Kafka's
`notifications` topic, which any device, service or app reads and picks from
(the event schema is brick-observe's `brick_observe.notify`). Each problem is
announced as `warning` the poll it first shows up, `critical` once it has
lasted its page hold (when a page would go out, paused or not), and
`resolved` when it clears (`brick_status/bus.py` lists the event kinds).

It uses the same KafkaUser and LAN listener as the batteries (Write on
`notifications`); without `BRICK_STATUS_KAFKA_PASSWORD` or brick-observe
(install.sh puts the pinned tag in the user's site-packages) the bus is off
and the board carries on. The open problems are kept in `bus.json` beside
`notify.json`; `brick_status_bus_events_total` counts the events queued.

The board also reads the bus back (`brick_status/bus_view.py`, Read on
`notifications`): what's firing anywhere in the homelab, Alertmanager's alerts
among it, joins the Anomalies page (button 4) and its count on Home, with
its source, subject, text and how long it has been firing. It reads the
topic from its start (7 days kept), so a restart rebuilds the list; a
resolve takes an event off. `board.yaml`'s `bus.subscriptions` choose what
shows (brick-observe's rules, action `show` or `hide`; by default the
board's own events are hidden, the rest at warning or worse shown). While
Kafka doesn't answer, the page lists "notification bus: Kafka not
answering".

### Install on brick9000

brick9000 runs a git clone of this repo (public, so no credentials). Once, on
brick9000 (the installer uses `sudo` for the apt package and the pattern
directory):

```bash
git clone https://github.com/operations-ivy/brick-cicd-config.git ~/brick-cicd-config
~/brick-cicd-config/brick9000/install.sh
```

Settings live in `~/.config/brick-status/env` on brick9000 (created from
`brick9000/brick-status.env.example`). Logs are in the system journal
(`journalctl --user` finds nothing on this Pi):
`journalctl _SYSTEMD_USER_UNIT=brick-status.service -f`. brick-status, brick-plasma,
brick-retro and the ROM sync log through structlog (`brick_status/logs.py`, symlinked
into the other two): one JSON object per line (`timestamp`, `level`, `event`,
`logger`, `service`, then the facts as fields) because their units set
`LOG_FORMAT=json`; run by hand, they print structlog's console format.

### Updates deploy from GitHub

Nothing is copied to brick9000 by hand. Every 2 hours (and 2 minutes after
boot) `brick-deploy.timer` runs `brick9000/deploy`, which fetches from GitHub
and, if the followed branch has moved, runs the tests on the new commit in a
scratch worktree. Only if they pass does it switch the clone to that commit
and restart brick-status. A commit that fails is left alone until the branch
moves again. From the moment it finds a new commit until it's done, the
buttons boil (see the lights above); it records its progress in
`~/.local/state/brick-build/deploy.json`. Changes under `brick9000/` itself
(units, autostart) still need `install.sh` rerun; the deploy log says so.

brick9000 follows `main`. To try a branch on the real board before merging,
run the `deploy-brick9000` Jenkins job with `BRANCH=<branch>` (or its
webhook with `&BRANCH=<branch>`): it sets `BRICK_DEPLOY_BRANCH` in the env
file and starts the deploy now instead of waiting for the timer. Run it again
after each push to the branch, and once more with `BRANCH` empty (or the
webhook without it) after merging, to go back to `main`. Deploy logs:
`journalctl _SYSTEMD_USER_UNIT=brick-deploy.service`.

### Image builds: not on brick9000

brick9000 builds no images (brick-cicd-config#30): compiling starved the
board. App images build in Jenkins' `build-image` job and the Jenkins image in
`build-branches`, both in a BuildKit pod on sprawl-worker-3 (multi-arch); the front door's
`brick-proxy` by hand with the `brick2000-arm64` builder (brick-k8s-config
README). `jenkins/release` is the laptop fallback for the Jenkins image.

Tests (standard library `unittest`, no hardware needed):

```bash
scripts/test
```

It runs brick-status' and brick-retro's unit tests, then the functional
tests in `functional/`, which run the real things against stubs: both deploy
scripts against throwaway git repos (a
passing commit deploys, a failing one is refused and not retried, branches
are followed and left, brick9000's lights and proxy step), and Jenkins'
`start_deploy` with `ssh` and `git ls-remote` faked (no bad branch name reaches
a host; brick-panel's deploy for brick1982 too).

After a deploy, `scripts/smoke` checks the live result, read-only: every
`*.brick.nozdormu.cloud` name answers through the proxy, the services on
brick9000 and brick1982 are running, and the board's data is fresh. It exits 1 if anything is down, except a host in a maintenance window, which shows `mnt` instead.

## Games (brick-retro, on brick9000)

NES, SNES, Game Boy, Game Boy Color, Game Boy Advance, Genesis, Master System,
PlayStation, Sega CD, 32X, PSP, Dreamcast and Neo Geo over the board with a
Bluetooth controller (RetroArch with the Nestopia, Snes9x, Gambatte, mGBA,
Genesis Plus GX, PCSX-ReARMed, PicoDrive, PPSSPP, Flycast and FinalBurn Neo
cores).
Every console gets crt-pi, a Raspberry Pi friendly CRT shader (scanlines, a
slight curve; `brick9000/retroarch/shaders`, vendored with its GPL-2.0+
credit), passed by brick-retro with `--set-shader` (`BRICK_RETRO_SHADER=` to
turn it off). PlayStation games render at twice the PS1's resolution
(PCSX-ReARMed's enhanced resolution, `retroarch/core-options.cfg`), scaled
to the full screen. Measured on brick9000 (2026-10-14): ReARMed 6.4-9x full
speed native, 4.5-8x at 2x, 3.4x at 2x with crt-pi in the heaviest games.
SwanStation (3.1-3.9x, software only) and Beetle PSX HW (0.8-1.7x) were
tried: their GPU renderers can't run on the Pi 4 (Vulkan stalls; their
OpenGL ones need more than its OpenGL 3.1, even with a desktop-GL RetroArch
built to test), so neither could upscale.
Debian has no PlayStation, 32X, PSP, Dreamcast or Neo Geo core, so
`install.sh` builds PCSX-ReARMed, PicoDrive, PPSSPP, Flycast and FinalBurn Neo
(its Neo Geo-only build) from pinned commits into `/usr/local/lib/libretro`,
on two cores: brick9000 has no fan, and a three-core build held it at 77 °C.
At two cores, with builds paused at 76 °C, PPSSPP took about two hours,
Flycast 45 minutes, PicoDrive and FinalBurn Neo a few minutes each
(2026-10-16). PPSSPP and Flycast are built for OpenGL ES: Debian's arm64
RetroArch is built against GLES, and a desktop-GL core can't get a context.

The newer consoles, measured on brick9000 (2026-10-16, with crt-pi, full
speed is 1x; the board idles at 66-68 °C):

| System | Core | Speed | Heat (title and attract screens, no input) |
| --- | --- | --- | --- |
| Sega CD | PicoDrive | 6.6x (Sonic CD) | peak 72 °C |
| 32X | PicoDrive | 3.5-4x (Virtua Racing Deluxe, Doom) | |
| Dreamcast | Flycast | 1.7-1.8x (Soulcalibur, Crazy Taxi) | 10 minutes of Soulcalibur at real speed: 70-72 °C, no throttling |
| PSP | PPSSPP | 3.7x (Wipeout Pure), 0.9x (God of War: Chains of Olympus, among the heaviest; auto frameskip is on, untested) | 10 minutes of God of War at real speed: 69-71 °C, no throttling |
| Neo Geo | FinalBurn Neo | (well within a Pi 4) | |

Sega CD uses PicoDrive, not Debian's Genesis Plus GX: that one is built
without CHD support, and every Sega CD game on brick2000 is a `.chd`.
Not added: PS2 (PCSX2 has no ARM build; Play! runs in single digits on
comparable ARM chips), GameCube and Wii (Dolphin needs GPU features the Pi
4's V3D lacks; few games reach full speed), and Saturn: YabaSanshiro
(libretro, GLES, ARM64 dynarec) ran X-Men: Children of the Atom, Sega Rally
and NiGHTS at about 1x unthrottled and took brick9000 to 79-80 °C within
30 s (2026-10-17); the bar was PS1's headroom (3.4x at worst), so the user
dropped it. Both libraries (80 and 73 GB)
also wouldn't fit beside the rest on the SD card.

- **Playing:** turn a paired controller on and RetroArch's game list opens
  over the board. Start + Select opens RetroArch's menu; quitting RetroArch
  (Quit, twice), or holding Home for 3 seconds (always works, even when
  RetroArch has lost the pad), shows the board again. With the controller already on, Home
  opens the games. A RetroArch frozen on a read for a minute (a film on the movies
  share when Wi-Fi stalls) is killed (`BRICK_RETRO_STUCK_SECONDS`, 60); Home
  opens it again.
- **Volume:** hold Home and press the D-pad up or down. Ten notches up to
  `BRICK_RETRO_MAX_VOLUME` (0.5 of the DAC's range; 0.8 from 2026-10-17 to 10-26:
  the Picade's speaker is very loud, so the user keeps the level low and
  turns up from there); it starts at 15% and WirePlumber remembers it. Or from any browser
  at home: `https://volume.brick.nozdormu.cloud`, a slider whose 100% is the
  same cap (`BRICK_STATUS_MAX_VOLUME`, keep it equal), plus a mute button.
  It follows changes made with the pad.
- **Bluetooth drops:** the game pauses, and brick-retro asks the controller to
  reconnect every 30 seconds. Battery saves are written every 10 seconds, and
  a state is saved on quit and loaded on start. After 15 minutes with no
  controller, RetroArch closes so the board isn't hidden behind a dead game
  (4 hours while a video plays; see Movies and TV).
- **The board:** while RetroArch is open, brick-status keeps the screen on
  whatever the quiet schedule says (brick-retro's flag file). The cabinet's
  own buttons stay brick-status's.
- **ROMs:** `brick-roms.timer` copies each system's folder daily from
  brick2000's `/extra/games/roms` (`brick9000/sync-roms`), plus the BIOS
  files from `/extra/games/BIOS/system` to `~/games/system`, so games work
  when brick2000 or the cluster is down. It then rewrites the playlists and
  imports RetroPie's old `.srm` saves (never over a newer one). A system
  with no games gets no playlist. brick2000 lets the `~/.ssh/brick-roms` key
  only read `/extra/games` (`rrsync -ro`); `install.sh` prints the line to
  authorize. A game in two folders (brick2000's SNES folder has many both
  at the top and in an A-Z subfolder) is one entry.
- **Saves:** `brick-saves.timer` (every 10 minutes) syncs
  `~/games/saves` with brick-games' save sync (brick-games#19): it fetches
  the agent from `https://games.brick.nozdormu.cloud/api/saves/agent.py`
  and runs it as `--device brick9000`. Changed saves go up; the current
  version of a game comes down only over a save brick9000 hasn't changed
  since; when devices disagree, nothing is overwritten until the user picks
  a version in the game's details on the page.
- **Names:** the list shows clean names ("7th Saga, The (U) [!]" is "7th
  Saga, The"; `games.label()`): region, language, revision and date tags
  and GoodTools' dump marks go; (Beta), (Proto), (Disc 2), a multicart's
  name, translations and hacks stay. Two versions of one game keep their
  region to tell them apart. The files keep their names: RetroArch names
  saves after the file, and sync-roms mirrors brick2000's copies.
- **Cheats:** libretro's `.cht` cheat database (Game Genie and raw memory
  codes) for the systems the cabinet plays, under `~/games/cheats`. It was a
  one-time copy from brick2000's `/extra/games/cheats` (not synced by
  `sync-roms`); `retroarch.cfg`'s `cheat_database_path` points RetroArch at
  it. In a game, Quick Menu → Cheats → Load Cheat File (Replace) opens there;
  pick the system folder, then the title, and toggle individual cheats on.
  Cheat files are named by their No-Intro title (`... (USA)`), which the ROMs'
  older names (`... (U)`) don't match, so loading is by hand, not automatic.
  No cheats for Game Boy Color, Master System or PSP (none in the database).
- **Thumbnails:** after the playlists, `python3 -m brick_retro thumbnails`
  fetches box art, title screens and screenshots for every game that hasn't
  got them, from libretro's thumbnail server, at about 1 MB/s
  (`BRICK_RETRO_THUMB_RATE`). RetroArch looks thumbnails up by the playlist
  label, and its own updater (Online Updater, Playlist Thumbnails Updater)
  asks the server for exactly that, but the server uses No-Intro names ("7th
  Saga, The (USA)"), so most would miss. `brick_retro/thumbnails.py`
  matches the ROM's file name to the server's names: the same title (tags,
  articles, punctuation and roman numerals aside), then the same title where
  only one side has a subtitle, then without a "Disney's"-style prefix, then
  a near spelling with the same numbers; only ever when exactly one game
  fits. It prefers the game's own region, then USA, and saves each image
  under the label. 1920 of 2089 games match (2026-10-14); the rest are
  unlicensed carts, hacks and odd file names. A game with no match isn't
  asked about again for 30 days (sooner when the matcher changes).
  `brick_retro_thumbnails{system,kind}` counts them.
- **PlayStation:** one entry per game. A `.chd` hides a `.bin`/`.cue` copy of
  the same game, a multi-disc game is one `.m3u` (`~/games/m3u`, so it keeps
  one memory card; swap discs from RetroArch's menu), and `.ecm`/`.7z`
  images stay on brick2000 until someone unpacks them. `psx/PS1/` on
  brick2000 duplicates the `.chd` files beside it and isn't copied.
- **Sega CD, Dreamcast:** one entry per game as for the PlayStation (a
  multi-disc Dreamcast game is one `.m3u`). sync-roms copies the Sega CD BIOS
  (`bios_CD_U.bin`, `_E`, `_J`) and the Dreamcast's (`dc/dc_boot.bin`,
  `dc/dc_flash.bin`) into `~/games/system`.
- **PSP:** `.iso` and `.cso` only. The `EBOOT.PBP` folders in brick2000's
  `psp/` are PlayStation games converted for the PSP, which PPSSPP can't run.
  PPSSPP reads its fonts and UI art from `~/games/system/PPSSPP`, installed
  from its build by `install.sh`.
- **Neo Geo:** FinalBurn Neo checks every ROM's checksum, so brick-retro lists
  only the zips that hold every ROM in FinalBurn Neo's list for that game
  (`/usr/local/lib/libretro/fbneo_neogeo.dat`, from its build), by the
  list's name ("Metal Slug - Super Vehicle-001" for `mslug.zip`); a clone (a
  bootleg, another region) only when its parent isn't listed. Of brick2000's
  212 known sets, 144 pass, 102 games once clones fold in (2026-10-16); the
  rest are older dumps. It also needs a current `neogeo.zip` BIOS (with
  `sm1.sm1`, `sfix.sfix`, `000-lo.lo`): brick2000's is MAME 0.78's, which
  FinalBurn Neo refuses, so there's no Neo Geo list until a current one is
  at brick2000's `/extra/games/BIOS/system/neogeo.zip` (sync-roms copies it).
- **Controller mapping** is code: `brick9000/retroarch/autoconfig/*.cfg`,
  installed by `install.sh`; RetroArch's settings are
  `brick9000/retroarch/retroarch.cfg`. The pairing itself lives in BlueZ
  (`/var/lib/bluetooth`) and survives reboots.

The 8BitDo SF30 Pro is paired in D-input mode: turn it on with **Start + B**
(other modes show up as a different device, with no mapping). Pair a
controller once (hold its Pair button until the lights flash fast):

```bash
bluetoothctl
  scan on        # wait for the controller's name
  pair <MAC>
  trust <MAC>
  connect <MAC>
```

### The movie player

`brick-movies/` (the user's design, 2027-01-01) is the cabinet's own player for
films and shows, opened with COIN. The stick picks (left and right: Movies or
TV), ENT plays and pauses, COIN goes back. During a film, left and right skip 30
seconds and up turns subtitles on. It remembers where each one was left.

- **What it is:** one full-screen window (pygame, OpenGL ES) that draws the
  menu, and mpv (libmpv) drawing the film into a texture of it. Films stream
  from the movies share (`/mnt/brick/movies`, below), everything in `480p/`;
  nothing is copied to the SD card.
- **Why playing is instant:** once the stick rests on a title for a quarter of a
  second, its film opens behind its picture, paused where it was left. ENT only
  un-pauses it.
- **Scanlines over the films too, at no cost:** they're one multiplication in
  the shader that draws everything. The board's are a layer the browser blends
  over the page, which ran the Pi at 77 °C when it repainted every frame.
  A film takes about a third of one core.
- **brick-movies-prepare.timer** (every half hour) lists the share and makes each
  new title's picture and length, about 2 seconds each, at low priority. It stops
  while a film or a game is open.
- **Files:** `~/.local/state/brick-movies`: `index.json`, `positions.json`,
  `stills/`. Logs: `journalctl --user -u brick-movies` (`wait_ms` is how long ENT
  took to start the film).

RetroArch's playlists below stay until the games leave this machine.

### Movies and TV

RetroArch also has two video playlists, **Movies** and **TV** (each show's
episodes in order), played in RetroArch's built-in video player (the
`ffmpeg` core compiled into Debian's RetroArch): pick one with the
controller like a game. They're the videos picked on presto's picker
(`presto.brick.nozdormu.cloud/media/devices`, one list for every device),
as presto's `GET /api/media/sync?device=brick9000` lists them: the 480p
copies (devices.yaml tag `video_480p`; a Pi 4 decodes them in software).

- **Download to play** (the user, 2026-11-30, after films froze when
  Wi-Fi stalled): films play from brick9000's own SD card, never off the
  share. The playlists point at `~/videos` (`BRICK_RETRO_VIDEO_DIR`, the
  share's paths), where a film not downloaded yet is a hard link to one
  "Downloading" clip (`retroarch/downloading.mp4`, Terminus on the theme's
  colors, 4 hours of a still frame, ~1 MB). Picking one shows that clip with
  the progress over it (`Downloading <title>: 42% (220 of 525 MB)`, RetroArch's
  `SHOW_MSG` network command), and RetroArch reopens on the film when it has
  arrived. Leaving the screen lets it finish without playing ("is here").
  brick-retro copies in a child process, appending to `<film>.part`, and
  kills and restarts a child that makes no progress for 45 s (a read on the
  share can hang in the kernel when Wi-Fi stalls), so a download survives
  stalls and resumes. A copy not played for 7 days goes back to a placeholder
  (brick-videos.timer, `store.py`), and before a download the copies played
  longest ago make room so 10 GB stay free (`BRICK_RETRO_VIDEO_RESERVE_GB`).
  When each was last played: `~/.local/state/brick-retro/videos-played.json`.
- **The share:** brick2000's `movies` Samba share, mounted read-only at
  `/mnt/brick/movies` on first use (install.sh's fstab line: an automount,
  `nofail`, a 15 s mount timeout, so the board never waits on it).
- **The share's account** is the read-only `media` one, in
  `/etc/brick-media-shares/media.cred` (root, mode 600; `username=media`,
  `password=...`), put there by hand; install.sh says so when it's missing.
  `BRICK_MOVIES_SHARE` in `~/.config/brick-retro/env` is the share's
  address: an IPv4 one here, since `brick2000` resolves to IPv6 only.
- **brick-videos.timer** rewrites the playlists and stocks `~/videos` every
  15 minutes (`python3 -m brick_retro videos`). If presto can't be reached they stay as
  they were, and the unit still succeeds, so a cluster outage doesn't turn
  the board red. The thumbnail sync skips these two playlists.
- **The pad sleeps during a film** (an 8BitDo powers down after 15-20 idle
  minutes). A video plays on: the video player has its own RetroArch
  override (`retroarch/config/FFmpeg/FFmpeg.cfg`: no `pause_on_disconnect`),
  and while RetroArch has a film open, brick-retro waits
  4 hours without a pad (`BRICK_RETRO_VIDEO_EXIT_SECONDS`) instead of 15
  minutes before closing it. Wake the pad (Home) to use the menu again.

## brick1982 (the touchscreen)

`brick1982` (192.168.1.222, static lease) is a Raspberry Pi 4 8GB with the
official 7" DSI touchscreen (800x480). It left the cluster on 2026-10-14 to
become a wall display. Since 2026-10-15 its screen shows the **LCARS panel**,
Home Assistant's thermostat in LCARS, from its own repo:
[operations-ivy/rpi_lcars](https://github.com/operations-ivy/rpi_lcars),
which carries its kiosk unit, deploy timer and `install.sh` (`deploy/`).
Its Jenkins job, `deploy-brick1982`, went on 2026-12-04: LCARS hasn't been
on the screen since the neon panel took it, and the job's name made it easy
to run instead of `deploy-brick-panel`. LCARS' own deploy timer still runs
while `panel-select lcars` has it on the screen.

Its successor is the **neon panel**,
[operations-ivy/brick-panel](https://github.com/operations-ivy/brick-panel):
portrait, Chromium and a server on the Pi. `panel-select neon` or
`panel-select lcars` (brick-panel's `deploy/panel-select`) picks which one
is on the screen, one at a time, and only that panel's deploy timer runs.
`deploy-brick-panel` deploys it from a branch (empty: `main`); neither
panel's deploy takes the screen from the other. `smoke` counts brick1982 up
with either panel's units all active.

brick-arena, the Chromium kiosk that was here before (pixel planets, the pod
arena, packet weather, and `arena.brick.nozdormu.cloud`), was retired for it
on 2026-10-15; it's in this repo's history.

What stays here is the host's tooling, which `brick1982/install.sh` sets up:
node-exporter on `:9100`, `brick-units.timer` (its failed user units for
brick9000's board), and `brick-deploy.timer`, which keeps the clone at
`~/brick-cicd-config` following `BRICK_DEPLOY_BRANCH` in
`~/.config/brick-cicd-config/env` (`brick1982/deploy`: test in a scratch
worktree, switch only if the tests pass; nothing restarts, since the units run
from the clone). Changes under `brick1982/` need `install.sh` run again.

```bash
git clone https://github.com/operations-ivy/brick-cicd-config.git ~/brick-cicd-config
~/brick-cicd-config/brick1982/install.sh
```

To see what the panel shows from elsewhere:

```bash
ssh zaphod@brick1982 'XDG_RUNTIME_DIR=/run/user/1000 WAYLAND_DISPLAY=wayland-0 grim -' > panel.png
```

## sprawl-worker-3 (the amd64 worker, bricktop until 2026-12-28): its NZXT hub

sprawl-worker-3 is a k3s worker (brick-k8s-config), but its case hardware is driven
from the host, by `bricktop/`. Install or update it on sprawl-worker-3 from a copy of
the directory (sudo is passwordless there):

```bash
scp -r bricktop zaphod@192.168.1.165:/tmp/bricktop-install
ssh zaphod@192.168.1.165 'sh /tmp/bricktop-install/install.sh; rm -rf /tmp/bricktop-install'
```

- **`bricktop-hub.service`** (root, for `/dev/hidraw*`) talks to the NZXT
  Smart Device V2 through liquidctl. It initializes the hub at start, since
  the hub only reports speeds after that, once per power-up.
  - **Fans** (`fan2`, `fan3`: two DC fans; `fan1` is empty) follow the CPU
    package temperature on `CURVE`, from 35% at 40 °C to 100% at 82 °C. The
    duty goes up at once and comes down with 2 °C of hysteresis. It goes to
    100% if the temperature can't be read, if a fan with a duty reads 0 rpm
    for three polls, or when the service stops. A hub that stops answering
    ends the loop, and systemd restarts it.
  - **The strip** (`led1`: one HUE 2 LED Strip 300 mm, 10 LEDs) follows
    brick-status' overall state, from `brick_status_overall_state` on
    `prometheus.brick.nozdormu.cloud`. While it's ok or active, the strip
    runs the Pironman nodes' neon show (`brick_neon_leds.py`, a symlink to
    `pironman/`'s, so there's one copy) in step with them: a thread sends a
    10-LED frame (`super-fixed`) on every 1/40 s of the wall clock, about 3%
    of a core (the hub takes over 300 frames a second). Amber warn, red
    pulsing fail and dim white when Prometheus doesn't answer stop the show
    until the state clears. A static state is set again every 10 minutes
    (the hub forgets it on power loss).
  - **Metrics:** `bricktop_hub_*` (each fan's rpm, duty and stall, the hub's
    noise level, the CPU temperature, the target duty, the strip's state)
    go to `/var/lib/node-exporter-textfile/bricktop_hub.prom`, which the
    cluster's node-exporter reads.
- **`nct6775`** is loaded at boot (`/etc/modules-load.d/nct6775.conf`) for
  the board's NCT6798D, so node-exporter has the board's fan headers:
  `node_hwmon_fan_rpm{chip="platform_nct6775_656"}`, with the AIO pump on
  `fan5` (~2600 rpm) and the CPU fan header on `fan2`.
- **`bricktop-cpu-cap.service`** caps every core at 4.7 GHz (`scaling_max_freq`)
  at boot, before k3s. The BIOS (ASUS 2603) overclocks all cores to 5.1 GHz;
  under load on 2026-11-29 that gave a corrected machine check (Bank 0, an
  instruction fetch), then an `invalid opcode` oops, and k3s' `panic_on_oops`
  rebooted the node. 4.7 GHz is the i9-9900K's stock all-core turbo. Remove
  it once the BIOS runs at Intel's limits (Multi-Core Enhancement off).
- liquidctl and the service share one USB device: stop `bricktop-hub`
  before running `liquidctl` by hand. The motherboard's ASUS Aura
  controller (`0b05:18a3`) isn't liquidctl's, and is left alone.

## The control plane's backup

`control-plane-backup/` (#29): every night at 03:40 (up to 10 minutes later;
a night missed while it was off runs at the next boot), the control plane
backs up its config. Config only, never PVC data:

- k3s' SQLite datastore, through SQLite's online backup (consistent while
  k3s writes), integrity-checked before it's kept;
- the rest of `/var/lib/rancher/k3s/server` (TLS, tokens, manifests),
  `/etc/rancher/k3s`, the k3s units, `/boot/firmware/config.txt` and
  `cmdline.txt`, SSH host keys, network profiles, journald settings, fstab;
- the Sealed Secrets keys, exported through the API as a List
  (`snapshot/sealed-secrets-keys.json`). They're in the datastore too; when
  the API is down the backup goes ahead without the export.

The tar is encrypted with [age](https://age-encryption.org) to
`recipients.txt`. The private key isn't on any host: it's on the laptop at
`~/.config/brick/cp-backup.age.key` (mode 600), with a copy in KeePass. The newest 7
stay on the control plane in `/var/backups/brick-cp`; each one is also
pushed over the cable to sprawl-worker-3's `/srv/ssd1/backups/k3s-control-plane`,
which keeps the newest 30 (`brick-cp-backup-prune`, by count, so the last
ones survive if the backups stop). The control plane's key there may only
write new files (`rrsync -wo -no-overwrite`): it can't read, list,
overwrite or delete them. About 21 MB each, 3 s.

Install on the control plane, then give sprawl-worker-3 the key it prints:

```bash
scp -r control-plane-backup zaphod@sprawl-control-1:/tmp/cpb
ssh zaphod@sprawl-control-1 'sh /tmp/cpb/install.sh; rm -rf /tmp/cpb'
scp -r control-plane-backup zaphod@sprawl-worker-3:/tmp/cpb
ssh zaphod@sprawl-worker-3 'sh /tmp/cpb/install-target.sh "<the printed key>"; rm -rf /tmp/cpb'
```

Run one now with `sudo systemctl start brick-cp-backup`. It writes
`brick_cp_backup_*` metrics for the textfile collector (last success, the
offsite copy's last success, size, datastore rows, sealing keys, the last
run's result); brick-k8s-config's `brick-backup` alerts fire when the last
good one, or its copy on sprawl-worker-3, is over 36 hours old, or the metrics are
missing.

**Restore.** The same steps as moving the control plane (homelab-context
`docs/cluster.md`):

1. On the laptop, decrypt the newest archive from sprawl-worker-3 into a directory
   only you can read (it holds the cluster CA and every key; delete it after):
   `age -d -i ~/.config/brick/cp-backup.age.key <archive> | tar -xz -C <dir>`.
   `MANIFEST.txt` says what's in it.
2. On the new control plane (Trixie, the same k3s version, k3s stopped): copy
   `files/var/lib/rancher/k3s/server/` to `/var/lib/rancher/k3s/server/`
   (mode 700, root), put `snapshot/state.db` at `server/db/state.db` with no
   `-wal` or `-shm` beside it, and `files/etc/rancher/k3s/config.yaml` in
   place. Give it the cable address 10.77.0.20 (`files/etc/NetworkManager/`)
   so the agents' `K3S_URL` still works.
3. Start k3s, check the nodes come back Ready and the apps Healthy.
4. Only if the datastore was lost and the cluster was rebuilt empty:
   `kubectl apply -f snapshot/sealed-secrets-keys.json`, then restart the
   Sealed Secrets controller, so the sealed manifests decrypt again.

Tested 2026-12-06: an archive from sprawl-worker-3 decrypted on the laptop; its
datastore passed `PRAGMA integrity_check` and listed all five nodes, and the
three sealing keys and the full TLS directory were there. The full restore
in step 2 is what moved the control plane to sprawl-control-1 the same day.

## Teleport

`teleport/`: the way into the hosts that is replacing SSH. **SSH is still on
everywhere** until the user says otherwise; nothing here turns it off.

- **The server** (auth and proxy) is a systemd service on sprawl-worker-3, not
  a pod: it's how the cluster gets fixed, so it can't need the cluster.
  `https://teleport.brick.nozdormu.cloud:3080`, LAN only, past the front door;
  the router's host table points that name at 192.168.1.165.
- **Agents** dial out to it, so they need no inbound port.
- **The certificate** is Let's Encrypt over DNS-01 (`teleport-cert.timer`), by
  upstream's `lego`: Debian's lacks the Porkbun provider. Porkbun's keys are
  `/etc/teleport-cert/api_key` and `secret_key` (root, 600).
- **Versions** are pinned in `VERSION` and held in apt. Upgrade the server
  first, then the agents.

Install or update, from this directory's parent (`server`, or `agent` with a
join token on stdin the first time):

```bash
tar -C teleport -cf - . | ssh <host> 'mkdir -p ~/tp && tar -xf - -C ~/tp'
ssh sprawl-worker-3 'sudo sh ~/tp/install.sh server; rm -rf ~/tp'
ssh sprawl-worker-3 'sudo tctl tokens add --type=node --ttl=15m --format=json' \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["token"], end="")' \
  | ssh <host> 'sudo sh ~/tp/install.sh agent; rm -rf ~/tp'
```

**Backup.** `teleport-backup.timer`, nightly at 04:50: the database (users,
roles, certificate authorities), the host's identity and `teleport.yaml`,
encrypted with age to the control-plane backup's key. 30 copies in
`/srv/ssd1/backups/teleport`, and 30 on sprawl-worker-2 in
`/srv/data/backups/teleport`, sent through Teleport on a 5-minute certificate.
Session recordings aren't in it.

**Restore.** On the new server run `install.sh server`, then
`systemctl stop teleport`; decrypt an archive on the laptop
(`age -d -i ~/.config/brick/cp-backup.age.key <archive> | tar -xz`; Oh My Zsh
may alias `age`, so use `command age`) and put `backend/`, `proc/` and
`host_uuid` in `/var/lib/teleport` (root, 700). Start it: the agents
reconnect by themselves. Tested 2026-12-30 on the laptop: the certificate
authority and the users matched the live server's.

### When Teleport is down

SSH never comes back by itself (the user, 2026-12-30): someone turns it on, for
one host, for an hour.

- `scripts/break-glass <node> [minutes]` for a k3s node, from anywhere with
  the cluster's kubeconfig. `--check` proves the way in and changes nothing.
- At a console: `sudo brick-ssh-open [minutes]`.

`brick-ssh-open` never closes SSH on a host where `ssh.service` is still
enabled, so before the cutover it changes nothing.

## Necromancer, the rescue stick

`necromancer/`: a Waveshare ESP32-S3-LCD-1.47 (a USB stick with a 1.47"
screen, one usable button, an SD card slot, no touch). Plugged into a host it
shows that host's health, services, network and last errors in portrait, with
no network or login needed. Icons (`firmware/src/icons.h`) stand in for words. Linux has to be running on the host.

- **Reading it:** tap BOOT for the next page; the light is green, yellow or
  red. Health draws a gauge bar under each measured row and two live sparklines
  (CPU and memory, as reports arrive). The full report is saved on the card
  (`/necromancer/`) once per plug-in, and served read-only on the LAN at the
  address on the screen (plain HTTP, no login; lines that look like passwords or
  tokens are masked).
- **Turning it:** hold BOOT, choose "Rotate screen", and the two circular
  arrows turn the display 90 degrees a time (tap to pick a direction, hold to
  turn); every page reflows and the choice is kept across unplugging.
- **On a phone:** hold BOOT, choose "Phone Wi-Fi" and scan the QR code. The
  stick starts its own WPA2 network, `necromancer`, whose page adds processes,
  drives, routes and the kernel's and Teleport's logs. It works without the
  house Wi-Fi, needs no PIN and can't run anything. Those extras are never on
  the LAN page. Hold BOOT on the QR screen, or unplug, to turn it off.
- **Rescuing:** hold BOOT for the menu (open SSH for an hour, restart
  Teleport, restart networking, reboot), tap to move, hold to choose, then the
  PIN: tap to count up, hold for the next digit. The first use sets the PIN.
  Five wrong PINs erase the stick's key.
- **Trust:** the stick makes its own P-256 key; hosts hold the public half in
  `/etc/necromancer/sticks/`. A command is a signature over the host's name,
  a nonce used once, and the command. Neither Wi-Fi nor the host can start one.
- **If it's lost:** `rm /etc/necromancer/sticks/<name>.pem` on every host.
  Its flash isn't encrypted: someone who takes it apart could read the Wi-Fi
  passwords and its key.

A USB device can't read a computer's own state, so something on the host feeds
the stick. There are two ways in, kept apart on purpose:

**Reading a host (`host/peek`): nothing is installed.** The reporter only
reads (`/proc`, `/sys`, and read-only commands); it writes nothing to the host,
starts or stops no service, and is gone when you press Ctrl-C or pull the stick.
It carries out no rescue commands, so it cannot make a host that is already in
trouble any worse. Use it for testing and for a first look at a sick box:

```bash
necromancer/host/peek            # the stick is in this machine (sudo for more detail)
necromancer/host/peek <host>     # the stick is in <host>: the script is piped
                                 # over ssh and runs from memory, never saved there
```

**Enrolling a host (`host/install.sh`): the one lasting step, and the only one
that can act.** Do it on a healthy host, deliberately: it stores the stick's
public key and a udev rule so that plugging the stick in later starts a
`--rescue` reporter (the one that can open SSH or restart a service). Run
`teleport/install.sh` first, for `brick-ssh-open`. The serial is the tail of
the stick's `/dev/serial/by-id` name.

```bash
stick=$(ls /dev/serial/by-id/*Espressif_USB_JTAG*)
necromancer/host/necromancer.py --public-key "$stick" >stick-1.pem
tar -C necromancer/host -cf - . | ssh <host> 'mkdir -p ~/rs && tar -xf - -C ~/rs'
ssh <host> 'sudo sh ~/rs/install.sh stick-1 <its serial>; rm -rf ~/rs' <stick-1.pem
```

**Windows (`host/necromancer.ps1`): same idea, no install.** Windows PowerShell
5.1 and .NET (both built into Windows 10/11) are enough; it reads through CIM/WMI
and talks to the stick's COM port, writing nothing to the PC and stopping on
Ctrl-C or unplug. It only reads; there is no rescue side on Windows.

```powershell
powershell -ExecutionPolicy Bypass -File necromancer.ps1 -LogFile necromancer.log
```

**Logs.** The stick keeps what the sender tells it on its SD card
(`/necromancer/log-<host>.txt`), which outlives the host and a reboot; read it
at `http://<stick>/log.txt` or from the phone page. The senders log when they
start, each report, and every rescue outcome. `-LogFile` (Windows) or the
process's stderr also keeps a copy on the machine you run from -- the only way
to catch a failure to open the port, before the stick can log anything.

Build and flash: `cd necromancer/firmware && pio run -t upload`. Wi-Fi comes
from home-assistant's `esphome/secrets.yaml`. An update keeps the key and PIN;
erasing the flash doesn't, so enrol it again. The `debug` build adds
screenshots and pretend presses over USB: never leave it on the stick.

## The nodes' kernel messages

`netconsole/`: each k3s node's kernel sends its warnings and errors to another
node over the wired segment, and that node journals them. A node that loses its
boot drive can't record why (its journal is on that drive, and the cluster's
logs may be too); this needs neither the drive nor Kubernetes. Every node sends
to sprawl-worker-3, which sends its own to sprawl-control-1. Install or update it:

```bash
scp -r netconsole zaphod@<node>:/tmp/netconsole-install
ssh zaphod@<node> 'sh /tmp/netconsole-install/install.sh; rm -rf /tmp/netconsole-install'
```

- **Read them** on the receiving node: `journalctl -u netconsole-receiver`.
- **Test one** on the sending node: `echo '<4>netconsole test' | sudo tee /dev/kmsg`.
- The sender looks up the receiver's MAC when it starts. After replacing the
  receiving node's board, restart `netconsole-sender` on the others.
- A hard hang or a dead network still leaves nothing.
- A new node goes in `NODES` in `netconsole.py`, then reinstall on the receivers.

## Pironman nodes: the case LEDs and OLEDs

sprawl-worker-1, sprawl-worker-2 and sprawl-worker-4 (in brick2000's place since
2027-01-01) sit in SunFounder Pironman cases, whose
`pironman5` service runs the fans, the OLED and four RGB LEDs. `pironman/`
takes over the LEDs and the OLED and leaves the rest to it. Install or update it on a node
from a copy of the directory, after pironman5 (sudo is passwordless there):

```bash
scp -r pironman zaphod@<node>:/tmp/pironman-install
ssh zaphod@<node> 'sh /tmp/pironman-install/install.sh; rm -rf /tmp/pironman-install'
```

- **`brick-neon-leds.service`** runs `brick_neon_leds.py` with pironman5's
  venv (it has `neopixel_spi`). The show: the theme's four accents (blue,
  cyan, violet, pink, at LED saturation) flowing round the case, one lap per
  4 s; two pulse beats every 2 s; a half-second glitch once every 32 s; a
  cyan sweep at the top of each minute. Each frame is a function of the wall
  clock alone, and the nodes are NTP-synced (within about 20 ms, under one
  frame at 40 fps), so all three show the same frame together without
  talking to each other. sprawl-worker-3's HUE 2 strip runs the same show (see
  "sprawl-worker-3"). About 1.5% of a core. Stopping it blanks the LEDs.
- **`brick-sea.service`** runs `brick_sea.py` (standard library only): the
  three OLEDs are windows onto one sea, left to right sprawl-worker-2, sprawl-worker-4,
  sprawl-worker-1, and a wave rolls across them every 12 s, its size the
  cluster's health from Prometheus every 30 s. **Calm:** nothing firing, a
  low swell. **Big:** a warning alert, a tall wave with a curling lip.
  **Tsunami:** a critical alert, a node NotReady outside a maintenance
  window, the API server down, or Prometheus silent for 3 minutes; a wave
  near the screen's height. A new state starts at the next 12 s boundary,
  so the nodes switch together; frames come from the wall clock, as the
  LEDs' do. It writes the state to `/run/brick-sea/state`, and the LEDs ride
  the wave in their show (calm: a little brighter as the swell passes; big:
  washed cyan, white at the crest; tsunami: a pink undertone, white as the
  wall passes); the pulse, glitch and sweep keep their timing, and
  sprawl-worker-3's strip calls `frame()` without a sea. It draws over
  `/dev/i2c-1` (the bus runs at 100 kHz: only the 8-row pages that changed
  are sent, at up to 20 fps), and says the panel's setup again every 30 s,
  since a pironman5 restart switches it off. About 1.5% of a core.
  Against burn-in (brick2000's screen keeps the ghost of pironman5's status
  page): the water is CRT scanlines under a solid edge, the lit rows swap
  hourly, and a tide moves the sea 8 pixels over 20 minutes, so no row
  stays lit. `brick_sea.py --demo big` (with the unit stopped) shows one sea whatever
  the cluster; `--preview out.png tsunami` draws the three screens to a
  file. The case button no longer pages the OLED. Each screen also shows its
  node's number (1, 2 or 4) over the sea, to find the right case: a hung node
  with power keeps its last frame. It drifts across and back every 20 minutes
  and rides the tide, against burn-in.
- **pironman5's OLED is off:** `oled_enable` false in its `config.json`.
  `install.sh` leaves it on, and skips brick-sea, on a pironman5 without
  `pm_auto/addons/oled` (1.1.x): that one blanks a disabled OLED every
  second.
- **pironman5's LED driver is idled:** `rgb_led_count` 0 and `rgb_enable`
  false in its `config.json` (in `/opt/pironman5/`, or inside its package on
  older versions). Its CLI refuses a count of 0, and with `rgb_enable` false
  alone it still blanks the LEDs every second. A pironman5 reinstall resets
  this: run `install.sh` again.
- **pironman5 kept quiet:** no `--debug-level` on its unit, and its
  InfluxDB with the HTTP and continuous-query logs off, at level `error`.
  brick2000 logged about 10,000 lines an hour before (2026-12-06).
- Brightness, speeds and the palette are constants at the top of
  `brick_neon_leds.py`, and the sea's sizes and speeds the `SEAS` table in
  `brick_sea.py`; `tests/` checks the colors keep the theme's hues and the
  waves grow with the trouble.

## flatline-1's case: the heart monitor

flatline-1 (brick2000 until 2027-01-01) is a Batocera emulator in a plain
Pironman 5, off the cluster. `sh pironman/install-flatline.sh` installs its
case program from the laptop, as the Batocera service `flatline_case`
(`batocera-services`, or System settings > Services), everything under
`/userdata/system/flatline-case`; the first time, it turns on I2C and SPI in
`config.txt`, which waits for a restart. Batocera's own Pironman support
(`system.power.switch=PIRONMAN5`) stays off: both would drive the same
screen, LEDs and fans.

- **The OLED is a heart monitor** (`flatline_case.py`): a resting pulse in
  the menu; in a game, its title scrolls past in letters as tall as the
  screen, again every 3 minutes, and the pulse follows the CPU's load (50 to
  130 bpm); after 15 minutes in the menu it flatlines. Batocera's game hook
  (`/userdata/system/scripts/flatline-case-game.sh`) says which game runs.
- **Against the burned-in ghost** of pironman5's old status page: worn pixels
  glow dimmer, which shows wherever an area is lit, so over 90% of the screen
  stays dark under one bold trace or large moving letters, and the trace
  drifts 14 pixels over 25 minutes so that no row wears again.
- **The LEDs** are the cases' neon show (`brick_neon_leds.py`), low, flashing
  with each beat.
- **The two case fans** (GPIO 6, their light GPIO 5) run over 60 °C and stop
  under 50 °C; the cooler's own fan stays the kernel's.
- `flatline_case.py --preview out.png 40 "Doom.zip"` draws the screen to a
  file. The log is `/var/log/flatline-case.log`. `TerminusTTF-Bold.ttf` is the
  theme's font (Terminus TTF 4.49.3, SIL OFL 1.1).

## Metrics

Everything here that can be measured is, for Prometheus (scrape jobs in
brick-k8s-config's `kube-prometheus-stack-values.yaml`) and the "Brick
boards" Grafana dashboard (`dashboards/`, `kubectl apply -f dashboards/`).
No pip packages on the hosts: `brick_status/metrics.py` writes the text
format, and brick-retro imports it from the same checkout.

| What | Where Prometheus gets it | Metrics |
| --- | --- | --- |
| brick-status | `https://status.brick.nozdormu.cloud/metrics` (through the cluster's front door to brick9000:8765) | `brick_status_*`: each view's and check's state, polls, mode, view, lights, buttons, pages, CRT programs, kiosk browser last seen, requests |
| The panel on brick1982 (one at a time, the same port) | `brick1982:8767/metrics` | The neon panel's `panel_*` (brick-panel's README: screen changes, real user monitoring, Home Assistant, the lock, night) or LCARS' `lcars_*`: Home Assistant link and requests, codes entered, relocks, changes sent, taps, screen, backlight, frame time |
| brick-retro | node-exporter's textfile collector on brick9000 | `brick_retro_*`: RetroArch open, controllers, launches, closes, games per system |
| Oneshot user units (`brick-deploy` on both hosts, `lcars-deploy`, `brick-roms`, `brick-saves`, `brick-mirror`) | textfile collector (`ExecStopPost`: `brick_status/jobs.py`) | `brick_job_*{unit}`: last run, result, duration, last success; the deploys' branch and commit |
| brick9000 itself | node-exporter on `:9100` (install.sh; systemd units too) | `node_*` |
| brick9000's Wi-Fi watchdog (`brick9000/wifi-watchdog`, every 5 minutes) | textfile collector | `brick_wifi_watchdog_*`: seconds since `wlan0` last received a broadcast, re-activations (brcmfmac loses the group key: unicast works, broadcasts and so ARP requests don't, 2026-11-07), NetworkManager restarts |
| brick1982 itself | node-exporter on `:9100` (`brick1982/install.sh`; systemd units too) | `node_*` |
| Caddy | `brick9000:9180/metrics` | `caddy_*`, per name |
| A PiSugar's battery (`pisugar/`) | vmagent on the Pi remote-writes its node-exporter (textfile `pisugar.prom`) | `pisugar_*`: up, model, level, voltage, charging, plugged in, charging allowed, safe-shutdown level, RTC offset; torgo adds `torgo_face_*` and `torgo_bubble_connected` |

The textfile directory is `/var/lib/node-exporter-textfile` on both hosts,
like the cluster's DaemonSet. brick1982 has its own node-exporter too (the
same install as brick9000's, `brick1982/install.sh`), scraped as
`brick1982-node` since it left the cluster on 2026-10-14. The board's vitals
strip only uses the cluster's node-exporter
(`job="node-exporter"`): brick9000, brick1982 and brick69 are scraped too,
but aren't nodes.

## PiSugar batteries

`pisugar/` measures any Pi that runs on a PiSugar, so a battery's life can be
followed over weeks: how fast it drains, how long a full charge lasts, and,
for torgo, what it was doing meanwhile. On the Pi, from a copy of the folder
(pisugar-server already installed):

    git archive HEAD pisugar | ssh <pi> 'tar -x -C /tmp'
    ssh -t <pi> 'sudo sh /tmp/pisugar/install.sh <host> [writer]'

- `pisugar_metrics.py` asks pisugar-server every 30 s (TCP 127.0.0.1:8423;
  `PISUGAR_ADDRESS=/path.sock` for a Unix socket, which also needs
  `PrivateTmp=no` in a drop-in when it's under /tmp) and writes `pisugar.prom`
  to `/run/node-exporter-textfile` (tmpfs, so no SD card wear). A question an
  older model can't answer leaves that metric out.
- node-exporter listens on 127.0.0.1:9100 only. `[writer]` joins the
  `node-textfile` group so its own programs can write textfiles too (torgo:
  `zaphod`, for torgo-face's `torgo.prom`).
- vmagent (Debian's `victoria-metrics` package, its database masked) scrapes
  both every 30 s with `instance=<host>` and remote-writes to
  `prometheus.brick.nozdormu.cloud`, as brick69's does. Off Wi-Fi it queues
  on disk (`/var/lib/vmagent`, up to 512 MB, its minimum) and sends once back;
  Prometheus takes samples up to 24 h old.
- brick-k8s-config's `brick-long-term` rules keep 90 days in
  VictoriaMetrics: `brick:battery_percent:avg5m`, `brick:battery_volts:avg5m`,
  `brick:battery_plugged:max5m`, `brick:battery_drain_percent_per_hour:30m`
  and `brick:torgo_face_state:avg5m`, per `instance`. They read brick69's
  older `pi_battery_*` names too. Samples sent late, after a stretch off
  Wi-Fi, miss those rules: they're only in Prometheus' 72 h.
- The "Brick batteries" dashboard (`dashboards/brick-batteries-dashboard.yaml`,
  uid `brick-batteries`) shows each Pi's charge now, drain and time left,
  hours from a full charge over the time range, and torgo's states.

pisugar-server's level is its estimate from the voltage, and its current
reading is 0 on a PiSugar 3, so draw is the slope of the level; short
stretches are noisy.

## Making changes

Tests run on the laptop before anything reaches GitHub. Enable the pre-push
hook once per clone; it refuses any push whose tests fail:

```bash
git config core.hooksPath .githooks
```

Work on a branch, commit, then:

```bash
scripts/open-pr
```

It runs the tests, and only if they pass pushes the branch, opens a PR
against `main` (titled from the commits) and comments a test summary on it
(`scripts/test-report`: one lit square per test, details folded away).
Run it again after more commits to push them and post a fresh result.

The page's fonts (Barlow Condensed, IBM Plex Mono) and xterm.js are vendored
under `brick-status/brick_status/static/vendor/` with their licenses, so the
board needs no internet access.
