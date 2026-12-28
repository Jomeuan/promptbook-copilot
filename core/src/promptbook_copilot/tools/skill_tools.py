"""技能工具：`load_skill`（按名字读取 `.agents/skills/<name>/SKILL.md` 的正文与资源清单）。"""

from __future__ import annotations

from ..conventions.errors import ConventionError
from ..conventions.skills import SkillSpec, load_skills
from ..workspace import Workspace
from .registry import ToolSpec, goal_field


def skill_tool_spec(
    workspace: Workspace,
    skills: dict[str, SkillSpec] | None = None,
) -> ToolSpec:
    """构造 `load_skill` 的 ToolSpec。

    `skills` 只是显式覆盖（单测 / 特殊宿主）；缺省时每次现读工作区，
    与技能索引（每 Turn 重算）保持同一份事实，避免会话中途新增技能看不到。
    """
    explicit_skills: dict[str, SkillSpec] | None = dict(skills) if skills is not None else None

    def _skill_catalog() -> tuple[dict[str, SkillSpec], str]:
        if explicit_skills is not None:
            return explicit_skills, ""
        try:
            return {spec.name: spec for spec in load_skills(workspace.root)}, ""
        except ConventionError as exc:
            # 技能文件写坏时不要把 `load_skill` 变成「一个都没有」的假象。
            return {}, str(exc)

    async def load_skill(args: dict) -> str:
        name = str(args.get("name") or "").strip()
        catalog, parse_error = _skill_catalog()
        spec = catalog.get(name)
        if spec is None:
            available = ", ".join(sorted(catalog)) or "（无）"
            detail = f"（技能目录解析失败：{parse_error}）" if parse_error else ""
            return f"错误：不存在名为 `{name}` 的技能。可用技能：{available}{detail}"
        resources = spec.resources()
        tail = ""
        if resources:
            tail = "\n\n资源（需要时再读）：\n" + "\n".join(f"- `{item}`" for item in resources)
        return f"# 技能 `{spec.name}`\n\n{spec.body}{tail}"

    return ToolSpec(
        name="load_skill",
        description="按名字读取 .agents/skills/<name>/SKILL.md 的正文与资源清单。技能索引只给了摘要，正文必须用这个工具取。",
        schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "技能名，见技能索引"},
                "goal": goal_field(),
            },
            "required": ["name", "goal"],
        },
        where="core",
        permission="auto",
        handler=load_skill,
        tags=["read", "skill"],
        group="read",
    )


__all__ = ["skill_tool_spec"]
