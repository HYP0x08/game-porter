"""Unity's Mac players without the Unity Editor: Mac Build Support downloaded from Unity, once per Unity version.

The converter needs the Mac player of the game's exact Unity version. Unity Hub installs it only together with an
Editor (several GB); the Mac Build Support package alone has everything the player side needs (the arm64 player
templates, the engine's managed DLLs, the Cocoa entry point). So for a version with no Unity install on this Mac:

1. Unity's public Release API (services.api.unity.com/unity/editor/release/v1/releases?version=...) gives the
   version's changeset and its modules: "mac-il2cpp" is listed with the Mac Editor, "mac-mono" (built into the Mac
   Editor) with the Linux Editor; both are .pkg files with an MD5 ("integrity": "md5-<base64>").
2. The .pkg is downloaded from download.unity3d.com, checked against that MD5 and expanded with pkgutil (nothing is
   installed); its payload is Unity.app/Contents/PlaybackEngines/MacStandaloneSupport.
3. It is kept in data_path("unity-players")/<version>/MacStandaloneSupport. A game with the other scripting backend
   adds its module to the same folder (the shared files are the same). tools.unity_installs then offers it as a
   player-only install (tools.player_only_install); the object layouts come from TypeTreeDumps and, for IL2CPP,
   the API list from Il2CppVersions (il2cpp_api.py).

Nothing from Unity is shipped with the converter: it is downloaded on the user's Mac, from Unity, as Unity Hub does.
"""
import base64
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .paths import REPO, data_path

RELEASE_API = "https://services.api.unity.com/unity/editor/release/v1/releases?version={version}&limit=1"
MODULES = {"mono": "mac-mono", "il2cpp": "mac-il2cpp"}
VARIATION = {"mono": "macos_arm64*_mono", "il2cpp": "macos_arm64*_il2cpp"}  # what a module adds, arm64 player
SUPPORT = "MacStandaloneSupport"


class PlayerError(Exception):
    """The Mac player can't be downloaded (message is meant for the user)."""


def root():
    return data_path("unity-players", REPO / "tools" / "unity-players")


def support_dir(version):
    return root() / version / SUPPORT


def has_backend(version, backend):
    variations = support_dir(version) / "Variations"
    return variations.is_dir() and any(p.is_dir() for p in variations.glob(VARIATION[backend]))


def cached_versions():
    """{version: MacStandaloneSupport folder} of the downloaded players."""
    base = root()
    if not base.is_dir():
        return {}
    return {d.name: d / SUPPORT for d in sorted(base.iterdir()) if (d / SUPPORT / "Variations").is_dir()}


def changeset(version):
    """The changeset of a downloaded version (from its release.json), or None."""
    try:
        return json.loads((root() / version / "release.json").read_text())["results"][0].get("shortRevision")
    except (OSError, ValueError, KeyError, IndexError):
        return None


def release(version, fetch):
    """Unity's release record for `version` (cached in <version>/release.json)."""
    folder = root() / version
    folder.mkdir(parents=True, exist_ok=True)
    cached = folder / "release.json"
    if not cached.is_file():
        part = folder / ".release.json.part"
        try:
            fetch(RELEASE_API.format(version=version), part)
            data = json.loads(part.read_text())
        except (OSError, ValueError) as exc:
            part.unlink(missing_ok=True)
            raise PlayerError(f"Couldn't ask Unity about version {version} ({exc}). Check the internet connection "
                              "and try again.")
        if not data.get("results"):
            part.unlink(missing_ok=True)
            raise PlayerError(f"Unity doesn't list a version {version}.")
        part.replace(cached)
    return json.loads(cached.read_text())["results"][0]


def module(record, backend):
    """{"url", "size", "md5"} of the Mac Build Support .pkg for `backend` in a release record."""
    want = MODULES[backend]
    for download in sorted(record.get("downloads", []), key=lambda d: d.get("platform") != "MAC_OS"):
        for m in download.get("modules", []):
            if m.get("id") == want and m.get("type") == "PKG" and m.get("url"):
                md5 = (m.get("integrity") or "")
                return {"url": m["url"], "size": (m.get("downloadSize") or {}).get("value"),
                        "md5": md5[4:] if md5.startswith("md5-") else None,
                        "installed_size": (m.get("installedSize") or {}).get("value")}
    raise PlayerError(f"Unity {record.get('version')} has no Mac Build Support ({backend.upper() if backend == 'il2cpp' else 'Mono'}) "
                      "package to download.")


def plan(version, backend, fetch):
    """What ensure() would download: {"url", "size", "md5", "installed_size"}, or None when it is already here."""
    if has_backend(version, backend):
        return None
    return module(release(version, fetch), backend)


def _md5_b64(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return base64.b64encode(h.digest()).decode()


def _expand(pkg, dst):
    """pkgutil --expand-full (macOS): the package's files, nothing installed."""
    done = subprocess.run(["pkgutil", "--expand-full", str(pkg), str(dst)], capture_output=True, text=True)
    if done.returncode:
        raise PlayerError(f"Couldn't unpack {Path(pkg).name}: {(done.stderr or done.stdout).strip()[-300:]}")


def _payload(expanded):
    for candidate in [expanded, *sorted(Path(expanded).glob("*.pkg.tmp/Payload")), *sorted(Path(expanded).glob("*/Payload"))]:
        if (candidate / "Variations").is_dir():
            return candidate
    raise PlayerError("The downloaded Mac Build Support package has no player in it.")


PACKAGE_NAME = re.compile(r"UnitySetup-Mac-(Mono|IL2CPP)-Support-for-Editor-(\d+\.\d+\.\d+[abfpx]\d+)\.pkg")


def package_info(path):
    """(version, backend) of a Mac Build Support package, from Unity's file name for it; ValueError otherwise."""
    m = PACKAGE_NAME.fullmatch(Path(path).name)
    if not m:
        raise ValueError(f"{Path(path).name} isn't a Mac Build Support package: choose the "
                         "UnitySetup-Mac-Mono-Support-for-Editor-<version>.pkg or "
                         "UnitySetup-Mac-IL2CPP-Support-for-Editor-<version>.pkg file Unity's download page gives.")
    return m.group(2), m.group(1).lower()


def add_package(pkg, version, backend, record=None, expand=None):
    """Put the Mac player from a Mac Build Support .pkg (downloaded here or by the user) into the cache and return
    the MacStandaloneSupport folder. With Unity's release `record`, the file must have the size and MD5 Unity gives
    for it. The .pkg itself is only read."""
    pkg = Path(pkg)
    m = module(record, backend) if record else None
    if m and m.get("size") and pkg.stat().st_size != m["size"]:
        raise PlayerError(f"{pkg.name} isn't the whole of Unity {version}'s package ({pkg.stat().st_size:,} of "
                          f"{m['size']:,} bytes). Download it again.")
    if m and m.get("md5") and _md5_b64(pkg) != m["md5"]:
        raise PlayerError(f"{pkg.name} doesn't match Unity's checksum for Unity {version}. Download it again.")
    folder = root() / version
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".expand-", dir=folder) as tmp:
        expanded = Path(tmp) / "expanded"
        (expand or _expand)(pkg, expanded)
        payload = _payload(expanded)
        target = support_dir(version)
        if not target.exists():
            payload.rename(target)
        else:  # the other backend's module is here already: add this one's files (the shared ones are the same)
            shutil.copytree(payload, target, dirs_exist_ok=True, symlinks=True)
    if not has_backend(version, backend):
        raise PlayerError(f"{pkg.name} has no arm64 {backend} player for Unity {version}.")
    return target


def ensure(version, backend, fetch, log=print, expand=None):
    """The MacStandaloneSupport folder with `backend`'s arm64 player for Unity `version`, downloaded if needed."""
    if has_backend(version, backend):
        return support_dir(version)
    record = release(version, fetch)
    m = module(record, backend)
    folder = root() / version
    size = f" ({m['size'] / 1e6:,.0f} MB)" if m.get("size") else ""
    log(f"Downloading Unity {version}'s Mac player, Mac Build Support ({'IL2CPP' if backend == 'il2cpp' else 'Mono'})"
        f"{size}, once for this Unity version")
    with tempfile.TemporaryDirectory(prefix=".download-", dir=folder) as tmp:
        pkg = Path(tmp) / Path(m["url"]).name
        try:
            fetch(m["url"], pkg)
        except OSError as exc:
            raise PlayerError(f"Couldn't download Unity {version}'s Mac player ({exc}). If it downloads in a web "
                              f"browser ({m['url']}), choose that file with Use Downloaded Package.")
        if m.get("size") and pkg.stat().st_size != m["size"]:
            raise PlayerError(f"The download of Unity {version}'s Mac player is incomplete "
                              f"({pkg.stat().st_size:,} of {m['size']:,} bytes). Try again.")
        if m.get("md5") and _md5_b64(pkg) != m["md5"]:
            raise PlayerError(f"The download of Unity {version}'s Mac player doesn't match Unity's checksum. Try again.")
        return add_package(pkg, version, backend, expand=expand)
