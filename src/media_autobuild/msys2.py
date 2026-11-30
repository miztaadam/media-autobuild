"""MSYS2/MinGW-w64 environment discovery, path translation, pacman, and bash runner."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence

from media_autobuild.models import Toolchain

MSYS2_RELEASES_API = "https://api.github.com/repos/msys2/msys2-installer/releases/latest"


def read_log_tail(log_file: Path, max_lines: int = 40) -> str:
    """Return the last `max_lines` lines of a log file, or empty string if unreadable."""
    if not log_file.is_file():
        return ""
    try:
        lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-max_lines:])
    except OSError:
        return ""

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

    def __init__(self, message: str, *, log_tail: str = "") -> None:
        self.log_tail = log_tail
        super().__init__(message)


class Msys2Env:
    """Wrapper around a Windows MSYS2 installation and its MinGW-w64 subsystem."""

    CANDIDATE_ROOTS = (
        Path("C:/msys64"),
        Path("C:/tools/msys64"),
        Path("D:/msys64"),
        Path("C:/msys2"),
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
        user_profile = os.environ.get("USERPROFILE")
        if user_profile:
            candidates.append(Path(user_profile) / "scoop" / "apps" / "msys2" / "current")
        pacman_bin = shutil.which("pacman")
        if pacman_bin:
            # e.g. C:\tools\msys64\usr\bin\pacman.exe -> C:\tools\msys64
            candidates.append(Path(pacman_bin).resolve().parent.parent.parent)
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

    def format_bash_command(
        self,
        command: str,
        *,
        env: Mapping[str, str] | None = None,
    ) -> list[str]:
        """Build `bash -lc` argv, re-exporting build paths so /etc/profile cannot clobber them."""
        if env:
            reexport_keys = ("PKG_CONFIG_PATH", "PKG_CONFIG_LIBDIR", "ACLOCAL_PATH", "PATH")
            exports = [
                f"{k}={shlex.quote(env[k])}"
                for k in reexport_keys
                if k in env and env[k]
            ]
            if exports:
                command = f"export {' '.join(exports)} && {command}"
        return [str(self.bash_exe), "-lc", command]

    def run_bash(
        self,
        command: str,
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        log_file: Path | None = None,
        dry_run: bool = False,
        stream: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Run a command inside MSYS2 bash -lc, optionally streaming output and logging."""
        argv = self.format_bash_command(command, env=env)
        if dry_run:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if not self.is_installed():
            raise Msys2Error(
                f"MSYS2 not found at '{self.root}'. Run `media-autobuild bootstrap` or install MSYS2 "
                f"from https://www.msys2.org/ and set [paths].msys2_root in media-autobuild.toml."
            )

        run_env = dict(os.environ)
        if env:
            run_env.update(env)

        if log_file is not None:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            with log_file.open("a", encoding="utf-8", errors="replace") as fh:
                fh.write(f"\n$ {command}\n")
                fh.flush()
                if stream:
                    proc_p = subprocess.Popen(
                        argv,
                        cwd=str(cwd) if cwd else None,
                        env=run_env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
                    assert proc_p.stdout is not None
                    for line in proc_p.stdout:
                        fh.write(line)
                        sys.stdout.write(line)
                    returncode = proc_p.wait()
                    proc = subprocess.CompletedProcess(argv, returncode, stdout="", stderr="")
                else:
                    proc = subprocess.run(
                        argv,
                        cwd=str(cwd) if cwd else None,
                        env=run_env,
                        stdout=fh,
                        stderr=subprocess.STDOUT,
                        text=True,
                    )
            if proc.returncode != 0:
                tail = read_log_tail(log_file, max_lines=40)
                raise Msys2Error(
                    f"Command failed (exit {proc.returncode}): {command}\nSee log: {log_file}",
                    log_tail=tail,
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
            combined = (proc.stderr or proc.stdout or "").strip()
            tail = "\n".join(combined.splitlines()[-40:])
            raise Msys2Error(
                f"Command failed (exit {proc.returncode}): {command}",
                log_tail=tail,
            )
        return proc

    @classmethod
    def latest_sfx_url(cls) -> str:
        """Query GitHub API for the latest official MSYS2 self-extracting x86_64 archive."""
        req = urllib.request.Request(
            MSYS2_RELEASES_API,
            headers={"User-Agent": "media-autobuild", "Accept": "application/vnd.github+json"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        for asset in payload.get("assets", []):
            name = str(asset.get("name", ""))
            if name.startswith("msys2-base-x86_64-") and name.endswith(".sfx.exe"):
                return str(asset["browser_download_url"])
        raise Msys2Error("Could not find msys2-base-x86_64-*.sfx.exe in latest MSYS2 release")

    def bootstrap(
        self,
        *,
        archive_url: str | None = None,
        dry_run: bool = False,
        on_event: Callable[[str], None] | None = None,
    ) -> list[str]:
        """Download, extract, and initialize a fresh MSYS2 installation at `self.root`."""
        emit = on_event or (lambda _m: None)
        steps: list[str] = []

        if self.is_installed() and not dry_run:
            emit(f"MSYS2 already installed at {self.root}; syncing base toolchain...")
        else:
            url = archive_url or ("https://github.com/msys2/msys2-installer/releases/latest (auto)" if dry_run else self.latest_sfx_url())
            parent = self.root.parent
            sfx_path = parent / "msys2-base-x86_64.sfx.exe"
            steps.append(f"Download {url} -> {sfx_path}")
            steps.append(f'"{sfx_path}" -y -o"{parent}"')
            emit(f"[bootstrap] Download MSYS2 base SFX -> {sfx_path}")
            if not dry_run:
                parent.mkdir(parents=True, exist_ok=True)
                urllib.request.urlretrieve(url, sfx_path)
                emit(f"[bootstrap] Extracting MSYS2 into {parent}...")
                proc = subprocess.run([str(sfx_path), "-y", f"-o{parent}"], capture_output=True, text=True)
                if proc.returncode != 0:
                    raise Msys2Error(f"MSYS2 SFX extraction failed: {proc.stderr or proc.stdout}")
                extracted = parent / "msys64"
                if extracted != self.root and extracted.is_dir() and not self.root.exists():
                    extracted.rename(self.root)
                sfx_path.unlink(missing_ok=True)

        init_cmds = [
            "echo 'MSYS2 initialized'",
            "pacman -Syu --noconfirm",
            (
                f"pacman -Sy --needed --noconfirm "
                f"{self.toolchain.mingw_prefix}-toolchain "
                f"{self.toolchain.mingw_prefix}-cmake "
                f"{self.toolchain.mingw_prefix}-meson "
                f"{self.toolchain.mingw_prefix}-ninja "
                f"{self.toolchain.mingw_prefix}-pkgconf "
                f"{self.toolchain.mingw_prefix}-nasm "
                f"git make autoconf automake libtool patch"
            ),
        ]
        for cmd in init_cmds:
            steps.append(cmd)
            emit(f"[bootstrap] {cmd}")
            self.run_bash(cmd, dry_run=dry_run)
        return steps

    def install_pacman_packages(
        self,
        packages: Sequence[str],
        *,
        log_file: Path | None = None,
        dry_run: bool = False,
        retries: int = 3,
    ) -> str:
        """Install required MSYS2/MinGW-w64 packages via pacman, retrying transient mirror errors."""
        if not packages:
            return ""
        quoted = " ".join(shlex.quote(p) for p in packages)
        cmd = f"pacman -Sy --needed --noconfirm {quoted}"
        if dry_run:
            self.run_bash(cmd, log_file=log_file, dry_run=True)
            return cmd

        for attempt in range(1, max(1, retries) + 1):
            try:
                self.run_bash(cmd, log_file=log_file, dry_run=False)
                return cmd
            except Msys2Error as exc:
                transient = any(
                    tok in exc.log_tail.lower()
                    for tok in ("429", "failed retrieving file", "connection timed out", "could not resolve")
                )
                if not transient or attempt >= retries:
                    raise
                time.sleep(attempt * 3)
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
