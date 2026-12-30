"""会话日志读写与还原：JSON/JSONL、会话摘要、load / resume 视图。"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from typing import Any

from ..conventions import ConventionError

SAFE_CONVERSATION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
CONTEXT_PREFIXES = (
    "[instruction:",
    "[hook:",
    "[workspace-context]",
    "[attachment",
    "[journey:",
    "[resume]",
    "[origin]",
)

# 扩展把 Chat 面板渲染后的 markdown 当历史回传，里面混着工具卡片与页脚。
# 这里兜底剥掉，避免 model 以为这些是自己写的正文。
_UI_CARD = re.compile(r"^\s*`(?:🔧|✅|⚠️|🪝|🔁)[^`]*`.*$")
_UI_FOOTER = re.compile(r"^\s*(?:模型 `|---\s*$|_实际模型由内核决定)")


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def sanitize_history_text(text: str) -> str:
    kept = [
        line
        for line in text.splitlines()
        if not _UI_CARD.match(line) and not _UI_FOOTER.match(line)
    ]
    return "\n".join(kept).strip()


def content_text(content: Any) -> str:
    """兼容纯文本与多模态 content blocks，只取文本部分。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "".join(parts)
    return ""


def derive_title(prompt: str) -> str:
    for raw in str(prompt or "").splitlines():
        line = " ".join(raw.split())
        if line:
            return line[:60]
    return "新会话"


def safe_conversation_id(raw: Any) -> str:
    value = str(raw or "").strip()
    if not value or value in {".", ".."}:
        return ""
    return value if SAFE_CONVERSATION.match(value) else ""


def clip_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "\n…（已截断）"


def flatten_error(error: ConventionError) -> list[ConventionError]:
    """一个 ConventionError 里可能用换行拼了多个错误。"""
    text = str(error)
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) <= 1:
        return [error]
    return [
        ConventionError(line, path=getattr(error, "path", ""), line=getattr(error, "line", 0))
        for line in lines
    ]


def coerce_history(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip()
        content = item.get("content")
        if role not in {"user", "assistant"} or not isinstance(content, str) or not content.strip():
            continue
        if role == "assistant":
            content = sanitize_history_text(content)
            if not content:
                continue
        entry: dict[str, Any] = {"role": role, "content": content}
        if role == "assistant":
            reasoning = item.get("reasoning_content")
            if isinstance(reasoning, str) and reasoning.strip():
                entry["reasoning_content"] = reasoning
        out.append(entry)
    return out[-40:]


def read_json(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _peek_string_field(raw: bytes, field: str) -> str:
    """从行首一小段猜字段值；探不到返回空串（调用方回落完整解析）。"""
    prefix = raw[:512]
    marker = f'"{field}": "'.encode()
    start = prefix.find(marker)
    if start < 0:
        return ""
    start += len(marker)
    end = prefix.find(b'"', start)
    if end < 0:
        return ""
    return prefix[start:end].decode("utf-8", "ignore")


def read_jsonl(
    path: str,
    *,
    kind_field: str = "",
    keep_kinds: set[str] | None = None,
) -> list[dict[str, Any]]:
    """读 JSONL。

    给了 ``keep_kinds`` 时先用行首探针看 ``kind_field`` 的取值，不在名单里的
    整行直接跳过、不做 json.loads —— events.jsonl 的 hook_call 单条 200KB+、
    requests.jsonl 的 phase=request 每条 200KB+，而 load_session_view 不需要它们。
    过滤路径按字节读，省掉 200MB+ 文本解码。
    """
    try:
        if keep_kinds is None:
            with open(path, encoding="utf-8") as handle:
                return [json.loads(line) for line in handle if line.strip()]
        with open(path, "rb") as handle:
            records: list[dict[str, Any]] = []
            for raw in handle:
                if not raw.strip():
                    continue
                if kind_field:
                    kind = _peek_string_field(raw, kind_field)
                    if kind and kind not in keep_kinds:
                        continue
                records.append(json.loads(raw))
            return records
    except (OSError, json.JSONDecodeError):
        return []


def latest_session(root: str) -> str:
    try:
        names = [
            os.path.join(root, name)
            for name in os.listdir(root)
            if os.path.isdir(os.path.join(root, name))
        ]
    except OSError:
        return ""
    if not names:
        return ""
    return max(names, key=lambda path: os.path.getmtime(path))


def read_session_summary(directory: str) -> dict[str, Any]:
    """会话列表项：优先 meta.json，缺失字段回落到 requests.jsonl。"""
    meta = read_json(os.path.join(directory, "meta.json"))
    conversation_id = str(meta.get("conversationId") or os.path.basename(directory))
    title = str(meta.get("title") or "").strip()
    preview = str(meta.get("preview") or "").strip()
    try:
        turn_count = int(meta.get("turnCount") or 0)
    except (TypeError, ValueError):
        turn_count = 0
    if not title or not preview or not turn_count:
        requests = read_jsonl(
            os.path.join(directory, "requests.jsonl"),
            kind_field="phase",
            keep_kinds={"plan", "answer"},
        )
        first_prompt = ""
        last_answer = ""
        plans = 0
        for record in requests:
            if not isinstance(record, dict):
                continue
            phase = record.get("phase")
            if phase == "plan":
                plans += 1
                if not first_prompt:
                    for message in reversed(record.get("messages") or []):
                        if not isinstance(message, dict) or message.get("role") != "user":
                            continue
                        text = content_text(message.get("content")).strip()
                        if text and not text.startswith(CONTEXT_PREFIXES):
                            first_prompt = text
                            break
            elif phase == "answer":
                text = str(record.get("content") or "").strip()
                if text:
                    last_answer = text
        if not title:
            title = derive_title(first_prompt) if first_prompt else conversation_id[:8]
        if not preview:
            preview = " ".join((last_answer or first_prompt).split())[:120]
        if not turn_count:
            turn_count = plans
    mtimes: list[float] = []
    for name in ("meta.json", "events.jsonl", "requests.jsonl", "journey.jsonl"):
        path = os.path.join(directory, name)
        if os.path.isfile(path):
            try:
                mtimes.append(os.path.getmtime(path))
            except OSError:
                pass
    if not mtimes:
        try:
            mtimes.append(os.path.getmtime(directory))
        except OSError:
            pass
    return {
        "conversationId": conversation_id,
        "title": title or conversation_id[:8],
        "preview": preview,
        "turnCount": turn_count,
        "agent": str(meta.get("agent") or ""),
        "model": str(meta.get("model") or ""),
        "createdAt": str(meta.get("createdAt") or ""),
        "updatedAt": str(meta.get("lastActivityAt") or ""),
        "updatedMs": int((max(mtimes) if mtimes else 0) * 1000),
    }


# ---- 视图缓存 ----
# 每次切会话都要把 events.jsonl（大者 300MB+）顺序读一遍。同一份日志会被反复加载，
# 所以按 events / requests / meta 的 size+mtime 判定失效，命中只读 ~1MB 的缓存。
# 缓存存「完整视图」（含 reasoning 正文），对外返回前再瘦身。
_VIEW_CACHE_VERSION = 1
_VIEW_CACHE_FILE = "view-cache.json"
# hook_result 只有这几种 decision，或带 token usage 时前端才消费；其余是空转事件。
_HOOK_DECISION_VISIBLE = frozenset({"feedback", "block", "warn"})


def _file_signature(path: str) -> list[int] | None:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return [stat.st_size, stat.st_mtime_ns]


def _view_cache_signature(directory: str) -> dict[str, Any]:
    return {
        "events": _file_signature(os.path.join(directory, "events.jsonl")),
        "requests": _file_signature(os.path.join(directory, "requests.jsonl")),
        "meta": _file_signature(os.path.join(directory, "meta.json")),
    }


def _read_view_cache(directory: str, signature: dict[str, Any]) -> dict[str, Any] | None:
    path = os.path.join(directory, _VIEW_CACHE_FILE)
    try:
        with open(path, encoding="utf-8") as handle:
            cached = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(cached, dict):
        return None
    if cached.get("version") != _VIEW_CACHE_VERSION:
        return None
    if cached.get("signature") != signature:
        return None
    view = cached.get("view")
    return view if isinstance(view, dict) else None


def _write_view_cache(directory: str, signature: dict[str, Any], view: dict[str, Any]) -> None:
    path = os.path.join(directory, _VIEW_CACHE_FILE)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        dir_stat = os.stat(directory)
    except OSError:
        dir_stat = None
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(
                {"version": _VIEW_CACHE_VERSION, "signature": signature, "view": view},
                handle,
                ensure_ascii=False,
                separators=(",", ":"),
            )
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
    if dir_stat is not None:
        # 写缓存不能改目录 mtime：latest_session() 按目录 mtime 挑“最新会话”。
        try:
            os.utime(directory, ns=(dir_stat.st_atime_ns, dir_stat.st_mtime_ns))
        except OSError:
            pass


def _hook_result_is_visible(event: dict[str, Any]) -> bool:
    """这条 hook_result 前端会不会消费：decision 有提示，或 meta.usage 带 token 数。

    其余（绝大多数是 decision=pass、meta 空）在 applyEvent 里什么都不做 ——
    上一版把它们原样塞进 init 消息，白白占了 335KB（24%）。
    """
    if str(event.get("decision") or "") in _HOOK_DECISION_VISIBLE:
        return True
    meta = event.get("meta")
    usage = meta.get("usage") if isinstance(meta, dict) else None
    if not isinstance(usage, dict):
        return False
    for key in ("prompt", "completion", "total"):
        try:
            if float(usage.get(key) or 0) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _compute_session_view(directory: str, conversation_id: str) -> dict[str, Any]:
    """把会话日志还原成「完整」视图（含 reasoning 正文，供缓存与懒加载）。"""
    visible_kinds = {
        "started",
        "tool_call",
        "tool_result",
        "notice",
        "hook_result",
        "router_decision",
        "context_compacted",
        "blocked",
        "error",
        "task_wait",
        "task_wake",
        "task_done",
    }
    view_event_kinds = visible_kinds | {"turn.start", "llm.response", "run.status"}
    events = read_jsonl(
        os.path.join(directory, "events.jsonl"),
        kind_field="event",
        keep_kinds=view_event_kinds,
    )
    requests = read_jsonl(
        os.path.join(directory, "requests.jsonl"),
        kind_field="phase",
        keep_kinds={"plan", "answer"},
    )
    run_to_turn: dict[str, str] = {}
    turn_order: list[str] = []
    turn_runs: dict[str, list[str]] = {}
    for event in events:
        if event.get("event") != "turn.start":
            continue
        run_id = str(event.get("runId") or "")
        if not run_id:
            continue
        turn_id = str(event.get("turnId") or run_id)
        run_to_turn[run_id] = turn_id
        if turn_id not in turn_order:
            turn_order.append(turn_id)
        runs = turn_runs.setdefault(turn_id, [])
        if run_id not in runs:
            runs.append(run_id)
    plans: dict[str, dict[str, Any]] = {}
    answers: dict[str, dict[str, Any]] = {}
    for record in requests:
        if not isinstance(record, dict):
            continue
        run_id = str(record.get("runId") or "")
        if not run_id:
            continue
        phase = record.get("phase")
        if phase == "plan" and run_id not in plans:
            plans[run_id] = record
        elif phase == "answer":
            answers[run_id] = record
    for run_id in plans:
        if run_id in run_to_turn:
            continue
        run_to_turn[run_id] = run_id
        if run_id not in turn_order:
            turn_order.append(run_id)
        turn_runs.setdefault(run_id, []).append(run_id)
    events_by_run: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        run_id = str(event.get("runId") or "")
        if run_id:
            events_by_run.setdefault(run_id, []).append(event)
    turns: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    for turn_id in turn_order[-200:]:
        runs = turn_runs.get(turn_id, [])
        prompt = ""
        answer = ""
        answer_reasoning = ""
        chat_events: list[dict[str, Any]] = []
        for run_id in runs:
            plan = plans.get(run_id) or {}
            if not prompt:
                for message in reversed(plan.get("messages") or []):
                    if not isinstance(message, dict) or message.get("role") != "user":
                        continue
                    text = content_text(message.get("content")).strip()
                    if text and not text.startswith(CONTEXT_PREFIXES):
                        prompt = text
                        break
            saw_reasoning = False
            for event in events_by_run.get(run_id, []):
                kind = str(event.get("event") or "")
                if kind == "llm.response":
                    reasoning_text = str(event.get("reasoning") or "").strip()
                    if reasoning_text:
                        chat_events.append(
                            {"runId": run_id, "kind": "reasoning", "text": reasoning_text}
                        )
                        saw_reasoning = True
                    continue
                if kind not in visible_kinds:
                    continue
                if kind == "hook_result" and not _hook_result_is_visible(event):
                    continue
                payload = {
                    key: value
                    for key, value in event.items()
                    if key not in {"seq", "ts", "event", "runId"}
                }
                chat_events.append({"runId": run_id, "kind": kind, **payload})
            record = answers.get(run_id)
            content = str((record or {}).get("content") or "").strip()
            if content:
                reasoning_text = str((record or {}).get("reasoning") or "").strip()
                if reasoning_text and not saw_reasoning:
                    chat_events.append(
                        {"runId": run_id, "kind": "reasoning", "text": reasoning_text}
                    )
                if reasoning_text:
                    answer_reasoning = reasoning_text
                chat_events.append({"runId": run_id, "kind": "delta", "text": content})
                answer = content
            status_event = next(
                (
                    item
                    for item in reversed(events_by_run.get(run_id, []))
                    if item.get("event") == "run.status"
                ),
                None,
            )
            done: dict[str, Any] = {"runId": run_id, "kind": "done"}
            if status_event:
                for key in ("status", "steps", "toolCalls", "usage"):
                    if status_event.get(key) is not None:
                        done[key] = status_event[key]
            chat_events.append(done)
        if not prompt and not chat_events:
            continue
        turns.append({"prompt": prompt or "（无法恢复的输入）", "events": chat_events})
        if prompt and answer:
            history.append({"role": "user", "content": prompt})
            assistant_history: dict[str, Any] = {"role": "assistant", "content": answer}
            if answer_reasoning:
                assistant_history["reasoning_content"] = answer_reasoning
            history.append(assistant_history)
    summary = read_session_summary(directory)
    return {
        "title": summary["title"],
        "turns": turns,
        "history": history[-40:],
        "turnCount": summary["turnCount"],
    }


def _load_full_session_view(directory: str, conversation_id: str) -> dict[str, Any]:
    signature = _view_cache_signature(directory)
    cached = _read_view_cache(directory, signature)
    if cached is not None:
        return cached
    view = _compute_session_view(directory, conversation_id)
    _write_view_cache(directory, signature, view)
    return view


def _slim_session_view(view: dict[str, Any]) -> dict[str, Any]:
    """发给 Webview 前瘦身：reasoning 只留字数 + locator，正文按需懒加载。"""
    turns: list[dict[str, Any]] = []
    for turn_index, turn in enumerate(view.get("turns") or []):
        if not isinstance(turn, dict):
            continue
        events: list[dict[str, Any]] = []
        for event_index, event in enumerate(turn.get("events") or []):
            if isinstance(event, dict) and event.get("kind") == "reasoning":
                text = event.get("text")
                slim = {key: value for key, value in event.items() if key != "text"}
                slim["chars"] = len(text) if isinstance(text, str) else 0
                slim["locator"] = f"{turn_index}:{event_index}"
                events.append(slim)
            else:
                events.append(event)
        turns.append({**turn, "events": events})
    return {**view, "turns": turns}


def load_session_view(directory: str, conversation_id: str) -> dict[str, Any]:
    """把会话日志还原成 Webview 可重放的 turns + history（瘦身后的线上格式）。

    - 丢掉前端不消费的 hook_result（decision 不在 feedback/block/warn 且 meta.usage 无 token 数）；
    - reasoning 只带 chars + locator，正文在用户展开卡片时用 load_session_reasoning 取。
    """
    return _slim_session_view(_load_full_session_view(directory, conversation_id))


def load_session_reasoning(directory: str, conversation_id: str, locator: str) -> str:
    """按 slim 视图里的 locator（`turnIndex:eventIndex`，可用逗号拼多个）取回 reasoning 正文。"""
    view = _load_full_session_view(directory, conversation_id)
    turns = view.get("turns") if isinstance(view, dict) else None
    if not isinstance(turns, list):
        return ""
    parts: list[str] = []
    for raw in str(locator or "").split(","):
        pieces = raw.strip().split(":")
        if len(pieces) != 2:
            continue
        try:
            turn_index, event_index = int(pieces[0]), int(pieces[1])
        except ValueError:
            continue
        if not 0 <= turn_index < len(turns):
            continue
        turn = turns[turn_index]
        events = turn.get("events") if isinstance(turn, dict) else None
        if not isinstance(events, list) or not 0 <= event_index < len(events):
            continue
        event = events[event_index]
        if isinstance(event, dict) and event.get("kind") == "reasoning":
            text = event.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "".join(parts)


def build_resume_context(directory: str) -> dict[str, Any]:
    """从会话日志里还原 resume 需要的元信息、历史与提示语。"""
    meta = read_json(os.path.join(directory, "meta.json"))
    events = read_jsonl(os.path.join(directory, "events.jsonl"))
    requests = read_jsonl(os.path.join(directory, "requests.jsonl"))

    last_status = next(
        (event for event in reversed(events) if event.get("event") == "run.status"),
        None,
    )
    plan = next((item for item in reversed(requests) if item.get("phase") == "plan"), None)
    answers = [item for item in requests if item.get("phase") == "answer"]

    history: list[dict[str, Any]] = []
    if isinstance(plan, dict):
        for message in plan.get("messages") or []:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role") or "")
            text = str(message.get("content") or "")
            if role in {"user", "assistant"} and text.strip():
                entry: dict[str, Any] = {"role": role, "content": text}
                if role == "assistant":
                    reasoning = str(message.get("reasoning_content") or "")
                    if reasoning:
                        entry["reasoning_content"] = reasoning
                history.append(entry)
    for answer in answers[-5:]:
        text = str(answer.get("content") or "").strip()
        if not text:
            continue
        if history and history[-1]["role"] == "assistant" and history[-1]["content"] == text:
            continue
        entry = {"role": "assistant", "content": text}
        reasoning = str(answer.get("reasoning") or "")
        if reasoning:
            entry["reasoning_content"] = reasoning
        history.append(entry)

    note = (
        "[resume] 从已有会话恢复。上一次运行状态："
        f"{last_status.get('status') if isinstance(last_status, dict) else '未知'}。"
        "请先确认磁盘上的实际产物，再继续未完成的工作；不要假设内存里的上下文还在。"
    )
    return {
        "meta": meta,
        "lastStatus": last_status,
        "history": history,
        "note": note,
    }


def remove_session_dir(root: str, conversation_id: str) -> str:
    """删除会话目录；成功返回空串，失败返回原因。"""
    directory = os.path.realpath(os.path.join(root, conversation_id)) if root else ""
    if not directory or not root:
        return ""
    root_real = os.path.realpath(root)
    if not directory.startswith(root_real + os.sep):
        return "非法的会话路径"
    if os.path.isdir(directory):
        shutil.rmtree(directory, ignore_errors=True)
    return ""


__all__ = [
    "CONTEXT_PREFIXES",
    "SAFE_CONVERSATION",
    "build_resume_context",
    "clip_text",
    "coerce_history",
    "content_text",
    "derive_title",
    "flatten_error",
    "latest_session",
    "load_session_reasoning",
    "load_session_view",
    "now",
    "read_json",
    "read_jsonl",
    "read_session_summary",
    "remove_session_dir",
    "safe_conversation_id",
    "sanitize_history_text",
]
