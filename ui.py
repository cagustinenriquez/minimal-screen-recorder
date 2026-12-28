"""Enhanced UI for the screen recorder with better UX and controls."""

import os
import queue
import subprocess
import threading
import tkinter as tk
import urllib.parse
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from audio import (
    DESKTOP,
    SNAP_CONNECT_AUDIO_CMD,
    AudioCaptureError,
    SystemAudioCapture,
    list_microphones,
    snap_audio_record_missing,
)
from config import ConfigManager
from power import SNAP_CONNECT_SHUTDOWN_CMD, power_off, shutdown_permission_missing
from utils import (
    RecordingTimer,
    check_dependencies,
    get_incremental_filename,
    setup_logging,
    validate_fps,
)
from video import (
    ScreenRecorder,
    VideoCaptureError,
    cleanup_temp_files,
    merge_audio_video,
)


class RecordingPanel:
    """Recording status, shown inside the main window while recording.

    Hidden when idle: status and a running timer. Main thread only.
    """

    BG = "#262626"

    def __init__(self, parent, timer: RecordingTimer, on_resize=None):
        self.timer = timer
        self.on_resize = on_resize or (lambda: None)
        self.visible = False
        self._tick_id = None
        self.part = 1
        self.paused = False

        style = {"bg": self.BG, "fg": "#ffffff"}
        self.frame = tk.Frame(parent, bg=self.BG, padx=12, pady=8)
        self.status_label = tk.Label(self.frame, text="", font=("Arial", 12), **style)
        self.status_label.pack()
        self.time_label = tk.Label(
            self.frame, text="00:00:00", font=("Arial", 20, "bold"), **style
        )
        self.time_label.pack()
        self.info_label = tk.Label(
            self.frame, text="", font=("Arial", 9), wraplength=340, **style
        )
        self.info_label.pack()

    def _status_text(self) -> str:
        text = "⏸️ PAUSED" if self.paused else "🔴 RECORDING"
        return f"{text} · part {self.part}" if self.part > 1 else text

    def show_recording(self):
        """Show the panel with the timer starting from zero."""
        self.part, self.paused = 1, False
        self.time_label.config(text="00:00:00")
        self.status_label.config(text=self._status_text(), fg="#ffffff")
        self.info_label.config(text="", fg="#ffffff")
        if not self.visible:
            self.visible = True
            self.frame.grid()
            self.on_resize()
        self._tick()

    def show_capture_warning(self, text: str | None):
        """Show (or clear, with None) a warning that the screen isn't captured."""
        if text:
            self.status_label.config(text="⚠️ NO PICTURE", fg="#ff6b6b")
            self.info_label.config(text=text, fg="#ff6b6b")
        else:
            self.status_label.config(text=self._status_text(), fg="#ffffff")
            self.info_label.config(text="", fg="#ffffff")

    def show_still_hint(self, text: str | None):
        """Show (or clear, with None) a hint that the picture isn't changing.

        Only a hint, in the info line: the "NO PICTURE" warning wins.
        """
        if self.status_label.cget("text") == "⚠️ NO PICTURE":
            return
        self.info_label.config(text=text or "", fg="#fbbf24" if text else "#ffffff")

    def set_paused(self, paused: bool):
        """Update the status for pause/resume."""
        self.paused = paused
        self.status_label.config(text=self._status_text())

    def set_part(self, part: int):
        """Auto-cut: show which part is being recorded."""
        self.part = part
        if self.status_label.cget("text") != "⚠️ NO PICTURE":
            self.status_label.config(text=self._status_text())

    def hide(self):
        """Hide the panel (recording stopped or cancelled)."""
        self._stop_tick()
        if self.visible:
            self.visible = False
            self.frame.grid_remove()
            self.on_resize()

    def _tick(self):
        """Refresh the timer twice a second while shown."""
        self._tick_id = None
        if not self.visible:
            return
        try:
            if self.timer.is_running:  # stopped: keep showing the final time
                self.time_label.config(text=self.timer.get_formatted_elapsed())
            self._tick_id = self.frame.after(500, self._tick)
        except tk.TclError:
            pass  # the app is closing

    def _stop_tick(self):
        if self._tick_id is not None:
            try:
                self.frame.after_cancel(self._tick_id)
            except tk.TclError:
                pass
            self._tick_id = None


class SaveQueuePanel:
    """Progress of the recordings being saved, under the recording panel.

    Saving runs in the background, so this can show while a new recording
    is running. Hidden when nothing is waiting to be saved. Main thread only.
    """

    BG = "#262626"

    def __init__(self, parent, on_resize=None):
        self.on_resize = on_resize or (lambda: None)
        self.visible = False
        self.percentage = 0.0

        style = {"bg": self.BG, "fg": "#ffffff"}
        self.frame = tk.Frame(parent, bg=self.BG, padx=12, pady=6)
        self.label = tk.Label(self.frame, text="", font=("Arial", 10), anchor="w", **style)
        self.label.pack(fill=tk.X)
        self.progress_var = tk.DoubleVar()
        self.progress_bar = ttk.Progressbar(
            self.frame, variable=self.progress_var, maximum=100, length=300,
            mode="determinate",
        )
        self.progress_bar.pack(fill=tk.X, pady=(4, 0))

    def show_progress(self, unsaved: int, percentage: float | None = None):
        """Show the save in progress; unsaved counts it and the ones waiting."""
        if unsaved <= 0:
            self.percentage = 0.0
            if self.visible:
                self.visible = False
                self.frame.grid_remove()
                self.on_resize()
            return
        if percentage is not None:
            self.percentage = percentage
        self.progress_var.set(self.percentage)
        text = f"💾 Saving recording... {self.percentage:.0f}%"
        if unsaved > 1:
            text += f"   ·   {unsaved - 1} more waiting"
        self.label.config(text=text)
        if not self.visible:
            self.visible = True
            self.frame.grid()
            self.on_resize()


@dataclass
class SaveJob:
    """A stopped recording waiting to be saved: its own files and timing.

    Saving runs while a new recording may already be using the app's
    recorder and audio, so everything the save needs is copied here.
    """

    video_file: str
    audio_file: str | None
    audio_lead_s: float
    frames_recorded: int
    audio_wanted: bool
    # Set for parts of a cut recording (recording_7_part2.mp4) and for a
    # name the user chose; otherwise the next free name is picked when it's
    # saved, in output_directory
    final_output: str | None = None
    # Settings as they were at Start: changing them during a recording (or
    # while it waits to be saved) applies to the next recording, not this one
    # (None: the current settings)
    output_format: str | None = None
    output_directory: str | None = None
    # Runs on the save worker before saving (a part's sound is finished there)
    prepare: "Callable[[SaveJob], None] | None" = None


class SettingsWindow:
    """Settings configuration window."""

    def __init__(self, parent, config_manager: ConfigManager):
        self.parent = parent
        self.config_manager = config_manager
        self.config = config_manager.config

        self.window = tk.Toplevel(parent)
        self.window.title("Settings")
        self.window.geometry("500x600")
        self.window.configure(bg="#1e1e1e")
        self.window.resizable(False, False)

        # Make modal
        self.window.transient(parent)
        self.window.grab_set()

        self._setup_ui()
        self._load_current_settings()

    def _setup_ui(self):
        """Set up the settings window UI."""
        # Create notebook for tabs
        self.notebook = ttk.Notebook(self.window)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        # Video settings tab
        self.video_frame = tk.Frame(self.notebook, bg="#1e1e1e")
        self.notebook.add(self.video_frame, text="Video")
        self._setup_video_tab()

        # Audio settings tab
        self.audio_frame = tk.Frame(self.notebook, bg="#1e1e1e")
        self.notebook.add(self.audio_frame, text="Audio")
        self._setup_audio_tab()

        # General settings tab
        self.general_frame = tk.Frame(self.notebook, bg="#1e1e1e")
        self.notebook.add(self.general_frame, text="General")
        self._setup_general_tab()

        # Buttons
        self._setup_buttons()

    def _setup_video_tab(self):
        """Set up video settings tab."""
        style = {"bg": "#1e1e1e", "fg": "#ffffff"}
        entry_style = {"bg": "#2e2e2e", "fg": "#ffffff", "insertbackground": "white"}

        row = 0

        # Codec selection
        tk.Label(self.video_frame, text="Video Codec:", **style).grid(
            row=row, column=0, sticky="w", padx=5, pady=5
        )
        self.codec_var = tk.StringVar()
        codec_combo = ttk.Combobox(
            self.video_frame, textvariable=self.codec_var, state="readonly"
        )
        codec_combo["values"] = list(self.config_manager.get_video_codecs().keys())
        codec_combo.grid(row=row, column=1, sticky="w", padx=5, pady=5)
        row += 1

        # Quality setting
        tk.Label(self.video_frame, text="Quality (1-100):", **style).grid(
            row=row, column=0, sticky="w", padx=5, pady=5
        )
        self.quality_var = tk.StringVar()
        tk.Entry(self.video_frame, textvariable=self.quality_var, **entry_style).grid(
            row=row, column=1, sticky="w", padx=5, pady=5
        )
        row += 1

        # Output format
        tk.Label(self.video_frame, text="Output Format:", **style).grid(
            row=row, column=0, sticky="w", padx=5, pady=5
        )
        self.format_var = tk.StringVar()
        format_combo = ttk.Combobox(
            self.video_frame, textvariable=self.format_var, state="readonly"
        )
        format_combo["values"] = self.config_manager.get_output_formats()
        format_combo.grid(row=row, column=1, sticky="w", padx=5, pady=5)

    def _setup_audio_tab(self):
        """Set up audio settings tab."""
        style = {"bg": "#1e1e1e", "fg": "#ffffff"}
        entry_style = {"bg": "#2e2e2e", "fg": "#ffffff", "insertbackground": "white"}

        row = 0

        # Sample rate
        tk.Label(self.audio_frame, text="Sample Rate:", **style).grid(
            row=row, column=0, sticky="w", padx=5, pady=5
        )
        self.sample_rate_var = tk.StringVar()
        rate_combo = ttk.Combobox(
            self.audio_frame, textvariable=self.sample_rate_var, state="readonly"
        )
        rate_combo["values"] = ["22050", "44100", "48000", "96000"]
        rate_combo.grid(row=row, column=1, sticky="w", padx=5, pady=5)
        row += 1

        # Channels
        tk.Label(self.audio_frame, text="Channels:", **style).grid(
            row=row, column=0, sticky="w", padx=5, pady=5
        )
        self.channels_var = tk.StringVar()
        channels_combo = ttk.Combobox(
            self.audio_frame, textvariable=self.channels_var, state="readonly"
        )
        channels_combo["values"] = ["1 (Mono)", "2 (Stereo)"]
        channels_combo.grid(row=row, column=1, sticky="w", padx=5, pady=5)
        row += 1

        # Bitrate
        tk.Label(self.audio_frame, text="Bitrate:", **style).grid(
            row=row, column=0, sticky="w", padx=5, pady=5
        )
        self.bitrate_var = tk.StringVar()
        bitrate_combo = ttk.Combobox(
            self.audio_frame, textvariable=self.bitrate_var, state="readonly"
        )
        bitrate_combo["values"] = ["64k", "128k", "192k", "256k", "320k"]
        bitrate_combo.grid(row=row, column=1, sticky="w", padx=5, pady=5)
        row += 1

        # Audio delay compensation
        tk.Label(self.audio_frame, text="Audio Delay (ms):", **style).grid(
            row=row, column=0, sticky="w", padx=5, pady=5
        )
        self.audio_delay_var = tk.StringVar()
        delay_frame = tk.Frame(self.audio_frame, bg="#1e1e1e")
        delay_frame.grid(row=row, column=1, sticky="w", padx=5, pady=5)

        tk.Entry(
            delay_frame, textvariable=self.audio_delay_var, width=10, **entry_style
        ).pack(side=tk.LEFT)
        tk.Label(
            delay_frame,
            text="(+delay audio, -advance audio)",
            font=("Arial", 8),
            **style,
        ).pack(side=tk.LEFT, padx=(5, 0))

    def _setup_general_tab(self):
        """Set up general settings tab."""
        style = {"bg": "#1e1e1e", "fg": "#ffffff"}
        entry_style = {"bg": "#2e2e2e", "fg": "#ffffff", "insertbackground": "white"}

        row = 0

        # Output directory
        tk.Label(self.general_frame, text="Output Directory:", **style).grid(
            row=row, column=0, sticky="w", padx=5, pady=5
        )
        self.output_dir_var = tk.StringVar()
        dir_frame = tk.Frame(self.general_frame, bg="#1e1e1e")
        dir_frame.grid(row=row, column=1, sticky="w", padx=5, pady=5)

        tk.Entry(
            dir_frame, textvariable=self.output_dir_var, width=30, **entry_style
        ).pack(side=tk.LEFT)
        tk.Button(
            dir_frame,
            text="Browse",
            command=self._browse_directory,
            bg="#3a3a3a",
            fg="white",
        ).pack(side=tk.LEFT, padx=(5, 0))
        row += 1

        # Debug mode
        self.debug_var = tk.BooleanVar()
        tk.Checkbutton(
            self.general_frame, text="Debug Mode", variable=self.debug_var,
            selectcolor="#2e2e2e", **style,
        ).grid(row=row, column=0, columnspan=2, sticky="w", padx=5, pady=5)
        row += 1

        # Auto increment filename
        self.auto_increment_var = tk.BooleanVar()
        tk.Checkbutton(
            self.general_frame,
            text="Auto-increment filenames",
            variable=self.auto_increment_var,
            selectcolor="#2e2e2e",
            **style,
        ).grid(row=row, column=0, columnspan=2, sticky="w", padx=5, pady=5)
        row += 1

        # Save queue
        self.background_saving_var = tk.BooleanVar()
        tk.Checkbutton(
            self.general_frame,
            text="Save in the background (start a new recording\n"
            "while the last one is still being saved)",
            variable=self.background_saving_var,
            justify=tk.LEFT,
            selectcolor="#2e2e2e",
            **style,
        ).grid(row=row, column=0, columnspan=2, sticky="w", padx=5, pady=5)
        row += 1

        # Auto-cut
        split_frame = tk.Frame(self.general_frame, bg="#1e1e1e")
        split_frame.grid(row=row, column=0, columnspan=2, sticky="w", padx=5, pady=(5, 0))
        self.split_var = tk.BooleanVar()
        tk.Checkbutton(
            split_frame, text="Split recordings into parts of",
            variable=self.split_var, command=self._on_split_toggled,
            selectcolor="#2e2e2e", **style,
        ).pack(side=tk.LEFT)
        self.split_minutes_var = tk.StringVar()
        tk.Entry(
            split_frame, textvariable=self.split_minutes_var, width=4, **entry_style
        ).pack(side=tk.LEFT, padx=(2, 4))
        tk.Label(split_frame, text="minutes", **style).pack(side=tk.LEFT)
        row += 1

        suggest_frame = tk.Frame(self.general_frame, bg="#1e1e1e")
        suggest_frame.grid(row=row, column=0, columnspan=2, sticky="w", padx=25, pady=(0, 5))
        self.suggest_btn = tk.Button(
            suggest_frame, text="Suggest a length", command=self._suggest_split,
            bg="#3a3a3a", fg="white",
        )
        self.suggest_btn.pack(side=tk.LEFT)
        self.suggest_label = tk.Label(
            self.general_frame, text="Each part is saved while the next one "
            "records, so a long recording\nis ready soon after Stop.",
            justify=tk.LEFT, wraplength=360, font=("Arial", 9),
            bg="#1e1e1e", fg="#aaaaaa",
        )
        row += 1
        self.suggest_label.grid(row=row, column=0, columnspan=2, sticky="w", padx=25)

    def _setup_buttons(self):
        """Set up OK/Cancel buttons."""
        # Shows "Settings saved" or what's wrong, instead of a popup
        self.status_label = tk.Label(
            self.window, text="", bg="#1e1e1e", fg="#4ade80", font=("Arial", 9),
            wraplength=420, justify=tk.LEFT,
        )
        self.status_label.pack(pady=(8, 0))

        button_frame = tk.Frame(self.window, bg="#1e1e1e")
        button_frame.pack(pady=10)

        btn_style = {"bg": "#3a3a3a", "fg": "white", "activebackground": "#5a5a5a"}

        tk.Button(
            button_frame, text="OK", command=self._save_settings, **btn_style
        ).pack(side=tk.LEFT, padx=5)
        tk.Button(button_frame, text="Cancel", command=self._cancel, **btn_style).pack(
            side=tk.LEFT, padx=5
        )
        tk.Button(
            button_frame,
            text="Reset to Defaults",
            command=self._reset_defaults,
            **btn_style,
        ).pack(side=tk.LEFT, padx=5)

    def _load_current_settings(self):
        """Load current settings into UI."""
        self.codec_var.set(self.config.video_codec)
        self.quality_var.set(str(self.config.video_quality))
        self.format_var.set(self.config.output_format)
        self.sample_rate_var.set(str(self.config.audio_sample_rate))
        self.channels_var.set(
            f"{self.config.audio_channels} ({'Mono' if self.config.audio_channels == 1 else 'Stereo'})"
        )
        self.bitrate_var.set(self.config.audio_bitrate)
        self.audio_delay_var.set(str(self.config.audio_delay_ms))
        self.output_dir_var.set(self.config.output_directory)
        self.debug_var.set(self.config.debug_mode)
        self.auto_increment_var.set(self.config.auto_increment_filename)
        self.background_saving_var.set(self.config.background_saving)
        self.split_var.set(self.config.split_recordings)
        self.split_minutes_var.set(f"{self.config.split_minutes:g}")

    def _browse_directory(self):
        """Browse for output directory."""
        directory = filedialog.askdirectory(initialdir=self.output_dir_var.get())
        if directory:
            self.output_dir_var.set(directory)

    def _save_settings(self):
        """Save settings and close window."""
        try:
            # Update config
            self.config.video_codec = self.codec_var.get()
            self.config.video_quality = int(self.quality_var.get())
            self.config.output_format = self.format_var.get()
            self.config.audio_sample_rate = int(self.sample_rate_var.get())
            self.config.audio_channels = int(self.channels_var.get().split()[0])
            self.config.audio_bitrate = self.bitrate_var.get()
            self.config.audio_delay_ms = int(self.audio_delay_var.get())
            self.config.output_directory = self.output_dir_var.get()
            self.config.debug_mode = self.debug_var.get()
            self.config.auto_increment_filename = self.auto_increment_var.get()
            self.config.background_saving = self.background_saving_var.get()
            minutes = float(self.split_minutes_var.get())
            if not 1 <= minutes <= 240:
                self._show_status("Parts must be 1 to 240 minutes long.", error=True)
                return
            self.config.split_minutes = minutes
            self.config.split_recordings = self.split_var.get()

            # Validate and save
            issues = self.config_manager.validate_config()
            if issues:
                self._show_status("\n".join(issues), error=True)
                return

            if self.config_manager.save_config():
                self._show_status("✓ Settings saved")
                self.window.after(1000, self.window.destroy)
            else:
                self._show_status("Couldn't save settings.", error=True)

        except ValueError:
            self._show_status(
                "Quality and Audio Delay must be whole numbers (for example 95 or "
                "-100), and the part length a number of minutes.",
                error=True,
            )

    def _on_split_toggled(self):
        # Parts are saved while the next one records
        if self.split_var.get():
            self.background_saving_var.set(True)

    def _suggest_split(self):
        """Measure how fast this computer saves video and suggest a part length."""
        from video import measure_save_speed, suggest_split_minutes

        width = self.window.winfo_screenwidth()
        height = self.window.winfo_screenheight()
        fps = self.config.fps
        self.suggest_btn.config(state=tk.DISABLED)
        self.suggest_label.config(text="Measuring (a few seconds)...", fg="#aaaaaa")

        def show(minutes, text, error=False):
            try:
                self.suggest_btn.config(state=tk.NORMAL)
                self.suggest_label.config(text=text, fg="#f87171" if error else "#4ade80")
                if minutes:
                    self.split_minutes_var.set(str(minutes))
            except tk.TclError:
                pass  # settings closed meanwhile

        def work():
            try:
                minutes, text = suggest_split_minutes(
                    measure_save_speed(width, height, fps)
                )
                result = (minutes, text, minutes is None)
            except Exception as e:  # noqa: BLE001
                result = (None, f"Couldn't measure: {e}", True)
            try:
                self.window.after(0, show, *result)
            except (RuntimeError, tk.TclError):
                pass

        threading.Thread(target=work, daemon=True).start()

    def _show_status(self, text: str, error: bool = False):
        """Show a message under the settings (green for OK, red for errors)."""
        self.status_label.config(text=text, fg="#f87171" if error else "#4ade80")

    def _cancel(self):
        """Cancel settings changes."""
        self.window.destroy()

    def _reset_defaults(self):
        """Reset settings to defaults."""
        if messagebox.askyesno("Reset Settings", "Reset all settings to defaults?"):
            self.config_manager.reset_to_defaults()
            self._load_current_settings()


class RecorderApp:
    """Main application window with enhanced UI and functionality."""

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Advanced Screen + Audio Recorder")
        self.root.configure(bg="#1e1e1e")
        # Thread saving the last recording, and whether to quit when it's done
        self._saving_thread: threading.Thread | None = None
        # Stopped recordings are saved one at a time, in order, in the
        # background, so a new recording can start right away.
        self._save_queue: queue.Queue[SaveJob] = queue.Queue()
        self._save_lock = threading.Lock()
        self._saves_pending = 0  # queued + the one being saved
        self._start_blocked = False  # a recording is starting/running/stopping
        # Auto-cut: names in use by recordings not saved yet, and the current
        # recording's base name (".../recording_7"; parts are _part1, _part2...)
        self._reserved_names: set[str] = set()
        self._split_base: str | None = None
        # Save settings fixed at Start (see SaveJob)
        self._save_format: str = "mp4"
        self._save_dir: str = ""
        self._chosen_output: str | None = None
        self._part_audio: dict = {}
        self._temp_stem = ""
        self._audio_stem = ""
        self._save_worker: threading.Thread | None = None
        self._closing_after_save = False
        self._session = 0
        self._audio_wanted = False

        # Initialize components
        self.config_manager = ConfigManager()
        self.config = self.config_manager.load_config()

        # Set up logging
        self.logger = setup_logging(
            self.config.log_level,
            self.config.debug_mode,
            "recorder.log" if self.config.debug_mode else None,
        )

        # Check dependencies
        self._check_dependencies()

        # Initialize recording components
        self.recorder: ScreenRecorder | None = None
        self.audio_capture: SystemAudioCapture | None = None
        self.audio_proc: subprocess.Popen | None = None
        self.video_file: str | None = None
        self.audio_file: str | None = None
        self.final_file: str | None = None
        self.last_saved_recording: str | None = None
        self.recording_timer = RecordingTimer()

        # UI components
        self.app_checkboxes: dict[str, tk.BooleanVar] = {}
        self.log_text = tk.StringVar(value="Ready")

        # Available screens
        try:
            temp_recorder = ScreenRecorder(1)
            self.screens = temp_recorder.detect_screens()
        except VideoCaptureError as e:
            self.logger.error(f"Failed to detect screens: {e}")
            self.screens = []

        self.selected_screen_index = tk.IntVar(value=self.config.default_monitor)

        self._build_ui()
        self._setup_keyboard_shortcuts()

        # Size the window to its contents (a fixed size cut off the buttons)
        self._fit_window(restore_position=self.config.remember_window_position)

    def _fit_window(self, restore_position: bool = False):
        """Resize the window so every widget is fully visible."""
        self.root.update_idletasks()
        width = self.root.winfo_reqwidth()
        height = self.root.winfo_reqheight()
        self.root.minsize(width, height)
        if restore_position:
            self.root.geometry(
                f"{width}x{height}+{self.config.window_x}+{self.config.window_y}"
            )
        else:
            self.root.geometry(f"{width}x{height}")

    def _check_dependencies(self):
        """Check system dependencies."""
        deps = check_dependencies()
        missing = [dep for dep, available in deps.items() if not available]

        if missing:
            self.logger.warning(f"Missing dependencies: {', '.join(missing)}")
            messagebox.showwarning(
                "Missing Dependencies",
                f"Some features may not work properly.\nMissing: {', '.join(missing)}\n\n"
                "Please install the missing dependencies.",
            )

    def _build_ui(self):
        """Build the main UI."""
        # Configure grid weights for resizing
        self.root.grid_rowconfigure(0, weight=1)
        self.root.grid_columnconfigure(0, weight=1)

        # Main frame
        main_frame = tk.Frame(self.root, bg="#1e1e1e")
        main_frame.grid(row=0, column=0, sticky="nsew", padx=10, pady=10)

        # Styles
        label_style = {"bg": "#1e1e1e", "fg": "#ffffff"}
        entry_style = {"bg": "#2e2e2e", "fg": "#ffffff", "insertbackground": "white"}
        btn_style = {"bg": "#3a3a3a", "fg": "white", "activebackground": "#5a5a5a"}

        row = 0

        # FPS setting
        tk.Label(main_frame, text="FPS:", **label_style).grid(
            row=row, column=0, sticky="w", pady=5
        )
        self.fps_entry = tk.Entry(main_frame, width=10, **entry_style)
        self.fps_entry.insert(0, str(self.config.fps))
        self.fps_entry.grid(row=row, column=1, sticky="w", pady=5)
        row += 1

        # Screen selector
        if self.screens:
            tk.Label(main_frame, text="Screen:", **label_style).grid(
                row=row, column=0, sticky="w", pady=5
            )
            screen_options = [
                f"{s['name']}: {s['width']}x{s['height']}" for s in self.screens
            ]
            self.screen_combo = ttk.Combobox(
                main_frame, values=screen_options, state="readonly", width=30
            )
            if self.config.default_monitor <= len(self.screens):
                self.screen_combo.current(self.config.default_monitor - 1)
            else:
                self.screen_combo.current(0)
            self.screen_combo.bind("<<ComboboxSelected>>", self._on_screen_selected)
            self.screen_combo.grid(row=row, column=1, columnspan=2, sticky="w", pady=5)
            row += 1

        # Audio apps section with hide/show button
        audio_header_frame = tk.Frame(main_frame, bg="#1e1e1e")
        audio_header_frame.grid(
            row=row, column=0, columnspan=3, sticky="w", pady=(15, 5)
        )

        tk.Label(audio_header_frame, text="Audio Sources:", **label_style).pack(
            side=tk.LEFT
        )

        # Hide/Show sources button
        self.sources_visible = tk.BooleanVar(value=False)
        self.toggle_sources_btn = tk.Button(
            audio_header_frame,
            text="Show Sources",
            command=self._toggle_sources_visibility,
            **btn_style,
            font=("Arial", 8),
        )
        self.toggle_sources_btn.pack(side=tk.LEFT, padx=(10, 0))
        row += 1

        # Microphone: on/off and which input
        mic_frame = tk.Frame(main_frame, bg="#1e1e1e")
        mic_frame.grid(row=row, column=0, columnspan=3, sticky="w", pady=(0, 5))
        self.mic_var = tk.BooleanVar(value=self.config.record_microphone)
        self.mic_check = tk.Checkbutton(
            mic_frame,
            text="🎤 Record my microphone:",
            variable=self.mic_var,
            command=self._on_mic_toggled,
            bg="#1e1e1e",
            fg="#cccccc",
            selectcolor="#2e2e2e",
            activebackground="#333333",
            disabledforeground="#777777",
        )
        self.mic_check.pack(side=tk.LEFT)
        self.mic_combo = ttk.Combobox(
            mic_frame, state="readonly", width=30,
            postcommand=self._refresh_microphones,
        )
        self.mic_combo.pack(side=tk.LEFT, padx=(5, 0))
        self.mic_combo.bind("<<ComboboxSelected>>", self._on_mic_selected)
        self._refresh_microphones()
        row += 1

        # Audio apps checkboxes, in a scrollable box
        self.sources_box = tk.Frame(main_frame, bg="#1e1e1e")
        self.sources_box.grid(row=row, column=0, columnspan=3, sticky="ew", pady=5)
        self.sources_canvas = tk.Canvas(
            self.sources_box, bg="#1e1e1e", highlightthickness=0, bd=0
        )
        sources_scrollbar = ttk.Scrollbar(
            self.sources_box, orient=tk.VERTICAL, command=self.sources_canvas.yview
        )
        self.sources_canvas.configure(yscrollcommand=sources_scrollbar.set)
        self.sources_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sources_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self.apps_frame = tk.Frame(self.sources_canvas, bg="#1e1e1e")
        self.sources_canvas.create_window((0, 0), window=self.apps_frame, anchor="nw")
        self.apps_frame.bind(
            "<Configure>",
            lambda e: self.sources_canvas.configure(
                scrollregion=self.sources_canvas.bbox("all")
            ),
        )

        # All desktop sound instead of chosen apps
        self.desktop_var = tk.BooleanVar(value=DESKTOP in self.config.selected_apps)
        tk.Checkbutton(
            self.apps_frame,
            text="🔊 Desktop (all sound)",
            variable=self.desktop_var,
            command=self._on_desktop_toggled,
            bg="#1e1e1e",
            fg="#ffffff",
            selectcolor="#2e2e2e",
            activebackground="#333333",
        ).grid(row=0, column=0, columnspan=3, sticky="w", padx=5)
        self.app_checkboxes[DESKTOP] = self.desktop_var
        self._app_checks: list[tk.Checkbutton] = []

        available_apps = self.config_manager.get_available_apps()
        for idx, app in enumerate(available_apps):
            var = tk.BooleanVar(value=app in self.config.selected_apps)
            chk = tk.Checkbutton(
                self.apps_frame,
                text=app,
                variable=var,
                bg="#1e1e1e",
                fg="#cccccc",
                selectcolor="#2e2e2e",
                activebackground="#333333",
            )
            chk.grid(row=1 + idx // 3, column=idx % 3, sticky="w", padx=5)
            self.app_checkboxes[app] = var
            self._app_checks.append(chk)
        self._on_desktop_toggled()

        # Show about 5 rows at a time; scroll for the rest
        self.apps_frame.update_idletasks()
        row_height = max(chk.winfo_reqheight(), 1) if available_apps else 24
        self.sources_canvas.configure(
            width=self.apps_frame.winfo_reqwidth(),
            height=min(self.apps_frame.winfo_reqheight(), row_height * 5),
        )
        self._bind_mousewheel(self.sources_box)

        # Hide sources by default
        self.sources_box.grid_remove()
        row += 1

        # Status and progress
        self.status_label = tk.Label(
            main_frame, textvariable=self.log_text, **label_style
        )
        self.status_label.grid(row=row, column=0, columnspan=3, sticky="w", pady=15)
        row += 1

        # Recording/saving status (timer, progress), shown only when in use
        self.recording_panel = RecordingPanel(
            main_frame, self.recording_timer, on_resize=self._refit_window
        )
        self.recording_panel.frame.grid(
            row=row, column=0, columnspan=3, sticky="ew", pady=(0, 10)
        )
        self.recording_panel.frame.grid_remove()
        row += 1

        self.save_panel = SaveQueuePanel(main_frame, on_resize=self._refit_window)
        self.save_panel.frame.grid(
            row=row, column=0, columnspan=3, sticky="ew", pady=(0, 10)
        )
        self.save_panel.frame.grid_remove()
        row += 1

        # Countdown before shutting down, with a way out
        self.shutdown_frame = tk.Frame(main_frame, bg="#3a2a10", padx=12, pady=6)
        self.shutdown_label = tk.Label(
            self.shutdown_frame, text="", font=("Arial", 11, "bold"),
            bg="#3a2a10", fg="#fbbf24",
        )
        self.shutdown_label.pack(side=tk.LEFT)
        tk.Button(
            self.shutdown_frame, text="Cancel", command=self._cancel_shutdown,
            bg="#3a3a3a", fg="white", activebackground="#5a5a5a",
        ).pack(side=tk.RIGHT)
        self.shutdown_frame.grid(row=row, column=0, columnspan=3, sticky="ew", pady=(0, 10))
        self.shutdown_frame.grid_remove()
        row += 1

        # Control buttons: recording controls on one row, the rest below
        buttons_frame = tk.Frame(main_frame, bg="#1e1e1e")
        buttons_frame.grid(row=row, column=0, columnspan=3, pady=(10, 5))
        row += 1
        extra_buttons_frame = tk.Frame(main_frame, bg="#1e1e1e")
        extra_buttons_frame.grid(row=row, column=0, columnspan=3, pady=(0, 10))

        self.start_btn = tk.Button(
            buttons_frame,
            text="🎬 Start Recording",
            command=self.start_recording,
            **btn_style,
        )
        self.start_btn.pack(side=tk.LEFT, padx=5)

        self.pause_btn = tk.Button(
            buttons_frame,
            text="⏸️ Pause",
            command=self.pause_recording,
            **btn_style,
            state=tk.DISABLED,
        )
        self.pause_btn.pack(side=tk.LEFT, padx=5)

        self.stop_btn = tk.Button(
            buttons_frame,
            text="⏹️ Stop Recording",
            command=self.stop_recording,
            **btn_style,
            state=tk.DISABLED,
        )
        self.stop_btn.pack(side=tk.LEFT, padx=5)

        self.cancel_btn = tk.Button(
            buttons_frame,
            text="❌ Cancel",
            command=self.cancel_recording,
            **btn_style,
            state=tk.DISABLED,
        )
        self.cancel_btn.pack(side=tk.LEFT, padx=5)

        self.settings_btn = tk.Button(
            extra_buttons_frame,
            text="⚙️ Settings",
            command=self.open_settings,
            **btn_style,
        )
        self.settings_btn.pack(side=tk.LEFT, padx=5)

        self.open_file_btn = tk.Button(
            extra_buttons_frame,
            text="📂 Open Recording",
            command=self.open_last_recording,
            **btn_style,
            state=tk.DISABLED,
        )
        self.open_file_btn.pack(side=tk.LEFT, padx=5)

        row += 1
        # Off every time the app starts: never a surprise shutdown
        self.shutdown_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            main_frame,
            text="⏻ Shut down the computer when saving is done",
            variable=self.shutdown_var,
            command=self._on_shutdown_toggled,
            bg="#1e1e1e", fg="#ffffff", selectcolor="#2e2e2e",
            activebackground="#333333",
        ).grid(row=row, column=0, columnspan=3, sticky="w")
        self._shutdown_saved = 0  # recordings saved since it was ticked
        self._shutdown_failed = False
        self._shutdown_left: int | None = None  # countdown seconds, None: none
        row += 1

        # Keyboard shortcuts help
        help_text = "Shortcuts: F1=Start/Stop, F2=Pause, F3=Settings, F4=Open Recording, F5=Cancel, Esc=Stop"
        buttons_frame.update_idletasks()
        tk.Label(
            main_frame,
            text=help_text,
            **label_style,
            font=("Arial", 8),
            justify=tk.LEFT,
            wraplength=max(buttons_frame.winfo_reqwidth(), 300),
        ).grid(
            row=row, column=0, columnspan=3, sticky="w", pady=(20, 0)
        )
        row += 1

        # Footer: version and ways to reach the developer
        footer = tk.Frame(main_frame, bg="#1e1e1e")
        footer.grid(row=row, column=0, columnspan=3, sticky="w", pady=(8, 0))
        footer_font = ("Arial", 8)
        tk.Label(
            footer, text=f"screenrec-lite {app_version()}", **label_style,
            font=footer_font,
        ).pack(side=tk.LEFT)
        for text, url in (
            ("Report a problem", issue_url()),
            ("www.agustinenriquez.dev", WEBSITE_URL),
        ):
            tk.Label(footer, text="·", **label_style, font=footer_font).pack(
                side=tk.LEFT, padx=4
            )
            link = tk.Label(
                footer, text=text, bg="#1e1e1e", fg="#6cb6ff",
                cursor="hand2", font=footer_font + ("underline",),
            )
            link.pack(side=tk.LEFT)
            link.bind("<Button-1>", lambda e, u=url: open_url(u))

    def _setup_keyboard_shortcuts(self):
        """Set up keyboard shortcuts."""
        self.root.bind("<F1>", lambda e: self.toggle_recording())
        self.root.bind("<F2>", lambda e: self.pause_recording())
        self.root.bind("<F3>", lambda e: self.open_settings())
        self.root.bind("<F4>", lambda e: self.open_last_recording())
        self.root.bind("<F5>", lambda e: self.cancel_recording())
        self.root.bind("<Escape>", lambda e: self.stop_recording())

        # Make sure window can receive focus
        self.root.focus_set()

    def _on_screen_selected(self, event=None):
        """Handle screen selection."""
        if hasattr(self, "screen_combo"):
            self.selected_screen_index.set(self.screen_combo.current() + 1)

    def _on_mic_toggled(self):
        """Remember the microphone choice."""
        self.config.record_microphone = self.mic_var.get()
        self.config_manager.save_config()

    def _refresh_microphones(self):
        """Fill the microphone list (runs each time it's opened, so a USB
        mic plugged in later shows up)."""
        self._mics = [("", "Default input")] + list_microphones()
        labels = [desc for _, desc in self._mics]
        chosen = self.config.microphone
        if chosen and chosen not in [name for name, _ in self._mics]:
            # Remembered mic is unplugged right now: keep it, marked
            self._mics.append((chosen, f"{chosen} (not connected)"))
            labels.append(self._mics[-1][1])
        self.mic_combo["values"] = labels
        names = [name for name, _ in self._mics]
        self.mic_combo.current(names.index(chosen) if chosen in names else 0)

    def _on_mic_selected(self, _event=None):
        index = self.mic_combo.current()
        if 0 <= index < len(self._mics):
            self.config.microphone = self._mics[index][0]
            self.config_manager.save_config()

    def _toggle_sources_visibility(self):
        """Toggle the visibility of audio sources checkboxes."""
        if self.sources_visible.get():
            # Hide sources
            self.sources_box.grid_remove()
            self.sources_visible.set(False)
            self.toggle_sources_btn.config(text="Show Sources")
        else:
            # Show sources
            self.sources_box.grid()
            self.sources_visible.set(True)
            self.toggle_sources_btn.config(text="Hide Sources")
        self._refit_window()

    def _set_on_top(self, on_top: bool):
        """Keep the main window above other windows (while recording/saving)."""
        try:
            self.root.attributes("-topmost", on_top)
        except tk.TclError:
            pass

    def _message(self, show, title: str, text: str):
        """Show a message box (main thread); not on top, so it can't hide behind."""
        self._set_on_top(False)
        show(title, text)
        if self.recorder and self.recorder.recording:
            self._set_on_top(True)  # a save finished during a new recording

    def _refit_window(self):
        """Grow or shrink the window to fit, keeping it where it is."""
        self.root.update_idletasks()
        x, y = self.root.winfo_x(), self.root.winfo_y()
        self._fit_window()
        self.root.geometry(f"+{x}+{y}")

    def _on_desktop_toggled(self):
        """Desktop sound includes every app: the single apps don't apply."""
        state = tk.DISABLED if self.desktop_var.get() else tk.NORMAL
        for chk in self._app_checks:
            chk.config(state=state)

    def _bind_mousewheel(self, widget):
        """Scroll the sources list with the mouse wheel while hovering it."""

        def on_wheel(event):
            if event.num == 4 or getattr(event, "delta", 0) > 0:
                self.sources_canvas.yview_scroll(-1, "units")
            elif event.num == 5 or getattr(event, "delta", 0) < 0:
                self.sources_canvas.yview_scroll(1, "units")
            return "break"

        def enable(_event):
            self.root.bind_all("<MouseWheel>", on_wheel)
            self.root.bind_all("<Button-4>", on_wheel)
            self.root.bind_all("<Button-5>", on_wheel)

        def disable(_event):
            self.root.unbind_all("<MouseWheel>")
            self.root.unbind_all("<Button-4>")
            self.root.unbind_all("<Button-5>")

        widget.bind("<Enter>", enable)
        widget.bind("<Leave>", disable)

    def _log(self, msg: str):
        """Log a message and show it in the windows.

        Called from the recording, audio and merge threads too: the Tk updates
        always run on the main thread, and a problem showing the message must
        never reach the caller (it used to stop the screen capture).
        """
        self.logger.info(msg)
        if threading.current_thread() is threading.main_thread():
            self._show_log(msg)
            return
        try:
            self.root.after(0, self._show_log, msg)
        except (RuntimeError, tk.TclError):
            pass  # the main window is closing

    def _show_log(self, msg: str):
        """Show a log message in the status line (main thread)."""
        try:
            self.log_text.set(msg)
        except tk.TclError:
            pass

    def toggle_recording(self):
        """Toggle recording state."""
        if not self.recorder or not self.recorder.recording:
            self.start_recording()
        else:
            self.stop_recording()

    def pause_recording(self):
        """Pause/resume recording."""
        if self.recorder and self.recorder.recording:
            self.recorder.pause_recording()

            # Pause/resume audio recording as well
            if self.audio_capture:
                try:
                    self.audio_capture.pause_recording()
                except AudioCaptureError as e:
                    self.logger.warning(f"Audio pause/resume failed: {e}")

            # The on-screen timer skips paused time, like the recording does
            if self.recorder.paused:
                self.recording_timer.pause()
            else:
                self.recording_timer.resume()

            # Update UI
            if self.recorder.paused:
                self.pause_btn.config(text="▶️ Resume")
                self._log("Recording paused")
            else:
                self.pause_btn.config(text="⏸️ Pause")
                self._log("Recording resumed")

            self.recording_panel.set_paused(self.recorder.paused)

    def start_recording(self):
        """Start recording with enhanced error handling."""
        # F1 calls this too: respect a disabled Start (recording, stopping,
        # or waiting for a save with background saving off)
        if self.start_btn.cget("state") == tk.DISABLED:
            return
        if self._shutdown_left is not None:
            # Recording again: stop the countdown, shut down after this one
            self._shutdown_left = None
            self._shutdown_saved = 0
            self.shutdown_frame.grid_remove()
            self._refit_window()
            self._log("Shutdown postponed until this recording is saved")
        try:
            self._log("=== START RECORDING CALLED ===")
            # Each recording gets a number. Delayed backup cleanups from an
            # earlier recording check it, so they can't tear down this one.
            self._session += 1
            self._audio_wanted = False

            # Check if already recording
            if self.recorder and self.recorder.recording:
                self._log("Already recording - ignoring start request")
                return

            self.audio_start_time = None

            # Validate FPS
            valid, fps = validate_fps(self.fps_entry.get())
            if not valid:
                messagebox.showerror(
                    "Invalid FPS", "Please enter a valid FPS value (1-120)."
                )
                return

            # Get selected apps
            selected_apps = (
                [DESKTOP] if self.desktop_var.get() else
                [app for app, var in self.app_checkboxes.items() if var.get()]
            )
            record_mic = self.mic_var.get()
            if not selected_apps and not record_mic:
                if not messagebox.askyesno(
                    "No Audio Sources",
                    "No audio sources selected. Continue with video only?",
                ):
                    return

            # In the snap, audio capture needs a permission the user may not
            # have granted yet; without it recordings would be silent.
            if (selected_apps or record_mic) and snap_audio_record_missing():
                if self._ask_audio_permission() != "video":
                    return
                selected_apps = []
                record_mic = False

            # Initialize recorder
            self.recorder = ScreenRecorder(
                fps,
                monitor_index=self.selected_screen_index.get(),
                codec=self.config.video_codec,
                quality=self.config.video_quality,
                log_callback=self._log,
            )

            # Initialize audio capture if apps or the microphone are selected
            if selected_apps or record_mic:
                self.audio_capture = SystemAudioCapture(
                    selected_apps,
                    sample_rate=self.config.audio_sample_rate,
                    channels=self.config.audio_channels,
                    log_callback=self._log,
                    record_microphone=record_mic,
                    microphone=self.config.microphone,
                )

                self._audio_wanted = True
                if not self.audio_capture.setup():
                    messagebox.showerror(
                        "Audio Setup Failed",
                        "Failed to set up audio capture. Continue with video only?",
                    )
                    if not messagebox.askyesno(
                        "Continue?", "Record video without audio?"
                    ):
                        return
                    self.audio_capture = None
                    self._audio_wanted = False

            # Generate output filename. Format and folder are fixed now: a
            # change in Settings during this recording is for the next one.
            self._save_format = self.config.output_format
            self._save_dir = self.config.output_directory
            self._chosen_output = None
            if self.config.auto_increment_filename:
                base_name = Path(self.config.output_directory) / "recording"
                import time

                # Unique per recording: a new recording must never overwrite
                # the video of one that is still being saved.
                temp_video = f"{base_name}_temp_{int(time.time())}_{self._session}.avi"

                # Next to the temp video, not in whatever folder the app started in
                self.audio_file = str(
                    Path(temp_video).parent
                    / f"temp_audio_{int(time.time())}_{self._session}.wav"
                )
            else:
                temp_video = filedialog.asksaveasfilename(
                    defaultextension=f".{self.config.output_format}",
                    filetypes=[
                        (
                            f"{self.config.output_format.upper()} files",
                            f"*.{self.config.output_format}",
                        )
                    ],
                )
                if not temp_video:
                    return
                import time

                chosen = Path(temp_video)
                if chosen.suffix.lower() != f".{self._save_format}":
                    chosen = chosen.with_name(chosen.name + f".{self._save_format}")
                self._chosen_output = str(chosen)
                # Never the chosen name itself: the temp files must not be
                # mistaken for (or overwritten by) the saved recording.
                temp_video = str(
                    chosen.with_suffix("")
                ) + f"_temp_{int(time.time())}_{self._session}.avi"
                # Generate unique audio filename for each recording

                # Next to the temp video, not in whatever folder the app started in
                self.audio_file = str(
                    Path(temp_video).parent
                    / f"temp_audio_{int(time.time())}_{self._session}.wav"
                )

            # Auto-cut: the parts are <base>_part1, _part2... The base is
            # chosen now, so parts saved while recording share one number.
            self._split_base = None
            if self.config.split_recordings:
                ext = f".{self._save_format}"
                if self._chosen_output is None:
                    name = get_incremental_filename(
                        base_name=str(Path(self._save_dir) / "recording"),
                        extension=ext, reserved=self._reserved_names,
                    )
                    self._split_base = name.removesuffix(ext)
                    self._reserved_names.add(self._split_base)
                else:
                    self._split_base = str(Path(self._chosen_output).with_suffix(""))
                self._temp_stem = temp_video.removesuffix(".avi")
                self._audio_stem = (self.audio_file or "").removesuffix(".wav")
                self.recorder.split_every_frames = max(
                    1, round(self.config.split_minutes * 60 * fps)
                )
                self.recorder.on_split = self._on_split
                self.recorder.on_part_done = self._on_part_done
                self._part_audio = {}
                self._log(f"Recording in parts of {self.config.split_minutes:g} min")

            # Open the screen capture before starting audio, so the time the
            # user spends in the "Share screen" dialog doesn't put audio ahead.
            self._block_start()
            self._log("Preparing screen capture...")
            self._capture_result = None

            def _open_capture():
                try:
                    self.recorder.open_capture()
                    self._capture_result = "ok"
                except Exception as e:
                    self._capture_result = e

            threading.Thread(target=_open_capture, daemon=True).start()
            self._wait_for_capture(temp_video)

        except (VideoCaptureError, AudioCaptureError) as e:
            messagebox.showerror("Recording Error", str(e))
            self._cleanup_recording()
        except Exception as e:
            self.logger.error(f"Unexpected error starting recording: {e}")
            messagebox.showerror("Error", f"Failed to start recording: {e}")
            self._cleanup_recording()

    def _ask_audio_permission(self) -> str:
        """Explain how to allow audio recording. Returns "video" or "cancel"."""
        bg, fg = "#1e1e1e", "#ffffff"
        btn = {"bg": "#3a3a3a", "fg": "white", "activebackground": "#5a5a5a"}
        dialog = tk.Toplevel(self.root, bg=bg, padx=16, pady=14)
        dialog.title("Audio recording is turned off")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        choice = {"value": "cancel"}

        tk.Label(
            dialog,
            text="Audio recording is turned off for this app",
            bg=bg,
            fg=fg,
            font=("Arial", 11, "bold"),
        ).pack(anchor="w")
        tk.Label(
            dialog,
            text=(
                "To record sound, run this once in a terminal,\n"
                "then restart the app:"
            ),
            bg=bg,
            fg="#cccccc",
            justify=tk.LEFT,
        ).pack(anchor="w", pady=(6, 6))

        cmd_var = tk.StringVar(value=SNAP_CONNECT_AUDIO_CMD)
        entry = tk.Entry(
            dialog,
            textvariable=cmd_var,
            state="readonly",
            readonlybackground="#2e2e2e",
            fg=fg,
            width=len(SNAP_CONNECT_AUDIO_CMD) + 2,
            relief=tk.FLAT,
        )
        entry.pack(fill=tk.X, ipady=4)

        buttons = tk.Frame(dialog, bg=bg)
        buttons.pack(fill=tk.X, pady=(12, 0))

        def copy_command():
            self.root.clipboard_clear()
            self.root.clipboard_append(SNAP_CONNECT_AUDIO_CMD)
            copy_btn.config(text="Copied")

        def finish(value: str):
            choice["value"] = value
            dialog.destroy()

        copy_btn = tk.Button(buttons, text="Copy command", command=copy_command, **btn)
        copy_btn.pack(side=tk.LEFT)
        tk.Button(
            buttons, text="Cancel", command=lambda: finish("cancel"), **btn
        ).pack(side=tk.RIGHT)
        tk.Button(
            buttons,
            text="Record video only",
            command=lambda: finish("video"),
            **btn,
        ).pack(side=tk.RIGHT, padx=(0, 6))

        dialog.protocol("WM_DELETE_WINDOW", lambda: finish("cancel"))
        dialog.update_idletasks()
        x = self.root.winfo_rootx() + 40
        y = self.root.winfo_rooty() + 40
        dialog.geometry(f"+{x}+{y}")
        dialog.grab_set()
        self.root.wait_window(dialog)
        return choice["value"]

    def _wait_for_capture(self, temp_video: str):
        """Poll until the capture is open, then start recording."""
        result = self._capture_result
        if result is None:
            self.root.after(100, self._wait_for_capture, temp_video)
            return
        if result != "ok":
            self._log(f"Could not start screen capture: {result}")
            messagebox.showerror("Screen Capture", str(result))
            self._cleanup_recording()
            return
        try:
            self._begin_recording(temp_video)
        except (VideoCaptureError, AudioCaptureError) as e:
            messagebox.showerror("Recording Error", str(e))
            self._cleanup_recording()
        except Exception as e:
            self.logger.error(f"Unexpected error starting recording: {e}")
            messagebox.showerror("Error", f"Failed to start recording: {e}")
            self._cleanup_recording()

    def _begin_recording(self, temp_video: str):
        """Start audio and video once the screen capture is ready."""
        # Start audio recording first (it takes longer to initialize)
        if self.audio_capture:
            self.audio_proc = self.audio_capture.start_recording(self.audio_file)
            # Small delay to let audio recording stabilize
            import time

            time.sleep(0.1)

        # Start video recording
        self.video_file = self.recorder.start_recording(temp_video)

        # Update UI
        self._block_start()
        # Mic changes can't apply mid-recording; lock them until it ends
        self.mic_check.config(state=tk.DISABLED)
        self.mic_combo.config(state=tk.DISABLED)
        self.pause_btn.config(state=tk.NORMAL, text="⏸️ Pause")
        self.stop_btn.config(state=tk.NORMAL)
        self.cancel_btn.config(state=tk.NORMAL)

        # Start the timer and show it in the main window, kept on top of
        # other windows until the recording is saved
        self.recording_timer.start()
        self.recording_panel.show_recording()
        self._set_on_top(True)

        self._log("Recording started...")
        self._watch_frames = -1
        self._watch_since = None
        self._capture_warned = False
        self._still_hinted = False
        self.root.after(2000, self._watch_capture)

    # Seconds without a new video frame before warning the user
    CAPTURE_STALL_SECONDS = 6
    # Seconds of the same picture, while the apps play sound, before the hint
    STILL_PICTURE_SECONDS = 15
    STILL_PICTURE_HINT = (
        "The picture hasn't changed for a while, but sound is playing. "
        "Recording a video in Chrome? Turn off \"Use graphics acceleration "
        "when available\" in chrome://settings/system."
    )

    def _watch_capture(self):
        """Warn during the recording if the screen stops being captured.

        Without this, a stuck capture was only noticed after stopping (an
        18-minute recording came out with sound and no picture).
        """
        import time

        rec = self.recorder
        panel = self.recording_panel
        if not rec or not rec.recording or not panel.visible:
            return
        now = time.monotonic()
        frames = rec.frames_recorded
        if rec.paused or frames != self._watch_frames:
            self._watch_frames = frames
            self._watch_since = now
            if self._capture_warned and not rec.paused:
                self._capture_warned = False
                self._log("Screen capture is working again")
                panel.show_capture_warning(None)
        elif (
            not self._capture_warned
            and now - self._watch_since >= self.CAPTURE_STALL_SECONDS
        ):
            self._capture_warned = True
            reason = rec.capture_error or "no new frames"
            self._log(f"WARNING: screen isn't being captured ({reason})")
            panel.show_capture_warning(
                "The screen isn't being recorded. "
                "Stop and start a new recording."
            )
        self._watch_still_picture(rec, panel)
        self.root.after(2000, self._watch_capture)

    def _watch_still_picture(self, rec, panel):
        """Hint when the picture stays the same while the apps play sound.

        GNOME's screen share can send no new pictures of a video playing in
        Chrome (graphics acceleration on): the recording looks frozen.
        """
        still = rec.still_for() >= self.STILL_PICTURE_SECONDS
        sound = bool(self.audio_capture and self.audio_capture.app_sound_playing())
        if still and sound and not self._still_hinted and not self._capture_warned:
            self._still_hinted = True
            self._log(f"WARNING: picture unchanged for {rec.still_for():.0f} s "
                      "while sound is playing")
            panel.show_still_hint(self.STILL_PICTURE_HINT)
        elif self._still_hinted and not still:
            self._still_hinted = False
            self._log("Picture is changing again")
            panel.show_still_hint(None)

    def stop_recording(self):
        """Stop recording with proper cleanup."""
        if not self.recorder or not self.recorder.recording:
            return

        self._log("Stopping recording...")

        # Update UI immediately to show responsiveness
        self._block_start()
        self.stop_btn.config(state=tk.DISABLED, text="Stopping...")
        self.cancel_btn.config(state=tk.DISABLED)
        self.root.update_idletasks()

        def _stop_recording_thread():
            """Handle the actual stopping in a separate thread to keep UI responsive."""
            try:
                self._log("=== UI STOP RECORDING THREAD STARTED ===")
                # Stop timer first
                self.recording_timer.stop()
                self._log("Recording timer stopped")

                # Stop video recording first and wait for it to complete
                self._log("Stopping video recording...")
                video_output = None
                if self.recorder:
                    video_output = self.recorder.stop_recording()
                    self._log(f"Video recording stop returned: {video_output}")
                else:
                    self._log("No recorder object found")

                # Give the video writer a moment to finalize the file
                import time

                self._log("Waiting 1 second for video file finalization...")
                time.sleep(1.0)

                # Stop audio recording
                self._log("Stopping audio recording...")
                if self.audio_capture:
                    self.audio_capture.stop_recording()
                    time.sleep(0.5)  # Allow audio to finish writing
                    self.audio_start_time = self.audio_capture.start_time
                    self._log("Audio stopped, now cleaning up...")
                    self.audio_capture.cleanup()
                    self.audio_capture = None
                    self._log("Audio recording stopped and cleaned up")
                else:
                    self._log("No audio capture to stop")

                if self.audio_proc:
                    self.audio_proc = None
                    self._log("Audio process reference cleared")

                # Verify files exist before processing
                self._log("=== FILE VERIFICATION ===")
                if video_output and Path(video_output).exists():
                    video_size = Path(video_output).stat().st_size
                    self._log(
                        f"✓ Video file exists: {video_output} ({video_size} bytes)"
                    )
                else:
                    self._log(f"✗ Video file missing or empty: {video_output}")

                if self.audio_file and Path(self.audio_file).exists():
                    audio_size = Path(self.audio_file).stat().st_size
                    self._log(
                        f"✓ Audio file exists: {self.audio_file} ({audio_size} bytes)"
                    )
                else:
                    self._log(f"✗ Audio file missing or empty: {self.audio_file}")

                # Queue the save; the app is free for a new recording
                if video_output and Path(video_output).exists():
                    self._enqueue_save(
                        SaveJob(
                            video_file=video_output,
                            audio_file=self.audio_file,
                            audio_lead_s=self._audio_lead_seconds(),
                            frames_recorded=(
                                self.recorder.part_frames if self.recorder else 0
                            ),
                            audio_wanted=self._audio_wanted,
                            final_output=self._split_name(
                                self.recorder.part if self.recorder else 1, last=True
                            ) or self._chosen_output,
                            output_format=self._save_format,
                            output_directory=self._save_dir,
                        )
                    )
                else:

                    def _update_ui_with_no_video():
                        self._log("✗ No video file was created - recording failed")

                    self.root.after(0, _update_ui_with_no_video)

            except Exception as e:
                error_msg = f"Error stopping recording: {e}"
                self.logger.error(error_msg)
                import traceback

                self.logger.error(f"Stop recording traceback: {traceback.format_exc()}")
                self.root.after(
                    0, self._message, messagebox.showerror, "Error", error_msg
                )
            finally:
                # Always schedule UI cleanup on main thread, regardless of success or failure
                self.root.after(0, self._cleanup_recording)

        # Start the stopping process in a separate thread
        import threading

        stop_thread = threading.Thread(target=_stop_recording_thread, daemon=True)
        self._saving_thread = stop_thread
        stop_thread.start()

        # Backup: re-enable the buttons if stopping ends without doing it
        self._schedule_backup_cleanup(stop_thread, "after stop")

    def cancel_recording(self):
        """Cancel recording without saving."""
        if not self.recorder or not self.recorder.recording:
            return

        self._log("Cancelling recording...")

        # Update UI immediately to show responsiveness
        self._block_start()
        self.stop_btn.config(state=tk.DISABLED)
        self.cancel_btn.config(state=tk.DISABLED, text="Cancelling...")
        self.root.update_idletasks()

        def _cancel_recording_thread():
            """Handle the actual cancellation in a separate thread to keep UI responsive."""
            try:
                # Stop recording
                self.recording_timer.stop()
                self.recorder.stop_recording()
                # Auto-cut: earlier parts are kept (already queued); a
                # recording never cut gives its reserved name back
                if self._split_base and self.recorder.part == 1:
                    self._reserved_names.discard(self._split_base)

                # Stop audio
                if self.audio_capture:
                    self.audio_capture.stop_recording(mix_microphone=False)
                    self.audio_capture.cleanup()
                    self.audio_capture = None

                if self.audio_proc:
                    self.audio_proc = None

                # Clean up temp files without processing/saving
                temp_files = []
                if self.video_file and Path(self.video_file).exists():
                    temp_files.append(self.video_file)
                if self.audio_file and Path(self.audio_file).exists():
                    temp_files.append(self.audio_file)

                if temp_files:
                    from video import cleanup_temp_files

                    cleanup_temp_files(temp_files, self._log)

                def _update_ui_with_cancel():
                    self._log("Recording cancelled - no files saved")

                self.root.after(0, _update_ui_with_cancel)

            except Exception as e:
                error_msg = f"Error cancelling recording: {e}"
                self.logger.error(error_msg)
                self.root.after(
                    0, self._message, messagebox.showerror, "Error", error_msg
                )
            finally:
                # Always schedule UI cleanup on main thread
                self.root.after(0, self._cleanup_recording)

        # Start the cancellation process in a separate thread
        import threading

        cancel_thread = threading.Thread(target=_cancel_recording_thread, daemon=True)
        self._saving_thread = cancel_thread
        cancel_thread.start()

        # Backup: re-enable the buttons if cancelling ends without doing it
        self._schedule_backup_cleanup(cancel_thread, "after cancel")

    def _audio_lead_seconds(self) -> float:
        """How many seconds the audio started before the first video frame."""
        audio_start = getattr(self, "audio_start_time", None)
        video_start = self.recorder.first_frame_time if self.recorder else None
        if audio_start is None or video_start is None:
            self._log("Couldn't measure audio/video start times; not aligning")
            return 0.0
        lead = video_start - audio_start
        if not -5.0 < lead < 5.0:  # clocks disagree; don't trust it
            self._log(f"Measured audio lead {lead:.3f}s looks wrong; not aligning")
            return 0.0
        return lead

    def _keep_unmerged(
        self, video_file: str, final_output: str, audio_file: str | None
    ) -> str:
        """Merging failed: save the video and the sound side by side.

        Nothing is lost: the user gets <name>.avi (video) and <name>.wav
        (sound) in the recordings folder and a message saying so.
        """
        import shutil

        base = Path(final_output).with_suffix("")
        video_out = str(base.with_suffix(Path(video_file).suffix or ".avi"))
        shutil.move(video_file, video_out)
        audio_out = None
        if audio_file and Path(audio_file).exists():
            audio_out = str(base.with_suffix(".wav"))
            shutil.move(audio_file, audio_out)
        self._log(f"Merge failed; saved video {video_out} and sound {audio_out}")

        message = (
            "The sound couldn't be added to the video, so they were saved "
            f"as separate files:\n\nVideo: {video_out}"
        )
        if audio_out:
            message += f"\nSound: {audio_out}"
        message += "\n\nPlease report this with \"Report a problem\"."
        self.root.after(
            0, self._message, messagebox.showwarning, "Recording saved", message
        )
        return video_out

    def _save_sound_only(
        self, video_file: str, final_output: str, audio_file: str | None
    ) -> str | None:
        """The screen wasn't captured at all: keep the sound and say so."""
        import shutil

        self._log("ERROR: No video frames were recorded")
        Path(video_file).unlink(missing_ok=True)
        audio_out = None
        if audio_file and Path(audio_file).exists():
            audio_out = str(Path(final_output).with_suffix(".wav"))
            shutil.move(audio_file, audio_out)
            self._log(f"Saved the sound only: {audio_out}")

        message = "The screen wasn't recorded, so this recording has no picture."
        if audio_out:
            message += f"\n\nThe sound was saved as:\n{audio_out}"
        message += "\n\nPlease report this with \"Report a problem\"."
        self.root.after(
            0, self._message, messagebox.showerror, "No picture recorded", message
        )
        return audio_out

    def _process_output(self, job: SaveJob) -> str | None:
        """Save a stopped recording (merge audio/video, cleanup).

        Runs on the save worker thread, possibly while a new recording is
        running: it only uses the job's files, never the app's recorder.
        """
        video_file = job.video_file
        audio_file = job.audio_file

        def progress_callback(percentage: float, info: str):
            """Update processing progress (called from the merge thread)."""
            self._on_main_thread(self._show_save_progress, percentage)

        try:
            job.output_format = job.output_format or self.config.output_format
            job.output_directory = job.output_directory or self.config.output_directory

            def next_free_name():
                return get_incremental_filename(
                    base_name=str(Path(job.output_directory) / "recording"),
                    extension=f".{job.output_format}",
                    reserved=self._reserved_names,
                )

            final_output = job.final_output or next_free_name()
            # Saving onto one of the recording's own files would destroy it.
            inputs = {Path(f).resolve() for f in (video_file, audio_file) if f}
            if Path(final_output).resolve() in inputs:
                self._log(f"WARNING: save name {final_output} is a temp file; "
                          "using the next free name")
                final_output = next_free_name()

            # Check file sizes before processing
            video_size = (
                Path(video_file).stat().st_size if Path(video_file).exists() else 0
            )
            audio_size = (
                Path(audio_file).stat().st_size
                if audio_file and Path(audio_file).exists()
                else 0
            )

            self._log(f"Video file: {video_file} ({video_size} bytes)")
            self._log(f"Audio file: {audio_file} ({audio_size} bytes)")

            if job.frames_recorded == 0:
                return self._save_sound_only(video_file, final_output, audio_file)

            # Merge audio and video if both exist
            if (
                audio_file
                and Path(audio_file).exists()
                and Path(video_file).exists()
            ):
                if video_size < 1000:  # Less than 1KB indicates a problem
                    self._log("WARNING: Video file is very small, may be corrupted")

                self._log("Merging audio and video...")
                success = merge_audio_video(
                    video_file,
                    audio_file,
                    final_output,
                    video_codec="libx264"
                    if job.output_format == "mp4"
                    else "copy",
                    audio_codec="aac",
                    audio_delay_ms=self.config.audio_delay_ms,
                    audio_lead_s=job.audio_lead_s,
                    log_callback=self._log,
                    progress_callback=progress_callback,
                )

                if success:
                    # Check final file size
                    final_size = (
                        Path(final_output).stat().st_size
                        if Path(final_output).exists()
                        else 0
                    )
                    self._log(f"Final file: {final_output} ({final_size} bytes)")

                    # Clean up temporary files
                    temp_files = [video_file]
                    if audio_file:
                        temp_files.append(audio_file)
                    cleanup_temp_files(temp_files, self._log)
                    return final_output
                else:
                    return self._keep_unmerged(video_file, final_output, audio_file)
            else:
                # Only video, rename to final output
                missing_files = []
                if not Path(video_file).exists():
                    missing_files.append("video")
                if not audio_file or not Path(audio_file).exists():
                    missing_files.append("audio")

                if missing_files:
                    self._log(f"Missing files: {', '.join(missing_files)}")
                if "audio" in missing_files and job.audio_wanted:
                    self.root.after(
                        0, self._message, messagebox.showwarning,
                        "Recorded without sound",
                        "The sound couldn't be recorded, so this video has no "
                        "sound.\n\nPlease report this with \"Report a problem\".",
                    )

                if Path(video_file).exists():
                    import shutil

                    shutil.move(video_file, final_output)

                    # Clean up audio temp file if it exists
                    if audio_file and Path(audio_file).exists():
                        cleanup_temp_files([audio_file], self._log)

                    return final_output
                else:
                    self._log("ERROR: No video file to save")

                    # Clean up temp files even if processing failed
                    temp_files = []
                    if audio_file and Path(audio_file).exists():
                        temp_files.append(audio_file)
                    if temp_files:
                        cleanup_temp_files(temp_files, self._log)

                    return None

        except Exception as e:
            self.logger.error(f"Error processing output: {e}")

            # Clean up temp files even if processing failed
            temp_files = []
            if audio_file and Path(audio_file).exists():
                temp_files.append(audio_file)
            if Path(video_file).exists():
                temp_files.append(video_file)
            if temp_files:
                cleanup_temp_files(temp_files, self._log)

            return None

    def _cleanup_recording(self):
        """Clean up recording state."""
        self.logger.info("=== UI CLEANUP STARTED ===")

        # Only cleanup if we're actually not recording
        if self.recorder and self.recorder.recording:
            self.logger.warning(
                "Cleanup called but recording is still active - skipping cleanup"
            )
            return

        # Release a screen share that was opened but never recorded
        if self.recorder:
            self.recorder.close_capture()

        # Undo audio routing if recording never started (e.g. share cancelled)
        if self.audio_capture and not self.audio_capture.recording_process:
            self.audio_capture.cleanup()
            self.audio_capture = None

        # Update UI
        self._start_blocked = False
        self._update_start_button()
        self.mic_check.config(state=tk.NORMAL)
        self.mic_combo.config(state="readonly")
        self.pause_btn.config(state=tk.DISABLED, text="⏸️ Pause")
        self.stop_btn.config(state=tk.DISABLED, text="⏹️ Stop Recording")
        self.cancel_btn.config(state=tk.DISABLED, text="❌ Cancel")
        self.recording_panel.hide()
        self._set_on_top(False)

        # Reset timer
        self.recording_timer.reset()
        self.logger.info("=== UI CLEANUP COMPLETED ===")

    def open_settings(self):
        """Open settings window."""
        SettingsWindow(self.root, self.config_manager)

    def open_last_recording(self):
        """Open the last saved recording file."""
        if not self.last_saved_recording:
            messagebox.showwarning("No Recording", "No recording file to open.")
            return

        self._log(f"Attempting to open file: {self.last_saved_recording}")
        self._log(f"File exists: {Path(self.last_saved_recording).exists()}")
        self._log(
            f"File size: {Path(self.last_saved_recording).stat().st_size if Path(self.last_saved_recording).exists() else 'N/A'} bytes"
        )

        if not Path(self.last_saved_recording).exists():
            messagebox.showerror(
                "File Not Found",
                f"Recording file not found:\n{self.last_saved_recording}",
            )
            return

        try:
            # Open the file with the default system application
            import os
            import platform

            system = platform.system()
            if system == "Windows":
                os.startfile(self.last_saved_recording)
                self._log(f"Opened recording: {Path(self.last_saved_recording).name}")
            elif system == "Darwin":  # macOS
                result = subprocess.run(
                    ["open", self.last_saved_recording], capture_output=True, text=True
                )
                if result.returncode == 0:
                    self._log(
                        f"Opened recording: {Path(self.last_saved_recording).name}"
                    )
                else:
                    raise Exception(
                        f"Command failed with return code {result.returncode}: {result.stderr}"
                    )
            else:  # Linux and other Unix-like systems
                # Try multiple methods for Linux
                methods = [
                    [
                        "/usr/bin/vlc",
                        "--intf",
                        "qt",
                        self.last_saved_recording,
                    ],  # VLC with Qt interface (full path)
                    [
                        "/usr/bin/vlc",
                        self.last_saved_recording,
                    ],  # Standard VLC (full path)
                    ["vlc", self.last_saved_recording],  # VLC from PATH
                    ["mpv", self.last_saved_recording],  # MPV player
                    [
                        "xdg-open",
                        self.last_saved_recording,
                    ],  # System default (may have Qt issues)
                    ["gnome-open", self.last_saved_recording],
                    ["kde-open", self.last_saved_recording],
                ]

                success = False
                for method in methods:
                    try:
                        self._log(f"Trying to open with: {' '.join(method)}")

                        # Create a clean environment to avoid Qt conflicts
                        clean_env = os.environ.copy()
                        # Remove problematic Qt plugin paths that might interfere
                        qt_vars_to_remove = [
                            "QT_PLUGIN_PATH",
                            "QT_QPA_PLATFORM_PLUGIN_PATH",
                        ]
                        for var in qt_vars_to_remove:
                            clean_env.pop(var, None)

                        # Use Popen to avoid blocking and allow the application to start
                        process = subprocess.Popen(
                            method,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            start_new_session=True,
                            env=clean_env,
                        )
                        # Give it a moment to start
                        import time

                        time.sleep(1.0)

                        # Check if process is still running (didn't immediately fail)
                        return_code = process.poll()
                        if return_code is None:
                            success = True
                            self._log(
                                f"Successfully opened recording with {method[0]}: {Path(self.last_saved_recording).name}"
                            )
                            break
                        else:
                            stdout, stderr = process.communicate()
                            self._log(
                                f"{method[0]} failed with return code {return_code}: {stderr.decode() if stderr else 'No error message'}"
                            )
                    except FileNotFoundError as e:
                        self._log(f"{method[0]} not found: {e}")
                        continue
                    except Exception as e:
                        self._log(f"{method[0]} failed with exception: {e}")
                        continue

                if not success:
                    # Last resort: show file location in file manager
                    try:
                        subprocess.Popen(
                            ["xdg-open", str(Path(self.last_saved_recording).parent)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                        )
                        self._log(
                            f"Opened folder containing: {Path(self.last_saved_recording).name}"
                        )
                    except Exception:
                        raise Exception(
                            f"Could not open file or folder. Available methods failed. Try manually opening: {self.last_saved_recording}"
                        )

        except Exception as e:
            self.logger.error(f"Failed to open recording: {e}")
            # Show the file path in the error so user can manually open it
            messagebox.showerror(
                "Error",
                f"Failed to open recording automatically.\n\nFile location:\n{self.last_saved_recording}\n\nError: {e}",
            )
            # Copy file path to clipboard if possible
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(self.last_saved_recording)
                messagebox.showinfo(
                    "File Path Copied",
                    f"File path copied to clipboard:\n{self.last_saved_recording}",
                )
            except Exception:
                pass

    def on_closing(self):
        """Handle application closing."""
        # Save window position if enabled
        if self.config.remember_window_position:
            geometry = self.root.geometry()
            # Parse geometry string (WxH+X+Y)
            size_pos = geometry.split("+")
            if len(size_pos) >= 3:
                self.config.window_x = int(size_pos[1])
                self.config.window_y = int(size_pos[2])
                self.config_manager.save_config()

        # Stop recording if in progress; the app closes once it's saved
        if self.recorder and self.recorder.recording:
            if messagebox.askyesno(
                "Recording in Progress", "Recording is in progress. Stop and exit?"
            ):
                self.stop_recording()
                self._close_when_saved()
            return

        # Closing mid-save used to cut the merge off: half a video and
        # leftover temp files. Finish saving first, then close.
        if self._is_saving():
            if not self._closing_after_save:
                self._close_when_saved()
                pending = getattr(self, "_saves_pending", 0)
                what = (
                    f"{pending} recordings are" if pending > 1
                    else "Your recording is"
                )
                messagebox.showinfo(
                    "Saving recording",
                    f"{what} still being saved.\n"
                    "The app will close as soon as it's done.",
                )
            return

        self._finish_closing()

    BACKUP_CLEANUP_MS = 30000

    def _schedule_backup_cleanup(self, thread: threading.Thread, label: str):
        """Re-enable the buttons if stopping/cancelling ends without doing it.

        Long recordings take minutes to save, so it waits while the thread is
        still working. It only ever cleans up its own recording: in 2.1.x it
        fired 30 s after Stop even if a new recording had started meanwhile,
        and tore down that recording's audio.
        """
        session = self._session

        def _backup_cleanup():
            if self._session != session:
                return  # a new recording started; it isn't ours to clean up
            if thread.is_alive():
                self.root.after(10000, _backup_cleanup)
                return
            if self.start_btn.cget("state") == tk.DISABLED and not self._is_saving() and (
                not self.recorder or not self.recorder.recording
            ):
                self.logger.warning(f"Backup cleanup triggered {label} - re-enabling buttons")
                self._cleanup_recording()

        self.root.after(self.BACKUP_CLEANUP_MS, _backup_cleanup)

    def _on_main_thread(self, fn, *args):
        """Run fn on the Tk main thread (from any thread)."""
        try:
            self.root.after(0, fn, *args)
        except (RuntimeError, tk.TclError):
            pass  # the app is closing; the work itself carries on

    def _enqueue_save(self, job: SaveJob, what: str = "Recording"):
        """Queue a stopped recording (or a finished part) to be saved (any thread)."""
        with self._save_lock:
            self._saves_pending += 1
            waiting = self._saves_pending - 1
            if self._save_worker is None or not self._save_worker.is_alive():
                self._save_worker = threading.Thread(
                    target=self._save_worker_loop, daemon=True
                )
                self._save_worker.start()
        self._save_queue.put(job)
        verb = "finished" if what != "Recording" else "stopped"
        if waiting:
            self._log(f"{what} {verb}; it will be saved after {waiting} more")
        else:
            self._log(f"{what} {verb}; saving it...")
        self._on_main_thread(self._show_save_progress, None)

    def _save_worker_loop(self):
        """Save queued recordings one at a time, in the order they stopped."""
        while True:
            job = self._save_queue.get()
            try:
                self._on_main_thread(self._show_save_progress, 0.0)
                if job.prepare:
                    job.prepare(job)
                final_output = self._process_output(job)
                self._on_main_thread(self._save_finished, final_output)
            except Exception as e:  # noqa: BLE001  # one bad save mustn't stop the queue
                self.logger.error(f"Saving a recording failed: {e}")
                self._on_main_thread(self._save_finished, None)
                self._on_main_thread(
                    self._message, messagebox.showerror, "Error",
                    f"A recording couldn't be saved: {e}",
                )
            finally:
                with self._save_lock:
                    self._saves_pending -= 1
                self._on_main_thread(self._show_save_progress, None)

    def _show_save_progress(self, percentage: float | None):
        self.save_panel.show_progress(self._saves_pending, percentage)
        self._update_start_button()
        if percentage is None:
            self._maybe_shutdown()

    # Seconds to cancel before the computer shuts down
    SHUTDOWN_DELAY = 60

    def _on_shutdown_toggled(self):
        if not self.shutdown_var.get():
            self._log("Won't shut down when saving is done")
            return
        if shutdown_permission_missing():
            self.shutdown_var.set(False)
            self._message(
                messagebox.showinfo, "Permission needed",
                "To shut down the computer, the app needs a permission. "
                f"Run this once in a terminal:\n\n{SNAP_CONNECT_SHUTDOWN_CMD}",
            )
            return
        self._shutdown_saved, self._shutdown_failed = 0, False
        self._log("Will shut down the computer when saving is done")
        self._maybe_shutdown()

    def _maybe_shutdown(self):
        """Start the countdown once every recording is saved (main thread)."""
        if not self.shutdown_var.get() or self._shutdown_left is not None:
            return
        if self._shutdown_failed:
            # The error message must be seen, and the files are kept
            self.shutdown_var.set(False)
            self._log("Not shutting down: a recording couldn't be saved")
            return
        recording = self.recorder is not None and self.recorder.recording
        if (self._shutdown_saved == 0 or recording or self._start_blocked
                or self._is_saving()):
            return
        self._shutdown_left = self.SHUTDOWN_DELAY
        self._log(f"Everything is saved; shutting down in {self.SHUTDOWN_DELAY} s")
        self.shutdown_frame.grid()
        self._refit_window()
        self._shutdown_tick()

    def _shutdown_tick(self):
        if self._shutdown_left is None:
            return  # cancelled
        if self._shutdown_left <= 0:
            self._shutdown_left = None
            self.shutdown_label.config(text="⏻ Shutting down...")
            threading.Thread(target=self._power_off, daemon=True).start()
            return
        self.shutdown_label.config(
            text=f"⏻ Shutting down in {self._shutdown_left} s"
        )
        self._shutdown_left -= 1
        self.root.after(1000, self._shutdown_tick)

    def _power_off(self):
        """Ask the system to power off (worker thread)."""
        self._log("Shutting down the computer")
        error = power_off()
        if error:
            self._log(f"Couldn't shut down: {error}")
            self._on_main_thread(self._shutdown_failed_to_start, error)

    def _shutdown_failed_to_start(self, error: str):
        self._cancel_shutdown(log=False)
        self._message(messagebox.showerror, "Couldn't shut down",
                      f"The computer couldn't be shut down:\n\n{error}")

    def _cancel_shutdown(self, log: bool = True):
        """Stop the countdown and untick the option (main thread)."""
        was_counting = self._shutdown_left is not None
        self._shutdown_left = None
        self.shutdown_var.set(False)
        self.shutdown_frame.grid_remove()
        self._refit_window()
        if log and was_counting:
            self._log("Shutdown cancelled")

    def _background_saving(self) -> bool:
        """Auto-cut saves parts while recording, so it implies background saving."""
        return bool(self.config.background_saving or self.config.split_recordings)

    def _split_name(self, part: int, last: bool = False) -> str | None:
        """Final name of a part of the current recording (None: not cut)."""
        if not self._split_base:
            return None
        ext = f".{self._save_format}"
        if last and part == 1:
            return self._split_base + ext  # never cut: a plain recording
        return f"{self._split_base}_part{part}{ext}"

    def _on_split(self, at: float) -> str | None:
        """Auto-cut (recording thread): files for the next part; splits the sound."""
        n = self.recorder.part + 1
        new_video = f"{self._temp_stem}_p{n}.avi"
        if self.audio_capture:
            new_audio = f"{self._audio_stem}_p{n}.wav"
            self._part_audio[n - 1] = self.audio_capture.split_at(at, new_audio)
            self.audio_file = new_audio
        self.video_file = new_video
        return new_video

    def _on_part_done(self, old_file: str, frames: int, first: float | None):
        """Auto-cut (recording thread): queue the finished part."""
        n = self.recorder.part - 1
        part_audio = self._part_audio.pop(n, None)

        def prepare(job: SaveJob):
            if part_audio is None:
                return
            audio_file, audio_start = part_audio.finish()
            job.audio_file = audio_file
            if audio_start is not None and first is not None:
                lead = first - audio_start
                job.audio_lead_s = lead if -5.0 < lead < 5.0 else 0.0

        self._enqueue_save(SaveJob(
            video_file=old_file, audio_file=None, audio_lead_s=0.0,
            frames_recorded=frames, audio_wanted=self._audio_wanted,
            final_output=self._split_name(n), prepare=prepare,
            output_format=self._save_format, output_directory=self._save_dir,
        ), what=f"Part {n}")
        self._on_main_thread(self.recording_panel.set_part, n + 1)

    def _block_start(self):
        """Disable Start while a recording starts, runs or stops.

        _cleanup_recording lifts the block when that's over.
        """
        self._start_blocked = True
        self.start_btn.config(state=tk.DISABLED)

    def _update_start_button(self):
        """Enable Start unless a recording is starting, running or stopping,
        or (background saving off) a recording is still being saved."""
        busy = (
            getattr(self, "_start_blocked", False)
            or (self.recorder is not None and self.recorder.recording)
            or (not self._background_saving() and self._saves_pending > 0)
        )
        self.start_btn.config(state=tk.DISABLED if busy else tk.NORMAL)

    def _save_finished(self, final_output: str | None):
        if final_output:
            self._shutdown_saved += 1
        else:
            self._shutdown_failed = True
        if final_output:
            self.last_saved_recording = final_output
            self.open_file_btn.config(state=tk.NORMAL)
            self._log(f"✓ Recording saved: {final_output}")
        else:
            self._log("✗ Failed to save a recording")

    def _is_saving(self) -> bool:
        """Stopping, or recordings still waiting to be saved."""
        thread = getattr(self, "_saving_thread", None)
        stopping = thread is not None and thread.is_alive()
        return stopping or getattr(self, "_saves_pending", 0) > 0

    def _close_when_saved(self):
        """Close the app once the recording has been saved."""
        if not self._closing_after_save:
            self._closing_after_save = True
            self._log("Closing after the recording is saved")
        if self._is_saving():
            self.root.after(500, self._close_when_saved)
            return
        # Let the "saved" UI updates queued by the stop thread run first
        self.root.after(1000, self._finish_closing)

    def _finish_closing(self):
        if self.audio_capture:
            self.audio_capture.cleanup()
        self.root.destroy()


REPO_URL = "https://github.com/cagustinenriquez/minimal-screen-recorder"
WEBSITE_URL = "https://www.agustinenriquez.dev"


def app_version() -> str:
    """Snap version when running as a snap, otherwise "from source"."""
    return os.environ.get("SNAP_VERSION") or "from source"


def issue_url() -> str:
    """New GitHub issue, pre-filled with the details needed to debug."""
    os_name = "unknown"
    for path in ("/var/lib/snapd/hostfs/etc/os-release", "/etc/os-release"):
        try:
            with open(path) as f:
                for line in f:
                    if line.startswith("PRETTY_NAME="):
                        os_name = line.split("=", 1)[1].strip().strip('"')
                        break
            break
        except OSError:
            continue
    session = os.environ.get("XDG_SESSION_TYPE") or (
        "wayland" if os.environ.get("WAYLAND_DISPLAY") else "x11"
    )
    body = (
        "**What happened?**\n\n\n"
        "**What did you expect?**\n\n\n"
        "---\n"
        f"- screenrec-lite: {app_version()}\n"
        f"- OS: {os_name}\n"
        f"- Session: {session}\n"
    )
    return f"{REPO_URL}/issues/new?" + urllib.parse.urlencode({"body": body})


def open_url(url: str) -> None:
    """Open a link in the user's browser (works inside the snap too)."""
    try:
        subprocess.Popen(
            ["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    except OSError:
        webbrowser.open(url)


def set_window_icon(root: tk.Tk) -> None:
    """Use the app icon for the window (shown in the dock and Alt+Tab)."""
    here = Path(__file__).resolve().parent
    candidates = [
        Path(os.environ.get("SNAP", "/nonexistent")) / "meta/gui/screenrec-lite.png",
        here / "snap/gui/screenrec-lite.png",  # running from source
    ]
    for path in candidates:
        if path.exists():
            try:
                root._icon = tk.PhotoImage(file=str(path))  # keep a reference
                root.iconphoto(True, root._icon)
            except tk.TclError:
                pass
            return


def main():
    """Main application entry point."""
    root = tk.Tk(className="screenrec-lite")
    set_window_icon(root)
    app = RecorderApp(root)

    # Set up window close handler
    root.protocol("WM_DELETE_WINDOW", app.on_closing)

    # Start the application
    root.mainloop()


if __name__ == "__main__":
    main()
