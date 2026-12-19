"""Tests for converting without the Unity Editor: Mac players downloaded from Unity (unity_players.py), the IL2CPP
API list from Il2CppVersions (il2cpp_api.py), and how tools, il2cpp and preflight use them. No network: downloads
go through fake fetch functions, and pkgutil through a fake expand.

    cd converter && python3 -m unittest tests.test_unity_downloads
"""
import base64
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gameport import il2cpp, il2cpp_api, preflight, tools
from gameport import unity_players as U
from gameport.assemble import Template

VERSION, CHANGESET = "6000.3.11f1", "3000ef702840"
BASE = f"https://download.unity3d.com/download_unity/{CHANGESET}"
PKG = {"mono": f"{BASE}/MacEditorTargetInstaller/UnitySetup-Mac-Mono-Support-for-Editor-{VERSION}.pkg",
       "il2cpp": f"{BASE}/MacEditorTargetInstaller/UnitySetup-Mac-IL2CPP-Support-for-Editor-{VERSION}.pkg"}
PKG_BYTES = {"mono": b"mono package " * 50, "il2cpp": b"il2cpp package " * 50}
API = ["il2cpp_init", "il2cpp_shutdown", "il2cpp_set_data_dir", "il2cpp_domain_get"]


def md5(data):
    return "md5-" + base64.b64encode(hashlib.md5(data).digest()).decode()


def mod(id_, backend, platform_bytes=None):
    data = platform_bytes if platform_bytes is not None else PKG_BYTES[backend]
    return {"id": id_, "type": "PKG", "url": PKG[backend], "downloadSize": {"value": len(data), "unit": "BYTE"},
            "installedSize": {"value": 10 * len(data), "unit": "BYTE"}, "integrity": md5(data)}


def release_record():
    """Shaped like Unity's answer for 6000.3.11f1: mac-mono with the Linux Editor, mac-il2cpp with the Mac Editor."""
    return {"offset": 0, "limit": 1, "total": 1, "results": [{
        "version": VERSION, "shortRevision": CHANGESET, "stream": "LTS", "downloads": [
            {"platform": "LINUX", "architecture": "X86_64", "modules": [mod("mac-mono", "mono"),
                                                                         {"id": "mac-server", "type": "PKG", "url": "x"}]},
            {"platform": "MAC_OS", "architecture": "ARM64", "modules": [mod("mac-il2cpp", "il2cpp")]},
            {"platform": "WINDOWS", "architecture": "X86_64", "modules": [
                {"id": "mac-mono", "type": "EXE", "url": f"{BASE}/TargetSupportInstaller/x.exe"}]},
        ]}]}


def header(names):
    return "\n".join(f"DO_API(void, {n}, ());" for n in names) + "\n"


class Server:
    """A fake internet: url -> bytes; anything else is a 404, as curl -f reports it."""

    def __init__(self, files):
        self.files, self.calls = files, []

    def fetch(self, url, dst):
        self.calls.append(url)
        if url not in self.files:
            raise OSError("curl: (22) The requested URL returned error: 404")
        Path(dst).write_bytes(self.files[url])


def fake_expand(pkg, dst):
    """What pkgutil --expand-full makes of a Mac Build Support .pkg: TargetSupport.pkg.tmp/Payload/..."""
    backend = "il2cpp" if b"il2cpp" in Path(pkg).read_bytes() else "mono"
    payload = Path(dst) / "TargetSupport.pkg.tmp" / "Payload"
    player = payload / "Variations" / f"macos_arm64_player_nondevelopment_{backend}" / "UnityPlayer.app" / "Contents"
    for rel in ["MacOS/UnityPlayer", "Resources/unity default resources"]:
        (player / rel).parent.mkdir(parents=True, exist_ok=True)
        (player / rel).write_text(backend)
    for rel in [f"Variations/{backend}/Managed/UnityEngine.CoreModule.dll", "MonoBleedingEdge/etc/mono/config",
                "Source/Player/MacPlayer/MacPlayerEntryPoint/Resources/PlayerIcon.icns",
                "Source/Player/MacPlayer/MacPlayerEntryPoint/Resources/MainMenu.nib/keyedobjects.nib"]:
        (payload / rel).parent.mkdir(parents=True, exist_ok=True)
        (payload / rel).write_text("shared")


class Downloads(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = os.environ.get("GAMEPORT_DATA_DIR")
        os.environ["GAMEPORT_DATA_DIR"] = self.tmp.name
        files = {U.RELEASE_API.format(version=VERSION): json.dumps(release_record()).encode(),
                 PKG["mono"]: PKG_BYTES["mono"], PKG["il2cpp"]: PKG_BYTES["il2cpp"]}
        self.server = Server(files)

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("GAMEPORT_DATA_DIR", None)
        else:
            os.environ["GAMEPORT_DATA_DIR"] = self.saved
        self.tmp.cleanup()


class Players(Downloads):
    def test_modules_come_from_the_right_editor_lists(self):
        record = release_record()["results"][0]
        self.assertEqual(U.module(record, "mono")["url"], PKG["mono"])  # listed with the Linux Editor only
        self.assertEqual(U.module(record, "il2cpp")["url"], PKG["il2cpp"])
        self.assertEqual(U.module(record, "il2cpp")["md5"], md5(PKG_BYTES["il2cpp"])[4:])

    def test_a_player_is_downloaded_once_and_both_backends_share_a_folder(self):
        a = U.ensure(VERSION, "il2cpp", self.server.fetch, log=lambda m: None, expand=fake_expand)
        b = U.ensure(VERSION, "mono", self.server.fetch, log=lambda m: None, expand=fake_expand)
        again = U.ensure(VERSION, "il2cpp", self.server.fetch, log=lambda m: None, expand=fake_expand)
        self.assertEqual(a, b)
        self.assertEqual(a, again)
        self.assertEqual(self.server.calls.count(PKG["il2cpp"]), 1)
        self.assertTrue(U.has_backend(VERSION, "mono") and U.has_backend(VERSION, "il2cpp"))
        self.assertEqual(U.changeset(VERSION), CHANGESET)
        self.assertEqual(list(U.cached_versions()), [VERSION])
        self.assertEqual([p.name for p in (U.root() / VERSION).iterdir() if p.name.startswith(".")], [])

    def test_a_download_that_doesnt_match_unitys_checksum_is_refused(self):
        self.server.files[PKG["il2cpp"]] = b"x" * len(PKG_BYTES["il2cpp"])  # right size, wrong bytes
        with self.assertRaisesRegex(U.PlayerError, "checksum"):
            U.ensure(VERSION, "il2cpp", self.server.fetch, log=lambda m: None, expand=fake_expand)
        self.assertFalse(U.support_dir(VERSION).exists())

    def test_an_incomplete_download_is_refused(self):
        self.server.files[PKG["mono"]] = PKG_BYTES["mono"][:10]
        with self.assertRaisesRegex(U.PlayerError, "incomplete"):
            U.ensure(VERSION, "mono", self.server.fetch, log=lambda m: None, expand=fake_expand)

    def test_an_unknown_version(self):
        self.server.files[U.RELEASE_API.format(version="2099.1.1f1")] = b'{"results": []}'
        with self.assertRaisesRegex(U.PlayerError, "doesn't list"):
            U.ensure("2099.1.1f1", "mono", self.server.fetch, log=lambda m: None, expand=fake_expand)

    def test_ensure_unity_gives_a_player_only_install_that_assembles(self):
        with mock.patch.object(U, "_expand", fake_expand):
            contents, how = tools.ensure_unity(VERSION, {}, "il2cpp", log=lambda m: None, fetch=self.server.fetch)
        self.assertEqual(how, "downloaded")
        self.assertTrue(tools.is_player_only(contents))
        template = Template(contents, "il2cpp")
        self.assertEqual((template.version, template.build), (VERSION, CHANGESET))
        self.assertTrue(template.player.is_dir())
        # next time it is simply an install
        self.assertEqual(tools.ensure_unity(VERSION, {}, "il2cpp", fetch=self.server.fetch)[1], "installed")

    def test_downloading_can_be_turned_off(self):
        with self.assertRaisesRegex(tools.ToolError, "needs Unity"):
            tools.ensure_unity(VERSION, {"unity_download": False}, "mono", fetch=self.server.fetch)
        self.assertEqual(self.server.calls, [])

    def test_plan_unity(self):
        state, info = tools.plan_unity(VERSION, {}, "il2cpp", fetch=self.server.fetch)
        self.assertEqual((state, info["url"], info["size"]), ("download", PKG["il2cpp"], len(PKG_BYTES["il2cpp"])))
        self.assertNotIn(PKG["il2cpp"], self.server.calls)  # planning downloads no player
        offline = Server({})
        self.assertEqual(tools.plan_unity("6000.3.12f1", {}, "il2cpp", fetch=offline.fetch)[0], "offline")
        self.assertEqual(tools.plan_unity(VERSION, {"unity_download": False}, "mono")[0], "missing")


class DownloadedPackage(Downloads):
    """A Mac Build Support .pkg the user downloaded, chosen with Use Downloaded Package (--install-package)."""

    def pkg(self, backend, data=None):
        path = Path(self.tmp.name) / "Downloads" / Path(PKG[backend]).name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(PKG_BYTES[backend] if data is None else data)
        return path

    def install(self, path):
        with mock.patch.object(tools, "downloader", lambda timeout=0: self.server.fetch), \
                mock.patch.object(U, "_expand", fake_expand):
            return preflight.install_package("unity_player", path)

    def test_the_file_name_says_version_and_backend(self):
        self.assertEqual(U.package_info(Path(PKG["il2cpp"]).name), (VERSION, "il2cpp"))
        self.assertEqual(U.package_info("UnitySetup-Mac-Mono-Support-for-Editor-2021.1.29f1.pkg"), ("2021.1.29f1", "mono"))
        with self.assertRaisesRegex(ValueError, "isn't a Mac Build Support package"):
            U.package_info("Unity-6000.3.11f1.pkg")  # the Editor

    def test_a_downloaded_package_becomes_the_player(self):
        source = self.pkg("il2cpp")
        answer = self.install(source)
        self.assertEqual((answer["ok"], answer["kind"], answer["version"], answer["checked_with_unity"]),
                         (True, "unity_player", VERSION, True))
        self.assertTrue(U.has_backend(VERSION, "il2cpp"))
        self.assertTrue(source.is_file())  # only read
        self.assertNotIn(PKG["il2cpp"], self.server.calls)  # nothing downloaded again
        self.assertEqual(tools.ensure_unity(VERSION, {}, "il2cpp", fetch=self.server.fetch)[1], "installed")

    def test_a_package_that_isnt_unitys_is_refused(self):
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.install(self.pkg("il2cpp", b"x" * len(PKG_BYTES["il2cpp"])))
        with self.assertRaisesRegex(ValueError, "isn't the whole"):
            self.install(self.pkg("mono", PKG_BYTES["mono"][:5]))
        self.assertFalse(U.support_dir(VERSION).exists())

    def test_offline_the_package_is_still_checked_for_a_player(self):
        self.server.files.clear()
        answer = self.install(self.pkg("mono"))
        self.assertFalse(answer["checked_with_unity"])
        self.assertTrue(U.has_backend(VERSION, "mono"))


class Preflight(Downloads):
    def test_a_downloadable_player_doesnt_block(self):
        profile = {"unity": VERSION, "backend": "il2cpp"}
        with mock.patch.object(tools, "downloader", lambda timeout=0: self.server.fetch), \
                mock.patch.object(preflight.il2cpp, "find_build_tools", lambda lift_python=None: {}):
            needs, template = preflight.check_tools(profile, {})
        unity = needs[0]
        self.assertEqual(unity["status"], "ready")
        self.assertFalse(unity["blocking"])
        self.assertIn("will be downloaded", unity["summary"])
        self.assertIn("No Unity Editor needed", unity["summary"])
        self.assertIsNone(template)
        action = unity["action"]  # a file the user already has, or the browser, instead of the conversion's download
        self.assertEqual((action["kind"], action["url"], action["accept_extensions"]), ("unity_player", PKG["il2cpp"], ["pkg"]))


class ApiList(Downloads):
    def setUp(self):
        super().setUp()
        self.folder = Path(self.tmp.name) / "il2cpp-api"
        tree = {"tree": [{"path": f"api/{v}.h"} for v in ("6000.3.9f1", "6000.3.10f1", "6000.0.62f1", "6000.4.0f1")]
                + [{"path": "README.md"}]}
        self.server.files.update({il2cpp_api.TREE: json.dumps(tree).encode(),
                                  il2cpp_api.RAW.format(version="6000.3.10f1"): header(API).encode(),
                                  il2cpp_api.RAW.format(version="6000.3.9f1"): header(API[:-1]).encode()})

    def test_versions_order(self):
        self.assertEqual(il2cpp_api.candidates("6000.3.11f1", ["6000.3.9f1", "6000.3.10f1", "6000.3.12f1",
                                                                "6000.4.0f1", "6000.3.10p1", "6000.3.0b4"]),
                         ["6000.3.11f1", "6000.3.10p1", "6000.3.10f1", "6000.3.9f1", "6000.3.0b4"])
        with self.assertRaises(il2cpp_api.ApiError):
            il2cpp_api.candidates("../x", [])

    def test_the_exact_version(self):
        self.server.files[il2cpp_api.RAW.format(version=VERSION)] = header(API).encode()
        path, source = il2cpp_api.find_header(VERSION, set(API) | {"UnityMain"}, self.server.fetch, folder=self.folder)
        self.assertEqual((path.name, source), (f"{VERSION}.h", VERSION))
        self.assertNotIn(il2cpp_api.TREE, self.server.calls)

    def test_an_earlier_release_of_the_same_minor_with_the_same_functions(self):
        path, source = il2cpp_api.find_header(VERSION, set(API), self.server.fetch, log=lambda m: None,
                                              folder=self.folder)
        self.assertEqual(source, "6000.3.10f1")
        il2cpp_api.find_header(VERSION, set(API), self.server.fetch, log=lambda m: None, folder=self.folder)
        self.assertEqual(self.server.calls.count(il2cpp_api.RAW.format(version="6000.3.10f1")), 1)  # kept

    def test_without_the_list_of_versions_earlier_releases_are_tried_one_by_one(self):
        del self.server.files[il2cpp_api.TREE]  # e.g. api.github.com unreachable or rate-limited
        path, source = il2cpp_api.find_header(VERSION, set(API), self.server.fetch, log=lambda m: None,
                                              folder=self.folder)
        self.assertEqual(source, "6000.3.10f1")
        self.assertIn(il2cpp_api.RAW.format(version="6000.3.10f2"), self.server.calls)  # tried, not there
        self.assertEqual(il2cpp_api.guesses("6000.3.2f1"), ["6000.3.1f2", "6000.3.1f1", "6000.3.0f2", "6000.3.0f1"])

    def test_a_list_that_lacks_a_game_function_is_not_used(self):
        with self.assertRaisesRegex(il2cpp_api.ApiError, "lacks il2cpp_new_thing"):
            il2cpp_api.find_header(VERSION, set(API) | {"il2cpp_new_thing"}, self.server.fetch, log=lambda m: None,
                                   folder=self.folder)
        self.assertEqual([p.name for p in self.folder.iterdir() if p.name.endswith(".part")], [])

    def test_a_network_failure_is_not_a_missing_version(self):
        def down(url, dst):
            raise OSError("curl: (6) Could not resolve host: raw.githubusercontent.com")
        with self.assertRaisesRegex(il2cpp_api.ApiError, "internet connection"):
            il2cpp_api.find_header(VERSION, set(API), down, folder=self.folder)

    def test_find_toolchain_uses_it_without_an_editor(self):
        with tempfile.TemporaryDirectory() as unity, \
                mock.patch.object(il2cpp, "find_build_tools", lambda lift_python=None: {"clang": "clang"}), \
                mock.patch.object(il2cpp, "pe_exports", lambda path: set(API) | {"UnityMain"}), \
                mock.patch.object(il2cpp_api, "data_path", lambda name, default: self.folder):
            found = il2cpp.find_toolchain(unity, VERSION, game_assembly="GameAssembly.dll", fetch=self.server.fetch,
                                          log=lambda m: None)
            self.assertEqual(found["api_source"], "Il2CppVersions, Unity 6000.3.10f1")
            with self.assertRaisesRegex(tools.ToolError, "missing a file"):
                il2cpp.find_toolchain(unity, VERSION)  # no download allowed


@unittest.skipUnless(os.environ.get("GAMEPORT_TEST_IL2CPP_HEADER"), "no real Il2CppVersions header here")
class RealHeader(unittest.TestCase):
    def test_declares_what_the_pehost_runtime_uses(self):
        text = Path(os.environ["GAMEPORT_TEST_IL2CPP_HEADER"]).read_text()
        names = il2cpp_api.declared(text)
        self.assertGreater(len(names), 200)
        for needed in ("il2cpp_init", "il2cpp_set_data_dir", "il2cpp_add_internal_call", "il2cpp_set_config"):
            self.assertIn(needed, names)


if __name__ == "__main__":
    unittest.main()
