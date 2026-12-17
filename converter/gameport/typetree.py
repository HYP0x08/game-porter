#!/usr/bin/env python3
"""Generic reader and writer for objects in stripped Unity serialized files (format >= 22), driven by a type tree.

Type trees (layouts) come from the game's Unity install (layouts.py), or from a file that embeds its own type
trees (the Editor's resources).

    from gameport.layouts import Layouts
    from gameport.typetree import SerializedFile
    sf = SerializedFile(path)
    obj = sf.read_object(path_id, Layouts(unity_contents).release_tree(48))   # dict; the whole object is consumed

`python3 -m gameport.layouts <Unity.app/Contents> <file> <path id>` prints an object's top-level fields.
"""
import mmap
import struct

PRIMITIVES = {
    "bool": "?", "char": "c", "SInt8": "b", "UInt8": "B", "SInt16": "h", "short": "h", "UInt16": "H",
    "unsigned short": "H", "int": "i", "SInt32": "i", "UInt32": "I", "unsigned int": "I", "Type*": "I",
    "long long": "q", "SInt64": "q", "UInt64": "Q", "unsigned long long": "Q", "FileSize": "Q",
    "float": "f", "double": "d",
}
ALIGN = 0x4000
FORMAT = 22  # the serialized file format read here: Unity 2020.1 to 6000.3 (2019 writes 21 or less, 6000.6 writes 23)


def read_header(path):
    """(file format, Unity version) from a serialized file's header, for any format from 9 on. Formats 22+ have a
    48-byte header, older ones a 20-byte one; the Unity version string follows it."""
    with open(path, "rb") as f:
        return parse_header(f.read(4096))


def parse_header(head):
    """read_header for the file's first bytes (4096 hold the header and the Unity version)."""
    fmt = struct.unpack_from(">I", head, 8)[0]
    start = 48 if fmt >= 22 else 20
    return fmt, head[start:head.find(b"\0", start)].decode(errors="replace")


class SerializedFile:
    def __init__(self, path, common_strings=None):
        self.path = path
        with open(path, "rb") as f:
            self.data = data = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        version = struct.unpack_from(">I", data, 8)[0]
        if version != FORMAT:
            raise ValueError(f"serialized format {version} not handled")
        self.little = data[16] == 0
        self.data_offset = struct.unpack_from(">Q", data, 32)[0]
        self.e = "<" if self.little else ">"
        p = 48
        end = data.find(b"\0", p)
        self.unity = data[p:end].decode()
        p = end + 1
        self.platform, self.has_type_tree = struct.unpack_from(self.e + "iB", data, p)
        p += 5
        self.types = []
        (n_types,) = struct.unpack_from(self.e + "i", data, p)
        p += 4
        for _ in range(n_types):
            class_id, _stripped, script_index = struct.unpack_from(self.e + "iBh", data, p)
            p += 7
            if class_id == 114 or class_id < 0:
                p += 16
            p += 16
            tree = None
            if self.has_type_tree:
                tree, p = self._read_embedded_tree(p, common_strings or {})
            self.types.append({"class_id": class_id, "script_index": script_index, "tree": tree})
        self.object_count_pos = p
        (n_objects,) = struct.unpack_from(self.e + "i", data, p)
        p += 4
        self.objects = {}
        for _ in range(n_objects):
            p = (p + 3) & ~3
            table_pos = p
            path_id, start, size, type_index = struct.unpack_from(self.e + "qqIi", data, p)
            p += 24
            t = self.types[type_index]
            self.objects[path_id] = {"path_id": path_id, "start": self.data_offset + start, "size": size,
                                     "class_id": t["class_id"], "type_index": type_index, "table_pos": table_pos}

    def _read_embedded_tree(self, p, common):
        e = self.e
        n_nodes, str_size = struct.unpack_from(e + "ii", self.data, p)
        p += 8
        raw = [struct.unpack_from(e + "HBBIIiiIQ", self.data, p + 32 * k) for k in range(n_nodes)]
        p += 32 * n_nodes
        strbuf = self.data[p:p + str_size]
        p += str_size
        (deps,) = struct.unpack_from(e + "i", self.data, p)
        p += 4 + 4 * deps

        def s(off):
            if off & 0x80000000:
                return common.get(off & 0x7FFFFFFF, f"<common {off & 0x7FFFFFFF}>")
            return bytes(strbuf[off:strbuf.find(b"\0", off)]).decode()

        nodes = [{"TypeName": s(r[3]), "Name": s(r[4]), "Level": r[1], "ByteSize": r[5], "MetaFlag": r[7],
                  "TypeFlags": r[2], "Version": r[0], "SubNodes": []} for r in raw]
        stack = [nodes[0]]
        for node in nodes[1:]:
            while stack[-1]["Level"] >= node["Level"]:
                stack.pop()
            stack[-1]["SubNodes"].append(node)
            stack.append(node)
        return nodes[0], p

    def object_bytes(self, path_id):
        o = self.objects[path_id]
        return self.data[o["start"]:o["start"] + o["size"]]

    def read_object(self, path_id, tree=None):
        o = self.objects[path_id]
        if tree is None:
            tree = self.types[o["type_index"]]["tree"]
        r = Reader(self.data, o["start"], self.e)
        value = r.read(tree)
        consumed = r.p - o["start"]
        if consumed != o["size"]:
            raise ValueError(f"path {path_id}: type tree consumed {consumed} of {o['size']} bytes")
        return value


class Writer:
    """Inverse of Reader: serialize a value produced by Reader.read back to bytes with the same tree."""

    def __init__(self, e="<"):
        self.out, self.e = bytearray(), e

    def align(self):
        self.out.extend(b"\0" * ((-len(self.out)) % 4))

    def write(self, node, v):
        t = node["TypeName"]
        subs = node.get("SubNodes", [])
        if t in PRIMITIVES:
            if t == "char":
                v = v.encode("latin-1")
            self.out += struct.pack(self.e + PRIMITIVES[t], v)
        elif t == "string":
            b = v.encode("utf-8", "surrogateescape")
            self.out += struct.pack(self.e + "i", len(b)) + b
            if subs and subs[0]["MetaFlag"] & ALIGN:
                self.align()
        elif t == "TypelessData":
            self.out += struct.pack(self.e + "i", len(v)) + bytes(v)
        elif subs and subs[0]["TypeName"] == "Array":
            if t == "map":
                v = [{"first": a, "second": b} for a, b in v]
            self.write_array(subs[0], v)
        elif t == "Array":
            self.write_array(node, v)
        elif t == "pair":
            self.write(subs[0], v["first"])
            self.write(subs[1], v["second"])
        else:
            for c in subs:
                self.write(c, v[c["Name"]])
        if node["MetaFlag"] & ALIGN:
            self.align()

    def write_array(self, arr, v):
        elem = arr["SubNodes"][1]
        et = elem["TypeName"]
        self.out += struct.pack(self.e + "i", len(v))
        if et in ("UInt8", "SInt8", "char") and not elem.get("SubNodes") and isinstance(v, (bytes, bytearray)):
            self.out += bytes(v)
        elif et in PRIMITIVES and not elem.get("SubNodes") and et != "char":
            self.out += struct.pack(self.e + PRIMITIVES[et] * len(v), *v)
        else:
            for x in v:
                self.write(elem, x)
        if arr["MetaFlag"] & ALIGN:
            self.align()


def write_object(value, tree, e="<"):
    w = Writer(e)
    w.write(tree, value)
    return bytes(w.out)


def rewrite_file(sf, replacements, out_path, additions=None):
    """Write a copy of serialized file `sf` with object bytes replaced ({path_id: bytes}) and, optionally,
    new objects added ({path_id: (type_index, bytes)}; the type must already exist in the file).
    Existing objects keep their order and original gaps; each starts on a 16-byte boundary, as in
    Unity-written files. Added objects go at the end of the data; their table entries are inserted in
    path-ID order (Unity writes the table sorted), which grows the metadata and moves the data offset
    to the next 16-byte boundary. Object starts are relative to the data offset, so nothing else moves."""
    additions = additions or {}
    data = sf.data
    e = sf.e
    meta_size = struct.unpack_from(">I", data, 20)[0]
    data_offset = sf.data_offset
    meta = bytearray(data[48:48 + meta_size])
    objs = sorted(sf.objects.values(), key=lambda o: o["start"])
    body = bytearray()
    shift = 0  # how far later objects move because replaced objects grew or shrank
    entries = {}
    for o in objs:
        rel = o["start"] - data_offset
        blob = replacements.get(o["path_id"], bytes(data[o["start"]:o["start"] + o["size"]]))
        start = (max(len(body), rel + shift) + 15) // 16 * 16  # keep original gaps (some files have unused space)
        if shift == 0 and start == rel:
            body += data[data_offset + len(body):o["start"]]  # untouched so far: copy the gap verbatim
        body.extend(b"\0" * (start - len(body)))
        body += blob
        shift = len(body) - (rel + o["size"])
        entries[o["path_id"]] = (start, len(blob), o["type_index"])
    for pid, (type_index, blob) in sorted(additions.items()):
        if pid in entries or not 0 <= type_index < len(sf.types):
            raise ValueError(f"cannot add path {pid} with type index {type_index}")
        body.extend(b"\0" * ((-len(body)) % 16))
        entries[pid] = (len(body), len(blob), type_index)
        body += blob
    table_positions = sorted(o["table_pos"] for o in objs)
    first = table_positions[0] - 48
    end = table_positions[-1] - 48 + 24
    if end - first != 24 * len(objs):
        raise ValueError("object table is not a contiguous run of 24-byte entries")
    count_at = sf.object_count_pos - 48
    # count, zero padding up to the first (4-byte aligned) entry, entries; entries are 24 bytes, so alignment holds
    table = bytearray(struct.pack(e + "i", len(entries))) + bytes(meta[count_at + 4:first])
    for pid in sorted(entries):
        start, size, type_index = entries[pid]
        table += struct.pack(e + "qqIi", pid, start, size, type_index)
    meta = meta[:count_at] + table + meta[end:]
    new_meta_size = len(meta)
    if additions:
        new_data_offset = max(data_offset, (48 + new_meta_size + 15) // 16 * 16)
        gap = b"\0" * (new_data_offset - 48 - new_meta_size)
    else:
        new_data_offset = data_offset
        gap = bytes(data[48 + meta_size:data_offset])
    head = bytearray(data[:48])
    struct.pack_into(">I", head, 20, new_meta_size)
    struct.pack_into(">Q", head, 24, new_data_offset + len(body))
    struct.pack_into(">Q", head, 32, new_data_offset)
    with open(out_path, "wb") as f:
        f.write(head + meta + gap + body)


class Reader:
    def __init__(self, data, pos, e):
        self.d, self.p, self.e = data, pos, e

    def align(self):
        self.p = (self.p + 3) & ~3

    def prim(self, fmt):
        (v,) = struct.unpack_from(self.e + fmt, self.d, self.p)
        self.p += struct.calcsize(fmt)
        return v

    def read(self, node):
        t = node["TypeName"]
        subs = node.get("SubNodes", [])
        if t in PRIMITIVES:
            v = self.prim(PRIMITIVES[t])
            if t == "char":
                v = v.decode("latin-1")
        elif t == "string":
            n = self.prim("i")
            v = bytes(self.d[self.p:self.p + n]).decode("utf-8", "surrogateescape")
            self.p += n
            if subs and subs[0]["MetaFlag"] & ALIGN:
                self.align()
        elif t == "TypelessData":
            n = self.prim("i")
            v = self.d[self.p:self.p + n]
            self.p += n
        elif subs and subs[0]["TypeName"] == "Array":
            v = self.read_array(subs[0])
            if t == "map":
                v = [(x["first"], x["second"]) for x in v]
        elif t == "Array":
            v = self.read_array(node)
        elif t == "pair":
            v = {"first": self.read(subs[0]), "second": self.read(subs[1])}
        else:
            v = {}
            for c in subs:
                v[c["Name"]] = self.read(c)
        if node["MetaFlag"] & ALIGN:
            self.align()
        return v

    def read_array(self, arr):
        n = self.prim("i")
        elem = arr["SubNodes"][1]
        et = elem["TypeName"]
        if et in ("UInt8", "SInt8", "char") and not elem.get("SubNodes"):
            v = bytes(self.d[self.p:self.p + n])
            self.p += n
        elif et in PRIMITIVES and not elem.get("SubNodes"):
            fmt = PRIMITIVES[et]
            v = list(struct.unpack_from(self.e + fmt * n, self.d, self.p))
            self.p += struct.calcsize(fmt) * n
        else:
            v = [self.read(elem) for _ in range(n)]
        if arr["MetaFlag"] & ALIGN:
            self.align()
        return v


def is_serialized_file(path):
    """Cheap check for a Unity serialized file (format 22+) by header fields."""
    try:
        with open(path, "rb") as f:
            head = f.read(48)
    except OSError:
        return False
    if len(head) < 48:
        return False
    version = struct.unpack_from(">I", head, 8)[0]
    return 22 <= version <= 30 and head[16] in (0, 1)
