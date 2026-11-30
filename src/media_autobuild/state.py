"""Incremental build state manifest for skipping up-to-date recipes."""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class BuildState:
    """Thread-safe JSON manifest recording per-recipe build fingerprints."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._data: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._data = loaded
            except (json.JSONDecodeError, OSError):
                self._data = {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)

    @staticmethod
    def compute_fingerprint(payload: dict[str, Any]) -> str:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def is_up_to_date(self, recipe_name: str, fingerprint: str) -> bool:
        with self._lock:
            entry = self._data.get(recipe_name)
            return bool(entry and entry.get("fingerprint") == fingerprint)

    def get_fingerprint(self, recipe_name: str) -> str:
        with self._lock:
            entry = self._data.get(recipe_name)
            return str(entry.get("fingerprint", "")) if entry else ""

    def record_success(self, recipe_name: str, fingerprint: str, source_rev: str) -> None:
        with self._lock:
            self._data[recipe_name] = {
                "fingerprint": fingerprint,
                "source_rev": source_rev,
                "built_at": datetime.now(timezone.utc).isoformat(),
            }
            self._save()

    def clear(self, recipe_name: str | None = None) -> None:
        with self._lock:
            if recipe_name is None:
                self._data.clear()
            else:
                self._data.pop(recipe_name, None)
            self._save()
