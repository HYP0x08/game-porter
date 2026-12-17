"""Write Unity Metal blob entries (programs + parameter records) for translated programs.

Formats (decoded from Unity's own Mac builds):
- 6000.x program entry: version, gpu type (23/24), 4 zero stats, keywords, code (48-byte header 0xf00dcafe 48 7 60
  ... 37 -1 0 + "xlatMtlMain" + source), input map. Parameters are a separate entry.
- 2020.3 program entry: version 201806140, gpu, stats, global + local keywords, code (header 0xf00dcafe 44 4 56 ...
  5 colour-mask), input map, then the parameter record without its version field.
"""
import re
import struct

from .blob import VERSION, VERSION_2020, entry_param_bytes, entry_version, split_program
from .translate import parse_params

METAL_GPU = {15: 23, 16: 23, 17: 24, 18: 24}  # D3D11 VS/PS SM4/SM5 -> Metal VS/FS
# Unity VertexAttribute -> HLSLcc input name; 12/13 (bone weights/indices) are read by skinned 2D sprites
CHANNEL_SEMANTIC = {0: "POSITION", 1: "NORMAL", 2: "TANGENT", 3: "COLOR", **{4 + i: f"TEXCOORD{i}" for i in range(8)},
                    12: "BLENDWEIGHTS", 13: "BLENDINDICES"}
SCALAR = {"float": 4, "int": 4, "uint": 4, "half": 2, "short": 2, "ushort": 2, "bool": 1}
STRUCT = re.compile(r"^struct (\w+)\n\{\n(.*?)\n\};", re.S | re.M)
MEMBER = re.compile(r"^\s+(\w+)\s+(\w+)(?:\[(\d+)\])?(?:\s*\[\[.*?\]\])?\s*;", re.M)

CODE_HEADER = struct.pack("<12i", -0x0FF23502, 48, 7, 60, 0, 0, 0, 0, 0, 37, -1, 0) + b"xlatMtlMain\0"


def code_header_2020(msl, stage):
    """Unity 2020.3 Metal code header: 0xf00dcafe, 44, 4, 56, 0 x5, 5, colour-write mask, then the entry name.
    The mask has 4 bits per fragment render target (1 target -> 15, 4 -> 65535); vertex programs use 15."""
    targets = len(re.findall(r"\[\[ color\(", msl)) if stage == "progFragment" else 1
    mask = (1 << (4 * max(targets, 1))) - 1
    return struct.pack("<11i", -0x0FF23502, 44, 4, 56, 0, 0, 0, 0, 0, 5, mask) + b"xlatMtlMain\0"


class MetalError(Exception):
    pass


# ---------- Metal struct layout (Metal Shading Language spec, table 2.x alignment rules) ----------

def type_layout(t, structs):
    m = re.fullmatch(r"(packed_)?(float|int|uint|half|short|ushort|bool)([234])?(?:x([234]))?", t)
    if m:
        packed, base, n, cols = m.group(1), m.group(2), int(m.group(3) or 1), m.group(4)
        s = SCALAR[base]
        if packed:
            vsize, valign = s * n, s
        else:
            vsize = s * (4 if n == 3 else n)
            valign = vsize
        if cols:
            return vsize * int(cols), valign
        return vsize, valign
    if t in structs:
        return structs[t]["size"], structs[t]["align"]
    raise MetalError(f"unknown Metal type {t}")


def parse_structs(msl):
    structs = {}
    for name, body in STRUCT.findall(msl):
        off, align, members, end = 0, 1, {}, 0
        for t, mname, n in MEMBER.findall(body):
            size, a = type_layout(t, structs)
            off = (off + a - 1) // a * a
            members[mname] = off
            off += size * (int(n) if n else 1)
            end = off
            align = max(align, a)
        structs[name] = {"members": members, "end": end, "size": (off + align - 1) // align * align, "align": align}
    return structs


def bindings(msl):
    def find(kind):
        return {n: int(i) for n, i in re.findall(r"(\w+)\s*\[\[\s*" + kind + r"\s*\((\d+)\)\s*\]\]", msl)}
    return find("buffer"), find("texture"), find("sampler")


# ---------- parameter record ----------

def pack_str(s):
    b = s.encode()
    return struct.pack("<I", len(b)) + b + b"\0" * ((-len(b)) % 4)


def var_record(v, offset):
    """Metal records use type 1 (int) for HLSL bools: the translated member is declared int."""
    if "members" in v:
        raise MetalError("struct passed as vector")
    v = dict(v, utype=1 if v.get("utype") == 2 else v.get("utype", 0))
    if v.get("matrix"):
        return pack_str(v["name"]) + struct.pack("<6I", v.get("utype", 0), v["rows"], v["cols"], 1, v.get("array", 0), offset)
    return pack_str(v["name"]) + struct.pack("<6I", v.get("utype", 0), 1, v["cols"], 0, v.get("array", 0), offset)


def metal_param_record(msl, spec, stage, warnings=None):
    warnings = [] if warnings is None else warnings
    structs = parse_structs(msl)
    buffers, textures, samplers = bindings(msl)
    prefix = "V" if stage == "progVertex" else "F"
    cbs, res_tex, res_cb = [], [], []
    for cb in spec["cbuffers"]:
        name = prefix + "Globals" if cb["name"] == "$Globals" else cb["name"]
        if name not in buffers:
            continue  # bound in D3D but unused after translation
        st = structs.get(name + "_Type")
        real = [v for v in cb["vars"] if not v["name"].startswith("_pad")]
        vecs, structs_out = bytearray(), bytearray()
        nvec = nstruct = 0
        for v in real:
            mname = ("hlslcc_mtx4x4" + v["name"]) if v.get("matrix") and v.get("rows") == 4 else v["name"]
            if "members" in v:
                # instancing: the buffer is an array of this struct, bound as a pointer
                inner = structs.get(v["name"] + "_Type")
                if inner is None:
                    raise MetalError(f"instancing struct {v['name']}_Type missing")
                body = bytearray()
                for m in v["members"]:
                    mn = ("hlslcc_mtx4x4" + m["name"]) if m.get("matrix") and m.get("rows") == 4 else m["name"]
                    if mn not in inner["members"]:
                        raise MetalError(f"member {mn} missing in {v['name']}_Type")
                    body += var_record(m, inner["members"][mn])
                structs_out += pack_str(v["name"]) + struct.pack("<4I", 0, v.get("array", 0), inner["size"], len(v["members"])) + body
                nstruct += 1
                continue
            if st is None or mname not in st["members"]:
                raise MetalError(f"{name}.{mname} not in translated struct")
            off = st["members"][mname]
            if cb["name"] != "$Globals" and off != v["offset"]:
                # HLSL packed a scalar into a float3's register; Metal cannot, so this member moved.
                # The record carries the Metal offset the translated code actually reads.
                warnings.append(f"{name}.{mname}: Metal offset {off}, D3D offset {v['offset']}")
            vecs += var_record(v, off)
            nvec += 1
        if cb["name"] == "$Globals":
            size = st["end"] if st else 0
        else:
            # Unity records the end of the full Metal layout; we only know the used members,
            # so never record less than the D3D size.
            size = max(cb["size"], st["end"] if st else 0)
        cbs.append(pack_str(name) + struct.pack("<II", size, nvec) + vecs + struct.pack("<I", nstruct) + structs_out)
        res_cb.append((buffers[name], pack_str(name) + struct.pack("<3I", 1, buffers[name], 0)))
    for b in spec.get("buffers", ()):
        if b["name"] not in buffers:
            continue  # declared but not read by this program
        # StructuredBuffer: kind 2, Metal buffer index, array size (as Unity's Mac builds record m_BufferParams)
        res_cb.append((buffers[b["name"]], pack_str(b["name"]) + struct.pack("<3I", 2, buffers[b["name"]],
                                                                              b.get("array_size", 1))))
    for t in spec["textures"]:
        if t["name"] not in textures:
            continue
        sampler = samplers.get("sampler" + t["name"], t.get("sampler_slot", 0))
        packed = (t["unity_dim"] << 1) | (1 if t.get("srv_dim") == 6 else 0)
        res_tex.append(pack_str(t["name"]) + struct.pack("<IIiI", 0, textures[t["name"]], sampler, packed))
    out = struct.pack("<II", VERSION, len(cbs) + 1) + pack_str("") + struct.pack("<III", 0, 0, 0)
    out += b"".join(cbs)
    resources = res_tex + [b for _, b in sorted(res_cb)]
    out += struct.pack("<I", len(resources)) + b"".join(resources)
    return out


# ---------- program entry ----------

def metal_input_map(d3d_tail, msl, stage):
    if stage != "progVertex":
        return struct.pack("<II", 0, 0)
    _mask, n = struct.unpack_from("<II", d3d_tail, 0)
    pairs = [struct.unpack_from("<2i", d3d_tail, 8 + 8 * i) for i in range(n)]
    attrs = {name: int(i) for name, i in re.findall(r"(\w+) \[\[ attribute\((\d+)\) \]\]", msl)}
    out, mask = [], 0
    for source, _target in pairs:
        sem = CHANNEL_SEMANTIC.get(source)
        idx = attrs.get(sem + "0") if sem and not sem.startswith("TEXCOORD") else attrs.get(sem)
        if idx is None:
            raise MetalError(f"vertex channel {source} ({sem}) has no Metal attribute")
        out.append(struct.pack("<2i", source, 13 + idx))
        mask |= 1 << source
    return struct.pack("<II", mask, len(out)) + b"".join(out)


def metal_program_entry(d3d_entry, msl, gpu_type, stage, param_record=None):
    """6000.x: program only (parameters are a separate entry). 2020.3: the parameter record (without its
    version field) follows the input map inside the same entry; pass it as param_record."""
    keywords, _code, tail = split_program(d3d_entry)
    if entry_version(d3d_entry) == VERSION_2020:
        if param_record is None:
            raise MetalError("2020.3 entries need the parameter record")
        code = code_header_2020(msl, stage) + msl.encode()
        version, params = VERSION_2020, param_record[4:]
    else:
        code = CODE_HEADER + msl.encode()
        version, params = VERSION, b""
    if gpu_type not in METAL_GPU:
        raise MetalError(f"unsupported gpu program type {gpu_type}")
    out = struct.pack("<6I", version, METAL_GPU[gpu_type], 0, 0, 0, 0) + keywords
    out += struct.pack("<I", len(code)) + code + b"\0" * ((-len(code)) % 4)
    return out + metal_input_map(tail, msl, stage) + params


# ---------- comparison with an answer key (tests) ----------

def canonical_params(record_bytes, common=None, names=None):
    rec = parse_params(record_bytes)
    cbs, bind, tex, bufs = {}, {}, {}, {}
    for cb in rec["cbuffers"]:
        if not cb["name"]:
            continue
        e = cbs.setdefault(cb["name"], {"size": cb["size"], "vars": {}})
        e["size"] = cb["size"]
        for v in cb["vecs"]:
            e["vars"][v[0]] = tuple(v[1:])
        for s in cb["structs"]:
            e["vars"][s["name"]] = ("struct", s["array"], s["struct_size"], tuple((m[0],) + tuple(m[1:]) for m in s["members"]))
    for r in rec["resources"]:
        if r[1] == "cbuffer":
            bind[r[0]] = r[2]
        elif r[1] == "buffer":
            bufs[r[0]] = (r[2], r[3])
        elif r[1] == "texture":
            tex[r[0]] = (r[2], r[3] - (1 << 32) if r[3] >= 1 << 31 else r[3], r[4])
    if common:
        for c in common.get("m_ConstantBuffers", []):
            e = cbs.setdefault(names[c["m_NameIndex"]], {"size": c["m_Size"], "vars": {}})
            for v in c["m_VectorParams"]:
                e["vars"][names[v["m_NameIndex"]]] = (v["m_Type"], 1, v["m_Dim"], 0, v["m_ArraySize"], v["m_Index"])
            for m in c["m_MatrixParams"]:
                e["vars"][names[m["m_NameIndex"]]] = (m["m_Type"], m["m_RowCount"], 4, 1, m["m_ArraySize"], m["m_Index"])
        for b in common.get("m_ConstantBufferBindings", []):
            bind[names[b["m_NameIndex"]]] = b["m_Index"]
        for t in common.get("m_TextureParams", []):
            tex[names[t["m_NameIndex"]]] = (t["m_Index"], t["m_SamplerIndex"], (t["m_Dim"] << 1) | int(t["m_MultiSampled"]))
        for b in common.get("m_BufferParams", []):
            bufs[names[b["m_NameIndex"]]] = (b["m_Index"], b["m_ArraySize"])
    return {"cbuffers": cbs, "bindings": bind, "textures": tex, "buffers": bufs}


def compare_params(ours, key):
    """List of differences; named-cbuffer sizes and members Unity lists but we do not are reported separately."""
    diffs = []
    if ours["bindings"] != key["bindings"]:
        diffs.append(("bindings", ours["bindings"], key["bindings"]))
    if ours["textures"] != key["textures"]:
        diffs.append(("textures", ours["textures"], key["textures"]))
    if ours.get("buffers", {}) != key.get("buffers", {}):
        diffs.append(("buffers", ours.get("buffers", {}), key.get("buffers", {})))
    for name in set(ours["cbuffers"]) | set(key["cbuffers"]):
        o, k = ours["cbuffers"].get(name), key["cbuffers"].get(name)
        if o is None or k is None:
            diffs.append(("cbuffer-missing", name, o is None))
            continue
        if o["size"] != k["size"]:
            diffs.append(("size", name, o["size"], k["size"]))
        for v in set(o["vars"]) | set(k["vars"]):
            if o["vars"].get(v) != k["vars"].get(v):
                diffs.append(("var", name, v, o["vars"].get(v), k["vars"].get(v)))
    return diffs
