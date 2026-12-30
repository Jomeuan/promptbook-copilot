"""内容搜索：边界感知切块 + e5-small 向量 + rg 精确搜索。"""

from .chunking import Chunk, chunk_text, count_tokens
from .index import SearchIndex, default_index_dir

__all__ = ["Chunk", "SearchIndex", "chunk_text", "count_tokens", "default_index_dir"]
