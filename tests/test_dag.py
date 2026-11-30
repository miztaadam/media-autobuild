"""Tests for DAG dependency resolution, cycle detection, waves, and license gating."""

import pytest

from media_autobuild.dag import (
    CycleError,
    DependencyError,
    DependencyGraph,
    LicenseViolationError,
)
from media_autobuild.models import BuildSpec, LicenseTier, Recipe, SourceSpec, Toolchain
from media_autobuild.registry import RecipeRegistry


def _make_recipe(
    name: str,
    deps: tuple[str, ...] = (),
    optional_deps: tuple[str, ...] = (),
    license_str: str = "MIT",
) -> Recipe:
    return Recipe(
        name=name,
        version="1.0",
        description=f"Test {name}",
        category="test",
        license=license_str,
        homepage="https://example.com",
        source=SourceSpec(type="git", url=f"https://example.com/{name}.git"),
        build=BuildSpec(system="cmake"),
        deps=deps,
        optional_deps=optional_deps,
    )


def test_cycle_detection_reports_exact_cycle() -> None:
    reg = RecipeRegistry(
        {
            "a": _make_recipe("a", deps=("b",)),
            "b": _make_recipe("b", deps=("c",)),
            "c": _make_recipe("c", deps=("a",)),
        }
    )
    dag = DependencyGraph(reg)
    with pytest.raises(CycleError) as exc_info:
        dag.resolve(["a"])
    assert exc_info.value.cycle[0] == exc_info.value.cycle[-1]
    assert set(exc_info.value.cycle) == {"a", "b", "c"}


def test_wave_scheduling_groups_independent_nodes() -> None:
    reg = RecipeRegistry(
        {
            "leaf1": _make_recipe("leaf1"),
            "leaf2": _make_recipe("leaf2"),
            "mid": _make_recipe("mid", deps=("leaf1",)),
            "top": _make_recipe("top", deps=("mid", "leaf2")),
        }
    )
    plan = DependencyGraph(reg).resolve(["top"])
    assert plan.waves == [["leaf1", "leaf2"], ["mid"], ["top"]]
    assert plan.order == ["leaf1", "leaf2", "mid", "top"]


def test_license_gating_skips_nonfree_optional_but_blocks_required() -> None:
    reg = RecipeRegistry.load_default()
    dag = DependencyGraph(reg)

    # GPL ceiling skips fdk-aac automatically when optional
    plan = dag.resolve(
        ["ffmpeg"],
        license_tier=LicenseTier.GPL,
        include_all_optional=True,
    )
    assert "fdk-aac" not in plan.order
    assert "fdk-aac" in plan.skipped_optional
    assert "x264" in plan.order

    # LGPL ceiling skips x264/x265/vidstab/fdk-aac
    lgpl_plan = dag.resolve(
        ["ffmpeg"],
        license_tier=LicenseTier.LGPL,
        include_all_optional=True,
    )
    for gpl_lib in ("x264", "x265", "vidstab", "fdk-aac"):
        assert gpl_lib not in lgpl_plan.order

    # Explicitly targeting a nonfree recipe under GPL raises LicenseViolationError
    with pytest.raises(LicenseViolationError):
        dag.resolve(["fdk-aac"], license_tier=LicenseTier.GPL)


def test_disabled_required_dep_raises() -> None:
    reg = RecipeRegistry.load_default()
    with pytest.raises(DependencyError):
        DependencyGraph(reg).resolve(["libass"], disabled=["freetype"])


def test_tree_dot_and_pacman_resolution() -> None:
    reg = RecipeRegistry.load_default()
    plan = DependencyGraph(reg).resolve(["libass"], license_tier=LicenseTier.LGPL)
    tree = plan.render_tree()
    assert "libass" in tree
    assert "freetype" in tree
    assert "harfbuzz" in tree

    dot = plan.to_dot()
    assert "digraph media_autobuild" in dot
    assert '"freetype" -> "harfbuzz";' in dot

    pkgs = plan.pacman_packages(Toolchain.UCRT64)
    assert "mingw-w64-ucrt-x86_64-toolchain" in pkgs
    assert "mingw-w64-ucrt-x86_64-fribidi" in pkgs
