"""Declarative TOML recipe loader and registry."""

from __future__ import annotations

import sys
import tomllib
from importlib import resources
from pathlib import Path, PurePosixPath
from typing import Iterator

from media_autobuild.models import BuildSpec, BuildSystem, Recipe, SourceSpec

VALID_BUILD_SYSTEMS: set[str] = {"autotools", "cmake", "meson", "make", "custom", "pacman"}
VALID_SOURCE_TYPES: set[str] = {"git", "tarball", "pacman"}


class RecipeError(ValueError):
    """Raised when a recipe TOML file is malformed or invalid."""


def parse_recipe_dict(data: dict[str, object], recipe_path: Path | None = None) -> Recipe:
    """Parse and validate a recipe dictionary loaded from TOML."""
    meta = data.get("recipe")
    source_raw = data.get("source")
    build_raw = data.get("build")
    if not isinstance(meta, dict):
        raise RecipeError(f"{recipe_path}: missing [recipe] table")
    if not isinstance(build_raw, dict):
        raise RecipeError(f"{recipe_path}: missing [build] table")
    # Recipes backed by prebuilt MSYS2 packages need no [source] table at all.
    if source_raw is None and str(build_raw.get("system", "")).strip() == "pacman":
        source_raw = {"type": "pacman"}
    if not isinstance(source_raw, dict):
        raise RecipeError(f"{recipe_path}: missing [source] table")

    name = str(meta.get("name", "")).strip()
    if not name:
        raise RecipeError(f"{recipe_path}: [recipe].name is required")

    source_type = str(source_raw.get("type", "git")).strip()
    if source_type not in VALID_SOURCE_TYPES:
        raise RecipeError(f"{name}: invalid source.type '{source_type}'")
    source_url = str(source_raw.get("url", "")).strip()
    if not source_url and source_type != "pacman":
        raise RecipeError(f"{name}: source.url is required")

    mirrors_raw = source_raw.get("mirrors", [])
    if not isinstance(mirrors_raw, list):
        raise RecipeError(f"{name}: source.mirrors must be a list of URLs")

    source = SourceSpec(
        type=source_type,  # type: ignore[arg-type]
        url=source_url,
        ref=str(source_raw.get("ref", "HEAD")),
        sha256=str(source_raw.get("sha256", "")),
        subdir=str(source_raw.get("subdir", "")),
        shallow=bool(source_raw.get("shallow", True)),
        submodules=bool(source_raw.get("submodules", False)),
        mirrors=tuple(str(m).strip() for m in mirrors_raw if str(m).strip()),
    )

    build_system = str(build_raw.get("system", "")).strip()
    if build_system not in VALID_BUILD_SYSTEMS:
        raise RecipeError(f"{name}: invalid build.system '{build_system}'")
    if (build_system == "pacman") != (source_type == "pacman"):
        raise RecipeError(
            f"{name}: build.system 'pacman' and source.type 'pacman' must be used together"
        )

    dep_flags_raw = build_raw.get("dep_flags", {})
    dep_flags: dict[str, tuple[str, ...]] = {}
    if isinstance(dep_flags_raw, dict):
        for dep_name, flags in dep_flags_raw.items():
            if isinstance(flags, list):
                dep_flags[str(dep_name)] = tuple(str(f) for f in flags)
            elif isinstance(flags, str):
                dep_flags[str(dep_name)] = (flags,)

    dep_pre_raw = build_raw.get("dep_pre_configure", {})
    dep_pre_configure: dict[str, tuple[str, ...]] = {}
    if isinstance(dep_pre_raw, dict):
        for dep_name, cmds in dep_pre_raw.items():
            if isinstance(cmds, list):
                dep_pre_configure[str(dep_name)] = tuple(str(c) for c in cmds)
            elif isinstance(cmds, str):
                dep_pre_configure[str(dep_name)] = (cmds,)

    env_raw = build_raw.get("env", {})
    env = {str(k): str(v) for k, v in env_raw.items()} if isinstance(env_raw, dict) else {}

    def _tup(val: object) -> tuple[str, ...]:
        if isinstance(val, list):
            return tuple(str(x) for x in val)
        return ()

    pc_fixups_raw = build_raw.get("pc_fixups", {})
    pc_fixups: dict[str, tuple[str, ...]] = {}
    if isinstance(pc_fixups_raw, dict):
        for pc_name, flags in pc_fixups_raw.items():
            if isinstance(flags, list):
                pc_fixups[str(pc_name)] = tuple(str(f) for f in flags)
            elif isinstance(flags, str):
                pc_fixups[str(pc_name)] = (flags,)

    pc_replacements_raw = build_raw.get("pc_replacements", {})
    pc_replacements: dict[str, dict[str, str]] = {}
    if isinstance(pc_replacements_raw, dict):
        for pc_name, mapping in pc_replacements_raw.items():
            if isinstance(mapping, dict):
                pc_replacements[str(pc_name)] = {str(k): str(v) for k, v in mapping.items()}

    files_raw = build_raw.get("files", {})
    if not isinstance(files_raw, dict):
        raise RecipeError(f"{name}: build.files must be a table of file name -> content")
    files: dict[str, str] = {}
    for file_name, content in files_raw.items():
        rel = PurePosixPath(str(file_name))
        # The files land in the recipe's own build directory, never anywhere else.
        if rel.is_absolute() or not rel.parts or ".." in rel.parts or "\\" in str(file_name) or ":" in str(file_name):
            raise RecipeError(
                f"{name}: build.files name '{file_name}' must be a relative path inside the build directory"
            )
        if not isinstance(content, str):
            raise RecipeError(f"{name}: build.files.'{file_name}' must be a string")
        files[str(file_name)] = content

    build = BuildSpec(
        system=build_system,  # type: ignore[arg-type]
        configure_flags=_tup(build_raw.get("configure_flags")),
        cmake_flags=_tup(build_raw.get("cmake_flags")),
        meson_flags=_tup(build_raw.get("meson_flags")),
        make_flags=_tup(build_raw.get("make_flags")),
        install_flags=_tup(build_raw.get("install_flags")),
        pre_configure=_tup(build_raw.get("pre_configure")),
        post_install=_tup(build_raw.get("post_install")),
        custom_commands=_tup(build_raw.get("custom_commands")),
        env=env,
        out_of_tree=bool(build_raw.get("out_of_tree", True)),
        files=files,
        dep_flags=dep_flags,
        dep_pre_configure=dep_pre_configure,
        gpl_flags=_tup(build_raw.get("gpl_flags")),
        nonfree_flags=_tup(build_raw.get("nonfree_flags")),
        static_flags=_tup(build_raw.get("static_flags")),
        shared_flags=_tup(build_raw.get("shared_flags")),
        pc_fixups=pc_fixups,
        pc_replacements=pc_replacements,
    )

    deps_table = data.get("dependencies", {})
    if not isinstance(deps_table, dict):
        deps_table = {}

    if build_system == "pacman" and not _tup(deps_table.get("pacman")):
        raise RecipeError(f"{name}: pacman recipes must list at least one [dependencies].pacman package")

    return Recipe(
        name=name,
        version=str(meta.get("version", "pacman" if build_system == "pacman" else "git")),
        description=str(meta.get("description", "")),
        category=str(meta.get("category", "misc")),
        license=str(meta.get("license", "UNKNOWN")),
        homepage=str(meta.get("homepage", "")),
        source=source,
        build=build,
        deps=_tup(deps_table.get("required")),
        optional_deps=_tup(deps_table.get("optional")),
        pacman_deps=_tup(deps_table.get("pacman")),
        produces=_tup(meta.get("produces")),
        recipe_path=recipe_path,
    )


def load_recipe_file(path: Path) -> Recipe:
    """Load a single TOML recipe file."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return parse_recipe_dict(data, recipe_path=path)


class RecipeRegistry:
    """In-memory index of bundled and user-supplied TOML recipes."""

    def __init__(self, recipes: dict[str, Recipe] | None = None) -> None:
        self._recipes: dict[str, Recipe] = dict(recipes or {})

    @classmethod
    def load_default(cls, extra_dir: Path | None = None) -> "RecipeRegistry":
        reg = cls()
        meipass = getattr(sys, "_MEIPASS", None)
        frozen_recipes = Path(meipass) / "media_autobuild" / "recipes" if meipass else None
        if frozen_recipes is not None and frozen_recipes.is_dir():
            for path in sorted(frozen_recipes.glob("*.toml")):
                reg.register(load_recipe_file(path))
        else:
            bundled = resources.files("media_autobuild").joinpath("recipes")
            for entry in sorted(bundled.iterdir(), key=lambda p: p.name):
                if entry.name.endswith(".toml"):
                    text = entry.read_text(encoding="utf-8")
                    recipe = parse_recipe_dict(tomllib.loads(text), recipe_path=Path(entry.name))
                    reg.register(recipe)
        if extra_dir is not None and extra_dir.is_dir():
            for path in sorted(extra_dir.glob("*.toml")):
                reg.register(load_recipe_file(path))
        reg.validate()
        return reg

    def register(self, recipe: Recipe) -> None:
        self._recipes[recipe.name] = recipe

    def get(self, name: str) -> Recipe:
        if name not in self._recipes:
            raise KeyError(f"Unknown recipe: '{name}'")
        return self._recipes[name]

    def __contains__(self, name: str) -> bool:
        return name in self._recipes

    def __len__(self) -> int:
        return len(self._recipes)

    def __iter__(self) -> Iterator[Recipe]:
        for name in sorted(self._recipes):
            yield self._recipes[name]

    def names(self) -> list[str]:
        return sorted(self._recipes)

    def by_category(self) -> dict[str, list[Recipe]]:
        grouped: dict[str, list[Recipe]] = {}
        for recipe in self:
            grouped.setdefault(recipe.category, []).append(recipe)
        return grouped

    def validate(self) -> None:
        """Verify all declared dependencies reference registered recipes."""
        for recipe in self._recipes.values():
            for dep in recipe.deps:
                if dep not in self._recipes:
                    raise RecipeError(
                        f"Recipe '{recipe.name}' requires unknown dependency '{dep}'"
                    )
            for opt in recipe.optional_deps:
                if opt not in self._recipes:
                    raise RecipeError(
                        f"Recipe '{recipe.name}' lists unknown optional dependency '{opt}'"
                    )
            for dep_flag_key in recipe.build.dep_flags:
                if dep_flag_key not in self._recipes:
                    raise RecipeError(
                        f"Recipe '{recipe.name}' has dep_flags for unknown recipe '{dep_flag_key}'"
                    )
