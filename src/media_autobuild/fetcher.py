"""Source fetching (git & tarball) with SHA-256 verification and revision fingerprinting."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import tarfile
import time
import urllib.request
import zipfile
from pathlib import Path

from media_autobuild.models import Recipe


class FetchError(RuntimeError):
    """Raised when fetching or verifying a recipe source fails."""


class SourceFetcher:
    """Downloads, updates, and fingerprints recipe source trees."""

    # A full build clones dozens of upstream repositories; a single dropped connection must not
    # fail a recipe, so network operations are retried with a growing pause in between.
    # After the last attempt a recipe's ``source.mirrors`` are tried the same way.
    NETWORK_ATTEMPTS = 3
    NETWORK_RETRY_DELAY_SEC = 5.0

    def __init__(
        self,
        sources_dir: Path,
        *,
        update_sources: bool = True,
        locked_revs: dict[str, str] | None = None,
    ) -> None:
        self.sources_dir = sources_dir
        self.update_sources = update_sources
        self.locked_revs = dict(locked_revs or {})

    def source_root(self, recipe: Recipe) -> Path:
        return self.sources_dir / recipe.name

    def effective_source_dir(self, recipe: Recipe) -> Path:
        root = self.source_root(recipe)
        return root / recipe.source.subdir if recipe.source.subdir else root

    def fetch(self, recipe: Recipe, *, dry_run: bool = False) -> tuple[Path, str]:
        """Ensure recipe source exists locally and return (effective_src_dir, revision_hash)."""
        dest = self.source_root(recipe)
        pinned = self.locked_revs.get(recipe.name)
        if recipe.source.type == "pacman":
            # Prebuilt MSYS2 package: nothing to download, the package list is the revision.
            return self.effective_source_dir(recipe), "pacman:" + ",".join(recipe.pacman_deps)
        if dry_run:
            return self.effective_source_dir(recipe), f"dry-run:{pinned or recipe.source.ref}"

        self.sources_dir.mkdir(parents=True, exist_ok=True)
        if recipe.source.type == "git":
            rev = self._fetch_git(recipe, dest, pinned_commit=pinned)
        elif recipe.source.type == "tarball":
            rev = self._fetch_tarball(recipe, dest)
        else:
            raise FetchError(f"Unsupported source type: {recipe.source.type}")
        return self.effective_source_dir(recipe), rev

    def _fetch_git(self, recipe: Recipe, dest: Path, *, pinned_commit: str | None = None) -> str:
        git = shutil.which("git")
        if not git:
            raise FetchError("git executable not found on PATH")

        spec = recipe.source
        if not (dest / ".git").exists():
            if dest.exists():
                shutil.rmtree(dest)
            cmd = [git, "clone"]
            if not pinned_commit:
                if spec.shallow and spec.ref == "HEAD":
                    cmd.extend(["--depth", "1"])
                elif spec.shallow and spec.ref != "HEAD":
                    cmd.extend(["--depth", "1", "--branch", spec.ref])
            if spec.submodules:
                cmd.append("--recurse-submodules")
            failures: list[str] = []
            for url in (spec.url, *spec.mirrors):
                try:
                    self._run_network([*cmd, url, str(dest)], recipe.name, cleanup=dest)
                    break
                except FetchError as exc:
                    failures.append(str(exc))
                    if dest.exists():
                        shutil.rmtree(dest, ignore_errors=True)
            else:
                raise FetchError("\n".join(failures))
            if pinned_commit:
                self._run([git, "-C", str(dest), "checkout", pinned_commit], recipe.name)
        elif pinned_commit:
            cur = self._run([git, "-C", str(dest), "rev-parse", "HEAD"], recipe.name).stdout.strip()
            if cur != pinned_commit:
                self._run_network([git, "-C", str(dest), "fetch", "--all", "--tags"], recipe.name)
                self._run([git, "-C", str(dest), "checkout", pinned_commit], recipe.name)
        elif self.update_sources:
            # Recipes may patch tracked files in pre_configure; a fast-forward needs them pristine.
            self._run([git, "-C", str(dest), "reset", "--hard", "-q"], recipe.name)
            self._run_network(
                [git, "-C", str(dest), "fetch", "--all", "--tags", "--prune"], recipe.name
            )
            if spec.ref and spec.ref != "HEAD":
                self._run([git, "-C", str(dest), "checkout", spec.ref], recipe.name)
            else:
                self._run_network([git, "-C", str(dest), "pull", "--ff-only"], recipe.name)
            if spec.submodules:
                self._run_network(
                    [git, "-C", str(dest), "submodule", "update", "--init", "--recursive"],
                    recipe.name,
                )

        proc = self._run([git, "-C", str(dest), "rev-parse", "HEAD"], recipe.name)
        return proc.stdout.strip()

    def _fetch_tarball(self, recipe: Recipe, dest: Path) -> str:
        spec = recipe.source
        archive_dir = self.sources_dir / "_archives"
        archive_dir.mkdir(parents=True, exist_ok=True)
        filename = spec.url.rstrip("/").split("/")[-1] or f"{recipe.name}.tar.gz"
        archive_path = archive_dir / f"{recipe.name}-{filename}"

        if not archive_path.is_file():
            for attempt in range(1, self.NETWORK_ATTEMPTS + 1):
                try:
                    urllib.request.urlretrieve(spec.url, archive_path)
                    break
                except Exception as exc:
                    archive_path.unlink(missing_ok=True)
                    if attempt >= self.NETWORK_ATTEMPTS:
                        raise FetchError(
                            f"{recipe.name}: failed to download {spec.url}: {exc}"
                        ) from exc
                    time.sleep(self.NETWORK_RETRY_DELAY_SEC * attempt)

        digest = self._sha256_file(archive_path)
        if spec.sha256 and digest.lower() != spec.sha256.lower():
            archive_path.unlink(missing_ok=True)
            raise FetchError(
                f"{recipe.name}: SHA-256 mismatch for {filename} "
                f"(expected {spec.sha256}, got {digest})"
            )

        marker = dest / ".mab-tarball-sha256"
        if not dest.exists() or not marker.is_file() or marker.read_text().strip() != digest:
            if dest.exists():
                shutil.rmtree(dest)
            dest.mkdir(parents=True, exist_ok=True)
            self._extract_archive(archive_path, dest)
            marker.write_text(digest, encoding="utf-8")

        return digest

    @staticmethod
    def _extract_archive(archive_path: Path, dest: Path) -> None:
        if archive_path.suffix == ".zip":
            with zipfile.ZipFile(archive_path) as zf:
                zf.extractall(dest)
        else:
            with tarfile.open(archive_path, "r:*") as tf:
                tf.extractall(dest, filter="data")

        # Flatten single top-level directory if archive wrapped everything in one folder
        entries = [p for p in dest.iterdir() if not p.name.startswith(".mab-")]
        if len(entries) == 1 and entries[0].is_dir():
            inner = entries[0]
            for child in inner.iterdir():
                shutil.move(str(child), str(dest / child.name))
            inner.rmdir()

    @staticmethod
    def _sha256_file(path: Path) -> str:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()

    def _run_network(
        self,
        cmd: list[str],
        recipe_name: str,
        *,
        cleanup: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run a git command that talks to a remote, retrying transient failures.

        ``cleanup`` is a directory a failed attempt may leave half-written (a clone target); it is
        removed before the next try.
        """
        for attempt in range(1, self.NETWORK_ATTEMPTS + 1):
            try:
                return self._run(cmd, recipe_name)
            except FetchError:
                if attempt >= self.NETWORK_ATTEMPTS:
                    raise
                if cleanup is not None and cleanup.exists():
                    shutil.rmtree(cleanup, ignore_errors=True)
                time.sleep(self.NETWORK_RETRY_DELAY_SEC * attempt)
        raise AssertionError("unreachable")

    @staticmethod
    def _run(cmd: list[str], recipe_name: str) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise FetchError(
                f"{recipe_name}: command failed: {' '.join(cmd)}\n{proc.stderr or proc.stdout}"
            )
        return proc
