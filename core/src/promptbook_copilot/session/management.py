"""会话目录操作：日志路径、transcript 渲染、列表 / 重命名 / 删除 / 加载。"""

from __future__ import annotations

import json
import os
from typing import Any

from ..store import EventLog
from . import storage, transcript


class SessionFiles:
    """封装 `<sessions_dir>/<conversationId>/` 上的读写操作。

    只管文件本身；「是否仍在运行」「要不要先取消」等编排语义留在 SessionManager。
    """

    def __init__(self, root: str) -> None:
        self.root = root

    # ---------------------------------------------------------------- 路径 / transcript

    def paths(self, conversation_id: Any) -> dict[str, Any]:
        """当前（或指定）会话的日志文件路径。"""
        target = storage.safe_conversation_id(conversation_id)
        root = self.root
        if not root:
            return {"ok": False, "reason": "未配置 PROMPTBOOK_COPILOT_SESSIONS_DIR（会话日志未开启）"}
        directory = os.path.join(root, target) if target else ""
        if not directory or not os.path.isdir(directory):
            directory = storage.latest_session(root)
        if not directory:
            return {"ok": False, "reason": "还没有任何会话日志", "root": root}
        return {
            "ok": True,
            "conversationId": os.path.basename(directory),
            "directory": directory,
            "requests": os.path.join(directory, "requests.jsonl"),
            "events": os.path.join(directory, "events.jsonl"),
            "meta": os.path.join(directory, "meta.json"),
        }

    def render_transcript(self, params: dict[str, Any], active_id: str) -> dict[str, Any]:
        """把 `requests.jsonl` 渲染成可读的 markdown 并落盘为 transcript.md。"""
        paths = self.paths(params.get("conversationId") or active_id)
        if not paths.get("ok"):
            return {"ok": False, **paths, "markdown": ""}
        request_path = str(paths["requests"])
        if not os.path.isfile(request_path):
            return {
                "ok": False,
                "reason": "该会话还没有 requests.jsonl",
                "markdown": "",
                **paths,
            }

        try:
            with open(request_path, encoding="utf-8") as handle:
                records = [json.loads(line) for line in handle if line.strip()]
        except (OSError, ValueError) as exc:
            return {"ok": False, "reason": f"读取请求日志失败：{exc}", "markdown": "", **paths}

        limit = int(params.get("limit") or 0)
        if limit > 0:
            records = records[-limit:]
        event_path = str(paths.get("events") or "")
        events = (
            storage.read_jsonl(event_path)
            if event_path and os.path.isfile(event_path)
            else []
        )
        if limit > 0:
            # limit 只切 records 不够：events 是全量读的，hook 小节会按 runId 照旧全部渲染。
            # 同步只保留被保留 records 的 run，并丢掉早于首条 record seq 的 hook 事件。
            keep_runs = {str(record.get("runId") or "") for record in records}
            first_seq = min((int(record.get("seq") or 0) for record in records), default=0)
            events = [
                event
                for event in events
                if isinstance(event, dict)
                and str(event.get("runId") or "") in keep_runs
                and (
                    event.get("event") == "turn.start"
                    or event.get("turnId")
                    or int(event.get("seq") or 0) >= first_seq
                )
            ]
        markdown = transcript.render_transcript(
            records, paths, events, full=bool(params.get("full"))
        )

        # 落成会话目录里的真实文件，扩展直接打开它，而不是塞进一个未保存的 untitled 文档。
        markdown_path = os.path.join(str(paths["directory"]), "transcript.md")
        try:
            with open(markdown_path, "w", encoding="utf-8") as handle:
                handle.write(markdown)
        except OSError as exc:
            return {
                "ok": True,
                "count": len(records),
                "markdown": markdown,
                "markdownPath": "",
                "warning": f"写入 {markdown_path} 失败：{exc}",
                **paths,
            }
        return {
            "ok": True,
            "count": len(records),
            "markdown": markdown,
            "markdownPath": markdown_path,
            **paths,
        }

    # ---------------------------------------------------------------- 列表 / 重命名 / 删除 / 加载

    def list(self, *, running: set[str], active_id: str) -> dict[str, Any]:
        root = self.root
        if not root or not os.path.isdir(root):
            return {"ok": True, "sessions": [], "activeConversationId": active_id}
        sessions: list[dict[str, Any]] = []
        try:
            names = os.listdir(root)
        except OSError as exc:
            return {
                "ok": False,
                "reason": str(exc),
                "sessions": [],
                "activeConversationId": active_id,
            }
        for name in names:
            directory = os.path.join(root, name)
            if not os.path.isdir(directory):
                continue
            if not any(
                os.path.isfile(os.path.join(directory, item))
                for item in ("meta.json", "events.jsonl", "requests.jsonl")
            ):
                continue
            summary = storage.read_session_summary(directory)
            summary["running"] = name in running
            sessions.append(summary)
        sessions.sort(key=lambda item: int(item.get("updatedMs") or 0), reverse=True)
        return {"ok": True, "sessions": sessions, "activeConversationId": active_id}

    def rename(self, conversation_id: Any, raw_title: Any) -> dict[str, Any]:
        target = storage.safe_conversation_id(conversation_id)
        if not target:
            return {"ok": False, "reason": "缺少或非法的 conversationId"}
        title = " ".join(str(raw_title or "").split())[:120]
        if not title:
            return {"ok": False, "reason": "标题不能为空"}
        if not self.root:
            return {"ok": False, "reason": "会话日志未开启"}
        directory = os.path.join(self.root, target)
        try:
            os.makedirs(directory, exist_ok=True)
        except OSError as exc:
            return {"ok": False, "reason": str(exc)}
        event_log = EventLog(self.root, target)
        if not event_log.enabled:
            return {"ok": False, "reason": "无法写入会话目录"}
        existing = storage.read_json(os.path.join(directory, "meta.json"))
        now = storage.now()
        event_log.update_meta(
            {
                "conversationId": target,
                "title": title,
                "createdAt": existing.get("createdAt") or now,
                "lastActivityAt": existing.get("lastActivityAt") or now,
            }
        )
        return {"ok": True, "conversationId": target, "title": title}

    def remove(self, conversation_id: Any) -> dict[str, Any]:
        target = storage.safe_conversation_id(conversation_id)
        if not target:
            return {"ok": False, "reason": "缺少或非法的 conversationId"}
        error = storage.remove_session_dir(self.root, target)
        if error:
            return {"ok": False, "reason": error}
        return {"ok": True, "conversationId": target}

    def load(self, conversation_id: Any) -> dict[str, Any]:
        """把会话日志还原成 Webview 可重放的 turns + history。"""
        target = storage.safe_conversation_id(conversation_id)
        if not self.root:
            return {"ok": False, "reason": "会话日志未开启", "turns": [], "history": []}
        if not target:
            return {"ok": False, "reason": "缺少或非法的 conversationId", "turns": [], "history": []}
        directory = os.path.join(self.root, target)
        if not os.path.isdir(directory):
            return {
                "ok": False,
                "reason": "会话不存在",
                "conversationId": target,
                "turns": [],
                "history": [],
            }
        view = storage.load_session_view(directory, target)
        return {
            "ok": True,
            "conversationId": target,
            "title": view["title"],
            "turns": view["turns"],
            "history": view["history"],
            "turnCount": view["turnCount"],
        }

    def load_reasoning(self, conversation_id: Any, locator: Any) -> dict[str, Any]:
        """按 load_session_view 给的 locator 取回 reasoning 正文（展开思考卡片时懒加载）。"""
        target = storage.safe_conversation_id(conversation_id)
        if not self.root:
            return {"ok": False, "reason": "会话日志未开启", "text": ""}
        if not target:
            return {"ok": False, "reason": "缺少或非法的 conversationId", "text": ""}
        directory = os.path.join(self.root, target)
        if not os.path.isdir(directory):
            return {"ok": False, "reason": "会话不存在", "text": ""}
        text = storage.load_session_reasoning(directory, target, str(locator or ""))
        return {"ok": True, "text": text}


__all__ = ["SessionFiles"]
