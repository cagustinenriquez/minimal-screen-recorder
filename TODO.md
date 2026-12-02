# Release 2.1.0

## Why this release matters

The current stable version, 2.0.0 (revision 2), **does not start on any system**. It
contains a PyInstaller program built on a newer Ubuntu than the snap's base (core22),
so it crashes immediately with `GLIBC_2.38 not found`. A snap runs on its own base
regardless of the user's OS, so every install is affected. When launched from the
menu nothing appears at all, because it crashes before any window exists.

2.1.0 is rebuilt from source on core24 and also fixes recording on Wayland (black
video), which affects most current Ubuntu users.

## Who uses it

Weekly active devices on 2026-11-04: **261**. "Active" means the snap is installed
and checked in with the store, not that it was opened.

| OS | Devices | % |
|---|---:|---:|
| Ubuntu 24.04 | 87 | 33.3% |
| Ubuntu 26.04 | 67 | 25.7% |
| Ubuntu 22.04 | 35 | 13.4% |
| Zorin 18 | 14 | 5.4% |
| Debian 13 | 9 | 3.4% |
| Ubuntu 20.04 | 7 | 2.7% |
| Ubuntu 25.10 | 5 | 1.9% |
| Zorin 17 | 5 | 1.9% |
| Ubuntu 16.04 | 4 | 1.5% |
| Ubuntu 18.04 | 4 | 1.5% |
| Linux Mint 22.3 | 3 | 1.1% |
| Manjaro | 3 | 1.1% |
| Fedora 44 | 2 | 0.8% |
| Linux Mint 22 | 2 | 0.8% |
| Ubuntu 26.10 | 2 | 0.8% |
| Debian 11, Debian 12, Debian 6.2, elementary 8, Mint 21.3, KDE neon 24.04, openSUSE Leap 16.0, Parrot 7.4, Pop 22.04, Pop 24.04, Ubuntu 11.26.11, Ubuntu 25.04 | 1 each | 0.4% each |

Ubuntu 22.04 + 24.04 + 26.04 = 72%. Ubuntu 25.10 and later have no X11 session,
so Wayland recording has to work.

Refresh the numbers (data is available up to yesterday):

```bash
snapcraft metrics screenrec-lite --name weekly_installed_base_by_operating_system \
  --format table --start $(date -d '-7 days' +%F) --end $(date -d '-1 day' +%F)
```

Other useful metrics: `weekly_installed_base_by_version`, `weekly_installed_base_by_country`.

## What changed

### Fixes

- **App starts again.** Built from source on core24 instead of shipping a PyInstaller
  binary that needed a newer glibc than the snap's base.
- **Window opens.** tkinter and Tcl/Tk are now found inside the snap.
- **"Missing ffmpeg" fixed.** The bundled ffmpeg couldn't find `libblas`/`liblapack`.
- **Recording on Wayland no longer black.** Capture goes through the screen-share
  portal ("Share screen" dialog) and PipeWire/GStreamer. X11 still uses mss.
- **X11 capture works in the snap.** mss couldn't find `libxcb-render` inside the snap
  (`snap_compat.py`). Found by the automated tests.
- **Audio no longer gets louder when recording starts.** Leftover audio routing from
  a crashed or killed run played the sound twice (+6 dB). The app now removes it
  before setting up, and undoes its routing if starting a recording is cancelled.
- **Recordings saved in the real `~/Videos/ScreenRecorder`**, not the snap's hidden
  home folder.
- **Window fits its contents.** Buttons were cut off ("Open reco..."). Buttons are in
  two rows and the window resizes when sources are shown or hidden.
- **Audio sources list scrolls** (scrollbar and mouse wheel).

### Changes

- Command is now `screenrec-lite` (was `screenrec-lite.screenrec`).
- The "Share screen" choice is remembered, so the dialog appears only the first time.
- Audio starts only after the screen share is ready, so the dialog doesn't put audio
  ahead of video.
- Window has a fixed class, so the dock groups it with its launcher icon.

### Packaging and project

- Source moved to https://github.com/cagustinenriquez/minimal-screen-recorder (old
  account lost). Work is on branch `release/2.1.0`.
- Snap recipe added: `snap/snapcraft.yaml` (the original was never committed).
- Store links: website (www.agustinenriquez.dev and the GitHub repo), source code,
  issues, and contact (GitHub Issues).
- Running from source: `./install_deps.sh` then `uv run app.py`. PyGObject is now a
  project dependency, built from source (needs the headers the script installs).
- `install_deps.sh` covers apt, dnf and pacman, including the Wayland capture packages.
- README: fixed launch command, clone URL, build and development steps.

## Automated tests

`tests/snap/run-matrix.sh` installs the built snap on each system (LXD containers) and checks inside the snap's sandbox: Python libraries, tkinter, app
modules, ffmpeg/ffprobe/pactl, a real ffmpeg encode, GStreamer with the PipeWire
plugin, OpenCV video writing, the window opening, X11 screen capture, and the real
app starting and staying open for 10 seconds, and detecting the audio permission
both when it's connected and when it's missing.

```bash
tests/snap/run-matrix.sh                    # all systems
tests/snap/run-matrix.sh images:debian/13   # one system
KEEP=1 tests/snap/run-matrix.sh ...         # keep containers to debug
```

Results for the release build of 2026-11-06 12:07 (commit `e200c47`, sha256 `978494c13bdaa108…`):

| System | Result |
|---|---|
| Ubuntu 22.04 | 14/14 passed |
| Ubuntu 24.04 | 14/14 passed |
| Ubuntu 26.04 | 14/14 passed |
| Debian 13 | 14/14 passed |
| Fedora 44 | skipped: test setup unreliable (containers can't mount its snaps; the VM ran out of disk, then hung on launch). 2 of 261 users. |

### Source tests (Docker)

`tests/docker/run.sh` builds one image per Ubuntu release and runs the app from
source, set up as the README says (`install_deps.sh`, then `uv sync`). It runs the
same checks plus an audio routing test with a real PulseAudio server: leftover
routing from a crashed run is removed, the playing app is moved to the virtual
sink, the recording has sound, and nothing is left after cleanup.

```bash
tests/docker/run.sh          # 24.04 and 26.04
tests/docker/run.sh 26.04    # one release
```

| Ubuntu | Result |
|---|---|
| 24.04 | 18/18 passed |
| 26.04 | 18/18 passed |
| 22.04 | not supported from source (GLib too old for PyGObject); use the snap |

Found and fixed while setting this up: `install_deps.sh` hung on a time-zone
prompt under Docker (test only), needed `python3-dev` to build pycairo on 24.04,
and now says clearly that 22.04 isn't supported from source.

Not covered by these tests: the Wayland "Share screen" flow and real audio
capture, which need a real desktop. Test those by hand (below).

## Before releasing

The `pulseaudio` plug stays: the app loads audio routing modules with `pactl`,
which PipeWire may not allow with only `audio-playback` + `audio-record`.


- [ ] Commit the uncommitted work on `release/2.1.0` (audio fix, X11 fix, tests,
      PyGObject/install script/README, store links) and push
- [x] **Request auto-connect for `audio-record`** on forum.snapcraft.io, category
      "store-requests > privileged-interfaces". It isn't connected by default, so store installs record
      **silent audio** until this is approved. Takes days to weeks: do it first.
      - [x] Forum account created and approved (2026-11-06)
      - [x] Posted 2026-11-06: https://forum.snapcraft.io/t/screenrec-lite-auto-connect-audio-record/54086
            Reviewers vote for one week (until ~2026-11-13); needs at least two +1.
            Answer any questions in the thread.
            2026-11-09: +1 from reviewer shishirsub10 (1 of 2 needed). A spam reply
            ("CADGuide Tools", CAD/DWG link) was removed by the forum; ignored.
            2026-11-09: +1 from reviewer jslarraz (2 of 2).
      - [x] Request approved 2026-11-10 03:09 UTC by shishirsub10 ("+2 votes for, 0 against
            ... This is now live"). Store snap-declaration now has
            `audio-record: allow-auto-connection: true`.
- [x] App shows how to enable audio when the permission is missing (`e200c47`)

## Manual test

Install and start it from a terminal, so any error shows up there:

```bash
cd ~/minimal-screen-recorder
sudo snap install --dangerous ./screenrec-lite_2.1.0_amd64.snap
sudo snap connect screenrec-lite:audio-record
screenrec-lite
```

- [ ] The window fits: all buttons are fully visible, and Show Sources gives a list you can scroll
- [ ] Start Recording opens a "Share screen" dialog: pick the screen and click Share
- [ ] Record about 10 seconds with audio playing (for example a YouTube video), then click Stop
- [ ] Volume doesn't jump when recording starts
- [ ] The file in `~/Videos/ScreenRecorder` plays back: picture not black, audio in sync
- [ ] Record again: the "Share screen" dialog doesn't come back

Ideally also once per desktop type (VMs): GNOME Wayland (24.04 or 26.04), X11
(22.04 "Ubuntu on Xorg" or Mint), KDE (neon).

If anything fails, save what the terminal printed.

## Release

- [x] Merged `release/2.1.0` into `main`, tagged `v2.1.0`, pushed (`40c3081`, 2026-11-06)
- [x] Uploaded as **revision 3** (sha256 978494c13bdaa108…, passed store review)
- [x] Released to stable for **80%** of users (2026-11-06):
  ```bash
  snapcraft release screenrec-lite 3 stable --progressive 80
  ```
- [ ] Test the store copy: `sudo snap refresh screenrec-lite` (or remove + install).
      You may be in the 20% still on 2.0.0; `snap info screenrec-lite` shows the revision.
- [ ] After a day or two with no problems, raise it to 100%:
  ```bash
  snapcraft release screenrec-lite 3 stable
  ```
- [ ] Update the store listing if needed (snapcraft.io → screenrec-lite → Listing)

If something goes wrong, put the old version back on stable:

```bash
snapcraft release screenrec-lite 2 stable
```

## Ideas / backlog

- [x] **Record my microphone** (toggle): done on `feat/microphone` (`ed83128`), built as
      2.2.0 (includes the 2.1.5 fixes). Docker 49/49. Records the *default input* (on the
      dev machine that's the laptop mic, not the Scarlett). Mic picker added (`feat:
      choose which microphone`); USB unplug handling + unplug_test.py; pactl in LC_ALL=C.
      Docker 63/63.
      - [ ] Test by hand: talk over a YouTube video, check voice + video sound in sync,
            no echo of your voice on the speakers while recording.
      - [x] 2026-11-25 test found: **sound lost if Start is pressed ~30 s after Stop**
            (old bug, since 2.1.0: the delayed backup cleanup tore down the new
            recording's audio; saved video-only and said "saved"). Fixed with
            recording numbers; warning when sound is missing; mic controls locked while
            recording (the mic box was ticked 1 s into recording_3). Docker 65/65.
      - [x] 2026-11-25: recording_5 has mic (laptop mic, offset 57 ms, mixed). User: "now it has sound".
      - [x] Snap matrix on the 2.2.0 build (sha256 ac7bb05c…): 15/15 on 22.04, 24.04, 26.04, Debian 13.
      - [ ] Test by hand: pick Scarlett Input 1; pull the Scarlett's USB cable mid-recording
            (recording must go on and save; app sound on the laptop speakers after Stop).
- [ ] **Transcription (speech to text)**, branch `feat/transcription` (from `feat/microphone`).
      Design (agreed 2026-11-25):
      - **Off by default; nothing changes for people who don't turn it on.** The engine
        (whisper.cpp `whisper-cli`, a few MB) is in the snap; the model is NOT.
      - **Opt-in with the consequences spelled out** before anything is downloaded:
        runs on this computer, nothing uploaded; one-time download (Fast ~140 MB /
        Accurate ~470 MB); after each recording it uses the CPU heavily for a while
        (measured on a Ryzen 5 7520U: 10 min of recording ≈ 1.5 min Fast / 2.3 min Accurate); can be turned off and the model deleted.
      - Switch: "📝 Transcribe" checkbox in the main window (next to the mic); ticking it
        the first time shows the explanation + download. Settings tab: model choice,
        "Delete model (frees N MB)".
      - Model in `$SNAP_USER_COMMON` (kept across updates, removed with the snap), sha256
        checked. **Snap gets the `network` plug** (user's choice: one-click download over
        "open browser and save to Downloads"); used only for the model download.
      - After saving: `recording_N.srt` + `recording_N.txt` next to the video, in a
        background thread with progress; a failed/cancelled transcription never affects
        the video.
      - [x] Benchmark whisper.cpp v1.9.5 (built from source, whisper-cli static: 3.4 MB),
            Ryzen 5 7520U, 4 threads, incl. model load:
            base: 3 min of audio in 26 s (~7x real time -> 10 min ≈ 1.5 min);
            small: 3 min in 41 s (~4.4x -> 10 min ≈ 2.3 min).
            Models: base 148 MB, small 488 MB.
            Clips had music, little speech: base invents repeated lyrics, small labels
            "(upbeat music)" instead. "hola hola" was read as English "Oh la" with
            language=auto; with `-l es` correct -> **needs a language setting**
            (default: the desktop's language; "Automatic" as an option).
      - [ ] Accuracy on real speech: user records ~1 min talking in Spanish (mic on).

- [ ] **File names**: numbering fills gaps (recording_4 after recording_11 once 1-6 were
      deleted), so new files are hard to find. Options: date-time names
      (`recording_2026-11-16_19-03.mp4`, recommended) or next number after the highest.
      Waiting on the user's choice.

## Next release (2.1.5)

Branch `fix/pause-timer` (includes `docs/audio-record-granted`).
- [x] **Timer kept counting while paused** (reported 2026-11-11): only the on-screen clock;
      the recording already skipped paused time. `RecordingTimer.pause()/resume()` (`6cecefb`).
- [x] **Closing the app while saving cut the recording off** (reported 2026-11-11: two
      leftover temp_audio wavs). recording_10 (21:26) was closed at 45% of the merge and a
      new recording started 15 s later overwrote the shared `recording_temp.avi`: video
      stops at 10:36. recording_11 was closed at 63%; the orphaned ffmpeg finished but
      nobody cleaned up. Fix: closing waits for the save and quits afterwards; temp video
      name is unique per recording.
- [x] CLAUDE.md: audio-record is auto-connected now (`562cc31`)
- [x] Docker tests 41/41 on 24.04 and 26.04 (new: timer pause and close-while-saving checks)
- [ ] Test by hand on a build; release (needs go-ahead)

## Release 2.1.4 (2026-11-09)

Branch `fix/wayland-black-video` (`70bb562`, `d4b2d9c`).
- [x] **Wayland recording with sound but no picture** (reported 2026-11-09, 18-min
      recording on 2.1.3, started 3 s after cancelling another): the desktop hadn't sent
      a picture yet and `PortalFrameSource.grab()` deadlocked on its own lock (it called
      `self.size` while holding it). The capture thread froze, 0 frames, merge "succeeded"
      with sound only. Fixed; plus: unique portal request names (reused ones were
      rejected, "already exported"), "⚠️ NO PICTURE" warning in the recording window after
      6 s without frames, 0-frame recordings save the sound as .wav with a message, and a
      merge without a video stream counts as failed.
- [x] Docker tests 36/36 on 24.04 and 26.04 (new: capture_test.py, ui_test.py, no-frame
      merge); the new tests fail on the 2.1.3 code.
- [x] Tested by hand on the 2.1.4 build (Wayland): record, cancel after 5 s, record again
      1 s later -> 1:05 video with picture (1291 frames, 0 dropped) and sound; no
      "already exported", no warning.
- [x] Merged into `main`, tagged `v2.1.4` (`9e14f40`), GitHub release
- [x] Uploaded as **revision 7** (sha256 a62bc302313447…), stable **80%** (replaced 2.1.3)
- [x] Moved to **100%** of stable on 2026-11-11 (2.0.0 no longer served)
- Rollback: `snapcraft release screenrec-lite 6 stable` (2.1.3; has the no-picture bug,
  as do all 2.1.x)
- Also today: GitHub releases for the old store versions, `v1.0.0` (`7048b17`, rev 1) and
  `v2.0.0` (`038ebbb`, rev 2), not marked latest.

## Release 2.1.3 (2026-11-09)

Branch `fix/long-recording-audio` (`92031f1`, `34e36ba`).
- [x] **Long recordings lost their sound** (reported 2026-11-09, 9-min recording on 2.1.2):
      the 30 s safety timer closed the processing window mid-merge, the progress update
      failed and the merge was stopped. Fixed + retry without re-encoding + keep .avi/.wav
      side by side if all fails. Temp audio now next to the temp video.
- [x] **Video pauses when you press Stop**: record_sink was removed while Chrome still
      played into it. Apps are now moved back to the speakers first.
- [x] Docker tests 27/27 on 24.04 and 26.04 (new: merge_test.py, move-back order check)
- [x] Tested by hand on the 2.1.3 build: 5:16 recording has sound (merge 2.5 min),
      no leftovers; YouTube keeps playing on Stop.
- [x] Merged into `main`, tagged `v2.1.3` (`2906336`), GitHub release
- [x] Uploaded as **revision 6** (sha256 8f71a1620423d908…), stable **80%** (replaced 2.1.2)
- [x] ~~Go to 100%~~: replaced by 2.1.4
- Rollback: `snapcraft release screenrec-lite 5 stable` (2.1.2, has the long-recording bug)

## Release 2.1.2 (2026-11-06)

- [x] Footer with version + "Report a problem" + www.agustinenriquez.dev links;
      Settings shows "Settings saved"/errors in the window instead of popups
- [x] Merged `feat/contact-links` into `main`, tagged `v2.1.2` (`d25cb60`), GitHub release
- [x] Uploaded as **revision 5**, released to stable for **80%** (replaced 2.1.1 rollout)
- [ ] After a day or two with no problems: `snapcraft release screenrec-lite 5 stable`
- Rollback: `snapcraft release screenrec-lite 4 stable` (2.1.1)

## Release 2.1.1 (2026-11-06)

- [x] Merged `fix/audio-sync` into `main`, tagged `v2.1.1`, pushed (`7bbe051`)
- [x] Uploaded as **revision 4** (sha256 41cd44e1ea3c9564…), released to stable
      for **80%** (`snapcraft release screenrec-lite 4 stable --progressive 80`).
      This replaced the 2.1.0 rollout (revision 3, was at 5%).
- [x] Store copy (revision 4) tested by hand 2026-11-06: works
- [ ] After a day or two with no problems: `snapcraft release screenrec-lite 4 stable`
- [ ] Check the store listing shows the new icon (else upload it under Listing)
- Rollback: `snapcraft release screenrec-lite 2 stable`


- [x] **Audio/video sync**: audio was a bit late in recordings (reported 2026-11-06
      on 2.1.0). Fixed in `434b1fe` on branch `fix/audio-sync`:
      audio recorded with parec and its real start time measured, video frames
      paced by the clock, audio aligned in the merge. Docker sync test (flash +
      beep): within 25 ms on Ubuntu 24.04 and 26.04 (was 650 ms off). Tested by
      hand on the 2.1.1 snap build: sync is right.
- [x] **New app icon**: replaced camera.png with snap/gui/screenrec-lite.svg
      (1 KB) + a 256px PNG. Used as the snap/store icon, launcher icon and window
      icon. Check it in the dock after installing the test build.

## Build notes

- Build: `snapcraft pack` (uses LXD). Output: `screenrec-lite_2.1.0_amd64.snap`.
- LXD containers had no network: UFW blocked the `lxdbr0` bridge. Fixed with
  `sudo ufw allow in on lxdbr0`, `sudo ufw route allow in on lxdbr0`,
  `sudo ufw route allow out on lxdbr0`. Docker's firewall rules can also block it.
- The Snap Store download servers were very slow on some days (under 150 KB/s),
  which made the first build take over an hour. `snapcraft remote-build` avoids it.
- Snapcraft login on this machine expires 2027-10-31.

# Flatpak packaging + Flathub submission attempt (2026-12-02)

## What happened

A Flatpak package for ScreenRec Lite was created on a new branch, built and verified
locally (GNOME 50 runtime, x86_64), and an attempt was made to submit it to Flathub.
**The Flathub pull request was closed by the submission checker** because the required
checklist was missing — and, more importantly, because Flathub's
[Generative AI policy](https://docs.flathub.org/docs/for-app-authors/requirements#generative-ai-policy)
prohibits AI-generated/AI-assisted manifests and AI-automated submission PRs and review
interactions. The packaging remains usable for local/self-hosted builds, but **must not
be submitted to Flathub as-is** (warning added to `flatpak/README.md`).

## Branches and commits

Branch `feat/flatpak` (pushed to origin, HEAD `d8d0061`):
- `68c0dd4` feat: add Flatpak packaging
- `edc545b` feat: prepare Flatpak packaging for Flathub
- `bf5d596` docs: add screenshot for AppStream metadata
- `7f05bfa` feat: add AppStream screenshot for Flathub
- `d8d0061` docs: warn that the Flatpak packaging must not be submitted to Flathub

Branch `docs/agents-md` (local only, not pushed):
- `a04348d` docs: add AGENTS.md (172-line guide; its Flatpak section still says LICENSE
  and screenshots are missing — both now exist on `feat/flatpak`).

## Files added on `feat/flatpak`

- `flatpak/io.github.cagustinenriquez.ScreenRecLite.yml` — manifest (GNOME 50 runtime)
- `flatpak/tkinter.json` — Tcl/Tk 8.6.16 + `_tkinter` (tkinter-standalone, pinned commit
  `8e78e38ef0cceb44a3a0062e1c314a4ff3f981db`; same pattern as PySolFC)
- `flatpak/python3-modules.json` — mss 10.0.0, numpy 2.3.1, opencv-python-headless
  4.11.0.86; x86_64 + aarch64 wheels pinned with SHA-256
- `flatpak/io.github.cagustinenriquez.ScreenRecLite.desktop`
- `flatpak/io.github.cagustinenriquez.ScreenRecLite.metainfo.xml` (screenshot included)
- `flatpak/README.md` (build instructions, module rationale, sandbox permissions,
  AI-policy warning, Flathub status)
- `flatpak/.gitignore` (build-dir, .flatpak-builder)
- `LICENSE` (MIT, 2025-2026) at repo root
- `snap/gui/screenshot.png` (482x360 RGBA; captured from the running app through the
  xdg-desktop-portal Screenshot API)

## Technical design

- Runtime `org.gnome.Platform//50`, SDK `org.gnome.Sdk//50`. The GNOME runtime already
  provides Python 3.13, PyGObject 3.56.3, GStreamer 1.26.11 (with the pipewire plugin),
  ffmpeg/ffprobe 7.1.3 and pactl/parec 17.0, so only Tkinter and the three wheels are
  bundled.
- `finish-args`: `--share=ipc`, `--socket=x11`, `--socket=wayland`, `--device=dri`,
  `--socket=pulseaudio`, `--filesystem=xdg-videos`, `--filesystem=xdg-run/pipewire-0`.
  `x11` (not `fallback-x11`) is required because Tk 8.6 has no native Wayland backend;
  `wayland` keeps `WAYLAND_DISPLAY` visible so the app captures through the portal.
- Wrapper `/app/bin/screenrec-lite` sets `PYTHONPATH=/app/lib/python3.13/site-packages`,
  `TCL_LIBRARY=/app/lib/tcl8.6`, `TK_LIBRARY=/app/lib/tk8.6`, `LD_LIBRARY_PATH=/app/lib`,
  then runs `python3 /app/share/screenrec-lite/app.py`.
- App files install under `/app/share/screenrec-lite/`, including
  `snap/gui/screenrec-lite.png` (the app's `set_window_icon()` looks there when not
  running from a snap). Icons installed as the app ID (256x256 PNG + scalable SVG).
- AppStream screenshot URL is an immutable raw GitHub link pinned to commit
  `bf5d596d2772e9356dd695c5160005576a48292c` (verified HTTP 200 image/png).

## Verification (all passed)

- Manifest parsed; `flatpak-builder --show-manifest` OK; JSON includes valid.
- `flatpak-builder --user ... --install` completed successfully (full Tcl/Tk + tkinter +
  wheels + app build), repeated after the aarch64 wheel change and after the metainfo
  screenshot change.
- Sandbox smoke tests: Python 3.13.18, Tk 8.6, mss 10.0.0, numpy 2.3.1, OpenCV 4.11.0,
  PyGObject + GStreamer 1.26.11, ffmpeg/ffprobe 7.1.3, pactl/parec 17.0; the `import app`
  chain (`app`, `ui`, `audio`, `video`, `wayland_capture`) works.
- `desktop-file-validate` OK; `appstreamcli validate --no-net` successful (pedantic: 1).

## Flathub submission attempt (closed)

- Forked `flathub/flathub` as `cagustinenriquez/flathub` via the GitHub API.
- Branch `io.github.cagustinenriquez.ScreenRecLite` created off `new-pr`
  (base `746ea89cc4ff85ad2dbc05fb47efde23de4062f8`); the five submission files were
  uploaded via the Contents API.
- Opened PR https://github.com/flathub/flathub/pull/11460 with an AI-written body.
- The PR was **auto-closed by the submission-checker** for missing the required
  checklist: app description, demo video of the Flatpak on Linux, app-ID attestation,
  submission-requirements attestation, development-history attestation, AI disclosure,
  and the personal attestation that no AI tools or agents were used to generate or
  automate the submission PR or its review interactions.
- Root cause (policy, not just template): Flathub's
  [AGENTS.md](https://github.com/flathub/flathub/blob/master/AGENTS.md) prohibits
  generating/editing Flathub manifests with AI ("must not contain AI-generated or
  AI-assisted content, even if the submitter discloses it"), opening/automating
  submission PRs, and generating PR text, comments or reviews. The PR template even
  tells AI agents to refuse helping with submissions. **Disclosure does not fix this.**
- Decision: PR #11460 stays closed; no reopen, no replacement PR, no comment (the
  closure was correct, and AI-generated comments/replies are prohibited). No further
  Flathub submission work by an AI agent. `feat/flatpak` remains for local/self-hosted
  use only, and `flatpak/README.md` now carries a prominent warning (`d8d0061`).

## Current state

- `feat/flatpak` pushed to origin; everything above is committed.
- App installed locally: `io.github.cagustinenriquez.ScreenRecLite` v2.1.4
  (`flatpak run io.github.cagustinenriquez.ScreenRecLite`).
- SDK/platform installed per-user: `org.gnome.Sdk//50`, `org.gnome.Platform//50`.
- The fork `cagustinenriquez/flathub` still exists with the dormant submission branch
  (optional cleanup; the closed PR record stays).
- `TODO.md` is gitignored (`.gitignore:180`), so this record is local only.

## Next steps / options

- [ ] **Option A — Flathub, human-only path**: a maintainer must re-author the manifest
  and auxiliary files from scratch with no AI-generated or AI-assisted content, record a
  demo video of the Flatpak app on Linux, and open the PR via the GitHub web interface
  against `new-pr` using Flathub's official checklist:
  https://github.com/flathub/flathub/blob/master/.github/pull_request_template.md
  (description, video, app-ID rules, requirements, development history, AI disclosure,
  and the no-AI-automation attestation). No AI involvement in the manifest, PR text or
  review replies.
- [ ] **Option B — self-hosted Flatpak repo** (not Flathub): OSTree repo, e.g. on GitHub
  Pages, built from the current working packaging. Unaffected by Flathub submission
  rules.
- [ ] **Option C — snap-only / local use**: keep the Flatpak for local builds; Snap
  Store remains the distribution channel.
- [ ] Decide whether to merge `feat/flatpak` into `main` (packaging is usable locally;
  do NOT label it Flathub-ready).
- [ ] Update `AGENTS.md` on `docs/agents-md`: LICENSE and screenshots now exist; add the
  Flathub AI-policy warning; fix the outdated "still needs a LICENSE file and AppStream
  screenshots" note.
- [ ] Optional: delete the fork branch or the whole `cagustinenriquez/flathub` fork.
- [ ] Do **not** comment on PR #11460; the closure was correct.

## References

- Flathub submission guide: https://docs.flathub.org/docs/for-app-authors/submission
- Flathub requirements (Generative AI policy, app ID, history):
  https://docs.flathub.org/docs/for-app-authors/requirements#generative-ai-policy
- Flathub AGENTS.md: https://github.com/flathub/flathub/blob/master/AGENTS.md
- PR template:
  https://github.com/flathub/flathub/blob/master/.github/pull_request_template.md
- Closed PR: https://github.com/flathub/flathub/pull/11460

## Useful commands

- Build/install locally:
  `cd flatpak && flatpak-builder --user --install --force-clean build-dir io.github.cagustinenriquez.ScreenRecLite.yml`
- Sandbox check:
  `flatpak run --command=python3 io.github.cagustinenriquez.ScreenRecLite -c "import tkinter, mss, numpy, cv2; print('imports ok')"`
- Run: `flatpak run io.github.cagustinenriquez.ScreenRecLite`
