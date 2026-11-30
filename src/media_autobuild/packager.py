"""Post-build binary stripping, DLL bundling, smoke verification, and zip packaging."""

from __future__ import annotations

import shutil
import subprocess
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from media_autobuild.config import BuildConfig
from media_autobuild.msys2 import Msys2Env, win_to_msys_path

SYSTEM_DLL_PREFIXES = (
    "api-ms-win-",
    "ext-ms-win-",
)
WINDOWS_SYSTEM_DLLS = {
    "advapi32.dll",
    "avicap32.dll",
    "bcrypt.dll",
    "cfgmgr32.dll",
    "comctl32.dll",
    "comdlg32.dll",
    "crypt32.dll",
    "d3d11.dll",
    "d3d9.dll",
    "dwmapi.dll",
    "dxgi.dll",
    "dxva2.dll",
    "gdi32.dll",
    "imm32.dll",
    "iphlpapi.dll",
    "kernel32.dll",
    "mfplat.dll",
    "mfuuid.dll",
    "msvcrt.dll",
    "ncrypt.dll",
    "ntdll.dll",
    "ole32.dll",
    "oleaut32.dll",
    "opengl32.dll",
    "psapi.dll",
    "rpcrt4.dll",
    "secur32.dll",
    "setupapi.dll",
    "shell32.dll",
    "shlwapi.dll",
    "strmiids.dll",
    "ucrtbase.dll",
    "user32.dll",
    "uxtheme.dll",
    "version.dll",
    "vulkan-1.dll",
    "winmm.dll",
    "ws2_32.dll",
}


@dataclass
class PackageResult:
    archive_path: Path
    binaries: list[Path] = field(default_factory=list)
    dlls: list[Path] = field(default_factory=list)
    verified: dict[str, bool] = field(default_factory=dict)


def discover_binaries(prefix_dir: Path) -> list[Path]:
    """Find built executables inside `<prefix_dir>/bin`."""
    bin_dir = prefix_dir / "bin"
    if not bin_dir.is_dir():
        return []
    return sorted(
        p for p in bin_dir.iterdir() if p.is_file() and p.suffix.lower() in (".exe", ".com")
    )


def verify_binary(binary: Path) -> bool:
    """Run a quick `-version` / `--version` check on a built executable."""
    flag = "-version" if binary.stem.lower() in ("ffmpeg", "ffprobe", "ffplay") else "--version"
    try:
        proc = subprocess.run([str(binary), flag], capture_output=True, text=True, timeout=15)
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def package_build(
    config: BuildConfig,
    *,
    base_dir: Path | None = None,
    output_zip: Path | None = None,
    strip: bool = True,
    verify: bool = True,
    include_dlls: bool = False,
    dry_run: bool = False,
) -> PackageResult:
    """Strip, verify, and zip built media binaries into a portable archive."""
    root = base_dir or Path.cwd()
    prefix_dir = config.resolved_prefix_dir(root)
    binaries = discover_binaries(prefix_dir)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    archive = output_zip or (root / f"media-autobuild-{config.toolchain.value}-{stamp}.zip")
    result = PackageResult(archive_path=archive, binaries=binaries)

    if dry_run:
        return result

    if not binaries:
        raise FileNotFoundError(
            f"No executables found in '{prefix_dir / 'bin'}'. Run `media-autobuild build` first."
        )

    msys2 = Msys2Env.discover(config.msys2_root, toolchain=config.toolchain)
    staging = config.resolved_work_dir(root) / "package_stage"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)

    staged_bins: list[Path] = []
    for exe in binaries:
        dest = staging / exe.name
        shutil.copy2(exe, dest)
        if strip and msys2.is_installed():
            msys2.run_bash(f'strip --strip-unneeded "{win_to_msys_path(dest)}"')
        staged_bins.append(dest)

    # Optionally collect runtime DLLs from prefix/bin and MSYS2 mingw bin
    staged_dlls: list[Path] = []
    if include_dlls or not config.static_libs:
        dll_sources = [prefix_dir / "bin"]
        if msys2.mingw_bin_dir.is_dir():
            dll_sources.append(msys2.mingw_bin_dir)
        for src_dir in dll_sources:
            if not src_dir.is_dir():
                continue
            for dll in sorted(src_dir.glob("*.dll")):
                low = dll.name.lower()
                if low in WINDOWS_SYSTEM_DLLS or low.startswith(SYSTEM_DLL_PREFIXES):
                    continue
                if src_dir == prefix_dir / "bin":
                    dest = staging / dll.name
                    if not dest.exists():
                        shutil.copy2(dll, dest)
                        staged_dlls.append(dest)
    result.dlls = staged_dlls

    if verify:
        for exe in staged_bins:
            result.verified[exe.name] = verify_binary(exe)

    manifest_lines = [
        "media-autobuild portable package",
        f"built_at: {datetime.now(timezone.utc).isoformat()}",
        f"toolchain: {config.toolchain.msystem} ({config.toolchain.mingw_prefix})",
        f"license: {config.license.value}",
        f"static_libs: {config.static_libs}",
        "binaries:",
        *[f"  - {b.name}" for b in staged_bins],
    ]
    if staged_dlls:
        manifest_lines.append("dlls:")
        manifest_lines.extend(f"  - {d.name}" for d in staged_dlls)
    (staging / "BUILD-INFO.txt").write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")

    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for item in sorted(staging.iterdir()):
            if item.is_file():
                zf.write(item, arcname=item.name)

    return result
