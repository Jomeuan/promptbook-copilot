"""思考模式：DeepSeek / OpenAI 参数映射、reasoning_content 提取与回传。"""

from __future__ import annotations

from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

from promptbook_copilot.agent import _message_payload, _to_message
from promptbook_copilot.config import Config
from promptbook_copilot.providers.openai_compat import (
    ChatModelSettings,
    build_chat_model,
    resolve_provider,
)
from promptbook_copilot.session.storage import coerce_history


def _settings(base_url: str, model: str, **kwargs: object) -> ChatModelSettings:
    return ChatModelSettings(api_key="test", base_url=base_url, model=model, **kwargs)  # type: ignore[arg-type]


def test_resolve_provider() -> None:
    assert resolve_provider("https://api.deepseek.com", "deepseek-flash") == "deepseek"
    assert resolve_provider("https://proxy.example/v1", "deepseek-v4-pro") == "deepseek"
    assert resolve_provider("https://api.openai.com/v1", "gpt-6.3-astra") == "openai"
    assert resolve_provider("https://proxy.example/v1", "gpt-5.4") == "openai"
    assert resolve_provider("https://api.example.com/v1", "qwen3-max") == ""


def test_deepseek_thinking_enabled_uses_thinking_and_mapped_effort() -> None:
    model = build_chat_model(
        _settings(
            "https://api.deepseek.com",
            "deepseek-flash",
            temperature=0.2,
            reasoning_effort="medium",
        )
    )

    assert model.provider == "deepseek"
    assert model.extra_body == {"thinking": {"type": "enabled"}}
    # DeepSeek 官方映射：medium → high
    assert model.reasoning_effort == "high"
    # 思考模式下 temperature 不生效，直接省略。
    assert model.temperature is None


def test_deepseek_thinking_disabled_by_none_sends_explicit_toggle() -> None:
    model = build_chat_model(
        _settings(
            "https://api.deepseek.com",
            "deepseek-flash",
            temperature=0.2,
            reasoning_effort="none",
        )
    )

    assert model.extra_body == {"thinking": {"type": "disabled"}}
    assert model.reasoning_effort is None
    assert model.temperature == 0.2


def test_deepseek_default_effort_enables_thinking_without_explicit_effort() -> None:
    model = build_chat_model(
        _settings(
            "https://api.deepseek.com",
            "deepseek-flash",
            temperature=0.2,
            reasoning_effort="default",
        )
    )

    assert model.extra_body == {"thinking": {"type": "enabled"}}
    assert model.reasoning_effort is None
    assert model.temperature is None


def test_openai_thinking_enabled_uses_reasoning_effort() -> None:
    model = build_chat_model(
        _settings(
            "https://api.openai.com/v1",
            "gpt-6.3-astra",
            temperature=0.2,
            reasoning_effort="high",
        )
    )

    assert model.provider == "openai"
    assert model.extra_body is None
    assert model.reasoning_effort == "high"
    assert model.temperature is None


def test_openai_thinking_disabled_by_none_keeps_existing_params() -> None:
    model = build_chat_model(
        _settings(
            "https://api.openai.com/v1",
            "gpt-6.3-astra",
            temperature=0.2,
            reasoning_effort="none",
        )
    )

    assert model.reasoning_effort is None
    assert model.temperature == 0.2


def test_unknown_provider_is_left_untouched() -> None:
    model = build_chat_model(
        _settings(
            "https://api.example.com/v1",
            "qwen3-max",
            temperature=0.2,
            reasoning_effort="high",
        )
    )

    assert model.provider == ""
    assert model.extra_body is None
    assert model.reasoning_effort is None
    assert model.temperature == 0.2


def test_deepseek_payload_returns_reasoning_content_when_tools_present() -> None:
    model = build_chat_model(
        _settings(
            "https://api.deepseek.com",
            "deepseek-flash",
            reasoning_effort="high",
        )
    )
    messages = [
        SystemMessage(content="sys"),
        HumanMessage(content="问"),
        AIMessage(
            content="",
            additional_kwargs={"reasoning_content": "先调用工具"},
            tool_calls=[
                {"name": "read_file", "args": {"path": "a"}, "id": "call_1", "type": "tool_call"}
            ],
        ),
        ToolMessage(content="结果", tool_call_id="call_1", name="read_file"),
        AIMessage(content="答"),
    ]
    tools = [
        {
            "type": "function",
            "function": {"name": "read_file", "parameters": {"type": "object", "properties": {}}},
        }
    ]

    payload = model._get_request_payload(messages, tools=tools)
    assistants = [item for item in payload["messages"] if item["role"] == "assistant"]

    assert assistants[0]["reasoning_content"] == "先调用工具"
    # 历史消息缺少 reasoning_content 时回填空字符串占位，避免 API 400。
    assert assistants[1]["reasoning_content"] == ""

    # 不带 tools 时不需要回传。
    payload_without_tools = model._get_request_payload(messages[1:])
    assistants_without_tools = [
        item for item in payload_without_tools["messages"] if item["role"] == "assistant"
    ]
    assert "reasoning_content" not in assistants_without_tools[0]


def test_chunk_conversion_captures_reasoning_content() -> None:
    model = build_chat_model(
        _settings("https://api.deepseek.com", "deepseek-flash", reasoning_effort="high")
    )
    chunk = {
        "id": "chatcmpl-1",
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant", "content": "", "reasoning_content": "思考中"},
                "finish_reason": None,
            }
        ],
    }

    generation = model._convert_chunk_to_generation_chunk(chunk, AIMessageChunk, None)

    assert generation is not None
    assert generation.message.additional_kwargs["reasoning_content"] == "思考中"


def test_message_payload_round_trips_reasoning_content() -> None:
    message = AIMessage(content="答复", additional_kwargs={"reasoning_content": "推理"})

    payload = _message_payload(message)

    assert payload["reasoning_content"] == "推理"
    restored = _to_message(payload)
    assert restored.additional_kwargs["reasoning_content"] == "推理"


def test_coerce_history_keeps_reasoning_content() -> None:
    history = coerce_history(
        [
            {"role": "user", "content": "问"},
            {"role": "assistant", "content": "答", "reasoning_content": "推理"},
        ]
    )

    assert history[1]["reasoning_content"] == "推理"


def test_config_reads_reasoning_effort_env(monkeypatch) -> None:
    monkeypatch.setenv("PROMPTBOOK_COPILOT_REASONING_EFFORT", "HIGH")

    config = Config.from_env()

    assert config.reasoning_effort == "high"


def test_config_defaults_thinking_to_none(monkeypatch) -> None:
    monkeypatch.delenv("PROMPTBOOK_COPILOT_REASONING_EFFORT", raising=False)

    config = Config.from_env()

    assert config.reasoning_effort == "none"
