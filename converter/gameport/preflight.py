"""Check what a Windows Unity game needs before converting it, and add the packages the user downloads for it.

    python3 -m gameport.preflight <Windows game folder> [--config FILE] [--json]
    python3 -m gameport.preflight --install-package steam|fmod|unity_player <file or folder> [--json]

The check takes a second or two, reads the game and never writes to it. It runs the same Steam and FMOD checks as a
conversion (steam.py, fmod.py), in a temporary folder, so "ready" here means the conversion will use that package.

Exit codes: 0 ready to convert (or package added), 1 something has to be added first or isn't supported, 2 the folder,
the settings file, the package or the arguments can't be used. With --json stdout is exactly one JSON object, for 2
{"ok": false, "error": "<plain text>"}. The check's object (preflight()):

  ok                    nothing blocks the conversion
  can_override          not ok, but convert --allow-missing-packages would go ahead without the parts that block
  game                  {product, company, unity, backend "mono|il2cpp|unknown", architecture|null, packed_data,
                        shader_count|null, video_clips|null}
  requirements          [{id, name, kind "engine|tool|package|plugin",
                        status "ready|missing|unsupported|warning|optional", blocking, overridable, summary,
                        detail|null, version_needed|null, files [Data-relative Windows files],
                        action (status "missing" only, else null) {kind "steam|fmod|unity|tool", label, instructions,
                        url|null, install_dir|null, accept_extensions []}}]        ids are unique within one result
  blockers, missing_packages, unsupported_packages, warnings
                        the summaries of, in this order: what blocks and can't be overridden; packages to add; parts
                        with no Mac version; and the notes that don't block
"""
import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

from . import fmod, il2cpp, steam, steam_interop, tools, unity_players
from .assemble import Template, TemplateError
from .inspect_game import InputError, blockers, inspect
from .report import code_patcher_note, known_plugins, plugin_notes
from .tools import ToolError, find_hlslcc, find_layouts, find_unity, load_config

STEAM_URL = "https://github.com/rlabrecque/Steamworks.NET/releases"
FMOD_URL = "https://www.fmod.com/download"
UNITY_URL = "https://unity.com/download"
USAGE = ("Usage: python3 -m gameport.preflight <Windows game folder> [--config FILE] [--json], or "
         "python3 -m gameport.preflight --install-package steam|fmod|unity_player <file or folder> [--json]")


class MissingPackagesError(ToolError):
    """The game needs packages that the user can add (message is meant for the user)."""


def _need(id, name, kind, status, summary, detail=None, version_needed=None, files=(), action=None):
    return {"id": id, "name": name, "kind": kind, "status": status, "blocking": status in ("missing", "unsupported"),
            "overridable": kind in ("package", "plugin"), "summary": summary, "detail": detail,
            "version_needed": version_needed, "files": list(files), "action": action}


def _action(kind, label, instructions, url=None, install_dir=None, accept_extensions=()):
    return {"kind": kind, "label": label, "instructions": instructions, "url": url,
            "install_dir": str(install_dir) if install_dir else None, "accept_extensions": list(accept_extensions)}


# ---- the check -----------------------------------------------------------------------------------------------------
def preflight(input_path, config=None):
    """Everything a conversion of this game needs (see the module's docstring). Raises InputError when the folder is
    not a complete Windows Unity game."""
    config = config if config is not None else load_config()
    profile = inspect(input_path)
    problems = blockers(profile)
    if problems:  # nothing the user could add would help, so nothing else is looked at
        return result(profile, [_need("engine" if i == 0 else f"engine:{i + 1}", "Game version", "engine",
                                      "unsupported", problem) for i, problem in enumerate(problems)])
    needs, template = check_tools(profile, config)
    with tempfile.TemporaryDirectory() as work:
        packages, _steam, _fmod = check_packages(
            profile, work, lambda: tools.find_steam_mac_libraries(config), lambda: tools.find_fmod_mac_libraries(config),
            template)
    return result(profile, needs + packages)


def result(profile, requirements):
    """The check's answer for a game's requirements."""
    def summaries(want):
        return [r["summary"] for r in requirements if want(r)]
    blocking = [r for r in requirements if r["blocking"]]
    shaders = profile.get("shader_files")
    return {
        "ok": not blocking,
        "can_override": bool(blocking) and all(r["overridable"] for r in blocking),
        "game": {"product": profile["product"], "company": profile["company"], "unity": profile["unity"],
                 "backend": profile["backend"], "architecture": profile.get("architecture"),
                 "packed_data": bool(profile.get("packed_data")),
                 "shader_count": None if shaders is None else sum(shaders.values()),
                 "video_clips": profile.get("video_clips")},
        "requirements": requirements,
        "blockers": summaries(lambda r: r["blocking"] and not r["overridable"]),
        "missing_packages": summaries(lambda r: r["status"] == "missing" and r["overridable"]),
        "unsupported_packages": summaries(lambda r: r["status"] == "unsupported" and r["overridable"]),
        "warnings": summaries(lambda r: r["status"] == "warning"),
    }


def check_tools(profile, config):
    """(requirements, Template or None) for Unity, the shader translator and, for IL2CPP, the code translator.
    Unity's Mac player comes from a Unity install, or is downloaded from Unity when converting (Mac Build Support
    only, no Editor: tools.ensure_unity); this check only asks Unity what that download is."""
    version, backend = profile["unity"], profile["backend"]
    is_il2cpp = backend == "il2cpp"
    support = f"Mac Build Support ({'IL2CPP' if is_il2cpp else 'Mono'})"
    unity = template = None
    status, summary, detail, player_action = "missing", None, None, None
    how = (f"In Unity Hub, go to Installs > Install Editor, choose exactly {version} (older versions are under "
           f"Archive) and tick '{support}'.")
    try:  # a Unity install on this Mac (Unity Hub, local.json, or a player downloaded earlier)
        unity = find_unity(version, config, "IL2CPP" if is_il2cpp else "Mono")
        template = Template(unity, backend)
        layouts = find_layouts(unity, config, log=lambda message: print(message, file=sys.stderr))
        status = "ready"
        if template.player_only:
            summary = f"Unity {version}'s Mac player ({support}) is here (no Unity Editor needed)."
            detail = f"{unity} (player-only; layouts {layouts.origin})"
        else:
            summary, detail = f"Unity {version} with {support} is installed.", str(unity)
    except TemplateError as exc:
        summary, detail = f"Unity {version} is installed, but its {support} is missing.", str(exc)
        how = f"In Unity Hub, go to Installs, open the menu next to {version}, choose Add modules and tick '{support}'."
        template = None
    except ToolError as exc:
        detail = str(exc)
        if unity is None:
            summary = f"This game needs exactly Unity {version} with {support}, which isn't on this Mac."
        else:
            summary = f"The Unity {version} on this Mac is incomplete or can't be read."
            how = f"In Unity Hub, remove Unity {version} and install it again with '{support}'."
    if status == "missing" and tools.downloads_allowed(config):  # else: Mac Build Support from Unity, no Editor
        state, info = tools.plan_unity(version, config, backend)
        if state in ("download", "installed"):
            size = f"{info['size'] / 1e6:,.0f} MB, " if state == "download" and info.get("size") else ""
            status, detail = "ready", (info["url"] if state == "download" else str(info))
            summary = (f"Unity {version}'s Mac player will be downloaded from Unity when you convert ({support}, "
                       f"{size}once for this Unity version). No Unity Editor needed.")
            unity = template = None
            if state == "download":
                player_action = _action(
                    "unity_player", "Use Downloaded Package…",
                    f"Already have {Path(info['url']).name}? Choose it instead of downloading it again. Download… "
                    "gets it with your web browser.", url=info["url"], accept_extensions=["pkg"])
        elif state == "offline":
            status, detail = "warning", f"{info} (before that: {detail})"
            summary = (f"Unity {version}'s Mac player ({support}) will be downloaded when you convert, but Unity "
                       f"can't be reached right now.")
            unity = template = None
            name = f"UnitySetup-Mac-{'IL2CPP' if is_il2cpp else 'Mono'}-Support-for-Editor-{version}.pkg"
            player_action = _action("unity_player", "Use Downloaded Package…",
                                    f"Already have {name}? Choose it instead.", accept_extensions=["pkg"])
    needs = [_need("unity", f"Unity {version} ({support.replace(' (', ' - ').rstrip(')')})", "tool", status, summary,
                   detail, version, action=player_action or (_action("unity", "Install in Unity Hub", how, UNITY_URL)
                                                             if status == "missing" else None))]
    needs.append(_tool("hlslcc", "Shader translator (HLSLcc)", find_hlslcc, "Build Shader Translator"))
    if is_il2cpp:  # the API list comes with the Unity install, or is downloaded when converting (il2cpp_api.py)
        needs.append(_tool("il2cpp_toolchain", "IL2CPP code translator",
                           lambda: il2cpp.find_toolchain(unity, version)
                           if unity and not tools.is_player_only(unity) else il2cpp.find_build_tools(),
                           "Set Up Code Translator"))
    return needs, template


def _tool(id, name, find, label):
    try:
        find()
    except ToolError as exc:
        return _need(id, name, "tool", "missing", f"{name} isn't set up on this Mac.",
                     action=_action("tool", label, str(exc)))
    return _need(id, name, "tool", "ready", f"{name} is ready.")


def check_packages(profile, work_dir, steam_libraries, fmod_libraries, template=None):
    """(requirements, steam.py's result, fmod.py's result) for the game's native plug-ins and code patchers.

    steam_libraries() and fmod_libraries() list the Mac libraries on this Mac. What the packages add to the app is
    prepared in `work_dir`, so a conversion uses the results as they are. Without a `template` (Unity isn't
    installed) the engine's own Managed DLLs are read too, which changes nothing for Steam and FMOD."""
    plugins = profile["native_plugins"]
    needs, handled = [], set()
    steam_result = fmod_result = {"status": "not_used"}
    if steam.has_steam_plugin(plugins):
        need, steam_result = _steam(profile, work_dir, steam_libraries(), template)
        if need:  # none when no code of the game calls Steam: its library is then listed with the rest
            needs.append(need)
            handled.update(need["files"])
    if fmod.has_fmod_plugin(plugins):
        need, fmod_result = _fmod(profile, work_dir, fmod_libraries, template)
        needs.append(need)
        handled.update(need["files"])
    needs += _other_plugins([p for p in plugins if p not in handled])
    patchers = profile.get("code_patchers") or []
    if patchers:
        needs.append(_need("code_patchers", "Harmony / MonoMod", "plugin", "warning", code_patcher_note(patchers)[0],
                           files=patchers))
    return needs, steam_result, fmod_result


def _steam(profile, work_dir, libraries, template):
    data, plugins = Path(profile["data_dir"]), profile["native_plugins"]
    is_il2cpp = profile["backend"] == "il2cpp"
    if is_il2cpp:
        found = steam.prepare_il2cpp_steam(data, plugins, work_dir, libraries, profile["game_assembly"])
    else:
        found = steam.prepare_steam(data, plugins, work_dir, libraries,
                                    excluded_managed=template.player_source if template else None)
    status = found["status"]
    if status == "no_managed_bindings":
        return None, found
    files = [p for p in plugins if Path(p).name.lower() in steam.STEAM_PLUGIN_FILES]
    need = {"id": "steam", "name": "Steamworks.NET", "kind": "package", "files": files}
    if status == "installed":
        count = found["checked_symbols"]
        return _need(**need, status="ready", summary="The Mac Steam library fits this game.",
                     detail=f"{count}/{count} symbols; {found['source']}"), found
    if status == "unreadable_bindings":
        return _need(**need, status="unsupported", summary="Steam can't be set up for this Mac: the game's Steam code "
                     f"({', '.join(found['unreadable'])}) is damaged or can't be read.", detail=_errors(found)), found

    release = next(filter(None, (steam.steamworks_net_release(data / p) for p in files)), None)
    source = found.get("source") or ""
    if status != "no_interop_source" and release and release in source:
        release = None  # the release made for this game's Steam version is the one that doesn't fit
    if release:
        need["name"] = f"Steamworks.NET {release}"
        get = f"Download Steamworks.NET_{release}.unitypackage (listed under release {release}, Assets)"
    else:
        get = ("Download a" + ("nother" if source else "") + " Steamworks.NET .unitypackage (under a release's Assets; "
               "the game needs one from about when it was made)")
    missing = found.get("missing_symbols", 0)
    summary = {
        "no_mac_library": "This game uses Steam, and there is no Mac Steam library on this Mac yet.",
        "version_mismatch": f"The Mac Steam library on this Mac ({source}) is from another Steam version: it lacks "
                            f"{missing} function{'' if missing == 1 else 's'} this game uses.",
        "incompatible_arch": f"The Mac Steam library on this Mac ({source}) has no Apple Silicon (arm64) code.",
        "no_interop_source": f"The Mac Steam library on this Mac ({source}) can't be used for this game without its "
                             "Steamworks.NET package.",
    }[status]
    only = " It has to be the .unitypackage: an IL2CPP game also needs the C# code in it." if is_il2cpp else ""
    detail = found.get("reason") or f"The game needs {found.get('required_symbols', 0)} Steam functions" + _sample(found)
    return _need(**need, status="missing", summary=summary, detail=detail, version_needed=release, action=_action(
        "steam", "Add Steamworks.NET Package…", f"{get} from the Steamworks.NET releases page, then add it here or put "
        f"it in {tools.package_dir('steam')}.{only}", STEAM_URL, tools.package_dir("steam"),
        ("unitypackage", "bundle", "dylib"))), found


def _fmod(profile, work_dir, libraries, template):
    data, plugins = Path(profile["data_dir"]), profile["native_plugins"]
    core = [p for p in plugins if Path(p).name.lower() in fmod.FMOD_CORE_PLUGIN_FILES]
    files = [p for p in plugins if Path(p).name.lower() in fmod.FMOD_PLUGIN_FILES]  # with the add-ons FMOD ships
    need = {"id": "fmod", "name": "FMOD for Unity", "kind": "package", "files": files}
    if profile["backend"] == "il2cpp":
        version = fmod.format_version(next(filter(None, (fmod.read_pe_fmod_version(data / p) for p in core)), None))
        names = ", ".join(sorted({Path(p).name for p in core}, key=str.lower))
        return _need(**need, status="unsupported", summary=f"FMOD sound ({names}) is not supported for IL2CPP games yet.",
                     detail=f"The game uses FMOD {version}." if version else None,
                     version_needed=version), {"status": "il2cpp_unsupported"}
    found = fmod.prepare_fmod(data, plugins, work_dir, libraries(),
                              excluded_managed=template.player_source if template else None)
    status, version = found["status"], found.get("game_version")
    minor = version.rpartition(".")[0] if version else None  # its first two numbers: what has to match
    if minor:
        need["name"] = f"FMOD for Unity {minor}"
    if status == "installed":
        need["files"] = found["replaced_plugins"]
        count, mac = found["checked_symbols"], found.get("mac_version")
        return _need(**need, status="ready", summary="The Mac FMOD sound library fits this game.",
                     detail=f"{count}/{count} symbols; " + (f"FMOD {mac}" if mac else found["source"])
                     + (f" for {version}" if version else "")), found
    if status == "unreadable_bindings":
        return _need(**need, status="unsupported", summary="FMOD sound can't be set up for this Mac: the game's FMOD "
                     f"code ({', '.join(found['unreadable'])}) is damaged or can't be read.",
                     detail=_errors(found)), found
    mac = found.get("mac_version") or ""
    summary = {
        "no_mac_library": f"This game's sound uses FMOD{' ' + version if version else ''}, and there is no Mac FMOD "
                          "library on this Mac yet.",
        "version_mismatch": f"The Mac FMOD library on this Mac doesn't fit this game: {found.get('reason')}.",
        "incompatible_arch": f"The Mac FMOD library on this Mac ({found.get('source')}) has no Apple Silicon (arm64) "
                             "code.",
    }[status]
    if minor and mac.startswith(minor + "."):  # the right first two numbers: only another patch can help
        which = f" {minor}.x, newer than {mac}"
    else:
        which = f" {minor}.x (best {version} or newer; the first two numbers must match)" if minor else ""
    get = (f"Download FMOD for Unity{which}, the .unitypackage, from fmod.com (free account needed), then add it here or "
           f"put it in {tools.package_dir('fmod')}.")
    return _need(**need, status="missing", summary=summary, version_needed=version,
                 detail=f"The game needs {found.get('required_symbols', 0)} FMOD functions" + _sample(found),
                 action=_action("fmod", "Add FMOD Package…", get, FMOD_URL, tools.package_dir("fmod"),
                                ("unitypackage", "bundle"))), found


def _errors(found):
    return "; ".join(f"{name}: {why}" for name, why in found["errors"].items())


def _sample(found):
    """"; 3 are missing: A, B, …" for a library that lacks functions."""
    missing, sample = found.get("missing_symbols", 0), found.get("sample_missing") or []
    if not missing:
        return ""
    return f"; {missing} {'is' if missing == 1 else 'are'} missing: " + ", ".join(sample) + (
        ", …" if missing > len(sample) else "")


def _other_plugins(plugins):
    """The native plug-ins that get no Mac version, one requirement per known product or unknown file name."""
    known, unknown = known_plugins(plugins)
    needs = [_need(_plugin_id(files[0]), f"{entry.name} ({_names(files)})", "plugin", entry.status,
                   plugin_notes(files)[0], files=files) for entry, files in known]
    by_stem = {}  # the same file can be there for x86_64 and ARM64
    for p in unknown:
        by_stem.setdefault(_plugin_id(p), []).append(p)
    return needs + [
        _need(id, Path(files[0]).name, "plugin", "warning",
              f"{Path(files[0]).name} is an unknown Windows-only plug-in with no Mac replacement. Features that need it "
              "won't work, though the game may still run.", files=files) for id, files in by_stem.items()]


def _plugin_id(path):
    return f"plugin:{Path(path).stem.lower()}"


def _names(files):
    names = list(dict.fromkeys(Path(p).name for p in files))
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def explain_missing(checked):
    """What to get for a check that found packages to add: the message of MissingPackagesError."""
    missing = [r for r in checked["requirements"] if r["status"] == "missing"]
    lines = ["This game needs " + ("a package that isn't" if len(missing) == 1 else "packages that aren't")
             + f" on this Mac yet: {', '.join(r['name'] for r in missing)}."]
    lines += [f"- {r['summary']} {r['action']['instructions']} ({r['action']['url']})" for r in missing]
    lines += [f"- Has no Mac version: {r['summary']}" for r in checked["requirements"] if r["status"] == "unsupported"]
    return "\n".join(lines + ["To convert without " + ("it" if len(lines) == 2 else "them")
                              + " anyway, add --allow-missing-packages."])


# ---- adding a package ----------------------------------------------------------------------------------------------
def install_package(kind, src_path, dest_dir=None):
    """Copy a downloaded Mac package ("steam" or "fmod") to where conversions look for it, after checking that it is
    one and has Apple Silicon code. A copy of the same name is replaced. Raises ValueError (a message for the user),
    with nothing written, for anything else."""
    if kind not in ("steam", "fmod", "unity_player"):
        raise ValueError(f"Unknown kind of package: {kind} (it is steam, fmod or unity_player).")
    src = Path(src_path).expanduser().absolute()
    if not src.exists():
        raise ValueError(f"{src} doesn't exist.")
    if kind == "unity_player":
        return install_unity_player(src)
    dest = Path(dest_dir) if dest_dir is not None else tools.package_dir(kind)
    with tempfile.TemporaryDirectory() as tmp:
        name, version = (_steam_package if kind == "steam" else _fmod_package)(src, Path(tmp) / "package")
    if name.endswith(".unitypackage"):  # what was extracted from an earlier package of this name
        shutil.rmtree(dest / ".extracted" / Path(name).stem, ignore_errors=True)
    return {"ok": True, "kind": kind, "installed_to": str(_copy_in(src, dest, name)), "version": version,
            "source": name}


def install_unity_player(src):
    """Add the Mac player from a Mac Build Support .pkg the user downloaded (instead of the conversion downloading
    it): checked against Unity's size and MD5 when Unity can be asked, then expanded into the players folder like a
    download (unity_players.add_package). The .pkg itself is only read."""
    version, backend = unity_players.package_info(src)
    try:
        record = unity_players.release(version, tools.downloader(60))
    except unity_players.PlayerError:
        record = None  # offline: the package's own contents are still checked (it must have the arm64 player)
    try:
        target = unity_players.add_package(src, version, backend, record=record)
    except unity_players.PlayerError as exc:
        raise ValueError(str(exc))
    return {"ok": True, "kind": "unity_player", "installed_to": str(target), "version": version, "source": src.name,
            "checked_with_unity": record is not None}


def _steam_package(src, tmp):
    """(file name to install it under, version or None) for a usable Mac Steam library or package."""
    if _is_unitypackage(src):
        _bundle, dylib = steam.extract_bundle_from_unitypackage(src, tmp)
        if not dylib:
            raise ValueError(f"{src.name} has no Mac Steam library (steam_api.bundle) in it. It isn't a Steamworks.NET "
                             "package, or the download is damaged.")
        name = f"{src.stem}.unitypackage"
    elif src.suffix.lower() == ".bundle" and (src / "Contents/MacOS/libsteam_api.dylib").is_file():
        name, dylib = "steam_api.bundle", src / "Contents/MacOS/libsteam_api.dylib"
    elif src.suffix.lower() == ".dylib" and src.is_file():
        name, dylib = "libsteam_api.dylib", src
    else:
        raise ValueError(f"{src.name} isn't a Steam package. Choose a Steamworks.NET .unitypackage, a Mac "
                         "steam_api.bundle or a libsteam_api.dylib.")
    _check_library(src, dylib, "SteamAPI_", "Steam")
    return name, _steamworks_net_version(src) if name.endswith(".unitypackage") else None


def _fmod_package(src, tmp):
    version = None
    if _is_unitypackage(src):
        bundles, version = fmod.extract_bundles_from_unitypackage(src, tmp)
        core = [bundles[n] for n in fmod.CORE_BUNDLES if n in bundles]
        if not core:
            raise ValueError(f"{src.name} has no Mac FMOD library (fmodstudio.bundle) in it. It isn't an FMOD for Unity "
                             "package, or the download is damaged.")
        name = f"{src.stem}.unitypackage"
    else:
        name = fmod.BUNDLE_NAMES.get(src.name.lower())
        if name not in fmod.CORE_BUNDLES or not fmod.bundle_binary(src):
            raise ValueError(f"{src.name} isn't an FMOD package. Choose an FMOD for Unity .unitypackage or a Mac "
                             "fmodstudio.bundle.")
        core = [src]
    # the best library is the one conversions take first
    _check_library(src, fmod.bundle_binary(core[0]), "FMOD", "FMOD")
    return name, fmod.format_version(version)


def _is_unitypackage(path):
    return path.suffix.lower() == ".unitypackage" and path.is_file()


def _check_library(src, binary, prefix, what):
    exported = steam.dylib_exports(binary)
    if exported is None:
        raise ValueError(f"The {what} library in {src.name} has no Apple Silicon (arm64) code, or isn't a Mac library.")
    if not any(name.startswith(prefix) for name in exported):
        raise ValueError(f"The library in {src.name} isn't {what}'s: it has none of {what}'s functions.")


def _steamworks_net_version(package):
    """The release a Steamworks.NET package says it is, else the one in its file name, else None."""
    try:
        source = steam_interop.read_package_sources(package).get("Version.cs", "")
    except steam_interop.InteropError:
        source = ""
    found = re.search(r'SteamworksNETVersion\s*=\s*"([^"]+)"', source) or re.search(r"_(\d+(?:\.\d+)+)", package.name)
    return found.group(1) if found else None


def _copy_in(src, dest, name):
    """Copy src to dest/name by way of a hidden folder in dest, so a copy that fails leaves the old one as it was."""
    dst = dest / name
    if src.resolve() == dst.resolve():
        return dst
    dest.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".adding-", dir=dest))
    try:
        new, old = tmp / "new", tmp / "old"
        if src.is_dir():
            shutil.copytree(src, new, symlinks=True)
        else:
            shutil.copy2(src, new)
        if os.path.lexists(dst):
            dst.rename(old)
        try:
            new.rename(dst)
        except OSError:
            if os.path.lexists(old):
                old.rename(dst)
            raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return dst


# ---- command line --------------------------------------------------------------------------------------------------
GROUPS = (("Ready", ("ready",)), ("Action needed (download or set up)", ("missing",)),
          ("Unsupported", ("unsupported",)), ("Warnings", ("warning",)), ("Not needed on a Mac", ("optional",)))


def checklist(checked):
    """The check's answer as lines of text."""
    game = checked["game"]
    lines = [f"{game['product']} by {game['company']}: Unity {game['unity']}, {game['backend']}"]
    for title, statuses in GROUPS:
        needs = [r for r in checked["requirements"] if r["status"] in statuses]
        if needs:
            lines += ["", title]
        for r in needs:
            if r["status"] == "ready":
                lines.append(f"  - {r['name']}" + (f" ({r['detail']})" if r["detail"] else ""))
            elif r["blocking"]:
                lines += [f"  - {r['name']}", f"      {r['summary']}"]
            else:  # the sentence names the file
                lines.append(f"  - {r['summary']}")
            action = r["action"]
            if action:
                lines.append(f"      {action['instructions']}")
                if action["url"]:
                    lines.append(f"      {action['url']}")
                if action["kind"] in ("steam", "fmod"):
                    lines.append(f"      To add it: python3 -m gameport.preflight --install-package {action['kind']} "
                                 "<downloaded file>")
    lines.append("")
    if checked["ok"]:
        lines.append("Ready to convert.")
    elif checked["can_override"]:
        lines.append("Not ready to convert. To convert without the parts above anyway, use gameport.convert with "
                     "--allow-missing-packages.")
    elif checked["requirements"][0]["kind"] == "engine":
        lines.append("This game can't be converted yet.")
    else:
        lines.append("Not ready to convert: do the steps above first.")
    return lines


def _read_config(path):
    """load_config(), but a settings file that was asked for has to exist."""
    if path and not Path(path).is_file():
        raise ValueError(f"The settings file {path} doesn't exist.")
    try:
        config = load_config(path)
    except (OSError, ValueError) as exc:
        raise ValueError(f"The settings file {path or tools.local_config()} could not be read: {exc}") from exc
    if not isinstance(config, dict):
        raise ValueError(f"The settings file {path or tools.local_config()} must hold a JSON object.")
    return config


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(f"{message[0].upper()}{message[1:]}. {USAGE}")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    as_json = "--json" in argv
    try:
        ap = _Parser(prog="python3 -m gameport.preflight", allow_abbrev=False,
                     description="Check what a Windows Unity game needs before converting it.")
        ap.add_argument("input", nargs="?", help="the Windows game folder")
        ap.add_argument("--config")
        ap.add_argument("--json", action="store_true", help="print one JSON object")
        ap.add_argument("--install-package", nargs=2, metavar=("steam|fmod|unity_player", "PATH"),
                        help="add a downloaded Steamworks.NET or FMOD for Unity package")
        args = ap.parse_args(argv)
        if bool(args.input) == bool(args.install_package):
            ap.error("give a game folder, or --install-package with a package")
        if args.install_package:
            answer = install_package(*args.install_package)
            lines = [f"Added {answer['source']}" + (f" (version {answer['version']})" if answer["version"] else "")
                     + f" to {Path(answer['installed_to']).parent}"]
        else:
            answer = preflight(args.input, _read_config(args.config))
            lines = checklist(answer)
    except Exception as exc:  # whatever is wrong, the app reading the JSON gets an answer
        if not isinstance(exc, (InputError, ValueError, OSError)):
            traceback.print_exc(file=sys.stderr)
        error = str(exc) or type(exc).__name__
        print(json.dumps({"ok": False, "error": error}) if as_json else error, file=sys.stdout if as_json else sys.stderr)
        return 2
    print(json.dumps(answer, indent=1) if as_json else "\n".join(lines))
    return 0 if answer["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
