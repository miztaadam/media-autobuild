#!/usr/bin/env python3
"""Smoke-test a built ffmpeg executable (and, optionally, mpv's Vulkan start-up).

Every external encoder, filter and muxer from the tables below that the build contains is run on
a second of synthetic input; which ones exist depends on the profile that was built, so missing
components are skipped, not failed. On Windows the binary is started with nothing but the
Windows system directories on PATH, which proves it does not need MSYS2 (or any DLL shipped next
to it) to run.

Vulkan is optional at run time: a static build opens vulkan-1.dll on first use. The Vulkan checks
therefore pass when rendering works and also when the machine has no Vulkan device and the
program says so; a crash, or a build whose libplacebo cannot reach the loader at all, fails.
With --vulkan-runtime the checks run a second time on copies of the programs that have the given
vulkan-1.dll next to them, and then Vulkan has to work (register a driver first).

Usage: ffmpeg_smoke.py path/to/ffmpeg.exe [--require NAME ...] [--mpv path/to/mpv.com]
                       [--vulkan-runtime path/to/vulkan-1.dll]
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

VIDEO_SRC = ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25:duration=1"]
AUDIO_SRC = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1"]

# encoder name -> extra output options (pixel format / sample rate are negotiated automatically)
VIDEO_ENCODERS: dict[str, list[str]] = {
    "libx264": [],
    "libx265": [],
    "libsvtav1": [],
    "libaom-av1": ["-cpu-used", "8"],
    "librav1e": ["-speed", "10"],
    "libvpx": [],
    "libvpx-vp9": [],
    "libxvid": [],
    "libtheora": [],
    "libopenh264": [],
    "libkvazaar": [],
    "libvvenc": ["-preset", "faster"],
    "libxeve": [],
    "libxavs2": [],
    "libsvtjpegxs": [],
    "liboapv": [],
    "libwebp": ["-frames:v", "1"],
    "libjxl": ["-frames:v", "1"],
    "libopenjpeg": ["-frames:v", "1"],
}
AUDIO_ENCODERS: dict[str, list[str]] = {
    "libmp3lame": [],
    "libopus": [],
    "libvorbis": [],
    "libtwolame": [],
    "libshine": [],
    "libspeex": [],
    "libfdk_aac": [],
    "libopencore_amrnb": ["-ar", "8000", "-ac", "1", "-b:a", "12.2k"],
    "libvo_amrwbenc": ["-ar", "16000", "-ac", "1", "-b:a", "23.85k"],
    "libgsm": ["-ar", "8000", "-ac", "1"],
    "libilbc": ["-ar", "8000", "-ac", "1"],
    "libcodec2": ["-ar", "8000", "-ac", "1"],
    "liblc3": [],
}
# filter name -> (input options, filter option, value)
FILTERS: dict[str, tuple[list[str], str, str]] = {
    "zscale": (VIDEO_SRC, "-vf", "zscale=w=160:h=120"),
    "rubberband": (AUDIO_SRC, "-af", "rubberband=tempo=1.25"),
    "bs2b": (AUDIO_SRC, "-af", "aformat=channel_layouts=stereo,bs2b"),
    "quirc": (["-f", "lavfi", "-t", "1", "-i", "qrencodesrc=text=media-autobuild"], "-vf", "quirc"),
    "flite": (["-f", "lavfi", "-i", "flite=text='media autobuild smoke test'"], "-af", "anull"),
}


# libplacebo's message when it was built without loader linkage and the caller passed no loader.
NO_LOADER_LINKAGE = "built without linking against this function"


def crashed(returncode: int) -> bool:
    """True for the exit code of a process that died (access violation, abort, signal...)."""
    if returncode < 0:  # POSIX: killed by a signal
        return True
    code = returncode & 0xFFFFFFFF
    # NTSTATUS errors, an uncaught C++ exception, a breakpoint trap, abort()
    return 0xC0000000 <= code <= 0xC0FFFFFF or code in (0xE06D7363, 0x80000003, 3)


def minimal_env() -> dict[str, str]:
    """Environment for the binary under test: on Windows only the system directories on PATH."""
    if os.name != "nt":
        return dict(os.environ)
    root = os.environ.get("SystemRoot", r"C:\Windows")
    env = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "SYSTEMDRIVE", "TEMP", "TMP", "USERPROFILE", "COMSPEC")}
    env["PATH"] = os.pathsep.join([os.path.join(root, "System32"), root])
    return env


class Runner:
    def __init__(self, ffmpeg: Path, workdir: Path) -> None:
        self.ffmpeg = str(ffmpeg)
        self.workdir = workdir
        self.env = minimal_env()
        self.results: list[tuple[str, bool, float, str]] = []

    def call(self, args: list[str], timeout: int = 900) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.ffmpeg, "-hide_banner", "-nostdin", *args],
            cwd=self.workdir,
            env=self.env,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )

    def check(self, label: str, args: list[str], output: str | None = None) -> bool:
        started = time.monotonic()
        try:
            proc = self.call(["-loglevel", "error", "-y", *args])
            ok = proc.returncode == 0
            detail = (proc.stderr or proc.stdout).strip().splitlines()[-1:] if not ok else []
            if ok and output is not None:
                path = self.workdir / output
                ok = path.is_file() and path.stat().st_size > 0
                detail = [] if ok else [f"{output} missing or empty"]
        except subprocess.TimeoutExpired:
            ok, detail = False, ["timed out"]
        self.results.append((label, ok, time.monotonic() - started, detail[0] if detail else ""))
        print(f"  {'ok  ' if ok else 'FAIL'} {label}", flush=True)
        return ok

    def record(self, label: str, ok: bool, started: float, detail: str = "", note: str = "") -> bool:
        self.results.append((label, ok, time.monotonic() - started, detail))
        print(f"  {'ok  ' if ok else 'FAIL'} {label}{f' ({note})' if ok and note else ''}", flush=True)
        return ok

    def check_vulkan(self, label: str, argv: list[str], *, must_work: bool, expect: str = "") -> bool:
        """Run a command that needs a Vulkan device.

        It works when it exits with 0 (and prints ``expect``, if given). Unless ``must_work``, it
        may instead report, without crashing, that this machine has no usable Vulkan device.
        """
        started = time.monotonic()
        try:
            proc = subprocess.run(
                argv, cwd=self.workdir, env=self.env, capture_output=True, text=True, errors="replace", timeout=900
            )
        except subprocess.TimeoutExpired:
            return self.record(label, False, started, "timed out")
        output = (proc.stdout + proc.stderr).strip()
        lines = output.splitlines()
        # The line that says what went wrong: the first one about Vulkan, else the last one.
        last = next((ln for ln in lines if re.search(r"vulkan|VK_|device", ln, re.IGNORECASE)), lines[-1] if lines else "")
        if proc.returncode == 0 and (not expect or expect in output):
            return self.record(label, True, started)
        if crashed(proc.returncode):
            return self.record(label, False, started, f"crashed (exit code {proc.returncode:#x}): {last}")
        if NO_LOADER_LINKAGE in output:
            return self.record(label, False, started, "libplacebo was built without Vulkan loader linkage")
        if must_work:
            return self.record(label, False, started, f"exit code {proc.returncode}: {last}")
        return self.record(label, True, started, note=f"no usable Vulkan device here: {last}")

    def listing(self, flag: str) -> str:
        proc = self.call([flag])
        if proc.returncode != 0:
            raise SystemExit(f"{self.ffmpeg} {flag} failed (exit {proc.returncode}):\n{proc.stderr}")
        return proc.stdout


def names(listing: str, pattern: str) -> set[str]:
    return set(re.findall(pattern, listing, flags=re.MULTILINE))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("ffmpeg", type=Path, help="ffmpeg executable to test")
    parser.add_argument(
        "--require",
        nargs="*",
        default=[],
        metavar="NAME",
        help="encoders / filters / muxers that must be present (a missing one is a failure)",
    )
    parser.add_argument("--mpv", type=Path, help="mpv executable (mpv.com on Windows) for the Vulkan start-up check")
    parser.add_argument(
        "--vulkan-runtime",
        type=Path,
        metavar="DLL",
        help="a vulkan-1.dll to put next to copies of the programs; Vulkan rendering must then work",
    )
    args = parser.parse_args(argv)
    ffmpeg = args.ffmpeg.resolve()
    for path in (ffmpeg, args.mpv, args.vulkan_runtime):
        if path is not None and not path.is_file():
            print(f"error: {path} does not exist", file=sys.stderr)
            return 2

    with tempfile.TemporaryDirectory(prefix="ffsmoke-") as tmp:
        run = Runner(ffmpeg, Path(tmp))
        version = run.listing("-version")
        print(version.splitlines()[0])
        print(run.listing("-buildconf"))

        encoders = run.listing("-encoders")
        video = names(encoders, r"^\s*V[\w.]{5}\s+(\S+)")
        audio = names(encoders, r"^\s*A[\w.]{5}\s+(\S+)")
        filters = names(run.listing("-filters"), r"^\s*[\w.|]{2,3}\s+(\S+)\s+\S+->\S+")
        muxers = names(run.listing("-muxers"), r"^\s*E\s+(\S+)")
        present = video | audio | filters | muxers

        missing = [n for n in args.require if n not in present and not any(n in m.split(",") for m in muxers)]
        for name in missing:
            run.results.append((f"required component {name}", False, 0.0, "not in this build"))
            print(f"  FAIL required component {name} is not in this build", flush=True)

        print("Video encoders:")
        for enc, extra in VIDEO_ENCODERS.items():
            if enc in video:
                run.check(f"encode {enc}", [*VIDEO_SRC, "-c:v", enc, *extra, "-f", "null", "-"])
        print("Audio encoders:")
        for enc, extra in AUDIO_ENCODERS.items():
            if enc in audio:
                run.check(f"encode {enc}", [*AUDIO_SRC, "-c:a", enc, *extra, "-f", "null", "-"])
        print("Filters and sources:")
        for flt, (src, opt, value) in FILTERS.items():
            if flt in filters:
                run.check(f"filter {flt}", [*src, opt, value, "-f", "null", "-"])
        if "drawtext" in filters and os.name == "nt":
            font = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts" / "arial.ttf"
            if font.is_file():
                # A relative font path keeps the drive-letter colon out of the filter string.
                (Path(tmp) / "font.ttf").write_bytes(font.read_bytes())
                run.check("filter drawtext", [*VIDEO_SRC, "-vf", "drawtext=fontfile=font.ttf:text=ok", "-f", "null", "-"])
        if any("chromaprint" in m.split(",") for m in muxers):
            run.check("muxer chromaprint", ["-f", "lavfi", "-i", "sine=frequency=440:duration=5", "-f", "chromaprint", "-"])

        print("Files:")
        vcodec = "libx264" if "libx264" in video else "mpeg4"
        if {vcodec} <= video and "aac" in audio and "mp4" in muxers:
            if run.check(f"write mp4 ({vcodec} + aac)", [*VIDEO_SRC, *AUDIO_SRC, "-c:v", vcodec, "-c:a", "aac", "-shortest", "out.mp4"], "out.mp4"):
                run.check("read mp4 back", ["-i", "out.mp4", "-f", "null", "-"])
        acodec = "libopus" if "libopus" in audio else "flac"
        if acodec in audio and "matroska" in muxers:
            if run.check(f"write mkv ({acodec})", [*AUDIO_SRC, "-c:a", acodec, "out.mkv"], "out.mkv"):
                run.check("read mkv back", ["-i", "out.mkv", "-f", "null", "-"])

        placebo = [*VIDEO_SRC, "-vf", "libplacebo=w=160:h=120", "-frames:v", "3", "-f", "null", "-"]

        def vulkan_checks(ffmpeg_exe: Path, mpv_exe: Path | None, *, driver: bool) -> None:
            base = [str(ffmpeg_exe), "-hide_banner", "-nostdin", "-loglevel", "error"]
            if "libplacebo" in filters:
                # FFmpeg opens the loader itself and hands libplacebo its device; any driver will do.
                run.check_vulkan(
                    "filter libplacebo on FFmpeg's Vulkan device",
                    [*base, "-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk", *placebo],
                    must_work=driver,
                )
                # libplacebo reaches the loader on its own (the lazily bound one in a static
                # build). It only picks real GPUs, so a software driver ends in "no suitable device".
                run.check_vulkan("filter libplacebo on its own Vulkan device", [*base, *placebo], must_work=False)
            if mpv_exe is not None:
                # mpv lists the devices through loader functions it calls by name.
                run.check_vulkan(
                    "mpv --vulkan-device=help",
                    [str(mpv_exe), "--no-config", "--vulkan-device=help"],
                    must_work=driver,
                    expect="Available vulkan devices",
                )

        mpv = args.mpv.resolve() if args.mpv else None
        print("Vulkan (system runtime, if any):")
        vulkan_checks(ffmpeg, mpv, driver=False)
        if args.vulkan_runtime:
            print(f"Vulkan (through {args.vulkan_runtime}):")
            side = Path(tmp) / "vulkan-runtime"
            side.mkdir()
            shutil.copy2(args.vulkan_runtime, side / "vulkan-1.dll")
            shutil.copy2(ffmpeg, side / ffmpeg.name)
            if mpv:
                # mpv.com is a console front end that starts the mpv.exe next to it.
                for exe in {mpv, mpv.with_suffix(".exe")}:
                    if exe.is_file():
                        shutil.copy2(exe, side / exe.name)
            vulkan_checks(side / ffmpeg.name, side / mpv.name if mpv else None, driver=True)

        failed = [r for r in run.results if not r[1]]
        print(f"\n{len(run.results) - len(failed)} of {len(run.results)} checks passed.")
        for label, _ok, _secs, detail in failed:
            print(f"FAILED: {label}: {detail}", file=sys.stderr)
        return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
