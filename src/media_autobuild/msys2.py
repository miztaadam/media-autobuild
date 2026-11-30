"""MSYS2/MinGW-w64 environment discovery, path translation, pacman, and bash runner."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

from media_autobuild.models import Toolchain

_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/](.*)$")
_POSIX_DRIVE_RE = re.compile(r"^/([A-Za-z])(?:/(.*))?$")


def win_to_msys_path(path: Path | str) -> str:
    """Convert a Windows path (e.g. C:\\work\\out) to an MSYS2 POSIX path (/c/work/out)."""
    raw = str(path)
    match = _WIN_DRIVE_RE.match(raw)
    if match:
        drive = match.group(1).lower()
        rest = match.group(2).replace("\\", "/").strip("/")
        return f"/{drive}/{rest}" if rest else f"/{drive}"
    if re.match(r"^[A-Za-z]:$", raw):
        return f"/{raw[0].lower()}"
    return raw.replace("\\", "/")


def msys_to_win_path(posix_path: str) -> Path:
    """Convert an MSYS2 POSIX path (/c/work/out) back to a Windows Path (C:/work/out)."""
    match = _POSIX_DRIVE_RE.match(posix_path)
    if match:
        drive = match.group(1).upper()
        rest = match.group(2) or ""
        return Path(f"{drive}:/{rest}")
    return Path(posix_path)


@dataclass
class DoctorCheck:
    name: str
    ok: bool
    detail: str


class Msys2Error(RuntimeError):
    """Raised when MSYS2 is missing or a bash/pacman invocation fails."""


class Msys2Env:
    """Wrapper around a Windows MSYS2 installation and its MinGW-w64 subsystem."""

    CANDIDATE_ROOTS = (
        Path("C:/msys64"),
        Path("D:/msys64"),
        Path("C:/tools/msys64"),
    )

    def __init__(self, root: Path, toolchain: Toolchain = Toolchain.UCRT64) -> None:
        self.root = root
        self.toolchain = toolchain

    @classmethod
    def discover(cls, preferred: Path | None = None, toolchain: Toolchain = Toolchain.UCRT64) -> "Msys2Env":
        """Locate an existing MSYS2 root or fall back to preferred path."""
        candidates: list[Path] = []
        if preferred is not None:
            candidates.append(preferred)
        env_root = os.environ.get("MSYS2_ROOT")
        if env_root:
            candidates.append(Path(env_root))
        candidates.extend(cls.CANDIDATE_ROOTS)

        for cand in candidates:
            if (cand / "usr" / "bin" / "bash.exe").is_file():
                return cls(cand, toolchain=toolchain)
        return cls(preferred or Path("C:/msys64"), toolchain=toolchain)

    @property
    def bash_exe(self) -> Path:
        return self.root / "usr" / "bin" / "bash.exe"

    @property
    def pacman_exe(self) -> Path:
        return self.root / "usr" / "bin" / "pacman.exe"

    @property
    def mingw_bin_dir(self) -> Path:
        return self.root / self.toolchain.sysroot_subdir / "bin"

    def is_installed(self) -> bool:
        return self.bash_exe.is_file()

    def build_env(
        self,
        prefix_dir: Path,
        *,
        cflags: str = "-O2 -pipe",
        cxxflags: str = "-O2 -pipe",
        ldflags: str = "",
        extra_env: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        """Construct the environment dictionary for an MSYS2 MinGW-w64 build shell."""
        env = dict(os.environ)
        posix_prefix = win_to_msys_path(prefix_dir)
        sys_prefix = f"/{self.toolchain.sysroot_subdir}"

        env["MSYSTEM"] = self.toolchain.msystem
        env["CHERE_INVOKING"] = "1"
        env["MSYS2_PATH_TYPE"] = "inherit"
        env["PKG_CONFIG_PATH"] = (
            f"{posix_prefix}/lib/pkgconfig:{posix_prefix}/share/pkgconfig:"
            f"{sys_prefix}/lib/pkgconfig:{sys_prefix}/share/pkgconfig"
        )
        env["PKG_CONFIG_LIBDIR"] = f"{posix_prefix}/lib/pkgconfig:{sys_prefix}/lib/pkgconfig"
        env["CPPFLAGS"] = f"-I{posix_prefix}/include {env.get('CPPFLAGS', '')}".strip()
        env["CFLAGS"] = f"{cflags} -I{posix_prefix}/include".strip()
        env["CXXFLAGS"] = f"{cxxflags} -I{posix_prefix}/include".strip()
        env["LDFLAGS"] = f"{ldflags} -L{posix_prefix}/lib".strip()
        env["CMAKE_PREFIX_PATH"] = f"{posix_prefix};{sys_prefix}"
        env["ACLOCAL_PATH"] = f"{posix_prefix}/share/aclocal:{sys_prefix}/share/aclocal"
        env["PATH"] = (
            f"{posix_prefix}/bin:{sys_prefix}/bin:/usr/local/bin:/usr/bin:/bin"
        )
        if extra_env:
            env.update(extra_env)
        return env

    def format_bash_command(self, command: str) -> list[str]:
        return [str(self.bash_exe), "-lc", command]

    def run_bash(
        self,
        command: str,
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        log_file: Path | None = None,
        dry_run: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Run a command inside MSYS2 bash -lc, optionally streaming output to log_file."""
        argv = self.format_bash_command(command)
        if dry_run:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if not self.is_installed():
            raise Msys2Error(
                f"MSYS2 not found at '{self.root}'. Install MSYS2 from https://www.msys2.org/ "
                f"or set [paths].msys2_root in media-autobuild.toml."
            )

        run_env = dict(os.environ)
        if env:
            run_env.update(env)

        if log_file is not None:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            with log_file.open("a", encoding="utf-8", errors="replace") as fh:
                fh.write(f"\n$ {command}\n")
                fh.flush()
                proc = subprocess.run(
                    argv,
                    cwd=str(cwd) if cwd else None,
                    env=run_env,
                    stdout=fh,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
            if proc.returncode != 0:
                raise Msys2Error(
                    f"Command failed (exit {proc.returncode}): {command}\nSee log: {log_file}"
                )
            return proc

        proc = subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            env=run_env,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise Msys2Error(
                f"Command failed (exit {proc.returncode}): {command}\n{proc.stderr or proc.stdout}"
            )
        return proc

    def install_pacman_packages(
        self,
        packages: Sequence[str],
        *,
        log_file: Path | None = None,
        dry_run: bool = False,
    ) -> str:
        """Install required MSYS2/MinGW-w64 packages via pacman --needed --noconfirm."""
        if not packages:
            return ""
        quoted = " ".join(shlex.quote(p) for p in packages)
        cmd = f"pacman -Sy --needed --noconfirm {quoted}"
        self.run_bash(cmd, log_file=log_file, dry_run=dry_run)
        return cmd

    def doctor(self) -> list[DoctorCheck]:
        """Inspect MSYS2 and essential build tool availability."""
        checks: list[DoctorCheck] = []
        checks.append(
            DoctorCheck(
                name="MSYS2 root",
                ok=self.is_installed(),
                detail=str(self.root) if self.is_installed() else f"Not found at {self.root}",
            )
        )
        checks.append(
            DoctorCheck(
                name="Toolchain subsystem",
                ok=(self.root / self.toolchain.sysroot_subdir).is_dir(),
                detail=f"{self.toolchain.msystem} ({self.toolchain.mingw_prefix})",
            )
        )
        tools = [
            ("gcc/clang", "clang" if self.toolchain == Toolchain.CLANG64 else "gcc"),
            ("cmake", "cmake"),
            ("meson", "meson"),
            ("ninja", "ninja"),
            ("pkg-config", "pkg-config"),
            ("nasm", "nasm"),
            ("git", "git"),
            ("make", "make"),
        ]
        for label, binary in tools:
            if self.is_installed():
                cand_mingw = self.mingw_bin_dir / f"{binary}.exe"
                cand_usr = self.root / "usr" / "bin" / f"{binary}.exe"
                found = cand_mingw if cand_mingw.is_file() else (cand_usr if cand_usr.is_file() else None)
                checks.append(
                    DoctorCheck(
                        name=label,
                        ok=found is not None,
                        detail=str(found) if found else "Missing (will be installed via pacman)",
                    )
                )
            else:
                host_bin = shutil.which(binary)
                checks.append(
                    DoctorCheck(
                        name=label,
                        ok=host_bin is not None,
                        detail=host_bin or "Unavailable (MSYS2 not installed)",
                    )
                )
        return checks
