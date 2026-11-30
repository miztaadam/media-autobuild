"""Tests for BuildEngine command generation, state caching, wizard, and CLI."""

from pathlib import Path

from media_autobuild.builder import BuildEngine
from media_autobuild.cli import main
from media_autobuild.config import BuildConfig
from media_autobuild.dag import DependencyGraph
from media_autobuild.models import BuildStatus, LicenseTier
from media_autobuild.registry import RecipeRegistry
from media_autobuild.state import BuildState
from media_autobuild.ui import Style
from media_autobuild.wizard import run_wizard


def test_engine_dry_run_generates_expected_commands(tmp_path: Path) -> None:
    cfg = BuildConfig.from_profile("full")
    cfg.work_dir = tmp_path / "work"
    cfg.prefix_dir = tmp_path / "out"
    cfg.log_dir = tmp_path / "logs"

    reg = RecipeRegistry.load_default()
    plan = DependencyGraph(reg).resolve(
        cfg.targets,
        enabled_optional=cfg.optional_deps,
        license_tier=cfg.license,
        include_all_optional=cfg.all_optional,
    )
    engine = BuildEngine(cfg, base_dir=tmp_path)
    summary = engine.build_plan(plan, dry_run=True)

    assert summary.ok
    # The full profile builds every bundled recipe.
    assert len(summary.results) == len(reg)
    assert all(r.status == BuildStatus.DRY_RUN for r in summary.results)

    ffmpeg_res = next(r for r in summary.results if r.recipe == "ffmpeg")
    joined = "\n".join(ffmpeg_res.commands)
    assert "--enable-gpl" in joined
    assert "--enable-nonfree" in joined
    assert "--enable-libx264" in joined
    assert "--enable-libfdk-aac" in joined
    assert "--enable-nvenc" in joined
    assert "--enable-libplacebo" in joined

    mpv_res = next(r for r in summary.results if r.recipe == "mpv")
    mpv_joined = "\n".join(mpv_res.commands)
    assert "meson setup" in mpv_joined
    assert "-Dgpl=true" in mpv_joined


def test_build_state_persistence_and_clear(tmp_path: Path) -> None:
    state_file = tmp_path / ".mab-state.json"
    st = BuildState(state_file)
    fp = BuildState.compute_fingerprint({"recipe": "x264", "rev": "abc123"})
    assert not st.is_up_to_date("x264", fp)

    st.record_success("x264", fp, "abc123")
    st2 = BuildState(state_file)
    assert st2.is_up_to_date("x264", fp)

    st2.clear("x264")
    assert not st2.is_up_to_date("x264", fp)


def test_wizard_interactive_flow_saves_config(tmp_path: Path) -> None:
    reg = RecipeRegistry.load_default()
    out_cfg = tmp_path / "wizard.toml"
    # Answers: profile=1(minimal), toolchain=1(ucrt64), license=2(gpl),
    # ffmpeg=y, mpv=n, customize_optional=n, msys2_root=default, prefix=default,
    # jobs=8, static=y, save=y, build_now=n
    answers = iter(["1", "1", "2", "y", "n", "n", "", "", "8", "y", "y", "n"])
    captured: list[str] = []

    cfg, should_build = run_wizard(
        reg,
        output_path=out_cfg,
        input_fn=lambda _prompt: next(answers),
        print_fn=captured.append,
        style=Style(enabled=False),
    )
    assert not should_build
    assert out_cfg.is_file()
    assert cfg.license == LicenseTier.GPL
    assert cfg.targets == ["ffmpeg"]
    assert cfg.jobs == 8


def test_cli_subcommands_smoke(tmp_path: Path, capsys) -> None:
    assert main(["recipes"]) == 0
    out = capsys.readouterr().out
    assert f"Registered Recipes ({len(RecipeRegistry.load_default())}):" in out
    assert "ffnvcodec" in out

    assert main(["recipes", "ffmpeg"]) == 0
    assert "https://git.ffmpeg.org/ffmpeg.git" in capsys.readouterr().out

    cfg_file = tmp_path / "mab.toml"
    assert main(["init", "--profile", "standard", "-o", str(cfg_file)]) == 0
    assert cfg_file.is_file()

    assert main(["plan", "-c", str(cfg_file), "--pacman"]) == 0
    plan_out = capsys.readouterr().out
    assert "Execution Waves" in plan_out
    assert "MSYS2 Pacman Packages" in plan_out

    assert main(["build", "-c", str(cfg_file), "--dry-run", "--verbose"]) == 0
    build_out = capsys.readouterr().out
    assert "Dry-run complete" in build_out
