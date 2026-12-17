"""Unit tests for gameport.video_shader with a fake Unity (the real Unity Editor is never started).

    cd converter && python3 -m unittest tests.test_video_shader -v

The fake is a small script at <tmp>/Fake.app/Contents/MacOS/Unity. FAKE_UNITY_MODE picks what it does; it records its
arguments, environment and process ids in FAKE_UNITY_RECORD. Made video shaders are cached in a temporary GAMEPORT_VIDEO_SHADER_CACHE.
"""
import datetime
import json
import os
import shlex
import shutil
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from gameport import video_shader

VERSION = "6000.0.61f1"

FAKE_UNITY = r'''
import json, os, subprocess, sys, time
from pathlib import Path

args = sys.argv[1:]
project, log = Path(args[args.index("-projectPath") + 1]), Path(args[args.index("-logFile") + 1])
mode = os.environ["FAKE_UNITY_MODE"]
child = subprocess.Popen(["/bin/sleep", "300"]).pid if mode in ("hang", "cancel") else None
Path(os.environ["FAKE_UNITY_RECORD"]).write_text(json.dumps({
    "argv": args, "output": os.environ.get("GAMEPORT_VIDEO_SHADER_OUTPUT"), "cwd": os.getcwd(), "pid": os.getpid(),
    "pgid": os.getpgid(0), "child": child}))
script = project / "Assets/Editor/GamePorterVideoShader.cs"
if not (script.is_file() and "class GamePorterVideoShader" in script.read_text()
        and (project / "Packages/manifest.json").is_file()):
    log.write_text("fake Unity: the template project was not copied\n")
    sys.exit(3)
locked = project / "Library/Locked"  # Unity's own folders land in the copy; a read-only one must not stop clean-up
locked.mkdir(parents=True)
(locked / "file").write_text("x")
locked.chmod(0o500)
head = ("Unity Editor version: fake\n[Licensing::Module] Trying to connect to existing licensing client channel...\n"
        "[Licensing::Module] Successfully launched the LicensingClient (PId: 1)\n")
output = Path(os.environ["GAMEPORT_VIDEO_SHADER_OUTPUT"])
if mode == "ok":
    resources = output / "Contents/Resources/Data/Resources"
    resources.mkdir(parents=True)
    (resources / "unity_builtin_extra").write_bytes(b"fake unity_builtin_extra with Hidden/VideoDecodeOSX")
    log.write_text(head + "Build Finished, Result: Success.\nGAMEPORTER VIDEO SHADER: ok\nUnityEngine.Debug:Log (object)\n")
elif mode == "no-file":
    log.write_text(head + "GAMEPORTER VIDEO SHADER: ok\n")
elif mode == "license":
    log.write_text(head + "No valid Unity Editor license found. Please activate your license.\n")
    sys.exit(1)
elif mode == "compile-error":
    log.write_text(head + "Assets/Editor/GamePorterVideoShader.cs(12,9): error CS0246: The type or namespace name 'Nope' "
                   "could not be found\nScripts have compiler errors.\n")
    sys.exit(1)
elif mode == "build-failed":
    log.write_text(head + "Build Finished, Result: Failure.\nGAMEPORTER VIDEO SHADER: failed build Failed with 1 error(s)\n")
    sys.exit(1)
elif mode in ("hang", "cancel"):
    log.write_text(head)
    time.sleep(300)
'''


def fake_unity(folder):
    """A fake Unity.app/Contents; its MacOS/Unity runs FAKE_UNITY with this Python."""
    contents = Path(folder) / "Fake.app/Contents"
    (contents / "MacOS").mkdir(parents=True)
    (contents / "MacOS/fake_unity.py").write_text(FAKE_UNITY)
    unity = contents / "MacOS/Unity"
    unity.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "${{0%/*}}/fake_unity.py" "$@"\n')
    unity.chmod(0o755)
    return contents


def listing(folder):
    return sorted(p.relative_to(folder).as_posix() for p in Path(folder).rglob("*"))


def has_video_shader(path):
    return video_shader.MAC_VIDEO_SHADER.encode() in Path(path).read_bytes()


class VideoShaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cache, self.record = self.tmp / "cache", self.tmp / "record.json"
        self.home = self.cache / VERSION
        self.contents = fake_unity(self.tmp)
        for patch in (unittest.mock.patch.dict(os.environ, {"GAMEPORT_VIDEO_SHADER_CACHE": str(self.cache),
                                                            "FAKE_UNITY_RECORD": str(self.record)}),
                      unittest.mock.patch.multiple(video_shader, POLL=0.05, PROGRESS_EVERY=0.2)):
            patch.start()
            self.addCleanup(patch.stop)
        self.template = listing(video_shader.TEMPLATE)
        self.logged = []

    def build(self, mode, contains=has_video_shader, **kwargs):
        os.environ["FAKE_UNITY_MODE"] = mode  # restored by patch.dict
        return video_shader.build_video_shader(VERSION, self.contents, contains, log=self.logged.append, **kwargs)

    def fails(self, mode, **kwargs):
        with self.assertRaises(video_shader.VideoShaderError) as caught:
            self.build(mode, **kwargs)
        self.assert_clean()
        return caught.exception

    def ran(self):
        return json.loads(self.record.read_text())

    def assert_clean(self):
        """No work folder is left, only the cache's own files, and the template is unchanged."""
        self.assertLessEqual(set(os.listdir(self.home)), {"build.log", "info.json", video_shader.BUILTIN_EXTRA})
        self.assertEqual(listing(video_shader.TEMPLATE), self.template)

    def assert_gone(self, pid, group=False):
        deadline = time.monotonic() + 3
        while True:
            try:
                (os.killpg if group else os.kill)(pid, 0)
            except ProcessLookupError:
                return
            self.assertLess(time.monotonic(), deadline, f"{'group' if group else 'process'} {pid} is still running")
            time.sleep(0.05)

    def test_builds_and_caches(self):
        self.assertIsNone(video_shader.cached_video_shader(VERSION))
        path = self.build("ok")
        self.assertEqual(path, self.home / video_shader.BUILTIN_EXTRA)
        self.assertEqual(video_shader.cached_video_shader(VERSION), path)
        self.assertTrue(has_video_shader(path))
        info = json.loads((self.home / "info.json").read_text())
        self.assertEqual((info["unity"], info["editor"]), (VERSION, str(self.contents)))
        self.assertIsNotNone(datetime.datetime.fromisoformat(info["built_at"]).tzinfo)
        self.assertIsInstance(info["seconds"], int)
        self.assertIn("GAMEPORTER VIDEO SHADER: ok", (self.home / "build.log").read_text())
        self.assert_clean()
        self.assertEqual(len(self.logged), 2)

        ran = self.ran()
        project = Path(ran["argv"][ran["argv"].index("-projectPath") + 1])
        work = project.parent
        self.assertEqual((project.name, work.parent), ("project", self.home))
        self.assertTrue(work.name.startswith("work-"))
        self.assertEqual(ran["argv"], video_shader.unity_command("x", project, self.home / "build.log")[1:])
        self.assertEqual(ran["argv"], ["-batchmode", "-nographics", "-quit", "-projectPath", str(project),
                                       "-executeMethod", "GamePorterVideoShader.Build", "-logFile",
                                       str(self.home / "build.log"), "-buildTarget", "OSXUniversal"])
        self.assertEqual(ran["output"], str(work / "build/HelperBuild.app"))
        self.assertEqual(ran["cwd"], os.path.realpath(work))
        self.assertEqual(ran["pgid"], ran["pid"])  # its own process group

    def test_rebuild_replaces_the_cached_video_shader(self):
        self.home.mkdir(parents=True)
        (self.home / video_shader.BUILTIN_EXTRA).write_bytes(b"old")
        self.assertTrue(has_video_shader(self.build("ok")))

    def test_failed_rebuild_keeps_the_cached_video_shader(self):
        self.home.mkdir(parents=True)
        (self.home / video_shader.BUILTIN_EXTRA).write_bytes(b"old file")
        (self.home / "info.json").write_text('{"old": true}')
        for mode in ("license", "no-file", "hang"):
            with self.subTest(mode):
                self.fails(mode, timeout=1)
                self.assertEqual((self.home / video_shader.BUILTIN_EXTRA).read_bytes(), b"old file")
                self.assertEqual((self.home / "info.json").read_text(), '{"old": true}')
                self.assertEqual(video_shader.cached_video_shader(VERSION), self.home / video_shader.BUILTIN_EXTRA)

    def test_no_license(self):
        err = self.fails("license")
        self.assertEqual(str(err), f"Unity {VERSION} couldn't start because it has no active license. Open Unity "
                                   "Hub, sign in, then convert again.")
        self.assertIn("No valid Unity Editor license found", err.detail)
        self.assertIn(str(self.home / "build.log"), err.detail)
        self.assertIsNone(video_shader.cached_video_shader(VERSION))

    def test_script_compile_error(self):
        err = self.fails("compile-error")
        self.assertIn("setup script", str(err))
        self.assertIn("error CS0246", err.detail)

    def test_build_failed(self):
        err = self.fails("build-failed")
        self.assertIn("couldn't build the small Mac app", str(err))
        self.assertIn("helper script: failed build Failed with 1 error(s)", err.detail)

    def test_built_file_missing(self):
        self.assertIn("missing", str(self.fails("no-file")))
        self.assertIsNone(video_shader.cached_video_shader(VERSION))

    def test_without_the_video_shader(self):
        seen = []

        def contains(path):
            seen.append(Path(path))
            return False
        err = self.fails("ok", contains=contains)
        self.assertIn("doesn't contain the Mac video effect", str(err))
        self.assertEqual(seen[0].name, video_shader.BUILTIN_EXTRA)
        self.assertIn(self.home, seen[0].parents)  # checked inside the work folder, before it was cached
        self.assertNotEqual(seen[0].parent, self.home)
        self.assertIsNone(video_shader.cached_video_shader(VERSION))

    def test_reader_error_is_a_video_shader_error(self):
        def broken(path):
            raise ValueError("layout mismatch")
        self.assertIn("layout mismatch", self.fails("ok", contains=broken).detail)

    def test_timeout_stops_the_whole_group(self):
        started = time.monotonic()
        err = self.fails("hang", timeout=2)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn("didn't finish building the small Mac app within 2 seconds", str(err))
        ran = self.ran()
        self.assert_gone(ran["pgid"], group=True)
        self.assert_gone(ran["child"])

    def test_cancel_stops_unity(self):
        calls = []

        def cancel(seconds):
            calls.append(seconds)
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.build("cancel", progress=cancel)
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(calls[0], int)
        ran = self.ran()
        self.assert_gone(ran["pgid"], group=True)
        self.assert_gone(ran["child"])
        self.assert_clean()
        self.assertIsNone(video_shader.cached_video_shader(VERSION))

    def test_missing_editor(self):
        with self.assertRaises(video_shader.VideoShaderError) as caught:
            video_shader.build_video_shader(VERSION, self.tmp / "Missing.app/Contents", has_video_shader, log=self.logged.append)
        self.assertIn("program is missing", str(caught.exception))
        self.assertFalse(self.cache.exists())

    def test_version_is_never_a_path(self):
        self.assertIsNone(video_shader.cached_video_shader("../6000.0.61f1"))
        with self.assertRaises(video_shader.VideoShaderError):
            video_shader.build_video_shader("../x", self.contents, has_video_shader, log=self.logged.append)
        self.assertFalse(self.cache.exists())

    def test_cache_dir(self):
        self.assertEqual(video_shader.cache_dir(), self.cache)
        with unittest.mock.patch.dict(os.environ, {"GAMEPORT_VIDEO_SHADER_CACHE": ""}):
            self.assertEqual(video_shader.cache_dir(), video_shader.REPO / "tools" / "video-shaders")


class ExplainTests(unittest.TestCase):
    """Choosing the plain reason from Unity's log."""

    def explain(self, text, result=None, code=1):
        return video_shader._explain(VERSION, code, result, text, "/cache/build.log")[0]

    def test_reasons(self):
        token = "[Licensing::Module] Error: Access token is unavailable; failed to update\n"
        cases = [
            ("It looks like another Unity instance is running with this project open.", None, "another copy of Unity"),
            ("Canceling DisplayDialog: Project folder or disk is read only Please move the project folder", None,
             "can be written to"),
            ("Error building player because build target was unsupported", "failed build Failed with 1 error(s)",
             "Mac Build Support (Mono)"),
            ("LICENSE SYSTEM [2026121 10:0:0] No ULF license found.", None, "no active license"),
            (token, None, "no active license"),  # Unity stopped before the script ran
            (token, "failed build Failed with 1 error(s)", "couldn't build the small Mac app"),  # it ran: not license
            ("Unity Editor version: fake\n", None, "stopped before it could build"),
        ]
        for text, result, expected in cases:
            with self.subTest(text[:40]):
                self.assertIn(expected, self.explain(text, result))


if __name__ == "__main__":
    unittest.main()
