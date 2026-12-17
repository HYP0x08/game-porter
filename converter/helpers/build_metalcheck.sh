#!/bin/zsh
# Build the Metal checker used by gameport's shader check (Command Line Tools only; Xcode is not needed).
# Output: tools/metalcheck/metalcheck (tools/ is not tracked).
#   zsh converter/helpers/build_metalcheck.sh
set -eu
here=${0:A:h}
root=${here:h:h}
out=$root/tools/metalcheck
mkdir -p $out
clang -O2 -fobjc-arc -mmacosx-version-min=13.0 -Wall \
  -framework Foundation -framework Metal -framework CoreGraphics \
  $here/metalcheck.m -o $out/metalcheck
print "built $out/metalcheck"
