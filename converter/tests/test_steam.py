"""Steam plug-in support: ECMA-335 ClassLayout packing patch, ImplMap P/Invoke symbol checks, App ID discovery,
Info.plist LSEnvironment injection, bundle installation, and report summaries.

    PYTHONPATH=converter python3 -m unittest tests.test_steam -v
"""
import io
import os
import plistlib
import shutil
import struct
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gameport import report, steam
from gameport.assemble import Template, assemble
from gameport.tools import REPO, find_steam_mac_libraries
from tests.test_assemble import fake_unity

STEAMWORKS_PKG = REPO / "tools/steamworks-net/Steamworks.NET_2025.165.0.unitypackage"
STEAMTEST_MANAGED = REPO / "samples/steam-test/input/6000.3.24f1/SteamTest/SteamTest_Data/Managed/com.rlabrecque.steamworks.net.dll"
STEAMTEST_WIN_DLL = REPO / "samples/steam-test/input/6000.3.24f1/SteamTest/SteamTest_Data/Plugins/x86_64/steam_api64.dll"
HK_MANAGED = REPO / "samples/hollow-knight/input/Hollow Knight/hollow_knight_Data/Managed/com.rlabrecque.steamworks.net.dll"
HK_WIN_DLL = REPO / "samples/hollow-knight/input/Hollow Knight/hollow_knight_Data/Plugins/x86_64/steam_api64.dll"


def build_synthetic_dotnet_dll(typedefs, class_layouts=(), nested_classes=(), methods=(), modrefs=(), implmaps=(),
                               extra_tables=None, extra_data=False):
    """Build a minimal, valid PE32+ ECMA-335 .NET assembly in memory for unit tests.

    typedefs: [(namespace, name), ...] (1-based indices)
    class_layouts: [(packing_size, class_size, parent_typedef_idx), ...]
    nested_classes: [(nested_typedef_idx, enclosing_typedef_idx), ...]
    methods: [method_name, ...] (1-based indices)
    modrefs: [module_name, ...] (1-based indices)
    implmaps: [(method_idx, import_name, modref_idx), ...]  (import_name="" tests MethodDef fallback)
    extra_tables: {table_id: (row_count, raw_row_bytes)} for other tables, rows already encoded
    extra_data: set the #~ HeapSizes 0x40 flag and put the 4 extra bytes it announces after the row counts
    """
    strings = bytearray(b"\0")
    str_cache = {"": 0}

    def add_str(s):
        if s in str_cache:
            return str_cache[s]
        off = len(strings)
        strings.extend(s.encode("utf-8") + b"\0")
        str_cache[s] = off
        return off

    # Build table rows (all index widths are 2 bytes since our test tables have < 65536 rows and small heaps)
    tables = {}
    if typedefs:
        buf = bytearray()
        for ns, name in typedefs:
            # Flags(4) Name(2) Namespace(2) Extends(2) FieldList(2) MethodList(2)
            buf.extend(struct.pack("<IHHHHH", 0, add_str(name), add_str(ns), 0, 1, 1))
        tables[0x02] = (len(typedefs), bytes(buf))
    if methods:
        buf = bytearray()
        for mname in methods:
            # RVA(4) ImplFlags(2) Flags(2) Name(2) Signature(2) ParamList(2)
            buf.extend(struct.pack("<IHHHHH", 0, 0, 0, add_str(mname), 0, 1))
        tables[0x06] = (len(methods), bytes(buf))
    if class_layouts:
        buf = bytearray()
        for pack, csize, parent in class_layouts:
            # PackingSize(2) ClassSize(4) Parent(2)
            buf.extend(struct.pack("<HIH", pack, csize, parent))
        tables[0x0F] = (len(class_layouts), bytes(buf))
    if modrefs:
        buf = bytearray()
        for mod in modrefs:
            buf.extend(struct.pack("<H", add_str(mod)))
        tables[0x1A] = (len(modrefs), bytes(buf))
    if implmaps:
        buf = bytearray()
        for method_idx, imp_name, modref_idx in implmaps:
            # MappingFlags(2) MemberForwarded(2: MethodDef tag=1) ImportName(2) ImportScope(2)
            mf = (method_idx << 1) | 1
            buf.extend(struct.pack("<HHHH", 0, mf, add_str(imp_name), modref_idx))
        tables[0x1C] = (len(implmaps), bytes(buf))
    if nested_classes:
        buf = bytearray()
        for nested, enclosing in nested_classes:
            buf.extend(struct.pack("<HH", nested, enclosing))
        tables[0x29] = (len(nested_classes), bytes(buf))
    tables.update(extra_tables or {})

    valid = 0
    row_counts = bytearray()
    table_bytes = bytearray()
    for tid in sorted(tables):
        valid |= 1 << tid
        count, raw = tables[tid]
        row_counts.extend(struct.pack("<I", count))
        table_bytes.extend(raw)

    tilde = bytearray()
    tilde.extend(struct.pack("<IBBBBQQ", 0, 2, 0, 0x40 if extra_data else 0, 1, valid, 0))
    tilde.extend(row_counts)
    if extra_data:
        tilde.extend(b"\xde\xad\xbe\xef")
    tilde.extend(table_bytes)
    while len(tilde) % 4:
        tilde.append(0)
    while len(strings) % 4:
        strings.append(0)

    # Metadata root (BSJB)
    version = b"v4.0.30319\0\0"  # 12 bytes, 4-byte aligned
    meta_hdr = bytearray(b"BSJB")
    meta_hdr.extend(struct.pack("<HHII", 1, 1, 0, len(version)))
    meta_hdr.extend(version)
    meta_hdr.extend(struct.pack("<HH", 0, 2))  # flags, 2 streams: #~ and #Strings
    s1_name = b"#~\0\0"
    s2_name = b"#Strings\0\0\0\0"
    stream_headers_size = (8 + len(s1_name)) + (8 + len(s2_name))
    s1_off = len(meta_hdr) + stream_headers_size
    s2_off = s1_off + len(tilde)
    meta_hdr.extend(struct.pack("<II", s1_off, len(tilde)) + s1_name)
    meta_hdr.extend(struct.pack("<II", s2_off, len(strings)) + s2_name)
    metadata = bytes(meta_hdr) + bytes(tilde) + bytes(strings)

    # Wrap in minimal PE32+ with one .text section at RVA 0x2000, file offset 0x200
    rva_base = 0x2000
    raw_base = 0x200
    cli_header_size = 72
    meta_rva = rva_base + cli_header_size
    cli_header = struct.pack("<IHHIIII", cli_header_size, 2, 5, meta_rva, len(metadata), 1, 0)
    cli_header = cli_header.ljust(cli_header_size, b"\0")
    text_section = cli_header + metadata

    dos = bytearray(0x80)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, 0x80)

    pe_sig = b"PE\0\0"
    opt_size = 240  # PE32+ optional header with 16 data directories
    coff = struct.pack("<HHIIIHH", 0x8664, 1, 0, 0, 0, opt_size, 0x2022)
    opt = bytearray(opt_size)
    struct.pack_into("<H", opt, 0, 0x20B)  # PE32+ magic
    struct.pack_into("<I", opt, 108, 16)   # NumberOfRvaAndSizes
    struct.pack_into("<II", opt, 112 + 14 * 8, rva_base, cli_header_size)  # CLR directory (#14)

    sec_hdr = bytearray(40)
    sec_hdr[0:5] = b".text"
    struct.pack_into("<IIII", sec_hdr, 8, len(text_section), rva_base, len(text_section), raw_base)

    headers = bytes(dos) + pe_sig + coff + bytes(opt) + bytes(sec_hdr)
    assert len(headers) <= raw_base
    return headers.ljust(raw_base, b"\0") + text_section


def compile_test_dylib(path, symbols, arch="arm64"):
    """Compile a tiny real Mach-O dylib exporting `symbols` (for nm -gU tests)."""
    c_src = "\n".join(f"int {name}(void) {{ return 0; }}" for name in symbols) + "\n"
    c_file = Path(path).with_suffix(".c")
    c_file.write_text(c_src)
    proc = subprocess.run(["clang", "-dynamiclib", "-arch", arch, "-o", str(path), str(c_file)],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"clang failed: {proc.stderr}")
    return Path(path)


class PackingPatcherTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_synthetic_patches_only_steamworks_pack8_including_nested(self):
        dll_bytes = build_synthetic_dotnet_dll(
            typedefs=[
                ("Steamworks", "LeaderboardEntry_t"),      # 1: Pack=8 -> 4
                ("Steamworks", "SmallStruct_t"),           # 2: Pack=4 -> stays 4
                ("Steamworks", "TightStruct_t"),           # 3: Pack=1 -> stays 1
                ("Steamworks", "Packsize"),                # 4: enclosing class
                ("", "ValvePackingSentinel_t"),            # 5: nested in Steamworks.Packsize, Pack=8 -> 4
                ("Steamworks.Data", "SubNsStruct_t"),      # 6: sub-namespace, Pack=8 -> 4
                ("GameCode", "PlayerData"),                # 7: non-Steamworks, Pack=8 -> MUST stay 8
                ("", "GlobalStruct"),                      # 8: global namespace, Pack=8 -> MUST stay 8
            ],
            class_layouts=[
                (8, 40, 1),
                (4, 16, 2),
                (1, 8, 3),
                (8, 0, 5),
                (8, 24, 6),
                (8, 32, 7),
                (8, 16, 8),
            ],
            nested_classes=[(5, 4)],
        )
        src = self.root / "Game.dll"
        dst = self.root / "Game.patched.dll"
        src.write_bytes(dll_bytes)

        patched_count = steam.patch_packing(src, dst)
        self.assertEqual(patched_count, 3)
        # Input file is never modified
        self.assertEqual(src.read_bytes(), dll_bytes)
        self.assertEqual(len(dst.read_bytes()), len(dll_bytes))

        after = {(r["namespace"], r["name"]): r["packing"] for r in steam.all_class_layouts(dst)}
        self.assertEqual(after[("Steamworks", "LeaderboardEntry_t")], 4)
        self.assertEqual(after[("Steamworks", "SmallStruct_t")], 4)
        self.assertEqual(after[("Steamworks", "TightStruct_t")], 1)
        self.assertEqual(after[("Steamworks", "ValvePackingSentinel_t")], 4)
        self.assertEqual(after[("Steamworks.Data", "SubNsStruct_t")], 4)
        # Non-Steamworks structs untouched
        self.assertEqual(after[("GameCode", "PlayerData")], 8)
        self.assertEqual(after[("", "GlobalStruct")], 8)

        # Second pass patches nothing and is byte-identical
        dst2 = self.root / "Game.patched2.dll"
        self.assertEqual(steam.patch_packing(dst, dst2), 0)
        self.assertEqual(dst.read_bytes(), dst2.read_bytes())

    def test_patch_packing_refuses_to_overwrite_existing_dst(self):
        src = self.root / "a.dll"
        dst = self.root / "b.dll"
        src.write_bytes(build_synthetic_dotnet_dll([("Steamworks", "A")], [(8, 0, 1)]))
        dst.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            steam.patch_packing(src, dst)

    @unittest.skipUnless(STEAMTEST_MANAGED.is_file(), "SteamTest managed DLL not present locally")
    def test_real_steamworks_2025_dll_patches_200_structs(self):
        dst = self.root / "patched-2025.dll"
        before_non_sw = [r for r in steam.all_class_layouts(STEAMTEST_MANAGED) if not r["namespace"].startswith("Steamworks")]
        count = steam.patch_packing(STEAMTEST_MANAGED, dst)
        self.assertEqual(count, 200)
        after_sw = steam.steamworks_class_layouts(dst)
        self.assertEqual([r for r in after_sw if r["packing"] == 8], [])
        self.assertEqual(sum(1 for r in after_sw if r["packing"] == 4), 216)  # 200 patched + 16 already Pack=4
        after_non_sw = [r for r in steam.all_class_layouts(dst) if not r["namespace"].startswith("Steamworks")]
        self.assertEqual(before_non_sw, after_non_sw)

    @unittest.skipUnless(HK_MANAGED.is_file(), "Hollow Knight managed DLL not present locally")
    def test_real_hollow_knight_dll_patches_213_structs_leaves_non_steamworks(self):
        dst = self.root / "patched-hk.dll"
        before_non_sw = [r for r in steam.all_class_layouts(HK_MANAGED) if not r["namespace"].startswith("Steamworks")]
        self.assertEqual(len(before_non_sw), 2)
        count = steam.patch_packing(HK_MANAGED, dst)
        self.assertEqual(count, 213)
        after_non_sw = [r for r in steam.all_class_layouts(dst) if not r["namespace"].startswith("Steamworks")]
        self.assertEqual(before_non_sw, after_non_sw)


def corrupt_typedef_name(dll_bytes, row=1):
    """Point TypeDef `row`'s Name past the end of the #Strings heap (what an obfuscator or a bad copy can leave)."""
    meta = steam._parse_dotnet_metadata(dll_bytes)
    out = bytearray(dll_bytes)
    struct.pack_into("<H", out, meta["offs"][0x02] + (row - 1) * meta["sizes"][0x02] + 4, 0xFFFF)
    return bytes(out)


def truncate_in_class_layouts(dll_bytes):
    """Cut the file in the middle of the ClassLayout table (a partly copied or damaged DLL)."""
    return dll_bytes[:steam._parse_dotnet_metadata(dll_bytes)["offs"][0x0F] + 3]


class MetadataParsingTests(unittest.TestCase):
    """ECMA-335 layout corner cases and malformed input."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_manifest_resource_width_counts_exported_types(self):
        # 16384 ExportedType rows make the Implementation coded index 4 bytes wide (2 tag bits: 2^14 rows). That
        # widens ManifestResource rows, and NestedClass follows them: a wrong width misplaces the nested type.
        exported = (16384, struct.pack("<IIHHI", 0, 0, 0, 0, 0) * 16384)  # Flags TypeDefId Name Ns Implementation(4)
        resources = (1, struct.pack("<IIHI", 0, 0, 0, 0))                  # Offset Flags Name Implementation(4)
        dll = self.root / "Wide.dll"
        dll.write_bytes(build_synthetic_dotnet_dll(
            typedefs=[("Steamworks", "Packsize"), ("", "ValvePackingSentinel_t")],
            class_layouts=[(8, 0, 2)],
            nested_classes=[(2, 1)],
            extra_tables={0x27: exported, 0x28: resources},
        ))
        self.assertEqual([(r["namespace"], r["name"]) for r in steam.all_class_layouts(dll)],
                         [("Steamworks", "ValvePackingSentinel_t")])
        self.assertEqual(steam.patch_packing(dll, self.root / "Wide.patched.dll"), 1)

    def test_extra_data_flag_skips_the_four_extra_bytes(self):
        dll = self.root / "Extra.dll"
        dll.write_bytes(build_synthetic_dotnet_dll(
            typedefs=[("Steamworks", "LeaderboardEntry_t"), ("Steamworks", "NativeMethods")],
            class_layouts=[(8, 40, 1)],
            methods=["SteamAPI_Init"],
            modrefs=["steam_api64"],
            implmaps=[(1, "SteamAPI_Init", 1)],
            extra_data=True,
        ))
        rows = steam.all_class_layouts(dll)
        self.assertEqual([(r["namespace"], r["name"], r["packing"], r["class_size"]) for r in rows],
                         [("Steamworks", "LeaderboardEntry_t", 8, 40)])
        self.assertEqual(steam.steam_pinvoke_symbols(dll), {"steam_api64": {"SteamAPI_Init"}})
        self.assertEqual(steam.patch_packing(dll, self.root / "Extra.patched.dll"), 1)

    def test_malformed_assemblies_raise_one_error_type(self):
        good = build_synthetic_dotnet_dll(
            typedefs=[("Steamworks", "LeaderboardEntry_t")],
            class_layouts=[(8, 40, 1)],
            methods=["SteamAPI_Init"],
            modrefs=["steam_api64"],
            implmaps=[(1, "SteamAPI_Init", 1)],
        )
        bad_string = self.root / "BadString.dll"
        bad_string.write_bytes(corrupt_typedef_name(good))
        truncated = self.root / "Truncated.dll"
        truncated.write_bytes(truncate_in_class_layouts(good))
        broken_pe = self.root / "BrokenPE.dll"
        broken_pe.write_bytes(good[:0x90])  # MZ header, PE header cut off
        for dll, read in ((bad_string, steam.all_class_layouts),  # P/Invoke reads never touch TypeDef names
                          (truncated, steam.all_class_layouts), (truncated, steam.steam_pinvoke_symbols),
                          (broken_pe, steam.all_class_layouts), (broken_pe, steam.steam_pinvoke_symbols)):
                with self.subTest(dll=dll.name, read=read.__name__):
                    with self.assertRaises(steam.AssemblyReadError):
                        read(dll)
        with self.assertRaises(steam.AssemblyReadError):
            steam.patch_packing(truncated, self.root / "out.dll")
        self.assertFalse((self.root / "out.dll").exists())
        with self.assertRaises(steam.AssemblyReadError):
            steam.all_class_layouts(self.root / "missing.dll")

    def test_files_that_are_not_dotnet_assemblies_read_as_empty(self):
        text = self.root / "Readme.dll"
        text.write_bytes(b"not-a-real-pe")
        self.assertEqual(steam.all_class_layouts(text), [])
        self.assertEqual(steam.steam_pinvoke_symbols(text), {})


def write_unitypackage(path, entries):
    """Write a .unitypackage (tar.gz of <guid>/pathname + <guid>/asset) from [(pathname, asset_bytes), ...]."""
    with tarfile.open(path, "w:gz") as tar:
        for i, (pathname, asset) in enumerate(entries):
            for part, data in (("pathname", pathname.encode() + b"\n00"), ("asset", asset)):
                info = tarfile.TarInfo(f"{i:032x}/{part}")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return path


class UnitypackageExtractionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_entries_that_point_outside_the_cache_are_never_written(self):
        escaped = self.root / "escaped.txt"
        pkg = write_unitypackage(self.root / "evil.unitypackage", [
            ("Assets/Plugins/steam_api.bundle/Contents/MacOS/libsteam_api.dylib", b"dylib"),
            ("Assets/Plugins/steam_api.bundle/Contents/Info.plist", b"plist"),
            ("Assets/steam_api.bundle/" + str(escaped), b"absolute"),
            ("Assets/steam_api.bundle/C:/Windows/evil.txt", b"drive letter"),
            ("Assets/steam_api.bundle/Contents\\..\\..\\evil.txt", b"backslashes"),
            ("Assets/steam_api.bundle/Contents/../../../evil.txt", b"dot-dot"),
        ])
        cache = self.root / "cache"
        bundle, dylib = steam.extract_bundle_from_unitypackage(pkg, cache)
        self.assertEqual(dylib, cache / "steam_api.bundle/Contents/MacOS/libsteam_api.dylib")
        self.assertEqual(dylib.read_bytes(), b"dylib")
        self.assertFalse(escaped.exists())
        written = sorted(p.relative_to(bundle).as_posix() for p in bundle.rglob("*") if p.is_file())
        self.assertEqual(written, ["Contents/Info.plist", "Contents/MacOS/libsteam_api.dylib"])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["cache", "evil.unitypackage"])

    def test_entries_that_cannot_be_written_give_no_bundle(self):
        # A file and a folder with the same path: writing fails, which must not stop the conversion.
        pkg = write_unitypackage(self.root / "clash.unitypackage", [
            ("Assets/steam_api.bundle/Contents/MacOS/libsteam_api.dylib", b"dylib"),
            ("Assets/steam_api.bundle/Contents/MacOS/libsteam_api.dylib/inner", b"clash"),
        ])
        cache = self.root / "cache"
        self.assertEqual(steam.extract_bundle_from_unitypackage(pkg, cache), (None, None))
        self.assertFalse((cache / ".steam_api.bundle.tmp").exists())


class SymbolCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_implmap_extraction_including_methoddef_fallback(self):
        dll = self.root / "Steam.dll"
        dll.write_bytes(build_synthetic_dotnet_dll(
            typedefs=[("Steamworks", "NativeMethods")],
            methods=["SteamAPI_Init", "SteamAPI_Shutdown", "SteamAPI_RunCallbacks", "GetModuleHandle"],
            modrefs=["steam_api64", "steam_api.dll", "kernel32.dll"],
            implmaps=[
                (1, "SteamAPI_Init", 1),
                (2, "", 1),                    # empty ImportName -> falls back to MethodDef "SteamAPI_Shutdown"
                (3, "SteamAPI_RunCallbacks", 2),
                (4, "GetModuleHandle", 3),     # non-Steam -> ignored
            ],
        ))
        syms = steam.steam_pinvoke_symbols(dll)
        self.assertEqual(syms, {
            "steam_api64": {"SteamAPI_Init", "SteamAPI_Shutdown"},
            "steam_api": {"SteamAPI_RunCallbacks"},
        })

    @unittest.skipUnless(shutil.which("clang"), "clang needed to build a tiny test dylib")
    def test_nm_compatibility_match_mismatch_and_wrong_arch(self):
        ok_dylib = compile_test_dylib(self.root / "libok.dylib", ["SteamAPI_Init", "SteamAPI_Shutdown", "Extra"])
        compat = steam.check_symbol_compatibility({"SteamAPI_Init", "SteamAPI_Shutdown"}, ok_dylib)
        self.assertTrue(compat["compatible"])
        self.assertTrue(compat["arch_ok"])
        self.assertEqual((compat["required"], compat["matched"], compat["missing"]), (2, 2, []))

        mismatch = steam.check_symbol_compatibility({"SteamAPI_Init", "SteamAPI_MissingFunc"}, ok_dylib)
        self.assertFalse(mismatch["compatible"])
        self.assertTrue(mismatch["arch_ok"])
        self.assertEqual(mismatch["missing"], ["SteamAPI_MissingFunc"])

        # Dead DllImport not exported by Windows DLL is ignored when win_exports is provided
        filtered = steam.check_symbol_compatibility(
            {"SteamAPI_Init", "DeadStubNotInWinDll"}, ok_dylib, win_exports={"SteamAPI_Init"}
        )
        self.assertTrue(filtered["compatible"])
        self.assertEqual(filtered["required"], 1)

        # x86_64-only dylib is rejected on Apple Silicon
        x64_dylib = compile_test_dylib(self.root / "libx64.dylib", ["SteamAPI_Init"], arch="x86_64")
        wrong_arch = steam.check_symbol_compatibility({"SteamAPI_Init"}, x64_dylib)
        self.assertFalse(wrong_arch["compatible"])
        self.assertFalse(wrong_arch["arch_ok"])

    @unittest.skipUnless(STEAMWORKS_PKG.is_file(), "Steamworks.NET_2025.165.0.unitypackage not present locally")
    def test_real_unitypackage_extraction_and_real_games_compatibility(self):
        bundle, dylib = steam.extract_bundle_from_unitypackage(STEAMWORKS_PKG, self.root / "cache")
        self.assertIsNotNone(dylib)
        self.assertTrue(bundle.is_dir())
        self.assertTrue(dylib.is_file())
        exported = steam.dylib_exports(dylib)
        self.assertEqual(len(exported), 1064)

        if STEAMTEST_MANAGED.is_file() and STEAMTEST_WIN_DLL.is_file():
            req = steam.steam_pinvoke_symbols(STEAMTEST_MANAGED)["steam_api64"]
            win_exp = steam.pe_exports(STEAMTEST_WIN_DLL)
            compat = steam.check_symbol_compatibility(req, dylib, win_exports=win_exp)
            self.assertTrue(compat["compatible"], compat["missing"][:10])
            self.assertEqual(compat["required"], 929)
            self.assertEqual(compat["missing"], [])

        if HK_MANAGED.is_file() and HK_WIN_DLL.is_file():
            req = steam.steam_pinvoke_symbols(HK_MANAGED)["steam_api64"]
            win_exp = steam.pe_exports(HK_WIN_DLL)
            compat = steam.check_symbol_compatibility(req, dylib, win_exports=win_exp)
            self.assertFalse(compat["compatible"])
            self.assertTrue(compat["arch_ok"])
            self.assertEqual(compat["required"], 946)
            self.assertEqual(len(compat["missing"]), 58)
            self.assertIn("SteamAPI_ISteamClient_GetISteamMusicRemote", compat["missing"])


class AppIdDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_from_steam_appid_txt(self):
        game = self.root / "MyGame"
        game.mkdir()
        (game / "steam_appid.txt").write_text("\ufeff 480 \n", encoding="utf-8")
        self.assertEqual(steam.discover_app_id(game), ("480", "steam_appid.txt"))

    def test_from_steamapps_appmanifest_acf(self):
        steamapps = self.root / "steamapps"
        game = steamapps / "common" / "Hollow Knight"
        game.mkdir(parents=True)
        (steamapps / "appmanifest_100.acf").write_text('"AppState"\n{\n\t"appid"\t\t"100"\n\t"installdir"\t\t"Other"\n}\n')
        (steamapps / "appmanifest_367520.acf").write_text(
            '"AppState"\n{\n\t"appid"\t\t"367520"\n\t"installdir"\t\t"hollow knight"\n}\n'
        )
        self.assertEqual(steam.discover_app_id(game), ("367520", "appmanifest_367520.acf"))

    def test_invalid_txt_falls_back_to_acf_and_missing_returns_none(self):
        steamapps = self.root / "steamapps"
        game = steamapps / "common" / "Spacewar"
        game.mkdir(parents=True)
        (game / "steam_appid.txt").write_text("not-a-number")
        (steamapps / "appmanifest_480.acf").write_text('"AppState"\n{\n\t"installdir"\t"Spacewar"\n}\n')
        self.assertEqual(steam.discover_app_id(game), ("480", "appmanifest_480.acf"))

        empty = self.root / "Standalone"
        empty.mkdir()
        self.assertEqual(steam.discover_app_id(empty), (None, None))


class AssembleAndPrepareSteamTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.template = Template(fake_unity(self.root))

    def _make_steam_game(self, symbols=("SteamAPI_Init", "SteamAPI_Shutdown"), app_id="480"):
        game = self.root / "SteamGame"
        data = game / "SteamGame_Data"
        (data / "Managed").mkdir(parents=True)
        (data / "Plugins/x86_64").mkdir(parents=True)
        (data / "app.info").write_text("Co\nSteamGame")
        if app_id:
            (game / "steam_appid.txt").write_text(app_id)
        (data / "Plugins/x86_64/steam_api64.dll").write_bytes(b"not-a-real-pe")
        dll = build_synthetic_dotnet_dll(
            typedefs=[("Steamworks", "LeaderboardEntry_t"), ("Game", "KeepMe")],
            class_layouts=[(8, 40, 1), (8, 16, 2)],
            methods=list(symbols),
            modrefs=["steam_api64"],
            implmaps=[(i + 1, name, 1) for i, name in enumerate(symbols)],
        )
        (data / "Managed/com.rlabrecque.steamworks.net.dll").write_bytes(dll)
        return game, data

    @unittest.skipUnless(shutil.which("clang"), "clang needed to build a tiny test dylib")
    def test_prepare_and_assemble_installs_bundle_patches_dll_and_sets_info_plist(self):
        _game, data = self._make_steam_game()
        dylib = compile_test_dylib(self.root / "libsteam_api.dylib", ["SteamAPI_Init", "SteamAPI_Shutdown"])
        work = self.root / "work"
        work.mkdir()

        with mock.patch.dict(os.environ, {"GAMEPORT_STEAM_MAC_DYLIB": str(dylib)}):
            cands = find_steam_mac_libraries()
        self.assertEqual(len(cands), 1)

        res = steam.prepare_steam(data, ["Plugins/x86_64/steam_api64.dll"], work, cands)
        self.assertEqual(res["status"], "installed")
        self.assertEqual(res["app_id"], "480")
        self.assertEqual(res["patched_structs"], 1)
        self.assertEqual(res["checked_symbols"], 2)
        self.assertEqual(res["info_env"], {"SteamAppId": "480", "SteamGameId": "480"})
        self.assertIn("steam_api64.bundle", res["plugins"])

        app = self.root / "out/SteamGame.app"
        app.parent.mkdir()
        manifest = assemble(data, self.template, app, replacements=res["replacements"],
                            plugins=res["plugins"], info_env=res["info_env"])

        # Bundle installed & app passes strict codesign verification
        installed_dylib = app / "Contents/PlugIns/steam_api64.bundle/Contents/MacOS/libsteam_api.dylib"
        self.assertTrue(installed_dylib.is_file())
        verify = subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)],
                                capture_output=True, text=True)
        self.assertEqual(verify.returncode, 0, verify.stderr)

        # Info.plist has LSEnvironment.SteamAppId
        info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        self.assertEqual(info["LSEnvironment"]["SteamAppId"], "480")
        self.assertEqual(info["LSEnvironment"]["SteamGameId"], "480")

        # Managed DLL in the app is patched (Pack=4), original input is untouched (Pack=8)
        app_dll = app / "Contents/Resources/Data/Managed/com.rlabrecque.steamworks.net.dll"
        self.assertEqual(steam.steamworks_class_layouts(app_dll)[0]["packing"], 4)
        self.assertEqual(steam.steamworks_class_layouts(data / "Managed/com.rlabrecque.steamworks.net.dll")[0]["packing"], 8)
        self.assertEqual(manifest["files"]["Managed/com.rlabrecque.steamworks.net.dll"]["origin"], "converted")
        self.assertEqual(manifest["plugins"], ["steam_api64.bundle"])

    @unittest.skipUnless(shutil.which("clang"), "clang needed to build a tiny test dylib")
    def test_prepare_skips_safely_on_symbol_mismatch(self):
        _game, data = self._make_steam_game(symbols=("SteamAPI_Init", "SteamAPI_Missing"))
        dylib = compile_test_dylib(self.root / "libsteam_api.dylib", ["SteamAPI_Init"])
        res = steam.prepare_steam(data, ["Plugins/x86_64/steam_api64.dll"], self.root / "work",
                                  [{"bundle": None, "dylib": dylib, "source": "test.dylib"}])
        self.assertEqual(res["status"], "version_mismatch")
        self.assertEqual(res["missing_symbols"], 1)
        self.assertEqual(res["sample_missing"], ["SteamAPI_Missing"])
        self.assertFalse((self.root / "work").exists())

    @unittest.skipUnless(shutil.which("clang"), "clang needed to build a tiny test dylib")
    def test_prepare_skips_unreadable_assemblies_that_are_not_steam(self):
        _game, data = self._make_steam_game()
        other = build_synthetic_dotnet_dll(typedefs=[("Game", "Player"), ("Game", "Enemy")],
                                           class_layouts=[(8, 16, 1)])
        (data / "Managed/Obfuscated.dll").write_bytes(corrupt_typedef_name(other))
        (data / "Managed/Damaged.dll").write_bytes(truncate_in_class_layouts(other))
        dylib = compile_test_dylib(self.root / "libsteam_api.dylib", ["SteamAPI_Init", "SteamAPI_Shutdown"])
        res = steam.prepare_steam(data, ["Plugins/x86_64/steam_api64.dll"], self.root / "work",
                                  [{"bundle": None, "dylib": dylib, "source": "test.dylib"}])
        self.assertEqual(res["status"], "installed")
        self.assertEqual(res["patched_structs"], 1)

    def test_prepare_leaves_steam_out_when_the_steamworks_assembly_is_unreadable(self):
        _game, data = self._make_steam_game()
        steam_dll = data / "Managed/com.rlabrecque.steamworks.net.dll"
        steam_dll.write_bytes(truncate_in_class_layouts(steam_dll.read_bytes()))
        res = steam.prepare_steam(data, ["Plugins/x86_64/steam_api64.dll"], self.root / "work",
                                  [{"bundle": None, "dylib": self.root / "unused.dylib", "source": "test.dylib"}])
        self.assertEqual(res["status"], "unreadable_bindings")
        self.assertEqual(res["unreadable"], ["com.rlabrecque.steamworks.net.dll"])
        self.assertTrue(res["errors"]["com.rlabrecque.steamworks.net.dll"])
        self.assertFalse((self.root / "work").exists())

    def test_prepare_leaves_steam_out_when_steam_code_inside_another_assembly_is_unreadable(self):
        # Steamworks.NET compiled into Assembly-CSharp-firstpass.dll (Assets/Plugins), damaged after the strings heap
        # survives: its steam_api64 module name still shows it binds Steam.
        _game, data = self._make_steam_game()
        firstpass = build_synthetic_dotnet_dll(
            typedefs=[("Steamworks", "NativeMethods"), ("Steamworks", "LobbyEnter_t")], class_layouts=[(8, 24, 2)],
            methods=["SteamAPI_Init"], modrefs=["steam_api64"], implmaps=[(1, "SteamAPI_Init", 1)])
        (data / "Managed/Assembly-CSharp-firstpass.dll").write_bytes(corrupt_typedef_name(firstpass))
        res = steam.prepare_steam(data, ["Plugins/x86_64/steam_api64.dll"], self.root / "work",
                                  [{"bundle": None, "dylib": self.root / "unused.dylib", "source": "test.dylib"}])
        self.assertEqual(res["status"], "unreadable_bindings")
        self.assertEqual(res["unreadable"], ["Assembly-CSharp-firstpass.dll"])

    def test_env_override_empty_disables_steam_discovery(self):
        with mock.patch.dict(os.environ, {"GAMEPORT_STEAM_MAC_DYLIB": ""}):
            self.assertEqual(find_steam_mac_libraries(), [])

    def test_assemble_without_steam_leaves_plugins_and_lsenvironment_absent(self):
        data = self.root / "Plain_Data"
        data.mkdir()
        (data / "app.info").write_text("Co\nPlain")
        app = self.root / "out/Plain.app"
        app.parent.mkdir()
        manifest = assemble(data, self.template, app)
        self.assertNotIn("plugins", manifest)
        self.assertFalse((app / "Contents/PlugIns").exists())
        info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        self.assertNotIn("LSEnvironment", info)

    def test_find_steam_mac_libraries_from_dir_and_config(self):
        steam_dir = self.root / "steamworks"
        bundle = steam_dir / "steam_api.bundle/Contents/MacOS"
        bundle.mkdir(parents=True)
        dylib1 = bundle / "libsteam_api.dylib"
        dylib1.write_bytes(b"fake1")
        dylib2 = self.root / "custom_libsteam_api.dylib"
        dylib2.write_bytes(b"fake2")
        env = {k: v for k, v in os.environ.items() if k != "GAMEPORT_STEAM_MAC_DYLIB"}
        with mock.patch.dict(os.environ, env, clear=True):
            cands = find_steam_mac_libraries(config={"steam_mac_dylib": str(dylib2)}, steam_dir=steam_dir)
        self.assertEqual([c["dylib"].resolve() for c in cands], [dylib2.resolve(), dylib1.resolve()])
        self.assertIsNone(cands[0]["bundle"])
        self.assertEqual(cands[1]["bundle"], steam_dir / "steam_api.bundle")


class SteamReportTests(unittest.TestCase):
    def _base_report(self, steps):
        return {
            "result": "built",
            "app": "/out/SteamGame.app",
            "warnings": [],
            "steps": steps,
            "manifest": {},
            "profile": {
                "product": "Steam Game",
                "company": "Co",
                "unity": "6000.3.24f1",
                "backend": "mono",
                "video_clips": 0,
                "native_plugins": ["Plugins/x86_64/steam_api64.dll", "Plugins/x86_64/XInputInterface64.dll"],
            },
            "validation": {},
        }

    def test_report_for_installed_steam(self):
        r = self._base_report([{
            "name": "steam",
            "status": "installed",
            "bundles": ["steam_api64.bundle"],
            "patched_structs": 200,
            "patched_dlls": ["com.rlabrecque.steamworks.net.dll"],
            "checked_symbols": 929,
            "app_id": "480",
            "app_id_source": "steam_appid.txt",
            "source": "Steamworks.NET_2025.165.0.unitypackage",
            "replaced_plugins": ["Plugins/x86_64/steam_api64.dll"],
        }])
        s = report.summarize(r)
        self.assertTrue(any("steam_api64.bundle" in d and "200 Steam data structures" in d and "480" in d
                            for d in s["what_we_did"]), s["what_we_did"])
        # Replaced steam_api64.dll is not listed as missing, while XInputInterface64.dll still is
        self.assertFalse(any("steam_api64.dll" in m for m in s["whats_missing"]), s["whats_missing"])
        self.assertTrue(any("XInputInterface64.dll" in m for m in s["whats_missing"]), s["whats_missing"])

    def test_report_for_installed_steam_without_app_id(self):
        r = self._base_report([{
            "name": "steam",
            "status": "installed",
            "bundles": ["steam_api64.bundle"],
            "patched_structs": 200,
            "app_id": None,
            "replaced_plugins": ["Plugins/x86_64/steam_api64.dll"],
        }])
        s = report.summarize(r)
        self.assertTrue(any("steam_appid.txt" in m for m in s["whats_missing"]), s["whats_missing"])

    def test_next_steps_say_to_open_steam_only_when_it_was_added(self):
        reminder = "Make sure Steam is open before launching the game."
        installed = self._base_report([{"name": "steam", "status": "installed", "bundles": ["steam_api64.bundle"]}])
        steps = report.summarize(installed)["next_steps"]
        self.assertEqual(steps.count(reminder), 1)
        for other in ([], [{"name": "steam", "status": "version_mismatch"}]):
            self.assertNotIn(reminder, report.summarize(self._base_report(other))["next_steps"])

    def test_report_for_version_mismatched_steam(self):
        r = self._base_report([{
            "name": "steam",
            "status": "version_mismatch",
            "required_symbols": 946,
            "missing_symbols": 58,
            "sample_missing": ["SteamAPI_ISteamClient_GetISteamMusicRemote"],
            "source": "Steamworks.NET_2025.165.0.unitypackage",
        }])
        s = report.summarize(r)
        r["summary"] = s
        self.assertFalse(any("Added Mac Steam support" in d for d in s["what_we_did"]))
        steam_notes = [m for m in s["whats_missing"] if "Steam" in m]
        self.assertEqual(len(steam_notes), 1)
        self.assertIn("Steam library version mismatch: game needs 58 symbols not in the local Mac Steam library",
                      steam_notes[0])
        md = "\n".join(report.markdown(r))
        self.assertIn("missing symbol: SteamAPI_ISteamClient_GetISteamMusicRemote", md)

    def test_report_for_unreadable_steam_code(self):
        r = self._base_report([{
            "name": "steam",
            "status": "unreadable_bindings",
            "unreadable": ["com.rlabrecque.steamworks.net.dll"],
            "errors": {"com.rlabrecque.steamworks.net.dll": "the file ends early"},
        }])
        s = report.summarize(r)
        r["summary"] = s
        self.assertFalse(any("Added Mac Steam support" in d for d in s["what_we_did"]))
        steam_notes = [m for m in s["whats_missing"] if "Steam" in m]
        self.assertEqual(steam_notes, [
            "Steam was left out: the game's Steam code (com.rlabrecque.steamworks.net.dll) couldn't be read, so it "
            "couldn't be prepared for this Mac; Steam features such as achievements are unavailable (Windows-only "
            "file: steam_api64.dll)."])
        self.assertTrue(any("XInputInterface64.dll" in m for m in s["whats_missing"]), s["whats_missing"])
        md = "\n".join(report.markdown(r))
        self.assertIn("unreadable: com.rlabrecque.steamworks.net.dll: the file ends early", md)


if __name__ == "__main__":
    unittest.main()
