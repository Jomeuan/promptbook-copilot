"""装配层：约定加载、变量探测、提示词编译与技能路由。"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from ..config import Config
from ..conventions import (
    AgentSpec,
    ConventionBundle,
    ConventionError,
    load_conventions,
)
from ..prompts import (
    ContextLedger,
    PromptPlan,
    RouteDecision,
    SkillRouter,
    VariableSnapshot,
    compile_prompt,
    probe_variables,
    render_variable_prompt,
    requested_variables,
)
from ..providers import ChatModelSettings, build_chat_model
from ..tools import ToolRegistry
from ..workspace import Workspace
from .context import working_set

log = logging.getLogger("promptbook_copilot.session.assembly")


@dataclass(frozen=True)
class PreparedPlan:
    """一次 Turn 装配的结果（约定 + 变量 + PromptPlan + 工作集）。"""

    bundle: ConventionBundle
    agent: AgentSpec
    plan: PromptPlan
    snapshot: VariableSnapshot
    enabled: bool
    variable_names: tuple[str, ...]
    working_set: list[str]


def load_agent(workspace: Workspace, agent_name: str) -> tuple[ConventionBundle, AgentSpec]:
    bundle = load_conventions(workspace.root)
    if bundle.errors:
        raise ConventionError("\n".join(str(item) for item in bundle.errors))
    if not bundle.agents:
        bundle.ensure_valid()
    agent = bundle.agent(agent_name)
    return bundle, agent


def probe_agent_variables(
    workspace: Workspace, bundle: ConventionBundle, agent: AgentSpec
) -> tuple[tuple[str, ...], VariableSnapshot]:
    requested = requested_variables(agent.body)
    specs = bundle.variables.specs_for(requested)
    names = tuple(spec.name for spec in specs)
    source = bundle.variables.source
    if not bundle.variables.enabled:
        return names, VariableSnapshot(source=source)
    snapshot = probe_variables(workspace.root, specs, source=source)
    return names, snapshot


def variables_for_turn(
    workspace: Workspace, bundle: ConventionBundle, agent: AgentSpec
) -> tuple[bool, tuple[str, ...], VariableSnapshot]:
    names, snapshot = probe_agent_variables(workspace, bundle, agent)
    return bundle.variables.enabled, names, snapshot


def render_auxiliary_agent(
    workspace: Workspace, bundle: ConventionBundle, name: str
) -> str:
    """渲染辅助 agent（critic）的提示词正文。"""
    agent = bundle.agents.get(name)
    if agent is None:
        return ""
    _names, snapshot = probe_agent_variables(workspace, bundle, agent)
    return render_variable_prompt(
        agent.body,
        path=agent.path,
        config=bundle.variables,
        snapshot=snapshot,
    )


def compile_turn(
    workspace: Workspace,
    registry: ToolRegistry,
    config: Config,
    params: dict[str, Any],
    *,
    ledger: ContextLedger,
    only_skills: set[str] | None = None,
) -> PreparedPlan:
    """装配一个 Turn：约定 → 变量 → PromptPlan → 工作集。"""
    agent_name = str(params.get("agent") or config.agent)
    bundle, agent = load_agent(workspace, agent_name)
    enabled, names, snapshot = variables_for_turn(workspace, bundle, agent)
    ws = working_set(params)
    plan = compile_prompt(
        bundle,
        agent,
        registry,
        variable_snapshot=snapshot,
        only_skills=only_skills,
        working_set=ws,
        ledger=ledger,
    )
    return PreparedPlan(
        bundle=bundle,
        agent=agent,
        plan=plan,
        snapshot=snapshot,
        enabled=enabled,
        variable_names=names,
        working_set=ws,
    )


class TurnRouter:
    """技能路由：`router.mode=llm` 时在 Turn 开始调用一次；失败 / off 返回 None（全量注入）。"""

    def __init__(self, config: Config) -> None:
        self._config = config
        self._router: SkillRouter | None = None

    def route(
        self,
        workspace: Workspace,
        params: dict[str, Any],
        *,
        bundle: ConventionBundle | None = None,
        agent: AgentSpec | None = None,
    ) -> RouteDecision | None:
        if self._config.router_mode != "llm":
            return None
        try:
            if bundle is None or agent is None:
                bundle, agent = load_agent(
                    workspace, str(params.get("agent") or self._config.agent)
                )
        except ConventionError:
            return None
        skills = list(bundle.skills.values())
        if not skills:
            return None
        user_message = str(params.get("prompt") or "")
        ws = working_set(params)
        try:
            return asyncio.run(
                self._engine().route(
                    user_message=user_message,
                    working_set=ws,
                    skills=skills,
                    agent=agent.name,
                )
            )
        except Exception:  # noqa: BLE001 - Router 失败一律 fail-open
            log.warning("Router 调用失败，回落到全量注入", exc_info=True)
            return None

    def _engine(self) -> SkillRouter:
        if self._router is None:
            ask = self._ask if self._config.has_key else None
            self._router = SkillRouter(
                ask,
                model=self._config.router_model or self._config.model,
                max_candidates=self._config.router_max_candidates,
            )
        return self._router

    async def _ask(self, system: str, user: str) -> str:
        from langchain_core.messages import HumanMessage, SystemMessage

        model = build_chat_model(
            ChatModelSettings(
                api_key=self._config.api_key,
                base_url=self._config.base_url,
                model=self._config.router_model or self._config.model,
                max_tokens=200,
                temperature=0,
            )
        )
        try:
            reply = await model.ainvoke([SystemMessage(content=system), HumanMessage(content=user)])
            return str(reply.content)
        finally:
            try:
                await model.root_async_client.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响路由结果
                log.debug("关闭 router 客户端失败", exc_info=True)


__all__ = [
    "PreparedPlan",
    "TurnRouter",
    "compile_turn",
    "load_agent",
    "probe_agent_variables",
    "render_auxiliary_agent",
    "variables_for_turn",
]
