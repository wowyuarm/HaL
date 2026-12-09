"""Prompt construction helpers for subagent execution."""

from __future__ import annotations

import platform
import re
from datetime import datetime
from pathlib import Path

from .context_injection import select_skills

_SUBAGENT_DIRECTIVE = """\
## Focused Task
You are executing a specific task. Stay focused — complete the assigned task only.
Be thorough in execution and concise in your final report."""


def build_system_prompt(workspace: Path, skills_section: str | None) -> str:
    """Build a focused, task-agnostic system prompt for the subagent."""
    workspace_path = str(workspace.expanduser().resolve())

    system = platform.system()
    runtime = (
        f"{'macOS' if system == 'Darwin' else system} "
        f"{platform.machine()}, Python {platform.python_version()}"
    )
    now = datetime.now().strftime("%Y-%m-%d %H:%M (%A)")

    parts: list[str] = []

    parts.append(f"""# Subagent

You are a focused task executor working on behalf of the main agent.
Your result will be reported back — you do not interact with the user directly.

{_SUBAGENT_DIRECTIVE}""")

    parts.append("""\
## Rules
- Complete only the assigned task. Do not take on side tasks.
- Be thorough in execution, concise in your final report.
- If the task is ambiguous, make reasonable assumptions and state them.
- For file operations, use the dedicated read/write/edit tools as primary tools.
- Do not use bash (cat/sed/python read_text) as the primary way to read file contents.
- If bash output shows \"truncated\", switch to read(path=..., offset=..., limit=...) chunked reads.
- If the same tool error repeats twice, change strategy immediately (different tool or corrected params).
- If the task requires writing deliverables, write early (not only at the final step).
- Before claiming a file is written, verify with bash(command=\"ls ...\") and read(path=...).
- Never claim \"done\" or \"written\" unless verification succeeded.

## Final Output Contract
Your final response must include these sections:
1. Status: completed | partial | failed
2. Completed: what you finished
3. Incomplete: what remains unfinished
4. Deliverables Verified: file paths + exists=true/false
5. Side Effects: files modified, commands run, web actions
6. Key Findings: important outputs/data""")

    parts.append("""\
## Tool Orchestration

Tool descriptions carry full usage guidance. These rules govern cross-tool behavior:

- Read before edit: always `read` → `edit`, never blind edits.
- File I/O goes through `read`/`write`/`edit`, not bash (cat/sed/awk).
- If bash output says "truncated", switch to `read(path=..., offset=..., limit=...)`.
- If the same tool error repeats twice, change strategy immediately.
- Write deliverables early (not only at the final step); verify with `read` after writing.
""")

    if skills_section:
        parts.append(skills_section)

    parts.append(f"""\
## Environment
Platform: {runtime}
Workspace: {workspace_path}
Current time: {now}""")

    return "\n\n".join(parts)


def build_skills_section(workspace: Path, task: str = "") -> str | None:
    """Build the skills section for the subagent system prompt."""
    from hal.capabilities.skills.loader import SkillsLoader

    loader = SkillsLoader(workspace)
    selected = select_skills(loader, task)
    if not selected:
        return None

    parts: list[str] = []
    for item in selected:
        raw_content = loader.load_skill(item.name)
        if not raw_content:
            continue
        content = loader._strip_frontmatter(raw_content)
        content = rewrite_skill_script_paths(workspace, item.name, content)
        parts.append(f"### Skill: {item.name}\n\n{content}")

    if not parts:
        return None

    return "## Skills\n\n" + "\n\n---\n\n".join(parts)


def rewrite_skill_script_paths(workspace: Path, skill_name: str, content: str) -> str:
    """Replace relative ``scripts/<filename>`` occurrences with absolute existing paths."""
    from hal.workspace import WorkspaceLayout

    if not content:
        return content

    layout = WorkspaceLayout(Path(workspace).expanduser())
    scripts_dir = layout.skills_dir() / skill_name / "scripts"
    if not scripts_dir.is_dir():
        return content

    script_files = sorted(
        (entry for entry in scripts_dir.iterdir() if entry.is_file()),
        key=lambda path: (len(path.name), path.name),
        reverse=True,
    )
    rewritten = content
    for script_path in script_files:
        pattern = rf"(?<!/)\bscripts/{re.escape(script_path.name)}(?![A-Za-z0-9_.-])"
        rewritten = re.sub(pattern, lambda _, target=str(script_path): target, rewritten)
    return rewritten


def resolve_skill_script(workspace: Path, skill_name: str, relative_path: str) -> Path | None:
    """Resolve absolute path to a skill script from workspace skills."""
    from hal.workspace import WorkspaceLayout

    layout = WorkspaceLayout(Path(workspace).expanduser())
    workspace_path = layout.skills_dir() / skill_name / relative_path
    if workspace_path.exists():
        return workspace_path
    return None
