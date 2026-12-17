"""Adapter for games built on TeamCherry.Cinematics (Hollow Knight): copy embedded cinematic videos to
StreamingAssets/<CinematicVideoReference name>.mp4.

The game's EmbeddedCinematicVideoPlayer plays StreamingAssets/<name>.mp4 when that file exists and the embedded
VideoClip otherwise. Embedded clips also play when the app's path has no spaces; the files make the game
independent of where the user puts the app. Bytes are copied unchanged (VideoClip.m_ExternalResources).
"""
import os
import struct

from .typetree import SerializedFile, is_serialized_file

ASSEMBLY = "TeamCherry.Cinematics.dll"


def applies(data_dir):
    return os.path.isfile(os.path.join(data_dir, "Managed", ASSEMBLY))


def files_in(data_dir):
    for f in sorted(os.listdir(data_dir)):
        p = os.path.join(data_dir, f)
        if os.path.isfile(p) and not f.endswith((".resS", ".resource")) and is_serialized_file(p):
            yield f, SerializedFile(p)


def externals(sf):
    """Return external file names in order (fileID 1 = index 0). Parsed like serialized_objects.py."""
    data, e = sf.data, sf.e
    p = sf.object_count_pos
    (n,) = struct.unpack_from(e + "i", data, p)
    p += 4
    for _ in range(n):
        p = (p + 3) & ~3
        p += 24
    (scripts,) = struct.unpack_from(e + "i", data, p)
    p += 4
    for _ in range(scripts):
        p += 4
        p = (p + 3) & ~3
        p += 8
    (n_ext,) = struct.unpack_from(e + "i", data, p)
    p += 4
    out = []
    for _ in range(n_ext):
        p = data.find(b"\0", p) + 1  # empty string
        p += 16 + 4                   # guid, type
        end = data.find(b"\0", p)
        out.append(os.path.basename(bytes(data[p:end]).decode()))
        p = end + 1
    return out


def copy_embedded_cinematics(data_dir, out_dir, layouts):
    """Write <out_dir>/<reference name>.mp4 for every CinematicVideoReference with an embedded clip.
    Returns [{reference, clip, source, offset, size, file}]."""
    vtree = layouts.release_tree(329)
    clips, all_files = {}, list(files_in(data_dir))
    for fname, sf in all_files:
        for pid, o in sf.objects.items():
            if o["class_id"] == 329:
                v = sf.read_object(pid, vtree)
                r = v["m_ExternalResources"]
                clips[(fname, pid)] = {"clip": v["m_Name"], "source": os.path.basename(r["m_Source"]),
                                       "offset": r["m_Offset"], "size": r["m_Size"]}
    refs = {}
    for fname, sf in all_files:
        ext = None
        for pid, o in sf.objects.items():
            if o["class_id"] != 114 or o["size"] < 48:
                continue
            b = sf.object_bytes(pid)
            p = 12 + 4 + 12                      # m_GameObject, m_Enabled (aligned), m_Script
            (n,) = struct.unpack_from(sf.e + "i", b, p)
            if not 0 < n < 128 or p + 4 + n + 12 > len(b):
                continue
            name = bytes(b[p + 4:p + 4 + n]).decode("utf-8", "replace")
            p = (p + 4 + n + 3) & ~3
            file_id, path_id = struct.unpack_from(sf.e + "iq", b, p)
            if file_id == 0:
                target = fname
            else:
                ext = ext if ext is not None else externals(sf)
                if not 0 < file_id <= len(ext):
                    continue
                target = ext[file_id - 1]
            if (target, path_id) in clips:
                refs[name] = clips[(target, path_id)]
    os.makedirs(out_dir, exist_ok=True)
    written = []
    for name, c in sorted(refs.items()):
        dst = os.path.join(out_dir, name + ".mp4")
        if os.path.exists(dst):
            raise FileExistsError(dst)
        with open(os.path.join(data_dir, c["source"]), "rb") as f:
            f.seek(c["offset"])
            blob = f.read(c["size"])
        if blob[4:8] != b"ftyp":
            raise ValueError(f"{name}: bytes at {c['source']}+{c['offset']} are not an MP4")
        with open(dst, "wb") as f:
            f.write(blob)
        written.append(dict(c, reference=name, file=dst))
    return written
