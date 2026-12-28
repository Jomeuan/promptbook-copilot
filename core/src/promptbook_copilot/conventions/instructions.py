"""instruction：按 `applyTo` 懒加载的局部规则。

全局 `AGENTS.md` 已取消（D24）：`system` 里的规则只能来自 agent 正文与
`.agents/instructions/*.instructions.md`（命中工作集后才进 messages）。
"""

from __future__ import annotations

import fnmatch
import hashlib
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Iterable

from .errors import ConventionError, require
from .frontmatter import as_str_list, split_frontmatter


def normalize_path(path: str) -> str:
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def glob_match(path: str, pattern: str) -> bool:
    """同时支持 `**/*.py`、`core/**` 与普通的 `*.md`。"""
    path = normalize_path(path)
    pattern = pattern.replace("\\", "/")
    if not pattern:
        return False
    if pattern.endswith("/**"):
        prefix = pattern[:-3].rstrip("/")
        return path == prefix or path.startswith(prefix + "/")
    if fnmatch.fnmatch(path, pattern):
        return True
    if pattern.startswith("**/"):
        # `**/*.py` 也应命中工作区根下的 `sample.py`
        if glob_match(path, pattern[3:]):
            return True
    try:
        return PurePosixPath(path).match(pattern)
    except ValueError:
        return False


@dataclass(frozen=True)
class InstructionSpec:
    key: str
    description: str
    apply_to: tuple[str, ...]
    always_apply: bool
    priority: int
    source: str
    path: str
    text: str

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()[:16]

    def matches(self, working_set: Iterable[str]) -> bool:
        if self.always_apply:
            return True
        if not self.apply_to:
            return False
        return any(
            glob_match(path, pattern)
            for path in working_set
            for pattern in self.apply_to
        )

    def hit_reason(self, working_set: Iterable[str]) -> str:
        if self.always_apply:
            return "alwaysApply"
        for path in working_set:
            for pattern in self.apply_to:
                if glob_match(path, pattern):
                    return f"applyTo {pattern} 命中 {path}"
        return "applyTo 未命中"


def parse_instruction(text: str, *, path: str, source: str, default_key: str = "") -> InstructionSpec:
    fields, body, body_line = split_frontmatter(text, path=path)
    if not fields:
        # 没有 frontmatter 的文件视为全局规则，不进入 applyTo 路径。
        raise ConventionError("局部 instruction 必须带 frontmatter（description / applyTo）", path=path, line=1)

    description = str(fields.get("description") or "").strip()
    require(bool(description), "缺少 `description`", path=path, line=1)
    apply_to = as_str_list(fields.get("applyTo"), field="applyTo", path=path, line=1)
    always_apply = bool(fields.get("alwaysApply", False))
    if not apply_to and not always_apply:
        raise ConventionError("缺少 `applyTo`（或设置 alwaysApply: true）", path=path, line=1)

    priority_raw = fields.get("priority", 50)
    try:
        priority = int(priority_raw)
    except (TypeError, ValueError) as exc:
        raise ConventionError("`priority` 必须是整数", path=path, line=1) from exc

    key = str(fields.get("name") or default_key or _key_from_path(path)).strip()
    require(bool(key), "缺少 instruction 名称", path=path, line=1)
    if not body.strip():
        raise ConventionError("instruction 正文为空", path=path, line=body_line)

    return InstructionSpec(
        key=key,
        description=description,
        apply_to=tuple(apply_to),
        always_apply=always_apply,
        priority=priority,
        source=source,
        path=path,
        text=body.strip(),
    )


def _key_from_path(path: str) -> str:
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    for suffix in (".instructions.md", ".md"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def load_scoped_instructions(workspace: str) -> list[InstructionSpec]:
    import glob
    import os

    pattern = os.path.join(workspace, ".agents", "instructions", "*.instructions.md")
    specs: list[InstructionSpec] = []
    for path in sorted(glob.glob(pattern)):
        if os.path.basename(path).lower() == "agents.md":
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
            specs.append(parse_instruction(text, path=path, source="workspace"))
        except OSError:
            continue
    return specs


__all__ = [
    "InstructionSpec",
    "glob_match",
    "normalize_path",
    "parse_instruction",
    "load_scoped_instructions",
]
