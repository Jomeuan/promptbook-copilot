"""上下文归档检索工具：`context_recall`（按 ref / query 找回被压缩掉的原文）。"""

from __future__ import annotations

import json
from typing import Any, Callable

from .registry import ToolSpec, goal_field


def context_recall_spec(store_getter: Callable[[], Any]) -> ToolSpec:
    """构造 `context_recall` 的 ToolSpec；`store_getter` 返回当前会话的 JourneyStore。"""

    async def context_recall(args: dict) -> str:
        store = store_getter()
        if store is None:
            return json.dumps(
                {
                    "ok": False,
                    "matches": [],
                    "total": 0,
                    "hint": "当前会话未开启行程树上下文归档（PROMPTBOOK_COPILOT_JOURNEY）",
                },
                ensure_ascii=False,
            )
        ref = str(args.get("ref") or "").strip()
        query = str(args.get("query") or "").strip()
        try:
            limit = int(args.get("limit") or 3)
        except (TypeError, ValueError):
            limit = 3
        result = store.recall(ref=ref, query=query, limit=limit)
        return json.dumps(result, ensure_ascii=False)

    return ToolSpec(
        name="context_recall",
        description=(
            "按 ref 或关键词找回被压缩掉的原文（工具返回 / 历史消息）。"
            "ref 可以直接填工具链行首的 call_id，或完整形态 tool:<call_id> / "
            "msg:<message_id> / run:<run_id> / turn:<turn_id>；也可以只给 query 做子串检索。"
            "原文不存进摘要，需要细节时必须用这个工具取。"
        ),
        schema={
            "type": "object",
            "properties": {
                "ref": {
                    "type": "string",
                    "description": "要找回的原文引用（tool:/msg:/run:/turn:）；留空表示按 query 检索",
                },
                "query": {"type": "string", "description": "可选：在原文里做子串过滤"},
                "limit": {"type": "integer", "description": "最多返回条数，默认 3，最大 10"},
                "goal": goal_field(),
            },
            "required": ["goal"],
        },
        where="core",
        permission="auto",
        handler=context_recall,
        tags=["read", "search"],
        group="search",
    )


__all__ = ["context_recall_spec"]
