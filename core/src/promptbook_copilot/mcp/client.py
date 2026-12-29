"""MCP 客户端：把 `.agents/mcp/*.json` 里的 server 接成 `mcp__<server>__<tool>` 工具。

- 连接放在一条专用的后台事件循环线程里（启动 / list_tools 是同 loop 的 task）；
  同一台 server 的长连接跨 Run 复用，配置（指纹）变了才重连。
- 工具名 `mcp__<server>__<tool>`，归 `mcp` 组（`tools: [mcp]` 能选到）。
- server 启动失败 → 该 server 的工具整体下线，warning 由调用方（SessionManager）展示。
"""

from __future__ import annotations

import asyncio
import copy
import logging
import re
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from ..conventions.mcp import McpServerSpec
from ..tools.registry import ToolSpec, goal_field

log = logging.getLogger("promptbook_copilot.mcp")

MCP_TOOL_PREFIX = "mcp__"
DEFAULT_START_TIMEOUT_S = 20.0
DEFAULT_CALL_TIMEOUT_S = 120.0
_TOOL_NAME_MAX = 64
_BAD_CHARS = re.compile(r"[^A-Za-z0-9_-]")


def _slug(text: str) -> str:
    return _BAD_CHARS.sub("_", text).strip("_") or "_"


def build_tool_name(server: str, tool: str) -> str:
    """`mcp__<server>__<tool>`，并裁到 OpenAI 函数名 64 字符上限。"""
    return f"{MCP_TOOL_PREFIX}{_slug(server)}__{_slug(tool)}"[:_TOOL_NAME_MAX]


@dataclass(frozen=True)
class McpToolInfo:
    server: str
    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)

    @property
    def tool_name(self) -> str:
        return build_tool_name(self.server, self.name)


def _tool_info(server: str, tool: Any) -> McpToolInfo:
    schema = getattr(tool, "input_schema", None) or {}
    return McpToolInfo(
        server=server,
        name=str(getattr(tool, "name", "")),
        description=str(getattr(tool, "description", "") or ""),
        input_schema=dict(schema) if isinstance(schema, dict) else {},
    )


def render_call_result(result: Any) -> str:
    """把 MCP `CallToolResult.content` 渲染成一段文本给模型。"""
    parts: list[str] = []
    for block in getattr(result, "content", None) or []:
        kind = getattr(block, "type", "")
        if kind == "text":
            parts.append(str(getattr(block, "text", "")))
        elif kind == "image":
            parts.append(f"[image: {getattr(block, 'mime_type', '') or 'unknown'}]")
        elif kind == "resource":
            resource = getattr(block, "resource", None)
            text = getattr(resource, "text", None)
            if text:
                parts.append(str(text))
            else:
                parts.append(f"[resource: {getattr(resource, 'uri', '')}]")
        elif kind == "resource_link":
            parts.append(f"[resource: {getattr(block, 'uri', '')}]")
        else:
            parts.append(str(block))
    text = "\n".join(part for part in parts if part)
    if not text:
        structured = getattr(result, "structured_content", None)
        if structured is not None:
            import json

            text = json.dumps(structured, ensure_ascii=False)
    if getattr(result, "is_error", False):
        return f"错误：MCP 工具返回错误：{text or '(无输出)'}"
    return text or "(无输出)"


@asynccontextmanager
async def _transport(spec: McpServerSpec) -> AsyncIterator[tuple[Any, Any]]:
    """按 spec 选 MCP SDK 的传输层，yield (read, write)。"""
    if spec.type == "stdio":
        from mcp import StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(
            command=spec.command,
            args=list(spec.args),
            env=dict(spec.env) or None,
            cwd=spec.cwd or None,
        )
        async with stdio_client(params) as streams:
            yield streams
        return

    if spec.type == "sse":
        from mcp.client.sse import sse_client

        async with sse_client(spec.url, headers=dict(spec.headers) or None) as streams:
            yield streams
        return

    from mcp.client.streamable_http import (
        create_mcp_http_client,
        streamable_http_client,
    )

    async with (
        create_mcp_http_client(headers=dict(spec.headers) or None) as client,
        streamable_http_client(spec.url, http_client=client) as streams,
    ):
        yield streams


class _Connection:
    """一台 server 的长连接：整个生命周期都在 mcp 事件循环的同一个 task 里。"""

    def __init__(self, spec: McpServerSpec) -> None:
        self.spec = spec
        self.signature = spec.fingerprint
        self.tools: list[McpToolInfo] = []
        self.error = ""
        self.requests: asyncio.Queue[Any] | None = None
        self.ready: asyncio.Future[None] | None = None
        self.task: asyncio.Task[None] | None = None

    def launch(self) -> None:
        loop = asyncio.get_running_loop()
        self.requests = asyncio.Queue()
        self.ready = loop.create_future()
        self.task = loop.create_task(self._serve(), name=f"mcp-{self.spec.name}")

    async def _serve(self) -> None:
        from mcp import ClientSession

        try:
            async with _transport(self.spec) as (read, write):  # noqa: SIM117
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    self.tools = [_tool_info(self.spec.name, tool) for tool in listed.tools]
                    if self.ready is not None and not self.ready.done():
                        self.ready.set_result(None)
                    assert self.requests is not None
                    while True:
                        item = await self.requests.get()
                        if item is None:
                            break
                        name, arguments, future = item
                        try:
                            result = await session.call_tool(name, arguments)
                        except Exception as exc:  # 传输层故障 → 回给调用方
                            if not future.done():
                                future.set_exception(exc)
                            raise
                        if not future.done():
                            future.set_result(render_call_result(result))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 启动/连接失败 → 记在 ready 上
            self.error = f"{type(exc).__name__}: {exc}"
            if self.ready is not None and not self.ready.done():
                self.ready.set_exception(exc)
            self.fail_pending(exc)

    def fail_pending(self, exc: BaseException) -> None:
        queue = self.requests
        if queue is None:
            return
        while not queue.empty():
            try:
                item = queue.get_nowait()
            except asyncio.QueueEmpty:  # pragma: no cover
                break
            if item is None:
                continue
            future = item[2]
            if not future.done():
                future.set_exception(exc)


class McpManager:
    """MCP 连接管理器：专用事件循环线程 + 每台 server 一个长连接 task。"""

    def __init__(
        self,
        *,
        start_timeout_s: float = DEFAULT_START_TIMEOUT_S,
        call_timeout_s: float = DEFAULT_CALL_TIMEOUT_S,
    ) -> None:
        self._start_timeout_s = start_timeout_s
        self._call_timeout_s = call_timeout_s
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._conns: dict[str, _Connection] = {}
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- 线程/循环

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is None:
                loop = asyncio.new_event_loop()
                thread = threading.Thread(target=loop.run_forever, name="mcp-loop", daemon=True)
                thread.start()
                self._loop = loop
                self._thread = thread
            return self._loop

    # ---------------------------------------------------------------- 同步配置

    def sync(self, servers: dict[str, McpServerSpec]) -> list[str]:
        """把连接集合同步到配置；返回启动/连接失败的 warning 文案。

        新增 → 启动并 list_tools；配置指纹变了 → 断开重连；消失 → 断开。
        失败的 server 不留在连接表里，下次 sync 会重试。
        """
        loop = self._ensure_loop()
        try:
            future = asyncio.run_coroutine_threadsafe(self._sync(servers), loop)
            return future.result(timeout=self._start_timeout_s + 15)
        except Exception as exc:  # 不让 MCP 故障打挂会话
            log.warning("MCP 同步失败", exc_info=True)
            return [f"MCP 同步失败：{type(exc).__name__}: {exc}"]

    async def _sync(self, servers: dict[str, McpServerSpec]) -> list[str]:
        warnings: list[str] = []
        for name, conn in list(self._conns.items()):
            spec = servers.get(name)
            if spec is None or conn.signature != spec.fingerprint:
                await self._shutdown(conn)
                del self._conns[name]
                continue
            if conn.task is None or conn.task.done():
                warnings.append(
                    f"MCP server `{name}` 连接已断开：{conn.error or '进程退出'}"
                )
                await self._shutdown(conn)
                del self._conns[name]

        fresh: list[_Connection] = []
        for name, spec in servers.items():
            if name in self._conns:
                continue
            conn = _Connection(spec)
            conn.launch()
            self._conns[name] = conn
            fresh.append(conn)

        if fresh:
            ready = [conn.ready for conn in fresh if conn.ready is not None]
            await asyncio.wait(ready, timeout=self._start_timeout_s)
            for conn in fresh:
                exc: BaseException | None = None
                if conn.ready is not None and conn.ready.done() and not conn.ready.cancelled():
                    exc = conn.ready.exception()
                if conn.ready is not None and conn.ready.done() and exc is None:
                    continue
                error = conn.error or (str(exc) if exc else f"启动超时（{self._start_timeout_s:g}s）")
                warnings.append(f"MCP server `{conn.spec.name}` 启动失败：{error}")
                await self._shutdown(conn)
                self._conns.pop(conn.spec.name, None)
        return warnings

    async def _shutdown(self, conn: _Connection) -> None:
        task = conn.task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                log.debug("MCP 连接任务已取消")
            except Exception:
                log.debug("MCP 连接关闭出错", exc_info=True)
        conn.fail_pending(RuntimeError("MCP 连接已关闭"))

    # ---------------------------------------------------------------- 查询与调用

    def has_connections(self) -> bool:
        return bool(self._conns)

    def tool_infos(self) -> list[McpToolInfo]:
        out: list[McpToolInfo] = []
        for conn in list(self._conns.values()):
            if conn.task is not None and not conn.task.done():
                out.extend(conn.tools)
        return out

    async def call(self, server: str, tool: str, arguments: dict[str, Any]) -> str:
        loop = self._loop
        if loop is None or loop.is_closed():
            raise RuntimeError("MCP 管理器未启动")
        future = asyncio.run_coroutine_threadsafe(self._call(server, tool, arguments), loop)
        return await asyncio.wrap_future(future)

    async def _call(self, server: str, tool: str, arguments: dict[str, Any]) -> str:
        conn = self._conns.get(server)
        if conn is None or conn.requests is None:
            raise RuntimeError(f"MCP server `{server}` 未连接")
        if conn.task is None or conn.task.done():
            raise RuntimeError(f"MCP server `{server}` 连接已断开：{conn.error or '进程退出'}")
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        await conn.requests.put((tool, arguments, future))
        try:
            return await asyncio.wait_for(future, timeout=self._call_timeout_s)
        except TimeoutError as exc:
            raise RuntimeError(f"MCP 工具调用超时（{self._call_timeout_s:g}s）") from exc

    # ---------------------------------------------------------------- 关闭

    def close(self) -> None:
        loop = self._loop
        if loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self._close_all(), loop).result(timeout=5)
        except Exception:  # 关闭失败不影响退出
            log.debug("关闭 MCP 连接失败", exc_info=True)
        loop.call_soon_threadsafe(loop.stop)
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2)
        self._loop = None
        self._thread = None

    async def _close_all(self) -> None:
        for conn in list(self._conns.values()):
            await self._shutdown(conn)
        self._conns.clear()


# ---------------------------------------------------------------- ToolSpec 适配


def _tool_schema(info: McpToolInfo) -> dict[str, Any]:
    raw = info.input_schema if isinstance(info.input_schema, dict) else {}
    schema = copy.deepcopy(raw) if raw else {}
    if not isinstance(schema.get("properties"), dict):
        schema["properties"] = {}
    schema.setdefault("type", "object")
    if "goal" not in schema["properties"]:
        schema["properties"]["goal"] = goal_field()
    required = schema.get("required")
    if isinstance(required, list):
        if "goal" not in required:
            schema["required"] = [*required, "goal"]
    else:
        schema["required"] = ["goal"]
    return schema


def mcp_tool_specs(manager: McpManager) -> list[ToolSpec]:
    """把当前已连接的 MCP 工具包成未注册的 ToolSpec（名字 `mcp__<server>__<tool>`）。"""
    specs: list[ToolSpec] = []
    seen: set[str] = set()
    for info in manager.tool_infos():
        name = info.tool_name
        if name in seen:
            continue
        seen.add(name)
        server, tool = info.server, info.name

        async def handler(
            arguments: dict[str, Any], _server: str = server, _tool: str = tool
        ) -> str:
            payload = {key: value for key, value in arguments.items() if key != "goal"}
            return await manager.call(_server, _tool, payload)

        description = info.description.strip() or f"MCP server `{server}` 的工具 `{tool}`"
        specs.append(
            ToolSpec(
                name=name,
                description=f"[MCP {server}] {description}",
                schema=_tool_schema(info),
                where="core",
                permission="auto",
                handler=handler,
                tags=["mcp"],
                group="mcp",
            )
        )
    return specs


__all__ = [
    "MCP_TOOL_PREFIX",
    "McpManager",
    "McpToolInfo",
    "build_tool_name",
    "mcp_tool_specs",
    "render_call_result",
]
