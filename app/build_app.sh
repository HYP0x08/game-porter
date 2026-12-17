#!/bin/zsh
# Builds app/build/GamePorter.app from app/GamePorter/*.swift (no Xcode project needed).
#   zsh app/build_app.sh            development build: the app runs the converter in this checkout
#   zsh app/build_app.sh --bundle   standalone app: the converter and its helper programs are inside, so it works
#                                   anywhere, without this checkout (run zsh setup.sh first)
# app/build/ is git-ignored.
set -euo pipefail

bundle=0
case ${1:-} in
  "") ;;
  --bundle) bundle=1 ;;
  -h|--help) echo "usage: zsh app/build_app.sh [--bundle]"; exit 0 ;;
  *) echo "usage: zsh app/build_app.sh [--bundle]" >&2; exit 64 ;;
esac

here=${0:A:h}
repo=${here:h}
app=$here/build/GamePorter.app
# A writable module cache is required: swiftc fails without one in sandboxed shells.
cache=${TMPDIR:-/tmp}
cache=${cache%/}/gameporter-swift-cache

hlslcc=$repo/tools/hlslcc/build/hlslcc_cli
if (( bundle )) && [[ ! -x $hlslcc ]]; then
  echo "build_app.sh: the shader translator isn't built ($hlslcc). Run zsh setup.sh once, then build again." >&2
  exit 1
fi

rm -rf "$app"
mkdir -p "$app/Contents/MacOS" "$cache"

swiftc -parse-as-library -O \
  -target arm64-apple-macos13.0 \
  -module-cache-path "$cache" \
  -o "$app/Contents/MacOS/GamePorter" \
  "$here"/GamePorter/*.swift

plist=$app/Contents/Info.plist
cat > "$plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>CFBundleExecutable</key>
	<string>GamePorter</string>
	<key>CFBundleIdentifier</key>
	<string>local.gameporting.gameporter</string>
	<key>CFBundleName</key>
	<string>Game Porter</string>
	<key>CFBundleDisplayName</key>
	<string>Game Porter</string>
	<key>CFBundlePackageType</key>
	<string>APPL</string>
	<key>CFBundleShortVersionString</key>
	<string>0.4</string>
	<key>CFBundleVersion</key>
	<string>4</string>
	<key>LSMinimumSystemVersion</key>
	<string>13.0</string>
	<key>NSHighResolutionCapable</key>
	<true/>
	<key>NSPrincipalClass</key>
	<string>NSApplication</string>
</dict>
</plist>
EOF
if (( ! bundle )); then
  # With plutil, so any character in the path is escaped correctly.
  plutil -insert GamePortConverterPath -string "$repo/converter" "$plist"
fi
plutil -lint -s "$plist"

# The Metal checker (for the shader check) and the launcher that converted apps with built-in videos start with.
# A development build always rebuilds them; a standalone app takes them as they are.
metalcheck=$repo/tools/metalcheck/metalcheck
launcher=$repo/tools/launcher/gameport-launcher
if (( ! bundle )) || [[ ! -x $metalcheck ]]; then zsh "$repo/converter/helpers/build_metalcheck.sh"; fi
if (( ! bundle )) || [[ ! -x $launcher ]]; then zsh "$repo/converter/helpers/build_launcher.sh"; fi

if (( bundle )); then
  resources=$app/Contents/Resources
  # copy_clean <source folder> <destination folder> [rsync options]: without caches and Finder files
  copy_clean() {
    mkdir -p "$2"
    rsync -a --exclude __pycache__ --exclude '*.pyc' --exclude .DS_Store --exclude .claude "${@:3}" "$1/" "$2/"
  }
  copy_clean "$repo/converter/gameport" "$resources/converter/gameport"
  copy_clean "$repo/converter/il2cpp/lift" "$resources/converter/il2cpp/lift" --exclude test_sem.py
  copy_clean "$repo/converter/il2cpp/pehost/src" "$resources/converter/il2cpp/pehost/src"
  copy_clean "$repo/converter/il2cpp/pehost/tools" "$resources/converter/il2cpp/pehost/tools"
  copy_clean "$repo/converter/video-shader-project/Assets" "$resources/converter/video-shader-project/Assets"
  copy_clean "$repo/converter/video-shader-project/Packages" "$resources/converter/video-shader-project/Packages"
  mkdir -p "$resources/bin"
  cp "$hlslcc" "$metalcheck" "$launcher" "$resources/bin/"
  cp "$repo/LICENSE" "$repo/THIRD_PARTY_NOTICES.txt" "$resources/"

  # iced-x86, the disassembler for IL2CPP games. It works with any Python from 3.11 on.
  iced=("$repo"/tools/il2cpp/venv/lib/python*/site-packages/iced_x86(N/))
  if (( ${#iced} )); then
    copy_clean "$iced[1]" "$resources/pydeps/iced_x86"
    for info in "${iced[1]:h}"/iced_x86-*.dist-info(N/); do  # its version and license
      copy_clean "$info" "$resources/pydeps/${info:t}" --exclude direct_url.json --exclude RECORD
    done
  else
    echo "Note: iced-x86 isn't set up (zsh setup.sh), so this app can't convert IL2CPP games." >&2
  fi

  # Inside out: every program in the app, then the app itself.
  for binary in "$resources"/bin/*(.) "$resources"/pydeps/iced_x86/*.so(N.); do
    codesign --force --sign - "$binary"
  done
fi

codesign --force --sign - "$app"
codesign --verify --deep --strict "$app"
(( bundle )) && kind=standalone || kind=development
echo "Built $app ($kind)"
