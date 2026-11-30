"""Tests for v0.2.0 features: pc_fixups, lockfile, log tailing, bootstrap, and packaging."""

import zipfile
from pathlib import Path

from media_autobuild.builder import apply_pc_fixups
from media_autobuild.cli import main
from media_autobuild.config import BuildConfig
from media_autobuild.lock import LockedEntry, Lockfile
from media_autobuild.msys2 import Msys2Env, read_log_tail
from media_autobuild.packager import package_build
from media_autobuild.registry import RecipeRegistry


def test_apply_pc_fixups_idempotent(tmp_path: Path) -> None:
    pc_dir = tmp_path / "lib" / "pkgconfig"
    pc_dir.mkdir(parents=True)
    pc_file = pc_dir / "x265.pc"
    pc_file.write_text(
        "Name: x265\nLibs: -L${libdir} -lx265\nLibs.private: -lm\n",
        encoding="utf-8",
    )

    changed = apply_pc_fixups(tmp_path, {"x265.pc": ("-lstdc++", "-lpthread")})
    assert changed == [pc_file]
    content = pc_file.read_text(encoding="utf-8")
    assert "Libs.private: -lm -lstdc++ -lpthread" in content

    # Second call should be a no-op (idempotent)
    changed_again = apply_pc_fixups(tmp_path, {"x265.pc": ("-lstdc++", "-lpthread")})
    assert changed_again == []


def test_apply_pc_fixups_adds_libs_private_when_missing(tmp_path: Path) -> None:
    pc_dir = tmp_path / "lib" / "pkgconfig"
    pc_dir.mkdir(parents=True)
    pc_file = pc_dir / "libvmaf.pc"
    pc_file.write_text("Name: libvmaf\nLibs: -L${libdir} -lvmaf\n", encoding="utf-8")

    apply_pc_fixups(tmp_path, {"libvmaf.pc": ("-lstdc++",)})
    assert "Libs.private: -lstdc++" in pc_file.read_text(encoding="utf-8")


def test_lockfile_save_and_load_roundtrip(tmp_path: Path) -> None:
    lock_path = tmp_path / "media-autobuild.lock"
    lock = Lockfile(
        entries={
            "x264": LockedEntry(
                name="x264",
                url="https://code.videolan.org/videolan/x264.git",
                ref="HEAD",
                commit="deadbeef1234567890",
                locked_at="2026-11-30T00:00:00+00:00",
            )
        }
    )
    lock.save(lock_path)

    loaded = Lockfile.load(lock_path)
    assert loaded.commit_map() == {"x264": "deadbeef1234567890"}


def test_read_log_tail_limits_lines(tmp_path: Path) -> None:
    log_file = tmp_path / "fail.log"
    log_file.write_text("\n".join(f"line-{i}" for i in range(100)), encoding="utf-8")
    tail = read_log_tail(log_file, max_lines=40)
    lines = tail.splitlines()
    assert len(lines) == 40
    assert lines[0] == "line-60"
    assert lines[-1] == "line-99"


def test_bootstrap_dry_run_steps(tmp_path: Path) -> None:
    env = Msys2Env(tmp_path / "msys64")
    steps = env.bootstrap(dry_run=True)
    assert any("Download" in s for s in steps)
    assert any("pacman -Syu --noconfirm" in s for s in steps)
    assert main(["bootstrap", "--msys2-root", str(tmp_path / "msys64"), "--dry-run"]) == 0


def test_package_build_creates_portable_zip(tmp_path: Path) -> None:
    cfg = BuildConfig.from_profile("minimal")
    cfg.prefix_dir = tmp_path / "out"
    cfg.work_dir = tmp_path / "work"
    bin_dir = cfg.prefix_dir / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "ffmpeg.exe").write_bytes(b"MZ-fake-ffmpeg")
    (bin_dir / "ffprobe.exe").write_bytes(b"MZ-fake-ffprobe")

    out_zip = tmp_path / "portable.zip"
    res = package_build(
        cfg,
        base_dir=tmp_path,
        output_zip=out_zip,
        strip=False,
        verify=False,
    )
    assert out_zip.is_file()
    assert len(res.binaries) == 2
    with zipfile.ZipFile(out_zip) as zf:
        names = set(zf.namelist())
        assert {"ffmpeg.exe", "ffprobe.exe", "BUILD-INFO.txt"}.issubset(names)


def test_static_pc_fixups_declared_on_key_recipes() -> None:
    reg = RecipeRegistry.load_default()
    for name in ("x265", "srt", "vmaf", "libplacebo"):
        assert reg.get(name).build.pc_fixups
