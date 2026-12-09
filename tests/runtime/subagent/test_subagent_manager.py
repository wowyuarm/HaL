from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import hal.runtime.subagent.manager as subagent_manager_module
from hal.bus.events import SubagentCompleteEvent
from hal.bus.queue import MessageBus
from hal.domain.ports import SubagentExecutionResult
from hal.infra.providers.base import LLMProvider, LLMResponse, ToolCallRequest
from hal.runtime.subagent import SubagentManager

# ------------------------------------------------------------------
# Synchronous run() — default path
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_returns_result_directly(tmp_path) -> None:
    """run() awaits the subagent and returns its result as a string."""
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test-model"
    provider.chat = AsyncMock(
        return_value=LLMResponse(content="found 3 files", tool_calls=[], finish_reason="stop"),
    )

    mgr = SubagentManager(provider=provider, workspace=tmp_path)
    result = await mgr.run(task="list files", label="L")

    assert result == "found 3 files"
    assert provider.chat.await_count == 1


@pytest.mark.asyncio
async def test_run_with_details_appends_jsonl_log(tmp_path: Path) -> None:
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test-model"
    provider.chat = AsyncMock(
        return_value=LLMResponse(
            content="found 3 files",
            tool_calls=[],
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            finish_reason="stop",
        ),
    )

    mgr = SubagentManager(provider=provider, workspace=tmp_path)
    details = await mgr.run_with_details(task="list files", label="L")

    assert isinstance(details, SubagentExecutionResult)
    assert details.content == "found 3 files"
    assert details.total_tokens == 15
    assert details.record_id
    assert details.log_path is not None
    assert details.log_path.exists()
    assert details.artifact_path is not None
    assert details.artifact_path == details.log_path

    records = [
        json.loads(line)
        for line in details.log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(records) == 1
    assert records[0]["id"] == details.record_id
    assert records[0]["task"] == "list files"
    assert records[0]["result"] == "found 3 files"
    assert records[0]["status"] == "completed"
    assert records[0]["artifacts"] == []
    assert records[0]["missing_artifacts"] == []
    assert records[0]["has_side_effects"] is False
    assert records[0]["tool_call_counts"] == {}
    assert records[0]["files_modified"] == []
    assert records[0]["commands_run"] == []
    assert sorted(p.name for p in details.log_path.parent.iterdir()) == ["subagent-log.jsonl"]


@pytest.mark.asyncio
async def test_run_with_details_keeps_full_task_and_result_in_log(tmp_path: Path) -> None:
    long_task = "task-" + "x" * 500
    long_result = "result-" + "y" * 1200

    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test-model"
    provider.chat = AsyncMock(
        return_value=LLMResponse(
            content=long_result,
            tool_calls=[],
            usage={"total_tokens": 42},
            finish_reason="stop",
        ),
    )

    mgr = SubagentManager(provider=provider, workspace=tmp_path)
    details = await mgr.run_with_details(task=long_task, label="long")

    assert details.log_path is not None
    record = json.loads(details.log_path.read_text(encoding="utf-8").strip())
    assert record["task"] == long_task
    assert record["result"] == long_result


@pytest.mark.asyncio
async def test_run_with_details_extracts_report_artifact_paths(tmp_path: Path) -> None:
    report = tmp_path / "artifacts" / "subagent" / "report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("# report", encoding="utf-8")

    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test-model"
    provider.chat = AsyncMock(
        return_value=LLMResponse(
            content=f"Done. Full report: `{report}`",
            tool_calls=[],
            finish_reason="stop",
        ),
    )

    mgr = SubagentManager(provider=provider, workspace=tmp_path)
    details = await mgr.run_with_details(task="report task", label="R")

    assert details.log_path is not None
    assert details.artifacts == [report]
    assert details.artifact_path == report
    record = json.loads(details.log_path.read_text(encoding="utf-8").strip())
    assert record["artifacts"] == [str(report)]


@pytest.mark.asyncio
async def test_run_with_details_marks_missing_artifact_as_partial(tmp_path: Path) -> None:
    missing = tmp_path / "artifacts" / "subagent" / "missing-report.md"

    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test-model"
    provider.chat = AsyncMock(
        return_value=LLMResponse(
            content=f"Done. Report path: `{missing}`",
            tool_calls=[],
            finish_reason="stop",
        ),
    )

    mgr = SubagentManager(provider=provider, workspace=tmp_path)
    details = await mgr.run_with_details(task="report task", label="R")

    assert details.status == "partial"
    assert details.artifacts == []
    assert details.missing_artifacts == [missing]

    assert details.log_path is not None
    record = json.loads(details.log_path.read_text(encoding="utf-8").strip())
    assert record["status"] == "partial"
    assert record["missing_artifacts"] == [str(missing)]


@pytest.mark.asyncio
async def test_run_with_details_tracks_side_effects_for_fs_write(tmp_path: Path) -> None:
    out_file = tmp_path / "out.md"

    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test-model"
    provider.chat = AsyncMock(
        side_effect=[
            LLMResponse(
                content="writing report",
                tool_calls=[
                    ToolCallRequest(
                        id="1",
                        name="write",
                        arguments={
                            "path": str(out_file),
                            "content": "# Report\\n",
                        },
                    )
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content=f"Done. `{out_file}`", tool_calls=[], finish_reason="stop"),
        ]
    )

    mgr = SubagentManager(provider=provider, workspace=tmp_path, restrict_to_workspace=True)
    details = await mgr.run_with_details(task="write report", label="R")

    assert details.status == "completed"
    assert details.has_side_effects is True
    assert details.tools_used == ["write"]
    assert details.tool_call_counts == {"write": 1}
    assert details.files_modified == [str(out_file)]
    assert details.commands_run == []
    assert out_file.exists()


@pytest.mark.asyncio
async def test_run_executes_tool_calls(tmp_path) -> None:
    """run() drives the subagent loop through tool calls until a final response."""
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test-model"
    provider.chat = AsyncMock(
        side_effect=[
            LLMResponse(
                content="calling tool",
                tool_calls=[
                    ToolCallRequest(
                        id="1",
                        name="bash",
                        arguments={"command": "ls " + str(tmp_path)},
                    )
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="done listing", tool_calls=[], finish_reason="stop"),
        ]
    )

    mgr = SubagentManager(provider=provider, workspace=tmp_path, restrict_to_workspace=True)
    result = await mgr.run(task="list files")

    assert result == "done listing"
    assert provider.chat.await_count == 2


@pytest.mark.asyncio
async def test_run_error_propagates(tmp_path) -> None:
    """run() lets exceptions propagate to the caller."""
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test-model"
    provider.chat = AsyncMock(side_effect=RuntimeError("boom"))

    mgr = SubagentManager(provider=provider, workspace=tmp_path)

    with pytest.raises(RuntimeError, match="boom"):
        await mgr.run(task="x")


# ------------------------------------------------------------------
# Background spawn_background() — parallel execution path
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_spawn_background_returns_started_message(tmp_path) -> None:
    """spawn_background() returns a status message and tracks the task."""
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test-model"
    provider.chat = AsyncMock(
        return_value=LLMResponse(content="done", tool_calls=[], finish_reason="stop"),
    )

    mgr = SubagentManager(provider=provider, workspace=tmp_path)
    msg = await mgr.spawn_background(task="list files", label="L")

    assert "started" in msg
    assert "id:" in msg
    assert mgr.get_running_count() == 1

    # Clean up
    await mgr.await_pending()


@pytest.mark.asyncio
async def test_await_pending_collects_results(tmp_path) -> None:
    """await_pending() waits for all background tasks and returns results."""
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test-model"
    provider.chat = AsyncMock(
        return_value=LLMResponse(content="done", tool_calls=[], finish_reason="stop"),
    )

    mgr = SubagentManager(provider=provider, workspace=tmp_path)
    await mgr.spawn_background(task="task1", label="T1")
    await mgr.spawn_background(task="task2", label="T2")

    results = await mgr.await_pending()
    assert len(results) == 2
    labels = {label for label, _ in results}
    assert labels == {"T1", "T2"}
    for _, result in results:
        assert result.content == "done"
        assert result.record_id
        assert result.log_path is not None
        assert result.log_path.exists()
        assert result.artifact_path is not None

    assert mgr.get_running_count() == 0


@pytest.mark.asyncio
async def test_await_pending_handles_errors(tmp_path) -> None:
    """await_pending() catches errors and returns them as error strings."""
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test-model"
    provider.chat = AsyncMock(side_effect=RuntimeError("boom"))

    mgr = SubagentManager(provider=provider, workspace=tmp_path)
    await mgr.spawn_background(task="x")

    results = await mgr.await_pending()
    assert len(results) == 1
    label, result = results[0]
    assert "Error:" in result.content
    assert "boom" in result.content
    assert mgr.get_running_count() == 0


@pytest.mark.asyncio
async def test_await_pending_empty_returns_empty_list(tmp_path) -> None:
    """await_pending() returns [] when no tasks are pending."""
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test-model"

    mgr = SubagentManager(provider=provider, workspace=tmp_path)
    results = await mgr.await_pending()
    assert results == []


@pytest.mark.asyncio
async def test_completed_results_buffer_is_bounded(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test-model"
    provider.chat = AsyncMock(
        return_value=LLMResponse(content="done", tool_calls=[], finish_reason="stop"),
    )

    monkeypatch.setattr(subagent_manager_module, "_COMPLETED_RESULTS_MAX", 2)
    mgr = subagent_manager_module.SubagentManager(provider=provider, workspace=tmp_path)

    await mgr.spawn_background(task="task1", label="T1")
    await mgr.spawn_background(task="task2", label="T2")
    await mgr.spawn_background(task="task3", label="T3")
    await asyncio.sleep(0.05)

    assert len(mgr._completed_results) == 2
    results = await mgr.await_pending()
    assert len(results) == 2


@pytest.mark.asyncio
async def test_spawn_background_emits_completion_event(tmp_path: Path) -> None:
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test-model"
    provider.chat = AsyncMock(
        return_value=LLMResponse(content="done", tool_calls=[], finish_reason="stop"),
    )
    bus = MessageBus()
    events: list[SubagentCompleteEvent] = []

    async def on_complete(event: SubagentCompleteEvent) -> None:
        events.append(event)

    bus.subscribe(SubagentCompleteEvent, on_complete)
    mgr = SubagentManager(provider=provider, workspace=tmp_path, bus=bus)
    await mgr.spawn_background(
        task="task1",
        label="T1",
        channel="telegram",
        chat_id="42",
        session_key="telegram:42",
    )

    await mgr.await_pending()
    await asyncio.sleep(0)

    assert len(events) == 1
    event = events[0]
    assert event.label == "T1"
    assert event.status == "completed"
    assert event.background is True
    assert event.channel == "telegram"
    assert event.chat_id == "42"
    assert event.session_key == "telegram:42"


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------


def test_max_iterations_from_config(tmp_path) -> None:
    """max_iterations should use the value passed at construction, not a hardcoded default."""
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test-model"

    # Default should match config schema default (20)
    mgr_default = SubagentManager(provider=provider, workspace=tmp_path)
    assert mgr_default.max_iterations == 20

    # Custom value should be respected
    mgr_custom = SubagentManager(provider=provider, workspace=tmp_path, max_iterations=35)
    assert mgr_custom.max_iterations == 35


def test_build_system_prompt_includes_workspace(tmp_path) -> None:
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    mgr = SubagentManager(provider=provider, workspace=tmp_path)

    prompt = mgr._build_system_prompt()
    assert str(tmp_path) in prompt


def test_build_system_prompt_does_not_include_task(tmp_path) -> None:
    """System prompt should be task-agnostic; task is in user message only."""
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    mgr = SubagentManager(provider=provider, workspace=tmp_path)

    prompt = mgr._build_system_prompt()
    assert "Your Task" not in prompt


def test_build_system_prompt_includes_mode_directive(tmp_path) -> None:
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    mgr = SubagentManager(provider=provider, workspace=tmp_path)

    prompt = mgr._build_system_prompt()
    assert "Focused Task" in prompt


def test_build_system_prompt_includes_tool_guide(tmp_path) -> None:
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    mgr = SubagentManager(provider=provider, workspace=tmp_path)

    prompt = mgr._build_system_prompt()
    assert "read(path=" in prompt
    assert "bash(command=" in prompt
    assert "Tool Orchestration" in prompt


def test_build_system_prompt_includes_reliability_constraints(tmp_path) -> None:
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    mgr = SubagentManager(provider=provider, workspace=tmp_path)

    prompt = mgr._build_system_prompt()
    assert "Do not use bash (cat/sed/python read_text)" in prompt
    assert "verify" in prompt.lower()
    assert "Final Output Contract" in prompt


def test_build_system_prompt_includes_time(tmp_path) -> None:
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    mgr = SubagentManager(provider=provider, workspace=tmp_path)

    prompt = mgr._build_system_prompt()
    assert "Current time:" in prompt


def test_build_skills_section_uses_workspace_skill_script_path(tmp_path) -> None:
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    mgr = SubagentManager(provider=provider, workspace=tmp_path)

    skill_dir = tmp_path / "capabilities" / "skills" / "deepwiki"
    script_path = skill_dir / "scripts" / "deepwiki.sh"
    script_path.parent.mkdir(parents=True)
    script_path.write_text("#!/bin/sh\n", encoding="utf-8")
    (skill_dir / "SKILL.md").write_text(
        """---
name: deepwiki
description: DeepWiki helper
---
Run `scripts/deepwiki.sh` to inspect repository context.
""",
        encoding="utf-8",
    )

    section = mgr._build_skills_section("inspect repo docs with deepwiki")

    assert section is not None
    assert str(script_path) in section
    assert "`scripts/deepwiki.sh`" not in section


def test_build_skills_section_returns_none_when_task_matches_no_skill(tmp_path: Path) -> None:
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    mgr = SubagentManager(provider=provider, workspace=tmp_path)

    skill_dir = tmp_path / "capabilities" / "skills" / "deepwiki"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        """---
name: deepwiki
description: DeepWiki repository documentation helper
keywords: wiki, docs
---
Query DeepWiki for repository docs.
""",
        encoding="utf-8",
    )

    assert mgr._build_skills_section("fix arithmetic bug in calculator") is None
    assert "## Skills" not in mgr._build_system_prompt("fix arithmetic bug in calculator")


@pytest.mark.asyncio
async def test_run_injects_relevant_memory_and_matched_skills_only(tmp_path: Path) -> None:
    memory_file = tmp_path / "system" / "MEMORY.md"
    memory_file.parent.mkdir(parents=True, exist_ok=True)
    memory_file.write_text(
        """# Workspace Memory

## Gateway Port
Local backend listens on port 8765 with healthcheck at /healthz.

## Baking Notes
Ferment dough overnight at 4C.
""",
        encoding="utf-8",
    )

    skill_dir = tmp_path / "capabilities" / "skills" / "probe"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        """---
name: probe
description: Probe HTTP endpoints
keywords: gateway, healthcheck, endpoint
---
Use curl -sf against the target healthcheck endpoint.
""",
        encoding="utf-8",
    )

    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test-model"
    provider.chat = AsyncMock(
        return_value=LLMResponse(content="ok", tool_calls=[], finish_reason="stop"),
    )
    mgr = SubagentManager(provider=provider, workspace=tmp_path)

    matching_task = "verify gateway healthcheck endpoint"
    await mgr.run(task=matching_task)

    first_call_messages = provider.chat.await_args_list[0].kwargs["messages"]
    system_msg = first_call_messages[0]["content"]
    user_msg = first_call_messages[1]["content"]

    assert "## Skills" in system_msg
    assert "### Skill: probe" in system_msg
    assert "## Relevant Memory" in user_msg
    assert "### Gateway Port" in user_msg
    assert "port 8765" in user_msg
    assert "Baking Notes" not in user_msg
    assert "Ferment dough" not in user_msg
    assert user_msg.endswith(f"\n\n## Task\n{matching_task}")

    # Unrelated task gets neither the probe skill nor unrelated memory sections.
    provider.chat.reset_mock()
    unrelated_task = "sort numbers in memory array"
    await mgr.run(task=unrelated_task)

    second_call_messages = provider.chat.await_args_list[0].kwargs["messages"]
    assert "## Skills" not in second_call_messages[0]["content"]
    assert second_call_messages[1]["content"] == unrelated_task
