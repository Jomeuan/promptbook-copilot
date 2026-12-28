"""提示词层与纯渲染函数。"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from ..conventions.skills import SkillSpec

_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
_HEADING = re.compile(r"^(#{1,6})(\s+.*)?$")


def demote_headings(text: str, levels: int = 1) -> str:
    """把 Markdown 标题降级，让嵌入的独立文档能与外层正文形成正确层级。

    `demote_headings` 用于嵌入**独立文档**（如外部规范文件）：直接嵌进 agent 正文会
    与外层 h1 平级。嵌入时降一级，变成 `## 标题`，缩进层级由 Markdown 渲染器自己处理。

    当前装配路径不再使用（全局文档层已取消，D24），保留作为通用工具。

    跳过围栏代码块与缩进代码块，避免改坏示例里的 `# 注释`。
    """
    out: list[str] = []
    fence = ""
    for line in text.splitlines():
        match = _FENCE.match(line)
        if match:
            marker = match.group(1)[0]
            if not fence:
                fence = marker
            elif fence == marker:
                fence = ""
            out.append(line)
            continue
        if fence or line.startswith("    ") or line.startswith("\t"):
            out.append(line)
            continue
        heading = _HEADING.match(line)
        if heading:
            level = min(6, len(heading.group(1)) + levels)
            out.append("#" * level + (heading.group(2) or ""))
        else:
            out.append(line)
    return "\n".join(out)


def estimate_tokens(text: str) -> int:
    """粗估：中文约 1.5 字/token，英文约 4 字符/token。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return int(cjk / 1.5 + other / 4)


@dataclass(frozen=True)
class PromptLayer:
    key: str
    text: str
    source: str
    tokens: int
    digest: str

    @classmethod
    def build(cls, key: str, text: str, source: str) -> "PromptLayer":
        return cls(
            key=key,
            text=text,
            source=source,
            tokens=estimate_tokens(text),
            digest=hashlib.sha256(text.encode("utf-8")).hexdigest()[:16],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "source": self.source,
            "tokens": self.tokens,
            "digest": self.digest,
        }


@dataclass(frozen=True)
class Injection:
    key: str
    reason: str
    seq: int = 0
    sticky: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {"key": self.key, "reason": self.reason, "seq": self.seq, "sticky": self.sticky}


@dataclass(frozen=True)
class InstructionInjection:
    key: str
    text: str
    reason: str

    def render(self) -> str:
        return f"[instruction:{self.key}] {self.text}\n（以上为项目规则，请遵守。）"


@dataclass
class PromptPlan:
    system: str
    layers: list[PromptLayer]
    injections: list[Injection]
    tools: list[dict[str, Any]]
    token_estimate: dict[str, int]
    agent_name: str = ""
    variable_names: tuple[str, ...] = ()
    variable_source: str = ""
    tool_names: list[str] = field(default_factory=list)
    skill_names: list[str] = field(default_factory=list)
    instruction_sources: list[dict[str, Any]] = field(default_factory=list)
    initial_instructions: list[InstructionInjection] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent_name,
            "system": self.system,
            "layers": [layer.to_dict() for layer in self.layers],
            "injections": [item.to_dict() for item in self.injections],
            "tools": self.tools,
            "toolNames": self.tool_names,
            "skills": self.skill_names,
            "instructions": self.instruction_sources,
            "tokenEstimate": self.token_estimate,
            "variables": {
                "names": list(self.variable_names),
                "source": self.variable_source,
            },
            "warnings": self.warnings,
        }


def render_skill_index(skills: list[SkillSpec], *, header: bool = False) -> str:
    if not skills:
        return ""
    lines = ["## 技能索引"] if header else []
    lines.extend(skill.index_line for skill in skills)
    return "\n".join(lines)


__all__ = [
    "Injection",
    "InstructionInjection",
    "PromptLayer",
    "PromptPlan",
    "demote_headings",
    "estimate_tokens",
    "render_skill_index",
]
