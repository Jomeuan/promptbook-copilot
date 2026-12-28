"""把 requests.jsonl / events.jsonl 渲染成可读的 transcript.md。"""

from __future__ import annotations

import difflib
import json
import re
from typing import Any

from ..usage import normalize_usage


def _fence(text: str) -> str:
    body = text.rstrip()
    longest = max((len(run) for run in re.findall(r"`+", body)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{body}\n{fence}"


def _format_usage(usage: Any) -> str:
    """把 usage dict 渲染成一行：tokens prompt/completion + 缓存命中数与命中率。"""
    norm = normalize_usage(usage)
    if not norm:
        return ""
    prompt = norm.get("prompt", 0)
    completion = norm.get("completion", 0)
    total = norm.get("total", 0)
    cached = norm.get("cached", 0)
    parts: list[str] = []
    if prompt or completion or total:
        text = f"tokens {prompt}/{completion}"
        if total:
            text += f"（共 {total}）"
        parts.append(text)
    if prompt > 0:
        parts.append(f"缓存命中 {cached}（{round(cached * 100 / prompt)}%）")
    elif cached:
        parts.append(f"缓存命中 {cached}")
    return " · ".join(parts)


def _common_prefix_len(previous: list[Any], current: list[Any]) -> int:
    """相邻 Step 的 messages 逐项结构相等的最长公共前缀长度。"""
    limit = min(len(previous), len(current))
    index = 0
    while index < limit and previous[index] == current[index]:
        index += 1
    return index


def _message_key(message: Any) -> str:
    """把一条消息变成可哈希的稳定字符串，供 SequenceMatcher 比对。"""
    return json.dumps(message, sort_keys=True, ensure_ascii=False, default=str)


def _kernel_messages(messages: list[Any], injected: int, journey: int) -> list[Any]:
    """从实际发送的 messages 里切出内核历史。

    发送顺序是 `[*history[:-1], *journey, *history[-1:], *injected]`（system 单独成字段）：
    行程树插在 history 最后一条（本轮 prompt）之前，`injected` 在最后。
    这两类临时注入都不属于内核历史，要裁掉才能还原压缩前后的 state。
    """
    if not messages:
        return []
    core = list(messages)
    if injected > 0:
        core = core[: max(0, len(core) - injected)]
    if journey <= 0:
        return core
    if len(core) <= journey:
        return []
    # journey 块位于 history 最后一条之前：去掉 [len-1-journey, len-1) 这段。
    end = len(core) - 1
    return core[: end - journey] + core[end:]


def _render_full_message(label: str, message: Any, lines: list[str]) -> None:
    """完整渲染一条消息（全文 + tool_calls），用于压缩前后对比。"""
    if not isinstance(message, dict):
        lines.extend([f"**{label}**", "", _fence(str(message)), ""])
        return
    role = str(message.get("role") or "?")
    name = str(message.get("name") or "")
    head = f"**{label} · {role}**" + (f" `{name}`" if name else "")
    if message.get("tool_call_id"):
        head += f"（tool_call_id={message['tool_call_id']}）"
    lines.extend([head, ""])
    reasoning = str(message.get("reasoning_content") or "")
    if reasoning:
        lines.extend(["reasoning_content：", "", _fence(reasoning), ""])
    content = str(message.get("content") or "")
    if content:
        lines.extend([_fence(content), ""])
    tool_calls = message.get("tool_calls") or []
    if tool_calls:
        rendered = json.dumps(tool_calls, ensure_ascii=False, indent=2, default=str)
        lines.extend(["tool_calls：", "", _fence(rendered), ""])
    invalid_tool_calls = message.get("invalid_tool_calls") or []
    if invalid_tool_calls:
        rendered = json.dumps(invalid_tool_calls, ensure_ascii=False, indent=2, default=str)
        lines.extend(["invalid_tool_calls：", "", _fence(rendered), ""])


def _render_compaction_event(
    event: dict[str, Any],
    lines: list[str],
    previous_sent: list[Any] | None = None,
    current_sent: list[Any] | None = None,
    *,
    previous_kernel: list[Any] | None = None,
    current_kernel: list[Any] | None = None,
    injected: int = 0,
    journey: int = 0,
) -> None:
    """渲染一次 `context_compacted`：内核历史条数 + 发送构成 + 压缩前后完整消息对比。

    事件的 `before` / `after` 是内核历史条数。压缩发生在「上一 Step 已发送的历史 + 本步新增尾部」
    之上，所以还原压缩前的历史 = 上一 Step 的内核历史 + 本步新增的尾部条数。
    """
    before_count = event.get("before")
    after_count = event.get("after")
    meta: list[str] = []
    if isinstance(before_count, int) and isinstance(after_count, int):
        delta = after_count - before_count
        suffix = f"（{delta:+d}）" if delta else "（条数不变）"
        meta.append(f"内核历史 {before_count} → {after_count} 条{suffix}")
    duration = event.get("durationMs")
    if isinstance(duration, int):
        meta.append(f"{duration}ms")
    lines.extend(
        [
            "",
            f"#### 🗜 上下文压缩 · {' · '.join(meta) if meta else '已压缩'}",
            "",
        ]
    )

    current = list(current_sent or [])
    previous = list(previous_sent or [])
    if isinstance(after_count, int) and current:
        parts = [f"压缩后历史 {after_count} 条"]
        if injected:
            parts.append(f"本步注入 {injected} 条")
        if journey:
            parts.append(f"行程树 {journey} 条")
        prev_note = f"（上一 Step {len(previous)} 条）" if previous else ""
        if after_count + injected + journey == len(current):
            lines.append(f"- 本步发送 messages {len(current)} 条{prev_note} = " + " + ".join(parts))
        else:
            lines.append(f"- 本步发送 messages {len(current)} 条{prev_note}")

    if current_kernel is None:
        return
    after_list = list(current_kernel)
    if isinstance(after_count, int) and len(after_list) != after_count:
        # 记录与事件对不上（例如只保留了部分 records）：退回直接用已发送列表。
        after_list = _kernel_messages(current, injected, journey)

    before_list = previous_kernel
    if isinstance(before_count, int) and previous_kernel is not None:
        extra = before_count - len(previous_kernel)
        if 0 <= extra <= len(after_list):
            tail = after_list[len(after_list) - extra :] if extra else []
            before_list = [*previous_kernel, *tail]
            if len(before_list) != before_count:
                before_list = previous_kernel
    if before_list is None:
        return

    old_keys = [_message_key(item) for item in before_list]
    new_keys = [_message_key(item) for item in after_list]
    matcher = difflib.SequenceMatcher(a=old_keys, b=new_keys, autojunk=False)
    removed: list[tuple[int, Any]] = []
    added: list[tuple[int, Any]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        removed.extend((index + 1, before_list[index]) for index in range(i1, i2))
        added.extend((index + 1, after_list[index]) for index in range(j1, j2))

    if not removed and not added:
        lines.extend(["- 压缩前后内容一致：本次没有改写任何消息", ""])
        return

    tail_note = ""
    if isinstance(before_count, int):
        extra = before_count - len(previous_kernel or [])
        if 0 < extra <= len(after_list):
            tail_note = f"（压缩前 {before_count} 条 = 上一 Step 历史 {len(previous_kernel or [])} 条 + 本步新增 {extra} 条）"
    lines.append(
        f"- 压缩前后变化：折叠 {len(removed)} 条 → 替换 / 新增 {len(added)} 条{tail_note}"
    )
    if removed:
        lines.extend(["", f"##### 折叠 / 移除（{len(removed)} 条，压缩前原文）", ""])
        for index, message in removed:
            _render_full_message(f"原 #{index}", message, lines)
    if added:
        lines.extend(["", f"##### 替换 / 新增（{len(added)} 条，压缩后原文）", ""])
        for index, message in added:
            _render_full_message(f"新 #{index}", message, lines)
    lines.append("")


def _render_flow_event(
    event: dict[str, Any],
    lines: list[str],
    previous: list[Any] | None = None,
    current: list[Any] | None = None,
    injected: int = 0,
    journey: int = 0,
    *,
    previous_kernel: list[Any] | None = None,
    current_kernel: list[Any] | None = None,
) -> None:
    """流程中插入的事件：hook_result 或 context_compacted。"""
    if event.get("event") == "context_compacted":
        _render_compaction_event(
            event,
            lines,
            previous,
            current,
            previous_kernel=previous_kernel,
            current_kernel=current_kernel,
            injected=injected,
            journey=journey,
        )
    else:
        _render_hook_event(event, lines)


def _render_hook_event(event: dict[str, Any], lines: list[str]) -> None:
    """把一个 hook_result 渲染成与工具同级的可读小节（hook_call 不落进 transcript，避免过占篇幅）。"""
    hook = str(event.get("hook") or "hook")
    kind = str(event.get("event") or "")
    meta: list[str] = [kind]
    hook_event = str(event.get("hookEvent") or "")
    if hook_event:
        meta.append(f"{hook_event}")
    decision = str(event.get("decision") or "")
    if decision:
        meta.append(decision)
    if event.get("skipped"):
        meta.append("skipped")
    details = event.get("meta") or {}
    if isinstance(details, dict) and details.get("model"):
        meta.append(f"model `{details['model']}`")
    duration = event.get("durationMs")
    if isinstance(duration, int):
        meta.append(f"{duration}ms")
    triggers = event.get("triggers")
    if isinstance(triggers, list) and triggers:
        meta.append("triggers " + " / ".join(str(item) for item in triggers))

    lines.extend(["", f"#### 🪝 {hook} · 结果", "", " · ".join(item for item in meta if item), ""])

    summary = str(event.get("summary") or "")
    if summary:
        lines.extend([summary, ""])
    findings = event.get("findings") or []
    if isinstance(findings, list) and findings:
        lines.extend(["findings：", ""])
        for item in findings[:10]:
            if isinstance(item, dict):
                location = ":".join(
                    str(item[key]) for key in ("file", "line") if item.get(key) not in (None, "")
                )
                rule = str(item.get("rule") or "")
                text = str(item.get("text") or item.get("message") or "")
                lines.append("- " + " · ".join(part for part in (location, rule, text) if part))
            else:
                lines.append(f"- {item}")
        lines.append("")
    fix_hint = str(event.get("fixHint") or "")
    if fix_hint:
        lines.extend([f"fixHint：{fix_hint}", ""])
    rendered_usage = _format_usage(details.get("usage") if isinstance(details, dict) else None)
    if rendered_usage:
        lines.extend([f"usage：{rendered_usage}", ""])


def _render_assembly_snapshot(record: dict[str, Any], lines: list[str]) -> None:
    """渲染一个 `plan` 记录：这个 Turn 开始装配时用到的 layers 与注入。"""
    layers = record.get("layers") or []
    lines.extend(["### 装配快照（Turn 开始）", ""])
    if layers:
        rendered = " · ".join(
            f"{item.get('key')} {item.get('tokens')}tok"
            for item in layers
            if isinstance(item, dict)
        )
        lines.append(f"- layers：{rendered}")
    injections = record.get("injections") or []
    if injections:
        for item in injections:
            if isinstance(item, dict):
                lines.append(f"- 注入 `{item.get('key')}`：{item.get('reason')}")
    else:
        lines.append("- 注入：无（本 Turn 没有命中任何 instruction）")
    lines.append("")


def render_transcript(
    records: list[dict[str, Any]],
    paths: dict[str, Any],
    events: list[dict[str, Any]] | None = None,
    full: bool = False,
) -> str:
    flow_events = [
        event
        for event in (events or [])
        if isinstance(event, dict)
        and event.get("event") in {"hook_result", "context_compacted"}
    ]
    flow_events.sort(key=lambda item: int(item.get("seq") or 0))
    hook_events = [event for event in flow_events if event.get("event") == "hook_result"]
    compact_events = [
        event for event in flow_events if event.get("event") == "context_compacted"
    ]
    by_run: dict[str, list[dict[str, Any]]] = {}
    for event in flow_events:
        by_run.setdefault(str(event.get("runId") or ""), []).append(event)

    lines: list[str] = [
        "# 交互明细（发给模型的完整内容）",
        "",
        f"- 会话：`{paths.get('conversationId', '')}`",
        f"- 目录：`{paths.get('directory', '')}`",
        f"- 记录：{len(records)} 条（每次模型调用一条；`plan` / `answer` 记录见装配快照与最终答复）",
        f"- hook 结果：{len(hook_events)} 条（`hook_result`，按 seq 插在流程里；入参见 `events.jsonl` 的 `hook_call`）",
        f"- 上下文压缩：{len(compact_events)} 次（`context_compacted`，按 seq 插在流程里；条数为内核历史，并列出压缩前后变化的消息原文）",
        "",
        "> 工具不写在 system 里：随请求的 `tools[]` schema（function calling）下发，本文件只列名字，",
        "> 完整 JSON 在 `requests.jsonl` 对应记录的 `tools` 字段。messages 按发送顺序排列，`system` 单独列出。",
        "> hook 调用（`hook_call`）不再渲染进本文件，结果来自 `events.jsonl`。",
        "",
    ]

    # requests.jsonl 只有 runId；Turn 归属靠 events.jsonl 的 turn.start（带 runId + turnId）反查。
    run_to_turn: dict[str, str] = {}
    for event in events or []:
        if not isinstance(event, dict):
            continue
        event_run = str(event.get("runId") or "")
        event_turn = str(event.get("turnId") or "")
        if event_run and event_turn:
            run_to_turn.setdefault(event_run, event_turn)

    def turn_of(record: dict[str, Any]) -> str:
        run_id = str(record.get("runId") or "")
        turn_id = str(record.get("turnId") or "")
        return turn_id or run_to_turn.get(run_id, "") or run_id

    # 一个 Turn 可能续跑多个 Run（resume / steering / 后台任务），只有多 Run 才单独分节。
    turn_runs: dict[str, set[str]] = {}
    for record in records:
        turn_runs.setdefault(turn_of(record), set()).add(str(record.get("runId") or ""))

    current_turn = ""
    current_run = ""
    prev_messages: list[Any] = []
    prev_kernel: list[Any] = []
    prev_system = ""
    pending: list[dict[str, Any]] = []
    for record in records:
        run_id = str(record.get("runId") or "")
        turn_id = turn_of(record)
        if turn_id != current_turn:
            # 上一个 Turn 里排在最后一条记录之后的事件先补齐。
            for event in pending:
                _render_flow_event(event, lines, previous_kernel=prev_kernel or None)
            pending = []
            current_turn = turn_id
            current_run = ""
            prev_messages = []
            prev_kernel = []
            lines.extend(["", f"## Turn `{turn_id}`", ""])
        if run_id != current_run:
            # 同一个 Turn 里换 Run 时，先把上一个 Run 余下的事件补齐。
            for event in pending:
                _render_flow_event(event, lines, previous_kernel=prev_kernel or None)
            current_run = run_id
            pending = list(by_run.get(run_id, []))
            if len(turn_runs.get(turn_id, set())) > 1:
                lines.extend(["", f"### Run `{run_id}`", ""])

        seq = int(record.get("seq") or 0)
        record_messages = record.get("messages") or []
        injected_count = int(record.get("injected") or 0)
        journey_count = int(record.get("journey") or 0)
        kernel_messages = _kernel_messages(record_messages, injected_count, journey_count)
        compacted_here = False
        while pending and int(pending[0].get("seq") or 0) < seq:
            event = pending.pop(0)
            if event.get("event") == "context_compacted":
                compacted_here = True
            _render_flow_event(
                event,
                lines,
                prev_messages,
                record_messages,
                injected_count,
                journey_count,
                previous_kernel=prev_kernel or None,
                current_kernel=kernel_messages,
            )
        step = record.get("step", 0)
        phase = str(record.get("phase") or "request")
        if phase == "plan":
            _render_assembly_snapshot(record, lines)
            continue
        if phase == "answer":
            lines.extend(
                [
                    "### 最终答复",
                    "",
                    f"steps {record.get('steps', 0)} · tool calls {record.get('toolCalls', 0)}",
                    "",
                ]
            )
            reasoning = str(record.get("reasoning") or "").strip()
            if reasoning:
                lines.extend(["#### 思考过程（reasoning_content）", "", _fence(reasoning), ""])
            lines.extend([_fence(str(record.get("content") or "")), ""])
            continue

        estimate = record.get("tokenEstimate") or {}
        meta = [f"model `{record.get('model', '')}`"]
        if estimate.get("system"):
            meta.append(f"system ≈{estimate['system']} tok")
        if estimate.get("messages"):
            meta.append(f"messages ≈{estimate['messages']} tok")
        if record.get("injected"):
            meta.append(f"本步注入 {record['injected']} 条 instruction")
        system_text = str(record.get("system") or "")
        lines.extend([f"### Step {step}", "", " · ".join(meta), ""])
        if not full and system_text and system_text == prev_system:
            # system 与上一 Step 完全相同（常见于同一 Run 内的后续 Step）时不再重复全文。
            lines.append("#### system（与上一步相同）")
        else:
            lines.extend(["#### system", "", _fence(system_text)])

        tools = record.get("tools") or []
        names = [
            str((tool.get("function") or {}).get("name") or "")
            for tool in tools
            if isinstance(tool, dict)
        ]
        if names:
            lines.extend(
                [
                    "",
                    f"#### tools[]（function calling schema，{len(names)} 个，仅列名）",
                    "",
                    "、".join(f"`{name}`" for name in names if name),
                    "",
                    "这些是随请求的 `tools` 参数发送的 function calling schema；system 里不含工具说明。",
                    "完整 JSON（description / parameters）见 `requests.jsonl` 对应记录的 `tools` 字段。",
                ]
            )

        messages = record_messages
        prefix = (
            _common_prefix_len(prev_messages, messages)
            if prev_messages and not full and not compacted_here
            else 0
        )
        if compacted_here and prev_messages:
            shown = messages
            prefix = 0
            lines.extend(
                [
                    "",
                    f"#### messages（{len(messages)} 条；上下文已压缩，下列为压缩后的完整上下文）",
                    "",
                ]
            )
        elif prefix and prefix < len(messages) and len(messages) >= len(prev_messages):
            shown = messages[prefix:]
            lines.extend(
                [
                    "",
                    f"#### messages（+{len(shown)} 条，共 {len(messages)} 条；前 {prefix} 条与上一 Step 相同）",
                    "",
                ]
            )
        elif prefix and prefix == len(messages) == len(prev_messages):
            shown = []
            lines.extend(["", f"#### messages（无新增；共 {len(messages)} 条，与上一 Step 相同）", ""])
        else:
            shown = messages
            lines.extend(["", f"#### messages（{len(messages)} 条）", ""])
            prefix = 0
        for index, message in enumerate(shown, prefix + 1):
            if not isinstance(message, dict):
                continue
            role = str(message.get("role") or "?")
            name = str(message.get("name") or "")
            label = f"{index}. **{role}**" + (f" `{name}`" if name else "")
            if message.get("tool_call_id"):
                label += f"（tool_call_id={message['tool_call_id']}）"
            lines.extend([label, ""])
            reasoning = str(message.get("reasoning_content") or "")
            if reasoning:
                lines.extend(["reasoning_content：", "", _fence(reasoning), ""])
            content = str(message.get("content") or "")
            if content:
                lines.extend([_fence(content), ""])
            tool_calls = message.get("tool_calls") or []
            if tool_calls:
                rendered = json.dumps(tool_calls, ensure_ascii=False, indent=2)
                lines.extend(["tool_calls：", "", _fence(rendered), ""])
            invalid_tool_calls = message.get("invalid_tool_calls") or []
            if invalid_tool_calls:
                rendered = json.dumps(invalid_tool_calls, ensure_ascii=False, indent=2)
                lines.extend(["invalid_tool_calls：", "", _fence(rendered), ""])
        prev_messages = messages
        prev_kernel = kernel_messages
        prev_system = system_text

    # 最后一个 Run 里排在末尾记录之后的事件（例如没写 answer 记录、末尾发生压缩时）。
    for event in pending:
        _render_flow_event(event, lines, prev_messages, None, previous_kernel=prev_kernel or None)

    return "\n".join(lines).rstrip() + "\n"


__all__ = ["render_transcript"]
