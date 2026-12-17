"""Where the converter's own files, its helper programs and its writable data are.

The converter runs from two places with the same layout below converter/:
- a checkout: <repo>/converter/gameport, helper programs built into <repo>/tools/, data in <repo>/tools/;
- the standalone app: GamePorter.app/Contents/Resources/converter/gameport, helper programs in Resources/bin/, the
  lifter's disassembler in Resources/pydeps/. The app is signed and may be read-only, so nothing is written there:
  Game Porter sets $GAMEPORT_DATA_DIR (~/Library/Application Support/Game Porter).

Everything here is looked up when it is called, so a changed environment counts at once.
"""
import os
from pathlib import Path

CONVERTER_ROOT = Path(__file__).resolve().parents[1]
REPO = CONVERTER_ROOT.parent  # a checkout; in the standalone app Contents/Resources, which has no tools/


def data_dir():
    """$GAMEPORT_DATA_DIR (the user's packages, settings and caches), or None: they are in the checkout."""
    value = os.environ.get("GAMEPORT_DATA_DIR", "").strip()
    return Path(value).expanduser().absolute() if value else None


def data_path(name, default):
    """$GAMEPORT_DATA_DIR/name when that is set, else `default`."""
    base = data_dir()
    return base / name if base else Path(default)


def shown(path):
    """A data folder as messages name it: relative to the checkout, else with ~ for the home folder."""
    path = Path(path)
    for base, prefix in ((REPO, ""), (Path.home(), "~/")):
        if path.is_relative_to(base):
            return prefix + path.relative_to(base).as_posix()
    return str(path)


def tool_path(variable, name, in_tools):
    """A helper program's path (str; it may not exist): $variable, else the standalone app's bin/<name>, else
    <repo>/tools/<in_tools>."""
    override = os.environ.get(variable)
    if override:
        return override
    bundled = CONVERTER_ROOT.parent / "bin" / name
    return str(bundled if bundled.is_file() else REPO / "tools" / in_tools)
