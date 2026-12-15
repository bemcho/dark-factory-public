#!/usr/bin/env bash
# Older Roadside-Picnic builds ignore --agent-playtest and still quit on Q.
walk_quit_key() {
  if grep -Fq 'Agent playtest quit shortcut: F12' "$1"; then
    printf 'F12\n'
  else
    printf 'q\n'
  fi
}
