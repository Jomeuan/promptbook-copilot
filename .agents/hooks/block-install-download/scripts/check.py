"""pre-tool hook：安装 / 下载命令必须有用户的明确命令才能执行。

覆盖：`pip install` / `npm install`（含 yarn / pnpm / apt / pacman / brew 等）、
`curl | sh` / `wget` / `curl` 下载。用户消息里明确说了安装 / 下载时才放行。

stdin  : 内核 pre-tool payload（`args.command`、`userMessage`）
stdout : {"decision": ..., "summary": ..., "findings": [...], "fixHint": ...}
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any

# (展示名, 正则, 用户明确命令关键词)
_RULES: list[tuple[str, re.Pattern[str], tuple[str, ...]]] = [
    (
        "python -m pip install",
        re.compile(
            r"(?<![\w-])python3?(?:\.\d+)?\b[^\n;&|]*\s-m\s+pip\b[^\n;&|]*\binstall\b",
            re.IGNORECASE,
        ),
        ("pip",),
    ),
    (
        "pip install",
        re.compile(r"(?<![\w-])(?:pip3?|pipx|uv)\b[^\n;&|]*\binstall\b", re.IGNORECASE),
        ("pip", "pipx", "uv"),
    ),
    (
        "npm / yarn / pnpm install",
        re.compile(r"(?<![\w-])(?:npm|yarn|pnpm)\b[^\n;&|]*\b(?:install|i|add)\b", re.IGNORECASE),
        ("npm", "yarn", "pnpm"),
    ),
    (
        "apt / dnf / yum / apk install",
        re.compile(r"(?<![\w-])(?:apt|apt-get|dnf|yum|apk)\b[^\n;&|]*\binstall\b", re.IGNORECASE),
        ("apt", "dnf", "yum", "apk"),
    ),
    (
        "pacman -S",
        re.compile(r"(?<![\w-])pacman\b[^\n;&|]*\s-S\w*\b", re.IGNORECASE),
        ("pacman",),
    ),
    (
        "brew install",
        re.compile(r"(?<![\w-])brew\b[^\n;&|]*\binstall\b", re.IGNORECASE),
        ("brew",),
    ),
    (
        "cargo / go install",
        re.compile(r"(?<![\w-])(?:cargo|go)\b[^\n;&|]*\binstall\b", re.IGNORECASE),
        ("cargo", "go"),
    ),
    (
        "curl | sh",
        re.compile(
            r"(?<![\w-])curl\b[^\n;&|]*\|\s*(?:/\S*/)?(?:sh|bash|zsh|fish)\b",
            re.IGNORECASE,
        ),
        ("curl",),
    ),
    ("wget", re.compile(r"(?<![\w-])wget\b", re.IGNORECASE), ("wget",)),
    ("curl", re.compile(r"(?<![\w-])curl\b", re.IGNORECASE), ("curl",)),
]

_ACTION_WORDS = (
    "install",
    "安装",
    "装一下",
    "装上",
    "装个",
    "下载",
    "download",
    "add dependency",
    "添加依赖",
    "拉取",
)


def _respond(payload: dict[str, Any]) -> int:
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def _matches(command: str) -> list[str]:
    labels: list[str] = []
    for label, pattern, _keywords in _RULES:
        if pattern.search(command) and label not in labels:
            labels.append(label)
    return labels


def _explicit(user_message: str) -> bool:
    text = user_message.lower()
    if not text:
        return False
    if any(word in text for word in _ACTION_WORDS):
        return True
    # 用户直接点名了下载工具，也视为明确要求（安装类仍要求出现 install / 安装等动作词）。
    return any(keyword in text for keyword in ("curl", "wget", "下载", "download"))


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

    labels = _matches(command)
    if not labels:
        return _respond({"decision": "pass", "summary": "不是安装 / 下载命令"})

    user_message = str(payload.get("userMessage") or "")
    if _explicit(user_message):
        return _respond(
            {
                "decision": "pass",
                "summary": f"用户已明确要求执行安装 / 下载（{', '.join(labels)}）",
            }
        )

    return _respond(
        {
            "decision": "block",
            "summary": "安装 / 下载命令必须有用户的明确命令才能执行",
            "findings": [
                {"rule": "install-download", "text": f"检测到安装 / 下载命令：{label}"}
                for label in labels[:5]
            ],
            "fixHint": (
                "先向用户说明要安装 / 下载什么以及原因，并请用户明确要求后再执行；"
                "不要擅自运行包管理器或下载脚本。"
            ),
        }
    )


if __name__ == "__main__":
    raise SystemExit(main())
