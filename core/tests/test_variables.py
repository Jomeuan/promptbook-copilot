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


def test_command_output_is_decoded_as_utf8(monkeypatch, tmp_path: Path) -> None:
    """Windows 上 text=True 默认按 GBK 解码；必须显式固定 UTF-8 + 容错替换。"""
    import subprocess

    from promptbook_copilot.prompts import variables as variables_module

    seen: dict[str, object] = {}

    def fake_run(*args, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(args[0], 0, stdout="你好 👋", stderr="")

    monkeypatch.setattr(variables_module.subprocess, "run", fake_run)
    _write_config(tmp_path, '{"variables":{"greeting":{"command":"echo hi"}}}')
    config = load_variable_injection(str(tmp_path))

    snapshot = probe_variables(str(tmp_path), config.specs_for(["greeting"]))

    assert snapshot.values["greeting"] == "你好 👋"
    assert seen["encoding"] == "utf-8"
    assert seen["errors"] == "replace"


def test_only_referenced_variables_are_selected(tmp_path: Path) -> None:
    _write_config(
        tmp_path,
        '{"variables":{"workspace":{"command":"pwd"},"python":{"command":"python --version"}}}',
    )
    config = load_variable_injection(str(tmp_path))

    specs = config.specs_for(["workspace"])

    assert [spec.name for spec in specs] == ["workspace"]
