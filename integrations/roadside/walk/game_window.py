"""Find the walk's X11 window and observe its first visible frame."""
import os
import sys
import time

from Xlib import X, Xatom, display, error


def owned_windows(connection, session):
    pid_atom = connection.intern_atom("_NET_WM_PID")

    def visit(parent):
        for win in parent.query_tree().children:
            try:
                attributes = win.get_attributes()
                if attributes.map_state != X.IsViewable:
                    continue
                pid = win.get_full_property(pid_atom, Xatom.CARDINAL)
                if pid is not None and len(pid.value) == 1:
                    try:
                        owned = os.getsid(int(pid.value[0])) == session
                    except ProcessLookupError:
                        owned = False
                    if owned and attributes.win_class == X.InputOutput:
                        yield win.id
                        continue
                # A window manager can reparent the client window.
                yield from visit(win)
            except error.BadWindow:
                continue  # The window disappeared during discovery.

    return list(visit(connection.screen().root))


def color_planes(connection, window):
    visual_id = window.get_attributes().visual
    for index in range(connection.screen_count()):
        for depth in connection.screen(index).allowed_depths:
            for visual in depth.visuals:
                if visual.visual_id == visual_id:
                    return visual.red_mask | visual.green_mask | visual.blue_mask
    return 0


def visible_frame(window, planes):
    """Probe the visible region, even when the window extends off-screen."""
    geometry = window.get_geometry()
    root = geometry.root
    screen = root.get_geometry()
    position = root.translate_coords(window, 0, 0)
    x, y = max(0, -position.x), max(0, -position.y)
    width = min(geometry.width, screen.width - position.x) - x
    height = min(geometry.height, screen.height - position.y) - y
    if width <= 0 or height <= 0:
        return False

    try:
        # ZPixmap zeroes unrequested planes. Ignore alpha in visuals with one.
        return bool(window.get_image(x, y, width, height, X.ZPixmap, planes).data.strip(b"\0"))
    except error.BadMatch:
        return False  # The game can resize or temporarily unmap during startup.


def wait_visible_frame(window_id):
    # walk.sh runs this probe under its startup deadline, including blocked X I/O.
    connection = display.Display()
    try:
        window = connection.create_resource_object("window", window_id)
        planes = color_planes(connection, window)
        if not planes:
            sys.exit(f"startup frame check requires RGB color planes on {window.id:#x}")
        while not visible_frame(window, planes):
            time.sleep(0.1)
    except (error.BadWindow, error.BadDrawable):
        sys.exit(f"game window {window_id:#x} disappeared while waiting for a startup frame")
    finally:
        connection.close()


def main():
    if sys.argv[1] == "--wait-visible-frame":
        wait_visible_frame(int(sys.argv[2], 0))
        return
    wait = sys.argv[1] == "--wait-window"
    session = int(sys.argv[2] if wait else sys.argv[1])
    # Keep one connection while waiting for an early log marker's window.
    # Leave time for the diagnostic before walk.sh's five-second watchdog.
    deadline = time.monotonic() + 4
    connection = display.Display()
    windows = owned_windows(connection, session)
    while wait and not windows and time.monotonic() < deadline:
        time.sleep(0.1)
        windows = owned_windows(connection, session)
    connection.close()
    if len(windows) != 1:
        sys.exit(f"expected one owned game window in session {session}; found {len(windows)}")
    print(hex(windows[0]))


if __name__ == "__main__":
    main()
