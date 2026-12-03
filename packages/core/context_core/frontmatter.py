"""Shared fail-closed YAML frontmatter parser for Knowledge Factory & evidence files (ADR-003)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from context_core.compression import normalize_lf_text
from context_core.models import WallSide

MAX_FRONTMATTER_BYTES = 262_144  # 256 KiB scan cap; unclosed/oversized frontmatter fails closed

_FRONTMATTER_SUFFIXES = frozenset({".md", ".markdown", ".yaml", ".yml", ".txt"})

_WALL_RANK: dict[WallSide, int] = {
    WallSide.public_side: 0,
    WallSide.private_side: 1,
    WallSide.above_the_wall: 2,
}


def split_yaml_frontmatter(raw_text: str) -> tuple[str | None, str, bool]:
    """Split optional leading YAML frontmatter from text.

    Handles UTF-8 BOM (``\\ufeff``), CRLF/CR line endings, trailing spaces/tabs on
    ``---``/``...`` delimiter lines, and closing delimiters at EOF without trailing newline.

    Returns ``(yaml_block, body, unclosed_opening)``:
    - ``(None, clean_text, False)`` when no opening ``---`` line exists.
    - ``(None, clean_text, True)`` when an opening ``---`` exists with no closing delimiter.
    - ``(yaml_block, body, False)`` when a valid opening + closing delimiter pair was found.
    """
    text = normalize_lf_text(raw_text).lstrip("\ufeff")
    lines = text.split("\n")
    if not lines or lines[0].rstrip(" \t") != "---":
        return None, text, False
    for idx in range(1, len(lines)):
        if lines[idx].rstrip(" \t") in ("---", "..."):
            yaml_block = "\n".join(lines[1:idx])
            body = "\n".join(lines[idx + 1 :])
            return yaml_block, body, False
    return None, text, True


def strip_yaml_frontmatter(raw_text: str) -> str:
    """Strip optional leading YAML frontmatter (handling BOM, trailing spaces, and ``...``)."""
    yaml_block, body, _unclosed = split_yaml_frontmatter(raw_text)
    if yaml_block is not None:
        return body.lstrip("\n")
    return normalize_lf_text(raw_text).lstrip("\ufeff")


def parse_yaml_frontmatter(raw_text: str) -> tuple[dict[str, Any], str]:
    """Parse leading YAML frontmatter mapping and body text."""
    yaml_block, body, _unclosed = split_yaml_frontmatter(raw_text)
    if yaml_block is None:
        return {}, normalize_lf_text(raw_text).lstrip("\ufeff")
    try:
        fm = yaml.safe_load(yaml_block) or {}
    except Exception:
        return {}, body.strip()
    return (fm if isinstance(fm, dict) else {}), body.strip()


def extract_frontmatter_wall_side(
    path: Path,
    *,
    max_bytes: int = MAX_FRONTMATTER_BYTES,
) -> WallSide | None:
    """Extract ``wall_side`` from a disk file's YAML frontmatter, failing closed to ``above_the_wall``.

    Fail-closed guarantees (ADR-003):
    - OSError / unreadable file -> ``WallSide.above_the_wall``
    - Opening ``---`` with no closing ``---``/``...`` within ``max_bytes`` -> ``WallSide.above_the_wall``
    - Malformed YAML or non-mapping frontmatter -> ``WallSide.above_the_wall``
    - Case-insensitive ``wall_side`` key lookup; any invalid/non-string value -> ``WallSide.above_the_wall``
    - Duplicate case-variant ``wall_side`` keys -> strictest wall (or ``above_the_wall`` if any invalid)
    - Returns ``None`` ONLY when the file has no frontmatter or valid frontmatter without any ``wall_side`` key.
    """
    if path.suffix.lower() not in _FRONTMATTER_SUFFIXES:
        return None
    try:
        with path.open("rb") as fh:
            raw_bytes = fh.read(max_bytes + 1)
    except OSError:
        return WallSide.above_the_wall

    head = raw_bytes.decode("utf-8", errors="replace")
    yaml_block, _body, unclosed = split_yaml_frontmatter(head)
    if unclosed:
        return WallSide.above_the_wall
    if yaml_block is None:
        return None

    try:
        meta = yaml.safe_load(yaml_block)
    except Exception:
        return WallSide.above_the_wall
    if meta is None:
        return None
    if not isinstance(meta, dict):
        return WallSide.above_the_wall

    matched_walls: list[WallSide] = []
    for k, v in meta.items():
        if str(k).strip().lower() != "wall_side":
            continue
        if not isinstance(v, str):
            return WallSide.above_the_wall
        try:
            matched_walls.append(WallSide(v.strip().lower()))
        except ValueError:
            return WallSide.above_the_wall

    if not matched_walls:
        return None
    return max(matched_walls, key=lambda ws: _WALL_RANK[ws])
