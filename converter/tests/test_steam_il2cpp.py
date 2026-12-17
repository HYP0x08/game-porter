"""Steam for IL2CPP games: the call table (gameport/steam_interop.py), choosing the Mac library and installing it
(steam.prepare_il2cpp_steam), the report, and pehost's call bridge (il2cpp/pehost/src/steam_bridge.c) built for arm64
and run against the table (steam_bridge_test.c)."""
import os
import platform
import re
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gameport import report, steam, steam_interop
from gameport.tools import REPO, STEAMWORKS_DIR, find_steam_mac_libraries
from tests.test_steam import compile_test_dylib, write_unitypackage

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "steam_interop_fixture.cs"
BRIDGE_TEST = HERE / "steam_bridge_test.c"
PEHOST_SRC = REPO / "converter" / "il2cpp" / "pehost" / "src"
PACKAGE_20 = STEAMWORKS_DIR / "Steamworks.NET_20.2.0.unitypackage"
PACKAGE_2025 = STEAMWORKS_DIR / "Steamworks.NET_2025.165.0.unitypackage"


def fixture_table(required=()):
    return steam_interop.build_table({"NativeMethods.cs": FIXTURE.read_text()}, "steam_interop_fixture", required)


def table_lines(text, kind):
    return {line.split()[1]: line.split()[2:] for line in text.splitlines() if line.startswith(kind + " ")}


def fixture_package(path):
    """A Steamworks.NET-like .unitypackage holding the fixture as NativeMethods.cs (and an Editor file to skip)."""
    return write_unitypackage(path, [
        ("Assets/com.rlabrecque.steamworks.net/Runtime/autogen/NativeMethods.cs", FIXTURE.read_bytes()),
        ("Assets/com.rlabrecque.steamworks.net/Editor/RedistInstall.cs", b"this is not C# the table reads {"),
    ])


def build_pe_with_exports(names):
    """A minimal PE32+ DLL whose export table names `names` (what steam.pe_exports reads)."""
    rva, raw = 0x1000, 0x200
    table = rva + 40
    strings, name_rvas = bytearray(), []
    for name in names:
        name_rvas.append(table + 4 * len(names) + len(strings))
        strings += name.encode() + b"\0"
    export_dir = struct.pack("<IIHHIIIIIII", 0, 0, 0, 0, 0, 1, len(names), len(names), 0, table, 0)
    section = export_dir + b"".join(struct.pack("<I", r) for r in name_rvas) + bytes(strings)
    dos = bytearray(0x80)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, 0x80)
    opt = bytearray(240)
    struct.pack_into("<H", opt, 0, 0x20B)
    struct.pack_into("<I", opt, 108, 16)
    struct.pack_into("<II", opt, 112, rva, len(section))  # data directory 0: exports
    sec = bytearray(40)
    sec[0:6] = b".edata"
    struct.pack_into("<IIII", sec, 8, len(section), rva, len(section), raw)
    headers = bytes(dos) + b"PE\0\0" + struct.pack("<HHIIIHH", 0x8664, 1, 0, 0, 0, 240, 0x2022) + bytes(opt)
    return (headers + bytes(sec)).ljust(raw, b"\0") + section


def game_assembly_naming(names):
    """Stand-in for GameAssembly.dll: IL2CPP keeps each P/Invoke's entry point as a C string among other data."""
    return b"MZ\x90\x00" + b"\x00".join([b"il2cpp", *[n.encode() for n in names], b"steam_api64", b"tail"]) + b"\x00"


class InteropTableTests(unittest.TestCase):
    """The table from Steamworks.NET-style C#: layouts on both sides, call signatures, callbacks, refusals."""

    @classmethod
    def setUpClass(cls):
        cls.text, cls.summary = fixture_table()
        rows = [line.split()[1:] for line in cls.text.splitlines() if line.startswith("struct ")]
        cls.structs = {r[1]: (int(r[2]), int(r[3]), int(r[4]), r[5], r[6:]) for r in rows}
        cls.ids = {r[1]: r[0] for r in rows}
        cls.fns = table_lines(cls.text, "fn")

    def struct(self, name):
        """(size on Windows, size on the Mac, alignment on the Mac, hfa, copies)"""
        return self.structs[name]

    def test_header_and_source(self):
        lines = self.text.splitlines()
        self.assertEqual(lines[:2], ["gameport-steam-interop 1", "source steam_interop_fixture"])

    def test_layouts_match_valves_on_both_sides(self):
        # CSteamID is packed to 1 in Valve's headers: offset 12 on both sides (Steamworks.NET: FieldOffset(12))
        self.assertEqual(self.struct("UserStatsReceived_t"), (24, 20, 4, "-", ["0:0:20"]))
        self.assertEqual(self.struct("SteamAPICallCompleted_t"), (16, 16, 4, "-", ["0:0:16"]))
        self.assertEqual(self.struct("LeaderboardScoreUploaded_t"), (32, 28, 4, "-", ["0:0:1", "8:4:13", "24:20:8"]))
        self.assertEqual(self.struct("LeaderboardEntry_t"), (32, 28, 4, "-", ["0:0:20", "24:20:8"]))
        self.assertEqual(self.struct("SteamPartyBeaconLocation_t"), (16, 12, 4, "-", ["0:0:4", "8:4:8"]))
        self.assertEqual(self.struct("RemoteStorageEnumerateUserSubscribedFilesResult_t"),
                         (616, 612, 4, "-", ["0:0:12", "16:12:600"]))  # Steamworks.NET's Packsize.Test sizes
        self.assertEqual(self.struct("SteamIPAddress_t"), (20, 20, 1, "-", ["0:0:20"]))  # Pack = 1
        self.assertEqual(self.struct("Hfa_t")[:4], (8, 8, 4, "f2"))  # `float x, y;` declares two fields

    def test_nested_structs_arrays_bools_and_strings(self):
        # byte, Inner_t, Inner_t[3], bool (I1), byte enum, byte[129] (a constant expression), double, ByValTStr 7,
        # bool (4-byte BOOL), ulong; a property in between is not a field
        self.assertEqual(self.struct("Outer_t"), (240, 212, 4, "-", [
            "0:0:1", "8:4:4", "16:8:12", "32:20:12", "48:32:12", "64:44:139", "208:184:15", "224:200:4", "232:204:8"]))

    def test_packing_sentinel(self):
        parsed = steam_interop.parse_sources({"NativeMethods.cs": FIXTURE.read_text()})
        lay = steam_interop.Layouts(parsed)
        sentinel = parsed["structs"]["ValvePackingSentinel_t"]
        self.assertEqual((lay.layout(sentinel, False)["size"], lay.layout(sentinel, True)["size"]), (32, 24))

    def test_signatures(self):
        sid = self.ids
        self.assertEqual(self.fns["t_float"], ["f32", "p", "p", "f32", "f64", "u8"])
        self.assertEqual(self.fns["t_many"], ["u64", "p", "u64", "u32", "u8", "s16", "u64", "u32", "u8", "f32", "u64",
                                              "u16", "s8", "s32"])
        self.assertEqual(self.fns["t_beacon"], ["u8", "p", "S" + sid["SteamPartyBeaconLocation_t"], "s32"])
        self.assertEqual(self.fns["t_ip"], ["S" + sid["SteamIPAddress_t"], "p", "u32"])
        self.assertEqual(self.fns["t_entry"], ["u8", "p", "u64", "s32", "R" + sid["LeaderboardEntry_t"] + "o", "p",
                                               "s32"])
        self.assertEqual(self.fns["t_hfa"], ["S" + sid["Hfa_t"], "p", "S" + sid["Hfa_t"], "f32"])
        self.assertEqual(self.fns["t_s8"], ["s32", "s8", "u8", "u64"])  # byte enum; CSteamID is its ulong
        self.assertEqual(self.fns["t_other_cb"], ["v", "p", "cb", "cb"])  # a delegate; m_pfn... by name
        self.assertEqual(self.fns["SteamAPI_ManualDispatch_GetNextCallback"], ["u8", "s32", "p"])

    def test_callbacks_and_refusals(self):
        callbacks = {int(line.split()[1]) for line in self.text.splitlines() if line.startswith("callback ")}
        self.assertEqual(callbacks, {703, 1101, 1106, 1150, 1151})
        self.assertEqual(self.summary["repacked_callbacks"], 4)  # all but SteamAPICallCompleted_t
        refused = table_lines(self.text, "nofn")
        self.assertIn("callback object", " ".join(refused["t_refused"]))
        self.assertIn("SteamPartyBeaconLocation_t", " ".join(refused["t_array"]))
        self.assertEqual(self.summary["refused_functions"], ["t_array", "t_refused"])
        self.assertNotIn("SteamEncryptedAppTicket_Other", self.fns)  # another library

    def test_functions_the_game_names_but_the_package_lacks(self):
        required = {"t_float", "SteamAPI_SteamUser_v023", "SteamAPI_SteamNetworkingUtils_SteamAPI_v004",
                    "SteamAPI_ISteamController_Init", "SteamAPI_SteamIPAddress_t_IsSet"}
        text, summary = fixture_table(required)
        fns, refused = table_lines(text, "fn"), table_lines(text, "nofn")
        self.assertEqual(fns["SteamAPI_SteamUser_v023"], ["p"])  # accessors take nothing and return a pointer
        self.assertEqual(fns["SteamAPI_SteamNetworkingUtils_SteamAPI_v004"], ["p"])
        self.assertEqual(summary["accessors"], ["SteamAPI_SteamNetworkingUtils_SteamAPI_v004", "SteamAPI_SteamUser_v023"])
        self.assertEqual(summary["undeclared"], ["SteamAPI_ISteamController_Init", "SteamAPI_SteamIPAddress_t_IsSet"])
        self.assertEqual(" ".join(refused["SteamAPI_ISteamController_Init"]), "isn't declared in steam_interop_fixture")
        self.assertEqual(summary["refused_functions"], ["t_array", "t_refused"])

    def test_unreadable_declarations_are_an_error_not_a_gap(self):
        broken = FIXTURE.read_text().replace(
            "internal const string NativeLibraryName = \"steam_api64\";",
            "internal const string NativeLibraryName = \"steam_api64\";\n"
            "\t\t[DllImport(NativeLibraryName, EntryPoint = \"t_broken\")]\n"
            "\t\tpublic static extern void t_broken(int a;\n")
        with self.assertRaisesRegex(steam_interop.InteropError, "DllImport"):
            steam_interop.build_table({"NativeMethods.cs": broken})

    def test_package_reading(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = fixture_package(Path(tmp) / "Steamworks.NET_9.9.9.unitypackage")
            sources = steam_interop.read_package_sources(pkg)
            self.assertEqual(set(sources), {"NativeMethods.cs"})
            summary = steam_interop.write_table(pkg, Path(tmp) / "out" / steam_interop.TABLE_NAME)
            text = (Path(tmp) / "out" / steam_interop.TABLE_NAME).read_text()
            self.assertIn("source Steamworks.NET_9.9.9.unitypackage", text)
            self.assertEqual(summary["functions"], 10 + 2)  # t_float and t_many included
            empty = write_unitypackage(Path(tmp) / "empty.unitypackage", [("Assets/Readme.txt", b"hi")])
            with self.assertRaisesRegex(steam_interop.InteropError, "NativeMethods.cs"):
                steam_interop.read_package_sources(empty)

    @unittest.skipUnless(PACKAGE_20.is_file(), "tools/steamworks-net/Steamworks.NET_20.2.0.unitypackage")
    def test_real_package_declares_every_import(self):
        text, summary = steam_interop.build_table(steam_interop.read_package_sources(PACKAGE_20), PACKAGE_20.name)
        self.assertEqual(summary["functions"] + len(summary["refused_functions"]), 945)  # every steam_api DllImport
        self.assertEqual((summary["callbacks"], summary["repacked_callbacks"]), (217, 80))
        fns = table_lines(text, "fn")
        self.assertEqual(fns["SteamAPI_SetTryCatchCallbacks"], ["v", "u8"])  # a [MarshalAs(I1)] bool parameter
        self.assertEqual(fns["SteamAPI_ISteamUserStats_GetAchievement"], ["u8", "p", "p", "p"])
        self.assertEqual(fns["SteamAPI_ISteamUtils_GetAPICallResult"], ["u8", "p", "u64", "p", "s32", "s32", "p"])


class GameAssemblySymbolTests(unittest.TestCase):
    def test_names_between_nul_bytes(self):
        exports = {"SteamAPI_Init", "SteamAPI_RunCallbacks", "SteamAPI_Shutdown", "SteamAPI_IsSteamRunning"}
        with tempfile.TemporaryDirectory() as tmp:
            ga = Path(tmp) / "GameAssembly.dll"
            ga.write_bytes(game_assembly_naming(["SteamAPI_Init", "SteamAPI_RunCallbacks"])
                           + b"xSteamAPI_Shutdown\x00SteamAPI_IsSteamRunningX\x00")
            self.assertEqual(steam.game_assembly_steam_symbols(ga, exports),
                             ({"SteamAPI_Init", "SteamAPI_RunCallbacks"}, True))
            ga.write_bytes(game_assembly_naming(["Unrelated"]))
            self.assertEqual(steam.game_assembly_steam_symbols(ga, exports), (exports, False))


@unittest.skipUnless(shutil.which("clang"), "clang builds the test libraries")
class PrepareIl2cppSteamTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.game = self.root / "Game"
        self.data = self.game / "Game_Data"
        (self.data / "Plugins/x86_64").mkdir(parents=True)
        (self.game / "steam_appid.txt").write_text("480\n")
        exports = ["SteamAPI_Init", "SteamAPI_Shutdown", "t_float", "SteamAPI_SteamUser_v023", "Unused_Export"]
        (self.data / "Plugins/x86_64/steam_api64.dll").write_bytes(build_pe_with_exports(exports))
        self.ga = self.game / "GameAssembly.dll"
        self.ga.write_bytes(game_assembly_naming(["SteamAPI_Init", "SteamAPI_Shutdown", "t_float",
                                                  "SteamAPI_SteamUser_v023"]))
        self.work = self.root / "work"
        self.work.mkdir()
        self.plugins = ["Plugins/x86_64/steam_api64.dll", "Plugins/x86_64/XInputInterface64.dll"]

    def candidate(self, name, symbols, package=True):
        folder = self.root / name
        (folder / "steam_api.bundle/Contents/MacOS").mkdir(parents=True)
        dylib = compile_test_dylib(folder / "steam_api.bundle/Contents/MacOS/libsteam_api.dylib", symbols)
        cand = {"bundle": folder / "steam_api.bundle", "dylib": dylib, "source": f"{name}.unitypackage"}
        if package:
            cand["package"] = fixture_package(folder / f"{name}.unitypackage")
        return cand

    def prepare(self, candidates):
        return steam.prepare_il2cpp_steam(self.data, self.plugins, self.work, candidates, self.ga)

    def test_installs_the_first_complete_library_with_its_table(self):
        everything = ["SteamAPI_Init", "SteamAPI_Shutdown", "t_float", "SteamAPI_SteamUser_v023"]
        newer = self.candidate("Steamworks.NET_2025.1.0", everything[1:])  # lacks SteamAPI_Init, like 2025.165.0
        older = self.candidate("Steamworks.NET_20.2.0", everything)
        r = self.prepare([newer, older])
        self.assertEqual(r["status"], "installed", r)
        self.assertEqual(r["source"], "Steamworks.NET_20.2.0.unitypackage")
        self.assertEqual(r["plugins"], {"steam_api64.bundle": older["bundle"]})
        self.assertEqual((r["replacements"], r["patched_structs"], r["patched_dlls"]), ({}, 0, []))  # nothing patched
        self.assertEqual(r["info_env"], {"SteamAppId": "480", "SteamGameId": "480"})
        self.assertEqual((r["checked_symbols"], r["symbols_from"]), (4, "GameAssembly.dll"))  # not Unused_Export
        self.assertEqual(r["replaced_plugins"], ["Plugins/x86_64/steam_api64.dll"])
        table = r["added"][steam_interop.TABLE_NAME]
        fns = table_lines(table.read_text(), "fn")
        self.assertEqual(fns["SteamAPI_SteamUser_v023"], ["p"])
        self.assertEqual(r["interop"]["undeclared"], ["SteamAPI_Init", "SteamAPI_Shutdown"])  # not in the fixture

    def test_a_library_without_its_package_cant_describe_the_calls(self):
        alone = self.candidate("manual", ["SteamAPI_Init", "SteamAPI_Shutdown", "t_float", "SteamAPI_SteamUser_v023"],
                               package=False)
        r = self.prepare([alone])
        self.assertEqual(r["status"], "no_interop_source")
        self.assertIn("Steamworks.NET package", r["reason"])
        self.assertFalse((self.work / "steam").exists())
        # a complete library that has its package is used instead
        r = self.prepare([alone, self.candidate("Steamworks.NET_20.2.0", ["SteamAPI_Init", "SteamAPI_Shutdown",
                                                                          "t_float", "SteamAPI_SteamUser_v023"])])
        self.assertEqual((r["status"], r["source"]), ("installed", "Steamworks.NET_20.2.0.unitypackage"))

    def test_mismatch_missing_library_unreadable_dll_and_no_steam(self):
        r = self.prepare([self.candidate("Steamworks.NET_1.0", ["SteamAPI_Init"])])
        self.assertEqual((r["status"], r["missing_symbols"], r["required_symbols"]), ("version_mismatch", 3, 4))
        self.assertEqual(self.prepare([])["status"], "no_mac_library")
        self.assertEqual(steam.prepare_il2cpp_steam(self.data, ["Plugins/x86_64/other.dll"], self.work, [],
                                                    self.ga)["status"], "not_used")
        (self.data / "Plugins/x86_64/steam_api64.dll").write_bytes(b"MZ but nothing else")
        r = self.prepare([])
        self.assertEqual(r["status"], "unreadable_bindings")
        self.assertIn("steam_api64.dll", r["unreadable"])

    def test_the_package_candidates_name_their_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = write_unitypackage(Path(tmp) / "Steamworks.NET_9.9.9.unitypackage", [
                ("Assets/Plugins/steam_api.bundle/Contents/MacOS/libsteam_api.dylib", b"\xcf\xfa\xed\xfe fake"),
            ])
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("GAMEPORT_STEAM_MAC_DYLIB", None)
                cands = find_steam_mac_libraries(steam_dir=tmp, cache_dir=Path(tmp) / "cache")
            self.assertEqual([(c["source"], c.get("package")) for c in cands], [(pkg.name, pkg)])

    @unittest.skipUnless(PACKAGE_20.is_file() and PACKAGE_2025.is_file(), "both Steamworks.NET packages")
    def test_real_packages_choose_20_2_0_for_a_game_that_calls_steamapi_init(self):
        named = ["SteamAPI_Init", "SteamAPI_RestartAppIfNecessary", "SteamAPI_ManualDispatch_GetNextCallback",
                 "SteamAPI_ISteamUtils_GetAPICallResult", "SteamAPI_SteamUser_v023"]
        (self.data / "Plugins/x86_64/steam_api64.dll").write_bytes(build_pe_with_exports(named))
        self.ga.write_bytes(game_assembly_naming(named))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GAMEPORT_STEAM_MAC_DYLIB", None)
            cands = find_steam_mac_libraries()
        r = self.prepare(cands)
        self.assertEqual((r["status"], r["source"]), ("installed", PACKAGE_20.name), r)
        self.assertEqual(r["interop"]["undeclared"], [])


class Il2cppSteamReportTests(unittest.TestCase):
    def report(self, step):
        return {"result": "built", "app": "/out/Game.app", "warnings": [], "manifest": {}, "validation": {},
                "steps": [step],
                "profile": {"product": "Game", "company": "Co", "unity": "6000.0.62f1", "backend": "il2cpp",
                            "video_clips": 0, "native_plugins": ["Plugins/x86_64/steam_api64.dll",
                                                                 "Plugins/x86_64/XInputInterface64.dll"]}}

    def test_installed(self):
        r = self.report({"name": "steam", "status": "installed", "bundles": ["steam_api64.bundle"],
                         "patched_structs": 0, "patched_dlls": [], "checked_symbols": 1005, "app_id": "1794680",
                         "app_id_source": "steam_appid.txt", "source": "Steamworks.NET_20.2.0.unitypackage",
                         "replaced_plugins": ["Plugins/x86_64/steam_api64.dll"], "symbols_from": "GameAssembly.dll",
                         "translated_functions": 968, "callbacks": 217, "repacked_callbacks": 80,
                         "refused_functions": ["SteamInternal_ContextInit"],
                         "undeclared_functions": [f"SteamAPI_ISteamController_F{i}" for i in range(12)]})
        s = report.summarize(r)
        did = " ".join(s["what_we_did"])
        self.assertIn("steam_api64.bundle", did)
        self.assertIn("968 Steam functions", did)
        self.assertIn("1794680", did)
        self.assertNotIn("data structure", did)  # nothing was patched
        missing = " ".join(s["whats_missing"])
        self.assertNotIn("steam_api64.dll", missing)
        self.assertIn("13 Steam functions", missing)
        self.assertIn("XInputInterface64.dll", missing)
        r["summary"] = s
        md = "\n".join(report.markdown(r))
        self.assertIn("SteamInternal_ContextInit", md)
        self.assertIn("SteamAPI_ISteamController_F9", md)
        self.assertNotIn("SteamAPI_ISteamController_F10", md)
        self.assertIn("and 2 more functions", md)

    def test_no_interop_source(self):
        r = self.report({"name": "steam", "status": "no_interop_source", "required_symbols": 1005,
                         "source": "local.json (libsteam_api.dylib)",
                         "reason": "local.json (libsteam_api.dylib) has every Steam function the game names, but "
                                   "not the Steamworks.NET package it comes from, whose C# describes the calls"})
        missing = " ".join(report.summarize(r)["whats_missing"])
        self.assertIn("tools/steamworks-net", missing)
        self.assertIn("Windows-only file: steam_api64.dll", missing)


@unittest.skipUnless(shutil.which("clang") and platform.machine() == "arm64", "an arm64 Mac with clang")
class SteamBridgeTests(unittest.TestCase):
    """steam_bridge.c against clang's own layouts of Valve's structs, calling arm64 functions the way the game's
    translated Windows code calls them."""

    def test_bridge(self):
        with tempfile.TemporaryDirectory() as tmp:
            table = Path(tmp) / steam_interop.TABLE_NAME
            table.write_text(fixture_table()[0])
            exe = Path(tmp) / "steam_bridge_test"
            build = subprocess.run(
                ["clang", "-arch", "arm64", "-std=gnu11", "-O1", "-g", "-Wall", "-Wextra", "-Werror",
                 "-I", str(PEHOST_SRC), str(PEHOST_SRC / "steam_bridge.c"), str(BRIDGE_TEST), "-lffi", "-o", str(exe)],
                capture_output=True, text=True)
            self.assertEqual(build.returncode, 0, build.stderr)
            run = subprocess.run([str(exe), str(table)], capture_output=True, text=True, timeout=60)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertRegex(run.stdout, r"\d+ checks, 0 failed")
            self.assertGreater(int(re.search(r"(\d+) checks", run.stdout).group(1)), 150)


if __name__ == "__main__":
    unittest.main()
