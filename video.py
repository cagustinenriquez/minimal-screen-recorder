"""Video capture functionality for the screen recorder."""

import logging
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

import cv2

import snap_compat  # noqa: F401  # must come before mss (fixes X11 libs in the snap)
import mss
import numpy as np

from utils import CallbackLogger, safe_remove_file
from wayland_capture import PortalCaptureError, PortalFrameSource, is_wayland_session


class VideoCaptureError(Exception):
    """Custom exception for video capture errors."""

    pass


class _MssFrameSource:
    """Frames from the X11 screen via mss (black on Wayland).

    mss 10 keeps its X11 connection per thread: a connection opened on one
    thread fails on another ("'_thread._local' object has no attribute
    'display'"). The app opens the capture on a helper thread (for the
    Wayland share dialog) and grabs on the recording thread, so the
    connection is opened on first use by the thread that grabs.
    """

    def __init__(self, monitor_index: int):
        self.monitor_index = monitor_index
        self.sct = None
        self._sct_thread = None
        self.monitor = None

    def __enter__(self):
        if self.monitor is None:
            with mss.mss() as sct:
                self.monitor = dict(sct.monitors[self.monitor_index])
        return self

    def grab(self) -> np.ndarray:
        if self.sct is None or self._sct_thread is not threading.current_thread():
            self._close()
            self.sct = mss.mss()
            self._sct_thread = threading.current_thread()
        # mss gives BGRA; dropping alpha leaves BGR, which OpenCV expects
        return np.array(self.sct.grab(self.monitor))[:, :, :3]

    @property
    def size(self) -> tuple[int, int]:
        return (self.monitor["width"], self.monitor["height"])

    def _close(self):
        if self.sct is not None:
            try:
                self.sct.close()
            except Exception:  # noqa: BLE001  # opened on another thread
                pass
            self.sct = None
            self._sct_thread = None

    def __exit__(self, *exc):
        self._close()
        return False


class ScreenRecorder:
    """Handles screen recording with improved performance and error handling."""

    def __init__(
        self,
        fps: float,
        monitor_index: int = 1,
        codec: str = "XVID",
        quality: int = 95,
        log_callback: Callable[[str], None] | None = None,
    ):
        # Validate inputs
        if fps <= 0 or fps > 120:
            raise VideoCaptureError(f"Invalid FPS: {fps}. Must be between 0 and 120.")

        if quality < 1 or quality > 100:
            raise VideoCaptureError(
                f"Invalid quality: {quality}. Must be between 1 and 100."
            )

        self.fps = fps
        self.monitor_index = monitor_index
        self.codec = codec
        self.quality = quality
        self.recording = False
        self.paused = False
        self.output_file: str | None = None
        self.video_writer: cv2.VideoWriter | None = None
        self.recording_thread: threading.Thread | None = None

        # Performance settings
        self.frame_buffer_size = 30  # frames to buffer
        self.frame_drop_threshold = 0.1  # seconds
        self.first_frame_time: float | None = None

        # Statistics
        self.frames_recorded = 0
        self.frames_dropped = 0
        self.pictures_changed = 0  # frames that differ from the one before
        self.picture_changed_at: float | None = None
        self._picture = None
        self.start_time: float | None = None
        self.capture_error: str | None = None
        self._source = None  # capture opened ahead of time by open_capture()

        # Auto-cut: after this many frames, continue in a new file. on_split
        # (wall time of the cut) returns the new file's path and splits the
        # audio; on_part_done(old file, its frames, its first frame's wall
        # time) gets the finished part. Both run on the recording thread.
        self.split_every_frames: int | None = None
        self.on_split: Callable[[float], str | None] | None = None
        self.on_part_done: Callable[[str, int, float | None], None] | None = None
        self.part = 1
        self.part_frames = 0

        # Set up logging
        self.logger = logging.getLogger(__name__)
        self.callback_logger = CallbackLogger(self.logger, log_callback)

        # Validate monitor index
        self._validate_monitor_index()

    def _validate_monitor_index(self) -> None:
        """Validate that the monitor index is available."""
        try:
            with mss.mss() as sct:
                if self.monitor_index < 1 or self.monitor_index >= len(sct.monitors):
                    raise VideoCaptureError(
                        f"Invalid monitor index: {self.monitor_index}. "
                        f"Available monitors: 1-{len(sct.monitors) - 1}"
                    )
        except Exception as e:
            raise VideoCaptureError(f"Failed to validate monitor: {e}")

    def get_screen_info(self) -> dict:
        """Get information about the selected screen."""
        try:
            with mss.mss() as sct:
                monitor = sct.monitors[self.monitor_index]
                return {
                    "width": monitor["width"],
                    "height": monitor["height"],
                    "left": monitor["left"],
                    "top": monitor["top"],
                }
        except Exception as e:
            raise VideoCaptureError(f"Failed to get screen info: {e}")

    def detect_screens(self) -> list[dict]:
        """Detect available screens/monitors."""
        try:
            with mss.mss() as sct:
                screens = []
                for i, monitor in enumerate(
                    sct.monitors[1:], 1
                ):  # Skip first (combined) monitor
                    screens.append(
                        {
                            "index": i,
                            "width": monitor["width"],
                            "height": monitor["height"],
                            "left": monitor["left"],
                            "top": monitor["top"],
                            "name": f"Screen {i}",
                        }
                    )
                return screens
        except Exception as e:
            raise VideoCaptureError(f"Failed to detect screens: {e}")

    def _get_codec_fourcc(self, codec: str) -> int:
        """Get OpenCV fourcc code for codec."""
        codec_map = {
            "XVID": cv2.VideoWriter_fourcc(*"XVID"),
            "MJPG": cv2.VideoWriter_fourcc(*"MJPG"),
            "mp4v": cv2.VideoWriter_fourcc(*"mp4v"),
            "H264": cv2.VideoWriter_fourcc(*"H264"),
            "VP80": cv2.VideoWriter_fourcc(*"VP80"),
            "VP90": cv2.VideoWriter_fourcc(*"VP90"),
        }

        if codec not in codec_map:
            self.callback_logger.warning(f"Unknown codec '{codec}', using XVID")
            return codec_map["XVID"]

        return codec_map[codec]

    def _create_video_writer(
        self, output_file: str, screen_size: tuple[int, int]
    ) -> cv2.VideoWriter:
        """Create and validate video writer."""
        fourcc = self._get_codec_fourcc(self.codec)

        writer = cv2.VideoWriter(output_file, fourcc, self.fps, screen_size)

        if not writer.isOpened():
            raise VideoCaptureError(
                f"Failed to create video writer with codec {self.codec}"
            )

        return writer

    def _recording_loop(self) -> None:
        """Main recording loop running in separate thread."""
        video_writer = None
        try:
            self.callback_logger.info("=== VIDEO RECORDING LOOP STARTED ===")
            source = self._source or self._make_source()
            self._source = None

            consecutive_errors = 0
            max_consecutive_errors = 10

            with source:
                screen_size = source.size
                self.callback_logger.info(f"Capture size: {screen_size}")

                self.callback_logger.info(
                    f"Creating video writer for: {self.output_file}"
                )
                video_writer = self._create_video_writer(self.output_file, screen_size)
                self.video_writer = video_writer  # Store reference for external access
                frame_delay = 1.0 / self.fps
                self.callback_logger.info(
                    f"Recording started: {screen_size[0]}x{screen_size[1]} @ {self.fps}fps"
                )

                # Frames are placed by the clock, not just counted: frame N
                # belongs at clock_start + N / fps. If capturing falls behind,
                # the latest frame is written again for the missed slots, so
                # the video always lasts as long as the real recording and
                # stays in sync with the audio. Paused time is skipped by
                # moving clock_start forward.
                clock_start = None
                pause_began = None

                while self.recording and consecutive_errors < max_consecutive_errors:
                    if self.paused:
                        if pause_began is None:
                            pause_began = time.monotonic()
                        time.sleep(0.1)
                        consecutive_errors = 0  # Reset error count when paused
                        continue
                    if pause_began is not None:
                        if clock_start is not None:
                            clock_start += time.monotonic() - pause_began
                        pause_began = None
                        # Time spent paused doesn't count as a still picture
                        self.picture_changed_at = time.monotonic()

                    try:
                        # Capture frame (BGR)
                        frame = source.grab()
                        now = time.monotonic()
                        if clock_start is None:
                            clock_start = now
                            self.first_frame_time = time.time()
                        self._note_picture(frame, now)

                        # Verify frame dimensions match expected size
                        if frame.shape[:2] != (screen_size[1], screen_size[0]):
                            # The shared screen can change size (e.g. resolution
                            # change); scale to keep the video writer happy.
                            frame = cv2.resize(frame, screen_size)

                        # Write frame - ensure writer is still valid
                        if video_writer and video_writer.isOpened():
                            due = int((now - clock_start) / frame_delay) + 1
                            copies = due - self.frames_recorded
                            for i in range(max(copies, 0)):
                                if (self.split_every_frames
                                        and self.part_frames >= self.split_every_frames):
                                    # Slot N starts at clock_start + N / fps
                                    slot = self.frames_recorded + i
                                    video_writer = self._cut(
                                        video_writer, screen_size,
                                        clock_start + slot * frame_delay,
                                    )
                                video_writer.write(frame)
                                self.part_frames += 1
                            if copies > 1:
                                # Slots we couldn't capture in time
                                self.frames_dropped += copies - 1
                            before = self.frames_recorded
                            self.frames_recorded += max(copies, 0)
                            consecutive_errors = (
                                0  # Reset error count on successful write
                            )

                            if self.frames_recorded // 60 > before // 60:
                                self.callback_logger.info(
                                    f"Recorded {self.frames_recorded} frames"
                                )
                        else:
                            self.callback_logger.error(
                                "Video writer is not opened, stopping recording"
                            )
                            break

                        # Wait until the next frame is due
                        next_due = clock_start + self.frames_recorded * frame_delay
                        sleep_time = next_due - time.monotonic()
                        if sleep_time > 0:
                            time.sleep(sleep_time)

                    except Exception as e:
                        consecutive_errors += 1
                        self.callback_logger.error(
                            f"Error capturing frame (attempt {consecutive_errors}/{max_consecutive_errors}): {e}"
                        )
                        if consecutive_errors >= max_consecutive_errors:
                            self.callback_logger.error(
                                "Too many consecutive errors, stopping recording"
                            )
                            break
                        # Small delay before retrying
                        time.sleep(0.1)

            self.callback_logger.info(
                f"=== RECORDING LOOP ENDED - Recorded {self.frames_recorded} frames ==="
            )
            # Ensure we have some frames before considering this a successful recording
            if self.frames_recorded == 0:
                self.callback_logger.error("ERROR: No frames were recorded")

        except PortalCaptureError as e:
            self.capture_error = str(e)
            self.callback_logger.error(f"Screen sharing failed: {e}")
        except Exception as e:
            self.capture_error = str(e)
            self.callback_logger.error(f"Recording failed with exception: {e}")
            import traceback

            self.callback_logger.error(f"Traceback: {traceback.format_exc()}")

        finally:
            # Always clean up video writer in finally block to ensure proper file closure
            self.callback_logger.info("=== VIDEO WRITER CLEANUP STARTED ===")
            try:
                if video_writer:
                    self.callback_logger.info("Releasing video writer...")
                    video_writer.release()
                    # Add a small delay to ensure file is fully written to disk
                    time.sleep(0.5)
                    self.callback_logger.info("Video writer released successfully")
                else:
                    self.callback_logger.warning("Video writer was None during cleanup")
            except Exception as e:
                self.callback_logger.error(
                    f"Error releasing video writer in finally block: {e}"
                )
            finally:
                self.video_writer = None
                self.callback_logger.info("Video writer reference cleared")

            # Check if video file was created and has content
            if self.output_file and Path(self.output_file).exists():
                file_size = Path(self.output_file).stat().st_size
                self.callback_logger.info(
                    f"✓ Video file created: {self.output_file} ({file_size} bytes, {self.frames_recorded} frames)"
                )
            else:
                self.callback_logger.error(
                    f"✗ Video file was not created: {self.output_file}"
                )

            # Log statistics
            total_time = time.time() - self.start_time if self.start_time else 0
            self.callback_logger.info(
                f"=== RECORDING STATS: {self.frames_recorded} frames, "
                f"{self.frames_dropped} dropped, {total_time:.1f}s, "
                f"{self.pictures_changed} new pictures "
                f"({100 * self.pictures_changed / max(1, self.frames_recorded):.0f}%) ==="
            )

    def _note_picture(self, frame: np.ndarray, now: float) -> None:
        """Count pictures that differ from the last one.

        Some screens send no new picture even though something moves (e.g. a
        video in Chrome with graphics acceleration on Wayland): the frames
        are then copies. A coarse grid of pixels is enough to see a change.
        """
        small = frame[::16, ::16]
        if self._picture is None or not np.array_equal(small, self._picture):
            self._picture = small.copy()
            self.pictures_changed += 1
            self.picture_changed_at = now

    def still_for(self) -> float:
        """Seconds the recorded picture hasn't changed (0 when paused)."""
        if self.paused or self.picture_changed_at is None:
            return 0.0
        return time.monotonic() - self.picture_changed_at

    def _cut(self, writer, screen_size, slot_monotonic: float):
        """Auto-cut: continue in a new file from this frame slot on.

        Never stops the recording: if anything fails, it carries on in the
        current file and doesn't try to cut again.
        """
        at = slot_monotonic + (time.time() - time.monotonic())  # wall time
        try:
            new_file = self.on_split(at) if self.on_split else None
            if not new_file:
                raise VideoCaptureError("no file for the next part")
            new_writer = self._create_video_writer(new_file, screen_size)
        except Exception as e:  # noqa: BLE001
            self.callback_logger.error(f"Couldn't start a new part ({e}); not cutting")
            self.split_every_frames = None
            return writer
        old_file, frames, first = self.output_file, self.part_frames, self.first_frame_time
        writer.release()
        self.video_writer = new_writer
        self.output_file = new_file
        self.first_frame_time = at
        self.part_frames = 0
        self.part += 1
        self.callback_logger.info(f"Part {self.part - 1} done ({frames} frames); part {self.part} started")
        if self.on_part_done:
            try:
                self.on_part_done(old_file, frames, first)
            except Exception as e:  # noqa: BLE001
                self.callback_logger.error(f"Handing over a finished part failed: {e}")
        return new_writer

    def _make_source(self):
        if is_wayland_session():
            self.callback_logger.info(
                "Wayland session: asking the desktop to share the screen"
            )
            return PortalFrameSource()
        return _MssFrameSource(self.monitor_index)

    def open_capture(self) -> None:
        """Open the screen capture now, before audio starts.

        On Wayland this shows the "Share screen" dialog and waits for the
        user, so call it from a background thread.
        """
        source = self._make_source()
        try:
            source.__enter__()
        except PortalCaptureError as e:
            raise VideoCaptureError(str(e)) from e
        self._source = source

    def close_capture(self) -> None:
        """Release a capture opened by open_capture() that was never used."""
        if self._source is not None:
            self._source.__exit__(None, None, None)
            self._source = None

    def start_recording(self, output_file: str) -> str:
        """Start screen recording."""
        if self.recording:
            raise VideoCaptureError("Recording already in progress")

        # Ensure output directory exists
        output_path = Path(output_file)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        self.output_file = output_file
        self.recording = True
        self.paused = False
        self.frames_recorded = 0
        self.frames_dropped = 0
        self.capture_error = None
        self.part = 1
        self.part_frames = 0
        self.pictures_changed = 0
        self.picture_changed_at: float | None = None
        self._picture = None  # coarse copy of the last picture, to spot changes
        self.start_time = time.time()
        # Wall-clock time of the first captured frame (set by the loop)
        self.first_frame_time: float | None = None

        # Start recording in separate thread
        self.recording_thread = threading.Thread(
            target=self._recording_loop, daemon=True
        )
        self.recording_thread.start()

        return output_file

    def pause_recording(self) -> None:
        """Pause the recording."""
        if not self.recording:
            raise VideoCaptureError("No recording in progress")

        self.paused = not self.paused
        status = "paused" if self.paused else "resumed"
        self.callback_logger.info(f"Recording {status}")

    def stop_recording(self) -> str | None:
        """Stop recording and return output file path."""
        self.callback_logger.info("=== STOP RECORDING CALLED ===")
        if not self.recording:
            self.callback_logger.warning(
                "Stop recording called but not currently recording"
            )
            return None

        self.callback_logger.info("Setting recording=False and paused=False")
        self.recording = False
        self.paused = False

        # Wait for recording thread to finish with a longer timeout for proper cleanup
        if self.recording_thread and self.recording_thread.is_alive():
            self.callback_logger.info("Waiting for recording thread to finish...")
            self.recording_thread.join(
                timeout=10.0
            )  # Increased timeout to allow proper file finalization
            if self.recording_thread.is_alive():
                self.callback_logger.warning(
                    "Recording thread did not stop gracefully within 10 seconds"
                )
                # Try a final attempt to stop the thread cleanly
                self.recording_thread.join(timeout=5.0)
                if self.recording_thread.is_alive():
                    self.callback_logger.error(
                        "Recording thread is stuck, forcing cleanup"
                    )
                    # Force cleanup if thread is still running
                    if self.video_writer:
                        try:
                            self.video_writer.release()
                            self.video_writer = None
                        except Exception as e:
                            self.callback_logger.error(
                                f"Error releasing video writer: {e}"
                            )
            else:
                self.callback_logger.info("Recording thread stopped gracefully")

        # Ensure video writer is properly released even if thread finished normally
        if self.video_writer:
            try:
                self.callback_logger.info(
                    "Additional video writer cleanup in stop_recording"
                )
                self.video_writer.release()
                self.video_writer = None
                self.callback_logger.info(
                    "Video writer properly released in stop_recording"
                )
            except Exception as e:
                self.callback_logger.error(f"Error releasing video writer: {e}")

        output_file = self.output_file
        self.output_file = None
        self.callback_logger.info(f"Output file path: {output_file}")

        # Validate the output file was created and has content
        if output_file:
            file_path = Path(output_file)
            if file_path.exists():
                file_size = file_path.stat().st_size
                # Check if file has reasonable size (at least 1KB per second of recording)
                min_expected_size = max(
                    1024, self.frames_recorded * 100
                )  # Very conservative estimate
                if file_size < min_expected_size:
                    self.callback_logger.warning(
                        f"⚠️ Video file may be incomplete: {file_size} bytes (expected at least {min_expected_size})"
                    )
                else:
                    self.callback_logger.info(
                        f"✓ Video file appears complete: {file_size} bytes"
                    )
            else:
                self.callback_logger.error(
                    f"✗ Video file was not created: {output_file}"
                )

        self.callback_logger.info("=== STOP RECORDING COMPLETED ===")
        return output_file

    def get_recording_stats(self) -> dict:
        """Get current recording statistics."""
        elapsed_time = time.time() - self.start_time if self.start_time else 0

        return {
            "recording": self.recording,
            "paused": self.paused,
            "frames_recorded": self.frames_recorded,
            "frames_dropped": self.frames_dropped,
            "elapsed_time": elapsed_time,
            "fps_actual": self.frames_recorded / elapsed_time
            if elapsed_time > 0
            else 0,
            "drop_rate": self.frames_dropped / max(1, self.frames_recorded) * 100,
        }


def _media_duration(path: str) -> float | None:
    """Duration of a media file in seconds, or None if ffprobe can't tell."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
             "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=30,
        )
        return float(out.stdout.strip())
    except (ValueError, subprocess.TimeoutExpired, OSError):
        return None


def _has_video(path: str) -> bool:
    """True if the file has a video stream with at least one frame."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries",
             "stream=codec_type", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=30,
        )
        return "video" in out.stdout
    except (subprocess.TimeoutExpired, OSError):
        return False


def _low_priority(cmd: list[str]) -> list[str]:
    """Run a merge below normal priority (nice 10).

    Saving runs in the background, possibly while a new recording is being
    captured: the capture must get the CPU first or it drops frames.
    """
    return ["nice", "-n", "10", *cmd] if shutil.which("nice") else cmd


def _encoder_options(video_codec: str) -> list[str]:
    """Extra ffmpeg options for a video encoder.

    x264's default preset (medium) saves at ~2x real time; veryfast is ~2.8x
    faster, with a slightly smaller file and near-same quality on screen
    recordings (measured 2026-12-19 on a 1080p recording).
    """
    return ["-preset", "veryfast"] if video_codec == "libx264" else []


def measure_save_speed(width: int, height: int, fps: float, seconds: float = 4.0) -> float:
    """How fast this computer saves video: seconds of video per second.

    Encodes a test clip the way saving does (XviD as recorded -> H.264, at
    low priority). Test pictures change more than a typical screen, so this
    errs on the slow side.
    """
    import tempfile

    width, height = max(2, width - width % 2), max(2, height - height % 2)
    with tempfile.TemporaryDirectory() as tmp:
        src = str(Path(tmp, "bench.avi"))
        subprocess.run(
            ["ffmpeg", "-y", "-nostdin", "-nostats", "-loglevel", "error", "-f", "lavfi",
             "-i", f"testsrc2=size={width}x{height}:rate={fps}:duration={seconds}",
             "-c:v", "mpeg4", "-vtag", "XVID", "-q:v", "3", src],
            check=True, capture_output=True, timeout=300,
        )
        start = time.monotonic()
        subprocess.run(
            _low_priority(["ffmpeg", "-y", "-nostdin", "-nostats", "-loglevel", "error",
                           "-i", src, "-c:v", "libx264", *_encoder_options("libx264"),
                           "-f", "null", "-"]),
            check=True, capture_output=True, timeout=600,
        )
        return seconds / max(time.monotonic() - start, 1e-3)


def suggest_split_minutes(speed: float) -> tuple[int | None, str]:
    """Suggested part length (minutes) for a save speed from measure_save_speed.

    While recording, saving gets about half the computer, so parts are
    sized for the last one to be ready about 2 minutes after Stop. None if
    saving can't keep up with recording at all.
    """
    while_recording = speed / 2
    per_minute = 60 / speed
    if while_recording < 1:
        return None, (
            f"This computer saves 1 min of video in about {per_minute:.0f} s, "
            "slower than recording while it's busy: parts would pile up. "
            "Try a lower FPS."
        )
    minutes = min(30, max(5, round(while_recording * 2 / 5) * 5))
    ready = minutes / while_recording
    return minutes, (
        f"This computer saves 1 min of video in about {per_minute:.0f} s. "
        f"Suggested: {minutes} min (the last part is ready about "
        f"{max(1, round(ready))} min after Stop)."
    )


def merge_audio_video(
    video_path: str,
    audio_path: str,
    output_path: str,
    video_codec: str = "copy",
    audio_codec: str = "aac",
    audio_delay_ms: int = 0,
    audio_lead_s: float = 0.0,
    log_callback: Callable[[str], None] | None = None,
    progress_callback: Callable[[float, str], None] | None = None,
) -> bool:
    """Merge audio and video, retrying once without re-encoding the video.

    Re-encoding (e.g. to H.264) is slow for long recordings; if it fails for
    any reason, copying the recorded video stream as-is takes seconds and
    still gives a playable file with sound.
    """
    logger = logging.getLogger(__name__)
    callback_logger = CallbackLogger(logger, log_callback)

    # Writing onto an input would fail, and cleaning up the failed output
    # would then delete the recording itself.
    if Path(output_path).resolve() in {Path(video_path).resolve(), Path(audio_path).resolve()}:
        callback_logger.error(f"✗ Output {output_path} is one of the inputs; not merging")
        return False

    def safe_progress(percentage: float, info: str) -> None:
        # A problem showing progress (e.g. the window was closed) must never
        # stop the merge itself.
        if progress_callback:
            try:
                progress_callback(percentage, info)
            except Exception as e:  # noqa: BLE001
                logger.debug(f"Progress update failed: {e}")

    kwargs = dict(
        audio_codec=audio_codec,
        audio_delay_ms=audio_delay_ms,
        audio_lead_s=audio_lead_s,
        log_callback=log_callback,
        progress_callback=safe_progress if progress_callback else None,
    )
    def attempt(codec: str) -> bool:
        if not _merge_once(video_path, audio_path, output_path, video_codec=codec, **kwargs):
            return False
        # ffmpeg can "succeed" with a file that only has sound (e.g. the
        # recorded video was empty). That's not a usable recording.
        if not _has_video(output_path):
            callback_logger.error("✗ Merged file has no video; treating as failed")
            Path(output_path).unlink(missing_ok=True)
            return False
        return True

    if attempt(video_codec):
        return True
    if video_codec == "copy":
        return False

    callback_logger.warning("Merge failed; retrying without re-encoding the video")
    safe_progress(0.0, "Retrying (fast mode)...")
    Path(output_path).unlink(missing_ok=True)
    return attempt("copy")


def _merge_once(
    video_path: str,
    audio_path: str,
    output_path: str,
    video_codec: str = "copy",
    audio_codec: str = "aac",
    audio_delay_ms: int = 0,
    audio_lead_s: float = 0.0,
    log_callback: Callable[[str], None] | None = None,
    progress_callback: Callable[[float, str], None] | None = None,
) -> bool:
    """Merge audio and video files using FFmpeg.

    audio_lead_s: how many seconds the audio recording started before the
    first video frame (measured). That much is cut from the start of the
    audio. audio_delay_ms is the user's extra adjustment on top: positive
    makes the sound later, negative makes it earlier.
    """

    logger = logging.getLogger(__name__)
    callback_logger = CallbackLogger(logger, log_callback)

    try:
        callback_logger.info("=== FFMPEG MERGE STARTED ===")
        callback_logger.info(f"Video input: {video_path}")
        callback_logger.info(f"Audio input: {audio_path}")
        callback_logger.info(f"Output path: {output_path}")

        # Validate input files exist
        if not Path(video_path).exists():
            raise VideoCaptureError(f"Video file not found: {video_path}")

        if not Path(audio_path).exists():
            raise VideoCaptureError(f"Audio file not found: {audio_path}")

        # Log file sizes
        video_size = Path(video_path).stat().st_size
        audio_size = Path(audio_path).stat().st_size
        callback_logger.info(f"Video file size: {video_size} bytes")
        callback_logger.info(f"Audio file size: {audio_size} bytes")

        # Ensure output directory exists
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)

        callback_logger.info("Starting FFmpeg merge process...")

        # Line the audio up with the video: shift it by the user's
        # adjustment minus how early the audio started.
        shift_ms = audio_delay_ms - audio_lead_s * 1000
        callback_logger.info(
            f"Audio started {audio_lead_s * 1000:.0f} ms before video; "
            f"shifting audio by {shift_ms:.0f} ms"
        )
        if shift_ms >= 1:
            audio_filter = f"[1:a]adelay={shift_ms:.0f}:all=1[aligned_audio]"
        elif shift_ms <= -1:
            audio_filter = (
                f"[1:a]atrim=start={-shift_ms / 1000:.3f},"
                "asetpts=PTS-STARTPTS[aligned_audio]"
            )
        else:
            audio_filter = "[1:a]anull[aligned_audio]"

        cmd = [
            "ffmpeg",
            "-y",
            # Only errors on stderr: progress comes through -progress, and a
            # steady stream of status lines into a pipe can fill it and stall
            # ffmpeg on long recordings.
            "-nostats",
            "-loglevel",
            "error",
            "-i",
            video_path,
            "-i",
            audio_path,
            "-filter_complex",
            audio_filter,
            "-map",
            "0:v",
            "-map",
            "[aligned_audio]",
            "-c:v",
            video_codec,
            *_encoder_options(video_codec),
            "-c:a",
            audio_codec,
            "-b:a",
            "128k",
        ]

        # The audio keeps recording briefly after the video stops; end the
        # file with the video instead of showing a frozen last frame.
        video_duration = _media_duration(video_path)
        if video_duration:
            cmd += ["-t", f"{video_duration:.3f}"]
        cmd.append(output_path)

        # Get video duration for progress calculation
        total_duration = None
        if progress_callback:
            try:
                # Get duration using ffprobe
                duration_cmd = [
                    "ffprobe",
                    "-v",
                    "quiet",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "csv=p=0",
                    video_path,
                ]
                duration_result = subprocess.run(
                    duration_cmd, capture_output=True, text=True, timeout=30
                )
                if duration_result.returncode == 0:
                    total_duration = float(duration_result.stdout.strip())
                    callback_logger.info(
                        f"Video duration: {total_duration:.2f} seconds"
                    )
            except (ValueError, subprocess.TimeoutExpired) as e:
                callback_logger.warning(f"Could not get video duration: {e}")

        # Run FFmpeg with progress monitoring
        if progress_callback:
            if total_duration:
                # Use progress format for real-time monitoring with longer timeout for big files
                cmd[1:1] = ["-progress", "pipe:1"]  # global option, goes first

                process = subprocess.Popen(
                    _low_priority(cmd),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    universal_newlines=True,
                )

                progress_callback(0.0, "Starting merge...")

                current_time = 0.0
                last_progress = 0.0
                last_output_time = time.time()

                # Monitor progress output with timeout detection
                try:
                    while True:
                        # Check if process is still running
                        if process.poll() is not None:
                            callback_logger.info("FFmpeg process has finished")
                            break

                        # Read with timeout to detect hanging
                        import select
                        import sys

                        if sys.platform != "win32":
                            # Use select on Unix-like systems
                            ready, _, _ = select.select([process.stdout], [], [], 1.0)
                            if ready:
                                output = process.stdout.readline()
                                if output:
                                    last_output_time = time.time()
                                    line = output.strip()
                                    callback_logger.debug(f"FFmpeg output: {line}")

                                    # Parse FFmpeg progress output
                                    if line.startswith("out_time_ms="):
                                        try:
                                            time_ms = int(line.split("=")[1])
                                            current_time = (
                                                time_ms / 1000000.0
                                            )  # Convert microseconds to seconds

                                            if total_duration > 0:
                                                progress_percent = min(
                                                    (current_time / total_duration)
                                                    * 100,
                                                    100.0,
                                                )
                                                # Only update if progress increased significantly (reduces UI updates)
                                                if (
                                                    progress_percent - last_progress
                                                    >= 1.0
                                                ):
                                                    progress_callback(
                                                        progress_percent,
                                                        f"Processing: {current_time:.1f}s / {total_duration:.1f}s",
                                                    )
                                                    callback_logger.info(
                                                        f"FFmpeg progress: {progress_percent:.1f}%"
                                                    )
                                                    last_progress = progress_percent
                                        except (ValueError, IndexError):
                                            continue
                                elif output == "":
                                    callback_logger.info("FFmpeg stdout closed")
                                    break
                            else:
                                # No output for 1 second, check timeout
                                if (
                                    time.time() - last_output_time > 60
                                ):  # 60 second timeout
                                    callback_logger.warning(
                                        "FFmpeg appears to be hanging (no output for 60s)"
                                    )
                                    callback_logger.info("Terminating FFmpeg process")
                                    process.terminate()
                                    time.sleep(2)
                                    if process.poll() is None:
                                        callback_logger.warning(
                                            "Force killing FFmpeg process"
                                        )
                                        process.kill()
                                    return False
                        else:
                            # Windows fallback - simpler approach
                            output = process.stdout.readline()
                            if output == "" and process.poll() is not None:
                                break
                            if output:
                                line = output.strip()
                                if line.startswith("out_time_ms="):
                                    try:
                                        time_ms = int(line.split("=")[1])
                                        current_time = time_ms / 1000000.0
                                        if total_duration > 0:
                                            progress_percent = min(
                                                (current_time / total_duration) * 100,
                                                100.0,
                                            )
                                            if progress_percent - last_progress >= 1.0:
                                                progress_callback(
                                                    progress_percent,
                                                    f"Processing: {current_time:.1f}s / {total_duration:.1f}s",
                                                )
                                                last_progress = progress_percent
                                    except (ValueError, IndexError):
                                        continue

                    # Wait for process completion
                    stderr_output = process.communicate()[1]
                    return_code = process.returncode
                    callback_logger.info(
                        f"FFmpeg finished with return code: {return_code}"
                    )

                except Exception as e:
                    callback_logger.error(f"Error monitoring FFmpeg progress: {e}")
                    try:
                        process.terminate()
                        time.sleep(2)
                        if process.poll() is None:
                            process.kill()
                    except Exception:
                        pass
                    return False
            else:
                # Show indeterminate progress when duration is unknown
                progress_callback(50.0, "Processing video... (duration unknown)")

                # Fallback to simple execution without detailed progress
                # Calculate timeout based on video duration (at least 10 minutes, max 2 hours)
                timeout_seconds = (
                    max(600, min(7200, total_duration * 3)) if total_duration else 3600
                )
                callback_logger.info(f"FFmpeg timeout set to {timeout_seconds} seconds")
                result = subprocess.run(
                    _low_priority(cmd),
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                )
                return_code = result.returncode
                stderr_output = result.stderr
        else:
            # Fallback to simple execution without progress
            # Use conservative timeout for long files
            result = subprocess.run(
                _low_priority(cmd),
                capture_output=True,
                text=True,
                timeout=7200,  # 2 hour timeout for very long recordings
            )
            return_code = result.returncode
            stderr_output = result.stderr

        if return_code == 0:
            # Check if output file was actually created and has reasonable size
            if Path(output_path).exists():
                output_size = Path(output_path).stat().st_size
                if progress_callback:
                    progress_callback(100.0, "Processing complete!")
                callback_logger.info(
                    f"✓ Successfully merged to: {output_path} ({output_size} bytes)"
                )
                callback_logger.info("=== FFMPEG MERGE COMPLETED SUCCESSFULLY ===")
                return True
            else:
                callback_logger.error(
                    "✗ FFmpeg completed but no output file was created"
                )
                callback_logger.error("=== FFMPEG MERGE FAILED - NO OUTPUT ===")
                return False
        else:
            callback_logger.error(f"✗ FFmpeg merge failed (code {return_code})")
            if stderr_output:
                callback_logger.error(f"FFmpeg stderr: {stderr_output}")
            callback_logger.error("=== FFMPEG MERGE FAILED ===")
            return False

    except subprocess.TimeoutExpired:
        callback_logger.error("Merge operation timed out")
        return False
    except Exception as e:
        callback_logger.error(f"Merge failed: {e}")
        return False


def cleanup_temp_files(
    files: list[str], log_callback: Callable[[str], None] | None = None
) -> int:
    """Clean up temporary files."""

    logger = logging.getLogger(__name__)
    callback_logger = CallbackLogger(logger, log_callback)

    cleaned_count = 0

    for file_path in files:
        if safe_remove_file(file_path, logger):
            cleaned_count += 1
        else:
            callback_logger.warning(f"Failed to remove temporary file: {file_path}")

    if cleaned_count > 0:
        callback_logger.info(f"Cleaned up {cleaned_count} temporary files")

    return cleaned_count
