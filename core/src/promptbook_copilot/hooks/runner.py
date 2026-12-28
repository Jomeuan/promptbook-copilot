"""用户 hook 的子进程执行器：stdin JSON → stdout JSON。

只读约束：运行前后对本次涉及的写文件做 hash 对比；发现被修改就丢弃结果。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time
from typing import Any, Iterable

from ..conventions.hooks import HookSpec
from .types import HookResult, coerce_result


def _hash_file(path: str) -> str:
    try:
        with open(path, "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return ""


def _snapshot(workspace: str, files: Iterable[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for rel in files:
        absolute = os.path.join(workspace, rel)
        if os.path.isfile(absolute):
            out[rel] = _hash_file(absolute)
    return out


def _expand(part: str, hook_dir: str) -> str:
    part = part.replace("${HOOK_DIR}", hook_dir)
    return os.path.expandvars(part)


def _minimal_env(hook_dir: str, workspace: str) -> dict[str, str]:
    python_dir = os.path.dirname(sys.executable)
    path = os.pathsep.join(part for part in (python_dir, os.environ.get("PATH", "")) if part)
    env = {
        "PATH": path,
        "HOME": os.environ.get("HOME", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", ""),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
        # Windows 默认代码页是 GBK；把 Python 的 UTF-8 模式也传给 hook 子进程。
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "HOOK_DIR": hook_dir,
        "PROMPTBOOK_COPILOT_WORKSPACE": workspace,
    }
    return {key: value for key, value in env.items() if value}


async def run_user_hook(
    spec: HookSpec,
    payload: dict[str, Any],
    *,
    workspace: str,
    touched_files: Iterable[str] = (),
) -> HookResult:
    started = time.perf_counter()
    command = [_expand(part, spec.directory) for part in spec.command]
    before = _snapshot(workspace, touched_files)

    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=workspace,
            env=_minimal_env(spec.directory, workspace),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return HookResult(
            hook=spec.name,
            decision="warn",
            summary=f"hook 启动失败：{exc}",
            duration_ms=int((time.perf_counter() - started) * 1000),
        )

    raw_input = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(raw_input), timeout=spec.timeout_ms / 1000
        )
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return HookResult(
            hook=spec.name,
            decision="warn",
            summary=f"hook 超时（{spec.timeout_ms}ms）",
            duration_ms=int((time.perf_counter() - started) * 1000),
        )

    duration = int((time.perf_counter() - started) * 1000)
    text = stdout.decode("utf-8", errors="replace").strip()

    if not spec.writes:
        after = _snapshot(workspace, before.keys())
        changed = [rel for rel, digest in after.items() if before.get(rel) != digest]
        if changed:
            return HookResult(
                hook=spec.name,
                decision="warn",
                summary=f"hook 违反只读约束，修改了 {', '.join(changed)}；结果已丢弃",
                duration_ms=duration,
            )

    try:
        parsed = json.loads(text) if text else None
    except json.JSONDecodeError:
        parsed = None

    if not isinstance(parsed, dict):
        detail = stderr.decode("utf-8", errors="replace").strip()
        summary = f"hook 退出码 {process.returncode}，未输出合法 JSON"
        if detail:
            summary += f"：{detail[:300]}"
        return HookResult(hook=spec.name, decision="warn", summary=summary, duration_ms=duration)

    return coerce_result(spec.name, parsed, duration_ms=duration)


__all__ = ["run_user_hook"]
