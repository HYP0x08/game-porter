#!/bin/zsh
# Set up a fresh clone: build the converter's helper programs and the IL2CPP translator's Python environment, all in
# tools/ (not tracked). Parts that are already there are skipped.
#   zsh setup.sh [--force]
# --force rebuilds everything. PYTHON=<path> picks the Python for IL2CPP games (3.11 or newer).
# Needs Apple's Command Line Tools (xcode-select --install) and, the first time, internet access: HLSLcc comes from
# GitHub and iced-x86 from PyPI, both pinned.
set -eu
root=${0:A:h}
helpers=$root/converter/helpers
tools=$root/tools

force=0
case ${1:-} in
  "") ;;
  --force) force=1 ;;
  -h|--help) print "usage: zsh setup.sh [--force]"; exit 0 ;;
  *) print -u2 "usage: zsh setup.sh [--force]"; exit 64 ;;
esac

[[ $(uname -m) == arm64 ]] || { print -u2 "Game Porter needs an Apple Silicon Mac."; exit 1; }
xcode-select -p > /dev/null 2>&1 \
  || { print -u2 "Apple's Command Line Tools are missing. Run: xcode-select --install"; exit 1; }

# step <what it is> <output> <build script>
step() {
  if (( ! force )) && [[ -x $2 ]]; then
    print "[skip]  $1: already built"
  else
    print "[build] $1"
    zsh "$3"
  fi
}

step "Shader translator (HLSLcc)" "$tools/hlslcc/build/hlslcc_cli" "$helpers/build_hlslcc.sh"
step "Metal shader checker" "$tools/metalcheck/metalcheck" "$helpers/build_metalcheck.sh"
step "Launcher for games with videos" "$tools/launcher/gameport-launcher" "$helpers/build_launcher.sh"

# Only IL2CPP games need this one, and it needs a newer Python than the rest.
il2cpp="IL2CPP code translator (iced-x86)"
if (( ! force )) && "$tools/il2cpp/venv/bin/python" -c 'import iced_x86' 2> /dev/null; then
  print "[skip]  $il2cpp: already set up"
else
  python=""
  for candidate in ${PYTHON:-} python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
    if "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2> /dev/null; then
      python=$candidate
      break
    fi
  done
  if [[ -n $python ]]; then
    print "[build] $il2cpp"
    PYTHON=$python zsh "$helpers/setup_il2cpp.sh"
  else
    print "[note]  $il2cpp: not set up, because it needs Python 3.11 or newer (brew install python)."
    print "        Mono games can be converted without it. Run zsh setup.sh again once Python is there."
  fi
fi

print
print "Ready. Next: zsh app/build_app.sh && open app/build/GamePorter.app"
