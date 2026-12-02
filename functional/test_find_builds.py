"""jenkins/bin/find-builds, with GitHub and Docker Hub stubbed."""

import contextlib
import importlib.machinery
import importlib.util
import io
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True  # no __pycache__ in jenkins/bin: the image copies it
loader = importlib.machinery.SourceFileLoader("find_builds", str(ROOT / "jenkins/bin/find-builds"))
spec = importlib.util.spec_from_loader("find_builds", loader)
fb = importlib.util.module_from_spec(spec)
loader.exec_module(fb)

SYNC, CONSOLE = "whitepatrick/wigle-sync", "whitepatrick/wigle-console"
ARGS = [f"{SYNC}=wigle-sync", f"{CONSOLE}=wigle-sync"]
A, B = "a" * 40, "b" * 40
MAIN = {SYNC: "0.1.11", CONSOLE: "0.1.18"}


class FindBuilds(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.state = f"{d.name}/seen"
        self.ledger = f"{d.name}/ledger"

    def poll(self, heads, pins=None, hub=None, options=()):
        pins = {"main": MAIN, **(pins or {})}
        hub = hub or {}
        calls = []

        def on_hub(image, tag):
            calls.append((image, tag))
            return hub.get((image, tag))

        out, err = io.StringIO(), io.StringIO()
        with (mock.patch.object(fb, "heads", return_value=heads),
              mock.patch.object(fb, "pinned", side_effect=lambda _, ref: pins[ref]),
              mock.patch.object(fb, "on_hub", side_effect=on_hub),
              mock.patch.object(sys, "argv", ["find-builds", self.state, *options, *ARGS]),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            code = fb.main()
        return code, out.getvalue().splitlines(), err.getvalue(), calls

    def test_a_feature_branch_builds_each_image_as_dev(self):
        code, lines, _, _ = self.poll({"feature/x": A})
        self.assertEqual(code, 0)
        self.assertEqual(sorted(lines), sorted([f"{SYNC} dev-{A[:12]} {A}", f"{CONSOLE} dev-{A[:12]} {A}"]))

    def test_a_release_builds_only_what_it_bumped(self):
        pins = {A: {**MAIN, CONSOLE: "0.1.19"}}
        code, lines, err, _ = self.poll({"release/x": A}, pins)
        self.assertEqual((code, lines, err), (0, [f"{CONSOLE} 0.1.19 {A}"], ""))

    def test_a_new_repos_first_release_builds_with_nothing_on_main(self):
        # main has no k8s_config/ yet (operations-ivy/presto's first release)
        pins = {"main": {}, A: {SYNC: "0.2.0"}}
        code, lines, err, _ = self.poll({"release/x": A}, pins)
        self.assertEqual((code, lines, err), (0, [f"{SYNC} 0.2.0 {A}"], ""))

    def test_no_kustomization_at_a_commit_pins_nothing(self):
        def missing(url, timeout):
            raise fb.urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        with mock.patch.object(fb.urllib.request, "urlopen", side_effect=missing):
            self.assertEqual(fb.pinned("presto", "main"), {})

    def test_a_failed_build_waits_for_a_new_commit(self):
        self.assertTrue(self.poll({"feature/x": A})[1])
        code, lines, _, calls = self.poll({"feature/x": A})
        self.assertEqual((code, lines, calls), (0, [], []))
        self.assertEqual(len(self.poll({"feature/x": B})[1]), 2)

    def limited(self, heads, day="2026-12-02", ignore=False):
        """A poll with wigle-sync held to 2 builds a day, on day (New York)."""
        options = ["--ledger", self.ledger, "--daily", f"{SYNC}=2"]
        if ignore:
            options.append("--ignore-daily-limit")
        with mock.patch.object(fb, "today", return_value=date.fromisoformat(day)):
            return self.poll(heads, options=options)

    def test_an_image_over_its_daily_limit_waits_for_tomorrow(self):
        C = "c" * 40
        for head in (A, B):
            self.limited({"feature/x": head})
        code, lines, err, _ = self.limited({"feature/x": C})
        self.assertEqual(code, 0)
        self.assertEqual(lines, [f"{CONSOLE} dev-{C[:12]} {C}"])  # wigle-console has no limit
        self.assertIn(f"{SYNC}:dev-{C[:12]}: 2 builds today, the daily limit is 2", err)
        self.assertNotIn(f"{SYNC}:dev-{C[:12]}@{C}", Path(self.state).read_text())  # asked for again
        self.assertEqual(self.limited({"feature/x": C})[1], [])  # still today: still held
        code, lines, _, _ = self.limited({"feature/x": C}, day="2026-12-03")
        self.assertEqual(lines, [f"{SYNC} dev-{C[:12]} {C}"])

    def test_ignoring_the_daily_limit_builds_and_still_counts(self):
        C = "c" * 40
        for head in (A, B):
            self.limited({"feature/x": head})
        lines = self.limited({"feature/x": C}, ignore=True)[1]
        self.assertIn(f"{SYNC} dev-{C[:12]} {C}", lines)
        self.assertEqual(sum(f" {SYNC} " in line for line in Path(self.ledger).read_text().splitlines()), 3)

    def test_the_ledger_keeps_two_days(self):
        Path(self.ledger).write_text(f"2026-11-29 {SYNC} 0.1.0 {A}\n2026-12-01 {SYNC} 0.1.1 {A}\n")
        self.limited({"feature/x": B})
        days = [line.split()[0] for line in Path(self.ledger).read_text().splitlines()]
        self.assertEqual(days, ["2026-12-01", "2026-12-02"])

    def test_a_bad_option_value_is_exit_2_not_a_traceback(self):
        code, lines, err, _ = self.poll({}, options=["--daily", f"{SYNC}=two"])
        self.assertEqual((code, lines), (2, []))
        self.assertIn("bad options", err)

    def test_a_quiet_repo_never_asks_docker_hub(self):
        self.assertEqual(self.poll({})[3], [])

    def test_a_tag_built_from_another_commit_is_a_clash(self):
        pins = {A: {**MAIN, CONSOLE: "0.1.19"}}
        code, lines, err, _ = self.poll({"release/x": A}, pins, {(CONSOLE, "0.1.19"): B})
        self.assertEqual((code, lines), (4, []))
        self.assertIn("bump the tag", err)

    def test_a_blip_builds_nothing_and_forgets_nothing(self):
        self.poll({"feature/x": A})
        with (mock.patch.object(fb, "heads", side_effect=OSError("no route")),
              mock.patch.object(sys, "argv", ["find-builds", self.state, *ARGS]),
              contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(fb.main(), 0)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(self.poll({"feature/x": A})[1], [])

    def test_a_kustomization_is_read_by_image(self):
        text = "images:\n  - name: whitepatrick/wigle-sync\n    newTag: 0.1.12\n  - name: whitepatrick/overwatch\n    newTag: 0.8.5\n"
        self.assertEqual(dict(fb.TAG.findall(text)), {SYNC: "0.1.12", "whitepatrick/overwatch": "0.8.5"})


JENKINS_IMAGE = "whitepatrick/brick-jenkins"
VALUES_ARGS = [*ARGS, f"{JENKINS_IMAGE}=brick-cicd-config:jenkins/values.yaml"]


class FindBuildsFromValues(unittest.TestCase):
    """An image whose tag a file names (jenkins/values.yaml): every branch."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.state, self.statuses = f"{d.name}/seen", f"{d.name}/statuses"

    def poll(self, heads, tags, hub=None):
        hub, asked = hub or {}, []

        def fake_heads(repo, every=False):
            asked.append((repo, every))
            return heads.get(repo, {})

        out = io.StringIO()
        with (mock.patch.object(fb, "heads", side_effect=fake_heads),
              mock.patch.object(fb, "pinned", side_effect=lambda _, ref: MAIN),
              mock.patch.object(fb, "values_tag", side_effect=lambda repo, commit, path: tags.get(commit)),
              mock.patch.object(fb, "on_hub", side_effect=lambda image, tag: hub.get((image, tag))),
              mock.patch.object(sys, "argv", ["find-builds", self.state, "--statuses", self.statuses, *VALUES_ARGS]),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO())):
            code = fb.main()
        statuses = Path(self.statuses).read_text().splitlines()
        return code, out.getvalue().splitlines(), statuses, asked

    def test_any_branch_builds_the_tag_its_file_names(self):
        code, lines, statuses, asked = self.poll({"brick-cicd-config": {"main": A, "front-buttons": B}},
                                                 {A: "2.580.1-aaaaaaaaaaaa", B: "2.580.1-bbbbbbbbbbbb"},
                                                 {(JENKINS_IMAGE, "2.580.1-aaaaaaaaaaaa"): A})
        self.assertEqual(code, 0)
        self.assertEqual(lines, [f"{JENKINS_IMAGE} 2.580.1-bbbbbbbbbbbb {B}"])
        self.assertEqual(sorted(statuses), sorted([
            f"brick-cicd-config {B} {JENKINS_IMAGE} 2.580.1-bbbbbbbbbbbb pending",
            f"brick-cicd-config {A} {JENKINS_IMAGE} 2.580.1-aaaaaaaaaaaa success"]))
        self.assertIn(("brick-cicd-config", True), asked)  # every branch, not only feature/ and release/
        self.assertIn(("wigle-sync", False), asked)

    def test_the_same_tag_from_another_commit_is_the_same_image(self):
        code, lines, statuses, _ = self.poll({"brick-cicd-config": {"docs-only": B}},
                                             {B: "2.580.1-aaaaaaaaaaaa"},
                                             {(JENKINS_IMAGE, "2.580.1-aaaaaaaaaaaa"): A})
        self.assertEqual((code, lines), (0, []))
        self.assertEqual(statuses, [f"brick-cicd-config {B} {JENKINS_IMAGE} 2.580.1-aaaaaaaaaaaa success"])

    def test_each_head_is_marked_once(self):
        heads, tags = {"brick-cicd-config": {"x": B}}, {B: "2.580.1-bbbbbbbbbbbb"}
        self.assertEqual(len(self.poll(heads, tags)[2]), 1)
        self.assertEqual(self.poll(heads, tags)[1:3], ([], []))

    def test_a_branch_without_the_file_is_skipped(self):
        self.assertEqual(self.poll({"brick-cicd-config": {"old": A}}, {})[1:3], ([], []))

    def test_the_values_tag_line(self):
        text = 'controller:\n  image:\n    tag: "2.580.1-0687f6b2ae59"\n  other:\n      tag: "nope"\n'
        self.assertEqual(fb.VALUES_TAG.findall(text), ["2.580.1-0687f6b2ae59"])
        self.assertEqual(fb.VALUES_TAG.findall('    tag: "x; rm -rf /"\n'), [])
