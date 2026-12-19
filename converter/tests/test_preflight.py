"""The check before a conversion (gameport/preflight.py): what each game needs, adding packages, the command line, and
where convert() stops.

    PYTHONPATH=converter python3 -m unittest tests.test_preflight -v
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gameport import convert as conv
from gameport import il2cpp, preflight, steam, tools
from gameport.tools import REPO, ToolError, find_fmod_mac_libraries, find_steam_mac_libraries
from tests.test_assemble import fake_unity
from tests.test_fmod import (CALLS, MAC_LIB, RESONANCE, RESONANCE_DLL, STUDIO_DLL, bundle_entries, fmod_assembly,
                             make_bundle, needs_clang, version_cs, version_resource)
from tests.test_il2cpp import add_il2cpp_player, il2cpp_game
from tests.test_inspect import windows_game
from tests.test_steam import build_synthetic_dotnet_dll, compile_test_dylib, write_unitypackage
from tests.test_steam_il2cpp import build_pe_with_exports, game_assembly_naming

UNITY = "6000.3.24f1"  # fake_unity's version
STEAM_DLL = "Plugins/x86_64/steam_api64.dll"
STEAM_CALLS = ("SteamAPI_Init", "SteamAPI_Shutdown")
STEAM_BUNDLE = "Assets/com.rlabrecque.steamworks.net/Plugins/steam_api.bundle/Contents"
REQUIREMENT = {"id", "name", "kind", "status", "blocking", "overridable", "summary", "detail", "version_needed",
               "files", "action"}
ACTION = {"kind", "label", "instructions", "url", "install_dir", "accept_extensions"}


def snapshot(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() if p.is_file() else None for p in Path(folder).rglob("*")}


class PreflightTest(unittest.TestCase):
    """A fake Unity install, and empty package folders in place of tools/."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.steam_dir, self.fmod_dir = self.root / "tools/steamworks-net", self.root / "tools/fmod"
        self.unity = fake_unity(self.root)
        add_il2cpp_player(self.unity)
        env = {k: v for k, v in os.environ.items()
               if k not in ("GAMEPORT_STEAM_MAC_DYLIB", "GAMEPORT_FMOD_MAC_DIR", "GAMEPORT_DATA_DIR")}
        self.find_unity = mock.Mock(return_value=self.unity)
        self.find_toolchain = mock.Mock(return_value={})
        for patch in (mock.patch.dict(os.environ, env, clear=True),
                      mock.patch.multiple(tools, STEAMWORKS_DIR=self.steam_dir, FMOD_DIR=self.fmod_dir),
                      mock.patch.multiple(preflight, find_unity=self.find_unity, find_layouts=mock.DEFAULT,
                                          find_hlslcc=mock.DEFAULT),
                      mock.patch.multiple(il2cpp, find_toolchain=self.find_toolchain,
                                          find_build_tools=mock.DEFAULT)):
            patch.start()
            self.addCleanup(patch.stop)

    def game(self, plugins=(), backend="mono", managed=()):
        """A game with native plug-ins ({Data-relative path: bytes}, or just the paths)."""
        game = il2cpp_game(self.root) if backend == "il2cpp" else windows_game(self.root, 22, UNITY)
        files = dict(plugins) if isinstance(plugins, dict) else {p: b"MZ" for p in plugins}
        for rel, content in {**files, **{f"Managed/{n}": d for n, d in dict(managed).items()}}.items():
            (game / "Game_Data" / rel).parent.mkdir(parents=True, exist_ok=True)
            (game / "Game_Data" / rel).write_bytes(content)
        return game

    def check(self, *args, config=None, **kw):
        game = self.game(*args, **kw)
        before = snapshot(game)
        answer = preflight.preflight(game, config or {})
        self.assertEqual(snapshot(game), before)  # the input is never touched
        self.check_shape(answer)
        return answer

    def check_shape(self, answer):
        """The contract the SwiftUI app decodes."""
        json.dumps(answer)
        self.assertEqual(set(answer), {"ok", "can_override", "game", "requirements", "blockers", "missing_packages",
                                       "unsupported_packages", "warnings"})
        self.assertEqual(set(answer["game"]), {"product", "company", "unity", "backend", "architecture",
                                               "packed_data", "shader_count", "video_clips"})
        needs = answer["requirements"]
        self.assertEqual(len({r["id"] for r in needs}), len(needs), "ids are unique")
        for r in needs:
            self.assertEqual(set(r), REQUIREMENT)
            self.assertEqual(r["blocking"], r["status"] in ("missing", "unsupported"), r)
            self.assertEqual(r["overridable"], r["kind"] in ("package", "plugin"), r)
            self.assertEqual(r["action"] is not None, r["status"] == "missing", r)
            if r["action"]:
                self.assertEqual(set(r["action"]), ACTION)
        blocking = [r for r in needs if r["blocking"]]
        self.assertEqual(answer["ok"], not blocking)
        self.assertEqual(answer["can_override"], bool(blocking) and all(r["overridable"] for r in blocking))
        self.assertEqual(len(blocking), sum(len(answer[k]) for k in ("blockers", "missing_packages",
                                                                     "unsupported_packages")))

    def need(self, answer, id):
        return next(r for r in answer["requirements"] if r["id"] == id)

    def fmod_game(self, version="2.2.7", extra=()):
        return dict(plugins={STUDIO_DLL: build_pe_with_exports(CALLS) + version_resource(version),
                             **{p: build_pe_with_exports(RESONANCE) for p in extra}},
                    managed={"FMODUnity.dll": fmod_assembly({"fmodstudio": CALLS})})

    def steam_game(self, dll_version="08.02.21.95"):
        dll = build_synthetic_dotnet_dll(
            typedefs=[("Steamworks", "NativeMethods"), ("Steamworks", "Entry_t")], class_layouts=[(8, 40, 2)],
            methods=list(STEAM_CALLS), modrefs=["steam_api64"],
            implmaps=[(i + 1, name, 1) for i, name in enumerate(STEAM_CALLS)])
        return dict(plugins={STEAM_DLL: build_pe_with_exports(STEAM_CALLS) + version_resource(dll_version)},
                    managed={"com.rlabrecque.steamworks.net.dll": dll})

    def library(self, symbols, arch="arm64"):
        with tempfile.TemporaryDirectory() as tmp:
            return compile_test_dylib(Path(tmp) / "x.dylib", symbols, arch).read_bytes()

    def steam_package(self, path, symbols=STEAM_CALLS, arch="arm64", version="20.2.0"):
        path.parent.mkdir(parents=True, exist_ok=True)
        return write_unitypackage(path, [
            (f"{STEAM_BUNDLE}/MacOS/libsteam_api.dylib", self.library(symbols, arch)), (f"{STEAM_BUNDLE}/Info.plist", b"x"),
            ("Assets/com.rlabrecque.steamworks.net/Runtime/autogen/NativeMethods.cs", b"class NativeMethods {}"),
            ("Assets/com.rlabrecque.steamworks.net/Runtime/Version.cs",
             f'public const string SteamworksNETVersion = "{version}";'.encode())])

    def fmod_package(self, path, number="0x00020235", arch="arm64", add_on=True):
        path.parent.mkdir(parents=True, exist_ok=True)
        entries = bundle_entries(MAC_LIB, "fmodstudio", self.library(CALLS, arch)) + [version_cs(number)]
        if add_on:
            entries += bundle_entries(MAC_LIB, "resonanceaudio", self.library(RESONANCE, arch))
        return write_unitypackage(path, entries)


class ToolTests(PreflightTest):
    def test_a_game_without_packages_is_ready(self):
        answer = self.check()
        self.assertEqual((answer["ok"], answer["can_override"]), (True, False))
        self.assertEqual([(r["id"], r["status"]) for r in answer["requirements"]],
                         [("unity", "ready"), ("hlslcc", "ready")])
        self.assertEqual(answer["game"], {"product": "Game", "company": "Company", "unity": UNITY, "backend": "mono",
                                          "architecture": None, "packed_data": False, "shader_count": 0,
                                          "video_clips": 0})

    def test_missing_unity_is_an_action_and_the_packages_are_still_listed(self):
        self.find_unity.side_effect = ToolError("This game needs Unity. Installed: none.")
        # with downloading on, the player would come from Unity instead (tests/test_unity_downloads.py)
        answer = self.check([STUDIO_DLL, "Plugins/AkSoundEngine.dll"], "il2cpp", config={"unity_download": False})
        self.assertEqual((answer["ok"], answer["can_override"]), (False, False))
        unity = self.need(answer, "unity")
        self.assertEqual((unity["kind"], unity["version_needed"]), ("tool", UNITY))
        self.assertEqual((unity["action"]["kind"], unity["action"]["url"]), ("unity", "https://unity.com/download"))
        self.assertIn(UNITY, unity["action"]["instructions"])
        self.assertIn("Mac Build Support (IL2CPP)", unity["action"]["instructions"])
        self.assertEqual(answer["blockers"], [unity["summary"]])
        self.assertEqual(self.need(answer, "il2cpp_toolchain")["status"], "ready")  # checked without Unity
        self.find_toolchain.assert_not_called()
        self.assertEqual(len(answer["unsupported_packages"]), 2)

    def test_unity_without_mac_build_support(self):
        shutil.rmtree(self.unity / "PlaybackEngines/MacStandaloneSupport/Variations")
        unity = self.need(self.check(config={"unity_download": False}), "unity")
        self.assertEqual(unity["status"], "missing")
        self.assertIn("Add modules", unity["action"]["instructions"])
        self.assertIn("Mac Build Support (Mono)", unity["summary"])

    def test_missing_tools_cannot_be_overridden(self):
        self.find_toolchain.side_effect = ToolError("Run setup_il2cpp.sh once.")
        preflight.find_hlslcc.side_effect = ToolError("Run build_hlslcc.sh once.")
        answer = self.check(backend="il2cpp")
        self.assertFalse(answer["ok"] or answer["can_override"])
        for id, script in (("hlslcc", "build_hlslcc.sh"), ("il2cpp_toolchain", "setup_il2cpp.sh")):
            self.assertEqual(self.need(answer, id)["action"]["kind"], "tool")
            self.assertIn(script, self.need(answer, id)["action"]["instructions"])
        self.assertEqual(len(answer["blockers"]), 2)

    def test_an_old_engine_blocks_and_nothing_else_is_asked_for(self):
        game = windows_game(self.root, 17, "2017.4.9f1")
        (game / "Game_Data/Plugins").mkdir()
        (game / "Game_Data/Plugins/steam_api64.dll").write_bytes(b"MZ")
        answer = preflight.preflight(game, {})
        self.check_shape(answer)
        self.assertEqual([(r["kind"], r["status"]) for r in answer["requirements"]], [("engine", "unsupported")])
        self.assertFalse(answer["ok"] or answer["can_override"])
        self.assertIn("2017.4.9f1", answer["blockers"][0])
        self.assertIsNone(answer["game"]["shader_count"])


class PluginTests(PreflightTest):
    def test_products_without_a_mac_version_block_but_can_be_overridden(self):
        for files, name in ((["AkSoundEngine.dll", "AkMotion.dll"], "Wwise"), (["EasyAntiCheat_EOS.dll"], "Anti-cheat"),
                            (["BEClient_x64.dll"], "Anti-cheat"), (["vgk.dll"], "Anti-cheat"),
                            (["EOSSDK-Win64-Shipping.dll"], "Epic"), (["Galaxy64.dll", "GalaxyCSharpGlue.dll"], "GOG")):
            with self.subTest(files=files):
                shutil.rmtree(self.root / "Game", ignore_errors=True)
                answer = self.check([f"Plugins/x86_64/{f}" for f in files])
                need = self.need(answer, f"plugin:{Path(sorted(files, key=str.lower)[0]).stem.lower()}"
                                 if name != "Wwise" else "plugin:aksoundengine")
                self.assertEqual((need["status"], need["blocking"], need["overridable"]), ("unsupported", True, True))
                self.assertIn(name, need["name"])
                self.assertCountEqual(need["files"], [f"Plugins/x86_64/{f}" for f in files])
                self.assertEqual((answer["ok"], answer["can_override"]), (False, True))
                self.assertEqual(answer["unsupported_packages"], [need["summary"]])

    def test_helpers_a_mac_does_not_need(self):
        names = ["XInputInterface64", "InControlNative", "lib_burst_generated", "discord_game_sdk", "UnityFbxSdkNative",
                 "vcruntime140", "msvcp140", "ucrtbase", "concrt140", "D3DCompiler_47", "api-ms-win-crt-heap-l1-1-0"]
        answer = self.check([f"Plugins/x86_64/{n}.dll" for n in names])
        self.assertTrue(answer["ok"])
        self.assertEqual(answer["warnings"], [])
        plugins = [r for r in answer["requirements"] if r["kind"] == "plugin"]
        self.assertEqual({r["status"] for r in plugins}, {"optional"})
        self.assertEqual(sum(len(r["files"]) for r in plugins), len(names))

    def test_unknown_plugins_are_warnings_one_per_name(self):
        answer = self.check(["Plugins/x86_64/GRoundSDK.dll", "Plugins/ARM64/GRoundSDK.dll",
                             "Plugins/x86_64/R66_core.dll", "Plugins/x86_64/akamai.dll"])  # no Wwise: ak* is unknown
        self.assertTrue(answer["ok"])
        need = self.need(answer, "plugin:groundsdk")
        self.assertEqual((need["status"], need["name"], len(need["files"])), ("warning", "GRoundSDK.dll", 2))
        self.assertIn("no Mac replacement", need["summary"])
        self.assertEqual(len(answer["warnings"]), 3)

    def test_code_patchers_are_a_warning(self):
        answer = self.check(managed={"0Harmony.dll": b"MZ"})
        need = self.need(answer, "code_patchers")
        self.assertEqual((answer["ok"], need["status"], need["files"]), (True, "warning", ["Managed/0Harmony.dll"]))

    def test_fmod_in_an_il2cpp_game(self):
        answer = self.check(**{**self.fmod_game(extra=[RESONANCE_DLL]), "managed": {}}, backend="il2cpp")
        need = self.need(answer, "fmod")
        self.assertEqual((need["status"], need["version_needed"], need["action"]), ("unsupported", "2.02.07", None))
        self.assertEqual(need["summary"], "FMOD sound (fmodstudio.dll) is not supported for IL2CPP games yet.")
        self.assertEqual((answer["ok"], answer["can_override"]), (False, True))
        self.assertEqual(answer["warnings"], [])  # the spatializer belongs to FMOD


class SteamTests(PreflightTest):
    def test_missing_names_the_release_made_for_the_games_steam_version(self):
        answer = self.check(**self.steam_game())
        need = self.need(answer, "steam")
        self.assertEqual((need["status"], need["version_needed"], need["files"]), ("missing", "20.2.0", [STEAM_DLL]))
        action = need["action"]
        self.assertEqual((action["kind"], action["url"], action["install_dir"], action["accept_extensions"]),
                         ("steam", "https://github.com/rlabrecque/Steamworks.NET/releases", str(self.steam_dir),
                          ["unitypackage", "bundle", "dylib"]))
        self.assertIn("Steamworks.NET_20.2.0.unitypackage", action["instructions"])
        self.assertEqual((answer["ok"], answer["can_override"]), (False, True))
        self.assertEqual(answer["missing_packages"], [need["summary"]])

    def test_release_lookup(self):
        dll = self.root / "steam_api64.dll"
        for version, release in (("08.97.99.70", "2024.8.0"), ("08.50.00.00", "2024.8.0"), ("02.89.45.04", "20.0.0"),
                                 ("10.73.00.09", "2025.165.0"), ("99.00.00.00", None), ("1, 0, 0, 1", None)):
            dll.write_bytes(b"MZ" + version_resource(version))
            self.assertEqual(steam.steamworks_net_release(dll), release, version)
        self.assertIsNone(steam.steamworks_net_release(self.root / "none.dll"))

    @needs_clang
    def test_ready_mismatch_and_wrong_architecture(self):
        package = self.steam_dir / "Steamworks.NET_2025.165.0.unitypackage"
        game = self.game(**self.steam_game())
        for symbols, arch, status, text in ((STEAM_CALLS, "arm64", "ready", "2/2 symbols"),
                                            (STEAM_CALLS[1:], "arm64", "missing", "lacks 1 function this"),
                                            (STEAM_CALLS, "x86_64", "missing", "no Apple Silicon")):
            with self.subTest(status=status, arch=arch):
                shutil.rmtree(self.steam_dir, ignore_errors=True)
                self.steam_package(package, symbols, arch)
                need = self.need(preflight.preflight(game, {}), "steam")
                self.assertEqual(need["status"], status)
                self.assertIn(text, need["detail"] if status == "ready" else need["summary"])
        # the release made for the game is there and doesn't fit: don't ask for it again
        shutil.rmtree(self.steam_dir)
        self.steam_package(self.steam_dir / "Steamworks.NET_20.2.0.unitypackage", STEAM_CALLS[1:])
        need = self.need(preflight.preflight(game, {}), "steam")
        self.assertIsNone(need["version_needed"])
        self.assertIn("another Steamworks.NET", need["action"]["instructions"])

    def test_unreadable_and_unused_steam_code(self):
        game = self.steam_game()
        game["managed"] = {n: d[:700] for n, d in game["managed"].items()}
        need = self.need(self.check(**game), "steam")
        self.assertEqual((need["status"], need["blocking"], need["overridable"]), ("unsupported", True, True))
        shutil.rmtree(self.root / "Game")
        answer = self.check([STEAM_DLL])  # nothing calls it
        self.assertTrue(answer["ok"])
        self.assertEqual(self.need(answer, "plugin:steam_api64")["status"], "warning")

    @needs_clang
    def test_il2cpp_needs_the_package(self):
        game = self.game({STEAM_DLL: build_pe_with_exports(["t_float"]) + version_resource("08.02.21.95")}, "il2cpp")
        (game / "GameAssembly.dll").write_bytes((game / "GameAssembly.dll").read_bytes()
                                                + game_assembly_naming(["t_float"]))
        self.steam_dir.mkdir(parents=True)
        compile_test_dylib(self.steam_dir / "libsteam_api.dylib", ["t_float"])
        need = self.need(preflight.preflight(game, {}), "steam")
        self.assertEqual((need["status"], need["version_needed"]), ("missing", "20.2.0"))
        self.assertIn("has to be the .unitypackage", need["action"]["instructions"])


@needs_clang
class FmodTests(PreflightTest):
    def test_missing_then_wrong_version_then_ready(self):
        game = self.fmod_game(extra=[RESONANCE_DLL])
        answer = self.check(**game)
        need = self.need(answer, "fmod")
        self.assertEqual((need["status"], need["version_needed"], need["name"]),
                         ("missing", "2.02.07", "FMOD for Unity 2.02"))
        self.assertEqual(need["files"], [STUDIO_DLL, RESONANCE_DLL])
        action = need["action"]
        self.assertEqual((action["kind"], action["url"], action["install_dir"], action["accept_extensions"]),
                         ("fmod", "https://www.fmod.com/download", str(self.fmod_dir), ["unitypackage", "bundle"]))
        self.assertIn("2.02.x", action["instructions"])
        self.assertEqual((answer["ok"], answer["can_override"]), (False, True))

        self.fmod_package(self.fmod_dir / "old.unitypackage", "0x00020105")
        need = self.need(preflight.preflight(self.root / "Game", {}), "fmod")
        self.assertEqual((need["status"], need["version_needed"]), ("missing", "2.02.07"))
        self.assertIn("2.01.05", need["summary"])

        self.fmod_package(self.fmod_dir / "right.unitypackage")
        answer = preflight.preflight(self.root / "Game", {})
        self.check_shape(answer)
        need = self.need(answer, "fmod")
        self.assertEqual((need["status"], need["files"]), ("ready", [STUDIO_DLL, RESONANCE_DLL]))
        self.assertEqual(need["detail"], "2/2 symbols; FMOD 2.02.35 for 2.02.07")
        self.assertEqual((answer["ok"], answer["warnings"]), (True, []))

    def test_a_spatializer_the_package_lacks_is_a_warning(self):
        self.fmod_package(self.fmod_dir / "f.unitypackage", add_on=False)
        answer = self.check(**self.fmod_game(extra=[RESONANCE_DLL]))
        self.assertTrue(answer["ok"])
        self.assertEqual(self.need(answer, "plugin:resonanceaudio")["status"], "warning")


@needs_clang
class InstallTests(PreflightTest):
    def test_steam_packages_bundles_and_libraries(self):
        downloads = self.root / "Downloads"
        package = self.steam_package(downloads / "Steamworks (1).unitypackage", version="20.2.0")
        self.assertEqual(preflight.install_package("steam", package), {
            "ok": True, "kind": "steam", "installed_to": str(self.steam_dir / package.name), "version": "20.2.0",
            "source": package.name})
        self.assertTrue(preflight.preflight(self.game(**self.steam_game()), {})["ok"])  # found under any name
        # the same name again with other contents: the old extraction isn't used
        self.steam_package(package, ["SteamAPI_Other"], version="9.9.9")
        self.assertEqual(preflight.install_package("steam", package)["version"], "9.9.9")
        self.assertFalse(preflight.preflight(self.root / "Game", {})["ok"])

        bundle = downloads / "steam_api.bundle"
        (bundle / "Contents/MacOS").mkdir(parents=True)
        dylib = compile_test_dylib(bundle / "Contents/MacOS/libsteam_api.dylib", STEAM_CALLS)
        (bundle / "old.txt").write_text("x")
        for _ in range(2):
            self.assertEqual(preflight.install_package("steam", bundle)["source"], "steam_api.bundle")
            (bundle / "old.txt").unlink(missing_ok=True)
        self.assertFalse((self.steam_dir / "steam_api.bundle/old.txt").exists())  # replaced, not merged
        self.assertEqual(preflight.install_package("steam", dylib)["installed_to"],
                         str(self.steam_dir / "libsteam_api.dylib"))
        self.assertEqual([c["source"] for c in find_steam_mac_libraries()][:2],
                         ["tools/steamworks-net/steam_api.bundle", "tools/steamworks-net/libsteam_api.dylib"])
        # a package that already is where it belongs stays there
        there = self.steam_dir / "steam_api.bundle"
        preflight.install_package("steam", there)
        self.assertTrue((there / "Contents/MacOS/libsteam_api.dylib").is_file())
        self.assertFalse([p for p in self.steam_dir.iterdir() if p.name.startswith(".adding")])

    def test_fmod_packages_and_bundles(self):
        package = self.fmod_package(self.root / "Downloads/fmodstudio20235.unitypackage")
        answer = preflight.install_package("fmod", package)
        self.assertEqual((answer["version"], answer["source"]), ("2.02.35", package.name))
        bundle = make_bundle(self.root / "Downloads", "fmodstudio", CALLS)
        dest = self.root / "elsewhere"
        answer = preflight.install_package("fmod", bundle, dest)
        self.assertEqual((answer["version"], answer["installed_to"]), (None, str(dest / "fmodstudio.bundle")))
        self.assertEqual(len(find_fmod_mac_libraries(fmod_dir=dest)), 1)

    def test_anything_else_is_refused_and_nothing_is_written(self):
        down = self.root / "Downloads"
        good_steam, good_fmod = self.steam_package(down / "s.unitypackage"), self.fmod_package(down / "f.unitypackage")
        cut = down / "cut.unitypackage"
        cut.write_bytes(good_steam.read_bytes()[:-400])
        text = down / "notes.txt"
        text.write_text("hello")
        for kind, src, message in (
                ("steam", good_fmod, "no Mac Steam library"), ("fmod", good_steam, "no Mac FMOD library"),
                ("steam", cut, "damaged"), ("fmod", cut, "damaged"), ("steam", text, "isn't a Steam package"),
                ("fmod", text, "isn't an FMOD package"), ("steam", down / "none.dylib", "doesn't exist"),
                ("steam", self.steam_package(down / "x86.unitypackage", arch="x86_64"), "Apple Silicon"),
                ("fmod", self.fmod_package(down / "fx86.unitypackage", arch="x86_64"), "Apple Silicon"),
                ("steam", compile_test_dylib(down / "libother.dylib", ["hello"]), "isn't Steam's"),
                ("fmod", make_bundle(down, "resonanceaudio", RESONANCE), "isn't an FMOD package"),
                ("fmod", make_bundle(down, "fmodstudio", ["hello"]), "isn't FMOD's"),
                ("wwise", good_steam, "steam or fmod")):
            with self.subTest(kind=kind, src=src.name), self.assertRaisesRegex(ValueError, message):
                preflight.install_package(kind, src)
        self.assertFalse((self.root / "tools").exists())

    def test_a_copy_that_fails_keeps_the_old_one(self):
        package = self.steam_package(self.root / "Downloads/s.unitypackage")
        preflight.install_package("steam", package)
        old = (self.steam_dir / package.name).read_bytes()
        with mock.patch.object(preflight.shutil, "copy2", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                preflight.install_package("steam", package)
        self.assertEqual((self.steam_dir / package.name).read_bytes(), old)
        self.assertFalse([p for p in self.steam_dir.iterdir() if p.name.startswith(".adding")])


class CommandLineTests(PreflightTest):
    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = preflight.main([str(a) for a in argv])
        return code, out.getvalue(), err.getvalue()

    def test_exit_codes_and_json(self):
        code, out, _ = self.run_main(self.game(), "--json")
        self.assertEqual((code, json.loads(out)["ok"]), (0, True))
        (self.root / "Game/Game_Data/Plugins").mkdir()
        (self.root / "Game/Game_Data/Plugins/AkSoundEngine.dll").write_bytes(b"MZ")
        code, out, _ = self.run_main(self.root / "Game", "--json")
        self.assertEqual((code, json.loads(out)["can_override"]), (1, True))

    def test_everything_that_cannot_be_used_is_2_with_one_json_object(self):
        game, config = self.game(), self.root / "config.json"
        config.write_text("[]")
        (self.root / "broken.json").write_text("{")
        for argv in ([self.root / "none"], [self.root], [], ["--bogus"], [game, "--config", self.root / "none.json"],
                     [game, "--config", config], [game, "--config", self.root / "broken.json"],
                     ["--install-package", "steam", self.root / "none"], ["--install-package", "steam"],
                     [game, "--install-package", "steam", config]):
            with self.subTest(argv=argv):
                code, out, err = self.run_main(*argv, "--json")
                answer = json.loads(out)
                self.assertEqual((code, set(answer), answer["ok"], err), (2, {"ok", "error"}, False, ""))
                self.assertTrue(answer["error"])
                code, out, err = self.run_main(*argv)
                self.assertEqual((code, out), (2, ""))
                self.assertTrue(err)
        with mock.patch.object(preflight, "inspect", side_effect=KeyError("odd")):
            code, out, err = self.run_main(game, "--json")
        self.assertEqual((code, json.loads(out)["ok"]), (2, False))
        self.assertIn("Traceback", err)

    def test_the_checklist_groups_what_it_found(self):
        self.game(["Plugins/AkSoundEngine.dll", "Plugins/Odd.dll", "Plugins/InControlNative.dll"],
                  managed=self.steam_game()["managed"])
        (self.root / "Game/Game_Data" / STEAM_DLL).parent.mkdir(parents=True)
        (self.root / "Game/Game_Data" / STEAM_DLL).write_bytes(self.steam_game()["plugins"][STEAM_DLL])
        code, out, _ = self.run_main(self.root / "Game")
        self.assertEqual(code, 1)
        titles = ["\nReady\n", "\nAction needed", "\nUnsupported\n", "\nWarnings\n", "\nNot needed on a Mac\n"]
        self.assertEqual(sorted(titles, key=out.index), titles)
        self.assertIn("--install-package steam", out)
        self.assertIn("--allow-missing-packages", out)

    def test_as_a_command(self):
        run = subprocess.run([sys.executable, "-m", "gameport.preflight", str(self.root / "none"), "--json"],
                             cwd=REPO / "converter", capture_output=True, text=True)
        self.assertEqual((run.returncode, run.stderr, json.loads(run.stdout)["ok"]), (2, "", False))


class ConvertTests(PreflightTest):
    """convert() stops at the package check, before the slow steps, unless it is told to go on."""

    def convert(self, game, **options):
        self.events = []
        checks = {"shader_check": {"state": "skipped", "message": ""}, "boot_test": {"state": "skipped", "message": ""}}
        built = dict(dylib=self.root / "x", functions=1, instructions=1, unsupported=0, files=1, lift_seconds=0,
                     compile_seconds=0)
        with mock.patch.multiple(conv, find_unity=self.find_unity, find_layouts=mock.DEFAULT, find_hlslcc=mock.DEFAULT,
                                 verify_layouts=mock.Mock(return_value=1),
                                 patch_graphics_api=mock.Mock(return_value=([2], [16])),
                                 assemble=mock.Mock(return_value={"files": {}, "bundle_identifier": "x"})) as _, \
                mock.patch.object(conv.il2cpp, "build", return_value=built) as self.build, \
                mock.patch.object(conv.validate, "validate", return_value=checks):
            return conv.convert(game, self.root / "out", config={}, log=lambda line: None,
                                progress=self.events.append, shader_check=False, boot_test=False, **options)

    def stages(self):
        return list(dict.fromkeys(e["stage"] for e in self.events if e["event"] == "stage"))

    def written(self):
        return sorted(p.name for p in (self.root / "out").iterdir())

    def test_missing_packages_stop_it_with_what_to_get(self):
        steam_game, fmod_game = self.steam_game(), self.fmod_game()
        game = self.game({**steam_game["plugins"], **fmod_game["plugins"], "Plugins/AkSoundEngine.dll": b"MZ"},
                         managed={**steam_game["managed"], **fmod_game["managed"]})
        with self.assertRaises(preflight.MissingPackagesError) as caught:
            self.convert(game)
        self.assertIsInstance(caught.exception, ToolError)
        for text in ("Steamworks.NET 20.2.0", preflight.STEAM_URL, "FMOD for Unity 2.02", preflight.FMOD_URL, "Wwise",
                     "--allow-missing-packages"):
            self.assertIn(text, str(caught.exception))
        self.assertEqual(self.stages(), ["inspect", "tools"])
        self.assertEqual(self.written(), ["Game-report.json", "Game-report.md"])
        done = self.events[-1]
        self.assertEqual((done["event"], done["result"]), ("done", "failed"))
        self.assertEqual(done["headline"], "Conversion failed: This game needs packages that aren't on this Mac yet: "
                                           "Steamworks.NET 20.2.0, FMOD for Unity 2.02.")
        doc = json.loads((self.root / "out/Game-report.json").read_text())
        self.assertEqual(doc["error"]["kind"], "packages")
        self.assertEqual(len(doc["preflight"]["missing_packages"]), 2)
        self.assertTrue(any("--allow-missing-packages" in s for s in doc["summary"]["next_steps"]))

    def test_parts_without_a_mac_version_are_unsupported(self):
        report = self.convert(self.game(["Plugins/AkSoundEngine.dll"]))
        self.assertEqual(report["result"], "unsupported")
        self.assertIn("Wwise", report["blockers"][0])
        self.assertTrue(report["preflight"]["can_override"])
        self.assertIn("--allow-missing-packages", report["summary"]["next_steps"][0])
        self.assertEqual(self.stages(), ["inspect", "tools", "report"])
        self.assertEqual(self.written(), ["Game-report.json", "Game-report.md"])  # no work folder left

    def test_an_il2cpp_game_with_fmod_stops_before_its_code_is_translated(self):
        report = self.convert(self.game([STUDIO_DLL], "il2cpp"))
        self.assertEqual(report["result"], "unsupported")
        self.build.assert_not_called()
        self.assertEqual(self.stages(), ["inspect", "tools", "report"])

    def test_it_goes_on_when_told_to_after_an_earlier_stop(self):
        game = self.game({**self.fmod_game()["plugins"], "Plugins/AkSoundEngine.dll": b"MZ"},
                         managed=self.fmod_game()["managed"])
        with self.assertRaises(preflight.MissingPackagesError):
            self.convert(game)
        report = self.convert(game, allow_missing_packages=True)
        self.assertEqual(report["result"], "built")
        self.assertEqual({s["name"]: s for s in report["steps"]}["fmod"]["status"], "no_mac_library")
        missing = report["summary"]["whats_missing"]
        self.assertTrue(any("FMOD 2.02.07" in m for m in missing))
        self.assertTrue(any("Wwise" in m for m in missing))
        self.assertIn("graphics_api", self.stages())

    @needs_clang
    def test_packages_are_prepared_once_and_installed(self):
        self.steam_package(self.steam_dir / "Steamworks.NET_20.2.0.unitypackage")
        game = self.game(**self.steam_game())
        with mock.patch.object(steam, "prepare_steam", wraps=steam.prepare_steam) as prepare:
            report = self.convert(game)
        prepare.assert_called_once()
        self.assertEqual(report["result"], "built")
        self.assertEqual({s["name"]: s for s in report["steps"]}["steam"]["patched_structs"], 1)

    def test_the_command_has_the_flag(self):
        for flags, expected in ((["--allow-missing-packages"], True), ([], False)):
            with mock.patch.object(sys, "argv", ["convert", "in", "out", *flags]), \
                    mock.patch.object(conv.signal, "signal"), contextlib.redirect_stdout(io.StringIO()) as out, \
                    mock.patch.object(conv, "convert", return_value={
                        "result": "unsupported", "warnings": [], "blockers": ["Wwise."],
                        "preflight": {"can_override": True}}) as convert:
                self.assertEqual(conv.main(), 1)
            self.assertEqual(convert.call_args.kwargs["allow_missing_packages"], expected)
            self.assertIn("unsupported: Wwise.", out.getvalue())
            self.assertIn("--allow-missing-packages", out.getvalue())


class RealGameTests(unittest.TestCase):
    """The sample games, with this Mac's own Unity installs and packages."""

    def check(self, rel, *packages):
        game = REPO / "samples" / rel
        if not game.is_dir() or not all(p.is_file() for p in packages):
            self.skipTest(f"{rel} or its packages are not present locally")
        answer = preflight.preflight(game)
        return answer, {Path(f).name: r["status"] for r in answer["requirements"] for f in r["files"]}

    def needs_unity(self, *versions):
        have = tools.unity_installs(tools.load_config())
        if not all(v in have for v in versions):
            self.skipTest(f"Unity {', '.join(versions)} is not installed")

    def test_mullet_mad_jack_demo(self):
        self.needs_unity("2022.3.38f1")
        answer, status = self.check("Mullet Mad Jack Demo/input/Mullet Mad Jack Demo",
                                    tools.STEAMWORKS_DIR / "Steamworks.NET_20.2.0.unitypackage",
                                    tools.FMOD_DIR / "fmodstudio20235.unitypackage")
        self.assertEqual((answer["ok"], answer["can_override"]), (True, False), answer)
        self.assertEqual(status, {
            "steam_api64.dll": "ready", "fmodstudio.dll": "ready", "resonanceaudio.dll": "ready",
            "GRoundSDK.dll": "warning", "R66_core.dll": "warning", "libcrypto-1_1-x64.dll": "warning",
            "InControlNative.dll": "optional", "XInputInterface64.dll": "optional",
            "lib_burst_generated.dll": "optional"})
        details = {r["id"]: r["detail"] for r in answer["requirements"]}
        self.assertIn("Steamworks.NET_20.2.0", details["steam"])
        self.assertIn("FMOD 2.02.35 for 2.02.07", details["fmod"])

    def test_vampire_survivors(self):
        self.needs_unity("6000.0.62f1")
        answer, status = self.check("vampire-survivors/input/Vampire Survivors",
                                    tools.STEAMWORKS_DIR / "Steamworks.NET_20.2.0.unitypackage")
        self.assertTrue(answer["ok"], answer["requirements"])
        self.assertEqual((answer["game"]["backend"], status["steam_api64.dll"]), ("il2cpp", "ready"))

    def test_cuphead(self):
        answer, _ = self.check("cuphead/input/Cuphead")
        self.assertEqual((answer["ok"], answer["can_override"]), (False, False))
        self.assertIn("2017.4.9f1", answer["blockers"][0])


if __name__ == "__main__":
    unittest.main()
