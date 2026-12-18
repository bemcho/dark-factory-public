---
name: roadside-playtest-walk
description: Scripted Roadside-Picnic playtest - writes a scratch autosave (stalker position, clock, the player's survey), starts the built game on a headless Xvfb display with --continue so it enters the Zone, plays xinput.py keys, takes named and trailing screenshots, optionally records game-only audio and the game's --trace-frames CSV and nvidia-smi P-states, then quits and cleans up.
tags: [bevy, roadside-picnic, playtest, xvfb, xtest, input, walk, screenshot, video, mp4, ffmpeg, hitch, stutter, frame-time, trace-frames, pstate, nvidia-smi, tracelab, audio, wav, pulseaudio]
usage: walk.sh -t TAG [-x X -y Y -z Z] [-k "X Y Z HEADING"] [-H HOURS] [-e "save lines"] [-i "steps"] [-s "capture gaps"] [-A] [-V] [-W] [-f] [-g] [-d :8] [-S WxH] [-c CHECKOUT] [-b BINARY] [-T timeout] [-r "ready text"] [-F SECONDS] [-- game args]
---

# roadside-playtest-walk

Plays one scripted walk in the built Roadside-Picnic game and keeps everything
it produced in `target/playtest/walk-<TAG>/` of the checkout.

```sh
cd ~/Projects/roadside && cargo build --profile playtest
$DF_FACTORY/integrations/roadside/walk/walk.sh -t hangar -x 846 -z -92 -f -g \
  -i "sleep:6 down:a sleep:16 up:a sleep:6 down:w sleep:5 up:w" -s "0.5 2"
```

1. Writes `walk-<TAG>/data/roadside-picnic/saves/autosave.txt`, the only save
   in the scratch folder (any earlier one there is removed): the stalker at
   `-x -z` (default the hangar spawn, 840, -108). The optional `-y Y` writes
   an explicit feet elevation in metres (default 1). Use the measured support
   height in deep terrain to avoid an unintended initial drop (a 7 m fall is a
   hard landing and a knockdown); the walker does not query terrain. It also
   sets the clock at `-H` hours (default 12), the parked car (the yard's
   `848.5 0.45 -104.5 0.3`, or `-k "X Y Z HEADING"` to park it elsewhere; never
   add a second `car` line with `-e`, the parser rejects the save), any `-e` lines (`|` between them, e.g.
   `-e "chapter1 done|finished 1"` for a save past Chapter 1; they go before
   the survey, since the game reads a save's fields in their order), and the
   `surveyed` line from the player's autosave (or a pre-slot `progress.txt`;
   read only) so the fog of war matches theirs. If no source survey exists,
   the required empty `surveyed` field is written; otherwise the save is
   invalid and the game silently starts fresh at the hangar. Set
   `XDG_DATA_HOME` to an empty private directory to avoid reading the player’s
   survey too. The game runs with
   `XDG_DATA_HOME` there, so the player's save is never loaded or written.
2. Starts Xvfb (1920x1080) on `-d` (default `:8`) unless a display is already
   up there. With `-S WxH` (e.g. `-S 2560x1440`) it always starts a private
   display of that screen size instead, and `-d` is not used; the game's window
   keeps its own size (a `resize:roadside:W:H` step changes it). Then starts
   the binary `-b` (default `target/playtest/roadside-picnic`) with
   `BEVY_ASSET_ROOT` on the checkout `-c`, adding `--continue` (load the newest
   save, past the splash's load list) unless the arguments after `--`, which go
   to the game, hold `--new`. It also requests `--agent-playtest` for
   the non-interactive quit shortcut; older binaries ignore that flag.
3. Truncates the game log before launching, then waits for the literal readiness
   message in fresh output (default `Entered the Zone`). Use `-r "ready text"`
   to start at a different marker, such as a standalone test scene or a loading
   screen. The game uses the selected X display even when the calling session
   also has Wayland. In the stock game, `--continue` enters by itself
   once loading finishes. Gives up after `-T` seconds (default 300) or if the
   game exits.
4. Finds the owned window, allowing up to four seconds for it to map after the
   log marker. Waits for it to show nonblack RGB pixels before starting
   scripted input, screenshots or recording. The game log can report ready
   before its first frame is visible. The startup frame check defaults to 30
   seconds and accepts a different limit with `-F SECONDS`. A timeout fails
   the walk and leaves the game log for diagnosis. Use `-F 0` for scenarios
   that intentionally start black or need input to render. This check runs
   once. Later checkpoints can capture black scenes, and a visible frame
   can still need scene-specific readiness checks.

   Plays the `-i` steps in order. `shot:NAME` captures the current window
   **at that step**. `waitlog:REGEX[:TIMEOUT]` waits for a complete line in
   `game.log` to match a Python regex. Input steps go through `xinput.py`
   (agentic-tooling `media/x11-app-screenshot/`, found by `x11_tools.py`).
   For example, `-i "shot:idle down:w sleep:1 shot:walking up:w shot:stopped"`
   records three observations in one game process without recentering between
   them. Use a short `sleep:` after the input if the frame needs to settle.
   Shot names must be unique, start with an ASCII letter, and use only letters,
   digits, hyphens or underscores (64 characters max). `-s` still adds a
   numbered screenshot after each trailing delay, in seconds.
   A screenshot that does not finish in 30 s (`WALK_CAPTURE_TIMEOUT` seconds)
   fails the walk: ImageMagick's `import` waits for ever for a window that is
   gone, as after a step that quits the game.

   A wait starts reading at the beginning of the current run's log, or just
   after the previous wait's match. This catches lines written during earlier
   inputs or captures and lets successive waits match distinct events. Give
   each wait positive seconds (fractions are accepted, default 30). A timeout
   stops the walk and reports the regex and log path. The game keeps running
   while the walker waits and captures.

   Steps are whitespace-separated. Use `\s+` to match spaces. The last literal
   `:` in the regex and timeout portion separates the timeout, so write regex
   colons as `\x3a` when omitting the timeout. For DemoGame, a tick-stamped
   event can trigger a shot as soon as the logged tick detaches the section:

   ```sh
   -i 'waitlog:Sim\s+1199:\s+SectionDetached:45 shot:falling waitlog:SectionGone shot:gone'
   ```

5. Quits with F12 if the fresh game log advertises `Agent playtest quit shortcut: F12`,
   otherwise Q for older binaries (the game saves into the scratch folder), prints any `ERROR` or
   panic lines from `game.log`, and stops only the game, Xvfb, recorders, audio
   server and `nvidia-smi` it started.

Outputs in `walk-<TAG>/`:

| File | What |
|---|---|
| `game.log` | The game's log (`UHD scan … on the GPU`, `Entered the Zone`, ...) |
| `<TAG>-<n>.png` | Screenshots, one per `-s` gap |
| `<TAG>-<NAME>.png` | Named screenshots at `shot:NAME` input checkpoints |
| `<TAG>.mp4` | With `-V`: the game window recorded (ffmpeg x11grab, 30 fps, H.264) from the selected startup marker and frame check until the last screenshot |
| `watch.jpg` | With `-W`: current game-window JPEG, atomically replaced at about 1 Hz (960 px wide) |
| `game.wav` | With `-A`: the game's mixed playback, stereo 48 kHz signed 16-bit PCM (separate from the video) |
| `audio.log` | With `-A`: private audio server and recorder diagnostics |
| `frames.csv` | With `-f`: the game's `--trace-frames` CSV (`frame_index,elapsed_s,camera_height_y,admitted,evicted,landed`) |
| `gpu.csv` | With `-g`: `nvidia-smi` timestamp, P-state and graphics clock every 2 s |
| `data/` | The scratch save, as the game left it |

`-W` allocates a fresh isolated Xvfb display, independent of any already
running display, and captures only the game's window after the readiness
marker. It does not dispatch input. Combine `-W -V` for both the 1 Hz live
snapshot and finalized MP4 from one ffmpeg capture. Missing requested
media is a failed capture. The final JPEG remains after quitting.

The walker selects the single mapped X11 client whose PID belongs to the
launch session (including audio or measurement wrappers). It uses that exact
window ID for input, screenshots, video and the quit shortcut. Archived
binaries can have any basename. Discovery must succeed and produce exactly
one standalone, nonzero 32-bit hexadecimal ID. Other output, including
`Xlib.xauth` warnings on stdout, appears on stderr in the walk log. A failed
lookup, missing ID or multiple ID lines stops the walk before input or capture.
Existing `center:roadside` and `resize:roadside:W:H` inputs also target the
selected game window.

Run the window discovery regression tests from the repository root. They use
stand-ins for the game and X11 tools and need no display.

```sh
/usr/bin/python3 -B -m unittest discover -s integrations/roadside/walk -p test_gpu_admission.py -k window_discovery
```

Analyse `frames.csv` and `gpu.csv` with TraceLab
(`--frames`, `--gpu`, `--log`). A quick
look without it: the gap in `elapsed_s` before a row with `landed` scans is the
frame that uploaded them.

## Capturing a loading screen

Use an early log marker and then wait for the game's ordinary ready line
inside the walk. Roadside logs `zone dressing: ` as it sets up the Zone, during
the same transition that creates the curtain. It logs `Entered the Zone`
when the curtain lifts.

```sh
walk.sh -t loading -S 1920x1080 -r 'zone dressing: ' \
  -i 'shot:startup waitlog:Entered\s+the\s+Zone:90 sleep:0.1 shot:zone'
```

The early marker can precede rendering, so keep the nonblack frame check
enabled for visible loading screens. Treat `shot:startup` as a checkpoint
near the marker and inspect the captured frame. It can show an earlier splash
if that was already visible. Add `-V` to capture the transition or choose a
marker logged closer to the frame you want. Use `-F 0` when you deliberately
want an initial black frame.

The Xvfb regression test exercises a window that maps after the early marker,
paints a short curtain, and then logs ordinary readiness. It verifies the
pixels in both screenshots.

```sh
RPQ_FIXTURE_DISPLAY=1 xvfb-run -a /usr/bin/python3 -B -m unittest discover \
  -s integrations/roadside/walk -p test_window.py
```

## GPU-aware queued walks

With `PWQ_GPU_TARGET=90`, queued walks always allocate a private Xvfb with
`-displayfd` and TCP disabled. Use `-S WxH` to set the screen size or omit
it for 1920x1080. The walker refuses `-d` in either mode.
Both modes reject `--dump-colliders`, `--vram`, `--gpu-tier`,
`--gpu-quality`, `--target-fps` and `--allow-slow-gpu`, including
`--flag=value` spellings.

- **Roadside output.** Supply a distinct absolute `ROADSIDE_WALK_OUT` for
  each walk. The walker creates it and refuses an existing path. A
  `--settings FILE` template is copied to `settings.txt`, where the game can
  write its own changes. Without a template, an empty file selects the
  game's defaults. Set `display.size` in the template to control the window
  size. Use `-f` for frame traces in this mode.
- **Command driver output.** With `ROADSIDE_WALK_OUT` empty or unset, the
  walker uses the queue's `PWQ_TREE` and existing `PWQ_OUT` directory to
  recognize the job. The selected `-c` checkout must match `PWQ_TREE`. For
  example, DemoGame uses
  `walk.sh -c "$PWQ_TREE" -b target/playtest/demogame -t TAG -r 'Game ready'`.
  The walk uses `target/playtest/walk-TAG` under that checkout, so verify
  commands and `keep` patterns can read it at the usual path. It locks the
  directory before GPU admission and rejects a duplicate tag while the
  walk is pending or active. Use distinct tags and separate writable files
  in each group, including in its setup and assertions. Use `--settings FILE`,
  `--trace-frames FILE` or `--record FILE` with private files inside that
  tag's directory. Relative paths resolve from `PWQ_TREE`. Each option
  accepts one separate path argument. Use either `--trace-frames FILE` or
  `-f`. The walker checks settings and recording sidecars and screenshot
  paths for escapes and shared files. The tag's XDG `data/` and `config/`
  directories accept regular files with a single link. Read-only game inputs
  such as `--scenario` pass through. The launch adds `--agent-playtest` and
  leaves scratch saves and default settings to the game.

Walks outside these modes use the legacy serial lock.

Current walkers share a FIFO across lanes in the same `XDG_RUNTIME_DIR`
(default `/run/user/<uid>`). Parallel walks hold a shared lock on
`roadside-walk-internal.lock` and one of eight exclusive slots. Command-driver
jobs can set `verify.walk_slots` to an integer from 1 to 8 and default to 3.
The queue applies the lower of this setting and the optional shared
`$XDG_STATE_HOME/dark-factory/walk-slots` limit at group launch.
Roadside-output walks use a limit of 3. Each waiting walk counts all eight
slots, including those held by jobs with higher limits. Use the same updated
walker across parallel lanes before opting in to slots above four. Serial walks,
including older walkers, take the legacy lock exclusively. A blocked legacy
writer takes priority over new shared admissions while the active walks drain.
FIFO waiters wake on an earlier ticket closing. When full, the queue
head wakes on a slot closing and rechecks the locks and resource budget.
A two-second fallback covers missed events and parent exit. Telemetry and
warmup checks still use timed retries.
The first walk checks for another `roadside-picnic` process and 12 GiB of
available RAM. Further walks can start when every running slot passed its
startup check at least five seconds earlier and a fresh `nvidia-smi` sample
reports all of the following:

- Exactly one NVIDIA GPU with a numeric utilization reading below 90%.
- Free VRAM of at least 1024 MiB plus the estimated VRAM for the next walk.
  The estimate divides all currently used VRAM by the number of active
  walks, rounds up, and applies a floor of 4096 MiB for Roadside output or
  1536 MiB for command-driver output.
- At least 16 GiB of host `MemAvailable` from `/proc/meminfo`.

Before admitting any slot, including the first or an exclusive walk, the
walker accounts for active `df-budget` reservations in the user's state
directory. It excludes the group named by `DF_RESOURCE_GROUP`. When the
variable is unset, it counts all groups. Reserved RAM is added to the 12 GiB
first-walk or 16 GiB parallel floor. A VRAM hold must fit alongside the next
walk's estimated VRAM and the 1024 MiB margin. For the first walk, the estimate
uses the corresponding 4096 or 1536 MiB floor. A GPU compute hold is added to
sampled utilization, and the sum must be below 90%.

With a foreign GPU hold, invalid, missing, timed-out, or multi-device telemetry
blocks admission. Without a GPU hold, missing or invalid telemetry in parallel
mode switches the waiting walk to the exclusive legacy lock after active walks
drain. The walk keeps its private display and directories. Resource waits keep
their FIFO place, release the legacy lock between checks, and report the blocker.
The walker refreshes reservations and telemetry until admission or the `-T`
deadline, so releasing a hold can unblock it. `-T` separately bounds game readiness.

The offline admission tests use fake games, X servers, memory readings, and
NVIDIA telemetry. Run them from the repository root.

```sh
TMPDIR=/var/tmp /usr/bin/python3 -B -m unittest discover -s integrations/roadside/walk -p test_gpu_admission.py
```

## Game-only audio capture

Add `-A` to an ordinary walk or `--audio` to a
[queued walk](../README.md). Example (with the game already built):

```sh
$DF_FACTORY/integrations/roadside/walk/walk.sh -t audio-mute -A \
  -i "sleep:3 shot:before key:n:0.2 down:w sleep:3 shot:muted up:w key:n:0.2 sleep:3 shot:unmuted"
```

The audio capture starts with the game and ends when it exits. It uses a
private playback-only PulseAudio server with one null sink, pointing the
game's PulseAudio and ALSA defaults there. The private server and capture
helpers do not connect to the caller's D-Bus session. It records only that sink's monitor;
never the user's microphone or desktop audio, and never changes their audio
defaults. Requires Python 3, `pulseaudio`, `pactl`, `parec` and the ALSA
PulseAudio plugin (`libasound2-plugins` on Debian/Ubuntu). A missing or empty
WAV, no playback stream, or recorder failure makes the walk fail; a real
muted stream may be silent. The walker prints the absolute WAV path and its
duration; the queue includes both in its result (`audio_wav`, `audio_seconds`).
Listen to the resulting WAV, and compare peak/RMS over active-play intervals
before claiming a
cue or mute works. A successful capture is not by itself proof of audible
gameplay. `-V` still creates a separate video with no audio track.

Notes:

- The current stock game uses 2/3/Q/E for forward/back/left/right rolls
  (relative to the stalker's facing), F for interactions, P for free camera
  and F7 for lifting/restoring fog of war. The automatic quit at the end is
  handled by the walker; do not put a Q quit in current gameplay step scripts.
  Archived binaries still have their own original controls.

- `-V` video: the pointer must stay off the window's edges (6 px pan zone) and
  off objects (their tooltips cover the view): park it with e.g. `move:0:-300`
  first, and pair every `drag:3:DX:0:0.5` with `drag:3:-DX:0:0.5` (xinput.py needs the seconds) so an orbit returns
  the pointer. Cut clips into one film with ffmpeg `trim` and `xfade`.

- Do not pass `-- --new`: the game then starts a new game instead of the
  scratch save, so the stalker starts at the hangar spawn whatever `-x`, `-y`, `-z`
  and `-H` say (the script warns). The scratch save already starts the game
  fresh apart from them.
- The game no longer enters on any key: without `--continue` or `--new` the
  splash waits on its load list (Up/Down, Enter).

- The game must be built first; a playtest build matches release speed within
  a few percent and rebuilds in under a minute.
- All walks take the per-user GPU lock before touching the scratch save or
  starting recorders. Low RAM keeps the walk in the FIFO until memory recovers
  or the original `-T` admission deadline expires. The log shows available and
  required GiB, including other groups' RAM reservations. The first walk stops
  immediately if an unmanaged `roadside-picnic` process is running or the
  process check fails. An invalid RAM measurement also stops admission.
  A crash or failure to quit returns a nonzero exit. The shared
  [agent queue](../README.md) can build and run the walk from a pinned
  revision and put its evidence in a new private `ROADSIDE_WALK_OUT` directory.
- Xvfb renders through the GPU, and frame times there track the GPU's P-state:
  about 34 ms at P0 on the RTX 2060, about 75 ms when the driver holds it at
  P3/P5. Record `-g` whenever comparing runs.
- Needs `Xvfb`, `xdpyinfo`, ImageMagick (`capture.sh`), and the Xlib venv that
  `xinput.py` uses (`XLIB_PYTHON`, default `~/.cache/agentic-xlib-venv/bin/python`).

## Staging what a script cannot (`--place`, `--orders`)

Pass the game's playtest-only scene aid after `--` (`src/playtest_aid.rs`,
native only; nothing happens without the flags):

- `--place mutt <x> <z>` / `--place machine <x> <z>`: puts one down in the Zone
  (repeat the flag for more) and lures it straight into the nearest anomaly's
  centre; the anomaly judges it and the remains log keeps the body (`K` shows
  the outlines). Place it 10-60 m from a bald, within the stalker's roam
  (about 180 m), so it is active.
- `--place gun-lock <x> <z>`: a Mutt standing still where a Perimeter gun sees
  it (west of the wall within 400 m, in the guarded stretch), for the line-of-fire
  walk: stand between the muzzle and it, then step 2 m aside.
- `--orders "x,z x,z ..."`: world waypoints for the stalker, queued as if
  Shift-clicked (the first sets off at once, each is routed from the one
  before, so the maze walk is one call).

Example, a Mutt lured into bald 0 while the stalker waits:
`walk.sh -t lure -x -30 -z 10 -b "$PWD/target/playtest/roadside-picnic" -s "20 15" -- --place mutt -40 14`

A malformed flag is logged (`Playtest aid off: ...`) and ignored.
