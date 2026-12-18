"""Where the X11 input and capture helpers (`xinput.py`, `capture.sh`) are.

They are agentic-tooling's `media/x11-app-screenshot`, a general tool this repository does not own:
`X11_APP_SCREENSHOT` names the folder, else the installed agentic-tooling copy, else the snapshot
the standalone ZIP carries under `extras/`. Run as a script it prints the folder (for walk.sh).
"""
import os
from pathlib import Path


def folder():
    named = os.environ.get("X11_APP_SCREENSHOT")
    if named:
        return Path(named).resolve()  # walk.sh changes directory before it uses them
    installed = Path.home() / ".local/share/dark-factory/x11-app-screenshot"
    bundled = Path(__file__).resolve().parents[3] / "extras/x11-app-screenshot"
    return installed if installed.is_dir() or not bundled.is_dir() else bundled


if __name__ == "__main__":
    print(folder())
