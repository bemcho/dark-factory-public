"""Roadside game build, test and playtest driver."""
import argparse
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import wave

import cargo_cache
from lane_support import CPU_LIMIT_ENV, MIN_MEM_GB, lane_fds, output, save, wait_for_memory

KIT = Path(__file__).resolve().parents[2] / "integrations/roadside"
WALK = KIT / "walk/walk.sh"
WALK_MEM_GB = 12.0
ENV_NAMES = ("RUSTUP_TOOLCHAIN", "RUSTFLAGS", "RUSTUP_HOME", "X11_APP_SCREENSHOT",
             *cargo_cache.ENV_NAMES)

# Cargo jobs per build, test and gate. The lane runs one job at a time and no game runs meanwhile, so the
# playtest profile's 16 codegen units can use half the cores (-j 2 made a playtest build 3-4 minutes).
BUILD_JOBS = str(max(1, int(os.environ.get("ROADSIDE_QUEUE_JOBS", "6"))))
COMPACT_OUTPUT = ("--quiet", "--message-format=short")
RESULT = re.compile(r"^test result: \w+\. (\d+) passed; (\d+) failed; (\d+) ignored")

def actions(config):
    for key in config.keys() - {"driver"}:
        raise ValueError(f"unknown pwq.json key: {key}")
    return {
            "check": "fast: fmt --check, clippy -D warnings and every test target type-checked, "
                     "nothing built or run (the development loop; tests run in bulk at integration)",
            "test": "unit tests by name (several names run in turn), or an integration target",
            "gate": "fmt --check, clippy -D warnings and every test of the revision (playtest; --profile release for the shipping profile)",
            "build": "build the game and keep the executable",
            "walk": "build, then a headless screenshot walk"}


def add_options(s, action):
    s.add_argument("--profile", choices=("playtest", "dev", "release"),
                   default="playtest")
    if action == "test":
        s.add_argument("filters", nargs="*", help="nonempty Rust test name substrings")
        s.add_argument("--test", dest="test_target", help="an integration test target, e.g. "
                       "terrain_shader (names are then optional)")
        s.add_argument("--ignored", action="store_true", help="run the #[ignore] tests")
        s.add_argument("--nocapture", action="store_true",
                       help="retain successful Rust test stdout/stderr in the job log")
    if action == "walk":
        s.add_argument("-x", type=float, default=840)
        s.add_argument("-y", type=float, help="scratch start elevation in metres (default 1)")
        s.add_argument("-z", type=float, default=-108)
        s.add_argument("--car", help="the parked car as 'X Y Z HEADING' (default the yard, "
                       "848.5 0.45 -104.5 0.3), e.g. '30 0 10 -1.5708'")
        s.add_argument("--hour", type=float, default=12)
        s.add_argument("--inputs", default="")
        s.add_argument("--audio", action="store_true", help="record game-only stereo WAV")
        s.add_argument("--video", action="store_true", help="record the game window to MP4")
        s.add_argument("--watch", action="store_true", help="periodically publish a private game-window JPEG")
        s.add_argument("--gaps", default="0.5")
        s.add_argument("--screen", help="a private X display of this size (walk.sh -S), e.g. 2560x1440")
        s.add_argument("--gpu-log", action="store_true",
                       help="log the GPU's P-state and clock to walk/gpu.csv (walk.sh -g)")
        s.add_argument("--extra", default="", help="save lines, '|' between them "
                       "(walk.sh -e, e.g. 'chapter1 done|finished 1')")
        s.add_argument("--timeout", type=int, default=0, help="walk.sh -T seconds")
        s.add_argument("game_args", nargs=argparse.REMAINDER, help="after --: game flags "
                       "(--place mutt X Z, --orders 'x,z x,z')")


def validate(args, config, root):
    if args.action == "test":
        bad = [n for n in args.filters if not n.strip() or n.startswith("-")]
        if bad or not (args.filters or args.test_target):
            raise ValueError("expected nonempty test names, not harness flags (or give --test TARGET)")
    if args.action == "walk":
        if args.y is not None and not math.isfinite(args.y):
            raise ValueError("-y requires a finite start elevation")
        args.named_shots = (output(sys.executable, WALK.with_name("steps.py"),
                                   "names", args.inputs).splitlines() if args.inputs else [])
        if not args.gaps and not args.named_shots:
            raise ValueError("request a named checkpoint or a trailing capture")
        if args.gaps and not re.fullmatch(r"\d+(?:\.\d+)?(?: +\d+(?:\.\d+)?)*", args.gaps):
            raise ValueError("--gaps requires nonnegative capture delays (seconds)")
        if args.screen is not None and not re.fullmatch(r"[1-9]\d*x[1-9]\d*", args.screen):
            raise ValueError("--screen requires WxH in pixels, e.g. 2560x1440")
        if args.game_args and args.game_args[0] == "--":
            args.game_args = args.game_args[1:]
    data = dict(target=str(Path(os.getenv("ROADSIDE_QUEUE_TARGET", root / "target")).resolve()),
                profile=args.profile)
    if args.action == "test":
        data.update(filters=args.filters, filter=" ".join(args.filters),
                    test_target=args.test_target, ignored=args.ignored,
                    nocapture=args.nocapture)
    if args.action == "walk":
        data["shots"] = len(args.gaps.split())
        data["named_shots"] = args.named_shots
        data["audio"] = args.audio
        data["video"] = args.video
        data["watch"] = args.watch
        data["gpu_log"] = args.gpu_log
        data["walk"] = ["-x", str(args.x), "-z", str(args.z), "-H", str(args.hour),
                        "-s", args.gaps, "-i", args.inputs, "-f"]
        if args.y is not None:
            data["walk"] += ["-y", str(args.y)]
        if args.car:
            data["walk"] += ["-k", args.car]
        if args.extra:
            data["walk"] += ["-e", args.extra]
        if args.audio:
            data["walk"].append("-A")
        if args.video:
            data["walk"].append("-V")
        if args.watch:
            data["walk"].append("-W")
        if args.screen:
            data["walk"] += ["-S", args.screen]
        if args.gpu_log:
            data["walk"].append("-g")
        if args.timeout:
            data["walk"] += ["-T", str(args.timeout)]
        data["game_args"] = args.game_args
    return data


def describe(data):
    return data.get("filter") or data.get("profile", "")


def memory(data):
    return MIN_MEM_GB


def admission_memory(data):
    if data["kind"] == "walk":
        return max(memory(data), WALK_MEM_GB)
    return memory(data)


def counted(cmd, tree, env):
    """Run a cargo test command echoing its output; return (passed, failed, ignored) summed."""
    totals = [0, 0, 0]
    with subprocess.Popen(cmd, cwd=tree, env=env, stdout=subprocess.PIPE, text=True,
                          errors="replace", pass_fds=lane_fds()) as proc:
        for line in proc.stdout:
            print(line, end="", flush=True)
            result = RESULT.match(line)
            if result:
                totals = [a + int(b) for a, b in zip(totals, result.groups())]
        if proc.wait():
            raise subprocess.CalledProcessError(proc.returncode, proc.args)
    return tuple(totals)


def perform_test(data, tree, env):
    cargo = ["cargo", "test", "--locked", *COMPACT_OUTPUT, "-j", env.get(CPU_LIMIT_ENV, BUILD_JOBS),
             "--profile", data["profile"]]
    cargo += ["--test", data["test_target"]] if data["test_target"] else ["--bin", "roadside-picnic"]
    # `cargo test` takes ONE filter: several run as several calls in this job.
    options = ["--ignored"] if data["ignored"] else []
    # Old queued jobs predate this explicit opt-in and keep the default capture.
    if data.get("nocapture", False):
        options.append("--nocapture")
    for name in data["filters"] or [""]:
        harness = options + ([name] if name else [])
        passed, _failed, _ignored = counted([*cargo, *(["--", *harness] if harness else [])],
                                            tree, env)
        if not passed:
            raise ValueError(f"no passing test matched {name or 'the target'!r}")


def perform_gate(data, tree, env):
    """The project's gate on the pinned revision: fmt, clippy -D warnings, every test."""
    profile = ["--locked", *COMPACT_OUTPUT, "-j", env.get(CPU_LIMIT_ENV, BUILD_JOBS),
               "--profile", data["profile"]]
    print("== cargo fmt -- --check", flush=True)
    subprocess.run(["cargo", "fmt", "--", "--check"], cwd=tree, env=env, check=True,
                   pass_fds=lane_fds())
    print("== cargo clippy -- -D warnings", flush=True)
    subprocess.run(["cargo", "clippy", *profile, "--", "-D", "warnings"], cwd=tree, env=env,
                   check=True, pass_fds=lane_fds())
    print("== cargo test", flush=True)
    passed, failed, ignored = counted(["cargo", "test", *profile], tree, env)
    if failed or not passed:
        raise ValueError(f"tests: {passed} passed, {failed} failed")
    data["tests"] = dict(passed=passed, failed=failed, ignored=ignored)
    print(f"gate passed: fmt ok, clippy ok, {passed} passed, {failed} failed, {ignored} ignored",
          flush=True)


def perform_check(data, tree, env):
    """Fast compile and lint check: fmt, clippy -D warnings (as the gate), then every test target
    type-checked but not built or run. No codegen, no link: several times faster than a test or
    gate job, so development iterates here and the real tests run once, in bulk, at integration."""
    profile = ["--locked", *COMPACT_OUTPUT, "-j", env.get(CPU_LIMIT_ENV, BUILD_JOBS),
               "--profile", data["profile"]]
    print("== cargo fmt -- --check", flush=True)
    subprocess.run(["cargo", "fmt", "--", "--check"], cwd=tree, env=env, check=True,
                   pass_fds=lane_fds())
    print("== cargo clippy -- -D warnings", flush=True)
    subprocess.run(["cargo", "clippy", *profile, "--", "-D", "warnings"], cwd=tree, env=env,
                   check=True, pass_fds=lane_fds())
    print("== cargo check --tests", flush=True)
    subprocess.run(["cargo", "check", *profile, "--tests"], cwd=tree, env=env, check=True,
                   pass_fds=lane_fds())
    print("check passed: fmt ok, clippy ok, test targets type-check (nothing was run)", flush=True)


def perform_walk(data, tree, env, record):
    wait_for_memory(WALK_MEM_GB)
    data.update(state="walking", walk_output=str(Path(data["job"]) / "walk"))
    save(record, data)
    game = ["--", *data["game_args"]] if data["game_args"] else []
    fds = lane_fds()
    walk_env = dict(env, ROADSIDE_WALK_OUT=data["walk_output"])
    if fds:
        walk_env["PWQ_LANE_FD"] = str(fds[0])
    subprocess.run([str(WALK), "-c", str(tree), "-b", data["binary"], "-t", data["id"],
                    *data["walk"], *game], cwd=tree, env=walk_env, check=True, pass_fds=fds)
    out = Path(data["walk_output"])
    labels = [*data.get("named_shots", []), *range(data["shots"])]
    shots = [out / f"{data['id']}-{label}.png" for label in labels]
    if not (out / "frames.csv").stat().st_size or not all(s.stat().st_size for s in shots):
        raise ValueError("walk finished without required frames or screenshots")
    data["screenshots"] = [str(s) for s in shots]
    for requested, field, name in (("video", "video_mp4", f"{data['id']}.mp4"),
                                   ("watch", "watch_frame", "watch.jpg"),
                                   ("gpu_log", "gpu_csv", "gpu.csv")):
        if data.get(requested):
            media = out / name
            if not media.is_file() or not media.stat().st_size:
                raise ValueError(f"requested {requested} capture missing: {media}")
            data[field] = str(media)
    if data.get("audio"):
        wav = out / "game.wav"
        with wave.open(str(wav)) as w:
            if w.getnchannels() != 2 or w.getsampwidth() != 2:
                raise ValueError(f"game audio is not stereo 16-bit PCM: {wav}")
            if not w.readframes(1):
                raise ValueError(f"empty game audio: {wav}")
            data["audio_seconds"] = w.getnframes() / w.getframerate()
        data["audio_wav"] = str(wav)
    data["game_log"] = str(out / "game.log")
    with (out / "game.log").open(errors="replace") as log:
        plain = [re.sub(r"\x1b\[[0-9;]*m", "", line).rstrip() for line in log]
    # The scene aid reports what it did with `Playtest aid:` lines: keep them with the result.
    data["aid_lines"] = [line for line in plain if "Playtest aid:" in line][:30]
    if any(re.search(r"(?:^|\s)ERROR\b|panicked", line) for line in plain):
        raise ValueError(f"game logged an error; inspect {out / 'game.log'}")


def prepare(data, tree, job):
    # Own both Cargo directories. New Cargo versions independently configure
    # intermediate artifacts (including executable/test dep-info) via build-dir.
    env = dict(os.environ, CARGO_TARGET_DIR=data["target"], CARGO_BUILD_BUILD_DIR=data["target"],
               XDG_DATA_HOME=str(job / "data"))
    if limit := data.get("cpu_jobs_limit"):
        env["CARGO_BUILD_JOBS"] = str(limit)
    if baseline := cargo_cache.configure(tree, env):
        data["sccache_start"] = baseline
    return env


def perform(data, tree, job, record, env):
    try:
        return build(data, tree, env, job, record)
    finally:
        cargo_cache.report(env, data.get("sccache_start"))


def build(data, tree, env, job, record):
    if data["kind"] == "test":
        return perform_test(data, tree, env)
    if data["kind"] == "gate":
        return perform_gate(data, tree, env)
    if data["kind"] == "check":
        return perform_check(data, tree, env)
    cargo = ["cargo", "build", "--locked", "--quiet", "-j", env.get(CPU_LIMIT_ENV, BUILD_JOBS),
             "--profile", data["profile"], "--bin", "roadside-picnic",
             "--message-format=json-render-diagnostics,json-diagnostic-short"]
    messages = job / "cargo.jsonl"
    with messages.open("w") as stream:
        subprocess.run(cargo, cwd=tree, env=env,
                       stdout=stream, check=True, pass_fds=lane_fds())
    with messages.open() as stream:
        bins = [m["executable"] for m in map(json.loads, stream)
                if m.get("executable") and m["target"]["name"] == "roadside-picnic"]
    if len(bins) != 1:
        raise ValueError("Cargo did not identify one game executable")
    binary = job / "roadside-picnic"
    shutil.copy2(bins[0], binary)
    data["binary"] = str(binary)
    data["binary_sha256"] = output("sha256sum", binary).split()[0]
    if data["kind"] == "walk":
        perform_walk(data, tree, env, record)
