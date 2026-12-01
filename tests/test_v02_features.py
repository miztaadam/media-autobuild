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


def test_apply_pc_replacements_idempotent(tmp_path: Path) -> None:
    from media_autobuild.builder import apply_pc_replacements

    pc_dir = tmp_path / "lib" / "pkgconfig"
    pc_dir.mkdir(parents=True)
    pc_file = pc_dir / "libplacebo.pc"
    pc_file.write_text(
        "Name: libplacebo\nRequires.private: shaderc, spirv-cross-c-shared, lcms2\n",
        encoding="utf-8",
    )

    repl = {"libplacebo.pc": {"shaderc": "shaderc_combined", "spirv-cross-c-shared": "spirv-cross-c"}}
    changed = apply_pc_replacements(tmp_path, repl)
    assert changed == [pc_file]
    content = pc_file.read_text(encoding="utf-8")
    assert "Requires.private: shaderc_combined, spirv-cross-c, lcms2" in content

    # Second call must be a no-op (must not turn shaderc_combined into shaderc_combined_combined)
    assert apply_pc_replacements(tmp_path, repl) == []

    # Verify x265.pc -lgcc_s stripping (avoids _Unwind_Resume collision with static libgcc_eh.a)
    x265_pc = pc_dir / "x265.pc"
    x265_pc.write_text("Name: x265\nLibs.private: -lstdc++ -lgcc_s -lgcc -lpthread\n", encoding="utf-8")
    x265_repl = RecipeRegistry.load_default().get("x265").build.pc_replacements
    assert apply_pc_replacements(tmp_path, x265_repl) == [x265_pc]
    x265_text = x265_pc.read_text(encoding="utf-8")
    assert "-lgcc_s" not in x265_text
    assert "-lgcc" in x265_text
    # Verify global sanitize_static_pc_files strips -lgcc_s from any installed .pc (e.g. srt.pc)
    from media_autobuild.builder import sanitize_static_pc_files

    srt_pc = pc_dir / "srt.pc"
    srt_pc.write_text(
        "Name: srt\nLibs.private: -lstdc++ -lmingw32 -lgcc_s -lgcc -lkernel32\n",
        encoding="utf-8",
    )
    assert sanitize_static_pc_files(tmp_path) == [srt_pc]
    srt_text = srt_pc.read_text(encoding="utf-8")
    assert "-lgcc_s" not in srt_text
    assert "-lgcc" in srt_text
    assert sanitize_static_pc_files(tmp_path) == []


def test_static_and_shared_linker_flags_for_ffmpeg_and_mpv(tmp_path: Path) -> None:
    from media_autobuild.builder import BuildEngine
    from media_autobuild.models import Toolchain

    reg = RecipeRegistry.load_default()

    # Static UCRT64 build
    cfg = BuildConfig.from_profile("standard")
    cfg.toolchain = Toolchain.UCRT64
    cfg.static_libs = True
    engine = BuildEngine(cfg, base_dir=tmp_path)

    ff_cmds = "\n".join(engine.render_commands(reg.get("ffmpeg"), tmp_path / "src", tmp_path / "bld", []))
    assert "--pkg-config-flags=--static" in ff_cmds
    assert "--enable-static" in ff_cmds
    assert "--extra-cflags=-DLIBXML_STATIC" in ff_cmds
    assert "--extra-ldflags='-static -static-libgcc -static-libstdc++'" in ff_cmds
    assert "--extra-libs='-lstdc++ -lpthread -lm'" in ff_cmds

    mpv_cmds = "\n".join(engine.render_commands(reg.get("mpv"), tmp_path / "src", tmp_path / "bld", []))
    assert "-Dprefer_static=true" in mpv_cmds
    assert "\"-Dc_link_args=['-static','-static-libgcc','-static-libstdc++']\"" in mpv_cmds
    assert "\"-Dcpp_link_args=['-static','-static-libgcc','-static-libstdc++']\"" in mpv_cmds

    # Static CLANG64 build uses -static without -static-libstdc++
    cfg_clang = BuildConfig.from_profile("minimal")
    cfg_clang.toolchain = Toolchain.CLANG64
    cfg_clang.static_libs = True
    clang_cmds = "\n".join(
        BuildEngine(cfg_clang, base_dir=tmp_path).render_commands(
            reg.get("ffmpeg"), tmp_path / "src", tmp_path / "bld", []
        )
    )
    assert "--extra-ldflags='-static'" in clang_cmds

    # Shared build switches to --enable-shared and -Dprefer_static=false
    cfg_shared = BuildConfig.from_profile("standard")
    cfg_shared.static_libs = False
    shared_engine = BuildEngine(cfg_shared, base_dir=tmp_path)
    ff_shared = "\n".join(
        shared_engine.render_commands(reg.get("ffmpeg"), tmp_path / "src", tmp_path / "bld", [])
    )
    assert "--enable-shared" in ff_shared
    assert "--extra-ldflags='-static" not in ff_shared

    mpv_shared = "\n".join(
        shared_engine.render_commands(reg.get("mpv"), tmp_path / "src", tmp_path / "bld", [])
    )
    assert "-Dprefer_static=false" in mpv_shared
    assert "-Dc_link_args=" not in mpv_shared


def _make_minimal_pe64(dll_names: list[str]) -> bytes:
    """Construct a minimal valid PE32+ (x64) binary importing the given DLL names."""
    import struct

    buf = bytearray(0x600)
    buf[0:2] = b"MZ"
    pe_off = 0x80
    struct.pack_into("<I", buf, 0x3C, pe_off)
    buf[pe_off : pe_off + 4] = b"PE\x00\x00"
    # COFF header: 1 section, optional header size = 240 (0xF0)
    struct.pack_into("<HHIIIHH", buf, pe_off + 4, 0x8664, 1, 0, 0, 0, 0xF0, 0x22)
    opt_off = pe_off + 24
    # PE32+ magic = 0x20B; DataDirectory at opt_off + 112; Import Table = entry 1 (+8)
    struct.pack_into("<H", buf, opt_off, 0x20B)
    import_rva = 0x2000
    struct.pack_into("<II", buf, opt_off + 112 + 8, import_rva, (len(dll_names) + 1) * 20)

    # Single .idata section mapped at RVA 0x2000, raw offset 0x200, size 0x400
    sec_off = opt_off + 0xF0
    buf[sec_off : sec_off + 8] = b".idata\x00\x00"
    struct.pack_into("<IIII", buf, sec_off + 8, 0x400, 0x2000, 0x400, 0x200)

    desc_off = 0x200
    str_off = 0x200 + (len(dll_names) + 1) * 20
    for idx, name in enumerate(dll_names):
        name_rva = 0x2000 + (str_off - 0x200)
        struct.pack_into("<IIIII", buf, desc_off + idx * 20, 0, 0, 0, name_rva, 0)
        raw = name.encode("ascii") + b"\x00"
        buf[str_off : str_off + len(raw)] = raw
        str_off += len(raw)
    return bytes(buf)


def test_pe_import_audit_and_selective_dll_bundling(tmp_path: Path) -> None:
    from media_autobuild.packager import find_non_system_dlls, inspect_dll_dependencies

    pe_bytes = _make_minimal_pe64(["KERNEL32.dll", "ucrtbase.dll", "libgcc_s_seh-1.dll", "zlib1.dll"])
    exe_path = tmp_path / "sample.exe"
    exe_path.write_bytes(pe_bytes)

    all_dlls = inspect_dll_dependencies(exe_path)
    assert all_dlls == ["KERNEL32.dll", "ucrtbase.dll", "libgcc_s_seh-1.dll", "zlib1.dll"]
    assert find_non_system_dlls(all_dlls) == ["libgcc_s_seh-1.dll", "zlib1.dll"]

    # Package with static_libs=True -> flags non_system_dlls and does not bundle them
    cfg = BuildConfig.from_profile("minimal")
    cfg.prefix_dir = tmp_path / "out"
    cfg.work_dir = tmp_path / "work"
    cfg.msys2_root = tmp_path / "msys64"
    (cfg.msys2_root / "usr" / "bin").mkdir(parents=True)
    (cfg.msys2_root / "usr" / "bin" / "bash.exe").write_bytes(b"")
    mingw_bin = cfg.msys2_root / "ucrt64" / "bin"
    mingw_bin.mkdir(parents=True)
    (mingw_bin / "libgcc_s_seh-1.dll").write_bytes(b"fake-gcc-dll")
    (mingw_bin / "zlib1.dll").write_bytes(b"fake-zlib-dll")
    (mingw_bin / "unused-other.dll").write_bytes(b"should-not-be-bundled")

    bin_dir = cfg.prefix_dir / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "ffmpeg.exe").write_bytes(pe_bytes)

    res_static = package_build(
        cfg,
        base_dir=tmp_path,
        output_zip=tmp_path / "static.zip",
        strip=False,
        verify=False,
    )
    assert res_static.non_system_dlls == {"ffmpeg.exe": ["libgcc_s_seh-1.dll", "zlib1.dll"]}
    assert res_static.dlls == []

    # Package with include_dlls=True -> selectively bundles ONLY the required MSYS2 DLLs
    res_shared = package_build(
        cfg,
        base_dir=tmp_path,
        output_zip=tmp_path / "shared.zip",
        strip=False,
        verify=False,
        include_dlls=True,
    )
    bundled_names = sorted(d.name for d in res_shared.dlls)
    assert bundled_names == ["libgcc_s_seh-1.dll", "zlib1.dll"]

