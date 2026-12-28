"""UI test: a recording with no picture must be noticed, and the sound kept.

Covers 2.1.3, where the screen capture froze and nobody noticed for 18
minutes; the result was saved as a "recording" with sound and no picture.
Checks that:
  - the recording window warns when no new frames arrive
  - the warning goes away when frames come again
  - a recording with no frames saves the sound as .wav and says so
  - the recording timer stops counting while paused
  - closing the window while a recording is being saved waits for the save
    (closing mid-save cut a 21-minute video in half in 2.1.4)
  - the delayed backup cleanup after Stop doesn't touch a recording started
    meanwhile (it removed the sound of a recording started 30 s after Stop)
  - recording and saving are shown in the main window, with no extra windows
"""

import os
import sys
import tempfile
import time
import threading
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.environ.get("APP_DIR", os.getcwd()))
import ui  # noqa: E402
from ui import RecorderApp, RecordingPanel  # noqa: E402

results = []


def record(name, ok, detail=""):
    results.append((name, ok, detail))


class Stub:
    """Just the parts of RecorderApp the tested methods use."""

    CAPTURE_STALL_SECONDS = 0.5
    STILL_PICTURE_SECONDS = RecorderApp.STILL_PICTURE_SECONDS
    STILL_PICTURE_HINT = RecorderApp.STILL_PICTURE_HINT

    def __init__(self, root):
        self.root = root
        self.logs = []
        self.recorder = SimpleNamespace(
            recording=True, paused=False, frames_recorded=0, capture_error=None,
            still_for=lambda: 0.0,
        )
        timer = SimpleNamespace(is_running=False)
        self.recording_panel = RecordingPanel(root, timer)
        self.recording_panel.frame.grid()
        self.recording_panel.show_recording()
        self._watch_frames = -1
        self._watch_since = None
        self._capture_warned = False
        self._still_hinted = False
        self.audio_capture = None
        self.audio_file = None

    def _log(self, msg):
        self.logs.append(msg)

    def _watch_capture(self):
        RecorderApp._watch_capture(self)

    def _watch_still_picture(self, rec, panel):
        RecorderApp._watch_still_picture(self, rec, panel)

    def _set_on_top(self, on_top):
        RecorderApp._set_on_top(self, on_top)

    def _message(self, show, title, text):
        RecorderApp._message(self, show, title, text)


def pump(root, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        root.update()
        time.sleep(0.02)


def main():
    root = tk.Tk()
    root.withdraw()
    app = Stub(root)
    # Check often in the test instead of every 2 s
    root.after = (lambda orig: lambda ms, fn=None, *a: orig(min(ms, 100), fn, *a))(root.after)

    app._watch_capture()
    pump(root, 1.5)
    status = app.recording_panel.status_label.cget("text")
    record("warns when no frames arrive", "NO PICTURE" in status, f"status: {status!r}")

    app.recorder.frames_recorded = 50
    pump(root, 0.5)
    status = app.recording_panel.status_label.cget("text")
    record("warning clears when frames come back", "RECORDING" in status,
           f"status: {status!r}")

    # Paused: no frames is expected, no warning
    app.recorder.paused = True
    pump(root, 1.5)
    record("no warning while paused", not app._capture_warned)
    app.recorder.recording = False
    pump(root, 0.3)

    # Recording with no frames at all -> sound kept as .wav
    tmp = tempfile.mkdtemp()
    video = Path(tmp, "recording_temp.avi")
    video.write_bytes(b"x" * 7734)
    audio = Path(tmp, "temp_audio_1.wav")
    audio.write_bytes(b"RIFF....WAVE")
    shown = []
    ui.messagebox.showerror = lambda title, msg: shown.append((title, msg))
    out = RecorderApp._save_sound_only(
        app, str(video), str(Path(tmp, "recording_8.mp4")), str(audio)
    )
    pump(root, 0.3)
    record("no-picture recording keeps the sound as .wav",
           out == str(Path(tmp, "recording_8.wav")) and Path(out).exists()
           and not video.exists() and not audio.exists(),
           f"saved {out}")
    record("no-picture recording tells the user",
           bool(shown) and "no picture" in shown[0][1], f"{shown[:1]}")
    root.destroy()

    # Timer: paused time isn't counted
    from utils import RecordingTimer

    timer = RecordingTimer()
    timer.start()
    time.sleep(0.3)
    timer.pause()
    paused_value = timer.get_elapsed()
    time.sleep(0.6)
    still = timer.get_elapsed()
    timer.resume()
    time.sleep(0.3)
    total = timer.get_elapsed()
    record("timer stands still while paused", still == paused_value,
           f"{paused_value:.2f}s -> {still:.2f}s")
    record("timer leaves paused time out after resuming", 0.55 < total < 0.8,
           f"{total:.2f}s counted for 0.6s recorded + 0.6s paused")


def closing_test():
    import threading

    root = tk.Tk()
    root.withdraw()
    app = Stub(root)
    app.recorder = None
    app.audio_capture = None
    app.config = SimpleNamespace(remember_window_position=False)
    app._closing_after_save = False
    done = threading.Event()
    app._saving_thread = threading.Thread(target=done.wait, daemon=True)
    app._saving_thread.start()
    for name in ("_is_saving", "_close_when_saved", "_finish_closing"):
        setattr(app, name, getattr(RecorderApp, name).__get__(app))
    infos = []
    ui.messagebox.showinfo = lambda title, msg: infos.append(msg)

    def alive():
        try:
            return bool(root.winfo_exists())
        except tk.TclError:
            return False

    RecorderApp.on_closing(app)
    pump(root, 1.0)
    record("closing while saving keeps the app open", alive(),
           f"told the user: {infos[:1]}")
    record("closing while saving tells the user", bool(infos) and "saved" in infos[0])

    done.set()
    end = time.monotonic() + 4
    while alive() and time.monotonic() < end:
        try:
            root.update()
        except tk.TclError:
            break
        time.sleep(0.02)
    record("app closes by itself once saved", not alive())


def backup_cleanup_test():
    import threading

    def run(new_recording_started):
        root = tk.Tk()
        root.withdraw()
        app = SimpleNamespace(root=root, logger=SimpleNamespace(warning=lambda m: None))
        app._session = 1
        app.BACKUP_CLEANUP_MS = 200
        app.recorder = SimpleNamespace(recording=False)  # still starting up
        app.start_btn = tk.Button(root, state=tk.DISABLED)
        cleaned = []
        app._cleanup_recording = lambda: cleaned.append(True)
        app._is_saving = lambda: False
        finished = threading.Thread(target=lambda: None)
        finished.start()
        finished.join()
        RecorderApp._schedule_backup_cleanup(app, finished, "after stop")
        if new_recording_started:
            app._session += 1  # Start pressed before the 30 s are up
        pump(root, 0.6)
        root.destroy()
        return bool(cleaned)

    record("backup cleanup leaves a new recording alone", not run(True))
    record("backup cleanup still re-enables buttons when needed", run(False))


def single_window_test():
    """The real main window shows recording and saving itself."""
    root = tk.Tk()
    app = RecorderApp(root)
    app.recording_timer.start()
    panel = app.recording_panel

    def toplevels():
        return [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]

    def shown(widget):
        root.update_idletasks()
        return bool(widget.winfo_ismapped())

    pump(root, 0.3)
    idle_height = root.winfo_height()
    record("panel hidden when not recording", not shown(panel.frame))

    # What the app asked for: reading -topmost back needs a window manager
    # to confirm it, and the test display has none.
    requested = {"on_top": False}
    real_attributes = root.attributes

    def spy_attributes(*args):
        if len(args) == 2 and args[0] == "-topmost":
            requested["on_top"] = bool(args[1])
        return real_attributes(*args)

    root.attributes = spy_attributes

    def on_top():
        return requested["on_top"]

    record("not kept on top when idle", not on_top())
    panel.show_recording()
    app._set_on_top(True)  # as _begin_recording does
    pump(root, 1.3)
    record("kept on top while recording", on_top())
    record("recording shows the timer in the main window",
           shown(panel.frame) and shown(panel.time_label)
           and panel.time_label.cget("text") == "00:00:01" and not toplevels(),
           f"timer {panel.time_label.cget('text')!r}, extra windows: {len(toplevels())}")
    record("main window grows to fit the panel", root.winfo_height() > idle_height,
           f"{idle_height} -> {root.winfo_height()} px")

    panel.set_paused(True)
    record("pause shows in the panel", "PAUSED" in panel.status_label.cget("text"))
    panel.set_paused(False)

    app.recording_timer.stop()
    stopped = panel.time_label.cget("text")
    pump(root, 1.2)
    record("timer stops counting when the recording stops",
           panel.time_label.cget("text") == stopped,
           f"{stopped!r} -> {panel.time_label.cget('text')!r}")

    # Saving runs on the save worker, also during a new recording
    save_panel = app.save_panel

    def save():
        root.after(0, save_panel.show_progress, 2, 42.0)

    # Calls from another thread need the main loop running, as in the app
    root.after(0, lambda: threading.Thread(target=save, daemon=True).start())
    root.after(500, root.quit)
    root.mainloop()
    root.update_idletasks()
    record("main window fits the saving view",
           root.winfo_height() >= root.winfo_reqheight(),
           f"window {root.winfo_height()} px, needs {root.winfo_reqheight()} px")
    label = save_panel.label.cget("text")
    record("saving shows progress in the main window, next to the recording",
           shown(save_panel.frame) and shown(panel.time_label)
           and "42%" in label and "1 more waiting" in label and not toplevels(),
           f"{label!r}, extra windows: {len(toplevels())}")

    shown_on_top = []
    app._message(lambda title, text: shown_on_top.append(on_top()), "t", "m")
    record("message boxes aren't covered by the window", shown_on_top == [False],
           f"on top when shown: {shown_on_top}")
    app._set_on_top(True)
    app._cleanup_recording()
    save_panel.show_progress(0)
    pump(root, 0.3)
    record("not on top after the recording is done", not on_top())
    record("panel hidden and window shrinks back after saving",
           not shown(panel.frame) and root.winfo_height() == idle_height,
           f"height {root.winfo_height()} (idle {idle_height})")
    root.destroy()


def ticks_visible_test():
    """Every checkbox shows its tick (2.3.0 hand test: "Auto-increment
    filenames" and "Debug Mode" drew a white tick on a light box, so they
    looked unticked whatever their state)."""
    from config import ConfigManager
    from ui import RecorderApp, SettingsWindow

    root = tk.Tk()
    app = RecorderApp(root)
    win = SettingsWindow(root, ConfigManager())

    def luminance(widget, color):
        r, g, b = (c / 65535 for c in widget.winfo_rgb(color))
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    def checkbuttons(widget):
        for child in widget.winfo_children():
            if child.winfo_class() == "Checkbutton":
                yield child
            yield from checkbuttons(child)

    found, bad = 0, []
    for chk in checkbuttons(root):
        found += 1
        tick, box = chk.cget("fg"), chk.cget("selectcolor")
        if abs(luminance(chk, tick) - luminance(chk, box)) < 0.4:
            bad.append(f"{chk.cget('text')!r} (tick {tick} on {box})")
    record("every checkbox shows its tick", found >= 5 and not bad,
           f"{found} checkboxes" + (f"; invisible: {bad}" if bad else ""))
    win.window.destroy()
    root.destroy()
    del app


try:
    main()
    ticks_visible_test()
    closing_test()
    backup_cleanup_test()
    single_window_test()
except Exception as e:  # noqa: BLE001
    import traceback
    traceback.print_exc()
    record("ui test", False, str(e).strip().splitlines()[-1])

for name, ok, detail in results:
    line = f"{'PASS' if ok else 'FAIL'} {name}"
    if detail:
        line += f" ({detail})" if ok else f": {detail}"
    print(line, flush=True)
sys.exit(0 if results and all(ok for _, ok, _ in results) else 1)
