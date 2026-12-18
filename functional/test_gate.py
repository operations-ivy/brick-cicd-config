"""jenkins/gate/jenkins_gate.py: what Jenkins' key may run on a host, and
nothing else (#133)."""

import hashlib
import io
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import functional.test_power_down as power_down
from functional.helpers import ROOT, fake_commands, jenkins_gate as gate

GATE = ROOT / "jenkins/gate/jenkins_gate.py"


class Plan(unittest.TestCase):
    """Each allowed request, and what it runs."""

    def runs(self, request: str) -> list[list[str]]:
        with mock.patch.object(gate.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertEqual(gate.plan(request.split())(Path("/nonexistent")), 0)
        return [c.args[0] for c in run.call_args_list]

    def test_the_allowed_commands(self):
        cases = {
            "true": [["true"]],
            "is-active lcars-kiosk": [["systemctl", "is-active", "lcars-kiosk"]],
            "is-active --user brick-status": [["systemctl", "--user", "is-active", "brick-status"]],
            "board-state": [["curl", "-s", "--max-time", "5", "http://127.0.0.1:8765/api/state"]],
            "pause brick-roms.service brick-mirror.service": [
                ["systemctl", "--user", "stop", "brick-roms.service", "brick-mirror.service"],
                ["systemctl", "--user", "reset-failed"]],
            "poweroff": [["sudo", "-n", "systemd-run", "--on-active=5", "systemctl", "poweroff"]],
            "crictl-images": [["sudo", "-n", "k3s", "crictl", "images", "-o", "json"]],
            "crictl-rmi docker.io/whitepatrick/wigle-sync:0.1.2": [
                ["sudo", "-n", "k3s", "crictl", "rmi", "docker.io/whitepatrick/wigle-sync:0.1.2"]],
            "docker-images": [["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"]],
            "docker-rmi whitepatrick/overwatch:0.8.1": [["docker", "rmi", "whitepatrick/overwatch:0.8.1"]],
        }
        for request, expected in cases.items():
            with self.subTest(request):
                self.assertEqual(self.runs(request), expected)
                self.assertEqual(self.runs(f"jenkins-gate {request}"), expected)  # as the callers send it

    def test_anything_else_is_refused(self):
        for request in ("", "jenkins-gate", "bash", "sh -c id", "true; id", "cat /etc/shadow",
                        "is-active $(id)", "is-active", "is-active --user", "is-active a b",
                        "pause", "pause -x", "poweroff now", "crictl-rmi", "crictl-rmi a b",
                        "docker-rmi --force x", "deploy", "deploy evil main", "deploy brick-cicd-config",
                        "deploy brick-cicd-config -x", "busy", "busy x", "busy proc:", "busy unit:a;id",
                        "sudo cat /etc/rancher/k3s/k3s.yaml", "docker system dial-stdio",
                        "scp -t /tmp", "rsync --server -e.LsfxC . /", "crictl-rmi -a",
                        "jenkins-gate jenkins-gate true", "deploy brick-cicd-config main$(id)",
                        "deploy brick-cicd-config ../x;id", "is-active --user --user x"):
            with self.subTest(request):
                with self.assertRaises(gate.Refused):
                    gate.plan(request.split())

    def test_a_trailing_newline_is_not_a_plain_name(self):
        for words in (["deploy", "brick-cicd-config", "main\nFOO=1"], ["is-active", "x\n"]):
            with self.subTest(words), self.assertRaises(gate.Refused):
                gate.plan(words)

    def test_a_failing_step_stops_the_rest(self):
        with mock.patch.object(gate.subprocess, "run", return_value=mock.Mock(returncode=5)) as run:
            self.assertEqual(gate.plan(["pause", "a.service"])(Path("/")), 5)
        self.assertEqual(run.call_count, 1)  # no reset-failed after a failed stop


class Run(unittest.TestCase):
    """The script itself, as sshd runs it (SSH_ORIGINAL_COMMAND) or by hand."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.log = self.tmp / "log"
        self.path = fake_commands(self.tmp / "bin", {
            "systemctl": f'echo "systemctl $*" >>{self.log}\n'
                         'case "$*" in *"is-active --quiet busy.service"*) exit 0 ;; *is-active*) exit 3 ;; esac\n',
            "pgrep": 'test "$2" = apt\n',
        })

    def gate(self, *argv: str, ssh: str | None = None) -> subprocess.CompletedProcess:
        env = {**os.environ, "PATH": self.path, "HOME": str(self.tmp)}
        env.pop("SSH_ORIGINAL_COMMAND", None)
        if ssh is not None:
            env["SSH_ORIGINAL_COMMAND"] = ssh
        return subprocess.run(["python3", str(GATE), *argv], capture_output=True, text=True, env=env)

    def test_sshd_forced_command_reads_the_original_command_on_a_fixed_path(self):
        # The fake systemctl on PATH isn't used: sshd's mode runs from SAFE_PATH.
        result = self.gate("ignored", ssh="jenkins-gate true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.log.exists())

    def test_by_hand_runs_the_named_command(self):
        result = self.gate("jenkins-gate", "is-active", "--user", "brick-status")
        self.assertEqual(result.returncode, 3)
        self.assertEqual(self.log.read_text(), "systemctl --user is-active brick-status\n")

    def test_refused_is_126_and_runs_nothing(self):
        result = self.gate(ssh="sh -c 'id'")
        self.assertEqual(result.returncode, 126)
        self.assertIn("refused", result.stderr)
        self.assertFalse(self.log.exists())

    def test_an_interactive_login_is_refused(self):
        self.assertEqual(self.gate(ssh="").returncode, 126)

    def test_by_hand_without_ssh(self):
        self.assertEqual(self.gate("is-active", "lcars-kiosk").returncode, 3)

    def test_busy_prints_a_line_per_reason(self):
        result = self.gate("busy", "proc:apt", "proc:dpkg", "unit:busy.service", "unit:idle.service")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.splitlines(), ["running: apt", "active: busy.service"])

    def test_deploy_sets_the_branch_in_place_and_starts_the_unit(self):
        env = self.tmp / ".config/brick-status/env"
        env.parent.mkdir(parents=True)
        env.write_text("A=1\nBRICK_DEPLOY_BRANCH=main\nB=2\n")
        self.assertEqual(self.gate("deploy", "brick-cicd-config", "feature/x").returncode, 0)
        self.assertEqual(env.read_text(), "A=1\nBRICK_DEPLOY_BRANCH=feature/x\nB=2\n")
        self.assertEqual(self.log.read_text(), "systemctl --user start --no-block brick-deploy.service\n")

    def test_deploy_adds_a_missing_line_and_a_missing_file(self):
        self.assertEqual(self.gate("deploy", "brick-panel", "main").returncode, 0)
        self.assertEqual((self.tmp / ".config/brick-panel/env").read_text(), "BRICK_PANEL_DEPLOY_BRANCH=main\n")
        self.assertIn("brick-panel-deploy.service", self.log.read_text())

    def test_lcars_is_not_deployed_any_more(self):
        # deploy-brick1982 (rpi_lcars) went on 2026-12-04: the gate refuses it.
        self.assertNotEqual(self.gate("deploy", "rpi_lcars", "master").returncode, 0)
        self.assertFalse(self.log.exists())

    def test_deploy_the_neon_panel(self):
        env = self.tmp / ".config/brick-panel/env"
        env.parent.mkdir(parents=True)
        env.write_text("BRICK_PANEL_NAMES=A,B,C\n")  # the server's own lines stay
        self.assertEqual(self.gate("deploy", "brick-panel", "calendar-shopping-night").returncode, 0)
        self.assertEqual(env.read_text(), "BRICK_PANEL_NAMES=A,B,C\nBRICK_PANEL_DEPLOY_BRANCH=calendar-shopping-night\n")
        self.assertEqual(self.log.read_text(), "systemctl --user start --no-block brick-panel-deploy.service\n")

    def test_deploy_keeps_the_env_files_mode(self):
        env = self.tmp / ".config/brick-panel/env"
        env.parent.mkdir(parents=True)
        env.write_text("BRICK_PANEL_TOKEN=x\nBRICK_PANEL_DEPLOY_BRANCH=feature/x\n")
        env.chmod(0o600)
        (env.parent / "env.tmp").write_text("left over\n")
        (env.parent / "env.tmp").chmod(0o666)
        self.assertEqual(self.gate("deploy", "brick-panel", "main").returncode, 0)
        self.assertEqual(stat.S_IMODE(env.stat().st_mode), 0o600)
        self.assertEqual(env.read_text(), "BRICK_PANEL_TOKEN=x\nBRICK_PANEL_DEPLOY_BRANCH=main\n")

    def test_deploy_makes_a_new_env_file_600(self):
        self.assertEqual(self.gate("deploy", "brick-panel", "main").returncode, 0)
        self.assertEqual(stat.S_IMODE((self.tmp / ".config/brick-panel/env").stat().st_mode), 0o600)


class SetupHost(unittest.TestCase):
    """jenkins/gate/setup-host's authorized_keys rewrite, against a scratch HOME
    (sudo is a fake that only logs)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / ".ssh").mkdir()
        self.keys = self.tmp / ".ssh/authorized_keys"
        self.keys.write_text("ssh-ed25519 AAAAmine me@laptop\nssh-ed25519 AAAAold jenkins@brick9000\n")
        self.path = fake_commands(self.tmp / "bin", {"sudo": f'echo "sudo $*" >>{self.tmp}/log\n'})

    def setup(self, blob: str, mode: str) -> subprocess.CompletedProcess:
        (self.tmp / "jenkins_gate.py").write_text("")
        env = {**os.environ, "PATH": self.path, "HOME": str(self.tmp), "JENKINS_GATE_SRC": str(self.tmp),
               "JENKINS_GATE_RUN": str(GATE)}
        env.pop("SSH_ORIGINAL_COMMAND", None)
        return subprocess.run(["sh", str(ROOT / "jenkins/gate/setup-host"), "ssh-ed25519", blob, "jenkins@brick", mode],
                              capture_output=True, text=True, env=env)

    def test_the_key_is_forced_to_the_gate_and_yours_is_untouched(self):
        result = self.setup("AAAAold", "keep")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.keys.read_text().splitlines(), [
            "ssh-ed25519 AAAAmine me@laptop",
            'command="/usr/local/bin/jenkins-gate",restrict ssh-ed25519 AAAAold jenkins@brick'])
        self.assertIn("sudo install -o root -g root -m 755", (self.tmp / "log").read_text())
        self.assertEqual(self.setup("AAAAold", "keep").returncode, 0)  # again: no duplicate
        self.assertEqual(len(self.keys.read_text().splitlines()), 2)

    def test_a_new_key_keeps_the_old_until_only(self):
        self.setup("AAAAnew", "keep")
        self.assertEqual(len(self.keys.read_text().splitlines()), 3)
        self.setup("AAAAnew", "only")
        self.assertEqual(self.keys.read_text().splitlines(), [
            "ssh-ed25519 AAAAmine me@laptop",
            'command="/usr/local/bin/jenkins-gate",restrict ssh-ed25519 AAAAnew jenkins@brick'])


class FlashBubble(unittest.TestCase):
    """flash-bubble: torgo's speech bubble, from an image sent on stdin."""

    IMAGE = b"\xe9" + b"\x00" * 99
    DIGEST = hashlib.sha256(IMAGE).hexdigest()
    PORT = "/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_00:00:00:00:00:01-if00"

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home)
        self.marker_while_flashing: list[bool] = []

    def flash(self, image: bytes, digest: str | None = None, size: int | None = None,
              ports: tuple[str, ...] = (PORT,)):
        def esptool(command):
            self.marker_while_flashing.append((self.home / gate.FLASHING).exists())
            return mock.Mock(returncode=0)

        run = mock.Mock(side_effect=esptool)
        with (mock.patch.object(gate.glob, "glob", return_value=list(ports)) as found,
              mock.patch.object(gate.subprocess, "run", run),
              mock.patch.object(gate.time, "sleep") as waited):
            status = gate.flash_bubble(digest or hashlib.sha256(image).hexdigest(),
                                       len(image) if size is None else size,
                                       self.home, io.BytesIO(image))
        found.assert_called_once_with(gate.BUBBLE_PORTS)
        if run.called:
            waited.assert_called_once_with(gate.LET_GO_SECONDS)
        return status, [call.args[0] for call in run.call_args_list]

    def test_the_request(self):
        action = gate.plan(f"jenkins-gate flash-bubble {self.DIGEST} 100".split())
        self.assertTrue(callable(action))

    def test_odd_requests_are_refused(self):
        for request in ("flash-bubble", f"flash-bubble {self.DIGEST}", "flash-bubble abc 100",
                        f"flash-bubble {self.DIGEST.upper()} 100", f"flash-bubble {self.DIGEST} 0",
                        f"flash-bubble {self.DIGEST} -1", f"flash-bubble {self.DIGEST} 1e3",
                        f"flash-bubble {self.DIGEST} 1\u00b2",
                        f"flash-bubble {self.DIGEST} {gate.BUBBLE_IMAGE_MAX + 1}",
                        f"flash-bubble {self.DIGEST} 100 /dev/ttyACM0"):
            with self.subTest(request), self.assertRaises(gate.Refused):
                gate.plan(request.split())

    def test_a_good_image_is_flashed_at_0x0_through_the_one_bubble(self):
        status, commands = self.flash(self.IMAGE)
        self.assertEqual(status, 0)
        ((program, *args),) = commands
        self.assertEqual(program, str(self.home / "esp-tools/bin/esptool"))
        self.assertEqual(args[:5], ["--chip", "esp32c6", "--port", self.PORT, "write-flash"])
        self.assertEqual(args[5], "0x0")
        self.assertFalse(Path(args[6]).exists())  # the staged copy is gone afterwards
        # torgo's daemon is told to let go of the port while esptool has it, and no longer.
        self.assertEqual(self.marker_while_flashing, [True])
        self.assertFalse((self.home / gate.FLASHING).exists())

    def test_a_failed_flash_still_takes_the_marker_away(self):
        with (mock.patch.object(gate.glob, "glob", return_value=[self.PORT]),
              mock.patch.object(gate.subprocess, "run", side_effect=OSError("no esptool")),
              mock.patch.object(gate.time, "sleep")):
            with self.assertRaises(OSError):
                gate.flash_bubble(self.DIGEST, 100, self.home, io.BytesIO(self.IMAGE))
        self.assertFalse((self.home / gate.FLASHING).exists())

    def test_a_bad_image_flashes_nothing(self):
        cases = {
            "short": (self.IMAGE[:-1], self.DIGEST, 100),
            "long": (self.IMAGE + b"x", self.DIGEST, 100),
            "wrong sha256": (self.IMAGE, "0" * 64, 100),
            "not an ESP32 image": (b"\x00" * 100, None, None),
        }
        for name, (image, digest, size) in cases.items():
            with self.subTest(name):
                status, commands = self.flash(image, digest, size)
                self.assertEqual((status, commands), (1, []))

    def test_no_bubble_or_two_flashes_nothing(self):
        for ports in ((), (self.PORT, self.PORT.replace("00:01-if00", "00:02-if00"))):
            with self.subTest(ports=ports):
                self.assertEqual(self.flash(self.IMAGE, ports=ports), (1, []))


class Callers(unittest.TestCase):
    """Every remote command the Jenkins scripts send is one the gate allows."""

    def test_power_down_busy_command(self):
        for host in power_down.pd.HOSTS.values():
            with self.subTest(host=host):
                gate.plan(power_down.pd.busy_command(host).split())


if __name__ == "__main__":
    unittest.main()
