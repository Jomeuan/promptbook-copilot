"""工作区约定发现：`.agents/` 下所有配置只认工作区根目录。"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from .agents import AUXILIARY_AGENTS, CRITIC_AGENT, AgentSpec, load_agents
from .errors import ConventionError
from .hooks import HookSpec, load_hooks
from .instructions import (
    InstructionSpec,
    load_scoped_instructions,
)
from .mcp import McpServerSpec, load_mcp_config
from .skills import SkillSpec, load_skills
from .variable_injection import (
    VariableInjectionConfig,
    load_variable_injection,
)

CRITIC = CRITIC_AGENT
_LEGACY_VARIABLE_PATHS = (
    os.path.join(".agents", "env-injection.json"),
    os.path.join(".agents", "agents", "env-injection.json"),
)
_VAR_TOKEN = re.compile(r"\{\{\s*var:([^{}]+?)\s*\}\}")


@dataclass
class ConventionBundle:
    workspace: str
    agents: dict[str, AgentSpec] = field(default_factory=dict)
    scoped_instructions: list[InstructionSpec] = field(default_factory=list)
    skills: dict[str, SkillSpec] = field(default_factory=dict)
    hooks: dict[str, HookSpec] = field(default_factory=dict)
    mcp: dict[str, McpServerSpec] = field(default_factory=dict)
    variables: VariableInjectionConfig = field(default_factory=VariableInjectionConfig)
    errors: list[ConventionError] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def agent(self, name: str) -> AgentSpec:
        spec = self.agents.get(name)
        if spec is None:
            available = ", ".join(sorted(self.agents)) or "（无）"
            raise ConventionError(
                f"未找到 agent `{name}`：请在 `.agents/agents/{name}.agent.md` 中编写，"
                f"或改用已有的 agent（{available}）。"
            )
        return spec

    def ensure_valid(self) -> None:
        if self.errors:
            raise ConventionError("\n".join(str(item) for item in self.errors))
        if not any(name not in AUXILIARY_AGENTS for name in self.agents):
            raise ConventionError(
                "未找到可用的主 agent（`.agents/agents/*.agent.md`；"
                "`critic` 只是辅助提示词，不能替代主 agent）。请先创建 "
                "`.agents/agents/default.agent.md`。"
            )

    def instruction_sources(self) -> list[dict[str, object]]:
        out: list[dict[str, object]] = []
        for spec in self.scoped_instructions:
            out.append(
                {
                    "key": spec.key,
                    "source": spec.source,
                    "path": spec.path,
                    "priority": spec.priority,
                    "alwaysApply": spec.always_apply,
                    "applyTo": list(spec.apply_to),
                    "digest": spec.digest,
                }
            )
        return out


def load_conventions(
    workspace: str,
    *,
    variables: VariableInjectionConfig | None = None,
) -> ConventionBundle:
    """尽量把所有错误收集进 `errors`，而不是在第一个坏文件处中断。"""
    workspace = os.path.realpath(workspace)
    bundle = ConventionBundle(workspace=workspace)

    try:
        for spec in load_agents(workspace):
            bundle.agents[spec.name] = spec
    except ConventionError as exc:
        bundle.errors.append(exc)
    except OSError as exc:
        bundle.errors.append(ConventionError(f"读取 agent 失败：{exc}"))

    try:
        # 只装配 `.agents/` 下的局部 instruction；全局 `AGENTS.md` 已取消（D24）。
        scoped = load_scoped_instructions(workspace)
        seen: set[str] = set()
        deduped: list[InstructionSpec] = []
        for spec in scoped:
            if spec.key in seen:
                continue
            seen.add(spec.key)
            deduped.append(spec)
        bundle.scoped_instructions = sorted(deduped, key=lambda item: (-item.priority, item.key))
    except ConventionError as exc:
        bundle.errors.append(exc)
    except OSError as exc:
        bundle.errors.append(ConventionError(f"读取 instruction 失败：{exc}"))

    try:
        for spec in load_skills(workspace):
            bundle.skills[spec.name] = spec
    except ConventionError as exc:
        bundle.errors.append(exc)
    except OSError as exc:
        bundle.errors.append(ConventionError(f"读取 skill 失败：{exc}"))

    try:
        for spec in load_hooks(workspace):
            bundle.hooks[spec.name] = spec
    except ConventionError as exc:
        bundle.errors.append(exc)
    except OSError as exc:
        bundle.errors.append(ConventionError(f"读取 hook 失败：{exc}"))

    try:
        mcp_config = load_mcp_config(workspace)
        bundle.mcp = mcp_config.servers
        bundle.warnings.extend(mcp_config.warnings)
    except ConventionError as exc:
        bundle.errors.append(exc)
    except OSError as exc:
        bundle.errors.append(ConventionError(f"读取 MCP 配置失败：{exc}"))

    for relative in _LEGACY_VARIABLE_PATHS:
        legacy_path = os.path.join(workspace, relative)
        if os.path.isfile(legacy_path):
            bundle.errors.append(
                ConventionError(
                    "`env-injection` 已升级为 `variable-injection`：请迁移到 "
                    "`.agents/agents/variable-injection.json`，字段 `fields` 改名为 "
                    "`variables`，agent.md 中改用 `{{var:name}}` 逐个声明",
                    path=legacy_path,
                    line=1,
                )
            )

    try:
        bundle.variables = variables or load_variable_injection(workspace)
        bundle.warnings.extend(bundle.variables.warnings)
    except ConventionError as exc:
        bundle.errors.append(exc)
    except OSError as exc:
        bundle.errors.append(ConventionError(f"读取变量注入配置失败：{exc}"))

    # 辅助 agent 的占位符在装配期才会渲染；这里先把变量引用校验前移，
    # 让 agent.validate 一次就看到未定义变量（带文件与行号）。
    known_variables = set(bundle.variables.names())
    for agent in bundle.agents.values():
        for match in _VAR_TOKEN.finditer(agent.body):
            name = match.group(1).strip()
            if name in known_variables:
                continue
            line = agent.body.count("\n", 0, match.start()) + 1
            available = ", ".join(sorted(known_variables)) or "（无）"
            bundle.errors.append(
                ConventionError(
                    f"未定义变量 `{name}`；请在 `.agents/agents/variable-injection.json` 的 "
                    f"`variables` 中定义（已有：{available}）",
                    path=agent.path,
                    line=line,
                )
            )

    # 引用未声明的 hook = 启动错误；critic 可隐式声明（配置可选）。
    for agent in bundle.agents.values():
        for event, names in agent.hooks.items():
            for name in names:
                if name == CRITIC:
                    if event != "post-run":
                        bundle.errors.append(
                            ConventionError(
                                f"critic 只能挂在 post-run，不能挂在 `{event}`",
                                path=agent.path,
                            )
                        )
                    continue
                if name not in bundle.hooks:
                    bundle.errors.append(
                        ConventionError(
                            f"agent `{agent.name}` 引用了未声明的 hook `{name}`"
                            f"（应在 .agents/hooks/{name}/hook.json 声明）",
                            path=agent.path,
                        )
                    )
                elif event not in bundle.hooks[name].events:
                    bundle.errors.append(
                        ConventionError(
                            f"hook `{name}` 未声明事件 `{event}`",
                            path=bundle.hooks[name].path,
                        )
                    )

    return bundle


__all__ = ["CRITIC", "ConventionBundle", "load_conventions"]
