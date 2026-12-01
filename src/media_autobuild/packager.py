"""Post-build binary stripping, DLL bundling, smoke verification, and zip packaging."""

from __future__ import annotations

import re
import shutil
import struct
import subprocess
import zipfile
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from media_autobuild.config import BuildConfig
from media_autobuild.msys2 import Msys2Env, win_to_msys_path
from media_autobuild.registry import RecipeRegistry

SYSTEM_DLL_PREFIXES = (
    "api-ms-win-",
    "ext-ms-win-",
)
WINDOWS_SYSTEM_DLLS = {
    "advapi32.dll",
    "avicap32.dll",
    "avifil32.dll",
    "avrt.dll",
    "bcrypt.dll",
    "bcryptprimitives.dll",
    "cabinet.dll",
    "cfgmgr32.dll",
    "comctl32.dll",
    "comdlg32.dll",
    "crypt32.dll",
    "cryptbase.dll",
    "d2d1.dll",
    "d3d11.dll",
    "d3d12.dll",
    "d3d9.dll",
    "d3dcompiler_47.dll",
    "dbghelp.dll",
    "dcomp.dll",
    "dinput8.dll",
    "dnsapi.dll",
    "dsound.dll",
    "dwmapi.dll",
    "dwrite.dll",
    "dxgi.dll",
    "dxva2.dll",
    "evr.dll",
    "gdi32.dll",
    "gdiplus.dll",
    "glu32.dll",
    "hid.dll",
    "imm32.dll",
    "iphlpapi.dll",
    "kernel32.dll",
    "ksuser.dll",
    "mf.dll",
    "mfplat.dll",
    "mfreadwrite.dll",
    "mfuuid.dll",
    "msacm32.dll",
    "msimg32.dll",
    "msvcrt.dll",
    "msvfw32.dll",
    "mswsock.dll",
    "ncrypt.dll",
    "netapi32.dll",
    "normaliz.dll",
    "ntdll.dll",
    "ole32.dll",
    "oleacc.dll",
    "oleaut32.dll",
    "opengl32.dll",
    "pdh.dll",
    "powrprof.dll",
    "propsys.dll",
    "psapi.dll",
    "rpcrt4.dll",
    "secur32.dll",
    "setupapi.dll",
    "shcore.dll",
    "shell32.dll",
    "shlwapi.dll",
    "strmiids.dll",
    "ucrtbase.dll",
    "user32.dll",
    "userenv.dll",
    "usp10.dll",
    "uxtheme.dll",
    "version.dll",
    "windowscodecs.dll",
    "winhttp.dll",
    "winmm.dll",
    "winspool.drv",
    "wldap32.dll",
    "ws2_32.dll",
    "wsock32.dll",
    "wtsapi32.dll",
    "xinput1_4.dll",
}


# Installed by GPU drivers / vendor runtimes rather than by Windows itself. They are never
# bundled (the system copy must be used), but a binary that hard-imports one refuses to start on
# machines without it, so a self-contained static build must not import them either.
DRIVER_RUNTIME_DLLS = {
    "opencl.dll",
    "vulkan-1.dll",
}


def is_driver_runtime_dll(dll_name: str) -> bool:
    """Return True for DLLs that only exist when a GPU driver / vendor runtime installed them."""
    return dll_name.lower() in DRIVER_RUNTIME_DLLS


def is_windows_system_dll(dll_name: str) -> bool:
    """Return True if dll_name ships with Windows or is provided system-wide by a driver."""
    low = dll_name.lower()
    return (
        low in WINDOWS_SYSTEM_DLLS
        or low in DRIVER_RUNTIME_DLLS
        or low.startswith(SYSTEM_DLL_PREFIXES)
    )


def inspect_dll_dependencies(binary: Path) -> list[str]:
    """Parse a Windows PE/PE32+ binary's import directory and return imported DLL names."""
    try:
        data = binary.read_bytes()
    except OSError:
        return []
    if len(data) < 0x40 or data[:2] != b"MZ":
        return []

    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_offset + 24 > len(data) or data[pe_offset : pe_offset + 4] != b"PE\x00\x00":
        return []

    num_sections = struct.unpack_from("<H", data, pe_offset + 6)[0]
    opt_header_size = struct.unpack_from("<H", data, pe_offset + 20)[0]
    opt_off = pe_offset + 24
    if opt_off + opt_header_size > len(data) or opt_header_size < 2:
        return []

    magic = struct.unpack_from("<H", data, opt_off)[0]
    if magic == 0x10B:  # PE32
        dd_off = opt_off + 96
    elif magic == 0x20B:  # PE32+ (x64)
        dd_off = opt_off + 112
    else:
        return []

    if dd_off + 16 > opt_off + opt_header_size:
        return []
    import_rva, import_size = struct.unpack_from("<II", data, dd_off + 8)
    if import_rva == 0 or import_size == 0:
        return []

    sec_off = opt_off + opt_header_size
    sections: list[tuple[int, int, int]] = []
    for i in range(num_sections):
        s = sec_off + i * 40
        if s + 40 > len(data):
            break
        vsize, vaddr, raw_size, raw_ptr = struct.unpack_from("<IIII", data, s + 8)
        span = max(vsize, raw_size)
        sections.append((vaddr, vaddr + span, raw_ptr))

    def _rva_to_offset(rva: int) -> int | None:
        for start, end, raw_ptr in sections:
            if start <= rva < end:
                off = raw_ptr + (rva - start)
                return off if off < len(data) else None
        return None

    imp_off = _rva_to_offset(import_rva)
    if imp_off is None:
        return []

    dlls: list[str] = []
    seen: set[str] = set()
    cursor = imp_off
    while cursor + 20 <= len(data):
        orig_thunk, ts, fwd, name_rva, first_thunk = struct.unpack_from("<IIIII", data, cursor)
        if (orig_thunk, ts, fwd, name_rva, first_thunk) == (0, 0, 0, 0, 0):
            break
        cursor += 20
        if name_rva == 0:
            continue
        name_off = _rva_to_offset(name_rva)
        if name_off is None:
            continue
        end = data.find(b"\x00", name_off)
        if end == -1:
            continue
        dll_name = data[name_off:end].decode("ascii", errors="replace").strip()
        if dll_name and dll_name.lower() not in seen:
            seen.add(dll_name.lower())
            dlls.append(dll_name)
    return dlls


def find_non_system_dlls(dll_names: Sequence[str]) -> list[str]:
    """Filter a list of imported DLL names down to non-Windows-system DLLs."""
    return [d for d in dll_names if not is_windows_system_dll(d)]


def find_driver_runtime_dlls(dll_names: Sequence[str]) -> list[str]:
    """Filter a list of imported DLL names down to driver-provided runtime DLLs."""
    return [d for d in dll_names if is_driver_runtime_dll(d)]


_FFMPEG_CONFIGURATION_RE = re.compile(r'^#define\s+FFMPEG_CONFIGURATION\s+"(.*)"\s*$', re.MULTILINE)
_FFMPEG_DEFINE_RE = re.compile(r"^#define\s+((?:CONFIG|HAVE)_[A-Z0-9_]+)\s+(\d+)\s*$", re.MULTILINE)


def audit_ffmpeg_features(ffmpeg_build_dir: Path) -> list[str]:
    """Return the ``--enable-*`` switches FFmpeg was configured with but did not end up enabling.

    FFmpeg's configure silently drops some requested features when their check fails (hardware
    acceleration helpers in particular). ``config.h`` records both the configure line and the
    final ``CONFIG_*`` / ``HAVE_*`` values, so the two can be compared after a build.
    """
    config_h = ffmpeg_build_dir / "config.h"
    if not config_h.is_file():
        return []
    text = config_h.read_text(encoding="utf-8", errors="replace")
    match = _FFMPEG_CONFIGURATION_RE.search(text)
    if not match:
        return []
    components = ffmpeg_build_dir / "config_components.h"
    if components.is_file():
        text += "\n" + components.read_text(encoding="utf-8", errors="replace")
    enabled = {name for name, value in _FFMPEG_DEFINE_RE.findall(text) if value != "0"}

    missing: list[str] = []
    for token in match.group(1).replace("\\'", "'").split():
        token = token.strip("'\"")
        if not token.startswith("--enable-") or "=" in token:
            continue
        key = token[len("--enable-") :].replace("-", "_").upper()
        if f"CONFIG_{key}" not in enabled and f"HAVE_{key}" not in enabled and token not in missing:
            missing.append(token)
    return missing


@dataclass
class PackageResult:
    archive_path: Path
    binaries: list[Path] = field(default_factory=list)
    dlls: list[Path] = field(default_factory=list)
    verified: dict[str, bool] = field(default_factory=dict)
    non_system_dlls: dict[str, list[str]] = field(default_factory=dict)
    driver_dlls: dict[str, list[str]] = field(default_factory=dict)
    # Run-time plug-in DLLs shipped next to the programs (e.g. libaacs.dll, loaded by libbluray).
    plugins: list[Path] = field(default_factory=list)
    # --enable-* switches FFmpeg was configured with but that are not active in the build.
    ffmpeg_missing_features: list[str] = field(default_factory=list)


def discover_binaries(prefix_dir: Path, wanted: Sequence[str] | None = None) -> list[Path]:
    """Find built executables inside `<prefix_dir>/bin`.

    ``wanted`` narrows the result to the given file names (case-insensitive). Library recipes
    also drop helper tools into ``bin`` (aomenc.exe, vmaf.exe, ...); those are not what a media
    package is about, so callers pass the names their target applications produce.
    """
    bin_dir = prefix_dir / "bin"
    if not bin_dir.is_dir():
        return []
    found = sorted(
        p for p in bin_dir.iterdir() if p.is_file() and p.suffix.lower() in (".exe", ".com")
    )
    if wanted:
        names = {w.lower() for w in wanted}
        selected = [p for p in found if p.name.lower() in names]
        if selected:
            return selected
    return found


def target_binary_names(config: BuildConfig) -> list[str]:
    """Executable names the configured target recipes declare in ``produces`` (``bin/*.exe``)."""
    try:
        registry = RecipeRegistry.load_default(extra_dir=config.recipes_dir)
    except Exception:  # a broken overlay recipe must not prevent packaging what was built
        return []
    names: list[str] = []
    for target in config.targets:
        if target not in registry:
            continue
        for item in registry.get(target).produces:
            path = Path(item)
            if path.parent.as_posix() == "bin" and path.suffix.lower() in (".exe", ".com"):
                names.append(path.name)
    return names


def target_plugin_names(config: BuildConfig) -> list[str]:
    """Plug-in DLLs (``bin/*.dll`` in ``produces``) of the configured target recipes."""
    try:
        registry = RecipeRegistry.load_default(extra_dir=config.recipes_dir)
    except Exception:  # a broken overlay recipe must not prevent packaging what was built
        return []
    names: list[str] = []
    for target in config.targets:
        if target in registry:
            for item in registry.get(target).produces:
                path = Path(item)
                if path.parent.as_posix() == "bin" and path.suffix.lower() == ".dll":
                    names.append(path.name)
    return names


# Exit codes of a Windows process that never ran properly: NTSTATUS errors such as
# 0xC0000135 (a DLL is missing), 0xC0000005 (access violation), an uncaught C++ exception
# (0xE06D7363) and abort() (3).
def _process_failed(returncode: int) -> bool:
    if returncode < 0:  # POSIX: killed by a signal
        return True
    code = returncode & 0xFFFFFFFF
    return 0xC0000000 <= code <= 0xCFFFFFFF or code in (0xE06D7363, 0x80000003, 3)


def verify_binary(binary: Path) -> bool:
    """Check that a built executable starts.

    FFmpeg's programs must answer ``-version`` with exit code 0. Other programs (encoders,
    analysers, ...) disagree on how to print a version and often exit non-zero after printing
    their usage, so for them it is enough that the process ran: it did not fail to load or crash.
    """
    is_ffmpeg = binary.stem.lower() in ("ffmpeg", "ffprobe", "ffplay")
    flag = "-version" if is_ffmpeg else "--version"
    try:
        proc = subprocess.run(
            [str(binary), flag], capture_output=True, text=True, errors="replace",
            timeout=30, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if is_ffmpeg:
        return proc.returncode == 0
    return not _process_failed(proc.returncode)


def _collect_required_dlls(
    binaries: Sequence[Path],
    search_dirs: Sequence[Path],
    staging: Path,
) -> list[Path]:
    """Resolve and copy only the non-system DLLs transitively imported by `binaries`."""
    lookup: dict[str, Path] = {}
    for src_dir in search_dirs:
        if not src_dir.is_dir():
            continue
        for dll in sorted(src_dir.glob("*.dll")):
            low = dll.name.lower()
            if low not in lookup and not is_windows_system_dll(dll.name):
                lookup[low] = dll

    staged: list[Path] = []
    copied: set[str] = set()
    queue: deque[Path] = deque(binaries)
    found_any_imports = False

    while queue:
        current = queue.popleft()
        imports = find_non_system_dlls(inspect_dll_dependencies(current))
        if imports:
            found_any_imports = True
        for dll_name in imports:
            low = dll_name.lower()
            if low in copied:
                continue
            src_dll = lookup.get(low)
            if src_dll is None:
                continue
            dest = staging / src_dll.name
            shutil.copy2(src_dll, dest)
            copied.add(low)
            staged.append(dest)
            queue.append(dest)

    # Fallback for non-PE test stubs: copy prefix/bin/*.dll if no PE imports were detected.
    if not found_any_imports and search_dirs:
        prefix_bin = search_dirs[0]
        if prefix_bin.is_dir():
            for dll in sorted(prefix_bin.glob("*.dll")):
                low = dll.name.lower()
                if not is_windows_system_dll(dll.name) and low not in copied:
                    dest = staging / dll.name
                    shutil.copy2(dll, dest)
                    copied.add(low)
                    staged.append(dest)
    return staged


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
    """Strip, audit DLL imports, verify, and zip built media binaries into a portable archive."""
    root = base_dir or Path.cwd()
    prefix_dir = config.resolved_prefix_dir(root)
    binaries = discover_binaries(prefix_dir, target_binary_names(config))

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

    # Plug-in DLLs that programs load at run time when present (they are not imported).
    staged_plugins: list[Path] = []
    for name in target_plugin_names(config):
        plugin = prefix_dir / "bin" / name
        if not plugin.is_file():
            continue
        dest = staging / plugin.name
        shutil.copy2(plugin, dest)
        if strip and msys2.is_installed():
            msys2.run_bash(f'strip --strip-unneeded "{win_to_msys_path(dest)}"')
        staged_plugins.append(dest)
    result.plugins = staged_plugins

    # Audit PE import tables of every staged executable and plug-in: a plug-in that needs a
    # non-system DLL would just fail to load, so it is held to the same standard.
    for exe in [*staged_bins, *staged_plugins]:
        imported = inspect_dll_dependencies(exe)
        non_sys = find_non_system_dlls(imported)
        if non_sys:
            result.non_system_dlls[exe.name] = non_sys
        driver = find_driver_runtime_dlls(imported)
        if driver:
            result.driver_dlls[exe.name] = driver

    result.ffmpeg_missing_features = audit_ffmpeg_features(
        config.resolved_work_dir(root) / "build" / "ffmpeg"
    )

    # Optionally collect only the exact transitive non-system runtime DLLs needed.
    staged_dlls: list[Path] = []
    if include_dlls or not config.static_libs:
        dll_sources = [prefix_dir / "bin"]
        if msys2.mingw_bin_dir.is_dir():
            dll_sources.append(msys2.mingw_bin_dir)
        staged_dlls = _collect_required_dlls(staged_bins, dll_sources, staging)
    result.dlls = staged_dlls

    if verify:
        # Some programs write files next to themselves when they first run (gpac's GPAC.cfg,
        # Storage/, ...); whatever the checks leave behind must not end up in the archive.
        before = set(staging.iterdir())
        for exe in staged_bins:
            run_ok = verify_binary(exe)
            static_ok = True if (include_dlls or not config.static_libs) else (exe.name not in result.non_system_dlls)
            result.verified[exe.name] = run_ok and static_ok
        for leftover in set(staging.iterdir()) - before:
            if leftover.is_dir():
                shutil.rmtree(leftover, ignore_errors=True)
            else:
                leftover.unlink(missing_ok=True)

    manifest_lines = [
        "media-autobuild portable package",
        f"built_at: {datetime.now(timezone.utc).isoformat()}",
        f"toolchain: {config.toolchain.msystem} ({config.toolchain.mingw_prefix})",
        f"license: {config.license.value}",
        f"static_libs: {config.static_libs}",
        "binaries:",
        *[f"  - {b.name}" for b in staged_bins],
    ]
    if staged_plugins:
        manifest_lines.append("plugins (loaded at run time when present):")
        manifest_lines.extend(f"  - {d.name}" for d in staged_plugins)
    if staged_dlls:
        manifest_lines.append("dlls:")
        manifest_lines.extend(f"  - {d.name}" for d in staged_dlls)
    if result.non_system_dlls:
        manifest_lines.append("non_system_dll_imports:")
        for exe_name, dll_list in sorted(result.non_system_dlls.items()):
            manifest_lines.append(f"  - {exe_name}: {', '.join(dll_list)}")
    if result.ffmpeg_missing_features:
        manifest_lines.append("ffmpeg_requested_but_not_enabled:")
        manifest_lines.extend(f"  - {flag}" for flag in result.ffmpeg_missing_features)
    if result.driver_dlls:
        manifest_lines.append("driver_dll_imports:")
        for exe_name, dll_list in sorted(result.driver_dlls.items()):
            manifest_lines.append(f"  - {exe_name}: {', '.join(dll_list)}")
    (staging / "BUILD-INFO.txt").write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")

    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for item in sorted(staging.iterdir()):
            if item.is_file():
                zf.write(item, arcname=item.name)

    return result
