"""usage 归一化：缓存命中字段在所有来源下都能取到。"""

from __future__ import annotations

from promptbook_copilot.usage import normalize_usage, usage_from_message


class _Msg:
    def __init__(self, usage_metadata=None, response_metadata=None) -> None:
        self.usage_metadata = usage_metadata
        self.response_metadata = response_metadata or {}


def test_normalize_langchain_usage_metadata_keeps_cache_read() -> None:
    usage = normalize_usage(
        {
            "input_tokens": 120,
            "output_tokens": 20,
            "total_tokens": 140,
            "input_token_details": {"cache_read": 80},
        }
    )

    assert usage == {"prompt": 120, "completion": 20, "total": 140, "cached": 80}


def test_normalize_deepseek_raw_usage_reads_cache_hit_tokens() -> None:
    usage = normalize_usage(
        {
            "prompt_tokens": 100,
            "completion_tokens": 10,
            "total_tokens": 110,
            "prompt_cache_hit_tokens": 64,
            "prompt_cache_miss_tokens": 36,
        }
    )

    assert usage == {"prompt": 100, "completion": 10, "total": 110, "cached": 64}


def test_normalize_openai_prompt_tokens_details() -> None:
    usage = normalize_usage(
        {
            "prompt_tokens": 50,
            "completion_tokens": 5,
            "total_tokens": 55,
            "prompt_tokens_details": {"cached_tokens": 30},
        }
    )

    assert usage["cached"] == 30


def test_normalize_already_normalized_dict_is_idempotent() -> None:
    raw = {"prompt": 10, "completion": 2, "total": 12, "cached": 8}

    assert normalize_usage(raw) == raw


def test_normalize_unknown_returns_empty() -> None:
    assert normalize_usage(None) == {}
    assert normalize_usage({}) == {}
    assert normalize_usage({"foo": "bar"}) == {}


def test_usage_from_message_falls_back_to_raw_token_usage_for_cache() -> None:
    message = _Msg(
        usage_metadata={"input_tokens": 40, "output_tokens": 4, "total_tokens": 44},
        response_metadata={"token_usage": {"prompt_cache_hit_tokens": 32}},
    )

    usage = usage_from_message(message)

    assert usage["prompt"] == 40
    assert usage["cached"] == 32
