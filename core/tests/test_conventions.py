"""约定发现与校验：坏文件要报错并带文件 / 行号，好文件要完整解析。"""

from __future__ import annotations

from pathlib import Path

from promptbook_copilot.conventions import ConventionError, glob_match, load_conventions


def _write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _agent(root: Path, name: str = "default", body: str = "你是助手。\n") -> None:
    _write(
        root,
        f".agents/agents/{name}.agent.md",
        "---\n"
        f"name: {name}\n"
        "description: 测试 agent\n"
        "tools: [read, edit]\n"
        "hooks:\n  post-run: [critic]\n"
        "---\n" + body,
    )


def test_glob_match_supports_root_and_scoped_paths() -> None:
    assert glob_match("sample.py", "**/*.py")
    assert glob_match("src/a.py", "**/*.py")
    assert glob_match(".agents/agents/default.agent.md", ".agents/**")
    assert not glob_match("src/a.py", ".agents/**")
    assert glob_match("core/a.py", "core/**")


def test_load_valid_bundle(tmp_path: Path) -> None:
    _agent(tmp_path)
    _write(
        tmp_path,
        ".agents/instructions/python.instructions.md",
        "---\ndescription: Python\napplyTo: [\"**/*.py\"]\npriority: 60\n---\n- 类型注解\n",
    )
    _write(
        tmp_path,
        ".agents/skills/plan/SKILL.md",
        "---\nname: plan\ndescription: '计划。Use when: 写计划'\n---\n# 正文\n",
    )
    _write(
        tmp_path,
        ".agents/hooks/format/hook.json",
        '{"name":"format","events":["post-tool"],"matcher":{"tool":["write_file"]},'
        '"command":["python","${HOOK_DIR}/lint.py"]}',
    )
    _write(
        tmp_path,
        ".agents/agents/variable-injection.json",
        '{"variables":{"workspace":{"command":["pwd"]},"python":{"command":"python --version"}}}',
    )

    bundle = load_conventions(str(tmp_path))

    assert not bundle.errors
    assert bundle.agent("default").name == "default"
    assert [item.key for item in bundle.scoped_instructions if item.source == "workspace"] == ["python"]
    assert "plan" in bundle.skills
    assert "format" in bundle.hooks
    assert bundle.variables.names() == ("workspace", "python")
    assert bundle.variables.get("workspace").command == ("pwd",)
    assert bundle.variables.get("python").command == "python --version"


def test_auxiliary_agents_are_optional(tmp_path: Path) -> None:
    _agent(tmp_path)

    bundle = load_conventions(str(tmp_path))

    assert not bundle.errors
    assert "critic" not in bundle.agents


def test_auxiliary_agents_load_as_agent_md_without_tools_or_hooks(tmp_path: Path) -> None:
    _agent(tmp_path)
    _write(
        tmp_path,
        ".agents/agents/critic.agent.md",
        "---\nname: critic\ndescription: 独立评审\nmodel: cheap\n---\n只挑事实错误。\n",
    )

    bundle = load_conventions(str(tmp_path))

    assert not bundle.errors
    critic = bundle.agents["critic"]
    assert critic.body == "只挑事实错误。"
    assert critic.tools == ()
    assert critic.hooks == {}
    assert critic.model == "cheap"


def test_auxiliary_agent_rejects_tools_and_hooks(tmp_path: Path) -> None:
    _agent(tmp_path)
    _write(
        tmp_path,
        ".agents/agents/critic.agent.md",
        "---\nname: critic\ndescription: x\ntools: [read]\n"
        "hooks:\n  post-run: [critic]\n---\n只挑事实错误。\n",
    )

    bundle = load_conventions(str(tmp_path))

    assert any("辅助 agent" in str(error) and "tools" in str(error) for error in bundle.errors)


def test_auxiliary_agent_allows_variable_placeholders(tmp_path: Path) -> None:
    _agent(tmp_path)
    _write(
        tmp_path,
        ".agents/agents/variable-injection.json",
        '{"variables":{"tree":{"command":"find . -maxdepth 1","format":"block"}}}',
    )
    _write(
        tmp_path,
        ".agents/agents/critic.agent.md",
        "---\nname: critic\ndescription: x\n---\n评审目录：\n{{var:tree}}\n",
    )

    bundle = load_conventions(str(tmp_path))

    assert not bundle.errors
    assert bundle.agents["critic"].body.endswith("{{var:tree}}")


def test_auxiliary_agent_rejects_non_variable_placeholders(tmp_path: Path) -> None:
    _agent(tmp_path)
    _write(
        tmp_path,
        ".agents/agents/critic.agent.md",
        "---\nname: critic\ndescription: x\n---\n评审 {{env}}\n",
    )

    bundle = load_conventions(str(tmp_path))

    assert any("已移除" in str(error) for error in bundle.errors)


def test_variable_requires_command(tmp_path: Path) -> None:
    _agent(tmp_path)
    _write(tmp_path, ".agents/agents/variable-injection.json", '{"variables":{"git":{}}}')

    bundle = load_conventions(str(tmp_path))

    assert any("缺少 command" in str(error) for error in bundle.errors)


def test_variable_probes_key_is_rejected_with_migration_hint(tmp_path: Path) -> None:
    _agent(tmp_path)
    _write(
        tmp_path,
        ".agents/agents/variable-injection.json",
        '{"probes":[{"name":"git","command":["git","status"]}]}',
    )

    bundle = load_conventions(str(tmp_path))

    assert any("probes" in str(error) and "variables" in str(error) for error in bundle.errors)


def test_variable_fields_key_requires_migration(tmp_path: Path) -> None:
    _agent(tmp_path)
    _write(
        tmp_path,
        ".agents/agents/variable-injection.json",
        '{"fields":{"git":{"command":"git status"}}}',
    )

    bundle = load_conventions(str(tmp_path))

    assert any("fields" in str(error) and "variables" in str(error) for error in bundle.errors)


def test_variable_agent_override_is_rejected(tmp_path: Path) -> None:
    _agent(tmp_path)
    _write(
        tmp_path,
        ".agents/agents/variable-injection.json",
        '{"variables":{"git":{"command":"git status"}},'
        '"agents":{"default":{"variables":["git"]}}}',
    )

    bundle = load_conventions(str(tmp_path))

    assert any("按 agent" in str(error) for error in bundle.errors)


def test_legacy_env_injection_path_requires_migration(tmp_path: Path) -> None:
    _agent(tmp_path)
    _write(tmp_path, ".agents/env-injection.json", '{"fields":{"git":{"command":"pwd"}}}')

    bundle = load_conventions(str(tmp_path))

    assert any("variable-injection.json" in str(error) for error in bundle.errors)


def test_agent_hook_must_be_declared(tmp_path: Path) -> None:
    _agent(tmp_path)
    _write(
        tmp_path,
        ".agents/agents/default.agent.md",
        "---\nname: default\ndescription: x\nhooks:\n  post-run: [missing]\n---\n正文\n",
    )

    bundle = load_conventions(str(tmp_path))

    assert any("未声明的 hook" in str(error) for error in bundle.errors)


def test_builtin_instructions_are_never_loaded(tmp_path: Path) -> None:
    """内核不自带任何 instruction：只认工作区 `.agents/`（D23）。"""
    _agent(tmp_path)
    _write(
        tmp_path,
        ".agents/instructions/python.instructions.md",
        "---\ndescription: Python\napplyTo: [\"**/*.py\"]\n---\n- 类型注解\n",
    )

    bundle = load_conventions(str(tmp_path))

    assert [item.key for item in bundle.scoped_instructions] == ["python"]
    assert all(item.source == "workspace" for item in bundle.scoped_instructions)


def test_workspace_can_still_ship_agent_authoring(tmp_path: Path) -> None:
    """用户想保留这份手册时，自己放进 `.agents/` 即可生效。"""
    _agent(tmp_path)
    _write(
        tmp_path,
        ".agents/instructions/agent-authoring.instructions.md",
        "---\ndescription: 用户自己维护\napplyTo: [\".agents/**\"]\n---\n- 用户版本\n",
    )

    bundle = load_conventions(str(tmp_path))
    matches = [item for item in bundle.scoped_instructions if item.key == "agent-authoring"]

    assert len(matches) == 1
    assert matches[0].source == "workspace"


def test_missing_agent_is_rejected(tmp_path: Path) -> None:
    bundle = load_conventions(str(tmp_path))
    try:
        bundle.ensure_valid()
    except ConventionError as exc:
        assert "agent" in str(exc)
    else:
        raise AssertionError("没有 agent 时必须拒绝运行")


def test_agent_name_must_match_filename(tmp_path: Path) -> None:
    _write(
        tmp_path,
        ".agents/agents/wrong.agent.md",
        "---\nname: default\ndescription: x\n---\n正文\n",
    )

    bundle = load_conventions(str(tmp_path))

    assert any("必须与文件名" in str(error) for error in bundle.errors)


def test_critic_hook_keeps_behavior_options(tmp_path: Path) -> None:
    _agent(tmp_path)
    _write(
        tmp_path,
        ".agents/hooks/critic/hook.json",
        '{"name":"critic","events":["post-run"],"temperature":0,'
        '"maxTokens":400,"triggers":["final"],"maxRevisions":2}',
    )

    bundle = load_conventions(str(tmp_path))

    assert not bundle.errors
    spec = bundle.hooks["critic"]
    assert spec.builtin == "critic"
    assert spec.options["triggers"] == ["final"]
    assert spec.options["maxRevisions"] == 2


def test_critic_hook_model_fields_moved_to_settings(tmp_path: Path) -> None:
    """model / baseUrl / apiKeyEnv 已迁移到 VS Code 设置，留在 hook.json 里必须报错。"""
    _agent(tmp_path)
    _write(
        tmp_path,
        ".agents/hooks/critic/hook.json",
        '{"name":"critic","events":["post-run"],"model":"deepseek-chat"}',
    )

    bundle = load_conventions(str(tmp_path))

    assert any("promptbookCopilot.criticModel" in str(error) for error in bundle.errors)
