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
from media_autobuild.models import BuildStatus, LicenseTier, Toolchain
from media_autobuild.msys2 import Msys2Env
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
            include_all_optional=args.all_optional,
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
            include_all_optional=args.all_optional,
        )
    except DependencyError as exc:
        print(style.red(f"Dependency resolution failed: {exc}"), file=sys.stderr)
        return 1

    engine = BuildEngine(config, on_event=print)
    summary = engine.build_plan(
        plan,
        force=args.force,
        dry_run=args.dry_run,
        only=args.only,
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
        print(style.red(f"\nBuild failed ({len(summary.failed)} recipe(s) errored)."), file=sys.stderr)
        return 1
    status_word = "Dry-run complete" if args.dry_run else "Build succeeded"
    print(style.green(f"\n{status_word} in {summary.total_duration_sec:.2f}s."))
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
        )
        engine = BuildEngine(config, on_event=print)
        summary = engine.build_plan(plan)
        return 0 if summary.ok else 1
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

    sub = parser.add_subparsers(dest="command", required=True)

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
    p_build.add_argument("--no-optional", action="store_true", help="Disable all optional dependencies")
    p_build.add_argument("--all-optional", action="store_true", help="Enable all license-compatible optional deps")
    p_build.add_argument("--no-pacman", action="store_true", help="Skip pacman package installation")
    p_build.add_argument("--only", help="Build only a single recipe from the resolved plan")
    p_build.set_defaults(func=_cmd_build)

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
    args = parser.parse_args(argv)
    style = Style()
    return int(args.func(args, style))


if __name__ == "__main__":
    sys.exit(main())
