"""Save queue test: stopped recordings are saved in the background, in order.

Before, Stop kept the app busy until the recording was merged and saved, so
a new recording had to wait. With "Save in the background" (Settings ->
General, off by default) Stop queues the save and the app is free right away.
Checks that:
  - several stopped recordings are all saved, each with picture and sound
  - they're saved in the order they were stopped (recording_1, _2, _3)
  - no temp files are left
  - the app can start a new recording while saves are waiting
  - the save panel shows how many are waiting, and hides when all are saved
  - closing the app waits while anything is still waiting to be saved
  - a save that fails doesn't stop the ones after it
  - the merge runs at lower priority
  - a recording made while a save runs keeps its frames (CPU shared)
  - with the option off, Start (and F1) wait until the save is done
"""

import os
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path

sys.path.insert(0, os.environ.get("APP_DIR", os.getcwd()))
import ui  # noqa: E402
from config import RecorderConfig  # noqa: E402
from ui import RecorderApp, SaveJob  # noqa: E402
from video import ScreenRecorder, _low_priority  # noqa: E402

results = []


def record(name, ok, detail=""):
    results.append((name, ok, detail))


def probe(path, entry):
    return subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", entry, "-of", "csv=p=0", path],
        capture_output=True, text=True,
    ).stdout.split()


def make_job(folder, n, seconds, size="640x360"):
    """Files like the app records: XviD in AVI + WAV, `seconds` long."""
    video = str(Path(folder, f"recording_temp_{n}.avi"))
    audio = str(Path(folder, f"temp_audio_{n}.wav"))
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc=size={size}:rate=20:duration={seconds}",
                    "-c:v", "mpeg4", "-vtag", "XVID", video], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"sine=f=440:duration={seconds}", "-ac", "2", audio], check=True)
    return SaveJob(video_file=video, audio_file=audio, audio_lead_s=0.0,
                   frames_recorded=seconds * 20, audio_wanted=True)


def run_until(root, done, timeout):
    """Run the Tk main loop (needed for calls from other threads) until done()."""
    end = time.monotonic() + timeout

    def check():
        if done() or time.monotonic() > end:
            root.quit()
        else:
            root.after(100, check)

    root.after(0, check)
    root.mainloop()


def new_app(folder, background=True):
    root = tk.Tk()
    app = RecorderApp(root)
    app.config.background_saving = background
    app.config.output_directory = str(folder)
    app.config.auto_increment_filename = True
    app.config.output_format = "mp4"
    # No dialog may wait for a click: answer yes ("continue with video only")
    ui.messagebox.showerror = lambda *a, **k: None
    ui.messagebox.showwarning = lambda *a, **k: None
    ui.messagebox.showinfo = lambda *a, **k: None
    ui.messagebox.askyesno = lambda *a, **k: True
    for var in app.app_checkboxes.values():  # video only: no app to route
        var.set(False)
    app.mic_var.set(False)
    return root, app


def test_queue():
    folder = Path(tempfile.mkdtemp())
    root, app = new_app(folder)
    jobs = [make_job(folder, n, seconds) for n, seconds in ((1, 6), (2, 3), (3, 4))]

    seen_labels = []
    real_show = app.save_panel.show_progress

    def spy_show(unsaved, percentage=None):
        real_show(unsaved, percentage)
        if app.save_panel.visible:
            seen_labels.append(app.save_panel.label.cget("text"))

    app.save_panel.show_progress = spy_show

    state = {}

    def stop_three():
        # As the stop thread does: queue, then the window is freed
        for job in jobs:
            app._enqueue_save(job)
        root.after(0, after_queued)

    def after_queued():
        app._cleanup_recording()
        state["start_enabled"] = app.start_btn.cget("state") == tk.NORMAL
        state["saving"] = app._is_saving()

    root.after(0, lambda: threading.Thread(target=stop_three, daemon=True).start())
    run_until(root, lambda: "saving" in state and not app._is_saving(), 180)
    root.update()

    outputs = [folder / f"recording_{n}.mp4" for n in (1, 2, 3)]
    durations = []
    for out in outputs:
        d = probe(str(out), "format=duration") if out.exists() else []
        durations.append(round(float(d[0])) if d else None)
    with_sound = [o.exists() and probe(str(o), "stream=codec_type") == ["video", "audio"]
                  for o in outputs]
    record("all queued recordings are saved with picture and sound", all(with_sound),
           f"{[o.name for o, ok in zip(outputs, with_sound) if not ok]} missing or incomplete")
    record("saved in the order they were stopped", durations == [6, 3, 4],
           f"recording_1..3 durations: {durations} (want [6, 3, 4])")
    leftovers = sorted(p.name for p in folder.iterdir() if "temp" in p.name)
    record("no temp files left", not leftovers, f"left: {leftovers}")
    record("a new recording can start while saves are waiting",
           state.get("start_enabled") and state.get("saving"),
           f"start enabled: {state.get('start_enabled')}, saving: {state.get('saving')}")
    record("save panel shows how many are waiting",
           any("2 more waiting" in t for t in seen_labels),
           f"labels seen: {sorted(set(t.split('%')[-1] for t in seen_labels))}")
    record("save panel hides when all are saved", not app.save_panel.visible)
    record("last saved recording is the newest",
           app.last_saved_recording == str(outputs[2]), f"{app.last_saved_recording}")
    root.destroy()


def test_closing_waits():
    folder = Path(tempfile.mkdtemp())
    root, app = new_app(folder)
    job = make_job(folder, 1, 8, size="1280x720")
    closed = {}
    infos = []
    ui.messagebox.showinfo = lambda title, msg: infos.append(msg)
    app._finish_closing = lambda: (closed.setdefault("at_pending", app._saves_pending),
                                   root.quit())

    def go():
        app._enqueue_save(job)
        root.after(300, app.on_closing)

    root.after(0, go)
    run_until(root, lambda: "at_pending" in closed, 120)
    record("closing waits for the queue to be saved",
           closed.get("at_pending") == 0 and (folder / "recording_1.mp4").exists(),
           f"closed with {closed.get('at_pending')} unsaved; told: {infos[:1]}")
    root.destroy()


def test_failure_doesnt_block():
    folder = Path(tempfile.mkdtemp())
    root, app = new_app(folder)
    jobs = [make_job(folder, n, 2) for n in (1, 2, 3)]
    real = app._process_output

    def flaky(job):
        if job is jobs[1]:
            raise RuntimeError("disk full")
        return real(job)

    app._process_output = flaky
    root.after(0, lambda: [app._enqueue_save(j) for j in jobs])
    run_until(root, lambda: app._saves_pending == 0 and app.save_panel.visible is False
              and (folder / "recording_2.mp4").exists(), 120)
    saved = sorted(p.name for p in folder.glob("recording_*.mp4"))
    record("a failed save doesn't stop the ones after it",
           saved == ["recording_1.mp4", "recording_2.mp4"] and app._saves_pending == 0,
           f"saved: {saved}, still pending: {app._saves_pending}")
    root.destroy()


def test_priority():
    cmd = _low_priority(["ffmpeg", "-i", "x"])
    record("the merge runs at lower priority", cmd[:3] == ["nice", "-n", "10"], f"{cmd[:4]}")


def test_record_while_saving():
    """A real capture at 20 fps while a big save is merging."""
    folder = Path(tempfile.mkdtemp())
    root, app = new_app(folder)
    big = make_job(folder, 1, 60, size="1280x720")
    rec = ScreenRecorder(20)
    seconds = 10
    state = {}

    def go():
        app._enqueue_save(big)
        root.after(1000, start)

    def start():
        rec.start_recording(str(folder / "second_temp.avi"))
        state["saving_at_start"] = app._is_saving()
        root.after(seconds * 1000, stop)

    def stop():
        state["saving_at_stop"] = app._is_saving()
        threading.Thread(target=lambda: (rec.stop_recording(),
                                         state.setdefault("done", True)),
                         daemon=True).start()

    root.after(0, go)
    run_until(root, lambda: state.get("done") and not app._is_saving(), 240)
    expected = 20 * seconds
    record("recording while a save runs keeps its frames",
           state.get("saving_at_start") and rec.frames_recorded >= expected * 0.9
           and rec.frames_dropped <= expected * 0.1,
           f"{rec.frames_recorded} frames, {rec.frames_dropped} repeated (expected "
           f"~{expected}); save running at start/stop: {state.get('saving_at_start')}/"
           f"{state.get('saving_at_stop')}")
    root.destroy()


def test_start_stop_start():
    """The real Start/Stop flow: record, stop, record again while it saves."""
    folder = Path(tempfile.mkdtemp())
    root, app = new_app(folder)
    app.fps_entry.delete(0, tk.END)
    app.fps_entry.insert(0, "20")
    state = {"step": "first"}

    # Video only (no sound to merge) saves in a blink; make the first save
    # take a while, like merging a long recording does
    real_process = app._process_output

    def slow_first(job):
        if not state.get("slowed"):
            state["slowed"] = True
            time.sleep(4)
        return real_process(job)

    app._process_output = slow_first

    def recording():
        return bool(app.recorder and app.recorder.recording)

    def tick():
        step = state["step"]
        if step == "first" and not state.get("started"):
            state["started"] = True
            app.start_recording()
        elif step == "first" and recording() and "t1" not in state:
            state["t1"] = time.monotonic()
        elif step == "first" and "t1" in state and time.monotonic() - state["t1"] > 20:
            app.stop_recording()
            state["step"] = "stopping"
        elif step == "stopping" and app.start_btn.cget("state") == tk.NORMAL:
            state["first_still_saving"] = app._saves_pending > 0
            state["freed_after"] = time.monotonic() - state["t1"] - 20
            app.start_recording()
            state["step"] = "second"
        elif step == "second" and recording() and "t2" not in state:
            state["t2"] = time.monotonic()
        elif step == "second" and "t2" in state and time.monotonic() - state["t2"] > 5:
            app.stop_recording()
            state["step"] = "done"
        elif step == "done" and app.start_btn.cget("state") == tk.NORMAL \
                and not app._is_saving():
            root.quit()
            return
        root.after(200, tick)

    root.after(500, tick)
    root.after(180000, root.quit)  # safety net
    root.mainloop()

    outs = [folder / f"recording_{n}.mp4" for n in (1, 2)]
    durations = []
    for out in outs:
        d = probe(str(out), "format=duration") if out.exists() else []
        durations.append(round(float(d[0])) if d else None)
    record("Stop frees the app before the save is done",
           state.get("first_still_saving") is True,
           f"Start enabled {state.get('freed_after', -1):.1f}s after Stop; first "
           f"recording still saving then: {state.get('first_still_saving')}")
    record("both recordings saved, in order",
           durations[0] is not None and durations[1] is not None
           and 18 <= durations[0] <= 22 and 4 <= durations[1] <= 7,
           f"recording_1/2 durations: {durations} (want ~20, ~5); "
           f"steps reached: {state['step']}")
    leftovers = sorted(p.name for p in folder.iterdir() if "temp" in p.name)
    record("no temp files left after start-stop-start", not leftovers, f"left: {leftovers}")
    root.destroy()


def test_option_off():
    """Background saving off: Stop, then Start stays off until it's saved."""
    folder = Path(tempfile.mkdtemp())
    root, app = new_app(folder, background=False)
    record("background saving is off by default",
           RecorderConfig().background_saving is False)
    job = make_job(folder, 1, 8, size="1280x720")
    state = {}

    def queued():
        app._cleanup_recording()  # as after Stop
        state["start_while_saving"] = app.start_btn.cget("state")
        session = app._session
        app.toggle_recording()  # what F1 does
        state["f1_ignored"] = app._session == session

    def go():
        app._enqueue_save(job)
        root.after(200, queued)

    root.after(0, go)
    run_until(root, lambda: "f1_ignored" in state and not app._is_saving(), 120)
    root.update()
    record("option off: Start waits until the recording is saved",
           state.get("start_while_saving") == tk.DISABLED
           and app.start_btn.cget("state") == tk.NORMAL,
           f"while saving: {state.get('start_while_saving')}, after: "
           f"{app.start_btn.cget('state')}")
    record("option off: F1 doesn't start a recording while saving",
           state.get("f1_ignored") is True)
    root.destroy()


try:
    test_priority()
    test_option_off()
    test_start_stop_start()
    test_queue()
    test_failure_doesnt_block()
    test_closing_waits()
    test_record_while_saving()
except Exception as e:  # noqa: BLE001
    import traceback
    traceback.print_exc()
    record("queue test", False, str(e).strip().splitlines()[-1])

for name, ok, detail in results:
    line = f"{'PASS' if ok else 'FAIL'} {name}"
    if detail:
        line += f" ({detail})" if ok else f": {detail}"
    print(line, flush=True)
sys.exit(0 if results and all(ok for _, ok, _ in results) else 1)
