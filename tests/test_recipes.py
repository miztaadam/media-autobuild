"""Validation tests for all 23 bundled declarative TOML recipes."""

from media_autobuild.dag import DependencyGraph
from media_autobuild.models import LicenseTier
from media_autobuild.registry import RecipeRegistry

EXPECTED_RECIPES = {
    "ffmpeg",
    "mpv",
    "x264",
    "x265",
    "dav1d",
    "svt-av1",
    "aom",
    "vpx",
    "opus",
    "vorbis",
    "fdk-aac",
    "flac",
    "webp",
    "freetype",
    "harfbuzz",
    "libass",
    "libplacebo",
    "zimg",
    "soxr",
    "vidstab",
    "vmaf",
    "srt",
    "ffnvcodec",
}


def test_all_23_recipes_present_and_valid() -> None:
    registry = RecipeRegistry.load_default()
    assert len(registry) == 23
    assert set(registry.names()) == EXPECTED_RECIPES

    for recipe in registry:
        assert recipe.name
        assert recipe.description
        assert recipe.category
        assert recipe.license
        assert recipe.homepage.startswith("http")
        assert recipe.source.url.startswith("http")
        assert recipe.produces


def test_full_graph_is_acyclic_and_resolves_all_23_recipes() -> None:
    registry = RecipeRegistry.load_default()
    dag = DependencyGraph(registry)
    plan = dag.resolve(
        ["ffmpeg", "mpv"],
        license_tier=LicenseTier.NONFREE,
        include_all_optional=True,
    )
    assert set(plan.order) == EXPECTED_RECIPES
    # Ordering invariants
    assert plan.order.index("freetype") < plan.order.index("harfbuzz")
    assert plan.order.index("harfbuzz") < plan.order.index("libass")
    assert plan.order.index("libass") < plan.order.index("ffmpeg")
    assert plan.order.index("ffmpeg") < plan.order.index("mpv")
    assert plan.order.index("libplacebo") < plan.order.index("mpv")


def test_ffmpeg_declares_dep_flags_for_all_optional_deps() -> None:
    registry = RecipeRegistry.load_default()
    ffmpeg = registry.get("ffmpeg")
    for opt in ffmpeg.optional_deps:
        assert opt in ffmpeg.build.dep_flags
        assert len(ffmpeg.build.dep_flags[opt]) >= 1
