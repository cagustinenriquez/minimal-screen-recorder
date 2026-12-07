"""Log test: a problem showing a log message must never stop the recording.

Covers a report on 2.1.4: the screen stopped being captured mid-recording with
'invalid command name ".!toplevel.!label3"' (the label of the separate
recording window, closed by the user). The capture thread logs through
RecorderApp._log, which updated Tk directly from the capture thread; the error
ended the capture loop (sound went on, picture stopped) and the video cleanup,
leaving a file with no frames. Checks that:
  - a log callback that fails can't stop the caller
  - _log only touches Tk from the main thread
  - _log from a thread doesn't fail while the app is closing
  - the screen capture keeps going when the UI starts failing mid-recording
"""

import logging
import os
import sys
import tempfile
import threading
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace

import cv2

sys.path.insert(0, os.environ.get("APP_DIR", os.getcwd()))
from ui import RecorderApp  # noqa: E402
from utils import CallbackLogger  # noqa: E402
from video import ScreenRecorder  # noqa: E402

results = []

FPS = 15
# "Recorded N frames" is logged every 60 frames (4 s). LOG_TEST_SECONDS=180
# for a long run.
RECORD_SECONDS = int(os.environ.get("LOG_TEST_SECONDS", "10"))
BREAK_AFTER = 2
TCL_ERROR = 'invalid command name ".!toplevel.!label3"'


def record(name, ok, detail=""):
    results.append((name, ok, detail))


class Stub:
    """Just the parts of RecorderApp that _log uses."""

    def __init__(self, root):
        self.root = root
        self.logger = logging.getLogger("log_test")
        self.log_text = tk.StringVar(root)

    def _log(self, msg):
        RecorderApp._log(self, msg)

    def _show_log(self, msg):
        RecorderApp._show_log(self, msg)


def run_in_thread(fn):
    errors = []

    def target():
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            errors.append(f"{type(e).__name__}: {e}")

    t = threading.Thread(target=target, daemon=True)
    t.start()
    return t, errors


def test_failing_callback():
    """A log callback that raises must not reach the code that logs."""
    def broken(msg):
        raise tk.TclError(TCL_ERROR)

    log = CallbackLogger(logging.getLogger("log_test"), broken)
    try:
        for fn in (log.debug, log.info, log.warning, log.error):
            fn("message")
        record("a failing log callback doesn't reach the caller", True)
    except Exception as e:  # noqa: BLE001
        record("a failing log callback doesn't reach the caller", False,
               f"{type(e).__name__}: {e}")


def test_log_only_on_main_thread(root):
    """_log called from a worker thread must hand the Tk update to the main thread."""
    app = Stub(root)
    main = threading.current_thread()
    seen = []
    real_set = app.log_text.set
    app.log_text = SimpleNamespace(
        set=lambda v: (seen.append(threading.current_thread()), real_set(v)),
    )
    errors = []
    root.after(0, lambda: errors.extend(
        run_in_thread(lambda: app._log("from the capture thread"))[1]))
    root.after(1500, root.quit)
    root.mainloop()
    record(
        "log messages from a thread update Tk on the main thread",
        seen and all(t is main for t in seen) and not errors,
        f"{sum(t is not main for t in seen)} of {len(seen)} updates off the main "
        f"thread; errors: {errors}",
    )


def test_log_while_closing():
    """A thread logging after the main window is gone must not fail."""
    root = tk.Tk()
    root.withdraw()
    app = Stub(root)
    root.destroy()
    t, errors = run_in_thread(lambda: app._log("after the window closed"))
    t.join(5)
    record("logging from a thread while the app closes doesn't fail",
           not t.is_alive() and not errors,
           "hung" if t.is_alive() else f"errors: {errors}")


def test_capture_survives_ui_failure(root):
    """Record with the real capture loop; the UI starts failing partway."""
    app = Stub(root)
    broken = threading.Event()

    def log(msg):
        if broken.is_set():
            raise tk.TclError(TCL_ERROR)
        app._log(msg)

    out = Path(tempfile.mkdtemp(), "recording.avi")
    rec = ScreenRecorder(FPS, log_callback=log)
    state = {}

    def start():
        rec.start_recording(str(out))
        root.after(BREAK_AFTER * 1000, break_ui)

    def break_ui():
        broken.set()
        state["broken_at"] = rec.frames_recorded
        root.after((RECORD_SECONDS - BREAK_AFTER) * 1000, stop)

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

    broken_at = state.get("broken_at", 0)
    frames = state.get("frames", 0)
    expected = FPS * RECORD_SECONDS
    record(
        "capture keeps going when the UI fails mid-recording",
        state.get("alive_at_stop") and not state.get("error")
        and frames >= expected * 0.8 and frames > broken_at,
        f"frames {broken_at} when the UI broke, {frames} at stop (expected "
        f"~{expected}); capture thread alive at stop: {state.get('alive_at_stop')}; "
        f"capture_error: {state.get('error')!r}",
    )

    count = 0
    if out.exists():
        cap = cv2.VideoCapture(str(out))
        count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        cap.release()
    record("video covers the whole recording", count >= expected * 0.8,
           f"{count} frames in the file, expected ~{expected}")


def main():
    test_failing_callback()
    test_log_while_closing()
    root = tk.Tk()
    root.withdraw()
    test_log_only_on_main_thread(root)
    test_capture_survives_ui_failure(root)
    root.destroy()


try:
    main()
except Exception as e:  # noqa: BLE001
    import traceback
    traceback.print_exc()
    record("log test", False, str(e).strip().splitlines()[-1])

for name, ok, detail in results:
    line = f"{'PASS' if ok else 'FAIL'} {name}"
    if detail:
        line += f" ({detail})" if ok else f": {detail}"
    print(line, flush=True)
sys.exit(0 if results and all(ok for _, ok, _ in results) else 1)
