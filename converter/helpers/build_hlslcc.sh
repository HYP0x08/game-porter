#!/bin/zsh
# Build the shader translator: Unity's HLSLcc (MIT, with bstrlib under BSD-3-Clause) plus our command-line driver
# hlslcc_cli.cpp. Command Line Tools only; Xcode is not needed.
# Output: tools/hlslcc/build/hlslcc_cli (tools/ is not tracked).
#   zsh converter/helpers/build_hlslcc.sh [--asan] [SOURCE]
# SOURCE: an HLSLcc checkout that is already on this Mac (only read). Without it, tools/hlslcc/src is used, and
# downloaded from GitHub at the pinned commit when it isn't there.
# --asan: also build hlslcc_cli_asan, a debug version with AddressSanitizer.
set -eu
here=${0:A:h}
root=${here:h:h}
url=https://github.com/Unity-Technologies/HLSLcc.git
commit=3ea1fcd6bd0ac445bc078de0bf32f0950188577b
out=$root/tools/hlslcc/build

asan=0 src=""
for arg in "$@"; do
  case $arg in
    --asan) asan=1 ;;
    -*) print -u2 "usage: zsh converter/helpers/build_hlslcc.sh [--asan] [HLSLcc source folder]"; exit 64 ;;
    *) src=${arg:A} ;;
  esac
done

work=""
trap '[[ -z $work ]] || rm -rf "$work"' EXIT
if [[ -z $src ]]; then
  src=$root/tools/hlslcc/src
  if [[ ! -f $src/include/hlslcc.h ]]; then
    [[ ! -e $src ]] || { print -u2 "$src is there but isn't a complete HLSLcc checkout; remove it and run this again"; exit 1; }
    print "downloading HLSLcc ${commit[1,12]} from $url"
    mkdir -p "${src:h}"
    work=$(mktemp -d "${src:h}/.download.XXXXXX")  # moved into place only when complete
    git init --quiet "$work/src"
    git -C "$work/src" fetch --quiet --depth 1 "$url" "$commit" \
      || { print -u2 "couldn't download HLSLcc; with a copy already on this Mac: build_hlslcc.sh <folder>"; exit 1; }
    git -C "$work/src" -c advice.detachedHead=false checkout --quiet FETCH_HEAD
    mv "$work/src" "$src"
  fi
fi
[[ -f $src/include/hlslcc.h && -d $src/src/cbstring ]] || { print -u2 "$src is not an HLSLcc checkout"; exit 1; }
if [[ -e $src/.git ]]; then
  have=$(git -C "$src" rev-parse HEAD 2> /dev/null) || have=unknown
  [[ $have == $commit ]] || print -u2 "note: $src is at commit $have; Game Porter is tested with $commit"
fi

# build <output name> <flags>...
build() {
  local name=$1; shift
  local obj=$out/obj-$name
  local -a target=(-arch arm64 -mmacosx-version-min=13.0 -w "$@")
  mkdir -p "$obj"
  print -rN -- "$src"/src/*.cpp | xargs -0 -P "$(sysctl -n hw.ncpu)" -I {} zsh -c \
    'f=$1; shift; obj=$1; shift; exec clang++ -std=c++11 "$@" -c "$f" -o "$obj/${f:t:r}.o"' zsh {} "$obj" $target \
    -I"$src" -I"$src/include" -I"$src/src" -I"$src/src/cbstring" -I"$src/src/internal_includes"
  local f
  for f in bsafe bstraux bstrlib; do
    clang $target -I"$src/src/cbstring" -c "$src/src/cbstring/$f.c" -o "$obj/$f.o"
  done
  clang++ -std=c++11 $target -I"$src/include" "$here/hlslcc_cli.cpp" "$obj"/*.o -o "$out/$name"
  print "built $out/$name"
}

build hlslcc_cli -O1
(( asan == 0 )) || build hlslcc_cli_asan -O0 -g -fsanitize=address
