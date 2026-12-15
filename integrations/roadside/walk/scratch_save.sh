# Generate the walk's only save without changing the source survey.
write_walk_save() {
  local dest=$1 player=$2 hours=$3 x=$4 z=$5 extra=$6 y=${7:-1} car=${8:-848.5 0.45 -104.5 0.3} survey
  survey=$(grep -sh '^surveyed ' "$player/saves/autosave.txt" "$player/progress.txt" | head -1 || true)
  # The save parser requires this field even for a fresh, unsurveyed game.
  [[ -n $survey ]] || survey="surveyed "
  printf 'roadside-picnic progress 1\nhours %s\nstalker %s %s %s\ncar %s\n%s%s\n' \
    "$hours" "$x" "$y" "$z" "$car" "${extra:+${extra//|/$'\n'}$'\n'}" "$survey" > "$dest"
}
