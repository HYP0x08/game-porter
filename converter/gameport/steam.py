"""Steam plug-in support for converted Windows Unity games on Apple Silicon Macs.

Windows Steamworks.NET games ship Plugins/**/steam_api64.dll (or steam_api.dll) and compile Steamworks.NET for
Windows:
  - P/Invoke targets "steam_api64" (resolved on macOS via Contents/PlugIns/steam_api64.bundle);
  - ~200 Steam structs in the Steamworks namespace use Pack = 8, while macOS libsteam_api.dylib uses Pack = 4.

This module provides pure-Python (stdlib-only):
  1. ECMA-335 PE/.NET metadata parsing (ClassLayout, TypeDef, NestedClass, ModuleRef, ImplMap, MethodDef)
     and PE export table reading for Windows steam_api64.dll.
  2. ClassLayout PackingSize 8 -> 4 patching in a copy of the game's Steamworks.NET assembly (never touching input).
  3. P/Invoke symbol compatibility verification against a local arm64/universal Mac libsteam_api.dylib (`nm -gU`).
  4. Steam App ID discovery from steam_appid.txt or Steam's steamapps/appmanifest_*.acf.
  5. Extraction of steam_api.bundle from a local Steamworks.NET_*.unitypackage (Valve's binary is never shipped).

IL2CPP games (prepare_il2cpp_steam) have no Managed DLLs: their Steam calls are compiled into GameAssembly.dll, which
runs translated (pehost). There the Mac library is loaded as it is, and pehost converts each call between the Windows
and the Mac conventions with a table made from the package's C# (steam_interop.py); nothing of the game is patched.
"""
import plistlib
import re
import shutil
import struct
import subprocess
import tarfile
import zlib
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from . import steam_interop

STEAM_PLUGIN_FILES = frozenset({"steam_api.dll", "steam_api64.dll"})
STEAM_MODULE_STEMS = frozenset({"steam_api", "steam_api64"})
STEAMWORKS_NAMESPACE = "Steamworks"

_APP_ID_RE = re.compile(r"^[1-9]\d*$")
_ACF_INSTALLDIR_RE = re.compile(r'"installdir"\s+"([^"]+)"', re.IGNORECASE)
_ACF_APPID_RE = re.compile(r'"appid"\s+"(\d+)"', re.IGNORECASE)
_MANIFEST_NAME_RE = re.compile(r"^appmanifest_(\d+)\.acf$", re.IGNORECASE)


# Steamworks.NET releases and the Windows steam_api64.dll version each was made for (SteamAPIDLLVersion in its Version.cs).
# 20.0.0 is the first one whose Mac library has Apple Silicon code.
STEAMWORKS_NET_RELEASES = (
    ("20.0.0", (6, 75, 97, 18)), ("20.1.0", (6, 91, 21, 57)), ("20.2.0", (8, 2, 21, 95)), ("2024.8.0", (8, 97, 99, 70)),
    ("2025.161.0", (9, 31, 86, 4)), ("2025.162.1", (9, 60, 44, 10)), ("2025.163.0", (10, 24, 16, 75)),
    ("2025.164.1", (10, 51, 8, 25)), ("2025.165.0", (10, 73, 0, 9)),
)


class SteamError(Exception):
    """Raised when patching or validating Steam metadata fails unexpectedly."""


class AssemblyReadError(SteamError):
    """A file that claims to be a .NET assembly is damaged or can't be read (bad offsets, cut short, unreadable)."""


@contextmanager
def _reading(what):
    """Turn the low-level errors a damaged file causes while parsing into one AssemblyReadError."""
    try:
        yield
    except AssemblyReadError:
        raise
    except struct.error as e:
        raise AssemblyReadError(f"{what}: the file ends early or an offset points past its end") from e
    except (ValueError, IndexError, KeyError) as e:  # includes UnicodeDecodeError
        raise AssemblyReadError(f"{what}: damaged metadata ({e})") from e


def has_steam_plugin(native_plugins):
    """True when native_plugins (Data-relative paths) includes Windows steam_api.dll or steam_api64.dll."""
    return any(Path(p).name.lower() in STEAM_PLUGIN_FILES for p in (native_plugins or ()))


def _parse_pe_sections(data):
    """Return (opt_offset, magic, dd_offset, sections) for a PE file, or None if it isn't one (no "MZ" start).

    Raises AssemblyReadError when the file starts like a Windows DLL but its headers are damaged or cut off.
    """
    if len(data) < 0x40 or data[:2] != b"MZ":
        return None
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if pe + 24 > len(data) or data[pe:pe + 4] != b"PE\0\0":
        raise AssemblyReadError("damaged or cut-off PE header")
    nsec = struct.unpack_from("<H", data, pe + 6)[0]
    opt_size = struct.unpack_from("<H", data, pe + 20)[0]
    opt = pe + 24
    if opt + opt_size > len(data) or opt_size < 96:
        raise AssemblyReadError("damaged or cut-off PE optional header")
    magic = struct.unpack_from("<H", data, opt)[0]
    if magic not in (0x10B, 0x20B):
        raise AssemblyReadError(f"unknown PE optional header magic 0x{magic:x}")
    dd_off = opt + (96 if magic == 0x10B else 112)
    if dd_off > len(data):
        raise AssemblyReadError("damaged or cut-off PE data directories")
    sec = opt + opt_size
    if sec + nsec * 40 > len(data):
        raise AssemblyReadError("damaged or cut-off PE section table")
    sections = [struct.unpack_from("<IIII", data, sec + i * 40 + 8) for i in range(nsec)]
    return opt, magic, dd_off, sections


def _rva_to_off(sections, rva):
    for vsize, vaddr, rsize, rptr in sections:
        if vaddr <= rva < vaddr + max(vsize, rsize):
            return rptr + (rva - vaddr)
    return None


def pe_exports(path):
    """Return the set of exported function names from a Windows PE DLL, or an empty set if unreadable."""
    try:
        data = Path(path).read_bytes()
        parsed = _parse_pe_sections(data)
        if parsed is None:
            return set()
        _opt, _magic, dd_off, sections = parsed
        num_dd = struct.unpack_from("<I", data, dd_off - 4)[0]
        if num_dd < 1:
            return set()
        exp_rva, _exp_size = struct.unpack_from("<II", data, dd_off)
        if not exp_rva:
            return set()
        exp = _rva_to_off(sections, exp_rva)
        if exp is None or exp + 40 > len(data):
            return set()
        num_names = struct.unpack_from("<I", data, exp + 24)[0]
        names_rva = struct.unpack_from("<I", data, exp + 32)[0]
        names_off = _rva_to_off(sections, names_rva)
        if names_off is None:
            return set()
        out = set()
        for i in range(num_names):
            nrva = struct.unpack_from("<I", data, names_off + i * 4)[0]
            noff = _rva_to_off(sections, nrva)
            if noff is None:
                continue
            end = data.index(b"\0", noff)
            out.add(data[noff:end].decode("ascii", errors="replace"))
        return out
    except (OSError, struct.error, ValueError, AssemblyReadError):
        return set()


def pe_version_strings(path):
    """The FileVersion and then ProductVersion texts in a Windows DLL's version resource (none when unreadable)."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return
    for key in ("FileVersion", "ProductVersion"):
        # a String entry: the key, a NUL, padding to 4 bytes, then the value up to its NUL
        raw_key = re.escape(f"{key}\0".encode("utf-16-le"))
        for m in re.finditer(raw_key + rb"(?:\x00\x00)*((?:[^\x00]\x00){1,64})", data):
            yield m.group(1).decode("utf-16-le", errors="replace")


def steamworks_net_release(steam_dll):
    """The Steamworks.NET release to get for a game, from its Windows Steam library's version: the oldest one made for
    that version or a later one. None when the version can't be read or is newer than every release known here."""
    for text in pe_version_strings(steam_dll):
        found = re.match(r"\s*(\d+)\.(\d+)\.(\d+)\.(\d+)", text)
        if found:
            version = tuple(int(n) for n in found.groups())
            return next((release for release, made_for in STEAMWORKS_NET_RELEASES if made_for >= version), None)
    return None


def _parse_dotnet_metadata(data):
    """Parse ECMA-335 #~/#- metadata table layout from raw PE bytes.

    Returns None when the bytes aren't a .NET assembly (not a PE file, or a PE file without a CLI header).
    Raises AssemblyReadError when they claim to be one but are damaged.
    """
    with _reading("metadata"):
        parsed = _parse_pe_sections(data)
        if parsed is None:
            return None
        _opt, _magic, dd_off, sections = parsed
        if struct.unpack_from("<I", data, dd_off - 4)[0] <= 14:
            return None
        cli_rva = struct.unpack_from("<I", data, dd_off + 14 * 8)[0]
        if not cli_rva:
            return None
        cli = _rva_to_off(sections, cli_rva)
        if cli is None or cli + 16 > len(data):
            raise AssemblyReadError("the CLI header points outside the file")
        meta_rva = struct.unpack_from("<I", data, cli + 8)[0]
        meta = _rva_to_off(sections, meta_rva)
        if meta is None or data[meta:meta + 4] != b"BSJB":
            raise AssemblyReadError("no metadata where the CLI header points")
        ver_len = struct.unpack_from("<I", data, meta + 12)[0]
        p = (meta + 16 + ver_len + 3) & ~3
        _, nstreams = struct.unpack_from("<HH", data, p)
        p += 4
        streams = {}
        for _ in range(nstreams):
            soff, ssize = struct.unpack_from("<II", data, p)
            end = data.index(b"\0", p + 8)
            streams[data[p + 8:end].decode("ascii")] = (meta + soff, ssize)
            p = (end + 1 + 3) & ~3
        t_stream = streams.get("#~") or streams.get("#-")
        if not t_stream or "#Strings" not in streams:
            raise AssemblyReadError("the metadata has no table or string stream")
        str_off, str_size = streams["#Strings"]
        if str_off + str_size > len(data):
            raise AssemblyReadError("the string heap runs past the end of the file")
        t = t_stream[0]
        hs = data[t + 6]
        si = 4 if hs & 1 else 2
        gi = 4 if hs & 2 else 2
        bi = 4 if hs & 4 else 2
        valid = struct.unpack_from("<Q", data, t + 8)[0]
        p = t + 24
        rows = {}
        for tid in range(64):
            if valid & (1 << tid):
                rows[tid] = struct.unpack_from("<I", data, p)[0]
                p += 4
        if hs & 0x40:  # "extra data" flag: 4 more bytes follow the row counts
            p += 4

        def tidx(tid):
            return 4 if rows.get(tid, 0) >= 65536 else 2

        def coded(tids, bits):
            return 4 if max((rows.get(k, 0) for k in tids), default=0) >= (1 << (16 - bits)) else 2

        sizes = {
            0x00: 2 + si + 3 * gi,
            0x01: coded((0x00, 0x1A, 0x23, 0x01), 2) + 2 * si,
            0x02: 4 + 2 * si + coded((0x02, 0x01, 0x1B), 2) + tidx(0x04) + tidx(0x06),
            0x03: tidx(0x04),
            0x04: 2 + si + bi,
            0x05: tidx(0x06),
            0x06: 8 + si + bi + tidx(0x08),
            0x07: tidx(0x08),
            0x08: 4 + si,
            0x09: tidx(0x02) + coded((0x02, 0x01, 0x1B), 2),
            0x0A: coded((0x02, 0x01, 0x1A, 0x06, 0x1B), 3) + si + bi,
            0x0B: 2 + coded((0x04, 0x08, 0x17), 2) + bi,
            0x0C: coded((0x06, 0x04, 0x01, 0x02, 0x08, 0x09, 0x0A, 0x00, 0x0E, 0x17, 0x14, 0x11,
                         0x1A, 0x1B, 0x20, 0x23, 0x26, 0x27, 0x28, 0x2A, 0x2C, 0x2B), 5)
                  + coded((0x06, 0x0A), 3) + bi,
            0x0D: coded((0x04, 0x08), 1) + bi,
            0x0E: 2 + coded((0x02, 0x06, 0x20), 2) + bi,
            0x0F: 6 + tidx(0x02),
            0x10: 4 + tidx(0x04),
            0x11: bi,
            0x12: tidx(0x02) + tidx(0x14),
            0x13: tidx(0x14),
            0x14: 2 + si + coded((0x02, 0x01, 0x1B), 2),
            0x15: tidx(0x02) + tidx(0x17),
            0x16: tidx(0x17),
            0x17: 2 + si + bi,
            0x18: 2 + tidx(0x06) + coded((0x14, 0x17), 1),
            0x19: tidx(0x02) + 2 * coded((0x06, 0x0A), 1),
            0x1A: si,
            0x1B: bi,
            0x1C: 2 + coded((0x04, 0x06), 1) + si + tidx(0x1A),
            0x1D: 4 + tidx(0x04),
            0x1E: 8,
            0x1F: 4,
            0x20: 16 + bi + 2 * si,
            0x21: 4,
            0x22: 12,
            0x23: 12 + 2 * bi + 2 * si,
            0x24: 4 + tidx(0x23),
            0x25: 12 + tidx(0x23),
            0x26: 4 + si + bi,
            0x27: 8 + 2 * si + coded((0x26, 0x23, 0x27), 2),
            0x28: 8 + si + coded((0x26, 0x23, 0x27), 2),  # Implementation: File, AssemblyRef, ExportedType
            0x29: 2 * tidx(0x02),
            0x2A: 4 + coded((0x02, 0x06), 1) + si,
            0x2B: coded((0x06, 0x0A), 1) + bi,
            0x2C: tidx(0x2A) + coded((0x02, 0x01, 0x1B), 2),
        }
        offs = {}
        for tid in sorted(rows):
            if tid not in sizes:
                break
            offs[tid] = p
            p += rows[tid] * sizes[tid]
        if p > len(data):
            raise AssemblyReadError("the metadata tables run past the end of the file")
        return {
            "data": data,
            "str_off": str_off,
            "str_size": str_size,
            "si": si,
            "gi": gi,
            "bi": bi,
            "rows": rows,
            "sizes": sizes,
            "offs": offs,
            "tidx": tidx,
            "coded": coded,
        }


def _read_u(data, off, sz):
    return struct.unpack_from("<I" if sz == 4 else "<H", data, off)[0]


def _read_str(meta, idx):
    data = meta["data"]
    if idx >= meta["str_size"]:
        raise AssemblyReadError(f"a name points outside the string heap (index {idx})")
    start = meta["str_off"] + idx
    end = data.find(b"\0", start, meta["str_off"] + meta["str_size"])
    if end < 0:
        raise AssemblyReadError(f"an unterminated name in the string heap (index {idx})")
    return data[start:end].decode("utf-8", errors="replace")


def _read_assembly(path):
    try:
        return Path(path).read_bytes()
    except OSError as e:
        raise AssemblyReadError(f"can't read the file ({e.strerror or e})") from e


def _is_steamworks_namespace(ns):
    return ns == STEAMWORKS_NAMESPACE or ns.startswith(STEAMWORKS_NAMESPACE + ".")


def _class_layouts_from_bytes(data):
    """Return list of all ClassLayout entries in a .NET assembly with resolved outermost namespaces.

    Raises AssemblyReadError for a damaged assembly; bytes that aren't a .NET assembly give [].
    """
    with _reading("class layouts"):
        return _class_layouts(data)


def _class_layouts(data):
    meta = _parse_dotnet_metadata(data)
    if meta is None or 0x0F not in meta["offs"] or 0x02 not in meta["offs"]:
        return []
    si = meta["si"]
    rows, sizes, offs = meta["rows"], meta["sizes"], meta["offs"]
    td_sz = sizes[0x02]
    td_off = offs[0x02]
    typedefs = {}
    for i in range(1, rows[0x02] + 1):
        ro = td_off + (i - 1) * td_sz
        name = _read_str(meta, _read_u(data, ro + 4, si))
        ns = _read_str(meta, _read_u(data, ro + 4 + si, si))
        typedefs[i] = (ns, name)

    enclosing = {}
    if 0x29 in offs:
        nc_off, nc_sz = offs[0x29], sizes[0x29]
        td_idx_sz = meta["tidx"](0x02)
        for i in range(1, rows[0x29] + 1):
            ro = nc_off + (i - 1) * nc_sz
            nested = _read_u(data, ro, td_idx_sz)
            enc = _read_u(data, ro + td_idx_sz, td_idx_sz)
            enclosing[nested] = enc

    def resolve_namespace(tid):
        seen = set()
        cur = tid
        while cur in enclosing and cur not in seen:
            seen.add(cur)
            cur = enclosing[cur]
        return typedefs.get(cur, ("", ""))[0]

    cl_off, cl_sz = offs[0x0F], sizes[0x0F]
    td_idx_sz = meta["tidx"](0x02)
    out = []
    for i in range(1, rows[0x0F] + 1):
        ro = cl_off + (i - 1) * cl_sz
        packing, class_size = struct.unpack_from("<HI", data, ro)
        parent = _read_u(data, ro + 6, td_idx_sz)
        _raw_ns, name = typedefs.get(parent, ("", ""))
        ns = resolve_namespace(parent)
        out.append({
            "offset": ro,
            "namespace": ns,
            "name": name,
            "packing": packing,
            "class_size": class_size,
        })
    return out


def all_class_layouts(path):
    """Read all ClassLayout rows from a .NET assembly (resolving NestedClass enclosing namespaces).

    Raises AssemblyReadError when the file can't be read or is a damaged assembly.
    """
    return _class_layouts_from_bytes(_read_assembly(path))


def steamworks_class_layouts(path):
    """Read ClassLayout rows belonging to the Steamworks namespace in a .NET assembly (AssemblyReadError if damaged)."""
    return [row for row in all_class_layouts(path) if _is_steamworks_namespace(row["namespace"])]


def patch_packing(src, dst):
    """Copy a .NET assembly from `src` to `dst`, rewriting Steamworks ClassLayout.PackingSize 8 -> 4.

    Never modifies `src`. Raises FileExistsError if `dst` already exists, or SteamError if verification fails.
    Returns the count of patched structs.
    """
    src, dst = Path(src), Path(dst)
    if dst.exists():
        raise FileExistsError(dst)
    original = _read_assembly(src)
    before_all = _class_layouts_from_bytes(original)
    targets = [r for r in before_all if _is_steamworks_namespace(r["namespace"]) and r["packing"] == 8]
    patched = bytearray(original)
    for row in targets:
        struct.pack_into("<H", patched, row["offset"], 4)

    # Verify the patched image in memory before writing to disk.
    if len(patched) != len(original):
        raise SteamError("Packing patch changed the assembly size.")
    changed_bytes = sum(1 for a, b in zip(original, patched) if a != b)
    if changed_bytes != len(targets):
        raise SteamError(f"Expected {len(targets)} changed byte(s), found {changed_bytes}.")
    after_all = _class_layouts_from_bytes(bytes(patched))
    if len(after_all) != len(before_all):
        raise SteamError("ClassLayout table row count changed after packing patch.")
    remaining_eight = [r for r in after_all if _is_steamworks_namespace(r["namespace"]) and r["packing"] == 8]
    if remaining_eight:
        raise SteamError(f"{len(remaining_eight)} Steamworks struct(s) still have PackingSize == 8 after patching.")
    for before, after in zip(before_all, after_all):
        if not _is_steamworks_namespace(before["namespace"]) and before != after:
            raise SteamError(f"Non-Steamworks ClassLayout row changed: {before['namespace']}.{before['name']}.")

    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(bytes(patched))
    return len(targets)


def pinvoke_symbols(path, module_stems):
    """Extract the P/Invoke entry-point names a .NET assembly (ImplMap / ModuleRef tables) calls in some native
    libraries, given as lower-case module names without .dll.

    Returns a dict mapping normalized module stem (e.g. "steam_api64") to a set of symbol names.
    Raises AssemblyReadError when the file can't be read or is a damaged assembly.
    """
    data = _read_assembly(path)
    with _reading("P/Invoke imports"):
        return _pinvoke_symbols(data, module_stems)


def steam_pinvoke_symbols(path):
    """pinvoke_symbols() for the Steam library ("steam_api64" and "steam_api")."""
    return pinvoke_symbols(path, STEAM_MODULE_STEMS)


def _pinvoke_symbols(data, module_stems=STEAM_MODULE_STEMS):
    meta = _parse_dotnet_metadata(data)
    if meta is None or 0x1A not in meta["offs"] or 0x1C not in meta["offs"]:
        return {}
    si = meta["si"]
    rows, sizes, offs = meta["rows"], meta["sizes"], meta["offs"]

    modrefs = {}
    mr_off, mr_sz = offs[0x1A], sizes[0x1A]
    for i in range(1, rows[0x1A] + 1):
        modrefs[i] = _read_str(meta, _read_u(data, mr_off + (i - 1) * mr_sz, si))

    mf_sz = meta["coded"]((0x04, 0x06), 1)
    mr_idx_sz = meta["tidx"](0x1A)
    im_off, im_sz = offs[0x1C], sizes[0x1C]
    out = {}
    for i in range(1, rows[0x1C] + 1):
        ro = im_off + (i - 1) * im_sz
        mf_val = _read_u(data, ro + 2, mf_sz)
        imp_idx = _read_u(data, ro + 2 + mf_sz, si)
        scope = _read_u(data, ro + 2 + mf_sz + si, mr_idx_sz)
        mod = modrefs.get(scope, "").strip().lower()
        if mod.endswith(".dll"):
            mod = mod[:-4]
        if mod not in module_stems:
            continue
        name = _read_str(meta, imp_idx) if imp_idx else ""
        if not name and (mf_val & 1) == 1 and 0x06 in offs:
            # MemberForwarded tag 1 = MethodDef (fallback when ImportName is omitted)
            method_row = mf_val >> 1
            if 1 <= method_row <= rows.get(0x06, 0):
                mro = offs[0x06] + (method_row - 1) * sizes[0x06]
                name = _read_str(meta, _read_u(data, mro + 8, si))
        if name:
            out.setdefault(mod, set()).add(name)
    return out


def dylib_exports(dylib_path):
    """Return the set of exported arm64 C symbols from a Mach-O dylib using `nm -gU -arch arm64`, or None on error."""
    try:
        proc = subprocess.run(["nm", "-gU", "-arch", "arm64", str(dylib_path)],
                              capture_output=True, text=True, check=False)
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    symbols = set()
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        sym = parts[2]
        if sym.startswith("_"):
            sym = sym[1:]
        symbols.add(sym)
    return symbols


def check_symbol_compatibility(required_symbols, dylib_path, win_exports=None):
    """Compare required Steam P/Invoke symbols against a Mac arm64 libsteam_api.dylib.

    When `win_exports` (PE exports of the game's own Windows steam_api64.dll) is non-empty, dead DllImport
    declarations that aren't even exported by the Windows DLL are excluded before comparison.
    """
    required = set(required_symbols)
    if win_exports:
        required &= set(win_exports)
    exported = dylib_exports(dylib_path)
    if exported is None:
        return {
            "compatible": False,
            "arch_ok": False,
            "required": len(required),
            "matched": 0,
            "missing": sorted(required),
        }
    missing = sorted(required - exported)
    return {
        "compatible": len(required) > 0 and len(missing) == 0,
        "arch_ok": True,
        "required": len(required),
        "matched": len(required) - len(missing),
        "missing": missing,
    }


def _valid_app_id(text):
    value = text.lstrip("\ufeff").strip().split()
    if not value:
        return None
    return value[0] if _APP_ID_RE.match(value[0]) else None


def discover_app_id(game_dir):
    """Discover the Steam App ID from `steam_appid.txt` or `../../appmanifest_*.acf`.

    Returns (app_id_str, source_label) or (None, None).
    """
    game_dir = Path(game_dir).resolve()
    candidates = [game_dir / "steam_appid.txt"]
    for data_dir in sorted(game_dir.glob("*_Data")):
        if data_dir.is_dir():
            candidates.append(data_dir / "steam_appid.txt")
    for txt in candidates:
        if txt.is_file():
            try:
                app_id = _valid_app_id(txt.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            if app_id:
                return app_id, txt.name

    # Steam installs live in <steamapps>/common/<installdir>, so steamapps is <game_dir>/../..
    if len(game_dir.parents) >= 2:
        steamapps = game_dir.parents[1]
        folder_lower = game_dir.name.lower()
        try:
            manifests = sorted(steamapps.glob("appmanifest_*.acf"))
        except OSError:
            manifests = []
        for acf in manifests:
            try:
                text = acf.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            m_dir = _ACF_INSTALLDIR_RE.search(text)
            if not m_dir or m_dir.group(1).strip().lower() != folder_lower:
                continue
            m_id = _ACF_APPID_RE.search(text)
            app_id = m_id.group(1) if m_id else None
            if not app_id:
                m_name = _MANIFEST_NAME_RE.match(acf.name)
                app_id = m_name.group(1) if m_name else None
            if app_id and _APP_ID_RE.match(app_id):
                return app_id, acf.name
    return None, None


def extract_bundle_from_unitypackage(package_path, cache_dir):
    """Extract `steam_api.bundle` from a Steamworks.NET `.unitypackage` into `cache_dir` (reusing if cached).

    Returns (bundle_dir, dylib_path) or (None, None).
    """
    package_path, cache_dir = Path(package_path), Path(cache_dir)
    bundle_dir = cache_dir / "steam_api.bundle"
    dylib_path = bundle_dir / "Contents/MacOS/libsteam_api.dylib"
    if dylib_path.is_file():
        return bundle_dir, dylib_path
    try:
        entries = {}
        with tarfile.open(package_path, "r:gz") as tar:
            for member in tar.getmembers():
                guid, _, part = member.name.lstrip("./").partition("/")
                if member.isfile() and part in ("pathname", "asset"):
                    f = tar.extractfile(member)
                    if f is not None:
                        entries.setdefault(guid, {})[part] = f.read()
    except (OSError, EOFError, tarfile.TarError, zlib.error):  # EOFError, zlib.error: a cut-off or damaged download
        return None, None

    extracted = False
    tmp_dir = cache_dir / ".steam_api.bundle.tmp"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_root = tmp_dir.resolve()
    try:
        for parts in entries.values():
            raw_path = parts.get("pathname")
            asset = parts.get("asset")
            if not raw_path or asset is None:
                continue
            lines = raw_path.decode("utf-8", errors="replace").splitlines()
            rel = lines[0].strip() if lines else ""
            idx = rel.find("steam_api.bundle/")
            if idx < 0:
                continue
            sub = _safe_bundle_subpath(rel[idx + len("steam_api.bundle/"):])
            if sub is None:
                continue
            dst = tmp_dir / sub
            if tmp_root not in dst.resolve().parents:
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(asset)
            extracted = True
        if not extracted or not (tmp_dir / "Contents/MacOS/libsteam_api.dylib").is_file():
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return None, None
        cache_dir.mkdir(parents=True, exist_ok=True)
        if bundle_dir.exists():
            shutil.rmtree(bundle_dir)
        tmp_dir.rename(bundle_dir)
    except OSError:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return None, None
    return bundle_dir, dylib_path


def _safe_bundle_subpath(sub):
    """A relative path inside steam_api.bundle, or None for anything that could land elsewhere.

    Rejects empty paths, absolute paths, Windows drive letters and backslashes, and `..` parts.
    """
    if not sub or sub.startswith("/") or "\\" in sub or re.match(r"^[A-Za-z]:", sub):
        return None
    parts = PurePosixPath(sub).parts
    if ".." in parts:
        return None
    return PurePosixPath(*parts)


def make_steam_bundle(dylib_path, bundle_dir):
    """Wrap a standalone Mac libsteam_api.dylib in a minimal valid macOS .bundle directory."""
    dylib_path, bundle_dir = Path(dylib_path), Path(bundle_dir)
    contents = bundle_dir / "Contents"
    macos = contents / "MacOS"
    macos.mkdir(parents=True, exist_ok=True)
    shutil.copy2(dylib_path, macos / "libsteam_api.dylib")
    info = {
        "CFBundleDevelopmentRegion": "English",
        "CFBundleExecutable": "libsteam_api.dylib",
        "CFBundleIdentifier": "com.rileylabrecque.steam_api",
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundlePackageType": "BNDL",
        "CFBundleSignature": "????",
    }
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    return bundle_dir


def _looks_like_steam_code(dll):
    """True when a (possibly damaged) assembly is Steamworks.NET by name or names steam_api in its bytes."""
    if "steamworks" in dll.name.lower():
        return True
    try:
        return b"steam_api" in dll.read_bytes().lower()
    except OSError:
        return False


def _unreadable(errors):
    return {"status": "unreadable_bindings", "unreadable": sorted(errors), "errors": dict(sorted(errors.items()))}


def _choose_library(required, candidates, win_exports=None, usable=None):
    """(chosen candidate, its compatibility, (closest mismatch, its compatibility) or None, sources of compatible
    candidates `usable` turned down): the first candidate that exports every required symbol."""
    best_mismatch, turned_down = None, []
    for cand in candidates:
        compat = check_symbol_compatibility(required, cand["dylib"], win_exports=win_exports)
        if compat["compatible"]:
            if usable is None or usable(cand):
                return cand, compat, None, turned_down
            turned_down.append(cand["source"])
            continue
        if best_mismatch is None or (compat["arch_ok"] and not best_mismatch[1]["arch_ok"]) or (
            compat["arch_ok"] == best_mismatch[1]["arch_ok"]
            and len(compat["missing"]) < len(best_mismatch[1]["missing"])
        ):
            best_mismatch = (cand, compat)
    return None, None, best_mismatch, turned_down


def _mismatch(cand, compat):
    return {
        "status": "version_mismatch" if compat["arch_ok"] else "incompatible_arch",
        "required_symbols": compat["required"],
        "missing_symbols": len(compat["missing"]),
        "sample_missing": compat["missing"][:10],
        "source": cand["source"],
    }


def prepare_steam(data_dir, native_plugins, work_dir, candidates, excluded_managed=None):
    """Inspect a game's Steam usage, check Mac library compatibility, and prepare bundle + packing patch + App ID.

    `candidates` is a list of dicts {"bundle": Path|None, "dylib": Path, "source": str}.
    Returns a dict with "status" in:
      - "not_used": no Windows steam_api*.dll in native_plugins
      - "no_managed_bindings": Windows steam DLL present, but no Managed/*.dll P/Invokes steam_api/steam_api64
      - "no_mac_library": no local Mac libsteam_api.dylib candidate available
      - "version_mismatch": local Mac library is missing required symbols
      - "incompatible_arch": local Mac library lacks an arm64 slice
      - "unreadable_bindings": the game's Steam code (a Steamworks.NET assembly, or one that imports steam_api)
        is damaged or can't be read, so it can't be checked or patched; includes "unreadable" (file names) and
        "errors" (file name -> plain reason). Damaged assemblies without Steam code are skipped instead.
      - "installed": ready to install (includes plugins, replacements, info_env, app_id, patched_structs, etc.)
    """
    if not has_steam_plugin(native_plugins):
        return {"status": "not_used"}

    data_dir, work_dir = Path(data_dir), Path(work_dir)
    managed_dir = data_dir / "Managed"
    imported_by_mod = {}
    packing_dlls = []
    unreadable = {}
    if managed_dir.is_dir():
        for dll in sorted(managed_dir.glob("*.dll")):
            if excluded_managed and excluded_managed(dll.name) is not None:
                continue
            try:
                syms = steam_pinvoke_symbols(dll)
                layouts = steamworks_class_layouts(dll)
            except AssemblyReadError as e:
                if _looks_like_steam_code(dll):
                    unreadable[dll.name] = str(e)
                continue
            for mod, names in syms.items():
                imported_by_mod.setdefault(mod, set()).update(names)
            if any(row["packing"] == 8 for row in layouts):
                packing_dlls.append(dll)

    if unreadable:
        return _unreadable(unreadable)

    required_symbols = set().union(*imported_by_mod.values()) if imported_by_mod else set()
    if not required_symbols:
        return {"status": "no_managed_bindings"}

    win_steam_plugins = [p for p in native_plugins if Path(p).name.lower() in STEAM_PLUGIN_FILES]
    win_exports = set()
    for rel in win_steam_plugins:
        win_exports.update(pe_exports(data_dir / rel))

    if not candidates:
        effective_count = len(required_symbols & win_exports) if win_exports else len(required_symbols)
        return {"status": "no_mac_library", "required_symbols": effective_count}

    chosen, chosen_compat, best_mismatch, _ = _choose_library(required_symbols, candidates, win_exports or None)
    if chosen is None:
        return _mismatch(*best_mismatch)

    steam_work = work_dir / "steam"
    replacements = {}
    patched_structs = 0
    patched_dlls = []
    for dll in packing_dlls:
        rel = dll.relative_to(data_dir).as_posix()
        dst = steam_work / rel
        try:
            count = patch_packing(dll, dst)
        except SteamError as e:  # includes AssemblyReadError; the patch is checked before anything is written
            shutil.rmtree(steam_work, ignore_errors=True)
            return _unreadable({dll.name: str(e)})
        if count > 0:
            replacements[rel] = dst
            patched_structs += count
            patched_dlls.append(dll.name)

    plugins = {}
    bundle_src = chosen["bundle"]
    if bundle_src is None:
        bundle_src = make_steam_bundle(chosen["dylib"], steam_work / "steam_api.bundle")
    for mod in sorted(imported_by_mod):
        plugins[f"{mod}.bundle"] = bundle_src

    app_id, app_id_source = discover_app_id(data_dir.parent)
    info_env = {"SteamAppId": app_id, "SteamGameId": app_id} if app_id else {}
    return {
        "status": "installed",
        "plugins": plugins,
        "replacements": replacements,
        "info_env": info_env,
        "app_id": app_id,
        "app_id_source": app_id_source,
        "patched_structs": patched_structs,
        "patched_dlls": patched_dlls,
        "checked_symbols": chosen_compat["required"],
        "source": chosen["source"],
        "replaced_plugins": win_steam_plugins,
    }


# IL2CPP keeps each P/Invoke's entry point as a C string in GameAssembly.dll, to resolve it when first called
_C_NAME = re.compile(rb"(?<=\x00)[A-Za-z_][A-Za-z0-9_]{2,254}(?=\x00)")


def game_assembly_steam_symbols(game_assembly, win_exports):
    """The Windows Steam library's exports that an IL2CPP game's GameAssembly.dll names, and True; or every export
    and False when it names none (the game may reach Steam some other way)."""
    data = Path(game_assembly).read_bytes()
    named = {m.group(0).decode("ascii") for m in _C_NAME.finditer(data)} & set(win_exports)
    return (named, True) if named else (set(win_exports), False)


def prepare_il2cpp_steam(data_dir, native_plugins, work_dir, candidates, game_assembly):
    """Steam for an IL2CPP game (Route 2A): pick the Mac library and write the call table pehost needs.

    The game's code calls the Windows steam_api64.dll's functions by name (IL2CPP resolves each P/Invoke on first
    use); the converted game gets the user's Mac libsteam_api.dylib under that name (Contents/PlugIns/<name>.bundle),
    loaded as it is, so Steam itself checks the game. Each call is converted by pehost with the table steam_interop
    writes from the C# of the Steamworks.NET package the library comes from, so only candidates from a
    Steamworks.NET_*.unitypackage can be used. Nothing of the game is patched.

    Returns a dict with "status" in "not_used", "unreadable_bindings", "no_mac_library", "version_mismatch",
    "incompatible_arch", "no_interop_source" (a library exports everything the game names, but the package its call
    table comes from is missing or can't be read), or "installed" (the fields of prepare_steam's, with no
    replacements, plus "added": {Data-relative name: file} and "interop": what the table covers).
    """
    if not has_steam_plugin(native_plugins):
        return {"status": "not_used"}
    data_dir, work_dir = Path(data_dir), Path(work_dir)
    win_steam_plugins = [p for p in native_plugins if Path(p).name.lower() in STEAM_PLUGIN_FILES]
    win_exports = set()
    for rel in win_steam_plugins:
        win_exports.update(pe_exports(data_dir / rel))
    if not win_exports:
        return _unreadable({Path(rel).name: "its list of Steam functions (the export table) can't be read"
                            for rel in win_steam_plugins})
    try:
        required, named = game_assembly_steam_symbols(game_assembly, win_exports)
    except OSError as e:
        return _unreadable({Path(game_assembly).name: f"can't be read ({e.strerror or e})"})
    if not candidates:
        return {"status": "no_mac_library", "required_symbols": len(required)}

    chosen, compat, best_mismatch, turned_down = _choose_library(required, candidates,
                                                                  usable=lambda c: c.get("package") is not None)
    if chosen is None and not turned_down:
        return _mismatch(*best_mismatch)
    steam_work = work_dir / "steam"
    table = steam_work / steam_interop.TABLE_NAME
    try:
        if chosen is None:
            raise steam_interop.InteropError(
                f"{', '.join(turned_down)} has every Steam function the game names, but not the Steamworks.NET "
                "package it comes from, whose C# describes the calls")
        interop = steam_interop.write_table(chosen["package"], table, required)
    except steam_interop.InteropError as e:
        shutil.rmtree(steam_work, ignore_errors=True)
        return {"status": "no_interop_source", "reason": str(e), "required_symbols": len(required),
                "source": chosen["source"] if chosen else turned_down[0]}

    bundle_src = chosen["bundle"]
    if bundle_src is None:
        bundle_src = make_steam_bundle(chosen["dylib"], steam_work / "steam_api.bundle")
    # pehost opens Contents/PlugIns/<name the game uses>.bundle (steam_api64, or steam_api for a 32-bit-era name)
    plugins = {f"{Path(rel).stem.lower()}.bundle": bundle_src for rel in win_steam_plugins}
    app_id, app_id_source = discover_app_id(data_dir.parent)
    return {
        "status": "installed",
        "plugins": plugins,
        "replacements": {},
        "added": {steam_interop.TABLE_NAME: table},
        "info_env": {"SteamAppId": app_id, "SteamGameId": app_id} if app_id else {},
        "app_id": app_id,
        "app_id_source": app_id_source,
        "patched_structs": 0,
        "patched_dlls": [],
        "checked_symbols": compat["required"],
        "symbols_from": "GameAssembly.dll" if named else "all exports",
        "source": chosen["source"],
        "replaced_plugins": win_steam_plugins,
        "interop": {
            "functions": interop["functions"],
            "callbacks": interop["callbacks"],
            "repacked_callbacks": interop["repacked_callbacks"],
            "refused": interop["refused_functions"],
            "undeclared": interop["undeclared"],
        },
    }
