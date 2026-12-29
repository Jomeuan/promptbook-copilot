"""MCP：`.agents/mcp/*.json` 配置解析 + stdio 连接 + `mcp__<server>__<tool>` 工具注册。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from promptbook_copilot.config import Config
from promptbook_copilot.conventions import ConventionError, load_conventions
from promptbook_copilot.conventions.mcp import McpServerSpec, load_mcp_config
from promptbook_copilot.mcp import McpManager, build_tool_name, mcp_tool_specs
from promptbook_copilot.sessions import SessionManager
from promptbook_copilot.tools.registry import ToolRegistry, policy_for

SERVER = Path(__file__).with_name("_mcp_test_server.py")


class _Peer:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def notify(self, method: str, params: Any = None) -> None:
        self.events.append(params)


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _stdio_spec(name: str = "t") -> McpServerSpec:
    return McpServerSpec(name=name, type="stdio", command=sys.executable, args=(str(SERVER),))


def _session_config(workspace: Path) -> Config:
    return Config(
        api_key="test",
        base_url="https://example.invalid",
        model="fake",
        max_steps=4,
        max_tool_calls=10,
        temperature=0,
        workspace=str(workspace),
        tool_scope="standard",
        agent="default",
        sessions_dir=str(workspace / "sessions"),
        router_mode="off",
    )


def _default_agent(root: Path, tools: str = "[read, mcp]") -> None:
    _write(
        root,
        ".agents/agents/default.agent.md",
        f"---\nname: default\ndescription: 测试\ntools: {tools}\n---\n你是助手。\n",
    )


# ---------------------------------------------------------------- 配置解析


def test_load_mcp_config_precedence_and_substitution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PB_TEST_TOKEN", "s3cret")
    # 只认 .agents/mcp/ 目录：.vscode/mcp.json 与 .agents/mcp.json 都是干扰项，必须被忽略
    _write(
        tmp_path,
        ".vscode/mcp.json",
        json.dumps(
            {
                "servers": {
                    "shared": {"command": "old"},
                    "vs": {"type": "http", "url": "https://vs.example/mcp"},
                }
            }
        ),
    )
    _write(
        tmp_path,
        ".agents/mcp.json",
        json.dumps({"servers": {"legacy": {"command": "old"}}}),
    )
    _write(
        tmp_path,
        ".agents/mcp/a-base.json",
        json.dumps(
            {
                "servers": {
                    "shared": {"command": "old"},
                    "docs": {"type": "http", "url": "${workspaceFolder}/mcp"},
                }
            }
        ),
    )
    _write(
        tmp_path,
        ".agents/mcp/extra.json",
        json.dumps(
            {
                "command": "run",
                "args": ["${workspaceFolder}/a.py"],
                "env": {"TOKEN": "${env:PB_TEST_TOKEN}"},
            }
        ),
    )
    _write(
        tmp_path,
        ".agents/mcp/z-override.json",
        json.dumps({"servers": {"shared": {"command": "new"}}}),
    )

    config = load_mcp_config(str(tmp_path))
    root = os.path.realpath(tmp_path)

    assert set(config.servers) == {"shared", "docs", "extra"}
    assert config.servers["shared"].command == "new"  # 按文件名排序后读的覆盖先读的
    assert config.servers["docs"].url == f"{root}/mcp"
    assert config.servers["extra"].name == "extra"  # 文件名就是 server 名
    assert config.servers["extra"].args == (f"{root}/a.py",)
    assert config.servers["extra"].env == {"TOKEN": "s3cret"}
    assert config.servers["extra"].type == "stdio"
    assert "vs" not in config.servers  # .vscode/mcp.json 不兼容，整份被忽略
    assert "legacy" not in config.servers  # .agents/mcp.json 也不再读


def test_load_mcp_config_ignores_vscode_mcp_json(tmp_path: Path) -> None:
    _write(tmp_path, ".vscode/mcp.json", json.dumps({"servers": {"vs": {"command": "echo"}}}))

    config = load_mcp_config(str(tmp_path))

    assert config.servers == {}


def test_load_mcp_config_ignores_legacy_agents_mcp_json(tmp_path: Path) -> None:
    _write(tmp_path, ".agents/mcp.json", json.dumps({"servers": {"legacy": {"command": "echo"}}}))

    config = load_mcp_config(str(tmp_path))

    assert config.servers == {}


def test_load_mcp_config_accepts_jsonc_comments_and_trailing_commas(tmp_path: Path) -> None:
    _write(
        tmp_path,
        ".agents/mcp/t.json",
        '\n{\n  // 注释\n  "servers": {\n    "t": {"type": "stdio", "command": "python", "args": [],},\n  },\n}\n',
    )

    config = load_mcp_config(str(tmp_path))

    assert config.servers["t"].command == "python"


def test_load_mcp_config_requires_servers(tmp_path: Path) -> None:
    _write(tmp_path, ".agents/mcp/bad.json", '{"nope": true}')

    with pytest.raises(ConventionError) as info:
        load_mcp_config(str(tmp_path))

    assert ".agents/mcp/bad.json" in str(info.value)


def test_load_mcp_config_stdio_requires_command(tmp_path: Path) -> None:
    _write(tmp_path, ".agents/mcp/t.json", json.dumps({"servers": {"t": {"type": "stdio"}}}))

    with pytest.raises(ConventionError):
        load_mcp_config(str(tmp_path))


def test_load_conventions_includes_mcp_servers_and_errors(tmp_path: Path) -> None:
    _default_agent(tmp_path)
    _write(
        tmp_path,
        ".agents/mcp/t.json",
        json.dumps({"servers": {"t": {"type": "stdio", "command": "python"}}}),
    )

    bundle = load_conventions(str(tmp_path))

    assert bundle.errors == []
    assert list(bundle.mcp) == ["t"]

    _write(tmp_path, ".agents/mcp/t.json", "{not json")
    broken = load_conventions(str(tmp_path))

    assert any("JSON 解析失败" in item.message for item in broken.errors)


# ---------------------------------------------------------------- 连接与调用


def test_mcp_manager_lists_and_calls_stdio_tools() -> None:
    manager = McpManager(start_timeout_s=30)
    try:
        assert manager.sync({"t": _stdio_spec()}) == []
        assert sorted(info.name for info in manager.tool_infos()) == ["add", "echo", "explode"]
        assert asyncio.run(manager.call("t", "echo", {"text": "hello"})) == "hello"
        assert asyncio.run(manager.call("t", "add", {"a": 2, "b": 3})) == "5"
    finally:
        manager.close()


def test_mcp_tool_specs_are_mcp_group_and_strip_goal() -> None:
    manager = McpManager(start_timeout_s=30)
    try:
        manager.sync({"t": _stdio_spec()})
        specs = mcp_tool_specs(manager)

        assert {spec.name for spec in specs} == {"mcp__t__echo", "mcp__t__add", "mcp__t__explode"}
        assert all(spec.group == "mcp" and "mcp" in spec.tags for spec in specs)

        registry = ToolRegistry(policy_for("standard"))
        for spec in specs:
            registry.register(spec)

        echo = registry.get("mcp__t__echo")
        assert echo is not None
        assert "goal" in echo.schema["properties"]
        assert asyncio.run(registry.invoke("mcp__t__echo", {"text": "hi", "goal": "验证"})) == "hi"
    finally:
        manager.close()


def test_mcp_manager_warns_on_start_failure() -> None:
    manager = McpManager(start_timeout_s=5)
    try:
        warnings = manager.sync(
            {"bad": McpServerSpec(name="bad", type="stdio", command="definitely-not-a-command-xyz")}
        )
        assert len(warnings) == 1
        assert "`bad`" in warnings[0] and "启动失败" in warnings[0]
        assert manager.tool_infos() == []
    finally:
        manager.close()


def test_build_tool_name_sanitizes_invalid_chars() -> None:
    assert build_tool_name("my.server", "do.thing") == "mcp__my_server__do_thing"


# ---------------------------------------------------------------- SessionManager 集成


def test_session_inspect_lists_mcp_tools(tmp_path: Path) -> None:
    _default_agent(tmp_path)
    _write(
        tmp_path,
        ".agents/mcp/t.json",
        json.dumps(
            {"servers": {"t": {"type": "stdio", "command": sys.executable, "args": [str(SERVER)]}}}
        ),
    )
    sessions = SessionManager(_Peer(), _session_config(tmp_path))  # type: ignore[arg-type]
    try:
        result = sessions.inspect({"agent": "default", "prompt": "hi"})

        assert result["ok"] is True
        assert "mcp__t__echo" in result["toolNames"]
        assert result["mcpServers"] == ["t"]
        assert any(tool["function"]["name"] == "mcp__t__echo" for tool in result["tools"])
    finally:
        sessions._mcp.close()


def test_session_inspect_warns_when_mcp_server_fails(tmp_path: Path) -> None:
    _default_agent(tmp_path)
    _write(
        tmp_path,
        ".agents/mcp/t.json",
        json.dumps({"servers": {"t": {"type": "stdio", "command": "definitely-not-a-command-xyz"}}}),
    )
    sessions = SessionManager(_Peer(), _session_config(tmp_path))  # type: ignore[arg-type]
    try:
        result = sessions.inspect({"agent": "default", "prompt": "hi"})

        assert result["ok"] is True
        assert any("启动失败" in warning for warning in result["warnings"])
        assert "mcp__t__echo" not in result["toolNames"]
    finally:
        sessions._mcp.close()
