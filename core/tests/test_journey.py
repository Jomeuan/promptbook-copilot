"""行程树单测：工具摘要、重试折叠、渲染预算、确定性压缩、持久化与溯源。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage

from promptbook_copilot.store.journey import (
    JOURNEY_PREFIX,
    JourneyForest,
    JourneyStore,
    RunDigest,
    ToolDigest,
    TurnDigest,
    append_digest,
    build_run_digest,
    build_tool_digest,
    compact,
    has_run_snapshot,
    render_run,
    render_turn,
    render_turns,
)


def _tool_call(call_id: str = "c1", name: str = "read_file", args: dict | None = None) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": name,
                "args": args or {"path": "a.py"},
                "id": call_id,
                "type": "tool_call",
            }
        ],
    )


def _tag(message: Any, *, run_id: str = "", turn_id: str = "") -> Any:
    kwargs = dict(getattr(message, "additional_kwargs", {}) or {})
    if run_id:
        kwargs["journey_run"] = run_id
    if turn_id:
        kwargs["journey_turn"] = turn_id
    message.additional_kwargs = kwargs
    return message


# ---------------------------------------------------------------- Run 级摘要


def test_build_tool_digest_extracts_conclusion_and_ref() -> None:
    output = (
        "`a.py` 第 1-10 行 / 共 10 行（120 bytes）：\n"
        "```\n"
        "1| print('hi')\n"
        "```"
    )
    digest = build_tool_digest(
        "read_file",
        {"goal": "读 a.py", "files": [{"path": "a.py"}]},
        output,
        ok=True,
        call_id="call_1",
    )

    assert digest.tool == "read_file"
    assert digest.goal == "读 a.py"
    assert digest.status == "ok"
    assert digest.ref == "tool:call_1"
    assert "第 1-10 行" in digest.conclusion
    assert digest.paths == ("a.py",)


def test_build_tool_digest_reads_write_receipt() -> None:
    output = json.dumps(
        {"ok": True, "files": [{"path": "a.py", "action": "created", "lines": 30}]}
    )
    digest = build_tool_digest(
        "write_file",
        {"files": [{"path": "a.py", "create": "x"}]},
        output,
        ok=True,
        call_id="c2",
    )

    assert digest.status == "ok"
    assert "created a.py" in digest.conclusion
    assert "30 行" in digest.conclusion


def test_build_tool_digest_marks_failed_and_blocked() -> None:
    failed = build_tool_digest(
        "safe_run_command",
        {"command": "pytest", "goal": "跑单测"},
        "错误：工具 `safe_run_command` 执行失败：RuntimeError: boom",
        ok=False,
        call_id="c3",
    )
    assert failed.status == "failed"
    assert "boom" in failed.conclusion or "失败" in failed.conclusion

    blocked = build_tool_digest(
        "safe_run_command",
        {"command": "rm -rf /", "goal": "清理"},
        "错误：工具 `safe_run_command` 未执行（pre-tool `permission`）：不在白名单",
        ok=False,
        call_id="c4",
        blocked=True,
    )
    assert blocked.status == "blocked"
    assert "未执行" in blocked.conclusion


def test_append_digest_folds_consecutive_retries() -> None:
    first = build_tool_digest(
        "read_file", {"files": [{"path": "a.py"}]}, "错误：读取失败", ok=False, call_id="c1"
    )
    retry = build_tool_digest(
        "read_file",
        {"files": [{"path": "a.py"}], "goal": "换一种写法再读"},
        "`a.py` 第 1-3 行 / 共 3 行（10 bytes）：",
        ok=True,
        call_id="c2",
    )
    digests: list[ToolDigest] = []
    append_digest(digests, first)
    append_digest(digests, retry)

    assert len(digests) == 1
    assert digests[0].status == "ok"
    assert digests[0].attempts == 2
    assert digests[0].call_id == "c2"

    run = build_run_digest(
        run_id="r1",
        turn_id="t1",
        goal="任务",
        outcome="完成",
        status="ok",
        tools=digests,
        steps=2,
        tool_calls=2,
    )
    assert [item.status for item in run.chain] == ["ok"]
    assert run.failures == ()


def test_run_digest_separates_chain_and_failures() -> None:
    ok_tool = build_tool_digest("read_file", {"files": [{"path": "a.py"}]}, "`a.py` 第 1-2 行", ok=True, call_id="c1")
    bad_tool = build_tool_digest("safe_run_command", {"command": "x"}, "错误：boom", ok=False, call_id="c2")
    run = build_run_digest(
        run_id="r1",
        turn_id="t1",
        goal="任务",
        outcome="",
        status="error",
        tools=[ok_tool, bad_tool],
    )

    assert [item.call_id for item in run.chain] == ["c1"]
    assert [item.call_id for item in run.failures] == ["c2"]


# ---------------------------------------------------------------- 渲染 / 预算


def test_render_run_includes_goal_failures_and_refs() -> None:
    run = RunDigest(
        run_id="r-1",
        turn_id="t-1",
        goal="任务",
        outcome="",
        status="ok",
        chain=(
            ToolDigest(
                call_id="t1",
                tool="read_file",
                goal="读 a.py",
                conclusion="定位到入口",
                status="ok",
                ref="tool:t1",
            ),
        ),
        failures=(
            ToolDigest(
                call_id="t2",
                tool="safe_run_command",
                goal="跑单测",
                conclusion="ModuleNotFoundError: pytest",
                status="failed",
                ref="tool:t2",
            ),
        ),
        steps=3,
        tool_calls=2,
    )

    text = render_run(run)

    assert text.startswith("[journey:run] run=r-1 status=ok")
    assert 'goal="读 a.py"' in text
    assert "定位到入口" in text
    assert "失败（勿原样重试）" in text
    assert "ModuleNotFoundError: pytest" in text
    # 行首的 call_id 就是溯源 id，不再重复写 `(ref: ...)`
    assert text.count("t1") == 1
    assert "(ref:" not in text


def test_render_run_respects_budget_and_keeps_newest() -> None:
    chain = tuple(
        ToolDigest(
            call_id=f"c{index}",
            tool="read_file",
            goal=f"读 file{index}.py",
            conclusion="读完",
            status="ok",
            ref=f"tool:c{index}",
        )
        for index in range(40)
    )
    run = RunDigest(
        run_id="r-1",
        turn_id="t-1",
        goal="任务",
        outcome="",
        status="ok",
        chain=chain,
        steps=40,
        tool_calls=40,
    )

    text = render_run(run, budget=120)

    assert "[journey:run]" in text
    assert "c39" in text  # 最新的工具链保留
    assert "c0" not in text  # 最旧的被裁掉


def test_render_turns_lists_roots_without_aggregation() -> None:
    turns = tuple(
        TurnDigest(
            turn_id=f"t{index}",
            prompt=f"问题{index}",
            answer=f"回复{index}",
            status="ok",
        )
        for index in range(1, 11)
    )

    text = render_turns(turns, limit=8)

    assert text.startswith("[journey:turns]")
    # 只列最近 8 条：最早的 #1 / #2 整行省略，不聚合
    assert "#1 " not in text
    assert "#2 " not in text
    assert "#3 turn=t3 用户输入: 问题3 → 最终回复: 回复3" in text
    assert "#10 turn=t10 用户输入: 问题10 → 最终回复: 回复10" in text
    assert text.count("\n#") == 8


def test_render_turns_injects_full_answers_without_summarizing() -> None:
    answer = "首行结论\n" + ("完整最终回复。" * 30) + "\n末行备注"
    turns = tuple(
        TurnDigest(turn_id=f"t{index}", prompt=f"问题{index}", answer=answer)
        for index in range(1, 4)
    )

    text = render_turns(turns, limit=8)

    # 最终回复原样完整注入：不折叠空白、不截断，也不因 token 预算丢旧 Turn
    assert text.count(answer) == 3
    assert "…" not in text


def test_render_turn_includes_turn_id_user_input_and_answer() -> None:
    turn = TurnDigest(
        turn_id="t1",
        prompt="修 bug",
        answer="已修复",
        status="ok",
    )
    text = render_turn(turn)

    assert text.startswith("[journey:turn] turn=t1")
    assert "用户输入: 修 bug" in text
    assert "最终回复: 已修复" in text
    assert "状态:" not in text


def test_render_turn_shows_non_ok_status() -> None:
    text = render_turn(TurnDigest(turn_id="t1", prompt="任务", answer="", status="cancelled"))

    assert "状态: cancelled" in text


# ---------------------------------------------------------------- 确定性压缩


def test_compact_keeps_protected_messages() -> None:
    messages: list[AnyMessage] = [
        HumanMessage(content="[instruction:python] 写类型注解", id="i1"),
        HumanMessage(content="任务", id="u1"),
        _tool_call("c1"),
        ToolMessage(content="r", tool_call_id="c1", name="read_file", id="t1"),
        HumanMessage(content="[hook:lint] 没过检查", id="h1"),
    ]

    out = compact(messages, run_id="r1", turn_id="t1")

    contents = [str(message.content) for message in out]
    assert contents[0].startswith("[instruction:python]")
    assert any(item.startswith("[hook:lint]") for item in contents)
    # 当前 Run 的消息原样保留（含 tool_call 配对）
    assert len(out) == 5
    assert any(getattr(message, "tool_calls", None) for message in out)
    assert any(message.id == "t1" for message in out)


def test_compact_folds_finished_run_into_snapshot() -> None:
    old_run = RunDigest(
        run_id="r0",
        turn_id="t1",
        goal="第一步",
        outcome="完成",
        status="ok",
        chain=(
            ToolDigest(
                call_id="c1",
                tool="read_file",
                goal="读 a.py",
                conclusion="读完",
                status="ok",
                ref="tool:c1",
            ),
        ),
        steps=1,
        tool_calls=1,
    )
    messages: list[AnyMessage] = [
        _tag(HumanMessage(content="任务", id="u1"), run_id="r1", turn_id="t1"),
        _tag(_tool_call("c1"), run_id="r0", turn_id="t1"),
        _tag(ToolMessage(content="r" * 500, tool_call_id="c1", id="t1"), run_id="r0", turn_id="t1"),
        _tag(AIMessage(content="中间结论", id="a0"), run_id="r0", turn_id="t1"),
        _tag(AIMessage(content="", id="a1"), run_id="r1", turn_id="t1"),
    ]

    out = compact(
        messages,
        run_id="r1",
        turn_id="t1",
        runs={"r0": old_run},
        completed_turns=[],
        keep_tokens=100,
    )

    contents = [str(message.content) for message in out]
    # 旧的工具段被折叠成一条 [journey:run] 快照，原文（500 个 r）不再进历史
    snapshots = [text for text in contents if text.startswith(JOURNEY_PREFIX)]
    assert len(snapshots) == 1
    assert "读 a.py" in snapshots[0]
    assert "r" * 500 not in "".join(contents)
    # 同一 Run 的其余消息（AI 自由文本）也被折叠掉，避免与快照重复
    assert all(message.id != "a0" for message in out)
    # 当前 Run 的用户消息与回复保留
    assert any(message.id == "u1" for message in out)
    assert any(message.id == "a1" for message in out)


def test_compact_drops_finished_turn_body() -> None:
    messages: list[AnyMessage] = [
        _tag(HumanMessage(content="上一轮问题", id="u0"), run_id="r0", turn_id="t0"),
        _tag(AIMessage(content="上一轮回答", id="a0"), run_id="r0", turn_id="t0"),
        _tag(HumanMessage(content="这一轮问题", id="u1"), run_id="r1", turn_id="t1"),
    ]

    out = compact(
        messages,
        run_id="r1",
        turn_id="t1",
        runs={},
        completed_turns={"t0"},
    )

    contents = [str(message.content) for message in out]
    assert "上一轮问题" not in contents
    assert "上一轮回答" not in contents
    assert contents == ["这一轮问题"]


def test_compact_drops_orphan_tool_messages() -> None:
    messages: list[AnyMessage] = [
        HumanMessage(content="任务", id="u1"),
        ToolMessage(content="孤立结果", tool_call_id="c9", id="t1"),
        _tool_call("c2"),
        ToolMessage(content="正常结果", tool_call_id="c2", id="t2"),
    ]

    out = compact(messages, run_id="r1", turn_id="t1")

    ids = [message.id for message in out]
    assert "t1" not in ids
    assert "t2" in ids


def test_compact_keeps_invalid_tool_call_pair() -> None:
    """invalid_tool_calls 也是 assistant 声明过的 call：报错 ToolMessage 不能当孤儿删。"""
    messages: list[AnyMessage] = [
        HumanMessage(content="任务", id="u1"),
        AIMessage(
            content="",
            id="a1",
            invalid_tool_calls=[
                {
                    "name": "write_file",
                    "args": "{bad json",
                    "id": "c2",
                    "error": "参数不是合法 JSON 对象",
                    "type": "invalid_tool_call",
                }
            ],
        ),
        ToolMessage(
            content="错误：工具参数无法解析",
            tool_call_id="c2",
            name="write_file",
            status="error",
            id="t1",
        ),
    ]

    out = compact(messages, run_id="r1", turn_id="t1")

    assert [message.id for message in out] == ["u1", "a1", "t1"]


def test_call_ids_include_invalid_tool_calls() -> None:
    from promptbook_copilot.store.journey import _call_ids

    message = AIMessage(
        content="",
        invalid_tool_calls=[
            {
                "name": "write_file",
                "args": "{bad",
                "id": "c2",
                "error": "x",
                "type": "invalid_tool_call",
            }
        ],
    )

    assert _call_ids(message) == {"c2"}


def test_compact_budget_trims_oldest_units_but_keeps_last() -> None:
    messages: list[AnyMessage] = [
        HumanMessage(content="[instruction:python] 规则", id="i1"),
        HumanMessage(content="很早的消息" + "x" * 2000, id="u1"),
        _tool_call("c1"),
        ToolMessage(content="y" * 2000, tool_call_id="c1", id="t1"),
        HumanMessage(content="最近的消息", id="u2"),
    ]

    out = compact(messages, run_id="r1", turn_id="t1", keep_tokens=50)

    contents = [str(message.content) for message in out]
    # 受保护消息永不丢；最新 1 个 unit 必留
    assert any(item.startswith("[instruction:python]") for item in contents)
    assert "最近的消息" in contents
    assert not any(item.startswith("很早的消息") for item in contents)


def test_compact_is_stable_when_called_twice() -> None:
    old_run = RunDigest(
        run_id="r0",
        turn_id="t1",
        goal="第一步",
        outcome="完成",
        status="ok",
        chain=(ToolDigest(call_id="c1", tool="read_file", goal="读", conclusion="完", ref="tool:c1"),),
    )
    messages: list[AnyMessage] = [
        _tag(HumanMessage(content="任务", id="u1"), run_id="r1", turn_id="t1"),
        _tag(_tool_call("c1"), run_id="r0", turn_id="t1"),
        _tag(
            ToolMessage(content="r" * 500, tool_call_id="c1", id="t1"),
            run_id="r0",
            turn_id="t1",
        ),
    ]
    first = compact(messages, run_id="r1", turn_id="t1", runs={"r0": old_run}, keep_tokens=100)
    second = compact(first, run_id="r1", turn_id="t1", runs={"r0": old_run}, keep_tokens=100)

    assert [str(m.content) for m in first] == [str(m.content) for m in second]
    assert sum(1 for m in second if str(m.content).startswith("[journey:run]")) == 1


def _current_run_messages() -> list[AnyMessage]:
    """当前 Run：两轮工具调用，尾部是最后一次工具结果（首轮输出较大，用于触发预算折叠）。"""
    return [
        _tag(HumanMessage(content="介绍本项目", id="u1"), run_id="r1", turn_id="t1"),
        _tag(_tool_call("c1", "read_file", {"path": "a.py"}), run_id="r1", turn_id="t1"),
        _tag(
            ToolMessage(
                content="`a.py` 第 1-20 行 / 共 20 行\n" + "x" * 400,
                tool_call_id="c1",
                id="t1",
            ),
            run_id="r1",
            turn_id="t1",
        ),
        _tag(
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_file", "args": {"path": "b.py"}, "id": "c2", "type": "tool_call"}
                ],
                id="a2",
            ),
            run_id="r1",
            turn_id="t1",
        ),
        _tag(
            ToolMessage(content="`b.py` 第 1-5 行 / 共 5 行", tool_call_id="c2", id="t2"),
            run_id="r1",
            turn_id="t1",
        ),
    ]


def _current_run_digests() -> list[ToolDigest]:
    return [
        build_tool_digest(
            "read_file",
            {"files": [{"path": "a.py"}], "goal": "读 a.py"},
            "`a.py` 第 1-20 行 / 共 20 行",
            ok=True,
            call_id="c1",
        ),
        build_tool_digest(
            "read_file",
            {"files": [{"path": "b.py"}], "goal": "读 b.py"},
            "`b.py` 第 1-5 行 / 共 5 行",
            ok=True,
            call_id="c2",
        ),
    ]


def test_compact_keeps_current_run_tool_units_within_budget() -> None:
    """预算内不做 Run 级摘要：当前 Run 的工具段原文全部保留、不生成快照。"""
    messages = _current_run_messages()

    out = compact(
        messages,
        run_id="r1",
        turn_id="t1",
        current_tools=_current_run_digests(),
        run_budget=400,
        keep_tokens=10_000,
    )

    # 未超预算：所有工具段原样保留，不出现 [journey:run] 快照
    assert [str(message.content) for message in out] == [
        str(message.content) for message in messages
    ]
    assert not any(str(message.content).startswith(JOURNEY_PREFIX) for message in out)


def test_compact_folds_old_current_run_units_only_when_over_budget() -> None:
    messages = _current_run_messages()
    digests = _current_run_digests()

    out = compact(
        messages,
        run_id="r1",
        turn_id="t1",
        current_tools=digests,
        run_budget=400,
        keep_tokens=100,
    )

    contents = [str(message.content) for message in out]
    # 超预算后只折叠最旧一轮工具段；最后一轮（c2 + 工具结果）原文保留
    snapshots = [text for text in contents if text.startswith("[journey:run]")]
    assert len(snapshots) == 1
    assert "c1" in snapshots[0] and "读 a.py" in snapshots[0]
    assert "c2" not in snapshots[0]
    ids = [message.id for message in out]
    assert "t1" not in ids and "c2" not in ids
    assert "t2" in ids
    # 用户消息保留
    assert contents[0] == "介绍本项目"


def test_compact_folds_all_current_run_units_when_tail_is_not_tool_result() -> None:
    messages = [
        *_current_run_messages(),
        _tag(
            HumanMessage(content="[hook:critic] 请核实 readme", id="h1"),
            run_id="r1",
            turn_id="t1",
        ),
    ]

    out = compact(
        messages,
        run_id="r1",
        turn_id="t1",
        current_tools=_current_run_digests(),
        run_budget=400,
        keep_tokens=40,
    )

    contents = [str(message.content) for message in out]
    snapshots = [text for text in contents if text.startswith("[journey:run]")]
    assert len(snapshots) == 1
    assert "c1" in snapshots[0] and "c2" in snapshots[0]
    # 工具对全部折叠：不再有任何 tool 消息
    assert not any(getattr(message, "type", "") == "tool" for message in out)
    # 受保护的 hook 反馈保留
    assert any(text.startswith("[hook:critic]") for text in contents)


def test_compact_target_tokens_keeps_folding_until_below_target() -> None:
    """超过触发阈值后，会一直折叠直到回落 target_tokens 以下（不仅压到触发阈值）。"""
    messages = [
        *_current_run_messages(),
        _tag(
            HumanMessage(content="[hook:critic] 请核实 readme", id="h1"),
            run_id="r1",
            turn_id="t1",
        ),
    ]
    digests = _current_run_digests()

    only_trigger = compact(
        messages,
        run_id="r1",
        turn_id="t1",
        current_tools=digests,
        run_budget=400,
        keep_tokens=150,
    )
    targeted = compact(
        messages,
        run_id="r1",
        turn_id="t1",
        current_tools=digests,
        run_budget=400,
        keep_tokens=150,
        target_tokens=40,
    )

    # 只压到触发阈值：只折叠最旧一轮，最后一轮原文仍在
    assert any(message.id == "t2" for message in only_trigger)
    # 目标阈值更低：继续折叠，最后一轮也被折叠进快照
    assert not any(message.id == "t2" for message in targeted)
    snapshots = [m for m in targeted if str(m.content).startswith("[journey:run]")]
    assert len(snapshots) == 1
    assert "c1" in snapshots[0].content and "c2" in snapshots[0].content
    # 受保护的 hook 反馈始终保留
    assert any(message.id == "h1" for message in targeted)


def test_compact_target_tokens_does_not_trim_below_trigger() -> None:
    """未超过触发阈值时不压缩：即使 target_tokens 低于当前总 token 也保持原样。"""
    messages = _current_run_messages()

    out = compact(
        messages,
        run_id="r1",
        turn_id="t1",
        current_tools=_current_run_digests(),
        run_budget=400,
        keep_tokens=10_000,
        target_tokens=10,
    )

    assert [str(message.content) for message in out] == [
        str(message.content) for message in messages
    ]


def test_compact_regenerates_snapshot_without_duplicating() -> None:
    """反复压缩时旧快照被新快照替换：条目只增不重。"""
    first = compact(
        _current_run_messages(),
        run_id="r1",
        turn_id="t1",
        current_tools=_current_run_digests(),
        run_budget=400,
        keep_tokens=100,
    )
    # 追加下一轮工具调用后再次压缩
    extended = [
        *first,
        _tag(
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_file", "args": {"path": "c.py"}, "id": "c3", "type": "tool_call"}
                ],
                id="a3",
            ),
            run_id="r1",
            turn_id="t1",
        ),
        _tag(
            ToolMessage(content="`c.py` 第 1-3 行 / 共 3 行", tool_call_id="c3", id="t3"),
            run_id="r1",
            turn_id="t1",
        ),
    ]
    digests = [
        *_current_run_digests(),
        build_tool_digest(
            "read_file",
            {"files": [{"path": "c.py"}], "goal": "读 c.py"},
            "`c.py` 第 1-3 行 / 共 3 行",
            ok=True,
            call_id="c3",
        ),
    ]

    second = compact(
        extended,
        run_id="r1",
        turn_id="t1",
        current_tools=digests,
        run_budget=400,
        keep_tokens=100,
    )

    contents = [str(message.content) for message in second]
    snapshots = [text for text in contents if text.startswith("[journey:run]")]
    assert len(snapshots) == 1
    # c1/c2 已在快照里，c3 仍是原文保留的最后一轮
    assert "c1" in snapshots[0] and "c2" in snapshots[0]
    assert "c3" not in snapshots[0]
    assert any(message.id == "t3" for message in second)
    # 幂等：再压一次结果不变
    third = compact(
        second,
        run_id="r1",
        turn_id="t1",
        current_tools=digests,
        run_budget=400,
        keep_tokens=100,
    )
    assert [str(m.content) for m in third] == contents


def test_has_run_snapshot_detects_current_run_snapshot() -> None:
    assert has_run_snapshot(_current_run_messages(), "r1") is False
    folded = compact(
        _current_run_messages(),
        run_id="r1",
        turn_id="t1",
        current_tools=_current_run_digests(),
        run_budget=400,
        keep_tokens=100,
    )
    assert has_run_snapshot(folded, "r1") is True
    assert has_run_snapshot(folded, "r2") is False


def test_compact_falls_back_to_messages_when_digest_missing() -> None:
    """当前 Run 的摘要缺失（如恢复后）时，从消息原地构造摘要，仍能折叠。"""
    out = compact(
        _current_run_messages(),
        run_id="r1",
        turn_id="t1",
        current_tools=[],
        run_budget=400,
        keep_tokens=100,
    )

    contents = [str(message.content) for message in out]
    snapshots = [text for text in contents if text.startswith("[journey:run]")]
    assert len(snapshots) == 1
    assert "c1" in snapshots[0]
    assert any(message.id == "t2" for message in out)


# ---------------------------------------------------------------- 持久化 / 溯源


def test_journey_store_persists_and_reloads(tmp_path: Path) -> None:
    store = JourneyStore(str(tmp_path))
    run = RunDigest(
        run_id="r1",
        turn_id="t1",
        goal="任务",
        outcome="完成",
        status="ok",
        chain=(ToolDigest(call_id="c1", tool="read_file", goal="读", conclusion="完", ref="tool:c1"),),
        steps=1,
        tool_calls=1,
    )
    turn = TurnDigest(turn_id="t1", prompt="任务", answer="完成", run_ids=("r1",))
    store.save_run(run)
    store.save_turn(turn)
    # 同一 turn 再次保存：版本递增，但读取只取最新
    store.save_turn(
        TurnDigest(turn_id="t1", prompt="任务", answer="已完成", run_ids=("r1",))
    )

    (tmp_path / "journey.jsonl").read_text(encoding="utf-8")

    reloaded = JourneyStore(str(tmp_path))
    reloaded.load()

    assert reloaded.run("r1") is not None
    assert reloaded.turn("t1").answer == "已完成"
    assert len(reloaded.turns()) == 1
    assert reloaded.completed_turn_ids() == {"t1"}
    assert reloaded.forest().turns[0].prompt == "任务"
    assert reloaded.runs_for_turn("t1")[0].run_id == "r1"


def test_journey_store_remember_and_recall(tmp_path: Path) -> None:
    store = JourneyStore(str(tmp_path))
    store.remember(
        ref="tool:c1",
        kind="tool",
        tool="read_file",
        content="原文内容：关键行在这里",
        run_id="r1",
        turn_id="t1",
    )
    store.remember(ref="msg:m1", kind="ai", content="普通回答", run_id="r1", turn_id="t1")
    # 同 ref 去重
    store.remember(ref="tool:c1", kind="tool", content="不应覆盖", run_id="r1", turn_id="t1")

    by_ref = store.recall(ref="tool:c1")
    assert by_ref["ok"] is True
    assert by_ref["matches"][0]["content"] == "原文内容：关键行在这里"

    by_turn = store.recall(ref="turn:t1", limit=5)
    assert by_turn["ok"] is True
    assert by_turn["total"] == 2

    by_query = store.recall(query="关键行")
    assert by_query["ok"] is True
    assert by_query["matches"][0]["ref"] == "tool:c1"

    # 工具链行首就是 call_id：裸 id 也能找回原文
    by_bare = store.recall(ref="c1")
    assert by_bare["ok"] is True
    assert by_bare["matches"][0]["ref"] == "tool:c1"

    missing = store.recall(ref="tool:nope")
    assert missing["ok"] is False
    assert "hint" in missing

    # 重新加载后仍能检索与去重
    reloaded = JourneyStore(str(tmp_path))
    reloaded.load()
    assert reloaded.recall(ref="msg:m1")["ok"] is True


def test_journey_store_spills_large_content_to_file(tmp_path: Path) -> None:
    store = JourneyStore(str(tmp_path))
    big = "x" * (64 * 1024 + 10)
    store.remember(ref="tool:big", kind="tool", content=big, run_id="r1", turn_id="t1")

    result = store.recall(ref="tool:big")
    assert result["ok"] is True
    match = result["matches"][0]
    assert match["truncated"] is True
    assert match["fullPath"]
    assert Path(match["fullPath"]).is_file()
    assert len(match["content"]) < len(big)


def test_journey_store_remember_message_dedupes_by_call_id(tmp_path: Path) -> None:
    store = JourneyStore(str(tmp_path))
    message = ToolMessage(content="工具返回原文", tool_call_id="c1", name="read_file")
    store.remember_message(message)
    store.remember_message(message)

    records = [
        json.loads(line)
        for line in (tmp_path / "context.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(records) == 1
    assert records[0]["ref"] == "tool:c1"
    assert records[0]["kind"] == "tool"


def test_journey_forest_recent_returns_global_numbering() -> None:
    turns = tuple(
        TurnDigest(turn_id=f"t{i}", prompt=f"g{i}", answer=f"c{i}") for i in range(1, 13)
    )
    recent = JourneyForest(turns=turns).recent(3)

    assert [index for index, _turn in recent] == [10, 11, 12]
    assert recent[-1][1].prompt == "g12"
