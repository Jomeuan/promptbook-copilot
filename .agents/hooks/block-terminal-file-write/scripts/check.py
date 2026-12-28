"""pre-tool hook：拦下用终端命令删除 / 修改文件的调用，建议改用 write_file / delete_file。

stdin  : 内核 pre-tool payload（`args.command` 是完整命令行）
stdout : {"decision": ..., "summary": ..., "findings": [...], "fixHint": ...}
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any

_QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
# 负向后顾：跳过 Python 箭头 `->` 里的 `>`（它不是重定向）。
_REDIRECT = re.compile(r"(?<![-<])(?:\d*>>?|&>>?)\s*([^\s;&|<>]+)")
_WRITE_CTX = r"(?:^|[;&|(\n]\s*)(?:(?:sudo|doas|env)\s+)*(?:/\S*/)?"
_WRITE_CMD = re.compile(
    _WRITE_CTX
    + r"(rm|rmdir|unlink|shred|truncate|mv|cp|install|touch|tee|patch|chmod|chown|ln)\b"
)
_DD_WRITE = re.compile(_WRITE_CTX + r"dd\b[^\n;&|]*\bof=")
_SED_INPLACE = re.compile(
    _WRITE_CTX + r"sed\b[^\n;&|]*\s(?:-[A-Za-z]*i\b|--in-place\b)"
)
_PERL_INPLACE = re.compile(_WRITE_CTX + r"perl\b[^\n;&|]*\s-i\b")
_SAFE_TARGETS = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"}


def _respond(payload: dict[str, Any]) -> int:
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def _strip_quotes(command: str) -> str:
    """去掉引号内容再匹配，避免 `echo "a > b"` 这类纯文本被当成重定向。"""
    return _QUOTED.sub(" ", command)


def _redirect_targets(command: str) -> list[str]:
    targets: list[str] = []
    for match in _REDIRECT.finditer(_strip_quotes(command)):
        # 命令可能嵌在 $(...) 里，target 末尾的 `)` 不属于路径（如 `2>/dev/null)`）。
        target = match.group(1).rstrip(")")
        if target.startswith("&") or target in _SAFE_TARGETS:
            continue
        targets.append(target)
    return targets


def _detect(command: str) -> list[str]:
    reasons: list[str] = []
    targets = _redirect_targets(command)
    if targets:
        reasons.append("重定向写入文件：" + "、".join(targets[:3]))

    stripped = _strip_quotes(command)
    match = _WRITE_CMD.search(stripped)
    if match:
        reasons.append(f"命令 `{match.group(1)}` 会修改或删除文件")
    if _DD_WRITE.search(stripped):
        reasons.append("`dd of=` 会写入文件")
    if _SED_INPLACE.search(stripped):
        reasons.append("`sed -i` 会原地修改文件")
    if _PERL_INPLACE.search(stripped):
        reasons.append("`perl -i` 会原地修改文件")
    return reasons


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        return _respond({"decision": "warn", "summary": "stdin 不是 JSON"})
    if not isinstance(payload, dict):
        return _respond({"decision": "warn", "summary": "stdin 不是 JSON 对象"})

    raw_args = payload.get("args")
    args = raw_args if isinstance(raw_args, dict) else {}
    command = str(args.get("command") or "")
    if not command.strip():
        return _respond({"decision": "pass", "summary": "没有命令行"})

    reasons = _detect(command)
    if not reasons:
        return _respond({"decision": "pass", "summary": "未发现终端改文件操作"})

    return _respond(
        {
            "decision": "block",
            "summary": "终端命令会删除或修改文件（绕过写文件的 diff 审批）",
            "findings": [
                {"rule": "terminal-file-write", "text": reason} for reason in reasons[:5]
            ],
            "fixHint": (
                "改用 write_file（create / edits / overwrite）或 delete_file 工具；"
                "不要在终端用重定向 / tee / sed -i / rm 等改文件。"
            ),
        }
    )


if __name__ == "__main__":
    raise SystemExit(main())
