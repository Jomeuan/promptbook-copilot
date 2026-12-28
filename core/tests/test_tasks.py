"""通知器单测：登记、完成、取消、park/wake 的最小事实验证。"""

from __future__ import annotations

import asyncio

from promptbook_copilot.tasks import (
    MAX_LOG_LINES,
    Notifier,
    clean_terminal,
    normalize_task_id,
    read_log_tail,
    render_results,
)


def test_finish_reports_once() -> None:
    notifier = Notifier()
    record = notifier.create("c1", label="build", command="make", log_path="/tmp/a.log")

    assert len(notifier.pending("c1")) == 1
    notifier.finish(record.id, exit_code=0, tail="ok")
    assert notifier.pending("c1") == []

    first = notifier.take_finished("c1")
    second = notifier.take_finished("c1")
    assert [item.id for item in first] == [record.id]
    assert first[0].ok is True
    assert second == []  # 不会重复汇报


def test_finish_after_cancel_keeps_verdict() -> None:
    notifier = Notifier()
    record = notifier.create("c1", label="x", command="sleep 9", log_path="/tmp/a.log")

    notifier.cancel([record.id])
    # 迟到的回调只补输出，不改判定（否则会覆盖「已取消」）
    notifier.finish(record.id, exit_code=0, tail="late")
    assert record.state == "cancelled"
    assert record.tail == "late"
    assert notifier.pending("c1") == []


def test_conversations_are_isolated() -> None:
    notifier = Notifier()
    notifier.create("c1", label="a", command="x", log_path="/tmp/a.log")
    assert notifier.pending("c2") == []
    assert len(notifier.pending("c1")) == 1


async def test_wait_wakes_on_finish() -> None:
    notifier = Notifier()
    record = notifier.create("c1", label="a", command="x", log_path="/tmp/a.log")

    async def finish_soon() -> None:
        await asyncio.sleep(0.05)
        notifier.finish(record.id, exit_code=0, tail="done")

    asyncio.get_running_loop().create_task(finish_soon())
    finished, outcome = await notifier.wait("c1", timeout_s=2.0)

    assert outcome == "done"
    assert [item.id for item in finished] == [record.id]


async def test_wait_cancelled_takes_priority() -> None:
    notifier = Notifier()
    record = notifier.create("c1", label="a", command="x", log_path="/tmp/a.log")
    # 任务已被取消：即使登记表里已经没有 running 任务，也必须返回 cancelled 而不是 done。
    notifier.cancel([record.id])

    finished, outcome = await notifier.wait("c1", timeout_s=2.0, should_cancel=lambda: True)

    assert outcome == "cancelled"
    assert [item.id for item in finished] == [record.id]


async def test_wait_times_out_without_killing() -> None:
    notifier = Notifier()
    record = notifier.create("c1", label="a", command="x", log_path="/tmp/a.log")

    finished, outcome = await notifier.wait("c1", timeout_s=0.1)

    assert outcome == "timeout"
    assert finished == []
    # 超时不改任务状态：任务继续在后台跑
    assert notifier.pending("c1") and notifier.pending("c1")[0].id == record.id


def test_render_results_contains_exit_and_tail() -> None:
    notifier = Notifier()
    record = notifier.create("c1", label="build", command="make", log_path="/tmp/a.log")
    notifier.finish(record.id, exit_code=2, tail="error: boom")

    text = render_results([record])

    assert "task:" + record.id in text
    assert "exit=2" in text
    assert "error: boom" in text


def test_normalize_task_id_accepts_rendered_prefix() -> None:
    # 模型会把渲染里的 `task:<id>` 与反引号一起传回来（线上就这么踩过）。
    assert normalize_task_id("task:68645886") == "68645886"
    assert normalize_task_id("`task:68645886`") == "68645886"
    assert normalize_task_id("  `68645886` ") == "68645886"
    assert normalize_task_id(None) == ""


def test_control_sequences_are_stripped_from_tail() -> None:
    notifier = Notifier()
    record = notifier.create("c1", label="a", command="x", log_path="/tmp/a.log")
    raw = "\x1b]633;C\x07done\n\x1b]0;user@host:~/ws\x07\x1b[32m ok \x1b[0m"

    notifier.finish(record.id, exit_code=0, tail=raw)
    text = render_results([record])

    assert "633" not in text
    assert "user@host" not in text
    assert "\x1b" not in text
    assert "done" in text and "ok" in text
    assert clean_terminal("\x1b]0;t\x07plain") == "plain"


def test_read_log_tail_returns_last_lines(tmp_path) -> None:
    path = tmp_path / "t.log"
    path.write_text("\n".join(f"line{i}" for i in range(1, 201)), encoding="utf-8")

    body, truncated = read_log_tail(str(path), 5)

    assert body.splitlines() == ["line196", "line197", "line198", "line199", "line200"]
    assert truncated is True


def test_read_log_tail_strips_control_sequences(tmp_path) -> None:
    path = tmp_path / "t.log"
    # 真实形态：OSC 633 是 BEL 终止的，正文在序列之后。
    path.write_text("\x1b]633;C\x07build ok\n\x1b[0m\x1b]0;title\x07", encoding="utf-8")

    body, _ = read_log_tail(str(path), 10)

    assert "633" not in body and "title" not in body and "\x1b" not in body
    assert "build ok" in body


def test_unterminated_osc_does_not_leak() -> None:
    # 截断 / 特殊终端里可能没有 BEL 终止符：至少不能把 ESC 序列本身漏给模型。
    assert clean_terminal("\x1b]633;Cmarks") == ""
    assert clean_terminal("a\n\x1b]633;C\nb") == "a\n\nb"


def test_read_log_tail_missing_file_raises(tmp_path) -> None:
    import pytest

    with pytest.raises(FileNotFoundError):
        read_log_tail(str(tmp_path / "nope.log"))


def test_read_log_tail_zero_tail_lines_still_returns_something(tmp_path) -> None:
    path = tmp_path / "t.log"
    path.write_text("a\nb\n", encoding="utf-8")

    body, _ = read_log_tail(str(path), 0)

    assert body == "b"


def test_read_log_tail_caps_huge_lines(tmp_path) -> None:
    path = tmp_path / "t.log"
    path.write_text("\n".join(f"x{i}" for i in range(5000)), encoding="utf-8")

    body, truncated = read_log_tail(str(path), 10_000)

    # 行数上限压到 MAX_LOG_LINES，不会把 5000 行全塞进上下文
    assert len(body.splitlines()) == MAX_LOG_LINES
    assert truncated is True
