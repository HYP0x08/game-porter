#!/bin/zsh
# Build the launcher that converted apps with built-in videos start with (Command Line Tools only; Xcode is not
# needed). See launcher.c for what it does.
# Output: tools/launcher/gameport-launcher (tools/ is not tracked).
#   zsh converter/helpers/build_launcher.sh
set -eu
here=${0:A:h}
root=${here:h:h}
out=$root/tools/launcher
mkdir -p $out
clang -O2 -arch arm64 -mmacosx-version-min=11.0 -Wall -Wextra -framework CoreFoundation \
  $here/launcher.c -o $out/gameport-launcher
print "built $out/gameport-launcher"
