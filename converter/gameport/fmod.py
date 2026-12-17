"""FMOD sound support for converted Windows Unity games (Mono) on Apple Silicon Macs.

Windows games made with FMOD for Unity ship Plugins/**/fmodstudio.dll (fmodstudioL.dll in builds with logging) and
call it from FMODUnity.dll by the name "fmodstudio", which Unity's Mac player resolves to
Contents/PlugIns/fmodstudio.bundle. Unlike Steamworks.NET, FMOD's C# lays out its data the same way on Windows and
macOS, and Windows builds contain FMOD's Mac settings too, so nothing of the game is patched: the Mac library only
has to be there. It comes from the user's own FMOD for Unity package and is never shipped.

This module provides pure-Python (stdlib-only):
  1. Extraction of the Mac bundles and the FMOD version from a local FMOD for Unity .unitypackage.
  2. The FMOD version of the game's Windows DLL, from its version resource.
  3. The checks that a Mac library fits the game (prepare_fmod):
     - the same major.minor version: FMOD refuses any other when the sound starts (FMOD_ERR_HEADER_MISMATCH), and
       its sound banks belong to one major.minor version;
     - an arm64 slice that exports every FMOD function the game calls.

IL2CPP games are not handled: their translated code passes data by the Windows calling convention, and FMOD has no
call table like the one steam_interop.py makes for Steam.
"""
import json
import os
import plistlib
import re
import shutil
import tarfile
import zlib
from pathlib import Path
from xml.parsers.expat import ExpatError

from . import steam
from .steam import AssemblyReadError

FMOD_CORE_PLUGIN_FILES = frozenset({"fmodstudio.dll", "fmodstudiol.dll", "fmod.dll", "fmodl.dll"})
FMOD_OPTIONAL_PLUGIN_FILES = frozenset({"resonanceaudio.dll", "gvraudio.dll"})
FMOD_PLUGIN_FILES = FMOD_CORE_PLUGIN_FILES | FMOD_OPTIONAL_PLUGIN_FILES
FMOD_MODULE_STEMS = frozenset({"fmod", "fmodl", "fmodstudio", "fmodstudiol"})

# Module name a game calls (lower case) -> Mac bundles that can serve it, best first. FMOD for Unity's Mac
# fmodstudio.bundle holds both FMOD APIs (FMOD5_* and FMOD_Studio_*); the L variants are the same with logging.
MODULE_BUNDLES = {
    "fmodstudio": ("fmodstudio.bundle", "fmodstudioL.bundle"),
    "fmodstudiol": ("fmodstudioL.bundle", "fmodstudio.bundle"),
    "fmod": ("fmod.bundle", "fmodstudio.bundle", "fmodstudioL.bundle"),
    "fmodl": ("fmodL.bundle", "fmodstudioL.bundle", "fmod.bundle", "fmodstudio.bundle"),
}
INSTALL_NAMES = {stem: names[0] for stem, names in MODULE_BUNDLES.items()}
CORE_BUNDLES = ("fmodstudio.bundle", "fmodstudioL.bundle", "fmod.bundle", "fmodL.bundle")
BUNDLE_NAMES = {name.lower(): name for name in CORE_BUNDLES + ("resonanceaudio.bundle", "gvraudio.bundle")}

STAMP = ".fmod-extracted.json"
STAMP_FORMAT = 1  # raise it when the extraction changes, so old caches are made again

_CS_VERSION = re.compile(rb"\bint\s+number\s*=\s*0x([0-9A-Fa-f]{8})\b")
_VERSION = re.compile(r"\s*(\d+)\.(\d+)\.(\d+)")
# FMOD's module names as a .NET assembly stores them (case matters: "FMOD" is also a namespace, used by any script)
_MODULE_NAME = re.compile(rb"\x00(?:lib)?fmod(?:studio)?L?(?:\.dll)?\x00")


def has_fmod_plugin(native_plugins):
    """True when native_plugins (Data-relative paths) includes FMOD's Windows library."""
    return any(Path(p).name.lower() in FMOD_CORE_PLUGIN_FILES for p in (native_plugins or ()))


def format_version(version):
    """(2, 2, 7) -> "2.02.07", as FMOD writes its versions; None stays None."""
    return "{}.{:02d}.{:02d}".format(*version) if version else None


def read_pe_fmod_version(dll_path):
    """(major, minor, patch) from the version resource of a Windows FMOD DLL, or None."""
    for text in steam.pe_version_strings(dll_path):
        found = _VERSION.match(text)
        if found:
            return tuple(int(n) for n in found.groups())
    return None


def bundle_binary(bundle):
    """The Mach-O file of a Mac plug-in bundle (named by its Info.plist, else after the bundle), or None."""
    bundle = Path(bundle)
    names = [bundle.stem]
    try:
        names.insert(0, str(plistlib.loads((bundle / "Contents/Info.plist").read_bytes())["CFBundleExecutable"]))
    except (OSError, KeyError, TypeError, ValueError, ExpatError):  # InvalidFileException is a ValueError
        pass
    for name in names:
        if name and "/" not in name and (bundle / "Contents/MacOS" / name).is_file():
            return bundle / "Contents/MacOS" / name
    return None


def bundles_in(folder):
    """{bundle name: path} of the FMOD bundles directly in a folder."""
    try:
        found = sorted(Path(folder).iterdir())
    except OSError:
        return {}
    return {BUNDLE_NAMES[p.name.lower()]: p for p in found if p.name.lower() in BUNDLE_NAMES and bundle_binary(p)}


def extract_bundles_from_unitypackage(package_path, cache_dir):
    """Extract FMOD's Mac bundles from an FMOD for Unity .unitypackage into `cache_dir`.

    The package keeps them in Assets/Plugins/FMOD/platforms/mac/lib/ and (with logging) staging/mac/lib/; any other
    folder is accepted too, because older packages had another layout. A stamp in cache_dir (package size and time)
    lets later calls reuse the files.

    Returns ({"fmodstudio.bundle": Path, ...}, (major, minor, patch) or None); ({}, None) when the package can't be
    read or holds no Mac FMOD library.
    """
    package_path, cache_dir = Path(package_path), Path(cache_dir)
    try:
        st = package_path.stat()
        stamp = {"format": STAMP_FORMAT, "size": st.st_size, "mtime_ns": st.st_mtime_ns}
        cached = _cached(cache_dir, stamp)
        return cached if cached else _extract(package_path, cache_dir, stamp)
    except (OSError, EOFError, tarfile.TarError, zlib.error):
        return {}, None


def _cached(cache_dir, stamp):
    """The result of an earlier extraction of the same package, or None."""
    try:
        doc = json.loads((cache_dir / STAMP).read_text())
        if {k: doc[k] for k in stamp} != stamp:
            return None
        bundles = {name: cache_dir / name for name in doc["bundles"]}
        version = tuple(doc["version"]) if doc["version"] else None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return (bundles, version) if bundles and all(bundle_binary(b) for b in bundles.values()) else None


def _extract(package_path, cache_dir, stamp):
    tmp = cache_dir / ".tmp"
    with tarfile.open(package_path, "r:gz") as tar:
        members = [m for m in tar.getmembers() if m.isfile()]
        parts = {}  # guid -> {"pathname": member, "asset": member}
        for m in members:
            guid, _, part = m.name.removeprefix("./").partition("/")
            if part in ("pathname", "asset"):
                parts.setdefault(guid, {})[part] = m
        version, roots = None, {}  # bundle name -> {folder it is in: [(path in the bundle, member)]}
        for p in parts.values():
            if len(p) != 2:
                continue
            lines = tar.extractfile(p["pathname"]).read().decode("utf-8", errors="replace").splitlines()
            path = lines[0].strip() if lines else ""
            if path.endswith("/fmod.cs"):
                m = _CS_VERSION.search(tar.extractfile(p["asset"]).read())
                version = _decode_version(m.group(1).decode()) if m else version
                continue
            found = re.match(r"(.*?)([^/\\]+\.bundle)/(.*)", path, re.DOTALL)
            name = BUNDLE_NAMES.get(found.group(2).lower()) if found else None
            sub = steam._safe_bundle_subpath(found.group(3)) if name else None
            if sub is not None:
                roots.setdefault(name, {}).setdefault(found.group(1), []).append((sub, p["asset"]))
        if not any(name in roots for name in CORE_BUNDLES):
            return {}, None
        try:
            shutil.rmtree(tmp, ignore_errors=True)
            for name, places in roots.items():
                root = min(places, key=lambda r: ("/platforms/mac/" not in r, "/staging/mac/" not in r, r))
                for sub, member in places[root]:
                    dst = tmp / name / sub
                    if (tmp / name).resolve() not in dst.resolve().parents:
                        continue
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(tar.extractfile(member).read())
                    if dst.parent == tmp / name / "Contents/MacOS":
                        dst.chmod(0o755)
            names = [name for name in roots if bundle_binary(tmp / name)]
            if not any(name in names for name in CORE_BUNDLES):
                return {}, None
            # swap the new files in; the stamp goes first and comes back last, so a cut-off run is done again
            (cache_dir / STAMP).unlink(missing_ok=True)
            for name in BUNDLE_NAMES.values():
                shutil.rmtree(cache_dir / name, ignore_errors=True)
            for name in names:
                (tmp / name).rename(cache_dir / name)
            (cache_dir / STAMP).write_text(json.dumps(dict(stamp, version=version, bundles=sorted(names))))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return {name: cache_dir / name for name in sorted(names)}, version


def _decode_version(digits):
    """VERSION.number's eight hex digits (0xaaaabbcc, each pair read as decimal): "00020235" -> (2, 2, 35)."""
    return tuple(int(n) for n in (digits[:4], digits[4:6], digits[6:])) if digits.isdigit() else None


def _looks_like_fmod_code(dll):
    """True when a damaged assembly is FMOD's C# by name, or names an FMOD library in its bytes."""
    if "fmod" in dll.name.lower():
        return True
    try:
        return bool(_MODULE_NAME.search(dll.read_bytes()))
    except OSError:
        return False


def _c_exports(dll):
    """A Windows DLL's exported C functions. Its C++ ones ("?...") have other names in every Mac library."""
    return {name for name in steam.pe_exports(dll) if not name.startswith("?")}


def _required_symbols(data_dir, native_plugins, excluded_managed):
    """({module stem: FMOD functions the game calls}, None), or (None, the "unreadable_bindings" result)."""
    required, unreadable = {}, {}
    for dll in sorted((data_dir / "Managed").glob("*.dll")):
        if excluded_managed and excluded_managed(dll.name) is not None:
            continue
        try:
            symbols = steam.pinvoke_symbols(dll, FMOD_MODULE_STEMS)
        except AssemblyReadError as e:
            unreadable[dll] = str(e)
            continue
        for stem, names in symbols.items():
            required.setdefault(stem, set()).update(names)
    # with FMOD's calls found elsewhere, only a damaged file that also has some is a problem
    if required:
        unreadable = {dll: why for dll, why in unreadable.items() if _looks_like_fmod_code(dll)}
    if unreadable:
        return None, steam._unreadable({dll.name: why for dll, why in unreadable.items()})

    exports = {}
    for rel in native_plugins:
        if Path(rel).name.lower() in FMOD_CORE_PLUGIN_FILES:
            exports.setdefault(Path(rel).stem.lower(), set()).update(_c_exports(data_dir / rel))
    if required:
        # a declaration the game's own Windows library lacks can't be in use (as in steam.py)
        return {stem: names & exports.get(stem, set()) or names for stem, names in required.items()}, None
    # no managed code calls FMOD by name: ask for everything the Windows library offers
    empty = [f"{stem}.dll" for stem, names in exports.items() if not names]
    if empty:
        return None, steam._unreadable({name: "its list of FMOD functions (the export table) can't be read"
                                        for name in empty})
    return exports, None


def _bundles_for(stems, bundles):
    """{module stem: Mac bundle or None}. FMOD's core and Studio calls share one system, so a game that calls both
    gets one library for both."""
    studio = next((s for s in ("fmodstudio", "fmodstudiol") if s in stems), None)
    out = {}
    for stem in stems:
        names = MODULE_BUNDLES[studio if studio and not stem.startswith("fmodstudio") else stem]
        out[stem] = next((bundles[n] for n in names if n in bundles), None)
    return out


def _check(cand, required, game_version):
    """How a candidate fits: {"status": "ok" or the failure, "missing", "reason", "chosen": {stem: bundle}}."""
    chosen = _bundles_for(required, cand["bundles"])
    missing, arch_ok = set(), True
    for stem, names in required.items():
        binary = chosen[stem] and bundle_binary(chosen[stem])
        exported = steam.dylib_exports(binary) if binary else set()
        if exported is None:
            arch_ok = False
        missing |= names - (exported or set())
    version = cand.get("version")
    if not arch_ok:
        status, reason = "incompatible_arch", "the Mac FMOD library has no Apple Silicon (arm64) code"
    elif game_version and version and version[:2] != game_version[:2]:
        status = "version_mismatch"
        reason = (f"the game uses FMOD {format_version(game_version)} and the Mac library is FMOD "
                  f"{format_version(version)}; the first two numbers must match")
    elif missing:
        status = "version_mismatch"
        reason = (f"the game needs {len(missing)} FMOD function{'s' if len(missing) != 1 else ''} the Mac library"
                  f"{' (FMOD ' + format_version(version) + ')' if version else ''} doesn't have")
    else:
        status, reason = "ok", None
    return {"cand": cand, "status": status, "missing": sorted(missing), "reason": reason, "chosen": chosen}


def _choose(candidates, required, game_version):
    """(the check of the library to use, None) or (None, the check of the closest one).

    The first library that fits wins, except that one older than the game's only does when no other fits."""
    older, closest = None, None
    for cand in candidates:
        check = _check(cand, required, game_version)
        if check["status"] == "ok":
            if not (game_version and cand.get("version") and cand["version"] < game_version):
                return check, None
            older = older or check
            continue
        same_minor = not (game_version and cand.get("version") and cand["version"][:2] != game_version[:2])
        rank = (check["status"] == "incompatible_arch", not same_minor, len(check["missing"]))
        if closest is None or rank < closest[0]:
            closest = (rank, check)
    return (older, None) if older else (None, closest[1])


def _install_plan(chosen, work_dir):
    """{PlugIns name: bundle}. When two names the game uses need the same bundle, the second is a symlink to the
    first: two copies would be two FMODs, and neither knows the other's sound system (FMOD_ERR_INVALID_HANDLE)."""
    plugins, names = {}, {}
    for stem in sorted(chosen, key=lambda s: (INSTALL_NAMES[s] != chosen[s].name, s)):
        name, bundle = INSTALL_NAMES[stem], chosen[stem]
        if bundle not in names:
            names[bundle] = name
            plugins[name] = bundle
            continue
        link = work_dir / "fmod" / name
        link.parent.mkdir(parents=True, exist_ok=True)
        link.unlink(missing_ok=True)
        os.symlink(names[bundle], link)
        plugins[name] = link
    return plugins


def prepare_fmod(data_dir, native_plugins, work_dir, candidates, excluded_managed=None):
    """Find the Mac FMOD library that fits a Mono game, and what to install.

    `candidates` is a list of dicts {"bundles": {"fmodstudio.bundle": Path, ...}, "version": (major, minor, patch) or
    None, "source": str} (tools.find_fmod_mac_libraries). `excluded_managed(name)` is not None for Managed DLLs the
    converted game doesn't keep. Nothing is written except, in `work_dir`, a link for a game that calls one library by
    two names.

    Returns a dict with "status" in:
      - "not_used": no Windows FMOD library in native_plugins
      - "unreadable_bindings": the game's FMOD code is damaged or can't be read, so it can't be checked; includes
        "unreadable" (file names) and "errors" (file name -> plain reason)
      - "no_mac_library": no candidates
      - "version_mismatch": another major.minor version, or functions the game calls are missing ("reason" says which)
      - "incompatible_arch": the Mac library has no arm64 slice
      - "installed": includes "plugins" {PlugIns name: bundle} and "replaced_plugins" (the Windows DLLs they replace).
        An extra FMOD plug-in (resonanceaudio, gvraudio) whose Mac version doesn't fit is left out of both.
    All but the first two carry "game_version", and the last three "mac_version" and "source".
    """
    if not has_fmod_plugin(native_plugins):
        return {"status": "not_used"}
    data_dir, work_dir = Path(data_dir), Path(work_dir)
    required, unreadable = _required_symbols(data_dir, native_plugins, excluded_managed)
    if unreadable:
        return unreadable

    core = [p for p in native_plugins if Path(p).name.lower() in FMOD_CORE_PLUGIN_FILES]
    by_use = sorted(core, key=lambda p: Path(p).stem.lower() not in required)  # the library the game calls first
    game_version = next(filter(None, (read_pe_fmod_version(data_dir / p) for p in by_use)), None)
    count = len(set().union(*required.values()))
    if not candidates:
        return {"status": "no_mac_library", "required_symbols": count, "game_version": format_version(game_version)}

    check, closest = _choose(candidates, required, game_version)
    used = check or closest
    info = {"game_version": format_version(game_version), "mac_version": format_version(used["cand"].get("version")),
            "source": used["cand"]["source"]}
    if check is None:
        return {"status": closest["status"], "required_symbols": count, "missing_symbols": len(closest["missing"]),
                "sample_missing": closest["missing"][:10], "reason": closest["reason"], **info}

    plugins, replaced = _install_plan(check["chosen"], work_dir), list(core)
    for rel in native_plugins:
        if Path(rel).name.lower() not in FMOD_OPTIONAL_PLUGIN_FILES:
            continue
        name = f"{Path(rel).stem.lower()}.bundle"
        bundle = check["cand"]["bundles"].get(name)
        exported = steam.dylib_exports(bundle_binary(bundle)) if bundle else None
        if exported is not None and _c_exports(data_dir / rel) <= exported:
            plugins[name] = bundle
            replaced.append(rel)
    return {"status": "installed", "plugins": plugins, "replaced_plugins": replaced, "checked_symbols": count, **info}
