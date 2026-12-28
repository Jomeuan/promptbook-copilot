"""PromptCompiler：占位符渲染 + 工具 allowlist + 预算 + 快照。

装配器本身不读写网络；变量快照与落盘由外层负责。
`prompt.inspect` 与真实请求走同一个 `compile()`，避免“看到的和发出去的不一样”。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Iterable

from ..conventions.agents import AgentSpec
from ..conventions.errors import ConventionError
from ..conventions.instructions import InstructionSpec
from ..conventions.loader import ConventionBundle
from ..conventions.variable_injection import VariableInjectionConfig
from ..tools.registry import ToolRegistry, ToolSpec
from .layers import (
    Injection,
    InstructionInjection,
    PromptLayer,
    PromptPlan,
    estimate_tokens,
    render_skill_index,
)
from .ledger import ContextLedger
from .variables import VariableSnapshot, render_variable

_PLACEHOLDER = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_VARIABLE_TOKEN = re.compile(r"\{\{\s*var:([^{}]+?)\s*\}\}")
_HEADING_LINE = re.compile(r"^#{1,6}\s")
_GROUPS = ("read", "edit", "shell", "search", "mcp", "rag")
_TARGET_ALIASES = {"execute": "shell"}
_EXTENSION_PREFIXES = (
    "jomeuan.promptbook-copilot/",
    "promptbook-copilot/",
    "promptbook_copilot_",
)


@dataclass(frozen=True)
class _Token:
    raw: str
    value: str
    line: int
    start: int
    end: int


def _tokens(body: str, body_line: int) -> list[_Token]:
    out: list[_Token] = []
    for match in _PLACEHOLDER.finditer(body):
        value = match.group(1).strip()
        line = body_line + body.count("\n", 0, match.start())
        out.append(_Token(raw=match.group(0), value=value, line=line, start=match.start(), end=match.end()))
    return out


def requested_variables(body: str) -> tuple[str, ...]:
    """提取正文里声明的 `{{var:<name>}}`（去重并保留出现顺序）。"""
    out: list[str] = []
    seen: set[str] = set()
    for match in _VARIABLE_TOKEN.finditer(body):
        name = match.group(1).strip()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return tuple(out)


def _group_specs(registry: ToolRegistry, group: str) -> list[ToolSpec]:
    if group == "mcp":
        return [spec for spec in registry.all() if spec.name.startswith("mcp__")]
    if group == "rag":
        return [spec for spec in registry.all() if spec.name.startswith("rag__")]
    return [
        spec
        for spec in registry.all()
        if spec.group == group or group in spec.tags
    ]


def _normalize_target(target: str) -> str:
    """兼容 VS Code 的扩展工具引用（`<extensionId>/<tool>`）与扩展前缀名。"""
    text = target.strip()
    lower = text.lower()
    for prefix in _EXTENSION_PREFIXES:
        if lower.startswith(prefix):
            text = text[len(prefix) :]
            break
    return _TARGET_ALIASES.get(text, text)


def _resolve_target(registry: ToolRegistry, target: str, *, path: str, line: int) -> list[ToolSpec]:
    normalized = _normalize_target(target)
    if normalized in ("*", "all"):
        return registry.all()
    if normalized in _GROUPS:
        return _group_specs(registry, normalized)
    spec = registry.get(normalized)
    if spec is None:
        known = ", ".join(registry.names())
        raise ConventionError(
            f"未知工具 `{target}`；可用工具：{known}；可用分组：{', '.join(_GROUPS)}",
            path=path,
            line=line,
        )
    if not registry.allows(spec):
        raise ConventionError(
            f"工具 `{target}` 不在当前工具策略（{registry.policy.name}）范围内",
            path=path,
            line=line,
        )
    return [spec]


def _effective_tools(agent: AgentSpec, registry: ToolRegistry) -> list[ToolSpec]:
    """解析有效工具集。

    遵循 VS Code `.agent.md` 规范：工具在 frontmatter `tools:` 中声明。
    - 未声明 `tools`：沿用当前工具策略下的全部可用工具；
    - `tools: []`：明确不给任何工具；
    - 支持 `*`（全部）、工具组（`read` / `edit` / `shell` / `search` / `mcp` / `rag`）、
      具体工具名和扩展完整引用（`jomeuan.promptbook-copilot/<tool>`）。
    """
    if agent.tools is None:
        return list(registry.all())
    selected: set[str] = set()
    for target in agent.tools:
        for spec in _resolve_target(registry, target, path=agent.path, line=1):
            selected.add(spec.name)
    return [spec for spec in registry.all() if spec.name in selected]


def _render_body(
    body: str,
    *,
    tokens: list[_Token],
    resolve: Callable[[_Token], str],
) -> str:
    """渲染 agent 正文（整行占位符按段落块插入，句内占位符就地替换）。"""
    by_line: dict[int, list[_Token]] = {}
    for token in tokens:
        by_line.setdefault(token.line, []).append(token)

    out: list[str] = []

    def _append_block(text: str) -> None:
        """整段插入：前后各留一个空行，避免标题/列表黏在上一段末尾。"""
        block = text.strip()
        if not block:
            return
        previous = ""
        for item in reversed(out):
            if item.strip():
                previous = item
                break
        # 紧跟在标题后面时不再插空行（`## 技能` + 索引列表即是一个段落）。
        if previous and not _HEADING_LINE.match(previous) and out[-1].strip():
            out.append("")
        out.extend(block.splitlines())
        out.append("")

    for index, line in enumerate(body.splitlines(), 1):
        line_tokens = by_line.get(index)
        if not line_tokens:
            out.append(line)
            continue

        remainder = line
        for token in line_tokens:
            remainder = remainder.replace(token.raw, "", 1)

        if not remainder.strip():
            # 整行只有一个（或多个）占位符：按块插入，而不是拼成一行。
            for token in line_tokens:
                _append_block(resolve(token))
            continue

        # 句内占位符：就地替换。
        rendered = line
        for token in line_tokens:
            rendered = rendered.replace(token.raw, resolve(token), 1)
        out.append(rendered)

    # 占位符整行消失 / 块插入后可能留下连续空行，压缩成至多一个空行。
    compact: list[str] = []
    for line in out:
        if line.strip() == "" and compact and compact[-1].strip() == "":
            continue
        compact.append(line)

    while compact and compact[0].strip() == "":
        compact.pop(0)
    while compact and compact[-1].strip() == "":
        compact.pop()

    return "\n".join(compact)


def _validate_placeholders(
    tokens: list[_Token],
    *,
    path: str,
    config: VariableInjectionConfig,
    allow_skills: bool,
) -> None:
    seen: set[str] = set()
    for token in tokens:
        value = token.value
        if value in seen:
            raise ConventionError(
                f"占位符 `{token.raw}` 重复出现（同一占位符只能写一次）",
                path=path,
                line=token.line,
            )
        seen.add(value)

        if value == "env" or value.startswith("env:"):
            raise ConventionError(
                "`{{env}}` / `{{env:all}}` 已移除：请在 `.agents/agents/variable-injection.json` "
                "定义变量，并用 `{{var:<name>}}` 逐个声明",
                path=path,
                line=token.line,
            )

        if value.startswith("var:"):
            name = value[4:].strip()
            if not name or any(ch.isspace() for ch in name) or ":" in name:
                raise ConventionError(
                    "占位符应写成 `{{var:<name>}}`，name 不能为空或含空白 / 冒号",
                    path=path,
                    line=token.line,
                )
            if config.get(name) is None:
                available = ", ".join(config.names()) or "（无）"
                raise ConventionError(
                    f"未定义变量 `{name}`；请在 `.agents/agents/variable-injection.json` 的 "
                    f"`variables` 中定义（已有：{available}）",
                    path=path,
                    line=token.line,
                )
            continue

        if value == "skills:index":
            if not allow_skills:
                raise ConventionError(
                    f"辅助 agent 不支持占位符 `{token.raw}`，只能使用 `{{{{var:<name>}}}}`",
                    path=path,
                    line=token.line,
                )
            continue

        if value.startswith("instructions"):
            raise ConventionError(
                "`{{instructions}}` 已取消（D24）：全局 AGENTS.md 不再注入，"
                "规则写成 .agents/instructions/*.instructions.md",
                path=path,
                line=token.line,
            )

        if value.startswith("skills:") or value == "skills":
            if not allow_skills:
                raise ConventionError(
                    f"辅助 agent 不支持占位符 `{token.raw}`，只能使用 `{{{{var:<name>}}}}`",
                    path=path,
                    line=token.line,
                )
            if value == "skills":
                raise ConventionError(
                    "技能占位符应写成 `{{skills:index}}`", path=path, line=token.line
                )
            raise ConventionError("只支持 `{{skills:index}}`", path=path, line=token.line)

        if value == "tools" or value.startswith("tools:"):
            raise ConventionError(
                "`{{tools}}` 已移除：请改在 `.agent.md` frontmatter 的 `tools:` 中声明工具列表"
                "（VS Code `.agent.md` 规范，例如 `tools: ['*']` 或 `tools: [read_file]`）",
                path=path,
                line=token.line,
            )

        raise ConventionError(
            f"未知占位符 `{token.raw}`；可用：`{{{{var:<name>}}}}` / `{{{{skills:index}}}}`",
            path=path,
            line=token.line,
        )


def render_variable_prompt(
    body: str,
    *,
    path: str,
    config: VariableInjectionConfig,
    snapshot: VariableSnapshot,
) -> str:
    """渲染只含 `{{var:<name>}}` 占位符的提示词（critic）。"""
    tokens = _tokens(body, 1)
    _validate_placeholders(tokens, path=path, config=config, allow_skills=False)

    def resolve(token: _Token) -> str:
        name = token.value[4:].strip()
        return render_variable(name, snapshot, enabled=config.enabled)

    return _render_body(body, tokens=tokens, resolve=resolve)


def _initial_instructions(
    bundle: ConventionBundle,
    working_set: Iterable[str],
    ledger: ContextLedger | None,
) -> tuple[list[InstructionInjection], list[Injection]]:
    paths = [path.replace("\\", "/") for path in working_set]
    messages: list[InstructionInjection] = []
    injections: list[Injection] = []
    for spec in bundle.scoped_instructions:
        if ledger is not None and ledger.has(spec.key, spec.digest):
            continue
        if not spec.matches(paths):
            continue
        reason = spec.hit_reason(paths)
        messages.append(InstructionInjection(key=spec.key, text=spec.text, reason=reason))
        entry = ledger.mark(spec.key, spec.digest, reason) if ledger is not None else None
        injections.append(Injection(key=f"instruction:{spec.key}", reason=reason, seq=entry.seq if entry else 0))
    return messages, injections


def compile_prompt(
    bundle: ConventionBundle,
    agent: AgentSpec,
    registry: ToolRegistry,
    *,
    variable_snapshot: VariableSnapshot | None = None,
    include_skills: bool = True,
    only_skills: Iterable[str] | None = None,
    working_set: Iterable[str] = (),
    ledger: ContextLedger | None = None,
) -> PromptPlan:
    config = bundle.variables
    body = agent.body
    tokens = _tokens(body, 1)
    _validate_placeholders(tokens, path=agent.path, config=config, allow_skills=True)

    snapshot = variable_snapshot or VariableSnapshot()
    effective = _effective_tools(agent, registry)

    skills = list(bundle.skills.values()) if include_skills else []
    if only_skills is not None:
        selected = set(only_skills)
        skills = [skill for skill in skills if skill.name in selected]
    skills_index = render_skill_index(skills) if include_skills else ""
    skills_used = any(token.value == "skills:index" for token in tokens)

    def resolve(token: _Token) -> str:
        value = token.value
        if value == "skills:index":
            return skills_index if include_skills else ""
        name = value[4:].strip()
        return render_variable(name, snapshot, enabled=config.enabled)

    rendered_agent = _render_body(body, tokens=tokens, resolve=resolve)

    # system 只由用户约定 + 装配层构成；内核不注入任何自带提示词。
    sections: list[tuple[str, str, str]] = []
    if rendered_agent:
        sections.append(("agent", rendered_agent, agent.path))
    if skills_index and not skills_used:
        sections.append(("skills.index", "## 技能索引\n" + skills_index, "skills"))

    # layers 是概念上的分层账本，供 prompt.inspect 查看。
    layer_specs: list[tuple[str, str, str]] = [
        ("agent", rendered_agent, agent.path),
    ]
    if skills_index:
        layer_specs.append(("skills.index", skills_index, "skills"))
    layers = [PromptLayer.build(key, text, source) for key, text, source in layer_specs]
    system = "\n\n".join(text for _key, text, _source in sections)
    tokens_estimate = {
        "system": estimate_tokens(system),
        "tools": estimate_tokens(str([spec.to_openai() for spec in effective])),
        "layers": sum(layer.tokens for layer in layers),
    }

    if tokens_estimate["system"] > 6000 and include_skills:
        # 预算溢出：先裁技能索引，再报错。agent 正文与变量不可裁。
        return compile_prompt(
            bundle,
            agent,
            registry,
            variable_snapshot=snapshot,
            include_skills=False,
            only_skills=only_skills,
            working_set=working_set,
            ledger=ledger,
        )
    if tokens_estimate["system"] > 6000:
        breakdown = ", ".join(f"{layer.key}={layer.tokens}" for layer in layers)
        raise ConventionError(
            f"system 超出预算（6000 tok，实际 {tokens_estimate['system']}）：{breakdown}",
            path=agent.path,
        )

    variable_names = tuple(
        token.value[4:].strip()
        for token in tokens
        if token.value.startswith("var:")
    )
    initial_messages, injections = _initial_instructions(bundle, working_set, ledger)
    return PromptPlan(
        system=system,
        layers=layers,
        injections=injections,
        tools=[spec.to_openai() for spec in effective],
        token_estimate=tokens_estimate,
        agent_name=agent.name,
        variable_names=variable_names,
        variable_source=snapshot.source or config.source,
        tool_names=[spec.name for spec in effective],
        skill_names=[skill.name for skill in skills],
        instruction_sources=bundle.instruction_sources(),
        initial_instructions=initial_messages,
        warnings=list(bundle.warnings),
    )


__all__ = ["compile_prompt", "render_variable_prompt", "requested_variables"]
