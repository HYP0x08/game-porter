"""IL2CPP games: inspection, the IL2CPP player template, the build tools check and the boot test's log lines.

    python3 -m unittest tests.test_il2cpp

The translation itself (il2cpp.build, about a minute) is checked end to end on Lantern Run: see converter/README.md.
"""
import json
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gameport import il2cpp, validate
from gameport.assemble import Template, assemble
from gameport.inspect_game import blockers, inspect
from gameport.tools import ToolError
from tests.test_assemble import fake_unity
from tests.test_inspect import serialized_file


def pe_file(machine):
    """The start of a Windows PE file for `machine` (0x8664 x64, 0x14C x86), as far as pe_machine() reads it."""
    head = bytearray(0x100)
    head[:2] = b"MZ"
    struct.pack_into("<I", head, 0x3C, 0x80)
    head[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<H", head, 0x84, machine)
    return bytes(head)


def il2cpp_game(root, game_assembly=0x8664):
    """A Windows IL2CPP game folder: no Managed folder; its code is GameAssembly.dll (None: missing)."""
    data = root / "Game" / "Game_Data"
    (data / "il2cpp_data/Metadata").mkdir(parents=True)
    (data / "il2cpp_data/Metadata/global-metadata.dat").write_bytes(b"metadata")
    (data / "app.info").write_text("Company\nGame")
    for name in ("globalgamemanagers", "level0"):
        (data / name).write_bytes(serialized_file(22, "6000.3.24f1"))
    (data / "ScriptingAssemblies.json").write_text(json.dumps({
        "names": ["Assembly-CSharp.dll", "UnityEngine.CoreModule.dll", "UnityEngine.AMDModule.dll",
                  "UnityEngine.UI.dll"], "types": [16, 2, 2, 16]}))
    (root / "Game/UnityPlayer.dll").write_bytes(pe_file(0x8664))
    if game_assembly:
        (root / "Game/GameAssembly.dll").write_bytes(pe_file(game_assembly))
    return root / "Game"


def add_il2cpp_player(unity):
    """The IL2CPP parts of a fake Unity install: the player template and the engine modules it has."""
    mss = unity / "PlaybackEngines/MacStandaloneSupport/Variations"
    shutil.copytree(mss / "macos_arm64_player_nondevelopment_mono", mss / "macos_arm64_player_nondevelopment_il2cpp")
    (mss / "macos_arm64_player_nondevelopment_il2cpp/UnityPlayer.app/Contents/Frameworks").mkdir()
    (mss / "il2cpp/Managed").mkdir(parents=True)
    (mss / "il2cpp/Managed/UnityEngine.CoreModule.dll").write_bytes(b"MZ")


class InspectTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_an_x64_il2cpp_game_is_supported(self):
        profile = inspect(il2cpp_game(self.root))
        self.assertEqual(profile["backend"], "il2cpp")
        self.assertEqual(profile["game_assembly_architecture"], "x64")
        self.assertEqual(blockers(profile), [])

    def test_a_missing_game_assembly_is_a_plain_reason(self):
        problems = blockers(inspect(il2cpp_game(self.root, game_assembly=None)))
        self.assertEqual(len(problems), 1)
        self.assertIn("GameAssembly.dll", problems[0])

    def test_32_bit_code_is_a_plain_reason(self):
        problems = blockers(inspect(il2cpp_game(self.root, game_assembly=0x14C)))
        self.assertEqual(len(problems), 1)
        self.assertIn("only 64-bit (x64) code", problems[0])


class AssembleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.unity = fake_unity(self.root)
        add_il2cpp_player(self.unity)
        self.game = il2cpp_game(self.root)
        dylib = self.root / "GameAssembly.dylib"
        dylib.write_bytes(b"translated code")
        self.app = self.root / "Game.app"
        self.manifest = assemble(self.game / "Game_Data", Template(self.unity, "il2cpp"), self.app,
                                 frameworks={"GameAssembly.dylib": dylib,
                                             "GameAssembly.dll": self.game / "GameAssembly.dll"})

    def test_the_code_goes_into_frameworks(self):
        frameworks = self.app / "Contents/Frameworks"
        self.assertEqual((frameworks / "GameAssembly.dylib").read_bytes(), b"translated code")
        self.assertEqual((frameworks / "GameAssembly.dll").read_bytes(), pe_file(0x8664))
        self.assertEqual(sorted(self.manifest["frameworks"]), ["GameAssembly.dll", "GameAssembly.dylib"])

    def test_no_mono_configuration(self):
        self.assertFalse((self.app / "Contents/MonoBleedingEdge").exists())

    def test_metadata_is_copied_unchanged(self):
        self.assertEqual((self.app / "Contents/Resources/Data/il2cpp_data/Metadata/global-metadata.dat").read_bytes(),
                         b"metadata")

    def test_scripting_assemblies_keep_everything_the_mac_player_can_load(self):
        doc = json.loads((self.app / "Contents/Resources/Data/ScriptingAssemblies.json").read_text())
        self.assertEqual(doc, {"names": ["Assembly-CSharp.dll", "UnityEngine.CoreModule.dll", "UnityEngine.UI.dll"],
                               "types": [16, 2, 16]})


class ToolchainTests(unittest.TestCase):
    def test_missing_command_line_tools_say_how_to_install_them(self):
        failed = mock.Mock(returncode=2, stdout="")
        with mock.patch("gameport.il2cpp.subprocess.run", return_value=failed):
            with self.assertRaises(ToolError) as caught:
                il2cpp.find_toolchain("/nonexistent", "6000.3.24f1")
        self.assertIn("xcode-select --install", str(caught.exception))

    def test_a_missing_translator_says_how_to_set_it_up(self):
        if not Path("/usr/bin/xcode-select").is_file() or not il2cpp.subprocess.run(
                ["/usr/bin/xcode-select", "-p"], capture_output=True).returncode == 0:
            self.skipTest("Apple's Command Line Tools are not installed")
        with self.assertRaises(ToolError) as caught:
            il2cpp.find_toolchain("/nonexistent", "6000.3.24f1", lift_python="/nonexistent/python")
        self.assertIn("setup_il2cpp.sh", str(caught.exception))

    def toolchain_with_header(self, rel):
        """find_toolchain on a Unity install that has il2cpp-api-functions.h at rel (None: nowhere), with working
        Command Line Tools and translator."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / "dev").mkdir()
        (root / "sdk").mkdir()
        unity = root / "Unity.app/Contents"
        unity.mkdir(parents=True)
        if rel:
            (unity / rel).parent.mkdir(parents=True)
            (unity / rel).write_text("// il2cpp api")

        def run(argv, **kw):
            out = {"--find": sys.executable, "--show-sdk-path": str(root / "sdk"), "-p": str(root / "dev")}
            return mock.Mock(returncode=0, stdout=out.get(argv[1], "") + "\n")
        with mock.patch("gameport.il2cpp.subprocess.run", side_effect=run):
            return il2cpp.find_toolchain(unity, "6000.0.62f1", lift_python=sys.executable)

    def test_the_api_header_is_found_where_unity_6000_3_keeps_it(self):
        rel = "Resources/Scripting/il2cpp/libil2cpp/il2cpp-api-functions.h"
        tools = self.toolchain_with_header(rel)
        self.assertTrue(tools["api_header"].endswith("/Contents/" + rel))

    def test_the_api_header_is_found_where_unity_2020_to_6000_0_keeps_it(self):
        rel = "il2cpp/libil2cpp/il2cpp-api-functions.h"
        tools = self.toolchain_with_header(rel)
        self.assertTrue(tools["api_header"].endswith("/Contents/" + rel))

    def test_a_missing_api_header_says_to_reinstall_unity(self):
        with self.assertRaises(ToolError) as caught:
            self.toolchain_with_header(None)
        self.assertIn("Reinstall this Unity version", str(caught.exception))


class LifterSemanticsTests(unittest.TestCase):
    def test_lifted_instructions_compute_what_x86_does(self):
        """converter/il2cpp/lift/test_sem.py: lifted x86 instructions compiled for arm64 and run, against Python's
        expected values and (with Rosetta) the same code run as x86-64. It needs the lifter's Python (iced-x86)."""
        if not il2cpp.LIFT_PYTHON.is_file() or platform.machine() != "arm64" or not shutil.which("clang"):
            self.skipTest("needs Apple Silicon, clang and tools/il2cpp/venv (converter/helpers/setup_il2cpp.sh)")
        p = subprocess.run([str(il2cpp.LIFT_PYTHON), "-m", "unittest", "test_sem"], cwd=il2cpp.LIFT,
                           capture_output=True, text=True, timeout=600)
        self.assertEqual(p.returncode, 0, p.stdout[-3000:] + p.stderr[-6000:])


class LiftSummaryTests(unittest.TestCase):
    def test_breakpoints_and_fail_fast_are_not_counted_as_unsupported(self):
        report = Path(tempfile.mkdtemp()) / "lift_report.txt"
        self.addCleanup(shutil.rmtree, report.parent)
        report.write_text("functions 28997\ninstructions 1610329\nunsupported instruction sites 22775 (1.414%)\n"
                          "patchable entries 28760\ntop unsupported:\n   20873 no semantics for int3\n"
                          "     310 no semantics for int\n     157 no semantics for vmovsd\n")
        self.assertEqual(il2cpp.lift_summary(report),
                         {"functions": 28997, "instructions": 1610329, "unsupported": 1592})


class BootLogTests(unittest.TestCase):
    LOG = ("[pehost 0100] GameAssembly.dylib: /x/Game.app/Contents/Frameworks/GameAssembly.dll, 241 of 241 il2cpp "
           "exports (0 missing); DllMain(PROCESS_ATTACH)\nInitialize engine version: 6000.3.24f1 (x)\n"
           "[Subsystems] Discovering subsystems at path /x/Game.app/Contents/Resources/Data/UnitySubsystems\n"
           "Initializing Metal device caps: Apple M9 Test\nUnloadTime: 3.07 ms\n")

    def scan(self, text, markers):
        log = validate.PlayerLog(markers)
        log.feed(text)
        log.close()
        return log

    def test_the_translated_code_loading_counts_as_scripts(self):
        log = self.scan(self.LOG, validate.IL2CPP_MARKERS)
        self.assertEqual(log.milestones(), {"engine": True, "metal": True, "scripts": True, "scene": True})
        self.assertFalse(self.scan(self.LOG, validate.MARKERS).milestones()["scripts"])

    def test_the_data_path_comes_from_the_subsystems_line(self):
        self.assertEqual(self.scan(self.LOG, validate.IL2CPP_MARKERS).mono_path,
                         "/x/Game.app/Contents/Resources/Data/UnitySubsystems")

    def test_translated_code_crashes_and_missing_windows_functions_count_as_crashes(self):
        log = self.scan("\n[pehost] CRASH: signal 11 (Segmentation fault: 11), fault address 0x0\n"
                        "[pehost 0100] UNIMPLEMENTED KERNEL32.dll!GetFoo(0x1, 0x2, ...) called from F_1\n",
                        validate.IL2CPP_MARKERS)
        self.assertEqual(len(log.crash), 2)


if __name__ == "__main__":
    unittest.main()
