"""内容搜索工具：``search_files``（rg 精确搜索 + e5-small 语义模糊匹配）。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from .registry import ToolSpec, goal_field

DEFAULT_LIMIT = 8
MAX_LIMIT = 50


def search_files_spec(index: Any) -> ToolSpec:
    """``index`` 是 SearchIndex（或 None：索引未接上时给可读错误）。"""

    async def search_files(args: dict) -> str:
        if index is None:
            return json.dumps(
                {"ok": False, "error": "搜索索引未初始化", "matches": []}, ensure_ascii=False
            )
        query = str(args.get("query") or "").strip()
        if not query:
            return json.dumps(
                {"ok": False, "error": "query 不能为空", "matches": []}, ensure_ascii=False
            )
        mode = str(args.get("mode") or "auto").strip().lower()
        if mode not in ("auto", "exact", "semantic"):
            mode = "auto"
        try:
            limit = int(args.get("limit") or DEFAULT_LIMIT)
        except (TypeError, ValueError):
            limit = DEFAULT_LIMIT
        limit = max(1, min(limit, MAX_LIMIT))
        try:
            result = await asyncio.to_thread(
                index.search,
                query,
                mode=mode,
                limit=limit,
                regex=bool(args.get("regex")),
                case_sensitive=bool(args.get("case_sensitive")),
                path=(str(args.get("path") or "").strip() or None),
            )
        except Exception as exc:  # noqa: BLE001 - 工具不能把异常抛回循环
            result = {
                "ok": False,
                "error": f"search_files 失败：{type(exc).__name__}: {exc}",
                "matches": [],
            }
        return json.dumps(result, ensure_ascii=False)

    return ToolSpec(
        name="search_files",
        description=(
            "按内容搜工作区文件。默认 `mode=auto`：先精确搜索（rg，字面量），没命中再退到"
            "语义模糊匹配（e5-small 小块向量）。精确搜索不兼容 grep、不照顾 Windows；"
            "`regex=true` 把 query 当正则，`case_sensitive=true` 区分大小写。"
            "返回 `matches[]`：精确为 {path, line, text}，语义为 {path, start_line, end_line, score, text}。"
            "全工作区都搜得到（包括没打开过的文件），适合找「哪段代码里提到某个东西」。"
            "已经知道具体路径要读内容时用 read_file，不要用本工具。"
        ),
        schema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "要搜的内容：自然语言描述（走语义模糊匹配），"
                        "或字面量/正则（走 rg 精确搜索）。"
                    ),
                },
                "mode": {
                    "type": "string",
                    "enum": ["auto", "exact", "semantic"],
                    "description": (
                        "搜索方式。auto（默认）= 先精确后语义；exact = 只用 rg；"
                        "semantic = 只用 e5-small 向量模糊匹配。"
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": f"最多返回多少条，默认 {DEFAULT_LIMIT}，最大 {MAX_LIMIT}",
                },
                "regex": {
                    "type": "boolean",
                    "description": "exact 模式下把 query 当正则（默认 false = 字面量）",
                },
                "case_sensitive": {
                    "type": "boolean",
                    "description": "exact 模式下区分大小写（默认 false）",
                },
                "path": {
                    "type": "string",
                    "description": "可选：限定在某目录/文件前缀下搜索（相对工作区根）",
                },
                "goal": goal_field(),
            },
            "required": ["query", "goal"],
        },
        where="core",
        permission="auto",
        handler=search_files,
        tags=["read", "search"],
        group="search",
    )


__all__ = ["DEFAULT_LIMIT", "MAX_LIMIT", "search_files_spec"]
