"""工作区内容搜索索引：边界感知切块 + e5-small 向量 + rg 精确搜索。

落盘目录（默认 ``<workspace>/.agents/.search-index/``，已被 .gitignore 忽略）：

- ``manifest.json``      ``{version, files: {path: {size, mtimeNs, sha}}}``
- ``chunks.jsonl``       每行 ``{path, start_line, end_line, text}``
- ``vector_hashes.json`` 与 chunks.jsonl 对齐的 text sha1
- ``vectors.npy``        与 chunks.jsonl 对齐的 float32 向量

索引是「按需增量」的：``refresh()`` 只重新切变了的文件（对比 sha）；
向量到 ``search_semantic`` 真要用时才补（``_ensure_vectors``）。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
from typing import Any

from ...workspace import Workspace
from .chunking import INDEX_EXTENSIONS, chunk_text

INDEX_VERSION = 1
DEFAULT_INDEX_PARTS = (".agents", ".search-index")

# 与 readme 搜索索引的语料口径一致：隐文件也要，但这些重目录不要。
_RG_GLOBS = (
    "!.git/**",
    "!node_modules/**",
    "!.venv/**",
    "!core/.venv/**",
    "!out/**",
    "!*.vsix",
    "!.agents/logs/**",
    "!.agents/.search-index/**",
    "!.promptbook-copilot/**",
)

_SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "out",
    "__pycache__",
    ".promptbook-copilot",
    ".search-index",
}


def default_index_dir(workspace_root: str) -> str:
    return os.path.join(workspace_root, *DEFAULT_INDEX_PARTS)


def _walk_files(root: str) -> list[str]:
    names: list[str] = []
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for name in files:
            full = os.path.join(base, name)
            names.append(os.path.relpath(full, root).replace(os.sep, "/"))
    return names


def _list_source_files(root: str) -> list[str]:
    """枚举要入索引的源文件（与 bench 口径一致：rg --files --hidden + 扩展过滤）。"""
    command = ["rg", "--files", "--hidden"]
    for pattern in _RG_GLOBS:
        command.extend(["-g", pattern])
    try:
        proc = subprocess.run(
            command,
            cwd=root,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            # 内核进程的 stdin 是管道：不给 path 时 rg 会去读 stdin，卡满 60s 超时。
            stdin=subprocess.DEVNULL,
        )
        names = proc.stdout.splitlines() if proc.returncode in (0, 1) else []
    except (OSError, subprocess.TimeoutExpired):
        names = []
    if not names:
        names = _walk_files(root)
    found = []
    for name in names:
        rel = name.strip().replace("\\", "/")
        if not rel:
            continue
        if os.path.splitext(rel)[1].lower() in INDEX_EXTENSIONS:
            found.append(rel)
    return sorted(set(found))


def _write_text(path: str, text: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(tmp, path)


class SearchIndex:
    """工作区内容搜索索引（一个工作区一份）。"""

    def __init__(
        self,
        workspace: Workspace,
        index_dir: str | None = None,
        *,
        embedder: Any = None,
    ) -> None:
        self.workspace = workspace
        self.root = workspace.root
        self.index_dir = index_dir or default_index_dir(self.root)
        self._embedder = embedder
        self._lock = threading.RLock()
        self._loaded = False
        self._manifest: dict[str, dict[str, Any]] = {}
        self._chunks: dict[str, list[dict[str, Any]]] = {}
        self._vector_hashes: list[str] = []
        self._vectors: Any = None
        self._vectors_loaded = False

    # ------------------------------------------------------------ 落盘

    @property
    def _manifest_path(self) -> str:
        return os.path.join(self.index_dir, "manifest.json")

    @property
    def _chunks_path(self) -> str:
        return os.path.join(self.index_dir, "chunks.jsonl")

    @property
    def _hashes_path(self) -> str:
        return os.path.join(self.index_dir, "vector_hashes.json")

    @property
    def _vectors_path(self) -> str:
        return os.path.join(self.index_dir, "vectors.npy")

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not os.path.isfile(self._manifest_path) or not os.path.isfile(self._chunks_path):
            return
        try:
            with open(self._manifest_path, encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict) or data.get("version") != INDEX_VERSION:
                return
            files = data.get("files")
            if isinstance(files, dict):
                self._manifest = dict(files)
            with open(self._chunks_path, encoding="utf-8") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    record = json.loads(line)
                    path = str(record.get("path") or "")
                    if not path:
                        continue
                    self._chunks.setdefault(path, []).append(
                        {
                            "start_line": int(record.get("start_line") or 0),
                            "end_line": int(record.get("end_line") or 0),
                            "text": str(record.get("text") or ""),
                        }
                    )
        except (OSError, ValueError):
            self._manifest = {}
            self._chunks = {}

    def _save_manifest(self) -> None:
        os.makedirs(self.index_dir, exist_ok=True)
        payload = {"version": INDEX_VERSION, "files": self._manifest}
        _write_text(self._manifest_path, json.dumps(payload, ensure_ascii=False))

    def _save_chunks(self) -> None:
        os.makedirs(self.index_dir, exist_ok=True)
        lines: list[str] = []
        for path in sorted(self._chunks):
            for record in self._chunks[path]:
                lines.append(
                    json.dumps(
                        {
                            "path": path,
                            "start_line": record["start_line"],
                            "end_line": record["end_line"],
                            "text": record["text"],
                        },
                        ensure_ascii=False,
                    )
                )
        _write_text(self._chunks_path, "\n".join(lines) + ("\n" if lines else ""))

    # ------------------------------------------------------------ 增量刷新

    def _normalize(self, raw: Any) -> str:
        text = str(raw or "").strip().replace("\\", "/")
        if not text:
            return ""
        if os.path.isabs(text):
            try:
                text = os.path.relpath(text, self.root).replace("\\", "/")
            except ValueError:
                return ""
        while text.startswith("./"):
            text = text[2:]
        if text.startswith("../") or text == "..":
            return ""
        return text

    def _drop(self, path: str) -> bool:
        existed = path in self._chunks or path in self._manifest
        self._chunks.pop(path, None)
        self._manifest.pop(path, None)
        return existed

    def _reindex(self, path: str) -> bool:
        """一个文件变了就重切。返回是否真的变了（sha 变化）。"""
        absolute = os.path.join(self.root, path)
        try:
            with open(absolute, "rb") as handle:
                data = handle.read()
            stat = os.stat(absolute)
        except OSError:
            return self._drop(path)
        sha = hashlib.sha1(data).hexdigest()
        entry = self._manifest.get(path)
        if entry and entry.get("sha") == sha and path in self._chunks:
            entry["size"] = stat.st_size
            entry["mtimeNs"] = stat.st_mtime_ns
            return False
        text = data.decode("utf-8", "replace")
        pieces = chunk_text(text, path)
        self._chunks[path] = [
            {"start_line": c.start_line, "end_line": c.end_line, "text": c.text}
            for c in pieces
        ]
        self._manifest[path] = {
            "size": stat.st_size,
            "mtimeNs": stat.st_mtime_ns,
            "sha": sha,
        }
        return True

    def refresh(self, paths: list[str] | None = None) -> dict[str, Any]:
        """按需增量补索引：``paths`` 为空 = 全量扫变更；否则只看这几条。"""
        with self._lock:
            self._load()
            changed: list[str] = []
            removed: list[str] = []
            if paths is None:
                current = set(_list_source_files(self.root))
                for path in list(self._manifest):
                    if path not in current and self._drop(path):
                        removed.append(path)
                for path in sorted(current):
                    if self._reindex(path):
                        changed.append(path)
            else:
                for raw in paths:
                    path = self._normalize(raw)
                    if not path:
                        continue
                    if os.path.isfile(os.path.join(self.root, path)):
                        if self._reindex(path):
                            changed.append(path)
                    elif self._drop(path):
                        removed.append(path)
            if changed or removed:
                self._save_manifest()
                self._save_chunks()
                self._vectors_loaded = False
                self._vectors = None
                self._vector_hashes = []
            return {
                "ok": True,
                "changed": len(changed) + len(removed),
                "files": len(self._manifest),
                "chunks": self.chunk_count,
            }

    @property
    def chunk_count(self) -> int:
        return sum(len(items) for items in self._chunks.values())

    def stats(self) -> dict[str, Any]:
        with self._lock:
            self._load()
            return {"files": len(self._manifest), "chunks": self.chunk_count}

    # ------------------------------------------------------------ 向量

    def _ordered_records(self) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for path in sorted(self._chunks):
            for record in self._chunks[path]:
                records.append({"path": path, **record})
        return records

    def _load_vectors(self) -> None:
        if self._vectors_loaded:
            return
        self._vectors_loaded = True
        try:
            import numpy as np

            with open(self._hashes_path, encoding="utf-8") as handle:
                self._vector_hashes = list(json.load(handle))
            self._vectors = np.load(self._vectors_path, allow_pickle=False)
        except Exception:  # noqa: BLE001 - 没有向量文件就重算
            self._vector_hashes = []
            self._vectors = None

    def _get_embedder(self) -> Any:
        if self._embedder is None:
            from .embedding import E5Embedder

            self._embedder = E5Embedder()
        return self._embedder

    def _ensure_vectors(self) -> tuple[Any, list[dict[str, Any]]]:
        """返回 (归一化后的 chunk 向量矩阵, chunk 记录)。缺的向量现算。"""
        import numpy as np

        records = self._ordered_records()
        if not records:
            return np.zeros((0, 1), dtype=np.float32), records
        hashes = [hashlib.sha1(r["text"].encode("utf-8")).hexdigest() for r in records]
        self._load_vectors()
        known: dict[str, Any] = {}
        if self._vectors is not None and len(self._vector_hashes) == len(self._vectors):
            for text_hash, vector in zip(self._vector_hashes, self._vectors):
                known[str(text_hash)] = vector
        missing = [i for i, text_hash in enumerate(hashes) if text_hash not in known]
        if missing:
            embedder = self._get_embedder()
            fresh = np.asarray(
                embedder.embed_passages([records[i]["text"] for i in missing]), dtype=np.float32
            )
            if fresh.ndim != 2 or len(fresh) != len(missing):
                raise RuntimeError("embedding 返回形状不符")
            for offset, index in enumerate(missing):
                known[hashes[index]] = fresh[offset]
            matrix = np.asarray([known[h] for h in hashes], dtype=np.float32)
            try:
                with open(self._hashes_path, "w", encoding="utf-8") as handle:
                    json.dump(hashes, handle)
                tmp = self._vectors_path + ".tmp"
                with open(tmp, "wb") as handle:
                    np.save(handle, matrix)
                os.replace(tmp, self._vectors_path)
            except OSError:
                pass
            self._vector_hashes = hashes
            self._vectors = matrix
        else:
            matrix = np.asarray([known[h] for h in hashes], dtype=np.float32)
        return matrix, records

    # ------------------------------------------------------------ 搜索

    def search_exact(
        self,
        query: str,
        *,
        regex: bool = False,
        limit: int = 10,
        case_sensitive: bool = False,
        path: str | None = None,
    ) -> dict[str, Any]:
        query = query.strip()
        if not query:
            return {"ok": False, "mode": "exact", "error": "query 不能为空", "matches": []}
        with self._lock:
            self._load()
        command = ["rg", "--json", "--hidden"]
        for pattern in _RG_GLOBS:
            command.extend(["-g", pattern])
        if not regex:
            command.append("--fixed-strings")
        if not case_sensitive:
            command.append("--ignore-case")
        command.extend(["-e", query])
        if path:
            normalized = self._normalize(path)
            if not normalized:
                return {"ok": False, "mode": "exact", "error": "path 不合法", "matches": []}
            command.append(normalized)
        try:
            proc = subprocess.run(
                command,
                cwd=self.root,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                # 内核进程的 stdin 是管道：不给 path 时 rg 会去读 stdin，耗满 30s 报「rg 超时」。
                stdin=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            return {
                "ok": False,
                "mode": "exact",
                "error": "未找到 rg（ripgrep），精确搜索不可用",
                "matches": [],
            }
        except subprocess.TimeoutExpired:
            return {"ok": False, "mode": "exact", "error": "rg 超时", "matches": []}
        if proc.returncode not in (0, 1):
            return {
                "ok": False,
                "mode": "exact",
                "error": f"rg 失败：{proc.stderr.strip()[:300]}",
                "matches": [],
            }
        matches: list[dict[str, Any]] = []
        truncated = False
        for line in proc.stdout.splitlines():
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            if payload.get("type") != "match":
                continue
            data = payload.get("data") or {}
            raw_path = str((data.get("path") or {}).get("text") or "").removeprefix("./")
            text = str((data.get("lines") or {}).get("text") or "").rstrip("\n")
            matches.append(
                {
                    "path": raw_path,
                    "line": int(data.get("line_number") or 0),
                    "text": text[:300],
                }
            )
            if len(matches) >= limit:
                truncated = True
                break
        return {
            "ok": True,
            "mode": "exact",
            "query": query,
            "total": len(matches),
            "truncated": truncated,
            "matches": matches,
        }

    def search_semantic(self, query: str, *, limit: int = 10, path: str | None = None) -> dict[str, Any]:
        query = query.strip()
        if not query:
            return {"ok": False, "mode": "semantic", "error": "query 不能为空", "matches": []}
        with self._lock:
            self._load()
        try:
            import numpy as np

            matrix, records = self._ensure_vectors()
            vector = np.asarray(self._get_embedder().embed_query(query), dtype=np.float32)
        except Exception as exc:  # noqa: BLE001 - 模糊匹配不可用要回可读错误
            return {
                "ok": False,
                "mode": "semantic",
                "error": f"模糊匹配不可用：{type(exc).__name__}: {exc}",
                "matches": [],
            }
        if len(records) == 0:
            return {"ok": True, "mode": "semantic", "query": query, "total": 0, "matches": []}
        norms = np.linalg.norm(matrix, axis=1)
        qnorm = float(np.linalg.norm(vector)) or 1.0
        scores = (matrix @ vector) / (np.maximum(norms, 1e-12) * qnorm)
        order = np.argsort(-scores).tolist()
        matches: list[dict[str, Any]] = []
        prefix = self._normalize(path) if path else ""
        for index in order:
            record = records[index]
            if prefix and not record["path"].startswith(prefix):
                continue
            text = record["text"]
            if len(text) > 800:
                text = text[:800] + "…"
            matches.append(
                {
                    "path": record["path"],
                    "start_line": record["start_line"],
                    "end_line": record["end_line"],
                    "score": round(float(scores[index]), 4),
                    "text": text,
                }
            )
            if len(matches) >= limit:
                break
        return {
            "ok": True,
            "mode": "semantic",
            "query": query,
            "total": len(matches),
            "matches": matches,
        }

    def search(
        self,
        query: str,
        *,
        mode: str = "auto",
        limit: int = 10,
        regex: bool = False,
        case_sensitive: bool = False,
        path: str | None = None,
    ) -> dict[str, Any]:
        """`auto`：先精确（rg），无命中再退到语义（e5）匹配。"""
        mode = (mode or "auto").strip().lower()
        if mode not in ("auto", "exact", "semantic"):
            mode = "auto"
        if mode == "exact":
            return self.search_exact(
                query, regex=regex, limit=limit, case_sensitive=case_sensitive, path=path
            )
        if mode == "semantic":
            return self.search_semantic(query, limit=limit, path=path)
        exact = self.search_exact(
            query, regex=regex, limit=limit, case_sensitive=case_sensitive, path=path
        )
        if not exact.get("ok"):
            return exact
        if exact.get("matches"):
            return exact
        semantic = self.search_semantic(query, limit=limit, path=path)
        if semantic.get("ok"):
            semantic["fallback"] = True
            return semantic
        exact["hint"] = f"精确搜索无结果；{semantic.get('error', '模糊匹配不可用')}"
        return exact


__all__ = ["SearchIndex", "default_index_dir"]
