"""Tests for player-only Unity installs: Mac Build Support alone (no Editor), with object layouts from a
TypeTreeDumps file.

    cd converter && python3 -m unittest tests.test_player_only

The install is laid out like `pkgutil --expand-full UnitySetup-Mac-Mono-Support-for-Editor-<version>.pkg <dir>`.
When a real TypeTreeDumps file is in tools/typetree-dumps (or $GAMEPORT_TEST_TYPETREE_DUMP names one), its
Shader and BuildSettings layouts are also read.
"""
import json
import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gameport import layouts as L
from gameport import tools
from gameport.assemble import Template
from gameport.tools import (ToolError, find_layouts, find_unity, is_player_only, player_support_dir,
                            unity_installs)

VERSION = "2021.1.29f1"
REPO = Path(__file__).resolve().parents[2]


def touch(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def expanded_pkg(root):
    """A folder like the expanded Mac Build Support (Mono) .pkg of Unity 2021.1."""
    payload = root / "TargetSupport.pkg.tmp" / "Payload"
    app = payload / "Variations/macos_arm64_nondevelopment_mono/UnityPlayer.app/Contents"
    touch(app / "MacOS/UnityPlayer")
    touch(app / "Frameworks/UnityPlayer.dylib")
    touch(app / "Resources/unity default resources")
    touch(payload / "Variations/mono/Managed/UnityEngine.CoreModule.dll")
    touch(payload / "Source/Player/MacPlayer/MacPlayerEntryPoint/Resources/MainMenu.nib/keyedobjects.nib")
    touch(payload / "Source/Player/MacPlayer/MacPlayerEntryPoint/Resources/PlayerIcon.icns")
    touch(payload / "MonoBleedingEdge/etc/mono/config")
    touch(root / "TargetSupport.pkg.tmp" / "PackageInfo")
    return payload


def dump_file(folder, version=VERSION):
    """A small TypeTreeDumps InfoJson file with player layouts for Shader and BuildSettings."""
    n = L._node
    shader = n("Base", "Shader", [L._string("m_Name"), n("m_ShaderIsBaked", "bool", size=1)], meta=0x8000)
    settings = n("Base", "BuildSettings", [n("hasClusterRendering", "bool", size=1, meta=0x4000),
                                          L._string("m_Version", meta=0x8000)])
    classes = [{"TypeID": L.SHADER, "Name": "Shader", "ReleaseRootNode": shader, "EditorRootNode": None},
               {"TypeID": L.BUILD_SETTINGS, "Name": "BuildSettings", "ReleaseRootNode": settings}]
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{version}.json"
    path.write_text(json.dumps({"Strings": [], "Classes": classes}))
    return path


class PlayerOnly(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.saved = os.environ.get("GAMEPORT_DATA_DIR")
        os.environ["GAMEPORT_DATA_DIR"] = str(self.root / "data")
        self.pkg = self.root / "mac-mono"
        self.payload = expanded_pkg(self.pkg)
        self.dumps = self.root / "dumps"
        self.config = {"unity_players": {VERSION: str(self.pkg)}, "typetree_dumps": str(self.dumps)}

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("GAMEPORT_DATA_DIR", None)
        else:
            os.environ["GAMEPORT_DATA_DIR"] = self.saved
        self.tmp.cleanup()

    def test_the_expanded_pkg_and_its_payload_are_both_accepted(self):
        self.assertEqual(player_support_dir(self.pkg), self.payload.absolute())
        self.assertEqual(player_support_dir(self.payload), self.payload.absolute())
        self.assertIsNone(player_support_dir(self.root / "nowhere"))

    def test_found_as_an_install_of_its_version(self):
        contents = find_unity(VERSION, self.config)
        self.assertTrue(is_player_only(contents))
        info = plistlib.loads((contents / "Info.plist").read_bytes())
        self.assertEqual(info["CFBundleVersion"], VERSION)
        self.assertTrue((contents / "PlaybackEngines/MacStandaloneSupport/Variations").is_dir())

    def test_the_build_number_can_be_given(self):
        config = {"unity_players": {VERSION: {"player": str(self.pkg), "build": "db29239097bd"}}}
        template = Template(find_unity(VERSION, config))
        self.assertEqual((template.version, template.build), (VERSION, "db29239097bd"))

    def test_template_uses_the_arm64_player_and_keeps_the_game_class_libraries(self):
        template = Template(find_unity(VERSION, self.config))
        self.assertTrue(template.player_only)
        self.assertTrue(template.player.name == "UnityPlayer.app" and "arm64" in template.player.parent.name)
        self.assertIsNone(template.bcl)
        self.assertIsNotNone(template.player_source("UnityEngine.CoreModule.dll"))  # engine DLLs: Mac ones
        self.assertIsNone(template.player_source("mscorlib.dll"))  # class library: the game's own

    def test_layouts_come_from_the_typetree_dump(self):
        dump_file(self.dumps)
        layouts = find_layouts(find_unity(VERSION, self.config), self.config)
        self.assertIsInstance(layouts, L.DumpLayouts)
        self.assertIn("TypeTreeDumps", layouts.origin)
        self.assertEqual([s["Name"] for s in layouts.release_tree(L.SHADER)["SubNodes"]],
                         ["m_Name", "m_ShaderIsBaked"])
        self.assertEqual(layouts.release_tree(L.SHADER)["SubNodes"][0]["Level"], 1)
        self.assertIs(layouts.release_tree(L.VIDEO_CLIP), L.VIDEO_CLIP_TREE)

    def test_a_typetree_dumps_checkout_works_too(self):
        dump_file(self.dumps / "InfoJson")
        self.assertIsInstance(find_layouts(find_unity(VERSION, self.config), self.config), L.DumpLayouts)

    def test_with_downloading_off_a_missing_dump_says_how_to_get_it(self):
        config = dict(self.config, typetree_dumps_download=False)
        with self.assertRaisesRegex(ToolError, f"curl .*TypeTreeDumps/main/InfoJson/{VERSION}.json"):
            find_layouts(find_unity(VERSION, config), config)

    def fake_fetch(self, content=None, error=None):
        calls = []

        def fetch(url, dst, timeout):
            calls.append(url)
            if error:
                Path(dst).write_text('{"Classes": [')  # a partial file, as a broken download leaves
                raise OSError(error)
            if content is None:
                src = dump_file(self.root / "server")
                Path(dst).write_bytes(src.read_bytes())
            else:
                Path(dst).write_text(content)
        return fetch, calls

    def test_a_missing_dump_is_downloaded_once(self):
        fetch, calls = self.fake_fetch()
        with mock.patch.object(tools, "_fetch", fetch):
            contents = find_unity(VERSION, self.config)
            first = find_layouts(contents, self.config, log=lambda m: None)
            again = find_layouts(contents, self.config, log=lambda m: None)
        self.assertEqual(calls, [tools.TYPETREE_DUMPS_URL.format(version=VERSION)])
        saved = Path(os.environ["GAMEPORT_DATA_DIR"]) / "typetree-dumps" / f"{VERSION}.json"
        self.assertTrue(saved.is_file())
        self.assertIn(str(saved), first.origin)
        self.assertEqual(first.origin, again.origin)

    def test_a_failed_download_leaves_nothing_and_says_how_to_do_it_by_hand(self):
        fetch, _ = self.fake_fetch(error="Could not resolve host")
        folder = self.root / "data" / "typetree-dumps"
        with mock.patch.object(tools, "_fetch", fetch):
            with self.assertRaisesRegex(ToolError, "Could not resolve host.*by hand.*curl"):
                find_layouts(find_unity(VERSION, self.config), self.config, log=lambda m: None)
        self.assertEqual(list(folder.iterdir()), [])

    def test_a_download_that_is_not_a_layout_file_is_not_kept(self):
        folder = self.root / "dl"
        fetch, _ = self.fake_fetch(content="404: Not Found")
        with self.assertRaisesRegex(ToolError, "can't be used"):
            tools.download_typetree_dump(VERSION, folder, log=lambda m: None, fetch=fetch)
        self.assertEqual(list(folder.iterdir()), [])

    def test_only_unity_versions_are_downloaded(self):
        fetch, calls = self.fake_fetch()
        for bad in ("../../x", "2021.1.29f1/../a", "latest", "2021.1.29f1?x=1"):
            with self.subTest(version=bad), self.assertRaises(ToolError):
                tools.download_typetree_dump(bad, self.root / "dl", log=lambda m: None, fetch=fetch)
        self.assertEqual(calls, [])

    def test_a_full_install_of_the_same_version_wins(self):
        full = self.root / "Unity.app" / "Contents"
        full.mkdir(parents=True)
        (full / "Info.plist").write_bytes(plistlib.dumps({"CFBundleVersion": VERSION}))
        config = dict(self.config, unity_roots=[str(full)])
        self.assertEqual(unity_installs(config)[VERSION], full)

    def test_a_moved_player_folder_is_followed(self):
        find_unity(VERSION, self.config)
        other = self.root / "elsewhere"
        expanded_pkg(other)
        contents = find_unity(VERSION, {"unity_players": {VERSION: str(other)}})
        self.assertEqual(Path(os.readlink(contents / "PlaybackEngines/MacStandaloneSupport")),
                         player_support_dir(other))


def real_dump():
    env = os.environ.get("GAMEPORT_TEST_TYPETREE_DUMP")
    if env:
        return Path(env)
    found = sorted((REPO / "tools" / "typetree-dumps").glob("*.json"))
    return found[0] if found else None


@unittest.skipUnless(real_dump(), "no real TypeTreeDumps file here")
class RealDump(unittest.TestCase):
    def test_shader_and_build_settings_layouts(self):
        layouts = L.DumpLayouts(real_dump())
        shader = [s["Name"] for s in layouts.release_tree(L.SHADER)["SubNodes"]]
        self.assertEqual(shader[0], "m_Name")
        self.assertIn("compressedBlob", shader)
        self.assertNotIn("m_ObjectHideFlags", shader)  # a player layout, not the Editor's
        settings = [s["Name"] for s in layouts.release_tree(L.BUILD_SETTINGS)["SubNodes"]]
        self.assertIn("m_GraphicsAPIs", settings)


if __name__ == "__main__":
    unittest.main()
