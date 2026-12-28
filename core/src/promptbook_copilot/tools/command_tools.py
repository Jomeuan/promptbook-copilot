"""命令行相关工具：`safe_run_command` / `run_in_background` / `task_status` / `task_log` / `task_cancel`。

危险操作由 `pre-tool` hook 拦下（见 `.agents/hooks/`），这里只做执行与结果整理：
- 被 hook 拒绝的调用不会进入这里；
- 命令在会话终端里执行，用户可见、可接管、可 Ctrl-C；
- cwd 仍受工作区沙箱约束，这是执行约束而不是语义审查。
"""

from __future__ import annotations

import os
from typing import Callable

from ..host import HostBridge
from ..tasks import (
    MAX_LOG_LINES,
    Notifier,
    clean_terminal,
    default_log_dir,
    normalize_task_id,
    read_log_tail,
)
from ..workspace import PathEscapeError, Workspace
from .registry import ToolSpec, goal_field


async def run_shell(
    workspace: Workspace,
    host: HostBridge,
    command: str,
    cwd: str | None,
) -> str:
    """执行一条前台 shell 命令，返回命令回显 + 退出码 + 清洗过的输出。"""
    if cwd:
        try:
            cwd = workspace.relative(workspace.resolve(cwd)) or "."
        except PathEscapeError as exc:
            return f"错误：{exc}"

    outcome = await host.run_command(command, cwd)
    if outcome.get("interrupted"):
        return f"$ {command}\n用户中断了命令（Ctrl-C），本 Run 继续。"
    code = outcome.get("exitCode")
    output = clean_terminal(outcome.get("output") or "").strip()
    if len(output) > 8000:
        output = output[-8000:] + "\n…（已截断）"
    reason = str(outcome.get("reason") or "").strip()
    if code is None and reason:
        return f"$ {command}\n未执行：{reason}"
    return f"$ {command}\n退出码：{code}\n```\n{output or '（无输出）'}\n```"


def safe_run_command_spec(workspace: Workspace, host: HostBridge) -> ToolSpec:
    """构造 `safe_run_command` 的 ToolSpec（handler 绑定到给定 workspace / host）。"""

    async def safe_run_command(args: dict) -> str:
        return await run_shell(workspace, host, str(args["command"]), args.get("cwd"))

    return ToolSpec(
        name="safe_run_command",
        description=(
            "在工作区执行一条 shell 命令并返回输出与退出码。列目录、搜索文件、查看 git 状态/差异、"
            "跑测试等本机工具都通过它调用（例如 `ls`、`find`、`rg`/`grep`、`git status`）；"
            "但读文件除外——一律用 read_file，不要用 `cat`/`head`/`tail`/`sed`/`awk`；"
            "搜索仍可用 rg/grep。"
            "执行前会经过 pre-tool hook 检查（如危险命令、sudo、安装/下载、git commit/push 等）；"
            "命令为什么这么写必须在 `goal` 里说清背景与原因。"
            "命令在会话终端里执行（用户可见、可中断）。"
        ),
        schema={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "完整命令行"},
                "cwd": {"type": "string", "description": "相对工作区的工作目录，可选"},
                "goal": goal_field(),
            },
            "required": ["command", "goal"],
        },
        where="host",
        permission="ask",
        handler=safe_run_command,
        tags=["shell", "search"],
        group="shell",
        timeout_s=600.0,
    )


def command_tool_specs(
    workspace: Workspace,
    host: HostBridge,
    *,
    notifier_getter: Callable[[], Notifier | None] | None = None,
    conversation_getter: Callable[[], str] | None = None,
    log_dir_getter: Callable[[], str] | None = None,
) -> list[ToolSpec]:
    """构造所有命令行相关工具（前台命令 + 后台任务）的 ToolSpec。"""

    def _notifier() -> Notifier | None:
        return notifier_getter() if notifier_getter else None

    def _conversation() -> str:
        return conversation_getter() if conversation_getter else ""

    def _pending_note(notifier: Notifier, conversation_id: str) -> str:
        pending = notifier.pending(conversation_id)
        if not pending:
            return ""
        return "、".join(f"`task:{item.id}`（{item.label}）" for item in pending)

    async def run_in_background(args: dict) -> str:
        command = str(args.get("command") or "").strip()
        if not command:
            return "错误：command 为空。"
        notifier = _notifier()
        if notifier is None:
            return "错误：后台任务未启用（内核没有配置通知器）。改用 safe_run_command。"
        conversation_id = _conversation()

        cwd: str | None = None
        cwd_arg = args.get("cwd")
        if cwd_arg:
            try:
                cwd = workspace.relative(workspace.resolve(str(cwd_arg))) or "."
            except PathEscapeError as exc:
                return f"错误：{exc}"

        pending = notifier.pending(conversation_id)
        if len(pending) >= notifier.max_pending:
            return (
                f"错误：后台任务已达上限（{notifier.max_pending}）。"
                f"先等它们结束或调用 task_cancel 终止：{_pending_note(notifier, conversation_id)}"
            )
        # 先记下「启动前」的在跑任务：create 之后再算会把本次任务算进 others，
        # 文案就变成「已启动 X……当前还有 X 在跑」，模型会以为自己重复启动了。
        others = _pending_note(notifier, conversation_id)

        label = str(args.get("label") or "").strip() or command[:60]
        log_dir = log_dir_getter() if log_dir_getter else ""
        if not log_dir:
            log_dir = default_log_dir(conversation_id)
        task_id = Notifier.new_id()
        log_path = os.path.join(log_dir, f"{task_id}.log")
        record = notifier.create(
            conversation_id,
            label=label,
            command=command,
            log_path=log_path,
            task_id=task_id,
        )

        try:
            outcome = await host.run_command(
                command,
                cwd,
                background=True,
                task_id=record.id,
                log_path=record.log_path,
            )
        except Exception as exc:  # noqa: BLE001 - 启动失败要如实回给模型
            notifier.mark(record.id, "failed", note=f"启动失败：{exc}")
            return f"错误：后台任务启动失败：{type(exc).__name__}: {exc}"

        if not outcome.get("started"):
            reason = str(outcome.get("reason") or "宿主拒绝启动")
            notifier.mark(record.id, "failed", note=reason)
            return f"错误：后台任务未启动：{reason}"

        tail = f"当前另有 {others} 在跑。" if others else ""
        return (
            f"已启动后台任务 `task:{record.id}`（{label}），日志 `{record.log_path}`。\n"
            f"任务在独立进程中运行，**不占用会话终端**（终端可继续跑前台命令）。{tail}\n"
            "它结束后会自动唤醒你并带回 exit code 与输出尾部，无需轮询；这期间可以继续做别的事。\n"
            f"需要看完整日志时调 `task_log(taskId=\"{record.id}\")`（日志位于工作区 "
            "`.agents/logs/promptbook/<会话>/processes/`）；需要停止时调 `task_cancel`。"
            "不要用 safe_run_command 重复执行同一条命令去等它。"
        )

    async def task_status(args: dict) -> str:
        notifier = _notifier()
        if notifier is None:
            return "错误：后台任务未启用。"
        conversation_id = _conversation()
        task_id = normalize_task_id(args.get("taskId"))
        if task_id:
            record = notifier.get(task_id)
            if record is None:
                known = "、".join(f"`task:{item.id}`" for item in notifier.all(conversation_id)) or "（无）"
                return f"错误：不存在任务 `{task_id}`。本会话登记过的任务：{known}。"
            records = [record]
        else:
            records = notifier.all(conversation_id)
        if not records:
            return "当前没有后台任务。"

        lines = [f"后台任务 {len(records)} 个："]
        for record in records:
            lines.append(f"- {record.summary_line()}")
            body = (record.tail or "").strip()
            if body:
                lines.append("  ```")
                lines.extend("  " + line for line in body[-800:].splitlines())
                lines.append("  ```")
        return "\n".join(lines)

    async def task_cancel(args: dict) -> str:
        notifier = _notifier()
        if notifier is None:
            return "错误：后台任务未启用。"
        conversation_id = _conversation()
        task_id = normalize_task_id(args.get("taskId"))
        records = notifier.cancel([task_id]) if task_id else notifier.cancel_all(conversation_id)
        if not records:
            return "没有需要终止的运行中后台任务。"
        for record in records:
            try:
                await host.interrupt(record.id)
            except Exception:  # noqa: BLE001 - 中断失败只影响进程回收，不影响状态
                pass
        ids = "、".join(f"`task:{record.id}`" for record in records)
        return f"已请求终止 {len(records)} 个后台任务：{ids}。"

    async def task_log(args: dict) -> str:
        """读后台任务日志的尾部。

        日志默认在 `<会话目录>/processes/<taskId>.log`（会话目录位于工作区
        `.agents/logs/promptbook/<会话>/`）。由内核直接按尾部截断读取,
        避免模型用 read_file / cat 读大文件撑爆上下文。
        """
        notifier = _notifier()
        if notifier is None:
            return "错误：后台任务未启用。"
        conversation_id = _conversation()
        task_id = normalize_task_id(args.get("taskId"))
        if not task_id:
            return "错误：缺少 taskId；先用 task_status（不传参数）列出本会话的后台任务。"
        record = notifier.get(task_id)
        if record is None:
            known = "、".join(f"`task:{item.id}`" for item in notifier.all(conversation_id)) or "（无）"
            return f"错误：不存在任务 `{task_id}`。本会话登记过的任务：{known}。"

        raw_lines = args.get("tailLines")
        try:
            tail_lines = int(raw_lines) if raw_lines is not None else 80
        except (TypeError, ValueError):
            tail_lines = 80
        tail_lines = max(1, min(tail_lines, MAX_LOG_LINES))

        if not record.log_path:
            return f"`task:{record.id}` 没有记录日志路径（启动时未落盘）。"
        try:
            body, truncated = read_log_tail(record.log_path, tail_lines)
        except FileNotFoundError:
            # 任务刚启动、shell 还没写出第一行时很常见，按「暂无输出」处理而不是报错。
            if record.running:
                return f"`task:{record.id}` 仍在运行，日志还没有内容（`{record.log_path}`）。"
            return f"错误：任务 `task:{record.id}` 的日志文件不存在：`{record.log_path}`。"
        except OSError as exc:
            return f"错误：读取日志失败（{type(exc).__name__}: {exc}）：`{record.log_path}`。"

        header = [
            f"`task:{record.id}` 日志尾部（最近 {tail_lines} 行，来自内核直读会话目录）：",
            f"- 状态：{record.summary_line()}",
        ]
        if truncated:
            header.append("- 说明：更早的内容已省略（只取尾部）")
        if not body:
            header.append("- 输出：（暂无）")
            return "\n".join(header)
        return "\n".join(header) + "\n```\n" + body + "\n```"

    return [
        safe_run_command_spec(workspace, host),
        ToolSpec(
            name="run_in_background",
            description=(
                "把耗时命令挂到后台运行，立即返回 taskId（构建、测试、长脚本用这个）。"
                "命令在独立进程中执行，**不占用会话终端**，你可以继续用 safe_run_command 跑前台命令。"
                "任务结束时系统会自动唤醒你并带回 exit code 与输出尾部，无需轮询。"
                "执行前同样经过 pre-tool hook 检查；"
                "输出写进会话目录的日志文件（工作区 `.agents/logs/promptbook/` 下），需要历史输出时用 task_log，"
                "不要用 cat/read_file 去读。"
            ),
            schema={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "完整命令行"},
                    "cwd": {"type": "string", "description": "相对工作区的工作目录，可选"},
                    "label": {"type": "string", "description": "一句话说明这个任务在做什么，可选"},
                    "goal": goal_field(),
                },
                "required": ["command", "goal"],
            },
            where="host",
            permission="ask",
            handler=run_in_background,
            tags=["shell"],
            group="shell",
            timeout_s=60.0,
        ),
        ToolSpec(
            name="task_status",
            description=(
                "查看后台任务状态与最近输出（含已完成的任务）。不传 taskId 则列出该会话的全部任务。"
                "taskId 可带可不带 `task:` 前缀。输出是验证任务结果的权威依据。"
            ),
            schema={
                "type": "object",
                "properties": {
                    "taskId": {"type": "string", "description": "任务 id（run_in_background 返回的那个），可选"},
                    "goal": goal_field(),
                },
                "required": ["goal"],
            },
            where="core",
            permission="auto",
            handler=task_status,
            tags=["shell", "read"],
            group="shell",
        ),
        ToolSpec(
            name="task_log",
            description=(
                "读取后台任务日志的尾部（内核直读会话目录，不受工作区沙箱限制）。"
                "日志位于工作区 `.agents/logs/promptbook/` 下，但可能很大；**不要**用 read_file 或 cat/safe_run_command 去读它，用这个。"
                "taskId 可带可不带 `task:` 前缀；tailLines 默认 80，最多 500。"
            ),
            schema={
                "type": "object",
                "properties": {
                    "taskId": {"type": "string", "description": "任务 id（run_in_background 返回的那个）"},
                    "tailLines": {
                        "type": "integer",
                        "description": "读末尾多少行，默认 80，上限 500",
                    },
                    "goal": goal_field(),
                },
                "required": ["taskId", "goal"],
            },
            where="core",
            permission="auto",
            handler=task_log,
            tags=["shell", "read"],
            group="shell",
        ),
        ToolSpec(
            name="task_cancel",
            description=(
                "终止后台任务（SIGTERM 整个进程组，3 秒后 SIGKILL）。"
                "不传 taskId 则终止该会话的全部运行中任务；taskId 可带可不带 `task:` 前缀。"
            ),
            schema={
                "type": "object",
                "properties": {
                    "taskId": {"type": "string", "description": "任务 id，可选（不传 = 全部）"},
                    "goal": goal_field(),
                },
                "required": ["goal"],
            },
            where="host",
            permission="ask",
            handler=task_cancel,
            tags=["shell"],
            group="shell",
        ),
    ]


__all__ = ["run_shell", "safe_run_command_spec", "command_tool_specs"]
