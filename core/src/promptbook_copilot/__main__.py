"""内核入口：stdio JSON-RPC server。

`python -m promptbook_copilot` 应能被扩展拉起，也能在终端里手工调试。
"""

from __future__ import annotations

import logging
import platform
import sys
from collections.abc import Iterable

from . import PROTOCOL_VERSION, __version__
from .config import Config
from .rpc import RpcPeer
from .session import SessionManager


def _use_utf8_stdio(streams: Iterable[object] | None = None) -> None:
    """统一把 stdio 设成 UTF-8。

    Windows 中文环境的 Python 默认按本地代码页（cp936/GBK）解编码 stdio，
    协议帧里一出现 GBK 编不了的字符（比如 emoji 👋 U+1F44B）就会
    UnicodeEncodeError —— 整次 run 因此以 error 结束。JSON-RPC 约定 UTF-8，
    扩展侧（Node）也按 UTF-8 读写，这里对齐即可。
    """
    targets = streams if streams is not None else (sys.stdin, sys.stdout, sys.stderr)
    for stream in targets:
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            pass


def _build_peer(config: Config) -> RpcPeer:
    peer = RpcPeer()
    sessions = SessionManager(peer, config)

    @peer.method("hello")
    def _hello(params: dict) -> dict:
        return {
            "protocol": PROTOCOL_VERSION,
            "coreVersion": __version__,
            "python": platform.python_version(),
            "pythonExecutable": sys.executable,
            "platform": sys.platform,
            "model": config.model,
            "baseUrl": config.base_url,
            "hasApiKey": config.has_key,
            "workspace": config.workspace,
            "toolScope": sessions.policy_name,
            "tools": sessions.tool_names(),
            "agent": config.agent,
            "maxSteps": config.max_steps,
            "maxToolCalls": config.max_tool_calls,
            "contextTokens": config.context_tokens,
            "contextTargetTokens": config.context_target_tokens,
            "contextWindowTokens": config.context_window_tokens,
            "routerMode": config.router_mode,
            "reasoningEffort": config.reasoning_effort,
        }

    @peer.method("ping")
    def _ping(params: dict) -> dict:
        return {"pong": True, "echo": params}

    @peer.method("agent.validate")
    def _agent_validate(params: dict) -> dict:
        return sessions.validate(params)

    @peer.method("prompt.inspect")
    def _inspect(params: dict) -> dict:
        return sessions.inspect(params)

    @peer.method("session.paths")
    def _session_paths(params: dict) -> dict:
        return sessions.session_paths(params)

    @peer.method("session.transcript")
    def _session_transcript(params: dict) -> dict:
        return sessions.transcript(params)

    @peer.method("session.list")
    def _session_list(params: dict) -> dict:
        return sessions.list_sessions(params)

    @peer.method("session.rename")
    def _session_rename(params: dict) -> dict:
        return sessions.rename_session(params)

    @peer.method("session.delete")
    def _session_delete(params: dict) -> dict:
        return sessions.delete_session(params)

    @peer.method("session.load")
    def _session_load(params: dict) -> dict:
        return sessions.load_session(params)

    @peer.method("session.reasoning")
    def _session_reasoning(params: dict) -> dict:
        return sessions.load_session_reasoning(params)

    @peer.method("chat.start")
    def _chat_start(params: dict) -> dict:
        return sessions.start(params)

    @peer.method("chat.cancel")
    def _chat_cancel(params: dict) -> dict:
        return sessions.cancel(params)

    @peer.method("task.event")
    def _task_event(params: dict) -> dict:
        """宿主后台任务完成回调（内核 ← 扩展）。"""
        return sessions.task_event(params)

    @peer.method("run.resume")
    def _run_resume(params: dict) -> dict:
        return sessions.resume(params)

    return peer


def main() -> int:
    _use_utf8_stdio()
    # 日志走 stderr：stdout 是协议通道，绝不能污染
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="[core] %(levelname)s %(name)s: %(message)s",
    )
    log = logging.getLogger("promptbook_copilot")
    config = Config.from_env()
    log.info(
        "core %s 启动，protocol=%s，python=%s，model=%s，key=%s",
        __version__,
        PROTOCOL_VERSION,
        platform.python_version(),
        config.model,
        "已配置" if config.has_key else "缺失",
    )
    if not config.has_key:
        log.warning("未配置 API Key，chat.start 会直接报错")

    _build_peer(config).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
