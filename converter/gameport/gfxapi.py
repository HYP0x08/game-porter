"""Make a Windows globalgamemanagers ask for Metal: BuildSettings.m_GraphicsAPIs first entry -> 16 (Metal).

D3D12 (18) or D3D11 (2) in first place becomes Metal (16); the list keeps its length, so the object keeps its size.
Read through the type tree and written back with the same tree (round trip checked first); at most a few bytes
change. Lantern Run: [18, 2] -> [16, 2]; Hollow Knight and Handshakes: [2] -> [16].
"""
import os

from .typetree import SerializedFile, rewrite_file, write_object

METAL, D3D = 16, (18, 2)


class GraphicsApiError(Exception):
    pass


def patch_graphics_api(src, dst, build_settings_tree):
    """Write dst = src with Metal first in BuildSettings.m_GraphicsAPIs. Returns (old list, new list)."""
    if os.path.exists(dst):
        raise FileExistsError(dst)
    sf = SerializedFile(src)
    pids = [pid for pid, o in sf.objects.items() if o["class_id"] == 141]
    if len(pids) != 1:
        raise GraphicsApiError(f"expected one BuildSettings object, found {len(pids)}")
    pid = pids[0]
    original = bytes(sf.object_bytes(pid))
    bs = sf.read_object(pid, build_settings_tree)
    if write_object(bs, build_settings_tree, sf.e) != original:
        raise GraphicsApiError("BuildSettings does not round-trip with this layout")
    apis = list(bs["m_GraphicsAPIs"])
    if not apis or apis[0] not in D3D:
        raise GraphicsApiError(f"unexpected graphics API list {apis}")
    bs["m_GraphicsAPIs"] = [METAL] + apis[1:]
    patched = write_object(bs, build_settings_tree, sf.e)
    changed = sum(1 for a, b in zip(original, patched) if a != b)
    if len(patched) != len(original) or changed > 4:
        raise GraphicsApiError(f"patch would change {changed} bytes or the object size")
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    rewrite_file(sf, {pid: patched}, dst)
    return apis, bs["m_GraphicsAPIs"]
