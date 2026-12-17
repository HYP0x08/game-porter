"""UnityFS AssetBundles (.bundle, e.g. Addressables' StreamingAssets/aa/<platform>/*.bundle): read, count objects, and
convert the D3D11 shaders inside them to Metal. Pure Python (stdlib + lz4.py).

Layout (big-endian): "UnityFS\\0", u32 version (6, 7 or 8), Unity version and revision strings, i64 file size,
u32 compressed and u32 uncompressed size of the blocks info, u32 flags (low 6 bits: blocks-info compression,
0x40 blocks info and directory together, 0x80 blocks info at the end of the file, 0x200 data starts on a 16-byte
boundary); version 7+ pads the header to 16 bytes. The blocks info is a 16-byte hash, the blocks
(u32 uncompressed size, u32 compressed size, u16 flags: low 6 bits compression 0 none, 1 LZMA, 2/3 LZ4/LZ4HC) and
the directory (i64 offset, i64 size, u32 flags (4 = serialized file), path) of the files ("nodes") stored in the
concatenated, decompressed blocks.

A player built with "compressed" data keeps all its serialized files and their .resS streams in one such file,
<Game>_Data/data.unity3d (often many GB). It is never read whole: Bundle reads only the blocks a range touches,
extract_node streams one node, and patch_unityfs copies the untouched compressed blocks as they are.

    is_unityfs(path)                 the file starts with "UnityFS\\0"
    Bundle(path)                     random access: .nodes, .node(path), .read(offset, size), .extract_node(path, dst)
    count_shaders(path)              Shader objects in its serialized files; decompresses only their headers
    node_class_counts(path)          {node path: {class id: objects}} for each serialized file, from headers only
    convert_bundle(src, dst, tree)   copy with every serialized file's shaders converted (shaders.convert_file),
                                     stored uncompressed; other files (.resS, .resource) keep their bytes
    patch_unityfs(src, dst, {node: file})   copy with these nodes' bytes replaced, streaming; untouched blocks
                                     keep their compressed bytes (for data.unity3d)
"""
import bisect
import collections
import lzma
import os
import shutil
import struct
import tempfile

from .lz4 import lz4_block

MAGIC = b"UnityFS\0"
INFO_COMPRESSION = 0x3F
INFO_COMBINED = 0x40      # blocks info and directory in one (always set by Unity 5.3+)
INFO_AT_END = 0x80        # blocks info at the end of the file
OLD_WEB_PLUGIN = 0x100
PADDING_AT_START = 0x200  # block data starts on a 16-byte boundary
KNOWN_FLAGS = INFO_COMPRESSION | INFO_COMBINED | INFO_AT_END | OLD_WEB_PLUGIN | PADDING_AT_START
NODE_SERIALIZED = 4
BLOCK_SIZE = 0x20000      # 128 KiB, Unity's chunk size; used for the uncompressed blocks written here
SHADER = 48
VIDEO_CLIP = 329
PACKED_DATA = "data.unity3d"  # a player's serialized files packed into one UnityFS file ("compressed" builds)
CACHED_BLOCKS = 16        # decompressed blocks a Bundle keeps (2 MiB at Unity's 128 KiB)
COPY_CHUNK = 1 << 24


class BundleError(ValueError):
    pass


def is_unityfs(path):
    try:
        with open(path, "rb") as f:
            return f.read(8) == MAGIC
    except OSError:
        return False


def decompress(data, kind, size):
    if kind == 0:
        out = bytes(data)
    elif kind == 1:  # LZMA: 5 property bytes, then the raw stream
        props, dict_size = data[0], struct.unpack_from("<I", data, 1)[0]
        lc, lp, pb = props % 9, props // 9 % 5, props // 45
        filt = {"id": lzma.FILTER_LZMA1, "dict_size": dict_size, "lc": lc, "lp": lp, "pb": pb}
        out = lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[filt]).decompress(bytes(data[5:]), size)
    elif kind in (2, 3):
        return lz4_block(data, size)
    else:
        raise BundleError(f"unknown compression {kind}")
    if len(out) != size:
        raise BundleError(f"block decompressed to {len(out)} bytes, expected {size}")
    return out


def _cstr(buf, p):
    end = buf.index(b"\0", p)
    return buf[p:end].decode("utf-8", "replace"), end + 1


class Bundle:
    """An open UnityFS file: header fields, blocks and nodes. read(offset, size) returns bytes of the
    decompressed data stream, decompressing (and caching) only the blocks it touches."""

    def __init__(self, path):
        self.path = path
        self.f = open(path, "rb")
        try:
            self._read_info()
        except Exception:
            self.f.close()
            raise

    def close(self):
        self.f.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _read_info(self):
        f = self.f
        head = f.read(512)
        if head[:8] != MAGIC:
            raise BundleError(f"{self.path}: not a UnityFS bundle")
        p = 8
        (self.version,) = struct.unpack_from(">I", head, p)
        p += 4
        if self.version not in (6, 7, 8):
            raise BundleError(f"{self.path}: UnityFS version {self.version} not handled")
        self.unity_version, p = _cstr(head, p)
        self.unity_revision, p = _cstr(head, p)
        self.size, info_csize, info_usize, self.flags = struct.unpack_from(">qIII", head, p)
        p += 20
        if self.flags & ~KNOWN_FLAGS:
            raise BundleError(f"{self.path}: bundle flags {self.flags:#x} not handled (encrypted?)")
        if self.version >= 7:
            p = (p + 15) // 16 * 16
        f.seek(0, 2)
        length = f.tell()
        if self.flags & INFO_AT_END:
            f.seek(length - info_csize)
            raw = f.read(info_csize)
            data_start = p
        else:
            f.seek(p)
            raw = f.read(info_csize)
            data_start = p + info_csize
        if self.flags & PADDING_AT_START:
            data_start = (data_start + 15) // 16 * 16
        if len(raw) != info_csize:
            raise BundleError(f"{self.path}: truncated blocks info")
        info = decompress(raw, self.flags & INFO_COMPRESSION, info_usize)
        self.hash = info[:16]
        (n,) = struct.unpack_from(">i", info, 16)
        q = 20
        self.blocks = []  # (uncompressed start, uncompressed size, file offset, compressed size, flags)
        u, c = 0, data_start
        for _ in range(n):
            usize, csize, bflags = struct.unpack_from(">IIH", info, q)
            q += 10
            self.blocks.append((u, usize, c, csize, bflags))
            u, c = u + usize, c + csize
        self.stream_size = u
        if c > length:
            raise BundleError(f"{self.path}: blocks end at {c}, past the end of the file ({length})")
        self._starts = [b[0] for b in self.blocks]
        (n,) = struct.unpack_from(">i", info, q)
        q += 4
        self.nodes = []
        for _ in range(n):
            offset, size, nflags = struct.unpack_from(">qqI", info, q)
            name, q = _cstr(info, q + 20)
            if offset < 0 or size < 0 or offset + size > self.stream_size:
                raise BundleError(f"{self.path}: node {name} lies outside the data")
            self.nodes.append({"path": name, "offset": offset, "size": size, "flags": nflags})
        self._cache = {}  # the most recently used decompressed blocks, oldest first

    def node(self, path):
        for n in self.nodes:
            if n["path"] == path:
                return n
        raise KeyError(f"{self.path}: no node {path}")

    def _decompress(self, i):
        u, usize, c, csize, bflags = self.blocks[i]
        self.f.seek(c)
        raw = self.f.read(csize)
        if len(raw) != csize:
            raise BundleError(f"{self.path}: block {i} is truncated")
        return decompress(raw, bflags & 0x3F, usize)

    def _block(self, i):
        data = self._cache.pop(i, None)
        if data is None:
            data = self._decompress(i)
            if len(self._cache) >= CACHED_BLOCKS:
                del self._cache[next(iter(self._cache))]
        self._cache[i] = data
        return data

    def read(self, offset, size):
        if size <= 0:
            return b""
        i = bisect.bisect_right(self._starts, offset) - 1
        out = bytearray()
        end = offset + size
        while len(out) < size:
            if i >= len(self.blocks):
                raise BundleError(f"{self.path}: read past the data ({end} > {self.stream_size})")
            u, usize = self.blocks[i][:2]
            out += self._block(i)[max(0, offset - u):end - u]
            i += 1
        return bytes(out)

    def node_bytes(self, node):
        return self.read(node["offset"], node["size"])

    def extract_node(self, path, dst):
        """Write one node's bytes to dst, decompressing only its blocks, one at a time (no cache); returns dst."""
        n = self.node(path)
        start, end = n["offset"], n["offset"] + n["size"]
        with open(dst, "wb") as out:
            i = bisect.bisect_right(self._starts, start) - 1
            while start < end:
                u, usize = self.blocks[i][:2]
                data = self._cache.get(i) or self._decompress(i)
                out.write(memoryview(data)[start - u:min(end, u + usize) - u])
                start = u + usize
                i += 1
        return dst

    def serialized_metadata(self, node):
        """The header, type table and object table of a serialized-file node; nothing past them is decompressed
        (format 22+: 48-byte header + metadata size at bytes 20..24; older: 20-byte header, size at 0..4)."""
        head = self.read(node["offset"], min(48, node["size"]))
        fmt = struct.unpack_from(">I", head, 8)[0]
        end = 48 + struct.unpack_from(">I", head, 20)[0] if fmt >= 22 else 20 + struct.unpack_from(">I", head, 0)[0]
        return self.read(node["offset"], min(end, node["size"]))


def object_classes(meta):
    """Class ids of the objects in a serialized file (formats 17 to 22), from its metadata bytes."""
    fmt = struct.unpack_from(">I", meta, 8)[0]
    if not 17 <= fmt <= 22:
        raise BundleError(f"serialized format {fmt} not handled")
    e = "<" if meta[16] == 0 else ">"
    p = 48 if fmt >= 22 else 20
    p = meta.index(b"\0", p) + 1  # Unity version
    _platform, has_tree = struct.unpack_from(e + "iB", meta, p)
    p += 5
    (n_types,) = struct.unpack_from(e + "i", meta, p)
    p += 4
    classes = []
    for _ in range(n_types):
        (class_id,) = struct.unpack_from(e + "i", meta, p)
        p += 7  # class id, stripped flag, script type index
        p += 32 if class_id == 114 or class_id < 0 else 16
        if has_tree:
            n_nodes, str_size = struct.unpack_from(e + "ii", meta, p)
            p += 8 + (32 if fmt >= 19 else 24) * n_nodes + str_size
            if fmt >= 21:
                (deps,) = struct.unpack_from(e + "i", meta, p)
                p += 4 + 4 * deps
        classes.append(class_id)
    (n_objects,) = struct.unpack_from(e + "i", meta, p)
    p += 4
    entry = 24 if fmt >= 22 else 20  # a multiple of 4: only the first entry needs aligning
    p = (p + 3) & ~3
    if n_objects < 0 or p + n_objects * entry > len(meta):
        raise BundleError("object table runs past the metadata")
    indices = [t for (t,) in struct.iter_unpack(e + f"{entry - 4}xi", meta[p:p + n_objects * entry])]
    if indices and not 0 <= min(indices) <= max(indices) < len(classes):
        bad = next(t for t in indices if not 0 <= t < len(classes))
        raise BundleError(f"object type index {bad} outside the {len(classes)} types")
    return [classes[t] for t in indices]


def class_counts(path):
    """{class id: objects} over every serialized file in the bundle."""
    counts = collections.Counter()
    with Bundle(path) as b:
        for node in b.nodes:
            if node["flags"] & NODE_SERIALIZED:
                counts.update(object_classes(b.serialized_metadata(node)))
    return counts


def count_shaders(path):
    return class_counts(path)[SHADER]


def node_class_counts(path):
    """{node path: Counter of class ids} for each serialized file in the bundle; only their metadata is read."""
    with Bundle(path) as b:
        return {n["path"]: collections.Counter(object_classes(b.serialized_metadata(n)))
                for n in b.nodes if n["flags"] & NODE_SERIALIZED}


def extract_node(path, node_path, dst):
    with Bundle(path) as b:
        return b.extract_node(node_path, dst)


def has_node(path, node_path):
    """True when `path` is a readable UnityFS file with a node `node_path` (e.g. data.unity3d: globalgamemanagers)."""
    if not is_unityfs(path):
        return False
    try:
        with Bundle(path) as b:
            return any(n["path"] == node_path for n in b.nodes)
    except (ValueError, struct.error, EOFError, OSError, lzma.LZMAError):
        return False


def unpack(path):
    """(Bundle with the file closed, [node dicts with their "data"]), the whole data stream decompressed."""
    with Bundle(path) as b:
        nodes = [dict(n, data=b.node_bytes(n)) for n in b.nodes]
    return b, nodes


def pack(b, nodes, dst):
    """Write a UnityFS file with the header fields of `b` and these nodes (dicts with path, flags, data) in order,
    back to back, stored uncompressed in 128 KiB blocks; the blocks info is uncompressed and follows the header."""
    stream = bytearray()
    directory = bytearray()
    for n in nodes:
        directory += struct.pack(">qqI", len(stream), len(n["data"]), n["flags"]) + n["path"].encode() + b"\0"
        stream += n["data"]
    blocks = [min(BLOCK_SIZE, len(stream) - k) for k in range(0, len(stream), BLOCK_SIZE)]
    info = bytes(16) + struct.pack(">i", len(blocks))
    info += b"".join(struct.pack(">IIH", s, s, 0) for s in blocks)
    info += struct.pack(">i", len(nodes)) + directory
    flags = (b.flags & ~(INFO_COMPRESSION | INFO_AT_END)) | INFO_COMBINED
    head = MAGIC + struct.pack(">I", b.version) + b.unity_version.encode() + b"\0" + b.unity_revision.encode() + b"\0"
    fixed = len(head) + 20
    start = (fixed + 15) // 16 * 16 if b.version >= 7 else fixed
    data_at = start + len(info)
    if flags & PADDING_AT_START:
        data_at = (data_at + 15) // 16 * 16
    total = data_at + len(stream)
    head += struct.pack(">qIII", total, len(info), len(info), flags)
    with open(dst, "wb") as f:
        f.write(head + bytes(start - fixed) + info + bytes(data_at - start - len(info)))
        f.write(stream)


def convert_bundle(src, dst, shader_tree, hlslcc=None, sink=None):
    """Write `dst` (must not exist): `src` with the shaders of each serialized file converted to Metal by
    shaders.convert_file (sink sees every Metal program kept). Returns the per-shader report; each entry also
    names its "node". Non-serialized files keep their bytes; the output is stored uncompressed."""
    from . import shaders
    if os.path.exists(dst):
        raise FileExistsError(dst)
    b, nodes = unpack(src)
    report = []
    tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
    try:
        for i, n in enumerate(nodes):
            if not n["flags"] & NODE_SERIALIZED or SHADER not in object_classes(n["data"]):
                continue
            cab_in, cab_out = os.path.join(tmp, f"{i}.in"), os.path.join(tmp, f"{i}.out")
            with open(cab_in, "wb") as f:
                f.write(n["data"])
            kwargs = {"sink": sink} if hlslcc is None else {"hlslcc": hlslcc, "sink": sink}
            result = shaders.convert_file(cab_in, cab_out, shader_tree, **kwargs)
            for r in result:
                r["node"] = n["path"]
            report += result
            with open(cab_out, "rb") as f:
                n["data"] = f.read()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    pack(b, nodes, dst)
    with Bundle(dst) as out:  # the written bundle must read back to the same nodes
        if [(n["path"], n["flags"], len(n["data"])) for n in nodes] != \
                [(n["path"], n["flags"], n["size"]) for n in out.nodes]:
            raise BundleError(f"{dst}: the written directory does not match")
    return report


def extract_serialized(path, folder, want=SHADER):
    """Write the serialized files of the bundle that hold objects of class `want` into `folder`; their paths."""
    out = []
    with Bundle(path) as b:
        for i, n in enumerate(b.nodes):
            if n["flags"] & NODE_SERIALIZED and want in object_classes(b.serialized_metadata(n)):
                dst = os.path.join(folder, f"{i}-{os.path.basename(n['path'])}")
                with open(dst, "wb") as f:
                    f.write(b.node_bytes(n))
                out.append(dst)
    return out


def patch_unityfs(src, dst, node_replacements):
    """Write `dst` (must not exist): the UnityFS file `src` with the bytes of each node in node_replacements
    ({node path: file}) replaced by that file's contents, streaming (a multi-GB data.unity3d is never held or
    decompressed whole). Blocks wholly outside the replaced nodes are copied byte for byte, compressed as they were;
    a block a replaced node cuts into keeps its untouched part as one uncompressed block; a replacement is stored
    uncompressed in 128 KiB blocks. Every block has its own sizes and flags in the blocks info, so they mix freely.
    Each node keeps its place and flags; offsets move with the bytes before them. The blocks info is uncompressed,
    after the header. Returns {"size", "blocks", "copied_blocks"} of the written file."""
    if os.path.exists(dst):
        raise FileExistsError(dst)
    with Bundle(src) as b:
        by_path = {n["path"]: n for n in b.nodes}
        missing = sorted(set(node_replacements) - set(by_path))
        if missing:
            raise BundleError(f"{src}: no node {', '.join(missing)}")
        new_size = {p: os.path.getsize(f) for p, f in node_replacements.items()}
        cuts = sorted((by_path[p]["offset"], by_path[p]["size"], p) for p in node_replacements)
        for (o1, s1, p1), (o2, s2, p2) in zip(cuts, cuts[1:]):
            if o2 < o1 + s1:
                raise BundleError(f"{src}: replaced nodes {p1} and {p2} overlap")
        for n in b.nodes:
            if n["path"] not in node_replacements and any(n["offset"] < o + s and o < n["offset"] + n["size"]
                                                         for o, s, _ in cuts):
                raise BundleError(f"{src}: node {n['path']} overlaps a replaced node")

        plan = []  # (uncompressed size, compressed size, flags, source); source: ("raw", file offset),
        #            ("slice", block, start, end) or ("file", node path, offset)

        def keep(a, z):
            i = max(0, bisect.bisect_right(b._starts, a) - 1)
            while a < z and i < len(b.blocks) and b.blocks[i][0] < z:
                u, usize, c, csize, bflags = b.blocks[i]
                lo, hi = max(a, u), min(z, u + usize)
                if lo == u and hi == u + usize:
                    plan.append((usize, csize, bflags, ("raw", c)))
                elif lo < hi:
                    plan.append((hi - lo, hi - lo, 0, ("slice", i, lo - u, hi - u)))
                i += 1

        cursor = 0
        for o, s, p in cuts:
            keep(cursor, o)
            for k in range(0, new_size[p], BLOCK_SIZE):
                n = min(BLOCK_SIZE, new_size[p] - k)
                plan.append((n, n, 0, ("file", p, k)))
            cursor = o + s
        keep(cursor, b.stream_size)

        def moved(n):
            if n["path"] in node_replacements:
                before = [c for c in cuts if c < (n["offset"], n["size"], n["path"])]
            else:
                before = [c for c in cuts if c[0] + c[1] <= n["offset"]]
            return n["offset"] + sum(new_size[p] - s for _, s, p in before)

        nodes = [(moved(n), new_size.get(n["path"], n["size"]), n["flags"], n["path"]) for n in b.nodes]
        directory = b"".join(struct.pack(">qqI", o, s, fl) + p.encode() + b"\0" for o, s, fl, p in nodes)
        info = bytes(16) + struct.pack(">i", len(plan))
        info += b"".join(struct.pack(">IIH", us, cs, fl) for us, cs, fl, _ in plan)
        info += struct.pack(">i", len(nodes)) + directory
        flags = (b.flags & ~(INFO_COMPRESSION | INFO_AT_END)) | INFO_COMBINED
        head = MAGIC + struct.pack(">I", b.version) + b.unity_version.encode() + b"\0" + \
            b.unity_revision.encode() + b"\0"
        fixed = len(head) + 20
        start = (fixed + 15) // 16 * 16 if b.version >= 7 else fixed
        data_at = start + len(info)
        if flags & PADDING_AT_START:
            data_at = (data_at + 15) // 16 * 16
        total = data_at + sum(cs for _, cs, _, _ in plan)
        head += struct.pack(">qIII", total, len(info), len(info), flags)

        os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
        files, out = {}, open(dst, "xb")
        try:
            with out:
                out.write(head + bytes(start - fixed) + info + bytes(data_at - start - len(info)))
                run_at, run_len = 0, 0  # consecutive raw blocks are copied as one run

                def flush():
                    left = run_len
                    b.f.seek(run_at)
                    while left:
                        chunk = b.f.read(min(COPY_CHUNK, left))
                        if not chunk:
                            raise BundleError(f"{src}: truncated block data")
                        out.write(chunk)
                        left -= len(chunk)

                for usize, csize, _, source in plan:
                    if source[0] == "raw":
                        if run_len and run_at + run_len == source[1]:
                            run_len += csize
                            continue
                        flush()
                        run_at, run_len = source[1], csize
                        continue
                    flush()
                    run_len = 0
                    if source[0] == "slice":
                        out.write(memoryview(b._block(source[1]))[source[2]:source[3]])
                    else:
                        f = files.get(source[1])
                        if f is None:
                            f = files[source[1]] = open(node_replacements[source[1]], "rb")
                        chunk = f.read(usize)
                        if len(chunk) != usize:
                            raise BundleError(f"{node_replacements[source[1]]} changed while it was being packed")
                        out.write(chunk)
                flush()
            with Bundle(dst) as check:  # the written file must read back to the planned directory
                got = [(n["offset"], n["size"], n["flags"], n["path"]) for n in check.nodes]
                if got != nodes or os.path.getsize(dst) != total:
                    raise BundleError(f"{dst}: the written directory does not match")
        except BaseException:
            if os.path.exists(dst):
                os.remove(dst)
            raise
        finally:
            for f in files.values():
                f.close()
    return {"size": total, "blocks": len(plan), "copied_blocks": sum(1 for *_, s in plan if s[0] == "raw")}
