"""inspect() and blockers() on synthetic Windows game folders.

    python3 -m unittest tests.test_inspect
"""
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from gameport.convert import convert
from gameport.inspect_game import blockers, inspect


def serialized_file(fmt, unity):
    """A Unity serialized file with no types or objects, in file format `fmt` (21: Unity 2019, 22: 2020.1 to
    6000.3, 23: 6000.6). Formats 22+ have a 48-byte header, older ones a 20-byte one; the Unity version follows."""
    head = struct.pack(">IIII", 0, 0, fmt, 0) + bytes(4)
    if fmt >= 22:
        head += struct.pack(">IQQQ", 0, 0, 0, 0)
    return head + unity.encode() + b"\0" + struct.pack("<iBii", 19, 0, 0, 0)


def windows_game(root, fmt, unity, managed=("Assembly-CSharp.dll",)):
    data = root / "Game" / "Game_Data"
    (data / "Managed").mkdir(parents=True)
    (data / "app.info").write_text("Company\nGame")
    for name in ("globalgamemanagers", "level0"):
        (data / name).write_bytes(serialized_file(fmt, unity))
    for rel in managed:
        (data / "Managed" / rel).parent.mkdir(parents=True, exist_ok=True)
        (data / "Managed" / rel).write_bytes(b"MZ")
    return data.parent


class VersionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_unity_2019_gets_the_plain_engine_upgrade_reason(self):
        profile = inspect(windows_game(self.root, 21, "2019.4.40f1"))
        self.assertEqual(profile["unity"], "2019.4.40f1")
        problems = blockers(profile)
        self.assertEqual(len(problems), 1)
        self.assertIn("2020.2", problems[0])

    def test_a_newer_file_format_is_a_plain_reason(self):
        profile = inspect(windows_game(self.root, 23, "6000.6.1f1"))
        self.assertEqual(profile["unity"], "6000.6.1f1")
        problems = blockers(profile)
        self.assertEqual(len(problems), 1)
        self.assertIn("6000.6.1f1", problems[0])

    def test_the_supported_format_has_no_blocker(self):
        profile = inspect(windows_game(self.root, 22, "2020.3.25f1"))
        self.assertEqual(profile["unity"], "2020.3.25f1")
        self.assertEqual(blockers(profile), [])

    def test_an_unreadable_format_leaves_shaders_and_videos_uncounted(self):
        profile = inspect(windows_game(self.root, 17, "2017.4.9f1"))
        self.assertIsNone(profile["shader_files"])
        self.assertIsNone(profile["video_clips"])

    def test_the_supported_format_counts_shaders_and_videos(self):
        profile = inspect(windows_game(self.root, 22, "2020.3.25f1"))
        self.assertEqual(profile["shader_files"], {})
        self.assertEqual(profile["video_clips"], 0)


class UnsupportedGameOutputTests(unittest.TestCase):
    """What the user sees for a game in an old format (Cuphead: Unity 2017.4.9f1, file format 17)."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.game = windows_game(self.root, 17, "2017.4.9f1")

    def test_the_report_says_shaders_and_videos_were_not_checked(self):
        lines = []
        report = convert(self.game, self.root / "out", log=lines.append)
        self.assertEqual(report["result"], "unsupported")
        self.assertIn("shader_files=not checked, videos=not checked", lines[0])
        md = (self.root / "out" / "Game-report.md").read_text()
        self.assertIn("shader_files: not checked, videos: not checked", md)

    def test_the_command_prints_only_the_reason(self):
        run = subprocess.run([sys.executable, "-m", "gameport.convert", str(self.game), str(self.root / "out")],
                             cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertEqual([line for line in run.stdout.splitlines() if not line.startswith("[")],
                         ["unsupported: This game uses Unity 2017.4.9f1. Native Apple Silicon players exist only "
                          "from Unity 2020.2 on, so it needs an engine upgrade (not automated yet)."])


class CodePatcherTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_harmony_and_monomod_are_found_in_managed(self):
        game = windows_game(self.root, 22, "2020.3.25f1",
                            managed=("Assembly-CSharp.dll", "0Harmony.dll", "MonoMod.RuntimeDetour.dll",
                                     "UnityModManager/0Harmony.dll", "MonoMod.Utils.dll"))
        self.assertEqual(inspect(game)["code_patchers"],
                         ["Managed/0Harmony.dll", "Managed/MonoMod.RuntimeDetour.dll",
                          "Managed/UnityModManager/0Harmony.dll"])

    def test_a_game_without_them_has_none(self):
        self.assertEqual(inspect(windows_game(self.root, 22, "2020.3.25f1"))["code_patchers"], [])


if __name__ == "__main__":
    unittest.main()
