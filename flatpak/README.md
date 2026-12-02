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
  pinned to the versions the project's venv was tested with. PyGObject and
  GStreamer come from the GNOME runtime (used for Wayland capture).
- **Runtime binaries** — the GNOME runtime already provides `ffmpeg`,
  `ffprobe`, `pactl`, `parec` and the GStreamer `pipewire` plugin, so no
  extra system modules are needed.

## Sandbox permissions

- `--socket=x11` (plus XWayland) for the Tk window and `mss` capture
- `--socket=wayland` so the app can detect a Wayland session
- `--socket=pulseaudio` for `pactl`/`parec` system-audio capture
- `--filesystem=xdg-videos` for the default `~/Videos/ScreenRecorder` output
- `--filesystem=xdg-run/pipewire-0` for the portal's PipeWire stream

## Notes for a Flathub submission

- The upstream repo has no `LICENSE` file; add one (README says MIT) and
  install it to `/app/share/licenses/io.github.cagustinenriquez.ScreenRecLite/`.
- AppStream screenshots are required by Flathub; none are available yet.
- Verify `flatpak-builder` builds with the exact SDK and run the app on both
  an X11 (or XWayland) and a Wayland session, including a real recording.