"""提示词装配：占位符、工具 allowlist、变量插值、粘性 instruction。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dataclasses import replace

from promptbook_copilot.conventions import ConventionError, load_conventions
from promptbook_copilot.prompts import (
    ContextLedger,
    VariableSnapshot,
    compile_prompt,
    render_variable_prompt,
    requested_variables,
)
from promptbook_copilot.tools.registry import ToolPolicy, ToolRegistry, ToolSpec

_VARIABLES = {
    "variables": {
        "workspace": {"command": "pwd"},
        "python": {"command": "python --version"},
        "system": {"command": "uname -sm"},
    }
}


def _spec(name: str, group: str, permission: str = "auto") -> ToolSpec:
    async def handler(_: dict) -> str:
        return "ok"

    return ToolSpec(
        name=name,
        description=f"{name} 说明",
        schema={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        where="core",
        permission=permission,  # type: ignore[arg-type]
        handler=handler,
        tags=[group],
        group=group,
    )


def _registry(*specs: ToolSpec) -> ToolRegistry:
    registry = ToolRegistry(ToolPolicy(name="standard"))
    for spec in specs:
        registry.register(spec)
    return registry


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _workspace(tmp_path: Path, body: str, frontmatter: str = "") -> Path:
    _write(
        tmp_path,
        ".agents/agents/default.agent.md",
        "---\nname: default\ndescription: 测试\n" + frontmatter + "---\n" + body,
    )
    _write(
        tmp_path,
        ".agents/agents/variable-injection.json",
        json.dumps(_VARIABLES, ensure_ascii=False),
    )
    return tmp_path


def _snapshot() -> VariableSnapshot:
    return VariableSnapshot(
        values={"workspace": "/ws", "python": "3.12.4（venv）", "system": "Linux x86_64"},
        source="test",
    )


def test_instructions_placeholder_is_rejected(tmp_path: Path) -> None:
    """全局 AGENTS.md 已取消（D24）：写 `{{instructions}}` 应报错，而不是静默忽略。"""
    ws = _workspace(tmp_path, "{{instructions}}正文\n")
    bundle = load_conventions(str(ws))

    with pytest.raises(ConventionError) as excinfo:
        compile_prompt(
            bundle,
            bundle.agent("default"),
            _registry(),
            variable_snapshot=_snapshot(),
        )

    assert "已取消" in str(excinfo.value)


def test_heading_after_placeholder_has_no_extra_blank_line(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, "## 技能\n{{skills:index}}\n")
    _write(
        ws,
        ".agents/skills/plan/SKILL.md",
        "---\nname: plan\ndescription: '计划。Use when: 写计划'\n---\n正文\n",
    )

    bundle = load_conventions(str(ws))
    plan = compile_prompt(
        bundle,
        bundle.agent("default"),
        _registry(),
        variable_snapshot=_snapshot(),
    )

    lines = plan.system.splitlines()
    assert lines[0] == "## 技能"
    assert lines[1].startswith("- `plan`")


def test_demote_headings_skips_code_fences() -> None:
    from promptbook_copilot.prompts import demote_headings

    text = "# 标题\n\n```python\n# 注释\n```\n\n## 二级\n"
    result = demote_headings(text, 1)

    assert result.startswith("## 标题")
    assert "# 注释" in result  # 围栏内不动
    assert "### 二级" in result


def test_variables_are_rendered_individually(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, "工作区：{{var:workspace}}\nPython：{{var:python}}\n")
    bundle = load_conventions(str(ws))

    plan = compile_prompt(
        bundle,
        bundle.agent("default"),
        _registry(_spec("read_file", "read")),
        variable_snapshot=_snapshot(),
    )

    assert "工作区：/ws" in plan.system
    assert "Python：3.12.4（venv）" in plan.system
    assert plan.variable_names == ("workspace", "python")
    assert plan.variable_source == "test"


def test_block_variable_is_inserted_as_paragraph(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, "目录：\n{{var:workspace}}\n正文\n")
    bundle = load_conventions(str(ws))
    snapshot = VariableSnapshot(values={"workspace": "a/\n  b/"}, source="test")

    plan = compile_prompt(
        bundle,
        bundle.agent("default"),
        _registry(),
        variable_snapshot=snapshot,
    )

    assert "目录：\n\na/\n  b/\n\n正文" in plan.system


def test_env_placeholder_is_removed(tmp_path: Path) -> None:
    for token in ("{{env}}", "{{env:all}}"):
        ws = _workspace(tmp_path / token.replace(":", "_"), token + "\n正文\n")
        bundle = load_conventions(str(ws))

        with pytest.raises(ConventionError) as excinfo:
            compile_prompt(
                bundle,
                bundle.agent("default"),
                _registry(),
                variable_snapshot=_snapshot(),
            )

        assert "已移除" in str(excinfo.value)
        assert "{{var:<name>}}" in str(excinfo.value)


def test_variables_disabled_render_empty(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, "工作区：{{var:workspace}}\n正文\n")
    bundle = load_conventions(
        str(ws),
        variables=replace(
            load_conventions(str(ws)).variables,
            enabled=False,
        ),
    )

    plan = compile_prompt(
        bundle,
        bundle.agent("default"),
        _registry(),
        variable_snapshot=_snapshot(),
    )

    assert "/ws" not in plan.system
    assert "正文" in plan.system


def test_unknown_variable_is_an_error(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, "{{var:missing}}\n正文\n")
    bundle = load_conventions(str(ws))

    with pytest.raises(ConventionError) as excinfo:
        compile_prompt(
            bundle,
            bundle.agent("default"),
            _registry(),
            variable_snapshot=_snapshot(),
        )

    assert "未定义变量" in str(excinfo.value)


def test_render_variable_prompt_for_auxiliary_agent(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, "正文\n")
    bundle = load_conventions(str(ws))
    body = "项目结构：\n{{var:workspace}}\n"

    rendered = render_variable_prompt(
        body,
        path=str(ws / ".agents/agents/critic.agent.md"),
        config=bundle.variables,
        snapshot=_snapshot(),
    )

    assert "项目结构：\n\n/ws" in rendered
    assert requested_variables(body) == ("workspace",)


def test_render_variable_prompt_rejects_skills_placeholder(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, "正文\n")
    bundle = load_conventions(str(ws))

    with pytest.raises(ConventionError) as excinfo:
        render_variable_prompt(
            "{{skills:index}}",
            path=str(ws / ".agents/agents/critic.agent.md"),
            config=bundle.variables,
            snapshot=_snapshot(),
        )

    assert "辅助 agent" in str(excinfo.value)


def test_tools_placeholder_is_removed(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, "{{tools:read}}\n正文\n")
    bundle = load_conventions(str(ws))

    with pytest.raises(ConventionError) as excinfo:
        compile_prompt(
            bundle,
            bundle.agent("default"),
            _registry(_spec("read_file", "read")),
            variable_snapshot=_snapshot(),
        )

    assert "已移除" in str(excinfo.value)
    assert "tools:" in str(excinfo.value)


def test_frontmatter_tools_list_defines_allowlist(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, "正文\n", "tools: [read]\n")
    bundle = load_conventions(str(ws))
    registry = _registry(_spec("read_file", "read"), _spec("write_file", "edit"))

    plan = compile_prompt(
        bundle,
        bundle.agent("default"),
        registry,
        variable_snapshot=_snapshot(),
    )

    assert plan.tool_names == ["read_file"]
    assert "`read_file`" not in plan.system
    assert "`write_file`" not in plan.system
    assert [item["function"]["name"] for item in plan.tools] == ["read_file"]


def test_tools_wildcard_and_omitted_allow_all(tmp_path: Path) -> None:
    registry = _registry(_spec("read_file", "read"), _spec("write_file", "edit"))

    wildcard = _workspace(tmp_path / "wild", "正文\n", "tools: ['*']\n")
    wildcard_bundle = load_conventions(str(wildcard))
    plan = compile_prompt(
        wildcard_bundle,
        wildcard_bundle.agent("default"),
        registry,
        variable_snapshot=_snapshot(),
    )
    assert plan.tool_names == ["read_file", "write_file"]

    omitted = _workspace(tmp_path / "omitted", "正文\n")
    omitted_bundle = load_conventions(str(omitted))
    plan2 = compile_prompt(
        omitted_bundle,
        omitted_bundle.agent("default"),
        registry,
        variable_snapshot=_snapshot(),
    )
    assert plan2.tool_names == ["read_file", "write_file"]


def test_empty_tools_list_gives_no_tools(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, "正文\n", "tools: []\n")
    bundle = load_conventions(str(ws))

    plan = compile_prompt(
        bundle,
        bundle.agent("default"),
        _registry(_spec("read_file", "read")),
        variable_snapshot=_snapshot(),
    )

    assert plan.tool_names == []
    assert plan.tools == []


def test_extension_tool_reference_is_accepted(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, "正文\n", "tools: ['jomeuan.promptbook-copilot/read_file']\n")
    bundle = load_conventions(str(ws))

    plan = compile_prompt(
        bundle,
        bundle.agent("default"),
        _registry(_spec("read_file", "read"), _spec("write_file", "edit")),
        variable_snapshot=_snapshot(),
    )

    assert plan.tool_names == ["read_file"]


def test_unknown_tool_is_an_error(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, "正文\n", "tools: [nope]\n")
    bundle = load_conventions(str(ws))

    with pytest.raises(ConventionError) as excinfo:
        compile_prompt(
            bundle,
            bundle.agent("default"),
            _registry(_spec("read_file", "read")),
            variable_snapshot=_snapshot(),
        )

    assert "未知工具" in str(excinfo.value)


def test_duplicate_placeholder_is_an_error(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, "{{var:workspace}}\n{{var:workspace}}\n")
    bundle = load_conventions(str(ws))

    with pytest.raises(ConventionError) as excinfo:
        compile_prompt(
            bundle,
            bundle.agent("default"),
            _registry(),
            variable_snapshot=_snapshot(),
        )

    assert "重复" in str(excinfo.value)


def test_skill_index_is_not_duplicated(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, "## 技能\n{{skills:index}}\n正文\n")
    _write(
        ws,
        ".agents/skills/plan/SKILL.md",
        "---\nname: plan\ndescription: '计划。Use when: 写计划'\n---\n正文\n",
    )
    bundle = load_conventions(str(ws))

    plan = compile_prompt(
        bundle,
        bundle.agent("default"),
        _registry(),
        variable_snapshot=_snapshot(),
    )

    assert plan.system.count("- `plan`") == 1
    assert "plan" in plan.system


def test_applyto_instruction_is_marked_sticky(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, "正文\n")
    _write(
        ws,
        ".agents/instructions/python.instructions.md",
        "---\ndescription: Python\napplyTo: [\"**/*.py\"]\n---\n- 类型注解\n",
    )
    bundle = load_conventions(str(ws))
    ledger = ContextLedger()

    plan = compile_prompt(
        bundle,
        bundle.agent("default"),
        _registry(),
        variable_snapshot=_snapshot(),
        working_set=["src/a.py"],
        ledger=ledger,
    )

    assert [item.key for item in plan.initial_instructions] == ["python"]
    assert ledger.has("python", bundle.scoped_instructions[0].digest)

    # 第二次装配时已注入过，不再返回
    plan2 = compile_prompt(
        bundle,
        bundle.agent("default"),
        _registry(),
        variable_snapshot=_snapshot(),
        working_set=["src/a.py"],
        ledger=ledger,
    )
    assert plan2.initial_instructions == []
