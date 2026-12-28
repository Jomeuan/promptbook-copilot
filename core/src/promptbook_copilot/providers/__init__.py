from .openai_compat import (
    ChatModelSettings,
    ProviderError,
    build_chat_model,
    describe_error,
    resolve_provider,
)

__all__ = [
    "ChatModelSettings",
    "ProviderError",
    "build_chat_model",
    "describe_error",
    "resolve_provider",
]
