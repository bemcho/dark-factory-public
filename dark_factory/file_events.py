"""Linux file change subscriptions for local DF controllers."""
from contextlib import ExitStack, contextmanager
import ctypes
import os
import select
import time


DEFAULT_MASK = 0x00000C06  # IN_MODIFY | IN_ATTRIB | IN_DELETE_SELF | IN_MOVE_SELF
IN_CLOSE_WRITE = 0x00000008


@contextmanager
def changes(paths, *, mask=DEFAULT_MASK):
    """Subscribe before rechecking. Atomic replacement invalidates the old watch."""
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_CLOEXEC)
    if fd < 0:
        raise OSError("cannot create file watch")
    try:
        for path in paths:
            if libc.inotify_add_watch(fd, os.fsencode(path), mask) < 0:
                raise OSError(f"cannot watch {path}")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def wake_on_change(paths, *, mask=DEFAULT_MASK):
    """Arm before checking state. Call the yielded wait once, then re-arm."""
    with ExitStack() as stack:
        try:
            fd = stack.enter_context(changes(paths, mask=mask))
        except (AttributeError, OSError):
            yield lambda seconds: time.sleep(min(seconds, 1))
            return
        poll = select.poll()
        poll.register(fd, select.POLLIN)
        yield lambda seconds: poll.poll(max(1, int(seconds * 1000)))
