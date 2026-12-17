"""Unit tests for gameport.validate and the checks in the report (no GPU, window server or game needed).

    cd converter && python3 -m unittest tests.test_validate -v

Logs are synthetic. Nothing here starts a game: sandbox-exec only ever runs /usr/bin/true (the profile
self-test), and the launcher is only run where its app is missing.
"""
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from gameport import report, validate

GOOD_LOG = """Mono path[0] = '/Applications/Fake.app/Contents/Resources/Data/Managed'
Initialize engine version: 6000.0.61f1 (abcdef123456)
GfxDevice: creating device client; threaded=1
Initializing Metal device caps: Apple M9 Test
Begin MonoManager ReloadAssembly
- Completed reload, in  0.030 seconds
WARNING: Shader Unsupported: 'Fake/Effect' - All subshaders removed
ERROR: Shader Fake/Effect shader is not supported on this GPU (none of subshaders/fallbacks are suitable)
WARNING: Shader Unsupported: 'Fake/Effect' - All subshaders removed
UnloadTime: 1.234 ms
NullReferenceException: Object reference not set to an instance of an object
  at Game.Menu.Start () [0x00000] in <00000000000000000000000000000000>:0
NullReferenceException: Object reference not set to an instance of an object
UnityEngine.UnityException: Fake failure
Metal: Error creating pipeline state (Fake/Other): Compiler encountered an internal error
UnloadTime: 0.5 ms
"""

CRASH_LOG = """Initialize engine version: 2020.3.25f1 (0123456789ab)
Initializing Metal device caps: Apple M9 Test
Begin MonoManager ReloadAssembly
Crash!!!
Received signal SIGSEGV
Obtained 12 stack frames.
"""


def summary_of(text):
    log = validate.PlayerLog()
    log.feed(text)
    log.close()
    return dict(log.summary(), blocked_hints=[{"count": n, "line": l} for l, n in log.blocked.most_common()])


class PlayerLogTests(unittest.TestCase):
    def test_markers_and_counts(self):
        s = summary_of(GOOD_LOG)
        self.assertEqual(s["milestones"], {"engine": True, "metal": True, "scripts": True, "scene": True})
        self.assertEqual(s["gpu_in_log"], "Apple M9 Test")
        self.assertEqual(s["rejected_total"], 3)
        self.assertEqual(s["rejected_shaders"][0], {"count": 2, "line": "WARNING: Shader Unsupported: 'Fake/Effect' - "
                                                                         "All subshaders removed"})
        self.assertEqual(s["exceptions_total"], 3)
        self.assertEqual(s["exceptions"][0]["count"], 2)
        self.assertTrue(s["exceptions"][0]["line"].startswith("NullReferenceException"))
        self.assertIn("UnityEngine.UnityException: Fake failure", [e["line"] for e in s["exceptions"]])
        self.assertEqual([e["line"] for e in s["metal_errors"]],
                         ["Metal: Error creating pipeline state (Fake/Other): Compiler encountered an internal error"])
        self.assertEqual(s["crash"], [])
        self.assertEqual(s["blocked_hints"], [])

    def test_incremental_feed_splits_lines_anywhere(self):
        log = validate.PlayerLog()
        for i in range(0, len(GOOD_LOG), 7):  # chunks that cut lines and markers in half
            log.feed(GOOD_LOG[i:i + 7])
        log.close()
        self.assertEqual(log.summary(), summary_of(GOOD_LOG) | {"blocked_hints": log.summary()["blocked_hints"]})
        self.assertEqual(log.lines, GOOD_LOG.count("\n"))

    def test_scene_only_counts_once_a_line_is_complete(self):
        log = validate.PlayerLog()
        log.feed("Initialize engine version: x\nUnloadTi")
        self.assertNotIn("scene", log.seen)
        log.feed("me: 2 ms\n")
        self.assertIn("scene", log.seen)

    def test_crash_markers(self):
        s = summary_of(CRASH_LOG)
        self.assertEqual(s["crash"], ["Crash!!!", "Received signal SIGSEGV", "Obtained 12 stack frames."])
        self.assertFalse(s["milestones"]["scene"])

    def test_video_errors(self):
        s = summary_of("AVFoundationVideoMedia error while reading unityvfs:///a b/Game.app/Contents/Resources/Data/"
                       "sharedassets5.resource\nContext: AVFoundationVideoMedia::OpenForRead asset initialization\n"
                       "VideoPlayer cannot play url : x.mp4\nVideoPlayer prepared\n")
        self.assertEqual(s["video_errors_total"], 2)
        self.assertTrue(s["video_errors"][0]["line"].startswith("AVFoundationVideoMedia error while reading"))
        self.assertEqual(summary_of(GOOD_LOG)["video_errors_total"], 0)

    def test_mono_path_shows_where_unity_started_from(self):
        s = summary_of("Mono path[0] = '/var/folders/x/T/gameport/0123/Game.app/Contents/Resources/Data/Managed'\n"
                       "Mono path[0] = '/other'\n")
        self.assertEqual(s["mono_path"], "/var/folders/x/T/gameport/0123/Game.app/Contents/Resources/Data/Managed")
        self.assertIsNone(summary_of("nothing\n")["mono_path"])

    def test_blocked_hints(self):
        s = summary_of("Curl error 7: Failed to connect to example.com port 443\n"
                       "open(/Users/x/Documents/a.txt): Operation not permitted\nall good\n")
        self.assertEqual(len(s["blocked_hints"]), 2)


class VerdictTests(unittest.TestCase):
    def test_passed_needs_every_marker_and_no_crash(self):
        s = summary_of(GOOD_LOG)
        self.assertEqual(validate.boot_verdict("running", s, 20)[0], "passed")
        no_metal = summary_of(GOOD_LOG.replace("Initializing Metal device caps", "Initializing something"))
        state, message = validate.boot_verdict("running", no_metal, 20)
        self.assertEqual(state, "failed")
        self.assertIn("Metal", message)

    def test_failures(self):
        self.assertIn("crashed 3 seconds", validate.boot_verdict("exited", summary_of(CRASH_LOG), 3.2)[1])
        early = summary_of("Initialize engine version: x\n")
        self.assertIn("before its first scene", validate.boot_verdict("exited", early, 5)[1])
        self.assertIn("within 60 seconds", validate.boot_verdict("timeout", early, 60)[1])
        blocked = summary_of("Initialize engine version: x\nSocketException: Network is unreachable\n")
        state, message = validate.boot_verdict("exited", blocked, 4)
        self.assertEqual(state, "failed")
        self.assertIn("protection may be the cause", message)


class ProfileTests(unittest.TestCase):
    def test_profile_text(self):
        text = validate.profile_text("Team Cherry", "Hollow Knight")
        self.assertTrue(text.startswith("(version 1)\n"))
        for rule in ['(deny network-outbound (remote ip "*:*"))', '(deny network-bind (local ip "*:*"))',
                     '(deny file-read-data (subpath (param "REAL_HOME")))',
                     '(allow file-read-data (subpath (param "APP")) (subpath (param "TEST_DIR")))',
                     '(deny file-write* (subpath (param "REAL_HOME")))',
                     '(allow file-write* (subpath (param "TEST_DIR")))',
                     '(subpath (string-append (param "REAL_HOME") "/Library/Application Support/Team Cherry/'
                     'Hollow Knight"))',
                     '(subpath (string-append (param "REAL_HOME") "/Library/Application Support/unity.Team Cherry.'
                     'Hollow Knight"))',
                     '(literal (string-append (param "REAL_HOME") "/Library/Preferences/unity.Team Cherry.'
                     'Hollow Knight.plist"))',
                     '(subpath (string-append (param "REAL_HOME") "/Library/Application Support/Steam")))']:
            self.assertIn(rule, text)
        # later rules win: the save folders are denied after the test-mode folder is allowed
        self.assertLess(text.index("(allow file-write*"), text.index("(deny file-read* file-write*"))
        self.assertLess(text.index("(deny file-read-data"), text.index("(allow file-read-data"))
        self.assertNotIn("/Users/", text)

    def test_escaping(self):
        self.assertEqual(validate.sbpl_string('a "b" \\c'), '"a \\"b\\" \\\\c"')
        text = validate.profile_text('Q"Co\\', 'Pro"duct')
        self.assertIn('"/Library/Application Support/Q\\"Co\\\\/Pro\\"duct"', text)

    @unittest.skipUnless(os.path.exists(validate.SANDBOX_EXEC), "sandbox-exec is not available")
    def test_profile_compiles(self):
        """sandbox-exec parses the profile before applying it: 0 (applied) or 71 (not allowed here) means the
        syntax is right; 65 means it is wrong. Only /usr/bin/true is run."""
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / validate.PROFILE_NAME
            for company, product in (("Team Cherry", "Hollow Knight"), ('Q"Co\\', 'Pro"duct (Demo)')):
                profile.write_text(validate.profile_text(company, product))
                state, detail = validate.sandbox_preflight(str(profile), tmp, tmp + "/Game.app", tmp)
                self.assertIn(state, ("ok", "unavailable"), detail)
            profile.write_text("(version 1)\n(allow default)\n(deny file-write* (subpathx \"a\"))\n")
            state, detail = validate.sandbox_preflight(str(profile), tmp, tmp + "/Game.app", tmp)
            self.assertEqual(state, "failed")
            self.assertIn("exit 65", detail)


class LauncherTests(unittest.TestCase):
    def test_command_line(self):
        env, argv = validate.protected_command("/o/G.app", "/o/G.app/Contents/MacOS/G", "/o/G-test-mode/p.sb",
                                               "/Users/me", "/o/G-test-mode", "/o/G-test-mode/home", "/o/l.log",
                                               (960, 540))
        self.assertEqual(env, {"HOME": "/o/G-test-mode/home", "CFFIXED_USER_HOME": "/o/G-test-mode/home",
                               "__CFPREFERENCES_AVOID_DAEMON": "1"})
        self.assertEqual(argv, ["/usr/bin/sandbox-exec", "-D", "REAL_HOME=/Users/me", "-D", "APP=/o/G.app",
                                "-D", "TEST_DIR=/o/G-test-mode", "-f", "/o/G-test-mode/p.sb",
                                "/o/G.app/Contents/MacOS/G", "-logFile", "/o/l.log", "-screen-fullscreen", "0",
                                "-screen-width", "960", "-screen-height", "540"])

    def test_launcher_text(self):
        text = validate.launcher_text("HollowKnight", 'Hollow "Knight" $x`y`\\')
        self.assertTrue(text.startswith("#!/bin/zsh\n"))
        self.assertIn("here=${0:A:h}\n", text)
        self.assertIn('app="${here:h}/HollowKnight.app"\n', text)
        self.assertIn('exe="$app/Contents/MacOS/Hollow \\"Knight\\" \\$x\\`y\\`\\\\"\n', text)
        self.assertIn('HOME="$home" CFFIXED_USER_HOME="$home" __CFPREFERENCES_AVOID_DAEMON="1"', text)
        self.assertIn('"/usr/bin/sandbox-exec" "-D" "REAL_HOME=$real_home" "-D" "APP=$app" "-D" "TEST_DIR=$here" '
                      '"-f" "$here/protect-saves.sb" "$exe" "-logFile" "$log" "-screen-fullscreen" "0" '
                      '"-screen-width" "1280" "-screen-height" "720"', text)
        self.assertNotIn("/Users/", text)
        self.assertNotIn("/tmp", text)

    def test_launcher_is_valid_zsh_and_stops_without_its_app(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "Some Folder" / "Game-test-mode"
            folder.mkdir(parents=True)
            command = folder / validate.launcher_name("Game")
            command.write_text(validate.launcher_text("Game", "My Game"))
            self.assertEqual(subprocess.run(["/bin/zsh", "-n", str(command)]).returncode, 0)
            run = subprocess.run(["/bin/zsh", str(command)], capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 1)
            self.assertIn("Can't find Game.app next to this folder", run.stdout)
            self.assertFalse((folder / "logs").exists())

    def test_write_test_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "Game.app"
            (app / "Contents/MacOS").mkdir(parents=True)
            import plistlib
            (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "My Game"}))
            folder = Path(tmp) / "Game-test-mode"
            folder.mkdir()
            out = validate.write_test_mode(folder, app, "Game", "Co", "My Game")
            command = Path(out["command"])
            self.assertEqual(command.name, "Play Game in test mode.command")
            self.assertEqual(command.stat().st_mode & 0o777, 0o755)
            self.assertIn("/Contents/MacOS/My Game", command.read_text())
            self.assertEqual(Path(out["profile"]).read_text(), validate.profile_text("Co", "My Game"))


class SavesTests(unittest.TestCase):
    def test_existing_saves_with_a_fake_home(self):
        with tempfile.TemporaryDirectory() as home:
            self.assertEqual(validate.existing_saves("Co", "Game", home), [])
            (Path(home) / "Library/Application Support/Co/Game").mkdir(parents=True)
            (Path(home) / "Library/Preferences").mkdir(parents=True)
            (Path(home) / "Library/Preferences/unity.Co.Game.plist").write_bytes(b"")
            self.assertEqual(validate.existing_saves("Co", "Game", home),
                             ["~/Library/Application Support/Co/Game", "~/Library/Preferences/unity.Co.Game.plist"])
            self.assertEqual(validate.existing_saves("Co", "Other", home), [])

    def test_save_evidence_from_the_isolated_home(self):
        with tempfile.TemporaryDirectory() as home:
            own = Path(home) / "Library/Application Support/local.gameporting.co.game"
            own.mkdir(parents=True)
            (own / "AppConfig.ini").write_text("x")
            (Path(home) / "Library/Preferences").mkdir(parents=True)
            (Path(home) / "Library/Preferences/local.gameporting.co.game.plist").write_text("x")
            ev = validate.save_evidence(home, "Co", "Game", "local.gameporting.co.game")
            self.assertEqual(ev, {"saved_in": ["~/Library/Application Support/local.gameporting.co.game",
                                               "~/Library/Preferences/local.gameporting.co.game.plist"],
                                  "wrote_real_save_locations": [],
                                  "own_save_folder": "~/Library/Application Support/local.gameporting.co.game",
                                  "wrote_own_folder": True})
            real = Path(home) / "Library/Application Support/Co/Game"  # a game whose saves land where the real one's do
            real.mkdir(parents=True)
            (real / "user1.dat").write_text("x")
            ev = validate.save_evidence(home, "Co", "Game", "local.gameporting.co.game")
            self.assertEqual(ev["wrote_real_save_locations"], ["~/Library/Application Support/Co/Game"])
            self.assertFalse(validate.save_evidence(home, "Co", "Game", None)["wrote_own_folder"])

    def test_saves_verdict(self):
        existing = ["~/Library/Application Support/Co/Game"]
        own = {"own_save_folder": "~/Library/Application Support/local.gameporting.co.game"}
        cases = [({}, None, existing),  # not test-started: no evidence
                 (dict(own, wrote_own_folder=True, wrote_real_save_locations=[]), True, []),
                 (dict(own, wrote_own_folder=True, wrote_real_save_locations=existing), False, existing),
                 (dict(own, wrote_own_folder=False, wrote_real_save_locations=[]), None, existing)]  # saved nothing
        for boot, separate, at_risk in cases:
            verdict = validate.saves_verdict(existing, boot)
            self.assertEqual((verdict["separate"], verdict["at_risk"]), (separate, at_risk), boot)

    def test_stat_marks_notice_a_change(self):
        with tempfile.TemporaryDirectory() as home:
            before = validate._stat_saves("Co", "Game", home)
            (Path(home) / "Library/Application Support/Co/Game").mkdir(parents=True)
            after = validate._stat_saves("Co", "Game", home)
            self.assertEqual([p for p in before if before[p] != after[p]], ["~/Library/Application Support/Co/Game"])


def fake_tool(folder, body):
    path = Path(folder) / "fake-metalcheck"
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return str(path)


# Prints one JSON line per .metal file; files whose source contains BROKEN fail.
FAKE_CHECK = """if [ "$1" = "--probe" ]; then echo '{"device": "Fake GPU", "window_server": true}'; exit 0; fi
for f in "$1"/*.metal; do
  n=$(basename "$f")
  if grep -q BROKEN "$f"; then echo "{\\"file\\": \\"$n\\", \\"ok\\": false, \\"error\\": \\"program_source:1:1: error: nope\\"}"
  else echo "{\\"file\\": \\"$n\\", \\"ok\\": true}"; fi
done
"""


class ShaderCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.sources = validate.MetalSources(Path(self.tmp) / "metal-sources")

    def where(self, shader, stage="progFragment"):
        return {"shader": shader, "subshader": 0, "pass": 0, "stage": stage, "keywords": []}

    def test_sources_are_deduplicated(self):
        self.sources("kernel A", self.where("S/One"))
        self.sources("kernel A", self.where("S/Two"))
        self.sources("kernel B", self.where("S/Two", "progVertex"))
        self.assertEqual(self.sources.programs, 3)
        self.assertEqual(len(self.sources.index), 2)
        self.assertEqual(len(list(self.sources.folder.glob("*.metal"))), 2)
        self.assertEqual(self.sources.shaders(), ["S/One", "S/Two"])

    def test_failed_source_is_named(self):
        tool = fake_tool(self.tmp, FAKE_CHECK)
        gpu = validate.probe_gpu(tool)
        self.assertEqual(gpu, {"state": "ok", "device": "Fake GPU", "window_server": True, "reason": None})
        for i in range(30):
            self.sources(f"ok source {i}", self.where(f"Good/{i % 3}"))
        self.sources("BROKEN source", self.where("Bad/Effect"))
        self.sources("BROKEN source", self.where("Bad/Effect", "progVertex"))
        seen = []
        rec = validate.check_shaders(self.sources, gpu, lambda done, total: seen.append((done, total)), tool)
        self.assertEqual(rec["state"], "failed")
        self.assertIn("Bad/Effect", rec["message"])
        self.assertEqual((rec["sources"], rec["programs"], rec["checked"], rec["failed_total"]), (31, 32, 31, 1))
        self.assertEqual(rec["failed"][0]["uses"], 2)
        self.assertEqual(rec["failed"][0]["error"], "program_source:1:1: error: nope")
        self.assertEqual(seen[-1], (31, 31))
        self.assertEqual(rec["environment"]["gpu"], "Fake GPU")

    def test_all_pass(self):
        tool = fake_tool(self.tmp, FAKE_CHECK)
        self.sources("fine", self.where("Good/One"))
        rec = validate.check_shaders(self.sources, validate.probe_gpu(tool), None, tool)
        self.assertEqual(rec["state"], "passed")
        self.assertIn("compile on this Mac (Fake GPU)", rec["message"])

    def test_checker_that_stops_early(self):
        tool = fake_tool(self.tmp, 'echo \'{"device": "Fake GPU"}\'; [ "$1" = "--probe" ] && exit 0; '
                                   'echo "boom" >&2; exit 6\n')
        self.sources("fine", self.where("Good/One"))
        rec = validate.check_shaders(self.sources, validate.probe_gpu(tool), None, tool)
        self.assertEqual(rec["state"], "failed")
        self.assertIn("did not finish", rec["message"])
        self.assertIn("boom", rec["message"])

    def test_unavailable(self):
        no_gpu = validate.probe_gpu(fake_tool(self.tmp, "echo 'no Metal device' >&2; exit 3\n"))
        self.assertEqual(no_gpu["state"], "no-device")
        self.sources("fine", self.where("Good/One"))
        self.assertEqual(validate.check_shaders(self.sources, no_gpu)["state"], "unavailable")
        with unittest.mock.patch.dict(os.environ, GAMEPORT_METALCHECK=str(Path(self.tmp) / "nothing-here")):
            missing = validate.probe_gpu()
        self.assertEqual(missing["state"], "missing")
        self.assertIn("build_metalcheck.sh", missing["reason"])
        gpu = {"state": "ok", "device": "Fake GPU", "window_server": True, "reason": None}
        empty = validate.MetalSources(Path(self.tmp) / "empty")
        self.assertEqual(validate.check_shaders(empty, gpu, tool=fake_tool(self.tmp, FAKE_CHECK))["state"],
                         "unavailable")


class BootUnavailableTests(unittest.TestCase):
    """The boot test returns before starting anything when the Mac can't run it."""

    def test_no_gpu_or_no_window_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            for gpu, word in (({"state": "no-device", "device": None, "window_server": None,
                                "reason": "No Metal graphics device."}, "No Metal"),
                              ({"state": "ok", "device": "X", "window_server": False, "reason": None}, "screen")):
                rec = validate.boot_test(Path(tmp) / "Game.app", tmp, "Co", "Game", gpu, real=tmp)
                self.assertEqual(rec["state"], "unavailable")
                self.assertIn(word, rec["message"])
                self.assertEqual(rec["not_tested"], validate.UNTESTED)
            self.assertFalse((Path(tmp) / "boot-test").exists())

    def test_missing_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            gpu = {"state": "ok", "device": "X", "window_server": True, "reason": None}
            rec = validate.boot_test(Path(tmp) / "Game.app", tmp, "Co", "Game", gpu, real=tmp)
            self.assertEqual(rec["state"], "unavailable")


# Stand-in for sandbox-exec in BootRunTests: checks the arguments, then runs the program WITHOUT a sandbox. It
# only ever runs the fake game scripts below (and /usr/bin/true), never a converted game.
FAKE_SANDBOX = """while [ "$1" = "-D" ]; do shift 2; done
[ "$1" = "-f" ] && [ -f "$2" ] || exit 65
shift 2
exec "$@"
"""
GAME_HEAD = """#!/bin/sh
echo $$ > "$HOME/pid"
echo "HOME=$HOME CFFIXED_USER_HOME=$CFFIXED_USER_HOME AVOID=$__CFPREFERENCES_AVOID_DAEMON" > "$HOME/env.txt"
"""
GAMES = {
    "good": GAME_HEAD + "mkdir -p \"$HOME/Library/Application Support/local.gameporting.co.game\"\n"
                        "echo saved > \"$HOME/Library/Application Support/local.gameporting.co.game/save.dat\"\n"
                        "printf 'Initialize engine version: 6000.0.61f1 (x)\\nInitializing Metal device caps: Fake GPU"
                        "\\nBegin MonoManager ReloadAssembly\\nUnloadTime: 1 ms\\n' > \"$2\"\nexec sleep 30\n",
    "crash": GAME_HEAD + "printf 'Initialize engine version: x\\nCrash!!!\\n' > \"$2\"\nexit 1\n",
    "stuck": GAME_HEAD + "printf 'Initialize engine version: x\\n' > \"$2\"\nexec sleep 30\n",
}


class BootRunTests(unittest.TestCase):
    """The boot test's start, watch and stop, with a fake game and a stand-in for sandbox-exec."""

    def run_game(self, kind, progress=None):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        app = tmp / "Game.app"
        (app / "Contents/MacOS").mkdir(parents=True)
        import plistlib
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "Fake Game",
                                                                  "CFBundleIdentifier": "local.gameporting.co.game"}))
        exe = app / "Contents/MacOS/Fake Game"
        exe.write_text(GAMES[kind])
        exe.chmod(0o755)
        test_dir = self.test_dir = tmp / "Game-test-mode"
        test_dir.mkdir()
        (test_dir / validate.PROFILE_NAME).write_text(validate.profile_text("Co", "Game"))
        gpu = {"state": "ok", "device": "Fake GPU", "window_server": True, "reason": None}
        with unittest.mock.patch.multiple(validate, SANDBOX_EXEC=fake_tool(tmp, FAKE_SANDBOX),
                                          WATCH_SECONDS=1, SCENE_TIMEOUT=2):
            rec = validate.boot_test(app, test_dir, "Co", "Game", gpu, progress, real=str(tmp / "home"))
        return rec, test_dir

    def assert_gone(self):
        """The fake game wrote its process id; boot_test must have stopped it."""
        pid = int((self.test_dir / "boot-test/home/pid").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_passes_and_uses_the_isolated_home(self):
        messages = []
        rec, test_dir = self.run_game("good", lambda m, f: messages.append((m, f)))
        self.assertEqual(rec["state"], "passed", rec["message"])
        self.assertTrue(rec["still_running"])
        self.assertEqual(rec["environment"]["gpu"], "Fake GPU")
        home = test_dir / "boot-test/home"
        self.assertEqual((home / "env.txt").read_text().split(),
                         [f"HOME={home}", f"CFFIXED_USER_HOME={home}", "AVOID=1"])
        self.assertEqual(rec["home_files"], ["Library/Application Support/local.gameporting.co.game/save.dat",
                                             "env.txt", "pid"])
        self.assertEqual(rec["saved_in"], ["~/Library/Application Support/local.gameporting.co.game", "~/env.txt",
                                           "~/pid"])
        self.assertEqual((rec["wrote_own_folder"], rec["wrote_real_save_locations"]), (True, []))
        self.assertTrue(validate.saves_verdict(["~/Library/Application Support/Co/Game"], rec)["separate"])
        self.assert_gone()
        self.assertEqual(rec["log"], str(test_dir / "boot-test/player.log"))
        self.assertIn("Game started; watching it for a few seconds", [m for m, _ in messages])
        fractions = [f for _, f in messages]
        self.assertEqual(fractions, sorted(fractions))

    def test_crash(self):
        rec, _ = self.run_game("crash")
        self.assertEqual(rec["state"], "failed")
        self.assertIn("crashed", rec["message"])
        self.assertEqual(rec["crash"], ["Crash!!!"])

    def test_no_scene(self):
        rec, _ = self.run_game("stuck")
        self.assertEqual(rec["state"], "failed")
        self.assertIn("did not load its first scene within 2 seconds", rec["message"])
        self.assertFalse(rec["still_running"])
        self.assert_gone()

    def test_cancel_stops_the_game(self):
        started = []

        def cancel(message, fraction):
            if message and message.startswith("Game started"):
                started.append(True)
                raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.run_game("good", cancel)
        self.assertTrue(started)
        self.assert_gone()


class StopTests(unittest.TestCase):
    def test_stops_the_whole_group(self):
        proc = subprocess.Popen(["/bin/sh", "-c", "sleep 30 & sleep 30; wait"], start_new_session=True)
        time.sleep(0.3)
        validate.stop(proc, grace=2)
        self.assertEqual(proc.returncode, -signal.SIGTERM)
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.killpg(proc.pid, 0)

    def test_kills_after_grace(self):
        proc = subprocess.Popen(["/bin/sh", "-c", "trap '' TERM; sleep 30"], start_new_session=True)
        time.sleep(0.3)
        started = time.monotonic()
        validate.stop(proc, grace=1)
        self.assertEqual(proc.returncode, -signal.SIGKILL)
        self.assertLess(time.monotonic() - started, 5)


def built_report(validation):
    return {"result": "built", "app": "/out/Game.app", "warnings": [], "steps": [], "manifest": {},
            "profile": {"product": "My Game", "company": "Co", "unity": "6000.0.61f1", "backend": "mono",
                        "video_clips": 0, "native_plugins": []},
            "validation": validation}


def checks(shader="unavailable", boot="unavailable", saves=(), **boot_extra):
    env = {"macos": "26.1", "gpu": "Apple M9 Test"}
    return {"shader_check": {"state": shader, "message": f"Shader message ({shader}).", "environment": env},
            "boot_test": dict({"state": boot, "message": f"Boot message ({boot}).", "environment": env},
                              **boot_extra),
            "saves": {"checked": [], "existing": list(saves)},
            "test_mode": {"command": "/out/Game-test-mode/Play Game in test mode.command"}}


class ReportTests(unittest.TestCase):
    def test_headlines_and_evidence(self):
        s = report.summarize(built_report(checks(boot="passed", shader="passed")))
        self.assertEqual(s["headline"], "My Game is converted and started correctly in a test run on this Mac.")
        self.assertEqual((s["evidence"], s["attention"]), ("boot-tested", False))
        s = report.summarize(built_report(checks(boot="failed", log="/out/Game-test-mode/boot-test/player.log")))
        self.assertEqual(s["headline"], "My Game is converted, but it did not start correctly in a test run.")
        self.assertEqual((s["evidence"], s["attention"]), ("built", True))
        self.assertIn("Test start: Boot message (failed).", s["whats_missing"])
        self.assertTrue(any("player.log" in n for n in s["next_steps"]))
        s = report.summarize(built_report(checks(shader="failed")))
        self.assertEqual(s["headline"], "My Game is converted and ready to try on this Mac.")
        self.assertEqual((s["evidence"], s["attention"]), ("built", True))
        self.assertIn("Graphics check: Shader message (failed).", s["whats_missing"])
        s = report.summarize(built_report(checks(shader="skipped", boot="skipped")))
        self.assertIn("Graphics check: skipped. Shader message (skipped).", s["checks"])
        self.assertIn("the graphics check and the test start (see Checks on this Mac)", s["next_steps"][-1])

    def test_video_errors_in_the_report(self):
        error = {"count": 1, "line": "AVFoundationVideoMedia error while reading unityvfs:///out/x.resource"}
        r = built_report(checks(boot="passed", video_errors=[error], video_errors_total=1))
        s = report.summarize(r)
        self.assertIn("In its test start the game couldn't open a video (1 video error in its log), so some of its "
                      "videos may not play. The technical details below list them.", s["whats_missing"])
        r["summary"] = s
        self.assertIn(f"  - video errors: 1x {error['line']}", report.markdown(r))
        r = built_report(checks(boot="passed", video_errors=[error], video_errors_total=1))
        r["app"], r["profile"]["video_clips"] = "/my games/Game.app", 2  # the path warning already explains it
        missing = report.summarize(r)["whats_missing"]
        self.assertFalse(any("couldn't open a video" in m for m in missing))
        self.assertTrue(any("Unity 6000.0.61f1's Mac player can't open" in m for m in missing))
        self.assertIn("Keep the app in a folder whose path has no spaces, or the game's videos won't play.",
                      report.summarize(r)["next_steps"])

    def test_space_warning_depends_on_the_unity_version(self):
        r = built_report(checks())
        r["app"], r["profile"]["video_clips"], r["profile"]["unity"] = "/my games/Game.app", 2, "6000.3.24f1"
        s = report.summarize(r)
        self.assertTrue(any(m.startswith("The app is in a folder whose path contains a space. One Unity version "
                                         "(6000.0)") for m in s["whats_missing"]))
        self.assertFalse(any("no spaces" in n for n in s["next_steps"]))
        r["app"] = "/games/Game.app"
        self.assertFalse(any("space" in m for m in report.summarize(r)["whats_missing"]))

    def test_launcher_replaces_the_space_warnings(self):
        error = {"count": 1, "line": "AVFoundationVideoMedia error while reading unityvfs:///out/x.resource"}
        r = built_report(checks(boot="passed", video_errors=[error], video_errors_total=1))
        r["app"], r["profile"]["video_clips"] = "/my games/Game.app", 2
        r["steps"] = [{"name": "launcher", "file": "/tools/launcher/gameport-launcher"}]
        s = report.summarize(r)
        self.assertTrue(any(d.startswith("Added a small starter so the game's built-in videos play wherever the app "
                                         "is kept") for d in s["what_we_did"]))
        self.assertFalse(any("space" in m for m in s["whats_missing"]))
        self.assertFalse(any("no spaces" in n for n in s["next_steps"]))
        self.assertTrue(any("couldn't open a video" in m for m in s["whats_missing"]))  # a real error still shows

    def test_existing_saves_text(self):
        found = ["~/Library/Application Support/Co/My Game"]
        s = report.summarize(built_report(checks(saves=found)))  # not test-started: unknown
        self.assertEqual(s["next_steps"][0], "Saves for this game already exist at ~/Library/Application Support/Co/"
                         "My Game, and it isn't known whether Game.app uses them (it wasn't test-started). To keep them "
                         "untouched, play with Play Game in test mode.command (in Game-test-mode, next to the app).")
        own = "~/Library/Application Support/local.gameporting.co.mygame"
        v = checks(boot="passed", saves=found, wrote_own_folder=True, wrote_real_save_locations=[],
                   own_save_folder=own)
        v["saves"].update(validate.saves_verdict(found, v["boot_test"]))
        s = report.summarize(built_report(v))  # saved in its own folder: no warning, no question in the app
        self.assertTrue(s["next_steps"][0].startswith("Open Game.app"))
        self.assertIn(f"Existing saves for this game were found on this Mac ({found[0]}). They stay separate: in the "
                      f"test start, this copy saved in {own} instead.", s["checks"])
        v = checks(boot="passed", saves=found, wrote_own_folder=True, wrote_real_save_locations=found,
                   own_save_folder=own)
        v["saves"].update(validate.saves_verdict(found, v["boot_test"]))
        s = report.summarize(built_report(v))
        self.assertTrue(s["next_steps"][0].startswith(f"In its test start, Game.app saved where your existing saves "
                                                      f"are ({found[0]}), so opening it directly would load"))
        self.assertTrue(any("can't read your other files" in c for c in s["checks"]))
        s = report.summarize(built_report(checks()))
        self.assertTrue(s["next_steps"][0].startswith("Open Game.app"))
        self.assertTrue(any("Play Game in test mode.command" in n for n in s["next_steps"]))

    def test_markdown_section_and_unbuilt_results(self):
        r = built_report(checks(boot="passed", shader="passed", rejected_total=2, exceptions_total=0,
                                home_files_total=3, milestones={"engine": True}))
        r["summary"] = report.summarize(r)
        md = "\n".join(report.markdown(r))
        self.assertLess(md.index("## What we did"), md.index("## Checks on this Mac"))
        self.assertLess(md.index("## Checks on this Mac"), md.index("## What's missing"))
        self.assertIn("Evidence: **Boot-tested**", md)
        failed = report.summarize({"result": "failed", "steps": [], "warnings": [],
                                   "error": {"kind": "cancelled", "stage": "boot_test", "message": "Stopped."}})
        self.assertEqual((failed["evidence"], failed["attention"]), (None, False))
        self.assertIn("test-starting the game", failed["what_we_did"][0])
        json.dumps(failed)


class PluginNoteTests(unittest.TestCase):
    """What the report says about the native Windows plug-ins left out (Data-relative paths, as inspect lists them)."""

    def test_burst_means_slower_not_missing(self):
        notes = report.plugin_notes(["Plugins/x86_64/lib_burst_generated.dll"])
        self.assertEqual(len(notes), 1)
        self.assertIn("lib_burst_generated.dll", notes[0])
        self.assertIn("slower", notes[0])
        self.assertNotIn("unavailable", notes[0])

    def test_sound_engines_come_first_and_warn_about_sound(self):
        notes = report.plugin_notes(["Plugins/x86_64/discord_game_sdk.dll", "Plugins/x86_64/fmod.dll",
                                     "Plugins/x86_64/fmodstudio.dll"])
        self.assertEqual(len(notes), 2)
        self.assertIn("fmod.dll, fmodstudio.dll", notes[0])
        self.assertIn("no sound", notes[0])
        self.assertIn("no sound", report.plugin_notes(["Plugins/x86_64/AkSoundEngine.dll"])[0])

    def test_known_plugins_are_explained_and_unknown_ones_called_unknown(self):
        known = ["Plugins/x86_64/CSteamworks.dll", "Plugins/x86_64/steam_api64.dll",
                 "Plugins/x86_64/EOSSDK-Win64-Shipping.dll", "Plugins/x86_64/UnityFbxSdkNative.dll"]
        notes = report.plugin_notes(known)
        self.assertEqual(len(notes), 3)  # both Steam files share one note
        self.assertTrue(any("CSteamworks.dll, steam_api64.dll" in n and "Steam" in n for n in notes))
        self.assertTrue(any("Epic" in n for n in notes))
        self.assertFalse(any("unknown" in n for n in notes))
        unknown = report.plugin_notes(["Plugins/x86_64/MysteryNative.dll"])
        self.assertEqual(len(unknown), 1)
        self.assertIn("unknown", unknown[0])
        self.assertIn("MysteryNative.dll", unknown[0])

    def test_code_patchers_get_an_apple_silicon_warning(self):
        r = built_report(checks())
        self.assertFalse(any("Harmony" in m for m in report.summarize(r)["whats_missing"]))
        r["profile"]["code_patchers"] = ["Managed/0Harmony.dll", "Managed/UnityModManager/0Harmony.dll"]
        notes = [m for m in report.summarize(r)["whats_missing"] if "Harmony" in m]
        self.assertEqual(len(notes), 1)
        self.assertIn("0Harmony.dll", notes[0])
        self.assertIn("Apple Silicon", notes[0])


if __name__ == "__main__":
    unittest.main()
