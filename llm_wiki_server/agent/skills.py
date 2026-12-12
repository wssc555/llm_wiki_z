"""Instruction-only project skills — port of ``agent/skills.rs``.

Roots are ordered most-specific first (project, then ``~/.claude``, ``~/.codex``,
``~/.agents``) so project skills override user-level skills with the same id.
Only ``SKILL.md`` is injected into the prompt; supporting references stay on
disk and are read lazily after the Agent decides to use the skill.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

MAX_SKILL_FILE_BYTES = 64_000
MAX_SKILL_SCAN_DEPTH = 8

_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_INVALID_CHARS = set('<>:"|?*')


@dataclass(slots=True)
class AgentSkill:
    name: str
    description: str
    instructions: str
    base_dir: str
    location: str


@dataclass(slots=True)
class AvailableAgentSkill:
    id: str
    name: str
    description: str
    source: str


@dataclass(slots=True)
class _SkillRoot:
    path: Path
    source: str


@dataclass(slots=True)
class _SkillCandidate:
    id: str
    path: Path


def list_available_skills(project_path: str) -> list[AvailableAgentSkill]:
    """Every loadable skill id, project-local entries winning on collision."""
    found: dict[str, AvailableAgentSkill] = {}
    for root in skill_roots(project_path):
        for candidate in discover_skill_candidates(root.path):
            try:
                skill = load_skill_path(candidate.path, candidate.id)
            except (OSError, ValueError):
                continue
            if skill is None:
                continue
            # ``id`` is the path slug used for loading; ``name`` is display-only
            # metadata from frontmatter and may contain spaces or punctuation.
            found.setdefault(
                candidate.id,
                AvailableAgentSkill(
                    id=candidate.id,
                    name=skill.name,
                    description=skill.description,
                    source=root.source,
                ),
            )
    return [found[key] for key in sorted(found)]


def load_project_skills(project_path: str, requested: list[str]) -> list[AgentSkill]:
    """Load explicitly requested skill ids, de-duplicated and order-stable."""
    if not requested:
        return []
    roots = skill_roots(project_path)
    names = sorted(
        {normalized for name in requested if (normalized := normalize_skill_name(name))}
    )
    skills: list[AgentSkill] = []
    for name in names:
        skill = load_one_skill_from_roots(roots, name)
        if skill is not None:
            skills.append(skill)
    return skills


def skill_roots(project_path: str) -> list[_SkillRoot]:
    roots = [_SkillRoot(Path(project_path) / ".llm-wiki" / "skills", "project")]
    home = home_dir()
    if home is not None:
        roots.append(_SkillRoot(home / ".claude" / "skills", "claude"))
        roots.append(_SkillRoot(home / ".codex" / "skills", "codex"))
        roots.append(_SkillRoot(home / ".agents" / "skills", "agents"))
    return roots


def home_dir() -> Path | None:
    if os.name == "nt":
        raw = os.environ.get("USERPROFILE")
        if raw:
            return Path(raw)
        drive = os.environ.get("HOMEDRIVE")
        path = os.environ.get("HOMEPATH")
        if drive and path:
            return Path(drive + path)
    raw = os.environ.get("HOME")
    return Path(raw) if raw else None


def load_one_skill_from_roots(roots: list[_SkillRoot], name: str) -> AgentSkill | None:
    normalized = normalize_skill_name(name)
    if normalized is None:
        return None
    for root in roots:
        skill = load_one_skill(root.path, normalized)
        if skill is not None:
            return skill
    return None


def load_one_skill(root: Path, name: str) -> AgentSkill | None:
    single_file = root / f"{name}.md"
    try:
        return load_skill_file(single_file, name)
    except (OSError, ValueError):
        pass
    try:
        return load_skill_directory(root / name, name)
    except (OSError, ValueError):
        pass
    # Skills may be grouped in nested folders: the public id stays the portable
    # file/dir name while ``location`` points at the exact SKILL.md path.
    for candidate in discover_skill_candidates(root):
        if candidate.id != name:
            continue
        try:
            return load_skill_path(candidate.path, name)
        except (OSError, ValueError):
            return None
    return None


def discover_skill_candidates(root: Path) -> list[_SkillCandidate]:
    out: list[_SkillCandidate] = []
    _discover_inner(root, 0, out)
    return out


def _discover_inner(directory: Path, depth: int, out: list[_SkillCandidate]) -> None:
    if depth > MAX_SKILL_SCAN_DEPTH:
        return
    try:
        if directory.is_symlink() or not directory.is_dir():
            return
        entries = sorted(directory.iterdir(), key=lambda entry: str(entry))
    except OSError:
        return
    for path in entries:
        try:
            if path.is_symlink():
                continue
            is_file = path.is_file()
            is_dir = path.is_dir()
        except OSError:
            continue
        if is_file:
            name = path.name
            if name.casefold() == "skill.md":
                skill_id = normalize_skill_name(path.parent.name)
                if skill_id is not None:
                    out.append(_SkillCandidate(skill_id, path))
                continue
            if path.suffix.casefold() == ".md":
                skill_id = normalize_skill_name(path.stem)
                if skill_id is not None:
                    out.append(_SkillCandidate(skill_id, path))
            continue
        if is_dir and not is_hidden_or_unsafe_skill_dir(path):
            _discover_inner(path, depth + 1, out)


def is_hidden_or_unsafe_skill_dir(path: Path) -> bool:
    name = path.name
    return name.startswith(".") or name == "node_modules" or normalize_skill_name(name) is None


def load_skill_path(path: Path, fallback_name: str) -> AgentSkill:
    if path.name == "SKILL.md":
        return load_skill_directory(path.parent, fallback_name)
    return load_skill_file(path, fallback_name)


def load_skill_file(path: Path, fallback_name: str) -> AgentSkill:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Skill file is not readable or is too large")
    if path.stat().st_size > MAX_SKILL_FILE_BYTES:
        raise ValueError("Skill file is not readable or is too large")
    raw = path.read_text(encoding="utf-8")
    frontmatter, instructions = split_frontmatter(raw)
    name = (yaml_string_field(frontmatter, "name") if frontmatter is not None else None) or (
        fallback_name
    )
    description = (yaml_string_field(frontmatter, "description") if frontmatter else None) or ""
    if not description.strip():
        raise ValueError("Skill description is required")
    body = instructions.strip()
    if not body:
        raise ValueError("Skill instructions are empty")
    return AgentSkill(
        name=name,
        description=description,
        instructions=body,
        base_dir=str(path.parent).replace("\\", "/"),
        location=str(path).replace("\\", "/"),
    )


def load_skill_directory(directory: Path, fallback_name: str) -> AgentSkill:
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Skill folder is not readable")
    main_path = find_skill_main_file(directory) or (directory / "SKILL.md")
    return load_skill_file(main_path, fallback_name)


def find_skill_main_file(directory: Path) -> Path | None:
    try:
        for entry in directory.iterdir():
            if entry.name.casefold() == "skill.md":
                return entry
    except OSError:
        return None
    return None


def normalize_skill_name(value: str) -> str | None:
    trimmed = value.strip()
    if (
        not trimmed
        or "/" in trimmed
        or "\\" in trimmed
        or ".." in trimmed
        or not is_portable_skill_name(trimmed)
    ):
        return None
    return trimmed


def is_portable_skill_name(value: str) -> bool:
    if value.endswith((" ", ".")):
        return False
    if any(ch in _INVALID_CHARS or ord(ch) <= 0x1F for ch in value):
        return False
    stem = value.split(".", 1)[0].rstrip(" ").upper()
    return stem not in _RESERVED_NAMES


def split_frontmatter(raw: str) -> tuple[str | None, str]:
    normalized = raw[1:] if raw.startswith("\ufeff") else raw
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.startswith("---\n"):
        return None, normalized
    rest = normalized[4:]
    end = rest.find("\n---")
    if end < 0:
        return None, normalized
    frontmatter = rest[:end]
    after = rest[end + len("\n---") :]
    if after.startswith("\n"):
        after = after[1:]
    return frontmatter, after


def yaml_string_field(frontmatter: str, key: str) -> str | None:
    prefix = f"{key}:"
    for line in frontmatter.split("\n"):
        trimmed = line.strip()
        if not trimmed.startswith(prefix):
            continue
        value = trimmed[len(prefix) :].strip()
        if value.startswith('"') and value.endswith('"') and len(value) >= 2 or value.startswith("'") and value.endswith("'") and len(value) >= 2:
            value = value[1:-1]
        if value:
            return value
    return None
