"""Convert every D3D11 Shader object in a Unity serialized file to Metal (6000.x and 2020.3 layouts).

convert_file(src, dst, tree) -> report entries. The input is read only; dst must not exist. Programs that cannot
be translated are dropped and their pass emptied, as Unity's own Mac builds do for passes Metal cannot run.
An optional sink(metal_source, {shader, subshader, pass, stage, keywords}) sees every Metal program that ends up
in the converted file (for the shader check); it does not change what is written.
"""
import copy
import os
import struct
import tempfile

from .lz4 import lz4_block, lz4_literals
from .metal import CHANNEL_SEMANTIC, MetalError, metal_param_record, metal_program_entry
from .shader_model import STAGES, Shader, gpu_platform
from .translate import DEFAULT_HLSLCC, TranslateError, translate_program
from .typetree import SerializedFile, rewrite_file, write_object

EMPTY_PARAMS = {"m_VectorParams": [], "m_MatrixParams": [], "m_TextureParams": [], "m_BufferParams": [],
                "m_ConstantBuffers": [], "m_ConstantBufferBindings": [], "m_UAVParams": [], "m_Samplers": []}


def pack_entries(entries):
    head = 4 + 12 * len(entries)
    table, body, pos = bytearray(struct.pack("<I", len(entries))), bytearray(), head
    for e in entries:
        table += struct.pack("<III", pos, len(e), 0)
        body += e
        pos += len(e)
    return bytes(table + body)


def why(exc):
    """reason: TranslateError kind (e.g. spec-failed) or the MetalError text; detail: the TranslateError message."""
    if isinstance(exc, TranslateError):
        return {"reason": exc.kind, **({"detail": str(exc)} if str(exc) else {})}
    return {"reason": str(exc)}


def metal_channels(record, msl, stage):
    """2020.3 keeps the vertex-input map in the program record too: Metal target = 13 + attribute index."""
    if stage != "progVertex":
        return record["m_Channels"]
    import re
    attrs = {n: int(i) for n, i in re.findall(r"(\w+) \[\[ attribute\((\d+)\) \]\]", msl)}
    channels = []
    for ch in record["m_Channels"]["m_Channels"]:
        sem = CHANNEL_SEMANTIC.get(ch["source"])
        idx = attrs.get(sem if sem and sem.startswith("TEXCOORD") else (sem or "") + "0")
        if idx is None:
            raise MetalError(f"vertex channel {ch['source']} has no Metal attribute")
        channels.append({"source": ch["source"], "target": 13 + idx})
    source_map = 0
    for ch in channels:
        source_map |= 1 << ch["source"]
    return {"m_Channels": channels, "m_SourceMap": source_map}


def convert_programs_2020(sh, prog, stage, si, pi, names, metal_entries, dropped, hlslcc, tmp, kept):
    """Unity 2020.3: m_SubPrograms is one flat list; each blob entry carries code + input map + parameters.
    Translated programs are appended to kept as (Metal source, where)."""
    keep = []
    for sp in prog["m_SubPrograms"]:
        if gpu_platform(sp["m_GpuProgramType"]) != 4:
            continue
        pr = {"stage": stage, "gpu_type": sp["m_GpuProgramType"], "blob_index": sp["m_BlobIndex"],
              "param_index": None, "common": prog["m_CommonParameters"], "names": names}
        kw = [names[i] for i in sp["m_GlobalKeywordIndices"] + sp["m_LocalKeywordIndices"]]
        try:
            msl, spec = translate_program(sh, pr, hlslcc, tmp)
            record = metal_param_record(msl, spec, stage)
            entry = metal_program_entry(sh.entries[4][sp["m_BlobIndex"]], msl, sp["m_GpuProgramType"], stage, record)
            channels = metal_channels(sp, msl, stage)
        except (TranslateError, MetalError) as exc:
            dropped.append({"subshader": si, "pass": pi, "stage": stage, "keywords": kw,
                            **why(exc)})
            continue
        metal_entries[sp["m_BlobIndex"]] = entry
        kept.append((msl, {"shader": sh.name, "subshader": si, "pass": pi, "stage": stage, "keywords": kw}))
        keep.append(dict(sp, m_GpuProgramType=23 if stage == "progVertex" else 24, m_Channels=channels,
                         m_Parameters=copy.deepcopy(EMPTY_PARAMS)))
    prog["m_SubPrograms"] = keep
    prog["m_CommonParameters"] = copy.deepcopy(EMPTY_PARAMS)


def convert_shader(obj, hlslcc, tmp, report, sink=None):
    sh = Shader(obj)
    if sh.platforms != [4]:
        report.append({"shader": sh.name, "result": "skipped", "platforms": sh.platforms})
        return None
    d3d_entries = sh.entries[4]
    metal_entries = list(d3d_entries)  # unreferenced entries keep their bytes
    new = copy.deepcopy(obj)
    pf = new["m_ParsedForm"]
    params_by_index = {}  # D3D param index -> Metal record (when all sharers agree)
    extra = []            # records that had to be split off
    dropped = []
    for si, sub in enumerate(pf["m_SubShaders"]):
        for pi, ps in enumerate(sub["m_Passes"]):
            names = {i: n for n, i in ps["m_NameIndices"]}
            kept = []  # (Metal source, where) of this pass, for the sink
            if isinstance(ps.get("m_Platforms"), (bytes, bytearray)):
                # 2020.3: each pass lists the shader platforms it was compiled for (4 = d3d11, 14 = metal)
                ps["m_Platforms"] = bytes(14 if b == 4 else b for b in ps["m_Platforms"])
            for stage in STAGES:
                prog = ps.get(stage)
                if not prog:
                    continue
                common = prog["m_CommonParameters"]
                if "m_SubPrograms" in prog and "m_PlayerSubPrograms" not in prog:
                    convert_programs_2020(sh, prog, stage, si, pi, names, metal_entries, dropped, hlslcc, tmp, kept)
                    continue
                new_subs, new_pidx = [], []
                for group, (subs, pidx) in enumerate(zip(prog["m_PlayerSubPrograms"], prog["m_ParameterBlobIndices"])):
                    keep_s, keep_p = [], []
                    for sp, param_index in zip(subs, pidx):
                        if gpu_platform(sp["m_GpuProgramType"]) != 4:
                            continue
                        pr = {"stage": stage, "gpu_type": sp["m_GpuProgramType"], "blob_index": sp["m_BlobIndex"],
                              "param_index": param_index, "common": common, "names": names}
                        kw = [pf["m_KeywordNames"][i] for i in sp["m_KeywordIndices"]]
                        try:
                            msl, spec = translate_program(sh, pr, hlslcc, tmp)
                            record = metal_param_record(msl, spec, stage)
                            entry = metal_program_entry(d3d_entries[sp["m_BlobIndex"]], msl, sp["m_GpuProgramType"], stage)
                        except (TranslateError, MetalError) as exc:
                            dropped.append({"subshader": si, "pass": pi, "stage": stage, "keywords": kw,
                                            **why(exc)})
                            continue
                        metal_entries[sp["m_BlobIndex"]] = entry
                        kept.append((msl, {"shader": sh.name, "subshader": si, "pass": pi, "stage": stage,
                                           "keywords": kw}))
                        if params_by_index.setdefault(param_index, record) == record:
                            idx = param_index
                        else:
                            idx = len(d3d_entries) + len(extra)
                            extra.append(record)
                        sp = dict(sp, m_GpuProgramType=23 if stage == "progVertex" else 24)
                        keep_s.append(sp)
                        keep_p.append(idx)
                    new_subs.append(keep_s)
                    new_pidx.append(keep_p)
                prog["m_PlayerSubPrograms"] = new_subs
                prog["m_ParameterBlobIndices"] = new_pidx
                prog["m_CommonParameters"] = copy.deepcopy(EMPTY_PARAMS)
            if any(d["pass"] == pi and d.get("subshader") == si for d in dropped):
                # Like Unity's own Mac build: a pass with a stage Metal cannot run gets no programs at all,
                # so the player skips this subshader and uses the next one (or the fallback).
                for stage in STAGES:
                    prog = ps.get(stage)
                    if prog and "m_PlayerSubPrograms" in prog:
                        prog["m_PlayerSubPrograms"] = [[] for _ in prog["m_PlayerSubPrograms"]]
                        prog["m_ParameterBlobIndices"] = [[] for _ in prog["m_ParameterBlobIndices"]]
                    elif prog:
                        prog["m_SubPrograms"] = []
            elif sink:
                for msl, where in kept:
                    sink(msl, where)
    for idx, record in params_by_index.items():
        metal_entries[idx] = record
    raw = pack_entries(metal_entries + extra)
    packed = lz4_literals(raw)
    assert lz4_block(packed, len(raw)) == raw
    new["platforms"] = [14]
    new["offsets"] = [[0]]
    new["compressedLengths"] = [[len(packed)]]
    new["decompressedLengths"] = [[len(raw)]]
    new["compressedBlob"] = packed
    report.append({"shader": sh.name, "result": "converted", "dropped": dropped, "split_params": len(extra)})
    return new


def convert_file(src, dst, tree, hlslcc=DEFAULT_HLSLCC, sink=None):
    """Rewrite one serialized file with every D3D11 shader converted; returns the per-shader report.
    sink(metal_source, where) is called for every Metal program kept in the output (see the module notes)."""
    if os.path.exists(dst):
        raise FileExistsError(dst)
    sf = SerializedFile(src)
    report, replacements = [], {}
    try:
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
            for pid, o in sorted(sf.objects.items()):
                if o["class_id"] != 48:
                    continue
                new = convert_shader(sf.read_object(pid, tree), hlslcc, tmp, report, sink)
                if new is not None:
                    Shader(new)  # the new blob must decompress and split again
                    replacements[pid] = write_object(new, tree, sf.e)
                    report[-1]["path_id"] = pid
        os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
        rewrite_file(sf, replacements, dst)
    finally:
        sf.data.close()
    out = SerializedFile(dst)
    try:
        for pid in replacements:
            Shader(out.read_object(pid, tree))  # the written file must parse
    finally:
        out.data.close()
    return report
