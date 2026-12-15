#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/quit_key.sh"
log=$(mktemp)
trap 'rm -f "$log"' EXIT

# Older binaries ignore the flag and never print the capability.
printf 'INFO Entered the Zone\n' > "$log"
[[ $(walk_quit_key "$log") == q ]]

# New binaries explicitly advertise the non-interactive quit shortcut.
printf 'INFO roadside_picnic: Agent playtest quit shortcut: F12\n' >> "$log"
[[ $(walk_quit_key "$log") == F12 ]]

# A mention of the option or another shortcut is not the capability.
printf 'WARN ignored --agent-playtest\nINFO Agent playtest quit shortcut: F11\n' > "$log"
[[ $(walk_quit_key "$log") == q ]]
