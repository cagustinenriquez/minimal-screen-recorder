"""Log test: a problem showing a log message must never stop the recording.

Covers a report on 2.1.4: the screen stopped being captured mid-recording with
'invalid command name ".!toplevel.!label3"'. That widget is the info label of
the "Recording Progress" window. The capture thread logs through
RecorderApp._log, which updated that label directly from the capture thread;
once the window was closed with its title-bar X (it has no close handler),
every log message raised TclError, and that ended the capture loop, so the
video stopped while the sound went on. Checks that:
  - closing the recording window doesn't stop the screen capture
  - _log only touches Tk from the main thread
  - _log doesn't fail after the recording window was closed
  - a log callback that fails can't stop the caller
"""

import logging
import os
import sys
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace

import cv2

sys.path.insert(0, os.environ.get("APP_DIR", os.getcwd()))
from ui import ProgressWindow, RecorderApp  # noqa: E402
from utils import CallbackLogger  # noqa: E402
from video import ScreenRecorder  # noqa: E402

results = []

FPS = 15
# "Recorded N frames" is logged every 60 frames (4 s). LOG_TEST_SECONDS=180
# for a long run.
RECORD_SECONDS = int(os.environ.get("LOG_TEST_SECONDS", "10"))
CLOSE_AFTER = 2


def record(name, ok, detail=""):
    results.append((name, ok, detail))


class Stub:
    """Just the parts of RecorderApp that _log uses."""

    def __init__(self, root):
        self.root = root
        self.logger = logging.getLogger("log_window_test")
        self.log_text = tk.StringVar(root)
        self.progress_window = ProgressWindow(root, SimpleNamespace(is_running=False))

    def _log(self, msg):
        RecorderApp._log(self, msg)

    def _show_log(self, msg):
        RecorderApp._show_log(self, msg)


def close_with_x(window):
    """What the window manager's close button does: run the window's close
    handler if it has one, or else destroy the window."""
    handler = window.window.protocol("WM_DELETE_WINDOW")
    if handler:
        window.window.tk.call(handler)
    else:
        window.window.destroy()


def test_capture_survives_closed_window(root):
    """Record with the real capture loop and close the window partway."""
    app = Stub(root)
    out = Path(tempfile.mkdtemp(), "recording.avi")
    rec = ScreenRecorder(FPS, log_callback=app._log)
    state = {}

    def start():
        rec.start_recording(str(out))
        root.after(CLOSE_AFTER * 1000, close)

    def close():
        close_with_x(app.progress_window)
        state["closed_at"] = rec.frames_recorded
        root.after((RECORD_SECONDS - CLOSE_AFTER) * 1000, stop)

    def stop():
        state["alive_at_stop"] = bool(
            rec.recording_thread and rec.recording_thread.is_alive()
        )
        state["error"] = rec.capture_error
        # stop_recording waits for the capture thread; run it off the main
        # thread so the thread can still hand log messages to Tk meanwhile.
        threading.Thread(target=finish, daemon=True).start()

    def finish():
        try:
            rec.stop_recording()
        except Exception as e:  # noqa: BLE001
            state["stop_error"] = str(e)
        state["frames"] = rec.frames_recorded
        root.after(0, root.quit)

    root.after(0, start)
    root.after((RECORD_SECONDS + 20) * 1000, root.quit)  # safety net
    root.mainloop()

    closed_at = state.get("closed_at", 0)
    frames = state.get("frames", 0)
    expected = FPS * RECORD_SECONDS
    record(
        "capture keeps going after the recording window is closed",
        state.get("alive_at_stop") and not state.get("error")
        and frames >= expected * 0.8 and frames > closed_at,
        f"frames {closed_at} when closed, {frames} at stop (expected ~{expected}); "
        f"capture thread alive at stop: {state.get('alive_at_stop')}; "
        f"capture_error: {state.get('error')!r}",
    )

    count = 0
    if out.exists():
        cap = cv2.VideoCapture(str(out))
        count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        cap.release()
    record(
        "video covers the whole recording",
        count >= expected * 0.8,
        f"{count} frames in the file, expected ~{expected}",
    )


def test_log_only_on_main_thread(root):
    """_log called from a worker thread must hand the Tk updates to the main thread."""
    app = Stub(root)
    main = threading.current_thread()
    seen = []

    real_set = app.log_text.set
    real_update = app.progress_window.update_info
    app.log_text = SimpleNamespace(
        set=lambda v: (seen.append(("log_text.set", threading.current_thread())),
                       real_set(v)),
        get=app.log_text.get,
    )
    app.progress_window.update_info = lambda t: (
        seen.append(("update_info", threading.current_thread())), real_update(t)
    )

    errors = []

    def worker():
        try:
            app._log("from the capture thread")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{type(e).__name__}: {e}")

    root.after(0, lambda: threading.Thread(target=worker, daemon=True).start())
    root.after(1500, root.quit)
    root.mainloop()

    off_main = [name for name, t in seen if t is not main]
    record(
        "log messages from a thread update Tk on the main thread",
        not off_main and not errors and seen,
        f"called off the main thread: {off_main}; errors: {errors}; calls: {len(seen)}",
    )
    app.progress_window.close()


def test_log_after_window_closed(root):
    """_log must not raise once the recording window is gone, however it went."""
    app = Stub(root)
    app.progress_window.window.destroy()
    root.update()
    try:
        app._log("after the window was closed")
        root.update()
        record("logging after the recording window is closed doesn't fail", True)
    except Exception as e:  # noqa: BLE001
        record("logging after the recording window is closed doesn't fail", False,
               f"{type(e).__name__}: {e}")


def test_failing_callback():
    """A log callback that raises must not reach the code that logs."""
    def broken(msg):
        raise tk.TclError('invalid command name ".!toplevel.!label3"')

    log = CallbackLogger(logging.getLogger("log_window_test"), broken)
    try:
        for fn in (log.debug, log.info, log.warning, log.error):
            fn("message")
        record("a failing log callback doesn't reach the caller", True)
    except Exception as e:  # noqa: BLE001
        record("a failing log callback doesn't reach the caller", False,
               f"{type(e).__name__}: {e}")


def main():
    test_failing_callback()
    root = tk.Tk()
    root.withdraw()
    test_log_after_window_closed(root)
    test_log_only_on_main_thread(root)
    test_capture_survives_closed_window(root)
    root.destroy()


try:
    main()
except Exception as e:  # noqa: BLE001
    import traceback
    traceback.print_exc()
    record("log window test", False, str(e).strip().splitlines()[-1])

for name, ok, detail in results:
    line = f"{'PASS' if ok else 'FAIL'} {name}"
    if detail:
        line += f" ({detail})" if ok else f": {detail}"
    print(line, flush=True)
sys.exit(0 if results and all(ok for _, ok, _ in results) else 1)
