"""Minimal zero-dependency ANSI terminal UI utilities."""

from __future__ import annotations

import os
import sys
from typing import Iterable, Sequence


def _supports_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()


class Style:
    """ANSI color wrapper that degrades cleanly on non-TTY streams."""

    def __init__(self, enabled: bool | None = None) -> None:
        self.enabled = _supports_color() if enabled is None else enabled

    def _wrap(self, code: str, text: str) -> str:
        if not self.enabled:
            return text
        return f"\033[{code}m{text}\033[0m"

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def dim(self, text: str) -> str:
        return self._wrap("2", text)

    def cyan(self, text: str) -> str:
        return self._wrap("36", text)

    def green(self, text: str) -> str:
        return self._wrap("32", text)

    def yellow(self, text: str) -> str:
        return self._wrap("33", text)

    def red(self, text: str) -> str:
        return self._wrap("31", text)

    def magenta(self, text: str) -> str:
        return self._wrap("35", text)

    def banner(self, title: str, subtitle: str = "") -> str:
        line = "=" * max(len(title) + 4, 54)
        out = [self.cyan(line), self.bold(f"  {title}")]
        if subtitle:
            out.append(self.dim(f"  {subtitle}"))
        out.append(self.cyan(line))
        return "\n".join(out)


def format_table(headers: Sequence[str], rows: Iterable[Sequence[str]]) -> str:
    """Render a clean aligned plain-text table."""
    materialized = [list(r) for r in rows]
    widths = [len(h) for h in headers]
    for row in materialized:
        for idx, cell in enumerate(row):
            if idx < len(widths):
                widths[idx] = max(widths[idx], len(cell))
            else:
                widths.append(len(cell))

    def _fmt(cells: Sequence[str]) -> str:
        return "  ".join(str(c).ljust(widths[i]) for i, c in enumerate(cells))

    lines = [
        _fmt(headers),
        "  ".join("-" * w for w in widths),
    ]
    for row in materialized:
        lines.append(_fmt(row))
    return "\n".join(lines)
