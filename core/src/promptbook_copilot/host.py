"""宿主桥：内核反向调用扩展的能力。

只有 TS 能做的事（写文件走 WorkspaceEdit、开 diff、跑终端）都从这里过。
`peer.request` 是阻塞的，所以在线程里调用，不阻塞事件循环。
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

from .rpc import RpcError, RpcPeer


class HostBridge:
    def __init__(self, peer: RpcPeer) -> None:
        self._peer = peer
        self._local = threading.local()
        self._conversation_id = ""

    def set_conversation(self, conversation_id: str) -> None:
        """会话终端按 `conversationId` 复用；并发会话靠线程局部隔离。"""
        self._conversation_id = conversation_id
        self._local.conversation_id = conversation_id

    def clear_conversation(self) -> None:
        if hasattr(self._local, "conversation_id"):
            del self._local.conversation_id

    @property
    def conversation_id(self) -> str:
        value = getattr(self._local, "conversation_id", "")
        return str(value or self._conversation_id)

    async def call(self, method: str, params: dict[str, Any], timeout: float = 180.0) -> Any:
        return await asyncio.to_thread(self._peer.request, method, params, timeout)

    async def write_file(self, path: str, content: str) -> dict[str, Any]:
        return await self.call(
            "host.write_file",
            {"path": path, "content": content, "conversationId": self.conversation_id},
        )

    async def delete_file(self, path: str) -> dict[str, Any]:
        return await self.call(
            "host.delete_file",
            {"path": path, "conversationId": self.conversation_id},
        )

    async def run_command(
        self,
        command: str,
        cwd: str | None = None,
        *,
        background: bool = False,
        task_id: str = "",
        log_path: str = "",
    ) -> dict[str, Any]:
        """会话终端执行（`host.terminal.exec`）。

        优先走终端：用户能看到、能接管、能 Ctrl-C；服务端返回 `interrupted`。
        扩展侧不可用时，回退到旧方法名，保证手工调试仍能跑。

        `background=True` 时扩展应立即返回 `{started: true}`，命令在会话终端里继续跑，
        输出 tee 到 `log_path`；结束时扩展反向调 `task.event` 通知内核（§13）。
        此时**不能**回退到旧的阻塞方法，否则「后台」变成「前台」。
        """
        params: dict[str, Any] = {
            "conversationId": self._conversation_id,
            "command": command,
            "cwd": cwd,
        }
        if background:
            params.update({"background": True, "taskId": task_id, "logPath": log_path})
        try:
            return await self.call("host.terminal.exec", params, timeout=600.0)
        except RpcError as exc:
            if exc.code != -32601:  # METHOD_NOT_FOUND → 旧扩展
                raise
            if background:
                return {"started": False, "reason": "宿主不支持后台任务（请更新扩展）"}
        return await self.call("host.run_command", {"command": command, "cwd": cwd}, timeout=600.0)

    async def interrupt(self, task_id: str = "") -> dict[str, Any]:
        params: dict[str, Any] = {"conversationId": self._conversation_id}
        if task_id:
            params["taskId"] = task_id
        return await self.call("host.terminal.interrupt", params, timeout=10.0)


__all__ = ["HostBridge", "RpcError"]
