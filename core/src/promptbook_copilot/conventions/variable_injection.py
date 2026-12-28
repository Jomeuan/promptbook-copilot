"""`.agents/agents/variable-injection.json`：变量 = 用户自定义命令的输出。

`*.agent.md` 里用 `{{var:name}}` 逐个声明并插值；只有被引用的变量才会执行命令。
内核与扩展都不内置任何变量或探测；文件缺失 = 不注入任何变量。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Iterable

from .errors import ConventionError

RELATIVE_PATH = os.path.join(".agents", "agents", "variable-injection.json")
_ALLOWED_TOP = {"enabled", "variables"}
_ALLOWED_VAR = {"command", "timeoutMs", "format", "maxChars"}
_FORMATS = ("inline", "block")
_DEFAULT_TIMEOUT_MS = 3000
_DEFAULT_INLINE_CHARS = 300
_DEFAULT_BLOCK_CHARS = 4000


@dataclass(frozen=True)
class VariableSpec:
    name: str
    command: str | tuple[str, ...]
    timeout_ms: int = _DEFAULT_TIMEOUT_MS
    format: str = "inline"
    max_chars: int = _DEFAULT_INLINE_CHARS


@dataclass(frozen=True)
class VariableInjectionConfig:
    enabled: bool = True
    variables: tuple[VariableSpec, ...] = ()
    source: str = "missing"
    warnings: tuple[str, ...] = ()

    def names(self) -> tuple[str, ...]:
        return tuple(spec.name for spec in self.variables)

    def get(self, name: str) -> VariableSpec | None:
        for spec in self.variables:
            if spec.name == name:
                return spec
        return None

    def specs_for(self, names: Iterable[str]) -> tuple[VariableSpec, ...]:
        wanted = set(names)
        return tuple(spec for spec in self.variables if spec.name in wanted)


def _parse_command(value: Any, *, where: str, path: str) -> str | tuple[str, ...]:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ConventionError(f"`{where}` 不能为空字符串", path=path)
        return text
    if isinstance(value, list):
        if not value or any(not isinstance(part, str) or not part for part in value):
            raise ConventionError(f"`{where}` 必须是非空字符串数组", path=path)
        return tuple(value)
    raise ConventionError(f"`{where}` 必须是字符串或字符串数组", path=path)


def _positive_int(value: Any, *, where: str, path: str) -> int:
    if isinstance(value, bool):
        raise ConventionError(f"`{where}` 必须是正整数", path=path)
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ConventionError(f"`{where}` 必须是正整数", path=path) from exc
    if number <= 0:
        raise ConventionError(f"`{where}` 必须是正整数", path=path)
    return number


def _parse_variables(value: Any, *, path: str) -> tuple[VariableSpec, ...]:
    if value is None:
        return ()
    if not isinstance(value, dict):
        raise ConventionError(
            "`variables` 必须是对象（变量名 -> {\"command\": \"...\"}）", path=path
        )
    specs: list[VariableSpec] = []
    for raw_name, raw in value.items():
        name = str(raw_name).strip()
        if not name:
            raise ConventionError("`variables` 的变量名不能为空", path=path)
        if ":" in name or any(ch.isspace() for ch in name):
            raise ConventionError(f"变量名 `{name}` 不能包含空白或冒号", path=path)
        if not isinstance(raw, dict):
            raise ConventionError(f"variables.{name} 必须是对象（含 command）", path=path)
        unknown = set(raw) - _ALLOWED_VAR
        if unknown:
            raise ConventionError(
                f"variables.{name} 含未知字段：{', '.join(sorted(unknown))}；"
                "可用：command / timeoutMs / format / maxChars",
                path=path,
            )
        if "command" not in raw:
            raise ConventionError(f"variables.{name} 缺少 command", path=path)
        command = _parse_command(raw["command"], where=f"variables.{name}.command", path=path)
        timeout_ms = _positive_int(
            raw.get("timeoutMs", _DEFAULT_TIMEOUT_MS),
            where=f"variables.{name}.timeoutMs",
            path=path,
        )
        fmt = str(raw.get("format", "inline")).strip().lower()
        if fmt not in _FORMATS:
            raise ConventionError(
                f"variables.{name}.format 只能是 {' / '.join(_FORMATS)}", path=path
            )
        default_chars = _DEFAULT_BLOCK_CHARS if fmt == "block" else _DEFAULT_INLINE_CHARS
        max_chars = _positive_int(
            raw.get("maxChars", default_chars),
            where=f"variables.{name}.maxChars",
            path=path,
        )
        specs.append(
            VariableSpec(
                name=name,
                command=command,
                timeout_ms=timeout_ms,
                format=fmt,
                max_chars=max_chars,
            )
        )
    return tuple(specs)


def load_variable_injection(workspace: str) -> VariableInjectionConfig:
    path = os.path.join(workspace, RELATIVE_PATH)
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        return VariableInjectionConfig()
    except json.JSONDecodeError as exc:
        raise ConventionError(f"JSON 解析失败：{exc}", path=path, line=exc.lineno) from exc
    except OSError:
        return VariableInjectionConfig()

    if not isinstance(raw, dict):
        raise ConventionError("variable-injection.json 顶层必须是对象", path=path)

    if "probes" in raw:
        raise ConventionError(
            "`probes` 已移除；直接在 `variables` 里写 {\"变量名\": {\"command\": \"...\"}}", path=path
        )
    if "fields" in raw:
        raise ConventionError(
            "`fields` 已改名为 `variables`；插值改用 `{{var:<name>}}` 逐个声明", path=path
        )
    if "agents" in raw or "hide" in raw:
        raise ConventionError(
            "不再支持按 agent 覆盖变量：在 `.agent.md` 里用 `{{var:<name>}}` 引用所需变量即可",
            path=path,
        )
    unknown = set(raw) - _ALLOWED_TOP
    if unknown:
        raise ConventionError(f"含未知字段：{', '.join(sorted(unknown))}", path=path)

    variables = _parse_variables(raw.get("variables"), path=path)
    return VariableInjectionConfig(
        enabled=bool(raw.get("enabled", True)),
        variables=variables,
        source=path,
    )


__all__ = [
    "RELATIVE_PATH",
    "VariableInjectionConfig",
    "VariableSpec",
    "load_variable_injection",
]
