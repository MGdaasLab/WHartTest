from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml


@dataclass
class SkillSpec:
    name: str
    description: str
    instructions: str
    path: Path | None = None


@dataclass
class AgentPreset:
    """Test scenario methodology preset (ARCHITECTURE §3.6 & §4.5)."""

    id: str
    name: str
    system_prompt: str
    tools: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    approval_policy: Literal["strict", "auto_low_risk"] = "strict"
    default_model: str = "agentscope-default"


def parse_skill_markdown(text: str, path: Path | None = None) -> SkillSpec:
    """Parse SKILL.md with YAML frontmatter."""
    stripped = text.lstrip()
    if not stripped.startswith("---"):
        raise ValueError("SKILL.md must begin with YAML frontmatter '---'")
    parts = stripped.split("---", 2)
    if len(parts) < 3:
        raise ValueError("SKILL.md is missing closing frontmatter delimiter '---'")
    meta = yaml.safe_load(parts[1]) or {}
    name = meta.get("name")
    description = meta.get("description", "")
    if not name:
        raise ValueError("SKILL.md frontmatter must declare 'name'")
    return SkillSpec(
        name=str(name),
        description=str(description),
        instructions=parts[2].strip(),
        path=path,
    )


# 基座只保留平台级预设：安全扫描 / 回归归因等业务域预设连同
# wharttest__security_* / wharttest__execution_* / wharttest__defect_* 工具引用一起移除，
# 这些工具由对应业务插件在自己的插件包里注册。
DEFAULT_PRESETS: dict[str, AgentPreset] = {
    "platform-assistant": AgentPreset(
        id="platform-assistant",
        name="平台助手（LLM 对话 / 工具审批）",
        system_prompt="你是 WHartTest 平台助手，负责平台配置、插件与 MCP 工具使用的问答，不编造未注册的工具。",
        tools=[],
        skills=[],
        approval_policy="strict",
        default_model="default",
    ),
}
