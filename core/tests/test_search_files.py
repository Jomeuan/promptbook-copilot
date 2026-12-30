"""search_files：边界感知切块 + rg 精确搜索 + 语义模糊匹配。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from promptbook_copilot.tools import build_registry
from promptbook_copilot.tools.search import SearchIndex, chunk_text
from promptbook_copilot.workspace import Workspace


class _FakeEmbedder:
    """确定性 2 维向量：苹果 = 第 1 维，其它 = 第 2 维。"""

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0] if "苹果" in text else [0.0, 1.0] for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0] if "苹果" in text else [0.0, 1.0]


def test_chunk_text_splits_on_markdown_structure() -> None:
    text = "# 标题\n\n第一段。\n\n## 小节\n\n第二段。\n"
    chunks = chunk_text(text, "notes.md")

    assert chunks
    assert any("# 标题" in chunk.text for chunk in chunks)
    assert any("## 小节" in chunk.text for chunk in chunks)
    for chunk in chunks:
        assert chunk.start_line <= chunk.end_line
        assert chunk.text.strip()


def test_search_index_exact_and_incremental_refresh(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("needle = 1\n", encoding="utf-8")
    (tmp_path / "b.md").write_text("# 文档\n\n别的内容\n", encoding="utf-8")
    index = SearchIndex(Workspace(str(tmp_path)))
    index.refresh()
    assert (tmp_path / ".agents" / ".search-index" / "manifest.json").is_file()

    result = index.search_exact("needle")
    assert result["ok"] is True
    assert result["matches"][0]["path"] == "a.py"
    assert result["matches"][0]["line"] == 1

    (tmp_path / "a.py").write_text("needle = 2\nsecond = 3\n", encoding="utf-8")
    index.refresh(["a.py"])
    assert index.search_exact("second")["matches"][0]["path"] == "a.py"


def test_search_semantic_uses_embedder(tmp_path: Path) -> None:
    (tmp_path / "fruit.md").write_text("苹果派很好吃。\n", encoding="utf-8")
    (tmp_path / "car.md").write_text("汽车发动机很响。\n", encoding="utf-8")
    index = SearchIndex(Workspace(str(tmp_path)), embedder=_FakeEmbedder())
    index.refresh()

    result = index.search_semantic("苹果", limit=1)
    assert result["ok"] is True
    assert result["matches"][0]["path"] == "fruit.md"


async def test_search_files_tool_returns_json(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("needle\n", encoding="utf-8")
    index = SearchIndex(Workspace(str(tmp_path)))
    index.refresh()
    registry = build_registry(Workspace(str(tmp_path)), object(), search_index=index)  # type: ignore[arg-type]

    assert "search_files" in registry.names()
    output = await registry.invoke("search_files", {"query": "needle", "goal": "找 needle"})
    payload = json.loads(output)
    assert payload["ok"] is True
    assert payload["matches"][0]["path"] == "a.txt"


def test_rg_subprocess_never_reads_stdin(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "a.txt").write_text("needle\n", encoding="utf-8")
    calls: list[object] = []
    real_run = subprocess.run

    def spy(*args, **kwargs):
        calls.append(kwargs.get("stdin"))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    index = SearchIndex(Workspace(str(tmp_path)))
    index.refresh()
    assert index.search_exact("needle")["ok"] is True
    assert calls
    assert all(value is subprocess.DEVNULL for value in calls)
