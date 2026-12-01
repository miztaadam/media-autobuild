"""Build configuration, profiles, and TOML persistence."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from media_autobuild.models import LicenseTier, Toolchain

DEFAULT_CONFIG_FILENAME = "media-autobuild.toml"


# Standalone command-line programs (recipes with category "tool") that the "full" profile builds
# next to FFmpeg and mpv, like media-autobuild_suite's standalone option.
TOOL_TARGETS: tuple[str, ...] = (
    "ripgrep",
    "dssim",
    "gifski",
    "dovi_tool",
    "hdr10plus_tool",
    "jo",
    "jq",
    "faac",
    "exhale",
    "fdkaac",
    "opus-tools",
    "vorbis-tools",
    "sox",
    "mediainfo",
    "svt-vp9",
    "xvc",
    "uvg266",
    "jpegli",
    "libavif",
    "gpac",
    "l-smash",
)

# Codec libraries whose own command-line programs (x264.exe, dav1d.exe, ...) the "full" profile
# also packages, like media-autobuild_suite's standalone option.
CODEC_PROGRAM_TARGETS: tuple[str, ...] = (
    "x264",
    "x265",
    "aom",
    "dav1d",
    "svt-av1",
    "svt-hevc",
    "vvenc",
    "vvdec",
    "xavs2",
    "davs2",
    "xeve",
    "xevd",
    "oapv",
    "svtjpegxs",
    "libjxl",
    "webp",
    "flac",
    "vmaf",
    "mpeghdec",
)

# Run-time plug-in DLLs (recipes with category "plugin"): shipped next to the programs, which load
# them when they need them.
PLUGIN_TARGETS: tuple[str, ...] = (
    "libaacs",
    "libbdplus",
)

PROFILES: dict[str, dict[str, object]] = {
    "minimal": {
        "description": "Lean FFmpeg with core H.264/HEVC/AV1/Opus codecs",
        "license": LicenseTier.GPL,
        "targets": ["ffmpeg"],
        "optional_deps": ["x264", "x265", "dav1d", "opus", "ffnvcodec"],
    },
    "standard": {
        "description": "Balanced FFmpeg + mpv with modern video, audio, and subtitle stack",
        "license": LicenseTier.GPL,
        "targets": ["ffmpeg", "mpv"],
        "optional_deps": [
            "ffnvcodec",
            "x264",
            "x265",
            "dav1d",
            "svt-av1",
            "vpx",
            "opus",
            "vorbis",
            "flac",
            "webp",
            "freetype",
            "harfbuzz",
            "libass",
            "libplacebo",
            "zimg",
            "soxr",
            "srt",
        ],
    },
    "full": {
        "description": "Everything: FFmpeg + mpv with every bundled library (incl. nonfree), plus the standalone tools",
        "license": LicenseTier.NONFREE,
        "targets": ["ffmpeg", "mpv", *TOOL_TARGETS, *CODEC_PROGRAM_TARGETS, *PLUGIN_TARGETS],
        "all_optional": True,
    },
    "streaming": {
        "description": "FFmpeg tuned for live streaming, NVENC, SRT, and quality benchmarking",
        "license": LicenseTier.NONFREE,
        "targets": ["ffmpeg"],
        "optional_deps": [
            "ffnvcodec",
            "x264",
            "x265",
            "svt-av1",
            "opus",
            "fdk-aac",
            "srt",
            "zimg",
            "vmaf",
        ],
    },
    "lgpl": {
        "description": "Redistributable LGPL-only FFmpeg + mpv without GPL/nonfree codecs",
        "license": LicenseTier.LGPL,
        "targets": ["ffmpeg", "mpv"],
        "optional_deps": [
            "ffnvcodec",
            "dav1d",
            "svt-av1",
            "aom",
            "vpx",
            "opus",
            "vorbis",
            "flac",
            "webp",
            "freetype",
            "harfbuzz",
            "libass",
            "libplacebo",
            "zimg",
            "soxr",
            "vmaf",
            "srt",
        ],
    },
    "ffmpeg-full": {
        "description": "gyan.dev-style full static FFmpeg: every GPL-compatible library, nothing nonfree",
        "license": LicenseTier.GPL,
        "targets": ["ffmpeg"],
        "all_optional": True,
    },
}


def default_jobs() -> int:
    return max(1, os.cpu_count() or 4)


@dataclass
class BuildConfig:
    """User configuration for a media-autobuild workspace."""

    toolchain: Toolchain = Toolchain.UCRT64
    license: LicenseTier = LicenseTier.GPL
    msys2_root: Path = field(default_factory=lambda: Path("C:/msys64"))
    work_dir: Path = field(default_factory=lambda: Path("work"))
    prefix_dir: Path = field(default_factory=lambda: Path("out"))
    log_dir: Path = field(default_factory=lambda: Path("logs"))
    recipes_dir: Path | None = None
    targets: list[str] = field(default_factory=lambda: ["ffmpeg"])
    optional_deps: list[str] = field(default_factory=list)
    # When true every optional dependency the license ceiling allows is enabled.
    all_optional: bool = False
    disabled_deps: list[str] = field(default_factory=list)
    jobs: int = field(default_factory=default_jobs)
    wave_parallelism: int = 2
    static_libs: bool = True
    strip_binaries: bool = True
    cflags: str = "-O2 -pipe"
    cxxflags: str = "-O2 -pipe"
    ldflags: str = ""
    install_pacman_deps: bool = True
    update_sources: bool = True

    @classmethod
    def from_profile(cls, profile_name: str) -> "BuildConfig":
        key = profile_name.strip().lower()
        if key not in PROFILES:
            valid = ", ".join(sorted(PROFILES))
            raise ValueError(f"Unknown profile '{profile_name}'. Valid profiles: {valid}")
        prof = PROFILES[key]
        return cls(
            license=prof["license"],  # type: ignore[arg-type]
            targets=list(prof["targets"]),  # type: ignore[arg-type]
            optional_deps=list(prof.get("optional_deps", [])),  # type: ignore[arg-type]
            all_optional=bool(prof.get("all_optional", False)),
            disabled_deps=list(prof.get("disabled_deps", [])),  # type: ignore[arg-type]
        )

    @classmethod
    def load(cls, path: Path) -> "BuildConfig":
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        build = raw.get("build", {})
        paths = raw.get("paths", {})
        selection = raw.get("selection", {})
        flags = raw.get("flags", {})

        recipes_dir_val = paths.get("recipes_dir")
        return cls(
            toolchain=Toolchain(build.get("toolchain", Toolchain.UCRT64.value)),
            license=LicenseTier(build.get("license", LicenseTier.GPL.value)),
            jobs=int(build.get("jobs", default_jobs())),
            wave_parallelism=int(build.get("wave_parallelism", 2)),
            static_libs=bool(build.get("static_libs", True)),
            strip_binaries=bool(build.get("strip_binaries", True)),
            install_pacman_deps=bool(build.get("install_pacman_deps", True)),
            update_sources=bool(build.get("update_sources", True)),
            msys2_root=Path(paths.get("msys2_root", "C:/msys64")),
            work_dir=Path(paths.get("work_dir", "work")),
            prefix_dir=Path(paths.get("prefix_dir", "out")),
            log_dir=Path(paths.get("log_dir", "logs")),
            recipes_dir=Path(recipes_dir_val) if recipes_dir_val else None,
            targets=list(selection.get("targets", ["ffmpeg"])),
            optional_deps=list(selection.get("optional_deps", [])),
            all_optional=bool(selection.get("all_optional", False)),
            disabled_deps=list(selection.get("disabled_deps", [])),
            cflags=str(flags.get("cflags", "-O2 -pipe")),
            cxxflags=str(flags.get("cxxflags", "-O2 -pipe")),
            ldflags=str(flags.get("ldflags", "")),
        )

    def to_toml(self) -> str:
        """Serialize configuration to a human-readable TOML document."""

        def _q(val: str) -> str:
            escaped = val.replace("\\", "\\\\").replace('"', '\\"')
            return f'"{escaped}"'

        def _arr(items: list[str]) -> str:
            if not items:
                return "[]"
            if len(items) <= 4:
                return "[" + ", ".join(_q(x) for x in items) + "]"
            body = ",\n".join(f"    {_q(x)}" for x in items)
            return f"[\n{body},\n]"

        def _b(val: bool) -> str:
            return "true" if val else "false"

        lines = [
            "# media-autobuild configuration",
            "",
            "[build]",
            f"toolchain = {_q(self.toolchain.value)}",
            f"license = {_q(self.license.value)}",
            f"jobs = {self.jobs}",
            f"wave_parallelism = {self.wave_parallelism}",
            f"static_libs = {_b(self.static_libs)}",
            f"strip_binaries = {_b(self.strip_binaries)}",
            f"install_pacman_deps = {_b(self.install_pacman_deps)}",
            f"update_sources = {_b(self.update_sources)}",
            "",
            "[paths]",
            f"msys2_root = {_q(self.msys2_root.as_posix())}",
            f"work_dir = {_q(self.work_dir.as_posix())}",
            f"prefix_dir = {_q(self.prefix_dir.as_posix())}",
            f"log_dir = {_q(self.log_dir.as_posix())}",
        ]
        if self.recipes_dir is not None:
            lines.append(f"recipes_dir = {_q(self.recipes_dir.as_posix())}")
        lines.extend(
            [
                "",
                "[selection]",
                f"targets = {_arr(self.targets)}",
                f"optional_deps = {_arr(self.optional_deps)}",
                f"all_optional = {_b(self.all_optional)}",
                f"disabled_deps = {_arr(self.disabled_deps)}",
                "",
                "[flags]",
                f"cflags = {_q(self.cflags)}",
                f"cxxflags = {_q(self.cxxflags)}",
                f"ldflags = {_q(self.ldflags)}",
                "",
            ]
        )
        return "\n".join(lines)

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.to_toml(), encoding="utf-8")
        return path

    def resolved_work_dir(self, base: Path | None = None) -> Path:
        return self.work_dir if self.work_dir.is_absolute() else (base or Path.cwd()) / self.work_dir

    def resolved_prefix_dir(self, base: Path | None = None) -> Path:
        return (
            self.prefix_dir
            if self.prefix_dir.is_absolute()
            else (base or Path.cwd()) / self.prefix_dir
        )

    def resolved_log_dir(self, base: Path | None = None) -> Path:
        return self.log_dir if self.log_dir.is_absolute() else (base or Path.cwd()) / self.log_dir
