#!/bin/zsh
# Packages the standalone GamePorter.app, any .app bundle, or a .zip archive into a verified macOS .dmg.
#   zsh app/build_dmg.sh [--rebuild]
#   zsh app/build_dmg.sh <input.app|input.zip> [output.dmg]
# app/build/ is a build product and is git-ignored.
set -euo pipefail

here=${0:A:h}
default_app=$here/build/GamePorter.app
default_dmg=$here/build/GamePorter.dmg

usage() {
  cat <<'EOF'
Usage:
  zsh app/build_dmg.sh [--rebuild]
  zsh app/build_dmg.sh <input.app|input.zip> [output.dmg]

With no input, app/build/GamePorter.dmg is made from the standalone app (app/build_app.sh --bundle), which is
built first when app/build/GamePorter.app is missing or is a development build.

Options:
  --rebuild   Always rebuild the standalone app first
  -h, --help  Show this help message
EOF
}

die() {
  echo "build_dmg.sh: $*" >&2
  exit 1
}

die_usage() {
  echo "build_dmg.sh: $*" >&2
  usage >&2
  exit 64
}

rebuild=0
typeset -a positional=()

while (( $# > 0 )); do
  case $1 in
    --rebuild)
      rebuild=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --)
      shift
      while (( $# > 0 )); do
        positional+=("$1")
        shift
      done
      ;;
    -*)
      die_usage "unknown option: $1"
      ;;
    *)
      positional+=("$1")
      shift
      ;;
  esac
done

if (( ${#positional[@]} > 2 )); then
  die_usage "too many arguments"
fi

if (( rebuild && ${#positional[@]} > 0 )); then
  die_usage "--rebuild cannot be combined with a custom input path"
fi

strip_trailing_slashes() {
  local p=$1
  while [[ $p == */ && $p != / ]]; do
    p=${p%/}
  done
  print -r -- "$p"
}

input=""
output=""

if (( ${#positional[@]} == 0 )); then
  input=$default_app
  output=$default_dmg
  # A development build only works with this checkout, so it is never packed.
  if (( rebuild )) || [[ ! -d $input/Contents/Resources/converter ]]; then
    echo "Building $input..."
    zsh "$here/build_app.sh" --bundle
  fi
  [[ -d $input ]] || die "expected app bundle not found after build: $input"
else
  input=$(strip_trailing_slashes "${positional[1]}")
  [[ -n $input ]] || die_usage "input path cannot be empty"
  [[ -e $input ]] || die "input not found: $input"
  input=${input:a}

  if (( ${#positional[@]} == 2 )); then
    output=$(strip_trailing_slashes "${positional[2]}")
    [[ -n $output ]] || die_usage "output path cannot be empty"
    output=${output:a}
  else
    case ${input:l} in
      *.app) output="${input:r}.dmg" ;;
      *.zip) output="${input:r}.dmg" ;;
      *) die "unsupported input (expected a .app bundle or .zip archive): $input" ;;
    esac
  fi
fi

if [[ -d $output ]]; then
  die_usage "output path is a directory: $output"
fi

if [[ ${output:l} != *.dmg ]]; then
  die_usage "output path must end with .dmg: $output"
fi

work=""
cleanup() {
  if [[ -n ${work:-} && -d $work ]]; then
    rm -rf "$work"
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

work=$(mktemp -d "${TMPDIR:-/tmp}/gameporter-dmg.XXXXXX")
stage=$work/stage
volname=""

case ${input:l} in
  *.app)
    [[ -d $input ]] || die "expected .app bundle to be a directory: $input"
    app_name=${input:t}
    volname=${app_name:r}
    mkdir -p "$stage"
    ditto "$input" "$stage/$app_name"
    ;;
  *.zip)
    [[ -f $input ]] || die "expected .zip archive to be a regular file: $input"
    mkdir -p "$stage"
    ditto -x -k "$input" "$stage"

    # macOS metadata is never packed: __MACOSX folders, ._ AppleDouble files and .DS_Store.
    found=$(find "$stage" -mindepth 1 \( -name '__MACOSX' -o -name '._*' -o -name '.DS_Store' \) -prune -print0) \
      || die "could not list the unpacked zip contents: $input"
    typeset -a metadata=(${(0)found})
    if (( ${#metadata[@]} > 0 )); then
      echo "Skipping ${#metadata[@]} macOS metadata item(s) (__MACOSX, ._*, .DS_Store)"
      rm -rf -- "${metadata[@]}"
    fi

    # A zip of one folder (e.g. "Game v1.2/") is unwrapped, so its contents sit at the top of the DMG.
    # An .app, a symlink, or a bare Contents/ folder is never unwrapped.
    while true; do
      typeset -a top=("$stage"/*(DN))
      if (( ${#top[@]} == 1 )) && [[ -d ${top[1]} && ! -L ${top[1]} \
          && ${top[1]:l} != *.app && ${top[1]:t} != Contents ]]; then
        stage=${top[1]}
      else
        break
      fi
    done

    typeset -a top=("$stage"/*(DN))
    (( ${#top[@]} > 0 )) || die "zip archive contains no files: $input"
    zip_name=${input:t}
    volname=${zip_name:r}
    ;;
  *)
    die "unsupported input (expected a .app bundle or .zip archive): $input"
    ;;
esac

# Every .app in the staged contents (an .app's own nested apps are not listed).
found=$(find "$stage" -mindepth 1 -type d -iname '*.app' -prune -print0) || die "could not search for .app bundles in: $input"
typeset -a apps=(${(0)found})

if (( ${#apps[@]} == 0 )); then
  if [[ -e $stage/Contents/Info.plist || -d $stage/Contents/MacOS ]]; then
    die "zip archive holds a bare Contents/ folder, not the .app itself (zipped without --keepParent?): $input; re-create it with: ditto -c -k --keepParent <name>.app <name>.zip"
  fi
  die "zip archive contains no .app bundle: $input"
fi

# The volume is named after the app when exactly one .app sits at the top of the image.
typeset -a top_apps=()
for item in "$stage"/*(DN/); do
  if [[ ${item:l} == *.app ]]; then
    top_apps+=("$item")
  fi
done
if (( ${#top_apps[@]} == 1 )); then
  app_name=${top_apps[1]:t}
  volname=${app_name:r}
fi

# Converted games carry third-party files (the Unity player, the game's data, Valve's Steam library).
typeset -a game_apps=()
for app in "${apps[@]}"; do
  if [[ -e $app/Contents/PlugIns/steam_api64.bundle || -e $app/Contents/PlugIns/steam_api.bundle \
      || -e $app/Contents/Frameworks/UnityPlayer.dylib || -d $app/Contents/Resources/Data ]]; then
    game_apps+=("${app:t}")
  fi
done
if (( ${#game_apps[@]} > 0 )); then
  echo "build_dmg.sh: warning: ${(j:, :)game_apps} looks like a converted game, so this DMG contains third-party game files; keep it private (don't share or upload it)." >&2
fi

if [[ -e $stage/Applications || -L $stage/Applications ]]; then
  echo "build_dmg.sh: warning: the zip already has an item named Applications at its top, so no /Applications link was added." >&2
else
  ln -s /Applications "$stage/Applications"
fi

mkdir -p "${output:h}"
tmp_dmg=$work/out.dmg

echo "Creating DMG ($volname) -> $output"
hdiutil create \
  -volname "$volname" \
  -srcfolder "$stage" \
  -fs HFS+ \
  -format UDZO \
  -ov \
  "$tmp_dmg"

# Verify before replacing, so a bad image never replaces an existing good one.
echo "Verifying the new image..."
hdiutil verify "$tmp_dmg" || die "DMG verification failed; $output was left unchanged"

mv -f "$tmp_dmg" "$output"
echo "Built and verified $output"
