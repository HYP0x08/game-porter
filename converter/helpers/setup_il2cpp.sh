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
$py -m venv --clear $venv
if (( $# )); then
  want=$(sed -n 's/.*--hash=sha256:\([0-9a-f]*\).*/\1/p' $req)
  [[ $(shasum -a 256 $1 | cut -d' ' -f1) == $want ]] || { print "$1 is not the pinned iced-x86 wheel"; exit 2; }
  $venv/bin/python -m pip install --quiet --disable-pip-version-check --no-cache-dir --no-index --no-deps $1
else
  $venv/bin/python -m pip install --quiet --disable-pip-version-check --no-cache-dir --only-binary :all: --no-deps --require-hashes -r $req
fi
$venv/bin/python -c 'import iced_x86' && print "set up $venv"
