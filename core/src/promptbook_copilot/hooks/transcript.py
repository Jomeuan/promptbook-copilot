"""把完整 messages 渲染成模型可读的对话上下文。

`critic`（post-run 评审）等单轮 LLM hook 使用：
把完整 messages 当数据交给模型，而不是事先压扁成摘要，
这样工具调用的参数与真实返回不会在中途被截断丢失。

前缀稳定原则（配合服务端上下文缓存）：
- 渲染结果放在 prompt 前部、按时间顺序追加新消息，不超限时已有前缀逐字节不变；
- 超限时保留**最早的若干条**（稳定前缀）+ 中间省略标记 + 最近的若干条，
  而不是从最旧端整体丢弃——否则每次请求的头部都变，前缀缓存全部失效。
"""

from __future__ import annotations

import json
import re
from typing import Any


def render_args(args: dict[str, Any], limit: int = 4000) -> str:
    try:
        text = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        text = str(args)
    if len(text) > limit:
        text = text[:limit] + "…（已截断）"
    return text


def _fence(text: str) -> str:
    body = text.rstrip()
    longest = max((len(run) for run in re.findall(r"`+", body)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{body}\n{fence}"


def render_message(index: int, item: Any, *, limit: int = 4000) -> str:
    if not isinstance(item, dict):
        return f"### [{index}] {str(item)[:limit]}"
    role = str(item.get("role") or "unknown")
    name = str(item.get("name") or "")
    header = f"### [{index}] {role}"
    if name:
        header += f" `{name}`"
    lines: list[str] = [header]
    content = str(item.get("content") or "")
    if content.strip():
        if len(content) > limit:
            content = content[:limit] + "…（已截断）"
        lines.extend(["", _fence(content)])
    calls = item.get("tool_calls")
    if isinstance(calls, list) and calls:
        lines.extend(["", "tool_calls："])
        for call in calls:
            if not isinstance(call, dict):
                continue
            call_name = str(call.get("name") or "")
            call_args = render_args(call.get("args") or {}, limit=1000)
            lines.extend(["", _fence(f"{call_name} {call_args}")])
    return "\n".join(lines)


def render_messages(messages: Any, *, total_limit: int = 30000) -> str:
    """把完整 messages 渲染成对话上下文（前缀稳定优先）。

    - 不超限：按时间顺序完整给出，追加新消息不会改动已有前缀；
    - 超限：保留最早的一段（稳定前缀）+ 中间省略标记 + 最近的一段（变化只发生在尾部）。
    """
    if not isinstance(messages, list) or not messages:
        return "（无）"
    blocks = [render_message(index, item) for index, item in enumerate(messages, start=1)]
    if sum(len(block) + 2 for block in blocks) <= total_limit:
        return "\n\n".join(blocks)

    # 60% 预算给最旧的消息（跨调用稳定、可被前缀缓存命中），40% 给最近的消息。
    head_budget = int(total_limit * 0.6)
    tail_budget = total_limit - head_budget

    head: list[str] = []
    used = 0
    for block in blocks:
        cost = len(block) + 2
        if head and used + cost > head_budget:
            break
        head.append(block)
        used += cost

    tail: list[str] = []
    used_tail = 0
    for block in reversed(blocks[len(head) :]):
        cost = len(block) + 2
        if tail and used_tail + cost > tail_budget:
            break
        tail.append(block)
        used_tail += cost
    tail.reverse()

    omitted = len(blocks) - len(head) - len(tail)
    parts = list(head)
    if omitted > 0:
        parts.append(f"（中间 {omitted} 条更早的消息因长度限制已省略，保留最早上下文与最近消息）")
    parts.extend(tail)
    return "\n\n".join(parts)


__all__ = ["render_args", "render_message", "render_messages"]
