"""Built-in zero-credentials harness skills packaged inside ``context_core``.

Loads packaged Agent Skills (``knowledge-harvester``, ``curator-companion``) and their
companion files (``references/*``, ``templates/*``) using ``importlib.resources`` with a
filesystem fallback, normalizing every text file to LF-only line endings and computing
deterministic SHA-256 digests.
"""

from __future__ import annotations

import functools
import importlib.resources
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any

import yaml

from context_core.compression import lf_sha256_text, normalize_lf_text, to_posix_path
from context_core.models import KnowledgeItem, Principal, WallSide, clone_model
from context_core.ports import StorePort

BUILTIN_SKILLS_DIR = Path(__file__).resolve().with_name("builtin_skills")
BUILTIN_SKILL_TIMESTAMP = datetime(2026, 3, 1, 0, 0, 0, tzinfo=timezone.utc)
_LEADING_FRONTMATTER_RE = re.compile(r"^---[ \t]*\n(?:.*?\n)?---[ \t]*(?:\n|$)", re.DOTALL)

_SYSTEM_FALLBACK_PRINCIPAL = Principal(
    user_id="system:builtin-skills",
    display_name="System Built-in Skills",
    email="builtin-skills@internal",
    roles=frozenset({"system"}),
    groups=frozenset(
        {
            "firm-all",
            "fund-stewards",
            "compliance-oversight",
            "private-credit-deal-team",
            "mnpi-restricted",
        }
    ),
    wall_side=WallSide.above_the_wall,
)


@dataclass(frozen=True)
class BuiltinSkillFile:
    """Single LF-normalized companion file shipped alongside a built-in SKILL.md."""

    relative_path: str
    content: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True)
class BuiltinSkillPackage:
    """Complete built-in skill package including its KnowledgeItem and companion files."""

    slug: str
    item: KnowledgeItem
    raw_skill_md: str
    skill_md_sha256: str
    companion_files: tuple[BuiltinSkillFile, ...]


def _normalize_builtin_skill_slug(skill_id: str) -> str:
    raw = (skill_id or "").strip().lower()
    if raw.startswith("kf:skill-"):
        return raw.removeprefix("kf:skill-")
    if raw.startswith("skill:"):
        return raw.removeprefix("skill:")
    if raw.startswith("ent:skill-"):
        return raw.removeprefix("ent:skill-")
    return raw


def coerce_include_tools(raw: Any) -> list[str]:
    """Safely coerce ``metadata['include_tools']`` to a clean list of non-empty tool names."""
    if isinstance(raw, str):
        stripped = raw.strip()
        return [stripped] if stripped else []
    if isinstance(raw, (list, tuple, set, frozenset)):
        iterable = sorted(raw, key=str) if isinstance(raw, (set, frozenset)) else raw
        out: list[str] = []
        for entry in iterable:
            if entry is None:
                continue
            val = str(entry).strip()
            if val:
                out.append(val)
        return out
    return []


def strip_leading_frontmatter(markdown: str) -> str:
    """Iteratively strip all leading YAML frontmatter blocks (handling EOF closing fences)."""
    text = normalize_lf_text(markdown or "")
    while True:
        stripped = text.lstrip()
        match = _LEADING_FRONTMATTER_RE.match(stripped)
        if match is None:
            return stripped.strip()
        text = stripped[match.end() :]


def parse_skill_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Split leading YAML frontmatter from Markdown body (LF-normalized)."""
    normalized = normalize_lf_text(text)
    if not normalized.startswith("---\n"):
        return {}, normalized.strip()
    parts = normalized.split("---\n", 2)
    if len(parts) < 3:
        return {}, normalized.strip()
    fm = yaml.safe_load(parts[1]) or {}
    return (fm if isinstance(fm, dict) else {}), parts[2].strip()


def _resolve_builtin_root(base_dir: Path | None) -> Path | Traversable | None:
    if base_dir is not None:
        return base_dir.resolve()
    try:
        res = importlib.resources.files("context_core").joinpath("builtin_skills")
        if res.is_dir():
            return res
    except Exception:
        pass
    if BUILTIN_SKILLS_DIR.is_dir():
        return BUILTIN_SKILLS_DIR
    return None


def _iter_companion_traversables(
    node: Path | Traversable,
    prefix: tuple[str, ...] = (),
) -> list[tuple[str, Path | Traversable]]:
    """Recursively collect deterministic POSIX relative paths for non-hidden companion files."""
    found: list[tuple[str, Path | Traversable]] = []
    entries = sorted(node.iterdir(), key=lambda child: child.name)
    for child in entries:
        name = child.name
        if not name or name.startswith(".") or name == "__pycache__":
            continue
        rel_parts = (*prefix, name)
        if child.is_dir():
            found.extend(_iter_companion_traversables(child, rel_parts))
        elif child.is_file():
            rel_posix = to_posix_path("/".join(rel_parts))
            if rel_posix == "SKILL.md":
                continue
            found.append((rel_posix, child))
    return found


def _build_package_from_dir(skill_dir: Path | Traversable) -> BuiltinSkillPackage | None:
    skill_md_entry = skill_dir.joinpath("SKILL.md")
    if not skill_md_entry.is_file():
        return None

    raw_skill_md = normalize_lf_text(skill_md_entry.read_text(encoding="utf-8"))
    if not raw_skill_md.endswith("\n"):
        raw_skill_md = raw_skill_md + "\n"
    skill_md_sha256 = lf_sha256_text(raw_skill_md)
    fm, body = parse_skill_frontmatter(raw_skill_md)

    slug = str(fm.get("name") or skill_dir.name).strip().lower()
    display_name = str(fm.get("display_name") or slug.replace("-", " ").title()).strip()

    companion_list: list[BuiltinSkillFile] = []
    for rel_posix, entry in sorted(_iter_companion_traversables(skill_dir), key=lambda pair: pair[0]):
        content = normalize_lf_text(entry.read_text(encoding="utf-8"))
        if content and not content.endswith("\n"):
            content = content + "\n"
        companion_list.append(
            BuiltinSkillFile(
                relative_path=rel_posix,
                content=content,
                sha256=lf_sha256_text(content),
                size_bytes=len(content.encode("utf-8")),
            )
        )
    companion_files = tuple(companion_list)

    fm_meta = fm.get("metadata") if isinstance(fm.get("metadata"), dict) else {}
    metadata: dict[str, Any] = {
        "name": slug,
        "display_name": display_name,
        "description": str(fm.get("description") or "").strip(),
        "scope": str(fm.get("scope") or "skill"),
        "version": str(fm.get("version") or "1.0.0"),
        "builtin": True,
        "companion_file_paths": [f.relative_path for f in companion_files],
        **fm_meta,
    }

    item = KnowledgeItem(
        item_id=f"kf:skill-{slug}",
        knowledge_kind="skill_procedure",
        display_name=display_name,
        slug=slug,
        source_path=f"builtin://context_core/builtin_skills/{slug}/SKILL.md",
        body_markdown=body,
        wall_side=WallSide(fm.get("wall_side", "public_side")),
        read_acl_groups=[str(g) for g in fm.get("read_acl_groups", ["firm-all"])],
        write_acl_groups=[str(g) for g in fm.get("write_acl_groups", ["fund-stewards"])],
        topics=[str(t) for t in fm.get("topics", [])],
        related_entities=[str(e) for e in fm.get("related_entities", [])],
        metadata=metadata,
        content_sha256=skill_md_sha256,
        valid_from=fm.get("valid_from") or BUILTIN_SKILL_TIMESTAMP,
        recorded_at=fm.get("recorded_at") or BUILTIN_SKILL_TIMESTAMP,
        okf_version=str(fm.get("okf_version", "0.2")),
    )
    return BuiltinSkillPackage(
        slug=slug,
        item=item,
        raw_skill_md=raw_skill_md,
        skill_md_sha256=skill_md_sha256,
        companion_files=companion_files,
    )


@functools.lru_cache(maxsize=8)
def _load_cached_packages(cache_key: str | None) -> tuple[BuiltinSkillPackage, ...]:
    root = _resolve_builtin_root(Path(cache_key) if cache_key is not None else None)
    if root is None:
        return ()
    packages: list[BuiltinSkillPackage] = []
    for child in sorted(root.iterdir(), key=lambda entry: entry.name):
        name = child.name
        if not name or name.startswith(".") or name == "__pycache__" or not child.is_dir():
            continue
        pkg = _build_package_from_dir(child)
        if pkg is not None:
            packages.append(pkg)
    packages.sort(key=lambda pkg: pkg.slug)
    return tuple(packages)


def load_builtin_skill_packages(base_dir: Path | None = None) -> tuple[BuiltinSkillPackage, ...]:
    """Load all packaged built-in skills in deterministic slug order."""
    key = str(base_dir.resolve()) if base_dir is not None else None
    return _load_cached_packages(key)


def load_builtin_skill_items(base_dir: Path | None = None) -> list[KnowledgeItem]:
    """Return deep-cloned ``KnowledgeItem`` instances for all built-in skills."""
    return [clone_model(pkg.item) for pkg in load_builtin_skill_packages(base_dir)]


def get_builtin_skill_package(
    skill_id: str,
    base_dir: Path | None = None,
) -> BuiltinSkillPackage | None:
    """Resolve a built-in skill package by slug, ``kf:skill-<slug>``, or ``skill:<slug>``."""
    target = _normalize_builtin_skill_slug(skill_id)
    if not target:
        return None
    for pkg in load_builtin_skill_packages(base_dir):
        if pkg.slug == target or pkg.item.item_id.lower() == target:
            return pkg
    return None


def get_builtin_skill_companion_files(
    skill_id: str,
    base_dir: Path | None = None,
) -> dict[str, str]:
    """Return deterministically sorted ``{relative_posix_path: lf_content}`` for a built-in skill."""
    pkg = get_builtin_skill_package(skill_id, base_dir=base_dir)
    if pkg is None:
        return {}
    return {f.relative_path: f.content for f in pkg.companion_files}


async def collect_store_skill_identities(store: Any) -> tuple[set[str], set[str]]:
    """Collect all store ``knowledge_item`` IDs and ``skill_procedure`` slugs across all walls/ACLs.

    Strictly read-only (zero writes, never exposed to callers). Uses ``store.export_state()``
    when available (supported by both SQLite and OKF adapters) so steward-restricted ACLs or
    elevated ``private_side``/``above_the_wall`` overrides are always detected accurately.
    """
    all_items: list[KnowledgeItem] = []
    export_fn = getattr(store, "export_state", None)
    if callable(export_fn):
        state = await export_fn()
        raw_items = state.get("knowledge_items") if isinstance(state, dict) else None
        if isinstance(raw_items, list):
            all_items = raw_items
    else:
        all_items = await store.list_knowledge_items(
            principal=_SYSTEM_FALLBACK_PRINCIPAL,
            kind=None,
        )

    item_ids: set[str] = set()
    skill_slugs: set[str] = set()
    for item in all_items:
        item_ids.add(item.item_id.lower())
        if item.knowledge_kind == "skill_procedure":
            raw_slug = item.slug.strip().lower()
            if raw_slug:
                skill_slugs.add(raw_slug)
                norm = _normalize_builtin_skill_slug(raw_slug)
                if norm:
                    skill_slugs.add(norm)
    return item_ids, skill_slugs


async def ensure_builtin_skills_in_store(
    store: StorePort,
    base_dir: Path | None = None,
) -> list[KnowledgeItem]:
    """Ensure every built-in skill exists in ``store`` without overwriting steward-edited copies."""
    existing_ids, existing_slugs = await collect_store_skill_identities(store)
    inserted: list[KnowledgeItem] = []
    for item in load_builtin_skill_items(base_dir=base_dir):
        norm_slug = _normalize_builtin_skill_slug(item.slug)
        if (
            item.item_id.lower() in existing_ids
            or item.slug.lower() in existing_slugs
            or norm_slug in existing_slugs
        ):
            continue
        await store.upsert_knowledge_item(item)
        inserted.append(item)
        existing_ids.add(item.item_id.lower())
        existing_slugs.add(item.slug.lower())
        existing_slugs.add(norm_slug)
    return inserted
