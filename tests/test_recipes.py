"""Validation tests for the bundled declarative TOML recipes."""

from media_autobuild.config import CODEC_PROGRAM_TARGETS, PLUGIN_TARGETS, TOOL_TARGETS
from media_autobuild.dag import DependencyGraph
from media_autobuild.models import LicenseTier
from media_autobuild.registry import RecipeRegistry

# Recipes the project has always shipped; the set only grows.
CORE_RECIPES = {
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


def test_all_recipes_present_and_valid() -> None:
    registry = RecipeRegistry.load_default()
    assert CORE_RECIPES <= set(registry.names())

    for recipe in registry:
        assert recipe.name
        assert recipe.description
        assert recipe.category
        assert recipe.license
        assert recipe.homepage.startswith("http")
        if recipe.build.system == "pacman":
            # Provided by MSYS2 packages: nothing to fetch, but the packages must be named.
            assert recipe.source.type == "pacman"
            assert recipe.pacman_deps
            assert all(p.startswith("{mingw_prefix}-") for p in recipe.pacman_deps)
        else:
            assert recipe.source.url.startswith("http")
            assert recipe.produces


def test_full_graph_is_acyclic_and_resolves_every_recipe() -> None:
    registry = RecipeRegistry.load_default()
    dag = DependencyGraph(registry)
    plan = dag.resolve(
        ["ffmpeg", "mpv", *TOOL_TARGETS, *CODEC_PROGRAM_TARGETS, *PLUGIN_TARGETS],
        license_tier=LicenseTier.NONFREE,
        include_all_optional=True,
    )
    # Every bundled recipe is reachable from the two applications.
    assert set(plan.order) == set(registry.names())
    # Ordering invariants
    assert plan.order.index("freetype") < plan.order.index("harfbuzz")
    assert plan.order.index("harfbuzz") < plan.order.index("libass")
    assert plan.order.index("libass") < plan.order.index("ffmpeg")
    assert plan.order.index("ffmpeg") < plan.order.index("mpv")
    assert plan.order.index("libplacebo") < plan.order.index("mpv")
    assert plan.order.index("libdvdread") < plan.order.index("libdvdnav")


def test_ffmpeg_declares_dep_flags_for_all_optional_deps() -> None:
    registry = RecipeRegistry.load_default()
    ffmpeg = registry.get("ffmpeg")
    for opt in ffmpeg.optional_deps:
        assert opt in ffmpeg.build.dep_flags
        assert len(ffmpeg.build.dep_flags[opt]) >= 1
    # ...and no orphan flag tables for libraries that can never be selected.
    assert set(ffmpeg.build.dep_flags) == set(ffmpeg.optional_deps)


def test_ffmpeg_enables_each_library_at_most_once() -> None:
    ffmpeg = RecipeRegistry.load_default().get("ffmpeg")
    # The one switch two recipes share: the libplacebo filter needs FFmpeg's Vulkan support.
    shared = {"--enable-vulkan": {"vulkan", "libplacebo"}}
    seen: dict[str, str] = {}
    for dep, flags in ffmpeg.build.dep_flags.items():
        for flag in flags:
            if flag.startswith("--enable-") and "=" not in flag:
                if dep in shared.get(flag, ()):
                    continue
                assert flag not in seen, f"{flag} enabled by both {seen.get(flag)} and {dep}"
                seen[flag] = dep
    assert not (set(seen) & set(ffmpeg.build.configure_flags))
    for flag, deps in shared.items():
        assert {d for d, flags in ffmpeg.build.dep_flags.items() if flag in flags} == deps


def test_license_ceiling_filters_the_library_set() -> None:
    registry = RecipeRegistry.load_default()
    dag = DependencyGraph(registry)

    gpl = dag.resolve(["ffmpeg"], license_tier=LicenseTier.GPL, include_all_optional=True)
    assert "x264" in gpl.order and "xvid" in gpl.order and "rubberband" in gpl.order
    assert "fdk-aac" not in gpl.order
    assert "fdk-aac" in gpl.skipped_optional

    lgpl = dag.resolve(["ffmpeg"], license_tier=LicenseTier.LGPL, include_all_optional=True)
    for gpl_only in ("x264", "x265", "xvid", "rubberband", "vidstab", "frei0r", "libcdio", "libdvdnav", "davs2", "xavs2"):
        assert gpl_only not in lgpl.order, gpl_only
    for permissive in ("dav1d", "opus", "lame", "openjpeg", "libvpl", "vvenc", "whisper"):
        assert permissive in lgpl.order, permissive


def test_every_tool_recipe_is_built_by_the_full_profile() -> None:
    registry = RecipeRegistry.load_default()
    tools = {r.name for r in registry if r.category == "tool"}
    assert tools == set(TOOL_TARGETS)
    for name in tools:
        recipe = registry.get(name)
        programs = [p for p in recipe.produces if p.startswith("bin/") and p.endswith(".exe")]
        assert programs, f"{name} declares no bin/*.exe in produces"


def test_every_plugin_recipe_is_shipped_by_the_full_profile() -> None:
    registry = RecipeRegistry.load_default()
    plugins = {r.name for r in registry if r.category == "plugin"}
    assert plugins == set(PLUGIN_TARGETS)
    for name in plugins:
        assert any(p.startswith("bin/") and p.endswith(".dll") for p in registry.get(name).produces), name


def test_codec_program_targets_declare_their_programs() -> None:
    registry = RecipeRegistry.load_default()
    for name in CODEC_PROGRAM_TARGETS:
        recipe = registry.get(name)
        assert recipe.category != "tool", f"{name}: list it in TOOL_TARGETS instead"
        assert any(p.startswith("bin/") and p.endswith(".exe") for p in recipe.produces), name
