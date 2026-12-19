"""Find the tools a conversion needs: the exact Unity version's Mac player, the object layouts (read from that same
Unity install), HLSLcc, and an optional override for the Mac video shader. Nothing is installed or downloaded here.

Settings come from converter/local.json (not tracked; see local.example.json), or $GAMEPORT_DATA_DIR/local.json when
that folder is set (paths.py):
  {"unity_roots": ["/path/to/Unity.app/Contents", ...],          extra Unity installs besides Unity Hub's
   "unity_players": {"2021.1.29f1": "/path/to/mac-mono"},         optional: Mono games without the Editor. The
                                                                  path is the expanded Mac Build Support .pkg
                                                                  (pkgutil --expand-full) or its Payload folder;
                                                                  {"player": path, "build": changeset} also works
   "typetree_dumps": "/path/to/folder",                           optional: where <version>.json layout files
                                                                  for player-only installs are (default:
                                                                  tools/typetree-dumps or the data folder's)
   "typetree_dumps_download": false,                              optional: don't download a missing one from
                                                                  TypeTreeDumps (it is by default, once)
   "unity_download": false,                                       optional: don't download Mac Build Support or
                                                                  the IL2CPP API list for a version with no Unity
                                                                  install (unity_players.py, il2cpp_api.py)
   "video_shaders": {"6000.0.61f1": "/path/to/Mac/unity_builtin_extra"},  optional: overrides the Mac video
                                                                  shader that the user's Unity makes (video_shader.py)
   "steam_mac_dylib": "/path/to/libsteam_api.dylib",              optional: see find_steam_mac_libraries
   "fmod_mac_dir": "/path/to/fmodstudio20235.unitypackage",       optional: see find_fmod_mac_libraries
   "graphics_jobs": "auto"}                                       optional: "auto", "off" or "keep"; whether the
                                                                  game's graphics jobs are turned off (bootconfig.py)
"""
import glob
import hashlib
import json
import os
import plistlib
import re
import shutil
import struct
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from . import unity_players
from .assemble import PLAYER_ONLY_MARKER, Template, TemplateError
from .fmod import CORE_BUNDLES, bundle_binary, bundles_in, extract_bundles_from_unitypackage
from .layouts import DumpLayouts, LayoutError, Layouts
from .paths import REPO, data_dir, data_path, tool_path
from .steam import extract_bundle_from_unitypackage

LOCAL_CONFIG = REPO / "converter" / "local.json"
HUB = "/Applications/Unity/Hub/Editor/*/Unity.app/Contents"
STEAMWORKS_DIR = REPO / "tools" / "steamworks-net"
FMOD_DIR = REPO / "tools" / "fmod"
TYPETREE_DUMPS_URL = "https://raw.githubusercontent.com/AssetRipper/TypeTreeDumps/main/InfoJson/{version}.json"
UNITY_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+[abfpx][0-9]+")  # e.g. 2021.1.29f1; never a path or a URL part


# Where they are now: in $GAMEPORT_DATA_DIR when it is set, else the folders above.
def local_config():
    return data_path("local.json", LOCAL_CONFIG)


def package_dir(kind):
    """The folder for the user's Mac packages: "steam" or "fmod"."""
    return data_path("steamworks-net", STEAMWORKS_DIR) if kind == "steam" else data_path("fmod", FMOD_DIR)


class ToolError(Exception):
    """A required tool is missing (message is meant for the user)."""


def load_config(path=None):
    p = Path(path) if path else local_config()
    return json.loads(p.read_text()) if p.is_file() else {}


def player_support_dir(path):
    """The MacStandaloneSupport folder at `path`: the folder itself, or the expanded Mac Build Support .pkg
    (`pkgutil --expand-full UnitySetup-Mac-Mono-Support-for-Editor-<version>.pkg <dir>`), whose payload is it."""
    p = Path(path).expanduser()
    for candidate in (p, p / "TargetSupport.pkg.tmp" / "Payload", *sorted(p.glob("*.pkg.tmp/Payload"))):
        if (candidate / "Variations").is_dir():
            return candidate.absolute()
    return None


def player_only_install(version, entry):
    """A minimal Unity.app/Contents for a player-only install (`unity_players` in local.json): Info.plist plus
    PlaybackEngines/MacStandaloneSupport linked to the user's Mac Build Support folder. No Editor: the object
    layouts then come from a TypeTreeDumps file (find_layouts). Rebuilt on every call, so local.json edits count."""
    entry = entry if isinstance(entry, dict) else {"player": entry}
    support = player_support_dir(entry.get("player", ""))
    if support is None:
        return None
    contents = data_path("player-only", REPO / "tools" / "player-only") / version / "Contents"
    engines = contents / "PlaybackEngines"
    engines.mkdir(parents=True, exist_ok=True)
    link = engines / "MacStandaloneSupport"
    if link.is_symlink() or link.exists():
        if link.is_symlink() and Path(os.readlink(link)) == support:
            pass
        elif link.is_symlink():
            link.unlink()
        else:
            raise ToolError(f"{link} is in the way of the player-only install; move it away.")
    if not link.is_symlink():
        link.symlink_to(support, target_is_directory=True)
    info = {"CFBundleVersion": version, "UnityBuildNumber": str(entry.get("build") or "player-only")}
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    (contents / PLAYER_ONLY_MARKER).write_text(json.dumps({"player": str(support)}))
    return contents


def is_player_only(unity_contents):
    return (Path(unity_contents) / PLAYER_ONLY_MARKER).is_file()


def unity_installs(config):
    found = {}
    for version, entry in sorted(config.get("unity_players", {}).items()):
        contents = player_only_install(version, entry)
        if contents is not None:
            found.setdefault(version, contents)
    for version, support in unity_players.cached_versions().items():  # downloaded by ensure_unity
        if version not in found:
            contents = player_only_install(version, {"player": support, "build": unity_players.changeset(version)})
            if contents is not None:
                found[version] = contents
    for contents in sorted(glob.glob(HUB)) + list(config.get("unity_roots", [])):
        contents = Path(contents)
        try:
            version = plistlib.loads((contents / "Info.plist").read_bytes())["CFBundleVersion"]
        except (OSError, KeyError, plistlib.InvalidFileException):
            continue
        if version not in found or is_player_only(found[version]):
            found[version] = contents  # a full install beats a player-only one; else the first found wins
    return found


def find_unity(version, config, module="Mono"):
    """The Unity install of exactly `version`; module names the Mac Build Support it needs (Mono or IL2CPP)."""
    installs = unity_installs(config)
    if version in installs:
        return installs[version]
    have = ", ".join(sorted(installs)) or "none"
    raise ToolError(f"This game needs Unity {version} with Mac Build Support ({module}). Installed: {have}. "
                    f"Install exactly {version} from Unity Hub, including 'Mac Build Support ({module})'.")


def typetree_dump(version, config):
    """The TypeTreeDumps file for `version`: `typetree_dumps` in local.json (a folder of <version>.json files, or a
    TypeTreeDumps checkout with InfoJson/), else data_path("typetree-dumps")."""
    folders = [Path(p).expanduser() for p in ([config["typetree_dumps"]] if config.get("typetree_dumps") else [])]
    folders.append(data_path("typetree-dumps", REPO / "tools" / "typetree-dumps"))
    for folder in folders:
        for candidate in (folder / f"{version}.json", folder / "InfoJson" / f"{version}.json"):
            if candidate.is_file():
                return candidate
    return None


def _fetch(url, dst, timeout):
    """Download `url` to `dst`. macOS's own curl first (it uses the system's certificates, which a python.org
    Python may lack), else urllib. Raises OSError (or subprocess/urllib errors, which are OSErrors) on failure."""
    curl = shutil.which("curl")
    if curl:
        done = subprocess.run([curl, "-fsSL", "--retry", "2", "--max-time", str(timeout), "-o", str(dst), url],
                              capture_output=True, text=True)
        if done.returncode != 0:
            raise OSError((done.stderr or "").strip() or f"curl exited with {done.returncode}")
        return
    with urllib.request.urlopen(url, timeout=timeout) as response, open(dst, "wb") as out:
        shutil.copyfileobj(response, out)


def download_typetree_dump(version, folder, log=print, fetch=None, timeout=300):
    """Download Unity `version`'s TypeTreeDumps file (a few MB) into `folder`/<version>.json and return its path.
    The file is checked (DumpLayouts reads it) before it takes its place, so a failed or partial download never
    stays behind. Raises ToolError with a message for the user."""
    if not UNITY_VERSION.fullmatch(str(version)):
        raise ToolError(f"Can't download object layouts: {version!r} doesn't look like a Unity version.")
    folder = Path(folder)
    url = TYPETREE_DUMPS_URL.format(version=version)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ToolError(f"Can't make {folder} for the Unity {version} object layouts ({exc}).")
    dst = folder / f"{version}.json"
    log(f"Downloading the Unity {version} object layouts from TypeTreeDumps (once per Unity version)")
    fd, tmp = tempfile.mkstemp(prefix=f".{version}-", suffix=".part", dir=folder)
    os.close(fd)
    try:
        try:
            (fetch or _fetch)(url, tmp, timeout)
        except OSError as exc:
            raise ToolError(f"Couldn't download the Unity {version} object layouts from {url} ({exc}). "
                            f"Check the internet connection and press Re-check.")
        try:
            DumpLayouts(tmp)
        except LayoutError as exc:
            raise ToolError(f"The downloaded Unity {version} object layouts can't be used ({exc}). TypeTreeDumps "
                            f"may not have this version yet.")
        os.replace(tmp, dst)
        return dst
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def downloader(timeout=3600):
    """fetch(url, dst) for the download modules (unity_players, il2cpp_api): _fetch with a long time limit."""
    return lambda url, dst: _fetch(url, dst, timeout)


def has_backend(unity_contents, backend):
    """True when this Unity install has the arm64 Mac player for `backend` ("mono" or "il2cpp")."""
    try:
        Template(unity_contents, backend)
        return True
    except (TemplateError, OSError, KeyError, ValueError, plistlib.InvalidFileException):
        return False


def downloads_allowed(config):
    return config.get("unity_download", True) is not False


def ensure_unity(version, config, backend, log=print, fetch=None):
    """(Unity.app/Contents, how) for Unity `version` with the arm64 Mac player for `backend`: an install on this
    Mac ("installed"), or else Mac Build Support downloaded from Unity once ("downloaded"; unity_players.py), unless
    local.json has "unity_download": false. Raises ToolError."""
    module = "IL2CPP" if backend == "il2cpp" else "Mono"
    installed = unity_installs(config).get(version)
    if installed is not None and has_backend(installed, backend):
        return installed, "installed"
    if not downloads_allowed(config):
        return find_unity(version, config, module), "installed"
    try:
        support = unity_players.ensure(version, backend, fetch or downloader(), log=log)
    except unity_players.PlayerError as exc:
        raise ToolError(f"{exc} Or install Unity {version} with Mac Build Support ({module}) in Unity Hub.")
    contents = player_only_install(version, {"player": support, "build": unity_players.changeset(version)})
    return contents, "downloaded"


def plan_unity(version, config, backend, fetch=None):
    """For the requirement check, without downloading a player: ("installed", contents), ("download", {"size", ...}),
    ("offline", reason) when Unity can't be asked now, or ("missing", reason)."""
    installed = unity_installs(config).get(version)
    if installed is not None and has_backend(installed, backend):
        return "installed", installed
    if not downloads_allowed(config):
        return "missing", "downloading Unity's Mac players is off (unity_download in local.json)"
    try:
        return "download", unity_players.plan(version, backend, fetch or downloader(60))
    except unity_players.PlayerError as exc:
        text = str(exc)
        return ("missing" if "doesn't list" in text or "no Mac Build Support" in text else "offline"), text


def find_layouts(unity_contents, config=None, log=print):
    """The player layouts of the objects the converter reads: from the game's own Unity install, or, when that
    install has no Editor (a player-only install), from a TypeTreeDumps file, downloaded the first time it is
    needed unless local.json has "typetree_dumps_download": false. `.origin` says which."""
    config = load_config() if config is None else config
    contents = Path(unity_contents)
    try:
        layouts = Layouts(contents)
        layouts.origin = f"from {contents}"
        return layouts
    except (LayoutError, OSError) as exc:
        if not is_player_only(contents) and (contents / "MacOS" / "Unity").is_file():
            raise ToolError(f"The Unity install at {contents} is missing a file the converter reads object "
                            f"layouts from ({exc}). Reinstall this Unity version from Unity Hub.")
    except (ValueError, struct.error) as exc:
        if not is_player_only(contents):
            raise ToolError(f"The Unity install at {contents} stores its files in a format this converter "
                            f"can't read yet ({exc}).")
    try:
        version = plistlib.loads((contents / "Info.plist").read_bytes())["CFBundleVersion"]
    except (OSError, KeyError, plistlib.InvalidFileException):
        version = "?"
    dump = typetree_dump(version, config)
    if dump is None:
        target = data_path("typetree-dumps", REPO / "tools" / "typetree-dumps")
        if config.get("typetree_dumps_download", True):
            try:
                dump = download_typetree_dump(version, target, log=log)
            except ToolError as exc:
                raise ToolError(f"{exc} Or download it by hand once: mkdir -p '{target}' && curl -fL -o "
                                f"'{target}/{version}.json' {TYPETREE_DUMPS_URL.format(version=version)}")
        else:
            raise ToolError(f"Unity {version} here has no Editor to read object layouts from, and no TypeTreeDumps "
                            f"file for it was found (downloading is off: typetree_dumps_download in local.json). "
                            f"Download it once: mkdir -p '{target}' && curl -fL -o "
                            f"'{target}/{version}.json' {TYPETREE_DUMPS_URL.format(version=version)}")
    try:
        layouts = DumpLayouts(dump)
    except LayoutError as exc:
        raise ToolError(f"The TypeTreeDumps file {dump} can't be used ({exc}). Download it again.")
    layouts.origin = f"from {dump} (TypeTreeDumps; player-only install)"
    return layouts


def find_launcher():
    """The launcher for apps with built-in videos (helpers/launcher.c): $GAMEPORT_LAUNCHER, else
    the standalone app's bin/, else tools/launcher/. None when it isn't built (helpers/build_launcher.sh)."""
    path = tool_path("GAMEPORT_LAUNCHER", "gameport-launcher", "launcher/gameport-launcher")
    return path if os.path.isfile(path) and os.access(path, os.X_OK) else None


def find_hlslcc():
    """The shader translator: $GAMEPORT_HLSLCC, else the standalone app's bin/, else tools/hlslcc/build/."""
    path = tool_path("GAMEPORT_HLSLCC", "hlslcc_cli", "hlslcc/build/hlslcc_cli")
    if not (os.path.isfile(path) and os.access(path, os.X_OK)):
        raise ToolError("The shader translator is not built. Run zsh setup.sh (or converter/helpers/build_hlslcc.sh) "
                        "once.")
    return path


def find_video_shader_override(version, config):
    p = config.get("video_shaders", {}).get(version)
    return Path(p) if p and Path(p).is_file() else None


def _steam_candidate(path, source=None):
    """Turn a Mac steam_api.bundle directory or libsteam_api.dylib file into a candidate dict, or None."""
    p = Path(path)
    if p.is_dir():
        dylib = p / "Contents/MacOS/libsteam_api.dylib"
        if dylib.is_file():
            return {"bundle": p, "dylib": dylib, "source": source or str(p)}
    elif p.is_file():
        return {"bundle": None, "dylib": p, "source": source or str(p)}
    return None


def find_steam_mac_libraries(config=None, steam_dir=None, cache_dir=None):
    """Find local universal/arm64 Mac libsteam_api.dylib candidates in priority order.

    1. $GAMEPORT_STEAM_MAC_DYLIB (if set in the environment, overrides all other locations; empty disables).
    2. `steam_mac_dylib` in local.json (optional override).
    3. package_dir("steam") (or `steam_dir`): extracted `steam_api.bundle` / `libsteam_api.dylib`, or
       cached extraction from its `.unitypackage` files (e.g. `Steamworks.NET_20.2.0.unitypackage`).
    """
    if "GAMEPORT_STEAM_MAC_DYLIB" in os.environ:
        env_val = os.environ["GAMEPORT_STEAM_MAC_DYLIB"].strip()
        if not env_val:
            return []
        cand = _steam_candidate(env_val, source=f"GAMEPORT_STEAM_MAC_DYLIB ({Path(env_val).name})")
        return [cand] if cand else []

    candidates = []
    seen = set()

    def add(cand):
        if cand is None:
            return
        key = str(cand["dylib"].resolve())
        if key not in seen:
            seen.add(key)
            candidates.append(cand)

    if config and config.get("steam_mac_dylib"):
        p = config["steam_mac_dylib"]
        add(_steam_candidate(p, source=f"local.json ({Path(p).name})"))

    base = Path(steam_dir) if steam_dir is not None else package_dir("steam")
    if base.is_dir():
        name = "steamworks-net" if data_dir() else "tools/steamworks-net"
        add(_steam_candidate(base / "steam_api.bundle", source=f"{name}/steam_api.bundle"))
        add(_steam_candidate(base / "libsteam_api.dylib", source=f"{name}/libsteam_api.dylib"))
        for sub in sorted(base.glob("*/steam_api.bundle"), reverse=True):
            if sub.parent.name.startswith("."):
                continue
            add(_steam_candidate(sub, source=f"{sub.parent.name}/steam_api.bundle"))
        extract_root = Path(cache_dir) if cache_dir is not None else base / ".extracted"
        for pkg in sorted(base.glob("*.unitypackage"), reverse=True):
            bundle, dylib = extract_bundle_from_unitypackage(pkg, extract_root / pkg.stem)
            if dylib:
                add({"bundle": bundle, "dylib": dylib, "source": pkg.name, "package": pkg})
    return candidates


def find_fmod_mac_libraries(config=None, fmod_dir=None, cache_dir=None):
    """Find local Mac FMOD for Unity libraries in priority order.

    1. $GAMEPORT_FMOD_MAC_DIR (if set in the environment, overrides all other locations; empty disables).
    2. `fmod_mac_dir` in local.json (optional override).
    3. package_dir("fmod") (or `fmod_dir`).

    Each names an FMOD for Unity .unitypackage, a Mac .bundle (the FMOD bundles next to it are used too), or a folder
    with fmodstudio.bundle, version folders that have one, and .unitypackage files (newest name first). Packages are
    extracted into `cache_dir`, else `.extracted/` in the folder of 3, and reused.

    Returns [{"bundles": {"fmodstudio.bundle": Path, ...}, "version": (2, 2, 35) or None, "source": str}]; only
    packages tell their version.
    """
    base = Path(fmod_dir) if fmod_dir is not None else package_dir("fmod")
    extract_root = Path(cache_dir) if cache_dir is not None else base / ".extracted"
    candidates, seen = [], set()

    def add(bundles, version, source):
        core = next((bundles[name] for name in CORE_BUNDLES if name in bundles), None)
        key = core and bundle_binary(core).resolve()
        if key and key not in seen:
            seen.add(key)
            candidates.append({"bundles": bundles, "version": version, "source": source})

    def add_package(pkg, source):
        cache = pkg.stem
        if pkg.parent.resolve() != base.resolve():  # elsewhere: another package can have the same name
            cache += "-" + hashlib.sha256(str(pkg.resolve()).encode()).hexdigest()[:8]
        add(*extract_bundles_from_unitypackage(pkg, extract_root / cache), source)

    def add_path(path, label):
        p = Path(path).expanduser()
        if p.suffix == ".unitypackage":
            add_package(p, label(p.name))
        elif p.suffix == ".bundle":
            if p.name in (found := bundles_in(p.parent)):
                # the bundle named here comes first, whichever FMOD bundles are next to it
                add({p.name: p} | {n: b for n, b in found.items() if n not in CORE_BUNDLES}, None, label(p.name))
        else:
            add(bundles_in(p), None, label("fmodstudio.bundle"))
            for sub in sorted(p.glob("*/fmodstudio.bundle"), reverse=True):
                if not sub.parent.name.startswith("."):
                    add(bundles_in(sub.parent), None, label(f"{sub.parent.name}/fmodstudio.bundle"))
            for pkg in sorted(p.glob("*.unitypackage"), reverse=True):
                add_package(pkg, label(pkg.name))

    if "GAMEPORT_FMOD_MAC_DIR" in os.environ:
        env_val = os.environ["GAMEPORT_FMOD_MAC_DIR"].strip()
        if env_val:
            add_path(env_val, lambda name: f"GAMEPORT_FMOD_MAC_DIR ({name})")
        return candidates
    if config and config.get("fmod_mac_dir"):
        add_path(config["fmod_mac_dir"], lambda name: f"local.json ({name})")
    add_path(base, lambda name: name)
    return candidates
