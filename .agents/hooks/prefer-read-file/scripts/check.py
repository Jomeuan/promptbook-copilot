"""pre-tool hook：阅读文件优先使用 read_file 工具（可并行读，效率高）。

拦截 `cat` / `head` / `tail` / `less` / `more` / `sed` / `awk` 等读文件命令，
把「改用 read_file」的建议回给模型。搜索类命令（rg / grep / find / ls）不受影响。

stdin  : 内核 pre-tool payload（`args.command`）
stdout : {"decision": ..., "summary": ..., "findings": [...], "fixHint": ...}
"""

from __future__ import annotations

import json
import shlex
import sys
from typing import Any

_READ_COMMANDS = {
    "cat",
    "head",
    "tail",
    "less",
    "more",
    "bat",
    "nl",
    "tac",
    "sed",
    "awk",
}
_WRAPPERS = {"env", "time", "nice", "nohup", "command", "builtin", "exec", "sudo", "doas"}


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


def _looks_like_file(token: str) -> bool:
    if not token or token.startswith("-"):
        return False
    if token.startswith(("<", ">")):
        return False
    return not token.isdigit()


def _read_command(segment: str) -> str | None:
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
    if name not in _READ_COMMANDS:
        return None
    args = tokens[index + 1 :]
    if not any(_looks_like_file(arg) for arg in args):
        return None
    return name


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

    matched = [
        name
        for segment in _split_segments(command)
        if (name := _read_command(segment))
    ]
    if not matched:
        return _respond({"decision": "pass", "summary": "没有用终端读文件"})

    unique = list(dict.fromkeys(matched))
    return _respond(
        {
            "decision": "feedback",
            "summary": "阅读文件优先使用 read_file 工具（可以并行读，效率高）；该次调用未执行",
            "findings": [
                {"rule": "prefer-read-file", "text": f"命令 `{name}` 在终端读文件"}
                for name in unique[:5]
            ],
            "fixHint": (
                "该次调用未执行（整条命令都没跑）：改用 read_file 工具读取文件；"
                "多个文件可以在同一步并行读取（read_file 支持 files 数组）。"
                "若命令里还有 ls 等其它段，把读文件的那一段（cat/head/tail/sed/awk）去掉后"
                "可以重试其余部分。不要用 rg/grep/cut/python 绕过 read_file。"
            ),
        }
    )


if __name__ == "__main__":
    raise SystemExit(main())
