"""后台任务与通知器：让长任务不占住 agent 的循环。

为什么要这一层（§13）：

- 一个 10 秒的命令如果同步等待，模型在整段时间里什么也做不了；
- 而 UI 的轮次一旦结束通常不会自动续跑（只有用户输入才会开新轮），
  所以「任务完成后自动回来」只能在**同一个 turn 内**做到：
  模型无事可做时 park，任务完成时唤醒，注册表空才真正结束 turn。

三条硬约束：

1. **任务归属 Conversation，不归属 Run**。用户 steering
   打断重开 turn，任务都不能丢。
2. **完成事件来自另一个线程**（宿主 RPC 读线程）。这里不做跨线程 signal，
   只做带锁的字典写入；等待侧用短间隔轮询，换取「绝不死锁 / 绝不丢唤醒」。
   轮询间隔 0.25s 相对一次模型调用可以忽略。
3. **只记账，不杀进程**。真正的 kill 由宿主（`host.terminal.interrupt`）执行，
   内核只把状态置为 `cancelled` 并把 id 交给调用方。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

log = logging.getLogger("promptbook_copilot.tasks")

# shell integration 会往终端里写 OSC 633（命令标记）与 OSC 0（窗口标题）。
# 后台任务的输出正是从终端读回来的，不清掉就会原样进模型上下文（实测会让 critic 误判）。
# `$` + MULTILINE 兜住「未用 BEL/ST 终止」的序列（跨行截断时很常见），
# 但 `[^\n]` 限制不跨行，避免把下一条正文一起吞掉。
_OSC = re.compile(r"\x1b\][^\x07\x1b\n]*(?:\x07|\x1b\\|$)", re.MULTILINE)
_CSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def clean_terminal(text: str) -> str:
    """去掉 shell integration / 颜色等控制序列，避免噪声进入模型上下文。"""
    text = _OSC.sub("", text)
    text = _CSI.sub("", text)
    text = _CTRL.sub("", text)
    return text.replace("\r\n", "\n").replace("\r", "")


def normalize_task_id(value: object) -> str:
    """容忍模型把渲染里的 `task:` 前缀与反引号一起传回来。

    工具结果一律渲染成 ``task:<id>``，模型复述时很自然会把整个 token 填回参数；
    只认裸 id 会让 `task_status` 明明有记录却报「不存在」。
    """
    text = str(value or "").strip().strip("`").strip()
    if text.startswith("task:"):
        text = text[len("task:") :]
    return text.strip("`").strip()

RUNNING = "running"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"
EXPIRED = "expired"
FINISHED_STATES = (DONE, FAILED, CANCELLED, EXPIRED)


@dataclass
class TaskRecord:
    id: str
    conversation_id: str
    label: str
    command: str
    log_path: str
    started_at: float = field(default_factory=time.time)
    state: str = RUNNING
    exit_code: int | None = None
    tail: str = ""
    note: str = ""
    finished_at: float | None = None
    reported: bool = False

    @property
    def running(self) -> bool:
        return self.state == RUNNING

    @property
    def ok(self) -> bool:
        return self.state == DONE and (self.exit_code in (0, None))

    def to_event(self) -> dict[str, Any]:
        return {
            "taskId": self.id,
            "label": self.label,
            "command": self.command,
            "state": self.state,
            "ok": self.ok,
            "exitCode": self.exit_code,
            "logPath": self.log_path,
            "tail": self.tail,
            "note": self.note,
            "startedAt": self.started_at,
            "finishedAt": self.finished_at,
            "durationS": round((self.finished_at or time.time()) - self.started_at, 1),
        }

    def summary_line(self) -> str:
        state = {
            DONE: "完成",
            FAILED: "失败",
            CANCELLED: "已取消",
            EXPIRED: "超时",
            RUNNING: "运行中",
        }.get(self.state, self.state)
        exit_part = "" if self.exit_code is None else f" exit={self.exit_code}"
        note = f"（{self.note}）" if self.note else ""
        return f"`task:{self.id}` {self.label} · {state}{exit_part}{note} · 日志 `{self.log_path}`"


class Notifier:
    """Conversation 级的后台任务登记表 + park/wake 等待器。"""

    def __init__(self, *, max_pending: int = 8, max_wallclock_s: float = 7200.0) -> None:
        self.max_pending = max(1, int(max_pending))
        self.max_wallclock_s = max(60.0, float(max_wallclock_s))
        self._tasks: dict[str, TaskRecord] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 登记

    @staticmethod
    def new_id() -> str:
        return uuid.uuid4().hex[:8]

    def create(
        self,
        conversation_id: str,
        *,
        label: str,
        command: str,
        log_path: str,
        task_id: str | None = None,
    ) -> TaskRecord:
        record = TaskRecord(
            id=task_id or self.new_id(),
            conversation_id=conversation_id,
            label=label,
            command=command,
            log_path=log_path,
        )
        with self._lock:
            self._tasks[record.id] = record
        return record

    def get(self, task_id: str) -> TaskRecord | None:
        with self._lock:
            return self._tasks.get(task_id)

    def all(self, conversation_id: str) -> list[TaskRecord]:
        with self._lock:
            return [item for item in self._tasks.values() if item.conversation_id == conversation_id]

    def pending(self, conversation_id: str) -> list[TaskRecord]:
        with self._lock:
            return [
                item
                for item in self._tasks.values()
                if item.conversation_id == conversation_id and item.running
            ]

    def pending_ids(self, conversation_id: str) -> list[str]:
        return [item.id for item in self.pending(conversation_id)]

    # ------------------------------------------------------------ 状态变更

    def finish(self, task_id: str, *, exit_code: int | None, tail: str = "", note: str = "") -> TaskRecord | None:
        """宿主回调入口。可能在 RPC 读线程上执行，只做加锁写字典。"""
        cleaned = clean_terminal(tail)
        with self._lock:
            record = self._tasks.get(task_id)
            if record is None:
                return None
            if not record.running:
                # 已经超时 / 被取消：保留原判定，只补齐输出，方便事后排查。
                record.tail = cleaned or record.tail
                return record
            record.exit_code = exit_code
            record.tail = cleaned
            record.note = note
            record.state = DONE if exit_code in (0, None) else FAILED
            record.finished_at = time.time()
            return record

    def mark(self, task_id: str, state: str, *, note: str = "", tail: str = "") -> TaskRecord | None:
        cleaned = clean_terminal(tail)
        with self._lock:
            record = self._tasks.get(task_id)
            if record is None:
                return None
            if record.running:
                record.state = state
                record.note = note or record.note
                record.tail = cleaned or record.tail
                record.finished_at = time.time()
            return record

    def cancel(self, task_ids: Iterable[str], *, note: str = "用户终止") -> list[TaskRecord]:
        out: list[TaskRecord] = []
        for task_id in list(task_ids):
            record = self.mark(task_id, CANCELLED, note=note)
            if record is not None:
                out.append(record)
        return out

    def cancel_all(self, conversation_id: str, *, note: str = "用户终止") -> list[TaskRecord]:
        return self.cancel(self.pending_ids(conversation_id), note=note)

    def _expire_locked(self, conversation_id: str) -> list[TaskRecord]:
        now = time.time()
        expired: list[TaskRecord] = []
        for record in self._tasks.values():
            if record.conversation_id != conversation_id or not record.running:
                continue
            if now - record.started_at >= self.max_wallclock_s:
                record.state = EXPIRED
                record.note = f"超过后台任务墙钟上限（{int(self.max_wallclock_s)}s）"
                record.finished_at = now
                expired.append(record)
        return expired

    def expire(self, conversation_id: str) -> list[TaskRecord]:
        with self._lock:
            return self._expire_locked(conversation_id)

    def take_finished(self, conversation_id: str) -> list[TaskRecord]:
        """取出「已结束但还没汇报过」的任务，并标记已汇报。"""
        out: list[TaskRecord] = []
        with self._lock:
            for record in self._tasks.values():
                if record.conversation_id != conversation_id:
                    continue
                if record.state in FINISHED_STATES and not record.reported:
                    record.reported = True
                    out.append(record)
        return out

    # ------------------------------------------------------------ 等待

    async def wait(
        self,
        conversation_id: str,
        *,
        timeout_s: float,
        poll_s: float = 0.25,
        should_cancel: Callable[[], bool] | None = None,
        on_progress: Callable[[list[TaskRecord]], None] | None = None,
    ) -> tuple[list[TaskRecord], str]:
        """park 直到该 Conversation 的后台任务全部结束。

        返回 `(本次新结束的任务, outcome)`，outcome 为 `done` / `cancelled` / `timeout`。
        park 超时**不杀任务**：任务继续跑，调用方走 park_timeout 收尾，本地仍会收到
        `task.event`，只是这轮不再等它。
        """
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        last_pending: list[str] = []
        while True:
            # 取消优先于「任务已结束」：取消时任务会被标记 cancelled，
            # 若先看 pending 为空就会当成正常唤醒，白白多跑一步模型调用。
            if should_cancel is not None and should_cancel():
                return self.take_finished(conversation_id), "cancelled"

            expired = self.expire(conversation_id)
            if expired:
                ok = self.take_finished(conversation_id)
                if on_progress is not None:
                    on_progress(ok)
                return ok, "done"

            pending = self.pending(conversation_id)
            if not pending:
                return self.take_finished(conversation_id), "done"

            ids = [item.id for item in pending]
            if ids != last_pending and on_progress is not None:
                last_pending = ids
                on_progress(pending)

            if time.monotonic() >= deadline:
                return self.take_finished(conversation_id), "timeout"
            await asyncio.sleep(poll_s)


def render_results(tasks: list[TaskRecord], *, tail_chars: int = 600) -> str:
    """把一批完成的任务渲染成一条可回灌给模型的消息。"""
    if not tasks:
        return ""
    lines = [f"[background] {len(tasks)} 个后台任务已结束："]
    for record in tasks:
        lines.append(f"- {record.summary_line()}")
        if record.command:
            lines.append(f"  命令：`{record.command[:200]}`")
        body = clean_terminal(record.tail or "").strip()
        if body:
            if len(body) > tail_chars:
                body = "…\n" + body[-tail_chars:]
            lines.append("  输出尾部：")
            lines.append("  ```")
            lines.extend("  " + line for line in body.splitlines())
            lines.append("  ```")
    lines.append(
        "这份输出即任务结束的权威结果（exit code 与输出尾部来自宿主回调）；"
        "需要完整日志时调 `task_log(taskId)`（日志位于工作区 `.agents/logs/promptbook/<会话>/processes/`）。"
        "若还有未完成的后台任务，系统会在它们结束后再次唤醒你。"
    )
    return "\n".join(lines)


def default_log_dir(conversation_id: str, sessions_dir: str = "") -> str:
    """后台任务日志目录：优先会话目录，其次临时目录。"""
    if sessions_dir:
        directory = os.path.join(sessions_dir, conversation_id or "default", "processes")
    else:
        import tempfile

        directory = os.path.join(tempfile.gettempdir(), "promptbook_copilot", conversation_id or "default", "processes")
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError:
        log.debug("创建后台任务日志目录失败：%s", directory, exc_info=True)
    return directory


# 单次最多读 200KB 尾部：日志可能几百 MB（构建输出），只取尾部够定位问题，
# 也不会把内核内存打爆。
MAX_LOG_BYTES = 200_000
MAX_LOG_LINES = 500


def read_log_tail(path: str, tail_lines: int = 80, *, max_bytes: int = MAX_LOG_BYTES) -> tuple[str, bool]:
    """读日志尾部，返回 `(文本, 是否截断)`。

    为什么由内核读：日志默认落在工作区 `.agents/logs/promptbook/<会话>/processes/`，
    由内核统一按尾部截断读取，避免模型直接 read_file / cat 大文件撑爆上下文。
    会话目录本来就是内核自己的资产，读它不需要放宽工作区沙箱。

    文件不存在时抛 `FileNotFoundError`，由调用方转成给模型的错误文本。
    """
    try:
        wanted = int(tail_lines) if tail_lines is not None else 80
    except (TypeError, ValueError):
        wanted = 80
    # 显式 `0` / 负数钳到 1，而不是回落成默认值：`0 or 80` 那种写法会静默给 80 行。
    lines_wanted = max(1, min(wanted, MAX_LOG_LINES))
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        start = max(0, size - max(1, int(max_bytes)))
        handle.seek(start)
        raw = handle.read()
    text = clean_terminal(raw.decode("utf-8", errors="replace"))
    lines = text.splitlines()
    truncated = start > 0 or len(lines) > lines_wanted
    body = "\n".join(lines[-lines_wanted:]).strip()
    return body, truncated


__all__ = [
    "CANCELLED",
    "DONE",
    "EXPIRED",
    "FAILED",
    "FINISHED_STATES",
    "MAX_LOG_BYTES",
    "MAX_LOG_LINES",
    "Notifier",
    "RUNNING",
    "TaskRecord",
    "clean_terminal",
    "default_log_dir",
    "normalize_task_id",
    "read_log_tail",
    "render_results",
]
