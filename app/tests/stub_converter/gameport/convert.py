"""Stand-in for gameport.convert that speaks the --progress-json contract, for testing Game Porter.

    GAMEPORT_CONVERTER_PATH=app/tests/stub_converter GAMEPORT_STUB=<mode> GamePorter --headless <in> <out>

Modes (GAMEPORT_STUB): built (default), no-summary, unsupported, failed, crash, slow, stubborn, quiet.
quiet is built with nothing on stderr after the first line and 0.5 s per stage: stdout events must still arrive
as they happen (the real converter logs to stderr only after a step is done).
built is the pre-M4 contract: no check events and none of the new done fields. The M4 modes add the checks on this
Mac (check events; evidence, attention, existing_saves and test_mode in done) and honour --no-boot-test:
  boot-tested     both checks pass
  check-failed    the shader check passes, the test start fails
  existing-saves  both checks unavailable (as in a sandbox without a GPU), and the real game has saves here
Every run writes its arguments to <output>/stub.argv. The stub's test-mode launcher only records that it ran.
Events are printed without flush on purpose: the app must make Python's output unbuffered.
"""
import json
import os
import signal
import sys
import time
from pathlib import Path

MODE = os.environ.get("GAMEPORT_STUB", "built")
EXIT = {"built": 0, "unsupported": 1, "failed": 2}
CHECK_MODES = ("boot-tested", "check-failed", "existing-saves")


def emit(**event):
    print(json.dumps(event))


def stage(name, message, progress):
    emit(event="stage", stage=name, message=message, progress=progress)
    if MODE != "quiet":
        print(f"[{name}] working", file=sys.stderr)
    time.sleep(3 if MODE in ("slow", "stubborn") else 0.5 if MODE == "quiet" else 0.2)


def write_reports(out, result, summary):
    report_md, report_json = out / "Stub-report.md", out / "Stub-report.json"
    report_md.write_text(f"# Stub: {result}\n")
    data = {"result": result, "profile": {"product": "Stub Game", "company": "Stub Co"}, "warnings": ["from report.json"]}
    if summary:
        data["summary"] = summary
    report_json.write_text(json.dumps(data))
    return str(report_md), str(report_json)


def write_test_mode(out):
    """The test-mode launcher next to the app. This one only records that it ran: it never starts anything."""
    folder = out / "Stub-test-mode"
    folder.mkdir(exist_ok=True)
    command = folder / "Play Stub in test mode.command"
    command.write_text('#!/bin/zsh\n'
                       '# Stub test-mode launcher: it only records that it ran.\n'
                       'mkdir -p "${0:A:h}/logs"\n'
                       'echo "stub test mode ran: ${0:A}" > "${0:A:h}/logs/stub-launch.log"\n')
    command.chmod(0o755)
    return str(command)


def run_checks(out, boot_test):
    """Stages and check events of the M4 checks; returns the new done fields."""
    if MODE == "existing-saves":
        stage("shader_check", "Skipping the graphics check (no GPU available)", 0.78)
        shaders = ("unavailable", "The graphics check needs this Mac's GPU, which is not available here.")
    else:
        stage("shader_check", "Checking the graphics effects on this Mac (6 of 12)", 0.78)
        stage("shader_check", "Checking the graphics effects on this Mac (12 of 12)", 0.88)
        shaders = ("passed", "All 12 graphics effects compiled with this Mac's Metal compiler (Apple M2).")
    if not boot_test:
        stage("boot_test", "Skipping the game test start", 0.9)
        boot = ("skipped", "The game was not test-started (turned off).")
    elif MODE == "existing-saves":
        stage("boot_test", "Skipping the game test start (protection not available)", 0.9)
        boot = ("unavailable", "The game was not test-started: the macOS sandbox that protects your saves "
                               "is not available here.")
    else:
        stage("boot_test", "Test-starting the game (a window opens for a few seconds)", 0.9)
        stage("boot_test", "Game started; watching it for a few seconds", 0.98)
        boot = (("passed", "The game started and loaded its first scene in a protected test run.")
                if MODE == "boot-tested" else
                ("failed", "The game quit before its first scene loaded (exit code 1). The test log is in "
                           "Stub-test-mode/boot-test/player.log."))
    for name, (state, message) in (("shaders", shaders), ("boot", boot)):
        emit(event="check", name=name, state=state, message=message)
    saves = (["~/Library/Application Support/Stub Co/Stub Game", "~/Library/Preferences/unity.Stub Co.Stub Game.plist"]
             if MODE == "existing-saves" else [])
    return {"evidence": "boot-tested" if boot[0] == "passed" else "built",
            "attention": "failed" in (shaders[0], boot[0]), "existing_saves": saves,
            "test_mode": write_test_mode(out)}


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if "--progress-json" not in sys.argv or len(args) != 2:
        print("stub: expected <input> <output> --progress-json", file=sys.stderr)
        return 2
    out = Path(args[1])
    out.mkdir(parents=True, exist_ok=True)
    (out / "stub.pid").write_text(str(os.getpid()))  # lets the tests check that Cancel really stopped it
    (out / "stub.argv").write_text("\n".join(sys.argv[1:]) + "\n")  # lets the tests check the options passed
    if MODE == "stubborn":
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    print(f"stub converter: mode={MODE} input={args[0]}", file=sys.stderr)

    stage("inspect", "Looking at the game", 0)
    print("this line is not JSON")
    emit(event="heartbeat")  # unknown event types are kept as log lines
    if MODE == "unsupported":
        md, js = write_reports(out, "unsupported", {"status": "Unsupported", "headline": "Stub Game can't be converted yet",
                                                     "what_we_did": ["Looked at the game"], "whats_missing": [],
                                                     "next_steps": ["Check back after an update"]})
        emit(event="done", result="unsupported", headline="Stub Game can't be converted yet",
             message="It was built with IL2CPP, which Game Porter doesn't handle yet.", app=None, report_md=md,
             report_json=js)
        return EXIT["unsupported"]
    stage("tools", "Finding the tools we need", 0.15)
    if MODE == "crash":
        raise RuntimeError("stub crash before any done event")
    stage("shaders", "Converting graphics for Metal – “quoted” ✓", 0.5)
    emit(event="warning", message="Windows-only plug-in not included: steam_api64.dll.")
    if MODE == "failed":
        print("Traceback (most recent call last):\n  ...\nValueError: stub failure", file=sys.stderr)
        emit(event="done", result="failed", headline="The conversion failed",
             message="A graphics file could not be converted.", app=None, report_md=None, report_json=None)
        return EXIT["failed"]
    stage("assemble", "Building the Mac app", 0.68 if MODE in CHECK_MODES else 0.9)
    app = out / "Stub.app"
    app.mkdir(exist_ok=True)
    checked = run_checks(out, "--no-boot-test" not in sys.argv) if MODE in CHECK_MODES else {}
    emit(event="warning", message="The Steam overlay")  # also in whats_missing: the app must list it only once
    headline = {"boot-tested": "Stub Game is converted and started correctly in a test run on this Mac.",
                "built": "Stub Game is converted and ready to try on this Mac."}
    summary = None if MODE == "no-summary" else {
        "status": "Built", "headline": "Stub Game is ready to play (from the summary)",
        "what_we_did": ["Converted 12 shaders", "Switched the game to Metal"],
        "whats_missing": ["The Steam overlay"], "next_steps": ["Open the game and play the first level"]}
    if checked:
        summary["headline"] = headline[checked["evidence"]]
        if checked["attention"]:
            summary["headline"] = "Stub Game is converted, but it did not start correctly in a test run."
            summary["next_steps"].insert(0, "Open Details or the report to see why the test start failed")
        if checked["existing_saves"]:
            summary["next_steps"].insert(0, "Stub Game already has saves on this Mac. Opening the converted app "
                                            "directly loads and changes them; test mode leaves them alone.")
    md, js = write_reports(out, "built", summary)
    stage("report", "Writing the report", 1)
    emit(event="done", result="built", headline="Stub Game is ready (from the done event)", message="",
         app=str(app), report_md=md, report_json=js, **checked)
    return EXIT["built"]


if __name__ == "__main__":
    sys.exit(main())
