from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from hal.capabilities.skills.loader import SkillsLoader
from hal.context.token_budget import estimate_text_tokens
from hal.runtime.subagent.context_injection import (
    MAX_MEMORY_SECTIONS,
    MEMORY_CONTEXT_BUDGET_TOKENS,
    MIN_MEMORY_SCORE,
    MemorySection,
    _tokenize,
    build_memory_context,
    build_task_with_context,
    render_memory_sections,
    select_memory_sections,
    select_skills,
)
from hal.runtime.subagent.prompt import build_skills_section, rewrite_skill_script_paths
from hal.workspace.memory import SystemMemoryRepository


def _write_skill(
    workspace: Path,
    name: str,
    frontmatter_lines: list[str],
    body: str = "Skill instructions.",
) -> Path:
    skill_dir = workspace / "capabilities" / "skills" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    frontmatter = "---\n" + "\n".join(frontmatter_lines) + "\n---\n"
    (skill_dir / "SKILL.md").write_text(frontmatter + body + "\n", encoding="utf-8")
    return skill_dir


def test_tokenize_ascii_stopwords_and_cjk() -> None:
    tokens = _tokenize("Please update the Python 3.11 gateway_api in 网关服务!")
    assert "python" in tokens
    assert "gateway_api" in tokens
    # Short ASCII words (< 3) and stopwords are excluded.
    assert "in" not in tokens
    assert "11" not in tokens
    assert "please" not in tokens
    assert "update" not in tokens
    assert "the" not in tokens
    # Individual CJK characters are retained.
    assert {"网", "关", "服", "务"}.issubset(tokens)


def test_select_memory_sections_parses_h2_ignores_title_and_keeps_nested_blocks() -> None:
    content = """\
# System Memory

Preamble mentioning postgres cluster migration details.

## Database Setup
Primary storage runs postgres on port 5432.
### Connection Pool
Pool size is 16.
```bash
## shell comment inside fence stays in body
psql -h localhost
```

## Unrelated Notes
Frontend typography tokens live in globals.css.
"""
    selected = select_memory_sections(content, "check postgres connection pool")
    assert len(selected) == 1
    section = selected[0]
    assert section.heading == "Database Setup"
    assert "### Connection Pool" in section.body
    assert "## shell comment inside fence stays in body" in section.body
    assert section.score >= MIN_MEMORY_SCORE


def test_select_memory_sections_enforces_score_threshold_and_heading_weight() -> None:
    content = """\
## Gateway
Timeout is 30 seconds.

## Logging
Structured JSON logs go to disk; timeout is logged once.

## Metrics
Prometheus counters exported on port 9100.
"""
    # "gateway" matches heading (3 * 1 = 3 >= 2); "timeout" only matches 1 body token in Logging
    # if task is just "inspect gateway", so Logging gets 0 and Metrics gets 0.
    selected = select_memory_sections(content, "inspect gateway")
    assert [s.heading for s in selected] == ["Gateway"]
    assert selected[0].score == 3

    # Single body token overlap (score == 1) is below MIN_MEMORY_SCORE (2) and excluded.
    assert select_memory_sections(content, "check structured output") == []

    # Two body token overlaps (score == 2) meet threshold.
    selected_body = select_memory_sections(content, "structured json output")
    assert [s.heading for s in selected_body] == ["Logging"]
    assert selected_body[0].score == 2


def test_select_memory_sections_sorts_by_score_and_caps_at_max_sections() -> None:
    content = """\
## Alpha
deploy service alpha

## Beta Deploy
deploy beta cluster service

## Gamma Deploy Cluster
deploy gamma cluster service node

## Delta Deploy
deploy delta service

## Epsilon
deploy service epsilon
"""
    selected = select_memory_sections(content, "deploy cluster service node")
    assert len(selected) == MAX_MEMORY_SECTIONS
    scores = [s.score for s in selected]
    assert scores == sorted(scores, reverse=True)
    assert selected[0].heading == "Gamma Deploy Cluster"

    capped_two = select_memory_sections(content, "deploy cluster service node", max_sections=2)
    assert len(capped_two) == 2


def test_select_memory_sections_cjk_matching() -> None:
    content = """\
# 记忆

## 部署规范
生产环境使用蓝绿发布流程。

## 饮食偏好
喜欢手冲咖啡。
"""
    selected = select_memory_sections(content, "检查生产环境的部署流程")
    assert [s.heading for s in selected] == ["部署规范"]


def test_render_memory_sections_respects_token_budget() -> None:
    huge_body = " ".join(f"architecture_detail_{idx}" for idx in range(1000))
    sections = [MemorySection(heading="Architecture", body=huge_body, score=5)]

    rendered = render_memory_sections(sections)
    assert rendered.startswith(
        "## Relevant Memory\n(from system/MEMORY.md, selected for this task)"
    )
    assert "### Architecture" in rendered
    assert rendered.endswith("\n\n[...truncated]")
    assert estimate_text_tokens(rendered) <= MEMORY_CONTEXT_BUDGET_TOKENS


def test_empty_or_unmatched_memory_returns_empty_and_preserves_task(tmp_path: Path) -> None:
    task = "refactor router middleware"
    # Missing MEMORY.md
    assert build_memory_context(tmp_path, task) == ""
    assert build_task_with_context(tmp_path, task) == task

    # Empty MEMORY.md
    repo = SystemMemoryRepository(tmp_path)
    repo.update("")
    assert build_memory_context(tmp_path, task) == ""
    assert build_task_with_context(tmp_path, task) == task

    # Unrelated MEMORY.md
    repo.update("# Memory\n\n## Recipes\nSourdough hydration 75%.\n")
    assert build_memory_context(tmp_path, task) == ""
    assert build_task_with_context(tmp_path, task) == task


def test_build_task_with_context_shape(tmp_path: Path) -> None:
    repo = SystemMemoryRepository(tmp_path)
    repo.update("# Memory\n\n## Router Middleware\nAuth middleware runs before rate limiting.\n")

    task = "inspect router middleware order"
    enriched = build_task_with_context(tmp_path, task)
    expected_prefix = (
        "## Relevant Memory\n"
        "(from system/MEMORY.md, selected for this task)\n\n"
        "### Router Middleware\n"
        "Auth middleware runs before rate limiting."
    )
    assert enriched == f"{expected_prefix}\n\n## Task\n{task}"


def test_select_skills_name_keyword_always_and_no_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_skill(
        tmp_path,
        "deepwiki",
        [
            "name: deepwiki",
            "description: Query repository wiki docs",
        ],
    )
    _write_skill(
        tmp_path,
        "git",
        [
            "name: git",
            "description: Local branch helper",
        ],
    )
    _write_skill(
        tmp_path,
        "diagrammer",
        [
            "name: diagrammer",
            "description: Render architecture diagrams",
            "keywords: mermaid, flowchart, sequence",
        ],
    )
    _write_skill(
        tmp_path,
        "safety-guard",
        [
            "name: safety-guard",
            "description: Workspace safety policy",
            "always: true",
        ],
    )
    _write_skill(
        tmp_path,
        "unavailable-always",
        [
            "name: unavailable-always",
            "description: Requires missing binary",
            "always: true",
            'requires_bins: ["nonexistent_bin_xyz"]',
        ],
    )

    monkeypatch.setattr(
        shutil,
        "which",
        lambda binary: None if binary == "nonexistent_bin_xyz" else f"/usr/bin/{binary}",
    )
    loader = SkillsLoader(tmp_path)

    # No task matches -> only available always:true skill is selected.
    only_always = select_skills(loader, "calculate fibonacci numbers")
    assert [s.name for s in only_always] == ["safety-guard"]
    assert only_always[0].always is True

    # Verbatim name match (case-insensitive, word boundary): "DeepWiki" matches,
    # while "github" must NOT match the "git" skill.
    by_name = select_skills(tmp_path, "check github issues with DeepWiki")
    assert [s.name for s in by_name] == ["safety-guard", "deepwiki"]

    # Keyword frontmatter match (>= 2 distinct matching tokens: mermaid + flowchart).
    by_keywords = select_skills(loader, "draw a mermaid flowchart")
    assert [s.name for s in by_keywords] == ["safety-guard", "diagrammer"]
    assert by_keywords[1].score >= 2


def test_select_skills_no_match_without_always_returns_none(tmp_path: Path) -> None:
    _write_skill(
        tmp_path,
        "deepwiki",
        [
            "name: deepwiki",
            "description: Query repository wiki docs",
            "keywords: wiki, documentation",
        ],
    )
    # Single non-name token overlap ("wiki" only -> score 1) is not enough.
    assert select_skills(tmp_path, "edit wiki") == []
    assert build_skills_section(tmp_path, "edit wiki") is None


def test_select_skills_caps_at_three_sorted_by_score(tmp_path: Path) -> None:
    for idx, extra in enumerate(
        [
            "alpha",
            "alpha beta",
            "alpha beta gamma",
            "alpha beta gamma delta",
        ]
    ):
        _write_skill(
            tmp_path,
            f"skill-{idx}",
            [
                f"name: skill-{idx}",
                f"description: Handles {extra}",
            ],
        )

    selected = select_skills(tmp_path, "process alpha beta gamma delta")
    assert [s.name for s in selected] == ["skill-3", "skill-2", "skill-1"]


def test_rewrite_skill_script_paths_rewrites_direct_files_only(tmp_path: Path) -> None:
    skill_dir = _write_skill(
        tmp_path,
        "multi-tool",
        [
            "name: multi-tool",
            "description: Multi script helper",
        ],
        body=(
            "Run `scripts/run.sh` or `scripts/run_full.py --check`.\n"
            "Do not touch `scripts/nested/inner.sh` or `/already/abs/scripts/run.sh`."
        ),
    )
    scripts_dir = skill_dir / "scripts"
    scripts_dir.mkdir(parents=True)
    run_sh = scripts_dir / "run.sh"
    run_full = scripts_dir / "run_full.py"
    run_sh.write_text("#!/bin/sh\n", encoding="utf-8")
    run_full.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    nested = scripts_dir / "nested"
    nested.mkdir()
    (nested / "inner.sh").write_text("#!/bin/sh\n", encoding="utf-8")

    raw = (
        "Run `scripts/run.sh` or `scripts/run_full.py --check`.\n"
        "Do not touch `scripts/nested/inner.sh` or `/already/abs/scripts/run.sh`."
    )
    rewritten = rewrite_skill_script_paths(tmp_path, "multi-tool", raw)

    assert f"`{run_sh}`" in rewritten
    assert f"`{run_full} --check`" in rewritten
    assert "`scripts/nested/inner.sh`" in rewritten
    assert "`/already/abs/scripts/run.sh`" in rewritten

    section = build_skills_section(tmp_path, "execute multi-tool helper")
    assert section is not None
    assert section.startswith("## Skills\n\n### Skill: multi-tool\n\n")
    assert str(run_sh) in section
    assert str(run_full) in section
