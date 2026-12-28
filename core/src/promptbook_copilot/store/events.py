"""会话事件日志：append-only JSONL，JSONL 是事实源。

目录布局（与设计 §14 一致）：

    <sessions>/<conversationId>/
    ├── meta.json
    ├── events.jsonl
    └── requests.jsonl
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any

_SECRET_KEY = re.compile(r"(?i)^(?:.*_)?(?:api_?key|token|secret|password)$")
_SECRET_TEXT = (
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password)\s*[:=]\s*)\S+"),
)
_DATA_URL = re.compile(r"(data:image/[A-Za-z0-9.+-]+;base64,)[A-Za-z0-9+/=\s]{200,}")


def _redact_text(text: str) -> str:
    text = _DATA_URL.sub(lambda match: match.group(1) + "<omitted>", text)
    for pattern in _SECRET_TEXT:
        text = pattern.sub(lambda match: match.group(1) + "***" if match.groups() else "***", text)
    return text


def _redact(value: Any, key: str = "") -> Any:
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for name, item in value.items():
            if _SECRET_KEY.match(str(name)):
                out[name] = "***"
            else:
                out[name] = _redact(item, str(name))
        return out
    if isinstance(value, list):
        return [_redact(item, key) for item in value]
    return value


def _last_seq(path: str) -> int:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 8192))
            lines = handle.read().decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return 0
    for line in reversed(lines):
        try:
            return int(json.loads(line).get("seq") or 0)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
    return 0


class EventLog:
    def __init__(self, root: str, conversation_id: str) -> None:
        self.directory = os.path.join(root, conversation_id)
        self._lock = threading.Lock()
        self._seq = 0
        try:
            os.makedirs(self.directory, exist_ok=True)
            self._seq = _last_seq(os.path.join(self.directory, "events.jsonl"))
        except OSError:
            self.directory = ""

    @property
    def enabled(self) -> bool:
        return bool(self.directory)

    def _append(self, name: str, payload: dict[str, Any]) -> None:
        if not self.directory:
            return
        with self._lock:
            self._seq += 1
            frame = {
                "seq": self._seq,
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                **payload,
            }
            try:
                with open(os.path.join(self.directory, name), "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(frame, ensure_ascii=False) + "\n")
            except OSError:
                self.directory = ""

    def event(self, kind: str, **fields: Any) -> None:
        self._append("events.jsonl", _redact({"event": kind, **fields}))

    def request(self, payload: dict[str, Any]) -> None:
        self._append("requests.jsonl", _redact(payload))

    def write_meta(self, payload: dict[str, Any]) -> None:
        if not self.directory:
            return
        try:
            with open(os.path.join(self.directory, "meta.json"), "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
        except OSError:
            pass

    def update_meta(self, patch: dict[str, Any]) -> None:
        """合并写入 meta.json：保留未提及字段（title / createdAt 等）。"""
        if not self.directory:
            return
        path = os.path.join(self.directory, "meta.json")
        current: dict[str, Any] = {}
        try:
            with open(path, encoding="utf-8") as handle:
                loaded = json.load(handle)
                if isinstance(loaded, dict):
                    current = loaded
        except (OSError, json.JSONDecodeError):
            current = {}
        current.update(patch)
        self.write_meta(current)


__all__ = ["EventLog"]
