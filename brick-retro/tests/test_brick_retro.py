import dataclasses
import json
import os
import struct
import subprocess
import tempfile
import unittest
import zipfile
import zlib
from unittest import mock
from pathlib import Path

from brick_retro import __main__ as brick_main
from brick_retro import fetch, games, retro_metrics, store, thumbnails, videos
from brick_retro.pads import BTN_DPAD_DOWN, BTN_DPAD_UP, BTN_GAMEPAD, BTN_JOYSTICK, BTN_MODE, Launcher, Volume, is_pad


class PadTests(unittest.TestCase):
    def test_gamepads_and_joysticks_count_the_cabinet_does_not(self):
        self.assertTrue(is_pad("8BitDo SN30 Pro", {BTN_GAMEPAD, BTN_MODE}))
        self.assertTrue(is_pad("Some DInput pad", {BTN_JOYSTICK}))
        self.assertFalse(is_pad("gpio_keys", {BTN_GAMEPAD}))
        self.assertFalse(is_pad("vc4-hdmi-0", {BTN_GAMEPAD}))
        self.assertFalse(is_pad("8BitDo SN30 Pro IMU", set()))


class FakeRetroArch:
    def __init__(self):
        self.up, self.starts, self.stops, self.redials = False, 0, 0, 0

    def launcher(self, **kw):
        def start():
            self.up, self.starts = True, self.starts + 1

        def stop():
            self.up, self.stops = False, self.stops + 1

        def redial():
            self.redials += 1
        return Launcher(lambda: self.up, start, stop, redial, idle_exit_seconds=900, redial_seconds=30,
                        settle_seconds=3, **kw)


class LauncherTests(unittest.TestCase):
    def test_a_pad_connecting_opens_retroarch(self):
        ra = FakeRetroArch()
        launcher = ra.launcher()
        launcher.tick(set(), now=0)
        self.assertEqual(ra.starts, 0)
        launcher.tick({"/dev/input/event5"}, now=1)
        self.assertEqual(ra.starts, 0)  # udev is still setting it up
        launcher.tick({"/dev/input/event5"}, now=4)
        self.assertEqual(ra.starts, 1)
        launcher.tick({"/dev/input/event5"}, now=5)
        self.assertEqual(ra.starts, 1)

    def test_a_pad_that_drops_while_settling_starts_nothing(self):
        ra = FakeRetroArch()
        launcher = ra.launcher()
        launcher.tick({"p"}, now=0)
        launcher.tick(set(), now=1)
        launcher.tick(set(), now=5)
        self.assertEqual(ra.starts, 0)

    def test_a_pad_there_at_startup_does_not_but_home_does(self):
        ra = FakeRetroArch()
        launcher = ra.launcher(known={"/dev/input/event5"})
        launcher.tick({"/dev/input/event5"}, now=0)
        self.assertEqual(ra.starts, 0)
        launcher.tick({"/dev/input/event5"}, home=True, now=1)
        self.assertEqual(ra.starts, 1)

    def test_quitting_with_the_pad_on_stays_quit(self):
        ra = FakeRetroArch()
        launcher = ra.launcher()
        launcher.tick({"p"}, now=0)
        launcher.tick({"p"}, now=3)
        ra.up = False  # quit from the menu
        launcher.tick({"p"}, now=4)
        launcher.tick({"p"}, now=10)
        self.assertEqual(ra.starts, 1)

    def test_a_drop_redials_and_a_reconnect_keeps_the_game(self):
        ra = FakeRetroArch()
        launcher = ra.launcher()
        launcher.tick({"p"}, now=0)
        launcher.tick({"p"}, now=3)
        launcher.tick(set(), now=100)
        self.assertEqual(ra.redials, 1)
        launcher.tick(set(), now=110)
        self.assertEqual(ra.redials, 1)  # not more than every 30 s
        launcher.tick(set(), now=131)
        self.assertEqual(ra.redials, 2)
        launcher.tick({"p2"}, now=140)  # back (a new event node), mid-game
        self.assertEqual((ra.starts, ra.stops, ra.up), (1, 0, True))

    def test_closes_after_fifteen_minutes_without_a_pad(self):
        ra = FakeRetroArch()
        launcher = ra.launcher()
        launcher.tick({"p"}, now=0)
        launcher.tick({"p"}, now=3)
        launcher.tick(set(), now=10)
        launcher.tick(set(), now=10 + 899)
        self.assertTrue(ra.up)
        launcher.tick(set(), now=10 + 900)
        self.assertEqual((ra.up, ra.stops), (False, 1))

    def test_a_video_outlasts_the_pad_sleeping(self):
        ra = FakeRetroArch()
        launcher = ra.launcher(watching=lambda: True, video_exit_seconds=4 * 3600)
        launcher.tick({"p"}, now=0)
        launcher.tick({"p"}, now=3)
        launcher.tick(set(), now=10)  # the pad sleeps mid-film
        launcher.tick(set(), now=10 + 3600)
        self.assertTrue(ra.up)
        launcher.tick(set(), now=10 + 4 * 3600)
        self.assertEqual((ra.up, ra.stops), (False, 1))

    def test_after_the_video_the_usual_fifteen_minutes(self):
        ra, watching = FakeRetroArch(), [True]
        launcher = ra.launcher(watching=lambda: watching[0])
        launcher.tick({"p"}, now=0)
        launcher.tick({"p"}, now=3)
        launcher.tick(set(), now=10)
        launcher.tick(set(), now=10 + 1000)
        self.assertTrue(ra.up)
        watching[0] = False  # back in the menu: the film closed
        launcher.tick(set(), now=10 + 1001)
        self.assertEqual(ra.stops, 1)


class VideoPlayingTests(unittest.TestCase):
    def test_a_file_on_the_share_open_in_retroarch(self):
        with tempfile.TemporaryDirectory() as d:
            mount, proc = Path(d, "movies"), Path(d, "proc")
            fds = proc / "42" / "fd"
            mount.mkdir()
            fds.mkdir(parents=True)
            (fds / "3").symlink_to(Path(d, "retroarch.log"))
            with mock.patch.object(brick_main, "retroarch_pids", return_value=["42"]):
                self.assertFalse(brick_main.video_playing(mount, proc))
                (fds / "4").symlink_to(mount / "480p" / "movies" / "Film.mp4")
                self.assertTrue(brick_main.video_playing(mount, proc))


class StuckTests(unittest.TestCase):
    def test_d_state_is_stuck(self):
        with tempfile.TemporaryDirectory() as d:
            proc = Path(d)
            (proc / "42").mkdir()
            stat = proc / "42" / "stat"
            with mock.patch.object(brick_main, "retroarch_pids", return_value=["42", "43"]):  # 43 quit
                stat.write_text("42 (retro arch) S 1 42 42 0 -1")
                self.assertFalse(brick_main.retroarch_stuck(proc))
                stat.write_text("42 (retro arch) D 1 42 42 0 -1")  # a space in the name
                self.assertTrue(brick_main.retroarch_stuck(proc))

    def test_only_a_minute_stuck_without_a_break_counts(self):
        watch = brick_main.StuckWatch(60)
        self.assertFalse(watch.tick(True, 0))
        self.assertFalse(watch.tick(True, 59))
        self.assertFalse(watch.tick(False, 60))  # the read came back
        self.assertFalse(watch.tick(True, 61))
        self.assertFalse(watch.tick(True, 120))
        self.assertTrue(watch.tick(True, 121))
        self.assertFalse(watch.tick(True, 122))  # killed: the next one gets its own minute
        self.assertTrue(watch.tick(True, 182))


class RedialTests(unittest.TestCase):
    def test_a_pad_that_doesnt_answer_doesnt_stop_the_rest(self):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd[-1])
            if cmd[-1] == "AA":
                raise subprocess.TimeoutExpired(cmd, 15)

        class Inline:
            def __init__(self, target, daemon):
                self.target = target

            def start(self):
                self.target()

        with (mock.patch.object(brick_main, "trusted_pads", return_value=["AA", "BB"]),
              mock.patch.object(brick_main.subprocess, "run", side_effect=run),
              mock.patch.object(brick_main.threading, "Thread", Inline)):
            brick_main.redial()
        self.assertEqual(calls, ["AA", "BB"])


class VolumeTests(unittest.TestCase):
    def setUp(self):
        self.steps = []
        self.volume = Volume(self.steps.append)

    def test_home_plus_dpad_steps_and_is_not_a_launch(self):
        self.assertFalse(self.volume.key(BTN_MODE, 1))
        self.volume.key(BTN_DPAD_UP, 1)
        self.volume.key(BTN_DPAD_UP, 0)
        self.volume.key(BTN_DPAD_DOWN, 1)
        self.volume.hat(-1)
        self.volume.hat(0)
        self.assertFalse(self.volume.key(BTN_MODE, 0))
        self.assertEqual(self.steps, [1, -1, 1])

    def test_holding_home_alone_is_a_close_once_not_a_launch(self):
        self.volume.key(BTN_MODE, 1, now=0)
        self.assertFalse(self.volume.held(2.9))
        self.assertTrue(self.volume.held(3.0))
        self.assertFalse(self.volume.held(4.0))
        self.assertFalse(self.volume.key(BTN_MODE, 0, now=4))

    def test_volume_presses_mean_holding_home_is_not_a_close(self):
        self.volume.key(BTN_MODE, 1, now=0)
        self.volume.key(BTN_DPAD_UP, 1, now=1)
        self.assertFalse(self.volume.held(5))

    def test_bare_home_is_a_launch_and_dpad_alone_does_nothing(self):
        self.volume.key(BTN_DPAD_UP, 1)
        self.volume.hat(1)
        self.volume.key(BTN_MODE, 1)
        self.assertTrue(self.volume.key(BTN_MODE, 0))
        self.assertEqual(self.steps, [])


class GamesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        roms = self.root / "roms"
        for rel in ("nes/B/Bomberman.nes", "nes/A/Adventure Island.NES", "nes/readme.txt",
                    "snes/Zelda.smc", "snes/Zelda.srm", "snes/Mario.sfc", "snes/nested/F-Zero.zip",
                    "gb/T/Tetris (World).zip", "gba/Metroid Fusion (USA).gba", "megadrive/S/Sonic.bin",
                    "psx/WipEout (USA).chd", "psx/wipeout_(v1.0).bin",
                    "psx/Final Fantasy VII (USA) (Disc 2).chd", "psx/Final Fantasy VII (USA) (Disc 1).chd",
                    "psx/Tekken 3 (Track 1).bin", "psx/Tekken 3 (Track 2).bin",
                    "psx/Ace Combat 3.bin", "psx/R4.ccd", "psx/R4.img", "psx/SaGa.ccd", "psx/SaGa.img.ecm",
                    "psx/Lost.cue", "psx/SCPH1001.BIN", "psx/GT2.ccd", "psx/GT2.img",
                    "dos/Commander Keen 4 Secret Of The Oracle (1991).zip", "dos/readme.txt"):
            (roms / rel).parent.mkdir(parents=True, exist_ok=True)
            (roms / rel).write_text("x")
        (roms / "psx/Tekken 3.cue").write_text(
            'FILE "Tekken 3 (Track 1).bin" BINARY\n  TRACK 01 MODE2/2352\n'
            'FILE "Tekken 3 (Track 2).bin" BINARY\n  TRACK 02 AUDIO\n')
        (roms / "psx/Lost.cue").write_text('FILE "Lost.bin" BINARY\n')
        (roms / "psx/GT2.cue").write_text('FILE "GT2.img" BINARY\n')
        self.roms = roms

    def write(self):
        return games.write_playlists(self.roms, self.root / "playlists", Path("/cores"), self.root / "m3u",
                                     self.root / "system")

    def items(self, name):
        return json.loads((self.root / "playlists" / f"{name}.lpl").read_text())["items"]

    def test_playlists_list_each_systems_games_by_name(self):
        counts = self.write()
        self.assertEqual(counts, {"nes": 2, "snes": 3, "gb": 1, "gbc": 0, "gba": 1, "megadrive": 1,
                                  "mastersystem": 0, "gamegear": 0, "pcengine": 0, "psx": 6, "segacd": 0,
                                  "sega32x": 0, "psp": 0,
                                  "Dreamcast": 0, "neogeo": 0, "dos": 1})
        dos = json.loads((self.root / "playlists/DOS.lpl").read_text())
        self.assertEqual([(i["label"], i["core_name"]) for i in dos["items"]],
                         [("Commander Keen 4 Secret Of The Oracle (1991)", "DOSBox-Pure")])
        nes = json.loads((self.root / "playlists/Nintendo - Nintendo Entertainment System.lpl").read_text())
        self.assertEqual([i["label"] for i in nes["items"]], ["Adventure Island", "Bomberman"])
        self.assertEqual(nes["default_core_path"], "/cores/nestopia_libretro.so")
        snes = self.items("Nintendo - Super Nintendo Entertainment System")
        self.assertEqual([i["label"] for i in snes], ["F-Zero", "Mario", "Zelda"])
        self.assertEqual(self.items("Sega - Mega Drive - Genesis")[0]["core_path"],
                         "/cores/genesis_plus_gx_libretro.so")

    def test_ps1_lists_each_game_once_and_playable(self):
        self.write()
        psx = self.items("Sony - PlayStation")
        # The .bin copy of WipEout hides behind its .chd; Tekken 3's tracks are
        # its cue sheet's; SaGa is still .ecm-packed and Lost's track is gone;
        # GT2's .cue and .ccd are one image; SCPH1001 is a BIOS.
        self.assertEqual([i["label"] for i in psx],
                         ["Ace Combat 3", "Final Fantasy VII", "GT2", "R4", "Tekken 3", "WipEout"])
        self.assertEqual(Path(psx[2]["path"]).suffix, ".cue")
        self.assertEqual(psx[0]["core_path"], games.PCSX_REARMED)
        ff7 = Path(psx[1]["path"])
        self.assertEqual(ff7, self.root / "m3u/psx/Final Fantasy VII (USA).m3u")
        self.assertEqual(ff7.read_text().splitlines(),
                         [str(self.roms / "psx/Final Fantasy VII (USA) (Disc 1).chd"),
                          str(self.roms / "psx/Final Fantasy VII (USA) (Disc 2).chd")])

    def test_a_disc_set_that_goes_away_takes_its_m3u_with_it(self):
        self.write()
        (self.roms / "psx/Final Fantasy VII (USA) (Disc 2).chd").unlink()
        self.write()
        self.assertEqual(list((self.root / "m3u/psx").iterdir()), [])
        self.assertIn("Final Fantasy VII (Disc 1)", [i["label"] for i in self.items("Sony - PlayStation")])

    def test_sega_cd_32x_psp_and_dreamcast(self):
        for rel in ("segacd/Sonic CD (USA).chd", "sega32x/Doom 32X (JU) [!].32x",
                    "sega32x/Metal Head 32X (JU) [!].bin", "sega32x/languages/template/makefile",
                    "psp/Wipeout Pure (USA).iso", "psp/SLUS00664/EBOOT.PBP",
                    "psp/Crisis_Core_Final_Fantasy_VII_USA_READNFO_PSP-Googlecus.iso",
                    "psp/Breath.of.Fire.III.EUR.PSP-PGS.iso", "psp/Metal_Gear_Acid_2_USA_PSP-ARTiSAN.iso",
                    "Dreamcast/Shenmue (USA) (Disc 1).chd", "Dreamcast/Shenmue (USA) (Disc 2).chd",
                    "Dreamcast/Soulcalibur (USA).chd"):
            (self.roms / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.roms / rel).write_text("x")
        (self.root / "playlists").mkdir()
        (self.root / "playlists/Sega - Dreamcast.lpl").write_text("{}")  # from before Dreamcast went off
        counts = self.write()
        # Dreamcast is off and Metal Gear Acid 2 hidden (the user, 2026-12-04: too slow on the Pi 4).
        self.assertEqual([counts[s] for s in ("segacd", "sega32x", "psp", "Dreamcast")], [1, 2, 3, 0])
        self.assertFalse((self.root / "playlists/Sega - Dreamcast.lpl").exists())
        self.assertEqual(self.items("Sega - Mega-CD - Sega CD")[0]["core_path"], games.PICODRIVE)
        self.assertEqual([i["label"] for i in self.items("Sega - 32X")], ["Doom", "Metal Head"])
        self.assertEqual(self.items("Sega - 32X")[0]["core_path"], games.PICODRIVE)
        # The PlayStation game converted for the PSP isn't a PSP game.
        self.assertEqual([i["label"] for i in self.items("Sony - PlayStation Portable")],
                         ["Breath of Fire III", "Crisis Core Final Fantasy VII", "Wipeout Pure"])
        # Dreamcast's discs are still read right, for when it comes back (streamed).
        dreamcast = next(s for s in games.SYSTEMS if s.folder == "Dreamcast")
        self.assertTrue(dreamcast.off)
        dc = games.games(dreamcast, self.roms, self.root / "m3u")
        self.assertEqual([label for _, label in dc], ["Shenmue", "Soulcalibur"])
        self.assertEqual(dc[0][0], self.root / "m3u/Dreamcast/Shenmue (USA).m3u")

    def test_neo_geo_lists_the_games_the_core_will_start_once_its_bios_is_there(self):
        def crc(data):
            return f"{zlib.crc32(data):08x}"

        def rom(name, data):
            return f'<rom name="{name}" crc="{crc(data)}"/>'

        def game(rel, files):
            (self.roms / rel).parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(self.roms / rel, "w") as z:
                for name, data in files.items():
                    z.writestr(name, data)

        # The core's list: one BIOS ROM (never needed in a game's zip), each
        # game's own ROMs. joyjoy's zip is an older dump (another m1 ROM).
        dat = self.root / "neogeo.dat"
        dat.write_text(f"""<?xml version="1.0"?><datafile>
            <game isbios="yes" name="neogeo"><description>Neo Geo</description>{rom("sm1.sm1", b"bios")}</game>
            <game name="mslug" romof="neogeo"><description>Metal Slug - Super Vehicle-001</description>
                {rom("201-p1.p1", b"ms")}{rom("sm1.sm1", b"bios")}</game>
            <game name="kof98" romof="neogeo"><description>The King of Fighters '98 - The Slugfest / King of
                Fighters '98 - Dream Match Never Ends (NGM-2420)</description>{rom("242-p1.p1", b"k98")}</game>
            <game name="kof98k" cloneof="kof98" romof="kof98"><description>KOF 98 (Korean board)</description>
                {rom("242-p1.p1", b"k98")}{rom("242-kp1.p1", b"k98k")}</game>
            <game name="joyjoy" romof="neogeo"><description>Puzzled / Joy Joy Kid (NGM-021 ~ NGH-021)</description>
                {rom("021-p1.p1", b"jj")}{rom("021-m1.m1", b"jj m1")}</game>
            <game name="kof97pls" cloneof="kof97" romof="kof97"><description>KOF '97 Plus (bootleg)</description>
                {rom("pls-p1.p1", b"k97p")}</game>
            </datafile>""")
        game("neogeo/roms/M/mslug.zip", {"201-p1.p1": b"ms"})
        game("neogeo/roms/K/kof98.zip", {"242-p1.p1": b"k98"})
        game("neogeo/roms/K/kof98k.zip", {"242-kp1.p1": b"k98k"})  # its parent's ROMs from kof98.zip
        game("neogeo/roms/J/joyjoy.zip", {"021-p1.p1": b"jj", "021-m1.m1": b"old m1"})
        game("neogeo/roms/K/kof97pls.zip", {"pls-p1.p1": b"k97p"})
        game("neogeo/roms/N/neogeo.zip", {"sm1.sm1": b"bios"})
        game("neogeo/NeoRAGEx5.0.zip", {"x": b"x"})
        neogeo = next(s for s in games.SYSTEMS if s.folder == "neogeo")
        with mock.patch.object(games, "SYSTEMS", (dataclasses.replace(neogeo, arcade_dat=str(dat)),)):
            self.assertEqual(self.write(), {"neogeo": 0})  # no BIOS yet
            self.assertFalse((self.root / "playlists/SNK - Neo Geo.lpl").exists())
            (self.root / "system").mkdir()
            (self.root / "system/neogeo.zip").write_text("x")
            self.assertEqual(self.write(), {"neogeo": 3})
        # kof98k's parent is listed; kof97pls's isn't there, so it stands in;
        # joyjoy's old dump wouldn't start.
        self.assertEqual([(Path(i["path"]).name, i["label"]) for i in self.items("SNK - Neo Geo")],
                         [("kof97pls.zip", "KOF '97 Plus (bootleg)"), ("mslug.zip", "Metal Slug - Super Vehicle-001"),
                          ("kof98.zip", "The King of Fighters '98 - The Slugfest")])

    def test_systems_without_games_get_no_playlist(self):
        self.write()
        self.assertFalse((self.root / "playlists/Nintendo - Game Boy Color.lpl").exists())
        counts = games.write_playlists(self.root / "nothing", self.root / "playlists", Path("/cores"),
                                       self.root / "m3u", self.root / "system")
        self.assertEqual(set(counts.values()), {0})
        self.assertEqual(list((self.root / "playlists").iterdir()), [])

    def test_old_saves_are_imported_once_never_over_a_newer_one(self):
        saves = self.root / "saves"
        self.assertEqual(games.import_saves(self.roms, saves), ["Zelda.srm"])
        (saves / "Zelda.srm").write_text("played on brick9000")
        self.assertEqual(games.import_saves(self.roms, saves), [])
        self.assertEqual((saves / "Zelda.srm").read_text(), "played on brick9000")


def pbp(path: Path, title: str, data: bytes) -> None:
    """A minimal EBOOT.PBP: a PARAM.SFO with TITLE, and DATA.PSAR starting with data."""
    key, value = b"TITLE\0", title.encode() + b"\0"
    keys_at, data_at = 20 + 16, 20 + 16 + len(key)
    sfo = (b"\0PSF" + struct.pack("<I3I", 0x101, keys_at, data_at, 1)
           + struct.pack("<HHIII", 0, 0x0204, len(value), len(value), 0) + key + value)
    sfo_at = 40
    psar_at = sfo_at + len(sfo)
    offsets = [sfo_at] + [psar_at] * 7  # icon0..data.psp empty, then DATA.PSAR
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\0PBP" + struct.pack("<I", 0x10000) + struct.pack("<8I", *offsets) + sfo + data)


class EbootTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.eboots, self.roms = self.root / "eboots", self.root / "roms"
        pbp(self.eboots / "SLUS00330/EBOOT.PBP", "Mortal Kombat Trilogy", b"PSISOIMG0000")
        pbp(self.eboots / "NPUJ00594/EBOOT.PBP", "Final: Fantasy?", b"PSTITLEIMG00")
        pbp(self.eboots / "Homebrew/EBOOT.PBP", "A PSP game", b"\x7fELF")

    def test_title_comes_from_the_pbp(self):
        self.assertEqual(games.pbp_title(self.eboots / "SLUS00330/EBOOT.PBP"), "Mortal Kombat Trilogy")

    def test_only_playstation_eboots_count(self):
        for folder, ps1 in (("SLUS00330", True), ("NPUJ00594", True), ("Homebrew", False)):  # one disc, several, a PSP game
            with self.subTest(folder):
                self.assertEqual(games.is_ps1_eboot(self.eboots / folder / "EBOOT.PBP"), ps1)

    def test_sonys_encrypted_eboots_are_left_out(self):
        # PS1 Classics bought on PSN: PGD-encrypted where a disc's header (one
        # disc) or the disc table (several) would be. The core can't read them.
        pbp(self.eboots / "NPUH10001/EBOOT.PBP", "CHRONO TRIGGER®",
            b"PSISOIMG0000".ljust(0x400, b"\0") + b"\0PGD")
        pbp(self.eboots / "NPUJ00002/EBOOT.PBP", "Xenogears®",
            b"PSTITLEIMG000000".ljust(0x200, b"\0") + b"\0PGD")
        pbp(self.eboots / "SLUS00664/EBOOT.PBP", "Xenogears",
            b"PSTITLEIMG000000".ljust(0x200, b"\0") + struct.pack("<I", 0x400))
        for folder, ps1 in (("NPUH10001", False), ("NPUJ00002", False), ("SLUS00664", True)):
            with self.subTest(folder):
                self.assertEqual(games.is_ps1_eboot(self.eboots / folder / "EBOOT.PBP"), ps1)
        names = [p.name for p in games.link_eboots(self.eboots, self.roms)]
        self.assertIn("Xenogears.pbp", names)
        self.assertNotIn("CHRONO TRIGGER®.pbp", names)
        self.assertNotIn("Xenogears®.pbp", names)

    def test_junk_and_truncated_files_are_not_eboots(self):
        junk, short = self.root / "junk.pbp", self.root / "short.pbp"
        junk.write_bytes(b"not a pbp")
        short.write_bytes(b"\0PBP" + b"\0" * 10)  # cut off inside the header
        for path in (junk, short):
            with self.subTest(path.name):
                self.assertEqual(games.pbp_title(path), "")
                self.assertFalse(games.is_ps1_eboot(path))

    def test_games_with_the_same_title_get_numbered(self):
        pbp(self.eboots / "SLUS00331/EBOOT.PBP", "Mortal Kombat Trilogy", b"PSISOIMG0000")
        pbp(self.eboots / "SLUS00332/EBOOT.PBP", "Mortal Kombat Trilogy", b"PSISOIMG0000")
        names = sorted(p.name for p in games.link_eboots(self.eboots, self.roms))
        self.assertEqual([n for n in names if n.startswith("Mortal")],
                         ["Mortal Kombat Trilogy (2).pbp", "Mortal Kombat Trilogy (3).pbp", "Mortal Kombat Trilogy.pbp"])

    def test_ps1_eboots_are_linked_into_the_psx_list_under_their_titles(self):
        links = games.link_eboots(self.eboots, self.roms)
        names = sorted(p.name for p in links)
        self.assertEqual(names, ["Final Fantasy.pbp", "Mortal Kombat Trilogy.pbp"])  # no PSP game
        link = self.roms / "psx/psp-eboots/Mortal Kombat Trilogy.pbp"
        self.assertTrue(link.samefile(self.eboots / "SLUS00330/EBOOT.PBP"))  # a hard link: no copy
        counts = games.write_playlists(self.roms, self.root / "pl", Path("/cores"), self.root / "m3u",
                                       self.root / "system")
        self.assertEqual(counts["psx"], 2)
        self.assertEqual(counts["psp"], 0)

    def test_links_follow_the_mirror(self):
        games.link_eboots(self.eboots, self.roms)
        (self.eboots / "SLUS00330/EBOOT.PBP").unlink()
        games.link_eboots(self.eboots, self.roms)
        self.assertFalse((self.roms / "psx/psp-eboots/Mortal Kombat Trilogy.pbp").exists())
        # rsync replaces a changed file with a new one: the link is remade, not left stale.
        pbp(self.eboots / "NPUJ00594/EBOOT.PBP", "Final: Fantasy?", b"PSTITLEIMG01")
        games.link_eboots(self.eboots, self.roms)
        self.assertTrue((self.roms / "psx/psp-eboots/Final Fantasy.pbp").samefile(self.eboots / "NPUJ00594/EBOOT.PBP"))

    def test_no_mirror_yet_is_no_links(self):
        self.assertEqual(games.link_eboots(self.root / "none", self.roms), [])


class GameGearAndPCEngineTests(unittest.TestCase):
    def test_hucards_and_cd_games_share_the_pc_engine_list(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        roms = root / "roms"
        for rel in ("pcengine/Blazing Lazers (USA).pce", "pcengine/Ys I & II (Track 01).bin",
                    "pcengine/Ys I & II (Track 02).bin", "pcengine/stray.bin",
                    "gamegear/0_9/5 in 1 Funpak.zip", "gamegear/S/Sonic (W).gg", "gamegear/S/Sonic.bmp"):
            (roms / rel).parent.mkdir(parents=True, exist_ok=True)
            (roms / rel).write_text("x")
        (roms / "pcengine/Ys I & II.cue").write_text(
            'FILE "Ys I & II (Track 01).bin" BINARY\nFILE "Ys I & II (Track 02).bin" BINARY\n')
        counts = games.write_playlists(roms, root / "pl", Path("/cores"), root / "m3u", root / "system")
        self.assertEqual((counts["pcengine"], counts["gamegear"]), (2, 2))  # tracks and strays aren't games
        pce = json.loads((root / "pl/NEC - PC Engine - TurboGrafx 16.lpl").read_text())
        self.assertEqual([i["label"] for i in pce["items"]], ["Blazing Lazers", "Ys I & II"])
        self.assertTrue(pce["default_core_path"].endswith("beetle_pce_fast_libretro.so"))


class LookTest(unittest.TestCase):
    """The CRT shader for every core, and PS1 at twice its resolution."""

    ROOT = Path(__file__).resolve().parents[2] / "brick9000" / "retroarch"

    def test_every_core_gets_the_crt_shader_unless_turned_off(self):
        from brick_retro import __main__ as main
        cmd = main.retroarch_command()
        self.assertEqual(cmd[:3], ["retroarch", "--appendconfig", main.APPEND_CONFIG])
        self.assertEqual(cmd[3], "--set-shader")
        preset = Path(cmd[4])
        self.assertTrue(preset.is_file(), preset)
        # The preset's shader path is relative to the preset.
        shader0 = [l for l in preset.read_text().splitlines() if l.startswith("shader0")][0]
        self.assertTrue((preset.parent / shader0.split('"')[1]).is_file())
        self.assertNotIn("--set-shader", main.retroarch_command(shader=""))

    def test_shaders_are_on_and_ps1_renders_at_twice_its_resolution(self):
        cfg = (self.ROOT / "retroarch.cfg").read_text()
        self.assertIn('video_shader_enable = "true"', cfg)
        self.assertIn('core_options_path = "~/.config/retroarch/brick-core-options.cfg"', cfg)
        self.assertIn('pcsx_rearmed_neon_enhancement_enable = "enabled"', (self.ROOT / "core-options.cfg").read_text())



class MetricsTests(unittest.TestCase):
    def test_written_only_when_something_changed(self):
        with tempfile.TemporaryDirectory() as d:
            path = f"{d}/brick-retro.prom"
            retro_metrics.PADS.set(1)
            retro_metrics.flush(path)
            self.assertIn("brick_retro_pads_connected 1", Path(path).read_text())
            Path(path).unlink()
            retro_metrics.flush(path)
            self.assertFalse(Path(path).exists())  # nothing changed, nothing written
            retro_metrics.PADS.set(2)
            retro_metrics.flush(path)
            self.assertIn("brick_retro_pads_connected 2", Path(path).read_text())

    def test_no_textfile_directory_no_error(self):
        retro_metrics.PADS.set(3)
        retro_metrics.flush("/nonexistent/brick-retro.prom")

    def test_games_per_system(self):
        text = retro_metrics.games_text({"nes": 12, "psx": 0})
        self.assertIn('brick_retro_games{system="nes"} 12', text)
        self.assertIn('brick_retro_games{system="psx"} 0', text)


class ThumbnailTests(unittest.TestCase):
    SERVER = ["7th Saga, The (USA)", "ActRaiser (Europe)", "ActRaiser (USA)", "ActRaiser (Japan) (Virtual Console)",
              "Mario _ Wario (Japan)", "Zelda (USA) (Beta)", "Zelda (Europe)",
              "Kirby _ The Amazing Mirror (USA)"]

    def by_key(self):
        return thumbnails.Index(self.SERVER)

    def test_goodtools_and_bare_names_match_no_intro(self):
        b = self.by_key()
        self.assertEqual(thumbnails.best("7th Saga, The (U) [!]", b), "7th Saga, The (USA)")
        self.assertEqual(thumbnails.best("ActRaiser", b), "ActRaiser (USA)")
        self.assertEqual(thumbnails.best("ActRaiser (E)", b), "ActRaiser (Europe)")
        self.assertEqual(thumbnails.best("Mario and Wario", b), "Mario _ Wario (Japan)")
        self.assertEqual(thumbnails.best("Kirby & The Amazing Mirror (USA)", b), "Kirby _ The Amazing Mirror (USA)")
        self.assertEqual(thumbnails.best("Zelda (U)", b), "Zelda (Europe)")  # a release over a beta
        self.assertIsNone(thumbnails.best("Not On The Server", b))

    def test_the_fallbacks(self):
        b = thumbnails.Index(["Nightmare on Elm Street, A (USA)", "Mega Man 7 (USA)",
                              "Adventure Island II - Aliens in Paradise (USA, Europe)",
                              "Super Mario Advance 2 - Super Mario World (USA)", "Aladdin (USA)",
                              "Bugs Bunny Crazy Castle, The (USA)", "Bugs Bunny Crazy Castle II, The (USA)",
                              "Street Fighter II (USA)"])
        self.assertEqual(thumbnails.best("A Nightmare on Elm Street", b), "Nightmare on Elm Street, A (USA)")
        self.assertEqual(thumbnails.best("Mega Man VII (U)", b), "Mega Man 7 (USA)")
        self.assertEqual(thumbnails.best("Adventure Island II (UE) [!]", b),
                         "Adventure Island II - Aliens in Paradise (USA, Europe)")
        self.assertEqual(thumbnails.best("super_mario_advance_2", b), "Super Mario Advance 2 - Super Mario World (USA)")
        self.assertEqual(thumbnails.best("Disney's Aladdin", b), "Aladdin (USA)")
        self.assertEqual(thumbnails.best("Street Fighter II - The World Warrior", b), "Street Fighter II (USA)")
        self.assertIsNone(thumbnails.best("Bugs Bunny", b))  # two games start like that: no guess

    def test_longer_names_of_one_game_are_one_game(self):
        b = thumbnails.Index(["Super Mario Advance 2 - Super Mario World (USA, Australia)",
                              "Super Mario Advance 2 - Super Mario World + Mario Brothers (Japan)"])
        self.assertEqual(thumbnails.best("super_mario_advance_2", b),
                         "Super Mario Advance 2 - Super Mario World (USA, Australia)")

    def test_no_guess_across_numbers_short_names_or_two_subtitles(self):
        b = thumbnails.Index(["Super Mario Advance (USA)", "NHL Hockey 95 (USA)", "ReBoot (USA)",
                              "Battle Tank 2000 (Hack)", "Spider-Man _ Venom - Maximum Carnage (World)",
                              "Daedalian Opus (USA)"])
        for name in ("super_mario_advance_2", "NHL Hockey '96 (U)", "EBOOT", "Battle Tank",
                     "Spider-Man and Venom - Separation Anxiety"):
            self.assertIsNone(thumbnails.best(name, b), name)
        self.assertEqual(thumbnails.best("Daedalean Opus (U)", b), "Daedalian Opus (USA)")  # a typo is fine

    def test_32x_and_neo_geo_are_matched_by_clean_names(self):
        d = Path(tempfile.mkdtemp())
        (d / "Sega - 32X.lpl").write_text(json.dumps({"items": [
            {"path": "/r/sega32x/Doom 32X (JU) [!].32x", "label": "Doom"}]}))
        (d / "SNK - Neo Geo.lpl").write_text(json.dumps({"items": [
            {"path": "/r/neogeo/roms/M/mslug.zip", "label": "Metal Slug - Super Vehicle-001"}]}))
        self.assertEqual(thumbnails.playlist_games(d / "Sega - 32X.lpl"), {"Doom": "Doom (JU) [!]"})
        self.assertEqual(thumbnails.playlist_games(d / "SNK - Neo Geo.lpl"),
                         {"Metal Slug - Super Vehicle-001": "Metal Slug - Super Vehicle-001"})
        b = thumbnails.Index(["Doom (Japan, USA)", "Metal Slug - Super Vehicle-001 (World)"])
        self.assertEqual(thumbnails.best("Doom (JU) [!]", b), "Doom (Japan, USA)")
        self.assertEqual(thumbnails.best("Metal Slug - Super Vehicle-001", b), "Metal Slug - Super Vehicle-001 (World)")

    def test_file_name_like_retroarch(self):
        self.assertEqual(thumbnails.file_name("Mario & Wario: Go?"), "Mario _ Wario_ Go_.png")

    def test_sync_fetches_missing_only_and_remembers_misses(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "pl").mkdir()
            items = [{"label": "ActRaiser", "path": "/r/ActRaiser.smc"}, {"label": "ActRaiser", "path": "/r/M/ActRaiser.smc"},
                     {"label": "Nope", "path": "/r/Nope.smc"}]
            (d / "pl" / "Nintendo - Super Nintendo Entertainment System.lpl").write_text(json.dumps({"items": items}))
            fetched, listed = [], []

            def index_fn(system, kind):
                listed.append(kind)
                return self.SERVER

            def fetch_fn(system, kind, name, target, limiter):
                fetched.append((kind, name))
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"png")

            counts = thumbnails.sync(d / "pl", d / "th", d / "state.json", now=1000, index_fn=index_fn, fetch_fn=fetch_fn)
            self.assertEqual(sorted(fetched), sorted((k, "ActRaiser (USA)") for k in thumbnails.KINDS))
            snes = counts["Nintendo - Super Nintendo Entertainment System"]
            self.assertEqual((snes["games"], snes["Named_Boxarts"]), (2, 1))
            fetched.clear()
            listed.clear()
            thumbnails.sync(d / "pl", d / "th", d / "state.json", now=2000, index_fn=index_fn, fetch_fn=fetch_fn)
            self.assertEqual((fetched, listed), ([], []))  # nothing missing, the miss remembered: no server calls
            thumbnails.sync(d / "pl", d / "th", d / "state.json", now=1000 + 31 * 86400, index_fn=index_fn, fetch_fn=fetch_fn)
            self.assertEqual(len(listed), 3)  # the miss expired: asked again

    def test_offline_records_no_misses(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "pl").mkdir()
            (d / "pl" / "X.lpl").write_text(json.dumps({"items": [{"label": "A"}]}))

            def down(system, kind):
                raise OSError("offline")

            thumbnails.sync(d / "pl", d / "th", d / "state.json", index_fn=down)
            self.assertEqual(json.loads((d / "state.json").read_text())["misses"], {})

    def test_thumbnail_metrics(self):
        text = retro_metrics.thumbnails_text({"X": {"games": 3, "Named_Boxarts": 2}})
        self.assertIn('brick_retro_thumbnails{system="X",kind="Named_Boxarts"} 2', text)
        self.assertIn('brick_retro_playlist_games{system="X"} 3', text)

    def test_one_entry_per_name_across_folders(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "roms"
            for rel in ("snes/Mario.smc", "snes/M/Mario.smc", "snes/Zelda.sfc"):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_bytes(b"x")
            snes = next(s for s in games.SYSTEMS if s.folder == "snes")
            got = games.games(snes, root, Path(d) / "m3u")
        self.assertEqual([label for _, label in got], ["Mario", "Zelda"])
        self.assertEqual(got[0][0], root / "snes/Mario.smc")


def png_pixels(png: bytes) -> bytes:
    idat, pos = b"", 8
    while pos < len(png):
        n, kind = struct.unpack(">I4s", png[pos:pos + 8])
        if kind == b"IDAT":
            idat += png[pos + 8:pos + 8 + n]
        pos += 12 + n
    return zlib.decompress(idat)


class WallpaperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
        import wallpaper
        cls.wallpaper = wallpaper

    def test_committed_wallpaper_matches_the_generator(self):
        """Rerun brick-retro/tools/wallpaper.py after changing it."""
        wp = self.wallpaper
        self.assertEqual(png_pixels(wp.OUT.read_bytes()), png_pixels(wp.image()))

    def test_committed_console_wallpapers_match_the_generator(self):
        """Rerun brick-retro/tools/wallpaper.py after changing it."""
        wp = self.wallpaper
        for playlist in wp.CONSOLES:
            with self.subTest(playlist=playlist):
                self.assertEqual(png_pixels(wp.console_path(playlist).read_bytes()),
                                 png_pixels(wp.image(playlist)))
        self.assertEqual({p.stem for p in wp.CONSOLE_DIR.glob("*.png")}, set(wp.CONSOLES))

    def test_every_playlist_has_a_console_wallpaper(self):
        playlists = {s.playlist for s in games.SYSTEMS} | {videos.MOVIES, videos.TV}
        self.assertEqual(playlists - set(self.wallpaper.CONSOLES), set())

    def test_every_console_name_can_be_drawn(self):
        for name, _ in self.wallpaper.CONSOLES.values():
            self.assertEqual(set(name) - set(self.wallpaper.GLYPHS), set(), name)

    def test_retroarch_config_names_the_wallpapers(self):
        cfg = (Path(__file__).resolve().parents[2] / "brick9000/retroarch/retroarch.cfg").read_text()
        self.assertIn('menu_wallpaper = "~/brick-cicd-config/brick9000/retroarch/wallpaper.png"', cfg)
        self.assertIn('menu_dynamic_wallpaper_enable = "true"', cfg)
        self.assertIn('dynamic_wallpapers_directory = "~/brick-cicd-config/brick9000/retroarch/wallpapers"', cfg)

    def test_the_menu_font_is_the_boards_and_vendored_with_its_licence(self):
        repo = Path(__file__).resolve().parents[2]
        cfg = (repo / "brick9000/retroarch/retroarch.cfg").read_text()
        self.assertIn('xmb_font = "~/brick-cicd-config/brick9000/retroarch/fonts/VT323-Regular.ttf"', cfg)
        ttf_magic = b"\x00\x01\x00\x00"  # a TrueType font's first four bytes (sfnt version 1.0)
        self.assertEqual((repo / "brick9000/retroarch/fonts/VT323-Regular.ttf").read_bytes()[:4], ttf_magic)
        self.assertIn("SIL Open Font License", (repo / "brick9000/retroarch/fonts/LICENSE-vt323").read_text())


class LabelTests(unittest.TestCase):
    def test_tags_that_say_nothing_go(self):
        for stem, want in [("7th Saga, The (U) [!]", "7th Saga, The"),
                           ("Mickey Mouse - Fantasia (U) (REV 00) [!]", "Mickey Mouse - Fantasia"),
                           ("Gauntlet 4 (UE) (Sep 1993)", "Gauntlet 4"),
                           ("Zelda (USA, Europe) (En,Fr,De)", "Zelda"),
                           ("Gran Turismo 2 - Arcade Mode [NTSC-U] [SCUS-94455]", "Gran Turismo 2 - Arcade Mode"),
                           ("Adventures of Lolo III , The", "Adventures of Lolo III, The"),
                           ("LOZ_minish_cap", "LOZ minish cap")]:
            self.assertEqual(games.label(stem), want, stem)

    def test_tags_that_say_something_stay(self):
        for stem, want in [("Bare Knuckle II (Beta)", "Bare Knuckle II (Beta)"),
                           ("Metal Gear Solid (USA) (Disc 1)", "Metal Gear Solid (Disc 1)"),
                           ("2nd Space (Sachen 4-in-1 Vol. 6) (Unl) [!]", "2nd Space (Sachen 4-in-1 Vol. 6)"),
                           ("Front Mission - Gun Hazard (J) [T+Eng1.01_AGTP]", "Front Mission - Gun Hazard (Translated)"),
                           ("Air Busters (U) [h1]", "Air Busters (Hack)")]:
            self.assertEqual(games.label(stem), want, stem)

    def test_two_versions_keep_their_region(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "roms"
            for name in ("ActRaiser (U) [!].smc", "ActRaiser (E).smc", "Zelda (U) [!].smc", "Zelda (U) [a1].smc"):
                (root / "snes").mkdir(parents=True, exist_ok=True)
                (root / "snes" / name).write_bytes(b"x")
            snes = next(s for s in games.SYSTEMS if s.folder == "snes")
            labels = sorted(lb for _, lb in games.games(snes, root, Path(d) / "m3u"))
        self.assertEqual(labels, ["ActRaiser (E)", "ActRaiser (U)", "Zelda (U) [!]", "Zelda (U) [a1]"])

    def test_old_thumbnails_are_renamed_not_fetched_again(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "pl").mkdir()
            items = [{"label": "7th Saga, The", "path": "/r/7th Saga, The (U) [!].smc"}]
            (d / "pl" / "S.lpl").write_text(json.dumps({"items": items}))
            for kind in thumbnails.KINDS:
                (d / "th" / "S" / kind).mkdir(parents=True)
                (d / "th" / "S" / kind / "7th Saga, The (U) [!].png").write_bytes(b"png")
            counts = thumbnails.sync(d / "pl", d / "th", d / "state.json",
                                     index_fn=lambda *a: self.fail("asked the server"))
            self.assertEqual(counts["S"]["Named_Boxarts"], 1)
            self.assertTrue((d / "th" / "S" / "Named_Boxarts" / "7th Saga, The.png").is_file())


class VideosTests(unittest.TestCase):
    """brick9000's Movies and TV playlists, from presto's manifest (videos.py)."""

    MANIFEST = {"files": [
        {"share": "movies", "path": "480p/tv/Kite/Kite - 02.mp4", "bytes": 1},
        {"share": "movies", "path": "480p/movies/Akira (1988).mp4", "bytes": 1},
        {"share": "movies", "path": "480p/tv/Samurai Pizza Cats/Samurai Pizza Cats - 01.mp4", "bytes": 1},
        {"share": "movies", "path": "480p/tv/Kite/Kite - 01.mp4", "bytes": 1},
        {"share": "movies", "path": "480p/tv/Robotech/Season 1/Episode 3.mp4", "bytes": 1},
        {"share": "music", "path": "library/a.mp3", "bytes": 1},
        {"share": "movies", "path": "480p/odd.mp4", "bytes": 1},
    ]}

    def test_labels(self):
        self.assertEqual(videos.entry("480p/movies/Akira (1988).mp4"), ("Movies", "Akira (1988)"))
        self.assertEqual(videos.entry("480p/tv/Kite/Kite - 01.mp4"), ("TV", "Kite - 01"))
        self.assertEqual(videos.entry("480p/tv/Robotech/Season 1/Episode 3.mp4"), ("TV", "Robotech - Episode 3"))
        self.assertIsNone(videos.entry("480p/odd.mp4"))
        self.assertIsNone(videos.entry("480p/tv/loose.mp4"))

    def test_playlists_play_off_the_sd_card_in_retroarchs_player(self):
        docs = videos.playlists(self.MANIFEST, Path("/home/zaphod/videos"))
        self.assertEqual(set(docs), {"Movies", "TV"})
        [movie] = docs["Movies"]["items"]
        self.assertEqual(movie, {"path": "/home/zaphod/videos/480p/movies/Akira (1988).mp4", "label": "Akira (1988)",
                                 "core_path": "builtin", "core_name": "ffmpeg", "crc32": "DETECT",
                                 "db_name": "Movies.lpl"})
        # Each show's episodes in order, and RetroArch told not to re-sort them.
        self.assertEqual([i["label"] for i in docs["TV"]["items"]],
                         ["Kite - 01", "Kite - 02", "Robotech - Episode 3", "Samurai Pizza Cats - 01"])
        self.assertEqual(docs["TV"]["sort_mode"], videos.SORT_OFF)

    def test_write_replaces_and_drops_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "Movies.lpl").write_text("old")
            one = {"files": [{"share": "movies", "path": "480p/tv/Kite/Kite - 02.mp4", "bytes": 1}]}
            counts = videos.write(videos.playlists(one, Path("/m")), d)
            self.assertEqual(counts, {"Movies": 0, "TV": 1})
            self.assertFalse((d / "Movies.lpl").exists())
            self.assertEqual(json.loads((d / "TV.lpl").read_text(encoding="utf-8"))["items"][0]["label"], "Kite - 02")

    def test_presto_unreachable_leaves_the_playlists(self):
        def down(url):
            raise OSError("no route to host")

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "TV.lpl").write_text("old")
            clip = d / "clip.mp4"
            clip.write_bytes(b"clip")
            st = store.Store(d / "videos", d / "state", clip)
            with self.assertRaises(OSError):
                videos.sync("http://presto/x", st, d, fetch_fn=down)
            self.assertEqual((d / "TV.lpl").read_text(), "old")
            self.assertFalse((d / "videos").exists())  # nothing stocked either
            counts = videos.sync("http://presto/x", st, d, fetch_fn=lambda url: self.MANIFEST)
            self.assertEqual(counts, {"Movies": 1, "TV": 4})
            self.assertTrue(st.is_placeholder(d / "videos/480p/movies/Akira (1988).mp4"))
            self.assertEqual(len(st.wanted()), 5)  # not the music, not the odd one

    def test_thumbnails_skip_the_video_playlists(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            videos.write(videos.playlists(self.MANIFEST, Path("/m")), d / "playlists")
            asked = []
            counts = thumbnails.sync(d / "playlists", d / "thumbs", d / "state.json",
                                     index_fn=lambda *a: asked.append(a) or {}, fetch_fn=lambda *a: None)
            self.assertEqual(counts, {})
            self.assertEqual(asked, [])


class StoreTests(unittest.TestCase):
    """brick9000's own copies on the SD card (store.py)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.clip = d / "clip.mp4"
        self.clip.write_bytes(b"downloading")
        self.store = store.Store(d / "videos", d / "state", self.clip)
        self.root = self.store.root

    def copy(self, rel: str, data: bytes = b"film!") -> Path:
        path = self.root / rel
        path.unlink()
        path.write_bytes(data)
        return path

    def test_stock_links_placeholders_and_drops_what_is_gone(self):
        self.store.stock({"480p/movies/A.mp4": 5, "480p/tv/S/S - 01.mp4": 5})
        a = self.root / "480p/movies/A.mp4"
        self.assertTrue(self.store.is_placeholder(a))
        self.assertFalse(self.store.is_copy(a))
        self.copy("480p/movies/A.mp4")
        self.assertTrue(self.store.is_copy(a))
        (self.root / "480p/tv/S/S - 02.mp4.part").write_bytes(b"half")
        counts = self.store.stock({"480p/movies/A.mp4": 5})
        self.assertEqual(counts, {"copies": 1, "placeholders": 0, "removed": 2})
        self.assertFalse((self.root / "480p/tv").exists())  # empty folders go too
        self.assertEqual(a.read_bytes(), b"film!")  # a copy stays

    def test_a_copy_of_the_wrong_size_is_downloaded_again(self):
        self.store.stock({"480p/movies/A.mp4": 5})
        self.copy("480p/movies/A.mp4", b"old")
        self.store.stock({"480p/movies/A.mp4": 5})  # the share's copy changed
        self.assertTrue(self.store.is_placeholder(self.root / "480p/movies/A.mp4"))

    def test_a_new_clip_relinks_every_placeholder(self):
        self.store.stock({"480p/movies/A.mp4": 5})
        self.clip.write_bytes(b"downloading, new look")
        self.store.stock({"480p/movies/A.mp4": 5})
        a = self.root / "480p/movies/A.mp4"
        self.assertTrue(self.store.is_placeholder(a))
        self.assertEqual(a.read_bytes(), b"downloading, new look")

    def test_a_week_unplayed_goes_back_to_a_placeholder(self):
        day = store.DAY
        self.store.stock({"480p/movies/A.mp4": 5, "480p/movies/B.mp4": 5})
        a, b = self.copy("480p/movies/A.mp4"), self.copy("480p/movies/B.mp4")
        os.utime(a, (0, 0))
        os.utime(b, (0, 0))
        self.store.played("480p/movies/B.mp4", now=6 * day)  # watched on day six
        self.assertEqual(self.store.evict(now=7 * day + 1), ["480p/movies/A.mp4"])
        self.assertTrue(self.store.is_placeholder(a))
        self.assertTrue(self.store.is_copy(b))
        self.assertEqual(self.store.evict(now=13 * day + 1), ["480p/movies/B.mp4"])

    def test_room_is_made_from_the_longest_unplayed(self):
        self.store.stock({"480p/movies/A.mp4": 5, "480p/movies/B.mp4": 5, "480p/movies/C.mp4": 5})
        for rel, when in (("A", 3), ("B", 1), ("C", 2)):
            self.copy(f"480p/movies/{rel}.mp4")
            self.store.played(f"480p/movies/{rel}.mp4", now=when)
        free = iter([0, 0, 100])  # short twice, then enough
        with mock.patch.object(store.shutil, "disk_usage", side_effect=lambda path: mock.Mock(free=next(free))):
            self.assertTrue(self.store.make_room(50, 10, keep="480p/movies/C.mp4"))
        # B (played longest ago) went, then A; C was kept as asked.
        self.assertTrue(self.store.is_placeholder(self.root / "480p/movies/B.mp4"))
        self.assertTrue(self.store.is_placeholder(self.root / "480p/movies/A.mp4"))
        self.assertTrue(self.store.is_copy(self.root / "480p/movies/C.mp4"))
        with mock.patch.object(store.shutil, "disk_usage", return_value=mock.Mock(free=0)):
            self.assertFalse(self.store.make_room(50, 10, keep="480p/movies/C.mp4"))


class FetchTests(unittest.TestCase):
    """Bringing a film over through Wi-Fi stalls (fetch.py)."""

    def test_copy_resumes_where_the_last_one_stopped(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, part = Path(tmp, "film.mp4"), Path(tmp, "film.mp4.part")
            src.write_bytes(b"0123456789")
            part.write_bytes(b"0123")
            fetch.copy(src, part, chunk=3)
            self.assertEqual(part.read_bytes(), b"0123456789")
            fetch.copy(src, part)  # nothing left: unchanged
            self.assertEqual(part.read_bytes(), b"0123456789")

    def _download(self, tmp: str, size: int = 10):
        dst = Path(tmp, "film.mp4")
        dst.write_bytes(b"placeholder")
        children = []

        def spawn():
            child = mock.Mock()
            child.poll.return_value = None  # running
            child.pid = 4242
            children.append(child)
            return child

        return fetch.Download("480p/movies/film.mp4", Path("/share/film.mp4"), dst, size, now=0,
                              stall_seconds=45, spawn=spawn), dst, children

    def test_a_stalled_child_is_killed_and_another_started(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, dst, children = self._download(tmp)
            part = fetch.part_of(dst)
            d.tick(0)
            self.assertEqual(len(children), 1)
            part.write_bytes(b"0123")
            d.tick(10)
            self.assertEqual(d.status("Film", 10), "Downloading Film: 40% (0 of 0 MB)")
            self.assertIn("waiting on Wi-Fi", d.status("Film", 21))
            with mock.patch.object(fetch.os, "killpg") as killpg:
                d.tick(55)  # no new bytes for 45 s
            killpg.assert_called_once_with(4242, fetch.signal.SIGKILL)
            d.tick(56)
            self.assertEqual((len(children), d.retries), (2, 1))
            d.tick(100)  # the new child gets its own 45 s
            self.assertEqual(len(children), 2)

    def test_the_finished_file_replaces_the_placeholder(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, dst, children = self._download(tmp)
            d.tick(0)
            fetch.part_of(dst).write_bytes(b"0123456789")
            d.tick(1)  # all there, but the child is still syncing
            self.assertFalse(d.done)
            children[0].poll.return_value = 0
            d.tick(2)
            self.assertTrue(d.done)
            self.assertEqual(dst.read_bytes(), b"0123456789")
            self.assertFalse(fetch.part_of(dst).exists())

    def test_a_child_that_errors_is_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, dst, children = self._download(tmp)
            d.tick(0)
            children[0].poll.return_value = 1  # the share said no
            d.tick(1)
            self.assertEqual((len(children), d.retries), (2, 1))


class DownloadToPlayTests(unittest.TestCase):
    """Picking a film that isn't on the card yet (brick_retro's Videos)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        clip = d / "clip.mp4"
        clip.write_bytes(b"downloading")
        self.store = store.Store(d / "videos", d / "state", clip)
        self.rel = "480p/movies/Wrath of the Ninja.mp4"
        self.store.stock({self.rel: 10})
        self.path = self.store.root / self.rel
        self.open = [self.path]
        self.sent, self.played = [], []
        self.films = brick_main.Videos(self.store, Path("/share"), opened=lambda: list(self.open),
                                       send=self.sent.append, play=self.played.append, reserve=0)
        self.children = []

        def spawn(download):
            child = mock.Mock()
            child.poll.return_value = 0  # finishes at once
            self.children.append(child)
            return child

        patcher = mock.patch.object(fetch.Download, "_spawn", spawn)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tick(self, now, arrive=b""):
        if arrive:
            fetch.part_of(self.path).write_bytes(arrive)
        self.films.tick(now)

    def test_picked_shows_progress_then_plays_when_it_lands(self):
        self.tick(0)  # RetroArch opened the placeholder: the download starts
        self.assertEqual(self.films.download.rel, self.rel)
        self.tick(2, arrive=b"01234")
        self.assertEqual(self.sent[-1], "SHOW_MSG Downloading Wrath of the Ninja: 50% (0 of 0 MB)")
        self.tick(3, arrive=b"0123456789")
        self.assertEqual(self.played, [self.path])
        self.assertTrue(self.store.is_copy(self.path))
        self.assertIn(self.rel, self.store.last_played())

    def test_leaving_the_downloading_screen_finishes_without_playing(self):
        self.tick(0)
        self.open = []  # back to the menu
        self.tick(1, arrive=b"0123456789")
        self.assertEqual(self.played, [])
        self.assertEqual(self.sent[-1], "SHOW_MSG Wrath of the Ninja is here")
        self.assertTrue(self.store.is_copy(self.path))

    def test_playing_a_copy_is_written_down(self):
        self.path.unlink()
        self.path.write_bytes(b"0123456789")
        self.films.tick(100)
        self.films.tick(130)  # not every second
        self.assertEqual(self.store.last_played(), {self.rel: 100})
        self.assertIsNone(self.films.download)

    def test_no_room_says_so(self):
        with mock.patch.object(store.shutil, "disk_usage", return_value=mock.Mock(free=0)):
            self.films.tick(0)
        self.assertIsNone(self.films.download)
        self.assertEqual(self.sent, ["SHOW_MSG Not enough room on the SD card for this one"])


    def test_a_part_removed_mid_download_starts_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp, "film.mp4")
            dst.write_bytes(b"placeholder")
            child = mock.Mock(poll=mock.Mock(return_value=0), pid=1)
            d = fetch.Download("f", Path("/share/f"), dst, 10, now=0, spawn=lambda: child)
            d.got = 10  # it had all arrived, then the timer removed the .part
            d.tick(1)
            self.assertFalse(d.done)
            self.assertEqual(d.got, 0)
