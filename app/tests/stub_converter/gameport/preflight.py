"""Stand-in for gameport.preflight that speaks its --json contract, for testing Game Porter.

Modes (GAMEPORT_PREFLIGHT_STUB):
  ready               (default) Unity and the shader translator are ready, and one Windows helper isn't needed
  missing-packages    FMOD and Steam have to be added, and there is an unknown plug-in
  unsupported-plugin  Wwise has no Mac version
  engine-blocker      the game's Unity is too old: nothing can be done
  invalid             the folder is not a Unity game (exit code 2)
  crash               stops with a traceback and no JSON, as a broken Python setup would
  slow                writes its process id to $GAMEPORT_PREFLIGHT_PID, then takes 30 s
--install-package <kind> <path> succeeds unless the file name contains "bad". It copies nothing.
"""
import json
import os
import sys
import time
from pathlib import Path

MODE = os.environ.get("GAMEPORT_PREFLIGHT_STUB") or "ready"


def need(id, name, kind, status, summary, detail=None, version=None, files=(), action=None):
    return {"id": id, "name": name, "kind": kind, "status": status, "blocking": status in ("missing", "unsupported"),
            "overridable": kind in ("package", "plugin"), "summary": summary, "detail": detail,
            "version_needed": version, "files": list(files), "action": action}


UNITY = need("unity", "Unity 2022.3.38f1 (Mac Build Support - Mono)", "tool", "ready",
             "Unity 2022.3.38f1 with Mac Build Support (Mono) is installed.",
             "/Applications/Unity/Hub/Editor/2022.3.38f1/Unity.app", "2022.3.38f1")
HLSLCC = need("hlslcc", "Shader translator (HLSLcc)", "tool", "ready", "Shader translator (HLSLcc) is ready.")
XINPUT = need("plugin:xinputinterface64", "Windows controller helper (XInputInterface64.dll)", "plugin", "optional",
              "XInputInterface64.dll is only needed on Windows.", files=["Plugins/x86_64/XInputInterface64.dll"])
FMOD = need("fmod", "FMOD for Unity 2.02", "package", "missing",
            "This game's sound uses FMOD 2.02.20, and there is no Mac FMOD library on this Mac yet.",
            "The game needs 412 FMOD functions", "2.02.20", ["Plugins/x86_64/fmodstudio.dll"],
            {"kind": "fmod", "label": "Add FMOD Package…", "url": "https://www.fmod.com/download",
             "instructions": "Download FMOD for Unity 2.02.x (best 2.02.20 or newer; the first two numbers must match), "
                             "the .unitypackage, from fmod.com (free account needed), then add it here or put it in "
                             "/stub/tools/fmod.",
             "install_dir": "/stub/tools/fmod", "accept_extensions": ["unitypackage", "bundle"]})
STEAM = need("steam", "Steamworks.NET 20.2.0", "package", "missing",
             "This game uses Steam, and there is no Mac Steam library on this Mac yet.",
             "The game needs 902 Steam functions", "20.2.0", ["Plugins/x86_64/steam_api64.dll"],
             {"kind": "steam", "label": "Add Steamworks.NET Package…",
              "url": "https://github.com/rlabrecque/Steamworks.NET/releases",
              "instructions": "Download Steamworks.NET_20.2.0.unitypackage (listed under release 20.2.0, Assets) from the "
                              "Steamworks.NET releases page, then add it here or put it in /stub/tools/steamworks-net.",
              "install_dir": "/stub/tools/steamworks-net", "accept_extensions": ["unitypackage", "bundle", "dylib"]})
UNKNOWN = need("plugin:groundsdk", "GRoundSDK.dll", "plugin", "warning",
               "GRoundSDK.dll is an unknown Windows-only plug-in with no Mac replacement. Features that need it won't "
               "work, though the game may still run.", files=["Plugins/x86_64/GRoundSDK.dll"])
WWISE = need("plugin:aksoundengine", "Wwise (AkSoundEngine.dll)", "plugin", "unsupported",
             "This game's sound uses Wwise (AkSoundEngine.dll), which Game Porter can't set up for the Mac yet.",
             files=["Plugins/x86_64/AkSoundEngine.dll"])
ENGINE = need("engine", "Game version", "engine", "unsupported",
              "This game uses Unity 2017.4.9f1. Native Apple Silicon players exist only from Unity 2020.2 on, so it "
              "needs an engine upgrade (not automated yet).")
NEEDS = {"ready": [UNITY, HLSLCC, XINPUT], "missing-packages": [UNITY, HLSLCC, FMOD, STEAM, XINPUT, UNKNOWN],
         "unsupported-plugin": [UNITY, HLSLCC, WWISE], "engine-blocker": [ENGINE]}


def check(mode):
    needs = NEEDS[mode]
    blocking = [n for n in needs if n["blocking"]]
    old = mode == "engine-blocker"

    def summaries(status, overridable=True):
        return [n["summary"] for n in needs if n["status"] == status and n["overridable"] == overridable]
    return {"ok": not blocking, "can_override": bool(blocking) and all(n["overridable"] for n in blocking),
            "game": {"product": "Stub Game", "company": "Stub Co", "unity": "2017.4.9f1" if old else "2022.3.38f1",
                     "backend": "mono", "architecture": "x64", "packed_data": False,
                     "shader_count": None if old else 12, "video_clips": None if old else 0},
            "requirements": needs, "blockers": summaries("unsupported", False), "missing_packages": summaries("missing"),
            "unsupported_packages": summaries("unsupported"), "warnings": summaries("warning")}


def fail(error):
    print(json.dumps({"ok": False, "error": error}))
    return 2


def main():
    args = sys.argv[1:]
    if args[-1:] != ["--json"]:
        print("stub: expected --json", file=sys.stderr)
        return 2
    if args[0] == "--install-package":
        kind, source = args[1], Path(args[2])
        if "bad" in source.name:
            return fail("This file is not a valid package.")
        print(json.dumps({"ok": True, "kind": kind, "installed_to": f"/stub/tools/{kind}/{source.name}",
                          "version": None, "source": source.name}))
        return 0
    if MODE == "invalid":
        return fail("No Unity game data found.")
    if MODE == "crash":
        raise RuntimeError("stub preflight crash")
    if MODE == "slow":
        Path(os.environ["GAMEPORT_PREFLIGHT_PID"]).write_text(str(os.getpid()))
        time.sleep(30)
    answer = check("ready" if MODE == "slow" else MODE)
    print(json.dumps(answer, indent=1))
    return 0 if answer["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
