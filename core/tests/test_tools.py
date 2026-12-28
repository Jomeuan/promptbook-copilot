"""工具权限策略单测：策略决定哪些工具进入模型视野、能否被调用。

所有 agent 共用同一条循环，"只读 / 标准"的差异只在这里体现。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from promptbook_copilot.tools import build_registry
from promptbook_copilot.tools.file_tools import MAX_PATHS
from promptbook_copilot.tools.registry import (
    ToolPolicy,
    ToolRegistry,
    ToolSpec,
    policy_for,
)
from promptbook_copilot.workspace import Workspace


def _receipt(text: str) -> dict:
    """`write_file` 的回执是 JSON：解出来断言字段，而不是拿中文措辞当接口。"""
    payload = json.loads(text)
    assert isinstance(payload, dict)
    return payload


def _only_file(text: str) -> dict:
    payload = _receipt(text)
    files = payload["files"]
    assert len(files) == 1
    return files[0]


def _failed(text: str) -> str:
    """校验类失败的回执：`ok=false` 且带 `error`。"""
    payload = _receipt(text)
    assert payload["ok"] is False
    error = str(payload.get("error") or "")
    assert error
    return error


def _spec(name: str, tags: list[str], permission: str = "auto") -> ToolSpec:
    async def handler(_: dict) -> str:
        return "ok"

    return ToolSpec(
        name=name,
        description=name,
        schema={"type": "object", "properties": {}},
        where="core",
        permission=permission,  # type: ignore[arg-type]
        handler=handler,
        tags=tags,
    )


def _registry(scope: str) -> ToolRegistry:
    registry = ToolRegistry(policy_for(scope))
    for spec in (
        _spec("read_file", ["read"]),
        _spec("write_file", ["write"], permission="ask"),
        _spec("run_command", ["shell"], permission="ask"),
        _spec("disabled", ["write"], permission="deny"),
    ):
        registry.register(spec)
    return registry


def test_readonly_scope_hides_mutating_tools() -> None:
    registry = _registry("readonly")

    assert [spec.name for spec in registry.all()] == ["read_file"]
    assert [item["function"]["name"] for item in registry.to_openai()] == ["read_file"]
    assert [tool.name for tool in registry.to_langchain()] == ["read_file"]


async def test_readonly_scope_rejects_direct_invocation() -> None:
    registry = _registry("readonly")

    result = await registry.invoke("write_file", {})

    assert "不在当前权限范围" in result


async def test_standard_scope_allows_mutating_tools_but_not_denied() -> None:
    registry = _registry("standard")

    assert [spec.name for spec in registry.all()] == ["read_file", "write_file", "run_command"]
    assert await registry.invoke("write_file", {}) == "ok"
    assert "不在当前权限范围" in await registry.invoke("disabled", {})


def test_unknown_scope_falls_back_to_standard() -> None:
    policy = policy_for("nope")

    assert isinstance(policy, ToolPolicy)
    assert policy.name == "standard"


async def test_builtin_registry_drops_grep_list_dir_git(tmp_path: Path) -> None:
    registry = build_registry(Workspace(str(tmp_path)), object())  # type: ignore[arg-type]
    names = registry.names()

    assert "read_file" in names
    assert "safe_run_command" in names
    assert "grep" not in names
    assert "list_dir" not in names
    assert "git" not in names


async def test_read_file_reports_total_and_remaining(tmp_path: Path) -> None:
    (tmp_path / "big.txt").write_text(
        "\n".join(str(i) for i in range(1, 1001)) + "\n", encoding="utf-8"
    )
    registry = build_registry(Workspace(str(tmp_path)), object())  # type: ignore[arg-type]

    first = await registry.invoke("read_file", {"files": [{"path": "big.txt"}]})
    assert "共 1000 行" in first
    assert "剩余 200 行" in first
    assert "start_line=801" in first

    tail = await registry.invoke(
        "read_file",
        {"files": [{"path": "big.txt", "start_line": 900, "end_line": 1000}]},
    )
    assert "第 900-1000 行 / 共 1000 行" in tail
    assert "已到文件末尾" in tail

    beyond = await registry.invoke(
        "read_file", {"files": [{"path": "big.txt", "start_line": 2000}]}
    )
    assert "超过文件总行数 1000" in beyond


async def test_read_file_accepts_multiple_files_and_keeps_order(tmp_path: Path) -> None:
    """files 传多个文件：一次并行读，结果按传入顺序拼接。"""
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("beta\n", encoding="utf-8")
    registry = build_registry(Workspace(str(tmp_path)), object())  # type: ignore[arg-type]

    result = await registry.invoke(
        "read_file", {"files": [{"path": "b.txt"}, {"path": "a.txt"}]}
    )

    assert "### [1]" in result and "### [2]" in result
    assert result.index("beta") < result.index("alpha")
    assert "`b.txt`" in result and "`a.txt`" in result


async def test_read_file_accepts_per_file_ranges_in_one_call(tmp_path: Path) -> None:
    """每个文件项可单独指定 start_line / end_line，不必因区间不同拆成多次调用。"""
    (tmp_path / "a.txt").write_text(
        "\n".join(f"a{i}" for i in range(1, 11)) + "\n", encoding="utf-8"
    )
    (tmp_path / "b.txt").write_text(
        "\n".join(f"b{i}" for i in range(1, 11)) + "\n", encoding="utf-8"
    )
    registry = build_registry(Workspace(str(tmp_path)), object())  # type: ignore[arg-type]

    result = await registry.invoke(
        "read_file",
        {
            "files": [
                {"path": "a.txt", "start_line": 2, "end_line": 4},
                {"path": "b.txt", "start_line": 7, "end_line": 8},
            ]
        },
    )

    assert "第 2-4 行" in result and "第 7-8 行" in result
    assert "a2" in result and "a5" not in result
    assert "b7" in result and "b6" not in result


async def test_read_file_single_file_has_no_separator_header(tmp_path: Path) -> None:
    """只读一个文件时不套 `### [1]` 分隔头。"""
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    registry = build_registry(Workspace(str(tmp_path)), object())  # type: ignore[arg-type]

    result = await registry.invoke("read_file", {"files": [{"path": "a.txt"}]})

    assert "### [1]" not in result
    assert "`a.txt` 第 1-1 行 / 共 1 行" in result


async def test_read_file_rejects_empty_and_oversized_file_list(tmp_path: Path) -> None:
    registry = build_registry(Workspace(str(tmp_path)), object())  # type: ignore[arg-type]

    empty = await registry.invoke("read_file", {"files": []})
    assert empty.startswith("错误") and "files 不能为空" in empty

    too_many = await registry.invoke(
        "read_file", {"files": [{"path": f"f{i}.txt"} for i in range(MAX_PATHS + 1)]}
    )
    assert too_many.startswith("错误") and f"最多读 {MAX_PATHS} 个文件" in too_many


async def test_read_file_rejects_legacy_path_arg_with_hint(tmp_path: Path) -> None:
    """旧 `path` 参数已移除：报错并告知改用 files 与每文件区间。"""
    registry = build_registry(Workspace(str(tmp_path)), object())  # type: ignore[arg-type]

    result = await registry.invoke("read_file", {"path": "a.txt"})

    assert result.startswith("错误") and "files" in result


async def test_read_file_reports_escape_and_missing_per_path(tmp_path: Path) -> None:
    """数组里某个文件越界 / 不存在：只影响那一项，其余照常返回。"""
    (tmp_path / "ok.txt").write_text("fine\n", encoding="utf-8")
    registry = build_registry(Workspace(str(tmp_path)), object())  # type: ignore[arg-type]

    result = await registry.invoke(
        "read_file",
        {"files": [{"path": "../outside.txt"}, {"path": "missing.txt"}, {"path": "ok.txt"}]},
    )

    assert "路径越界" in result
    assert "不是文件或不存在" in result
    assert "fine" in result


async def test_read_file_serial_reads_in_order(tmp_path: Path) -> None:
    """serial=true 时按传入顺序逐个读，结果格式与并行一致。"""
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("beta\n", encoding="utf-8")
    registry = build_registry(Workspace(str(tmp_path)), object())  # type: ignore[arg-type]

    result = await registry.invoke(
        "read_file", {"files": [{"path": "b.txt"}, {"path": "a.txt"}], "serial": True}
    )

    assert "### [1]" in result and "### [2]" in result
    assert result.index("beta") < result.index("alpha")
    assert "`b.txt`" in result and "`a.txt`" in result


async def test_read_file_serial_accepts_string_boolean(tmp_path: Path) -> None:
    """模型可能把 serial 传成 "true"/"1" 这类字符串，也应识别为串行。"""
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    registry = build_registry(Workspace(str(tmp_path)), object())  # type: ignore[arg-type]

    for value in ("true", "1", "yes", "on"):
        result = await registry.invoke(
            "read_file", {"files": [{"path": "a.txt"}], "serial": value}
        )
        assert "alpha" in result


def test_read_file_schema_exposes_files_and_serial(tmp_path: Path) -> None:
    """files 数组（每项独立区间）与 serial 必须在工具 schema 里对模型可见。"""
    registry = build_registry(Workspace(str(tmp_path)), object())  # type: ignore[arg-type]
    spec = registry.get("read_file")

    assert spec is not None
    properties = spec.schema["properties"]
    assert "path" not in properties

    files = properties["files"]
    assert files["type"] == "array"
    item = files["items"]
    assert set(item["properties"]) == {"path", "start_line", "end_line"}
    assert item["required"] == ["path"]

    serial = properties["serial"]
    assert serial["type"] == "boolean"
    assert "串行" in serial["description"]


class _FakeHost:
    """只实现 write_file 的宿主替身：记录写盘内容，方便断言。"""

    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []

    async def write_file(self, path: str, content: str) -> dict:
        self.calls.append((path, content))
        if self.files.get(path) == content:
            return {"applied": False, "reason": "内容与磁盘一致，无需修改"}
        self.files[path] = content
        return {"applied": True, "lines": content.count("\n") + 1}


class _BarrierHost(_FakeHost):
    """并发写入探针：必须两个写入同时在飞，否则第一个会超时失败。"""

    def __init__(self) -> None:
        super().__init__()
        self.active = 0
        self.max_active = 0
        self.arrived = asyncio.Event()

    async def write_file(self, path: str, content: str) -> dict:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        if self.active >= 2:
            self.arrived.set()
        try:
            await asyncio.wait_for(self.arrived.wait(), timeout=1.0)
        finally:
            self.active -= 1
        return await super().write_file(path, content)


async def test_write_file_reports_create_vs_overwrite(tmp_path: Path) -> None:
    """回执必须区分新建与覆写既有文件，并报出被抹掉的原行数。"""
    (tmp_path / "existing.py").write_text("a\nb\nc\n", encoding="utf-8")
    host = _FakeHost()
    registry = build_registry(Workspace(str(tmp_path)), host)  # type: ignore[arg-type]

    created = _receipt(
        await registry.invoke("write_file", {"files": [{"path": "new.py", "create": "x\n"}]})
    )
    assert created["ok"] is True
    assert created["files"] == [
        {
            "path": "new.py",
            "action": "created",
            "lines": 2,
            "undoable": True,
            "note": "已落盘，用户可在变更卡片上 Undo 回滚。",
        }
    ]

    overwritten = _receipt(
        await registry.invoke(
            "write_file",
            {"files": [{"path": "existing.py", "overwrite": "y\n"}]},
        )
    )
    assert overwritten["ok"] is True
    entry = overwritten["files"][0]
    assert entry["action"] == "overwritten"
    assert entry["previousLines"] == 4 and entry["lines"] == 2
    assert "丢弃原内容" in entry["warning"]
    assert host.files["existing.py"] == "y\n"


async def test_write_file_reports_unchanged_and_failed_per_file(tmp_path: Path) -> None:
    """未应用修改 / 单个文件失败也要逐项落到 `files[]`，并把 `ok` 置 false。"""
    (tmp_path / "a.txt").write_text("same\n", encoding="utf-8")

    class _RejectingHost(_FakeHost):
        async def write_file(self, path: str, content: str) -> dict:
            self.calls.append((path, content))
            return {"applied": False, "reason": "磁盘只读"}

    host = _RejectingHost()
    registry = build_registry(Workspace(str(tmp_path)), host)  # type: ignore[arg-type]

    unchanged = _receipt(
        await registry.invoke(
            "write_file",
            {
                "files": [
                    {"path": "a.txt", "edits": [{"old_string": "same", "new_string": "same"}]}
                ]
            },
        )
    )
    assert unchanged["ok"] is True
    assert unchanged["files"][0]["action"] == "unchanged"

    failed = _receipt(
        await registry.invoke("write_file", {"files": [{"path": "b.txt", "create": "x\n"}]})
    )
    assert failed["ok"] is False
    assert failed["files"][0]["action"] == "failed"
    assert failed["files"][0]["error"] == "磁盘只读"


async def test_write_file_edits_replaces_unique_match(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
    host = _FakeHost()
    registry = build_registry(Workspace(str(tmp_path)), host)  # type: ignore[arg-type]

    result = await registry.invoke(
        "write_file",
        {
            "files": [
                {"path": "a.txt", "edits": [{"old_string": "two", "new_string": "TWO"}]}
            ]
        },
    )

    entry = _only_file(result)
    assert entry["action"] == "edited" and entry["edits"] == 1
    assert host.files["a.txt"] == "one\nTWO\nthree\n"


async def test_write_file_edits_supports_camel_case_aliases(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    host = _FakeHost()
    registry = build_registry(Workspace(str(tmp_path)), host)  # type: ignore[arg-type]

    result = await registry.invoke(
        "write_file",
        {
            "files": [
                {
                    "path": "a.txt",
                    "edits": [{"oldString": "two", "newString": "TWO"}],
                }
            ]
        },
    )

    assert _only_file(result)["action"] == "edited"
    assert host.files["a.txt"] == "one\nTWO\n"


async def test_write_file_edits_require_unique_match_unless_replace_all(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.txt").write_text("x\nx\n", encoding="utf-8")
    host = _FakeHost()
    registry = build_registry(Workspace(str(tmp_path)), host)  # type: ignore[arg-type]

    ambiguous = await registry.invoke(
        "write_file",
        {"files": [{"path": "a.txt", "edits": [{"old_string": "x", "new_string": "y"}]}]},
    )
    assert "出现 2 次" in _failed(ambiguous)
    assert host.calls == []

    replaced = await registry.invoke(
        "write_file",
        {
            "files": [
                {
                    "path": "a.txt",
                    "edits": [{"old_string": "x", "new_string": "y", "replace_all": True}],
                }
            ]
        },
    )
    assert _only_file(replaced)["action"] == "edited"
    assert host.files["a.txt"] == "y\ny\n"


async def test_write_file_edits_match_original_independently(tmp_path: Path) -> None:
    """同一次调用的多处编辑各自匹配原文，不按顺序串联。"""
    (tmp_path / "a.txt").write_text("a\nb\n", encoding="utf-8")
    host = _FakeHost()
    registry = build_registry(Workspace(str(tmp_path)), host)  # type: ignore[arg-type]

    result = await registry.invoke(
        "write_file",
        {
            "files": [
                {
                    "path": "a.txt",
                    "edits": [
                        {"old_string": "a", "new_string": "b"},
                        {"old_string": "b", "new_string": "c"},
                    ],
                }
            ]
        },
    )
    # 若按顺序应用会得到 c\nb\n；独立匹配原文应同时把 a→b、b→c 落到各自位置。
    assert _only_file(result)["action"] == "edited"
    assert host.files["a.txt"] == "b\nc\n"

    host.files.clear()
    host.calls.clear()
    bad = await registry.invoke(
        "write_file",
        {
            "files": [
                {
                    "path": "a.txt",
                    "edits": [
                        {"old_string": "a", "new_string": "X"},
                        {"old_string": "X", "new_string": "Y"},
                    ],
                }
            ]
        },
    )
    assert "找不到" in _failed(bad)
    assert host.calls == []


async def test_write_file_edits_reject_overlapping_matches(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("foo bar\n", encoding="utf-8")
    host = _FakeHost()
    registry = build_registry(Workspace(str(tmp_path)), host)  # type: ignore[arg-type]

    result = await registry.invoke(
        "write_file",
        {
            "files": [
                {
                    "path": "a.txt",
                    "edits": [
                        {"old_string": "foo bar", "new_string": "x"},
                        {"old_string": "bar", "new_string": "y"},
                    ],
                }
            ]
        },
    )
    assert "范围重叠" in _failed(result)
    assert host.calls == []


async def test_write_file_edits_preserve_crlf(tmp_path: Path) -> None:
    (tmp_path / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
    host = _FakeHost()
    registry = build_registry(Workspace(str(tmp_path)), host)  # type: ignore[arg-type]

    result = await registry.invoke(
        "write_file",
        {
            "files": [
                {"path": "crlf.txt", "edits": [{"old_string": "two", "new_string": "TWO"}]}
            ]
        },
    )

    assert _only_file(result)["action"] == "edited"
    assert host.files["crlf.txt"] == "one\r\nTWO\r\n"


async def test_write_file_merges_same_file_entries_into_one_write(tmp_path: Path) -> None:
    """同一文件在 files 里出现多次：edits 合并，只调用一次宿主、只出一次 diff。"""
    (tmp_path / "a.py").write_text("one\ntwo\nthree\n", encoding="utf-8")
    host = _FakeHost()
    registry = build_registry(Workspace(str(tmp_path)), host)  # type: ignore[arg-type]

    result = await registry.invoke(
        "write_file",
        {
            "files": [
                {"path": "a.py", "edits": [{"old_string": "one", "new_string": "ONE"}]},
                {"path": "a.py", "edits": [{"old_string": "three", "new_string": "THREE"}]},
            ]
        },
    )

    entry = _only_file(result)
    assert entry["action"] == "edited" and entry["edits"] == 2
    assert len(host.calls) == 1
    assert host.files["a.py"] == "ONE\ntwo\nTHREE\n"


async def test_write_file_writes_different_files_concurrently(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    host = _BarrierHost()
    registry = build_registry(Workspace(str(tmp_path)), host)  # type: ignore[arg-type]

    result = await registry.invoke(
        "write_file",
        {
            "files": [
                {"path": "a.txt", "edits": [{"old_string": "alpha", "new_string": "ALPHA"}]},
                {"path": "b.txt", "create": "new\n"},
            ]
        },
    )

    assert host.max_active == 2
    receipt = _receipt(result)
    assert receipt["ok"] is True
    assert [(item["path"], item["action"]) for item in receipt["files"]] == [
        ("a.txt", "edited"),
        ("b.txt", "created"),
    ]
    assert host.files["a.txt"] == "ALPHA\n"
    assert host.files["b.txt"] == "new\n"


async def test_write_file_rejects_conflicting_entries_same_file(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    host = _FakeHost()
    registry = build_registry(Workspace(str(tmp_path)), host)  # type: ignore[arg-type]

    mixed = await registry.invoke(
        "write_file",
        {
            "files": [
                {"path": "a.txt", "overwrite": "x\n"},
                {"path": "a.txt", "edits": [{"old_string": "x", "new_string": "y"}]},
            ]
        },
    )
    assert "只能选一种操作" in _failed(mixed)

    twice = await registry.invoke(
        "write_file",
        {
            "files": [
                {"path": "a.txt", "overwrite": "x\n"},
                {"path": "a.txt", "overwrite": "y\n"},
            ]
        },
    )
    assert "出现多次 overwrite" in _failed(twice)
    assert host.calls == []


async def test_write_file_validates_content_and_edits(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    host = _FakeHost()
    registry = build_registry(Workspace(str(tmp_path)), host)  # type: ignore[arg-type]

    both = await registry.invoke(
        "write_file",
        {
            "files": [
                {
                    "path": "a.txt",
                    "overwrite": "x",
                    "edits": [{"old_string": "a", "new_string": "b"}],
                }
            ]
        },
    )
    assert "只能三选一" in _failed(both)

    neither = await registry.invoke("write_file", {"files": [{"path": "a.txt"}]})
    assert "缺少操作参数" in _failed(neither)

    missing = await registry.invoke(
        "write_file",
        {"files": [{"path": "nope.txt", "edits": [{"old_string": "a", "new_string": "b"}]}]},
    )
    assert "不存在" in _failed(missing)

    empty = await registry.invoke("write_file", {"files": []})
    assert "files 不能为空" in _failed(empty)
    assert host.calls == []


async def test_write_file_refuses_create_on_existing_path(tmp_path: Path) -> None:
    """create 撞上已存在的路径：直接拦下（不写盘）；改它用 edits，真要重写用 overwrite。"""
    (tmp_path / "existing.py").write_text("old\n", encoding="utf-8")
    host = _FakeHost()
    registry = build_registry(Workspace(str(tmp_path)), host)  # type: ignore[arg-type]

    clash = await registry.invoke(
        "write_file", {"files": [{"path": "existing.py", "create": "new\n"}]}
    )
    assert "已经存在" in _failed(clash)
    assert "edits" in _failed(clash) and "overwrite" in _failed(clash)
    assert host.calls == []
    assert (tmp_path / "existing.py").read_text(encoding="utf-8") == "old\n"

    # 显式选 overwrite 才允许整文件重写，且回执记为 overwritten。
    allowed = _receipt(
        await registry.invoke(
            "write_file", {"files": [{"path": "existing.py", "overwrite": "new\n"}]}
        )
    )
    assert allowed["ok"] is True
    assert allowed["files"][0]["action"] == "overwritten"
    assert host.files["existing.py"] == "new\n"

    # overwrite 撞上不存在的路径也必须报错（那该用 create）。
    absent = await registry.invoke(
        "write_file", {"files": [{"path": "nope.py", "overwrite": "new\n"}]}
    )
    assert "不存在" in _failed(absent) and "create" in _failed(absent)
    assert not (tmp_path / "nope.py").exists()


async def test_write_file_rejects_extra_fields_and_unknown_ops(tmp_path: Path) -> None:
    """严格按 schema：多余字段、旧的 content 字段都直接拒收。"""
    (tmp_path / "existing.py").write_text("old\n", encoding="utf-8")
    host = _FakeHost()
    registry = build_registry(Workspace(str(tmp_path)), host)  # type: ignore[arg-type]

    extra = await registry.invoke(
        "write_file",
        {"files": [{"path": "existing.py", "create": "new\n", "force": True}]},
    )
    assert "未知字段" in _failed(extra)

    legacy = await registry.invoke(
        "write_file", {"files": [{"path": "existing.py", "content": "new\n"}]}
    )
    assert "未知字段" in _failed(legacy)

    absent = await registry.invoke(
        "write_file",
        {"files": [{"path": "nope.py", "edits": [{"old_string": "a", "new_string": "b"}]}]},
    )
    assert "不存在" in _failed(absent) and "create" in _failed(absent)

    assert host.calls == []
    assert (tmp_path / "existing.py").read_text(encoding="utf-8") == "old\n"
    assert not (tmp_path / "nope.py").exists()


async def test_load_skill_reads_workspace_without_explicit_skills(tmp_path: Path) -> None:
    """技能索引来自工作区，`load_skill` 也必须现读工作区（否则索引有、加载说无）。"""
    skill = tmp_path / ".agents" / "skills" / "demo" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        '---\nname: demo\ndescription: "演示技能。Use when: 用户说「演示」。"\n---\n\n# 演示\n\n正文内容。\n',
        encoding="utf-8",
    )
    registry = build_registry(Workspace(str(tmp_path)), object())  # type: ignore[arg-type]

    out = await registry.invoke("load_skill", {"name": "demo"})
    assert "# 技能 `demo`" in out
    assert "正文内容。" in out

    missing = await registry.invoke("load_skill", {"name": "nope"})
    assert missing.startswith("错误")
    assert "可用技能：demo" in missing


def test_write_file_schema_exposes_files(tmp_path: Path) -> None:
    registry = build_registry(Workspace(str(tmp_path)), object())  # type: ignore[arg-type]
    spec = registry.get("write_file")

    assert spec is not None
    assert spec.schema["required"] == ["files", "goal"]
    files = spec.schema["properties"]["files"]
    assert files["type"] == "array"
    item = files["items"]
    assert set(item["properties"]) == {"path", "create", "edits", "overwrite"}
    assert set(item["required"]) == {"path"}
    assert item["properties"]["create"]["type"] == "string"
    assert item["properties"]["overwrite"]["type"] == "string"
    edits = item["properties"]["edits"]
    assert set(edits["items"]["required"]) == {"old_string", "new_string"}


def test_every_tool_requires_goal_with_context(tmp_path: Path) -> None:
    """所有工具调用都必须带 `goal`，并在描述里说清原因与背景。"""
    registry = build_registry(Workspace(str(tmp_path)), object())  # type: ignore[arg-type]
    for spec in registry.all():
        schema = spec.schema
        assert "goal" in schema["properties"], spec.name
        assert "goal" in schema.get("required", []), spec.name
        description = schema["properties"]["goal"]["description"]
        assert "原因" in description and "背景" in description, spec.name


async def test_safe_run_command_tool_runs_and_formats_output(tmp_path: Path) -> None:
    """`safe_run_command` 工具本体（tools/command_tools.py）：回显命令、退出码与清洗后的输出。"""
    calls: list[tuple[str, str | None]] = []

    class _Host:
        async def run_command(self, command: str, cwd: str | None) -> dict:
            calls.append((command, cwd))
            return {"exitCode": 3, "output": "\x1b[31mboom\x1b[0m"}

    registry = build_registry(Workspace(str(tmp_path)), _Host())  # type: ignore[arg-type]
    out = await registry.invoke("safe_run_command", {"command": "ls -la", "goal": "看目录"})

    assert calls == [("ls -la", None)]
    assert "$ ls -la" in out
    assert "退出码：3" in out
    assert "boom" in out
    assert "\x1b[31m" not in out
