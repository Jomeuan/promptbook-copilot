"""pre-tool hook：未经用户明确命令，拦下 git commit / git push。

stdin  : 内核 pre-tool payload（`args.command`、`userMessage`）
stdout : {"decision": ..., "summary": ..., "findings": [...], "fixHint": ...}
"""

from __future__ import annotations

import json
import shlex
import sys
from typing import Any

_VALUE_OPTIONS = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--config-env",
}
_WRAPPERS = {"env", "time", "nice", "nohup", "command", "builtin", "exec", "sudo", "doas"}
_ACTIONS = {
    "commit": ("commit", "提交"),
    "push": ("push", "推送"),
}


def _respond(payload: dict[str, Any]) -> int:
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def _split_segments(command: str) -> list[str]:
    """按 shell 控制符切段，忽略引号内的内容。"""
    segments: list[str] = []
    current: list[str] = []
    quote = ""
    index = 0
    while index < len(command):
        char = command[index]
        if quote:
            current.append(char)
            if char == "\\" and quote == '"' and index + 1 < len(command):
                index += 1
                current.append(command[index])
            elif char == quote:
                quote = ""
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            current.append(char)
            index += 1
            continue
        if char == "\n" or char == ";":
            segments.append("".join(current))
            current = []
            index += 1
            continue
        if char in ("&", "|") and index + 1 < len(command) and command[index + 1] == char:
            segments.append("".join(current))
            current = []
            index += 2
            continue
        if char == "|":
            segments.append("".join(current))
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    segments.append("".join(current))
    return [segment.strip() for segment in segments if segment.strip()]


def _tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


def _git_action(segment: str) -> str | None:
    tokens = _tokens(segment)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in _WRAPPERS or (token and "=" in token and not token.startswith("-")):
            index += 1
            continue
        break
    if index >= len(tokens):
        return None
    name = tokens[index].rsplit("/", 1)[-1]
    if name != "git":
        return None
    index += 1
    while index < len(tokens):
        token = tokens[index]
        if token in _VALUE_OPTIONS:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token if token in _ACTIONS else None
    return None


def _actions(command: str) -> list[str]:
    found: list[str] = []
    for segment in _split_segments(command):
        action = _git_action(segment)
        if action and action not in found:
            found.append(action)
    return found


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

    actions = _actions(command)
    if not actions:
        return _respond({"decision": "pass", "summary": "不是 git commit / push"})

    user_message = str(payload.get("userMessage") or "").lower()
    missing = [
        action
        for action in actions
        if not any(word in user_message for word in _ACTIONS[action])
    ]
    if not missing:
        return _respond(
            {
                "decision": "pass",
                "summary": f"用户已明确要求 git {' / '.join(actions)}",
            }
        )

    return _respond(
        {
            "decision": "block",
            "summary": f"未经用户明确命令，不允许 git {' / '.join(missing)}",
            "findings": [
                {
                    "rule": "git-commit-push",
                    "text": f"命令包含 git {action}，但用户消息没有明确要求",
                }
                for action in missing
            ],
            "fixHint": (
                "不要擅自 git commit 或 git push；先向用户确认，得到明确命令后再执行。"
            ),
        }
    )


if __name__ == "__main__":
    raise SystemExit(main())
