"""Admit one walk using the lock descriptors inherited from walk.sh."""

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

# The extracted kit may run this script from a different project's checkout.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from dark_factory.budgets import LedgerBusy, admission_holds
from dark_factory.file_events import IN_CLOSE_WRITE, wake_on_change


POLL_SECONDS = 0.5
WARMUP_SECONDS = 5
GPU_TARGET = 90
MIN_RAM_GIB = 12
PARALLEL_RAM_GIB = 16
MIN_WALK_VRAM_MIB = 4096
MIN_COMMAND_WALK_VRAM_MIB = 1536
VRAM_RESERVE_MIB = 1024
SERIAL = -1


def try_lock(fd, mode=fcntl.LOCK_EX):
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def pause(remaining):
    time.sleep(min(POLL_SECONDS, remaining()))


@contextmanager
def admission_turn(directory, remaining):
    """The oldest live ticket alone can try admitting a walk."""
    directory.mkdir(mode=0o700, exist_ok=True)
    with (directory / "register").open("a") as register:
        while not try_lock(register):
            pause(remaining)
        ticket = directory / f"ticket-{time.monotonic_ns():020d}-{os.getpid()}"
        with ticket.open("x") as own:
            try_lock(own)
            fcntl.flock(register, fcntl.LOCK_UN)
            try:
                while prior := earlier_waiter(ticket):
                    # Closing the ticket also wakes us after an unclean exit.
                    with wake_on_change([prior], mask=IN_CLOSE_WRITE) as wake:
                        if earlier_waiter(ticket) == prior:
                            wake(min(2, remaining()))
                yield
            finally:
                ticket.unlink(missing_ok=True)


def earlier_waiter(ticket):
    for path in sorted(ticket.parent.glob("ticket-*")):
        if path.name >= ticket.name:
            break
        try:
            with path.open("r") as fd:
                if not try_lock(fd):
                    return path
                # A cancelled waiter may already have removed its ticket.
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            continue
    return None


def probe(command, remaining):
    return subprocess.run(command, capture_output=True, text=True, errors="replace",
                          timeout=min(2, remaining()))


def telemetry(remaining):
    try:
        result = probe(["nvidia-smi", "--query-gpu=utilization.gpu,memory.free,memory.total",
                        "--format=csv,noheader,nounits"], remaining)
        if result.returncode or len(result.stdout.splitlines()) != 1:
            return None
        utilization, free, total = map(int, result.stdout.split(","))
        if 0 <= utilization <= 100 and 0 <= free <= total and total > 0:
            return utilization, free, total
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return None


def ram_blocker(active, reserved, remaining):
    result = probe(["awk", '/^MemAvailable:/ && $3 == "kB" {print $2}', "/proc/meminfo"], remaining)
    value = result.stdout.strip()
    if result.returncode or not value.isdecimal():
        raise ValueError("GPU slot unavailable: cannot measure MemAvailable in /proc/meminfo")
    available = int(value) / (1024 * 1024)
    required = (PARALLEL_RAM_GIB if active else MIN_RAM_GIB) + reserved
    if available < required:
        detail = f" including {reserved:g} GiB reserved by other groups" if reserved else ""
        return f"insufficient RAM: {available:.2f} GiB available, {required:g} GiB required{detail}"
    return None


def check_single_walk(remaining):
    game = probe(["pgrep", "-x", "roadside-picnic"], remaining)
    if game.returncode == 0:
        raise ValueError("GPU slot unavailable: unmanaged roadside-picnic is running")
    if game.returncode != 1:
        raise ValueError(f"GPU slot unavailable: process check failed (pgrep exited {game.returncode})")


def warmed_up(active):
    uptime = float(Path("/proc/uptime").read_text().split()[0])
    for fd in active:
        try:
            ready = float(os.pread(fd, 64, 0).strip())
        except ValueError:
            return False
        if not 0 <= ready <= uptime - WARMUP_SECONDS:
            return False
    return True


def lock_identity(fd):
    lock = os.fstat(fd)
    return f"{os.major(lock.st_dev):02x}:{os.minor(lock.st_dev):02x}:{lock.st_ino}"


def kernel_locks():
    with open("/proc/locks") as locks:
        for line in locks:
            yield line.split()


def legacy_writer_waiting(identity):
    return any(fields[1:5] == ["->", "FLOCK", "ADVISORY", "WRITE"] and fields[6] == identity
               for fields in kernel_locks())


def keep_owner_visible(identity, descriptors):
    # In a PID namespace /proc/locks can hide a lock after its original
    # owner exits, including any waiters blocked by that lock. Keep this
    # PID alive while the walker or game holds the open file description.
    for fd in (*descriptors, sys.stdout.fileno(), sys.stderr.fileno()):
        os.close(fd)
    owner = ["FLOCK", "ADVISORY", "READ", str(os.getpid()), identity]
    while any(fields[1:6] == owner for fields in kernel_locks()):
        time.sleep(POLL_SECONDS)


def slot_status(slots):
    free = []
    active = []
    for index, fd in enumerate(slots):
        if try_lock(fd):
            fcntl.flock(fd, fcntl.LOCK_UN)
            free.append(index)
        else:
            active.append(fd)
    return free, active


def wait_for_slot(slots, slot_limit, remaining):
    # A writable close is a hint. Other walkers may close unused descriptors.
    paths = (f"/proc/self/fd/{fd}" for fd in slots)
    with wake_on_change(paths, mask=IN_CLOSE_WRITE) as wake:
        _, active = slot_status(slots)
        if len(active) >= slot_limit:
            wake(min(2, remaining()))


def admit(remaining, legacy, slots, min_walk_vram, identity, *, slot_limit=None):
    serial = not slots
    slot_limit = len(slots) if slot_limit is None else slot_limit
    last_blocker = None
    while True:
        remaining()
        # Older walkers block in flock -w without taking an admission ticket.
        # Leave the legacy lock alone while one waits for the readers to drain.
        if not serial and legacy_writer_waiting(identity):
            pause(remaining)
            continue
        # Read the ledger before taking the legacy lock. Keep the FIFO ticket
        # across retries, but release the legacy lock whenever admission fails.
        group = os.environ.get("DF_RESOURCE_GROUP")
        try:
            with admission_holds(group, Path.cwd()) as holds:
                pass
        except LedgerBusy:
            pause(remaining)
            continue
        mode = fcntl.LOCK_EX if serial else fcntl.LOCK_SH
        if not try_lock(legacy, mode):
            pause(remaining)
            continue
        admitted = None
        blocker = None
        full = False
        try:
            free_slots, active = ([], []) if serial else slot_status(slots)
            full = not serial and len(active) >= slot_limit
            if serial or (free_slots and not full and warmed_up(active)):
                gpu_held = holds.get("vram_gb", 0) or holds.get("gpu_percent", 0)
                sample = telemetry(remaining) if gpu_held or not serial else None
                blocker = gpu_reservation_blocker(holds, sample, len(active), min_walk_vram)
                if not blocker:
                    if not serial and sample is None:
                        print("GPU telemetry unavailable; waiting for an exclusive walk slot",
                              file=sys.stderr, flush=True)
                        serial = True
                        continue
                    if not active:
                        check_single_walk(remaining)
                    headroom = not active or has_gpu_headroom(sample, len(active), min_walk_vram)
                    if headroom:
                        blocker = ram_blocker(len(active), holds.get("ram_gb", 0), remaining)
                    if headroom and not blocker and (serial or not legacy_writer_waiting(identity)):
                        # Probes can be slow. Revalidate under the publication
                        # lock and keep only the actual claim inside it.
                        with admission_holds(group, Path.cwd()) as current:
                            remaining()
                            if current != holds:
                                blocker = "reservations changed during probes"
                            elif serial:
                                admitted = SERIAL
                                return admitted
                            else:
                                index = free_slots[0]
                                fcntl.flock(slots[index], fcntl.LOCK_EX | fcntl.LOCK_NB)
                                os.ftruncate(slots[index], 0)
                                admitted = index
                                return admitted
        except LedgerBusy:
            blocker = "resource ledger busy"
        finally:
            if admitted is None:
                fcntl.flock(legacy, fcntl.LOCK_UN)
        # Small changes to MemAvailable should not produce a line every poll.
        reason = "RAM" if blocker and blocker.startswith("insufficient RAM:") else blocker
        if reason and reason != last_blocker:
            print(f"waiting for GPU slot: {blocker}", file=sys.stderr, flush=True)
        last_blocker = reason
        if full:
            wait_for_slot(slots, slot_limit, remaining)
        else:
            pause(remaining)


def walk_vram_needed(sample, active, min_walk_vram):
    _, free, total = sample
    measured = (total - free + active - 1) // active if active else 0
    return max(min_walk_vram, measured) + VRAM_RESERVE_MIB


def gpu_reservation_blocker(holds, sample, active, min_walk_vram):
    vram = holds.get("vram_gb", 0)
    gpu = holds.get("gpu_percent", 0)
    if vram or gpu:
        if sample is None:
            return "GPU telemetry unavailable with foreign VRAM or GPU compute reservations"
        utilization, free, _ = sample
        if vram and free < walk_vram_needed(sample, active, min_walk_vram) + vram * 1024:
            return f"insufficient VRAM with {vram:g} GiB reserved by other groups"
        if gpu and utilization + gpu >= GPU_TARGET:
            return f"insufficient GPU compute headroom with {gpu:g}% reserved by other groups"
    return None


def has_gpu_headroom(sample, active, min_walk_vram):
    utilization, free, _ = sample
    return utilization < GPU_TARGET and free >= walk_vram_needed(sample, active, min_walk_vram)


def main(timeout, parent, lock_path, legacy, command_walk, slot_limit, *slots):
    deadline = time.monotonic() + int(timeout)
    parent_pid = int(parent)

    def remaining():
        # A SIGKILL cannot run the shell's cleanup trap. Give up its place
        # in line on the next poll if the original walker disappears.
        if os.getppid() != parent_pid:
            raise SystemExit(1)
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("timed out waiting for the GPU slot")
        return seconds

    directory = Path(f"{lock_path}.wait")
    min_walk_vram = MIN_COMMAND_WALK_VRAM_MIB if command_walk == "1" else MIN_WALK_VRAM_MIB
    legacy = int(legacy)
    slots = list(map(int, slots))
    identity = lock_identity(legacy)
    with admission_turn(directory, remaining):
        slot = admit(remaining, legacy, slots, min_walk_vram, identity, slot_limit=int(slot_limit))
    print(slot, flush=True)
    if slot != SERIAL:
        keep_owner_visible(identity, (legacy, *slots))


if __name__ == "__main__":
    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    try:
        main(*sys.argv[1:])
    except (OSError, ValueError, subprocess.SubprocessError) as err:
        sys.exit(f"walk.sh: {err}")
