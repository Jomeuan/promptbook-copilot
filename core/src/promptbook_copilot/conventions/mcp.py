"""工作区级 MCP server 配置：`.agents/mcp.json` 与 `.agents/mcp/*.json`。

键位沿用 VS Code 的 `mcp.json`（`{"servers": {...}}`）：

```json
{
  "servers": {
    "playwright": {"type": "stdio", "command": "npx", "args": ["-y", "@playwright/mcp@latest"]},
    "docs": {"type": "http", "url": "https://example.com/mcp",
             "headers": {"Authorization": "Bearer ${env:DOCS_TOKEN}"}}
  }
}
```

优先级（高 → 低）：`.agents/mcp/*.json` → `.agents/mcp.json` → `.vscode/mcp.json`，
同名 server 按名字覆盖。`.agents/mcp/<name>.json` 可以直接写一个 server 对象
（名字取 `name` 字段，缺省用文件名）。
"""

from __future__ import annotations

import glob
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

from .errors import ConventionError

_ENV_REF = re.compile(r"\$\{env:([A-Za-z_][A-Za-z0-9_]*)\}")
_FOLDER_REF = re.compile(r"\$\{(?:workspaceFolder|workspaceRoot)\}")
_HTTP_TYPES = {"http", "streamable-http", "streamable_http", "streamablehttp"}


@dataclass(frozen=True)
class McpServerSpec:
    """一个 MCP server 的连接配置（stdio 或 http/sse）。"""

    name: str
    type: str = "stdio"
    command: str = ""
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    cwd: str = ""
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    path: str = ""

    @property
    def fingerprint(self) -> str:
        """配置指纹：变了才重连。"""
        return json.dumps(
            {
                "type": self.type,
                "command": self.command,
                "args": list(self.args),
                "env": self.env,
                "cwd": self.cwd,
                "url": self.url,
                "headers": self.headers,
            },
            sort_keys=True,
            ensure_ascii=False,
        )


@dataclass
class McpConfig:
    servers: dict[str, McpServerSpec] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _strip_jsonc(text: str) -> str:
    """把 JSONC（`//`、`/* */` 注释与尾随逗号）改成合法 JSON；保留换行，行号不变。"""
    chars = list(text)
    n = len(chars)
    in_string = False
    i = 0
    while i < n:
        ch = chars[i]
        if in_string:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue
        if ch == "/" and i + 1 < n and chars[i + 1] == "/":
            while i < n and chars[i] != "\n":
                chars[i] = " "
                i += 1
            continue
        if ch == "/" and i + 1 < n and chars[i + 1] == "*":
            chars[i] = chars[i + 1] = " "
            i += 2
            while i + 1 < n and not (chars[i] == "*" and chars[i + 1] == "/"):
                if chars[i] != "\n":
                    chars[i] = " "
                i += 1
            if i + 1 < n:
                chars[i] = chars[i + 1] = " "
                i += 2
            continue
        i += 1

    # 尾随逗号：`,` 后（跳过空白）是 `}` 或 `]` → 换成空格。
    in_string = False
    i = 0
    while i < n:
        ch = chars[i]
        if in_string:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and chars[j] in " \t\r\n":
                j += 1
            if j < n and chars[j] in "}]":
                chars[i] = " "
        i += 1
    return "".join(chars)


def _read_json(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:  # pragma: no cover - 竞态下文件消失
        raise ConventionError(f"读取 MCP 配置失败：{exc}", path=path) from exc
    try:
        return json.loads(_strip_jsonc(text))
    except json.JSONDecodeError as exc:
        raise ConventionError(
            f"JSON 解析失败：{exc.msg}", path=path, line=exc.lineno
        ) from exc


def _string_tuple(value: Any, *, field_name: str, path: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConventionError(f"`{field_name}` 必须是字符串数组", path=path)
    return tuple(value)


def _string_map(value: Any, *, field_name: str, path: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    ):
        raise ConventionError(f"`{field_name}` 必须是字符串到字符串的对象", path=path)
    return dict(value)


def _substitute(text: str, workspace: str, *, path: str, warnings: list[str]) -> str:
    def _env(match: re.Match[str]) -> str:
        name = match.group(1)
        value = os.environ.get(name, "")
        if not value:
            warnings.append(f"MCP 配置引用了未设置的环境变量 ${{env:{name}}}（{path}）")
        return value

    return _FOLDER_REF.sub(lambda _match: workspace, _ENV_REF.sub(_env, text))


def _parse_server(
    name: str, raw: Any, *, path: str, workspace: str, warnings: list[str]
) -> McpServerSpec:
    if not isinstance(raw, dict):
        raise ConventionError(f"MCP server `{name}` 的配置必须是对象", path=path)

    kind = str(raw.get("type") or "").strip().lower()
    if not kind:
        kind = "stdio" if raw.get("command") else "http" if raw.get("url") else ""
    if kind in _HTTP_TYPES:
        kind = "http"
    if kind not in {"stdio", "http", "sse"}:
        raise ConventionError(
            f"MCP server `{name}` 的 `type` 无效：{raw.get('type')!r}"
            "（支持 stdio / http / sse）",
            path=path,
        )

    if kind == "stdio":
        command = _substitute(str(raw.get("command") or "").strip(), workspace, path=path, warnings=warnings)
        if not command:
            raise ConventionError(f"MCP server `{name}` 缺少 `command`", path=path)
        args = tuple(
            _substitute(item, workspace, path=path, warnings=warnings)
            for item in _string_tuple(raw.get("args"), field_name="args", path=path)
        )
        env = {
            key: _substitute(value, workspace, path=path, warnings=warnings)
            for key, value in _string_map(raw.get("env"), field_name="env", path=path).items()
        }
        cwd = _substitute(str(raw.get("cwd") or ""), workspace, path=path, warnings=warnings)
        return McpServerSpec(
            name=name, type="stdio", command=command, args=args, env=env, cwd=cwd, path=path
        )

    url = _substitute(str(raw.get("url") or "").strip(), workspace, path=path, warnings=warnings)
    if not url:
        raise ConventionError(f"MCP server `{name}` 缺少 `url`", path=path)
    headers = {
        key: _substitute(value, workspace, path=path, warnings=warnings)
        for key, value in _string_map(raw.get("headers"), field_name="headers", path=path).items()
    }
    return McpServerSpec(name=name, type=kind, url=url, headers=headers, path=path)


def _document_servers(doc: Any, path: str, *, allow_single: bool) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise ConventionError("MCP 配置顶层必须是对象", path=path)
    if "servers" in doc:
        servers = doc["servers"]
        if not isinstance(servers, dict):
            raise ConventionError("`servers` 必须是对象（server 名 -> 配置）", path=path)
        return servers
    if allow_single and any(key in doc for key in ("command", "url", "type")):
        name = str(doc.get("name") or "").strip()
        if not name:
            name = os.path.splitext(os.path.basename(path))[0]
        return {name: doc}
    raise ConventionError("缺少 `servers`（或单个 server 的 `command` / `url`）", path=path)


def load_mcp_config(workspace: str) -> McpConfig:
    """读工作区里所有 MCP 配置并合并；同名 server 后读的覆盖先读的。"""
    root = os.path.realpath(workspace)
    config = McpConfig()
    documents: list[tuple[str, bool]] = [
        (os.path.join(root, ".vscode", "mcp.json"), False),
        (os.path.join(root, ".agents", "mcp.json"), False),
    ]
    documents = [(path, single) for path, single in documents if os.path.isfile(path)]
    for path in sorted(glob.glob(os.path.join(root, ".agents", "mcp", "*.json"))):
        documents.append((path, True))

    for path, allow_single in documents:
        doc = _read_json(path)
        for name, raw in _document_servers(doc, path, allow_single=allow_single).items():
            servers_name = str(name).strip()
            if not servers_name:
                raise ConventionError("MCP server 名不能为空", path=path)
            config.servers[servers_name] = _parse_server(
                servers_name, raw, path=path, workspace=root, warnings=config.warnings
            )
    return config


__all__ = ["McpConfig", "McpServerSpec", "load_mcp_config"]
