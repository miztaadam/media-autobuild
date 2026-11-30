"""DAG dependency resolver with cycle detection, license gating, and wave scheduling."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from media_autobuild.models import LicenseTier, Recipe, Toolchain
from media_autobuild.registry import RecipeRegistry


class DependencyError(RuntimeError):
    """Base error for dependency resolution failures."""


class CycleError(DependencyError):
    """Raised when a circular dependency is detected in the recipe graph."""

    def __init__(self, cycle: Sequence[str]) -> None:
        self.cycle = list(cycle)
        super().__init__(f"Dependency cycle detected: {' -> '.join(self.cycle)}")


class LicenseViolationError(DependencyError):
    """Raised when a required recipe violates the configured license ceiling."""

    def __init__(self, recipe: str, recipe_license: str, allowed: LicenseTier) -> None:
        self.recipe = recipe
        self.recipe_license = recipe_license
        self.allowed = allowed
        super().__init__(
            f"Recipe '{recipe}' ({recipe_license}) is not permitted under license tier '{allowed.value}'"
        )


@dataclass
class BuildPlan:
    """Resolved DAG build plan ready for execution or inspection."""

    targets: list[str]
    order: list[str]
    waves: list[list[str]]
    edges: dict[str, list[str]]  # recipe -> list of active direct dependencies
    skipped_optional: dict[str, str] = field(default_factory=dict)  # dep -> reason
    recipes: dict[str, Recipe] = field(default_factory=dict)

    def active_deps_for(self, name: str) -> list[str]:
        return list(self.edges.get(name, ()))

    def pacman_packages(self, toolchain: Toolchain) -> list[str]:
        """Collect and resolve all MSYS2 pacman packages required by this plan."""
        base_tools = [
            f"{toolchain.mingw_prefix}-toolchain",
            f"{toolchain.mingw_prefix}-cmake",
            f"{toolchain.mingw_prefix}-meson",
            f"{toolchain.mingw_prefix}-ninja",
            f"{toolchain.mingw_prefix}-pkgconf",
            f"{toolchain.mingw_prefix}-nasm",
            f"{toolchain.mingw_prefix}-yasm",
            "git",
            "make",
            "autoconf",
            "automake",
            "libtool",
            "patch",
            "tar",
            "unzip",
        ]
        pkgs: set[str] = set(base_tools)
        for name in self.order:
            recipe = self.recipes[name]
            for raw_pkg in recipe.pacman_deps:
                pkgs.add(raw_pkg.format(mingw_prefix=toolchain.mingw_prefix))
        return sorted(pkgs)

    def render_tree(self) -> str:
        """Render an ASCII dependency tree rooted at the requested targets."""
        lines: list[str] = []

        def _walk(node: str, prefix: str, is_last: bool, seen: set[str]) -> None:
            connector = "`-- " if is_last else "|-- "
            recipe = self.recipes[node]
            tag = f"[{recipe.build.system}, {recipe.license}]"
            if node in seen:
                lines.append(f"{prefix}{connector}{node} {tag} (shared)")
                return
            lines.append(f"{prefix}{connector}{node} {tag}")
            next_seen = seen | {node}
            deps = self.edges.get(node, [])
            child_prefix = prefix + ("    " if is_last else "|   ")
            for idx, dep in enumerate(deps):
                _walk(dep, child_prefix, idx == len(deps) - 1, next_seen)

        for idx, target in enumerate(self.targets):
            recipe = self.recipes[target]
            lines.append(f"{target} [{recipe.build.system}, {recipe.license}]")
            deps = self.edges.get(target, [])
            for d_idx, dep in enumerate(deps):
                _walk(dep, "", d_idx == len(deps) - 1, {target})
            if idx < len(self.targets) - 1:
                lines.append("")
        return "\n".join(lines)

    def to_dot(self) -> str:
        """Export the resolved dependency graph in Graphviz DOT format."""
        lines = [
            "digraph media_autobuild {",
            '  rankdir="BT";',
            '  node [shape=box, style="rounded,filled", fillcolor="#1e293b", fontcolor="#f8fafc"];',
        ]
        for name in self.order:
            recipe = self.recipes[name]
            fill = "#0f766e" if name in self.targets else "#1e293b"
            lines.append(
                f'  "{name}" [label="{name}\\n({recipe.build.system})", fillcolor="{fill}"];'
            )
        for name in self.order:
            for dep in self.edges.get(name, []):
                lines.append(f'  "{dep}" -> "{name}";')
        lines.append("}")
        return "\n".join(lines)


class DependencyGraph:
    """Resolves recipe dependencies into an acyclic, wave-scheduled BuildPlan."""

    def __init__(self, registry: RecipeRegistry) -> None:
        self.registry = registry

    def resolve(
        self,
        targets: Sequence[str],
        *,
        enabled_optional: Iterable[str] = (),
        disabled: Iterable[str] = (),
        license_tier: LicenseTier = LicenseTier.NONFREE,
        include_all_optional: bool = False,
    ) -> BuildPlan:
        """Resolve targets and transitive dependencies into a topological BuildPlan."""
        if not targets:
            raise DependencyError("At least one build target must be specified.")

        enabled_set = set(enabled_optional)
        disabled_set = set(disabled)
        target_list = list(dict.fromkeys(targets))

        for target in target_list:
            if target not in self.registry:
                raise DependencyError(f"Unknown target recipe: '{target}'")
            if target in disabled_set:
                raise DependencyError(f"Target '{target}' is also listed in disabled_deps")

        selected: dict[str, Recipe] = {}
        edges: dict[str, list[str]] = {}
        skipped_optional: dict[str, str] = {}

        # Step 1: Collect reachable subgraph with license enforcement.
        queue: deque[str] = deque(target_list)
        while queue:
            name = queue.popleft()
            if name in selected:
                continue
            recipe = self.registry.get(name)
            if not license_tier.allows(recipe.license):
                raise LicenseViolationError(recipe.name, recipe.license, license_tier)
            selected[name] = recipe

            active_deps: list[str] = []
            for dep in recipe.deps:
                if dep in disabled_set:
                    raise DependencyError(
                        f"Required dependency '{dep}' of '{name}' is disabled"
                    )
                active_deps.append(dep)
                if dep not in selected:
                    queue.append(dep)

            for opt in recipe.optional_deps:
                if opt in disabled_set:
                    skipped_optional[opt] = "disabled by configuration"
                    continue
                if not include_all_optional and opt not in enabled_set:
                    continue
                opt_recipe = self.registry.get(opt)
                if not license_tier.allows(opt_recipe.license):
                    skipped_optional[opt] = (
                        f"requires {opt_recipe.license} (ceiling: {license_tier.value})"
                    )
                    continue
                if opt not in active_deps:
                    active_deps.append(opt)
                if opt not in selected:
                    queue.append(opt)

            edges[name] = active_deps

        # Step 2: Explicit DFS cycle detection for clear error messages.
        self._detect_cycles(edges)

        # Step 3: Kahn's algorithm grouped into parallel execution waves.
        # Edge direction for scheduling: dep -> dependent.
        dependents: dict[str, list[str]] = {n: [] for n in selected}
        in_degree: dict[str, int] = {n: 0 for n in selected}
        for node, deps in edges.items():
            for dep in deps:
                dependents[dep].append(node)
                in_degree[node] += 1

        waves: list[list[str]] = []
        order: list[str] = []
        ready = sorted(n for n, deg in in_degree.items() if deg == 0)

        while ready:
            waves.append(ready)
            order.extend(ready)
            next_ready: list[str] = []
            for node in ready:
                for child in dependents[node]:
                    in_degree[child] -= 1
                    if in_degree[child] == 0:
                        next_ready.append(child)
            ready = sorted(next_ready)

        if len(order) != len(selected):
            # Fallback safeguard if a cycle was somehow missed
            remaining = [n for n in selected if n not in order]
            raise CycleError(remaining)

        return BuildPlan(
            targets=target_list,
            order=order,
            waves=waves,
            edges=edges,
            skipped_optional=skipped_optional,
            recipes=selected,
        )

    @staticmethod
    def _detect_cycles(edges: dict[str, list[str]]) -> None:
        state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
        stack: list[str] = []

        def _dfs(node: str) -> None:
            state[node] = 1
            stack.append(node)
            for dep in edges.get(node, []):
                dep_state = state.get(dep, 0)
                if dep_state == 1:
                    idx = stack.index(dep)
                    raise CycleError(stack[idx:] + [dep])
                if dep_state == 0:
                    _dfs(dep)
            stack.pop()
            state[node] = 2

        for node in sorted(edges):
            if state.get(node, 0) == 0:
                _dfs(node)
