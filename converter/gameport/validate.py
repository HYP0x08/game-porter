"""Check a converted app on this Mac and set up its test mode.

- GPU probe: tools/metalcheck/metalcheck --probe (built by converter/helpers/build_metalcheck.sh).
- Shader check: every unique translated Metal program is compiled with this Mac's Metal compiler.
- Boot test: the game is started once, protected, until its first scene has loaded; then it is stopped.
- Test mode: <Name>-test-mode/ next to the app, with a launcher that uses the same protection.
- Existing saves: the real game's save and preference locations are only checked for existence (stat).

Protection: an isolated home (HOME, CFFIXED_USER_HOME, __CFPREFERENCES_AVOID_DAEMON) and a sandbox profile: no
internet, no reading file contents in the real home except the app and its test-mode folder, no writes in the
real home except the test-mode folder, and no access at all to the real game's saves, preferences and Steam
folders. A game is never started without the profile: if macOS refuses it, the boot test is "unavailable".
Only the process group the boot test started is ever stopped.
"""
import hashlib
import json
import os
import platform
import plistlib
import pwd
import re
import select
import signal
import subprocess
import threading
import time
import traceback
from collections import Counter
from pathlib import Path

from .assemble import LAUNCHER_NAME
from .paths import tool_path

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
PROFILE_NAME = "protect-saves.sb"
SCENE_TIMEOUT, WATCH_SECONDS, STOP_GRACE = 60, 8, 5
SHADER_CHECK_TIMEOUT = 600
BOOT_SIZE, PLAY_SIZE = (960, 540), (1280, 720)
UNTESTED = ["gameplay", "controls", "saving and loading", "later scenes", "audio", "videos"]

# Unity Player.log lines the boot test looks for. An IL2CPP game's translated code (il2cpp.py) logs when it loads.
MARKERS = (("engine", "Initialize engine version"), ("metal", "Initializing Metal device caps:"),
           ("scripts", "Begin MonoManager ReloadAssembly"), ("scene", "UnloadTime:"))
IL2CPP_MARKERS = tuple((key, "] GameAssembly.dylib: " if key == "scripts" else marker) for key, marker in MARKERS)
SUBSYSTEMS = "[Subsystems] Discovering subsystems at path "  # under the Data folder Unity started from
REJECTED = re.compile(r"not supported|subshaders removed|Desired shader|InternalErrorShader")
METAL_ERRORS = re.compile(r"Metal: |MTLCompiler|[Ee]rror creating pipeline|[Ff]ailed (to )?(compile|creating)|"
                          r"[Cc]ompil(e|ation|er) (error|failed)")
# The last two come from an IL2CPP game's translated code: a crash, or a Windows function it doesn't provide yet.
CRASH = re.compile(r"Crash!!!|Received signal|Obtained .* stack frames|\[pehost\] CRASH|UNIMPLEMENTED ")
# A video the player couldn't open, e.g. "AVFoundationVideoMedia error while reading unityvfs:///…/x.resource"
# (Unity's Mac player fails like this for built-in videos when the app's path has a space).
VIDEO_ERRORS = re.compile(r"AVFoundationVideoMedia error|VideoPlayer\b.*\b(error|cannot|could not|failed|unable)",
                          re.I)
EXCEPTION = re.compile(r"^(?:[\w`+<>]+\.)*\w*Exception\b")
# Lines suggesting the protection got in the way: a blocked file read or a blocked internet connection.
BLOCKED = re.compile(r"Operation not permitted|Permission denied|[Ss]andbox|[Nn]etwork is unreachable|"
                     r"No route to host|(Could not|Cannot|Couldn't|Unable to) (resolve|connect)|resolve host|"
                     r"Curl error|UnityWebRequest.*(error|fail)|SocketException", re.I)
PROTECTION = ("runs without internet, can't read your other files, and can only save inside its test-mode "
              "folder")


# ---------- this Mac ----------

def real_home():
    """The user's real home folder (from the user database, not $HOME), symlinks resolved."""
    return os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)


def macos_version():
    return platform.mac_ver()[0] or None


def find_metalcheck():
    """The Metal checker: $GAMEPORT_METALCHECK, else the standalone app's bin/, else tools/metalcheck/. None when it is
    missing."""
    path = tool_path("GAMEPORT_METALCHECK", "metalcheck", "metalcheck/metalcheck")
    return path if os.path.isfile(path) and os.access(path, os.X_OK) else None


def probe_gpu(tool=None):
    """{state: ok|no-device|missing|error, device, window_server, reason} for this Mac's graphics chip."""
    out = {"state": "missing", "device": None, "window_server": None,
           "reason": "The graphics checker is not built yet (run converter/helpers/build_metalcheck.sh once)."}
    tool = tool or find_metalcheck()
    if not tool:
        return out
    try:
        run = subprocess.run([tool, "--probe"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return dict(out, state="error", reason=f"The graphics checker did not run: {exc}")
    if run.returncode == 3:
        return dict(out, state="no-device", reason="No Metal graphics device can be used from here (this happens when "
                    "the converter runs inside a sandbox or a virtual machine).")
    try:
        info = json.loads(run.stdout.strip().splitlines()[-1])
        device = str(info["device"])
    except (ValueError, IndexError, KeyError, TypeError):
        return dict(out, state="error", reason=f"The graphics checker failed (exit {run.returncode}): "
                    f"{run.stderr.strip()[:300]}")
    return {"state": "ok", "device": device, "window_server": info.get("window_server"), "reason": None}


def not_probed():
    return {"state": "not-probed", "device": None, "window_server": None, "reason": "Both checks are turned off."}


# ---------- shader check ----------

class MetalSources:
    """Sink for shaders.convert_file: one file per unique Metal source (named by its content hash) and an index
    hash -> [{shader, subshader, pass, stage, keywords}], so a failing source can be named."""

    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True)
        self.index, self.programs = {}, 0

    def __call__(self, msl, where):
        self.programs += 1
        key = hashlib.sha256(msl.encode()).hexdigest()[:24]
        if key not in self.index:
            self.index[key] = []
            (self.folder / f"{key}.metal").write_text(msl, encoding="utf-8")
        self.index[key].append(where)

    def shaders(self, keys=None):
        """Sorted shader names using the given sources (all by default)."""
        keys = self.index if keys is None else keys
        return sorted({w["shader"] for k in keys for w in self.index[k]})


def check_shaders(sources, gpu, progress=None, tool=None):
    """Compile every collected Metal source with this Mac's Metal compiler. Returns the shader_check record.
    progress(done, total) is called about every 5% of the sources."""
    rec = _record("shaders", gpu)
    if gpu["state"] != "ok":
        return _end(rec, "unavailable", gpu["reason"])
    tool = tool or find_metalcheck()
    if not tool:
        return _end(rec, "unavailable", probe_gpu(tool)["reason"])
    total = len(sources.index) if sources else 0
    if not total:
        return _end(rec, "unavailable", "There were no translated graphics effects to check.")
    rec.update(sources=total, programs=sources.programs, effects=len(sources.shaders()))
    rec["scope"] = (f"All {rec['effects']:,} translated graphics effects ({total:,} distinct programs), compiled "
                    "with this Mac's Metal compiler the way the game compiles them when it runs.")
    started = time.monotonic()
    deadline, results, step = started + SHADER_CHECK_TIMEOUT, {}, max(1, total // 20)
    errors = sources.folder.parent / "metalcheck-errors.txt"
    with open(errors, "wb") as err:
        proc = subprocess.Popen([tool, str(sources.folder)], stdout=subprocess.PIPE, stderr=err,
                                stdin=subprocess.DEVNULL)
    try:
        for line in _lines(proc, deadline):
            try:
                r = json.loads(line)
                results[Path(r["file"]).stem] = r
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if progress and len(results) % step == 0:
                progress(len(results), total)
        timed_out = time.monotonic() >= deadline
        try:
            proc.wait(timeout=0 if timed_out else 30)
        except subprocess.TimeoutExpired:
            timed_out = True
    finally:
        stop(proc, group=False)
    rec["seconds"] = round(time.monotonic() - started, 1)
    rec["checked"] = sum(1 for k in results if k in sources.index)
    failed = sorted(k for k, r in results.items() if k in sources.index and not r.get("ok"))
    rec["failed_total"] = len(failed)
    rec["failed"] = [{"file": f"{k}.metal", "error": results[k].get("error", ""), "uses": len(sources.index[k]),
                      "programs": sources.index[k][:5]} for k in failed[:50]]
    if proc.returncode == 3:
        return _end(rec, "unavailable", "No Metal graphics device could be used for the check.")
    if rec["checked"] < total:
        why = f"it took longer than {SHADER_CHECK_TIMEOUT // 60} minutes" if timed_out else \
            f"the checker stopped (exit {proc.returncode}): {_tail(errors)}"
        return _end(rec, "failed", f"The graphics check did not finish: {why}. {rec['checked']:,} of {total:,} "
                    "programs were checked.")
    if failed:
        names = sources.shaders(failed)
        rec["failed_effects"] = names
        shown = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
        verb = "doesn't" if len(failed) == 1 else "don't"
        return _end(rec, "failed", f"{len(failed):,} of {total:,} translated graphics programs {verb} compile on this "
                    f"Mac. They belong to {_n(len(names), 'effect')}: {shown}. Those visuals may be missing or "
                    "wrong.")
    return _end(rec, "passed", f"All {rec['effects']:,} translated graphics effects ({total:,} distinct programs) "
                f"compile on this Mac ({gpu['device']}).")


def _lines(proc, deadline):
    """Lines from proc's stdout as they arrive, until it closes or the deadline passes (no threads)."""
    fd, buf = proc.stdout.fileno(), b""
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([fd], [], [], 1.0)
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            *lines, buf = (buf + chunk).split(b"\n")
            for line in lines:
                yield line.decode("utf-8", "replace")
    finally:
        proc.stdout.close()


def _tail(path, limit=300):
    try:
        return Path(path).read_text(errors="replace").strip()[-limit:] or "no message"
    except OSError:
        return "no message"


# ---------- saves, sandbox profile, launcher ----------

def save_locations(company, product):
    """Where the real game keeps saves and preferences, relative to the home folder."""
    return [f"Library/Application Support/{company}/{product}",
            f"Library/Application Support/unity.{company}.{product}",
            f"Library/Preferences/unity.{company}.{product}.plist"]


def existing_saves(company, product, home=None):
    """Display paths (~/...) of the real game's save locations that exist. Only checks existence."""
    home = home or real_home()
    return ["~/" + rel for rel in save_locations(company, product) if os.path.exists(os.path.join(home, rel))]


def _stat_saves(company, product, home):
    """Modification times of the save locations (stat only), to notice a change during the boot test."""
    marks = {}
    for rel in save_locations(company, product):
        try:
            marks["~/" + rel] = os.stat(os.path.join(home, rel)).st_mtime_ns
        except OSError:
            marks["~/" + rel] = None
    return marks


def bundle_identifier(app):
    return plistlib.loads((Path(app) / "Contents/Info.plist").read_bytes()).get("CFBundleIdentifier")


def save_evidence(home, company, product, identifier):
    """Where the game saved during the boot test, from the files in its isolated home: the folders it wrote (~/...),
    the real game's save locations among them, and whether it used its own folder
    (~/Library/Application Support/<bundle identifier>, where Unity 6000.0 keeps this app's saves)."""
    files = [p.relative_to(home).as_posix() for p in Path(home).rglob("*") if p.is_file()]
    own = f"Library/Application Support/{identifier}" if identifier else None

    def inside(folder):
        return any(f == folder or f.startswith(folder + "/") for f in files)
    return {"saved_in": sorted({"~/" + "/".join(Path(f).parts[:3 if f.startswith("Library/") else 1]) for f in files}),
            "wrote_real_save_locations": ["~/" + r for r in save_locations(company, product) if inside(r)],
            "own_save_folder": "~/" + own if own else None,
            "wrote_own_folder": bool(own) and inside(own)}


def saves_verdict(existing, boot):
    """Whether this copy uses the existing saves, from where it saved in its boot test. separate: True when it saved
    in its own folder and not in theirs, False when it saved where they are, None without evidence (not
    test-started, or it saved nothing). at_risk: the existing saves it may load and change when opened directly."""
    if "wrote_own_folder" not in boot:
        separate = None
    elif boot["wrote_real_save_locations"]:
        separate = False
    else:
        separate = True if boot["wrote_own_folder"] else None
    return {"separate": separate, "own": boot.get("own_save_folder"), "at_risk": [] if separate else list(existing)}


def sbpl_string(text):
    """A string literal for a sandbox profile."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def profile_text(company, product):
    """The sandbox profile: absolute paths come in as parameters (REAL_HOME, APP, TEST_DIR), so it can move."""
    saves, prefs = save_locations(company, product)[:2], save_locations(company, product)[2]
    paths = [("subpath", s) for s in saves] + [("literal", prefs), ("subpath", "Library/Application Support/Steam")]
    rules = "\n".join(f'    ({kind} (string-append (param "REAL_HOME") {sbpl_string("/" + rel)}))'
                      for kind, rel in paths)
    return f"""(version 1)
; Test-mode protection for {product} (made by gameport). Later rules win.
(allow default)
; no internet: no outgoing IP connections and no listening (local Unix sockets still work)
(deny network-outbound (remote ip "*:*"))
(deny network-bind (local ip "*:*"))
; no reading file contents in the real home except this game's app and its test-mode folder
; (file-read-data only, so path lookups and stat on parent folders still work)
(deny file-read-data (subpath (param "REAL_HOME")))
(allow file-read-data (subpath (param "APP")) (subpath (param "TEST_DIR")))
; no writes anywhere in the real home except the test-mode folder
(deny file-write* (subpath (param "REAL_HOME")))
(allow file-write* (subpath (param "TEST_DIR")))
; the real game's saves, preferences and store folders: no access at all
(deny file-read* file-write*
{rules})
"""


def sandbox_argv(profile, real, app, test_dir):
    return [SANDBOX_EXEC, "-D", f"REAL_HOME={real}", "-D", f"APP={app}", "-D", f"TEST_DIR={test_dir}", "-f", profile]


def protected_command(app, executable, profile, real, test_dir, home, log, size=PLAY_SIZE):
    """(environment, argv) of a protected game start. The boot test runs it; the test-mode launcher is written
    from it with shell variables as the values."""
    env = {"HOME": home, "CFFIXED_USER_HOME": home, "__CFPREFERENCES_AVOID_DAEMON": "1"}
    argv = sandbox_argv(profile, real, app, test_dir) + [
        executable, "-logFile", log, "-screen-fullscreen", "0", "-screen-width", str(size[0]),
        "-screen-height", str(size[1])]
    return env, argv


def _dq(text):
    """Text for inside zsh double quotes."""
    return re.sub(r'([\\"$`])', r"\\\1", text)


def launcher_name(name):
    return f"Play {name} in test mode.command"


def launcher_text(name, executable):
    """The test-mode launcher: zsh, finds everything relative to itself (${0:A:h})."""
    env, argv = protected_command("$app", "$exe", f"$here/{PROFILE_NAME}", "$real_home", "$here", "$home", "$log")
    command = " ".join(f'{k}="{v}"' for k, v in env.items()) + " \\\n  " + " ".join(f'"{a}"' for a in argv)
    return f"""#!/bin/zsh
# Play {name} in test mode: the game can't read or change your existing saves and settings for it.
# It gets its own home folder (home/ next to this file), and a macOS sandbox profile ({PROFILE_NAME}) means:
# no internet, no reading files in your home folder except {name}.app and this folder, no writing except
# into this folder, and no access at all to the real game's saves, preferences and Steam folders.
# Each play writes a log to logs/. Keep this folder next to {name}.app.
# Made by gameport (converter/gameport/validate.py).
here=${{0:A:h}}
app="${{here:h}}/{name}.app"
exe="$app/Contents/MacOS/{_dq(executable)}"
if [[ ! -x "$exe" ]]; then
  print -r -- "Can't find {name}.app next to this folder. Keep {name}.app and {name}-test-mode in the same folder."
  exit 1
fi
real_home=${{HOME:A}}
home="$here/home"
log="$here/logs/player-$(date +%Y%m%d-%H%M%S).log"
mkdir -p "$home" "$here/logs"
print -r -- "Playing {name} in test mode; your existing saves are not touched. Log: $log"
{command}
code=$?
print -r -- "The game has closed (exit code $code). You can close this window."
"""


def app_executable(app):
    return Path(app) / "Contents/MacOS" / plistlib.loads((Path(app) / "Contents/Info.plist").read_bytes())[
        "CFBundleExecutable"]


def write_test_mode(test_dir, app, name, company, product):
    """Write the sandbox profile and the launcher into the (new, empty) test-mode folder."""
    test_dir = Path(test_dir)
    profile = test_dir / PROFILE_NAME
    profile.write_text(profile_text(company, product))
    command = test_dir / launcher_name(name)
    command.write_text(launcher_text(name, app_executable(app).name))
    command.chmod(0o755)
    return {"folder": str(test_dir), "command": str(command), "profile": str(profile)}


def sandbox_preflight(profile, real, app, test_dir):
    """('ok'|'unavailable'|'failed', detail): whether macOS applies the profile here, tried on /usr/bin/true."""
    if not os.path.exists(SANDBOX_EXEC):
        return "unavailable", f"{SANDBOX_EXEC} is missing"
    try:
        run = subprocess.run(sandbox_argv(profile, real, app, test_dir) + ["/usr/bin/true"], capture_output=True,
                             text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "unavailable", str(exc)
    err = run.stderr.strip()
    if run.returncode == 0:
        return "ok", ""
    if run.returncode == 71 or "sandbox_apply" in err:
        return "unavailable", err or f"exit {run.returncode}"
    return "failed", f"exit {run.returncode}: {err[:600]}"


# ---------- boot test ----------

class PlayerLog:
    """What the boot test needs from a Unity Player.log; feed() takes text as the game writes it."""

    def __init__(self, markers=MARKERS):
        self.markers = markers
        self.seen, self.gpu, self.lines, self._partial = {}, None, 0, ""
        self.rejected, self.metal_errors, self.exceptions, self.crash = Counter(), Counter(), Counter(), []
        self.blocked, self.video_errors = Counter(), Counter()
        self.mono_path = None  # the game's Managed folder as Unity sees it: shows the path Unity started from

    def feed(self, text):
        *lines, self._partial = (self._partial + text).split("\n")
        for line in lines:
            self._line(line.rstrip("\r"))

    def close(self):
        if self._partial:
            self._line(self._partial)
        self._partial = ""

    def _line(self, line):
        self.lines += 1
        line = line.strip()
        for key, marker in self.markers:
            if key not in self.seen and marker in line:
                self.seen[key] = line[:300]
                if key == "metal":
                    self.gpu = line.split(marker, 1)[1].strip() or None
        if REJECTED.search(line):
            self.rejected[line[:300]] += 1
        elif METAL_ERRORS.search(line):
            self.metal_errors[line[:300]] += 1
        if CRASH.search(line) and len(self.crash) < 20:
            self.crash.append(line[:300])
        if EXCEPTION.match(line):
            self.exceptions[line[:300]] += 1
        if BLOCKED.search(line):
            self.blocked[line[:300]] += 1
        if VIDEO_ERRORS.search(line):
            self.video_errors[line[:300]] += 1
        if self.mono_path is None and line.startswith("Mono path[0] = "):
            self.mono_path = line.split("=", 1)[1].strip().strip("'")
        elif self.mono_path is None and line.startswith(SUBSYSTEMS):  # IL2CPP players have no Mono path line
            self.mono_path = line[len(SUBSYSTEMS):].strip()

    def milestones(self):
        return {key: key in self.seen for key, _ in self.markers}

    def summary(self, top=10):
        def counted(c):
            return [{"count": n, "line": line} for line, n in c.most_common(top)]
        return {"milestones": self.milestones(), "gpu_in_log": self.gpu, "log_lines": self.lines,
                "rejected_shaders": counted(self.rejected), "rejected_total": sum(self.rejected.values()),
                "metal_errors": counted(self.metal_errors), "crash": self.crash,
                "exceptions": counted(self.exceptions), "exceptions_total": sum(self.exceptions.values()),
                "blocked_hints": counted(self.blocked), "video_errors": counted(self.video_errors),
                "video_errors_total": sum(self.video_errors.values()), "mono_path": self.mono_path}


def boot_test(app, test_dir, company, product, gpu, progress=None, real=None, backend="mono"):
    """Start the game once, protected, until its first scene has loaded and it ran WATCH_SECONDS more; then stop
    it. Returns the boot_test record. progress(message, fraction 0..1) reports what is happening. backend: the
    game's scripting backend, "mono" or "il2cpp" (its code loads with different log lines)."""
    markers = IL2CPP_MARKERS if backend == "il2cpp" else MARKERS
    progress = progress or (lambda message, fraction: None)
    rec = _record("boot", gpu)
    test_dir, real, app = Path(test_dir), real or real_home(), os.path.realpath(app)
    profile = test_dir / PROFILE_NAME
    if gpu["state"] == "no-device":
        return _end(rec, "unavailable", gpu["reason"])
    if gpu.get("window_server") is False:
        return _end(rec, "unavailable", "No screen session is available here, so the game could not open its "
                    "window (for example over a remote login).")
    if not profile.is_file():
        return _end(rec, "unavailable", "The test-mode folder with the protection profile could not be written.")
    state, detail = sandbox_preflight(str(profile), real, app, str(test_dir))
    rec["sandbox"] = detail or "applied"
    if state == "unavailable":
        return _end(rec, "unavailable", "macOS didn't allow a protected test start here, and the game is never "
                    "started without that protection (this happens when the converter itself runs in a sandbox).")
    if state == "failed":
        return _end(rec, "failed", "macOS rejected the protection for the test start, so the game was not started.")
    progress("Test-starting the game (a window opens for a few seconds)", 0)
    folder = test_dir / "boot-test"
    (folder / "home").mkdir(parents=True)
    log = folder / "player.log"
    executable = app_executable(app)
    env, argv = protected_command(app, str(executable), str(profile), real, str(test_dir),
                                  str(folder / "home"), str(log), BOOT_SIZE)
    launcher = executable.name == LAUNCHER_NAME
    if launcher:  # start through the launcher's link even from a plain path, so every conversion tests it
        env["GAMEPORTER_START_THROUGH_LINK"] = "1"
    before = _stat_saves(company, product, real)
    scan, outcome, scene_at, proc, reader = PlayerLog(markers), None, None, None, None
    started = time.monotonic()
    with open(folder / "console.txt", "wb") as console:
        try:
            proc = subprocess.Popen(argv, env={**os.environ, **env}, cwd=str(folder / "home"), stdin=subprocess.DEVNULL,
                                    stdout=console, stderr=subprocess.STDOUT, start_new_session=True)
            while outcome is None:
                time.sleep(0.5)
                reader = _read_log(log, reader, scan)
                now = time.monotonic() - started
                if proc.poll() is not None:
                    outcome = "exited"
                elif scene_at is None and "scene" in scan.seen:
                    scene_at = now
                    progress("Game started; watching it for a few seconds", 0.5)
                elif scene_at is not None and now - scene_at >= WATCH_SECONDS:
                    outcome = "running"
                elif scene_at is None and now >= SCENE_TIMEOUT:
                    outcome = "timeout"
                elif scene_at is None:
                    progress(None, 0.5 * now / SCENE_TIMEOUT)
                else:
                    progress(None, 0.5 + 0.5 * (now - scene_at) / WATCH_SECONDS)
        finally:
            stop(proc)
            if reader:
                reader.close()
    seconds = time.monotonic() - started
    if log.is_file():
        scan = PlayerLog(markers)
        scan.feed(log.read_text(errors="replace"))
    scan.close()
    rec.update(scan.summary())
    console = PlayerLog(markers)
    console.feed(_text(folder / "console.txt"))
    console.close()
    rec["blocked_hints"] = [{"count": n, "line": line} for line, n in (scan.blocked + console.blocked).most_common(10)]
    rec["protection"] = f"The game {PROTECTION}."
    rec.update(log=str(log), seconds=round(seconds, 1), exit_code=proc.returncode if outcome == "exited" else None,
               still_running=outcome == "running")
    rec.update(_home_files(folder / "home"))
    try:
        identifier = bundle_identifier(app)
    except (OSError, ValueError):
        identifier = None
    rec.update(save_evidence(folder / "home", company, product, identifier))
    after = _stat_saves(company, product, real)
    rec["real_saves_changed"] = [p for p in before if before[p] != after[p]]
    rec["environment"]["gpu"] = scan.gpu or rec["environment"]["gpu"]
    if launcher:
        rec["started_through_link"] = bool(scan.mono_path) and not scan.mono_path.startswith(app + "/")
    return _end(rec, *boot_verdict(outcome, rec, seconds))


def boot_verdict(outcome, rec, seconds):
    """(state, message) of a boot test that ended "running" (still running WATCH_SECONDS after its first scene),
    "exited" or "timeout", from what its log showed (rec has PlayerLog.summary() and blocked_hints)."""
    m = rec["milestones"]
    if outcome == "running" and all(m.values()) and not rec["crash"]:
        return "passed", (f"The game started, loaded its first scene and kept running for {WATCH_SECONDS} more "
                          "seconds in a protected test run.")
    if rec["crash"]:
        why = f"The game crashed {seconds:.0f} seconds after it was started."
    elif outcome == "exited":
        why = f"The game closed by itself {seconds:.0f} seconds after it was started, " + (
            "shortly after loading its first scene." if m["scene"] else "before its first scene loaded.")
    elif outcome == "timeout":
        why = f"The game did not load its first scene within {SCENE_TIMEOUT} seconds."
    elif not m["metal"]:
        why = "The game ran, but not with the Mac's Metal graphics."
    else:
        why = "The game ran, but its log is missing a normal start-up step."
    if rec.get("blocked_hints"):
        why += (" The protection may be the cause: the game's messages mention a blocked file or internet access "
                "(test runs have no internet and can't read your other files).")
    return "failed", why


def _text(path):
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


def _read_log(log, reader, scan):
    """Feed what the game added to its log since the last call; returns the open reader (None until it exists)."""
    if reader is None:
        if not log.is_file():
            return None
        reader = open(log, encoding="utf-8", errors="replace")
    scan.feed(reader.read())
    return reader


def _home_files(home, limit=30):
    files = sorted(p.relative_to(home).as_posix() for p in Path(home).rglob("*") if p.is_file())
    return {"home_files": files[:limit], "home_files_total": len(files)}


def stop(proc, group=True, grace=STOP_GRACE):
    """Stop a process this module started (with its process group when it has its own): SIGTERM, then SIGKILL
    after `grace` seconds. A cancel (SIGINT/SIGTERM) that arrives meanwhile waits until the process is gone."""
    if proc is None or proc.poll() is not None:
        return
    main = threading.current_thread() is threading.main_thread()
    old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM}) if main else None
    try:
        _signal(proc, signal.SIGTERM, group)
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            _signal(proc, signal.SIGKILL, group)
            proc.wait()
    finally:
        if main:
            signal.pthread_sigmask(signal.SIG_SETMASK, old)


def _signal(proc, sig, group):
    try:
        if group:
            os.killpg(proc.pid, sig)  # the boot test's own session: the game and anything it started
        else:
            proc.send_signal(sig)
    except ProcessLookupError:
        pass


# ---------- all checks ----------

SCOPE = {"shaders": "The graphics effects the converter translated, compiled with this Mac's Metal compiler.",
         "boot": f"One start of the game in test mode (its own home folder, no internet, no access to other files "
                 f"or the real saves), until its first scene loaded, then {WATCH_SECONDS} more seconds."}
NOT_TESTED = {"shaders": ["whether the effects look right on screen", "Unity's own Mac effects (not translated)"],
              "boot": UNTESTED}


def _record(kind, gpu):
    return {"state": None, "message": "", "scope": SCOPE[kind],
            "environment": {"macos": macos_version(), "gpu": gpu.get("device")}, "not_tested": list(NOT_TESTED[kind])}


def _end(rec, state, message):
    rec.update(state=state, message=message)
    return rec


def _n(count, word):
    return f"{count:,} {word if count == 1 else word + 's'}"


def _guarded(rec, check, *args, **kwargs):
    """Run one check; if it breaks unexpectedly it is recorded as failed. Cancelling (KeyboardInterrupt) still
    stops the conversion."""
    try:
        return check(*args, **kwargs)
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        return dict(_end(rec, "failed", "The check stopped unexpectedly: " + detail[:300]),
                    traceback=traceback.format_exc())


def validate(app, test_dir, name, company, product, gpu, sources, stage, shader_check=True, boot=True,
             backend="mono"):
    """Everything after the build: existing saves, the test-mode folder (already created, empty), the shader check
    (stage "shader_check", 0.78 to 0.88) and the boot test ("boot_test", 0.90 to 0.98). Returns
    report["validation"]. A check that breaks is recorded as failed; only a cancel (KeyboardInterrupt) gets out."""
    out = {"saves": {"checked": ["~/" + r for r in save_locations(company, product)], "existing": []}}
    try:
        out["saves"]["existing"] = existing_saves(company, product)
    except Exception as exc:  # existence checks only; never a reason to stop
        out["saves"]["error"] = f"{type(exc).__name__}: {exc}"
    try:
        out["test_mode"] = write_test_mode(test_dir, app, name, company, product)
    except Exception as exc:
        out["test_mode"] = {"folder": str(test_dir), "command": None, "error": f"{type(exc).__name__}: {exc}"}
    announced = set()

    def announce(name_, message, fraction):
        announced.add(name_)
        stage(name_, message, fraction)

    out["shader_check"] = _guarded(_record("shaders", gpu), _shader_part, sources, gpu, announce, shader_check)
    if "shader_check" not in announced:
        stage("shader_check", "The graphics check stopped", 0.88)
    out["boot_test"] = _guarded(_record("boot", gpu), _boot_part, app, test_dir, company, product, gpu, announce, boot,
                                backend)
    if "boot_test" not in announced:
        stage("boot_test", "Can't test-start the game on this Mac", 0.90)
    out["saves"].update(saves_verdict(out["saves"]["existing"], out["boot_test"]))
    return out


def _shader_part(sources, gpu, announce, enabled):
    if not enabled:
        announce("shader_check", "Skipping the graphics check", 0.78)
        return _end(_record("shaders", gpu), "skipped", "The graphics check was turned off for this conversion.")
    total = len(sources.index) if sources else 0
    announce("shader_check", f"Checking the graphics effects on this Mac (0 of {total:,})" if total else
             "Can't check the graphics effects on this Mac", 0.78)

    def checked(done, all_):
        announce("shader_check", f"Checking the graphics effects on this Mac ({done:,} of {all_:,})",
                 0.78 + 0.10 * done / all_)
    return check_shaders(sources, gpu, checked)


def _boot_part(app, test_dir, company, product, gpu, announce, enabled, backend):
    if not enabled:
        announce("boot_test", "Skipping the game test start", 0.90)
        return _end(_record("boot", gpu), "skipped", "The test start was turned off for this conversion.")
    last = {"message": None, "progress": 0.90}

    def booting(message, fraction):
        """boot_test reports 0..1 of its own time; progress only goes up, events only when something changes."""
        p = round(0.90 + 0.08 * min(max(fraction, 0), 1), 2)
        if message or (last["message"] and p > last["progress"]):
            last.update(message=message or last["message"], progress=max(p, last["progress"]))
            announce("boot_test", last["message"], last["progress"])
    return boot_test(app, test_dir, company, product, gpu, booting, backend=backend)
