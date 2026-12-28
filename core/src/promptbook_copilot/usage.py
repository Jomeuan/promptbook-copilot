"""模型调用 usage 归一化：prompt / completion / total / cached（缓存命中）。

统一承接三种来源：
- LangChain `usage_metadata`（OpenAI 风格，缓存命中在 `input_token_details.cache_read`）；
- DeepSeek / OpenAI 原始 usage（`prompt_cache_hit_tokens` / `prompt_tokens_details.cached_tokens`）；
- 已归一化的 dict（`prompt` / `completion` / `total` / `cached`）。

主循环、critic 等模型调用的 usage 都走这里，事件、交互明细与 UI 才能用同一种字段展示成本。
"""

from __future__ import annotations

from typing import Any

USAGE_KEYS = ("prompt", "completion", "total", "cached")


def _to_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def _cached_from(usage: dict[str, Any]) -> int:
    details = usage.get("input_token_details")
    if isinstance(details, dict):
        for key, value in details.items():
            name = str(key)
            # `cache_read` / `priority_cache_read` / `flex_cache_read`
            if name == "cache_read" or name.endswith("_cache_read"):
                amount = _to_int(value)
                if amount:
                    return amount
    prompt_details = usage.get("prompt_tokens_details")
    if isinstance(prompt_details, dict):
        amount = _to_int(prompt_details.get("cached_tokens"))
        if amount:
            return amount
    return _to_int(usage.get("prompt_cache_hit_tokens"))


def normalize_usage(usage: Any) -> dict[str, int]:
    """归一化为 `{prompt, completion, total, cached}`；无法识别时返回空字典。"""
    if not isinstance(usage, dict) or not usage:
        return {}
    if any(key in usage for key in ("prompt", "completion", "cached")):
        prompt = _to_int(usage.get("prompt"))
        completion = _to_int(usage.get("completion"))
        cached = _to_int(usage.get("cached"))
        total = _to_int(usage.get("total")) or prompt + completion
        if not (prompt or completion or total or cached):
            return {}
        return {"prompt": prompt, "completion": completion, "total": total, "cached": cached}

    prompt = _to_int(
        usage.get("input_tokens") if "input_tokens" in usage else usage.get("prompt_tokens")
    )
    completion = _to_int(
        usage.get("output_tokens") if "output_tokens" in usage else usage.get("completion_tokens")
    )
    total = _to_int(usage.get("total_tokens")) or prompt + completion
    cached = _cached_from(usage)
    if not (prompt or completion or total or cached):
        return {}
    return {"prompt": prompt, "completion": completion, "total": total, "cached": cached}


def usage_from_message(message: Any) -> dict[str, int]:
    """从 LangChain 消息取归一化 usage；`usage_metadata` 缺缓存字段时回退原始 `token_usage`。"""
    usage = normalize_usage(getattr(message, "usage_metadata", None))
    response_metadata = getattr(message, "response_metadata", None)
    raw_usage = (
        response_metadata.get("token_usage") if isinstance(response_metadata, dict) else None
    )
    if not usage:
        return normalize_usage(raw_usage)
    if not usage.get("cached"):
        cached = normalize_usage(raw_usage).get("cached", 0)
        if cached:
            usage["cached"] = cached
    return usage


def add_usage(total: dict[str, int], usage: Any) -> None:
    """把 `usage` 累加进 `total`（缺省键按 0 补齐）。"""
    for key, value in normalize_usage(usage).items():
        total[key] = int(total.get(key, 0)) + int(value)


__all__ = [
    "USAGE_KEYS",
    "add_usage",
    "normalize_usage",
    "usage_from_message",
]
