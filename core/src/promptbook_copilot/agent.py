"""LangGraph 驱动的 agent 循环。

图结构：

    START → model ─┬─(无 tool_calls / 取消 / 报错 / 到上限)→ END
                   └─(有 tool_calls)→ tools → model

约束：
- 决策只看 `tool_calls` 是否为空，不看 `content`；
- 每一步都落事件，供 UI 流式渲染与事后回放；
- 取消检查下沉到每个流式 chunk，避免长输出期间无法中断；
- `max_steps` 管模型调用次数，`max_tool_calls` 管工具调用总数，两者独立。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import Annotated, Any, Callable, TypedDict, cast

import openai
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    AnyMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
    message_chunk_to_message,
)
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import REMOVE_ALL_MESSAGES, add_messages

from .hooks import HookManager, HookResult
from .providers import ProviderError, describe_error
from .prompts.layers import InstructionInjection, estimate_tokens
from .store.journey import (
    ToolDigest,
    append_digest,
    build_tool_digest,
    call_signature,
    has_run_snapshot,
)
from .tasks import Notifier, render_results
from .tools import ToolRegistry
from .usage import USAGE_KEYS, usage_from_message

log = logging.getLogger("promptbook_copilot.agent")

Emit = Callable[..., None]

STATUS_OK = "ok"
STATUS_CANCELLED = "cancelled"
STATUS_ERROR = "error"
STATUS_BLOCKED = "blocked"
STATUS_LOOP = "loop"
STATUS_MAX_ROUNDS = "max_rounds"
STATUS_MAX_TOOL_CALLS = "max_tool_calls"
STATUS_STEP_TIMEOUT = "step_timeout"
# park 超时：只结束本轮 Run，不杀后台任务。
STATUS_PARK_TIMEOUT = "park_timeout"
# 兼容旧名字：Step 上限在结果里仍叫 max_rounds
STATUS_MAX_STEPS = STATUS_MAX_ROUNDS

InstructionFeed = Callable[[set[str]], list[InstructionInjection]]
RequestSink = Callable[[dict[str, Any]], None]
# 行程树：确定性压缩（无 LLM）与当前步骤的临时注入。
JourneyCompactor = Callable[[list[AnyMessage], str, str, list[ToolDigest]], list[AnyMessage]]
JourneyFeed = Callable[[list[ToolDigest], int, int, bool], list[AnyMessage]]
MessageSink = Callable[[AnyMessage], None]


class AgentState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    steps: int
    tool_calls: int
    status: str
    usage: dict[str, int]
    error: str
    working_set: list[str]
    writes: list[str]
    write_lines: int
    hook_retry: bool
    hook_feedback: int
    user_message: str
    tool_trace: list[dict[str, Any]]
    journey_tools: list[ToolDigest]
    started_at: float
    last_action: str
    repeat_count: int
    repeat_warn: bool


def _text_of(content: Any) -> str:
    """兼容 `str` 与 LangChain 的 content blocks。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "".join(parts)
    return ""


def _merge_usage(total: dict[str, int], usage: Any) -> None:
    """`usage` 需为 `usage.normalize_usage` 的归一化结果（含 `cached` 缓存命中）。"""
    if not isinstance(usage, dict):
        return
    for key in USAGE_KEYS:
        total[key] = int(total.get(key, 0)) + int(usage.get(key) or 0)


def _has_tool_calls(message: AnyMessage) -> bool:
    return bool(getattr(message, "tool_calls", None) or getattr(message, "invalid_tool_calls", None))


def _message_fingerprint(message: AnyMessage) -> tuple[Any, ...]:
    """消息对模型可见的内容指纹（不含 additional_kwargs 之类的内部标记）。"""
    calls = tuple(
        (
            str(call.get("id") or ""),
            str(call.get("name") or ""),
            json.dumps(
                call.get("args") if isinstance(call.get("args"), dict) else {},
                sort_keys=True,
                ensure_ascii=False,
                default=str,
            ),
        )
        for call in (getattr(message, "tool_calls", None) or [])
    )
    invalid_calls = tuple(
        (
            str(call.get("id") or ""),
            str(call.get("name") or ""),
            str(call.get("args") or ""),
        )
        for call in (getattr(message, "invalid_tool_calls", None) or [])
    )
    return (
        str(getattr(message, "type", "")),
        _text_of(getattr(message, "content", "")),
        calls,
        invalid_calls,
        str(getattr(message, "tool_call_id", "") or ""),
        str(getattr(message, "name", "") or ""),
    )


def _history_changed(before: list[AnyMessage], after: list[AnyMessage]) -> bool:
    """压缩器可能把消息替换成等长的一条，不能只看长度。

    只比较对模型可见的内容：内容完全一致时（压缩器重建了同样的消息对象）
    视为未变化，避免虚报 `context_compacted` 事件。
    """
    if len(before) != len(after):
        return True
    return any(
        _message_fingerprint(left) != _message_fingerprint(right)
        for left, right in zip(before, after)
    )


def _journey_eligible(messages: list[AnyMessage]) -> bool:
    """「非 tool_call 的 Step」：历史尾部不是 ToolMessage 时才注入行程树。"""
    if not messages:
        return True
    return not isinstance(messages[-1], ToolMessage)


def _tag_message(message: AnyMessage, run_id: str, turn_id: str) -> AnyMessage:
    """给消息打上 run / turn 标记，供压缩器识別「已结束的 Run / Turn」。"""
    if not run_id and not turn_id:
        return message
    kwargs = dict(getattr(message, "additional_kwargs", None) or {})
    if run_id:
        kwargs["journey_run"] = run_id
    if turn_id:
        kwargs["journey_turn"] = turn_id
    try:
        message.additional_kwargs = kwargs
    except Exception:  # noqa: BLE001 - 打标失败不影响主流程
        return message
    return message


# 这些字段只是给权限审查看的说明/摘要，不决定调用本身是否相同。
_ACTION_META_ARGS = frozenset({"goal", "label"})


def _action_signature(message: AnyMessage) -> str:
    """把一次模型回复里的工具调用归一化成签名，用于检测原地打转的重复调用。"""
    calls = getattr(message, "tool_calls", None) or []
    if not calls:
        return ""
    items: list[str] = []
    for call in calls:
        name = str(call.get("name") or "")
        raw = call.get("args")
        args = {
            key: value
            for key, value in (raw if isinstance(raw, dict) else {}).items()
            if key not in _ACTION_META_ARGS
        }
        try:
            args_text = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            args_text = str(args)
        items.append(f"{name}:{args_text}")
    return "\x1f".join(sorted(items))


_REPEAT_WARNING = (
    "⚠️ 你刚才重复了完全相同的工具调用。不要原样重试；"
    "请换一种做法，或停止调用工具、直接向用户说明当前进展与阻碍。"
    "若再次重复，本轮将自动中止。"
)


def _to_message(item: dict[str, Any]) -> AnyMessage:
    role = str(item.get("role") or "user")
    content = item.get("content") or ""
    if role == "assistant":
        calls = item.get("tool_calls")
        tool_calls = []
        if isinstance(calls, list):
            for call in calls:
                if not isinstance(call, dict):
                    continue
                name = str(call.get("name") or "")
                if not name:
                    continue
                tool_calls.append(
                    {
                        "name": name,
                        "args": call.get("args") if isinstance(call.get("args"), dict) else {},
                        "id": str(call.get("id") or ""),
                        "type": "tool_call",
                    }
                )
        invalid = item.get("invalid_tool_calls")
        invalid_tool_calls = []
        if isinstance(invalid, list):
            for call in invalid:
                if not isinstance(call, dict):
                    continue
                name = str(call.get("name") or "")
                if not name:
                    continue
                invalid_tool_calls.append(
                    {
                        "name": name,
                        "args": str(call.get("args") or ""),
                        "id": str(call.get("id") or ""),
                        "error": str(call.get("error") or ""),
                        "type": "invalid_tool_call",
                    }
                )
        reasoning = item.get("reasoning_content")
        additional_kwargs = (
            {"reasoning_content": str(reasoning)}
            if isinstance(reasoning, str) and reasoning
            else {}
        )
        return AIMessage(
            content=content,
            tool_calls=tool_calls,
            invalid_tool_calls=invalid_tool_calls,
            additional_kwargs=additional_kwargs,
        )
    if role == "system":
        return SystemMessage(content=content)
    if role == "tool":
        return ToolMessage(content=content, tool_call_id=str(item.get("tool_call_id") or ""))
    return HumanMessage(content=content)


def _paths_of(args: dict[str, Any]) -> list[str]:
    """从工具参数里取出所有路径（`path` 字符串 / 数组，或 `files[].path`）。"""
    found: list[str] = []
    path = args.get("path")
    if isinstance(path, str):
        if path.strip():
            found.append(path.replace("\\", "/"))
    elif isinstance(path, (list, tuple)):
        found.extend(
            item.replace("\\", "/")
            for item in path
            if isinstance(item, str) and item.strip()
        )
    files = args.get("files")
    if isinstance(files, (list, tuple)):
        for item in files:
            if not isinstance(item, dict):
                continue
            value = item.get("path")
            if isinstance(value, str) and value.strip():
                found.append(value.replace("\\", "/"))
    # 去重且保留首次出现顺序（同一文件可能在 files 里拆成多条）。
    return list(dict.fromkeys(found))


def _message_payload(message: AnyMessage) -> dict[str, Any]:
    """把 LangChain 消息转成可落盘的纯 JSON（requests.jsonl 用）。"""
    role = {
        "human": "user",
        "ai": "assistant",
        "system": "system",
        "tool": "tool",
    }.get(str(getattr(message, "type", "")), str(getattr(message, "type", "")))
    payload: dict[str, Any] = {"role": role, "content": _text_of(message.content)}

    tool_calls = getattr(message, "tool_calls", None) or []
    if tool_calls:
        payload["tool_calls"] = [
            {
                "id": str(call.get("id") or ""),
                "name": str(call.get("name") or ""),
                "args": call.get("args") if isinstance(call.get("args"), dict) else {},
            }
            for call in tool_calls
        ]
    invalid_tool_calls = getattr(message, "invalid_tool_calls", None) or []
    if invalid_tool_calls:
        payload["invalid_tool_calls"] = [
            {
                "id": str(call.get("id") or ""),
                "name": str(call.get("name") or ""),
                "args": str(call.get("args") or ""),
                "error": str(call.get("error") or ""),
            }
            for call in invalid_tool_calls
        ]
    if role == "assistant":
        reasoning = (getattr(message, "additional_kwargs", None) or {}).get(
            "reasoning_content"
        )
        if reasoning:
            payload["reasoning_content"] = str(reasoning)
    if role == "tool":
        payload["tool_call_id"] = str(getattr(message, "tool_call_id", "") or "")
        payload["name"] = str(getattr(message, "name", "") or "")
    return payload


def messages_to_payloads(messages: list[AnyMessage]) -> list[dict[str, Any]]:
    """供续跑回传：把 Run 结束时的消息还原成 `chat.start` 能吃的纯 JSON。"""
    return [_message_payload(message) for message in messages]


def _feedback_messages(results: list[HookResult]) -> list[AnyMessage]:
    return [HumanMessage(content=result.message()) for result in results if result.decision == "feedback"]


def _pre_tool_denial(results: list[HookResult]) -> HookResult | None:
    """`pre-tool` 的 block / feedback 表示拒绝执行该工具调用。"""
    for result in results:
        if result.decision in ("block", "feedback"):
            return result
    return None


def _pre_tool_denial_text(name: str, result: HookResult) -> str:
    summary = result.summary or "pre-tool hook 未通过"
    lines = [f"错误：工具 `{name}` 未执行（pre-tool `{result.hook}`）：{summary}"]
    for finding in result.findings[:5]:
        if isinstance(finding, dict):
            text = str(finding.get("text") or finding.get("message") or "")
            if text:
                lines.append(f"- {text}")
        elif finding:
            lines.append(f"- {finding}")
    if result.fix_hint:
        lines.append(f"建议：{result.fix_hint}")
    lines.append("不要原样重试；按建议调整，必要时把原因告诉用户。")
    return "\n".join(lines)


_WRITE_APPLIED_ACTIONS = frozenset({"created", "overwritten", "edited"})


def _json_receipt(output: str) -> dict[str, Any] | None:
    """工具回执是 JSON 对象时取出来（`write_file` 的回执已统一成 JSON）。"""
    text = output.lstrip()
    if not text.startswith("{"):
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _tool_ok(output: str) -> bool:
    """工具结果是否成功：JSON 回执读 `ok` 字段，其余工具沿用 `错误：` 前缀约定。

    中文措辞会改，字段名是约定的；靠字段判断比靠「已应用修改」这类字样稳。
    """
    receipt = _json_receipt(output)
    if receipt is not None and isinstance(receipt.get("ok"), bool):
        return bool(receipt["ok"])
    return not output.startswith("错误")


def _write_files(output: str) -> list[dict[str, Any]]:
    receipt = _json_receipt(output) or {}
    files = receipt.get("files")
    if not isinstance(files, list):
        return []
    return [item for item in files if isinstance(item, dict)]


def _write_applied(output: str) -> bool:
    """是否真有文件落盘（`unchanged` / `failed` 不算）。"""
    return any(
        item.get("action") in _WRITE_APPLIED_ACTIONS for item in _write_files(output)
    )


def _write_lines(output: str) -> int:
    """已落盘文件的总行数，供 critic 的 `writeLines>N` 触发条件计数。"""
    total = 0
    for item in _write_files(output):
        if item.get("action") in _WRITE_APPLIED_ACTIONS:
            total += int(item.get("lines") or 0)
    return total


def _trace_entry(
    name: str,
    args: dict[str, Any],
    output: str,
    ok: bool,
    digest: ToolDigest | None = None,
) -> dict[str, Any]:
    """给 critic 看的精简工具轨迹：证明哪些事实是查过的。"""
    summary_args = {
        key: (str(value)[:120] if not isinstance(value, (int, float, bool)) else value)
        for key, value in args.items()
    }
    entry: dict[str, Any] = {
        "name": name,
        "ok": ok,
        "args": summary_args,
        "result": output[:400],
    }
    if digest is not None:
        entry.update(
            {
                "callId": digest.call_id,
                "status": digest.status,
                "goal": digest.goal,
                "conclusion": digest.conclusion,
                "ref": digest.ref,
                "attempts": digest.attempts,
            }
        )
    return entry


class AgentLoop:
    def __init__(
        self,
        model: BaseChatModel,
        registry: ToolRegistry,
        system_prompt: str,
        max_steps: int = 512,
        max_tool_calls: int = 512,
        max_rounds: int | None = None,
        emit: Emit | None = None,
        should_cancel: Callable[[], bool] | None = None,
        instruction_feed: InstructionFeed | None = None,
        hook_manager: HookManager | None = None,
        agent_name: str = "",
        max_hook_feedback: int = 3,
        max_repeats: int = 3,
        request_sink: RequestSink | None = None,
        step_timeout_s: int | None = None,
        run_id: str = "",
        turn_id: str = "",
        journey_compactor: JourneyCompactor | None = None,
        journey_feed: JourneyFeed | None = None,
        message_sink: MessageSink | None = None,
        notifier: Notifier | None = None,
        conversation_id: str = "",
        park_timeout_s: float = 1800.0,
        task_cancel: Callable[[list[str]], None] | None = None,
        file_change_feed: Callable[[list[str]], None] | None = None,
    ) -> None:
        """`notifier` 非空时启用后台任务 park/wake（§13）。

        - 模型没有 tool_calls 但该 Conversation 仍有后台任务 → 进 `wait` 节点 park；
        - 任务全部结束 → 把结果作为一条消息回灌，继续同一条回复（不新开 turn）；
        - park 超时 → 走 `park_timeout` 结束本轮 Run，任务继续在后台跑。
        """
        if max_rounds is not None:
            # 旧调用点兼容：max_rounds 视为 Step 上限
            max_steps = max_rounds
        self.registry = registry
        self.system_prompt = system_prompt
        self.max_steps = max_steps
        self.max_tool_calls = max_tool_calls
        self.agent_name = agent_name
        self.max_hook_feedback = max_hook_feedback
        self.max_repeats = max(1, max_repeats)
        self.step_timeout_s = step_timeout_s
        self._run_id = run_id
        self._turn_id = turn_id
        self._journey_compactor = journey_compactor
        self._journey_feed = journey_feed
        self._message_sink = message_sink
        self._notifier = notifier
        self._conversation_id = conversation_id
        self.park_timeout_s = park_timeout_s
        self._task_cancel = task_cancel
        self._file_change_feed = file_change_feed
        self._emit = emit or (lambda **_: None)
        self._should_cancel = should_cancel or (lambda: False)
        self._instruction_feed = instruction_feed
        self._hooks = hook_manager
        self._request_sink = request_sink
        self.last_steps = 0
        self.last_tool_calls = 0
        self.last_usage: dict[str, int] = {key: 0 for key in USAGE_KEYS}
        self.last_messages: list[AnyMessage] = []
        self.last_working_set: list[str] = []
        self.last_writes: list[str] = []
        self.last_tool_trace: list[dict[str, Any]] = []
        self.last_journey_tools: list[ToolDigest] = []

        tools = registry.to_langchain()
        self._runnable = model.bind_tools(tools) if tools else model
        self._graph = self._build_graph()

    def _remember(self, message: AnyMessage | None) -> None:
        """归档一条消息进原文日志（失败不影响主循环）。"""
        if message is None or self._message_sink is None:
            return
        try:
            self._message_sink(message)
        except Exception:  # noqa: BLE001 - 归档失败不能打断主循环
            log.debug("上下文归档失败", exc_info=True)

    # ---------------------------------------------------------------- 图

    def _build_graph(self) -> Any:
        graph: StateGraph[AgentState] = StateGraph(AgentState)
        graph.add_node("model", self._call_model)
        graph.add_node("tools", self._run_tools)
        graph.add_node("wait", self._wait_tasks)
        graph.add_node("post_run", self._run_post_run)
        graph.add_edge(START, "model")
        graph.add_conditional_edges(
            "model",
            self._route,
            {"tools": "tools", "wait": "wait", "post_run": "post_run", "end": END},
        )
        graph.add_edge("tools", "model")
        # wait 之后必须看状态：park 超时 / 取消要把控制权交回外层，
        # 不能无条件回 model，否则会一直 park 到 Step 上限。
        graph.add_conditional_edges("wait", self._route_after_wait, {"model": "model", "end": END})
        # post-run：Run 真正要结束时才评审；feedback 回灌后回到 model 继续修订。
        graph.add_conditional_edges(
            "post_run", self._route_after_post_run, {"model": "model", "end": END}
        )
        return graph.compile()

    def _route_after_wait(self, state: AgentState) -> str:
        if state["status"] != STATUS_OK:
            return "end"
        return "model"

    def _route_after_post_run(self, state: AgentState) -> str:
        if state["status"] != STATUS_OK:
            return "end"
        return "model" if state.get("hook_retry") else "end"

    def _has_pending_tasks(self) -> bool:
        if self._notifier is None or not self._conversation_id:
            return False
        return bool(self._notifier.pending(self._conversation_id))

    def _route(self, state: AgentState) -> str:
        if state["status"] != STATUS_OK:
            return "end"
        last = state["messages"][-1]
        if _has_tool_calls(last):
            if state["steps"] >= self.max_steps:
                return "end"
            if state["tool_calls"] >= self.max_tool_calls:
                return "end"
            return "tools"
        # 模型说完了但后台任务还没结束：park，等唤醒后继续同一条回复。
        if self._has_pending_tasks():
            return "wait"
        # 没有 tool_calls、也没有待办后台任务：这才是 Run 真正收尾，进入 post-run 评审。
        return "post_run"

    # ---------------------------------------------------------------- 节点

    async def _call_model(self, state: AgentState) -> dict[str, Any]:
        if self._should_cancel():
            return {"status": STATUS_CANCELLED}

        if state["steps"] >= self.max_steps:
            return {"status": STATUS_MAX_ROUNDS, "hook_retry": False}

        steps = state["steps"] + 1
        usage = {key: state["usage"].get(key, 0) for key in USAGE_KEYS}
        injected: list[AnyMessage] = []
        if self._instruction_feed is not None:
            for item in self._instruction_feed(set(state["working_set"])):
                injected.append(HumanMessage(content=item.render()))
        if state.get("repeat_warn"):
            injected.append(HumanMessage(content=_REPEAT_WARNING))

        # 每个 Step 检查一次预算：只有历史超过 `context_tokens` 才折叠旧工具段为快照
        # （惰性压缩，预算内保留工具段原文）；已结束 Turn 的原文直接丢弃。
        # 压缩结果必须写回 state：否则 state 仍是全量历史，下一步会重复压缩。
        history = state["messages"]
        reset: list[AnyMessage] = []
        if self._journey_compactor is not None:
            try:
                compacted = self._journey_compactor(
                    list(history),
                    self._run_id,
                    self._turn_id,
                    list(state["journey_tools"]),
                )
                if _history_changed(history, compacted):
                    self._emit(
                        kind="context_compacted",
                        before=len(history),
                        after=len(compacted),
                    )
                    history = compacted
                    # `REMOVE_ALL_MESSAGES` 之后的消息即新的完整历史。
                    reset = [RemoveMessage(id=REMOVE_ALL_MESSAGES), *compacted]
            except Exception:  # noqa: BLE001 - 压缩失败不能打断主循环
                log.debug("行程树压缩失败", exc_info=True)

        # 行程树只在「非 tool_call 的 Step」注入：尾部是 ToolMessage 时不注入，
        # 避免打断 tool_call 配对，也避免总目标/结论在工具链中途诱导提前收尾。
        journey: list[AnyMessage] = []
        if self._journey_feed is not None and _journey_eligible(history):
            try:
                # 历史里已有当前 Run 的折叠快照时，Run 工具链已经可见，不再重复注入。
                journey = self._journey_feed(
                    list(state["journey_tools"]),
                    steps,
                    state["tool_calls"],
                    not has_run_snapshot(history, self._run_id),
                )
            except Exception:  # noqa: BLE001 - 行程树注入失败不能打断主循环
                log.debug("行程树注入失败", exc_info=True)
                journey = []

        # 行程树三层（turns → turn → run）必须连续：插在 history 最后一条（本轮
        # 用户输入 / 最新消息）之前，让 prompt 回到最后一条；仍只影响本次请求，
        # 不写回 state，避免历史里越积越多。
        messages: list[AnyMessage] = [
            SystemMessage(content=self.system_prompt),
            *history[:-1],
            *journey,
            *history[-1:],
            *injected,
        ]
        if self._request_sink is not None:
            try:
                # system 单独成字段，messages 里只留会话与动态注入，方便阅读。
                payload_messages = [
                    _message_payload(message)
                    for message in messages
                    if getattr(message, "type", "") != "system"
                ]
                self._request_sink(
                    {
                        "step": steps,
                        "system": self.system_prompt,
                        "messages": payload_messages,
                        "tools": self.registry.to_openai(),
                        "injected": len(injected),
                        "journey": len(journey),
                        "tokenEstimate": {
                            "system": estimate_tokens(self.system_prompt),
                            "messages": sum(
                                estimate_tokens(_text_of(message.content)) for message in messages
                            ),
                        },
                    }
                )
            except Exception:  # noqa: BLE001 - 日志失败不能影响主循环
                log.debug("写入请求快照失败", exc_info=True)
        self._emit(
            kind="llm.request",
            step=steps,
            messageCount=len(messages),
            injected=len(injected),
            journey=len(journey),
        )
        acc: AIMessageChunk | None = None
        reasoning_parts: list[str] = []

        timeout_cm = asyncio.timeout(self.step_timeout_s) if self.step_timeout_s else contextlib.nullcontext()
        try:
            async with timeout_cm:
                async for raw in self._runnable.astream(messages):
                    chunk = cast(AIMessageChunk, raw)
                    if self._should_cancel():
                        return {
                            "messages": [*reset, *injected, acc] if acc is not None else [*reset, *injected],
                            "steps": steps,
                            "status": STATUS_CANCELLED,
                            "usage": usage,
                            "hook_retry": False,
                        }
                    reasoning_piece = (getattr(chunk, "additional_kwargs", None) or {}).get(
                        "reasoning_content"
                    )
                    if reasoning_piece:
                        reasoning_parts.append(str(reasoning_piece))
                        self._emit(kind="reasoning", text=str(reasoning_piece))
                    text = _text_of(chunk.content)
                    if text:
                        self._emit(kind="delta", text=text)
                    acc = chunk if acc is None else acc + chunk
        except TimeoutError:
            message = f"本次模型调用超时（{self.step_timeout_s}s），已中断。"
            log.warning(message)
            self._emit(kind="error", message=message)
            return {
                "messages": [*reset, *injected],
                "steps": steps,
                "status": STATUS_STEP_TIMEOUT,
                "usage": usage,
                "error": message,
                "hook_retry": False,
            }
        except (ProviderError, openai.OpenAIError) as exc:
            message = describe_error(exc)
            log.warning("模型调用失败：%s", message)
            self._emit(kind="error", message=message)
            return {
                "messages": [*reset, *injected],
                "steps": steps,
                "status": STATUS_ERROR,
                "usage": usage,
                "error": message,
                "hook_retry": False,
            }

        reply = message_chunk_to_message(acc) if acc is not None else AIMessage(content="")
        reasoning_text = "".join(reasoning_parts)
        if not reasoning_text:
            reasoning_text = str(
                (getattr(reply, "additional_kwargs", None) or {}).get("reasoning_content") or ""
            )
        if reasoning_text:
            kwargs = dict(getattr(reply, "additional_kwargs", None) or {})
            if not kwargs.get("reasoning_content"):
                kwargs["reasoning_content"] = reasoning_text
                try:
                    reply.additional_kwargs = kwargs
                except Exception:  # noqa: BLE001 - 属性不可写时忽略
                    pass
        reply = _tag_message(reply, self._run_id, self._turn_id)  # type: ignore[assignment]
        self._remember(reply)
        reply_usage = usage_from_message(reply)
        _merge_usage(usage, reply_usage)
        response_event: dict[str, Any] = {
            "kind": "llm.response",
            "step": steps,
            "usage": reply_usage,
            "finishReason": (reply.response_metadata or {}).get("finish_reason") or "",
        }
        if reasoning_text:
            response_event["reasoning"] = reasoning_text
        self._emit(**response_event)

        if (reply.response_metadata or {}).get("finish_reason") == "length":
            self._emit(
                kind="notice",
                text="⚠️ 输出被模型服务端的输出上限截断（finish_reason=length），本轮结果可能不完整。",
            )

        added: list[AnyMessage] = [*reset, *injected, reply]
        status = STATUS_OK

        # 模型偶尔会在同一处反复发出完全相同的工具调用（确定性输出 + 历史重复
        # 会把它锁死）。先注入一次提醒，仍重复则直接中止，避免一路烧到 Step 上限。
        signature = _action_signature(reply)
        if signature:
            if signature == state["last_action"]:
                repeat_count = state["repeat_count"] + 1
            else:
                repeat_count = 1
        else:
            repeat_count = 0
        loop_detected = bool(signature) and repeat_count >= self.max_repeats
        if loop_detected:
            log.warning("检测到重复工具调用，已中止本次 Run（连续 %d 次）", repeat_count)
            self._emit(
                kind="notice",
                text=(
                    f"⚠️ 检测到模型连续 {repeat_count} 次重复完全相同的工具调用，"
                    "已自动中止本轮（避免死循环）。"
                ),
            )
            status = STATUS_LOOP

        if loop_detected:
            error = "检测到模型重复相同的工具调用，已中止本轮"
        else:
            error = state.get("error", "")
        return {
            "messages": added,
            "steps": steps,
            "status": status,
            "usage": usage,
            "hook_retry": False,
            "error": error,
            "last_action": signature,
            "repeat_count": repeat_count,
            "repeat_warn": (
                bool(signature)
                and not loop_detected
                and self.max_repeats > 1
                and repeat_count == self.max_repeats - 1
            ),
        }

    async def _run_post_run(self, state: AgentState) -> dict[str, Any]:
        """Run 真正结束前的评审（post-run）。

        只有模型不再调用工具、也没有待办后台任务时才会走到这里。critic 的 feedback
        会作为 `[hook:*]` 消息回灌并让 Run 回到 model 修订（受 `max_hook_feedback`
        约束）；block 则直接终止本次 Run。
        """
        if self._hooks is None:
            return {"hook_retry": False}

        last = state["messages"][-1] if state["messages"] else AIMessage(content="")
        hook_feedback = state["hook_feedback"]
        payload = {
            "event": "post-run",
            "agent": self.agent_name,
            "final": True,
            "answer": _text_of(getattr(last, "content", "")),
            "userMessage": state["user_message"],
            "paths": list(state["working_set"]),
            "writes": list(state["writes"]),
            "writeLines": state["write_lines"],
            # 与 pre-tool 一致：把完整 messages 交给 critic（含本轮答复、工具调用与真实返回）。
            "messages": messages_to_payloads(list(state["messages"])),
            "toolTrace": list(state["tool_trace"])[-8:],
            "steps": state["steps"],
            "toolCalls": state["tool_calls"],
        }
        results = await self._hooks.run("post-run", payload, touched_files=state["writes"])

        status = STATUS_OK
        for result in results:
            if result.decision == "block":
                status = STATUS_BLOCKED
                self._emit(kind="blocked", hook=result.hook, message=result.summary)
                break

        added: list[AnyMessage] = []
        hook_retry = False
        feedback = [item for item in results if item.decision == "feedback"]
        if feedback and status == STATUS_OK:
            if hook_feedback < self.max_hook_feedback:
                added.extend(_feedback_messages(feedback))
                hook_feedback += len(feedback)
                hook_retry = True
            else:
                self._emit(
                    kind="notice",
                    text="⚠️ 本 Turn 自我修正次数已达上限，剩余问题将直接呈现给用户。",
                )

        return {
            "messages": added,
            "status": status,
            "hook_retry": hook_retry,
            "hook_feedback": hook_feedback,
            "error": "hook blocked" if status == STATUS_BLOCKED else "",
        }

    def _notify_file_change(self, paths: list[str]) -> None:
        """post-tool：告诉索引器刚变过的文件（增量刷新，失败不影响主循环）。"""
        if self._file_change_feed is None:
            return
        try:
            self._file_change_feed(list(paths))
        except Exception:  # noqa: BLE001 - 索引只是辅助
            log.debug("文件变更回调失败", exc_info=True)

    async def _run_tools(self, state: AgentState) -> dict[str, Any]:
        last = state["messages"][-1]
        if not isinstance(last, AIMessage):
            return {}

        results: list[AnyMessage] = []
        feedback: list[AnyMessage] = []
        tool_calls = state["tool_calls"]
        working_set = list(state["working_set"])
        writes = list(state["writes"])
        write_lines = state["write_lines"]
        status = STATUS_OK
        executed: list[dict[str, Any]] = []
        trace = list(state["tool_trace"])
        journey_tools = list(state.get("journey_tools") or [])

        # 先把本步的调用收集齐：pre-tool hook 按整个调用批次评估（可直接读 args / goal）。
        pending: list[dict[str, Any]] = []
        for call in last.tool_calls:
            name = str(call.get("name") or "")
            if not name:
                continue
            raw_args = call.get("args")
            args = raw_args if isinstance(raw_args, dict) else {}
            pending.append(
                {
                    "name": name,
                    "args": args,
                    "id": str(call.get("id") or ""),
                    "paths": _paths_of(args),
                }
            )

        if pending and self._should_cancel():
            return {
                "messages": results + feedback,
                "journey_tools": journey_tools,
                "status": STATUS_CANCELLED,
            }

        budget = self.max_tool_calls - tool_calls
        if budget <= 0:
            status = STATUS_MAX_TOOL_CALLS
            selected: list[dict[str, Any]] = []
        else:
            selected = pending[:budget]
            if len(selected) < len(pending):
                status = STATUS_MAX_TOOL_CALLS

        for item in selected:
            self._emit(kind="tool_call", name=item["name"], args=item["args"])

        denials: list[HookResult | None] = [None] * len(selected)
        if self._hooks is not None and selected:
            payloads = [
                {
                    "event": "pre-tool",
                    "agent": self.agent_name,
                    "final": False,
                    "tool": item["name"],
                    "args": item["args"],
                    "purpose": str(item["args"].get("goal") or item["args"].get("label") or ""),
                    "paths": item["paths"],
                    "userMessage": state["user_message"],
                    "messages": messages_to_payloads(list(state["messages"])),
                    "toolTrace": list(trace[-8:]),
                    "steps": state["steps"],
                    "toolCalls": tool_calls,
                }
                for item in selected
            ]
            batch_results = await self._hooks.run_pre_tool_batch(payloads)
            denials = [_pre_tool_denial(rows) for rows in batch_results]

        for item, denial in zip(selected, denials):
            if self._should_cancel():
                return {
                    "messages": results + feedback,
                    "journey_tools": journey_tools,
                    "status": STATUS_CANCELLED,
                }
            name = item["name"]
            args = item["args"]
            call_id = item["id"]
            paths = item["paths"]

            if denial is not None:
                output = _pre_tool_denial_text(name, denial)
            else:
                for path in paths:
                    if path not in working_set:
                        working_set.append(path)
                output = await self.registry.invoke(name, args)
            ok = _tool_ok(output)
            tool_calls += 1
            lines = 0
            applied_write = name == "write_file" and _write_applied(output)
            if applied_write:
                lines = _write_lines(output)
                write_lines += lines
                for path in paths:
                    if path not in writes:
                        writes.append(path)
            if denial is None and name in ("write_file", "delete_file"):
                # post-tool：文件变过就增量刷新搜索索引（refresh 自己对比 sha，幂等）。
                self._notify_file_change(paths)
            self._emit(kind="tool_result", name=name, ok=ok, preview=output[:600])
            tool_message = _tag_message(
                ToolMessage(
                    content=output,
                    tool_call_id=call_id,
                    name=name,
                    status="success" if ok else "error",
                ),
                self._run_id,
                self._turn_id,
            )
            results.append(tool_message)
            self._remember(tool_message)
            digest = build_tool_digest(
                name,
                args,
                output,
                ok=ok,
                call_id=call_id,
                blocked=denial is not None,
                signature=call_signature(name, args),
            )
            append_digest(journey_tools, digest)
            hook_eligible = ok and not (
                name == "write_file" and not applied_write
            )
            if hook_eligible:
                executed.append(
                    {
                        "name": name,
                        "args": args,
                        "output": output,
                        "ok": ok,
                        "paths": paths,
                        "writeLines": lines,
                    }
                )
            trace.append(_trace_entry(name, args, output, ok, digest))
            trace = trace[-20:]

        for index, bad in enumerate(getattr(last, "invalid_tool_calls", None) or []):
            call_id = str(bad.get("id") or "")
            if not call_id:
                continue
            name = str(bad.get("name") or "")
            reason = str(bad.get("error") or "参数不是合法 JSON 对象")
            output = f"错误：工具参数无法解析（{reason}）。请重新给出合法的 JSON。"
            self._emit(kind="tool_result", name=name or f"invalid_{index}", ok=False, preview=output)
            bad_message = _tag_message(
                ToolMessage(content=output, tool_call_id=call_id, name=name or None, status="error"),
                self._run_id,
                self._turn_id,
            )
            results.append(bad_message)
            self._remember(bad_message)
            digest = build_tool_digest(
                name or "invalid_tool_call",
                {},
                output,
                ok=False,
                call_id=call_id,
                signature=call_signature(name, {}),
            )
            append_digest(journey_tools, digest)

        if self._hooks is not None and status == STATUS_OK:
            for item in executed:
                payload = {
                    "event": "post-tool",
                    "agent": self.agent_name,
                    "final": False,
                    "tool": item["name"],
                    "args": item["args"],
                    "result": item["output"][:4000],
                    "ok": item["ok"],
                    "paths": item["paths"],
                    "writes": writes,
                    "writeLines": item["writeLines"],
                    "steps": state["steps"],
                    "toolCalls": tool_calls,
                    "userMessage": state["user_message"],
                }
                hook_results = await self._hooks.run("post-tool", payload, touched_files=item["paths"])
                for result in hook_results:
                    if result.decision == "block":
                        status = STATUS_BLOCKED
                        self._emit(kind="blocked", hook=result.hook, message=result.summary)
                        break
                if status != STATUS_OK:
                    break
                feedback.extend(_feedback_messages(hook_results))

        return {
            "messages": results + feedback,
            "tool_calls": tool_calls,
            "working_set": working_set,
            "writes": writes,
            "write_lines": write_lines,
            "tool_trace": trace,
            "journey_tools": journey_tools,
            "status": status,
            "error": "hook blocked" if status == STATUS_BLOCKED else "",
        }

    async def _wait_tasks(self, state: AgentState) -> dict[str, Any]:
        """模型无事可做、但后台任务还活着：park 在这里等通知器。

        park 期间不消耗 Step、不产生模型调用，也不会被 `step_timeout_s` 打断
        （那个超时只包模型调用）。
        """
        if self._notifier is None or not self._conversation_id:
            return {"status": STATUS_OK}
        if self._should_cancel():
            return {"status": STATUS_CANCELLED}

        conversation_id = self._conversation_id
        waiting = self._notifier.pending(conversation_id)
        self._emit(
            kind="task_wait",
            pending=[item.to_event() for item in waiting],
            timeoutS=int(self.park_timeout_s),
        )

        park_started = time.monotonic()
        finished, outcome = await self._notifier.wait(
            conversation_id,
            timeout_s=self.park_timeout_s,
            should_cancel=self._should_cancel,
        )
        parked = time.monotonic() - park_started
        resumed_at = float(state.get("started_at") or park_started) + parked
        # 任务结果会作为 HumanMessage 回灌并进入后续 critic 的完整 messages；
        # 同时记进 tool_trace 兼容只给轨迹的旧调用方，避免 critic 把看不到的 exit code / 输出判成幻觉。
        trace = list(state.get("tool_trace") or [])
        for item in finished:
            trace.append(
                {
                    "name": "background_task",
                    "ok": item.ok,
                    "args": {"taskId": item.id, "label": item.label},
                    "result": f"{item.state} exit={item.exit_code} {item.tail or ''}".strip(),
                }
            )
        trace = trace[-20:]

        if outcome == "cancelled":
            return {"status": STATUS_CANCELLED, "started_at": resumed_at}

        if outcome == "timeout":
            leftover = self._notifier.pending_ids(conversation_id)
            if leftover and self._task_cancel is not None:
                try:
                    self._task_cancel(leftover)
                except Exception:  # noqa: BLE001 - 终止失败不该拖垮主循环
                    log.debug("请求终止后台任务失败", exc_info=True)
            self._emit(
                kind="notice",
                text=(
                    f"⏳ 等待后台任务超过 {int(self.park_timeout_s)}s，本轮先结束；"
                    "任务仍在后台运行，完成后会记进会话日志。"
                ),
            )
            if finished:
                self._emit(kind="task_wake", tasks=[item.to_event() for item in finished])
            # 超时一律结束本轮 Run，否则路由会立刻再次 park 成死循环。
            wake: list[AnyMessage] = []
            if finished:
                message = _tag_message(
                    HumanMessage(content=render_results(finished)),
                    self._run_id,
                    self._turn_id,
                )
                wake.append(message)
                self._remember(message)
            return {
                "messages": wake,
                "status": STATUS_PARK_TIMEOUT,
                "started_at": resumed_at,
                "tool_trace": trace,
            }

        self._emit(kind="task_wake", tasks=[item.to_event() for item in finished])
        wake_message = _tag_message(
            HumanMessage(content=render_results(finished)),
            self._run_id,
            self._turn_id,
        )
        self._remember(wake_message)
        return {
            "messages": [wake_message],
            "started_at": resumed_at,
            "tool_trace": trace,
        }

    # ---------------------------------------------------------------- 入口

    async def run(
        self,
        user_messages: list[dict[str, Any]],
        *,
        working_set: list[str] | None = None,
        initial_instructions: list[InstructionInjection] | None = None,
    ) -> dict[str, Any]:
        messages: list[AnyMessage] = [_to_message(item) for item in user_messages]
        for item in initial_instructions or []:
            messages.append(HumanMessage(content=item.render()))
        messages = [
            _tag_message(message, self._run_id, self._turn_id) for message in messages
        ]
        for message in messages:
            self._remember(message)

        initial: AgentState = {
            "messages": messages,
            "steps": 0,
            "tool_calls": 0,
            "status": STATUS_OK,
            "usage": {key: 0 for key in USAGE_KEYS},
            "error": "",
            "working_set": list(working_set or []),
            "writes": [],
            "write_lines": 0,
            "hook_retry": False,
            "hook_feedback": 0,
            "user_message": str(user_messages[-1].get("content") or "") if user_messages else "",
            "tool_trace": [],
            "journey_tools": [],
            "started_at": time.monotonic(),
            "last_action": "",
            "repeat_count": 0,
            "repeat_warn": False,
        }

        ceiling = self.max_steps
        final = cast(
            AgentState,
            await self._graph.ainvoke(
                initial,
                # 每个 Step 最多走 model/tools/wait 三段；park 次数据实增加节点数，
                # 所以递归上限按 3 倍给，避免「等了很多次后台任务」被递归限制打断。
                config={"recursion_limit": ceiling * 3 + 64},
            ),
        )

        status = str(final["status"])
        steps = int(final["steps"])
        tool_calls = int(final["tool_calls"])
        usage = final["usage"]
        self.last_steps = steps
        self.last_tool_calls = tool_calls
        self.last_usage = usage
        self.last_messages = list(final["messages"])
        self.last_working_set = list(final["working_set"])
        self.last_writes = list(final["writes"])
        self.last_tool_trace = list(final["tool_trace"])
        self.last_journey_tools = list(final.get("journey_tools") or [])
        last = final["messages"][-1] if final["messages"] else AIMessage(content="")

        if status == STATUS_OK and _has_tool_calls(last):
            if steps >= self.max_steps:
                status = STATUS_MAX_ROUNDS
                self._emit(kind="notice", text=f"⚠️ 已达 Step 上限（{self.max_steps}），停止继续调用工具。")
            elif tool_calls >= self.max_tool_calls:
                status = STATUS_MAX_TOOL_CALLS
                self._emit(
                    kind="notice",
                    text=f"⚠️ 已达工具调用上限（{self.max_tool_calls}），停止继续调用工具。",
                )
            else:
                status = STATUS_MAX_ROUNDS

        if status == STATUS_OK:
            content = _text_of(getattr(last, "content", ""))
            self._emit(kind="done", status=STATUS_OK, steps=steps, toolCalls=tool_calls, rounds=steps, usage=usage)
            return {"status": STATUS_OK, "content": content}

        if status in (STATUS_ERROR, STATUS_STEP_TIMEOUT):
            self._emit(kind="done", status=status, steps=steps, toolCalls=tool_calls, rounds=steps, usage=usage)
            return {"status": status, "message": final.get("error", "")}

        if status == STATUS_BLOCKED:
            self._emit(kind="done", status=STATUS_BLOCKED, steps=steps, toolCalls=tool_calls, rounds=steps, usage=usage)
            return {"status": STATUS_BLOCKED, "message": final.get("error", "hook blocked")}

        if status == STATUS_LOOP:
            self._emit(kind="done", status=STATUS_LOOP, steps=steps, toolCalls=tool_calls, rounds=steps, usage=usage)
            return {"status": STATUS_LOOP, "message": final.get("error", "检测到模型重复相同的工具调用，已中止本轮")}

        self._emit(kind="done", status=status, steps=steps, toolCalls=tool_calls, rounds=steps, usage=usage)
        return {"status": status}
