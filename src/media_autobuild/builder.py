"""Build orchestration engine supporting autotools, CMake, Meson, Make, and custom recipes."""

from __future__ import annotations

import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

from media_autobuild.config import BuildConfig
from media_autobuild.dag import BuildPlan
from media_autobuild.fetcher import SourceFetcher
from media_autobuild.models import (
    BuildStatus,
    BuildStepResult,
    BuildSummary,
    LicenseTier,
    Recipe,
    Toolchain,
)
from media_autobuild.msys2 import Msys2Env, Msys2Error, read_log_tail, win_to_msys_path
from media_autobuild.state import BuildState

ProgressCallback = Callable[[str], None]


def apply_pc_fixups(prefix_dir: Path, pc_fixups: dict[str, tuple[str, ...]]) -> list[Path]:
    """Idempotently append missing static link flags to Libs.private in installed .pc files."""
    if not pc_fixups:
        return []
    modified: list[Path] = []
    search_dirs = [prefix_dir / "lib" / "pkgconfig", prefix_dir / "share" / "pkgconfig"]
    for pc_name, extra_flags in pc_fixups.items():
        if not extra_flags:
            continue
        pc_path = next((d / pc_name for d in search_dirs if (d / pc_name).is_file()), None)
        if pc_path is None:
            continue
        lines = pc_path.read_text(encoding="utf-8", errors="replace").splitlines()
        updated = False
        found_private = False
        for idx, line in enumerate(lines):
            if line.startswith("Libs.private:"):
                found_private = True
                existing = line.split(":", 1)[1].split()
                missing = [f for f in extra_flags if f not in existing]
                if missing:
                    lines[idx] = line.rstrip() + " " + " ".join(missing)
                    updated = True
                break
        if not found_private:
            lines.append("Libs.private: " + " ".join(extra_flags))
            updated = True
        if updated:
            pc_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            modified.append(pc_path)
    return modified


def apply_pc_replacements(
    prefix_dir: Path, pc_replacements: dict[str, dict[str, str]]
) -> list[Path]:
    """Idempotently replace shared pkg-config tokens with static equivalents in installed .pc files."""
    if not pc_replacements:
        return []
    modified: list[Path] = []
    search_dirs = [prefix_dir / "lib" / "pkgconfig", prefix_dir / "share" / "pkgconfig"]
    for pc_name, replacements in pc_replacements.items():
        if not replacements:
            continue
        pc_path = next((d / pc_name for d in search_dirs if (d / pc_name).is_file()), None)
        if pc_path is None:
            continue
        original = pc_path.read_text(encoding="utf-8", errors="replace")
        text = original
        for old_tok, new_tok in replacements.items():
            pattern = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(old_tok)}(?![A-Za-z0-9_-])")
            text = pattern.sub(new_tok, text)
        if text != original:
            pc_path.write_text(text, encoding="utf-8")
            modified.append(pc_path)
    return modified


_SHARED_GCC_RE = re.compile(r"(?<![A-Za-z0-9_-])-lgcc_s(?![A-Za-z0-9_-])")


def sanitize_static_pc_files(prefix_dir: Path) -> list[Path]:
    """Strip -lgcc_s from all installed .pc files so static links never pull in libgcc_s_seh-1.dll."""
    modified: list[Path] = []
    for pc_dir in (prefix_dir / "lib" / "pkgconfig", prefix_dir / "share" / "pkgconfig"):
        if not pc_dir.is_dir():
            continue
        for pc_path in sorted(pc_dir.glob("*.pc")):
            original = pc_path.read_text(encoding="utf-8", errors="replace")
            cleaned = _SHARED_GCC_RE.sub("", original)
            if cleaned != original:
                pc_path.write_text(cleaned, encoding="utf-8")
                modified.append(pc_path)
    return modified


class BuildEngine:
    """Executes a resolved BuildPlan inside an MSYS2/MinGW-w64 environment."""

    def __init__(
        self,
        config: BuildConfig,
        *,
        base_dir: Path | None = None,
        on_event: ProgressCallback | None = None,
        locked_revs: dict[str, str] | None = None,
    ) -> None:
        self.config = config
        self.base_dir = base_dir or Path.cwd()
        self.work_dir = config.resolved_work_dir(self.base_dir)
        self.prefix_dir = config.resolved_prefix_dir(self.base_dir)
        self.log_dir = config.resolved_log_dir(self.base_dir)
        self.sources_dir = self.work_dir / "src"
        self.builds_dir = self.work_dir / "build"
        self.msys2 = Msys2Env.discover(config.msys2_root, toolchain=config.toolchain)
        self.fetcher = SourceFetcher(
            self.sources_dir,
            update_sources=config.update_sources,
            locked_revs=locked_revs,
        )
        self.state = BuildState(self.work_dir / ".mab-state.json")
        self._emit_lock = threading.Lock()
        self._raw_emit = on_event or (lambda _msg: None)

    def _emit(self, msg: str) -> None:
        with self._emit_lock:
            self._raw_emit(msg)

    def template_vars(self, recipe: Recipe, src_dir: Path, build_dir: Path) -> dict[str, str]:
        is_clang = self.config.toolchain == Toolchain.CLANG64
        static_ld_list = ["-static"] if is_clang else ["-static", "-static-libgcc", "-static-libstdc++"]
        return {
            "prefix": win_to_msys_path(self.prefix_dir),
            "src": win_to_msys_path(src_dir),
            "build": win_to_msys_path(build_dir),
            "jobs": str(self.config.jobs),
            "toolchain": self.config.toolchain.value,
            "host": self.config.toolchain.host_triplet,
            "mingw_prefix": self.config.toolchain.mingw_prefix,
            "lib_type": "static" if self.config.static_libs else "shared",
            "cmake_shared": "OFF" if self.config.static_libs else "ON",
            "cmake_static": "ON" if self.config.static_libs else "OFF",
            "meson_default_library": "static" if self.config.static_libs else "shared",
            "meson_prefer_static": "true" if self.config.static_libs else "false",
            "static_ldflags": " ".join(static_ld_list),
            "static_extra_libs": "-lc++ -lpthread -lm" if is_clang else "-lstdc++ -lpthread -lm",
            "meson_static_link_args": "[" + ",".join(f"'{f}'" for f in static_ld_list) + "]",
        }

    def collect_dynamic_flags(self, recipe: Recipe, active_deps: list[str]) -> list[str]:
        flags: list[str] = []
        if self.config.license in (LicenseTier.GPL, LicenseTier.NONFREE):
            flags.extend(recipe.build.gpl_flags)
        if self.config.license == LicenseTier.NONFREE:
            flags.extend(recipe.build.nonfree_flags)
        for dep in active_deps:
            if dep in recipe.build.dep_flags:
                flags.extend(recipe.build.dep_flags[dep])
        # Linkage flags go last: for FFmpeg that keeps the C++ runtime (-lstdc++) behind every
        # library a dependency adds through --extra-libs, which GNU ld needs for static archives.
        if self.config.static_libs:
            flags.extend(recipe.build.static_flags)
        else:
            flags.extend(recipe.build.shared_flags)
        return flags

    def render_commands(
        self,
        recipe: Recipe,
        src_dir: Path,
        build_dir: Path,
        active_deps: list[str],
    ) -> list[str]:
        """Generate the ordered MSYS2 bash commands for a recipe."""
        tvars = self.template_vars(recipe, src_dir, build_dir)
        fmt = lambda s: s.format(**tvars)

        spec = recipe.build
        dynamic = [fmt(f) for f in self.collect_dynamic_flags(recipe, active_deps)]
        commands: list[str] = []

        for pre in spec.pre_configure:
            commands.append(fmt(pre))
        for dep in active_deps:
            for pre in spec.dep_pre_configure.get(dep, ()):
                commands.append(fmt(pre))

        work_posix = tvars["build"] if spec.out_of_tree else tvars["src"]

        if spec.system == "autotools":
            cfg_flags = [fmt(f) for f in spec.configure_flags] + dynamic
            cfg_line = f'cd "{work_posix}" && "{tvars["src"]}/configure" --prefix="{tvars["prefix"]}"'
            if cfg_flags:
                cfg_line += " " + " ".join(cfg_flags)
            commands.append(cfg_line)

            mk_flags = " ".join(fmt(f) for f in spec.make_flags)
            commands.append(
                f'cd "{work_posix}" && make -j{tvars["jobs"]} {mk_flags}'.strip()
            )
            inst_flags = " ".join(fmt(f) for f in spec.install_flags)
            commands.append(f'cd "{work_posix}" && make install {inst_flags}'.strip())

        elif spec.system == "cmake":
            cm_flags = [fmt(f) for f in spec.cmake_flags] + dynamic
            cfg_line = (
                f'cmake -G Ninja -S "{tvars["src"]}" -B "{tvars["build"]}" '
                f'-DCMAKE_INSTALL_PREFIX="{tvars["prefix"]}" '
                f"-DCMAKE_INSTALL_LIBDIR=lib "
                f"-DCMAKE_BUILD_TYPE=Release "
                f"-DCMAKE_POLICY_VERSION_MINIMUM=3.5 "
                f"-DBUILD_SHARED_LIBS={tvars['cmake_shared']}"
            )
            if cm_flags:
                cfg_line += " " + " ".join(cm_flags)
            commands.append(cfg_line)
            commands.append(f'cmake --build "{tvars["build"]}" -j {tvars["jobs"]}')
            commands.append(f'cmake --install "{tvars["build"]}"')

        elif spec.system == "meson":
            ms_flags = [fmt(f) for f in spec.meson_flags] + dynamic
            cfg_line = (
                f'meson setup "{tvars["build"]}" "{tvars["src"]}" '
                f'--prefix="{tvars["prefix"]}" '
                f"--libdir=lib "
                f"--buildtype=release "
                f"--default-library={tvars['meson_default_library']} "
                f"-Dprefer_static={tvars['meson_prefer_static']}"
            )
            if ms_flags:
                cfg_line += " " + " ".join(ms_flags)
            commands.append(cfg_line)
            commands.append(f'ninja -C "{tvars["build"]}" -j {tvars["jobs"]}')
            commands.append(f'ninja -C "{tvars["build"]}" install')

        elif spec.system == "make":
            mk_flags = [fmt(f) for f in spec.make_flags] + dynamic
            mk_suffix = (" " + " ".join(mk_flags)) if mk_flags else ""
            inst_flags = " ".join(fmt(f) for f in spec.install_flags)
            commands.append(
                f'cd "{tvars["src"]}" && make -j{tvars["jobs"]} PREFIX="{tvars["prefix"]}"{mk_suffix}'
            )
            commands.append(
                f'cd "{tvars["src"]}" && make install PREFIX="{tvars["prefix"]}" {inst_flags}'.strip()
            )

        elif spec.system == "custom":
            for raw_cmd in spec.custom_commands:
                commands.append(fmt(raw_cmd))

        elif spec.system == "pacman":
            # Provided by MSYS2 packages; only optional pre_configure/post_install hooks run.
            pass

        for post in spec.post_install:
            commands.append(fmt(post))

        return commands

    def compute_recipe_fingerprint(
        self,
        recipe: Recipe,
        source_rev: str,
        active_deps: list[str],
        commands: list[str],
    ) -> str:
        dep_fingerprints = {d: self.state.get_fingerprint(d) for d in sorted(active_deps)}
        data: dict[str, object] = {
            "name": recipe.name,
            "version": recipe.version,
            "source_rev": source_rev,
            "toolchain": self.config.toolchain.value,
            "license": self.config.license.value,
            "static_libs": self.config.static_libs,
            "cflags": self.config.cflags,
            "cxxflags": self.config.cxxflags,
            "ldflags": self.config.ldflags,
            "commands": commands,
            "deps": dep_fingerprints,
        }
        # Only recipes that ship files get the extra key, so every other fingerprint stays as it was.
        if recipe.build.files:
            data["files"] = recipe.build.files
        return BuildState.compute_fingerprint(data)

    @staticmethod
    def write_recipe_files(recipe: Recipe, build_dir: Path) -> list[Path]:
        """Write a recipe's inline ``[build.files]`` into its build directory (LF line endings)."""
        written: list[Path] = []
        for rel_name, content in recipe.build.files.items():
            target = build_dir / rel_name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")
            written.append(target)
        return written

    def build_plan(
        self,
        plan: BuildPlan,
        *,
        force: bool = False,
        dry_run: bool = False,
        only: str | None = None,
        stream: bool = False,
        keep_going: bool = False,
    ) -> BuildSummary:
        """Execute all waves in a BuildPlan.

        With ``keep_going`` a failed recipe no longer aborts the run: everything that does not
        depend on it (directly or transitively) is still built, so one pass reports every failure.
        """
        started = time.monotonic()
        summary = BuildSummary()

        if not dry_run:
            self.work_dir.mkdir(parents=True, exist_ok=True)
            self.prefix_dir.mkdir(parents=True, exist_ok=True)
            self.log_dir.mkdir(parents=True, exist_ok=True)

        if self.config.install_pacman_deps and not only:
            pacman_pkgs = plan.pacman_packages(self.config.toolchain)
            self._emit(f"[pacman] Ensuring {len(pacman_pkgs)} MSYS2 packages...")
            self.msys2.install_pacman_packages(
                pacman_pkgs,
                log_file=self.log_dir / "pacman.log" if not dry_run else None,
                dry_run=dry_run,
            )

        waves = [[only]] if only else plan.waves
        broken: set[str] = set()
        for wave_idx, wave in enumerate(waves, start=1):
            wave_t0 = time.monotonic()
            self._emit(f"[wave {wave_idx}/{len(waves)}] {', '.join(wave)}")
            wave_deps: dict[str, list[str]] = {n: plan.active_deps_for(n) for n in wave}
            if broken:
                runnable: list[str] = []
                for name in wave:
                    required = set(plan.recipes[name].deps)
                    failed_deps = sorted(d for d in wave_deps[name] if d in broken)
                    blockers = [d for d in failed_deps if d in required]
                    if blockers:
                        broken.add(name)
                        self._emit(f"  [blocked] {name} (failed dependency: {', '.join(blockers)})")
                        summary.results.append(
                            BuildStepResult(
                                recipe=name,
                                status=BuildStatus.FAILED,
                                message=f"not built: dependency failed ({', '.join(blockers)})",
                            )
                        )
                        continue
                    if failed_deps:
                        # Optional dependencies that failed are dropped so the rest still builds.
                        self._emit(
                            f"  [degraded] {name}: building without failed optional "
                            f"dependencies: {', '.join(failed_deps)}"
                        )
                        wave_deps[name] = [d for d in wave_deps[name] if d not in broken]
                    runnable.append(name)
                wave = runnable
                if not wave:
                    continue
            max_workers = 1 if (dry_run or stream) else max(1, min(self.config.wave_parallelism, len(wave)))

            if max_workers == 1:
                for name in wave:
                    res = self._build_one(
                        plan.recipes[name],
                        wave_deps[name],
                        force=force,
                        dry_run=dry_run,
                        stream=stream,
                    )
                    summary.results.append(res)
                    if res.status == BuildStatus.FAILED:
                        if keep_going:
                            broken.add(name)
                            continue
                        summary.total_duration_sec = time.monotonic() - started
                        return summary
            else:
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    futures = {
                        pool.submit(
                            self._build_one,
                            plan.recipes[name],
                            wave_deps[name],
                            force=force,
                            dry_run=dry_run,
                            stream=False,
                        ): name
                        for name in wave
                    }
                    wave_failed = False
                    for fut in as_completed(futures):
                        res = fut.result()
                        summary.results.append(res)
                        if res.status == BuildStatus.FAILED:
                            if keep_going:
                                broken.add(futures[fut])
                            else:
                                wave_failed = True
                    if wave_failed:
                        summary.total_duration_sec = time.monotonic() - started
                        return summary
            self._emit(f"[wave {wave_idx}/{len(waves)}] completed in {time.monotonic() - wave_t0:.1f}s")

        summary.total_duration_sec = time.monotonic() - started
        return summary

    def _build_one(
        self,
        recipe: Recipe,
        active_deps: list[str],
        *,
        force: bool,
        dry_run: bool,
        stream: bool = False,
    ) -> BuildStepResult:
        t0 = time.monotonic()
        log_path = self.log_dir / f"{recipe.name}.log"
        build_dir = self.builds_dir / recipe.name

        try:
            src_dir, source_rev = self.fetcher.fetch(recipe, dry_run=dry_run)
            commands = self.render_commands(recipe, src_dir, build_dir, active_deps)
            fingerprint = self.compute_recipe_fingerprint(recipe, source_rev, active_deps, commands)

            if dry_run:
                self._emit(f"  [dry-run] {recipe.name} ({recipe.build.system})")
                return BuildStepResult(
                    recipe=recipe.name,
                    status=BuildStatus.DRY_RUN,
                    duration_sec=time.monotonic() - t0,
                    commands=commands,
                    message=f"{len(commands)} commands",
                )

            if not force and self.state.is_up_to_date(recipe.name, fingerprint):
                self._emit(f"  [skip] {recipe.name} (up-to-date)")
                return BuildStepResult(
                    recipe=recipe.name,
                    status=BuildStatus.SKIPPED,
                    duration_sec=time.monotonic() - t0,
                    message="up-to-date",
                )

            # Fresh build directory for out-of-tree builds to avoid stale configure caches.
            if recipe.build.out_of_tree:
                if build_dir.exists():
                    shutil.rmtree(build_dir)
                build_dir.mkdir(parents=True, exist_ok=True)
            self.write_recipe_files(recipe, build_dir)

            if log_path.exists():
                log_path.unlink()

            env = self.msys2.build_env(
                self.prefix_dir,
                cflags=self.config.cflags,
                cxxflags=self.config.cxxflags,
                ldflags=self.config.ldflags,
                extra_env=recipe.build.env,
            )

            self._emit(f"  [build] {recipe.name} ({recipe.build.system})...")
            for cmd in commands:
                self.msys2.run_bash(cmd, env=env, log_file=log_path, dry_run=False, stream=stream)

            if self.config.static_libs:
                if recipe.build.pc_fixups:
                    apply_pc_fixups(self.prefix_dir, recipe.build.pc_fixups)
                if recipe.build.pc_replacements:
                    apply_pc_replacements(self.prefix_dir, recipe.build.pc_replacements)
                sanitize_static_pc_files(self.prefix_dir)

            self.state.record_success(recipe.name, fingerprint, source_rev)
            elapsed = time.monotonic() - t0
            self._emit(f"  [done] {recipe.name} ({elapsed:.1f}s)")
            return BuildStepResult(
                recipe=recipe.name,
                status=BuildStatus.BUILT,
                duration_sec=elapsed,
                log_path=log_path,
                commands=commands,
                message="built",
            )
        except Exception as exc:
            elapsed = time.monotonic() - t0
            tail = exc.log_tail if isinstance(exc, Msys2Error) and exc.log_tail else read_log_tail(log_path)
            self._emit(f"  [FAIL] {recipe.name}: {exc}")
            return BuildStepResult(
                recipe=recipe.name,
                status=BuildStatus.FAILED,
                duration_sec=elapsed,
                log_path=log_path if log_path.exists() else None,
                message=str(exc),
                log_tail=tail,
            )
