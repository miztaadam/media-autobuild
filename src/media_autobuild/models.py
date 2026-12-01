"""Core data models for media-autobuild."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Literal


class Toolchain(str, Enum):
    """Supported MSYS2/MinGW-w64 environments."""

    UCRT64 = "ucrt64"
    MINGW64 = "mingw64"
    CLANG64 = "clang64"

    @property
    def msystem(self) -> str:
        return self.value.upper()

    @property
    def mingw_prefix(self) -> str:
        mapping = {
            Toolchain.UCRT64: "mingw-w64-ucrt-x86_64",
            Toolchain.MINGW64: "mingw-w64-x86_64",
            Toolchain.CLANG64: "mingw-w64-clang-x86_64",
        }
        return mapping[self]

    @property
    def sysroot_subdir(self) -> str:
        return self.value

    @property
    def host_triplet(self) -> str:
        return "x86_64-w64-mingw32"


class LicenseTier(str, Enum):
    """Allowed license ceiling for a build."""

    LGPL = "lgpl"
    GPL = "gpl"
    NONFREE = "nonfree"

    def allows(self, recipe_license: str) -> bool:
        """Return True if this license tier permits building a recipe with recipe_license."""
        tier = classify_license(recipe_license)
        rank = {LicenseTier.LGPL: 0, LicenseTier.GPL: 1, LicenseTier.NONFREE: 2}
        return rank[self] >= rank[tier]


def classify_license(license_str: str) -> LicenseTier:
    """Classify an SPDX-like license identifier into lgpl / gpl / nonfree."""
    norm = license_str.strip().lower()
    if any(tok in norm for tok in ("nonfree", "non-free", "fdk-aac", "proprietary")):
        return LicenseTier.NONFREE
    if "lgpl" in norm:
        return LicenseTier.LGPL
    if "gpl" in norm:
        return LicenseTier.GPL
    # Permissive licenses (MIT, BSD, ISC, Apache, MPL, Zlib, FTL, WTFPL) are LGPL-compatible.
    return LicenseTier.LGPL


BuildSystem = Literal["autotools", "cmake", "meson", "make", "custom", "pacman"]


@dataclass(frozen=True)
class SourceSpec:
    """Where and how to fetch a recipe's source tree."""

    # "pacman" means the library is provided prebuilt by MSYS2 packages (no source fetch).
    type: Literal["git", "tarball", "pacman"]
    url: str = ""
    ref: str = "HEAD"
    sha256: str = ""
    subdir: str = ""
    shallow: bool = True
    submodules: bool = False
    # Alternative clone URLs of the same repository, tried in order when ``url`` cannot be reached.
    mirrors: tuple[str, ...] = ()


@dataclass(frozen=True)
class BuildSpec:
    """How to configure, compile, and install a recipe."""

    system: BuildSystem
    configure_flags: tuple[str, ...] = ()
    cmake_flags: tuple[str, ...] = ()
    meson_flags: tuple[str, ...] = ()
    make_flags: tuple[str, ...] = ()
    install_flags: tuple[str, ...] = ()
    pre_configure: tuple[str, ...] = ()
    post_install: tuple[str, ...] = ()
    custom_commands: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    out_of_tree: bool = True
    # Small auxiliary files (a patch, a helper source file) written verbatim into the recipe's
    # build directory before its first command runs; commands reach them as "{build}/<name>".
    files: dict[str, str] = field(default_factory=dict)
    # Map from optional dependency name -> extra configure/cmake/meson flags injected when active.
    dep_flags: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Map from optional dependency name -> extra commands run after pre_configure when it is active
    # (e.g. applying the source patch a library needs).
    dep_pre_configure: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Extra flags injected when license tier is gpl or nonfree (used by ffmpeg/mpv).
    gpl_flags: tuple[str, ...] = ()
    nonfree_flags: tuple[str, ...] = ()
    # Extra flags injected based on config.static_libs (True -> static_flags, False -> shared_flags).
    static_flags: tuple[str, ...] = ()
    shared_flags: tuple[str, ...] = ()
    # Static pkg-config Libs.private fixups: {"foo.pc": ("-lstdc++", "-lws2_32")}
    pc_fixups: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Static pkg-config token replacements: {"libplacebo.pc": {"shaderc": "shaderc_combined"}}
    pc_replacements: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass(frozen=True)
class Recipe:
    """A declarative TOML build recipe."""

    name: str
    version: str
    description: str
    category: str
    license: str
    homepage: str
    source: SourceSpec
    build: BuildSpec
    deps: tuple[str, ...] = ()
    optional_deps: tuple[str, ...] = ()
    pacman_deps: tuple[str, ...] = ()
    produces: tuple[str, ...] = ()
    recipe_path: Path | None = None

    @property
    def license_tier(self) -> LicenseTier:
        return classify_license(self.license)


class BuildStatus(str, Enum):
    BUILT = "built"
    SKIPPED = "skipped"
    DRY_RUN = "dry-run"
    FAILED = "failed"


@dataclass
class BuildStepResult:
    """Outcome of building a single recipe."""

    recipe: str
    status: BuildStatus
    duration_sec: float = 0.0
    log_path: Path | None = None
    message: str = ""
    commands: list[str] = field(default_factory=list)
    log_tail: str = ""


@dataclass
class BuildSummary:
    """Aggregated outcome of a full build run."""

    results: list[BuildStepResult] = field(default_factory=list)
    total_duration_sec: float = 0.0

    @property
    def ok(self) -> bool:
        return all(r.status != BuildStatus.FAILED for r in self.results)

    @property
    def failed(self) -> list[BuildStepResult]:
        return [r for r in self.results if r.status == BuildStatus.FAILED]
