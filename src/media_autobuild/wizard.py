"""Interactive terminal wizard for configuring and launching media-autobuild."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Sequence

from media_autobuild.config import DEFAULT_CONFIG_FILENAME, PROFILES, BuildConfig
from media_autobuild.dag import DependencyGraph
from media_autobuild.models import LicenseTier, Toolchain
from media_autobuild.msys2 import Msys2Env
from media_autobuild.registry import RecipeRegistry
from media_autobuild.ui import Style, format_table

InputFn = Callable[[str], str]
PrintFn = Callable[[str], None]


def _prompt_choice(
    prompt: str,
    options: Sequence[tuple[str, str]],
    default_idx: int,
    *,
    input_fn: InputFn,
    print_fn: PrintFn,
    style: Style,
) -> str:
    print_fn("")
    print_fn(style.bold(prompt))
    for idx, (key, desc) in enumerate(options, start=1):
        marker = style.cyan("*") if idx == default_idx else " "
        print_fn(f"  {marker} [{idx}] {style.bold(key):<14} {desc}")
    while True:
        raw = input_fn(f"Select [1-{len(options)}] (default {default_idx}): ").strip()
        if not raw:
            return options[default_idx - 1][0]
        if raw.isdigit():
            val = int(raw)
            if 1 <= val <= len(options):
                return options[val - 1][0]
        for key, _ in options:
            if raw.lower() == key.lower():
                return key
        print_fn(style.red("Invalid selection, try again."))


def _prompt_bool(
    prompt: str,
    default: bool,
    *,
    input_fn: InputFn,
) -> bool:
    hint = "Y/n" if default else "y/N"
    raw = input_fn(f"{prompt} [{hint}]: ").strip().lower()
    if not raw:
        return default
    return raw in ("y", "yes", "1", "true")


def _prompt_text(prompt: str, default: str, *, input_fn: InputFn) -> str:
    raw = input_fn(f"{prompt} [{default}]: ").strip()
    return raw or default


def run_wizard(
    registry: RecipeRegistry,
    *,
    output_path: Path = Path(DEFAULT_CONFIG_FILENAME),
    input_fn: InputFn = input,
    print_fn: PrintFn = print,
    style: Style | None = None,
) -> tuple[BuildConfig, bool]:
    """Run the interactive configuration wizard.

    Returns (config, should_build_now).
    """
    st = style or Style()
    print_fn(
        st.banner(
            "media-autobuild Interactive Wizard",
            "Declarative Windows (MSYS2/MinGW-w64) Media Build Suite",
        )
    )

    # 1. Profile preset
    profile_opts = [(k, str(v["description"])) for k, v in PROFILES.items()]
    profile_name = _prompt_choice(
        "Step 1/5: Choose a starting profile",
        profile_opts,
        default_idx=2,  # standard
        input_fn=input_fn,
        print_fn=print_fn,
        style=st,
    )
    config = BuildConfig.from_profile(profile_name)

    # 2. Toolchain
    toolchain_opts = [
        (Toolchain.UCRT64.value, "Recommended modern Windows 10/11 UCRT + GCC toolchain"),
        (Toolchain.MINGW64.value, "Classic MSVCRT + GCC toolchain for older Windows compatibility"),
        (Toolchain.CLANG64.value, "LLVM/Clang + libc++ + UCRT toolchain"),
    ]
    tc_val = _prompt_choice(
        "Step 2/5: Select MSYS2/MinGW-w64 toolchain",
        toolchain_opts,
        default_idx=1,
        input_fn=input_fn,
        print_fn=print_fn,
        style=st,
    )
    config.toolchain = Toolchain(tc_val)

    # 3. License ceiling
    license_opts = [
        (LicenseTier.LGPL.value, "LGPL/permissive only (redistributable, excludes x264/x265/vidstab/fdk-aac)"),
        (LicenseTier.GPL.value, "GPL + LGPL (enables x264, x265, vidstab; excludes nonfree fdk-aac)"),
        (LicenseTier.NONFREE.value, "All recipes including nonfree fdk-aac (personal use only)"),
    ]
    default_lic_idx = {
        LicenseTier.LGPL: 1,
        LicenseTier.GPL: 2,
        LicenseTier.NONFREE: 3,
    }[config.license]
    lic_val = _prompt_choice(
        "Step 3/5: Choose license ceiling",
        license_opts,
        default_idx=default_lic_idx,
        input_fn=input_fn,
        print_fn=print_fn,
        style=st,
    )
    config.license = LicenseTier(lic_val)

    # 4. Targets & optional libraries
    print_fn("")
    print_fn(st.bold("Step 4/5: Targets & Optional Libraries"))
    build_ffmpeg = _prompt_bool("Build FFmpeg?", "ffmpeg" in config.targets, input_fn=input_fn)
    build_mpv = _prompt_bool("Build mpv media player?", "mpv" in config.targets, input_fn=input_fn)
    targets: list[str] = []
    if build_ffmpeg:
        targets.append("ffmpeg")
    if build_mpv:
        targets.append("mpv")
    if not targets:
        custom_target = _prompt_text(
            "Enter comma-separated recipe targets",
            "ffmpeg",
            input_fn=input_fn,
        )
        targets = [t.strip() for t in custom_target.split(",") if t.strip()]
    config.targets = targets

    if _prompt_bool("Customize optional codec/library recipes?", False, input_fn=input_fn):
        all_optional = [
            r.name
            for r in registry
            if r.name not in ("ffmpeg", "mpv") and config.license.allows(r.license)
        ]
        rows = [
            [
                r.name,
                r.category,
                r.license,
                "yes" if (config.all_optional or r.name in config.optional_deps) else "no",
                r.description,
            ]
            for r in (registry.get(n) for n in all_optional)
        ]
        print_fn("")
        print_fn(format_table(["Recipe", "Category", "License", "Selected", "Description"], rows))
        raw_opt = _prompt_text(
            "Comma-separated optional recipes (or 'all' / 'none')",
            "all" if config.all_optional else ",".join(n for n in config.optional_deps if n in all_optional),
            input_fn=input_fn,
        )
        if raw_opt.lower() == "all":
            config.all_optional = True
            config.optional_deps = []
        elif raw_opt.lower() == "none":
            config.all_optional = False
            config.optional_deps = []
        else:
            chosen = [x.strip() for x in raw_opt.split(",") if x.strip()]
            config.all_optional = False
            config.optional_deps = [x for x in chosen if x in registry]

    # 5. Paths & build settings
    print_fn("")
    print_fn(st.bold("Step 5/5: Workspace & Build Options"))
    detected_msys2 = Msys2Env.discover(config.msys2_root, toolchain=config.toolchain)
    msys2_default = str(detected_msys2.root)
    if detected_msys2.is_installed():
        print_fn(st.green(f"  Auto-detected MSYS2 at {msys2_default}"))
    config.msys2_root = Path(
        _prompt_text("MSYS2 root directory", msys2_default, input_fn=input_fn)
    )
    config.prefix_dir = Path(
        _prompt_text("Install output directory", str(config.prefix_dir), input_fn=input_fn)
    )
    jobs_raw = _prompt_text("Parallel compile jobs (-j)", str(config.jobs), input_fn=input_fn)
    if jobs_raw.isdigit() and int(jobs_raw) >= 1:
        config.jobs = int(jobs_raw)
    config.static_libs = _prompt_bool(
        "Build static libraries (self-contained binaries)?",
        config.static_libs,
        input_fn=input_fn,
    )

    # Preview resolved DAG plan
    dag = DependencyGraph(registry)
    plan = dag.resolve(
        config.targets,
        enabled_optional=config.optional_deps,
        disabled=config.disabled_deps,
        license_tier=config.license,
        include_all_optional=config.all_optional,
    )

    print_fn("")
    print_fn(st.bold("Resolved Build Plan Preview"))
    print_fn(f"  Toolchain : {config.toolchain.msystem} ({config.toolchain.mingw_prefix})")
    print_fn(f"  License   : {config.license.value}")
    print_fn(f"  Recipes   : {len(plan.order)} total across {len(plan.waves)} waves")
    for idx, wave in enumerate(plan.waves, start=1):
        print_fn(f"    Wave {idx}: {', '.join(wave)}")
    if plan.skipped_optional:
        print_fn(st.yellow("  Skipped optional deps:"))
        for dep, reason in sorted(plan.skipped_optional.items()):
            print_fn(f"    - {dep}: {reason}")

    if _prompt_bool(f"Save configuration to {output_path}?", True, input_fn=input_fn):
        config.save(output_path)
        print_fn(st.green(f"Saved configuration to {output_path}"))

    should_build = _prompt_bool("Start building now?", False, input_fn=input_fn)
    return config, should_build
