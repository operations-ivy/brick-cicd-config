"""jenkins/bin/build-torgo-bubble with git, arduino-cli and downloads stubbed:
BRANCH and bubble/build.yaml are checked, arduino-cli is checked against its
release's checksums, and the image is named and summed."""

import hashlib
import importlib.machinery
import importlib.util
import io
import shutil
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True  # no __pycache__ in jenkins/bin: the image copies it
loader = importlib.machinery.SourceFileLoader("build_torgo_bubble", str(ROOT / "jenkins/bin/build-torgo-bubble"))
spec = importlib.util.spec_from_loader("build_torgo_bubble", loader)
builder = importlib.util.module_from_spec(spec)
loader.exec_module(builder)

WAVESHARE_COMMIT = "643e6d1a0673190658bfc149c97ff8218daf2973"
RECIPE = f"""\
arduino_cli: 1.6.1
board_manager: https://espressif.github.io/arduino-esp32/package_esp32_index.json
core: esp32:esp32@3.3.10
fqbn: esp32:esp32:esp32c6:CDCOnBoot=cdc,FlashSize=4M,PartitionScheme=default,CPUFreq=160
waveshare:
  repo: https://github.com/waveshareteam/ESP32-C6-Touch-LCD-1.47
  commit: {WAVESHARE_COMMIT}
  libraries: examples/arduino/libraries
libraries:
  - ArduinoJson@7.4.3
"""


def cli_archive() -> bytes:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as bundle:
        program = b"#!/bin/sh\n"
        member = tarfile.TarInfo("arduino-cli")
        member.size = len(program)
        bundle.addfile(member, io.BytesIO(program))
    return data.getvalue()


class FakeWorld:
    """Stands in for git, arduino-cli and GitHub's release downloads."""

    def __init__(self, recipe: str = RECIPE, archive: bytes | None = None, checksum: str | None = None,
                 has_bubble: bool = True):
        self.recipe = recipe
        self.has_bubble = has_bubble
        self.archive = archive if archive is not None else cli_archive()
        self.checksum = checksum or hashlib.sha256(self.archive).hexdigest()
        self.calls: list[tuple[str, ...]] = []
        self.envs: list[dict] = []

    def run(self, *cmd, cwd=None, env=None):
        self.calls.append(cmd)
        self.envs.append(env or {})
        match cmd:
            case ("git", "init", "--quiet"):
                return ""
            case ("git", "fetch", "--quiet", "--depth", "1", repo, _ref):
                if repo == builder.REPO:
                    if not self.has_bubble:
                        return ""
                    (cwd / "bubble").mkdir(parents=True)
                    (cwd / "bubble" / "build.yaml").write_text(self.recipe)
                else:
                    (cwd / "examples/arduino/libraries").mkdir(parents=True)
                return ""
            case ("git", "checkout", "--quiet", "FETCH_HEAD"):
                return ""
            case ("git", "rev-parse", "HEAD"):
                return "abc1234def\n"
            case (_, "compile", *rest):
                built = Path(rest[rest.index("--output-dir") + 1])
                built.mkdir(parents=True)
                (built / "bubble.ino.merged.bin").write_bytes(b"\xe9image")
                return ""
            case (_, "version"):
                return "arduino-cli  Version: 1.6.1\n"
            case (_, "core" | "lib", *_):
                return ""
        raise AssertionError(f"unexpected command: {cmd}")

    RELEASE = "https://github.com/arduino/arduino-cli/releases/download/v1.6.1"

    def download(self, url):
        # The release's real asset names (gh api repos/arduino/arduino-cli/releases/tags/v1.6.1).
        if url == f"{self.RELEASE}/1.6.1-checksums.txt":
            return f"{self.checksum}  arduino-cli_1.6.1_Linux_64bit.tar.gz\n".encode()
        if url == f"{self.RELEASE}/arduino-cli_1.6.1_Linux_64bit.tar.gz":
            return self.archive
        raise AssertionError(f"unexpected download: {url}")


def build(test: unittest.TestCase, branch: str = "main", world: FakeWorld | None = None) -> tuple[FakeWorld, Path]:
    world = world or FakeWorld()
    tmp = Path(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, tmp)
    with (mock.patch.object(builder, "run", side_effect=world.run),
          mock.patch.object(builder, "download", side_effect=world.download),
          mock.patch.object(builder.platform, "machine", return_value="x86_64")):
        builder.build(branch, tmp / "work", tmp / "out")
    return world, tmp / "out"


class Branch(unittest.TestCase):
    def test_empty_is_main(self):
        self.assertEqual(builder.branch({}), "main")
        self.assertEqual(builder.branch({"BRANCH": "  "}), "main")
        self.assertEqual(builder.branch({"BRANCH": "bubble/first-light"}), "bubble/first-light")

    def test_anything_that_isnt_a_plain_branch_is_refused(self):
        for name in ("-x", "main; id", "$(id)", "a b", "../x", "a..b", "ma\nin"):
            with self.subTest(name=name), self.assertRaises(builder.BuildError):
                builder.branch({"BRANCH": name})


class Recipe(unittest.TestCase):
    def test_the_bubbles_recipe(self):
        recipe = builder.recipe(RECIPE)
        self.assertEqual(recipe.core, "esp32:esp32@3.3.10")
        self.assertEqual(recipe.waveshare_commit, WAVESHARE_COMMIT)
        self.assertEqual(recipe.libraries, ("ArduinoJson@7.4.3",))

    def test_odd_values_are_refused(self):
        for old, new in (("1.6.1", "latest"), ("esp32:esp32@3.3.10", "esp32:esp32"),
                         (WAVESHARE_COMMIT, "main"), ("examples/arduino/libraries", "../../etc"),
                         ("ArduinoJson@7.4.3", "ArduinoJson"), ("https://espressif", "http://espressif"),
                         ("CPUFreq=160", "CPUFreq=160 --x")):
            with self.subTest(new=new), self.assertRaises(builder.BuildError):
                builder.recipe(RECIPE.replace(old, new))

    def test_a_recipe_without_its_sections_is_refused(self):
        for text in ("", "- a list", "arduino_cli: 1.6.1\n"):
            with self.subTest(text=text), self.assertRaises(builder.BuildError):
                builder.recipe(text)


class Build(unittest.TestCase):
    def test_a_branch_builds_against_waveshares_libraries(self):
        world, out = build(self, "bubble/first-light")
        fetches = [call for call in world.calls if call[:2] == ("git", "fetch")]
        self.assertEqual([call[-2:] for call in fetches],
                         [(builder.REPO, "bubble/first-light"),
                          ("https://github.com/waveshareteam/ESP32-C6-Touch-LCD-1.47", WAVESHARE_COMMIT)])
        core = next(call for call in world.calls if call[1:3] == ("core", "install"))
        self.assertEqual(core[3], "esp32:esp32@3.3.10")
        compile_call = next(call for call in world.calls if call[1] == "compile")
        self.assertIn("esp32:esp32:esp32c6:CDCOnBoot=cdc,FlashSize=4M,PartitionScheme=default,CPUFreq=160",
                      compile_call)
        self.assertTrue(compile_call[compile_call.index("--libraries") + 1].endswith(
            "waveshare/examples/arduino/libraries"))
        self.assertTrue(compile_call[-1].endswith("torgo/bubble"))
        compile_env = world.envs[world.calls.index(compile_call)]
        self.assertIn("/work/arduino/", compile_env["ARDUINO_DIRECTORIES_DATA"])

        image = out / "torgo-bubble.bin"
        self.assertEqual(image.read_bytes(), b"\xe9image")
        digest = hashlib.sha256(b"\xe9image").hexdigest()
        self.assertEqual((out / "SHA256SUMS").read_text(), f"{digest}  torgo-bubble.bin\n")
        info = (out / "BUILD-INFO.txt").read_text()
        self.assertIn("from bubble/first-light (https://github.com/operations-ivy/torgo/commit/abc1234def)", info)
        self.assertIn(WAVESHARE_COMMIT, info)

    def test_an_arduino_cli_that_doesnt_match_its_checksum_stops_the_build(self):
        world = FakeWorld(checksum="0" * 64)
        with self.assertRaisesRegex(builder.BuildError, "checksum"):
            build(self, world=world)
        self.assertFalse(any(call[1:2] == ("compile",) for call in world.calls))

    def test_a_branch_without_the_bubble_stops_the_build(self):
        world = FakeWorld(has_bubble=False)
        with self.assertRaisesRegex(builder.BuildError, "no bubble/build.yaml"):
            build(self, world=world)


if __name__ == "__main__":
    unittest.main()
