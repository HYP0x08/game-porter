"""Tests for gameport.layouts: object layouts read from the user's Unity install.

    cd converter && python3 -m unittest tests.test_layouts

The rule tests use synthetic layouts. The install tests use every Unity install the converter can find (Unity Hub
and converter/local.json) and are skipped when there is none: each install's layouts must read and rewrite the Mac
player template's own built-in shaders byte for byte. When the old private layout files are present
(tools/typetree-dumps, never shipped), the install layouts must also equal them.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path

from gameport import layouts as L
from gameport.tools import load_config, unity_installs
from gameport.typetree import ALIGN, SerializedFile, write_object

REPO = Path(__file__).resolve().parents[2]
DUMPS = REPO / "tools" / "typetree-dumps"
FULL = ("Name", "TypeName", "MetaFlag", "ByteSize", "TypeFlags", "Version", "Level")


def names(node):
    return [s["Name"] for s in node["SubNodes"]]


def signature(node, keys):
    return tuple(node.get(k) for k in keys), tuple(signature(s, keys) for s in node.get("SubNodes", []))


def reader_signature(node):
    """What the reader and writer use: names, types, align flags and nesting."""
    return ((node["Name"], node["TypeName"], bool(node["MetaFlag"] & ALIGN)),
            tuple(reader_signature(s) for s in node.get("SubNodes", [])))


def installs():
    found = []
    for version, contents in sorted(unity_installs(load_config()).items()):
        try:
            found.append((version, contents, L.Layouts(contents)))
        except (L.LayoutError, ValueError):
            pass  # e.g. a newer Unity whose files use a format the converter doesn't read
    return found


class Rules(unittest.TestCase):
    def editor_shader(self):
        n = L._node
        pass_ = n("data", "SerializedPass", [n("m_Tags", "int"), n("m_PackageRequirements", "X"), n("m_Name", "int")])
        sub = n("data", "SerializedSubShader", [n("m_Passes", "vector", [L._array(pass_)]), n("m_LOD", "int"),
                                                 n("m_PackageRequirements", "X")])
        parsed = n("m_ParsedForm", "SerializedShader", [n("m_SubShaders", "vector", [L._array(sub)])])
        return n("Base", "Shader", [n("m_ObjectHideFlags", "unsigned int"), n("m_PrefabAsset", "PPtr"),
                                    n("m_Name", "string"), parsed, n("m_DefaultTextures", "map"),
                                    n("m_CompileInfo", "X"), n("m_AssetGUID", "GUID")])

    def test_editor_only_fields_are_removed(self):
        editor = self.editor_shader()
        player = L.player_tree(editor, L.SHADER)
        self.assertEqual(names(player), ["m_Name", "m_ParsedForm", "m_AssetGUID"])
        sub = player["SubNodes"][1]["SubNodes"][0]["SubNodes"][0]["SubNodes"][1]
        self.assertEqual(names(sub), ["m_Passes", "m_LOD"])
        self.assertEqual(names(sub["SubNodes"][0]["SubNodes"][0]["SubNodes"][1]), ["m_Tags", "m_Name"])
        self.assertEqual(len(editor["SubNodes"]), 7, "the Editor layout itself is left alone")
        self.assertEqual(player["SubNodes"][1]["SubNodes"][0]["Level"], 2, "levels are renumbered")

    def test_player_only_fields_are_added(self):
        n = L._node
        editor = n("Base", "BuildSettings", [n("m_ObjectHideFlags", "unsigned int"), n("isDebugBuild", "bool"),
                                             n("hasClusterRendering", "bool", meta=ALIGN), n("m_GraphicsAPIs", "vector")])
        player = L.player_tree(editor, L.BUILD_SETTINGS)
        self.assertEqual(names(player), ["isDebugBuild", "hasClusterRendering", "m_Version", "m_AuthToken",
                                         "m_GraphicsAPIs"])
        value = {"isDebugBuild": False, "hasClusterRendering": True, "m_Version": "6000.0.61f1", "m_AuthToken": "",
                 "m_GraphicsAPIs": []}
        player["SubNodes"][-1] = L._vector("m_GraphicsAPIs", L._prim("data", "int", 4))
        self.assertEqual(write_object(value, player),
                         b"\0\1\0\0" + b"\x0b\0\0\0" + b"6000.0.61f1\0" + b"\0\0\0\0" + b"\0\0\0\0")

    def test_a_missing_anchor_is_an_error(self):
        with self.assertRaises(L.LayoutError):
            L.player_tree(L._node("Base", "BuildSettings", [L._node("x", "int")]), L.BUILD_SETTINGS)

    def test_common_strings_from_a_binary(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d, "Unity")
            p.write_bytes(b"junk" + L.COMMON_STRINGS_START + b"Array\0Base\0\0more")
            self.assertEqual(L.common_strings(p), {0: "AABB", 5: "AnimationClip", 19: "AnimationCurve", 34: "Array",
                                                   40: "Base"})
            p.write_bytes(b"no table here")
            with self.assertRaises(L.LayoutError):
                L.common_strings(p)

    def test_missing_install_files_are_named(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(L.LayoutError, "MacOS/Unity is missing"):
                L.Layouts(d)


@unittest.skipUnless(installs(), "no Unity install found")
class FromInstalls(unittest.TestCase):
    def test_player_template_shaders_round_trip(self):
        for version, contents, layouts in installs():
            files = sorted(Path(contents, "PlaybackEngines/MacStandaloneSupport/Variations").glob(
                "*/UnityPlayer.app/Contents/**/unity default resources"))
            if not files:
                continue
            with self.subTest(unity=version):
                sf = SerializedFile(str(files[0]))
                tree = layouts.release_tree(L.SHADER)
                shaders = [pid for pid, o in sf.objects.items() if o["class_id"] == L.SHADER]
                self.assertTrue(shaders)
                for pid in shaders:
                    self.assertEqual(write_object(sf.read_object(pid, tree), tree, sf.e), bytes(sf.object_bytes(pid)))

    @unittest.skipUnless(DUMPS.is_dir(), "the old private layout files are not here")
    def test_equal_to_the_old_layout_files(self):
        for version, contents, layouts in installs():
            dump = DUMPS / f"{version}.json"
            if not dump.is_file():
                same_minor = sorted(DUMPS.glob(".".join(version.split(".")[:2]) + ".*.json"))
                if not same_minor:
                    continue
                dump = same_minor[-1]
            with self.subTest(unity=version, layouts=dump.name):
                classes = {c["TypeID"]: c["ReleaseRootNode"] for c in json.loads(dump.read_text())["Classes"]}
                for cid in (L.SHADER, L.BUILD_SETTINGS):
                    self.assertEqual(signature(layouts.release_tree(cid), FULL), signature(classes[cid], FULL), cid)
                self.assertEqual(reader_signature(layouts.release_tree(L.VIDEO_CLIP)),
                                 reader_signature(classes[L.VIDEO_CLIP]))


if __name__ == "__main__":
    unittest.main()
