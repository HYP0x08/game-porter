"""Where the converter finds its files (gameport/paths.py): the user's data in $GAMEPORT_DATA_DIR, and the helper
programs and iced-x86 that the standalone app carries next to converter/.

    PYTHONPATH=converter python3 -m unittest tests.test_standalone -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gameport import il2cpp, paths, preflight, report, tools, validate, video_shader
from gameport.tools import ToolError
from tests.test_fmod import needs_clang
from tests.test_preflight import PreflightTest

TOOLS = {"GAMEPORT_HLSLCC": "hlslcc_cli", "GAMEPORT_METALCHECK": "metalcheck", "GAMEPORT_LAUNCHER": "gameport-launcher"}
HAS_CLT = subprocess.run(["/usr/bin/xcode-select", "-p"], capture_output=True).returncode == 0
ASK = """
import json, sys
from gameport import il2cpp, tools, translate, validate, video_shader
print(json.dumps({"hlslcc": tools.find_hlslcc(), "default_hlslcc": translate.DEFAULT_HLSLCC,
                  "metalcheck": validate.find_metalcheck(), "launcher": tools.find_launcher(),
                  "lift": str(il2cpp.LIFT), "pehost": str(il2cpp.PEHOST), "template": str(video_shader.TEMPLATE),
                  "build": il2cpp.find_build_tools() if "build" in sys.argv else None}))
"""


def without_gameport():
    """This environment without any GAMEPORT_* setting."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GAMEPORT_")}


def program(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def fake_pydeps(folder):
    """A folder that has an importable stand-in for iced-x86."""
    (folder / "iced_x86").mkdir(parents=True)
    (folder / "iced_x86/__init__.py").write_text("")
    (folder / "iced_x86/_iced_x86_py.abi3.so").write_bytes(b"")
    return folder


class TempTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        patch = mock.patch.dict(os.environ, without_gameport(), clear=True)
        patch.start()
        self.addCleanup(patch.stop)


class DataDirTests(PreflightTest):
    """With $GAMEPORT_DATA_DIR set, nothing is read from or written to tools/ (here: PreflightTest's stand-ins)."""

    def setUp(self):
        super().setUp()
        self.data = self.root / "Application Support/Game Porter"  # made when something is first written
        os.environ["GAMEPORT_DATA_DIR"] = str(self.data)  # PreflightTest restores the environment

    @needs_clang
    def test_packages_are_installed_and_found_there(self):
        downloads = self.root / "Downloads"
        for kind, make, folder, find in (
                ("steam", self.steam_package, "steamworks-net", tools.find_steam_mac_libraries),
                ("fmod", self.fmod_package, "fmod", tools.find_fmod_mac_libraries)):
            with self.subTest(kind):
                package = make(downloads / f"{kind}.unitypackage")
                answer = preflight.install_package(kind, package)
                self.assertEqual(answer["installed_to"], str(self.data / folder / package.name))
                self.assertEqual([c["source"] for c in find()], [package.name])
                self.assertTrue((self.data / folder / ".extracted" / kind).is_dir())
        self.assertFalse((self.root / "tools").exists())

    def test_packages_in_tools_are_not_used(self):
        (self.steam_dir / "steam_api.bundle/Contents/MacOS").mkdir(parents=True)
        (self.steam_dir / "steam_api.bundle/Contents/MacOS/libsteam_api.dylib").write_bytes(b"x")
        self.assertEqual(tools.find_steam_mac_libraries(), [])
        del os.environ["GAMEPORT_DATA_DIR"]
        self.assertEqual(len(tools.find_steam_mac_libraries()), 1)

    def test_preflight_names_that_folder(self):
        steam_game, fmod_game = self.steam_game(), self.fmod_game()
        answer = self.check({**steam_game["plugins"], **fmod_game["plugins"]},
                            managed={**steam_game["managed"], **fmod_game["managed"]})
        for id, folder in (("steam", "steamworks-net"), ("fmod", "fmod")):
            action = self.need(answer, id)["action"]
            self.assertEqual(action["install_dir"], str(self.data / folder))
            self.assertIn(str(self.data / folder), action["instructions"])

    def test_settings(self):
        self.assertEqual(tools.load_config(), {})
        self.data.mkdir(parents=True)
        (self.data / "local.json").write_text(json.dumps({"unity_roots": ["/x"]}))
        self.assertEqual(tools.load_config(), {"unity_roots": ["/x"]})
        (self.data / "local.json").write_text("{")
        with self.assertRaisesRegex(ValueError, "Application Support/Game Porter/local.json"):
            preflight._read_config(None)

    def test_video_shader_cache(self):
        self.assertEqual(video_shader.cache_dir(), self.data / "video-shaders")
        with mock.patch.dict(os.environ, {"GAMEPORT_VIDEO_SHADER_CACHE": "/elsewhere"}):
            self.assertEqual(video_shader.cache_dir(), Path("/elsewhere"))

    def test_il2cpp_environment(self):
        self.assertIn((self.data / "il2cpp/venv/bin/python", None), il2cpp.lift_pythons())

    def test_the_report_names_that_folder(self):
        with mock.patch.object(paths.Path, "home", return_value=self.root):
            note = report._fmod_note({"status": "no_mac_library", "game_version": "2.02.07"}, [])
        self.assertIn("in ~/Application Support/Game Porter/fmod", note)

    def test_an_empty_setting_means_the_checkout(self):
        os.environ["GAMEPORT_DATA_DIR"] = ""
        self.assertEqual(tools.local_config(), tools.LOCAL_CONFIG)
        self.assertEqual((tools.package_dir("steam"), tools.package_dir("fmod")), (self.steam_dir, self.fmod_dir))
        self.assertEqual(video_shader.cache_dir(), paths.REPO / "tools/video-shaders")


class BundledToolTests(TempTest):
    """A copy of the converter in a folder laid out like GamePorter.app/Contents/Resources, away from the checkout."""

    def setUp(self):
        super().setUp()
        self.resources = self.tmp / "Game Porter.app/Contents/Resources"
        shutil.copytree(paths.CONVERTER_ROOT / "gameport", self.resources / "converter/gameport",
                        ignore=shutil.ignore_patterns("__pycache__"))

    def ask(self, *argv, **env):
        run = subprocess.run([sys.executable, "-c", ASK, *argv], cwd=self.resources / "converter", text=True,
                             capture_output=True, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH="", **env))
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def test_programs_come_from_bin(self):
        built = {name: str(program(self.resources / "bin" / name)) for name in TOOLS.values()}
        found = self.ask()
        self.assertEqual(found["hlslcc"], built["hlslcc_cli"])
        self.assertEqual(found["default_hlslcc"], built["hlslcc_cli"])
        self.assertEqual(found["metalcheck"], built["metalcheck"])
        self.assertEqual(found["launcher"], built["gameport-launcher"])

    def test_the_environment_comes_first(self):
        for name in TOOLS.values():
            program(self.resources / "bin" / name)
        other = {variable: str(program(self.tmp / "other" / name)) for variable, name in TOOLS.items()}
        found = self.ask(**other)
        self.assertEqual([found["hlslcc"], found["default_hlslcc"], found["metalcheck"], found["launcher"]],
                         [other["GAMEPORT_HLSLCC"]] * 2 + [other["GAMEPORT_METALCHECK"], other["GAMEPORT_LAUNCHER"]])

    def test_its_own_files_are_found_next_to_it(self):
        program(self.resources / "bin/hlslcc_cli")
        found, converter = self.ask(), self.resources / "converter"
        self.assertEqual((found["lift"], found["pehost"], found["template"]),
                         (str(converter / "il2cpp/lift"), str(converter / "il2cpp/pehost"),
                          str(converter / "video-shader-project")))

    @unittest.skipUnless(HAS_CLT, "Apple's Command Line Tools are not installed")
    @unittest.skipUnless(sys.version_info >= (3, 11), "the lifter needs Python 3.11")
    def test_iced_comes_from_pydeps(self):
        program(self.resources / "bin/hlslcc_cli")
        pydeps = fake_pydeps(self.resources / "pydeps")
        build = self.ask("build")["build"]
        self.assertEqual((build["lift_python"], build["lift_pythonpath"]), (sys.executable, str(pydeps)))


class CheckoutToolTests(TempTest):
    def test_programs_come_from_tools_in_a_checkout(self):
        for variable, name, rel in (("GAMEPORT_HLSLCC", "hlslcc_cli", "hlslcc/build/hlslcc_cli"),
                                    ("GAMEPORT_METALCHECK", "metalcheck", "metalcheck/metalcheck"),
                                    ("GAMEPORT_LAUNCHER", "gameport-launcher", "launcher/gameport-launcher")):
            self.assertEqual(paths.tool_path(variable, name, rel), str(paths.REPO / "tools" / rel))

    def test_a_missing_shader_translator_says_what_to_run(self):
        with mock.patch.dict(os.environ, {"GAMEPORT_HLSLCC": str(self.tmp / "none")}):
            with self.assertRaisesRegex(ToolError, r"zsh setup\.sh \(or converter/helpers/build_hlslcc\.sh\)"):
                tools.find_hlslcc()
        with mock.patch.dict(os.environ, {"GAMEPORT_METALCHECK": str(self.tmp / "none")}):
            self.assertIsNone(validate.find_metalcheck())


class LiftPythonTests(TempTest):
    """Which Python runs the lifter."""

    @unittest.skipUnless(HAS_CLT, "Apple's Command Line Tools are not installed")
    @unittest.skipUnless(sys.version_info >= (3, 11), "the lifter needs Python 3.11")
    def test_the_pythonpath_setting_is_used_and_checked(self):
        pydeps = fake_pydeps(self.tmp / "py deps")
        os.environ["GAMEPORT_LIFT_PYTHONPATH"] = str(pydeps)
        found = il2cpp.find_build_tools()
        self.assertEqual((found["lift_python"], found["lift_pythonpath"]), (sys.executable, str(pydeps)))
        self.assertEqual(list(pydeps.rglob("__pycache__")), [])  # nothing is written into a signed app

    @unittest.skipUnless(HAS_CLT, "Apple's Command Line Tools are not installed")
    def test_a_broken_iced_is_not_used(self):
        pydeps = fake_pydeps(self.tmp / "pydeps")
        (pydeps / "iced_x86/__init__.py").write_text("raise ImportError('broken')")
        os.environ["GAMEPORT_LIFT_PYTHONPATH"] = str(pydeps)
        with mock.patch.object(il2cpp, "LIFT_PYTHON", self.tmp / "none"), self.assertRaises(ToolError):
            il2cpp.find_build_tools()

    @unittest.skipUnless(HAS_CLT, "Apple's Command Line Tools are not installed")
    def test_without_a_new_enough_python_the_app_asks_for_one(self):
        os.environ["GAMEPORT_LIFT_PYTHONPATH"] = str(fake_pydeps(self.tmp / "pydeps"))
        with mock.patch.object(il2cpp, "_can_lift", return_value=False):
            with self.assertRaisesRegex(ToolError, r"needs Python 3\.11 or newer"):
                il2cpp.find_build_tools()

    def test_order(self):
        venv = [(il2cpp.LIFT_PYTHON, None)]
        with mock.patch.object(il2cpp, "bundled_pydeps", return_value=None):
            self.assertEqual(il2cpp.lift_pythons(), venv)
            os.environ["GAMEPORT_DATA_DIR"] = str(self.tmp)
            self.assertEqual(il2cpp.lift_pythons(), [(self.tmp / "il2cpp/venv/bin/python", None)] + venv)
        pydeps = fake_pydeps(self.tmp / "pydeps")
        os.environ["GAMEPORT_LIFT_PYTHONPATH"] = str(pydeps)
        found = il2cpp.lift_pythons()
        self.assertEqual((found[0], found[-1:]), ((sys.executable, pydeps), venv))
        os.environ["GAMEPORT_LIFT_PYTHON"] = "/chosen/python"
        self.assertEqual(il2cpp.lift_pythons(), [("/chosen/python", pydeps), ("/chosen/python", None)])

    def test_the_lifter_runs_with_it(self):
        with mock.patch.object(il2cpp, "_run") as run, mock.patch.object(il2cpp, "lift_summary", side_effect=KeyError):
            with self.assertRaises(KeyError):  # stops after the lifter
                il2cpp.build(self.tmp / "GameAssembly.dll", {"clang": "clang", "sdk": "/", "api_header": "/h",
                                                              "lift_python": "/py", "lift_pythonpath": "/deps"},
                             self.tmp / "work")
        argv, *_, env = run.call_args.args
        self.assertEqual((argv[0], argv[1]), ("/py", il2cpp.LIFT / "lift.py"))
        self.assertEqual((env["PYTHONPATH"], env["PYTHONDONTWRITEBYTECODE"]), ("/deps", "1"))


if __name__ == "__main__":
    unittest.main()
