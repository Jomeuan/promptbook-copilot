"""python-format hook：用 ruff 检查格式与 lint，只报告、不写盘。

stdin  : 内核 post-tool payload（`paths` 是本次写入的文件）
stdout : {"decision": ..., "summary": ..., "findings": [...], "fixHint": ...}
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from typing import Any

MAX_FINDINGS = 10
TIMEOUT_S = 20


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))


def _respond(payload: dict[str, Any]) -> int:
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def _ruff_command() -> list[str] | None:
    binary = shutil.which("ruff")
    if binary:
        return [binary]
    fallback = [sys.executable, "-m", "ruff"]
    return fallback if _run([*fallback, "--version"]).returncode == 0 else None


def _python_files(payload: dict[str, Any]) -> list[str]:
    paths = payload.get("paths")
    if not isinstance(paths, list):
        return []
    return [
        str(item)
        for item in paths
        if str(item).endswith(".py") and os.path.isfile(str(item))
    ]


def _parse(text: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(text or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _relative(path: Any) -> Any:
    """ruff 会把相对路径解析成绝对路径；报告里统一回相对路径更好读。"""
    if not isinstance(path, str) or not os.path.isabs(path):
        return path
    try:
        return os.path.relpath(path, os.getcwd())
    except ValueError:
        return path


def _to_finding(item: dict[str, Any], *, default_rule: str) -> dict[str, Any]:
    location = item.get("location")
    row = location.get("row") if isinstance(location, dict) else None
    return {
        "file": _relative(item.get("filename")),
        "line": row,
        "rule": item.get("code") or default_rule,
        "text": item.get("message"),
    }


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        return _respond({"decision": "warn", "summary": "stdin 不是 JSON"})

    if not isinstance(payload, dict):
        return _respond({"decision": "warn", "summary": "stdin 不是 JSON 对象"})

    paths = _python_files(payload)
    if not paths:
        return _respond({"decision": "pass", "summary": "没有需要检查的 Python 文件"})

    # 找不到 ruff 时必须显式失败：静默降级会让人以为 hook 生效了。
    ruff = _ruff_command()
    if ruff is None:
        return _respond(
            {
                "decision": "warn",
                "summary": "ruff 未安装，python-format 没有执行（hook 未生效）",
                "fixHint": "用内核的解释器安装：python -m pip install ruff",
            }
        )

    format_run = _run([*ruff, "format", "--check", "--output-format=json", *paths])
    lint_run = _run([*ruff, "check", "--output-format=json", *paths])
    for name, run in (("ruff format", format_run), ("ruff check", lint_run)):
        if run.returncode >= 2:
            detail = (run.stderr or run.stdout).strip().replace("\n", " ")
            return _respond(
                {
                    "decision": "warn",
                    "summary": f"{name} 执行失败（退出码 {run.returncode}）：{detail[:300]}",
                }
            )

    format_findings = [
        _to_finding(item, default_rule="format") for item in _parse(format_run.stdout)
    ]
    lint_findings = [
        _to_finding(item, default_rule="lint") for item in _parse(lint_run.stdout)
    ]

    if not format_findings and not lint_findings:
        return _respond({"decision": "pass", "summary": "ruff format / check 通过"})

    parts: list[str] = []
    if format_findings:
        parts.append(f"format 需整理 {len(format_findings)} 处")
    if lint_findings:
        parts.append(f"lint 发现 {len(lint_findings)} 个问题")

    return _respond(
        {
            "decision": "feedback",
            "summary": "ruff " + "；".join(parts),
            "findings": [*format_findings, *lint_findings][:MAX_FINDINGS],
            "fixHint": "运行 ruff format 整理格式，并按 ruff check 的建议修正；不要用 noqa 掩盖。",
        }
    )


if __name__ == "__main__":
    raise SystemExit(main())
