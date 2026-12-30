"""storage.load_session_view / read_jsonl 的大记录过滤回归测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from promptbook_copilot.session import storage


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n",
        encoding="utf-8",
    )


def test_read_jsonl_keep_kinds_skips_unlisted_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "events.jsonl"
    _write_jsonl(
        path,
        [
            {"seq": 1, "ts": "t", "event": "hook_call", "args": {"blob": "x" * 50000}},
            {"seq": 2, "ts": "t", "event": "tool_result", "ok": True},
        ],
    )
    sizes: list[int] = []
    real_loads = json.loads

    def recording_loads(raw: str):
        sizes.append(len(raw))
        return real_loads(raw)

    monkeypatch.setattr(storage.json, "loads", recording_loads)
    records = storage.read_jsonl(path, kind_field="event", keep_kinds={"tool_result"})

    assert [record["event"] for record in records] == ["tool_result"]
    assert sizes and max(sizes) < 1000


def test_load_session_view_skips_giant_hook_call_and_request_records(tmp_path: Path) -> None:
    directory = tmp_path / "conv-1"
    directory.mkdir()
    blob = "x" * 200000
    _write_jsonl(
        directory / "events.jsonl",
        [
            {"seq": 1, "ts": "t", "event": "turn.start", "runId": "r1", "turnId": "t1"},
            {
                "seq": 2,
                "ts": "t",
                "event": "hook_call",
                "runId": "r1",
                "args": {"input": {"text": blob}},
            },
            {"seq": 3, "ts": "t", "event": "tool_result", "runId": "r1", "ok": True, "preview": "ok"},
        ],
    )
    _write_jsonl(
        directory / "requests.jsonl",
        [
            {"seq": 4, "ts": "t", "runId": "r1", "phase": "request", "messages": [{"role": "user", "content": blob}]},
            {"seq": 5, "ts": "t", "runId": "r1", "phase": "plan", "messages": [{"role": "user", "content": "做点事"}]},
            {"seq": 6, "ts": "t", "runId": "r1", "phase": "answer", "content": "答"},
        ],
    )
    (directory / "meta.json").write_text(
        json.dumps(
            {
                "conversationId": "conv-1",
                "title": "标题",
                "preview": "预览",
                "turnCount": 1,
                "lastActivityAt": "2026-01-01T00:00:00+0800",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    view = storage.load_session_view(str(directory), "conv-1")

    assert len(view["turns"]) == 1
    assert view["turns"][0]["prompt"] == "做点事"
    kinds = [event["kind"] for event in view["turns"][0]["events"]]
    assert "tool_result" in kinds
    assert "hook_result" not in kinds
    assert view["history"] == [
        {"role": "user", "content": "做点事"},
        {"role": "assistant", "content": "答"},
    ]


def _write_view_fixture(directory: Path, reasoning_text: str = "思" * 100) -> None:
    _write_jsonl(
        directory / "events.jsonl",
        [
            {"seq": 1, "ts": "t", "event": "turn.start", "runId": "r1", "turnId": "t1"},
            {
                "seq": 2,
                "ts": "t",
                "event": "llm.response",
                "runId": "r1",
                "reasoning": reasoning_text,
            },
            # 空转的 hook_result：decision=pass 且没有 token usage → 前端 applyEvent 什么都不做。
            {"seq": 3, "ts": "t", "event": "hook_result", "runId": "r1", "decision": "pass", "meta": {}},
            # 有提示决策的 → 必须保留。
            {
                "seq": 4,
                "ts": "t",
                "event": "hook_result",
                "runId": "r1",
                "decision": "feedback",
                "summary": "请改",
                "meta": {},
            },
            # 带 token usage 的 → 必须保留（前端要统计 hookCalls / hookUsage）。
            {
                "seq": 5,
                "ts": "t",
                "event": "hook_result",
                "runId": "r1",
                "decision": "pass",
                "meta": {"usage": {"prompt": 10, "completion": 2}},
            },
            {"seq": 6, "ts": "t", "event": "run.status", "runId": "r1", "status": "ok"},
        ],
    )
    _write_jsonl(
        directory / "requests.jsonl",
        [
            {
                "seq": 7,
                "ts": "t",
                "runId": "r1",
                "phase": "plan",
                "messages": [{"role": "user", "content": "做点事"}],
            },
            {"seq": 8, "ts": "t", "runId": "r1", "phase": "answer", "content": "答"},
        ],
    )
    (directory / "meta.json").write_text(
        json.dumps({"conversationId": "conv-1", "title": "标题", "turnCount": 1}),
        encoding="utf-8",
    )


def test_load_session_view_drops_noop_hook_results_and_slims_reasoning(tmp_path: Path) -> None:
    directory = tmp_path / "conv-1"
    directory.mkdir()
    _write_view_fixture(directory)

    view = storage.load_session_view(str(directory), "conv-1")
    events = view["turns"][0]["events"]

    hooks = [event for event in events if event["kind"] == "hook_result"]
    assert [event["decision"] for event in hooks] == ["feedback", "pass"]
    assert hooks[1]["meta"]["usage"]["prompt"] == 10

    reasoning = next(event for event in events if event["kind"] == "reasoning")
    assert "text" not in reasoning
    assert reasoning["chars"] == 100
    locator = reasoning["locator"]
    assert storage.load_session_reasoning(str(directory), "conv-1", locator) == "思" * 100
    # 多个 locator 用逗号拼时按顺序拼接。
    assert storage.load_session_reasoning(str(directory), "conv-1", f"{locator},{locator}") == "思" * 200
    assert storage.load_session_reasoning(str(directory), "conv-1", "9:9") == ""
    # 第一次加载会把完整视图落成缓存。
    assert (directory / "view-cache.json").is_file()


def test_load_session_view_cache_hit_and_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "conv-1"
    directory.mkdir()
    _write_view_fixture(directory)

    calls: list[int] = []
    real_compute = storage._compute_session_view

    def counting_compute(*args, **kwargs):
        calls.append(1)
        return real_compute(*args, **kwargs)

    monkeypatch.setattr(storage, "_compute_session_view", counting_compute)

    dir_mtime = directory.stat().st_mtime_ns
    first = storage.load_session_view(str(directory), "conv-1")
    assert len(calls) == 1
    assert directory.stat().st_mtime_ns == dir_mtime  # 写缓存不改目录 mtime
    second = storage.load_session_view(str(directory), "conv-1")
    assert len(calls) == 1  # 命中缓存：不再重读 events.jsonl
    assert second == first

    # 往 events.jsonl 追加一条事件 → size/mtime 变了 → 缓存失效、重新计算。
    appended = {"seq": 99, "ts": "t", "event": "notice", "runId": "r1", "text": "又来一条"}
    with (directory / "events.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(appended) + "\n")
    storage.load_session_view(str(directory), "conv-1")
    assert len(calls) == 2
