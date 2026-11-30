# media-autobuild

Declarative Windows (**MSYS2 / MinGW-w64**) media build suite in pure Python 3.11+.

Build static or shared **FFmpeg**, **mpv**, and 21 supporting codec, subtitle, filter, GPU rendering, and streaming libraries from clean, auditable TOML recipes — orchestrated by a topological DAG dependency resolver and an interactive terminal wizard.

## Features

- **Zero runtime dependencies** — pure Python 3.11+ standard library (`tomllib`, `argparse`, `subprocess`, `concurrent.futures`).
- **23 declarative TOML recipes** — `ffmpeg`, `mpv`, `x264`, `x265`, `dav1d`, `svt-av1`, `aom`, `vpx`, `opus`, `vorbis`, `fdk-aac`, `flac`, `webp`, `freetype`, `harfbuzz`, `libass`, `libplacebo`, `zimg`, `soxr`, `vidstab`, `vmaf`, `srt`, and `ffnvcodec`.
- **DAG dependency resolver** — Kahn's algorithm wave scheduling (parallelizes independent leaf builds), explicit DFS cycle detection, license ceiling enforcement (`lgpl` / `gpl` / `nonfree`), ASCII dependency tree, and Graphviz DOT export.
- **MSYS2 / MinGW-w64 native integration** — supports `ucrt64` (default), `mingw64`, and `clang64` subsystems with automatic Windows-to-POSIX path conversion, `PKG_CONFIG_PATH` wiring, `pacman --needed` dependency installation, and `doctor` diagnostics.
- **Incremental builds** — SHA-256 build fingerprinting (source revision + toolchain + flags + dependency hashes) skips unchanged recipes automatically.
- **Interactive wizard & presets** — guided setup with 5 built-in profiles (`minimal`, `standard`, `full`, `streaming`, `lgpl`) and live DAG plan preview.
- **Custom recipe overlays** — drop your own `*.toml` recipes into `--recipes-dir` to add or override any library.

## Quick Start

### Prerequisites
- Windows 10/11 with [MSYS2](https://www.msys2.org/) installed (default `C:\msys64`)
- Python 3.11+ and `git`

### Install

**Option A — Standalone Windows `.exe` (no Python required)**  
Download `media-autobuild-windows-x86_64.exe` from the [GitHub Releases](https://github.com/miztaadam/media-autobuild/releases/latest) page.

**Option B — Install via `pip` directly from GitHub**

```powershell
py -m pip install git+https://github.com/miztaadam/media-autobuild.git
```

**Option C — Local editable install (development)**

```powershell
git clone https://github.com/miztaadam/media-autobuild.git
cd media-autobuild
py -m pip install -e ".[dev]"
```

### Usage

```powershell
# Launch the interactive setup wizard
media-autobuild wizard

# Or generate a config file from a profile
media-autobuild init --profile standard

# Inspect all 23 bundled recipes
media-autobuild recipes
media-autobuild recipes ffmpeg

# Preview the resolved DAG build waves, tree, and pacman deps
media-autobuild plan --profile full --pacman
media-autobuild plan --profile full --dot > graph.dot

# Dry-run a build to inspect every generated MSYS2 bash command
media-autobuild build --profile full --dry-run --verbose

# Check MSYS2/MinGW-w64 toolchain health (or auto-bootstrap on a fresh PC)
media-autobuild doctor
media-autobuild bootstrap

# Pin exact upstream git SHAs for reproducible builds
media-autobuild lock --profile full

# Run the real build (uses media-autobuild.toml & media-autobuild.lock if present)
media-autobuild build --stream

# Strip, verify, and zip built binaries into a portable archive
media-autobuild package
```

Both `media-autobuild` and the short alias `mab` are installed as CLI entry points.

## Built-in Profiles

| Profile | License | Targets | Description |
| --- | --- | --- | --- |
| `minimal` | `gpl` | `ffmpeg` | Lean FFmpeg with H.264, HEVC, AV1 (dav1d), Opus, and NVENC |
| `standard` | `gpl` | `ffmpeg`, `mpv` | Balanced FFmpeg + mpv with modern video, audio, subtitle, and GPU stack |
| `full` | `nonfree` | `ffmpeg`, `mpv` | All 23 recipes including `fdk-aac`, `aom`, `vidstab`, and `vmaf` |
| `streaming` | `nonfree` | `ffmpeg` | Live streaming focus: NVENC, x264/x265/SVT-AV1, Opus, FDK-AAC, SRT, VMAF |
| `lgpl` | `lgpl` | `ffmpeg`, `mpv` | Redistributable LGPL-only build excluding GPL/nonfree codecs |

## Bundled Recipes (23)

| Recipe | Category | Build System | License |
| --- | --- | --- | --- |
| `ffmpeg` | application | autotools | LGPL-2.1-or-later |
| `mpv` | application | meson | LGPL-2.1-or-later |
| `ffnvcodec` | hwaccel | make | MIT |
| `x264` | video-codec | autotools | GPL-2.0-or-later |
| `x265` | video-codec | cmake | GPL-2.0-or-later |
| `dav1d` | video-codec | meson | BSD-2-Clause |
| `svt-av1` | video-codec | cmake | BSD-3-Clause-Clear |
| `aom` | video-codec | cmake | BSD-2-Clause |
| `vpx` | video-codec | autotools | BSD-3-Clause |
| `opus` | audio-codec | meson | BSD-3-Clause |
| `vorbis` | audio-codec | cmake | BSD-3-Clause |
| `fdk-aac` | audio-codec | cmake | nonfree |
| `flac` | audio-codec | cmake | BSD-3-Clause |
| `webp` | image-codec | cmake | BSD-3-Clause |
| `freetype` | subtitles | meson | FTL |
| `harfbuzz` | subtitles | meson | MIT |
| `libass` | subtitles | meson | ISC |
| `libplacebo` | rendering | meson | LGPL-2.1-or-later |
| `zimg` | filter | autotools | WTFPL |
| `soxr` | audio-filter | cmake | LGPL-2.1-or-later |
| `vidstab` | filter | cmake | GPL-2.0-or-later |
| `vmaf` | filter | meson | BSD-2-Clause-Patent |
| `srt` | network | cmake | MPL-2.0 |

## Testing

```powershell
py -m pytest
```

## License

MIT — see [LICENSE](LICENSE).
