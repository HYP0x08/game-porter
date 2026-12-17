"""The launcher of apps with built-in videos (helpers/launcher.c), compiled from source and run in fake apps.

    cd converter && python3 -m unittest tests.test_launcher

A shell script stands in for Unity's player and prints the path it was started from and its arguments. Skipped
without the Command Line Tools (clang).
"""
import os
import plistlib
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from gameport import tools
from gameport.assemble import LAUNCHER_NAME, PLAYER_KEY, install_launcher, sign

SOURCE = Path(__file__).resolve().parents[1] / "helpers" / "launcher.c"
HAS_CLANG = subprocess.run(["xcode-select", "-p"], capture_output=True).returncode == 0


@unittest.skipUnless(HAS_CLANG, "the Command Line Tools (clang) are missing")
class LauncherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp()).resolve()
        cls.binary = cls.root / "gameport-launcher"
        subprocess.run(["clang", "-O2", "-Wall", "-Wextra", "-Werror", "-framework", "CoreFoundation", str(SOURCE),
                        "-o", str(cls.binary)], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=self.root))
        self.links = self.dir / "links"

    def app(self, where, name="Game.app", player="Game Player"):
        """A fake converted app at self.dir/where/name, started by the launcher."""
        app = self.dir / where / name
        (app / "Contents/MacOS").mkdir(parents=True)
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": player,
                                                                  "CFBundleIdentifier": "local.test.game"}))
        script = app / "Contents/MacOS" / player
        script.write_text('#!/bin/sh\necho "$0"\nfor a in "$@"; do echo "[$a]"; done\n')
        script.chmod(0o755)
        install_launcher(app, self.binary)
        return app

    def start(self, app, *args, **env):
        run = subprocess.run([str(app / "Contents/MacOS" / LAUNCHER_NAME), *args], capture_output=True, text=True,
                             env={**os.environ, "GAMEPORTER_LINK_DIR": str(self.links), **env})
        return run.returncode, run.stdout.splitlines(), run.stderr

    def test_a_path_with_a_space_starts_through_a_plain_link(self):
        app = self.app("with space")
        code, out, err = self.start(app, "-logFile", "a b.log")
        self.assertEqual(code, 0, err)
        started = Path(out[0])
        self.assertNotIn(" ", str(started.parent))
        self.assertTrue(str(started).startswith(str(self.links) + "/"))
        self.assertEqual(started.parents[2].resolve(), app)  # the link leads to the app
        self.assertEqual(out[1:], ["[-logFile]", "[a b.log]"])
        self.assertEqual(self.start(app)[1][0], out[0])  # the same link next time, made again

    def test_other_special_characters_and_the_app_name(self):
        for where in ("hash#mark", "percent%20sign", "accent-é", "plus+sign"):
            out = self.start(self.app(where))[1]
            self.assertTrue(out[0].startswith(str(self.links) + "/"), where)
        out = self.start(self.app("plain", name="My Game.app"))[1]
        self.assertEqual(Path(out[0]).parents[2].name, "My-Game.app")

    def test_a_plain_path_starts_directly_unless_forced(self):
        app = self.app("plain")
        self.assertEqual(self.start(app)[1][0], str(app / "Contents/MacOS/Game Player"))
        forced = self.start(app, GAMEPORTER_START_THROUGH_LINK="1")[1][0]
        self.assertTrue(forced.startswith(str(self.links) + "/"))

    def test_starts_directly_when_the_link_cannot_be_made(self):
        app = self.app("with space")
        self.links.write_text("a file where the link folder should be")
        code, out, _err = self.start(app)
        self.assertEqual((code, out[0]), (0, str(app / "Contents/MacOS/Game Player")))
        code, out, _err = self.start(app, GAMEPORTER_LINK_DIR=str(self.dir / "with space too"))
        self.assertEqual(out[0], str(app / "Contents/MacOS/Game Player"))  # a link folder that isn't plain

    def test_started_through_a_link_to_the_launcher_itself(self):
        app = self.app("with space")
        alias = self.dir / "alias.app"
        alias.symlink_to(app)
        out = self.start(alias)[1]
        self.assertEqual(Path(out[0]).parents[2].resolve(), app)

    def test_missing_player_entry(self):
        app = self.app("plain")
        info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        del info[PLAYER_KEY]
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps(info))
        code, _out, err = self.start(app)
        self.assertEqual(code, 127)
        self.assertIn(PLAYER_KEY, err)

    def test_signed_app_with_the_launcher_verifies(self):
        app = self.app("plain")
        sign(app)
        verify = subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], capture_output=True,
                                text=True)
        self.assertEqual(verify.returncode, 0, verify.stderr)
        self.assertEqual(self.start(app)[0], 0)
        with self.assertRaises(ValueError):
            install_launcher(app, self.binary)



class FindLauncher(unittest.TestCase):
    def test_override_and_missing(self):
        with tempfile.TemporaryDirectory() as folder:
            built = Path(folder) / "launcher"
            shutil.copy("/usr/bin/true", built)
            with unittest.mock.patch.dict(os.environ, {"GAMEPORT_LAUNCHER": str(built)}):
                self.assertEqual(tools.find_launcher(), str(built))
            with unittest.mock.patch.dict(os.environ, {"GAMEPORT_LAUNCHER": str(Path(folder) / "missing")}):
                self.assertIsNone(tools.find_launcher())


if __name__ == "__main__":
    unittest.main()
