#!/bin/zsh
# Tests for app/build_dmg.sh (.app wrapping, .zip wrapping, verification, warnings, and error handling).
#   zsh app/tests/test_build_dmg.sh
# The wrap-* tests need the real hdiutil (create, attach), which a sandbox may block. The other tests stop
# before hdiutil or use a stand-in hdiutil written into the test's own temporary folder.
set -u

here=${0:A:h}
repo=${here:h:h}
script=$repo/app/build_dmg.sh

[[ -x $script ]] || { echo "Missing executable script: $script" >&2; exit 1; }

work=$(mktemp -d "${TMPDIR:-/tmp}/gameporter-dmg-tests.XXXXXX")
typeset -a active_mounts=()
passes=0
failures=0

detach_mount() {
  local mnt=$1
  if mount | grep -qF " on $mnt "; then
    hdiutil detach "$mnt" -quiet || hdiutil detach "$mnt" -force -quiet || true
  fi
}

cleanup() {
  local mnt
  for mnt in "${active_mounts[@]}"; do
    detach_mount "$mnt"
  done
  rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

pass() {
  echo "PASS $1"
  passes=$((passes + 1))
}

fail() {
  echo "FAIL $1: $2"
  failures=$((failures + 1))
}

# An ad hoc signed app whose executable is a copy of /usr/bin/true, so the signature check inside the DMG means something.
make_dummy_app() {
  local dest=$1
  mkdir -p "$dest/Contents/MacOS"
  cat > "$dest/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key>
  <string>local.gameporting.test.dummy</string>
  <key>CFBundleName</key>
  <string>Dummy</string>
  <key>CFBundleExecutable</key>
  <string>Dummy</string>
</dict>
</plist>
EOF
  cp /usr/bin/true "$dest/Contents/MacOS/Dummy"
  codesign -f -s - "$dest" > /dev/null 2>&1 || echo "note: could not sign $dest" >&2
}

# A stand-in hdiutil: "create" writes a placeholder file, "verify" exits with $FAKE_HDIUTIL_VERIFY_RC (default 0).
fakebin=$work/fakebin
mkdir -p "$fakebin"
cat > "$fakebin/hdiutil" <<'EOF'
#!/bin/zsh
case $1 in
  create) print -r -- "new image" > "${@[-1]}" ;;
  verify) exit ${FAKE_HDIUTIL_VERIFY_RC:-0} ;;
  *) echo "hdiutil stand-in: unsupported command: $1" >&2; exit 2 ;;
esac
EOF
chmod +x "$fakebin/hdiutil"

# inspect_dmg <test name> <dmg> <expected top-level entries...>
# Verifies the image, checks it is UDZO, mounts it read-only, and compares its visible top-level entries
# with the expected ones. Every expected .app must keep its executable and pass a strict signature check.
inspect_dmg() {
  local name=$1 dmg=$2
  shift 2
  local -a expected=("$@")
  local mnt="$work/mnt-$name"
  mkdir -p "$mnt"

  if [[ ! -f $dmg ]]; then
    fail "$name" "DMG was not created at $dmg"
    return
  fi

  if ! hdiutil verify "$dmg" > "$work/$name-verify.log" 2>&1; then
    fail "$name" "hdiutil verify failed (see $work/$name-verify.log)"
    return
  fi

  local format
  format=$(hdiutil imageinfo -plist "$dmg" 2> "$work/$name-imageinfo.log" | plutil -extract Format raw -o - - 2>> "$work/$name-imageinfo.log")
  if [[ $format != UDZO ]]; then
    fail "$name" "image format is '$format', expected UDZO (see $work/$name-imageinfo.log)"
    return
  fi

  active_mounts+=("$mnt")
  if ! hdiutil attach -nobrowse -readonly -mountpoint "$mnt" "$dmg" > "$work/$name-attach.log" 2>&1; then
    fail "$name" "hdiutil attach failed (see $work/$name-attach.log)"
    return
  fi

  local ok=1 err="" entry
  local -a actual=("$mnt"/*(N:t))
  actual=("${(@o)actual}")
  local -a want=("${(@o)expected}")
  if [[ "${actual[*]}" != "${want[*]}" ]]; then
    ok=0; err="top-level entries are '${actual[*]}', expected '${want[*]}'"
  elif [[ ! -L "$mnt/Applications" ]]; then
    ok=0; err="missing Applications symlink"
  elif [[ $(readlink "$mnt/Applications") != "/Applications" ]]; then
    ok=0; err="Applications symlink points to '$(readlink "$mnt/Applications")', expected '/Applications'"
  else
    for entry in "${expected[@]}"; do
      [[ $entry == *.app ]] || continue
      if [[ ! -x "$mnt/$entry/Contents/MacOS/Dummy" ]]; then
        ok=0; err="missing executable inside '$entry'"; break
      elif ! codesign --verify --deep --strict "$mnt/$entry" > "$work/$name-codesign.log" 2>&1; then
        ok=0; err="signature check failed for '$entry' (see $work/$name-codesign.log)"; break
      fi
    done
  fi

  if ! hdiutil detach "$mnt" -quiet; then
    ok=0; err="${err:+$err; }hdiutil detach failed"
  fi
  if mount | grep -qF " on $mnt "; then
    ok=0; err="${err:+$err; }mountpoint still mounted after detach"
  fi

  if (( ok )); then
    pass "$name"
  else
    fail "$name" "$err"
  fi
}

# --- Test 1: Wrap a dummy .app (with spaces in name and trailing slash) ---
dummy_app="$work/Dummy App.app"
make_dummy_app "$dummy_app"
app_dmg="$work/out/Dummy App.dmg"

if zsh "$script" "$dummy_app/" "$app_dmg" > "$work/app.log" 2>&1; then
  inspect_dmg "wrap-app" "$app_dmg" "Applications" "Dummy App.app"
else
  fail "wrap-app" "build_dmg.sh exited $? ($(tail -n 3 "$work/app.log"))"
fi

# --- Test 2: Wrap a .zip with a .app and a real __MACOSX folder (default output path) ---
# Info-ZIP's zip keeps __MACOSX/junk.txt as a plain file, so ditto -x -k extracts the folder and the
# script itself must leave it out.
zip_src="$work/zip-src"
mkdir -p "$zip_src/__MACOSX"
make_dummy_app "$zip_src/ZippedApp.app"
echo "metadata" > "$zip_src/__MACOSX/junk.txt"
zip_file="$work/ZippedApp.zip"
(cd "$zip_src" && zip -qry "$zip_file" ZippedApp.app __MACOSX)

if zsh "$script" "$zip_file" > "$work/zip-app.log" 2>&1; then
  inspect_dmg "wrap-zip-app" "$work/ZippedApp.dmg" "Applications" "ZippedApp.app"
else
  fail "wrap-zip-app" "build_dmg.sh exited $? ($(tail -n 3 "$work/zip-app.log"))"
fi

# --- Test 3: Wrap a .zip containing a nested .app inside a wrapper folder ---
nested_src="$work/nested-src"
mkdir -p "$nested_src/ReleaseFolder"
make_dummy_app "$nested_src/ReleaseFolder/NestedApp.app"
nested_zip="$work/NestedRelease.zip"
nested_dmg="$work/NestedRelease-custom.dmg"
ditto -c -k "$nested_src" "$nested_zip"

if zsh "$script" "$nested_zip" "$nested_dmg" > "$work/zip-nested.log" 2>&1; then
  inspect_dmg "wrap-zip-nested-app" "$nested_dmg" "Applications" "NestedApp.app"
else
  fail "wrap-zip-nested-app" "build_dmg.sh exited $? ($(tail -n 3 "$work/zip-nested.log"))"
fi

# --- Test 4: Wrap a .zip whose wrapper folder holds a .app plus other files; nothing may be dropped ---
# The top-level .DS_Store and __MACOSX must be ignored, so the single "Release" folder is unwrapped.
extra_src="$work/extra-src"
mkdir -p "$extra_src/Release/docs" "$extra_src/__MACOSX"
make_dummy_app "$extra_src/Release/Game.app"
echo "read me" > "$extra_src/Release/README.txt"
echo "license" > "$extra_src/Release/docs/LICENSE.txt"
echo "finder" > "$extra_src/.DS_Store"
echo "metadata" > "$extra_src/__MACOSX/junk.txt"
extra_zip="$work/GameRelease.zip"
extra_dmg="$work/GameRelease.dmg"
(cd "$extra_src" && zip -qry "$extra_zip" .DS_Store __MACOSX Release)

if zsh "$script" "$extra_zip" "$extra_dmg" > "$work/zip-extra.log" 2>&1; then
  inspect_dmg "wrap-zip-extra-files" "$extra_dmg" "Applications" "Game.app" "README.txt" "docs"
else
  fail "wrap-zip-extra-files" "build_dmg.sh exited $? ($(tail -n 3 "$work/zip-extra.log"))"
fi

# --- Test 5: Error handling (these stop before hdiutil) ---
expect_error() {
  local name=$1 want_code=$2 want_text=$3
  shift 3
  local log="$work/err-$name.log"
  zsh "$script" "$@" > "$log" 2>&1
  local got=$?
  if (( got != want_code )); then
    fail "error-$name" "exit code $got, expected $want_code ($(tail -n 3 "$log"))"
  elif ! grep -qiF -- "$want_text" "$log"; then
    fail "error-$name" "expected '$want_text' in output: $(cat "$log")"
  else
    pass "error-$name"
  fi
}

echo "not an app" > "$work/readme.txt"

# A zip with plain files only.
plain_src="$work/plain-src"
mkdir -p "$plain_src/docs"
echo "hello world" > "$plain_src/docs/README.txt"
ditto -c -k "$plain_src" "$work/PlainArchive.zip"

# A zip of an app's insides (made without --keepParent): Contents/ sits at the top, with no .app around it.
make_dummy_app "$work/Bare.app"
ditto -c -k "$work/Bare.app" "$work/Bare.zip"

# Each expected text is printed only by that error (never by the usage text).
expect_error "missing-input" 1 "input not found" "$work/does-not-exist.app"
expect_error "unsupported-input" 1 "unsupported input" "$work/readme.txt"
expect_error "unknown-flag" 64 "unknown option: --bogus" "--bogus"
expect_error "too-many-args" 64 "too many arguments" "$dummy_app" "$work/a.dmg" "extra"
expect_error "rebuild-with-input" 64 "cannot be combined with a custom input path" "--rebuild" "$dummy_app"
expect_error "bad-output-ext" 64 "output path must end with .dmg" "$dummy_app" "$work/output.iso"
expect_error "zip-no-app" 1 "contains no .app bundle" "$work/PlainArchive.zip" "$work/PlainArchive.dmg"
expect_error "zip-bare-contents" 1 "--keepParent" "$work/Bare.zip" "$work/Bare.dmg"

# --- Test 6: A failed verify leaves the previous DMG untouched (stand-in hdiutil) ---
keep_dir="$work/keep"
keep_dmg="$keep_dir/Keep.dmg"
mkdir -p "$keep_dir"
print -r -- "old image" > "$keep_dmg"
PATH="$fakebin:$PATH" FAKE_HDIUTIL_VERIFY_RC=1 zsh "$script" "$dummy_app" "$keep_dmg" > "$work/keep.log" 2>&1
got=$?
typeset -a keep_files=("$keep_dir"/*(DN:t))
if (( got == 0 )); then
  fail "verify-failure-keeps-old-dmg" "build_dmg.sh exited 0 although verification failed"
elif [[ ! -f $keep_dmg || $(<"$keep_dmg") != "old image" ]]; then
  fail "verify-failure-keeps-old-dmg" "the previous DMG was replaced or removed"
elif [[ "${keep_files[*]}" != "Keep.dmg" ]]; then
  fail "verify-failure-keeps-old-dmg" "unexpected files left beside the DMG: ${keep_files[*]}"
elif ! grep -qF "verification failed" "$work/keep.log"; then
  fail "verify-failure-keeps-old-dmg" "no verification error in output: $(cat "$work/keep.log")"
else
  pass "verify-failure-keeps-old-dmg"
fi

# --- Test 7: Converted games get a keep-it-private warning; other apps don't (stand-in hdiutil) ---
warn_text="third-party game files"
warn_err=""
for marker in Contents/PlugIns/steam_api64.bundle Contents/Frameworks/UnityPlayer.dylib Contents/Resources/Data; do
  game_dir="$work/games/${marker:t:r}"
  make_dummy_app "$game_dir/Game.app"
  if [[ $marker == *.dylib ]]; then
    mkdir -p "$game_dir/Game.app/${marker:h}" && : > "$game_dir/Game.app/$marker"
  else
    mkdir -p "$game_dir/Game.app/$marker"
  fi
  if ! PATH="$fakebin:$PATH" zsh "$script" "$game_dir/Game.app" "$game_dir/Game.dmg" > "$game_dir/log" 2>&1; then
    warn_err="${warn_err:+$warn_err; }$marker: build_dmg.sh failed ($(tail -n 1 "$game_dir/log"))"
  elif ! grep -qF "$warn_text" "$game_dir/log"; then
    warn_err="${warn_err:+$warn_err; }$marker: no warning"
  elif (( $(grep -cF "$warn_text" "$game_dir/log") != 1 )); then
    warn_err="${warn_err:+$warn_err; }$marker: warning printed more than once"
  fi
done
[[ -z $warn_err ]] && pass "warn-converted-game" || fail "warn-converted-game" "$warn_err"

if ! PATH="$fakebin:$PATH" zsh "$script" "$dummy_app" "$work/plain-app.dmg" > "$work/plain-app.log" 2>&1; then
  fail "no-warning-plain-app" "build_dmg.sh failed ($(tail -n 1 "$work/plain-app.log"))"
elif grep -qF "$warn_text" "$work/plain-app.log"; then
  fail "no-warning-plain-app" "warned about a plain app: $(cat "$work/plain-app.log")"
else
  pass "no-warning-plain-app"
fi

# --- Test 8: Help flag ---
if zsh "$script" --help > "$work/help.log" 2>&1 && grep -qF "Usage:" "$work/help.log"; then
  pass "help"
else
  fail "help" "--help did not print usage"
fi

echo
echo "$passes passed, $failures failed."
exit $(( failures > 0 ))
