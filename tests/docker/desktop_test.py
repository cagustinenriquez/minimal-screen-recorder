"""Desktop sound test: "Desktop (all sound)" records everything the speakers play.

Instead of routing chosen apps to record_sink, the app records the monitor
of the default output. Checks that:
  - nothing is loaded or moved (no record_sink, no loopback), the default
    output stays the same, and nothing is left after cleanup
  - sound from a player started *after* Start is recorded (no app to pick)
  - the speakers still play it exactly once (no extra stream on them)
  - in the app: ticking Desktop greys out the single apps, and a real
    Start ... Stop with it saves a recording whose sound has the tone
"""

import os
import subprocess
import sys
import tempfile
import time
import tkinter as tk
import wave

import numpy as np

sys.path.insert(0, os.environ.get("APP_DIR", os.getcwd()))
from audio import DESKTOP, SystemAudioCapture  # noqa: E402

results = []


def record(name, ok, detail=""):
    results.append((name, ok, detail))


def pactl(*args):
    return subprocess.run(["pactl", *args], capture_output=True, text=True,
                          check=True).stdout


def modules():
    return sorted(line.split("\t")[1] for line in pactl("list", "short", "modules").splitlines())


def sink_inputs_on(sink):
    sinks = {line.split("\t")[1]: line.split("\t")[0]
             for line in pactl("list", "short", "sinks").splitlines()}
    return [line for line in pactl("list", "short", "sink-inputs").splitlines()
            if line.split("\t")[1] == sinks.get(sink)]


def peak_times(path, rate=48000):
    """(seconds of audio, first and last time the sound is loud)."""
    with wave.open(path) as w:
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        channels, rate = w.getnchannels(), w.getframerate()
    level = np.abs(data.reshape(-1, channels)).max(axis=1)
    loud = np.flatnonzero(level > 1000)
    length = len(level) / rate
    return length, (loud[0] / rate, loud[-1] / rate) if loud.size else None


def capture_test(tmp, tone):
    before_modules, before_sink = modules(), pactl("get-default-sink").strip()
    audio = SystemAudioCapture([DESKTOP])
    wav = os.path.join(tmp, "desktop.wav")
    try:
        ok = audio.setup()
        loaded = modules()
        record("desktop: set up without loading anything",
               ok and loaded == before_modules
               and audio.desktop_source == f"{before_sink}.monitor",
               f"setup {ok}, source {audio.desktop_source}, "
               f"new modules {sorted(set(loaded) - set(before_modules))}")
        audio.start_recording(wav)
        time.sleep(1.0)
        # A player that starts after Start, on the normal speakers
        player = subprocess.Popen(["paplay", tone])
        time.sleep(0.5)
        on_speakers = len(sink_inputs_on(before_sink))
        player.wait(timeout=10)
        time.sleep(1.0)
        audio.stop_recording()
    finally:
        audio.cleanup()
    record("desktop: speakers play it once (no extra stream)", on_speakers == 1,
           f"{on_speakers} streams on {before_sink}")
    length, loud = peak_times(wav)
    record("desktop: sound from an app started after Start is recorded",
           loud is not None and 0.8 < loud[0] < 2.0 and loud[1] - loud[0] > 1.5,
           f"{length:.1f}s recorded, tone at {loud}")
    record("desktop: nothing left after cleanup, default output unchanged",
           modules() == before_modules and pactl("get-default-sink").strip() == before_sink,
           f"modules {modules() == before_modules}, sink {pactl('get-default-sink').strip()}")


def app_test(tmp, tone):
    import ui
    from ui import RecorderApp

    root = tk.Tk()
    app = RecorderApp(root)
    app.config.output_directory = tmp
    app.config.auto_increment_filename = True
    app.config.output_format = "mp4"
    app.config.split_recordings = False
    for name in ("showerror", "showwarning", "showinfo"):
        setattr(ui.messagebox, name, lambda *a, **k: None)
    ui.messagebox.askyesno = lambda *a, **k: True
    for var in app.app_checkboxes.values():
        var.set(False)
    app.app_checkboxes["Chrome"].set(True)  # ignored while Desktop is ticked
    app.desktop_var.set(True)
    app._on_desktop_toggled()
    greyed = {str(c.cget("state")) for c in app._app_checks}
    app.mic_var.set(False)
    app.fps_entry.delete(0, tk.END)
    app.fps_entry.insert(0, "20")
    state = {}
    used = {}
    real_init = ui.SystemAudioCapture.__init__

    def spy_init(self, selected_apps, *a, **k):
        used["apps"] = list(selected_apps)
        real_init(self, selected_apps, *a, **k)

    ui.SystemAudioCapture.__init__ = spy_init

    def tick():
        rec = app.recorder
        if not state.get("started"):
            state["started"] = True
            app.start_recording()
        elif rec and rec.recording and "t" not in state:
            state["t"] = time.monotonic()
            state["player"] = subprocess.Popen(["paplay", tone])
        elif "t" in state and not state.get("stopped"):
            if time.monotonic() - state["t"] > 4:
                state["stopped"] = True
                app.stop_recording()
        elif state.get("stopped") and not app._is_saving() \
                and app.start_btn.cget("state") == tk.NORMAL:
            root.quit()
            return
        root.after(200, tick)

    try:
        root.after(500, tick)
        root.after(120_000, root.quit)
        root.mainloop()
    finally:
        ui.SystemAudioCapture.__init__ = real_init
        root.destroy()
    record("app: Desktop greys out the single apps and is what gets recorded",
           greyed == {"disabled"} and used.get("apps") == [DESKTOP],
           f"app boxes {greyed}, recorded sources {used.get('apps')}")
    out = os.path.join(tmp, "recording_1.mp4")
    wav = os.path.join(tmp, "check.wav")
    if os.path.exists(out):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", out, "-map", "0:a",
                        "-ac", "2", "-ar", "48000", wav], check=False)
    loud = peak_times(wav)[1] if os.path.exists(wav) else None
    record("app: recording has the desktop sound", loud is not None,
           f"files {sorted(os.listdir(tmp))}, tone at {loud}")


try:
    tmp = tempfile.mkdtemp()
    tone = os.path.join(tmp, "tone.wav")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
                    "-i", "sine=f=440:duration=2", "-ac", "2", tone], check=True)
    pactl("load-module", "module-null-sink", "sink_name=desktop_speakers")
    pactl("set-default-sink", "desktop_speakers")
    capture_test(tmp, tone)
    app_tmp = tempfile.mkdtemp()
    app_test(app_tmp, tone)
except Exception as e:  # noqa: BLE001
    import traceback
    traceback.print_exc()
    record("desktop sound test", False, str(e).strip().splitlines()[-1])

for name, ok, detail in results:
    line = f"{'PASS' if ok else 'FAIL'} {name}"
    if detail:
        line += f" ({detail})" if ok else f": {detail}"
    print(line, flush=True)
sys.exit(0 if results and all(ok for _, ok, _ in results) else 1)
