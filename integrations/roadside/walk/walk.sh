#!/usr/bin/env bash
# Scripted Roadside-Picnic playtest: scratch save, game on a headless X display,
# keys through xinput.py, screenshots, optional video, frame trace and GPU P-state log.
# Usage: walk.sh -t TAG [-x X -y Y -z Z] [-k "X Y Z HEADING"] [-H HOURS] [-e "save lines"] [-i "steps"] [-s "capture gaps"]
#                [-A] [-V] [-W] [-f] [-g] [-d :8] [-S WxH] [-c CHECKOUT] [-b BINARY] [-T timeout] [-r "ready text"] [-F SECONDS] [-- game args]
# -i steps include X11 inputs, shot:NAME, and waitlog:REGEX[:TIMEOUT] (30 seconds by default).
# Example: -i 'waitlog:Sim\s+1199:\s+SectionDetached:45 shot:falling'
set -euo pipefail
export LC_ALL=C
here="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"  # readlink: a symlink to this file still finds its siblings
usage() { sed -n '4,7s/^# //p' "$here/walk.sh"; }
if [[ ${1:-} == --help || ${1:-} == -h ]]; then usage; exit 0; fi
x11="$(python3 "$here/x11_tools.py")"  # agentic-tooling's media/x11-app-screenshot, or the ZIP's snapshot
[ -x "$x11/capture.sh" ] && [ -f "$x11/xinput.py" ] || {
  echo "walk.sh: no X11 helpers (xinput.py, capture.sh) in $x11; set X11_APP_SCREENSHOT" >&2; exit 1; }
export X11_APP_SCREENSHOT="$x11"  # absolute: steps.py asks again after the cd below
xinput="$x11/xinput.py"
py="${XLIB_PYTHON:-$HOME/.cache/agentic-xlib-venv/bin/python}"
checkout="$HOME/Projects/roadside"
binary="target/playtest/roadside-picnic" display=":8" fixed_display=0 tag="" hours="12"
x="840" y="1" z="-108" car="" extra="" steps="" gaps="" frames=0 gpu=0 video=0 watch=0 audio=0 timeout=300 first_frame_timeout=30 ready="Entered the Zone" screen=""
ready_poll=2
while getopts "t:x:y:z:k:H:e:i:s:AVWfgd:S:c:b:T:r:F:" opt; do
  case $opt in
    t) tag=$OPTARG ;; x) x=$OPTARG ;; y) y=$OPTARG ;; z) z=$OPTARG ;; k) car=$OPTARG ;; H) hours=$OPTARG ;; e) extra=$OPTARG ;;
    i) steps=$OPTARG ;; s) gaps=$OPTARG ;; A) audio=1 ;; V) video=1 ;; W) watch=1 ;; f) frames=1 ;; g) gpu=1 ;;
    S) screen=$OPTARG
       [[ $screen =~ ^[1-9][0-9]*x[1-9][0-9]*$ ]] || { echo "invalid screen (WxH): $screen" >&2; exit 2; } ;;
    d) display=$OPTARG; fixed_display=1 ;; c) checkout=$OPTARG ;; b) binary=$OPTARG ;; T) timeout=$OPTARG ;;
    r) ready=$OPTARG; ready_poll=0.1 ;;
    F) first_frame_timeout=$OPTARG ;;
    *) usage; exit 2 ;;
  esac
done
shift $((OPTIND - 1))
[[ -n $tag && -n $ready ]] || { usage; exit 2; }
[[ $tag != */* ]] || { echo "walk tag must not contain a path separator" >&2; exit 2; }
[[ $timeout =~ ^[1-9][0-9]{0,8}$ ]] || { echo "-T requires positive whole seconds" >&2; exit 2; }
[[ $first_frame_timeout =~ ^(0|[1-9][0-9]{0,8})$ ]] || { echo "-F requires nonnegative whole seconds" >&2; exit 2; }
[[ $y =~ ^[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?$ ]] || { echo "invalid start Y: $y" >&2; exit 2; }
[[ -z $car || $car =~ ^([+-]?[0-9.]+[ ]+){3}[+-]?[0-9.]+$ ]] || { echo "invalid car (X Y Z HEADING): $car" >&2; exit 2; }
shots=""
[[ -z $steps ]] || shots=$("$py" "$here/steps.py" names "$steps")
cd "$checkout"
[[ -x $binary ]] || { echo "no $binary: cargo build --profile playtest"; exit 1; }

parallel=0 command_walk=0 settings="" args=("$@") config_env=() out_lock=""
if [[ ${PWQ_GPU_TARGET:-} == 90 && -n ${ROADSIDE_WALK_OUT:-} ]]; then
  parallel=1
  [[ $ROADSIDE_WALK_OUT == /* && $fixed_display == 0 ]] || {
    echo "parallel walks require an absolute queue output path and disallow -d" >&2; exit 2; }
elif [[ ${PWQ_GPU_TARGET:-} == 90 && -n ${PWQ_TREE:-} && -n ${PWQ_OUT:-} ]]; then
  checkout=$(pwd -P)
  [[ $PWQ_TREE == /* && $PWQ_OUT == /* && -d $PWQ_OUT && $checkout -ef $PWQ_TREE ]] || {
    echo "parallel command walks require the PWQ checkout and its job output directory" >&2; exit 2; }
  [[ $fixed_display == 0 ]] || { echo "parallel walks disallow -d" >&2; exit 2; }
  command_walk=1
  parallel=1
fi
walk_slots=3
if [[ $command_walk == 1 ]]; then
  walk_slots=${PWQ_WALK_SLOTS-3}
  [[ $walk_slots =~ ^[1-8]$ ]] || { echo "PWQ_WALK_SLOTS must be an integer from 1 to 8" >&2; exit 2; }
fi

grouped_write_path() {
  local option=$1 path
  if path=$(realpath -m -- "$2") && [[ $path == "$out/"* ]] &&
     { [[ ! -e $path ]] || [[ -f $path && $(stat -c %h -- "$path") == 1 ]]; }; then
    printf '%s\n' "$path"
  else
    echo "parallel walks require $option to name a private file inside $out: $2" >&2
    return 2
  fi
}

out="${ROADSIDE_WALK_OUT:-$checkout/target/playtest/walk-$tag}"
if [[ $command_walk == 1 ]]; then
  # Take the tag before waiting for a GPU slot. A directory flock needs
  # no lock file in the collected walk evidence.
  for path in "$checkout/target" "$checkout/target/playtest" "$out" "$out/data" "$out/config"; do
    [[ ! -L $path ]] || { echo "parallel walk output must not use a symlink: $path" >&2; exit 2; }
  done
  mkdir -p -- "$out"
  exec {out_lock}<"$out"
  flock -n "$out_lock" || { echo "walk tag is already in use: $out" >&2; exit 1; }
  for shot in $shots; do grouped_write_path screenshot "$out/$tag-$shot.png" >/dev/null; done
  i=0
  for gap in $gaps; do
    grouped_write_path screenshot "$out/$tag-$i.png" >/dev/null
    i=$((i + 1))
  done
  # Prepared XDG files are writable by the game, including settings sidecars.
  for path in "$out/data" "$out/config"; do
    if [[ -d $path ]]; then
      unsafe=$(find "$path" ! -type d \( ! -type f -o -links +1 \) -print -quit)
      [[ -z $unsafe ]] || { echo "parallel walk XDG files must be private: $unsafe" >&2; exit 2; }
    fi
  done
fi

if [[ $parallel == 1 ]]; then
  args=()
  declare -A seen=()
  while (( $# )); do
    case ${1%%=*} in
      --dump-colliders|--vram|--gpu-tier|--gpu-quality|--target-fps|--allow-slow-gpu)
        echo "parallel walks disallow ${1%%=*}" >&2; exit 2 ;;
      --settings|--trace-frames|--record)
        option=$1
        [[ $option != *=* ]] || { echo "parallel walks require the form ${option%%=*} FILE" >&2; exit 2; }
        [[ -z ${seen[$option]:-} && -n ${2:-} && $2 != --* ]] || {
          echo "parallel walks accept one $option FILE" >&2; exit 2; }
        seen[$option]=1
        if [[ $command_walk == 0 ]]; then
          [[ $option == --settings && -f $2 && -r $2 ]] || {
            echo "parallel Roadside walks accept a readable --settings template and use -f for frame traces" >&2
            exit 2
          }
          settings=$2
        else
          [[ $option != --trace-frames || $frames == 0 ]] || {
            echo "use either --trace-frames FILE or -f" >&2; exit 2; }
          path=$(grouped_write_path "$option" "$2")
          if [[ $option == --settings || $option == --record ]]; then
            name=${path##*/}
            stem=${name%.*}
            extension=tmp
            [[ $option == --settings ]] || extension=hashes
            grouped_write_path "$option sidecar" "${path%/*}/${stem:-$name}.$extension" >/dev/null
          fi
          args+=("$option" "$path")
        fi
        shift ;;
      *) args+=("$1") ;;
    esac
    shift
  done
fi

admission="" gpu_owner="" xvfb="" smi="" rec="" game="" step="" display_file=""
game_pid="" game_exit="" capture_record=""
stop_child() {
  local pid=$1 sig=$2 deadline=$((SECONDS + $3)) group=${4:-}
  # The game runs in its own session. Signal its leader first so an audio
  # wrapper can finish cleanup, then reap anything left in the process group.
  kill -s "$sig" "$pid" 2>/dev/null || true
  while kill -0 "$pid" 2>/dev/null && (( SECONDS < deadline )); do
    without_gpu sleep 0.1
  done
  if [[ -n $group ]]; then kill -KILL -- "-$pid" 2>/dev/null || true; fi
  kill -KILL "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
}
report_failure() {
  without_gpu python3 - "$game_pid" "$game_exit" "$py" "$capture_record" "${log:-}" <<'PYWALK'
import json
from pathlib import Path
import subprocess
import sys

pid, status, helper, capture_record, log = sys.argv[1:]
try:
    version = subprocess.run([helper, "--version"], capture_output=True, text=True,
                             check=True, timeout=2).stdout.strip().removeprefix("Python ")
except (OSError, ValueError, subprocess.SubprocessError):
    version = None
with Path(capture_record).open() as stream:
    capture = stream.read(1025)
print("PWQ_WALK_DIAGNOSTIC " + json.dumps({
    "game_pid": int(pid) if pid else None,
    "game_exit": int(status) if status else None,
    "python_version": version if version and len(version) <= 32 else None,
    "last_capture": capture if 0 < len(capture) <= 1024 else None,
    "game_log": str(Path(log).relative_to(Path.cwd())) if log else None,
}))
PYWALK
}
cleanup() {
  local status=$?
  [[ -z $admission ]] || stop_child "$admission" TERM 3
  [[ -z $step ]] || stop_child "$step" TERM 3 group
  if [[ -n $game ]]; then
    # Capture an already observed exit before cleanup can send any signals.
    if [[ -z $game_exit && -n $capture_record ]] && ! kill -0 "$game" 2>/dev/null; then
      game_exit=0
      wait "$game" || game_exit=$?
    fi
    stop_child "$game" TERM "$((audio == 1 ? 10 : 3))" group
  fi
  [[ -z $smi ]] || stop_child "$smi" TERM 3
  [[ -z $rec ]] || stop_child "$rec" INT 3
  [[ -z $xvfb ]] || stop_child "$xvfb" TERM 3
  [[ -z $display_file ]] || rm -f -- "$display_file"
  if [[ -n $gpu_owner ]]; then
    close_gpu
    gpu_fds=()
    stop_child "$gpu_owner" TERM 1
  fi
  if [[ -n $capture_record ]]; then
    (( status == 0 )) || report_failure || true
    rm -f -- "$capture_record" || true
  fi
}

close_gpu() {
  local fd
  for fd in "${gpu_fds[@]}"; do exec {fd}>&-; done
}
close_tag() {
  if [[ -n $out_lock ]]; then exec {out_lock}<&-; fi
}
without_gpu() ( close_gpu; exec "$@"; )
run_step() {
  ( close_gpu; exec setsid "$@" ) & step=$!
  local result=0
  wait "$step" || result=$?
  step=""
  return "$result"
}
close_lane() {
  # Display and recording helpers may outlive the walker but don't read assets.
  if [[ -n ${PWQ_LANE_FD:-} ]]; then exec {PWQ_LANE_FD}>&-; fi
}

gpu_fds=() slot_fds=() gpu_slot=""
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
lock_path="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/roadside-walk-internal.lock"
exec {gpu_lock}<>"$lock_path"
gpu_fds+=("$gpu_lock")
if [[ $parallel == 1 ]]; then
  # Count active walks across lanes even when this job has a lower cap.
  for index in {0..7}; do
    exec {fd}<>"$lock_path.slot-$index"
    slot_fds+=("$fd")
    gpu_fds+=("$fd")
  done
fi
# The walker and game retain the acquired locks. The helper keeps its PID
# visible to the kernel while they hold a shared legacy lock.
exec {admit_result}< <(close_lane; close_tag
  exec python3 "$here/gpu_admission.py" "$timeout" "$$" "$lock_path" "$gpu_lock" "$command_walk" "$walk_slots" "${slot_fds[@]}")
admission=$!
read -r slot <&"$admit_result" || { wait "$admission" || true; admission=""; exit 1; }
[[ $slot == -1 ]] || gpu_owner=$admission
admission=""
exec {admit_result}<&-
gpu_fds=("$gpu_lock")
for index in "${!slot_fds[@]}"; do
  fd=${slot_fds[index]}
  if [[ $slot == "$index" ]]; then
    gpu_fds+=("$fd")
    gpu_slot="$lock_path.slot-$index"
  else
    exec {fd}>&-
  fi
done

if [[ -n ${ROADSIDE_WALK_OUT:-} ]]; then
  # A queue artifact directory must be new; never clear another job's evidence.
  mkdir -- "$out"
fi
data="$out/data"
if [[ $command_walk == 1 ]]; then
  config_env=("XDG_CONFIG_HOME=$out/config")
  mkdir -p -- "$data" "$out/config"
  # Keep a private cursor for successful captures from this walk only.
  capture_record=$(mktemp -- "$out/.capture-record.XXXXXX") || capture_record=""
  # Remove only evidence this invocation will regenerate.
  artifacts=("$out/game.log")
  [[ $frames == 0 ]] || artifacts+=("$out/frames.csv")
  [[ $gpu == 0 ]] || artifacts+=("$out/gpu.csv")
  [[ $video == 0 ]] || artifacts+=("$out/$tag.mp4")
  [[ $watch == 0 ]] || artifacts+=("$out/watch.jpg" "$out/watch.jpg.tmp")
  [[ $audio == 0 ]] || artifacts+=("$out/game.wav" "$out/audio.log")
  rm -f -- "${artifacts[@]}"
elif [[ $parallel == 1 ]]; then
  config_env=("XDG_CONFIG_HOME=$out/config")
  mkdir -- "$out/config"
  if [[ -n $settings ]]; then
    without_gpu cp -- "$settings" "$out/settings.txt"
  else
    : > "$out/settings.txt"
  fi
  args+=(--settings "$out/settings.txt")
fi

if [[ $command_walk == 0 ]]; then
  mkdir -p "$data/roadside-picnic/saves"
  rm -f "$out"/*.png "$out"/*.mp4 "$out"/frames.csv "$out"/gpu.csv "$out"/game.wav "$out"/audio.log "$out"/watch.jpg

  # --continue loads the scratch save with the requested spawn, clock and
  # car, plus the player's survey. -e lines go before the survey.
  player="${XDG_DATA_HOME:-$HOME/.local/share}/roadside-picnic"
  # shellcheck source=scratch_save.sh
  source "$here/scratch_save.sh"
  rm -f "$data/roadside-picnic/progress.txt" "$data/roadside-picnic/saves/"*.txt
  write_walk_save "$data/roadside-picnic/saves/autosave.txt" "$player" "$hours" "$x" "$z" "$extra" "$y" "${car:-848.5 0.45 -104.5 0.3}"
fi

size="${screen:-1920x1080}x24"
if [[ $parallel == 1 || $watch == 1 || -n $screen ]]; then
  display_file=$(mktemp -- "$out/.private-display.XXXXXX")
  ( close_lane; close_gpu; close_tag
    exec Xvfb -displayfd 3 -screen 0 "$size" -nolisten tcp 3>"$display_file" ) \
    >/dev/null 2>&1 & xvfb=$!
  for _ in $(seq 50); do
    [[ ! -s $display_file ]] || break
    kill -0 "$xvfb" 2>/dev/null || { echo "private Xvfb failed" >&2; exit 1; }
    without_gpu sleep 0.1
  done
  [[ -s $display_file ]] || { echo "private Xvfb did not become ready" >&2; exit 1; }
  read -r display_number < "$display_file"
  [[ $display_number =~ ^[0-9]+$ ]] || { echo "invalid private Xvfb display" >&2; exit 1; }
  display=":$display_number"
  rm -f "$display_file"
  display_file=""
elif ! DISPLAY=$display without_gpu xdpyinfo >/dev/null 2>&1; then
  ( close_lane; close_gpu; exec Xvfb "$display" -screen 0 "$size" ) >/dev/null 2>&1 & xvfb=$!
  without_gpu sleep 2
fi
# Opt into a non-interactive quit without assigning Q to quit in normal play.
# Older binaries ignore unknown arguments.
args+=(--agent-playtest)
if [[ $command_walk == 0 ]]; then
  # --continue loads the scratch save without the splash's load list.
  fresh=0
  for arg in "${args[@]}"; do
    [[ $arg == --new ]] && fresh=1 && echo "walk.sh: warning: --new ignores the scratch save, so -x/-y/-z/-H have no effect" >&2
  done
  [[ $fresh == 1 ]] || args+=(--continue)
fi
[[ $frames == 1 ]] && args+=(--trace-frames "$out/frames.csv")
log="$out/game.log"
# Open/truncate before forking, so readiness cannot see a missing log or a
# marker from an earlier run in a reused direct-walk directory.
: > "$log"
launch=("$binary")
if [[ $audio == 1 ]]; then
  launch=(python3 "$here/audio.py" "$out/game.wav" "$binary")
fi
# The optional audio wrapper must also pass the tag lock to the game.
DISPLAY=$display BEVY_ASSET_ROOT=$checkout XDG_DATA_HOME=$data ROADSIDE_WALK_GPU_FDS="${gpu_fds[*]} $out_lock" \
  env -u WAYLAND_DISPLAY -u WAYLAND_SOCKET "${config_env[@]}" setsid "${launch[@]}" "${args[@]}" > "$log" 2>&1 &
game=$!
game_pid=$game
if [[ $gpu == 1 ]] && command -v nvidia-smi >/dev/null; then
  ( close_lane; close_gpu; close_tag
    exec python3 -c '
import ctypes
import os
import signal
import sys

parent = int(sys.argv[1])
# Linux PR_SET_PDEATHSIG survives exec. Check for death before it was armed.
if ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL, 0, 0, 0):
    error = ctypes.get_errno()
    sys.exit(f"GPU logger: {os.strerror(error)}")
if os.getppid() == parent:
    os.execvp("nvidia-smi", sys.argv[2:])
' "$$" nvidia-smi --query-gpu=timestamp,pstate,clocks.gr --format=csv,noheader -l 2
  ) > "$out/gpu.csv" & smi=$!
fi

# --continue (or --new) enters by itself once loading finishes, past the load list.
start=$SECONDS
until grep -Fq -- "$ready" "$log"; do
  if ! kill -0 "$game" 2>/dev/null; then
    result=0
    wait "$game" || result=$?
    game_exit=$result
    echo "game exited early ($result), see $log" >&2
    exit "$((result == 0 ? 1 : result))"
  fi
  (( SECONDS - start < timeout )) || { echo "did not log '$ready' after ${timeout}s, see $log"; exit 1; }
  # A custom marker can open a brief loading-screen capture window.
  without_gpu sleep "$ready_poll"
done
echo "ready after $((SECONDS - start)) s: $ready"

# The game (including an optional audio or measurement wrapper) is launched
# with setsid. Wait for its mapped client window, independent of the
# executable basename. Use the same XID for every capture and ordinary input.
window_status=0
window_output=$(DISPLAY=$display without_gpu timeout -k 2 5 "$py" "$here/game_window.py" --wait-window "$game") || window_status=$?
window_count=0
while IFS= read -r line; do
  # Python Xlib can write diagnostics to stdout. Only a complete, nonzero
  # 32-bit hexadecimal XID line can be passed to input and capture helpers.
  if [[ $line =~ ^0[xX]0*[1-9a-fA-F][[:xdigit:]]{0,7}$ ]]; then
    window=$line
    ((window_count += 1))
  elif [[ -n $line ]]; then
    printf '%s\n' "$line" >&2
  fi
done <<< "$window_output"
if (( window_status != 0 )); then
  echo "walk.sh: window discovery exited with status $window_status (game log: $log)" >&2
  exit "$window_status"
fi
if (( window_count != 1 )); then
  echo "walk.sh: expected one window ID from discovery, found $window_count (game log: $log)" >&2
  exit 1
fi

# The game can log readiness before its first frame reaches the window.
if (( first_frame_timeout > 0 )); then
  frame_status=0
  DISPLAY=$display run_step timeout --foreground -k 2 "$first_frame_timeout" \
    "$py" "$here/game_window.py" --wait-visible-frame "$window" || frame_status=$?
  if (( frame_status == 124 || frame_status == 137 )); then
    echo "walk.sh: no nonblack startup frame from $window within ${first_frame_timeout}s (game log: $log)" >&2
    exit "$frame_status"
  elif (( frame_status != 0 )); then
    echo "walk.sh: startup frame probe for $window failed (status $frame_status, game log: $log)" >&2
    exit "$frame_status"
  fi
  echo "startup frame visible: $window"
fi
if [[ -n $gpu_slot ]]; then
  read -r uptime _ < /proc/uptime
  printf '%s\n' "$uptime" > "$gpu_slot"
fi

# -V records the game's window; -W atomically publishes one scaled JPEG per
# second from the same capture, without driving or pausing the game.
if [[ $video == 1 || $watch == 1 ]]; then
  rate=2
  outputs=()
  if [[ $video == 1 ]]; then
    rate=30
    outputs+=(-map 0:v -c:v libx264 -preset veryfast -crf 20 -pix_fmt yuv420p "$out/$tag.mp4")
  fi
  if [[ $watch == 1 ]]; then
    outputs+=(-map 0:v -vf 'fps=1,scale=960:-2' -c:v mjpeg -q:v 5 -update 1 -atomic_writing 1 "$out/watch.jpg")
  fi
  ( close_lane; close_gpu; exec ffmpeg -nostdin -loglevel error -y -f x11grab -framerate "$rate" -window_id "$window" \
    -i "$display" "${outputs[@]}" ) & rec=$!
fi

[[ -z $steps ]] || DISPLAY=$display PWQ_WALK_CAPTURE_RECORD=$capture_record run_step "$py" "$here/steps.py" run "$steps" "$out" "$tag" "$window"
i=0
for gap in $gaps; do
  run_step sleep "$gap"
  DISPLAY=$display PWQ_WALK_CAPTURE_RECORD=$capture_record run_step "$py" "$here/steps.py" capture "$out/$tag-$i.png" "$window"
  i=$((i + 1))
done

if [[ -n $rec ]]; then
  kill -INT "$rec" 2>/dev/null || true
  wait "$rec" 2>/dev/null || true
  rec=""
  if [[ $video == 1 ]]; then
    [[ -s "$out/$tag.mp4" ]] || { echo "empty video recording" >&2; exit 1; }
    echo "video: $out/$tag.mp4"
  fi
  if [[ $watch == 1 ]]; then
    [[ -s "$out/watch.jpg" ]] || { echo "missing watch frame" >&2; exit 1; }
    echo "watch: $out/watch.jpg"
  fi
fi

# Quit and save into the scratch folder using the advertised shortcut.
# shellcheck source=quit_key.sh
source "$here/quit_key.sh"
quit=$(walk_quit_key "$log")
DISPLAY=$display run_step "$py" "$xinput" "center-id:$window" "key:$quit:0.2" >/dev/null 2>&1 || true
for _ in $(seq 40); do kill -0 "$game" 2>/dev/null || break; without_gpu sleep 0.5; done
if kill -0 "$game" 2>/dev/null; then
  echo "game did not quit after $quit; see $log" >&2
  exit 1
fi
result=0
wait "$game" || result=$?
game_exit=$result
(( result == 0 )) || { echo "game exited $result; see $log" >&2; exit "$result"; }
game=""
if [[ $audio == 1 ]]; then
  python3 - "$out/game.wav" <<'WAV'
import sys
from pathlib import Path
import wave

path = Path(sys.argv[1]).resolve()
with wave.open(str(path)) as wav:
    print(f"audio: {path} ({wav.getnframes() / wav.getframerate():.2f} s)")
WAV
fi
grep -E ' ERROR|panicked' "$log" | head -5 || true
echo "out: $out"
