#!/usr/bin/env python3
"""Parsed view of a Unity Shader object: per-platform blob entries and program records.

    sh = load_shader(path, path_id, layouts)
    sh.platforms            # e.g. [4]
    sh.entries[platform]    # list of bytes, one per blob entry (programs and parameter records)
    sh.programs()           # yields dicts: pass/stage/keywords/gpu type/blob index/parameter index/common params
"""
import struct

from .lz4 import lz4_block
from .typetree import SerializedFile

STAGES = ["progVertex", "progFragment", "progGeometry", "progHull", "progDomain", "progRayTracing"]
# All platforms' programs share one list; the GPU program type says which platform blob an index refers to.
D3D11_GPU_TYPES = set(range(13, 23))
METAL_GPU_TYPES = {23, 24}


def gpu_platform(gpu_type):
    if gpu_type in D3D11_GPU_TYPES:
        return 4
    if gpu_type in METAL_GPU_TYPES:
        return 14
    return None


class Shader:
    def __init__(self, obj):
        self.obj = obj
        self.pf = obj["m_ParsedForm"]
        self.name = self.pf["m_Name"]
        self.platforms = obj["platforms"]
        self.entries = {}
        blob = obj["compressedBlob"]
        for k, plat in enumerate(self.platforms):
            segs = []
            for s in range(len(obj["offsets"][k])):
                o, c, d = obj["offsets"][k][s], obj["compressedLengths"][k][s], obj["decompressedLengths"][k][s]
                segs.append(lz4_block(blob[o:o + c], d))
            raw = segs[0]
            (count,) = struct.unpack_from("<I", raw, 0)
            ents = [struct.unpack_from("<III", raw, 4 + 12 * i) for i in range(count)]
            self.entries[plat] = [raw[e[0]:e[0] + e[1]] for e in ents]

    def programs(self):
        kw = self.pf.get("m_KeywordNames", [])  # 2020.3 keeps keyword names in each pass's m_NameIndices
        for si, sub in enumerate(self.pf["m_SubShaders"]):
            for pi, ps in enumerate(sub["m_Passes"]):
                names = {i: n for n, i in ps["m_NameIndices"]}
                for stage in STAGES:
                    prog = ps.get(stage)
                    if not prog:
                        continue
                    if "m_SubPrograms" in prog and "m_PlayerSubPrograms" not in prog:
                        # Unity 2020.3: one flat list; parameters live in the blob entry after the code
                        for sp in prog["m_SubPrograms"]:
                            yield {"subshader": si, "pass": pi, "stage": stage, "group": sp["m_ShaderHardwareTier"],
                                   "platform": gpu_platform(sp["m_GpuProgramType"]),
                                   "keywords": [names[i] for i in sp["m_GlobalKeywordIndices"] + sp["m_LocalKeywordIndices"]],
                                   "gpu_type": sp["m_GpuProgramType"], "blob_index": sp["m_BlobIndex"],
                                   "param_index": None, "common": prog["m_CommonParameters"], "names": names,
                                   "record": sp}
                        continue
                    for group, (subs, pidx) in enumerate(zip(prog["m_PlayerSubPrograms"], prog["m_ParameterBlobIndices"])):
                        for sp, param_index in zip(subs, pidx):
                            yield {"subshader": si, "pass": pi, "stage": stage, "group": group,
                                   "platform": gpu_platform(sp["m_GpuProgramType"]),
                                   "keywords": [kw[i] for i in sp["m_KeywordIndices"]],
                                   "gpu_type": sp["m_GpuProgramType"], "blob_index": sp["m_BlobIndex"],
                                   "param_index": param_index, "common": prog["m_CommonParameters"],
                                   "names": names}


def load_shader(path, path_id, layouts):
    sf = SerializedFile(path)
    return Shader(sf.read_object(path_id, layouts.release_tree(48)))
