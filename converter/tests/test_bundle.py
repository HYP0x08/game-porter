"""bundle.py on synthetic UnityFS AssetBundles: reading (versions 6/7/8, every compression, blocks info at the end),
counting objects from the serialized files' headers only, repacking with shifted node offsets, convert_bundle, and
the converter's handling of bundles nested under StreamingAssets (inspect, verify_layouts, assemble).

    python3 -m unittest tests.test_bundle
"""
import lzma
import os
import shutil
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gameport import bundle, shaders
from gameport.lz4 import lz4_block, lz4_literals
from gameport.typetree import SerializedFile

try:
    from test_assemble import fake_unity
    from test_inspect import windows_game
except ImportError:  # python3 -m unittest tests.test_bundle
    from tests.test_assemble import fake_unity
    from tests.test_inspect import windows_game

UNITY = "6000.0.62f1"


def serialized(classes, type_tree=False, payload=64, fmt=22):
    """A little-endian serialized file: one type per distinct class id, one object (of `payload` bytes) per entry
    of `classes`. type_tree: each type embeds a 3-node type tree. fmt 22 (48-byte header) or 17..21 (20-byte)."""
    kinds = sorted(set(classes))
    meta = bytearray(UNITY.encode() + b"\0" + struct.pack("<iBi", 19, type_tree, len(kinds)))
    for cid in kinds:
        meta += struct.pack("<iBh", cid, 0, -1) + bytes(32 if cid == 114 else 16)
        if type_tree:
            names = b"Base\0x\0int\0"
            meta += struct.pack("<ii", 3, len(names))
            node = "<HBBIIiiIQ" if fmt >= 19 else "<HBBIIiiI"  # 19+: 32-byte nodes (with a ref type hash)
            meta += b"".join(struct.pack(node, 1, lvl, 0, 0, 0, 4, 0, 0, *([0] if fmt >= 19 else []))
                             for lvl in (0, 1, 1))
            meta += names + (struct.pack("<i", 0) if fmt >= 21 else b"")  # 21+: type dependencies (none)
    head_size = 48 if fmt >= 22 else 20
    meta += struct.pack("<i", len(classes))
    starts = []
    for i, cid in enumerate(classes):
        while (head_size + len(meta)) % 4:
            meta += b"\0"
        start = i * ((payload + 15) // 16 * 16)
        starts.append(start)
        if fmt >= 22:
            meta += struct.pack("<qqIi", i + 1, start, payload, kinds.index(cid))
        else:
            meta += struct.pack("<qIIi", i + 1, start, payload, kinds.index(cid))
    meta += struct.pack("<iii", 0, 0, 0) + b"\0"  # script types, externals, ref types, user information
    data_offset = (head_size + len(meta) + 15) // 16 * 16
    body = bytearray()
    for i, start in enumerate(starts):
        body += bytes(start - len(body)) + bytes([(i + 1) & 0xFF]) * payload
    size = data_offset + len(body)
    if fmt >= 22:
        head = struct.pack(">IIII", 0, 0, fmt, 0) + bytes(4) + struct.pack(">IQQQ", len(meta), size, data_offset, 0)
    else:
        head = struct.pack(">IIII", len(meta), size, fmt, data_offset) + bytes(4)
    return head + bytes(meta) + bytes(data_offset - head_size - len(meta)) + bytes(body)


def lz4_compress(data):
    """A real (greedy, 4-byte hash) LZ4 block compressor, keeping the format's end rules: the last match starts 12+
    bytes before the end and the last 5 bytes are literals."""
    n, out, table, anchor, i = len(data), bytearray(), {}, 0, 0

    def length(v):
        while v >= 255:
            out.append(255)
            v -= 255
        out.append(v)

    def sequence(lits, offset=None, m=0):
        out.append(min(len(lits), 15) << 4 | (min(m - 4, 15) if offset else 0))
        if len(lits) >= 15:
            length(len(lits) - 15)
        out.extend(lits)
        if offset:
            out.extend(struct.pack("<H", offset))
            if m - 4 >= 15:
                length(m - 19)

    while i < n - 12:
        j = table.get(data[i:i + 4])
        table[data[i:i + 4]] = i
        if j is not None and i - j <= 0xFFFF and data[j:j + 4] == data[i:i + 4]:
            m = 4
            while i + m < n - 5 and data[j + m] == data[i + m]:
                m += 1
            sequence(data[anchor:i], i - j, m)
            i = anchor = i + m
        else:
            i += 1
    sequence(data[anchor:])
    return bytes(out)


def compress(data, kind):
    if kind == 0:
        return data
    if kind == 1:
        filt = {"id": lzma.FILTER_LZMA1, "dict_size": 1 << 16, "lc": 3, "lp": 0, "pb": 2}
        return bytes([(2 * 5 + 0) * 9 + 3]) + struct.pack("<I", 1 << 16) + \
            lzma.compress(data, lzma.FORMAT_RAW, filters=[filt])
    return lz4_compress(data)


def unityfs(nodes, version=8, kind=3, info_kind=3, at_end=False, padding=True, block=0x1000):
    """A UnityFS file holding nodes [(path, flags, bytes)], blocks of `block` bytes compressed with `kind` (or the
    kinds of a list, in turn), the blocks info compressed with `info_kind` (written at the end when at_end)."""
    stream = b"".join(d for _, _, d in nodes)
    blocks = [stream[k:k + block] for k in range(0, len(stream), block)]
    kinds = [kind[j % len(kind)] if isinstance(kind, (list, tuple)) else kind for j in range(len(blocks))]
    packed = [compress(b, k) for b, k in zip(blocks, kinds)]
    info = bytes(16) + struct.pack(">i", len(blocks))
    info += b"".join(struct.pack(">IIH", len(b), len(c), k) for b, c, k in zip(blocks, packed, kinds))
    info += struct.pack(">i", len(nodes))
    offset = 0
    for path, flags, data in nodes:
        info += struct.pack(">qqI", offset, len(data), flags) + path.encode() + b"\0"
        offset += len(data)
    cinfo = compress(info, info_kind)
    flags = info_kind | bundle.INFO_COMBINED | (bundle.INFO_AT_END if at_end else 0) | \
        (bundle.PADDING_AT_START if padding else 0)
    head = b"UnityFS\0" + struct.pack(">I", version) + b"5.x.x\0" + UNITY.encode() + b"\0"
    fixed = len(head) + 20
    start = (fixed + 15) // 16 * 16 if version >= 7 else fixed
    data_at = start if at_end else start + len(cinfo)
    if padding:
        data_at = (data_at + 15) // 16 * 16
    body = b"".join(packed)
    total = data_at + len(body) + (len(cinfo) if at_end else 0)
    head += struct.pack(">qIII", total, len(cinfo), len(info), flags)
    out = head + bytes(start - fixed)
    if not at_end:
        out += cinfo
    out += bytes(data_at - len(out)) + body
    return out + (cinfo if at_end else b"")


class BundleTestCase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def write(self, name, data):
        p = self.dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p


class ReadTests(BundleTestCase):
    def test_versions_compressions_and_info_placement_read_the_same_nodes(self):
        cab = serialized([48, 48, 28, 114, 48], payload=300)
        ress = os.urandom(5000)
        nodes = [("CAB-a", 4, cab), ("CAB-a.resS", 0, ress)]
        for version in (6, 7, 8):
            for kind in (0, 1, 2, 3):
                for at_end in (False, True):
                    with self.subTest(version=version, kind=kind, at_end=at_end):
                        p = self.write("b.bundle", unityfs(nodes, version, kind, kind, at_end, padding=version >= 7))
                        self.assertTrue(bundle.is_unityfs(p))
                        b, got = bundle.unpack(p)
                        self.assertEqual([(n["path"], n["flags"], n["data"]) for n in got], nodes)
                        self.assertEqual((b.version, b.unity_version, b.unity_revision), (version, "5.x.x", UNITY))
                        self.assertEqual(bundle.count_shaders(p), 3)
                        self.assertEqual(bundle.class_counts(p), {48: 3, 28: 1, 114: 1})

    def test_not_a_bundle(self):
        p = self.write("x.assets", serialized([48]))
        self.assertFalse(bundle.is_unityfs(p))
        self.assertFalse(bundle.is_unityfs(self.dir / "missing"))
        with self.assertRaises(bundle.BundleError):
            bundle.Bundle(p)

    def test_counting_decompresses_only_the_metadata(self):
        cab = serialized([48, 28], payload=100_000)
        p = self.write("big.bundle", unityfs([("CAB-b", 4, cab), ("CAB-b.resS", 0, bytes(300_000))]))
        with bundle.Bundle(p) as b:
            self.assertEqual(bundle.object_classes(b.serialized_metadata(b.nodes[0])), [48, 28])
            self.assertEqual(sorted(b._cache), [0])  # one 4 KiB block of 100+ held the metadata

    def test_an_object_table_longer_than_many_blocks_is_counted(self):
        classes = [48] * 3000 + [28] * 3000  # 6000 x 24-byte entries: ~140 KB of metadata, 35 blocks
        cab = serialized(classes, payload=16)
        p = self.write("long.bundle", unityfs([("CAB-c", 4, cab)], block=0x1000))
        self.assertEqual(bundle.count_shaders(p), 3000)

    def test_embedded_type_trees_and_older_formats(self):
        for fmt in (17, 19, 21, 22):
            with self.subTest(fmt=fmt):
                p = self.write("t.bundle", unityfs([("CAB-t", 4, serialized([48, 114, 1], True, fmt=fmt))]))
                self.assertEqual(bundle.class_counts(p), {48: 1, 114: 1, 1: 1})
        sf_path = self.write("cab", serialized([48, 114], True))
        self.assertEqual([o["class_id"] for o in SerializedFile(sf_path).objects.values()], [48, 114])

    def test_damage_is_an_error_not_a_hang(self):
        good = unityfs([("CAB-d", 4, serialized([48]))])
        p = self.write("cut.bundle", good[:len(good) - 40])
        with self.assertRaises(ValueError):
            bundle.count_shaders(p)


class PackTests(BundleTestCase):
    def test_repack_is_uncompressed_aligned_and_reads_back(self):
        nodes = [("CAB-p", 4, serialized([48], payload=200_000)), ("CAB-p.resS", 0, os.urandom(70_000)),
                 ("CAB-p.resource", 0, b"audio")]
        for version in (6, 7, 8):
            with self.subTest(version=version):
                src = self.write("in.bundle", unityfs(nodes, version, at_end=True, padding=version >= 7))
                b, got = bundle.unpack(src)
                got[0]["data"] += bytes(100)  # grows: the later nodes move
                dst = self.dir / "out.bundle"
                bundle.pack(b, got, dst)
                raw = dst.read_bytes()
                out = bundle.Bundle(dst)
                out.close()
                self.assertEqual(struct.unpack_from(">q", raw, len(b"UnityFS\0") + 4 + 6 + len(UNITY) + 1)[0], len(raw))
                self.assertEqual(out.flags & (bundle.INFO_COMPRESSION | bundle.INFO_AT_END), 0)
                self.assertEqual(out.flags & bundle.PADDING_AT_START, b.flags & bundle.PADDING_AT_START)
                self.assertTrue(all(blk[4] == 0 and blk[1] <= bundle.BLOCK_SIZE for blk in out.blocks))
                if version >= 7:
                    self.assertEqual(out.blocks[0][2] % 16, 0)
                self.assertEqual([(n["path"], n["offset"], n["size"]) for n in out.nodes],
                                 [("CAB-p", 0, len(got[0]["data"])),
                                  ("CAB-p.resS", len(got[0]["data"]), 70_000),
                                  ("CAB-p.resource", len(got[0]["data"]) + 70_000, 5)])
                _, again = bundle.unpack(dst)
                self.assertEqual([n["data"] for n in again], [n["data"] for n in got])
                dst.unlink()


class ConvertTests(BundleTestCase):
    def fake_convert_file(self, src, dst, tree, hlslcc=None, sink=None):
        """Stands in for shaders.convert_file: appends 1000 bytes, reports one shader, feeds the sink."""
        self.calls.append((tree, hlslcc))
        Path(dst).write_bytes(Path(src).read_bytes() + b"M" * 1000)
        if sink:
            sink("metal source", {"shader": "S"})
        return [{"shader": "S", "result": "converted", "dropped": []}]

    def test_only_shader_files_are_converted_and_the_rest_keep_their_bytes(self):
        self.calls, seen = [], []
        cab, ress = serialized([48, 28]), os.urandom(9000)
        other = serialized([28])
        src = self.write("aa/StandaloneWindows64/s.bundle",
                         unityfs([("CAB-s", 4, cab), ("CAB-s.resS", 0, ress), ("CAB-o", 4, other)]))
        dst = self.dir / "work/aa/StandaloneWindows64/s.bundle"
        with mock.patch.object(shaders, "convert_file", self.fake_convert_file):
            report = bundle.convert_bundle(src, dst, "TREE", "HLSLCC", sink=lambda m, w: seen.append(w))
        self.assertEqual(report, [{"shader": "S", "result": "converted", "dropped": [], "node": "CAB-s"}])
        self.assertEqual(self.calls, [("TREE", "HLSLCC")])
        self.assertEqual(seen, [{"shader": "S"}])
        _, nodes = bundle.unpack(dst)
        self.assertEqual([n["data"] for n in nodes], [cab + b"M" * 1000, ress, other])
        with self.assertRaises(FileExistsError):
            bundle.convert_bundle(src, dst, "TREE")


class PipelineTests(BundleTestCase):
    def test_inspect_lists_nested_bundles_with_shaders(self):
        game = windows_game(self.dir, 22, "2020.3.25f1")
        aa = game / "Game_Data/StreamingAssets/aa/StandaloneWindows64"
        aa.mkdir(parents=True)
        (aa / "shaders.bundle").write_bytes(unityfs([("CAB-1", 4, serialized([48, 48, 329]))]))
        (aa / "textures.bundle").write_bytes(unityfs([("CAB-2", 4, serialized([28]))]))
        (aa / "broken.bundle").write_bytes(b"UnityFS\0" + bytes(40))
        from gameport.inspect_game import inspect
        profile = inspect(game)
        self.assertEqual(profile["shader_files"], {"StreamingAssets/aa/StandaloneWindows64/shaders.bundle": 2})
        self.assertEqual(profile["unreadable_bundles"], ["StreamingAssets/aa/StandaloneWindows64/broken.bundle"])
        self.assertEqual((profile["video_clips"], profile["bundle_video_clips"]), (0, 1))

    def test_verify_layouts_reads_a_shader_inside_a_bundle(self):
        from gameport.convert import ConversionError, verify_layouts
        data = self.dir / "Game_Data"
        self.write("Game_Data/globalgamemanagers", serialized([141]))
        self.write("Game_Data/StreamingAssets/s.bundle", unityfs([("CAB-v", 4, serialized([48]))]))
        payload = {"TypeName": "Base", "Name": "Base", "Level": 0, "ByteSize": -1, "MetaFlag": 0, "SubNodes": [
            {"TypeName": "UInt8", "Name": f"b{i}", "Level": 1, "ByteSize": 1, "MetaFlag": 0, "SubNodes": []}
            for i in range(64)]}
        self.assertEqual(verify_layouts(mock.Mock(release_tree=lambda cid: payload), data,
                                        {"StreamingAssets/s.bundle": 1}), 2)
        # a Shader layout that reads all 64 bytes but writes other ones (its 4-byte alignment pads with zeros)
        wrong = dict(payload, SubNodes=[dict(n, MetaFlag=0x4000) for n in payload["SubNodes"][:16]])
        layouts = mock.Mock(release_tree=lambda cid: wrong if cid == 48 else payload)
        with self.assertRaisesRegex(ConversionError, "s.bundle"):
            verify_layouts(layouts, data, {"StreamingAssets/s.bundle": 1})

    def test_assemble_replaces_a_nested_bundle(self):
        from gameport.assemble import Template, assemble
        data = self.dir / "Game_Data"
        self.write("Game_Data/app.info", b"Company\nGame")
        rel = "StreamingAssets/aa/StandaloneWindows64/s.bundle"
        self.write("Game_Data/" + rel, b"windows")
        self.write("Game_Data/StreamingAssets/aa/StandaloneWindows64/t.bundle", b"untouched")
        converted = self.write("work/" + rel, b"metal")
        app = self.dir / "out/Game.app"
        app.parent.mkdir()
        manifest = assemble(data, Template(fake_unity(self.dir)), app, replacements={rel: converted})
        self.assertEqual((app / "Contents/Resources/Data" / rel).read_bytes(), b"metal")
        self.assertEqual(manifest["files"][rel]["origin"], "converted")
        self.assertEqual((app / "Contents/Resources/Data/StreamingAssets/aa/StandaloneWindows64/t.bundle")
                         .read_bytes(), b"untouched")


def patterned(n, seed):
    """Compressible bytes (a repeating phrase with a counter), so LZ4 blocks come out smaller than their data."""
    out = bytearray()
    k = 0
    while len(out) < n:
        out += f"{seed}:row {k} of the patterned node;".encode()
        k += 1
    return bytes(out[:n])


class RandomAccessTests(BundleTestCase):
    def mixed(self):
        """Nodes straddling 4 KiB blocks stored LZ4, LZ4HC and raw in turn."""
        nodes = [("globalgamemanagers", 4, serialized([141, 48], payload=5000)),
                 ("Resources/unity_builtin_extra", 4, serialized([48, 48, 48], payload=3000)),
                 ("level0", 4, serialized([1, 329], payload=7000)),
                 ("level0.resS", 0, patterned(20_000, "resS")),
                 ("empty", 0, b""),
                 ("resources.assets.resS", 0, patterned(50_001, "big") + os.urandom(3000))]
        return nodes, self.write("data.unity3d", unityfs(nodes, kind=[3, 2, 0], block=0x1000))

    def test_read_any_slice_and_extract_any_node(self):
        nodes, p = self.mixed()
        stream = b"".join(d for _, _, d in nodes)
        with bundle.Bundle(p) as b:
            self.assertEqual({blk[4] for blk in b.blocks}, {0, 2, 3})
            self.assertTrue(any(blk[3] < blk[1] for blk in b.blocks))  # really compressed
            for start, size in ((0, 1), (4095, 2), (4096, 4096), (1234, 30_000), (len(stream) - 7, 7),
                                (0, len(stream)), (9000, 0)):
                self.assertEqual(b.read(start, size), stream[start:start + size], (start, size))
            for path, _, data in nodes:
                dst = self.dir / "out" / path.replace("/", "_")
                dst.parent.mkdir(exist_ok=True)
                self.assertEqual(Path(b.extract_node(path, dst)).read_bytes(), data, path)
            self.assertLessEqual(len(b._cache), bundle.CACHED_BLOCKS)
            with self.assertRaises(KeyError):
                b.node("missing")
        self.assertEqual(Path(bundle.extract_node(p, "level0", self.dir / "l0")).read_bytes(), nodes[2][2])

    def test_node_class_counts_are_per_serialized_node(self):
        _, p = self.mixed()
        self.assertEqual(bundle.node_class_counts(p), {"globalgamemanagers": {141: 1, 48: 1},
                                                       "Resources/unity_builtin_extra": {48: 3},
                                                       "level0": {1: 1, 329: 1}})
        self.assertTrue(bundle.has_node(p, "globalgamemanagers"))
        self.assertFalse(bundle.has_node(p, "level9"))
        self.assertFalse(bundle.has_node(self.write("junk", b"UnityFS\0" + bytes(40)), "globalgamemanagers"))

    def test_python_lz4_decoder_matches_the_fast_one(self):
        from gameport import lz4
        data = patterned(70_000, "x") + os.urandom(500) + bytes(3000)
        block = lz4_compress(data)
        self.assertLess(len(block), len(data) // 4)
        self.assertEqual(lz4._lz4_python(block, len(data)), data)
        self.assertEqual(lz4_block(block, len(data)), data)
        with self.assertRaises(ValueError):
            lz4_block(block, len(data) + 1)


class PatchTests(BundleTestCase):
    NODES = [("globalgamemanagers", 4, serialized([141], payload=6000)),
             ("Resources/unity_builtin_extra", 4, serialized([48, 48], payload=2500)),
             ("sharedassets0.assets", 4, serialized([48, 28], payload=9000)),
             ("sharedassets0.assets.resS", 0, patterned(30_000, "tex")),
             ("level0", 4, serialized([1], payload=100)),
             ("resources.assets", 4, serialized([48], payload=3000)),
             ("resources.assets.resS", 0, patterned(40_000, "res") + os.urandom(777))]

    def check(self, src, dst, new):
        """Every node of dst reads back as `new` ({path: bytes}) or as in src; blocks wholly outside the replaced
        nodes are src's compressed bytes, flags included."""
        _, before = bundle.unpack(src)
        _, after = bundle.unpack(dst)
        self.assertEqual([(n["path"], n["flags"]) for n in after], [(n["path"], n["flags"]) for n in before])
        for a, n in zip(after, before):
            self.assertEqual(a["data"], new.get(n["path"], n["data"]), n["path"])
        with bundle.Bundle(src) as s, bundle.Bundle(dst) as d:
            cut = [(n["offset"], n["offset"] + n["size"]) for n in s.nodes if n["path"] in new]
            kept = [(s.f.seek(c), s.f.read(cs), fl)[1:] for u, us, c, cs, fl in s.blocks
                    if fl and not any(u < z and a < u + us for a, z in cut)]
            got = [(d.f.seek(c), d.f.read(cs), fl)[1:] for u, us, c, cs, fl in d.blocks if fl]
            self.assertEqual(got, kept)
            self.assertTrue(all(us == cs and us <= bundle.BLOCK_SIZE for u, us, c, cs, fl in d.blocks if not fl))
            self.assertEqual(d.flags & (bundle.INFO_COMPRESSION | bundle.INFO_AT_END), 0)
            self.assertEqual(d.flags & bundle.PADDING_AT_START, s.flags & bundle.PADDING_AT_START)
            self.assertEqual((d.version, d.unity_version, d.unity_revision),
                             (s.version, s.unity_version, s.unity_revision))
            if d.version >= 7:
                self.assertEqual(d.blocks[0][2] % 16, 0)
            self.assertEqual(struct.unpack_from(">q", dst.read_bytes(), 8 + 4 + 6 + len(UNITY) + 1)[0],
                             dst.stat().st_size)
            return kept

    def test_grow_shrink_and_mid_block_boundaries(self):
        grown = serialized([141], payload=6000) + b"G" * 9999
        shrunk = serialized([48], payload=10)
        for version, at_end, info_kind in ((8, False, 3), (8, True, 2), (7, False, 1), (6, True, 0)):
            with self.subTest(version=version, at_end=at_end, info_kind=info_kind):
                src = self.write("data.unity3d", unityfs(self.NODES, version, [3, 2, 0], info_kind, at_end,
                                                         padding=version >= 7, block=0x1000))
                self.write("g", grown)
                self.write("s", shrunk)
                dst = self.dir / "out/data.unity3d"
                result = bundle.patch_unityfs(src, dst, {"globalgamemanagers": self.dir / "g",
                                                         "sharedassets0.assets": self.dir / "s"})
                kept = self.check(src, dst, {"globalgamemanagers": grown, "sharedassets0.assets": shrunk})
                self.assertTrue(kept and all(len(raw) < 0x1000 for raw, _ in kept))  # still LZ4-compressed
                self.assertEqual(result["size"], dst.stat().st_size)
                with bundle.Bundle(dst) as d:
                    self.assertEqual(result["blocks"], len(d.blocks))
                    n = d.node("resources.assets.resS")
                    self.assertEqual(d.read(n["offset"] + 12_345, 20_000), self.NODES[-1][2][12_345:32_345])
                    self.assertEqual(bundle.object_classes(d.serialized_metadata(d.node("sharedassets0.assets"))),
                                     [48])
                # the patched file is itself patchable (mixed block sizes as input)
                again = self.dir / "again.unity3d"
                self.write("tiny", b"x")
                bundle.patch_unityfs(dst, again, {"level0": self.dir / "tiny"})
                self.check(src, again, {"globalgamemanagers": grown, "sharedassets0.assets": shrunk, "level0": b"x"})
                shutil.rmtree(self.dir / "out")
                again.unlink()

    def test_first_last_empty_and_neighbouring_nodes(self):
        src = self.write("data.unity3d", unityfs(self.NODES, kind=[3, 3, 0], block=0x1000))
        repl = {"globalgamemanagers": b"", "Resources/unity_builtin_extra": os.urandom(bundle.BLOCK_SIZE + 5),
                "resources.assets.resS": b"tail"}
        for k, v in repl.items():
            self.write(k.replace("/", "_"), v)
        dst = self.dir / "o.unity3d"
        bundle.patch_unityfs(src, dst, {k: self.dir / k.replace("/", "_") for k in repl})
        self.check(src, dst, repl)
        with bundle.Bundle(dst) as d:
            self.assertEqual(d.node("Resources/unity_builtin_extra")["offset"], 0)
            self.assertIn(bundle.BLOCK_SIZE, [blk[1] for blk in d.blocks])

    def test_refusals_leave_nothing_behind(self):
        src = self.write("data.unity3d", unityfs(self.NODES, block=0x1000))
        self.write("r", b"r")
        dst = self.dir / "o.unity3d"
        with self.assertRaisesRegex(bundle.BundleError, "no node level7"):
            bundle.patch_unityfs(src, dst, {"level7": self.dir / "r"})
        self.assertFalse(dst.exists())
        with self.assertRaises(FileNotFoundError):
            bundle.patch_unityfs(src, dst, {"level0": self.dir / "missing"})
        self.assertFalse(dst.exists())
        dst.write_bytes(b"mine")
        with self.assertRaises(FileExistsError):
            bundle.patch_unityfs(src, dst, {"level0": self.dir / "r"})
        self.assertEqual(dst.read_bytes(), b"mine")


def packed_game(root, nodes, data_name="Game_Data"):
    """A Windows Mono game whose serialized files are packed in <data>/data.unity3d (no loose globalgamemanagers)."""
    data = root / "Game" / data_name
    (data / "Managed").mkdir(parents=True)
    (data / "Managed/Assembly-CSharp.dll").write_bytes(b"MZ")
    (data / "app.info").write_text("Company\nGame")
    (data / "data.unity3d").write_bytes(unityfs(nodes, kind=[3, 0], block=0x1000))
    return data


PACKED_NODES = [("globalgamemanagers", 4, serialized([141], payload=64)),
                ("Resources/unity_builtin_extra", 4, serialized([48, 48], payload=64)),
                ("globalgamemanagers.assets", 4, serialized([28])),
                ("sharedassets0.assets", 4, serialized([48, 329, 329, 28], payload=64)),
                ("sharedassets0.assets.resS", 0, patterned(9000, "s0")),
                ("level0", 4, serialized([1, 329])),
                ("resources.assets.resS", 0, patterned(20_000, "r"))]
BYTE_TREE = {"TypeName": "Base", "Name": "Base", "Level": 0, "ByteSize": -1, "MetaFlag": 0, "SubNodes": [
    {"TypeName": "UInt8", "Name": f"b{i}", "Level": 1, "ByteSize": 1, "MetaFlag": 0, "SubNodes": []}
    for i in range(64)]}  # reads and writes a 64-byte object as it is


class PackedGameTests(BundleTestCase):
    def test_inspect_reads_everything_from_data_unity3d(self):
        from gameport.inspect_game import blockers, find_data_dir, inspect
        data = packed_game(self.dir, PACKED_NODES)
        aa = data / "StreamingAssets/aa/StandaloneWindows64"
        aa.mkdir(parents=True)
        (aa / "s.bundle").write_bytes(unityfs([("CAB-1", 4, serialized([48]))]))
        self.write("Game/Game_Data/Resources/unity default resources", serialized([48, 48, 48]))
        profile = inspect(data.parent)
        self.assertEqual(find_data_dir(data), data)
        self.assertTrue(profile["packed_data"])
        self.assertEqual((profile["file_format"], profile["unity"], profile["backend"]), (22, UNITY, "mono"))
        self.assertEqual(profile["shader_files"], {"data.unity3d": 3, "Resources/unity default resources": 3,
                                                   "StreamingAssets/aa/StandaloneWindows64/s.bundle": 1})
        self.assertEqual(profile["packed_shader_nodes"], {"Resources/unity_builtin_extra": 2,
                                                          "sharedassets0.assets": 1})
        self.assertEqual((profile["video_clips"], profile["bundle_video_clips"]), (3, 0))
        self.assertEqual(profile["unreadable_bundles"], [])
        self.assertEqual(blockers(profile), [])

    def test_loose_games_say_so_and_odd_cases(self):
        from gameport.inspect_game import InputError, find_data_dir, inspect
        profile = inspect(windows_game(self.dir / "loose", 22, "2020.3.25f1"))
        self.assertFalse(profile["packed_data"])
        self.assertEqual(profile["packed_shader_nodes"], {})
        data = packed_game(self.dir / "lower", PACKED_NODES, data_name="Game_data")  # case of "_Data" varies
        self.assertEqual(find_data_dir(data.parent), data)
        no_ggm = packed_game(self.dir / "none", PACKED_NODES[1:])
        with self.assertRaisesRegex(InputError, "No Unity game data found"):
            find_data_dir(no_ggm.parent)

    def test_verify_layouts_reads_inside_data_unity3d(self):
        from gameport.convert import ConversionError, verify_layouts
        data = packed_game(self.dir, PACKED_NODES)
        files = sorted(p for p in self.dir.rglob("*"))
        self.assertEqual(verify_layouts(mock.Mock(release_tree=lambda cid: BYTE_TREE), data, {"data.unity3d": 3}), 2)
        wrong = dict(BYTE_TREE, SubNodes=[dict(n, MetaFlag=0x4000) for n in BYTE_TREE["SubNodes"][:16]])
        layouts = mock.Mock(release_tree=lambda cid: wrong if cid == 48 else BYTE_TREE)
        # the smaller of the two shader nodes is checked
        with self.assertRaisesRegex(ConversionError, r"unity_builtin_extra \(in data.unity3d\)"):
            verify_layouts(layouts, data, {"data.unity3d": 3})
        self.assertEqual(sorted(p for p in self.dir.rglob("*")), files)  # nothing written into the game

    def test_convert_patches_shaders_graphics_api_and_video_shader_inside_data_unity3d(self):
        from gameport import convert as conv
        data = packed_game(self.dir, PACKED_NODES)
        aa = data / "StreamingAssets/aa"
        aa.mkdir(parents=True)
        (aa / "s.bundle").write_bytes(unityfs([("CAB-1", 4, serialized([48]))]))
        original = {p: d for p, _, d in PACKED_NODES}
        seen, events = {}, []

        def fake_convert_file(src, dst, tree, hlslcc=None, sink=None):
            Path(dst).write_bytes(Path(src).read_bytes() + b"M" * 1000)
            return [{"shader": "S", "result": "converted", "dropped": []}]

        def fake_graphics_api(src, dst, tree):
            Path(dst).write_bytes(Path(src).read_bytes() + b"G")
            return "Direct3D11", "Metal"

        def fake_add_video(extra, found, dst, tree):
            Path(dst).write_bytes(Path(extra).read_bytes() + b"V")
            return True

        def fake_assemble(data_dir, template, app, replacements, added, **kw):
            seen["keys"] = sorted(replacements)
            _, nodes = bundle.unpack(replacements["data.unity3d"])
            seen["nodes"] = {n["path"]: n["data"] for n in nodes}
            with bundle.Bundle(replacements["data.unity3d"]) as b:
                seen["compressed"] = sum(1 for blk in b.blocks if blk[4] == 3)
            return {"files": {}, "bundle_identifier": "com.company.game"}

        layouts = mock.Mock(release_tree=lambda cid: BYTE_TREE)
        checks = {"shader_check": {"state": "skipped", "message": ""}, "boot_test": {"state": "skipped", "message": ""}}
        with mock.patch.multiple(conv, find_unity=mock.DEFAULT, Template=mock.DEFAULT, find_hlslcc=mock.DEFAULT,
                                 find_layouts=mock.Mock(return_value=layouts), convert_file=fake_convert_file,
                                 patch_graphics_api=fake_graphics_api, add_mac_video_shader=fake_add_video,
                                 has_mac_video_shader=mock.Mock(return_value=False),
                                 find_video_shader=mock.Mock(return_value=(self.dir / "video", "test", "")),
                                 find_launcher=mock.Mock(return_value=None), assemble=fake_assemble,
                                 write_reports=mock.Mock(return_value={"whats_missing": [], "headline": "ok"})), \
                mock.patch.object(conv.validate, "validate", return_value=checks), \
                mock.patch.object(shaders, "convert_file", fake_convert_file):
            report = conv.convert(data.parent, self.dir / "out", config={}, log=lambda line: None,
                                  progress=events.append, shader_check=False, boot_test=False)
        self.assertEqual(report["result"], "built")
        self.assertEqual(seen["keys"], ["StreamingAssets/aa/s.bundle", "data.unity3d"])
        expect = dict(original)
        expect["globalgamemanagers"] += b"G"
        expect["Resources/unity_builtin_extra"] += b"M" * 1000 + b"V"
        expect["sharedassets0.assets"] += b"M" * 1000
        self.assertEqual(seen["nodes"], expect)
        self.assertGreater(seen["compressed"], 0)  # untouched blocks stayed LZ4
        steps = {s["name"]: s for s in report["steps"]}
        self.assertEqual((steps["shaders"]["files"], steps["shaders"]["shaders_converted"]), (3, 3))
        self.assertEqual(steps["packed_data"]["replaced_nodes"],
                         ["Resources/unity_builtin_extra", "globalgamemanagers", "sharedassets0.assets"])
        self.assertEqual(steps["mac_video_shader"]["source"], "test")
        self.assertIn("Repacking the game's data (data.unity3d)", [e.get("message") for e in events])
        self.assertFalse((self.dir / "out/.Game-work").exists())



class Lz4Tests(unittest.TestCase):
    def test_overlapping_and_plain_matches(self):
        # token: 1 literal "a", match offset 1 length 4+6 (overlaps: "a" x 10), then 3 literals
        block = bytes([0x16]) + b"a" + struct.pack("<H", 1) + bytes([0x30]) + b"xyz"
        self.assertEqual(lz4_block(block, 14), b"a" * 11 + b"xyz")
        # literals "abcd", match offset 4 length 4 (no overlap), last literals "!"
        block = bytes([0x40]) + b"abcd" + struct.pack("<H", 4) + bytes([0x10]) + b"!"
        self.assertEqual(lz4_block(block, 9), b"abcdabcd!")
        with self.assertRaises(ValueError):
            lz4_block(bytes([0x10]) + b"a" + struct.pack("<H", 5) + bytes([0x10]) + b"!", 6)


if __name__ == "__main__":
    unittest.main()
