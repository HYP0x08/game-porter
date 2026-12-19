#!/bin/zsh
# Set up what converting IL2CPP games needs, once: the lifter's private Python environment with iced-x86 (an x86
# disassembler, MIT license, pinned by hash in converter/il2cpp/lift/requirements.txt). The conversion also compiles
# C with Apple's Command Line Tools: install them with `xcode-select --install` if `xcode-select -p` fails.
# Output: tools/il2cpp/venv (tools/ is not tracked).
#   zsh converter/helpers/setup_il2cpp.sh [WHEEL]
# WHEEL: an iced_x86 wheel already downloaded (installed offline, after its hash is checked). Without it, pip
# downloads the pinned wheel from PyPI. PYTHON picks the interpreter (default python3; 3.11 or newer).
set -eu
here=${0:A:h}
root=${here:h:h}
req=$root/converter/il2cpp/lift/requirements.txt
venv=$root/tools/il2cpp/venv
py=${PYTHON:-python3}
$py -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
  || { print "$py is $($py --version 2>&1); the lifter needs Python 3.11 or newer (set PYTHON=...)"; exit 2; }
if ! xcode-select -p > /dev/null 2>&1; then
  print "note: Apple's Command Line Tools are missing; IL2CPP conversions need them: xcode-select --install"
fi
# pip first, as before. When pip can't run (macOS 27: its vendored truststore crashes on platform.mac_ver(),
# which also stops venv from adding pip), the pinned wheel is checked and unpacked without it (lift/install_wheel.py).
if ! $py -m venv --clear $venv; then
  print "note: $py couldn't add pip to the environment; iced-x86 is installed without pip"
  $py -m venv --clear --without-pip $venv
fi
installed=0
if $venv/bin/python -m pip --version > /dev/null 2>&1; then
  if (( $# )); then
    want=$(sed -n 's/.*--hash=sha256:\([0-9a-f]*\).*/\1/p' $req)
    [[ $(shasum -a 256 $1 | cut -d' ' -f1) == $want ]] || { print "$1 is not the pinned iced-x86 wheel"; exit 2; }
    $venv/bin/python -m pip install --quiet --disable-pip-version-check --no-cache-dir --no-index --no-deps $1 \
      && installed=1
  else
    $venv/bin/python -m pip install --quiet --disable-pip-version-check --no-cache-dir --only-binary :all: --no-deps \
      --require-hashes -r $req && installed=1
  fi
  (( installed )) || print "note: pip couldn't install iced-x86; installing it without pip"
fi
if (( ! installed )); then
  site=$($venv/bin/python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')
  $venv/bin/python -I $root/converter/il2cpp/lift/install_wheel.py $req $site "$@"
fi
$venv/bin/python -c 'import iced_x86' 2> /dev/null \
  || { print "iced-x86 is not importable in $venv: the IL2CPP translator is not set up"; exit 1; }
print "set up $venv"
