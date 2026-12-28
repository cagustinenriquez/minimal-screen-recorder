"""Shutdown test: "Shut down the computer when saving is done".

The real power off is replaced by a spy (and the countdown shortened).
Checks that:
  - ticked: after the last recording is saved, a countdown shows, then the
    computer is asked to power off once
  - Cancel during the countdown: no power off, the option is unticked
  - not ticked: no countdown, no power off
  - a failed save: no power off (its error must be seen), option unticked
  - still recording (auto-cut part saved): waits; powers off only after
    the recording stopped and its last part is saved
  - Start during the countdown: countdown stops, shuts down after the new
    recording is saved
  - in the snap without the permission: ticking explains the command and
    unticks
  - power_off() itself reports an error instead of raising when the system
    can't be asked (no logind in the container)
"""

import os
import subprocess
import sys
import tempfile
import time
import tkinter as tk
from pathlib import Path

sys.path.insert(0, os.environ.get("APP_DIR", os.getcwd()))
import ui  # noqa: E402
from ui import RecorderApp, SaveJob  # noqa: E402

results = []
powered_off = []


def record(name, ok, detail=""):
    results.append((name, ok, detail))


def make_job(folder, n, seconds=2):
    video = str(Path(folder, f"recording_temp_{n}.avi"))
    audio = str(Path(folder, f"temp_audio_{n}.wav"))
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc=size=320x240:rate=20:duration={seconds}",
                    "-c:v", "mpeg4", "-vtag", "XVID", video], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"sine=f=440:duration={seconds}", "-ac", "2", audio], check=True)
    return SaveJob(video_file=video, audio_file=audio, audio_lead_s=0.0,
                   frames_recorded=seconds * 20, audio_wanted=True)


def pump(root, seconds):
    """Run the Tk main loop (saves report back through root.after)."""
    root.after(int(seconds * 1000), root.quit)
    root.mainloop()


def new_app():
    folder = tempfile.mkdtemp()
    root = tk.Tk()
    app = RecorderApp(root)
    app.config.output_directory = folder
    app.config.auto_increment_filename = True
    app.config.output_format = "mp4"
    app.SHUTDOWN_DELAY = 2
    for name in ("showerror", "showwarning", "showinfo"):
        setattr(ui.messagebox, name, lambda *a, **k: None)
    powered_off.clear()
    return root, app, folder


def countdown_text(app):
    return app.shutdown_label.cget("text") if app.shutdown_frame.winfo_ismapped() else ""


ui.power_off = lambda: powered_off.append(time.monotonic()) or None


def test_shutdown_after_save():
    root, app, folder = new_app()
    app.shutdown_var.set(True)
    app._on_shutdown_toggled()
    app._enqueue_save(make_job(folder, 1))
    shown = []
    for _ in range(40):
        pump(root, 0.1)
        if "Shutting down in" in countdown_text(app):
            shown.append(countdown_text(app))
        if powered_off:
            break
    pump(root, 3.0)
    record("ticked: countdown, then power off once",
           bool(shown) and len(powered_off) == 1
           and os.path.exists(os.path.join(folder, "recording_1.mp4")),
           f"countdown seen: {shown[:1]}, power off calls: {len(powered_off)}")
    root.destroy()


def test_cancel():
    root, app, folder = new_app()
    app.shutdown_var.set(True)
    app._on_shutdown_toggled()
    app._enqueue_save(make_job(folder, 1))
    for _ in range(60):
        pump(root, 0.1)
        if app._shutdown_left is not None:
            break
    counting = app._shutdown_left is not None
    app._cancel_shutdown()
    pump(root, 3.0)
    record("Cancel stops it and unticks",
           counting and not powered_off and not app.shutdown_var.get()
           and not app.shutdown_frame.winfo_ismapped(),
           f"was counting {counting}, power off {len(powered_off)}, "
           f"ticked {app.shutdown_var.get()}")
    root.destroy()


def test_not_ticked():
    root, app, folder = new_app()
    app._enqueue_save(make_job(folder, 1))
    pump(root, 6.0)
    record("not ticked: no countdown, no power off",
           not powered_off and app._shutdown_left is None
           and os.path.exists(os.path.join(folder, "recording_1.mp4")),
           f"power off {len(powered_off)}")
    root.destroy()


def test_failed_save():
    root, app, folder = new_app()
    app.shutdown_var.set(True)
    app._on_shutdown_toggled()
    app._process_output = lambda job: None  # the save fails
    app._enqueue_save(make_job(folder, 1))
    pump(root, 4.0)
    record("failed save: no power off, unticked",
           not powered_off and not app.shutdown_var.get(),
           f"power off {len(powered_off)}, ticked {app.shutdown_var.get()}")
    root.destroy()


def test_waits_for_recording():
    root, app, folder = new_app()
    app.recorder = type("Rec", (), {"recording": True, "paused": False})()
    app.shutdown_var.set(True)
    app._on_shutdown_toggled()
    app._enqueue_save(make_job(folder, 1))  # a part saved while recording
    pump(root, 5.0)
    during = len(powered_off)
    app.recorder.recording = False  # stopped; its last part:
    app._enqueue_save(make_job(folder, 2))
    pump(root, 6.0)
    record("waits while recording, powers off after the last part",
           during == 0 and len(powered_off) == 1,
           f"while recording {during}, after {len(powered_off)}")
    app.recorder = None
    root.destroy()


def test_start_during_countdown():
    root, app, folder = new_app()
    app.shutdown_var.set(True)
    app._on_shutdown_toggled()
    app._enqueue_save(make_job(folder, 1))
    for _ in range(60):
        pump(root, 0.1)
        if app._shutdown_left is not None:
            break
    # Start pressed. A recorder that says "already recording" makes
    # start_recording return right after its first step (the postpone).
    app.start_btn.config(state=tk.NORMAL)
    app.recorder = type("Rec", (), {"recording": True, "paused": False})()
    app.start_recording()
    app.recorder.recording = False
    pump(root, 3.0)
    postponed = not powered_off and app.shutdown_var.get() and app._shutdown_left is None
    app._enqueue_save(make_job(folder, 2))  # the new recording's save
    pump(root, 6.0)
    record("Start during countdown: postponed, then after the new save",
           postponed and len(powered_off) == 1,
           f"postponed {postponed}, power off after new save {len(powered_off)}")
    root.destroy()


def test_snap_permission():
    root, app, folder = new_app()
    told = []
    ui.shutdown_permission_missing = lambda: True
    app._message = lambda show, title, text: told.append(text)
    try:
        app.shutdown_var.set(True)
        app._on_shutdown_toggled()
    finally:
        ui.shutdown_permission_missing = lambda: False
    record("snap without permission: shows the command, unticks",
           not app.shutdown_var.get() and told
           and "snap connect screenrec-lite:shutdown" in told[0],
           f"ticked {app.shutdown_var.get()}, told {told[:1]}")
    root.destroy()


def test_power_off_reports_error():
    if not os.path.exists("/.dockerenv"):
        record("power_off reports errors (container only)", True, "skipped outside Docker")
        return
    from power import power_off

    try:
        error = power_off()
        ok = isinstance(error, str) and error
    except Exception as e:  # noqa: BLE001
        ok, error = False, f"raised {e}"
    record("power_off reports an error instead of raising", bool(ok), str(error)[:120])


try:
    test_snap_permission()
    test_not_ticked()
    test_shutdown_after_save()
    test_cancel()
    test_failed_save()
    test_waits_for_recording()
    test_start_during_countdown()
    test_power_off_reports_error()
except Exception as e:  # noqa: BLE001
    import traceback
    traceback.print_exc()
    record("shutdown test", False, str(e).strip().splitlines()[-1])

for name, ok, detail in results:
    line = f"{'PASS' if ok else 'FAIL'} {name}"
    if detail:
        line += f" ({detail})" if ok else f": {detail}"
    print(line, flush=True)
sys.exit(0 if results and all(ok for _, ok, _ in results) else 1)
