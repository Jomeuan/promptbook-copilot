"""最小 JSON-RPC 2.0 over NDJSON 实现（stdio）。

约定：
- **stdout 只写协议帧**，一行一条 JSON；任何调试输出必须走 stderr。
- 双向对等：既能被扩展调用（扩展 → 内核），也能反过来调用扩展（内核 → 扩展，如 apply_edit）。
  当前先实现服务端（处理 request）与客户端（发 request 并等 response）两半，宿主侧工具后续接入。
"""

from __future__ import annotations

import json
import logging
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, IO

log = logging.getLogger("promptbook_copilot.rpc")

Handler = Callable[[dict[str, Any]], Any]

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INTERNAL_ERROR = -32603


class RpcError(Exception):
    """业务错误：会被序列化成 JSON-RPC error 返回给调用方。"""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class RpcPeer:
    """一行一条 JSON 的对等 RPC 端点。

    读循环在独立线程里跑；`request()` 是阻塞式，供同一进程内的同步代码使用。
    """

    def __init__(self, rfile: IO[str] | None = None, wfile: IO[str] | None = None) -> None:
        self._rfile = rfile or sys.stdin
        self._wfile = wfile or sys.stdout
        self._handlers: dict[str, Handler] = {}
        self._pending: dict[int, dict[str, Any]] = {}
        self._next_id = 0
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._closed = False
        self._thread: threading.Thread | None = None
        # handler 在线程池里跑：读循环只做解析与分发，永不被业务阻塞
        self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="rpc")

    # ---------- 注册 ----------

    def register(self, method: str, handler: Handler) -> None:
        self._handlers[method] = handler

    def method(self, name: str) -> Callable[[Handler], Handler]:
        def deco(fn: Handler) -> Handler:
            self.register(name, fn)
            return fn

        return deco

    # ---------- 写入 ----------

    def _write(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._wfile.write(line + "\n")
            self._wfile.flush()

    def notify(self, method: str, params: Any = None) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method: str, params: Any = None, timeout: float = 30.0) -> Any:
        """向对端发请求并阻塞等待结果（供同步代码调用）。"""
        with self._lock:
            self._next_id += 1
            req_id = self._next_id
            slot: dict[str, Any] = {}
            self._pending[req_id] = slot

        self._write({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})

        with self._cv:
            if not self._cv.wait_for(lambda: "done" in slot, timeout=timeout):
                self._pending.pop(req_id, None)
                raise TimeoutError(f"rpc {method} 超时（{timeout}s）")

        if "error" in slot["done"]:
            err = slot["done"]["error"]
            raise RpcError(err.get("code", INTERNAL_ERROR), err.get("message", "rpc error"), err.get("data"))
        return slot["done"].get("result")

    # ---------- 读循环 ----------

    def _dispatch(self, msg: dict[str, Any]) -> None:
        """读循环里调用。**必须非阻塞**：handler 一律甩进线程池。

        否则「内核在 handler 里 request 扩展」会死锁——读循环正卡在等扩展回包。
        """
        if "id" in msg and ("result" in msg or "error" in msg):
            self._resolve(msg)
            return

        method = msg.get("method")
        if not isinstance(method, str):
            log.error("收到不合规消息: %r", msg)
            return

        self._executor.submit(self._invoke, msg)

    def _resolve(self, msg: dict[str, Any]) -> None:
        req_id = msg["id"]
        with self._cv:
            slot = self._pending.pop(req_id, None)
            if slot is not None:
                slot["done"] = msg
                self._cv.notify_all()

    def _invoke(self, msg: dict[str, Any]) -> None:
        method = msg["method"]
        params = msg.get("params") or {}
        req_id = msg.get("id")

        handler = self._handlers.get(method)
        if handler is None:
            if req_id is not None:
                self._write(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": METHOD_NOT_FOUND, "message": f"未注册的方法: {method}"},
                    }
                )
            else:
                log.warning("忽略未知通知: %s", method)
            return

        try:
            result = handler(params)
        except RpcError as exc:
            if req_id is not None:
                self._write(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": exc.code, "message": exc.message, "data": exc.data},
                    }
                )
            return
        except Exception as exc:  # noqa: BLE001 - 兜住所有异常，绝不让读循环挂掉
            log.exception("handler %s 失败", method)
            if req_id is not None:
                self._write(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": INTERNAL_ERROR, "message": str(exc)},
                    }
                )
            return

        if req_id is not None:  # 通知不回包
            self._write({"jsonrpc": "2.0", "id": req_id, "result": result})

    def serve_forever(self) -> None:
        for raw in self._rfile:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                log.error("JSON 解析失败: %s | %r", exc, line[:200])
                continue
            if isinstance(msg, dict):
                self._dispatch(msg)
            elif isinstance(msg, list):  # batch
                for item in msg:
                    if isinstance(item, dict):
                        self._dispatch(item)
        self._closed = True
        log.info("stdin 关闭，RPC 退出")

    def serve_in_thread(self) -> threading.Thread:
        self._thread = threading.Thread(target=self.serve_forever, name="rpc-reader", daemon=True)
        self._thread.start()
        return self._thread


def _example() -> None:  # 手动冒烟用：echo 一帧就退出
    peer = RpcPeer()
    peer.request("ping", {"hi": 1})


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    _example()
