"""IL2CPP games (Route 2A): translate the game's Windows x86-64 GameAssembly.dll into an arm64 GameAssembly.dylib that
Unity's Mac IL2CPP player loads in place of its own.

converter/il2cpp/lift/lift.py writes every function of the DLL as C. clang compiles that C together with pehost
(converter/il2cpp/pehost), the runtime that maps the DLL, stands in for its Windows imports and exports the il2cpp_*
functions the player calls. None of the DLL's machine code runs; the app keeps the unchanged DLL for its data.

Needs Apple's Command Line Tools (clang and the macOS SDK), Python 3.11 or newer with the lifter's disassembler
iced-x86 (tools/il2cpp/venv from helpers/setup_il2cpp.sh, or the standalone app's pydeps/: lift_pythons()), and the
game's Unity install, whose il2cpp-api-functions.h lists the exports its player expects.
"""
import concurrent.futures
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import il2cpp_api
from .paths import CONVERTER_ROOT, REPO, data_dir
from .steam import pe_exports
from .tools import ToolError

LIFT = CONVERTER_ROOT / "il2cpp" / "lift"
PEHOST = CONVERTER_ROOT / "il2cpp" / "pehost"
LIFT_PYTHON = REPO / "tools" / "il2cpp" / "venv" / "bin" / "python"
API_HEADERS = (
    "Resources/Scripting/il2cpp/libil2cpp/il2cpp-api-functions.h",  # Unity 6000.3+
    "il2cpp/libil2cpp/il2cpp-api-functions.h",                      # Unity 2020.2–6000.0
)
# x86 memory ordering for shared memory (load-acquire/store-release, lift_rt.h), as in every tested build.
LIFTED_FLAGS = ["-arch", "arm64", "-DLIFT_TSO", "-mcpu=apple-m1", "-std=gnu11", "-O1", "-fno-common",
                "-ffp-contract=off", "-fno-strict-aliasing", "-w"]
RUNTIME_FLAGS = ["-arch", "arm64", "-std=gnu11", "-O1", "-g", "-DPH_LIB=1", "-fvisibility=hidden", "-w"]
# Instructions that stop the program on Windows too: breakpoints (int3) and fail-fast (int 0x29).
STOPS = {"int3", "int"}
NO_CLT = ("Converting an IL2CPP game needs Apple's Command Line Tools (free, about 1.3 GB). In Terminal, run "
          "xcode-select --install, then convert again.")
NO_LIFTER = "The IL2CPP code translator isn't set up. Run converter/helpers/setup_il2cpp.sh once."
NO_LIFTER_PYTHON = ("Converting an IL2CPP game needs Python 3.11 or newer. Install it from python.org or with Homebrew "
                    "(brew install python), then convert again.")
PYTHONS = ("/opt/homebrew/bin/python3", "/usr/local/bin/python3")  # tried with pydeps/ after the running Python


class BuildError(Exception):
    """Translating the game's code failed (the message is meant for the user; detail has the tool's output)."""

    def __init__(self, message, detail=""):
        super().__init__(message)
        self.detail = detail


def bundled_pydeps():
    """The folder with iced-x86 that comes with the standalone app ($GAMEPORT_LIFT_PYTHONPATH, else pydeps/ next to
    converter/), or None."""
    folder = Path(os.environ.get("GAMEPORT_LIFT_PYTHONPATH") or CONVERTER_ROOT.parent / "pydeps").expanduser().absolute()
    return folder if (folder / "iced_x86/_iced_x86_py.abi3.so").is_file() else None


def lift_pythons():
    """(python, PYTHONPATH or None) to try for the lifter, best first: $GAMEPORT_LIFT_PYTHON alone when it is set, else
    this Python and the usual ones with pydeps/, then the environments that setup_il2cpp.sh makes."""
    pydeps = bundled_pydeps()
    chosen = os.environ.get("GAMEPORT_LIFT_PYTHON")
    if chosen:
        return [(chosen, pydeps), (chosen, None)] if pydeps else [(chosen, None)]
    found = [(python, pydeps) for python in dict.fromkeys((sys.executable, *PYTHONS)) if python and pydeps]
    if data_dir():
        found.append((data_dir() / "il2cpp/venv/bin/python", None))
    return found + [(LIFT_PYTHON, None)]


def lift_env(pythonpath):
    """The lifter's environment. No .pyc files: in the standalone app they would break its signature."""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    return dict(env, PYTHONPATH=str(pythonpath)) if pythonpath else env


def _can_lift(python, pythonpath):
    """Whether this Python is 3.11 or newer and can import iced-x86."""
    return Path(python).is_file() and not subprocess.run(
        [str(python), "-c", "import sys, iced_x86; sys.exit(sys.version_info < (3, 11))"], capture_output=True,
        env=lift_env(pythonpath)).returncode


def find_build_tools(lift_python=None):
    """{"clang", "sdk", "lift_python", "lift_pythonpath" (None: not needed)}: what doesn't depend on the Unity
    version, or ToolError saying what to install.
    Never starts macOS's installer for the Command Line Tools: xcrun runs only once xcode-select names an existing
    developer folder."""
    dev = subprocess.run(["/usr/bin/xcode-select", "-p"], capture_output=True, text=True)
    if dev.returncode != 0 or not Path(dev.stdout.strip() or "/nonexistent").is_dir():
        raise ToolError(NO_CLT)
    try:
        clang, sdk = (subprocess.run(["/usr/bin/xcrun", *args], capture_output=True, text=True, check=True,
                                     timeout=120).stdout.strip() for args in (["--find", "clang"], ["--show-sdk-path"]))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise ToolError(NO_CLT)
    if not os.access(clang, os.X_OK) or not Path(sdk).is_dir():
        raise ToolError(NO_CLT)
    for python, pythonpath in [(lift_python, None)] if lift_python else lift_pythons():
        if _can_lift(python, pythonpath):
            return {"clang": clang, "sdk": sdk, "lift_python": str(python),
                    "lift_pythonpath": str(pythonpath) if pythonpath else None}
    raise ToolError(NO_LIFTER_PYTHON if bundled_pydeps() and not lift_python else NO_LIFTER)


def find_toolchain(unity_contents, version, lift_python=None, game_assembly=None, fetch=None, log=print):
    """find_build_tools() plus "api_header": il2cpp-api-functions.h from the game's Unity install, or, when that has
    none (Mac Build Support without the Editor) and `fetch` is given, the version's API list from Il2CppVersions
    checked against `game_assembly`'s exports (il2cpp_api.py). ToolError says what is missing."""
    found = find_build_tools(lift_python)
    header = next((Path(unity_contents) / rel for rel in API_HEADERS if (Path(unity_contents) / rel).is_file()), None)
    if header is not None:
        return dict(found, api_header=str(header), api_source=f"Unity {version} install")
    if fetch is not None and game_assembly is not None:
        exports = pe_exports(game_assembly)
        if not any(n.startswith("il2cpp_") for n in exports):
            raise ToolError(f"{Path(game_assembly).name} exports no il2cpp_* functions, so the IL2CPP API list can't "
                            "be checked against it.")
        try:
            path, source = il2cpp_api.find_header(version, exports, fetch, log=log)
        except il2cpp_api.ApiError as exc:
            raise ToolError(str(exc))
        return dict(found, api_header=str(path), api_source=f"Il2CppVersions, Unity {source}")
    raise ToolError(f"Unity {version} is missing a file the IL2CPP translation needs ({API_HEADERS[0]}). Reinstall "
                    "this Unity version from Unity Hub.")


def _run(argv, what, cwd, env=None):
    """Run a build step; BuildError with the end of its output when it fails."""
    proc = subprocess.run([str(a) for a in argv], capture_output=True, text=True, cwd=cwd, env=env)
    if proc.returncode:
        out = (proc.stderr or proc.stdout).strip().splitlines()
        raise BuildError(f"Translating the game's code failed while trying to {what}.", "\n".join(out[-15:]))
    return proc.stdout


def lift_summary(report):
    """{"functions", "instructions", "unsupported"} from lift_report.txt. "unsupported" counts the instructions
    the translator has no C for, except breakpoints and fail-fast, which stop the program on Windows too."""
    text = Path(report).read_text()
    number = lambda key: int(re.search(rf"^{key} (\d+)", text, re.M).group(1))
    stops = sum(int(n) for n, what in re.findall(r"^ +(\d+) no semantics for (\S+)$", text, re.M) if what in STOPS)
    return {"functions": number("functions"), "instructions": number("instructions"),
            "unsupported": number("unsupported instruction sites") - stops}


def build(dll, toolchain, work, progress=None, jobs=None):
    """Translate `dll` into work/GameAssembly.dylib. Returns {"dylib", "functions", "instructions", "unsupported",
    "files", "lift_seconds", "compile_seconds"}. progress(done, total) runs as the C files compile."""
    progress = progress or (lambda done, total: None)
    dll, work = Path(dll).resolve(), Path(work).resolve()  # the steps run in `work`
    gen, lifted, obj = work / "gen", work / "lifted", work / "obj"
    for d in (gen, lifted, obj):
        d.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    _run([sys.executable, PEHOST / "tools/gen_bridges.py", PEHOST / "src", gen], "write the runtime's bridges", work)
    _run([sys.executable, PEHOST / "tools/gen_api.py", toolchain["api_header"], gen],
         "match the exports to this Unity version", work)
    _run([toolchain["lift_python"], LIFT / "lift.py", dll, lifted], "translate GameAssembly.dll into C", work,
         lift_env(toolchain.get("lift_pythonpath")))
    summary = lift_summary(lifted / "lift_report.txt")
    lifted_at = time.monotonic()

    include = ["-I", LIFT / "rt"]
    units = [(c, obj / f"{c.stem}.o", LIFTED_FLAGS + include) for c in sorted(lifted.glob("lifted_*.c"))]
    runtime = [s for s in sorted((PEHOST / "src").glob("*.c")) if s.name != "main.c"] + [gen / "api_exports.c"]
    units += [(s, obj / f"runtime_{s.stem}.o", RUNTIME_FLAGS + include + ["-I", PEHOST / "src", "-I", gen])
              for s in runtime]
    env = dict(os.environ, SDKROOT=toolchain["sdk"])
    with concurrent.futures.ThreadPoolExecutor(jobs or os.cpu_count() or 4) as pool:
        futures = [pool.submit(_run, [toolchain["clang"], *flags, "-c", src, "-o", out], f"compile {src.name}",
                               work, env) for src, out, flags in units]
        try:
            for done, future in enumerate(concurrent.futures.as_completed(futures), 1):
                future.result()
                progress(done, len(units))
        except BaseException:
            for f in futures:
                f.cancel()
            raise
    exports = gen / "exports.txt"
    exports.write_text("_il2cpp_*\n")
    dylib = work / "GameAssembly.dylib"
    _run([toolchain["clang"], "-arch", "arm64", "-dynamiclib", "-install_name", "@rpath/GameAssembly.dylib",
          f"-Wl,-exported_symbols_list,{exports}", "-o", dylib, *(out for _, out, _ in units), "-lffi"],
         "link GameAssembly.dylib", work, env)
    return dict(summary, dylib=dylib, files=len(units), lift_seconds=round(lifted_at - started, 1),
                compile_seconds=round(time.monotonic() - lifted_at, 1))
