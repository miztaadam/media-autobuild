# media-autobuild

Declarative Windows (**MSYS2 / MinGW-w64**) media build suite in pure Python 3.11+.

Build static or shared **FFmpeg**, **mpv**, and 132 supporting codec, subtitle, filter, GPU, capture and
streaming libraries from clean, auditable TOML recipes — orchestrated by a topological DAG dependency resolver
and an interactive terminal wizard. The `ffmpeg-full` profile produces a self-contained `ffmpeg.exe` in the spirit
of the gyan.dev "full" builds: 103 library recipes behind 101 FFmpeg `--enable-*` switches, all
linked statically.

## Features

- **Zero runtime dependencies** — pure Python 3.11+ standard library (`tomllib`, `argparse`, `subprocess`, `concurrent.futures`).
- **134 declarative TOML recipes** — 87 built from upstream source, 47 backed by MSYS2's prebuilt *static* packages (see [Bundled Recipes](#bundled-recipes-134)).
- **Truly static binaries** — static builds link every library statically; `package --strict` proves it by auditing the PE import table (only Windows system DLLs allowed — no MinGW runtime, no `vulkan-1.dll`, no `OpenCL.dll`).
- **DAG dependency resolver** — Kahn's algorithm wave scheduling (parallelizes independent leaf builds), explicit DFS cycle detection, license ceiling enforcement (`lgpl` / `gpl` / `nonfree`), ASCII dependency tree, and Graphviz DOT export.
- **MSYS2 / MinGW-w64 native integration** — supports `ucrt64` (default), `mingw64`, and `clang64` subsystems with automatic Windows-to-POSIX path conversion, `PKG_CONFIG_PATH` wiring, `pacman --needed` dependency installation, and `doctor` diagnostics.
- **Incremental builds** — SHA-256 build fingerprinting (source revision + toolchain + flags + dependency hashes) skips unchanged recipes automatically.
- **Keep-going builds** — `build --keep-going` reports every failing recipe in one run and still builds everything that does not strictly need the failed ones.
- **Interactive wizard & presets** — guided setup with 6 built-in profiles and live DAG plan preview.
- **Custom recipe overlays** — drop your own `*.toml` recipes into `--recipes-dir` to add or override any library; a recipe can carry small helper files (a patch, a source file) inline in `[build.files]`.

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

# Inspect all 134 bundled recipes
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

## Fully static FFmpeg (gyan.dev "full" style)

```powershell
# Every GPL-compatible library, statically linked, redistributable (GPLv3)
media-autobuild build --profile ffmpeg-full --keep-going

# Zip the binaries and fail unless they are really self-contained
media-autobuild package --profile ffmpeg-full --strict
```

- `ffmpeg-full` builds FFmpeg only, with every library the GPL license ceiling allows. `full` adds mpv and the
  nonfree `fdk-aac` encoders (such a build must not be redistributed).
- Nothing is auto-detected: FFmpeg is configured with `--disable-autodetect` and each library is switched on by
  its recipe, so a stray MSYS2 package can never leak a DLL dependency into `ffmpeg.exe`.
- `--keep-going` keeps building after a recipe fails. A failed *optional* library is dropped from FFmpeg (and
  reported) instead of aborting the whole run; the command still exits non-zero.
- `package --strict` exits non-zero when a binary does not start, when FFmpeg silently dropped a requested
  `--enable-*` feature, or when a static binary imports any DLL that is not part of Windows itself.
- Hardware acceleration is compiled in but loaded at run time (NVENC/NVDEC/CUVID, AMF, QSV via libvpl, D3D11VA,
  D3D12VA, DXVA2, VA-API, Vulkan, OpenCL): the binary starts on machines without the matching driver.
- Vulkan stays optional at run time as well: static builds link a small stand-in for the Vulkan loader
  (`libvulkan-1.a`, built by the `vulkan` recipe) whose functions look themselves up in the system's
  `vulkan-1.dll` the first time they are called. Nothing imports the DLL, so the programs start on machines
  without a Vulkan runtime; where one is installed, FFmpeg's `libplacebo` filter and mpv's `--gpu-api=vulkan`
  use it. Without one they report that no Vulkan driver is available.
- A static mpv is built without the VapourSynth bridge (it needs the Python DLL) and without libavdevice inputs.

FFmpeg features that are deliberately not enabled:

| Feature | Reason |
| --- | --- |
| `schannel`, `openssl`, `mbedtls`, `libtls` | FFmpeg allows a single TLS backend; GnuTLS is used (it reads the Windows certificate store). |
| `gcrypt` | `gmp` already provides the RTMPE crypto. |
| `libmfx` | Mutually exclusive with `libvpl`, its successor. |
| `lv2`, `libjack`, `libopencv`, `libonnxruntime` | MSYS2 ships these as DLLs only, so they cannot be part of a static binary. |
| `libtensorflow`, `libopenvino`, `libtorch` | Not packaged for MSYS2. |
| `decklink`, `libklvanc` | Need the proprietary Blackmagic SDK / are Linux-only. |
| `libxevdb`, `libxeveb` | Baseline-profile variants of `libxevd` / `libxeve`; FFmpeg refuses both variants together. |
| `libmpeghdec` | Nonfree Fraunhofer MPEG-H decoder without an MSYS2 package; no recipe yet. |

## Built-in Profiles

| Profile | License | Targets | Recipes | Description |
| --- | --- | --- | --- | --- |
| `minimal` | `gpl` | `ffmpeg` | 7 | Lean FFmpeg with core H.264/HEVC/AV1/Opus codecs |
| `standard` | `gpl` | `ffmpeg`, `mpv` | 21 | Balanced FFmpeg + mpv with modern video, audio, and subtitle stack |
| `full` | `nonfree` | `ffmpeg`, `mpv`, `ripgrep`, `dssim`, `gifski`, `dovi_tool`, `hdr10plus_tool`, `jo`, `jq`, `faac`, `exhale`, `fdkaac`, `opus-tools`, `vorbis-tools`, `sox`, `mediainfo`, `svt-vp9`, `xvc`, `uvg266`, `jpegli`, `libavif`, `gpac`, `l-smash`, `x264`, `x265`, `aom`, `dav1d`, `svt-av1`, `svt-hevc`, `vvenc`, `vvdec`, `xavs2`, `davs2`, `xeve`, `xevd`, `oapv`, `svtjpegxs`, `libjxl`, `webp`, `flac`, `vmaf`, `mpeghdec`, `libaacs`, `libbdplus` | 134 | Everything: FFmpeg + mpv with every bundled library (incl. nonfree), plus the standalone tools |
| `streaming` | `nonfree` | `ffmpeg` | 11 | FFmpeg tuned for live streaming, NVENC, SRT, and quality benchmarking |
| `lgpl` | `lgpl` | `ffmpeg`, `mpv` | 21 | Redistributable LGPL-only FFmpeg + mpv without GPL/nonfree codecs |
| `ffmpeg-full` | `gpl` | `ffmpeg` | 104 | gyan.dev-style full static FFmpeg: every GPL-compatible library, nothing nonfree |

`full` and `ffmpeg-full` set `all_optional = true`, i.e. every library the license ceiling allows; the other
profiles list their libraries explicitly. Individual libraries can always be dropped with `disabled_deps` in
`media-autobuild.toml`.

## Bundled Recipes (134)

### Built from source (87)

| Recipe | Category | Build System | License | FFmpeg switch |
| --- | --- | --- | --- | --- |
| `ffmpeg` | application | autotools | LGPL-2.1-or-later | - |
| `mpv` | application | meson | LGPL-2.1-or-later | - |
| `audiotoolbox` | audio-codec | cmake | proprietary | `--enable-audiotoolbox` |
| `codec2` | audio-codec | custom | LGPL-2.1-only | `--enable-libcodec2` |
| `fdk-aac` | audio-codec | cmake | nonfree | `--enable-libfdk-aac` `--enable-libfdk-xhe-aac` |
| `flac` | audio-codec | cmake | BSD-3-Clause | - |
| `ilbc` | audio-codec | cmake | BSD-3-Clause | `--enable-libilbc` |
| `mpeghdec` | audio-codec | cmake | nonfree | `--enable-libmpeghdec` |
| `opus` | audio-codec | cmake | BSD-3-Clause | `--enable-libopus` |
| `vorbis` | audio-codec | cmake | BSD-3-Clause | `--enable-libvorbis` |
| `chromaprint` | audio-filter | cmake | LGPL-2.1-or-later | `--enable-chromaprint` |
| `flite` | audio-filter | custom | MIT-Festival | `--enable-libflite` |
| `pocketsphinx` | audio-filter | autotools | BSD-2-Clause | `--enable-pocketsphinx` |
| `soxr` | audio-filter | cmake | LGPL-2.1-or-later | `--enable-libsoxr` |
| `sphinxbase` | audio-filter | autotools | BSD-2-Clause | - |
| `whisper` | audio-filter | cmake | MIT | `--enable-whisper` |
| `sdl2` | device | cmake | Zlib | `--enable-sdl2` |
| `lensfun` | filter | cmake | LGPL-3.0-only | `--enable-liblensfun` |
| `leptonica` | filter | cmake | BSD-2-Clause | - |
| `opencolorio` | filter | cmake | BSD-3-Clause | `--enable-libopencolorio` |
| `qrencode` | filter | cmake | LGPL-2.1-or-later | `--enable-libqrencode` |
| `quirc` | filter | custom | ISC | `--enable-libquirc` |
| `tesseract` | filter | cmake | Apache-2.0 | `--enable-libtesseract` |
| `vidstab` | filter | cmake | GPL-2.0-or-later | `--enable-libvidstab` |
| `vmaf` | filter | meson | BSD-2-Clause-Patent | `--enable-libvmaf` |
| `zimg` | filter | autotools | WTFPL | `--enable-libzimg` |
| `decklink` | hwaccel | make | proprietary | `--enable-decklink` |
| `ffnvcodec` | hwaccel | make | MIT | `--enable-ffnvcodec` `--enable-nvenc` `--enable-nvdec` `--enable-cuvid` |
| `opencl` | hwaccel | cmake | Apache-2.0 | `--enable-opencl` |
| `astcenc` | image-codec | cmake | Apache-2.0 | `--enable-libastcenc` |
| `libjxl` | image-codec | cmake | BSD-3-Clause | `--enable-libjxl` |
| `webp` | image-codec | cmake | BSD-3-Clause | `--enable-libwebp` |
| `avisynth` | input | cmake | GPL-2.0-or-later | `--enable-avisynth` |
| `highway` | misc | cmake | Apache-2.0 OR BSD-3-Clause | - |
| `imath` | misc | cmake | BSD-3-Clause | - |
| `mediainfolib` | misc | cmake | BSD-2-Clause | - |
| `zenlib` | misc | cmake | Zlib | - |
| `librist` | network | meson | BSD-2-Clause AND Apache-2.0 AND MIT | `--enable-librist` |
| `rabbitmq-c` | network | cmake | MIT | `--enable-librabbitmq` |
| `srt` | network | cmake | MPL-2.0 | `--enable-libsrt` |
| `zeromq` | network | cmake | MPL-2.0 | `--enable-libzmq` |
| `libaacs` | plugin | custom | LGPL-2.1-or-later | - |
| `libbdplus` | plugin | custom | LGPL-2.1-or-later | - |
| `libplacebo` | rendering | meson | LGPL-2.1-or-later | `--enable-libplacebo` `--enable-vulkan` |
| `aribcaption` | subtitles | cmake | MIT | `--enable-libaribcaption` |
| `freetype` | subtitles | meson | FTL | `--enable-libfreetype` |
| `harfbuzz` | subtitles | meson | MIT | `--enable-libharfbuzz` |
| `libass` | subtitles | meson | ISC | `--enable-libass` |
| `dovi_tool` | tool | custom | MIT | - |
| `dssim` | tool | custom | AGPL-3.0-or-later | - |
| `exhale` | tool | cmake | LicenseRef-exhale | - |
| `faac` | tool | meson | LGPL-2.1-or-later | - |
| `fdkaac` | tool | cmake | nonfree | - |
| `gifski` | tool | custom | AGPL-3.0-or-later | - |
| `gpac` | tool | custom | LGPL-2.1-or-later | - |
| `hdr10plus_tool` | tool | custom | MIT | - |
| `jo` | tool | meson | GPL-2.0-or-later | - |
| `jpegli` | tool | cmake | BSD-3-Clause | - |
| `jq` | tool | autotools | MIT | - |
| `l-smash` | tool | custom | ISC | - |
| `libavif` | tool | cmake | BSD-2-Clause | - |
| `mediainfo` | tool | autotools | BSD-2-Clause | - |
| `opus-tools` | tool | autotools | BSD-2-Clause AND GPL-2.0-or-later | - |
| `ripgrep` | tool | custom | MIT OR Unlicense | - |
| `sox` | tool | autotools | GPL-2.0-or-later | - |
| `svt-vp9` | tool | cmake | BSD-2-Clause-Patent | `--enable-libsvtvp9` |
| `uvg266` | tool | cmake | BSD-3-Clause | - |
| `vorbis-tools` | tool | autotools | GPL-2.0-or-later | - |
| `xvc` | tool | cmake | LGPL-2.1-or-later | - |
| `aom` | video-codec | cmake | BSD-2-Clause | `--enable-libaom` |
| `dav1d` | video-codec | meson | BSD-2-Clause | `--enable-libdav1d` |
| `davs2` | video-codec | autotools | GPL-2.0-or-later | `--enable-libdavs2` |
| `lcevc-dec` | video-codec | cmake | BSD-3-Clause-Clear | `--enable-liblcevc-dec` |
| `oapv` | video-codec | cmake | BSD-3-Clause | `--enable-liboapv` |
| `obuparse` | video-codec | custom | ISC | - |
| `svt-av1` | video-codec | cmake | BSD-3-Clause-Clear | `--enable-libsvtav1` |
| `svt-hevc` | video-codec | cmake | BSD-2-Clause-Patent | `--enable-libsvthevc` |
| `svtjpegxs` | video-codec | cmake | BSD-2-Clause-Patent | `--enable-libsvtjpegxs` |
| `uavs3d` | video-codec | cmake | BSD-3-Clause | `--enable-libuavs3d` |
| `vpx` | video-codec | autotools | BSD-3-Clause | `--enable-libvpx` |
| `vvdec` | video-codec | cmake | BSD-3-Clause-Clear | `--enable-libvvdec` |
| `vvenc` | video-codec | cmake | BSD-3-Clause-Clear | `--enable-libvvenc` |
| `x264` | video-codec | autotools | GPL-2.0-or-later | `--enable-libx264` |
| `x265` | video-codec | cmake | GPL-2.0-or-later | `--enable-libx265` |
| `xavs2` | video-codec | autotools | GPL-2.0-or-later | `--enable-libxavs2` |
| `xevd` | video-codec | cmake | BSD-3-Clause | `--enable-libxevd` |
| `xeve` | video-codec | cmake | BSD-3-Clause | `--enable-libxeve` |

### Static libraries from MSYS2 packages (47)

These recipes use `system = "pacman"`: the library comes from MSYS2's prebuilt package (which ships a static
`.a`), is installed with the rest of the pacman dependencies and is linked statically. They take part in the
dependency graph and license ceiling like any other recipe, and a from-source recipe of the same name placed
in `--recipes-dir` overrides them.

| Recipe | Category | MSYS2 packages | License | FFmpeg switch |
| --- | --- | --- | --- | --- |
| `gme` | audio-codec | libgme, zlib | LGPL-2.1-or-later | `--enable-libgme` |
| `gsm` | audio-codec | gsm | TU-Berlin-2.0 | `--enable-libgsm` |
| `lame` | audio-codec | lame, mpg123 | LGPL-2.0-or-later | `--enable-libmp3lame` |
| `lc3` | audio-codec | liblc3 | Apache-2.0 | `--enable-liblc3` |
| `modplug` | audio-codec | libmodplug | Unlicense | `--enable-libmodplug` |
| `opencore-amr` | audio-codec | opencore-amr | Apache-2.0 | `--enable-libopencore-amrnb` `--enable-libopencore-amrwb` |
| `openmpt` | audio-codec | libopenmpt, mpg123, libvorbis, libogg, zlib | BSD-3-Clause | `--enable-libopenmpt` |
| `shine` | audio-codec | shine | LGPL-2.0-or-later | `--enable-libshine` |
| `speex` | audio-codec | speex | BSD-3-Clause | `--enable-libspeex` |
| `twolame` | audio-codec | twolame | LGPL-2.1-or-later | `--enable-libtwolame` |
| `vo-amrwbenc` | audio-codec | vo-amrwbenc | Apache-2.0 | `--enable-libvo-amrwbenc` |
| `bs2b` | audio-filter | libbs2b | MIT | `--enable-libbs2b` |
| `ladspa` | audio-filter | ladspa-sdk, dlfcn | LGPL-2.1-or-later | `--enable-ladspa` |
| `mysofa` | audio-filter | libmysofa, zlib | BSD-3-Clause | `--enable-libmysofa` |
| `rubberband` | audio-filter | rubberband, fftw, libsamplerate | GPL-2.0-or-later | `--enable-librubberband` |
| `snappy` | compression | snappy | BSD-3-Clause | `--enable-libsnappy` |
| `libcaca` | device | libcaca | WTFPL | `--enable-libcaca` |
| `openal` | device | openal | LGPL-2.0-or-later | `--enable-openal` |
| `cairo` | filter | cairo, gettext-runtime, libiconv | LGPL-2.1-or-later | `--enable-cairo` |
| `frei0r` | filter | frei0r-plugins | GPL-2.0-or-later | `--enable-frei0r` |
| `amf` | hwaccel | amf-headers | MIT | `--enable-amf` |
| `cuda-llvm` | hwaccel | clang | Apache-2.0 | `--enable-cuda-llvm` |
| `libva` | hwaccel | libva | MIT | `--enable-vaapi` |
| `libvpl` | hwaccel | libvpl | MIT | `--enable-libvpl` |
| `vulkan` | hwaccel | vulkan-headers, vulkan-loader, spirv-headers, shaderc | Apache-2.0 | `--enable-vulkan` |
| `lcms2` | image-codec | lcms2 | MIT | `--enable-lcms2` |
| `openjpeg` | image-codec | openjpeg2 | BSD-2-Clause | `--enable-libopenjpeg` |
| `libbluray` | input | libbluray, libxml2, gettext-runtime, libiconv | LGPL-2.1-or-later | `--enable-libbluray` |
| `libcdio` | input | libcdio-paranoia, libcdio, libiconv | GPL-3.0-or-later | `--enable-libcdio` |
| `libdvdnav` | input | libdvdnav | GPL-2.0-or-later | `--enable-libdvdnav` |
| `libdvdread` | input | libdvdread, libdvdcss | GPL-2.0-or-later | `--enable-libdvdread` |
| `vapoursynth` | input | vapoursynth | LGPL-2.1-or-later | `--enable-vapoursynth` |
| `gmp` | misc | gmp | LGPL-3.0-or-later | `--enable-gmp` |
| `curl` | network | curl | curl | `--enable-libcurl` |
| `gnutls` | network | gnutls, nettle, libtasn1, libidn2, libunistring, brotli, zstd, gmp | LGPL-2.1-or-later | - |
| `librtmp` | network | rtmpdump, gnutls, nettle | LGPL-2.1-or-later | `--enable-librtmp` |
| `libssh` | network | libssh, openssl, zlib | LGPL-2.1-or-later | `--enable-libssh` |
| `aribb24` | subtitles | aribb24, libpng, zlib | LGPL-3.0-or-later | `--enable-libaribb24` |
| `fontconfig` | subtitles | fontconfig, expat, gettext-runtime, libiconv | MIT | `--enable-libfontconfig` |
| `fribidi` | subtitles | fribidi | LGPL-2.1-or-later | `--enable-libfribidi` |
| `zvbi` | subtitles | zvbi, libpng, gettext-runtime, libiconv | LGPL-2.0-or-later | `--enable-libzvbi` |
| `kvazaar` | video-codec | kvazaar, crypto++ | BSD-3-Clause | `--enable-libkvazaar` |
| `openh264` | video-codec | openh264 | BSD-2-Clause | `--enable-libopenh264` |
| `rav1e` | video-codec | rav1e | BSD-2-Clause | `--enable-librav1e` |
| `theora` | video-codec | libtheora, libogg | BSD-3-Clause | `--enable-libtheora` |
| `xavs` | video-codec | xavs | GPL-2.0-or-later | `--enable-libxavs` |
| `xvid` | video-codec | xvidcore | GPL-2.0-or-later | `--enable-libxvid` |

## Testing

```powershell
py -m pytest
```

The **Full MSYS2 Build** GitHub Actions workflow builds a profile end to end on Windows, runs
`package --strict`, and then encodes test clips with the produced `ffmpeg.exe` using only `System32` on `PATH`.
It also runs the Vulkan paths (FFmpeg's Vulkan filters, its `libplacebo` filter, mpv's device listing) in three
situations: as the runner is, without a Vulkan runtime (the programs have to report that, not crash), and with a
loader DLL plus Mesa's software driver registered (Vulkan has to work).

## License

MIT — see [LICENSE](LICENSE).
