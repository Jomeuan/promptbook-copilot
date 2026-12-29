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
