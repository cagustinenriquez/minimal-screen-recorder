"""Audio capture functionality for the screen recorder."""

import logging
import os
import subprocess
import threading
import time
import wave
from collections import deque
from collections.abc import Callable

import numpy as np

from utils import CallbackLogger


class AudioCaptureError(Exception):
    """Custom exception for audio capture errors."""

    pass


# pactl's output is translated on non-English systems ("Sink Input #" etc.);
# it's parsed here, so always ask for it in English.
PACTL_ENV = {**os.environ, "LC_ALL": "C", "LANGUAGE": ""}

SNAP_CONNECT_AUDIO_CMD = "sudo snap connect screenrec-lite:audio-record"


def snap_audio_record_missing() -> bool:
    """True if running as a snap without the audio-record permission.

    Without it the snap can play sound but not capture it, so recordings
    would be silent. Outside a snap (or if the check itself fails) assume
    recording is allowed.
    """
    if not os.environ.get("SNAP"):
        return False
    try:
        result = subprocess.run(
            ["snapctl", "is-connected", "audio-record"],
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    # Exit code 1 means "not connected"; anything else is treated as unknown.
    return result.returncode == 1


def list_microphones() -> list[tuple[str, str]]:
    """Inputs that can be recorded as a microphone: (name, description).

    Speaker monitors ("Monitor of ...") and the app's own record_sink are
    left out.
    """
    try:
        out = subprocess.run(
            ["pactl", "list", "sources"], capture_output=True, text=True,
            timeout=5, env=PACTL_ENV,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    mics = []
    name = None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("Name: "):
            name = line[len("Name: "):]
        elif line.startswith("Description: ") and name:
            if not name.endswith(".monitor") and "record_sink" not in name:
                mics.append((name, line[len("Description: "):]))
            name = None
    return mics


class _Split:
    """A request to continue a recording in a new file from a given moment.

    The writer thread carries it out; done is set once the old file is
    closed. split is False if the stream ended first (old file has it all).
    """

    def __init__(self, at: float, new_file: str):
        self.at = at  # wall-clock time (time.time()) of the cut
        self.new_file = new_file
        self.old_file: str | None = None
        self.old_start: float | None = None  # wall time of the old file's start
        self.split = False
        self.done = threading.Event()

    def finish(self, old_file: str | None, old_start: float | None, split: bool):
        self.old_file, self.old_start, self.split = old_file, old_start, split
        self.done.set()


class _ParecStream:
    """Records one PulseAudio/PipeWire source to a WAV file with parec.

    parec streams raw audio with a small buffer and this class writes the
    WAV file itself. Knowing when each chunk arrives gives the real time of
    the first sample (start_time), used to line recordings up.
    """

    # How often a watched device is checked, and how much audio is held back
    # before writing so the part recorded after it vanished can be dropped.
    WATCH_INTERVAL = 0.2
    HOLD_BACK = 0.5
    # Audio is written this late, so a split (auto-cut) asked for a moment
    # after the cut still lands on the exact sample.
    SPLIT_HOLD = 1.0
    # Peak (16-bit) above which a chunk counts as sound: about -40 dBFS
    SOUND_LEVEL = 330

    def __init__(self, device: str, output_file: str, sample_rate: int,
                 channels: int, logger: CallbackLogger, watch: bool = False):
        self.device = device
        self.output_file = output_file
        self.sample_rate = sample_rate
        self.channels = channels
        self.log = logger
        self.proc: subprocess.Popen | None = None
        self.start_time: float | None = None
        self.paused = False
        self._writer: threading.Thread | None = None
        self._stderr_tail: deque[str] = deque(maxlen=20)
        # watch: stop if the device disappears (USB unplugged). Otherwise the
        # sound server moves the recording to another input, which can be a
        # speaker monitor and would record the app sound a second time.
        self.watch = watch
        self.lost = False
        # Auto-cut: pending splits, and where (in samples read) the current
        # file starts
        self._splits: deque[_Split] = deque()
        self._splits_lock = threading.Lock()
        self._file_start_index = 0
        # time.monotonic() of the last chunk with audible sound (None: none yet)
        self.last_sound: float | None = None

    def start(self, wait: float = 5.0) -> None:
        cmd = [
            "parec",
            f"--device={self.device}",
            "--raw",
            "--format=s16le",
            f"--rate={self.sample_rate}",
            f"--channels={self.channels}",
            "--latency-msec=20",
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        wav = self._open_wav(self.output_file)
        self._writer = threading.Thread(
            target=self._write_audio, args=(proc, wav), daemon=True
        )
        self._writer.start()
        threading.Thread(target=self._read_errors, args=(proc,), daemon=True).start()
        self.proc = proc
        if self.watch:
            threading.Thread(target=self._watch_device, args=(proc,), daemon=True).start()

        # Wait until audio actually flows (or parec fails)
        deadline = time.monotonic() + wait
        while self.start_time is None and time.monotonic() < deadline:
            if proc.poll() is not None:
                time.sleep(0.1)  # let the reader collect the error message
                stderr = "\n".join(self._stderr_tail) or "Unknown error"
                raise AudioCaptureError(f"parec failed to start: {stderr}")
            time.sleep(0.01)
        if self.start_time is None and wait > 0:
            self.log.warning(f"No audio data yet from {self.device} after {wait:.0f} s")

    @property
    def file_start_time(self) -> float | None:
        """Wall-clock time of the first sample of the current file."""
        if self.start_time is None:
            return None
        return self.start_time + self._file_start_index / self.sample_rate

    def split_at(self, at: float, new_file: str) -> _Split:
        """Continue in new_file from wall-clock time `at` (auto-cut).

        Lands on the exact sample if `at` is at most SPLIT_HOLD seconds ago.
        """
        request = _Split(at, new_file)
        with self._splits_lock:
            alive = self._writer is not None and self._writer.is_alive()
            if alive:
                self._splits.append(request)
        if not alive:
            request.finish(self.output_file, self.file_start_time, False)
        return request

    def _open_wav(self, path: str) -> "wave.Wave_write":
        wav = wave.open(path, "wb")
        wav.setnchannels(self.channels)
        wav.setsampwidth(2)
        wav.setframerate(self.sample_rate)
        return wav

    def _write_audio(self, proc: subprocess.Popen, wav: "wave.Wave_write") -> None:
        """Copy parec's audio into the WAV file until parec exits.

        Each sample's time is first_sample_time + index / rate. Every chunk
        that arrives gives an upper bound for first_sample_time (it can't
        have arrived before it was recorded); the smallest one over the
        first second is the closest estimate. While paused, audio is read
        and thrown away.

        Audio is held back before writing (HOLD_BACK for watched devices,
        SPLIT_HOLD always), in chunks that know their sample index, so a
        split lands exactly and the tail after a device vanished can be
        dropped.
        """
        bytes_per_frame = 2 * self.channels
        frames_read = 0
        pending = b""
        hold_frames = int(
            max(self.SPLIT_HOLD, self.HOLD_BACK if self.watch else 0) * self.sample_rate
        )
        held: deque[list] = deque()  # [first sample index, bytes, keep]
        held_frames = 0
        fd = proc.stdout.fileno()

        def write_chunk(chunk):
            if chunk[2] and chunk[1]:
                wav.writeframes(chunk[1])

        def do_split(request: _Split):
            nonlocal wav
            cut = round((request.at - self.start_time) * self.sample_rate)
            oldest = held[0][0] if held else frames_read
            cut = min(max(cut, oldest, self._file_start_index), frames_read)
            # Everything before the cut goes to the old file
            while held and held[0][0] + len(held[0][1]) // bytes_per_frame <= cut:
                write_chunk(held.popleft())
            if held and held[0][0] < cut:
                first = held[0]
                n = (cut - first[0]) * bytes_per_frame
                write_chunk([first[0], first[1][:n], first[2]])
                first[0], first[1] = cut, first[1][n:]
            old_file, old_start = self.output_file, self.file_start_time
            wav.close()
            wav = self._open_wav(request.new_file)
            self.output_file = request.new_file
            self._file_start_index = cut
            request.finish(old_file, old_start, True)

        try:
            while True:
                data = os.read(fd, 65536)
                if not data:
                    break
                now = time.time()
                data = pending + data
                usable = len(data) - len(data) % bytes_per_frame
                data, pending = data[:usable], data[usable:]
                first_index = frames_read
                frames_read += usable // bytes_per_frame
                if frames_read <= self.sample_rate:  # first second
                    estimate = now - frames_read / self.sample_rate
                    if self.start_time is None or estimate < self.start_time:
                        self.start_time = estimate
                held.append([first_index, data, not (self.paused or self.lost)])
                if usable and not self.paused and np.abs(
                    np.frombuffer(data, dtype=np.int16)
                ).max() >= self.SOUND_LEVEL:
                    self.last_sound = time.monotonic()
                held_frames += usable // bytes_per_frame
                with self._splits_lock:
                    # Split once the audio has reached the cut
                    due = [r for r in self._splits
                           if self.start_time is not None
                           and round((r.at - self.start_time) * self.sample_rate)
                           <= frames_read]
                    for r in due:
                        self._splits.remove(r)
                for request in due:
                    do_split(request)
                held_frames = sum(len(c[1]) for c in held) // bytes_per_frame
                while held and held_frames - len(held[0][1]) // bytes_per_frame >= hold_frames:
                    chunk = held.popleft()
                    held_frames -= len(chunk[1]) // bytes_per_frame
                    write_chunk(chunk)
            # Stream ended: write what's held, minus the tail recorded after
            # a device vanished
            drop_from = frames_read - int(self.HOLD_BACK * self.sample_rate)
            for chunk in held:
                if self.lost and chunk[0] >= drop_from:
                    continue
                write_chunk(chunk)
        except Exception as e:
            self.log.error(f"Audio writing failed: {e}")
        finally:
            wav.close()
            with self._splits_lock:
                left = list(self._splits)
                self._splits.clear()
            for request in left:
                request.finish(self.output_file, self.file_start_time, False)

    def _watch_device(self, proc: subprocess.Popen) -> None:
        """Stop recording if the device disappears (e.g. USB unplugged)."""
        while proc.poll() is None:
            time.sleep(self.WATCH_INTERVAL)
            try:
                out = subprocess.run(
                    ["pactl", "list", "short", "sources"],
                    capture_output=True, text=True, timeout=5,
                ).stdout
            except (OSError, subprocess.TimeoutExpired):
                continue
            present = any(
                len(parts) > 1 and parts[1] == self.device
                for parts in (line.split("\t") for line in out.splitlines())
            )
            if not present and proc.poll() is None:
                self.lost = True
                self.log.warning(f"{self.device} was disconnected; its recording stops here")
                proc.terminate()
                return

    def _read_errors(self, proc: subprocess.Popen) -> None:
        """Keep parec's last messages for error reports."""
        for line in proc.stderr:
            self._stderr_tail.append(line.decode(errors="replace").rstrip())

    def stop(self) -> None:
        proc = self.proc
        if not proc:
            return
        try:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.log.warning("parec didn't stop, killing it")
                proc.kill()
                proc.wait(timeout=2)
            if self._writer:
                self._writer.join(timeout=5)
        finally:
            self.proc = None
            self.paused = False


def mix_microphone(app_file: str, app_start: float | None, mic_file: str,
                   mic_start: float | None, log: CallbackLogger) -> bool:
    """Mix a mic recording into the app recording, lined up in time.

    On success app_file has both and mic_file is removed. If mixing fails
    the mic recording is kept so nothing is lost.
    """
    if app_start is None or mic_start is None:
        offset = 0.0
        log.warning("Couldn't time the app sound; mixing unaligned")
    else:
        offset = mic_start - app_start  # > 0: the mic started later
    if offset >= 0.001:
        mic_chain = f"[1:a]adelay={offset * 1000:.0f}:all=1[mic]"
    elif offset <= -0.001:
        mic_chain = f"[1:a]atrim=start={-offset:.3f},asetpts=PTS-STARTPTS[mic]"
    else:
        mic_chain = "[1:a]anull[mic]"
    mixed = app_file.removesuffix(".wav") + "_mixed.wav"
    cmd = [
        "ffmpeg", "-y", "-nostdin", "-nostats", "-loglevel", "error",
        "-i", app_file, "-i", mic_file,
        "-filter_complex",
        # duration=first: the app recording is the timing reference.
        # normalize=0: keep both at their own volume instead of halving.
        f"{mic_chain};[0:a][mic]amix=inputs=2:duration=first:"
        "dropout_transition=0:normalize=0[out]",
        "-map", "[out]", "-c:a", "pcm_s16le", mixed,
    ]
    log.info(f"Mixing in the microphone (offset {offset * 1000:.0f} ms)...")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        if result.returncode != 0:
            raise AudioCaptureError(result.stderr.strip()[-300:])
        os.replace(mixed, app_file)
        log.info("Microphone mixed in")
        try:
            os.remove(mic_file)
        except OSError:
            pass
        return True
    except Exception as e:  # noqa: BLE001
        log.error(f"Couldn't mix in the microphone ({e}); kept it as {mic_file}")
        try:
            os.remove(mixed)
        except OSError:
            pass
        return False


class AudioPart:
    """The sound of one finished part of an auto-cut recording.

    finish() waits until the writer threads have closed the part's files,
    mixes the mic in and returns (audio file, wall time of its first sample).
    Call it from the save worker, not the recording thread.
    """

    def __init__(self, app_split: "_Split", mic_split: "_Split | None",
                 log: CallbackLogger):
        self.app_split = app_split
        self.mic_split = mic_split
        self.log = log

    def finish(self, timeout: float = 30.0) -> tuple[str | None, float | None]:
        if not self.app_split.done.wait(timeout):
            self.log.error("The sound of a recording part wasn't finished in time")
            return None, None
        app_file, app_start = self.app_split.old_file, self.app_split.old_start
        mic = self.mic_split
        if mic is not None:
            # A mic that sends nothing never reaches the cut: don't wait long
            if mic.done.wait(min(timeout, 10.0)) and mic.old_file \
                    and os.path.exists(mic.old_file) and app_file:
                if os.path.getsize(mic.old_file) > 44:
                    mix_microphone(app_file, app_start, mic.old_file,
                                   mic.old_start, self.log)
                else:
                    os.remove(mic.old_file)
        return app_file, app_start


# Pseudo-app: record everything the speakers play instead of chosen apps
DESKTOP = "Desktop (all sound)"


class SystemAudioCapture:
    """Handles system audio capture using PulseAudio."""

    def __init__(
        self,
        selected_apps: list[str],
        sample_rate: int = 48000,
        channels: int = 2,
        log_callback: Callable[[str], None] | None = None,
        record_microphone: bool = False,
        microphone: str | None = None,
    ):
        self.null_sink_module: str | None = None
        self.loopback_module: str | None = None
        self.original_default_sink: str | None = None
        # "Desktop": record the default output's monitor (all sound, also
        # apps started later) instead of routing chosen apps to record_sink
        self.desktop = DESKTOP in selected_apps
        self.apps_to_capture = [] if self.desktop else selected_apps
        self.desktop_source: str | None = None
        self.sample_rate = sample_rate
        self.channels = channels
        self.is_setup = False
        self.recording_process: subprocess.Popen | None = None
        self.paused = False
        # Wall-clock time (time.time()) of the first recorded audio sample,
        # measured while recording. Used to line the audio up with the video.
        self.start_time: float | None = None
        self._app_stream: _ParecStream | None = None
        # Microphone: recorded separately (never through record_sink, whose
        # loopback would play your voice back on the speakers) and mixed in
        # when the recording stops.
        self.record_microphone = record_microphone
        self.preferred_mic = microphone or None  # None: the default input
        self.mic_source: str | None = None
        self._mic_stream: _ParecStream | None = None
        self.mic_file: str | None = None

        # Set up logging
        self.logger = logging.getLogger(__name__)
        self.callback_logger = CallbackLogger(self.logger, log_callback)

    def _run_pactl_command(
        self, cmd: list[str], timeout: int = 10
    ) -> subprocess.CompletedProcess:
        """Run a pactl command with proper error handling."""
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout, check=True,
                env=PACTL_ENV,
            )
            self.logger.debug(f"Command succeeded: {' '.join(cmd)}")
            return result
        except subprocess.TimeoutExpired:
            raise AudioCaptureError(f"Command timed out: {' '.join(cmd)}")
        except subprocess.CalledProcessError as e:
            raise AudioCaptureError(f"Command failed: {' '.join(cmd)} - {e.stderr}")
        except FileNotFoundError:
            raise AudioCaptureError(
                "pactl command not found. Please install PulseAudio."
            )

    def _check_pulseaudio_running(self) -> bool:
        """Check if PulseAudio is running."""
        try:
            self._run_pactl_command(["pactl", "info"])
            return True
        except AudioCaptureError:
            return False

    def get_real_sink(self) -> str:
        """Get the real audio sink (not our virtual sink)."""
        try:
            result = self._run_pactl_command(["pactl", "list", "short", "sinks"])
            sinks = result.stdout.strip().splitlines()

            for line in sinks:
                if "record_sink" not in line and line.strip():
                    return line.split("\t")[1]

            raise AudioCaptureError("No real audio sink found")

        except AudioCaptureError as e:
            self.callback_logger.error(f"Failed to get real sink: {e}")
            raise

    def get_sink_inputs(self) -> list[dict]:
        """Get list of current sink inputs with their properties."""
        try:
            result = self._run_pactl_command(["pactl", "list", "sink-inputs"])
            inputs = []

            for block in result.stdout.split("Sink Input #")[
                1:
            ]:  # Skip first empty block
                lines = block.strip().splitlines()
                if not lines:
                    continue

                # Extract sink input ID
                sink_input_id = lines[0].strip()

                # Extract application name
                app_name = None
                for line in lines:
                    if "application.name = " in line:
                        app_name = line.split('application.name = "')[1].split('"')[0]
                        break

                if app_name:
                    inputs.append({"id": sink_input_id, "app_name": app_name})

            return inputs

        except AudioCaptureError as e:
            self.callback_logger.error(f"Failed to get sink inputs: {e}")
            return []

    def move_apps_back(self) -> int:
        """Move every stream playing into record_sink to the real output."""
        try:
            sinks = self._run_pactl_command(["pactl", "list", "short", "sinks"])
            record_ids = [
                line.split("\t")[0]
                for line in sinks.stdout.splitlines()
                if len(line.split("\t")) > 1 and line.split("\t")[1] == "record_sink"
            ]
            if not record_ids:
                return 0
            target = self.original_default_sink or self.get_real_sink()
            inputs = self._run_pactl_command(["pactl", "list", "short", "sink-inputs"])
        except AudioCaptureError as e:
            self.callback_logger.warning(f"Couldn't move apps back: {e}")
            return 0

        moved = 0
        for line in inputs.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) > 1 and parts[1] in record_ids:
                try:
                    self._run_pactl_command(
                        ["pactl", "move-sink-input", parts[0], target]
                    )
                    moved += 1
                except AudioCaptureError as e:
                    self.callback_logger.warning(f"Couldn't move stream {parts[0]}: {e}")
        if moved:
            self.callback_logger.info(f"Moved {moved} app(s) back to {target}")
        return moved

    def move_apps_to_record_sink(self) -> int:
        """Move selected applications to the record sink."""
        moved_count = 0
        sink_inputs = self.get_sink_inputs()

        for sink_input in sink_inputs:
            for app in self.apps_to_capture:
                if app.lower() in sink_input["app_name"].lower():
                    try:
                        self._run_pactl_command(
                            [
                                "pactl",
                                "move-sink-input",
                                sink_input["id"],
                                "record_sink",
                            ]
                        )
                        self.callback_logger.info(
                            f"Moved {sink_input['app_name']} to record sink"
                        )
                        moved_count += 1
                        break
                    except AudioCaptureError as e:
                        self.callback_logger.warning(
                            f"Failed to move {sink_input['app_name']}: {e}"
                        )

        if moved_count == 0:
            self.callback_logger.warning("No matching applications found to capture")

        return moved_count

    def _remove_stale_modules(self) -> None:
        """Unload record_sink modules left behind by an earlier run."""
        try:
            result = self._run_pactl_command(["pactl", "list", "short", "modules"])
        except AudioCaptureError:
            return
        for line in result.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            module_id, name, args = parts[0], parts[1], parts[2]
            stale = (
                name == "module-null-sink" and "sink_name=record_sink" in args
            ) or (name == "module-loopback" and "source=record_sink.monitor" in args)
            if stale:
                try:
                    self._run_pactl_command(["pactl", "unload-module", module_id])
                    self.callback_logger.info(
                        f"Removed leftover audio routing from a previous run ({name})"
                    )
                except AudioCaptureError as e:
                    self.callback_logger.warning(f"Could not remove {name}: {e}")

    def setup(self) -> bool:
        """Set up audio capture environment."""
        try:
            if not self._check_pulseaudio_running():
                raise AudioCaptureError("PulseAudio is not running")

            self.callback_logger.info("Setting up audio capture...")

            # A previous run that crashed or was killed can leave its sink and
            # loopback loaded; a second loopback plays everything twice (+6 dB).
            self._remove_stale_modules()

            # Store original default sink
            result = self._run_pactl_command(["pactl", "get-default-sink"])
            self.original_default_sink = result.stdout.strip()
            self.callback_logger.debug(f"Original sink: {self.original_default_sink}")

            if self.desktop:
                return self._setup_desktop()

            # Create null sink for recording
            result = self._run_pactl_command(
                [
                    "pactl",
                    "load-module",
                    "module-null-sink",
                    "sink_name=record_sink",
                    f"rate={self.sample_rate}",
                    f"channels={self.channels}",
                    "sink_properties=device.description=RecordSink",
                ]
            )
            self.null_sink_module = result.stdout.strip()
            self.callback_logger.debug(
                f"Created null sink module: {self.null_sink_module}"
            )

            # Get real sink for loopback
            real_sink = self.get_real_sink()
            self.callback_logger.debug(f"Real sink: {real_sink}")

            # Create loopback from record sink to the original default sink (Focusrite)
            result = self._run_pactl_command(
                [
                    "pactl",
                    "load-module",
                    "module-loopback",
                    "source=record_sink.monitor",
                    f"sink={self.original_default_sink}",
                    "latency_msec=50",
                ]
            )
            self.loopback_module = result.stdout.strip()
            self.callback_logger.debug(
                f"Created loopback module: {self.loopback_module}"
            )

            # Don't change the default sink - keep using Focusrite for output
            self.callback_logger.info(
                f"Keeping {self.original_default_sink} as default output"
            )

            self._setup_microphone()

            # Move existing apps to record sink
            moved_count = (
                self.move_apps_to_record_sink() if self.apps_to_capture else 0
            )

            self.is_setup = True
            self.callback_logger.info(
                f"Audio setup complete. Moved {moved_count} applications."
            )
            return True

        except AudioCaptureError as e:
            self.callback_logger.error(f"Audio setup failed: {e}")
            self.cleanup()  # Clean up any partial setup
            return False

    def _setup_desktop(self) -> bool:
        """Record all desktop sound: the monitor of the speakers in use.

        Nothing is routed or loaded, so nothing can be left behind or play
        twice. The microphone (if chosen) is still recorded on its own.
        """
        if not self.original_default_sink:
            raise AudioCaptureError("No sound output found")
        self.desktop_source = f"{self.original_default_sink}.monitor"
        self.callback_logger.info(f"Recording all desktop sound: {self.desktop_source}")
        self._setup_microphone()
        self.is_setup = True
        self.callback_logger.info("Audio setup complete (desktop sound).")
        return True

    def _setup_microphone(self) -> None:
        if self.record_microphone:
            self.mic_source = self.get_microphone()
            if self.mic_source:
                self.callback_logger.info(f"Microphone: {self.mic_source}")
            else:
                self.callback_logger.warning(
                    "No microphone found; recording without it"
                )

    def get_microphone(self) -> str | None:
        """The chosen microphone if it's connected, else the default input.

        None if there's no real microphone.
        """
        if self.preferred_mic:
            if any(name == self.preferred_mic for name, _ in list_microphones()):
                return self.preferred_mic
            self.callback_logger.warning(
                f"Chosen microphone isn't connected ({self.preferred_mic}); "
                "using the default input"
            )
        try:
            source = self._run_pactl_command(["pactl", "get-default-source"]).stdout.strip()
        except AudioCaptureError as e:
            self.callback_logger.warning(f"Couldn't find the microphone: {e}")
            return None
        # With no microphone the default source is a speaker monitor or our
        # own record_sink; recording that would duplicate the app sound.
        if not source or source.endswith(".monitor") or "record_sink" in source:
            return None
        return source

    def start_recording(self, output_file: str) -> subprocess.Popen | None:
        """Start recording record_sink (and the microphone) to WAV files."""
        if not self.is_setup:
            raise AudioCaptureError("Audio capture not set up. Call setup() first.")

        self.start_time = None
        self.paused = False
        try:
            stream = _ParecStream(
                self.desktop_source or "record_sink.monitor", output_file,
                self.sample_rate,
                self.channels, self.callback_logger,
            )
            stream.start()
            self._app_stream = stream
            self.start_time = stream.start_time
            self.recording_process = stream.proc
            self.callback_logger.info("Audio recording started")
        except AudioCaptureError:
            raise
        except Exception as e:
            raise AudioCaptureError(f"Failed to start audio recording: {e}")

        if self.mic_source:
            self.mic_file = str(output_file).removesuffix(".wav") + "_mic.wav"
            mic = _ParecStream(
                self.mic_source, self.mic_file, self.sample_rate,
                self.channels, self.callback_logger, watch=True,
            )
            try:
                # Wait until the mic sends sound: right after waking up some
                # inputs deliver a burst of delayed audio, which would throw
                # off its timing. Capped so a slow mic can't hold up the video.
                mic.start(wait=2.0)
                self._mic_stream = mic
                self.callback_logger.info("Microphone recording started")
            except Exception as e:  # noqa: BLE001
                # The recording goes on without the mic rather than failing
                self.callback_logger.warning(f"Microphone recording failed: {e}")
                mic.stop()
                self._remove_mic_file()
        return self.recording_process

    def split_at(self, at: float, new_output_file: str) -> AudioPart:
        """Auto-cut: continue the recording in new_output_file from wall time
        `at`; returns the finished part's sound (see AudioPart)."""
        if not self._app_stream:
            raise AudioCaptureError("No audio recording to split")
        app_split = self._app_stream.split_at(at, new_output_file)
        mic_split = None
        if self._mic_stream:
            new_mic = str(new_output_file).removesuffix(".wav") + "_mic.wav"
            mic_split = self._mic_stream.split_at(at, new_mic)
            self.mic_file = new_mic
        return AudioPart(app_split, mic_split, self.callback_logger)

    def app_sound_playing(self, within: float = 3.0) -> bool:
        """Whether the recorded apps made audible sound in the last `within` s
        (the microphone doesn't count)."""
        stream = self._app_stream
        return bool(
            stream and stream.last_sound is not None
            and time.monotonic() - stream.last_sound <= within
        )

    def pause_recording(self) -> None:
        """Pause or resume the audio recording."""
        if not self.recording_process:
            raise AudioCaptureError("No recording process to pause")
        # Video pausing only skips frames, so audio does the same: parec keeps
        # running and the audio it sends while paused is dropped.
        self.paused = not self.paused
        for stream in (self._app_stream, self._mic_stream):
            if stream:
                stream.paused = self.paused
        self.callback_logger.info(
            "Audio recording paused" if self.paused else "Audio recording resumed"
        )

    def stop_recording(self, mix_microphone: bool = True) -> None:
        """Stop recording and finish the WAV file (with the mic mixed in)."""
        try:
            for stream in (self._app_stream, self._mic_stream):
                if stream:
                    stream.stop()
            if self._app_stream:
                # The first-sample estimate keeps improving for a second.
                # After auto-cuts this is the start of the last part's file.
                self.start_time = self._app_stream.file_start_time
                self.callback_logger.info("Audio recording stopped")
        except Exception as e:
            self.callback_logger.error(f"Error stopping audio recording: {e}")
        finally:
            self.recording_process = None
            self.paused = False

        if self._mic_stream:
            if self._mic_stream.start_time is None:
                tail = "; ".join(self._mic_stream._stderr_tail)
                self.callback_logger.warning(
                    f"The microphone sent no sound; recording without it {tail}".strip()
                )
                self._remove_mic_file()
            elif mix_microphone and self._app_stream and self.mic_file \
                    and os.path.exists(self.mic_file):
                self._mix_microphone()
            else:
                self._remove_mic_file()
        self._app_stream = None
        self._mic_stream = None

    def _remove_mic_file(self) -> None:
        if self.mic_file:
            try:
                os.remove(self.mic_file)
            except OSError:
                pass
        self.mic_file = None

    def _mix_microphone(self) -> None:
        """Mix the mic recording into the app recording, lined up in time.

        If mixing fails the mic recording is kept as <audio>_mic.wav so
        nothing is lost.
        """
        if mix_microphone(
            self._app_stream.output_file, self._app_stream.file_start_time,
            self.mic_file, self._mic_stream.file_start_time, self.callback_logger,
        ):
            self.mic_file = None

    def cleanup(self) -> bool:
        """Clean up audio capture environment."""
        success = True

        try:
            # Move the apps back to the real output *before* removing the
            # virtual sink. If the sink disappears under them, apps see their
            # audio device vanish and some pause playback (YouTube in Chrome).
            self.move_apps_back()

            # Unload loopback module
            if self.loopback_module:
                try:
                    self._run_pactl_command(
                        ["pactl", "unload-module", self.loopback_module]
                    )
                    self.callback_logger.debug("Unloaded loopback module")
                except AudioCaptureError as e:
                    self.callback_logger.warning(
                        f"Failed to unload loopback module: {e}"
                    )
                    success = False

            # Unload null sink module
            if self.null_sink_module:
                try:
                    self._run_pactl_command(
                        ["pactl", "unload-module", self.null_sink_module]
                    )
                    self.callback_logger.debug("Unloaded null sink module")
                except AudioCaptureError as e:
                    self.callback_logger.warning(
                        f"Failed to unload null sink module: {e}"
                    )
                    success = False

            # Reset state
            self.null_sink_module = None
            self.loopback_module = None
            self.original_default_sink = None
            self.is_setup = False
            self.desktop_source = None

            if success:
                self.callback_logger.info("Audio cleanup completed successfully")
            else:
                self.callback_logger.warning("Audio cleanup completed with some errors")

            return success

        except Exception as e:
            self.callback_logger.error(f"Unexpected error during cleanup: {e}")
            return False

    def get_available_applications(self) -> list[str]:
        """Get list of currently running applications that can be captured."""
        try:
            sink_inputs = self.get_sink_inputs()
            return [si["app_name"] for si in sink_inputs]
        except Exception as e:
            self.callback_logger.error(f"Failed to get available applications: {e}")
            return []
