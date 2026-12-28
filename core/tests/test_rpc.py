"""RPC 单测：只测协议层，不打网络、不起子进程。"""

from __future__ import annotations

import io
import json

from promptbook_copilot import PROTOCOL_VERSION
from promptbook_copilot.rpc import INTERNAL_ERROR, METHOD_NOT_FOUND, RpcError, RpcPeer


def _peer() -> tuple[RpcPeer, io.StringIO]:
    out = io.StringIO()
    return RpcPeer(rfile=io.StringIO(), wfile=out), out


def test_dispatch_request_response() -> None:
    peer, out = _peer()
    peer.register("hello", lambda p: {"protocol": PROTOCOL_VERSION})

    peer._invoke({"jsonrpc": "2.0", "id": 1, "method": "hello", "params": {}})

    frame = json.loads(out.getvalue().strip())
    assert frame == {"jsonrpc": "2.0", "id": 1, "result": {"protocol": PROTOCOL_VERSION}}


def test_unknown_method_returns_error() -> None:
    peer, out = _peer()

    peer._invoke({"jsonrpc": "2.0", "id": 2, "method": "nope", "params": {}})

    frame = json.loads(out.getvalue().strip())
    assert frame["error"]["code"] == METHOD_NOT_FOUND


def test_handler_exception_is_contained() -> None:
    peer, out = _peer()

    def boom(_: dict) -> None:
        raise ValueError("炸了")

    peer.register("boom", boom)
    peer._invoke({"jsonrpc": "2.0", "id": 3, "method": "boom", "params": {}})

    frame = json.loads(out.getvalue().strip())
    assert frame["error"]["code"] == INTERNAL_ERROR
    assert "炸了" in frame["error"]["message"]


def test_notification_has_no_response() -> None:
    peer, out = _peer()
    peer.register("noop", lambda p: {"ok": True})

    peer._invoke({"jsonrpc": "2.0", "method": "noop", "params": {}})

    assert out.getvalue() == ""


def test_rpc_error_propagates_code() -> None:
    peer, out = _peer()

    def deny(_: dict) -> None:
        raise RpcError(-32000, "拒绝执行", data={"tool": "run_in_terminal"})

    peer.register("deny", deny)
    peer._invoke({"jsonrpc": "2.0", "id": 4, "method": "deny", "params": {}})

    frame = json.loads(out.getvalue().strip())
    assert frame["error"] == {
        "code": -32000,
        "message": "拒绝执行",
        "data": {"tool": "run_in_terminal"},
    }


def test_utf8_stdio_survives_emoji_on_gbk_console() -> None:
    """Windows 中文环境下 sys.stdout 默认 GBK，带 emoji 的协议帧不能炸。"""
    from promptbook_copilot.__main__ import _use_utf8_stdio

    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="gbk")
    _use_utf8_stdio([stream])

    peer = RpcPeer(rfile=io.StringIO(), wfile=stream)
    peer.notify("chat.event", {"text": "你好 👋"})

    frame = json.loads(raw.getvalue().decode("utf-8"))
    assert frame["params"]["text"] == "你好 👋"
