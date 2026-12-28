"""LLM 接入层：OpenAI 兼容协议的 LangChain 模型工厂。

流式解析、tool_calls 合并、token usage 统计都交给 `langchain-openai`
与官方 `openai` SDK，内核不再手写 SSE。

代理注意：本机常见的 `ALL_PROXY=socks5h://…` 在未安装 socksio 时会让 httpx
直接建连失败，因此默认 `trust_env=False`，并显式采用 `HTTPS_PROXY/HTTP_PROXY`
（跳过 socks）。需要完全交给环境变量时设置 `PROMPTBOOK_COPILOT_TRUST_ENV=1`。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import openai
from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

_PROXY_ENV_NAMES = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")

# OpenAI Chat Completions 的 reasoning_effort 取值（各模型支持子集）。
_OPENAI_EFFORTS = frozenset({"minimal", "low", "medium", "high", "xhigh", "max"})
# DeepSeek 官方映射表：请求传入 effort → 实际映射 effort。
_DEEPSEEK_EFFORT_MAP = {
    "minimal": "low",
    "low": "low",
    "medium": "high",
    "high": "high",
    "xhigh": "high",
    "max": "max",
    "ultra": "max",
}


class ProviderError(RuntimeError):
    """模型侧错误（配置 / 网络 / 服务端返回）。"""


@dataclass(frozen=True)
class ChatModelSettings:
    api_key: str
    base_url: str
    model: str
    # None = 不限制输出上限，交给模型服务端默认值
    max_tokens: int | None = None
    temperature: float = 0.2
    timeout: float = 120.0
    # 思考模式（仅主模型使用）：none / 空 / off / disabled 表示关闭；
    # 其余取值开启思考，DeepSeek 发 thinking.type + reasoning_effort，OpenAI 发 reasoning_effort。
    reasoning_effort: str = "none"

    @property
    def thinking_enabled(self) -> bool:
        value = (self.reasoning_effort or "").strip().lower()
        return value not in {"", "none", "off", "disabled"}

    @property
    def is_local(self) -> bool:
        host = (urlparse(self.base_url).hostname or "").lower()
        return host in {"localhost", "::1"} or host.startswith("127.") or host.endswith(".local")


def resolve_provider(base_url: str, model: str) -> str:
    """按 base_url / 模型名识别需要特殊处理思考模式的厂商（目前仅 deepseek / openai）。"""
    host = (urlparse(base_url).hostname or "").lower()
    name = (model or "").strip().lower()
    if "deepseek" in host or name.startswith("deepseek"):
        return "deepseek"
    if (
        host == "openai.com"
        or host.endswith(".openai.com")
        or name.startswith(("gpt-", "chatgpt-", "o1", "o3", "o4"))
    ):
        return "openai"
    return ""


def _thinking_options(settings: ChatModelSettings) -> tuple[str, dict[str, Any], dict[str, Any]]:
    provider = resolve_provider(settings.base_url, settings.model)
    kwargs: dict[str, Any] = {}
    extra_body: dict[str, Any] = {}
    enabled = settings.thinking_enabled
    effort = (settings.reasoning_effort or "").strip().lower()
    if effort in {"default", "auto"}:
        effort = ""

    if provider == "deepseek":
        # 官方文档：thinking 走 extra_body；思考模式默认开启，显式关闭需发 disabled。
        extra_body = {"thinking": {"type": "enabled" if enabled else "disabled"}}
        if enabled and effort in _DEEPSEEK_EFFORT_MAP:
            kwargs["reasoning_effort"] = _DEEPSEEK_EFFORT_MAP[effort]
    elif provider == "openai":
        if enabled and effort in _OPENAI_EFFORTS:
            kwargs["reasoning_effort"] = effort
    return provider, kwargs, extra_body


class _ThinkingChatOpenAI(ChatOpenAI):
    """保留 OpenAI 兼容服务的 `reasoning_content`，并按 DeepSeek 要求回传。

    langchain-openai 的 ChatOpenAI 只按官方 OpenAI schema 解析，第三方厂商的
    `reasoning_content` 会被丢掉；这里补上流式 / 非流式提取与工具调用回传。
    """

    provider: str = ""
    thinking_enabled: bool = False

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict,
        default_chunk_class: type,
        base_generation_info: dict | None,
    ) -> Any:
        generation_chunk = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        if generation_chunk is None:
            return None
        choices = chunk.get("choices") or (chunk.get("chunk") or {}).get("choices") or []
        if choices:
            choice = choices[0]
            delta = choice.get("delta") if isinstance(choice, dict) else None
            if isinstance(delta, dict):
                reasoning = delta.get("reasoning_content")
                if reasoning is None:
                    reasoning = delta.get("reasoning")
                if reasoning:
                    message = generation_chunk.message
                    previous = message.additional_kwargs.get("reasoning_content")
                    message.additional_kwargs["reasoning_content"] = (
                        f"{previous or ''}{reasoning}"
                    )
        return generation_chunk

    def _create_chat_result(
        self,
        response: dict | openai.BaseModel,
        generation_info: dict | None = None,
    ) -> Any:
        result = super()._create_chat_result(response, generation_info)
        raw = response if isinstance(response, dict) else response.model_dump(warnings=False)
        for generation, choice in zip(result.generations, raw.get("choices") or []):
            message = (choice or {}).get("message") or {}
            reasoning = message.get("reasoning_content") or message.get("reasoning")
            if reasoning and isinstance(generation.message, AIMessage):
                generation.message.additional_kwargs["reasoning_content"] = str(reasoning)
        return result

    def _get_request_payload(
        self,
        input_: Any,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> dict:
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        # DeepSeek：携带 tools 时，历史 assistant 消息必须完整回传 reasoning_content；
        # 缺字段会返回 400。历史消息没有思考内容时回填空字符串占位。
        if self.provider != "deepseek" or not self.thinking_enabled or "tools" not in payload:
            return payload
        try:
            lc_messages = self._convert_input(input_).to_messages()
        except Exception:  # noqa: BLE001 - 回传失败不影响请求构造
            return payload
        raw_messages = payload.get("messages")
        if not isinstance(raw_messages, list) or len(raw_messages) != len(lc_messages):
            return payload
        for lc_message, raw_message in zip(lc_messages, raw_messages):
            if not isinstance(raw_message, dict) or raw_message.get("role") != "assistant":
                continue
            reasoning = ""
            if isinstance(lc_message, AIMessage):
                reasoning = str(
                    (lc_message.additional_kwargs or {}).get("reasoning_content") or ""
                )
            raw_message["reasoning_content"] = reasoning
        return payload


def _trust_env() -> bool:
    return os.environ.get("PROMPTBOOK_COPILOT_TRUST_ENV", "").strip().lower() in {"1", "true", "yes", "on"}


def _proxy_for(settings: ChatModelSettings) -> str | None:
    """本地模型直连；其余情况优先走 HTTP(S) 代理，绕开 socks。"""
    if settings.is_local or _trust_env():
        return None
    for name in _PROXY_ENV_NAMES:
        value = os.environ.get(name)
        if value:
            return value
    return None


def build_chat_model(settings: ChatModelSettings) -> ChatOpenAI:
    """构造一个开了流式与 usage 统计的聊天模型。"""
    if not settings.api_key:
        raise ProviderError("未配置 API Key，无法创建模型客户端。")

    trust_env = _trust_env()
    proxy = _proxy_for(settings)
    client_kwargs: dict[str, object] = {
        "trust_env": trust_env,
        "proxy": proxy,
        "timeout": settings.timeout,
    }

    provider, thinking_kwargs, extra_body = _thinking_options(settings)
    thinking_enabled = settings.thinking_enabled
    # 思考模式下 OpenAI / DeepSeek 都会拒绝或忽略采样温度；省略交给服务端默认。
    temperature = (
        None
        if thinking_enabled and provider in {"deepseek", "openai"}
        else settings.temperature
    )

    return _ThinkingChatOpenAI(
        model=settings.model,
        api_key=SecretStr(settings.api_key),
        base_url=settings.base_url,
        temperature=temperature,
        max_tokens=settings.max_tokens,
        timeout=settings.timeout,
        max_retries=0,
        streaming=True,
        stream_usage=True,
        provider=provider,
        thinking_enabled=thinking_enabled,
        extra_body=extra_body or None,
        **thinking_kwargs,
        # 自建客户端后不再让 langchain-openai 注入 socket transport，
        # 否则会覆盖上面的显式代理设置。
        http_socket_options=(),
        http_client=openai.DefaultHttpxClient(**client_kwargs),
        http_async_client=openai.DefaultAsyncHttpxClient(**client_kwargs),
    )


def describe_error(exc: BaseException) -> str:
    """把 SDK / 网络异常翻译成可直接展示给用户的中文短句。"""
    if isinstance(exc, ProviderError):
        return str(exc)
    if isinstance(exc, openai.APITimeoutError):
        return f"模型请求超时：{exc}"
    if isinstance(exc, openai.APIConnectionError):
        return f"无法连接模型服务：{exc}"
    if isinstance(exc, openai.APIStatusError):
        detail = (getattr(exc, "message", None) or str(exc)).strip().replace("\n", " ")
        return f"模型服务返回 HTTP {exc.status_code}：{detail[:500]}"
    if isinstance(exc, openai.OpenAIError):
        return f"模型调用失败：{exc}"
    return f"{type(exc).__name__}: {exc}"


__all__ = [
    "ChatModelSettings",
    "ProviderError",
    "build_chat_model",
    "describe_error",
    "resolve_provider",
]
