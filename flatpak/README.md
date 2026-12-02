# Flatpak packaging

> [!WARNING]
> **Do not submit this packaging to Flathub as-is.**
>
> These manifest files were generated with AI assistance. Flathub's
> [Generative AI policy](https://docs.flathub.org/docs/for-app-authors/requirements#generative-ai-policy)
> prohibits manifests containing AI-generated or AI-assisted content — even
> when disclosed — and prohibits using AI tools or agents to generate or
> automate submission pull requests or review interactions. The packaging is
> fine for local or self-hosted Flatpak builds; a Flathub submission would
> need to be re-authored by a human from scratch.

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

## Flathub status

This packaging **cannot be submitted to Flathub as-is** (see the warning at
the top). Per Flathub's
[Generative AI policy](https://docs.flathub.org/docs/for-app-authors/requirements#generative-ai-policy),
manifests must not contain AI-generated or AI-assisted content — even if it
is disclosed — and submission pull requests and review interactions must not
be generated or automated by AI tools or agents.

A compliant submission would require a human maintainer to:

- re-author the manifest and auxiliary files from scratch, without
  AI-generated or AI-assisted content,
- record a demo video of the Flatpak build running on Linux (screen and
  system audio),
- open the pull request through the GitHub web interface against `new-pr`
  using Flathub's official checklist, including the AI disclosure and the
  attestation that no AI tools or agents were used for the submission or
  its review interactions.

For local or self-hosted distribution, the build instructions above apply
unchanged.