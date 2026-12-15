#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/scratch_save.sh"
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
mkdir -p "$scratch/source/saves"
write_walk_save "$scratch/output" "$scratch/source" 12 -22 10 'chapter1 done|finished 1'
diff -u <(printf 'roadside-picnic progress 1\nhours 12\nstalker -22 1 10\ncar 848.5 0.45 -104.5 0.3\nchapter1 done\nfinished 1\nsurveyed \n') "$scratch/output"
printf 'surveyed 0101\n' > "$scratch/source/saves/autosave.txt"
write_walk_save "$scratch/output" "$scratch/source" 6 1 2 ''
diff -u <(printf 'roadside-picnic progress 1\nhours 6\nstalker 1 1 2\ncar 848.5 0.45 -104.5 0.3\nsurveyed 0101\n') "$scratch/output"
# A car placed elsewhere replaces the yard's.
write_walk_save "$scratch/output" "$scratch/source" 12 30 13 'chapter1 done|finished 1' -6.3 '30 0 10 -1.5708'
diff -u <(printf 'roadside-picnic progress 1\nhours 12\nstalker 30 -6.3 13\ncar 30 0 10 -1.5708\nchapter1 done\nfinished 1\nsurveyed 0101\n') "$scratch/output"
# A measured support elevation is preserved, including negative heights.
write_walk_save "$scratch/output" "$scratch/source" 12 252.8 -456.3 'chapter1 done|finished 1' -2.2129629
diff -u <(printf 'roadside-picnic progress 1\nhours 12\nstalker 252.8 -2.2129629 -456.3\ncar 848.5 0.45 -104.5 0.3\nchapter1 done\nfinished 1\nsurveyed 0101\n') "$scratch/output"
