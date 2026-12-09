"""Lightweight task-driven memory and skill context injection for subagents."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from hal.capabilities.skills.loader import SkillsLoader
from hal.context.token_budget import trim_text_to_token_budget
from hal.workspace.memory import SystemMemoryRepository

MAX_MEMORY_SECTIONS = 3
MEMORY_CONTEXT_BUDGET_TOKENS = 600
MIN_MEMORY_SCORE = 2
HEADING_MATCH_WEIGHT = 3
MIN_ASCII_TOKEN_LEN = 3
MAX_SELECTED_SKILLS = 3
MIN_SKILL_MATCH_TOKENS = 2
MEMORY_TRUNCATION_SUFFIX = "\n\n[...truncated]"

_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "use",
        "using",
        "task",
        "file",
        "files",
        "code",
        "add",
        "change",
        "update",
        "make",
        "run",
        "test",
        "tests",
        "please",
        "should",
        "must",
        "will",
        "all",
        "any",
        "not",
        "you",
        "your",
        "are",
        "was",
        "has",
        "have",
        "can",
    }
)

_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]")
_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
_FENCE_PREFIXES = ("```", "~~~")
_TRUTHY_VALUES = ("true", "1", "yes")


@dataclass(frozen=True)
class MemorySection:
    """Scored ``## Heading`` block extracted from ``system/MEMORY.md``."""

    heading: str
    body: str
    score: int


@dataclass(frozen=True)
class SkillSelection:
    """Skill matched for injection into the subagent system prompt."""

    name: str
    score: int
    always: bool = False


def _tokenize(text: str) -> set[str]:
    """Extract lowercase ASCII tokens (len >= 3, non-stopword) and CJK characters."""
    if not text:
        return set()
    tokens: set[str] = set()
    for match in _TOKEN_RE.findall(text.lower()):
        if "\u4e00" <= match <= "\u9fff":
            tokens.add(match)
        elif len(match) >= MIN_ASCII_TOKEN_LEN and match not in _STOPWORDS:
            tokens.add(match)
    return tokens


def _parse_memory_sections(content: str) -> list[tuple[str, str]]:
    """Split markdown into ``(heading, body)`` pairs for ``## Heading`` blocks."""
    sections: list[tuple[str, list[str]]] = []
    current_heading: str | None = None
    current_lines: list[str] = []
    in_fence = False

    for line in content.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(_FENCE_PREFIXES):
            in_fence = not in_fence

        if not in_fence:
            match = _HEADING_RE.match(line)
            if match:
                if current_heading is not None:
                    sections.append((current_heading, current_lines))
                current_heading = match.group(1).strip()
                current_lines = []
                continue

        if current_heading is not None:
            current_lines.append(line)

    if current_heading is not None:
        sections.append((current_heading, current_lines))

    return [(heading, "\n".join(lines).strip()) for heading, lines in sections]


def select_memory_sections(
    content: str,
    task: str,
    *,
    max_sections: int = MAX_MEMORY_SECTIONS,
) -> list[MemorySection]:
    """Select and rank ``## Heading`` blocks relevant to ``task``."""
    if not content or not task or max_sections <= 0:
        return []

    task_tokens = _tokenize(task)
    if not task_tokens:
        return []

    scored: list[MemorySection] = []
    for heading, body in _parse_memory_sections(content):
        heading_tokens = _tokenize(heading)
        body_tokens = _tokenize(body)
        score = HEADING_MATCH_WEIGHT * len(task_tokens & heading_tokens) + len(
            task_tokens & body_tokens
        )
        if score >= MIN_MEMORY_SCORE:
            scored.append(MemorySection(heading=heading, body=body, score=score))

    scored.sort(key=lambda section: section.score, reverse=True)
    return scored[:max_sections]


def render_memory_sections(
    sections: Sequence[MemorySection],
    *,
    budget_tokens: int = MEMORY_CONTEXT_BUDGET_TOKENS,
) -> str:
    """Render selected memory sections within the token budget."""
    if not sections:
        return ""

    blocks = [
        "## Relevant Memory\n(from system/MEMORY.md, selected for this task)",
        *(
            f"### {section.heading}\n{section.body}" if section.body else f"### {section.heading}"
            for section in sections
        ),
    ]
    rendered = "\n\n".join(blocks)
    return trim_text_to_token_budget(
        rendered,
        budget_tokens,
        suffix=MEMORY_TRUNCATION_SUFFIX,
    )


def build_memory_context(
    workspace: Path,
    task: str,
    *,
    budget_tokens: int = MEMORY_CONTEXT_BUDGET_TOKENS,
) -> str:
    """Read ``system/MEMORY.md`` and build the task-relevant memory context block."""
    content = SystemMemoryRepository(workspace).read()
    if not content:
        return ""

    sections = select_memory_sections(content, task)
    if not sections:
        return ""

    return render_memory_sections(sections, budget_tokens=budget_tokens)


def build_task_with_context(workspace: Path, task: str) -> str:
    """Prepend relevant workspace memory to ``task`` when matches exist."""
    memory_context = build_memory_context(workspace, task)
    if not memory_context:
        return task
    return f"{memory_context}\n\n## Task\n{task}"


def _skill_name_in_task(skill_name: str, task: str) -> bool:
    """Check whether ``skill_name`` appears verbatim in ``task`` on word boundaries."""
    normalized = skill_name.strip().lower()
    if not normalized or not task:
        return False
    # ASCII identifier lookarounds match \b on ASCII text while also matching adjacent CJK text.
    pattern = rf"(?<![a-z0-9_]){re.escape(normalized)}(?![a-z0-9_])"
    return re.search(pattern, task.lower()) is not None


def select_skills(
    loader_or_workspace: SkillsLoader | Path,
    task: str,
    *,
    max_skills: int = MAX_SELECTED_SKILLS,
) -> list[SkillSelection]:
    """Select available workspace skills matching ``task`` or marked ``always: true``."""
    if max_skills <= 0:
        return []

    loader = (
        loader_or_workspace
        if isinstance(loader_or_workspace, SkillsLoader)
        else SkillsLoader(Path(loader_or_workspace))
    )
    available_skills = loader.list_skills(filter_unavailable=True)
    if not available_skills:
        return []

    task_tokens = _tokenize(task)
    candidates: list[tuple[SkillSelection, bool]] = []

    for skill in available_skills:
        name = str(skill["name"])
        meta = loader.get_skill_metadata(name) or {}
        is_always = str(meta.get("always", "")).strip().lower() in _TRUTHY_VALUES

        keywords = loader.get_skill_keywords(name)
        searchable_text = " ".join(
            part
            for part in (
                name,
                str(meta.get("name", "")),
                str(meta.get("description", "")),
                " ".join(keywords),
            )
            if part
        )
        skill_tokens = _tokenize(searchable_text)
        score = len(task_tokens & skill_tokens) if task_tokens else 0
        name_matched = _skill_name_in_task(name, task)

        if is_always or score >= MIN_SKILL_MATCH_TOKENS or name_matched:
            candidates.append(
                (SkillSelection(name=name, score=score, always=is_always), name_matched)
            )

    candidates.sort(
        key=lambda entry: (
            not entry[0].always,
            -entry[0].score,
            not entry[1],
        )
    )
    return [selection for selection, _ in candidates[:max_skills]]


__all__ = [
    "HEADING_MATCH_WEIGHT",
    "MAX_MEMORY_SECTIONS",
    "MAX_SELECTED_SKILLS",
    "MEMORY_CONTEXT_BUDGET_TOKENS",
    "MEMORY_TRUNCATION_SUFFIX",
    "MIN_ASCII_TOKEN_LEN",
    "MIN_MEMORY_SCORE",
    "MIN_SKILL_MATCH_TOKENS",
    "MemorySection",
    "SkillSelection",
    "build_memory_context",
    "build_task_with_context",
    "render_memory_sections",
    "select_memory_sections",
    "select_skills",
]
