"""运行执行器：把一次 Run 的 agent 循环、hook、行程树与模型客户端生命周期接起来。"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage

from ..agent import AgentLoop
from ..config import Config
from ..conventions import (
    CRITIC_AGENT,
    ConventionBundle,
    ConventionError,
)
from ..conventions.hooks import HookSpec
from ..hooks import AskModel, AskReply, HookManager
from ..prompts.layers import InstructionInjection
from ..providers import ChatModelSettings, build_chat_model
from ..store import TurnDigest, build_run_digest
from ..store.journey import (
    render_run,
    render_turn,
)
from ..store.journey import compact as compact_journey
from ..tasks import Notifier
from ..tools import ToolRegistry
from ..usage import USAGE_KEYS, usage_from_message
from ..workspace import Workspace
from .models import PreparedRun

log = logging.getLogger("promptbook_copilot.session.runner")

EmitFn = Callable[..., None]
RenderAux = Callable[[ConventionBundle, str], str]


@dataclass
class RunDeps:
    """运行器需要的外部依赖（由 SessionManager 注入，避免 runner 反向依赖 manager）。"""

    config: Config
    workspace: Workspace
    registry: ToolRegistry
    notifier: Notifier
    lock: threading.Lock
    emit: EmitFn
    render_auxiliary_agent: RenderAux
    cancel_tasks_async: Callable[[str, list[str]], None]
    search_index: Any | None = None


def critic_ask(
    config: Config,
    spec: HookSpec | None,
    *,
    main_model: str,
    agent_model: str = "",
) -> tuple[AskModel | None, Any]:
    options = spec.options if spec is not None else {}
    env_name = config.critic_api_key_env
    api_key = (os.environ.get(env_name, "").strip() if env_name else "") or config.api_key
    if spec is None and not api_key:
        return None, None
    model_name = agent_model or config.critic_model or main_model
    base_url = config.critic_base_url or config.base_url
    model = build_chat_model(
        ChatModelSettings(
            api_key=api_key,
            base_url=base_url,
            model=model_name,
            max_tokens=int(options.get("maxTokens") or 400),
            temperature=float(options.get("temperature") or 0),
        )
    )

    async def ask(system: str, user: str) -> AskReply:
        from langchain_core.messages import HumanMessage, SystemMessage

        reply = await model.ainvoke([SystemMessage(content=system), HumanMessage(content=user)])
        return AskReply(str(reply.content), usage_from_message(reply))

    return ask, model


def ask_for(
    config: Config, *, model_name: str, max_tokens: int, temperature: float
) -> tuple[AskModel, Any]:
    """构造一个只做单轮问答的模型（critic / 命令审查 / 压缩共用思路）。"""
    model = build_chat_model(
        ChatModelSettings(
            api_key=config.api_key,
            base_url=config.base_url,
            model=model_name,
            max_tokens=max_tokens,
            temperature=temperature,
        )
    )

    async def ask(system: str, user: str) -> AskReply:
        from langchain_core.messages import HumanMessage, SystemMessage

        reply = await model.ainvoke([SystemMessage(content=system), HumanMessage(content=user)])
        return AskReply(str(reply.content), usage_from_message(reply))

    return ask, model


def run_blocking(
    deps: RunDeps,
    prepared: PreparedRun,
    *,
    on_finish: Callable[[PreparedRun], None] | None = None,
) -> None:
    """在独立线程里跑一次 Run：把任何异常都变成可见事件，最后做清理。"""
    try:
        asyncio.run(run_async(deps, prepared))
    except Exception as exc:
        log.exception("run %s 崩了", prepared.run_id)
        deps.emit(
            prepared.run_id,
            prepared.event_log,
            kind="error",
            message=f"{type(exc).__name__}: {exc}",
        )
        deps.emit(prepared.run_id, prepared.event_log, kind="done", status="error")
    finally:
        if on_finish is not None:
            on_finish(prepared)


async def run_async(deps: RunDeps, prepared: PreparedRun) -> None:
    config = deps.config
    workspace = deps.workspace
    run_id = prepared.run_id
    event_log = prepared.event_log
    state = prepared.state

    def emit(**payload: Any) -> None:
        deps.emit(run_id, event_log, **payload)

    emit(
        kind="started",
        model=prepared.model_name,
        agent=prepared.agent.name,
        layers=[layer.key for layer in prepared.plan.layers],
        warnings=[*prepared.plan.warnings, *prepared.extra_warnings],
    )

    model = build_chat_model(
        ChatModelSettings(
            api_key=config.api_key,
            base_url=config.base_url,
            model=prepared.model_name,
            temperature=config.temperature,
            reasoning_effort=config.reasoning_effort,
        )
    )
    critic_agent = prepared.bundle.agents.get(CRITIC_AGENT)
    critic_agent_model = critic_agent.model if critic_agent is not None else ""
    critic_model_name = critic_agent_model or config.critic_model or prepared.model_name
    critic_model = None
    critic_ask_fn = None
    if prepared.critic_enabled:
        try:
            critic_ask_fn, critic_model = critic_ask(
                config,
                prepared.critic_spec,
                main_model=prepared.model_name,
                agent_model=critic_agent_model,
            )
        except Exception as exc:  # noqa: BLE001 - critic 不可用只降级
            emit(kind="notice", text=f"critic 未启用：{exc}")

    def critic_system_prompt() -> str:
        if critic_agent is None:
            return ""
        try:
            return deps.render_auxiliary_agent(prepared.bundle, CRITIC_AGENT)
        except ConventionError as exc:
            emit(kind="notice", text=f"critic 提示词渲染失败：{exc}")
            return ""

    hooks = HookManager(
        prepared.bundle.hooks,
        prepared.agent.hooks,
        workspace=workspace.root,
        emit=emit,
        critic_ask=critic_ask_fn,
        critic_model=critic_model_name,
        critic_system=critic_system_prompt,
    )

    def sink(payload: dict[str, Any]) -> None:
        if event_log is None or not config.log_requests:
            return
        event_log.request(
            {
                "runId": run_id,
                "phase": "request",
                "model": prepared.model_name,
                "agent": prepared.agent.name,
                **payload,
            }
        )

    def feed(working_set: set[str]) -> list[InstructionInjection]:
        out: list[InstructionInjection] = []
        for spec in prepared.bundle.scoped_instructions:
            if state.ledger.has(spec.key, spec.digest):
                continue
            paths = sorted(working_set)
            if not spec.matches(paths):
                continue
            reason = spec.hit_reason(paths)
            state.ledger.mark(spec.key, spec.digest, reason)
            item = InstructionInjection(key=spec.key, text=spec.text, reason=reason)
            state.sticky[spec.key] = item
            out.append(item)
        return out

    # 行程树：每个 Step 确定性压缩；非 tool_call 的 Step 临时注入当前 Turn / Run。
    store = state.journey
    journey_on = bool(config.journey and store is not None)
    turn_id = prepared.turn_id
    turn_tokens = config.journey_turn_tokens
    run_tokens = config.journey_run_tokens

    def journey_compactor(
        messages: list[AnyMessage],
        current_run_id: str,
        current_turn_id: str,
        tools: list[Any],
    ) -> list[AnyMessage]:
        if store is None:
            return messages
        return compact_journey(
            messages,
            run_id=current_run_id,
            turn_id=current_turn_id,
            runs=store.runs_by_id(),
            completed_turns=store.completed_turn_ids(),
            keep_tokens=config.context_tokens,
            target_tokens=config.context_target_tokens,
            run_budget=run_tokens,
            current_tools=tools,
        )

    def journey_feed(
        tools: list[Any], steps: int, tool_calls: int, include_run: bool = True
    ) -> list[AnyMessage]:
        if store is None:
            return []
        active = store.turn(turn_id)
        if active is None:
            active = TurnDigest(
                turn_id=turn_id,
                prompt=prepared.prompt[:2000],
                answer="",
                status="running",
            )
        out: list[AnyMessage] = [
            HumanMessage(content=render_turn(active, budget=turn_tokens))
        ]
        if not include_run:
            return out
        live = build_run_digest(
            run_id=run_id,
            turn_id=turn_id,
            goal=prepared.prompt,
            outcome="",
            status="running",
            tools=tools,
            steps=steps,
            tool_calls=tool_calls,
        )
        out.append(HumanMessage(content=render_run(live, budget=run_tokens)))
        return out

    def remember(message: AnyMessage) -> None:
        if store is None:
            return
        store.remember_message(message)

    try:
        history = list(prepared.messages)
        status = "error"
        content = ""
        message = ""
        total_steps = 0
        total_tools = 0
        usage_total = {key: 0 for key in USAGE_KEYS}
        loop: AgentLoop | None = None

        loop = AgentLoop(
            model=model,
            registry=deps.registry.restrict(prepared.plan.tool_names),
            system_prompt=prepared.plan.system,
            max_steps=config.max_steps,
            max_tool_calls=config.max_tool_calls,
            step_timeout_s=config.step_wallclock_s,
            emit=emit,
            should_cancel=prepared.cancel.is_set,
            instruction_feed=feed,
            hook_manager=hooks,
            agent_name=prepared.agent.name,
            request_sink=sink,
            run_id=run_id,
            turn_id=turn_id,
            journey_compactor=journey_compactor if journey_on else None,
            journey_feed=journey_feed if journey_on else None,
            message_sink=remember if journey_on else None,
            notifier=deps.notifier,
            conversation_id=prepared.conversation_id,
            park_timeout_s=float(config.park_timeout_s),
            task_cancel=lambda ids: deps.cancel_tasks_async(
                prepared.conversation_id, ids
            ),
            file_change_feed=(
                deps.search_index.refresh if deps.search_index is not None else None
            ),
        )
        result = await loop.run(
            history,
            working_set=prepared.working_set,
            initial_instructions=prepared.plan.initial_instructions,
        )
        status = str(result.get("status") or "error")
        content = str(result.get("content") or "")
        message = str(result.get("message") or "")
        total_steps += loop.last_steps
        total_tools += loop.last_tool_calls
        for key in usage_total:
            usage_total[key] += int(loop.last_usage.get(key, 0))

        if journey_on and store is not None:
            await finalize_journey(
                deps,
                prepared,
                status=status,
                answer=content,
                tools=loop.last_journey_tools,
                steps=total_steps,
                tool_calls=total_tools,
                emit=emit,
            )

        if status == "ok":
            answer_reasoning = _last_ai_reasoning(loop.last_messages)
            assistant_entry: dict[str, Any] = {"role": "assistant", "content": content}
            if answer_reasoning:
                assistant_entry["reasoning_content"] = answer_reasoning
            with deps.lock:
                state.history = [
                    *state.history,
                    {"role": "user", "content": prepared.prompt},
                    assistant_entry,
                ][-40:]
            if event_log is not None and config.log_requests:
                answer_record: dict[str, Any] = {
                    "runId": run_id,
                    "phase": "answer",
                    "model": prepared.model_name,
                    "agent": prepared.agent.name,
                    "content": content,
                    "steps": total_steps,
                    "toolCalls": total_tools,
                    "usage": usage_total,
                }
                if answer_reasoning:
                    answer_record["reasoning"] = answer_reasoning
                event_log.request(answer_record)
        if event_log is not None:
            event_log.event(
                "run.status",
                runId=run_id,
                status=status,
                steps=total_steps,
                toolCalls=total_tools,
                usage=usage_total,
                message=message,
            )
    finally:
        hooks.reset_turn()
        for client in (critic_model, model):
            if client is None:
                continue
            try:
                await client.root_async_client.close()
            except Exception:
                log.debug("关闭模型客户端失败", exc_info=True)


def _last_ai_reasoning(messages: list[AnyMessage]) -> str:
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            return str(
                (getattr(message, "additional_kwargs", None) or {}).get("reasoning_content")
                or ""
            )
    return ""


# ---------------------------------------------------------------- 行程树


async def finalize_journey(
    deps: RunDeps,
    prepared: PreparedRun,
    *,
    status: str,
    answer: str,
    tools: list[Any],
    steps: int,
    tool_calls: int,
    emit: EmitFn,
) -> None:
    """Run 结束：落 RunDigest，并把 turn id / 用户输入 / 最终回复写进 Turn 根节点（不调模型）。"""
    store = prepared.state.journey
    if store is None:
        return
    outcome = answer.strip() or ("" if status == "ok" else f"未完成（{status}）")
    run_digest = build_run_digest(
        run_id=prepared.run_id,
        turn_id=prepared.turn_id,
        goal=prepared.prompt,
        outcome=outcome[:240],
        status=status,
        tools=tools,
        steps=steps,
        tool_calls=tool_calls,
    )
    store.save_run(run_digest)

    previous = store.turn(prepared.turn_id)
    runs = store.runs_for_turn(prepared.turn_id)
    # Turn 根节点不再让模型做摘要：直接记 turn id / 用户输入 / 最终回复。
    prompt = prepared.prompt
    if previous is not None and previous.prompt:
        # 同一 Turn 的多次 Run：用户输入保持不变。
        prompt = previous.prompt
    turn_digest = TurnDigest(
        turn_id=prepared.turn_id,
        prompt=prompt,
        answer=outcome,
        run_ids=tuple(run.run_id for run in runs),
        status=status,
    )
    store.save_turn(turn_digest)
    emit(
        kind="journey.updated",
        turnId=prepared.turn_id,
        status=status,
        chain=len(run_digest.chain),
        failures=len(run_digest.failures),
    )


__all__ = [
    "RunDeps",
    "ask_for",
    "critic_ask",
    "finalize_journey",
    "run_async",
    "run_blocking",
]
