"""il2cpp-api-functions.h for an IL2CPP game without the Unity Editor.

The IL2CPP translation (il2cpp.build, pehost/tools/gen_api.py) needs the list of il2cpp_* API functions with their
return type and parameter count. Unity ships it only with the Editor (Resources/Scripting/il2cpp/libil2cpp/ in
6000.3+), not with Mac Build Support. Without an Editor it comes from Il2CppVersions
(github.com/nneonneo/Il2CppVersions, api/<version>.h: the same DO_API lines, collected for about 1,500 Unity
versions), downloaded once per Unity version into data_path("il2cpp-api") and never shipped with the converter.

When the game's exact version isn't there (it lags new releases), the newest earlier release of the same
major.minor is used: the API changes rarely within one. Either way the header must declare every il2cpp_* function
the game's GameAssembly.dll exports, since the Mac player calls only those and each must exist in the translated
GameAssembly.dylib; a header that misses one is not used.
"""
import json
import re
from pathlib import Path

from .paths import REPO, data_path

RAW = "https://raw.githubusercontent.com/nneonneo/Il2CppVersions/master/api/{version}.h"
TREE = "https://api.github.com/repos/nneonneo/Il2CppVersions/git/trees/master?recursive=1"
VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)([abfpx])(\d+)")
STAGE = {"a": 0, "b": 1, "x": 1, "f": 2, "p": 3}
DO_API = re.compile(r"^\s*DO_API(?:_NO_RETURN)?\(\s*[^,]+,\s*(il2cpp_\w+)\s*,", re.M)


class ApiError(Exception):
    """No usable il2cpp-api-functions.h (message is meant for the user)."""


def version_key(version):
    m = VERSION.fullmatch(str(version))
    if not m:
        return None
    a, b, c, stage, n = m.groups()
    return int(a), int(b), int(c), STAGE[stage], int(n)


def declared(header_text):
    """The il2cpp_* function names a header declares."""
    return set(DO_API.findall(header_text))


def missing_from(header_text, exports):
    """The game's il2cpp_* exports the header doesn't declare (sorted)."""
    return sorted(n for n in exports if n.startswith("il2cpp_") and n not in declared(header_text))


def candidates(version, available):
    """`version` first, then the earlier releases of its major.minor in `available`, newest first."""
    key = version_key(version)
    if key is None:
        raise ApiError(f"{version!r} doesn't look like a Unity version.")
    same = [v for v in available if (k := version_key(v)) and k[:2] == key[:2] and k < key]
    return [version] + sorted(same, key=version_key, reverse=True)


GUESSES = 24  # earlier releases tried one by one when Il2CppVersions' list of versions can't be had


def guesses(version):
    """Earlier releases of `version`'s major.minor, newest first, for when the list of versions can't be had:
    <major>.<minor>.<patch>f2 and f1 for each earlier patch number (the usual final releases)."""
    a, b, c, _, _ = version_key(version)
    return [f"{a}.{b}.{p}f{n}" for p in range(c - 1, -1, -1) for n in (2, 1)]


def listed_versions(tree_json):
    """The versions Il2CppVersions has (api/<version>.h) from its git tree listing."""
    paths = (e.get("path", "") for e in json.loads(tree_json).get("tree", []))
    return sorted({p[4:-2] for p in paths if p.startswith("api/") and p.endswith(".h") and version_key(p[4:-2])},
                  key=version_key)


def find_header(version, game_exports, fetch, log=print, folder=None):
    """(path, source version) of an il2cpp-api-functions.h for Unity `version` that declares every il2cpp_* name in
    `game_exports`. fetch(url, dst) downloads or raises OSError (with "404" in it when the file isn't there)."""
    folder = Path(folder) if folder else data_path("il2cpp-api", REPO / "tools" / "il2cpp-api")
    folder.mkdir(parents=True, exist_ok=True)
    tried, available = [], None
    order = candidates(version, [])  # the exact version first (and a check that it is a version); the list of
                                     # Il2CppVersions' other versions is only fetched when it is needed
    while order:
        candidate = order.pop(0)
        path = folder / f"{candidate}.h"
        if not path.is_file():
            part = folder / f".{candidate}.h.part"
            try:
                fetch(RAW.format(version=candidate), part)
                text = part.read_text(errors="replace")
                if not declared(text):
                    raise OSError("not an il2cpp-api-functions.h")
                part.replace(path)
            except OSError as exc:
                if part.exists():
                    part.unlink()
                if "404" not in str(exc) and "not an il2cpp" not in str(exc):
                    raise ApiError(f"Couldn't download the IL2CPP API list for Unity {candidate} ({exc}). Check the "
                                   f"internet connection and try again.")
                tried.append(f"{candidate}: not in Il2CppVersions")
                path = None
        if path is not None:
            gaps = missing_from(path.read_text(errors="replace"), game_exports)
            if not gaps:
                if candidate != version:
                    log(f"Using the IL2CPP API list of Unity {candidate} for {version} (same functions as the game)")
                return path, candidate
            tried.append(f"{candidate}: lacks {', '.join(gaps[:5])}{' …' if len(gaps) > 5 else ''}")
        if available is None:
            available = _available(folder, fetch)
            order = [v for v in (candidates(version, available)[1:] if available else guesses(version))
                     if v != candidate][:GUESSES if not available else 8]
    shown = "; ".join(tried[:4]) + (f"; and {len(tried) - 4} more" if len(tried) > 4 else "")
    raise ApiError(f"No IL2CPP API list matches this game's Unity {version}: " + shown +
                   ". Install Unity " + version + " with Mac Build Support (IL2CPP) in Unity Hub instead.")


def _available(folder, fetch):
    listing = folder / "versions.json"
    try:
        fetch(TREE, listing)
        return listed_versions(listing.read_text())
    except (OSError, ValueError):
        return []
