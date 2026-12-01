"""Command-line interface for media-autobuild."""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path
from typing import Sequence

from media_autobuild import __version__
from media_autobuild.builder import BuildEngine
from media_autobuild.config import DEFAULT_CONFIG_FILENAME, PROFILES, BuildConfig
from media_autobuild.dag import DependencyError, DependencyGraph
from media_autobuild.lock import DEFAULT_LOCK_FILENAME, LockError, Lockfile, generate_lockfile
from media_autobuild.models import BuildStatus, LicenseTier, Toolchain
from media_autobuild.msys2 import Msys2Env, Msys2Error
from media_autobuild.packager import package_build
from media_autobuild.registry import RecipeRegistry
from media_autobuild.ui import Style, format_table
from media_autobuild.wizard import run_wizard


def _load_config_from_args(args: argparse.Namespace) -> BuildConfig:
    cfg_path = Path(args.config) if getattr(args, "config", None) else Path(DEFAULT_CONFIG_FILENAME)
    profile = getattr(args, "profile", None)

    if profile:
        config = BuildConfig.from_profile(profile)
    elif cfg_path.is_file():
        config = BuildConfig.load(cfg_path)
    else:
        config = BuildConfig.from_profile("standard")

    if getattr(args, "toolchain", None):
        config.toolchain = Toolchain(args.toolchain)
    if getattr(args, "license", None):
        config.license = LicenseTier(args.license)
    if getattr(args, "jobs", None):
        config.jobs = int(args.jobs)
    if getattr(args, "msys2_root", None):
        config.msys2_root = Path(args.msys2_root)
    if getattr(args, "prefix_dir", None):
        config.prefix_dir = Path(args.prefix_dir)
    if getattr(args, "work_dir", None):
        config.work_dir = Path(args.work_dir)
    if getattr(args, "recipes_dir", None):
        config.recipes_dir = Path(args.recipes_dir)
    if getattr(args, "no_pacman", False):
        config.install_pacman_deps = False
    return config


def _cmd_recipes(args: argparse.Namespace, style: Style) -> int:
    registry = RecipeRegistry.load_default(
        extra_dir=Path(args.recipes_dir) if args.recipes_dir else None
    )
    if args.name:
        if args.name not in registry:
            print(style.red(f"Unknown recipe '{args.name}'"), file=sys.stderr)
            return 1
        r = registry.get(args.name)
        print(style.bold(f"{r.name} ({r.version})"))
        print(f"  Description : {r.description}")
        print(f"  Category    : {r.category}")
        print(f"  License     : {r.license} (tier: {r.license_tier.value})")
        print(f"  Homepage    : {r.homepage}")
        print(f"  Source      : [{r.source.type}] {r.source.url} @ {r.source.ref}")
        print(f"  Build       : {r.build.system}")
        print(f"  Required    : {', '.join(r.deps) or '(none)'}")
        print(f"  Optional    : {', '.join(r.optional_deps) or '(none)'}")
        print(f"  Pacman deps : {', '.join(r.pacman_deps) or '(none)'}")
        print(f"  Produces    : {', '.join(r.produces) or '(none)'}")
        return 0

    rows: list[list[str]] = []
    for r in registry:
        if args.category and r.category.lower() != args.category.lower():
            continue
        rows.append([r.name, r.category, r.build.system, r.license, r.description])

    print(style.bold(f"Registered Recipes ({len(rows)}):"))
    print(format_table(["Name", "Category", "Build", "License", "Description"], rows))
    return 0


def _cmd_plan(args: argparse.Namespace, style: Style) -> int:
    config = _load_config_from_args(args)
    registry = RecipeRegistry.load_default(extra_dir=config.recipes_dir)
    targets = args.targets or config.targets
    dag = DependencyGraph(registry)
    try:
        plan = dag.resolve(
            targets,
            enabled_optional=() if args.no_optional else config.optional_deps,
            disabled=config.disabled_deps,
            license_tier=config.license,
            include_all_optional=args.all_optional or config.all_optional,
        )
    except DependencyError as exc:
        print(style.red(f"Dependency resolution failed: {exc}"), file=sys.stderr)
        return 1

    if args.dot:
        print(plan.to_dot())
        return 0

    print(style.banner("Build Plan", f"Toolchain: {config.toolchain.msystem} | License: {config.license.value}"))
    print("")
    print(style.bold("Dependency Tree:"))
    print(plan.render_tree())
    print("")
    print(style.bold(f"Execution Waves ({len(plan.order)} recipes in {len(plan.waves)} waves):"))
    for idx, wave in enumerate(plan.waves, start=1):
        print(f"  Wave {idx}: {', '.join(wave)}")

    if plan.skipped_optional:
        print("")
        print(style.yellow("Skipped Optional Dependencies:"))
        for dep, reason in sorted(plan.skipped_optional.items()):
            print(f"  - {dep}: {reason}")

    if args.pacman:
        pkgs = plan.pacman_packages(config.toolchain)
        print("")
        print(style.bold(f"MSYS2 Pacman Packages ({len(pkgs)}):"))
        for pkg in pkgs:
            print(f"  - {pkg}")
    return 0


def _cmd_build(args: argparse.Namespace, style: Style) -> int:
    config = _load_config_from_args(args)
    registry = RecipeRegistry.load_default(extra_dir=config.recipes_dir)
    targets = args.targets or config.targets
    dag = DependencyGraph(registry)
    try:
        plan = dag.resolve(
            targets,
            enabled_optional=() if args.no_optional else config.optional_deps,
            disabled=config.disabled_deps,
            license_tier=config.license,
            include_all_optional=args.all_optional or config.all_optional,
        )
    except DependencyError as exc:
        print(style.red(f"Dependency resolution failed: {exc}"), file=sys.stderr)
        return 1

    lock_path = Path(args.lockfile) if getattr(args, "lockfile", None) else Path(DEFAULT_LOCK_FILENAME)
    locked_revs = Lockfile.load(lock_path).commit_map() if lock_path.is_file() else {}

    engine = BuildEngine(config, on_event=print, locked_revs=locked_revs)
    summary = engine.build_plan(
        plan,
        force=args.force,
        dry_run=args.dry_run,
        only=args.only,
        stream=args.stream,
        keep_going=getattr(args, "keep_going", False),
    )

    if args.dry_run and args.verbose:
        for res in summary.results:
            print("")
            print(style.bold(f"--- {res.recipe} ---"))
            for cmd in res.commands:
                print(f"  $ {cmd}")

    print("")
    rows = [
        [
            r.recipe,
            r.status.value,
            f"{r.duration_sec:.2f}s",
            r.message,
        ]
        for r in summary.results
    ]
    print(format_table(["Recipe", "Status", "Duration", "Detail"], rows))
    if not summary.ok:
        for failed in summary.failed:
            if failed.log_tail:
                print(style.red(f"\n--- Last 40 log lines for {failed.recipe} ---"), file=sys.stderr)
                print(failed.log_tail, file=sys.stderr)
        print(style.red(f"\nBuild failed ({len(summary.failed)} recipe(s) errored)."), file=sys.stderr)
        return 1
    status_word = "Dry-run complete" if args.dry_run else "Build succeeded"
    print(style.green(f"\n{status_word} in {summary.total_duration_sec:.2f}s."))
    return 0


def _cmd_bootstrap(args: argparse.Namespace, style: Style) -> int:
    config = _load_config_from_args(args)
    env = Msys2Env(config.msys2_root, toolchain=config.toolchain)
    print(style.banner("MSYS2 Bootstrap", f"Target: {env.root} ({env.toolchain.msystem})"))
    try:
        steps = env.bootstrap(
            archive_url=args.url,
            dry_run=args.dry_run,
            on_event=print,
        )
    except Msys2Error as exc:
        print(style.red(f"Bootstrap failed: {exc}"), file=sys.stderr)
        return 1
    verb = "Planned" if args.dry_run else "Completed"
    print(style.green(f"\n{verb} {len(steps)} bootstrap step(s)."))
    return 0


def _cmd_lock(args: argparse.Namespace, style: Style) -> int:
    config = _load_config_from_args(args)
    registry = RecipeRegistry.load_default(extra_dir=config.recipes_dir)
    targets = args.targets or config.targets
    dag = DependencyGraph(registry)
    try:
        plan = dag.resolve(
            targets,
            enabled_optional=() if args.no_optional else config.optional_deps,
            disabled=config.disabled_deps,
            license_tier=config.license,
            include_all_optional=args.all_optional or config.all_optional,
        )
    except DependencyError as exc:
        print(style.red(f"Dependency resolution failed: {exc}"), file=sys.stderr)
        return 1

    selected = [plan.recipes[name] for name in plan.order]
    sources_dir = config.resolved_work_dir() / "src"
    try:
        lock = generate_lockfile(selected, sources_dir=sources_dir, from_local=args.from_local)
    except LockError as exc:
        print(style.red(f"Lock failed: {exc}"), file=sys.stderr)
        return 1

    out = Path(args.output)
    lock.save(out)
    print(style.green(f"Locked {len(lock.entries)} recipe(s) to {out}"))
    return 0


def _cmd_package(args: argparse.Namespace, style: Style) -> int:
    config = _load_config_from_args(args)
    out_zip = Path(args.output) if args.output else None
    try:
        res = package_build(
            config,
            output_zip=out_zip,
            strip=not args.no_strip,
            verify=not args.no_verify,
            include_dlls=args.include_dlls,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        print(style.red(f"Packaging failed: {exc}"), file=sys.stderr)
        return 1

    if args.dry_run:
        print(style.bold(f"Dry-run package -> {res.archive_path}"))
        print(f"  Discovered binaries: {', '.join(b.name for b in res.binaries) or '(none)'}")
        return 0

    print(style.green(f"Created package: {res.archive_path}"))
    print(f"  Binaries : {', '.join(b.name for b in res.binaries)}")
    if res.plugins:
        print(f"  Plug-ins : {', '.join(p.name for p in res.plugins)} (loaded at run time when present)")
    if res.dlls:
        print(f"  DLLs     : {len(res.dlls)} bundled")
    if res.non_system_dlls and config.static_libs and not args.include_dlls:
        for name, dll_list in sorted(res.non_system_dlls.items()):
            print(
                style.yellow(
                    f"  WARN     : {name} imports non-system DLL(s): {', '.join(dll_list)}"
                )
            )
    static_audit = config.static_libs and not args.include_dlls
    if res.driver_dlls and static_audit:
        for name, dll_list in sorted(res.driver_dlls.items()):
            print(
                style.yellow(
                    f"  WARN     : {name} needs driver-provided DLL(s) at start-up: {', '.join(dll_list)}"
                )
            )
    if res.ffmpeg_missing_features:
        print(
            style.yellow(
                "  WARN     : FFmpeg was asked for but did not enable: "
                + " ".join(res.ffmpeg_missing_features)
            )
        )
    if res.verified:
        for name, ok in res.verified.items():
            badge = style.green("OK") if ok else style.yellow("WARN")
            print(f"  Verify   : {name} -> {badge}")
    if args.strict:
        problems = sorted(name for name, ok in res.verified.items() if not ok)
        if static_audit:
            problems = sorted(set(problems) | set(res.non_system_dlls) | set(res.driver_dlls))
        if res.ffmpeg_missing_features:
            problems.append("ffmpeg features " + " ".join(res.ffmpeg_missing_features))
        if problems:
            print(
                style.red(f"Strict check failed for: {', '.join(problems)}"),
                file=sys.stderr,
            )
            return 1
        if static_audit:
            print(style.green("  Strict   : every binary is self-contained (Windows system DLLs only)"))
    return 0


def _cmd_wizard(args: argparse.Namespace, style: Style) -> int:
    registry = RecipeRegistry.load_default(
        extra_dir=Path(args.recipes_dir) if args.recipes_dir else None
    )
    out_path = Path(args.output)
    config, should_build = run_wizard(registry, output_path=out_path, style=style)
    if should_build:
        dag = DependencyGraph(registry)
        plan = dag.resolve(
            config.targets,
            enabled_optional=config.optional_deps,
            disabled=config.disabled_deps,
            license_tier=config.license,
            include_all_optional=config.all_optional,
        )
        engine = BuildEngine(config, on_event=print)
        summary = engine.build_plan(plan)
        if not summary.ok:
            for failed in summary.failed:
                if failed.log_tail:
                    print(style.red(f"\n--- Last 40 log lines for {failed.recipe} ---"), file=sys.stderr)
                    print(failed.log_tail, file=sys.stderr)
            print(style.red(f"\nBuild failed ({len(summary.failed)} recipe(s) errored)."), file=sys.stderr)
            return 1
        print(style.green(f"\nBuild succeeded in {summary.total_duration_sec:.2f}s."))
        return 0
    return 0


def _cmd_init(args: argparse.Namespace, style: Style) -> int:
    config = BuildConfig.from_profile(args.profile)
    if args.toolchain:
        config.toolchain = Toolchain(args.toolchain)
    if args.license:
        config.license = LicenseTier(args.license)
    out = Path(args.output)
    if out.exists() and not args.force:
        print(style.red(f"{out} already exists. Pass --force to overwrite."), file=sys.stderr)
        return 1
    config.save(out)
    print(style.green(f"Wrote {out} using profile '{args.profile}'."))
    return 0


def _cmd_doctor(args: argparse.Namespace, style: Style) -> int:
    config = _load_config_from_args(args)
    env = Msys2Env.discover(config.msys2_root, toolchain=config.toolchain)
    checks = env.doctor()
    rows = [
        [c.name, "OK" if c.ok else "MISSING", c.detail]
        for c in checks
    ]
    print(style.banner("Environment Doctor", f"Target toolchain: {config.toolchain.msystem}"))
    print(format_table(["Check", "Status", "Detail"], rows))
    return 0 if all(c.ok for c in checks[:2]) else 1


def _cmd_clean(args: argparse.Namespace, style: Style) -> int:
    config = _load_config_from_args(args)
    work = config.resolved_work_dir()
    targets_to_clean: list[Path] = []
    if args.all:
        targets_to_clean.extend([work, config.resolved_prefix_dir(), config.resolved_log_dir()])
    else:
        targets_to_clean.append(work / "build")
        if args.state:
            targets_to_clean.append(work / ".mab-state.json")
        if args.sources:
            targets_to_clean.append(work / "src")

    for path in targets_to_clean:
        if path.is_dir():
            shutil.rmtree(path)
            print(style.yellow(f"Removed directory: {path}"))
        elif path.is_file():
            path.unlink()
            print(style.yellow(f"Removed file: {path}"))
    print(style.green("Clean complete."))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="media-autobuild",
        description="Declarative Windows (MSYS2/MinGW-w64) media build suite.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-c", "--config", help=f"Path to config TOML (default: {DEFAULT_CONFIG_FILENAME})")
    common.add_argument("-p", "--profile", choices=sorted(PROFILES), help="Built-in profile preset")
    common.add_argument("-t", "--toolchain", choices=[t.value for t in Toolchain], help="MSYS2 toolchain")
    common.add_argument("-l", "--license", choices=[l.value for l in LicenseTier], help="License ceiling")
    common.add_argument("-j", "--jobs", type=int, help="Parallel compile jobs")
    common.add_argument("--msys2-root", help="Path to MSYS2 root (e.g. C:/msys64)")
    common.add_argument("--work-dir", help="Working directory for sources & build trees")
    common.add_argument("--prefix-dir", help="Install output prefix directory")
    common.add_argument("--recipes-dir", help="Optional directory with custom/override *.toml recipes")

    sub = parser.add_subparsers(dest="command", required=False)

    # wizard
    p_wiz = sub.add_parser("wizard", help="Run interactive configuration wizard")
    p_wiz.add_argument("-o", "--output", default=DEFAULT_CONFIG_FILENAME, help="Config output path")
    p_wiz.add_argument("--recipes-dir", help="Optional custom recipes directory")
    p_wiz.set_defaults(func=_cmd_wizard)

    # init
    p_init = sub.add_parser("init", help="Generate a media-autobuild.toml from a profile")
    p_init.add_argument("-p", "--profile", choices=sorted(PROFILES), default="standard")
    p_init.add_argument("-t", "--toolchain", choices=[t.value for t in Toolchain])
    p_init.add_argument("-l", "--license", choices=[l.value for l in LicenseTier])
    p_init.add_argument("-o", "--output", default=DEFAULT_CONFIG_FILENAME)
    p_init.add_argument("-f", "--force", action="store_true", help="Overwrite existing config")
    p_init.set_defaults(func=_cmd_init)

    # recipes
    p_rec = sub.add_parser("recipes", help="List all recipes or inspect a single recipe")
    p_rec.add_argument("name", nargs="?", help="Recipe name to inspect")
    p_rec.add_argument("--category", help="Filter by category")
    p_rec.add_argument("--recipes-dir", help="Optional custom recipes directory")
    p_rec.set_defaults(func=_cmd_recipes)

    # plan
    p_plan = sub.add_parser("plan", parents=[common], help="Resolve and display the DAG build plan")
    p_plan.add_argument("targets", nargs="*", help="Target recipes to resolve")
    p_plan.add_argument("--no-optional", action="store_true", help="Disable all optional dependencies")
    p_plan.add_argument("--all-optional", action="store_true", help="Enable all license-compatible optional deps")
    p_plan.add_argument("--pacman", action="store_true", help="Also list required MSYS2 pacman packages")
    p_plan.add_argument("--dot", action="store_true", help="Output Graphviz DOT graph")
    p_plan.set_defaults(func=_cmd_plan)

    # build
    p_build = sub.add_parser("build", parents=[common], help="Build resolved targets")
    p_build.add_argument("targets", nargs="*", help="Target recipes to build")
    p_build.add_argument("--force", action="store_true", help="Rebuild even if up-to-date")
    p_build.add_argument("--dry-run", action="store_true", help="Plan and print build steps without executing")
    p_build.add_argument("-v", "--verbose", action="store_true", help="Show full commands in dry-run")
    p_build.add_argument("--stream", action="store_true", help="Stream compiler output live to console")
    p_build.add_argument("--lockfile", help=f"Path to lockfile (default: {DEFAULT_LOCK_FILENAME})")
    p_build.add_argument("--no-optional", action="store_true", help="Disable all optional dependencies")
    p_build.add_argument("--all-optional", action="store_true", help="Enable all license-compatible optional deps")
    p_build.add_argument("--no-pacman", action="store_true", help="Skip pacman package installation")
    p_build.add_argument("--only", help="Build only a single recipe from the resolved plan")
    p_build.add_argument(
        "-k",
        "--keep-going",
        action="store_true",
        help="Do not stop at the first failure: keep building everything that is still buildable "
        "(failed optional dependencies are dropped) and report all failures at the end",
    )
    p_build.set_defaults(func=_cmd_build)

    # bootstrap
    p_boot = sub.add_parser("bootstrap", parents=[common], help="Download and initialize a fresh MSYS2 installation")
    p_boot.add_argument("--url", help="Custom MSYS2 .sfx.exe download URL")
    p_boot.add_argument("--dry-run", action="store_true", help="Print bootstrap steps without executing")
    p_boot.set_defaults(func=_cmd_bootstrap)

    # lock
    p_lock = sub.add_parser("lock", parents=[common], help="Pin exact git commits into media-autobuild.lock")
    p_lock.add_argument("targets", nargs="*", help="Target recipes to lock")
    p_lock.add_argument("-o", "--output", default=DEFAULT_LOCK_FILENAME, help="Lockfile output path")
    p_lock.add_argument("--from-local", action="store_true", help="Read SHAs from existing local clones instead of remote")
    p_lock.add_argument("--no-optional", action="store_true", help="Disable optional dependencies")
    p_lock.add_argument("--all-optional", action="store_true", help="Include all license-compatible optional deps")
    p_lock.set_defaults(func=_cmd_lock)

    # package
    p_pkg = sub.add_parser("package", parents=[common], help="Strip, verify, and zip built binaries")
    p_pkg.add_argument("-o", "--output", help="Output .zip path")
    p_pkg.add_argument("--no-strip", action="store_true", help="Skip stripping debug symbols")
    p_pkg.add_argument("--no-verify", action="store_true", help="Skip -version smoke checks")
    p_pkg.add_argument("--include-dlls", action="store_true", help="Bundle non-system MinGW runtime DLLs")
    p_pkg.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero when a binary fails its smoke check, when FFmpeg dropped a requested "
        "--enable-* feature, or when a static build imports any DLL that is not part of Windows "
        "itself (MinGW runtime, vulkan-1.dll, OpenCL.dll, ...)",
    )
    p_pkg.add_argument("--dry-run", action="store_true", help="Show discovered binaries without creating zip")
    p_pkg.set_defaults(func=_cmd_package)

    # doctor
    p_doc = sub.add_parser("doctor", parents=[common], help="Inspect MSYS2/MinGW-w64 toolchain health")
    p_doc.set_defaults(func=_cmd_doctor)

    # clean
    p_clean = sub.add_parser("clean", parents=[common], help="Remove build directories and caches")
    p_clean.add_argument("--state", action="store_true", help="Also clear incremental build state cache")
    p_clean.add_argument("--sources", action="store_true", help="Also remove downloaded source trees")
    p_clean.add_argument("--all", action="store_true", help="Remove work, out, and logs directories")
    p_clean.set_defaults(func=_cmd_clean)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    raw_argv = list(sys.argv[1:]) if argv is None else list(argv)
    launched_no_args = len(raw_argv) == 0
    args = parser.parse_args(raw_argv)
    style = Style()

    if args.command is None:
        # Double-clicking the .exe (no arguments) launches the interactive wizard directly.
        wiz_args = argparse.Namespace(output=DEFAULT_CONFIG_FILENAME, recipes_dir=None)
        try:
            rc = int(_cmd_wizard(wiz_args, style))
        except KeyboardInterrupt:
            print("\nCancelled.")
            rc = 130
        except Exception as exc:
            print(style.red(f"\nError: {exc}"), file=sys.stderr)
            rc = 1
        if launched_no_args and getattr(sys, "frozen", False):
            try:
                input("\nPress Enter to exit...")
            except EOFError:
                pass
        return rc

    return int(args.func(args, style))


if __name__ == "__main__":
    sys.exit(main())
