#!/bin/zsh
# Tests for Game Porter: its headless mode and window model against the stub converter in stub_converter/, then the
# standalone app, copied away from this checkout.
#   zsh app/tests/run_tests.sh                                   (run zsh setup.sh once first)
#   GAMEPORT_TEST_GAME=<Windows game folder> zsh app/tests/run_tests.sh   also converts that game for real, with the
#                                                                development build and with the standalone app
# Both kinds of app are built; app/build/ ends up with the standalone one.
set -u
setopt no_bg_nice  # background jobs are not re-niced (not permitted in some sandboxes)

here=${0:A:h}
repo=${here:h:h}
app=$repo/app/build/GamePorter.app
bin=$app/Contents/MacOS/GamePorter
work=$(mktemp -d "${TMPDIR:-/tmp}/gameporter-tests.XXXXXX")
mkdir -p "$work/game"
failures=0

# Only what a test sets itself.
unset GAMEPORT_CONVERTER_PATH GAMEPORT_DATA_DIR GAMEPORT_HLSLCC GAMEPORT_METALCHECK GAMEPORT_LAUNCHER \
  GAMEPORT_LIFT_PYTHON GAMEPORT_LIFT_PYTHONPATH

# The Python the app picks (ConverterRunner.findPython).
python=""
for candidate in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
  if "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2> /dev/null; then python=$candidate; break; fi
done
[[ -n $python ]] || { echo "Python 3.10 or newer is needed: brew install python"; exit 1; }

zsh "$repo/app/build_app.sh" > "$work/build.log" 2>&1 || { cat "$work/build.log"; echo "FAIL build"; exit 1; }

# run <name> <stub mode> [headless options]... : runs headless against the stub, output in $work/<name>.log,
# exit code in $code. The stub writes the arguments it got to $work/out-<name>/stub.argv.
run() {
  GAMEPORT_CONVERTER_PATH=$here/stub_converter GAMEPORT_STUB=$2 "$bin" --headless "${@:3}" "$work/game" \
    "$work/out-$1" > "$work/$1.log" 2>&1
  code=$?
}

# expect <name> <exit code> [+text | -text]... : +text must appear in the log, -text must not
expect() {
  local name=$1 want=$2 ok=1 p
  shift 2
  [[ $code == $want ]] || { echo "  exit code $code, expected $want"; ok=0; }
  for p in "$@"; do
    if [[ $p == +* ]]; then
      grep -qF -- "${p#+}" "$work/$name.log" || { echo "  missing: ${p#+}"; ok=0; }
    else
      grep -qF -- "${p#-}" "$work/$name.log" && { echo "  unexpected: ${p#-}"; ok=0; }
    fi
  done
  if (( ok )); then echo "PASS $name"; else echo "FAIL $name (log: $work/$name.log)"; failures=$((failures + 1)); fi
}

# cancel_test <name> <stub mode> <expected exit code>: sends SIGINT after 1 s, as the Cancel button does
cancel_test() {
  GAMEPORT_CONVERTER_PATH=$here/stub_converter GAMEPORT_STUB=$2 "$bin" --headless "$work/game" "$work/out-$1" \
    > "$work/$1.log" 2>&1 &
  local pid=$!
  sleep 1
  kill -INT $pid
  wait $pid
  code=$?
  if kill -0 "$(cat "$work/out-$1/stub.pid")" 2> /dev/null; then echo "  the converter is still running"; code=-1; fi
}

run built built
expect built 0 '+stage    inspect 0% Looking at the game' '+log      this line is not JSON' \
  '+log      {"event": "heartbeat"}' '+stderr   [tools] working' '+stage    shaders 50% Converting graphics for Metal – “quoted” ✓' \
  '+warning  Windows-only plug-in not included: steam_api64.dll.' '+done     built:' '+exited   code 0' \
  '+headline Stub Game is ready to play (from the summary)' '+  - Converted 12 shaders' '+  - The Steam overlay' \
  '+  - Open the game and play the first level' "+app      $work/out-built/Stub.app" '+report   ' \
  '+evidence=- attention=false existing_saves=0 test_mode=-' '-check    ' '-evidence ' '-checks on this Mac:' \
  '-test mode '  # a pre-M4 done event: nothing was checked

if [[ $(grep -cF -- '  - The Steam overlay' "$work/built.log") == 1 ]]; then echo "PASS warnings-deduplicated"
else echo "FAIL warnings-deduplicated"; failures=$((failures + 1)); fi

# Events must arrive while the converter runs, not all at the end (the stub never flushes its output).
first=$(awk '/stage    inspect/ {print $1+0; exit}' "$work/built.log")
last=$(awk '/done     built/ {print $1+0; exit}' "$work/built.log")
if (( last - first > 0.8 )); then echo "PASS streaming (first stage ${first}s, done ${last}s)"
else echo "FAIL streaming (first stage ${first}s, done ${last}s)"; failures=$((failures + 1)); fi

# The same with nothing on stderr: stdout must not wait for stderr (FileHandle.bytes read the pipes in turn).
run quiet quiet
first=$(awk '/stage    inspect/ {print $1+0; exit}' "$work/quiet.log")
last=$(awk '/stage    assemble/ {print $1+0; exit}' "$work/quiet.log")
if (( code == 0 && last - first > 1.2 )); then echo "PASS streaming-quiet (inspect ${first}s, assemble ${last}s)"
else echo "FAIL streaming-quiet (exit $code, inspect ${first}s, assemble ${last}s)"; failures=$((failures + 1)); fi

run no-summary no-summary
expect no-summary 0 '+headline Stub Game is ready (from the done event)' '-what we did:' '+warnings:'

# M4: the checks on this Mac and the new done fields.
run boot-tested boot-tested
expect boot-tested 0 "+check    shaders passed: All 12 graphics effects compiled with this Mac's Metal compiler" \
  '+check    boot passed: The game started and loaded its first scene in a protected test run.' \
  "+evidence=boot-tested attention=false existing_saves=0 test_mode=$work/out-boot-tested/Stub-test-mode/" \
  '+headline Stub Game is converted and started correctly in a test run on this Mac.' '+evidence boot-tested' \
  '+checks on this Mac:' "+  - ✓ shaders passed: All 12 graphics effects" '+  - ✓ boot passed: The game started' \
  "+test mode $work/out-boot-tested/Stub-test-mode/Play Stub in test mode.command" '-needs attention' \
  '-existing saves:' '-stub test mode ran'
# "Checks on this Mac" comes right after "What we did", as on the result screen.
if [[ $(grep -A3 -x 'checks on this Mac:' "$work/boot-tested.log" | tail -1) == "what's missing:" ]] &&
   [[ $(grep -B3 -x 'checks on this Mac:' "$work/boot-tested.log" | head -1) == 'what we did:' ]]; then
  echo "PASS checks-section-order"
else echo "FAIL checks-section-order"; failures=$((failures + 1)); fi

run check-failed check-failed  # built (exit 0) even though a check failed
expect check-failed 0 '+check    boot failed: The game quit before its first scene loaded' \
  '+evidence=built attention=true' '+evidence built – needs attention: a check failed' \
  '+headline Stub Game is converted, but it did not start correctly in a test run.' \
  '+  - ✓ shaders passed:' '+  - ⚠ boot failed: The game quit'

run existing-saves existing-saves
expect existing-saves 0 '+evidence=built attention=false existing_saves=2' '+evidence built' '-needs attention' \
  '+  - – shaders unavailable: The graphics check needs' '+  - – boot unavailable: The game was not test-started' \
  '+existing saves:' '+  - ~/Library/Application Support/Stub Co/Stub Game' \
  '+  - ~/Library/Preferences/unity.Stub Co.Stub Game.plist' '+test mode '

# --no-boot-test reaches the converter, which then skips the test start; without it, it is not passed.
run no-boot-test boot-tested --no-boot-test
expect no-boot-test 0 '+check    boot skipped: The game was not test-started (turned off).' '+evidence built' \
  '+stage    boot_test 90% Skipping the game test start' '-check    boot passed'
if grep -qx -- --no-boot-test "$work/out-no-boot-test/stub.argv" && ! grep -q -- --no-boot-test "$work/out-boot-tested/stub.argv"
then echo "PASS no-boot-test-argv"
else echo "FAIL no-boot-test-argv"; failures=$((failures + 1)); fi

# --allow-missing-packages reaches the converter, alone or with --no-boot-test; without it, it is not passed.
run allow-missing built --allow-missing-packages
expect allow-missing 0 '+done     built:'
run allow-missing-no-boot boot-tested --no-boot-test --allow-missing-packages
expect allow-missing-no-boot 0 '+check    boot skipped'
if grep -qx -- --allow-missing-packages "$work/out-allow-missing/stub.argv" &&
   ! grep -q -- --no-boot-test "$work/out-allow-missing/stub.argv" &&
   grep -qx -- --allow-missing-packages "$work/out-allow-missing-no-boot/stub.argv" &&
   grep -qx -- --no-boot-test "$work/out-allow-missing-no-boot/stub.argv" &&
   ! grep -q -- --allow-missing-packages "$work/out-built/stub.argv"
then echo "PASS allow-missing-packages-argv"
else echo "FAIL allow-missing-packages-argv"; failures=$((failures + 1)); fi

run unsupported unsupported
expect unsupported 1 '+result   unsupported' "+headline Stub Game can't be converted yet" \
  "+message  It was built with IL2CPP, which Game Porter doesn't handle yet." '+  - Check back after an update' \
  '+report   ' '-app      '

run failed failed
expect failed 2 '+result   failed' '+headline The conversion failed' '+message  A graphics file could not be converted.' \
  '+stderr   ValueError: stub failure' '-report   ' '-app      '

run crash crash
expect crash 1 '+result   failed' '+headline The conversion stopped unexpectedly' '+stderr   RuntimeError: stub crash' \
  '+exited   code 1'

cancel_test cancel slow
expect cancel 130 '+exited   code 130 (cancelled)' '+result   cancelled' '+stderr   KeyboardInterrupt' \
  '-stage    tools'

cancel_test cancel-forced stubborn  # ignores SIGINT, so it is stopped with SIGTERM after 5 s
expect cancel-forced 143 '+exited   code 143 (cancelled)' '+result   cancelled'

GAMEPORT_CONVERTER_PATH=$work/nowhere "$bin" --headless "$work/game" "$work/out" > "$work/no-converter.log" 2>&1
code=$?
expect no-converter 2 '+headline The conversion could not start' "+$work/nowhere"

"$bin" --headless only-one-argument > "$work/usage.log" 2>&1
code=$?
expect usage 64 '+usage: GamePorter --headless'

# The window's model, driven through stub runs without a window server; each screen is saved as a PNG.
snapshots=$repo/app/build/snapshots
mkdir -p "$snapshots"
cache=${TMPDIR:-/tmp}
if swiftc -parse-as-library -target arm64-apple-macos13.0 -module-cache-path "${cache%/}/gameporter-swift-cache" \
    -o "$work/UISnapshots" "$repo"/app/GamePorter/{Preflight,ConverterRunner,ConversionResult,ConversionModel,Views}.swift \
    "$here/UISnapshots.swift" > "$work/ui-build.log" 2>&1; then
  GAMEPORT_CONVERTER_PATH=$here/stub_converter "$work/UISnapshots" "$work/game" "$work" "$snapshots" > "$work/ui.log" 2>&1
  code=$?
  cat "$work/ui.log"
  (( code == 0 )) && echo "PASS ui (screens in $snapshots)" || { echo "FAIL ui"; failures=$((failures + 1)); }
else
  echo "FAIL ui (could not build; see $work/ui-build.log)"; failures=$((failures + 1))
fi

# check <name> <command>... : passes when the command succeeds; its output is in $work/<name>.log
check() {
  if "${@:2}" > "$work/$1.log" 2>&1; then echo "PASS $1"
  else echo "FAIL $1"; sed 's/^/  /' "$work/$1.log" | tail -15; failures=$((failures + 1)); fi
}

# A real game with the converter in this checkout, through the Info.plist path (no override). Its test start is
# skipped, so the tests never start a real game.
game=${GAMEPORT_TEST_GAME:-$repo/samples/lantern-run/builds/windows}
if [[ -d $game ]]; then
  "$bin" --headless --no-boot-test "${game:A}" "$work/real" > "$work/real.log" 2>&1
  code=$?
  expect real 0 '+result   built' '+done     built:' '+app      ' '+check    boot skipped'
else
  echo "SKIP real (no Windows game here; name one with GAMEPORT_TEST_GAME=<folder>)"
fi

# --- The standalone app: built with --bundle, copied away from this checkout and run there. ---
no_repo_paths() {  # nothing in the app names this checkout or the home folder it was built in
  ! plutil -extract GamePortConverterPath raw "$app/Contents/Info.plist" > /dev/null 2>&1 || { echo "GamePortConverterPath is set"; return 1; }
  ! grep -rlF -e "$repo" -e "$HOME/" "$app"
}
no_leftovers() { [[ -z $(find "$1" \( -name __pycache__ -o -name '*.pyc' -o -name .DS_Store -o -name local.json \) -print) ]] }

if zsh "$repo/app/build_app.sh" --bundle > "$work/standalone-build.log" 2>&1; then
  echo "PASS standalone-build"
  check standalone-signature codesign --verify --deep --strict "$app"
  check standalone-no-repo-paths no_repo_paths
  check standalone-no-leftovers no_leftovers "$app"

  moved="$work/Some Folder/GamePorter.app"
  mkdir -p "${moved:h}"
  ditto "$app" "$moved"
  resources=$moved/Contents/Resources
  data=$work/data
  mkdir -p "$data" "$work/home/Library/Application Support/Game Porter" "$work/mono" "$work/il2cpp"
  # Two tiny Windows games, for a Unity version that doesn't exist (the first) and an IL2CPP one.
  (cd "$repo/converter" && PYTHONDONTWRITEBYTECODE=1 "$python" - "$work" <<'EOF'
import sys
from pathlib import Path
from tests.test_il2cpp import il2cpp_game
from tests.test_inspect import windows_game
windows_game(Path(sys.argv[1]) / "mono", 22, "2022.3.999f1")
il2cpp_game(Path(sys.argv[1]) / "il2cpp")
EOF
  ) || { echo "FAIL standalone-games"; failures=$((failures + 1)); }

  # standalone <name> <variable=value>... : converts the first game with the moved app, from / and with no other
  # environment
  standalone() {
    (cd / && env -i HOME="$HOME" TMPDIR="${TMPDIR:-/tmp}" "${@:2}" "$moved/Contents/MacOS/GamePorter" --headless \
      --no-boot-test "$work/mono/Game" "$work/out-$1") > "$work/$1.log" 2>&1
    code=$?
  }
  standalone standalone-converts GAMEPORT_DATA_DIR="$data"
  expect standalone-converts 2 '+stage    inspect' '+This game needs Unity 2022.3.999f1' '+report   '

  # Settings come from GAMEPORT_DATA_DIR, else from Application Support (here in a home folder made for the test).
  print '{' > "$data/local.json"
  standalone standalone-data-dir GAMEPORT_DATA_DIR="$data"
  expect standalone-data-dir 2 "+The settings file $data/local.json could not be read"
  rm "$data/local.json"
  print '{' > "$work/home/Library/Application Support/Game Porter/local.json"
  standalone standalone-default-data-dir CFFIXED_USER_HOME="$work/home"
  expect standalone-default-data-dir 2 "+$work/home/Library/Application Support/Game Porter/local.json could not be read"

  # What the moved converter finds is all inside the moved app.
  inside() {
    cd "$resources/converter" && env -i HOME="$HOME" TMPDIR="${TMPDIR:-/tmp}" PATH=/usr/bin:/bin:/usr/sbin:/sbin \
      PYTHONDONTWRITEBYTECODE=1 GAMEPORT_DATA_DIR="$data" "$python" "$@"
  }
  tools_inside() (
    inside - "$resources" <<'EOF'
import subprocess, sys
from pathlib import Path
from gameport import il2cpp, preflight, tools, validate, video_shader
resources = Path(sys.argv[1]).resolve()
found = {"hlslcc": tools.find_hlslcc(), "metalcheck": validate.find_metalcheck(), "launcher": tools.find_launcher(),
         "lift": il2cpp.LIFT / "lift.py", "pehost": il2cpp.PEHOST / "src/pe.c",
         "video shader project": video_shader.TEMPLATE / "Packages/manifest.json"}
if (resources / "pydeps").is_dir():
    found["iced-x86"] = il2cpp.find_build_tools()["lift_pythonpath"]
for name, path in found.items():
    print(name, path)
    assert path and Path(path).exists() and Path(path).resolve().is_relative_to(resources), name
usage = subprocess.run([found["hlslcc"]], capture_output=True, text=True)
assert usage.returncode == 2 and "usage: hlslcc_cli" in usage.stderr, usage
lifter = il2cpp.find_build_tools() if "iced-x86" in found else None
if lifter:
    subprocess.run([lifter["lift_python"], il2cpp.LIFT / "lift.py", "--help"], check=True, capture_output=True,
                   env=il2cpp.lift_env(lifter["lift_pythonpath"]))
EOF
  )
  check standalone-tools tools_inside
  preflight_inside() (
    inside -m gameport.preflight "$work/il2cpp/Game" --json > "$work/standalone-preflight.json"
    (( $? <= 1 )) || { cat "$work/standalone-preflight.json"; return 1; }
    "$python" - "$work/standalone-preflight.json" "$resources" <<'EOF'
import json, sys
from pathlib import Path
status = {r["id"]: r["status"] for r in json.load(open(sys.argv[1]))["requirements"]}
print(status)
assert status["hlslcc"] == "ready"
# Without the game's Unity (or iced-x86 in the app) the rest can only be "missing".
assert status["il2cpp_toolchain"] == "ready" or not (Path(sys.argv[2]) / "pydeps").is_dir()
EOF
  )
  check standalone-preflight preflight_inside

  if [[ -d $game ]]; then
    (cd / && env -i HOME="$HOME" TMPDIR="${TMPDIR:-/tmp}" GAMEPORT_DATA_DIR="$data" "$moved/Contents/MacOS/GamePorter" \
      --headless --no-boot-test "${game:A}" "$work/standalone-real-out") > "$work/standalone-real.log" 2>&1
    code=$?
    expect standalone-real 0 '+result   built' '+app      ' '+check    boot skipped'
  else
    echo "SKIP standalone-real (no Windows game here; name one with GAMEPORT_TEST_GAME=<folder>)"
  fi

  # Running it changed nothing inside the app: a __pycache__ would break the signature.
  check standalone-still-signed codesign --verify --deep --strict "$moved"
  check standalone-still-clean no_leftovers "$moved"
else
  tail -5 "$work/standalone-build.log"
  echo "FAIL standalone-build"; failures=$((failures + 1))
fi

echo
(( failures == 0 )) && echo "All tests passed. Logs: $work" || echo "$failures test(s) failed. Logs: $work"
exit $(( failures > 0 ))
