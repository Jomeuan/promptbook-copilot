"""frontmatter 读取：只接受 `---` 包裹的 YAML 映射。

不追求完整 YAML 支持，但用 PyYAML 解析，避免自己实现子集时踩坑。
返回 `body_line` 是正文第一行在原文里的行号（从 1 开始），用于报错定位。
"""

from __future__ import annotations

from typing import Any

import yaml

from .errors import ConventionError

_DELIM = "---"


def split_frontmatter(text: str, *, path: str = "") -> tuple[dict[str, Any], str, int]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != _DELIM:
        return {}, text, 1

    end = -1
    for index in range(1, len(lines)):
        if lines[index].strip() == _DELIM:
            end = index
            break
    if end < 0:
        raise ConventionError("frontmatter 缺少结束的 `---`", path=path, line=1)

    head = "\n".join(lines[1:end])
    body = "\n".join(lines[end + 1 :])
    body_line = end + 2
    try:
        data = yaml.safe_load(head) if head.strip() else {}
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = int(mark.line) + 2 if mark is not None else 1
        raise ConventionError(f"frontmatter YAML 解析失败：{exc}", path=path, line=line) from exc

    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConventionError("frontmatter 必须是键值映射", path=path, line=1)
    return data, body, body_line


def as_str_list(value: Any, *, field: str, path: str, line: int = 0) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ConventionError(f"`{field}` 必须是字符串数组", path=path, line=line)
            out.append(item)
        return out
    raise ConventionError(f"`{field}` 必须是字符串或字符串数组", path=path, line=line)


__all__ = ["split_frontmatter", "as_str_list"]
