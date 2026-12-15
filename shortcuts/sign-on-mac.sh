#!/bin/zsh
# Run on a Mac: iOS only imports signed shortcuts, and `shortcuts sign` exists only on macOS.
# Copy shortcuts/dist/*.shortcut (built by build.py) to the Mac first, then:
#
#   zsh sign-on-mac.sh <folder with the unsigned .shortcut files>
set -eu
IN="${1:?usage: zsh sign-on-mac.sh <folder with unsigned .shortcut files>}"
OUT="$HOME/Desktop/metaglasses-shortcuts"
mkdir -p "$OUT"
for f in "$IN"/*.shortcut; do
  shortcuts sign --mode anyone --input "$f" --output "$OUT/$(basename "$f")"
  echo "signed: $(basename "$f")"
done
open "$OUT"
echo "Next: send メタグラス.shortcut to the iPhone (AirDrop etc.) and follow docs/setup-iphone.md."
