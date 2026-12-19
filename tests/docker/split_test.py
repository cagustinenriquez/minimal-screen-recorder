"""Auto-cut test: a recording split into parts must stay in sync, with
nothing lost or doubled at the cut.

Records 12 s cut every 6 s (two parts) on an X11 display with a PulseAudio
server, the way the app does (audio start, video start, cut, stop video,
stop audio, merge each part). Checks that:
  - the recording is cut into two parts of the right length
  - each part's beep lines up with its flash (sync on both sides of a cut)
  - no sound is lost or doubled at the cut: clicks every 0.5 s played
    across it are still 0.5 s apart over the join
  - each part's sound is as long as its picture
  - in the app: a recording cut every 6 s is saved as recording_1_part1..3,
    each with picture and sound, the part number shows while recording, no
    temp files are left, and the next normal recording gets number 2
  - in the app: a cut recording shorter than one part is a plain recording_N
  - settings: the suggested length follows the measured save speed, the
    measurement runs, ticking "split" also turns on background saving, and
    a part length out of range is refused
"""

import os
import subprocess
import sys
import tempfile
import time
import tkinter as tk

import cv2
import numpy as np

sys.path.insert(0, os.environ.get("APP_DIR", os.getcwd()))
from audio import SystemAudioCapture  # noqa: E402
from video import ScreenRecorder, merge_audio_video  # noqa: E402

FPS = 30
PART_SECONDS = 6
TOLERANCE_S = 0.15  # same as the sync test
JOIN_TOLERANCE_S = 0.01  # gap/overlap at the cut
results = []


def record(name, ok, detail=""):
    results.append((name, ok, detail))


def pactl(*args):
    return subprocess.run(["pactl", *args], capture_output=True, text=True,
                          check=True).stdout


def wait(root, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        root.update()
        time.sleep(0.005)


def wait_until(root, t):
    wait(root, max(0.0, t - time.monotonic()))


def play(path):
    subprocess.Popen(["paplay", "--device=record_sink", "--latency-msec=20", path])


def flash_and_beep(root, beep):
    root.configure(bg="white")
    root.update()
    play(beep)
    wait(root, 0.4)
    root.configure(bg="black")
    root.update()


def flash_times(path):
    cap = cv2.VideoCapture(path)
    times, was_white = [], False
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        white = frame.mean() > 128
        if white and not was_white:
            times.append(cap.get(cv2.CAP_PROP_POS_MSEC) / 1000)
        was_white = white
    return times


def sound_onsets(path, gap, rate=48000):
    """Start times of loud sounds, at least `gap` s apart."""
    pcm = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-map", "0:a", "-ac", "1",
         "-ar", str(rate), "-f", "s16le", "-"],
        capture_output=True, check=True,
    ).stdout
    samples = np.abs(np.frombuffer(pcm, dtype=np.int16).astype(np.float32))
    if not samples.size or samples.max() == 0:
        return [], 0.0
    loud = np.flatnonzero(samples > 0.3 * samples.max())
    times, last = [], -10.0
    for i in loud:
        t = i / rate
        if t - last > gap:
            times.append(t)
        last = t
    return times, len(samples) / rate


def duration(path, stream):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", stream, "-show_entries",
         "stream=duration", "-of", "csv=p=0", path], capture_output=True, text=True,
    ).stdout.strip()
    return float(out) if out else 0.0


def main():
    tmp = tempfile.mkdtemp()
    beep = os.path.join(tmp, "beep.wav")
    clicks = os.path.join(tmp, "clicks.wav")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
                    "-i", "sine=f=1000:duration=0.2", beep], check=True)
    # 7 clicks, 0.5 s apart, in one file: their spacing is exact
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "aevalsrc='if(lt(mod(t,0.5),0.02),0.125*sin(2*PI*3000*t),0)':s=48000:d=3.2",
                    clicks], check=True)
    pactl("load-module", "module-null-sink", "sink_name=test_speakers")
    pactl("set-default-sink", "test_speakers")

    root = tk.Tk()
    root.overrideredirect(True)
    root.geometry(f"{root.winfo_screenwidth()}x{root.winfo_screenheight()}+0+0")
    root.configure(bg="black")
    wait(root, 0.5)

    audio = SystemAudioCapture(["none"])
    video = ScreenRecorder(FPS)
    last_video = None
    parts = []  # (video file, frames, first frame wall time, AudioPart)
    pending_audio = {}

    def on_split(at):
        n = video.part + 1
        new_video = os.path.join(tmp, f"part{n}_temp.avi")
        pending_audio[n - 1] = audio.split_at(at, os.path.join(tmp, f"part{n}.wav"))
        return new_video

    def on_part_done(old_file, frames, first):
        n = len(parts) + 1
        parts.append((old_file, frames, first, pending_audio.pop(n)))

    video.split_every_frames = PART_SECONDS * FPS
    video.on_split = on_split
    video.on_part_done = on_part_done
    try:
        if not audio.setup():
            record("split test setup", False, "audio setup failed")
            return
        audio.start_recording(os.path.join(tmp, "part1.wav"))
        time.sleep(0.1)
        t0 = time.monotonic()
        video.start_recording(os.path.join(tmp, "part1_temp.avi"))
        wait_until(root, t0 + 3.0)
        flash_and_beep(root, beep)
        wait_until(root, t0 + 4.3)
        play(clicks)  # clicks from ~4.4 s to ~7.4 s: across the cut at 6 s
        wait_until(root, t0 + 9.0)
        flash_and_beep(root, beep)
        wait_until(root, t0 + 12.0)
        last_video = video.stop_recording()
        time.sleep(1.0)  # same as the app
        audio.stop_recording()
    finally:
        audio.cleanup()
        root.destroy()

    record("recording cut into 2 parts", len(parts) == 1 and video.part == 2,
           f"{len(parts)} finished part(s) before Stop, last part number {video.part}")
    if len(parts) != 1:
        return
    p1_video, p1_frames, p1_first, p1_audio = parts[0]
    p1_wav, p1_audio_start = p1_audio.finish()
    p2_video, p2_wav = last_video, os.path.join(tmp, "part2.wav")
    record("part 1 is as long as asked", p1_frames == PART_SECONDS * FPS,
           f"{p1_frames} frames, want {PART_SECONDS * FPS}")

    merged = []
    for n, (v, a, lead) in enumerate((
        (p1_video, p1_wav, p1_first - p1_audio_start),
        (p2_video, p2_wav, video.first_frame_time - audio.start_time),
    ), 1):
        out = os.path.join(tmp, f"part{n}.mp4")
        ok = merge_audio_video(v, a, out, video_codec="libx264", audio_lead_s=lead)
        record(f"part {n} merged", ok, f"audio lead {lead * 1000:+.0f} ms")
        if not ok:
            return
        merged.append(out)

    for n, out in enumerate(merged, 1):
        flashes = flash_times(out)
        beeps, _ = sound_onsets(out, gap=1.0)
        if len(flashes) != 1 or not beeps:
            record(f"part {n}: beep in sync with flash", False,
                   f"flashes at {flashes}, sounds at {beeps}")
            continue
        b = min(beeps, key=lambda t: abs(t - flashes[0]))
        record(f"part {n}: beep in sync with flash", abs(b - flashes[0]) < TOLERANCE_S,
               f"flash {flashes[0]:.3f}s, beep {b:.3f}s, off by "
               f"{(b - flashes[0]) * 1000:+.0f} ms")
        a_len, v_len = duration(out, "a:0"), duration(out, "v:0")
        record(f"part {n}: sound as long as picture", abs(a_len - v_len) < TOLERANCE_S,
               f"sound {a_len:.3f}s, picture {v_len:.3f}s")

    # Clicks across the cut, measured in the raw part WAVs (sample-exact)
    c1, len1 = sound_onsets(p1_wav, gap=0.2)
    c2, _ = sound_onsets(p2_wav, gap=0.2)
    c1 = [t for t in c1 if t > 4.0]  # part 1: the beep at 3 s isn't a click
    c2 = [t for t in c2 if t < 2.5]  # part 2: clicks only, not the beep at 3 s
    if not c1 or not c2:
        record("nothing lost or doubled at the cut", False,
               f"clicks in part 1 at {c1}, part 2 at {c2}")
    else:
        across = (len1 - c1[-1]) + c2[0]
        spacing = round(across / 0.5) * 0.5 or 0.5  # a click may fall on the cut
        record("nothing lost or doubled at the cut",
               abs(across - spacing) < JOIN_TOLERANCE_S,
               f"last click of part 1 to first of part 2: {across * 1000:.1f} ms "
               f"(want {spacing * 1000:.0f} ms); clicks {len(c1)} + {len(c2)}")


def run_app(folder, seconds, split, part_seconds=6, during=None, chosen=None):
    """Record `seconds` with the real app (Start ... Stop), sound included.

    during(app) runs once, 1 s into the recording. chosen: answer the
    "save as" dialog with this file name (auto-numbering off).
    """
    import ui
    from ui import RecorderApp

    root = tk.Tk()
    app = RecorderApp(root)
    app.config.output_directory = str(folder)
    app.config.auto_increment_filename = True
    app.config.output_format = "mp4"
    app.config.split_recordings = split
    app.config.split_minutes = part_seconds / 60
    for name in ("showerror", "showwarning", "showinfo"):
        setattr(ui.messagebox, name, lambda *a, **k: None)
    ui.messagebox.askyesno = lambda *a, **k: True
    if chosen:
        app.config.auto_increment_filename = False
        ui.filedialog.asksaveasfilename = lambda *a, **k: chosen
    # Record record_sink with no app routed (silence, but real sound files)
    app.app_checkboxes.clear()
    app.app_checkboxes["none"] = tk.BooleanVar(value=True)
    app.mic_var.set(False)
    app.fps_entry.delete(0, tk.END)
    app.fps_entry.insert(0, "20")
    state = {"parts_seen": set()}

    def tick():
        rec = app.recorder
        if not state.get("started"):
            state["started"] = True
            app.start_recording()
        elif rec and rec.recording and "t" not in state:
            state["t"] = time.monotonic()
        elif "t" in state and not state.get("stopped"):
            state["parts_seen"].add(app.recording_panel.status_label.cget("text"))
            if during and not state.get("during") and time.monotonic() - state["t"] > 1:
                state["during"] = True
                during(app)
            if time.monotonic() - state["t"] > seconds:
                state["stopped"] = True
                app.stop_recording()
        elif state.get("stopped") and not app._is_saving() \
                and app.start_btn.cget("state") == tk.NORMAL:
            root.quit()
            return
        root.after(200, tick)

    root.after(500, tick)
    root.after((seconds + 120) * 1000, root.quit)  # safety net
    root.mainloop()
    root.destroy()
    return state


def app_test():
    folder = tempfile.mkdtemp()
    state = run_app(folder, 15, split=True)
    names = sorted(p for p in os.listdir(folder) if p.endswith(".mp4"))
    want = ["recording_1_part1.mp4", "recording_1_part2.mp4", "recording_1_part3.mp4"]
    record("app: saved as recording_1_part1..3", names == want, f"files: {names}")
    for name in names:
        path = os.path.join(folder, name)
        v, a = duration(path, "v:0"), duration(path, "a:0")
        record(f"app: {name} has picture and sound",
               v > 1 and abs(a - v) < TOLERANCE_S, f"picture {v:.2f}s, sound {a:.2f}s")
    seen = sorted(state["parts_seen"])
    record("app: part number shows while recording",
           any("part 2" in t for t in seen) and any("part 3" in t for t in seen),
           f"status texts: {seen}")
    leftovers = sorted(p for p in os.listdir(folder) if "temp" in p)
    record("app: no temp files left", not leftovers, f"left: {leftovers}")

    run_app(folder, 3, split=False)
    record("app: next normal recording is recording_2",
           os.path.exists(os.path.join(folder, "recording_2.mp4")),
           f"files: {sorted(os.listdir(folder))}")

    run_app(folder, 3, split=True)
    record("app: a cut recording shorter than one part is plain",
           os.path.exists(os.path.join(folder, "recording_3.mp4")),
           f"files: {sorted(os.listdir(folder))}")


def settings_change_test():
    """Settings changed during a recording apply to the next one.

    2.2.0-2.3.0 (found in hand test): turning auto-numbering off during a
    recording made it save onto its own temp file, which the failed merge
    then deleted: the recording was lost.
    """
    folder = tempfile.mkdtemp()

    def change(app):
        app.config.auto_increment_filename = False
        app.config.split_recordings = True
        app.config.output_format = "mkv"

    run_app(folder, 3, split=False, during=change)
    files = sorted(os.listdir(folder))
    record("settings changed while recording: saved as started (recording_1.mp4)",
           files == ["recording_1.mp4"], f"files: {files}")

    chosen = os.path.join(folder, "my video.mp4")
    run_app(folder, 3, split=True, chosen=chosen)
    files = sorted(os.listdir(folder))
    ok = os.path.exists(chosen) and duration(chosen, "a:0") > 1
    record("chosen name: saved under it, with sound, no temp files left",
           ok and files == ["my video.mp4", "recording_1.mp4"], f"files: {files}")


def settings_test():
    from config import ConfigManager
    from ui import SettingsWindow
    from video import measure_save_speed, suggest_split_minutes

    got = {speed: suggest_split_minutes(speed)[0] for speed in (1.5, 4, 12, 40)}
    record("suggested length follows save speed",
           got == {1.5: None, 4: 5, 12: 10, 40: 30}, f"{got}")

    start = time.monotonic()
    speed = measure_save_speed(1280, 720, 20)
    record("save speed measurement runs", speed > 0,
           f"{speed:.1f}x real time, took {time.monotonic() - start:.1f}s; "
           f"{suggest_split_minutes(speed)[1]}")

    root = tk.Tk()
    root.withdraw()
    manager = ConfigManager()
    manager.config.background_saving = False
    manager.config.split_recordings = False
    win = SettingsWindow(root, manager)
    win.split_var.set(True)
    win._on_split_toggled()
    record("ticking split turns on background saving", win.background_saving_var.get())
    win.split_minutes_var.set("0")
    win._save_settings()
    refused = "1 to 240" in win.status_label.cget("text") and not manager.config.split_recordings
    win.split_minutes_var.set("10")
    win._save_settings()
    record("part length checked and saved",
           refused and manager.config.split_recordings
           and manager.config.split_minutes == 10 and manager.config.background_saving,
           f"refused 0: {refused}; saved: split={manager.config.split_recordings}, "
           f"{manager.config.split_minutes} min")
    root.destroy()


try:
    main()
    settings_test()
    app_test()
    settings_change_test()
except Exception as e:  # noqa: BLE001
    import traceback
    traceback.print_exc()
    record("split test", False, str(e).strip().splitlines()[-1])

for name, ok, detail in results:
    line = f"{'PASS' if ok else 'FAIL'} {name}"
    if detail:
        line += f" ({detail})" if ok else f": {detail}"
    print(line, flush=True)
sys.exit(0 if results and all(ok for _, ok, _ in results) else 1)
