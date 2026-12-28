"""skill：只读索引 + 按需加载正文。正文永不自动全量注入。"""

from __future__ import annotations

import glob
import hashlib
import os
from dataclasses import dataclass, replace
from typing import Any

from .errors import ConventionError, require
from .frontmatter import as_str_list, split_frontmatter


@dataclass(frozen=True)
class SkillSpec:
    name: str
    description: str
    path: str
    directory: str
    body: str
    allowed_tools: tuple[str, ...]
    metadata: dict[str, Any]
    rel_path: str = ""

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.body.encode("utf-8")).hexdigest()[:16]

    @property
    def index_line(self) -> str:
        return f"- `{self.name}` — {self._short_description}（`{self.rel_path or self.path}`）"

    @property
    def _short_description(self) -> str:
        text = self.description.strip().replace("\n", " ")
        for sep in ("。", ". "):
            if sep in text:
                text = text.split(sep, 1)[0] + ("。" if sep == "。" else "")
                break
        return text[:120]

    def resources(self) -> list[str]:
        out: list[str] = []
        for folder in ("assets", "references", "scripts"):
            base = os.path.join(self.directory, folder)
            if not os.path.isdir(base):
                continue
            for root, _dirs, files in os.walk(base):
                for name in sorted(files):
                    rel = os.path.relpath(os.path.join(root, name), self.directory)
                    out.append(rel.replace("\\", "/"))
        return sorted(out)


def parse_skill(text: str, *, path: str, directory: str) -> SkillSpec:
    fields, body, body_line = split_frontmatter(text, path=path)
    if not fields:
        raise ConventionError("SKILL.md 必须带 frontmatter（name / description）", path=path, line=1)

    name = str(fields.get("name") or "").strip()
    description = str(fields.get("description") or "").strip()
    require(bool(name), "缺少 `name`", path=path, line=1)
    require(bool(description), "缺少 `description`", path=path, line=1)
    if not body.strip():
        raise ConventionError("SKILL.md 正文为空", path=path, line=body_line)

    allowed = as_str_list(fields.get("allowed-tools"), field="allowed-tools", path=path, line=1)
    metadata = fields.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        raise ConventionError("`metadata` 必须是键值映射", path=path, line=1)

    return SkillSpec(
        name=name,
        description=description,
        path=path,
        directory=directory,
        body=body.strip(),
        allowed_tools=tuple(allowed),
        metadata=metadata or {},
    )


def load_skills(workspace: str) -> list[SkillSpec]:
    pattern = os.path.join(workspace, ".agents", "skills", "*", "SKILL.md")
    skills: list[SkillSpec] = []
    for path in sorted(glob.glob(pattern)):
        directory = os.path.dirname(path)
        try:
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
            spec = parse_skill(text, path=path, directory=directory)
        except OSError:
            continue
        expected = os.path.basename(directory)
        if spec.name != expected:
            raise ConventionError(
                f"skill 名 `{spec.name}` 必须与目录名 `{expected}` 一致", path=path, line=1
            )
        skills.append(replace(spec, rel_path=os.path.relpath(path, workspace).replace("\\", "/")))
    return skills


__all__ = ["SkillSpec", "parse_skill", "load_skills"]
