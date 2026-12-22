"""Still-picture hint test: warn when the recording looks frozen.

GNOME's screen share can stop sending new pictures of a video playing in
Chrome (graphics acceleration on, Wayland): the recording keeps its frames
but they are all the same picture (found 2026-12-19: 3% new pictures in a
33 s recording of a video). The app can't fix that, but it can tell the
user while recording. Checks that:
  - the recorder counts pictures that change and measures how long the
    picture has been the same; the stats at Stop include the count
  - a paused recording doesn't count as a still picture
  - the app sound is noticed: silence -> not playing, a tone -> playing,
    and again not playing a few seconds after it ends
  - in the app: the hint shows after the picture is still for 15 s while
    sound plays, clears when the picture changes, never shows without
    sound, and never replaces the "NO PICTURE" warning
"""

import os
import subprocess
import sys
import tempfile
import time
import tkinter as tk

sys.path.insert(0, os.environ.get("APP_DIR", os.getcwd()))
from audio import SystemAudioCapture  # noqa: E402
from video import ScreenRecorder  # noqa: E402

results = []


def record(name, ok, detail=""):
    results.append((name, ok, detail))


def wait(root, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        root.update()
        time.sleep(0.01)


def recorder_test():
    """Real recording of the X11 screen: still, then changing, then paused."""
    tmp = tempfile.mkdtemp()
    root = tk.Tk()
    root.overrideredirect(True)
    root.geometry(f"{root.winfo_screenwidth()}x{root.winfo_screenheight()}+0+0")
    root.configure(bg="black")
    wait(root, 0.5)

    logs = []
    video = ScreenRecorder(20, log_callback=logs.append)
    try:
        video.start_recording(os.path.join(tmp, "still_temp.avi"))
        wait(root, 3.0)  # nothing changes
        still, changed = video.still_for(), video.pictures_changed
        record("still screen: picture counted as still",
               still >= 2.0 and changed <= 3,
               f"still for {still:.1f}s, {changed} new pictures")

        for i in range(20):  # changes 10 times a second for 2 s
            root.configure(bg="white" if i % 2 else "black")
            wait(root, 0.1)
        moving = video.pictures_changed - changed
        record("changing screen: new pictures counted, still time reset",
               moving >= 10 and video.still_for() < 1.0,
               f"{moving} new pictures in 2 s, still for {video.still_for():.1f}s")

        video.pause_recording()
        wait(root, 2.0)
        paused_still = video.still_for()
        video.pause_recording()  # resume
        wait(root, 0.5)
        record("paused time isn't a still picture",
               paused_still == 0.0 and video.still_for() < 1.5,
               f"while paused {paused_still:.1f}s, after resume {video.still_for():.1f}s")
        video.stop_recording()
    finally:
        root.destroy()
    stats = [m for m in logs if "RECORDING STATS" in m]
    record("stats at Stop include new pictures",
           bool(stats) and "new pictures" in stats[-1], stats[-1] if stats else "no stats")


def sound_test():
    """Real app-sound recording through record_sink: silence, tone, silence."""
    tmp = tempfile.mkdtemp()
    tone = os.path.join(tmp, "tone.wav")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
                    "-i", "sine=f=440:duration=2", tone], check=True)
    audio = SystemAudioCapture(["none"])
    try:
        if not audio.setup():
            record("sound test setup", False, "audio setup failed")
            return
        audio.start_recording(os.path.join(tmp, "a.wav"))
        time.sleep(1.5)
        silent = audio.app_sound_playing()
        player = subprocess.Popen(["paplay", "--device=record_sink", tone])
        time.sleep(1.0)
        during = audio.app_sound_playing()
        player.wait(timeout=10)
        time.sleep(3.5)
        after = audio.app_sound_playing()
        audio.stop_recording()
    finally:
        audio.cleanup()
    record("app sound noticed (silence / tone / after)",
           not silent and during and not after,
           f"silence {silent}, tone {during}, 3.5 s after {after}")


class FakeRecorder:
    recording, paused, capture_error = True, False, None
    frames_recorded = 0

    def __init__(self):
        self.still = 0.0

    def still_for(self):
        return self.still


class FakeAudio:
    def __init__(self):
        self.playing = False

    def app_sound_playing(self, within=3.0):
        return self.playing


def app_test():
    from ui import RecorderApp

    root = tk.Tk()
    app = RecorderApp(root)
    panel = app.recording_panel
    rec, audio = FakeRecorder(), FakeAudio()
    app.recorder, app.audio_capture = rec, audio
    panel.show_recording()
    app._still_hinted = app._capture_warned = False

    def info():
        return panel.info_label.cget("text")

    rec.still, audio.playing = 20, False
    app._watch_still_picture(rec, panel)
    no_sound = info()
    rec.still = 10
    audio.playing = True
    app._watch_still_picture(rec, panel)
    too_soon = info()
    rec.still = 16
    app._watch_still_picture(rec, panel)
    shown = info()
    record("hint only after 15 s still with sound",
           not no_sound and not too_soon and "graphics acceleration" in shown,
           f"no sound: {no_sound!r}, 10 s: {too_soon!r}, 16 s: {shown[:40]!r}")

    rec.still = 0.5
    app._watch_still_picture(rec, panel)
    record("hint clears when the picture changes", info() == "", repr(info()))

    panel.show_capture_warning("The screen isn't being recorded.")
    app._capture_warned = True
    rec.still = 30
    app._watch_still_picture(rec, panel)
    record("NO PICTURE warning isn't replaced",
           panel.status_label.cget("text") == "⚠️ NO PICTURE"
           and "isn't being recorded" in info(), repr(info()))

    app.recorder = app.audio_capture = None
    panel.hide()
    root.destroy()


try:
    recorder_test()
    sound_test()
    app_test()
except Exception as e:  # noqa: BLE001
    import traceback
    traceback.print_exc()
    record("still-picture test", False, str(e).strip().splitlines()[-1])

for name, ok, detail in results:
    line = f"{'PASS' if ok else 'FAIL'} {name}"
    if detail:
        line += f" ({detail})" if ok else f": {detail}"
    print(line, flush=True)
sys.exit(0 if results and all(ok for _, ok, _ in results) else 1)
