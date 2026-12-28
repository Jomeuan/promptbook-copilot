"""变量注入：每个变量都是用户在 .agents/agents/variable-injection.json 里写的一条命令。"""

from __future__ import annotations

import sys
from pathlib import Path

from promptbook_copilot.conventions import load_variable_injection
from promptbook_copilot.prompts import probe_variables, render_variable


def _write_config(root: Path, text: str) -> None:
    path = root / ".agents" / "agents" / "variable-injection.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_missing_config_injects_nothing(tmp_path: Path) -> None:
    config = load_variable_injection(str(tmp_path))

    assert config.enabled is True
    assert config.variables == ()
    snapshot = probe_variables(str(tmp_path), config.specs_for(["workspace"]))
    assert snapshot.values == {}
    assert render_variable("workspace", snapshot) == "未知"


def test_inline_command_runs_and_renders(tmp_path: Path) -> None:
    _write_config(
        tmp_path,
        '{"variables":{'
        '"greeting":{"command":"printf \'hello\\nworld\\n\'"},'
        '"python":{"command":['
        f'"{sys.executable}", "-c", "print(\'3.12.4\')"'
        "]}}}",
    )
    config = load_variable_injection(str(tmp_path))
    specs = config.specs_for(["greeting", "python"])

    snapshot = probe_variables(str(tmp_path), specs, source=config.source)

    assert snapshot.values == {"greeting": "hello；world", "python": "3.12.4"}
    assert render_variable("greeting", snapshot) == "hello；world"
    assert render_variable("python", snapshot) == "3.12.4"


def test_block_variable_preserves_lines_and_truncates(tmp_path: Path) -> None:
    _write_config(
        tmp_path,
        '{"variables":{'
        '"tree":{"command":"printf \'a/\\n  b/\\nc/\\n\'","format":"block","maxChars":100},'
        '"short":{"command":"printf \'abcdefghij\'","format":"block","maxChars":5}'
        "}}",
    )
    config = load_variable_injection(str(tmp_path))

    snapshot = probe_variables(str(tmp_path), config.specs_for(["tree", "short"]))

    assert snapshot.values["tree"] == "a/\n  b/\nc/"
    assert snapshot.values["short"].startswith("abcde")
    assert "已截断" in snapshot.values["short"]


def test_failed_command_renders_unknown(tmp_path: Path) -> None:
    _write_config(tmp_path, '{"variables":{"git":{"command":["sh","-c","exit 1"]}}}')
    config = load_variable_injection(str(tmp_path))

    snapshot = probe_variables(str(tmp_path), config.specs_for(["git"]))

    assert snapshot.values == {}
    assert render_variable("git", snapshot) == "未知"


def test_only_referenced_variables_are_selected(tmp_path: Path) -> None:
    _write_config(
        tmp_path,
        '{"variables":{"workspace":{"command":"pwd"},"python":{"command":"python --version"}}}',
    )
    config = load_variable_injection(str(tmp_path))

    specs = config.specs_for(["workspace"])

    assert [spec.name for spec in specs] == ["workspace"]
