# Flatpak packaging

Flatpak manifest for **ScreenRec Lite 2.1.4**, built on `org.gnome.Platform//50`.

## Build

```sh
flatpak install --user flathub org.gnome.Sdk//50
flatpak-builder --user --install --force-clean build-dir \
  io.github.cagustinenriquez.ScreenRecLite.yml
flatpak run io.github.cagustinenriquez.ScreenRecLite
```

## Why these modules

- **`tkinter.json`** — the GNOME runtime has no Tkinter, and Tk 8.6 has no
  native Wayland backend, so this module builds Tcl/Tk 8.6 and the
  `_tkinter` extension with [tkinter-standalone](https://github.com/iwalton3/tkinter-standalone)
  (the same pattern Flathub's PySolFC uses).
- **`python3-modules.json`** — `mss`, `numpy` and `opencv-python-headless`,
  pinned to the versions the project's venv was tested with. The module ships
  both x86_64 and aarch64 wheels; pip selects the matching one at build time,
  so a single manifest covers Flathub's two architectures.
- **Runtime binaries** — the GNOME runtime already provides `ffmpeg`,
  `ffprobe`, `pactl`, `parec` and the GStreamer `pipewire` plugin, so no
  extra system modules are needed.

## Sandbox permissions

- `--socket=x11` (plus XWayland) for the Tk window and `mss` capture
- `--socket=wayland` so the app can detect a Wayland session
- `--socket=pulseaudio` for `pactl`/`parec` system-audio capture
- `--filesystem=xdg-videos` for the default `~/Videos/ScreenRecorder` output
- `--filesystem=xdg-run/pipewire-0` for the portal's PipeWire stream

## Submitting to Flathub

The AppStream screenshot lives in `snap/gui/screenshot.png`; the metainfo
references it through an immutable `raw.githubusercontent.com` URL pinned to
the commit that added it, so it is valid even before merging to `main`.

To submit: fork `flathub/flathub`, create a branch named
`io.github.cagustinenriquez.ScreenRecLite`, copy these files to the repo root
(the manifest, both JSON modules, the `.desktop` and the `.metainfo.xml`), and
open the pull request against the `new-pr` branch.

Before submitting, rebuild and run the app on both an X11/XWayland and a
Wayland session, including a real recording with system audio.