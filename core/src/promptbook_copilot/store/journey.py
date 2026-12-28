"""三层「行程树」短期记忆（Journey Tree）：Turn 根 → Run → 工具链叶子。

- 会话不做聚合：每个 Turn 是一个独立根节点，会话是一片 Turn 森林；
- 生成：Run / Turn 级都确定性（不调模型）：Turn 根节点直接记 turn id / 用户输入 / 最终回复；
- 压缩：确定性的 `compact()`，直接替换旧的 langmem 滚动摘要，不调模型；
- 溯源：`context.jsonl` + `context_recall` 工具。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any, Iterable, Mapping, Sequence

from langchain_core.messages import AnyMessage, HumanMessage, ToolMessage

from ..prompts.layers import estimate_tokens
from .events import _redact

log = logging.getLogger("promptbook_copilot.store.journey")

JOURNEY_PREFIX = "[journey:"
TURNS_PREFIX = "[journey:turns]"
TURN_PREFIX = "[journey:turn]"
RUN_PREFIX = "[journey:run]"
# 粘性注入 / hook 反馈 / 原始命令永不参与压缩。
PROTECTED_PREFIXES = ("[instruction:", "[hook:", "[origin]")

CONTEXT_CLIP_CHARS = 4000
CONTEXT_LARGE_BYTES = 64 * 1024

DEFAULT_RUN_TOKENS = 400
DEFAULT_TURN_TOKENS = 300
DEFAULT_TURNS_LIMIT = 8


# ---------------------------------------------------------------- 工具函数


def _text(content: Any) -> str:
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


def _clean(value: Any, limit: int) -> str:
    collapsed = " ".join(str(value or "").split())
    return collapsed[:limit].strip()


def _clip_chars(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _receipt(text: str) -> dict[str, Any] | None:
    stripped = text.lstrip()
    if not stripped.startswith("{"):
        return None
    try:
        payload = json.loads(stripped)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _paths_in(args: dict[str, Any]) -> list[str]:
    """从工具参数里取出路径（path 字符串 / 数组，或 files[].path）。"""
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
    return list(dict.fromkeys(found))


# ---------------------------------------------------------------- 数据模型


@dataclass(frozen=True)
class ToolDigest:
    """Run 的叶子：一次工具调用的一句话结论（不存原文，原文在 context.jsonl）。"""

    call_id: str
    tool: str
    goal: str
    conclusion: str
    status: str = "ok"  # ok | failed | blocked
    paths: tuple[str, ...] = ()
    attempts: int = 1
    ref: str = ""
    signature: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "callId": self.call_id,
            "tool": self.tool,
            "goal": self.goal,
            "conclusion": self.conclusion,
            "status": self.status,
            "paths": list(self.paths),
            "attempts": self.attempts,
            "ref": self.ref,
            "signature": self.signature,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "ToolDigest":
        return cls(
            call_id=str(raw.get("callId") or ""),
            tool=str(raw.get("tool") or ""),
            goal=str(raw.get("goal") or ""),
            conclusion=str(raw.get("conclusion") or ""),
            status=str(raw.get("status") or "ok"),
            paths=tuple(str(item) for item in raw.get("paths") or ()),
            attempts=int(raw.get("attempts") or 1),
            ref=str(raw.get("ref") or ""),
            signature=str(raw.get("signature") or ""),
        )


@dataclass(frozen=True)
class RunDigest:
    """一次 `AgentLoop.run` 的行程：成功工具链 + 失败清单。"""

    run_id: str
    turn_id: str
    goal: str
    outcome: str
    status: str
    chain: tuple[ToolDigest, ...] = ()
    failures: tuple[ToolDigest, ...] = ()
    steps: int = 0
    tool_calls: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "runId": self.run_id,
            "turnId": self.turn_id,
            "goal": self.goal,
            "outcome": self.outcome,
            "status": self.status,
            "chain": [item.to_dict() for item in self.chain],
            "failures": [item.to_dict() for item in self.failures],
            "steps": self.steps,
            "toolCalls": self.tool_calls,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "RunDigest":
        return cls(
            run_id=str(raw.get("runId") or ""),
            turn_id=str(raw.get("turnId") or ""),
            goal=str(raw.get("goal") or ""),
            outcome=str(raw.get("outcome") or ""),
            status=str(raw.get("status") or "ok"),
            chain=tuple(
                ToolDigest.from_dict(item)
                for item in raw.get("chain") or ()
                if isinstance(item, Mapping)
            ),
            failures=tuple(
                ToolDigest.from_dict(item)
                for item in raw.get("failures") or ()
                if isinstance(item, Mapping)
            ),
            steps=int(raw.get("steps") or 0),
            tool_calls=int(raw.get("toolCalls") or 0),
        )


@dataclass(frozen=True)
class TurnDigest:
    """一个 Turn 的根节点：只记 turn id / 用户输入 / 最终回复（不做模型摘要）。"""

    turn_id: str
    prompt: str = ""
    answer: str = ""
    run_ids: tuple[str, ...] = ()
    status: str = "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "turnId": self.turn_id,
            "prompt": self.prompt,
            "answer": self.answer,
            "runIds": list(self.run_ids),
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "TurnDigest":
        return cls(
            turn_id=str(raw.get("turnId") or ""),
            # 兼容旧记录：goal / conclusion 曾被模型摘要写入。
            prompt=str(raw.get("prompt") or raw.get("goal") or ""),
            answer=str(raw.get("answer") or raw.get("conclusion") or ""),
            run_ids=tuple(str(item) for item in raw.get("runIds") or ()),
            status=str(raw.get("status") or "ok"),
        )


@dataclass(frozen=True)
class JourneyForest:
    """会话级视图：只是 Turn 根节点的列表，不是节点、不做聚合摘要。"""

    turns: tuple[TurnDigest, ...] = ()
    active_turn_id: str = ""

    def recent(self, limit: int = DEFAULT_TURNS_LIMIT) -> tuple[tuple[int, TurnDigest], ...]:
        """返回 (序号, 根节点) 的最近 limit 条；序号是会话内的全局 Turn 顺序。"""
        if limit <= 0 or not self.turns:
            return ()
        start = max(0, len(self.turns) - limit)
        return tuple(
            (index + 1, turn) for index, turn in enumerate(self.turns) if index >= start
        )

    def render(self, *, limit: int = DEFAULT_TURNS_LIMIT) -> str:
        return render_turns(self.turns, limit=limit)


# ---------------------------------------------------------------- Run 级：确定性摘要


_META_ARGS = frozenset({"goal", "label"})


def call_signature(name: str, args: Any) -> str:
    """一次工具调用的签名（忽略 `goal` / `label`），用于折叠连续重试。"""
    raw = args if isinstance(args, dict) else {}
    filtered = {key: value for key, value in raw.items() if key not in _META_ARGS}
    try:
        encoded = json.dumps(filtered, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        encoded = str(filtered)
    return f"{name}:{encoded}"


def append_digest(digests: list[ToolDigest], digest: ToolDigest) -> None:
    """同签名连续调用折叠为一条：保留最新结果，`attempts` 累加。"""
    if digests and digest.signature and digests[-1].signature == digest.signature:
        previous = digests[-1]
        digests[-1] = replace(digest, attempts=previous.attempts + 1)
        return
    digests.append(digest)


def fold_digests(digests: Iterable[ToolDigest]) -> list[ToolDigest]:
    out: list[ToolDigest] = []
    for digest in digests:
        append_digest(out, digest)
    return out


def _first_line(text: str) -> str:
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if line:
            return line
    return ""


def _conclusion_of(output: str, *, ok: bool, blocked: bool) -> str:
    text = str(output or "").strip()
    receipt = _receipt(text)
    if receipt is not None:
        if receipt.get("ok") is False or receipt.get("error"):
            message = str(receipt.get("error") or receipt.get("message") or "工具回执失败")
            return _clean(message, 60)
        files = receipt.get("files")
        if isinstance(files, list) and files:
            parts: list[str] = []
            for item in files[:2]:
                if not isinstance(item, dict):
                    continue
                path = str(item.get("path") or "")
                action = str(item.get("action") or "")
                lines = item.get("lines")
                detail = f"{action} {path}".strip()
                if lines:
                    detail += f"（{lines} 行）"
                if detail:
                    parts.append(detail)
            if parts:
                text_conclusion = "；".join(parts)
                if len(files) > len(parts):
                    text_conclusion += f" 等 {len(files)} 个文件"
                return _clean(text_conclusion, 60)
        for key in ("message", "summary"):
            if receipt.get(key):
                return _clean(str(receipt[key]), 60)
    first = _first_line(text).rstrip("：:")
    if blocked:
        first = first.replace("错误：", "", 1).strip() or "权限审查未通过"
    if not first and receipt is not None:
        first = "完成" if ok else "失败"
    return _clean(first or ("完成" if ok else "失败"), 60)


def build_tool_digest(
    name: str,
    args: Any,
    output: str,
    *,
    ok: bool,
    call_id: str = "",
    blocked: bool = False,
    signature: str = "",
) -> ToolDigest:
    """把一次工具执行压成 `ToolDigest`（确定性、不调模型）。"""
    raw = args if isinstance(args, dict) else {}
    paths = _paths_in(raw)
    goal = _clean(raw.get("goal") or raw.get("label") or "", 60)
    if not goal:
        goal = _clean(f"{name} {paths[0]}" if paths else name, 60)
    status = "blocked" if blocked else ("ok" if ok else "failed")
    conclusion = _conclusion_of(output, ok=ok, blocked=blocked)
    ref = f"tool:{call_id}" if call_id else ""
    if not signature:
        signature = call_signature(name, raw)
    return ToolDigest(
        call_id=call_id,
        tool=name,
        goal=goal,
        conclusion=conclusion,
        status=status,
        paths=tuple(paths),
        attempts=1,
        ref=ref,
        signature=signature,
    )


def build_run_digest(
    *,
    run_id: str,
    turn_id: str,
    goal: str,
    outcome: str,
    status: str,
    tools: Iterable[ToolDigest],
    steps: int = 0,
    tool_calls: int = 0,
) -> RunDigest:
    """把本 Run 的工具摘要整理成 `RunDigest`：成功进 chain，失败 / 被 block 进 failures。"""
    folded = fold_digests(tools)
    chain = tuple(item for item in folded if item.status == "ok")
    failures = tuple(item for item in folded if item.status != "ok")
    return RunDigest(
        run_id=run_id,
        turn_id=turn_id,
        goal=_clean(goal, 80),
        outcome=_clean(outcome, 120),
        status=status,
        chain=chain,
        failures=failures,
        steps=steps,
        tool_calls=tool_calls,
    )


# ---------------------------------------------------------------- 渲染


def _chain_line(item: ToolDigest) -> str:
    # 行首的 id 就是 call_id（溯源时加 `tool:` 前缀即可），不再重复写 `(ref: ...)`。
    attempts = f" ×{item.attempts}" if item.attempts > 1 else ""
    ident = item.call_id or item.tool
    return f'- {ident} {item.tool} goal="{item.goal}"{attempts} → {item.conclusion}'


def render_run(run: RunDigest, *, budget: int = DEFAULT_RUN_TOKENS) -> str:
    header = f"{RUN_PREFIX} run={run.run_id} status={run.status}"
    if run.steps or run.tool_calls:
        header += f" steps={run.steps} tool_calls={run.tool_calls}"
    chain_lines = [_chain_line(item) for item in run.chain]
    failure_lines = [_chain_line(item) for item in run.failures]

    def compose(chain: list[str], failures: list[str]) -> str:
        lines = [header]
        if chain:
            lines.append("工具链:")
            lines.extend(chain)
        if failures:
            lines.append("失败（勿原样重试）:")
            lines.extend(failures)
        return "\n".join(lines)

    text = compose(chain_lines, failure_lines)
    # 预算超限：先丢旧工具链，再丢旧失败条目；goal / 最近条目优先保留。
    while estimate_tokens(text) > budget and chain_lines:
        chain_lines.pop(0)
        text = compose(chain_lines, failure_lines)
    while estimate_tokens(text) > budget and failure_lines:
        failure_lines.pop(0)
        text = compose(chain_lines, failure_lines)
    if estimate_tokens(text) > budget:
        text = _clip_chars(text, max(40, int(budget * 1.5)))
    return text


def render_turn(turn: TurnDigest, *, budget: int = DEFAULT_TURN_TOKENS) -> str:
    lines = [f"{TURN_PREFIX} turn={turn.turn_id}"]
    lines.append(f"用户输入: {_clean(turn.prompt or '（未记录）', 300)}")
    if turn.answer:
        lines.append(f"最终回复: {_clean(turn.answer, 300)}")
    if turn.status and turn.status != "ok":
        lines.append(f"状态: {turn.status}")
    return _clip_chars("\n".join(lines), max(40, int(budget * 1.5)))


def render_turns(
    turns: Sequence[TurnDigest],
    *,
    limit: int = DEFAULT_TURNS_LIMIT,
) -> str:
    """把 Turn 根节点按时间顺序排成列表（只列根节点，不聚合、不展开 Run）。

    每个 Turn 的最终回复原样完整注入（不摘要、不截断），因此不再做 token 预算裁剪。
    """
    if not turns:
        return ""
    rows: list[str] = []
    for index, turn in JourneyForest(turns=tuple(turns)).recent(limit):
        prompt = _clean(turn.prompt or "（未记录）", 60)
        answer = str(turn.answer or "（无回复）").strip()
        rows.append(
            f"#{index} turn={turn.turn_id} 用户输入: {prompt} → 最终回复: {answer} "
            f"[{turn.status or 'ok'}]"
        )
    if not rows:
        return ""
    head = [TURNS_PREFIX, "最近 Turn 根节点（旧 → 新；更早的省略，可用 context_recall 找回）："]
    return "\n".join([*head, *rows])


# ---------------------------------------------------------------- 压缩（确定性，无 LLM）


def _journal(message: AnyMessage, key: str) -> str:
    kwargs = getattr(message, "additional_kwargs", None)
    if not isinstance(kwargs, dict):
        return ""
    return str(kwargs.get(key) or "")


def has_run_snapshot(messages: Iterable[AnyMessage], run_id: str) -> bool:
    """历史里是否已有当前 Run 的折叠快照（有则不再重复注入 Run 工具链）。"""
    if not run_id:
        return False
    return any(
        _journal(message, "journey_snapshot") and _journal(message, "journey_run") == run_id
        for message in messages
    )


def _content_of(message: AnyMessage) -> str:
    return _text(getattr(message, "content", ""))


def _is_protected(message: AnyMessage) -> bool:
    return _content_of(message).lstrip().startswith(PROTECTED_PREFIXES)


def _is_journey(message: AnyMessage) -> bool:
    return _content_of(message).lstrip().startswith(JOURNEY_PREFIX)


def _has_calls(message: AnyMessage) -> bool:
    return bool(
        getattr(message, "tool_calls", None)
        or getattr(message, "invalid_tool_calls", None)
    )


def _units(messages: Sequence[AnyMessage]) -> list[list[AnyMessage]]:
    """一个 `assistant(tool_calls)` + 紧随的连续 tool 消息 = 1 个 unit，绝不拆开配对。"""
    units: list[list[AnyMessage]] = []
    index = 0
    total = len(messages)
    while index < total:
        message = messages[index]
        unit = [message]
        index += 1
        if _has_calls(message):
            while index < total and str(getattr(messages[index], "type", "")) == "tool":
                unit.append(messages[index])
                index += 1
        units.append(unit)
    return units


def _sanitize_orphans(messages: Iterable[AnyMessage]) -> list[AnyMessage]:
    """丢掉孤立 ToolMessage（对应的 tool_call 已被压缩掉）。

    `invalid_tool_calls` 同样是 assistant 声明过的 call：参数解析失败时模型
    仍会拿到一条报错 ToolMessage，必须按同一 call id 配对保留。
    """
    known: set[str] = set()
    kept: list[AnyMessage] = []
    for message in messages:
        if str(getattr(message, "type", "")) == "tool":
            call_id = str(getattr(message, "tool_call_id", "") or "")
            if call_id and call_id not in known:
                continue
            kept.append(message)
            continue
        known |= _call_ids(message)
        kept.append(message)
    return kept


def _message_tokens(message: AnyMessage) -> int:
    total = estimate_tokens(_content_of(message))
    calls = list(getattr(message, "tool_calls", None) or []) + list(
        getattr(message, "invalid_tool_calls", None) or []
    )
    if calls:
        try:
            total += estimate_tokens(json.dumps(calls, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            total += 20 * len(calls)
    return total


SNAPSHOT_HINT = "（工具段原文已折叠；需要原文用 context_recall，ref 填行首 call_id）"


def _snapshot_message(run: RunDigest, budget: int) -> HumanMessage:
    return HumanMessage(
        content=f"{render_run(run, budget=budget)}\n{SNAPSHOT_HINT}",
        additional_kwargs={
            "journey_run": run.run_id,
            "journey_turn": run.turn_id,
            "journey_snapshot": True,
        },
    )


def _trim_to_budget(
    messages: list[AnyMessage],
    keep_tokens: int,
) -> list[AnyMessage]:
    """预算兜底：从最旧的 body unit 开始整 unit 丢弃；受保护消息与最后 1 个 unit 必留。"""

    def total(units: list[list[AnyMessage]]) -> int:
        return sum(_message_tokens(message) for unit in units for message in unit)

    units = _units(messages)
    while len(units) > 1 and total(units) > keep_tokens:
        removable: int | None = None
        for index, unit in enumerate(units[:-1]):
            if any(_is_protected(item) or _is_journey(item) for item in unit):
                continue
            removable = index
            break
        if removable is None:
            break
        units.pop(removable)
    return [message for unit in units for message in unit]


def _call_ids(message: AnyMessage) -> set[str]:
    """assistant 声明的全部 call id（含参数解析失败的 invalid_tool_calls）。"""
    out: set[str] = set()
    for field in ("tool_calls", "invalid_tool_calls"):
        for call in getattr(message, field, None) or []:
            identifier = str(call.get("id") or "")
            if identifier:
                out.add(identifier)
    return out


def _is_current_tool_unit(unit: Sequence[AnyMessage], run_id: str) -> bool:
    """当前 Run 里有 `assistant(tool_calls)` 的工具段。"""
    if not run_id or not unit:
        return False
    first = unit[0]
    return _has_calls(first) and _journal(first, "journey_run") == run_id


def _folded_digests(
    current_tools: Sequence[ToolDigest],
    units: Sequence[Sequence[AnyMessage]],
    folded_indices: Sequence[int],
    kept_call_ids: set[str],
) -> list[ToolDigest]:
    """当前 Run 要被折叠掉的工具摘要：优先用已记录的摘要，缺失时从消息兜底构造。"""
    by_call = {item.call_id: item for item in current_tools if item.call_id}
    ordered: list[ToolDigest] = []
    seen: set[str] = set()
    for item in current_tools:
        if not item.call_id or item.call_id in kept_call_ids or item.call_id in seen:
            continue
        seen.add(item.call_id)
        ordered.append(item)
    for index in folded_indices:
        unit = units[index]
        first = unit[0]
        calls = {
            str(call.get("id") or ""): call
            for call in (
                list(getattr(first, "tool_calls", None) or [])
                + list(getattr(first, "invalid_tool_calls", None) or [])
            )
        }
        for message in unit[1:]:
            call_id = str(getattr(message, "tool_call_id", "") or "")
            if not call_id or call_id in seen:
                continue
            call = calls.get(call_id) or {}
            args = call.get("args") if isinstance(call.get("args"), dict) else {}
            name = str(getattr(message, "name", "") or call.get("name") or "")
            output = _content_of(message)
            ok = str(getattr(message, "status", "") or "") != "error"
            digest = by_call.get(call_id) or build_tool_digest(
                name, args, output, ok=ok, call_id=call_id
            )
            seen.add(call_id)
            ordered.append(digest)
    return ordered


def _current_snapshot(
    run_id: str, turn_id: str, digests: Sequence[ToolDigest], budget: int
) -> HumanMessage:
    run = RunDigest(
        run_id=run_id,
        turn_id=turn_id,
        goal="",
        outcome="",
        status="running",
        chain=tuple(item for item in digests if item.status == "ok"),
        failures=tuple(item for item in digests if item.status != "ok"),
        steps=0,
        tool_calls=len(digests),
    )
    return _snapshot_message(run, budget)


def compact(
    messages: Sequence[AnyMessage],
    *,
    run_id: str = "",
    turn_id: str = "",
    runs: Mapping[str, RunDigest] | None = None,
    completed_turns: Iterable[str] = (),
    keep_tokens: int = 0,
    target_tokens: int = 0,
    run_budget: int = DEFAULT_RUN_TOKENS,
    current_tools: Sequence[ToolDigest] = (),
) -> list[AnyMessage]:
    """确定性压缩（惰性：只在超过 `keep_tokens` 预算时才折叠工具段）。

    - 预算内（`keep_tokens=0` 表示不设上限）：当前 Run 的工具段原文全部保留，
      不提前做 Run 级摘要——模型能同时看到多轮工具结果（例如对照两个文件）；
    - 超出 `keep_tokens`（触发阈值）：从最旧的工具段开始折叠为 `[journey:run]` 快照，
      一直折叠直到回落 `target_tokens`（目标阈值）以下；`target_tokens <= 0` 或
      `>= keep_tokens` 时与 `keep_tokens` 相同（压到触发阈值即停）；
      尾部是 ToolMessage 时最近 1 个工具段原文必留；
    - 已结束 Run 的原文同样只在超预算时折叠为快照；已结束 Turn 的原文直接丢弃
      （`[journey:turns]` user 消息已有根节点）；
    - 压缩以「工具段」为单位，绝不拆开 `assistant(tool_calls)` 与 `tool` 的配对。
    """
    if not messages:
        return []
    runs = runs or {}
    completed = set(completed_turns)
    units = _units(list(messages))
    target = keep_tokens
    if keep_tokens > 0 and 0 < target_tokens < keep_tokens:
        target = target_tokens

    current_units = [
        index for index, unit in enumerate(units) if _is_current_tool_unit(unit, run_id)
    ]
    # 尾部是工具结果时保留最近 1 段原文，避免打断正在进行的工具链。
    keep_unit: int | None = None
    if current_units and isinstance(messages[-1], ToolMessage):
        keep_unit = current_units[-1]

    # 结构性处理：已结束 Turn 的原文直接丢弃；已结束 Run 的工具段记为折叠候选。
    dropped: set[int] = set()
    run_groups: dict[str, list[int]] = {}
    for index, unit in enumerate(units):
        first = unit[0]
        if _is_protected(first):
            continue
        unit_turn = _journal(first, "journey_turn")
        if unit_turn and unit_turn != turn_id and unit_turn in completed:
            dropped.add(index)
            continue
        unit_run = _journal(first, "journey_run")
        if (
            unit_run
            and unit_run != run_id
            and unit_run in runs
            and not _is_journey(first)
        ):
            run_groups.setdefault(unit_run, []).append(index)

    # 惰性折叠：只有超过触发阈值时才从最旧的工具段开始折叠，一直折叠到目标阈值以下。
    foldable: list[int] = []
    folded_runs: set[str] = set()
    triggered = False
    if keep_tokens > 0:
        def unit_tokens(indices: Iterable[int]) -> int:
            return sum(
                _message_tokens(message) for index in indices for message in units[index]
            )

        def current_snapshot_for(fold: Sequence[int]) -> HumanMessage | None:
            kept_ids: set[str] = set()
            for index in current_units:
                if index not in fold:
                    kept_ids |= _call_ids(units[index][0])
            items = _folded_digests(current_tools, units, fold, kept_ids)
            return _current_snapshot(run_id, turn_id, items, run_budget) if items else None

        total = sum(
            _message_tokens(message)
            for index, unit in enumerate(units)
            if index not in dropped
            for message in unit
        )
        snapshot_cost = sum(
            _message_tokens(message)
            for unit in units
            if _is_journey(unit[0])
            and _journal(unit[0], "journey_run") == run_id
            and _journal(unit[0], "journey_snapshot")
            for message in unit
        )
        triggered = total > keep_tokens
        for index in range(len(units)):
            if not triggered or total <= target:
                break
            if index in dropped or index == keep_unit:
                continue
            first = units[index][0]
            if _is_protected(first) or _is_journey(first):
                continue
            if index in current_units:
                trial = [*foldable, index]
                snap = current_snapshot_for(trial)
                new_cost = _message_tokens(snap) if snap is not None else 0
                saved = unit_tokens([index]) + snapshot_cost - new_cost
                if saved <= 0:
                    # 折叠后反而更大（小预算 + 大摘要），跳过该段。
                    continue
                foldable = trial
                snapshot_cost = new_cost
                total -= saved
                continue
            unit_run = _journal(first, "journey_run")
            if unit_run and unit_run in run_groups and unit_run not in folded_runs:
                new_cost = _message_tokens(_snapshot_message(runs[unit_run], run_budget))
                saved = unit_tokens(run_groups[unit_run]) - new_cost
                if saved <= 0:
                    continue
                folded_runs.add(unit_run)
                total -= saved
        # 折叠后仍超预算时由 `_trim_to_budget` 兜底。

    # 仍保留原文的工具段不进快照，避免同一调用既在原文里又在摘要里。
    kept_call_ids: set[str] = set()
    for index in current_units:
        if index not in foldable:
            kept_call_ids |= _call_ids(units[index][0])
    digests = _folded_digests(current_tools, units, foldable, kept_call_ids)
    snapshot = (
        _current_snapshot(run_id, turn_id, digests, run_budget) if digests else None
    )
    foldable_set = set(foldable)

    emitted: set[str] = set()
    folded: list[AnyMessage] = []
    snapshot_written = False

    def place_snapshot() -> None:
        nonlocal snapshot_written
        if snapshot is not None and not snapshot_written:
            folded.append(snapshot)
            snapshot_written = True

    for index, unit in enumerate(units):
        first = unit[0]
        if _is_protected(first):
            folded.extend(unit)
            continue
        if index in dropped:
            continue
        unit_run = _journal(first, "journey_run")
        if _is_journey(first):
            # 当前 Run 的旧快照：在原位置放上本次重新生成的新快照（不重复）；
            # 无法重建时保留旧快照，避免丢信息。
            if unit_run == run_id and _journal(first, "journey_snapshot"):
                if snapshot is not None:
                    place_snapshot()
                else:
                    folded.extend(unit)
                continue
            # 其它快照（已结束 Run 的）：保留，不重复折叠。
            folded.extend(unit)
            if unit_run:
                emitted.add(unit_run)
            continue
        if index in foldable_set:
            place_snapshot()
            continue
        if unit_run and unit_run in folded_runs:
            if unit_run in emitted:
                continue
            emitted.add(unit_run)
            folded.append(_snapshot_message(runs[unit_run], run_budget))
            continue
        folded.extend(unit)

    folded = _sanitize_orphans(folded)
    if triggered:
        folded = _trim_to_budget(folded, target)
    return folded


# ---------------------------------------------------------------- 持久化


class JourneyStore:
    """一个会话的行程树存储：`journey.jsonl`（摘要）+ `context.jsonl`（原文归档）。"""

    def __init__(self, directory: str = "", *, turns_limit: int = DEFAULT_TURNS_LIMIT) -> None:
        self.directory = directory
        self.turns_limit = max(1, turns_limit)
        self._runs: dict[str, RunDigest] = {}
        self._turns: dict[str, TurnDigest] = {}
        self._versions: dict[str, int] = {}
        self._refs: set[str] = set()
        self._seq = 0
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- 读取

    @property
    def enabled(self) -> bool:
        return bool(self.directory)

    def load(self) -> None:
        if not self.directory:
            return
        self._load_journey()
        self._load_context_refs()

    def _load_journey(self) -> None:
        path = os.path.join(self.directory, "journey.jsonl")
        if not os.path.isfile(path):
            return
        try:
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    frame = json.loads(line)
                    if not isinstance(frame, dict):
                        continue
                    self._seq = max(self._seq, int(frame.get("seq") or 0))
                    kind = str(frame.get("type") or "")
                    key = str(frame.get("runId") or frame.get("turnId") or "")
                    if kind == "run" and isinstance(frame.get("run"), dict):
                        run = RunDigest.from_dict(frame["run"])
                        self._runs[run.run_id] = run
                        key = run.run_id
                    elif kind == "turn" and isinstance(frame.get("turn"), dict):
                        turn = TurnDigest.from_dict(frame["turn"])
                        self._turns[turn.turn_id] = turn
                        key = turn.turn_id
                    else:
                        continue
                    self._versions[key] = max(
                        self._versions.get(key, 0), int(frame.get("version") or 0)
                    )
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            log.debug("读取 journey.jsonl 失败", exc_info=True)

    def _load_context_refs(self) -> None:
        path = os.path.join(self.directory, "context.jsonl")
        if not os.path.isfile(path):
            return
        try:
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(record, dict):
                        if record.get("ref"):
                            self._refs.add(str(record["ref"]))
                        self._seq = max(self._seq, int(record.get("seq") or 0))
        except (OSError, TypeError, ValueError):
            log.debug("读取 context.jsonl 失败", exc_info=True)

    # ---------------------------------------------------------------- 写入

    def _append(self, name: str, payload: dict[str, Any]) -> None:
        if not self.directory:
            return
        with self._lock:
            self._seq += 1
            frame = {"seq": self._seq, "ts": _now(), **payload}
            try:
                os.makedirs(self.directory, exist_ok=True)
                with open(os.path.join(self.directory, name), "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(frame, ensure_ascii=False) + "\n")
            except OSError:
                log.debug("写入 %s 失败", name, exc_info=True)

    def _next_version(self, key: str) -> int:
        version = self._versions.get(key, 0) + 1
        self._versions[key] = version
        return version

    def save_run(self, run: RunDigest) -> None:
        self._runs[run.run_id] = run
        self._append(
            "journey.jsonl",
            {"type": "run", "runId": run.run_id, "version": self._next_version(run.run_id), "run": run.to_dict()},
        )

    def save_turn(self, turn: TurnDigest) -> None:
        self._turns[turn.turn_id] = turn
        self._append(
            "journey.jsonl",
            {"type": "turn", "turnId": turn.turn_id, "version": self._next_version(turn.turn_id), "turn": turn.to_dict()},
        )

    # ---------------------------------------------------------------- 查询

    def run(self, run_id: str) -> RunDigest | None:
        return self._runs.get(run_id)

    def turn(self, turn_id: str) -> TurnDigest | None:
        return self._turns.get(turn_id)

    def runs_by_id(self) -> dict[str, RunDigest]:
        return dict(self._runs)

    def runs_for_turn(self, turn_id: str) -> list[RunDigest]:
        return [run for run in self._runs.values() if run.turn_id == turn_id]

    def turns(self) -> list[TurnDigest]:
        return list(self._turns.values())

    def completed_turn_ids(self) -> set[str]:
        return set(self._turns)

    def forest(self, active_turn_id: str = "") -> JourneyForest:
        return JourneyForest(turns=tuple(self._turns.values()), active_turn_id=active_turn_id)

    def render_turns(self, *, limit: int | None = None) -> str:
        return render_turns(
            self.turns(),
            limit=self.turns_limit if limit is None else limit,
        )

    # ---------------------------------------------------------------- 原文归档 / 检索

    def remember(
        self,
        *,
        ref: str,
        kind: str,
        content: str,
        tool: str = "",
        run_id: str = "",
        turn_id: str = "",
        step: int = 0,
    ) -> None:
        if not ref or ref in self._refs:
            return
        text = _redact(str(content or ""))
        if not text.strip():
            return
        truncated = False
        full_path = ""
        if len(text.encode("utf-8")) > CONTEXT_LARGE_BYTES:
            truncated = True
            full_path = self._write_blob(ref, text)
            text = text[:CONTEXT_CLIP_CHARS]
        elif len(text) > CONTEXT_CLIP_CHARS:
            truncated = True
            text = text[:CONTEXT_CLIP_CHARS]
        self._refs.add(ref)
        self._append(
            "context.jsonl",
            {
                "ref": ref,
                "kind": kind,
                "tool": tool,
                "runId": run_id,
                "turnId": turn_id,
                "step": step,
                "content": text,
                "truncated": truncated,
                "fullPath": full_path,
            },
        )

    def remember_message(self, message: Any) -> None:
        """把一条 LangChain 消息归档进 `context.jsonl`（按 tool_call_id / message id 去重）。"""
        kwargs = getattr(message, "additional_kwargs", None)
        if not isinstance(kwargs, dict):
            kwargs = {}
        run_id = str(kwargs.get("journey_run") or "")
        turn_id = str(kwargs.get("journey_turn") or "")
        role = str(getattr(message, "type", "") or "")
        text = _text(getattr(message, "content", ""))
        if role == "tool":
            call_id = str(getattr(message, "tool_call_id", "") or "")
            ref = f"tool:{call_id}" if call_id else ""
            if not ref:
                identifier = str(getattr(message, "id", "") or "") or uuid.uuid4().hex
                try:
                    message.id = identifier
                except Exception:  # noqa: BLE001 - 标记失败不影响归档
                    pass
                ref = f"msg:{identifier}"
            self.remember(
                ref=ref,
                kind="tool",
                content=text,
                tool=str(getattr(message, "name", "") or ""),
                run_id=run_id,
                turn_id=turn_id,
            )
            return
        if not text.strip():
            return
        identifier = str(getattr(message, "id", "") or "")
        if not identifier:
            identifier = uuid.uuid4().hex
            try:
                message.id = identifier
            except Exception:  # noqa: BLE001 - 标记失败不影响归档
                pass
        self.remember(
            ref=f"msg:{identifier}",
            kind=role or "message",
            content=text,
            run_id=run_id,
            turn_id=turn_id,
        )

    def _write_blob(self, ref: str, text: str) -> str:
        if not self.directory:
            return ""
        digest = hashlib.sha1(ref.encode("utf-8")).hexdigest()[:16]
        target = os.path.join(self.directory, "context", f"{digest}.txt")
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as handle:
                handle.write(text)
        except OSError:
            log.debug("写入上下文原文文件失败", exc_info=True)
            return ""
        return target

    def _read_context(self) -> list[dict[str, Any]]:
        path = os.path.join(self.directory, "context.jsonl") if self.directory else ""
        if not path or not os.path.isfile(path):
            return []
        records: list[dict[str, Any]] = []
        try:
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(record, dict):
                        records.append(record)
        except OSError:
            log.debug("读取 context.jsonl 失败", exc_info=True)
        return records

    def recall(self, *, ref: str = "", query: str = "", limit: int = 3) -> dict[str, Any]:
        """按 ref / query 找回原文。"""
        limit = max(1, min(int(limit or 3), 10))
        ref = str(ref or "").strip()
        needle = str(query or "").strip().lower()
        matches: list[dict[str, Any]] = []
        total = 0
        for record in self._read_context():
            if ref and not _ref_matches(record, ref):
                continue
            content = str(record.get("content") or "")
            if needle and needle not in content.lower():
                continue
            total += 1
            if len(matches) < limit:
                matches.append(
                    {
                        key: record.get(key)
                        for key in ("ref", "kind", "tool", "content", "truncated", "fullPath")
                    }
                )
        if not matches:
            return {
                "ok": False,
                "matches": [],
                "total": total,
                "hint": (
                    "未找到匹配的原文。ref 形态：tool:<call_id> / msg:<message_id> / "
                    f"run:<run_id> / turn:<turn_id>；会话目录：{self.directory or '（内存态）'}"
                ),
            }
        return {"ok": True, "matches": matches, "total": total, "hint": ""}


def _ref_matches(record: Mapping[str, Any], ref: str) -> bool:
    kind, sep, value = ref.partition(":")
    value = value.strip()
    if not sep:
        # 裸 id：工具链行首就是 call_id，两种前缀都试。
        stored = str(record.get("ref") or "")
        return stored == ref or stored in {f"tool:{ref}", f"msg:{ref}"}
    if kind == "turn":
        return str(record.get("turnId") or "") == value
    if kind == "run":
        return str(record.get("runId") or "") == value
    if kind == "tool":
        return str(record.get("ref") or "") == f"tool:{value}"
    if kind == "msg":
        return str(record.get("ref") or "") == f"msg:{value}"
    return str(record.get("ref") or "") == ref


__all__ = [
    "CONTEXT_CLIP_CHARS",
    "CONTEXT_LARGE_BYTES",
    "DEFAULT_RUN_TOKENS",
    "DEFAULT_TURNS_LIMIT",
    "DEFAULT_TURN_TOKENS",
    "JOURNEY_PREFIX",
    "PROTECTED_PREFIXES",
    "RUN_PREFIX",
    "TURNS_PREFIX",
    "TURN_PREFIX",
    "JourneyForest",
    "JourneyStore",
    "RunDigest",
    "ToolDigest",
    "TurnDigest",
    "append_digest",
    "build_run_digest",
    "build_tool_digest",
    "call_signature",
    "compact",
    "fold_digests",
    "has_run_snapshot",
    "render_run",
    "render_turn",
    "render_turns",
]
