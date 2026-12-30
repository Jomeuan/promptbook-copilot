"""e5-small 嵌入封装（onnxruntime + fastembed）。

fastembed 0.10 的内置注册表没有 ``intfloat/multilingual-e5-small``（只有 e5-large），
按 fastembed README 的 ``add_custom_model`` 现场注册：384 维 / MEAN pooling / L2 归一化。
模型只在第一次真正要算向量时才加载（按需）。
"""

from __future__ import annotations

import threading
from typing import Any

from .chunking import E5_MODEL

EMBED_DIM = 384
_BATCH_SIZE = 64


class EmbeddingUnavailable(RuntimeError):
    """fastembed / onnxruntime 加载失败，或模型不可用。"""


_lock = threading.Lock()
_model: Any = None
_registered = False


def _register() -> None:
    global _registered
    if _registered:
        return
    from fastembed import TextEmbedding
    from fastembed.common.model_description import ModelSource, PoolingType

    if any(item["model"] == E5_MODEL for item in TextEmbedding.list_supported_models()):
        _registered = True
        return
    TextEmbedding.add_custom_model(
        model=E5_MODEL,
        pooling=PoolingType.MEAN,
        normalization=True,
        sources=ModelSource(hf=E5_MODEL),
        dim=EMBED_DIM,
        model_file="onnx/model.onnx",
    )
    _registered = True


def get_model() -> Any:
    global _model
    with _lock:
        if _model is not None:
            return _model
        try:
            _register()
            from fastembed import TextEmbedding

            _model = TextEmbedding(model_name=E5_MODEL)
        except Exception as exc:  # 统一成可读的不可用错误
            raise EmbeddingUnavailable(
                f"模糊匹配不可用（fastembed / onnxruntime）：{type(exc).__name__}: {exc}"
            ) from exc
        return _model


class E5Embedder:
    """与 fastembed 解耦的小接口：`embed_passages(texts)` / `embed_query(text)` → ndarray。"""

    def embed_passages(self, texts: list[str]) -> Any:
        import numpy as np

        model = get_model()
        # e5 约定：passage 前加 "passage: "，query 前加 "query: "（冒号后带空格）。
        vectors = list(
            model.passage_embed([f"passage: {text}" for text in texts], batch_size=_BATCH_SIZE)
        )
        return np.asarray(vectors, dtype=np.float32)

    def embed_query(self, text: str) -> Any:
        import numpy as np

        model = get_model()
        vector = next(iter(model.query_embed([f"query: {text}"])))
        return np.asarray(vector, dtype=np.float32)


__all__ = ["EMBED_DIM", "E5Embedder", "EmbeddingUnavailable", "get_model"]
