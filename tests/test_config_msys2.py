"""Tests for configuration persistence, profiles, and MSYS2 path/env translation."""

from pathlib import Path

import pytest

from media_autobuild.config import CODEC_PROGRAM_TARGETS, PLUGIN_TARGETS, PROFILES, TOOL_TARGETS, BuildConfig
from media_autobuild.models import LicenseTier, Toolchain
from media_autobuild.msys2 import Msys2Env, msys_to_win_path, win_to_msys_path


def test_config_roundtrip_toml(tmp_path: Path) -> None:
    cfg = BuildConfig.from_profile("full")
    cfg.toolchain = Toolchain.CLANG64
    cfg.jobs = 12
    cfg.disabled_deps = ["aom"]
    cfg.recipes_dir = Path("custom_recipes")

    out = tmp_path / "media-autobuild.toml"
    cfg.save(out)

    loaded = BuildConfig.load(out)
    assert loaded.toolchain == Toolchain.CLANG64
    assert loaded.license == LicenseTier.NONFREE
    assert loaded.jobs == 12
    assert loaded.targets == ["ffmpeg", "mpv", *TOOL_TARGETS, *CODEC_PROGRAM_TARGETS, *PLUGIN_TARGETS]
    assert loaded.all_optional is True
    assert loaded.disabled_deps == ["aom"]
    assert loaded.recipes_dir == Path("custom_recipes")


def test_all_profiles_load_cleanly() -> None:
    for name in PROFILES:
        cfg = BuildConfig.from_profile(name)
        assert cfg.targets


def test_full_profiles_enable_every_optional_library(tmp_path: Path) -> None:
    full = BuildConfig.from_profile("full")
    assert full.all_optional and full.license == LicenseTier.NONFREE
    assert full.targets == ["ffmpeg", "mpv", *TOOL_TARGETS, *CODEC_PROGRAM_TARGETS, *PLUGIN_TARGETS]

    ff = BuildConfig.from_profile("ffmpeg-full")
    assert ff.all_optional and ff.license == LicenseTier.GPL
    assert ff.targets == ["ffmpeg"]

    # Explicit selections keep working and do not switch everything on.
    std = BuildConfig.from_profile("standard")
    assert not std.all_optional and "x264" in std.optional_deps

    out = tmp_path / "cfg.toml"
    ff.save(out)
    assert "all_optional = true" in out.read_text(encoding="utf-8")
    assert BuildConfig.load(out).all_optional is True


def test_unknown_profile_raises() -> None:
    with pytest.raises(ValueError):
        BuildConfig.from_profile("nonexistent")


def test_win_msys_path_conversion() -> None:
    assert win_to_msys_path(r"C:\msys64\ucrt64\bin") == "/c/msys64/ucrt64/bin"
    assert win_to_msys_path("D:/work/out") == "/d/work/out"
    assert win_to_msys_path("C:") == "/c"
    assert msys_to_win_path("/c/work/out") == Path("C:/work/out")


def test_msys2_build_env_sets_toolchain_and_pkgconfig(tmp_path: Path) -> None:
    msys = Msys2Env(Path("C:/msys64"), toolchain=Toolchain.UCRT64)
    env = msys.build_env(tmp_path / "out")
    assert env["MSYSTEM"] == "UCRT64"
    assert env["CHERE_INVOKING"] == "1"
    assert "/ucrt64/lib/pkgconfig" in env["PKG_CONFIG_PATH"]
    assert "/ucrt64/bin" in env["PATH"]
    argv = msys.format_bash_command("echo hi", env=env)
    assert "export PKG_CONFIG_PATH=" in argv[-1]
    assert "&& echo hi" in argv[-1]
