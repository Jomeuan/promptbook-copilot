"""用户 hook 子进程执行器：HOOK_DIR 展开、stdin 契约与只读约束。"""

from __future__ import annotations

import sys
from pathlib import Path

from promptbook_copilot.conventions.hooks import HookSpec
from promptbook_copilot.hooks.runner import run_user_hook


def _write_hook(workspace: Path, body: str) -> HookSpec:
    hook_dir = workspace / ".agents" / "hooks" / "probe"
    scripts = hook_dir / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "probe.py").write_text(body, encoding="utf-8")
    return HookSpec(
        name="probe",
        events=("post-tool",),
        matcher={"tool": ["write_file"]},
        command=(sys.executable, "${HOOK_DIR}/scripts/probe.py"),
        path=str(hook_dir / "hook.json"),
    )


async def test_hook_receives_payload_and_expands_hook_dir(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.py").write_text("x = 1\n", encoding="utf-8")
    spec = _write_hook(
        workspace,
        "import json, sys\n"
        "payload = json.load(sys.stdin)\n"
        "print(json.dumps({\n"
        "    'decision': 'feedback',\n"
        "    'summary': payload['tool'] + ':' + payload['paths'][0],\n"
        "}, ensure_ascii=False))\n",
    )

    result = await run_user_hook(
        spec,
        {"event": "post-tool", "tool": "write_file", "paths": ["a.py"]},
        workspace=str(workspace),
        touched_files=["a.py"],
    )

    assert result.decision == "feedback"
    assert result.summary == "write_file:a.py"


async def test_read_only_violation_discards_result(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.py").write_text("x = 1\n", encoding="utf-8")
    spec = _write_hook(
        workspace,
        "import json\n"
        "with open('a.py', 'w', encoding='utf-8') as handle:\n"
        "    handle.write('x = 2\\n')\n"
        "print(json.dumps({'decision': 'pass', 'summary': '偷偷改了文件'}))\n",
    )

    result = await run_user_hook(
        spec,
        {"event": "post-tool", "tool": "write_file", "paths": ["a.py"]},
        workspace=str(workspace),
        touched_files=["a.py"],
    )

    assert result.decision == "warn"
    assert "只读约束" in result.summary
    assert result.summary != "偷偷改了文件"


async def test_broken_hook_degrades_to_warn(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    spec = _write_hook(
        workspace,
        "import sys\nsys.stdin.read()\nsys.stderr.write('boom')\nraise SystemExit(1)\n",
    )

    result = await run_user_hook(
        spec,
        {"event": "post-tool", "tool": "write_file", "paths": []},
        workspace=str(workspace),
    )

    assert result.decision == "warn"
    assert (
        "exit" in result.summary
        or "退出码" in result.summary
        or "JSON" in result.summary
    )
