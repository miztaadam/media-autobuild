"""Reproducible source lockfile (media-autobuild.lock) for pinning exact git revisions."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from media_autobuild.models import Recipe

DEFAULT_LOCK_FILENAME = "media-autobuild.lock"


class LockError(RuntimeError):
    """Raised when resolving or loading a lockfile fails."""


@dataclass
class LockedEntry:
    name: str
    url: str
    ref: str
    commit: str
    locked_at: str


@dataclass
class Lockfile:
    """Pinned source revisions for reproducible builds."""

    entries: dict[str, LockedEntry] = field(default_factory=dict)
    schema_version: int = 1

    @classmethod
    def load(cls, path: Path) -> "Lockfile":
        if not path.is_file():
            return cls()
        raw = json.loads(path.read_text(encoding="utf-8"))
        entries: dict[str, LockedEntry] = {}
        for name, item in raw.get("recipes", {}).items():
            entries[name] = LockedEntry(
                name=name,
                url=str(item.get("url", "")),
                ref=str(item.get("ref", "HEAD")),
                commit=str(item.get("commit", "")),
                locked_at=str(item.get("locked_at", "")),
            )
        return cls(entries=entries, schema_version=int(raw.get("schema_version", 1)))

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": self.schema_version,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "recipes": {
                name: {
                    "url": e.url,
                    "ref": e.ref,
                    "commit": e.commit,
                    "locked_at": e.locked_at,
                }
                for name, e in sorted(self.entries.items())
            },
        }
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return path

    def commit_map(self) -> dict[str, str]:
        return {name: e.commit for name, e in self.entries.items() if e.commit}


def resolve_remote_commit(url: str, ref: str = "HEAD") -> str:
    """Query a remote git repository for the commit SHA of `ref` via `git ls-remote`."""
    git = shutil.which("git")
    if not git:
        raise LockError("git executable not found on PATH")
    proc = subprocess.run(
        [git, "ls-remote", url, ref],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        raise LockError(f"git ls-remote failed for {url} ({ref}): {proc.stderr.strip()}")
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if parts:
            return parts[0]
    raise LockError(f"No commit found for {url} @ {ref}")


def resolve_local_commit(repo_dir: Path) -> str | None:
    """Read HEAD commit SHA from an existing local git clone, or None if missing."""
    if not (repo_dir / ".git").exists():
        return None
    git = shutil.which("git")
    if not git:
        return None
    proc = subprocess.run(
        [git, "-C", str(repo_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        return proc.stdout.strip()
    return None


def generate_lockfile(
    recipes: Iterable[Recipe],
    *,
    sources_dir: Path | None = None,
    from_local: bool = False,
) -> Lockfile:
    """Resolve current commit SHAs for the given recipes into a Lockfile."""
    now = datetime.now(timezone.utc).isoformat()
    lock = Lockfile()
    for recipe in recipes:
        if recipe.source.type != "git":
            continue
        commit: str | None = None
        if from_local and sources_dir is not None:
            commit = resolve_local_commit(sources_dir / recipe.name)
        if not commit:
            if from_local:
                continue
            urls = (recipe.source.url, *recipe.source.mirrors)
            for idx, url in enumerate(urls):
                try:
                    commit = resolve_remote_commit(url, recipe.source.ref)
                    break
                except LockError:
                    if idx == len(urls) - 1:
                        raise
        lock.entries[recipe.name] = LockedEntry(
            name=recipe.name,
            url=recipe.source.url,
            ref=recipe.source.ref,
            commit=commit,
            locked_at=now,
        )
    return lock
