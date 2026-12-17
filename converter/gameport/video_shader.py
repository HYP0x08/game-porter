"""Make the Mac video shader: Hidden/VideoDecodeOSX, which games with built-in videos need and a Windows
build doesn't contain, not even as code to translate.

The user's own Unity Editor runs once per Unity version, headless, on a copy of converter/video-shader-project/ and
makes a throwaway "helper build": a tiny Mac player. Its unity_builtin_extra, which holds the compiled shader, is kept
in <cache>/<version>/ (cache_dir()) with info.json and Unity's build.log. The converter copies the one shader out of
it into each game.

Only the work folder this module creates (tempfile.mkdtemp inside <cache>/<version>/) is ever removed, and a cached
file is replaced only by a complete, checked one. Unity runs in its own process group; on a timeout or a cancel
(KeyboardInterrupt) the whole group is stopped.
"""
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .paths import CONVERTER_ROOT, REPO, data_path
from .validate import stop

TEMPLATE = CONVERTER_ROOT / "video-shader-project"
MAC_VIDEO_SHADER = "Hidden/VideoDecodeOSX"
BUILTIN_EXTRA = "unity_builtin_extra"
METHOD = "GamePorterVideoShader.Build"
MARKER = re.compile(r"GAMEPORTER VIDEO SHADER: (ok|failed\b.*?)\s*$", re.M)  # the one line GamePorterVideoShader.cs prints
VERSION = re.compile(r"[0-9][0-9A-Za-z.]*")  # e.g. 6000.0.61f1; never a path
POLL, PROGRESS_EVERY = 1.0, 10

# Why a Unity run failed, from its log. Checked in this order; the first match decides.
CAUSES = (
    ("busy", re.compile(r"another Unity instance is running|Multiple Unity instances cannot open the same project",
                        re.I)),
    ("readonly", re.compile(r"Project folder or disk is read only|Read-only file system", re.I)),
    ("script", re.compile(r"error CS\d{4}|Scripts have compiler errors|executeMethod (class|method) .* could not be "
                          r"found", re.I)),
    ("no_mac", re.compile(r"build target (was |is )?(unsupported|not supported)|unsupported build target|"
                          r"unknown build target|Switching to \S+ is disabled|"
                          r"target platform .{0,40}not (installed|supported)", re.I)),
    ("license", re.compile(r"No valid Unity Editor license|License is not active|No ULF license|"
                           r"activate/update license|not been activated|licen[cs]e (has )?expired|"
                           r"(invalid|missing) licen[cs]e|no valid entitlement", re.I)),
)
# Weaker license hints, used only when Unity stopped before the helper script ran (normal runs also log Licensing).
LICENSE_HINT = re.compile(r"Licens\w*.*(error|fail|denied|invalid|expired|not active|no valid|unavailable)", re.I)

MESSAGES = {
    "busy": "Unity {v} couldn't open the converter's small helper project because another copy of Unity is using it. "
            "Close the other Unity windows, then convert again.",
    "readonly": "Unity {v} couldn't write to the converter's tools folder ({cache}). Make sure that folder can be "
                "written to (it can't when the converter itself runs in a sandbox), then convert again.",
    "script": "Unity {v} couldn't run the converter's setup script for the small Mac app (it doesn't work with this "
              "Unity version). This is a problem in the converter, not in your setup.",
    "no_mac": "Unity {v} can't make Mac apps because its Mac Build Support (Mono) isn't installed. Add it to Unity {v} "
              "in Unity Hub, then convert again.",
    "license": "Unity {v} couldn't start because it has no active license. Open Unity Hub, sign in, then convert "
               "again.",
}


class VideoShaderError(Exception):
    """The Mac video shader couldn't be made. The message is for the user; .detail has the technical part (Unity's log)."""

    def __init__(self, message, detail=""):
        super().__init__(message)
        self.detail = detail


def cache_dir():
    """Where made video shaders are kept: $GAMEPORT_VIDEO_SHADER_CACHE, else $GAMEPORT_DATA_DIR/video-shaders, else
    <repo>/tools/video-shaders (git-ignored)."""
    return Path(os.environ.get("GAMEPORT_VIDEO_SHADER_CACHE")
                or data_path("video-shaders", REPO / "tools" / "video-shaders")).expanduser().absolute()


def cached_video_shader(version):
    """The cached file with the Mac video shader for this Unity version, or None."""
    if not VERSION.fullmatch(str(version)):
        return None
    path = cache_dir() / version / BUILTIN_EXTRA
    return path if path.is_file() else None


def unity_command(unity, project, log_file):
    """Unity's command line for the helper build (the output path comes in as GAMEPORT_VIDEO_SHADER_OUTPUT)."""
    return [str(unity), "-batchmode", "-nographics", "-quit", "-projectPath", str(project), "-executeMethod", METHOD,
            "-logFile", str(log_file), "-buildTarget", "OSXUniversal"]


def build_video_shader(version, unity_contents, contains_shader, log=print, progress=None, timeout=1200):
    """Make the helper build with this Unity install (its Unity.app/Contents folder) and cache it; returns the cached file.
    contains_shader(path) -> bool decides whether a built unity_builtin_extra has MAC_VIDEO_SHADER. progress(seconds)
    is called about every 10 s while Unity runs. Raises VideoShaderError, or KeyboardInterrupt after stopping Unity."""
    if not VERSION.fullmatch(str(version)):
        raise VideoShaderError(f"Can't prepare the Mac video effect: {version!r} doesn't look like a Unity version.")
    contents = Path(unity_contents).expanduser().absolute()
    unity = contents / "MacOS" / "Unity"
    if not (unity.is_file() and os.access(unity, os.X_OK)):
        raise VideoShaderError(f"Unity {version} can't be started because its program is missing. Reinstall Unity "
                         f"{version} in Unity Hub, then convert again.", f"Not an executable file: {unity}")
    if not (TEMPLATE / "Assets/Editor/GamePorterVideoShader.cs").is_file():
        raise VideoShaderError("The converter's helper project for the Mac video effect is missing. This is a problem in "
                         "the converter, not in your setup.", f"Missing: {TEMPLATE}")
    home = cache_dir() / version
    try:
        home.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="work-", dir=home))
    except OSError as exc:
        raise VideoShaderError(MESSAGES["readonly"].format(v=version, cache=cache_dir()), str(exc)) from exc
    try:
        return _build(version, contents, unity, home, work, contains_shader, log, progress, timeout)
    finally:
        _remove(work)


def _build(version, contents, unity, home, work, contains_shader, log, progress, timeout):
    project, app, build_log = work / "project", work / "build" / "HelperBuild.app", home / "build.log"
    for part in ("Assets", "Packages"):
        shutil.copytree(TEMPLATE / part, project / part, ignore=shutil.ignore_patterns(".DS_Store"))
    build_log.write_text("")  # Unity rewrites it; never read an earlier run's log as this one's
    log(f"Preparing the Mac video effect with Unity {version} (once per Unity version; this takes a few minutes)")
    console = work / "unity-output.txt"
    started, timed_out = time.monotonic(), False
    with open(console, "wb") as out:
        try:
            proc = subprocess.Popen(unity_command(unity, project, build_log), cwd=str(work), stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
                                    env=dict(os.environ, GAMEPORT_VIDEO_SHADER_OUTPUT=str(app)))
        except OSError as exc:
            raise VideoShaderError(f"Unity {version} couldn't be started ({exc.strerror or exc}).", str(exc)) from exc
        try:
            next_report = PROGRESS_EVERY
            while True:
                try:
                    proc.wait(timeout=POLL)
                    break
                except subprocess.TimeoutExpired:
                    pass
                elapsed = time.monotonic() - started
                if elapsed >= timeout:
                    timed_out = True
                    break
                if progress and elapsed >= next_report:
                    next_report = elapsed + PROGRESS_EVERY
                    progress(int(elapsed))
        finally:
            stop(proc, group=True)  # Unity's whole process group; nothing to do when it has already exited
    seconds = round(time.monotonic() - started)
    text = _read(build_log) or _read(console)
    if timed_out:
        within = f"{round(timeout / 60)} minutes" if timeout >= 120 else f"{round(timeout)} seconds"
        raise VideoShaderError(f"Unity {version} didn't finish building the small Mac app within {within}, so it was "
                         "stopped. Try converting again.",
                         _detail(build_log, text, extra=[f"stopped after {seconds} s"]))
    marks = MARKER.findall(text)
    result = marks[-1].strip() if marks else None
    if proc.returncode != 0 or result != "ok":
        raise VideoShaderError(*_explain(version, proc.returncode, result, text, build_log))
    found = sorted(app.glob(f"**/Resources/{BUILTIN_EXTRA}"), key=lambda p: len(p.parts))
    if not found:
        raise VideoShaderError(f"Unity {version} built the small Mac app, but the file with Unity's Mac effects is "
                         "missing from it.", _detail(build_log, text, extra=[f"no Resources/{BUILTIN_EXTRA} in {app}"]))
    try:
        ok = contains_shader(found[0])
    except Exception as exc:
        raise VideoShaderError(f"Unity {version} built the small Mac app, but the converter couldn't read the file with "
                         "Unity's Mac effects.", f"{type(exc).__name__}: {exc}") from exc
    if not ok:
        raise VideoShaderError(f"Unity {version} built the small Mac app, but it doesn't contain the Mac video effect the "
                         "converter needs.", _detail(build_log, text, extra=[f"{MAC_VIDEO_SHADER} not in {found[0]}"]))
    info = work / "info.json"
    info.write_text(json.dumps({"unity": version, "editor": str(contents),
                                "built_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                                "seconds": seconds}, indent=2) + "\n")
    target = home / BUILTIN_EXTRA
    os.replace(found[0], target)  # same folder tree, so the cached file is swapped in one step
    os.replace(info, home / "info.json")
    log(f"Mac video effect for Unity {version} is ready ({seconds} s); later conversions reuse it")
    return target


def _explain(version, code, result, text, build_log):
    """(plain message, detail) for a Unity run that didn't end with exit code 0 and the ok marker."""
    lines = text.splitlines()
    extra = [f"exit code {code}", f"helper script: {result or 'did not finish'}"]
    for cause, pattern in CAUSES:
        hits = [line for line in lines if pattern.search(line)]
        if hits:
            message = MESSAGES[cause].format(v=version, cache=cache_dir())
            return message, _detail(build_log, text, hits, extra)
    if result is None:
        hits = [line for line in lines if LICENSE_HINT.search(line)]
        if hits:
            return MESSAGES["license"].format(v=version), _detail(build_log, text, hits, extra)
        return (f"Unity {version} stopped before it could build the small Mac app the converter needs.",
                _detail(build_log, text, extra=extra))
    return (f"Unity {version} started but couldn't build the small Mac app the converter takes the video effect "
            "from.", _detail(build_log, text, extra=extra))


def _detail(build_log, text, hits=(), extra=()):
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    parts = [f"Unity log: {build_log}", *extra]
    if hits:
        parts += ["Lines that explain it:", *(f"  {h.strip()[:300]}" for h in list(dict.fromkeys(hits))[:10])]
    parts += ["Last lines of the log:", *(f"  {line[:300]}" for line in lines[-15:])]
    return "\n".join(parts)


def _read(path):
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


def _remove(work):
    """Remove the work folder this module created, also when Unity left read-only folders in it."""
    def unlock(func, path, _):
        for p in (os.path.dirname(path), path):
            if (Path(p) == work or work in Path(p).parents) and os.path.isdir(p) and not os.path.islink(p):
                os.chmod(p, 0o700)
        func(path)
    try:
        shutil.rmtree(work, **{"onexc" if sys.version_info >= (3, 12) else "onerror": unlock})
    except OSError:
        shutil.rmtree(work, ignore_errors=True)
