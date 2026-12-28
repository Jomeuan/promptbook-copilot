"""pre-tool hook：一律拦下需要 sudo / doas / pkexec 的命令（不管当前用户是否有权限）。

stdin  : 内核 pre-tool payload（`args.command` 是完整命令行）
stdout : {"decision": ..., "summary": ..., "findings": [...], "fixHint": ...}
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any

# 只看引号外的文本：脚本字符串里出现的 sudo / doas / pkexec 不算真的提权。
_QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
_ESCALATE = re.compile(r"(?<![\w-])(sudo|doas|pkexec)(?![\w-])")


def _respond(payload: dict[str, Any]) -> int:
    print(json.dumps(payload, ensure_ascii=False))
    return 0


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
    match = _ESCALATE.search(_QUOTED.sub(" ", command))
    if not match:
        return _respond({"decision": "pass", "summary": "不需要提权"})

    tool = match.group(1)
    return _respond(
        {
            "decision": "block",
            "summary": f"命令需要提权（{tool}），一律拦下",
            "findings": [
                {
                    "rule": "sudo",
                    "text": f"命令包含 `{tool}`；不管当前用户是否拥有 sudo 权限都不允许执行",
                }
            ],
            "fixHint": (
                "不要使用 sudo / doas / pkexec；如确需管理员权限，请把命令和原因告诉用户，"
                "让用户在终端自行执行。"
            ),
        }
    )


if __name__ == "__main__":
    raise SystemExit(main())
