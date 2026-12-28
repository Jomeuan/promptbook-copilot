"""`*.agent.md`：一份 agent = 一份 system 提示词。"""

from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass, field
from typing import Any

from .errors import ConventionError, require
from .frontmatter import as_str_list, split_frontmatter

KNOWN_HOOK_EVENTS = (
    "conversation.open",
    "turn.start",
    "pre-step",
    "post-run",
    "pre-tool",
    "post-tool",
    "turn.end",
)

# 这些 agent 只用于内核内部的单轮 LLM 调用（post-run critic），
# 不参与主循环：不带 tools，也不带 hooks。
CRITIC_AGENT = "critic"
AUXILIARY_AGENTS = (CRITIC_AGENT,)


@dataclass(frozen=True)
class AgentSpec:
    name: str
    description: str
    body: str
    path: str
    model: str
    # VS Code `.agent.md` 规范：`tools` 是字符串或字符串数组。
    # None = 未声明（沿用当前策略下的全部可用工具）；() = 明确声明为空列表。
    tools: tuple[str, ...] | None = None
    hooks: dict[str, tuple[str, ...]] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


def _parse_tools(value: Any, *, path: str) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ()
        return tuple(part for part in re.split(r"[,\s]+", text) if part)
    if isinstance(value, list):
        items: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ConventionError("`tools` 必须是字符串或字符串数组", path=path, line=1)
            name = item.strip()
            if not name:
                raise ConventionError("`tools` 不能包含空条目", path=path, line=1)
            items.append(name)
        return tuple(items)
    raise ConventionError(
        "`tools` 必须是字符串或字符串数组（VS Code `.agent.md` 规范）", path=path, line=1
    )


def parse_agent(text: str, *, path: str) -> AgentSpec:
    fields, body, body_line = split_frontmatter(text, path=path)
    if not fields:
        raise ConventionError("agent.md 必须带 frontmatter（name / description）", path=path, line=1)

    name = str(fields.get("name") or "").strip()
    description = str(fields.get("description") or "").strip()
    require(bool(name), "缺少 `name`", path=path, line=1)
    require(bool(description), "缺少 `description`", path=path, line=1)
    if not body.strip():
        raise ConventionError("agent 正文（system 提示词）为空", path=path, line=body_line)

    if name in AUXILIARY_AGENTS:
        forbidden = [key for key in ("tools", "hooks") if key in fields]
        if forbidden:
            raise ConventionError(
                f"辅助 agent `{name}` 不带 tools / hooks，不能声明 `{'` / `'.join(forbidden)}`",
                path=path,
                line=1,
            )
        for placeholder in re.finditer(r"\{\{\s*([^{}]+?)\s*\}\}", body):
            value = placeholder.group(1).strip()
            line = body_line + body.count("\n", 0, placeholder.start())
            if value.startswith("var:"):
                var_name = value[4:].strip()
                if not var_name or any(ch.isspace() for ch in var_name) or ":" in var_name:
                    raise ConventionError(
                        "占位符应写成 `{{var:<name>}}`，name 不能为空或含空白 / 冒号",
                        path=path,
                        line=line,
                    )
                continue
            if value == "env" or value.startswith("env:"):
                raise ConventionError(
                    "`{{env}}` / `{{env:all}}` 已移除：请在 `.agents/agents/variable-injection.json` "
                    "定义变量，并用 `{{var:<name>}}` 逐个声明",
                    path=path,
                    line=line,
                )
            raise ConventionError(
                f"辅助 agent `{name}` 只支持 `{{{{var:<name>}}}}` 占位符，不能写 `{placeholder.group(0)}`",
                path=path,
                line=line,
            )
        tools: tuple[str, ...] | None = ()
        hooks: dict[str, tuple[str, ...]] = {}
    else:
        tools = _parse_tools(fields.get("tools"), path=path)

        hooks_raw = fields.get("hooks") or {}
        if not isinstance(hooks_raw, dict):
            raise ConventionError("`hooks` 必须是 {事件: [hook 名]} 对象", path=path, line=1)
        hooks = {}
        for event, value in hooks_raw.items():
            if event not in KNOWN_HOOK_EVENTS:
                raise ConventionError(
                    f"未知 hook 事件 `{event}`；可用：{', '.join(KNOWN_HOOK_EVENTS)}",
                    path=path,
                    line=1,
                )
            hooks[str(event)] = tuple(as_str_list(value, field=f"hooks.{event}", path=path, line=1))

    return AgentSpec(
        name=name,
        description=description,
        body=body.strip(),
        path=path,
        model=str(fields.get("model") or "").strip(),
        tools=tools,
        hooks=hooks,
        raw=fields,
    )


def load_agents(workspace: str) -> list[AgentSpec]:
    pattern = os.path.join(workspace, ".agents", "agents", "*.agent.md")
    agents: list[AgentSpec] = []
    for path in sorted(glob.glob(pattern)):
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        spec = parse_agent(text, path=path)
        expected = os.path.basename(path)[: -len(".agent.md")]
        if spec.name != expected:
            raise ConventionError(
                f"agent 名 `{spec.name}` 必须与文件名 `{expected}` 一致", path=path, line=1
            )
        agents.append(spec)
    return agents


__all__ = [
    "AUXILIARY_AGENTS",
    "CRITIC_AGENT",
    "KNOWN_HOOK_EVENTS",
    "AgentSpec",
    "load_agents",
    "parse_agent",
]
