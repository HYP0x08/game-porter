"""Inspect a Windows Unity game folder: where its data is, which Unity built it, Mono or IL2CPP (and then its
GameAssembly.dll), native plug-ins, which files hold shaders and videos. Reads only.

A "compressed" build packs globalgamemanagers, the levels, the .assets files and their .resS streams into one
UnityFS file, <Game>_Data/data.unity3d ("packed data"). Its serialized files count like loose ones: their shaders
are listed under "data.unity3d" in shader_files (per node in packed_shader_nodes) and their videos in video_clips.
Only their metadata is read."""
import collections
import lzma
import os
import struct
from pathlib import Path

from . import bundle, cinematics
from .typetree import FORMAT, SerializedFile, is_serialized_file, parse_header, read_header


# Libraries that change game code while it runs (usually for mods); older versions fail on Apple Silicon.
CODE_PATCHERS = {"0Harmony.dll", "MonoMod.RuntimeDetour.dll"}


class InputError(Exception):
    """The folder is not a complete Windows Unity game (message is meant for the user)."""


def has_game_data(folder):
    """A *_Data folder with globalgamemanagers, loose or packed in data.unity3d."""
    return (folder / "globalgamemanagers").is_file() or bundle.has_node(folder / bundle.PACKED_DATA,
                                                                       "globalgamemanagers")


def _is_data_dir_name(p):
    return p.name.lower().endswith("_data")


def find_data_dir(path):
    path = Path(path)
    if _is_data_dir_name(path) and path.is_dir() and has_game_data(path):
        return path
    candidates = sorted(p for p in path.iterdir() if _is_data_dir_name(p) and p.is_dir() and has_game_data(p)) \
        if path.is_dir() else []
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise InputError("No Unity game data found. Choose the folder that contains the game's .exe and its "
                         "'<name>_Data' folder (an .exe alone is not enough).")
    raise InputError("This folder contains more than one Unity game: " + ", ".join(p.name for p in candidates))


def pe_machine(path):
    """'x64', 'x86', 'arm64' or None for a Windows PE file."""
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
        off = struct.unpack_from("<I", head, 0x3C)[0]
        if head[off:off + 4] != b"PE\0\0":
            return None
        machine = struct.unpack_from("<H", head, off + 4)[0]
        return {0x8664: "x64", 0x14C: "x86", 0xAA64: "arm64"}.get(machine, hex(machine))
    except (OSError, struct.error):
        return None


def inspect(path):
    data = find_data_dir(path)
    root = data.parent
    exe = root / (data.name[:-len("_Data")] + ".exe")
    profile = {"input": str(Path(path).resolve()), "data_dir": str(data), "exe": str(exe) if exe.is_file() else None}
    try:
        company, product = (data / "app.info").read_text(errors="replace").splitlines()[:2]
    except (OSError, ValueError):
        raise InputError("The game data has no readable app.info (company and product name).")
    profile.update(company=company, product=product)
    packed = data / bundle.PACKED_DATA
    profile["packed_data"] = not (data / "globalgamemanagers").is_file()  # then it is in data.unity3d
    if profile["packed_data"]:
        with bundle.Bundle(packed) as b:
            n = b.node("globalgamemanagers")
            profile["file_format"], profile["unity"] = parse_header(b.read(n["offset"], min(4096, n["size"])))
    else:
        profile["file_format"], profile["unity"] = read_header(data / "globalgamemanagers")
    if (root / "GameAssembly.dll").is_file() or (data / "il2cpp_data").is_dir():
        profile["backend"] = "il2cpp"
    elif (data / "Managed" / "Assembly-CSharp.dll").is_file() or (data / "Managed").is_dir():
        profile["backend"] = "mono"
    else:
        profile["backend"] = "unknown"
    profile["architecture"] = pe_machine(root / "UnityPlayer.dll")
    game_assembly = root / "GameAssembly.dll"  # an IL2CPP game's code, compiled to Windows machine code
    profile["game_assembly"] = str(game_assembly) if game_assembly.is_file() else None
    profile["game_assembly_architecture"] = pe_machine(game_assembly) if game_assembly.is_file() else None
    profile["native_plugins"] = sorted(p.relative_to(data).as_posix() for p in (data / "Plugins").rglob("*.dll")) \
        if (data / "Plugins").is_dir() else []
    profile["code_patchers"] = sorted(p.relative_to(data).as_posix() for p in (data / "Managed").rglob("*.dll")
                                      if p.name in CODE_PATCHERS)
    # serialized files, and AssetBundles (e.g. Addressables' StreamingAssets/aa/<platform>/*.bundle) holding them
    shader_files, video_clips, bundle_videos, unreadable, packed_shaders = {}, 0, 0, [], {}
    if profile["packed_data"] and profile["file_format"] == FORMAT:
        try:
            counts = bundle.node_class_counts(packed)
        except (ValueError, struct.error, EOFError, OSError, lzma.LZMAError):
            counts = {}
            unreadable.append(bundle.PACKED_DATA)
        packed_shaders = {node: c[bundle.SHADER] for node, c in counts.items() if c[bundle.SHADER]}
        video_clips += sum(c[bundle.VIDEO_CLIP] for c in counts.values())
        if packed_shaders:
            shader_files[bundle.PACKED_DATA] = sum(packed_shaders.values())
    for f in sorted(data.rglob("*")) if profile["file_format"] == FORMAT else []:  # other formats: blockers() says why
        if not f.is_file() or f.suffix in (".resS", ".resource", ".dll", ".json") or \
                profile["packed_data"] and f == packed:  # counted above, node by node
            continue
        if is_serialized_file(f):
            classes = collections.Counter(o["class_id"] for o in SerializedFile(f).objects.values())
            video_clips += classes[329]
        elif bundle.is_unityfs(f):
            try:
                classes = bundle.class_counts(f)
            except (ValueError, struct.error, EOFError, OSError, lzma.LZMAError):
                unreadable.append(f.relative_to(data).as_posix())
                continue
            bundle_videos += classes[329]
        else:
            continue
        if classes[48]:
            shader_files[f.relative_to(data).as_posix()] = classes[48]
    counted = profile["file_format"] == FORMAT  # None: not counted, the format can't be read (blockers() says so)
    profile["shader_files"] = shader_files if counted else None
    profile["video_clips"] = video_clips if counted else None
    profile["bundle_video_clips"] = bundle_videos if counted else None  # informational: not used for the video shader
    profile["packed_shader_nodes"] = packed_shaders if counted else None  # data.unity3d node -> shaders
    profile["unreadable_bundles"] = unreadable
    profile["adapters"] = ["teamcherry-cinematics"] if cinematics.applies(str(data)) else []
    return profile


def blockers(profile):
    """Plain-language reasons this game cannot take the runtime-swap route (empty list = OK)."""
    out = []
    if profile["backend"] == "il2cpp":  # its code is translated (il2cpp.py): it must be there, as x64
        if not profile.get("game_assembly"):
            out.append("This game was built with IL2CPP, and its code file (GameAssembly.dll, next to the .exe) is "
                       "missing.")
        elif profile.get("game_assembly_architecture") != "x64":
            out.append(f"This game's code (GameAssembly.dll) is {profile.get('game_assembly_architecture')}; only "
                       "64-bit (x64) code can be translated for Apple Silicon.")
    elif profile["backend"] != "mono":
        out.append("The game's code folder (Managed) is missing, so the scripting backend is unknown.")
    major = profile["unity"].split(".")[0]
    if major.isdigit() and int(major) < 2020 or profile["unity"].startswith("2020.1"):
        out.append(f"This game uses Unity {profile['unity']}. Native Apple Silicon players exist only from "
                   "Unity 2020.2 on, so it needs an engine upgrade (not automated yet).")
    elif profile["file_format"] != FORMAT:
        age = "a newer" if profile["file_format"] > FORMAT else "an older"
        out.append(f"This game uses Unity {profile['unity']}, which stores its files in {age} format that the "
                   "converter can't read yet.")
    if profile["architecture"] not in ("x64", None):
        out.append(f"The Windows player is {profile['architecture']}; only 64-bit (x64) builds are supported.")
    return out
