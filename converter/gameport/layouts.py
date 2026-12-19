"""Object layouts (type trees) for the three object types the converter reads, taken from the user's own Unity
install. No layout file is downloaded or shipped.

- Shader (48) and BuildSettings (141): the Editor ships files that carry their *Editor* layout
  (Resources/unity_builtin_extra, and the BuildSettings.asset of its project templates). A built game uses the
  *player* layout, which differs by a short fixed list of fields: EDITOR_ONLY and PLAYER_ONLY below (the same
  in Unity 2020.3, 6000.0 and 6000.3). Field names shared by all layouts are stored once in the Unity binary
  (its "common strings"), so they are read from there too.
- VideoClip (329): no Editor file carries it. Its player layout is small and the same from 2020.3 to 6000.3,
  so it is written out below.

Every layout is checked against the game itself before it is used: convert.verify_layouts round-trips the
game's own objects byte for byte, and reading an object fails unless the layout consumes it exactly.

    layouts = Layouts("/Applications/Unity/Hub/Editor/6000.3.24f1/Unity.app/Contents")
    sf.read_object(path_id, layouts.release_tree(48))

Usage: python3 -m gameport.layouts <Unity.app/Contents> <serialized file> <path id>   (prints the top-level fields)
"""
import copy
import json
import mmap
import sys
from pathlib import Path

from .typetree import ALIGN, SerializedFile

SHADER, BUILD_SETTINGS, VIDEO_CLIP = 48, 141, 329

# Fields only the Editor writes, as "/"-separated paths from the object's root. "*" applies to every type: the
# Editor's base fields of every object. A listed field that a version doesn't have is skipped.
EDITOR_ONLY = {
    "*": ["m_ObjectHideFlags", "m_CorrespondingSourceObject", "m_PrefabInstance", "m_PrefabAsset"],
    SHADER: ["m_DefaultTextures", "errors", "m_CompileInfo", "m_CompileSmokeTestAfterImport",
             "m_ParsedForm/m_SubShaders/Array/data/m_PackageRequirements",
             "m_ParsedForm/m_SubShaders/Array/data/m_Passes/Array/data/m_PackageRequirements"],
}
# Fields only a player build writes: (the field they follow, [new string fields]).
PLAYER_ONLY = {BUILD_SETTINGS: ("hasClusterRendering", ["m_Version", "m_AuthToken"])}

COMMON_STRINGS_START = b"AABB\0AnimationClip\0AnimationCurve\0"  # Unity's shared type-tree string table


class LayoutError(Exception):
    """The install lacks what the layouts are read from (message is meant for the user)."""


def _node(name, type_name, subs=(), meta=0, type_flags=0, size=-1):
    return {"TypeName": type_name, "Name": name, "ByteSize": size, "MetaFlag": meta, "TypeFlags": type_flags,
            "Version": 1, "SubNodes": list(subs)}


def _array(elem, meta=ALIGN):
    return _node("Array", "Array", [_node("size", "int", size=4), elem], meta=meta, type_flags=1)


def _string(name, meta=0):
    """A string field as Unity writes it (the flags match Unity's own string fields)."""
    chars = _node("Array", "Array", [_node("size", "int", meta=1, size=4), _node("data", "char", meta=1, size=1)],
                  meta=ALIGN | 1, type_flags=1)
    return _node(name, "string", [chars], meta=meta)


def _vector(name, elem):
    return _node(name, "vector", [_array(elem)], meta=ALIGN)


def _prim(name, type_name, size):
    return _node(name, type_name, size=size)


def _set_levels(node, level):
    node["Level"] = level
    for s in node["SubNodes"]:
        _set_levels(s, level + 1)


# VideoClip's player layout (Unity 2020.3 to 6000.3). Only the align flags matter to the reader.
VIDEO_CLIP_TREE = _node("Base", "VideoClip", [
    _string("m_Name"), _string("m_OriginalPath", meta=ALIGN),
    _prim("m_ProxyWidth", "unsigned int", 4), _prim("m_ProxyHeight", "unsigned int", 4),
    _prim("Width", "unsigned int", 4), _prim("Height", "unsigned int", 4),
    _prim("m_PixelAspecRatioNum", "unsigned int", 4), _prim("m_PixelAspecRatioDen", "unsigned int", 4),
    _prim("m_FrameRate", "double", 8), _prim("m_FrameCount", "UInt64", 8), _prim("m_Format", "int", 4),
    _vector("m_AudioChannelCount", _prim("data", "UInt16", 2)),
    _vector("m_AudioSampleRate", _prim("data", "unsigned int", 4)),
    _vector("m_AudioLanguage", _string("data")),
    _vector("m_VideoShaders", _node("data", "PPtr<Shader>", [_prim("m_FileID", "int", 4),
                                                             _prim("m_PathID", "SInt64", 8)], size=12)),
    _node("m_ExternalResources", "StreamedResource", [_string("m_Source"), _prim("m_Offset", "FileSize", 8),
                                                      _prim("m_Size", "UInt64", 8)]),
    _prim("m_HasSplitAlpha", "bool", 1), _prim("m_sRGB", "bool", 1),
])
_set_levels(VIDEO_CLIP_TREE, 0)


def common_strings(binary):
    """{offset: name} from Unity's shared type-tree string table, read from a Unity binary (Editor or player)."""
    with open(binary, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
        start = m.find(COMMON_STRINGS_START)
        if start < 0:
            raise LayoutError(f"{binary} has no type-tree string table")
        blob = m[start:m.find(b"\0\0", start) + 1]
    out, offset = {}, 0
    for s in blob.split(b"\0")[:-1]:
        out[offset] = s.decode()
        offset += len(s) + 1
    return out


def has_binary_string(binary, needle):
    """True when `needle` (bytes, e.g. a field name with trailing NUL) appears in the Unity binary."""
    with open(binary, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
        return m.find(needle) >= 0


def editor_tree(path, class_id, common):
    """The Editor layout of `class_id` embedded in an Editor-written file."""
    sf = SerializedFile(str(path), common)
    for t in sf.types:
        if t["class_id"] == class_id and t["tree"]:
            return t["tree"]
    raise LayoutError(f"{path} has no layout for object type {class_id}")


def _remove(root, path):
    names = path.split("/")
    node = root
    for name in names[:-1]:
        node = next((s for s in node["SubNodes"] if s["Name"] == name), None)
        if node is None:
            return
    node["SubNodes"] = [s for s in node["SubNodes"] if s["Name"] != names[-1]]


def player_tree(editor, class_id, auth_token=True):
    """The player layout of an object type, from its Editor layout."""
    tree = copy.deepcopy(editor)
    for path in EDITOR_ONLY["*"] + EDITOR_ONLY.get(class_id, []):
        _remove(tree, path)
    if class_id in PLAYER_ONLY:
        after, names = PLAYER_ONLY[class_id]
        if not auth_token:
            names = [n for n in names if n != "m_AuthToken"]
        subs = tree["SubNodes"]
        at = next((i for i, s in enumerate(subs) if s["Name"] == after), None)
        if at is None:
            raise LayoutError(f"The {tree['TypeName']} layout has no field {after}")
        subs[at + 1:at + 1] = [_string(n, meta=0x8000) for n in names]
    _set_levels(tree, 0)
    return tree




class Layouts:
    """Player layouts for one Unity install (`Unity.app/Contents`). `sources` names the file each came from."""

    def __init__(self, unity_contents):
        contents = Path(unity_contents)
        unity_bin = _need(contents / "MacOS" / "Unity")
        common = common_strings(unity_bin)
        auth_token = has_binary_string(unity_bin, b"m_AuthToken\0")
        builtin = _need(contents / "Resources" / "unity_builtin_extra")
        templates = sorted((contents / "Resources/PackageManager/ProjectTemplates/libcache").glob("*/BuildSettings.asset"))
        if not templates:
            raise LayoutError(f"{contents} has no project template with a BuildSettings.asset")
        self.sources = {SHADER: builtin, BUILD_SETTINGS: templates[0], VIDEO_CLIP: None}
        self.trees = {SHADER: player_tree(editor_tree(builtin, SHADER, common), SHADER),
                      BUILD_SETTINGS: player_tree(editor_tree(templates[0], BUILD_SETTINGS, common), BUILD_SETTINGS,
                                                  auth_token=auth_token),
                      VIDEO_CLIP: VIDEO_CLIP_TREE}

    def release_tree(self, class_id):
        return self.trees[class_id]


class DumpLayouts:
    """Player layouts from a TypeTreeDumps file (github.com/AssetRipper/TypeTreeDumps, InfoJson/<version>.json),
    for a player-only install: Mac Build Support alone, no Editor to read the layouts from. These files carry the
    player ("Release") layout directly. They were checked equal to the Editor-derived layouts for 2020.3.25f1,
    6000.0.61f1 and 6000.3 (tests.test_layouts), and convert.verify_layouts still round-trips the game's own
    objects with them before anything is converted."""

    def __init__(self, dump_path):
        path = Path(dump_path)
        try:
            classes = {c["TypeID"]: c.get("ReleaseRootNode") for c in json.loads(path.read_text())["Classes"]}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise LayoutError(f"{path} is not a readable TypeTreeDumps file ({exc})")
        self.sources, self.trees = {}, {}
        for cid in (SHADER, BUILD_SETTINGS):
            if not classes.get(cid):
                raise LayoutError(f"{path} has no player layout for object type {cid}")
            self.trees[cid] = copy.deepcopy(classes[cid])
            self.sources[cid] = path
        self.trees[VIDEO_CLIP] = copy.deepcopy(classes[VIDEO_CLIP]) if classes.get(VIDEO_CLIP) else VIDEO_CLIP_TREE
        self.sources[VIDEO_CLIP] = path if classes.get(VIDEO_CLIP) else None
        for tree in self.trees.values():
            _set_levels(tree, 0)

    def release_tree(self, class_id):
        return self.trees[class_id]


def _need(path):
    if not path.is_file():
        raise LayoutError(f"{path} is missing")
    return path


if __name__ == "__main__":
    layouts = Layouts(sys.argv[1])
    sf = SerializedFile(sys.argv[2])
    pid = int(sys.argv[3])
    obj = sf.read_object(pid, layouts.release_tree(sf.objects[pid]["class_id"]))
    for k, v in obj.items():
        s = repr(v)
        print(f"{k}: {s[:200]}{'...' if len(s) > 200 else ''}")
