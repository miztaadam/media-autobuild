"""Tests for the full static FFmpeg feature set: pacman-backed recipes, keep-going, strict audit."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from media_autobuild.builder import BuildEngine
from media_autobuild.cli import main
from media_autobuild.config import BuildConfig
from media_autobuild.dag import DependencyGraph
from media_autobuild.fetcher import SourceFetcher
from media_autobuild.models import (
    BuildSpec,
    BuildStatus,
    BuildStepResult,
    LicenseTier,
    Recipe,
    SourceSpec,
    Toolchain,
)
from media_autobuild.msys2 import win_to_msys_path
from media_autobuild.packager import (
    audit_ffmpeg_features,
    find_driver_runtime_dlls,
    find_non_system_dlls,
    is_windows_system_dll,
    package_build,
)
from media_autobuild.registry import RecipeError, RecipeRegistry, parse_recipe_dict
from media_autobuild.ui import Style
from media_autobuild.wizard import run_wizard


def _engine(tmp_path: Path, profile: str = "ffmpeg-full", *, static: bool = True) -> BuildEngine:
    cfg = BuildConfig.from_profile(profile)
    cfg.work_dir = tmp_path / "work"
    cfg.prefix_dir = tmp_path / "out"
    cfg.log_dir = tmp_path / "logs"
    cfg.static_libs = static
    cfg.install_pacman_deps = False
    return BuildEngine(cfg, base_dir=tmp_path)


def _full_plan(engine: BuildEngine):
    cfg = engine.config
    return DependencyGraph(RecipeRegistry.load_default()).resolve(
        cfg.targets,
        enabled_optional=cfg.optional_deps,
        license_tier=cfg.license,
        include_all_optional=cfg.all_optional,
    )


# --------------------------------------------------------------------------------------
# pacman-backed recipes
# --------------------------------------------------------------------------------------


def test_pacman_recipe_needs_no_source_and_runs_no_commands(tmp_path: Path) -> None:
    recipe = parse_recipe_dict(
        {
            "recipe": {"name": "demo", "homepage": "https://example.org/"},
            "dependencies": {"pacman": ["{mingw_prefix}-demo"]},
            "build": {"system": "pacman"},
        }
    )
    assert recipe.source.type == "pacman"
    assert recipe.version == "pacman"

    engine = _engine(tmp_path)
    assert engine.render_commands(recipe, tmp_path / "src", tmp_path / "bld", []) == []

    # No git/network access: the package list is the revision used for fingerprinting.
    _src, rev = SourceFetcher(tmp_path / "src").fetch(recipe)
    assert rev == "pacman:{mingw_prefix}-demo"
    assert not (tmp_path / "src" / "demo").exists()


def test_pacman_recipe_validation_errors() -> None:
    with pytest.raises(RecipeError):  # no package named
        parse_recipe_dict({"recipe": {"name": "x"}, "build": {"system": "pacman"}})
    with pytest.raises(RecipeError):  # pacman build system with a git source
        parse_recipe_dict(
            {
                "recipe": {"name": "x"},
                "source": {"type": "git", "url": "https://example.org/x.git"},
                "dependencies": {"pacman": ["{mingw_prefix}-x"]},
                "build": {"system": "pacman"},
            }
        )
    with pytest.raises(RecipeError):  # ordinary recipes still need a source table
        parse_recipe_dict({"recipe": {"name": "x"}, "build": {"system": "cmake"}})


def test_pacman_recipes_contribute_their_packages_to_the_plan(tmp_path: Path) -> None:
    plan = _full_plan(_engine(tmp_path))
    pkgs = plan.pacman_packages(Toolchain.UCRT64)
    for expected in ("lame", "mpg123", "openjpeg2", "xvidcore", "libvpl", "shaderc", "dlfcn", "clang"):
        assert f"mingw-w64-ucrt-x86_64-{expected}" in pkgs
    assert "mingw-w64-clang-x86_64-lame" in plan.pacman_packages(Toolchain.CLANG64)


def test_git_clone_is_retried_after_a_transient_failure(tmp_path: Path, monkeypatch) -> None:
    import subprocess

    import media_autobuild.fetcher as fetcher_mod

    recipe = parse_recipe_dict(
        {
            "recipe": {"name": "demo-src", "homepage": "https://example.org/"},
            "source": {"type": "git", "url": "https://example.org/demo.git"},
            "build": {"system": "cmake"},
        }
    )
    calls: list[list[str]] = []

    def fake_run(cmd, capture_output=True, text=True):
        calls.append(list(cmd))
        if "clone" in cmd:
            dest = Path(cmd[-1])
            if sum(1 for c in calls if "clone" in c) < 3:
                dest.mkdir(parents=True, exist_ok=True)  # a half-written clone
                (dest / "partial").write_text("x", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="RPC failed; connection reset")
            assert not dest.exists(), "the partial clone must be removed before retrying"
            (dest / ".git").mkdir(parents=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="0123abcd\n", stderr="")

    monkeypatch.setattr(fetcher_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(fetcher_mod.shutil, "which", lambda _name: "git")
    monkeypatch.setattr(fetcher_mod.time, "sleep", lambda _secs: None)

    _src, rev = SourceFetcher(tmp_path / "src").fetch(recipe)
    assert rev == "0123abcd"
    assert sum(1 for c in calls if "clone" in c) == 3


def test_git_clone_gives_up_after_the_last_attempt(tmp_path: Path, monkeypatch) -> None:
    import subprocess

    import media_autobuild.fetcher as fetcher_mod

    recipe = parse_recipe_dict(
        {
            "recipe": {"name": "demo-src", "homepage": "https://example.org/"},
            "source": {"type": "git", "url": "https://example.org/demo.git"},
            "build": {"system": "cmake"},
        }
    )
    attempts = []

    def fake_run(cmd, capture_output=True, text=True):
        attempts.append(cmd)
        return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="could not resolve host")

    monkeypatch.setattr(fetcher_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(fetcher_mod.shutil, "which", lambda _name: "git")
    monkeypatch.setattr(fetcher_mod.time, "sleep", lambda _secs: None)

    with pytest.raises(fetcher_mod.FetchError, match="could not resolve host"):
        SourceFetcher(tmp_path / "src").fetch(recipe)
    assert len(attempts) == SourceFetcher.NETWORK_ATTEMPTS


def test_git_clone_falls_back_to_a_mirror(tmp_path: Path, monkeypatch) -> None:
    import subprocess

    import media_autobuild.fetcher as fetcher_mod

    recipe = parse_recipe_dict(
        {
            "recipe": {"name": "demo-src", "homepage": "https://example.org/"},
            "source": {
                "type": "git",
                "url": "https://primary.example.org/demo.git",
                "mirrors": ["https://mirror.example.org/demo.git"],
            },
            "build": {"system": "cmake"},
        }
    )
    assert recipe.source.mirrors == ("https://mirror.example.org/demo.git",)
    cloned_from: list[str] = []

    def fake_run(cmd, capture_output=True, text=True):
        if "clone" in cmd:
            url, dest = cmd[-2], Path(cmd[-1])
            cloned_from.append(url)
            if "primary" in url:
                return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="The requested URL returned error: 502")
            (dest / ".git").mkdir(parents=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="feedc0de\n", stderr="")

    monkeypatch.setattr(fetcher_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(fetcher_mod.shutil, "which", lambda _name: "git")
    monkeypatch.setattr(fetcher_mod.time, "sleep", lambda _secs: None)

    _src, rev = SourceFetcher(tmp_path / "src").fetch(recipe)
    assert rev == "feedc0de"
    # every attempt at the primary is used up before the mirror is tried
    assert cloned_from == ["https://primary.example.org/demo.git"] * SourceFetcher.NETWORK_ATTEMPTS + [
        "https://mirror.example.org/demo.git"
    ]


def test_recipes_with_flaky_upstream_hosts_declare_mirrors() -> None:
    reg = RecipeRegistry.load_default()
    for name in ("opus", "vorbis", "flac", "dav1d", "libplacebo", "ffmpeg", "freetype", "vpx", "webp"):
        mirrors = reg.get(name).source.mirrors
        assert mirrors and all(m.startswith("https://") for m in mirrors), name
    with pytest.raises(RecipeError):
        parse_recipe_dict(
            {
                "recipe": {"name": "x"},
                "source": {"type": "git", "url": "https://example.org/x.git", "mirrors": "not-a-list"},
                "build": {"system": "cmake"},
            }
        )


def test_lockfile_resolution_falls_back_to_a_mirror(monkeypatch) -> None:
    import media_autobuild.lock as lock_mod

    recipe = parse_recipe_dict(
        {
            "recipe": {"name": "demo-src", "homepage": "https://example.org/"},
            "source": {
                "type": "git",
                "url": "https://primary.example.org/demo.git",
                "mirrors": ["https://mirror.example.org/demo.git"],
            },
            "build": {"system": "cmake"},
        }
    )

    def fake_resolve(url: str, ref: str = "HEAD") -> str:
        if "primary" in url:
            raise lock_mod.LockError("502")
        return "0123456789abcdef"

    monkeypatch.setattr(lock_mod, "resolve_remote_commit", fake_resolve)
    lock = lock_mod.generate_lockfile([recipe])
    assert lock.commit_map() == {"demo-src": "0123456789abcdef"}


# --------------------------------------------------------------------------------------
# FFmpeg configure line for a fully static build
# --------------------------------------------------------------------------------------


def _ffmpeg_configure_line(engine: BuildEngine) -> str:
    plan = _full_plan(engine)
    cmds = engine.render_commands(
        plan.recipes["ffmpeg"], Path("src"), Path("bld"), plan.active_deps_for("ffmpeg")
    )
    return next(c for c in cmds if "/configure\" --prefix=" in c)


def test_static_ffmpeg_configure_line_is_explicit_and_static(tmp_path: Path) -> None:
    line = _ffmpeg_configure_line(_engine(tmp_path))

    # Nothing may be auto-detected: a stray MSYS2 package must never add a DLL dependency.
    assert "--disable-autodetect" in line
    for flag in (
        "--enable-gpl",
        "--enable-version3",
        "--pkg-config-flags=--static",
        "--disable-shared",
        "--enable-gnutls",
        "--enable-librtmp",
        "--enable-d3d11va",
        "--enable-d3d12va",
        "--enable-zlib",
        "--enable-libx264",
        "--enable-libmp3lame",
        "--enable-libopenjpeg",
        "--enable-libvvenc",
        "--enable-libflite",
        "--enable-vulkan",
        "--enable-libplacebo",
        "--enable-libvpl",
        "--enable-cuda-llvm",
    ):
        assert flag in line, flag
    # The GPL profile must not pull nonfree code in.
    assert "--enable-nonfree" not in line
    assert "--enable-libfdk-aac" not in line

    # GNU ld resolves static archives left to right, so the C++ runtime has to follow every
    # library a dependency appended through --extra-libs.
    extra_libs = [tok for tok in line.split("--extra-libs=")[1:]]
    assert len(extra_libs) > 3
    assert extra_libs[-1].startswith("'-lstdc++ -lpthread -lm'")


def test_shared_ffmpeg_configure_line_has_no_static_link_flags(tmp_path: Path) -> None:
    line = _ffmpeg_configure_line(_engine(tmp_path, static=False))
    assert "--enable-shared" in line
    assert "--pkg-config-flags=--static" not in line
    assert "-static-libgcc" not in line


def test_static_libplacebo_uses_complete_static_shaderc_and_spirv_cross(tmp_path: Path) -> None:
    reg = RecipeRegistry.load_default()
    static = _engine(tmp_path, "full")
    placebo_static = "\n".join(static.render_commands(reg.get("libplacebo"), Path("s"), Path("b"), []))
    # Static override .pc files: Meson asks for "shaderc_combined" when linking statically, and
    # MSYS2's own copy of it lacks glslang / SPIRV-Tools.
    prefix = win_to_msys_path(static.prefix_dir)
    assert f'> "{prefix}/lib/pkgconfig/shaderc_combined.pc"' in placebo_static
    assert "-lshaderc_combined -lglslang -lSPIRV-Tools-opt -lSPIRV-Tools -lstdc++" in placebo_static
    assert "lib/pkgconfig/spirv-cross-c-shared.pc" in placebo_static
    # spirv-cross-c must precede the archives it depends on (GNU ld resolves left to right).
    assert placebo_static.index("-lspirv-cross-c ") < placebo_static.index("-lspirv-cross-core")


def test_static_builds_bind_the_vulkan_loader_lazily(tmp_path: Path) -> None:
    reg = RecipeRegistry.load_default()
    static = _engine(tmp_path, "full")
    shared = _engine(tmp_path, "full", static=False)
    prefix = win_to_msys_path(static.prefix_dir)
    vulkan = reg.get("vulkan")

    # Static: the vulkan recipe builds a stand-in for the loader's import library plus a vulkan.pc
    # that pkg-config finds before MSYS2's, so nothing ends up importing vulkan-1.dll.
    vulkan_static = "\n".join(static.render_commands(vulkan, Path("s"), Path("b"), []))
    assert 'nm -g "/ucrt64/lib/libvulkan-1.dll.a"' in vulkan_static
    assert f'ar rcs "{prefix}/lib/libvulkan-1.a" vulkan_lazy.o vulkan_thunks.o' in vulkan_static
    assert f'> "{prefix}/lib/pkgconfig/vulkan.pc"' in vulkan_static
    assert "Libs: -L\\${libdir} -lvulkan-1" in vulkan_static
    assert "{mingw_prefix}-vulkan-loader" in vulkan.pacman_deps

    lazy_c, thunks = vulkan.build.files["vulkan_lazy.c"], vulkan.build.files["vulkan_thunks.S"]
    # Same search path as FFmpeg's own dlopen() of the loader: program directory, then System32.
    assert 'LoadLibraryExW(L"vulkan-1.dll", NULL,' in lazy_c
    assert "LOAD_LIBRARY_SEARCH_APPLICATION_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32" in lazy_c
    assert "VK_ERROR_INCOMPATIBLE_DRIVER" in lazy_c
    assert "call    mab_vulkan_bind" in thunks and "mab_vulkan_bind(const char *name" in lazy_c
    assert '#include "vulkan_names.inc"' in thunks

    # Shared builds use MSYS2's own loader and drop a stand-in left over from a static build.
    vulkan_shared = shared.render_commands(vulkan, Path("s"), Path("b"), [])
    assert vulkan_shared[0].lstrip().startswith('if [ "shared" = "static" ]')
    assert f'rm -f "{win_to_msys_path(shared.prefix_dir)}/lib/pkgconfig/vulkan.pc"' in vulkan_shared[-1]

    # libplacebo links the loader in both linkages (it can then create a Vulkan device by itself,
    # which FFmpeg's libplacebo filter and mpv rely on), and mpv keeps its Vulkan backend.
    assert "vulkan" in reg.get("libplacebo").deps and "vulkan" in reg.get("mpv").deps
    for engine in (static, shared):
        placebo = "\n".join(engine.render_commands(reg.get("libplacebo"), Path("s"), Path("b"), []))
        assert "-Dvk-proc-addr=enabled" in placebo and "-Dvk-proc-addr=disabled" not in placebo
        mpv = "\n".join(engine.render_commands(reg.get("mpv"), Path("s"), Path("b"), []))
        assert "-Dvulkan=enabled" in mpv and "-Dvulkan=disabled" not in mpv
    mpv_static = "\n".join(static.render_commands(reg.get("mpv"), Path("s"), Path("b"), []))
    assert "-Dvapoursynth=disabled" in mpv_static and "-Dlibavdevice=disabled" in mpv_static


def test_libplacebo_alone_still_gets_ffmpeg_vulkan_support(tmp_path: Path) -> None:
    # FFmpeg's libplacebo filter depends on its Vulkan support; with --disable-autodetect that
    # has to be switched on even when the user picked libplacebo but not the vulkan recipe.
    engine = _engine(tmp_path, "lgpl")
    plan = DependencyGraph(RecipeRegistry.load_default()).resolve(
        ["ffmpeg"], enabled_optional=["libplacebo"], license_tier=LicenseTier.LGPL
    )
    assert "vulkan" in plan.order and plan.order.index("vulkan") < plan.order.index("libplacebo")
    active = plan.active_deps_for("ffmpeg")
    assert "libplacebo" in active and "vulkan" not in active
    line = next(c for c in engine.render_commands(plan.recipes["ffmpeg"], Path("s"), Path("b"), active) if "/configure\" --prefix=" in c)
    assert "--enable-libplacebo" in line and "--enable-vulkan" in line


# --------------------------------------------------------------------------------------
# Inline recipe files ([build.files])
# --------------------------------------------------------------------------------------


def _recipe_with_files(files: object) -> Recipe:
    return parse_recipe_dict(
        {
            "recipe": {"name": "demo-files", "homepage": "https://example.org/"},
            "dependencies": {"pacman": ["{mingw_prefix}-demo"]},
            "build": {"system": "pacman", "post_install": ['cc -c "{build}/helper.c"'], "files": files},
        }
    )


def test_recipe_files_are_written_verbatim_before_the_first_command(tmp_path: Path) -> None:
    source = "int main(void)\n{\n    return 0; /* {not a placeholder} */\n}\n"
    recipe = _recipe_with_files({"helper.c": source, "sub/fix.patch": "--- a\n+++ b\n"})
    engine = _engine(tmp_path)
    build_dir = engine.builds_dir / recipe.name
    seen: list[tuple[str, bytes]] = []

    def fake_run_bash(cmd, **_kwargs):
        seen.append((cmd, (build_dir / "helper.c").read_bytes()))

    engine.msys2.run_bash = fake_run_bash  # type: ignore[method-assign]
    result = engine._build_one(recipe, [], force=True, dry_run=False)
    assert result.status is BuildStatus.BUILT, result.message
    # Present when the hook ran, byte for byte (no placeholder substitution, LF line endings).
    assert [cmd for cmd, _ in seen] == [f'cc -c "{win_to_msys_path(build_dir)}/helper.c"']
    assert seen[0][1] == source.encode()
    assert (build_dir / "sub" / "fix.patch").read_bytes() == b"--- a\n+++ b\n"


def test_recipe_files_are_part_of_the_fingerprint(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    one, two = _recipe_with_files({"helper.c": "int a;\n"}), _recipe_with_files({"helper.c": "int b;\n"})
    plain = _recipe_with_files({})
    fingerprints = {
        engine.compute_recipe_fingerprint(r, "rev", [], ["cmd"]) for r in (one, two, plain)
    }
    assert len(fingerprints) == 3


@pytest.mark.parametrize("name", ["/etc/passwd", "../outside.c", "sub/../../x", "C:/x.c", "sub\\x.c", ""])
def test_recipe_file_names_must_stay_inside_the_build_directory(name: str) -> None:
    with pytest.raises(RecipeError):
        _recipe_with_files({name: "x"})


def test_recipe_files_must_be_a_table_of_strings() -> None:
    with pytest.raises(RecipeError):
        _recipe_with_files(["helper.c"])
    with pytest.raises(RecipeError):
        _recipe_with_files({"helper.c": 1})


def test_install_layout_is_pinned_to_lib(tmp_path: Path) -> None:
    reg = RecipeRegistry.load_default()
    engine = _engine(tmp_path)
    cmake = engine.render_commands(reg.get("opus"), Path("s"), Path("b"), [])[0]
    assert "-DCMAKE_INSTALL_LIBDIR=lib" in cmake
    assert "-DCMAKE_POLICY_VERSION_MINIMUM=3.5" in cmake
    meson = engine.render_commands(reg.get("dav1d"), Path("s"), Path("b"), [])[0]
    assert "--libdir=lib" in meson


# --------------------------------------------------------------------------------------
# keep-going builds
# --------------------------------------------------------------------------------------


def _recipe(name: str, *, deps: tuple[str, ...] = (), optional: tuple[str, ...] = ()) -> Recipe:
    return Recipe(
        name=name,
        version="1",
        description=name,
        category="test",
        license="MIT",
        homepage="https://example.org/",
        source=SourceSpec(type="git", url="https://example.org/x.git"),
        build=BuildSpec(system="custom"),
        deps=deps,
        optional_deps=optional,
    )


def _fake_engine(tmp_path: Path, failing: set[str], calls: dict[str, list[str]]) -> BuildEngine:
    cfg = BuildConfig()
    cfg.work_dir, cfg.prefix_dir, cfg.log_dir = tmp_path / "w", tmp_path / "o", tmp_path / "l"
    cfg.install_pacman_deps = False
    cfg.wave_parallelism = 1
    engine = BuildEngine(cfg, base_dir=tmp_path)

    def fake_build_one(recipe, active_deps, *, force, dry_run, stream=False):
        calls[recipe.name] = list(active_deps)
        status = BuildStatus.FAILED if recipe.name in failing else BuildStatus.BUILT
        return BuildStepResult(recipe=recipe.name, status=status, message=status.value)

    engine._build_one = fake_build_one  # type: ignore[method-assign]
    return engine


def _keep_going_plan():
    reg = RecipeRegistry(
        {
            "codec-a": _recipe("codec-a"),
            "codec-b": _recipe("codec-b"),
            "base": _recipe("base"),
            "mid": _recipe("mid", deps=("base",)),
            "app": _recipe("app", deps=("mid",), optional=("codec-a", "codec-b")),
        }
    )
    return DependencyGraph(reg).resolve(["app"], include_all_optional=True)


def test_keep_going_drops_failed_optional_dependencies(tmp_path: Path) -> None:
    calls: dict[str, list[str]] = {}
    engine = _fake_engine(tmp_path, {"codec-a"}, calls)
    summary = engine.build_plan(_keep_going_plan(), keep_going=True)

    status = {r.recipe: r.status for r in summary.results}
    assert status["codec-a"] == BuildStatus.FAILED
    assert status["codec-b"] == BuildStatus.BUILT
    # The application is still built, just without the optional library that failed.
    assert status["app"] == BuildStatus.BUILT
    assert "codec-a" not in calls["app"]
    assert {"mid", "codec-b"} <= set(calls["app"])
    # The run as a whole still reports failure.
    assert not summary.ok and [r.recipe for r in summary.failed] == ["codec-a"]


def test_keep_going_blocks_dependents_of_failed_required_dependencies(tmp_path: Path) -> None:
    calls: dict[str, list[str]] = {}
    engine = _fake_engine(tmp_path, {"base"}, calls)
    summary = engine.build_plan(_keep_going_plan(), keep_going=True)

    status = {r.recipe: r for r in summary.results}
    assert status["base"].status == BuildStatus.FAILED
    assert status["mid"].status == BuildStatus.FAILED and "dependency failed" in status["mid"].message
    assert status["app"].status == BuildStatus.FAILED and "mid" in status["app"].message
    assert "mid" not in calls and "app" not in calls  # never attempted
    # Unrelated recipes were still built.
    assert status["codec-a"].status == BuildStatus.BUILT
    assert status["codec-b"].status == BuildStatus.BUILT


def test_without_keep_going_the_first_failure_stops_the_run(tmp_path: Path) -> None:
    calls: dict[str, list[str]] = {}
    engine = _fake_engine(tmp_path, {"base"}, calls)
    summary = engine.build_plan(_keep_going_plan())
    assert not summary.ok
    assert "app" not in calls and "mid" not in calls
    assert all(r.recipe != "app" for r in summary.results)


# --------------------------------------------------------------------------------------
# strict self-contained audit
# --------------------------------------------------------------------------------------


def _pe64(dll_names: list[str]) -> bytes:
    """Minimal PE32+ image whose import table lists ``dll_names``."""
    buf = bytearray(0x800)
    buf[0:2] = b"MZ"
    pe_off = 0x80
    struct.pack_into("<I", buf, 0x3C, pe_off)
    buf[pe_off : pe_off + 4] = b"PE\x00\x00"
    struct.pack_into("<HHIIIHH", buf, pe_off + 4, 0x8664, 1, 0, 0, 0, 0xF0, 0x22)
    opt_off = pe_off + 24
    struct.pack_into("<H", buf, opt_off, 0x20B)
    struct.pack_into("<II", buf, opt_off + 112 + 8, 0x2000, (len(dll_names) + 1) * 20)
    sec_off = opt_off + 0xF0
    buf[sec_off : sec_off + 8] = b".idata\x00\x00"
    struct.pack_into("<IIII", buf, sec_off + 8, 0x600, 0x2000, 0x600, 0x200)
    str_off = 0x200 + (len(dll_names) + 1) * 20
    for idx, name in enumerate(dll_names):
        struct.pack_into("<IIIII", buf, 0x200 + idx * 20, 0, 0, 0, 0x2000 + (str_off - 0x200), 0)
        raw = name.encode("ascii") + b"\x00"
        buf[str_off : str_off + len(raw)] = raw
        str_off += len(raw)
    return bytes(buf)


def test_driver_runtime_dlls_are_classified_separately() -> None:
    imports = ["KERNEL32.dll", "api-ms-win-crt-heap-l1-1-0.dll", "vulkan-1.dll", "OpenCL.dll", "libwinpthread-1.dll"]
    # Driver-provided DLLs are never bundled (the system copy is the only valid one)...
    assert find_non_system_dlls(imports) == ["libwinpthread-1.dll"]
    assert is_windows_system_dll("vulkan-1.dll")
    # ...but a self-contained binary must not need them to start either.
    assert find_driver_runtime_dlls(imports) == ["vulkan-1.dll", "OpenCL.dll"]


def _package_workspace(tmp_path: Path, dll_names: list[str]) -> Path:
    (tmp_path / "out" / "bin").mkdir(parents=True)
    (tmp_path / "out" / "bin" / "ffmpeg.exe").write_bytes(_pe64(dll_names))
    cfg = BuildConfig.from_profile("ffmpeg-full")
    cfg.prefix_dir = tmp_path / "out"
    cfg.work_dir = tmp_path / "work"
    cfg.msys2_root = tmp_path / "no-msys2"
    cfg_file = tmp_path / "mab.toml"
    cfg.save(cfg_file)
    return cfg_file


SYSTEM_ONLY = ["KERNEL32.dll", "ADVAPI32.dll", "api-ms-win-crt-stdio-l1-1-0.dll", "bcrypt.dll", "WS2_32.dll"]


def test_package_strict_accepts_system_only_imports(tmp_path: Path, capsys) -> None:
    cfg_file = _package_workspace(tmp_path, SYSTEM_ONLY)
    rc = main(["package", "-c", str(cfg_file), "-o", str(tmp_path / "ok.zip"), "--no-strip", "--no-verify", "--strict"])
    assert rc == 0
    assert "self-contained" in capsys.readouterr().out


@pytest.mark.parametrize("extra", ["libstdc++-6.dll", "vulkan-1.dll", "OpenCL.dll"])
def test_package_strict_rejects_external_dlls(tmp_path: Path, capsys, extra: str) -> None:
    cfg_file = _package_workspace(tmp_path, SYSTEM_ONLY + [extra])
    args = ["package", "-c", str(cfg_file), "-o", str(tmp_path / "bad.zip"), "--no-strip", "--no-verify"]
    assert main(args) == 0  # reported as a warning only
    assert extra in capsys.readouterr().out
    assert main(args + ["--strict"]) == 1
    assert "Strict check failed for: ffmpeg.exe" in capsys.readouterr().err


def test_package_ignores_helper_tools_of_library_recipes(tmp_path: Path, capsys) -> None:
    cfg_file = _package_workspace(tmp_path, SYSTEM_ONLY)
    bin_dir = tmp_path / "out" / "bin"
    # Tools installed by library recipes are dynamically linked and are not applications.
    (bin_dir / "aomenc.exe").write_bytes(_pe64(SYSTEM_ONLY + ["libstdc++-6.dll", "libwinpthread-1.dll"]))
    (bin_dir / "vmaf.exe").write_bytes(_pe64(SYSTEM_ONLY + ["libgcc_s_seh-1.dll"]))
    (bin_dir / "ffprobe.exe").write_bytes(_pe64(SYSTEM_ONLY))

    cfg = BuildConfig.load(cfg_file)
    res = package_build(cfg, base_dir=tmp_path, output_zip=tmp_path / "t.zip", strip=False, verify=False)
    assert [b.name for b in res.binaries] == ["ffmpeg.exe", "ffprobe.exe"]
    assert res.non_system_dlls == {}

    rc = main(["package", "-c", str(cfg_file), "-o", str(tmp_path / "s.zip"), "--no-strip", "--no-verify", "--strict"])
    assert rc == 0
    assert "aomenc" not in capsys.readouterr().out


def test_package_falls_back_to_all_executables_for_library_only_targets(tmp_path: Path) -> None:
    _package_workspace(tmp_path, SYSTEM_ONLY)
    (tmp_path / "out" / "bin" / "ffmpeg.exe").rename(tmp_path / "out" / "bin" / "vmaf.exe")
    cfg = BuildConfig.load(tmp_path / "mab.toml")
    cfg.targets = ["vmaf"]
    res = package_build(cfg, base_dir=tmp_path, output_zip=tmp_path / "l.zip", strip=False, verify=False)
    assert [b.name for b in res.binaries] == ["vmaf.exe"]


def test_package_result_reports_driver_dlls(tmp_path: Path) -> None:
    _package_workspace(tmp_path, SYSTEM_ONLY + ["vulkan-1.dll"])
    cfg = BuildConfig.load(tmp_path / "mab.toml")
    res = package_build(cfg, base_dir=tmp_path, output_zip=tmp_path / "p.zip", strip=False, verify=False)
    assert res.non_system_dlls == {}
    assert res.driver_dlls == {"ffmpeg.exe": ["vulkan-1.dll"]}


def _write_ffmpeg_config(build_dir: Path, *, cuda_llvm: int) -> None:
    build_dir.mkdir(parents=True)
    (build_dir / "config.h").write_text(
        "#define FFMPEG_CONFIGURATION \"--prefix=/d/out --disable-autodetect --enable-gpl "
        "--enable-pthreads --enable-libx264 --enable-libopencore-amrnb --enable-encoder=flac "
        "--enable-cuda-llvm --extra-libs='-lstdc++ -lpthread -lm'\"\n"
        "#define CONFIG_GPL 1\n"
        "#define HAVE_PTHREADS 1\n"
        "#define CONFIG_LIBX264 1\n"
        "#define CONFIG_LIBOPENCORE_AMRNB 1\n"
        f"#define CONFIG_CUDA_LLVM {cuda_llvm}\n",
        encoding="utf-8",
    )


def test_ffmpeg_feature_audit_finds_silently_dropped_features(tmp_path: Path) -> None:
    assert audit_ffmpeg_features(tmp_path / "missing") == []  # nothing built yet

    ok_dir = tmp_path / "ok"
    _write_ffmpeg_config(ok_dir, cuda_llvm=1)
    assert audit_ffmpeg_features(ok_dir) == []

    bad_dir = tmp_path / "bad"
    _write_ffmpeg_config(bad_dir, cuda_llvm=0)
    assert audit_ffmpeg_features(bad_dir) == ["--enable-cuda-llvm"]


def test_package_strict_fails_when_ffmpeg_dropped_a_feature(tmp_path: Path, capsys) -> None:
    cfg_file = _package_workspace(tmp_path, SYSTEM_ONLY)
    _write_ffmpeg_config(tmp_path / "work" / "build" / "ffmpeg", cuda_llvm=0)
    args = ["package", "-c", str(cfg_file), "-o", str(tmp_path / "f.zip"), "--no-strip", "--no-verify"]
    assert main(args) == 0
    assert "--enable-cuda-llvm" in capsys.readouterr().out
    assert main(args + ["--strict"]) == 1
    assert "ffmpeg features --enable-cuda-llvm" in capsys.readouterr().err


# --------------------------------------------------------------------------------------
# wizard
# --------------------------------------------------------------------------------------


def test_wizard_all_keyword_selects_every_optional_library(tmp_path: Path) -> None:
    reg = RecipeRegistry.load_default()
    # profile=2 (standard), toolchain=1, license=2 (gpl), ffmpeg=y, mpv=n, customize=y,
    # selection="all", msys2 root, prefix, jobs, static=y, save=y, build=n
    answers = iter(["2", "1", "2", "y", "n", "y", "all", "", "", "4", "y", "y", "n"])
    captured: list[str] = []
    cfg, _ = run_wizard(
        reg,
        output_path=tmp_path / "wizard.toml",
        input_fn=lambda _prompt: next(answers),
        print_fn=captured.append,
        style=Style(enabled=False),
    )
    assert cfg.all_optional is True
    assert cfg.license == LicenseTier.GPL
    preview = "\n".join(captured)
    assert "lame" in preview and "xvid" in preview
    assert BuildConfig.load(tmp_path / "wizard.toml").all_optional is True


def test_ffmpeg_is_patched_only_for_the_libraries_that_need_it(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    plan = _full_plan(engine)
    ffmpeg = plan.recipes["ffmpeg"]
    with_all = engine.render_commands(ffmpeg, Path("src"), Path("bld"), plan.active_deps_for("ffmpeg"))
    configure = next(i for i, c in enumerate(with_all) if "/configure\" --prefix=" in c)
    # Pristine sources first, then one patch per library, all before configure.
    assert with_all[0].startswith('git -C "src" reset --hard -q')
    patches = [c for c in with_all[:configure] if c.startswith("curl -fsSL")]
    assert len(patches) == 3
    assert sum("git -C" in c and " apply " in c for c in patches) == 2  # svt-hevc, vvdec
    assert sum("patch -p1 -F2" in c for c in patches) == 1  # svt-vp9: one hunk needs fuzz
    for flag in ("--enable-libsvthevc", "--enable-libvvdec", "--enable-libsvtvp9"):
        assert flag in with_all[configure], flag

    without = engine.render_commands(ffmpeg, Path("src"), Path("bld"), ["x264"])
    assert not any(c.startswith("curl -fsSL") for c in without)
    assert "--enable-libsvthevc" not in "\n".join(without)


def test_package_drops_files_programs_write_during_the_check(tmp_path: Path, monkeypatch) -> None:
    import media_autobuild.packager as packager_mod

    def writes_config(binary: Path) -> bool:  # like gpac: GPAC.cfg and Storage/ next to the exe
        (binary.parent / "GPAC.cfg").write_text("x")
        (binary.parent / "Storage").mkdir(exist_ok=True)
        return True

    monkeypatch.setattr(packager_mod, "verify_binary", writes_config)
    cfg = BuildConfig.load(_package_workspace(tmp_path, SYSTEM_ONLY))
    res = packager_mod.package_build(cfg, base_dir=tmp_path, strip=False)
    import zipfile

    names = zipfile.ZipFile(res.archive_path).namelist()
    assert "GPAC.cfg" not in names and not any(n.startswith("Storage") for n in names)
    assert "ffmpeg.exe" in names
