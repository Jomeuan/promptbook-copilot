"""变量快照：执行 `.agents/agents/variable-injection.json` 里的用户命令并按格式渲染。

只运行被 `.agent.md` 实际引用的变量；内核与扩展都不内置变量，也不整包 dump 环境变量。
"""

from __future__ import annotations

import hashlib
import subprocess
from dataclasses import dataclass, field

from ..conventions.variable_injection import VariableSpec

_MISSING = "未知"


@dataclass
class VariableSnapshot:
    values: dict[str, str] = field(default_factory=dict)
    source: str = "probe"

    def hash(self) -> str:
        raw = "\n".join(f"{key}={self.values.get(key, '')}" for key in sorted(self.values))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _normalize_inline(text: str, limit: int) -> str:
    lines = [" ".join(line.split()) for line in text.splitlines()]
    value = "；".join(line for line in lines if line)
    if len(value) > limit:
        value = value[: max(0, limit - 1)] + "…"
    return value


def _normalize_block(text: str, limit: int) -> str:
    lines = [line.rstrip() for line in text.strip().splitlines()]
    value = "\n".join(lines).strip()
    if len(value) > limit:
        value = value[:limit].rstrip() + "\n…（已截断）"
    return value


def _run_command(spec: VariableSpec, workspace: str) -> str:
    shell = isinstance(spec.command, str)
    command = spec.command if shell else list(spec.command)
    try:
        result = subprocess.run(
            command,
            shell=shell,
            cwd=workspace,
            capture_output=True,
            text=True,
            # 固定 UTF-8：Windows 上 text=True 默认按本地代码页（GBK）解码，
            # 命令输出一有非 GBK 字符（如 emoji 👋）就 UnicodeDecodeError。
            encoding="utf-8",
            errors="replace",
            timeout=spec.timeout_ms / 1000,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    output = result.stdout or ""
    if spec.format == "block":
        return _normalize_block(output, spec.max_chars)
    return _normalize_inline(output, spec.max_chars)


def probe_variables(
    workspace: str,
    specs: tuple[VariableSpec, ...] = (),
    *,
    source: str = "probe",
) -> VariableSnapshot:
    values: dict[str, str] = {}
    for spec in specs:
        value = _run_command(spec, workspace)
        if value:
            values[spec.name] = value
    return VariableSnapshot(values=values, source=source)


def render_variable(name: str, snapshot: VariableSnapshot, *, enabled: bool = True) -> str:
    if not enabled:
        return ""
    return snapshot.values.get(name) or _MISSING


__all__ = [
    "VariableSnapshot",
    "probe_variables",
    "render_variable",
]
