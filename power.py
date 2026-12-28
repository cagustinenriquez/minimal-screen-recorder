"""Turn the computer off, for "Shut down when saving is done"."""

import logging
import os
import subprocess

SNAP_CONNECT_SHUTDOWN_CMD = "sudo snap connect screenrec-lite:shutdown"

logger = logging.getLogger(__name__)


def shutdown_permission_missing() -> bool:
    """True if running as a snap without the shutdown permission.

    The snap needs it to ask the system to power off; it isn't connected
    automatically. Outside a snap (or if the check fails) assume it's fine.
    """
    if not os.environ.get("SNAP"):
        return False
    try:
        result = subprocess.run(
            ["snapctl", "is-connected", "shutdown"], capture_output=True, timeout=5
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 1  # 1: not connected


def power_off() -> str | None:
    """Ask the system to power off. Returns None on success, else the error.

    Uses logind (the same request as the desktop's Power Off): no sudo for
    the user at the screen. interactive=True lets the system ask for a
    password if needed (e.g. other users are logged in).
    """
    try:
        from gi.repository import Gio, GLib

        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        bus.call_sync(
            "org.freedesktop.login1", "/org/freedesktop/login1",
            "org.freedesktop.login1.Manager", "PowerOff",
            GLib.Variant("(b)", (True,)), None, Gio.DBusCallFlags.NONE,
            30_000, None,
        )
        return None
    except Exception as e:  # noqa: BLE001
        logind_error = str(e)
        logger.warning(f"Power off through logind failed: {logind_error}")
    try:
        result = subprocess.run(
            ["systemctl", "poweroff"], capture_output=True, text=True, timeout=30
        )
        if result.returncode == 0:
            return None
        return f"{logind_error}; systemctl: {result.stderr.strip()[-200:]}"
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"{logind_error}; systemctl: {e}"
