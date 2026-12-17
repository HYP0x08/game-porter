"""FMOD sound support (gameport/fmod.py): bundle extraction from the FMOD for Unity package, version reading, finding
and choosing the Mac library, installing it, and the report.

    PYTHONPATH=converter python3 -m unittest tests.test_fmod -v
"""
import contextlib
import ctypes
import os
import platform
import plistlib
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gameport import convert as conv
from gameport import fmod, report, steam
from gameport.assemble import Template, assemble
from gameport.tools import FMOD_DIR, REPO, find_fmod_mac_libraries
from tests.test_assemble import fake_unity
from tests.test_steam import build_synthetic_dotnet_dll, compile_test_dylib, write_unitypackage
from tests.test_steam_il2cpp import build_pe_with_exports

PACKAGE = FMOD_DIR / "fmodstudio20235.unitypackage"
MULLET = REPO / "samples/Mullet Mad Jack Demo/input/Mullet Mad Jack Demo/Mullet Mad Jack Demo_Data"
MAC_LIB = "Assets/Plugins/FMOD/platforms/mac/lib"
STAGING = "Assets/Plugins/FMOD/staging/mac/lib"
CS = "Assets/Plugins/FMOD/src/fmod.cs"
CALLS = ("FMOD5_System_Create", "FMOD_Studio_System_Create")
RESONANCE = ("FMODGetPluginDescriptionList",)
STUDIO_DLL, RESONANCE_DLL = "Plugins/x86_64/fmodstudio.dll", "Plugins/x86_64/resonanceaudio.dll"
needs_clang = unittest.skipUnless(shutil.which("clang"), "clang needed to build a tiny test dylib")


def version_resource(value, key="FileVersion"):
    """A String entry of a Windows version resource, as a DLL holds it."""
    text = (key + "\0").encode("utf-16-le")
    return (b"\0\0" + struct.pack("<HHH", 0, len(value) + 1, 1) + text + b"\0" * (-(6 + len(text)) % 4)
            + (value + "\0").encode("utf-16-le"))


def info_plist(executable):
    return plistlib.dumps({"CFBundleExecutable": executable, "CFBundlePackageType": "BNDL",
                           "CFBundleIdentifier": f"com.fmod.{executable}"})


def bundle_entries(root, name, binary=b"mach-o"):
    return [(f"{root}/{name}.bundle/Contents/Info.plist", info_plist(name)),
            (f"{root}/{name}.bundle/Contents/MacOS/{name}", binary)]


def version_cs(number="0x00020235"):
    return (CS, f"public const int    number = {number};".encode())


def make_bundle(folder, name, symbols=None, arch="arm64"):
    """A Mac plug-in bundle: a real library exporting `symbols`, or (None) a placeholder file."""
    bundle = Path(folder) / f"{name}.bundle"
    (bundle / "Contents/MacOS").mkdir(parents=True)
    (bundle / "Contents/Info.plist").write_bytes(info_plist(name))
    binary = bundle / "Contents/MacOS" / name
    if symbols is None:
        binary.write_bytes(b"mach-o")
    else:
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy2(compile_test_dylib(Path(tmp) / "lib.dylib", symbols, arch), binary)
    return bundle


def fmod_assembly(imports):
    """FMODUnity.dll calling {module: names}."""
    names = [(name, i) for i, module in enumerate(imports) for name in imports[module]]
    return build_synthetic_dotnet_dll(
        typedefs=[("FMOD", "System")], methods=[name for name, _ in names], modrefs=list(imports),
        implmaps=[(i + 1, name, module + 1) for i, (name, module) in enumerate(names)])


@contextlib.contextmanager
def environment(value=None):
    """GAMEPORT_FMOD_MAC_DIR set to `value`, or not set."""
    env = {k: v for k, v in os.environ.items() if k != "GAMEPORT_FMOD_MAC_DIR"}
    if value is not None:
        env["GAMEPORT_FMOD_MAC_DIR"] = str(value)
    with mock.patch.dict(os.environ, env, clear=True):
        yield


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)


class DetectionAndVersionTests(TempDirTest):
    def test_has_fmod_plugin_means_the_library_itself(self):
        for name in ("fmodstudio.dll", "fmodstudioL.dll", "fmod.dll", "FMODL.DLL"):
            self.assertTrue(fmod.has_fmod_plugin([f"Plugins/x86_64/{name}"]), name)
        for plugins in ([], None, [RESONANCE_DLL], ["Plugins/fmodstudio64.dll"]):
            self.assertFalse(fmod.has_fmod_plugin(plugins), plugins)

    def test_format_version(self):
        self.assertEqual(fmod.format_version((2, 2, 7)), "2.02.07")
        self.assertEqual(fmod.format_version((1, 10, 20)), "1.10.20")
        self.assertIsNone(fmod.format_version(None))

    def test_read_pe_fmod_version(self):
        dll = self.root / "fmodstudio.dll"
        for resource, version in (
                (version_resource("2.2.7 (build 125130)"), (2, 2, 7)),
                (version_resource("2.02.07"), (2, 2, 7)),
                (version_resource("2.2.7", "ProductVersion"), (2, 2, 7)),
                (version_resource("unknown") + version_resource("2.1.5", "ProductVersion"), (2, 1, 5)),
                (b"", None)):
            dll.write_bytes(build_pe_with_exports(CALLS) + resource)
            self.assertEqual(fmod.read_pe_fmod_version(dll), version, resource)
        self.assertIsNone(fmod.read_pe_fmod_version(self.root / "missing.dll"))

    def test_pinvoke_symbols_reads_any_module(self):
        dll = self.root / "Mixed.dll"
        dll.write_bytes(fmod_assembly({"fmodstudioL": CALLS, "steam_api64": ("SteamAPI_Init",), "kernel32": ("Beep",)}))
        self.assertEqual(steam.pinvoke_symbols(dll, fmod.FMOD_MODULE_STEMS), {"fmodstudiol": set(CALLS)})
        self.assertEqual(steam.steam_pinvoke_symbols(dll), {"steam_api64": {"SteamAPI_Init"}})


class ExtractionTests(TempDirTest):
    def setUp(self):
        super().setUp()
        self.pkg, self.cache = self.root / "fmodstudio20235.unitypackage", self.root / "cache"

    def extract(self):
        return fmod.extract_bundles_from_unitypackage(self.pkg, self.cache)

    def test_extracts_the_mac_bundles_and_the_version(self):
        write_unitypackage(self.pkg, bundle_entries(MAC_LIB, "fmodstudio") + bundle_entries(MAC_LIB, "resonanceaudio")
                           + bundle_entries(STAGING, "fmodstudioL") + [version_cs(), ("Assets/Other.txt", b"x")])
        bundles, version = self.extract()
        self.assertEqual(version, (2, 2, 35))
        self.assertEqual(bundles, {f"{n}.bundle": self.cache / f"{n}.bundle"
                                   for n in ("fmodstudio", "fmodstudioL", "resonanceaudio")})
        for name, bundle in bundles.items():
            binary = bundle / "Contents/MacOS" / name[:-len(".bundle")]
            self.assertEqual(binary.stat().st_mode & 0o777, 0o755)
            self.assertEqual(fmod.bundle_binary(bundle), binary)
        self.assertEqual(sorted(p.name for p in self.cache.iterdir()), [fmod.STAMP, *sorted(bundles)])

    def test_version_digits_are_decimal_pairs(self):
        for number, version in (("0x00020235", (2, 2, 35)), ("0x00011020", (1, 10, 20)), ("0x0002023F", None)):
            write_unitypackage(self.pkg, bundle_entries(MAC_LIB, "fmodstudio") + [version_cs(number)])
            self.assertEqual(self.extract()[1], version)

    def test_platforms_folder_wins_and_folders_are_never_mixed(self):
        write_unitypackage(self.pkg, bundle_entries("Assets/Old", "fmodstudio", b"old")
                           + [("Assets/Old/fmodstudio.bundle/Contents/Extra", b"old")]
                           + bundle_entries(MAC_LIB, "fmodstudio", b"new"))
        bundle = self.extract()[0]["fmodstudio.bundle"]
        self.assertEqual((bundle / "Contents/MacOS/fmodstudio").read_bytes(), b"new")
        self.assertFalse((bundle / "Contents/Extra").exists())

    def test_cache_is_reused_until_the_package_changes(self):
        write_unitypackage(self.pkg, bundle_entries(MAC_LIB, "fmodstudio") + bundle_entries(MAC_LIB, "resonanceaudio")
                           + [version_cs()])
        first = self.extract()
        with mock.patch.object(fmod.tarfile, "open", side_effect=AssertionError("extracted again")):
            self.assertEqual(self.extract(), first)
        # a newer package: new files, new version, and nothing left of the old one
        write_unitypackage(self.pkg, bundle_entries(MAC_LIB, "fmodstudio", b"newer") + [version_cs("0x00020306")])
        bundles, version = self.extract()
        self.assertEqual((sorted(bundles), version), (["fmodstudio.bundle"], (2, 3, 6)))
        self.assertEqual(fmod.bundle_binary(bundles["fmodstudio.bundle"]).read_bytes(), b"newer")
        self.assertFalse((self.cache / "resonanceaudio.bundle").exists())

    def test_damaged_cache_is_made_again(self):
        write_unitypackage(self.pkg, bundle_entries(MAC_LIB, "fmodstudio") + [version_cs()])
        bundle = self.extract()[0]["fmodstudio.bundle"]
        for damage in (lambda: (bundle / "Contents/MacOS/fmodstudio").unlink(),
                       lambda: (self.cache / fmod.STAMP).write_text("not json")):
            damage()
            self.assertEqual(self.extract(), ({"fmodstudio.bundle": bundle}, (2, 2, 35)))
            self.assertTrue((bundle / "Contents/MacOS/fmodstudio").is_file())

    def test_entries_that_point_outside_the_cache_are_never_written(self):
        escaped = self.root / "escaped.txt"
        write_unitypackage(self.pkg, bundle_entries(MAC_LIB, "fmodstudio") + [
            (f"{MAC_LIB}/fmodstudio.bundle/{escaped}", b"absolute"),
            (f"{MAC_LIB}/fmodstudio.bundle/C:/evil.txt", b"drive letter"),
            (f"{MAC_LIB}/fmodstudio.bundle/Contents\\..\\..\\evil.txt", b"backslashes"),
            (f"{MAC_LIB}/fmodstudio.bundle/Contents/../../../../evil.txt", b"dot-dot"),
            ("../../fmodstudioL.bundle/../../evil.txt", b"dot-dot"),
        ])
        bundles, _ = self.extract()
        self.assertEqual(list(bundles), ["fmodstudio.bundle"])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["cache", self.pkg.name])
        files = sorted(p.relative_to(self.cache).as_posix() for p in self.cache.rglob("*") if p.is_file())
        self.assertEqual(files, [fmod.STAMP, "fmodstudio.bundle/Contents/Info.plist",
                                 "fmodstudio.bundle/Contents/MacOS/fmodstudio"])

    def test_packages_without_a_usable_library_give_nothing(self):
        self.assertEqual(self.extract(), ({}, None))  # no file
        write_unitypackage(self.pkg, bundle_entries(MAC_LIB, "resonanceaudio") + [version_cs()])
        self.assertEqual(self.extract(), ({}, None))
        write_unitypackage(self.pkg, bundle_entries(MAC_LIB, "fmodstudio", os.urandom(20000)) + [version_cs()])
        self.pkg.write_bytes(self.pkg.read_bytes()[:12000])  # a cut-off download
        self.assertEqual(self.extract(), ({}, None))
        self.pkg.write_bytes(b"not a package")
        self.assertEqual(self.extract(), ({}, None))


class FindLibrariesTests(TempDirTest):
    def setUp(self):
        super().setUp()
        self.base = self.root / "tools-fmod"
        self.base.mkdir()

    def find(self, env=None, config=None, **kw):
        with environment(env):
            return find_fmod_mac_libraries(config, fmod_dir=self.base, **kw)

    def package(self, folder, name="fmodstudio20235.unitypackage", number="0x00020235"):
        return write_unitypackage(folder / name, bundle_entries(MAC_LIB, "fmodstudio") + [version_cs(number)])

    def test_environment_overrides_everything_and_empty_disables(self):
        self.package(self.base)
        self.assertEqual(self.find(env=""), [])
        self.assertEqual(self.find(env=self.root / "nowhere"), [])
        other = self.root / "other"
        studio = make_bundle(other, "fmodstudio")
        resonance = make_bundle(other, "resonanceaudio")
        both = {"fmodstudio.bundle": studio, "resonanceaudio.bundle": resonance}
        for value in (other, studio):
            self.assertEqual(self.find(env=value, config={"fmod_mac_dir": str(self.base)}), [
                {"bundles": both, "version": None, "source": "GAMEPORT_FMOD_MAC_DIR (fmodstudio.bundle)"}])
        pkg = self.package(self.root, "mine.unitypackage", "0x00020107")
        (cand,) = self.find(env=pkg)
        self.assertEqual((cand["version"], cand["source"]), ((2, 1, 7), "GAMEPORT_FMOD_MAC_DIR (mine.unitypackage)"))
        self.assertIn(self.base / ".extracted", cand["bundles"]["fmodstudio.bundle"].parents)

    def test_named_logging_bundle_is_used_even_next_to_the_plain_one(self):
        make_bundle(self.root, "fmodstudio")
        logging = make_bundle(self.root, "fmodstudioL")
        (cand,) = self.find(env=logging)
        self.assertEqual(cand["bundles"], {"fmodstudioL.bundle": logging})

    def test_order_local_json_then_bundles_then_folders_then_newest_package(self):
        mine = make_bundle(self.root / "mine", "fmodstudio")
        make_bundle(self.base, "fmodstudio")
        make_bundle(self.base / "2.01", "fmodstudio")
        make_bundle(self.base / ".hidden", "fmodstudio")
        self.package(self.base, "fmodstudio20107.unitypackage", "0x00020107")
        self.package(self.base)
        for _ in range(2):  # the second time from .extracted, which isn't a version folder
            cands = self.find(config={"fmod_mac_dir": str(mine)})
            self.assertEqual([(c["source"], c["version"]) for c in cands], [
                ("local.json (fmodstudio.bundle)", None), ("fmodstudio.bundle", None),
                ("2.01/fmodstudio.bundle", None), ("fmodstudio20235.unitypackage", (2, 2, 35)),
                ("fmodstudio20107.unitypackage", (2, 1, 7))])

    def test_the_same_library_is_listed_once(self):
        pkg = self.package(self.base)
        make_bundle(self.base, "fmodstudio")
        self.assertEqual(len(self.find(config={"fmod_mac_dir": str(pkg)})), 2)
        self.assertEqual(len(self.find(config={"fmod_mac_dir": str(self.base)})), 2)

    def test_packages_of_the_same_name_keep_their_own_cache(self):
        other = self.root / "downloads"
        other.mkdir()
        pkg = self.package(other, number="0x00020107")
        self.package(self.base)
        cands = self.find(config={"fmod_mac_dir": str(pkg)}, cache_dir=self.root / "cache")
        self.assertEqual([c["version"] for c in cands], [(2, 1, 7), (2, 2, 35)])
        self.assertTrue(all(fmod.bundle_binary(c["bundles"]["fmodstudio.bundle"]) for c in cands))
        self.assertFalse((self.base / ".extracted").exists())


class PrepareTests(TempDirTest):
    def setUp(self):
        super().setUp()
        self.data, self.work = self.root / "Game_Data", self.root / "work"
        (self.data / "Managed").mkdir(parents=True)
        (self.data / "Plugins/x86_64").mkdir(parents=True)

    def game(self, imports=None, version="2.2.7 (build 125130)", plugins=None):
        """A game whose FMODUnity.dll calls {module: names}, with {Windows plug-in: exports}."""
        if imports is None:
            imports = {"fmodstudio": CALLS}
        if imports:
            (self.data / "Managed/FMODUnity.dll").write_bytes(fmod_assembly(imports))
        plugins = plugins or {"fmodstudio.dll": CALLS + ("?create@System@FMOD@@SAXXZ",)}
        for name, exports in plugins.items():
            (self.data / "Plugins/x86_64" / name).write_bytes(
                build_pe_with_exports(sorted(exports)) + (version_resource(version) if version else b""))
        return [f"Plugins/x86_64/{name}" for name in sorted(plugins)]

    def cand(self, label, version=(2, 2, 35), **libraries):
        """A candidate with {bundle name: exported symbols}."""
        libraries = libraries or {"fmodstudio": CALLS}
        return {"bundles": {f"{n}.bundle": make_bundle(self.root / "mac" / label, n, symbols)
                            for n, symbols in libraries.items()}, "version": version, "source": label}

    def prepare(self, plugins, candidates, **kw):
        return fmod.prepare_fmod(self.data, plugins, self.work, candidates, **kw)

    @needs_clang
    def test_installs_the_library_and_the_spatializer(self):
        plugins = self.game(plugins={"fmodstudio.dll": CALLS, "resonanceaudio.dll": RESONANCE})
        cand = self.cand("mac", fmodstudio=CALLS + ("Extra",), resonanceaudio=RESONANCE)
        self.assertEqual(self.prepare(plugins + ["Plugins/x86_64/other.dll"], [cand]), {
            "status": "installed", "plugins": cand["bundles"], "replaced_plugins": [STUDIO_DLL, RESONANCE_DLL],
            "checked_symbols": 2, "game_version": "2.02.07", "mac_version": "2.02.35", "source": "mac"})
        self.assertFalse(self.work.exists())

    @needs_clang
    def test_spatializer_that_does_not_fit_is_left_out(self):
        plugins = self.game(plugins={"fmodstudio.dll": CALLS, "resonanceaudio.dll": RESONANCE})
        x64 = self.cand("x64")
        x64["bundles"]["resonanceaudio.bundle"] = make_bundle(self.root / "x64", "resonanceaudio", RESONANCE, "x86_64")
        for cand in (self.cand("none"), self.cand("lacking", fmodstudio=CALLS, resonanceaudio=("Other",)), x64):
            res = self.prepare(plugins, [cand])
            self.assertEqual((res["status"], list(res["plugins"]), res["replaced_plugins"]),
                             ("installed", ["fmodstudio.bundle"], [STUDIO_DLL]), cand["source"])

    @needs_clang
    def test_another_minor_version_never_fits(self):
        plugins = self.game(version="2.01.05")
        res = self.prepare(plugins, [self.cand("mac")])  # every function is there
        self.assertEqual(res["status"], "version_mismatch")
        self.assertEqual((res["game_version"], res["mac_version"], res["required_symbols"], res["missing_symbols"]),
                         ("2.01.05", "2.02.35", 2, 0))
        self.assertIn("2.01.05", res["reason"])
        self.assertIn("2.02.35", res["reason"])
        # an unknown version on either side leaves the check to the functions
        self.assertEqual(self.prepare(plugins, [self.cand("unknown", version=None)])["status"], "installed")
        res = self.prepare(self.game(version=None), [self.cand("known")])
        self.assertEqual((res["status"], res["game_version"]), ("installed", None))

    @needs_clang
    def test_missing_functions_and_wrong_architecture(self):
        plugins = self.game()
        short = self.cand("short", fmodstudio=CALLS[:1])
        res = self.prepare(plugins, [short])
        self.assertEqual((res["status"], res["required_symbols"], res["missing_symbols"], res["sample_missing"]),
                         ("version_mismatch", 2, 1, [CALLS[1]]))
        self.assertIn("1 FMOD function ", res["reason"])
        intel = {"bundles": {"fmodstudio.bundle": make_bundle(self.root / "intel", "fmodstudio", CALLS, "x86_64")},
                 "version": (2, 2, 35), "source": "intel"}
        res = self.prepare(plugins, [intel])
        self.assertEqual((res["status"], res["source"]), ("incompatible_arch", "intel"))
        # the closest one is reported: same version but short, before another version, before another architecture
        other = self.cand("other", version=(2, 1, 9))
        self.assertEqual(self.prepare(plugins, [intel, other, short])["source"], "short")
        self.assertEqual(self.prepare(plugins, [intel, other])["source"], "other")

    @needs_clang
    def test_newer_patch_is_preferred_over_an_older_one(self):
        plugins = self.game()
        older, newer = self.cand("older", version=(2, 2, 3)), self.cand("newer", version=(2, 2, 35))
        other = self.cand("other", version=(2, 3, 6))
        self.assertEqual(self.prepare(plugins, [older, other, newer])["source"], "newer")
        self.assertEqual(self.prepare(plugins, [older, other])["source"], "older")

    @needs_clang
    def test_declarations_the_windows_library_lacks_are_not_required(self):
        res = self.prepare(self.game({"fmodstudio": CALLS + ("FMOD_NeverShipped",)}), [self.cand("mac")])
        self.assertEqual((res["status"], res["checked_symbols"]), ("installed", 2))

    @needs_clang
    def test_without_managed_calls_every_windows_c_export_is_required(self):
        exports = CALLS + ("FMOD5_System_Close", "?create@System@FMOD@@SAXXZ")
        plugins = self.game(imports={}, plugins={"fmodstudio.dll": exports})
        res = self.prepare(plugins, [self.cand("mac")])
        self.assertEqual((res["status"], res["sample_missing"]), ("version_mismatch", ["FMOD5_System_Close"]))
        res = self.prepare(plugins, [self.cand("full", fmodstudio=exports[:3])])
        self.assertEqual((res["status"], res["checked_symbols"]), ("installed", 3))
        (self.data / STUDIO_DLL).write_bytes(b"not a DLL")
        res = self.prepare(plugins, [self.cand("any")])
        self.assertEqual((res["status"], res["unreadable"]), ("unreadable_bindings", ["fmodstudio.dll"]))

    @needs_clang
    def test_logging_builds_use_the_logging_library_or_the_plain_one(self):
        plugins = self.game({"fmodstudioL": CALLS}, plugins={"fmodstudioL.dll": CALLS})
        both = self.cand("both", fmodstudio=CALLS, fmodstudioL=CALLS)
        self.assertEqual(self.prepare(plugins, [both])["plugins"],
                         {"fmodstudioL.bundle": both["bundles"]["fmodstudioL.bundle"]})
        plain = self.cand("plain")
        self.assertEqual(self.prepare(plugins, [plain])["plugins"],
                         {"fmodstudioL.bundle": plain["bundles"]["fmodstudio.bundle"]})

    @needs_clang
    def test_one_library_under_two_names_is_installed_once(self):
        # two copies would be two FMODs that don't know each other's handles; the link keeps them one
        plugins = self.game({"fmod": CALLS[:1], "fmodstudio": CALLS[1:]},
                            plugins={"fmod.dll": CALLS[:1], "fmodstudio.dll": CALLS[1:]})
        res = self.prepare(plugins, [self.cand("mac")])
        self.assertEqual(res["replaced_plugins"], plugins)
        self.assertEqual(sorted(res["plugins"]), ["fmod.bundle", "fmodstudio.bundle"])
        (self.data / "app.info").write_text("Co\nGame")
        app = self.root / "out/Game.app"
        app.parent.mkdir()
        assemble(self.data, Template(fake_unity(self.root)), app, plugins=res["plugins"])
        folder = app / "Contents/PlugIns"
        self.assertEqual(os.readlink(folder / "fmod.bundle"), "fmodstudio.bundle")
        self.assertTrue((folder / "fmodstudio.bundle").is_dir() and not (folder / "fmodstudio.bundle").is_symlink())
        self.assertTrue(os.path.samefile(fmod.bundle_binary(folder / "fmod.bundle"),
                                         fmod.bundle_binary(folder / "fmodstudio.bundle")))
        verify = subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], capture_output=True, text=True)
        self.assertEqual(verify.returncode, 0, verify.stderr)
        # alone, the other name gets the bundle itself
        (self.data / "Managed/FMODUnity.dll").write_bytes(fmod_assembly({"fmod": CALLS[:1]}))
        res = self.prepare(plugins, [self.cand("again")])
        self.assertEqual([(n, p.name, p.is_symlink()) for n, p in res["plugins"].items()],
                         [("fmod.bundle", "fmodstudio.bundle", False)])

    def test_no_mac_library(self):
        self.assertEqual(self.prepare(self.game(), []),
                         {"status": "no_mac_library", "required_symbols": 2, "game_version": "2.02.07"})
        self.assertEqual(self.prepare([RESONANCE_DLL], []), {"status": "not_used"})

    @needs_clang
    def test_unreadable_assemblies(self):
        plugins = self.game()
        good = (self.data / "Managed/FMODUnity.dll").read_bytes()
        broken = build_synthetic_dotnet_dll(typedefs=[("FMOD", "Uses")], methods=["Play"])[:0x90]
        script = self.data / "Managed/Assembly-CSharp.dll"
        script.write_bytes(broken)  # a damaged script without FMOD's library names doesn't matter
        self.assertEqual(self.prepare(plugins, [self.cand("mac")])["status"], "installed")
        script.write_bytes(broken + b"\0FMOD\0")  # nor one that only uses the FMOD namespace
        self.assertEqual(self.prepare(plugins, [self.cand("two")])["status"], "installed")
        script.write_bytes(broken + b"\0fmodstudio\0")
        res = self.prepare(plugins, [self.cand("three")])
        self.assertEqual((res["status"], res["unreadable"]), ("unreadable_bindings", ["Assembly-CSharp.dll"]))
        self.assertTrue(res["errors"]["Assembly-CSharp.dll"])
        # excluded files are Unity's own, replaced in the converted game
        res = self.prepare(plugins, [self.cand("four")], excluded_managed=lambda n: n if n == script.name else None)
        self.assertEqual(res["status"], "installed")
        script.unlink()
        (self.data / "Managed/FMODUnity.dll").write_bytes(good[:0x90])
        self.assertEqual(self.prepare(plugins, [])["unreadable"], ["FMODUnity.dll"])


class ConvertTests(TempDirTest):
    """What convert() does with the result: steps, warnings, and what it gives assemble()."""

    def convert(self, native_plugins, backend="mono", steam_result=None, fmod_result=None, **options):
        data = self.root / "Game_Data"
        data.mkdir()
        (data / "globalgamemanagers").write_bytes(b"x")
        profile = {"product": "Game", "company": "Co", "unity": "2022.3.38f1", "backend": backend, "video_clips": 0,
                   "native_plugins": native_plugins, "shader_files": {}, "data_dir": str(data), "adapters": [],
                   "game_assembly": str(self.root / "GameAssembly.dll")}
        built = dict(dylib=self.root / "x", functions=1, instructions=1, unsupported=0, files=1, lift_seconds=0,
                     compile_seconds=0)
        checks = {"shader_check": {"state": "skipped", "message": ""}, "boot_test": {"state": "skipped", "message": ""}}
        self.events, assembled = [], {}

        def fake_assemble(*args, **kw):
            assembled.update(kw)
            return {"files": {}, "bundle_identifier": "local.gameporting.co.game"}

        with mock.patch.multiple(conv, inspect=mock.Mock(return_value=profile), blockers=mock.Mock(return_value=[]),
                                 find_unity=mock.DEFAULT, Template=mock.DEFAULT, find_layouts=mock.DEFAULT,
                                 find_hlslcc=mock.DEFAULT, verify_layouts=mock.Mock(return_value=1),
                                 patch_graphics_api=mock.Mock(return_value=([2], [16])), assemble=fake_assemble,
                                 find_steam_mac_libraries=mock.Mock(return_value=[]),
                                 find_fmod_mac_libraries=mock.Mock(return_value=[])), \
                mock.patch.object(conv.il2cpp, "find_toolchain"), \
                mock.patch.object(conv.il2cpp, "build", return_value=built), \
                mock.patch.object(conv.steam, "prepare_steam", return_value=steam_result), \
                mock.patch.object(conv.fmod, "prepare_fmod", return_value=fmod_result) as prepare, \
                mock.patch.object(conv.validate, "validate", return_value=checks):
            result = conv.convert(self.root, self.root / "out", config={}, log=lambda line: None,
                                  progress=self.events.append, shader_check=False, boot_test=False, **options)
        self.prepare = prepare
        steps = {s["name"]: s for s in result["steps"]}
        self.message = next(e["message"] for e in self.events if e.get("stage") == "adapters")
        return result, steps.get("fmod"), assembled

    def test_fmod_and_steam_are_installed_together(self):
        steam_dll = "Plugins/x86_64/steam_api64.dll"
        result, step, assembled = self.convert(
            [STUDIO_DLL, RESONANCE_DLL, steam_dll, "Plugins/other.dll"],
            steam_result={"status": "installed", "replacements": {}, "plugins": {"steam_api64.bundle": Path("/s")},
                          "info_env": {"SteamAppId": "480"}, "replaced_plugins": [steam_dll], "patched_structs": 0,
                          "patched_dlls": [], "checked_symbols": 1, "app_id": "480", "app_id_source": "x",
                          "source": "s"},
            fmod_result={"status": "installed", "plugins": {"resonanceaudio.bundle": Path("/r"),
                                                            "fmodstudio.bundle": Path("/f")},
                         "replaced_plugins": [STUDIO_DLL, RESONANCE_DLL], "checked_symbols": 567,
                         "game_version": "2.02.07", "mac_version": "2.02.35", "source": "pkg"})
        self.assertEqual(self.message, "Preparing FMOD sound and Steam support")
        self.assertEqual(sorted(assembled["plugins"]),
                         ["fmodstudio.bundle", "resonanceaudio.bundle", "steam_api64.bundle"])
        self.assertEqual(step, {"name": "fmod", "status": "installed", "checked_symbols": 567,
                                "bundles": ["fmodstudio.bundle", "resonanceaudio.bundle"], "source": "pkg",
                                "replaced_plugins": [STUDIO_DLL, RESONANCE_DLL], "game_version": "2.02.07",
                                "mac_version": "2.02.35"})
        self.assertEqual(next(s for s in result["steps"] if s["name"] == "steam")["bundles"], ["steam_api64.bundle"])
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn("Plugins/other.dll", result["warnings"][0])

    def test_mismatch_is_a_clear_warning(self):
        result, step, assembled = self.convert([STUDIO_DLL], allow_missing_packages=True, fmod_result={
            "status": "version_mismatch", "required_symbols": 2, "missing_symbols": 0, "sample_missing": [],
            "reason": "the game uses FMOD 2.01.05", "game_version": "2.01.05", "mac_version": "2.02.35", "source": "p"})
        self.assertEqual(self.message, "Preparing FMOD sound")
        self.assertIsNone(assembled["plugins"])
        self.assertEqual(step["status"], "version_mismatch")
        self.assertEqual(result["warnings"],
                         [f"FMOD version mismatch: the game uses FMOD 2.01.05 ({STUDIO_DLL} skipped)."])

    def test_il2cpp_games_keep_the_general_warning(self):
        result, step, assembled = self.convert([STUDIO_DLL], backend="il2cpp", allow_missing_packages=True)
        self.prepare.assert_not_called()
        self.assertEqual(step, {"name": "fmod", "status": "il2cpp_unsupported"})
        self.assertIsNone(assembled["plugins"])
        self.assertEqual(self.message, "No game-specific fixes needed")
        self.assertIn(STUDIO_DLL, result["warnings"][0])
        self.assertTrue(any("sound engine (FMOD) is Windows-only" in m for m in result["summary"]["whats_missing"]))

    def test_games_without_fmod_have_no_fmod_step(self):
        _, step, assembled = self.convert([])
        self.prepare.assert_not_called()
        self.assertIsNone(step)
        self.assertIsNone(assembled["plugins"])


class ReportTests(unittest.TestCase):
    def summarize(self, **step):
        self.report = {
            "result": "built", "app": "/out/Game.app", "warnings": [], "manifest": {}, "validation": {},
            "steps": [dict(name="fmod", **step)],
            "profile": {"product": "Game", "company": "Co", "unity": "2022.3.38f1", "backend": "mono", "video_clips": 0,
                        "native_plugins": [STUDIO_DLL, RESONANCE_DLL, "Plugins/x86_64/XInputInterface64.dll"]}}
        s = self.report["summary"] = report.summarize(self.report)
        self.assertTrue(any("XInputInterface64.dll" in m for m in s["whats_missing"]))
        self.assertFalse(any("unknown" in m for m in s["whats_missing"]))
        return s["what_we_did"], [m for m in s["whats_missing"] if "fmodstudio.dll" in m], s["whats_missing"]

    def test_installed(self):
        did, notes, missing = self.summarize(
            status="installed", bundles=["fmodstudio.bundle", "resonanceaudio.bundle"], game_version="2.02.07",
            mac_version="2.02.35", replaced_plugins=[STUDIO_DLL, RESONANCE_DLL])
        self.assertIn("Added Mac FMOD audio support (fmodstudio.bundle, resonanceaudio.bundle; FMOD 2.02.35 in place "
                      "of the game's 2.02.07).", did)
        self.assertEqual(notes, [])
        self.assertFalse(any("FMOD" in m for m in missing))

    def test_installed_without_the_spatializer(self):
        did, notes, missing = self.summarize(status="installed", bundles=["fmodstudio.bundle"], game_version=None,
                                             mac_version=None, replaced_plugins=[STUDIO_DLL])
        self.assertIn("Added Mac FMOD audio support (fmodstudio.bundle).", did)
        self.assertEqual(notes, [])
        self.assertTrue(any("spatializer" in m and "resonanceaudio.dll" in m for m in missing))

    def test_left_out(self):
        effect = "the game will probably have no sound, and it may not start (Windows-only file: fmodstudio.dll)"
        for step, expected in (
                (dict(status="no_mac_library", game_version="2.02.07"),
                 ["FMOD 2.02.07", "no Mac FMOD for Unity package was found in tools/fmod",
                  "Put the FMOD for Unity 2.02 package"]),
                (dict(status="no_mac_library", game_version=None), ["(FMOD)", "Put the FMOD for Unity package"]),
                (dict(status="version_mismatch", game_version="2.01.05", mac_version="2.02.35",
                      reason="the game uses FMOD 2.01.05 and the Mac library is FMOD 2.02.35"),
                 ["FMOD version mismatch: the game uses FMOD 2.01.05", "2.02.35", "Put the FMOD for Unity 2.01 package"]),
                (dict(status="version_mismatch", game_version="2.02.35", mac_version="2.02.07", missing_symbols=3,
                      sample_missing=["FMOD_New"]), ["3 FMOD functions", "Put a newer FMOD for Unity 2.02 package"]),
                (dict(status="incompatible_arch", game_version="2.02.07"), ["Apple Silicon (arm64)"]),
                (dict(status="unreadable_bindings", unreadable=["FMODUnity.dll"],
                      errors={"FMODUnity.dll": "the file ends early"}), ["FMODUnity.dll", "couldn't be read"])):
            with self.subTest(step=step):
                did, notes, missing = self.summarize(**step)
                self.assertFalse(any("FMOD" in d for d in did))
                self.assertEqual(len(notes), 1)
                self.assertEqual(missing[0], notes[0])  # the most serious comes first
                for text in [effect, *expected]:
                    self.assertIn(text, notes[0])
                md = "\n".join(report.markdown(self.report))
                for symbol in step.get("sample_missing", ()):
                    self.assertIn(f"missing symbol: {symbol}", md)
                for name, why in step.get("errors", {}).items():
                    self.assertIn(f"unreadable: {name}: {why}", md)

    def test_il2cpp_keeps_the_general_note(self):
        _, notes, _ = self.summarize(status="il2cpp_unsupported")
        self.assertEqual(len(notes), 1)
        self.assertIn("The game's sound engine (FMOD) is Windows-only", notes[0])


@unittest.skipUnless(PACKAGE.is_file(), f"{PACKAGE.name} not present locally")
class RealPackageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cache = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.cache, ignore_errors=True)
        with environment():
            cls.candidates = find_fmod_mac_libraries(cache_dir=cls.cache)
        cls.cand = next(c for c in cls.candidates if c["source"] == PACKAGE.name)

    def test_package_contents(self):
        self.assertEqual(self.cand["version"], (2, 2, 35))
        bundles = self.cand["bundles"]
        self.assertEqual(sorted(bundles), ["fmodstudio.bundle", "fmodstudioL.bundle", "resonanceaudio.bundle"])
        exports = {name: steam.dylib_exports(fmod.bundle_binary(b)) for name, b in bundles.items()}
        self.assertEqual(len(exports["fmodstudio.bundle"]), 1575)
        self.assertEqual(len(exports["resonanceaudio.bundle"]), 636)
        self.assertLessEqual({*CALLS}, exports["fmodstudioL.bundle"])

    @unittest.skipUnless(MULLET.is_dir(), "Mullet Mad Jack Demo not present locally")
    def test_mullet_mad_jack_demo(self):
        plugins = sorted(p.relative_to(MULLET).as_posix() for p in (MULLET / "Plugins").rglob("*.dll"))
        with tempfile.TemporaryDirectory() as work:
            res = fmod.prepare_fmod(MULLET, plugins, work, self.candidates)
        self.assertEqual(res["status"], "installed")
        self.assertEqual((res["game_version"], res["mac_version"], res["checked_symbols"]), ("2.02.07", "2.02.35", 567))
        self.assertEqual(sorted(res["plugins"]), ["fmodstudio.bundle", "resonanceaudio.bundle"])
        self.assertEqual(sorted(res["replaced_plugins"]), [STUDIO_DLL, RESONANCE_DLL])

    @unittest.skipUnless(platform.machine() == "arm64", "loads the arm64 library")
    def test_the_rules_hold_in_the_real_library(self):
        """The version rule, and that two copies of the library are two FMODs (no sound device is opened)."""
        with tempfile.TemporaryDirectory() as tmp:
            original = self.cand["bundles"]["fmodstudio.bundle"]
            shutil.copytree(original, Path(tmp) / "fmod.bundle")
            os.symlink(original, Path(tmp) / "link.bundle")
            lib, copy, link = (ctypes.CDLL(str(b / "Contents/MacOS/fmodstudio"))
                               for b in (original, Path(tmp) / "fmod.bundle", Path(tmp) / "link.bundle"))
            for number, result in ((0x00020207, 0), (0x00020107, 20), (0x00020306, 20)):  # 20: HEADER_MISMATCH
                system = ctypes.c_void_p()
                self.assertEqual(lib.FMOD5_System_Create(ctypes.byref(system), ctypes.c_uint(number)), result)
                if result == 0:
                    good = system
            found = ctypes.c_uint()
            for caller, result in ((lib, 0), (link, 0), (copy, 30)):  # 30: INVALID_HANDLE
                self.assertEqual(caller.FMOD5_System_GetVersion(good, ctypes.byref(found)), result)
            lib.FMOD5_System_Release(good)


if __name__ == "__main__":
    unittest.main()
