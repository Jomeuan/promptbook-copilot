"""Agent 图结构单测：用脚本化模型验证循环、工具回传与轮次上限。

不打网络：模型由 `ScriptedChatModel` 按预设顺序吐出 AIMessage。
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path
from typing import Any, AsyncIterator

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import Field

from promptbook_copilot.agent import (
    AgentLoop,
    _tool_ok,
    _write_applied,
    _write_lines,
)
from promptbook_copilot.conventions.hooks import HookSpec
from promptbook_copilot.hooks import HookManager
from promptbook_copilot.prompts.layers import InstructionInjection
from promptbook_copilot.tasks import Notifier
from promptbook_copilot.tools.registry import ToolRegistry, ToolSpec


class ScriptedChatModel(BaseChatModel):
    responses: list[AIMessage] = Field(default_factory=list)
    calls: int = 0
    seen: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        message = self._next()
        return ChatResult(generations=[ChatGeneration(message=message)])

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        self.seen.append(list(messages))
        message = self._next()
        chunk = AIMessageChunk(
            content=message.content,
            additional_kwargs=dict(message.additional_kwargs or {}),
            tool_call_chunks=[
                {
                    "name": call["name"],
                    "args": json.dumps(call["args"], ensure_ascii=False),
                    "id": call["id"],
                    "index": index,
                }
                for index, call in enumerate(message.tool_calls)
            ],
            usage_metadata={"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
        )
        yield ChatGenerationChunk(message=chunk)

    def _next(self) -> AIMessage:
        index = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        return self.responses[index]


def _registry(handler: Any) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="read_file",
            description="读取文件",
            schema={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
            where="core",
            permission="auto",
            handler=handler,
        )
    )
    return registry


def test_tool_ok_prefers_json_receipt_fields() -> None:
    """`write_file` 的回执是 JSON：成败与写入行数按字段判，不靠中文字样猜。"""
    created = json.dumps(
        {"ok": True, "files": [{"path": "a.py", "action": "created", "lines": 30}]}
    )
    assert _tool_ok(created) is True
    assert _write_applied(created) is True
    assert _write_lines(created) == 30

    failed = json.dumps({"ok": False, "error": "files 不能为空"})
    assert _tool_ok(failed) is False
    assert _write_applied(failed) is False

    unchanged = json.dumps(
        {"ok": True, "files": [{"path": "a.py", "action": "unchanged"}]}
    )
    assert _tool_ok(unchanged) is True
    assert _write_applied(unchanged) is False
    assert _write_lines(unchanged) == 0

    # 其余工具仍是文本回执：沿用「错误：」前缀约定。
    assert _tool_ok("错误：boom") is False
    assert _tool_ok("已读：a.py") is True


async def test_agent_reads_write_file_failure_from_json_receipt() -> None:
    async def handler(_args: dict[str, Any]) -> str:
        return json.dumps({"ok": False, "error": "写入失败（OSError: 磁盘只读）"})

    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="write_file",
            description="写文件",
            schema={
                "type": "object",
                "properties": {"files": {"type": "array"}},
                "required": ["files"],
            },
            where="host",
            permission="ask",
            handler=handler,
        )
    )
    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"files": [{"path": "a.py", "create": "x"}]},
                        "id": "call_1",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="写入失败了"),
        ]
    )
    events: list[dict[str, Any]] = []
    loop = AgentLoop(
        model=model,
        registry=registry,
        system_prompt="sys",
        max_rounds=3,
        emit=lambda **payload: events.append(payload),
    )

    result = await loop.run([{"role": "user", "content": "写 a.py"}])

    assert result == {"status": "ok", "content": "写入失败了"}
    tool_result = next(event for event in events if event["kind"] == "tool_result")
    assert tool_result["ok"] is False


async def test_agent_runs_tool_then_answers() -> None:
    invoked: list[dict[str, Any]] = []

    async def handler(args: dict[str, Any]) -> str:
        invoked.append(args)
        return f"内容是 {args['path']}"

    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_file", "args": {"path": "a.txt"}, "id": "call_1", "type": "tool_call"}
                ],
            ),
            AIMessage(content="总结完成"),
        ]
    )
    events: list[dict[str, Any]] = []

    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_rounds=4,
        emit=lambda **payload: events.append(payload),
    )
    result = await loop.run([{"role": "user", "content": "读 a.txt"}])

    assert result == {"status": "ok", "content": "总结完成"}
    assert invoked == [{"path": "a.txt"}]
    kinds = [event["kind"] for event in events if not event["kind"].startswith("llm.")]
    assert kinds == ["tool_call", "tool_result", "delta", "done"]
    tool_result = next(event for event in events if event["kind"] == "tool_result")
    assert tool_result["ok"] is True
    assert events[-1]["status"] == "ok"
    assert events[-1]["usage"] == {"prompt": 10, "completion": 4, "total": 14, "cached": 0}


async def test_agent_streams_reasoning_content_and_keeps_it_for_tools() -> None:
    async def handler(_args: dict[str, Any]) -> str:
        return "内容"

    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                additional_kwargs={"reasoning_content": "先读文件再回答"},
                tool_calls=[
                    {"name": "read_file", "args": {"path": "a.txt"}, "id": "call_1", "type": "tool_call"}
                ],
            ),
            AIMessage(content="完成", additional_kwargs={"reasoning_content": "已拿到结果"}),
        ]
    )
    events: list[dict[str, Any]] = []

    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_steps=4,
        emit=lambda **payload: events.append(payload),
    )
    result = await loop.run([{"role": "user", "content": "读 a.txt"}])

    assert result == {"status": "ok", "content": "完成"}
    reasoning_events = [event for event in events if event["kind"] == "reasoning"]
    assert "".join(event["text"] for event in reasoning_events) == "先读文件再回答已拿到结果"
    response_events = [event for event in events if event["kind"] == "llm.response"]
    assert response_events[0]["reasoning"] == "先读文件再回答"
    assert response_events[1]["reasoning"] == "已拿到结果"
    # 工具调用后的下一次请求里，历史 assistant 消息必须保留 reasoning_content。
    assistant_history = [
        message for message in model.seen[1] if isinstance(message, AIMessage)
    ]
    assert assistant_history[0].additional_kwargs["reasoning_content"] == "先读文件再回答"


async def test_agent_stops_at_max_rounds() -> None:
    async def handler(_: dict[str, Any]) -> str:
        return "ok"

    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": "a"}, "id": "call_x", "type": "tool_call"}],
            )
        ]
    )
    events: list[dict[str, Any]] = []

    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_rounds=2,
        emit=lambda **payload: events.append(payload),
    )
    result = await loop.run([{"role": "user", "content": "循环"}])

    assert result["status"] == "max_rounds"
    assert model.calls == 2
    assert any(event["kind"] == "notice" for event in events)


async def test_agent_stops_on_repeated_identical_tool_call() -> None:
    """模型原地重复同一工具调用：先提醒一次，仍重复则熔断，不能烧到 Step 上限。"""
    invoked: list[dict[str, Any]] = []

    async def handler(args: dict[str, Any]) -> str:
        invoked.append(args)
        return "ok"

    same_call = AIMessage(
        content="我再看一次",
        tool_calls=[
            {"name": "read_file", "args": {"path": "a"}, "id": "call_x", "type": "tool_call"}
        ],
    )
    model = ScriptedChatModel(responses=[same_call])
    events: list[dict[str, Any]] = []

    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_steps=20,
        emit=lambda **payload: events.append(payload),
    )
    result = await loop.run([{"role": "user", "content": "排查问题"}])

    assert result["status"] == "loop"
    # 第一次正常执行；第二次重复执行并提醒模型；第三次命中熔断，不再执行工具
    assert len(invoked) == 2
    assert model.calls == 3
    assert any("重复了完全相同的工具调用" in str(m.content) for m in model.seen[2])
    assert any(event.get("kind") == "notice" and "重复" in event.get("text", "") for event in events)


async def test_instruction_feed_sees_files_from_tool_calls() -> None:
    async def handler(_: dict[str, Any]) -> str:
        return "内容"

    calls: list[set[str]] = []

    def feed(working_set: set[str]) -> list[InstructionInjection]:
        calls.append(set(working_set))
        if working_set == {"a.py"}:
            return [InstructionInjection(key="python", text="必须写类型注解", reason="applyTo")]
        return []

    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": "a.py"}, "id": "call_1", "type": "tool_call"}],
            ),
            AIMessage(content="完成"),
        ]
    )

    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_steps=4,
        instruction_feed=feed,
    )
    result = await loop.run([{"role": "user", "content": "读 a.py"}])

    assert result["status"] == "ok"
    assert calls[0] == set()
    assert calls[1] == {"a.py"}
    assert any("[instruction:python]" in str(message.content) for message in model.seen[1])


async def test_max_tool_calls_is_independent_from_steps() -> None:
    executed: list[str] = []

    async def handler(args: dict[str, Any]) -> str:
        executed.append(str(args.get("path")))
        return "ok"

    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": "a"}, "id": "c1", "type": "tool_call"}],
            )
        ]
    )

    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_steps=10,
        max_tool_calls=1,
    )
    result = await loop.run([{"role": "user", "content": "循环"}])

    assert result["status"] == "max_tool_calls"
    assert executed == ["a"]
    assert model.calls == 2


async def test_hook_feedback_is_fed_back_for_one_revision() -> None:
    responses = [
        AIMessage(content="初稿"),
        AIMessage(content="修订稿"),
    ]
    asks = 0

    async def ask(_system: str, _user: str) -> str:
        nonlocal asks
        asks += 1
        if asks == 1:
            return '{"summary": "遗漏验证", "findings": [{"text": "补测试"}]}'
        return '{"summary": "通过", "findings": []}'

    spec = HookSpec(name="critic", events=("post-run",), matcher={}, builtin="critic", options={})
    events: list[dict[str, Any]] = []
    hooks = HookManager(
        {"critic": spec},
        {"post-run": ("critic",)},
        workspace="/tmp",
        emit=lambda **payload: events.append(payload),
        critic_ask=ask,
        critic_system="只评审改动是否验证过。",
    )
    model = ScriptedChatModel(responses=responses)

    loop = AgentLoop(
        model=model,
        registry=_registry(lambda _: None),
        system_prompt="sys",
        max_steps=5,
        hook_manager=hooks,
    )
    result = await loop.run([{"role": "user", "content": "做事"}])

    assert result == {"status": "ok", "content": "修订稿"}
    assert model.calls == 2
    assert any("[hook:critic]" in str(message.content) for message in model.seen[1])
    assert any(event.get("decision") == "feedback" for event in events)
    # critic 的输入要落成 hook_call 事件，交互明细才能展示它真正收到的 system / user
    calls = [event for event in events if event.get("kind") == "hook_call"]
    assert calls and calls[0]["hook"] == "critic"
    assert "只评审改动是否验证过。" in calls[0]["args"]["system"]
    assert "输出契约" in calls[0]["args"]["system"]
    assert "做事" in calls[0]["args"]["user"]
    # critic 收到完整 messages（user + 本轮 assistant 答复），而不是摘要字符串
    assert "### [1] user" in calls[0]["args"]["user"]
    assert "初稿" in calls[0]["args"]["user"]


async def test_critic_runs_post_run_only_at_run_end() -> None:
    """critic 是 post-run：工具调用那一步不触发，只在 Run 真正收尾时评审一次。"""

    async def ask(_system: str, _user: str) -> str:
        return '{"summary": "通过", "findings": []}'

    spec = HookSpec(name="critic", events=("post-run",), matcher={}, builtin="critic", options={})
    events: list[dict[str, Any]] = []
    hooks = HookManager(
        {"critic": spec},
        {"post-run": ("critic",)},
        workspace="/tmp",
        emit=lambda **payload: events.append(payload),
        critic_ask=ask,
        critic_system="只评审改动是否验证过。",
    )
    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_file", "args": {"path": "a"}, "id": "c1", "type": "tool_call"}
                ],
            ),
            AIMessage(content="已完成"),
        ]
    )

    loop = AgentLoop(
        model=model,
        registry=_registry(lambda _: "已读：a"),
        system_prompt="sys",
        max_steps=5,
        hook_manager=hooks,
    )
    result = await loop.run([{"role": "user", "content": "看看 a"}])

    assert result == {"status": "ok", "content": "已完成"}
    calls = [event for event in events if event.get("kind") == "hook_call"]
    assert len(calls) == 1
    assert calls[0]["hookEvent"] == "post-run"
    assert "已完成" in calls[0]["args"]["user"]


def _pre_tool_hook(workspace: Path, *, name: str = "guard", script: str) -> HookSpec:
    hook_dir = workspace / ".agents" / "hooks" / name
    scripts = hook_dir / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "check.py").write_text(script, encoding="utf-8")
    return HookSpec(
        name=name,
        events=("pre-tool",),
        matcher={},
        command=(sys.executable, "${HOOK_DIR}/scripts/check.py"),
        path=str(hook_dir / "hook.json"),
    )


async def test_pre_tool_hook_blocks_before_handler_runs(tmp_path: Path) -> None:
    invoked: list[dict[str, Any]] = []

    async def handler(args: dict[str, Any]) -> str:
        invoked.append(args)
        return "不应该执行"

    spec = _pre_tool_hook(
        tmp_path,
        script=(
            "import json, sys\n"
            "payload = json.load(sys.stdin)\n"
            "print(json.dumps({\n"
            "    'decision': 'block',\n"
            "    'summary': '禁止读取：' + payload['args']['path'],\n"
            "    'fixHint': '改用其他工具',\n"
            "}, ensure_ascii=False))\n"
        ),
    )
    events: list[dict[str, Any]] = []
    hooks = HookManager(
        {spec.name: spec},
        {"pre-tool": (spec.name,)},
        workspace=str(tmp_path),
        emit=lambda **payload: events.append(payload),
    )
    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_file", "args": {"path": "a"}, "id": "c1", "type": "tool_call"}
                ],
            ),
            AIMessage(content="已告知用户"),
        ]
    )
    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_steps=4,
        hook_manager=hooks,
    )
    result = await loop.run([{"role": "user", "content": "读一下配置"}])

    assert result["status"] == "ok"
    assert invoked == []
    tool_messages = [m for m in loop.last_messages if getattr(m, "type", "") == "tool"]
    assert tool_messages and "禁止读取：a" in str(tool_messages[-1].content)
    assert "改用其他工具" in str(tool_messages[-1].content)
    call = next(
        event
        for event in events
        if event.get("kind") == "hook_call" and event.get("hook") == "guard"
    )
    assert call["hookEvent"] == "pre-tool"
    assert call["args"]["input"]["tool"] == "read_file"
    assert call["args"]["input"]["args"]["path"] == "a"
    blocked = next(
        event
        for event in events
        if event.get("kind") == "hook_result" and event.get("hook") == "guard"
    )
    assert blocked["decision"] == "block"


async def test_pre_tool_hook_pass_allows_handler(tmp_path: Path) -> None:
    invoked: list[dict[str, Any]] = []

    async def handler(args: dict[str, Any]) -> str:
        invoked.append(args)
        return "ok"

    spec = _pre_tool_hook(
        tmp_path,
        script=(
            "import json, sys\n"
            "json.load(sys.stdin)\n"
            "print(json.dumps({'decision': 'pass', 'summary': '允许'}))\n"
        ),
    )
    hooks = HookManager(
        {spec.name: spec},
        {"pre-tool": (spec.name,)},
        workspace=str(tmp_path),
    )
    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_file", "args": {"path": "a"}, "id": "c1", "type": "tool_call"}
                ],
            ),
            AIMessage(content="完成"),
        ]
    )
    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_steps=4,
        hook_manager=hooks,
    )
    result = await loop.run([{"role": "user", "content": "读 a"}])

    assert result["status"] == "ok"
    assert invoked == [{"path": "a"}]


async def test_pre_tool_hooks_run_per_call_in_batch(tmp_path: Path) -> None:
    """同一步的多个工具调用逐条过 pre-tool hook，各自决定放行 / 拒绝。"""
    invoked: list[dict[str, Any]] = []

    async def handler(args: dict[str, Any]) -> str:
        invoked.append(args)
        return "ok"

    spec = _pre_tool_hook(
        tmp_path,
        script=(
            "import json, sys\n"
            "payload = json.load(sys.stdin)\n"
            "if payload['args']['path'] == 'b':\n"
            "    print(json.dumps({'decision': 'block', 'summary': '拒绝 b'}, ensure_ascii=False))\n"
            "else:\n"
            "    print(json.dumps({'decision': 'pass', 'summary': '允许'}))\n"
        ),
    )
    events: list[dict[str, Any]] = []
    hooks = HookManager(
        {spec.name: spec},
        {"pre-tool": (spec.name,)},
        workspace=str(tmp_path),
        emit=lambda **payload: events.append(payload),
    )
    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_file", "args": {"path": "a"}, "id": "c1", "type": "tool_call"},
                    {"name": "read_file", "args": {"path": "b"}, "id": "c2", "type": "tool_call"},
                ],
            ),
            AIMessage(content="完成"),
        ]
    )
    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_steps=4,
        hook_manager=hooks,
    )
    result = await loop.run([{"role": "user", "content": "读 a 和 b"}])

    assert result["status"] == "ok"
    assert invoked == [{"path": "a"}]
    results = [
        event
        for event in events
        if event.get("kind") == "hook_result" and event.get("hook") == "guard"
    ]
    assert [event["decision"] for event in results] == ["pass", "block"]


async def test_agent_cancels_before_first_model_call() -> None:
    async def handler(_: dict[str, Any]) -> str:
        return "ok"

    model = ScriptedChatModel(responses=[AIMessage(content="不应出现")])
    cancel = threading.Event()
    cancel.set()

    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_rounds=3,
        should_cancel=cancel.is_set,
    )
    result = await loop.run([{"role": "user", "content": "hi"}])

    assert result["status"] == "cancelled"
    assert model.calls == 0


async def test_journey_compactor_runs_before_request() -> None:
    async def handler(_: dict[str, Any]) -> str:
        return "ok"

    calls: list[int] = []

    def compactor(messages: list[Any], run_id: str, turn_id: str, tools: list[Any]) -> list[Any]:
        calls.append(len(messages))
        return messages

    model = ScriptedChatModel(responses=[AIMessage(content="完成")])
    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_steps=3,
        journey_compactor=compactor,
    )
    result = await loop.run([{"role": "user", "content": "hi"}])

    assert result["status"] == "ok"
    assert calls  # 每个 Step 都经过确定性压缩（无需压缩时原样返回）


async def test_journey_messages_insert_before_last_history_message() -> None:
    """行程树三层必须连续排在最后一条 history（本轮 prompt）之前。"""

    async def handler(_: dict[str, Any]) -> str:
        return "ok"

    def feed(tools: list[Any], steps: int, tool_calls: int, include_run: bool) -> list[Any]:
        return [
            HumanMessage(content="[journey:turn] turn=t1"),
            HumanMessage(content="[journey:run] run=r1"),
        ]

    model = ScriptedChatModel(responses=[AIMessage(content="完成")])
    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_steps=3,
        journey_feed=feed,
    )
    await loop.run([{"role": "user", "content": "你好"}])

    contents = [str(message.content) for message in model.seen[0]]
    assert contents[-1] == "你好"
    assert contents.index("[journey:turn] turn=t1") + 1 == contents.index("[journey:run] run=r1")
    assert contents.index("[journey:run] run=r1") < contents.index("你好")


async def test_compacted_history_is_written_back_to_state() -> None:
    """压缩结果必须写回 state：下一步不能拿全量历史重复压缩。"""

    async def handler(_: dict[str, Any]) -> str:
        return "ok"

    sizes: list[int] = []

    def compactor(messages: list[Any], run_id: str, turn_id: str, tools: list[Any]) -> list[Any]:
        sizes.append(len(messages))
        if len(messages) <= 4:
            return list(messages)
        return [HumanMessage(content="[journey:run] 早期工具段已折叠"), *messages[-2:]]

    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": "a"}, "id": "c1", "type": "tool_call"}],
            ),
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": "b"}, "id": "c2", "type": "tool_call"}],
            ),
            AIMessage(content="完成"),
        ]
    )
    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_steps=6,
        journey_compactor=compactor,
    )
    result = await loop.run([{"role": "user", "content": "长任务"}])

    assert result["status"] == "ok"
    # Step1: 1 条；Step2: 3 条；Step3: 5 条（全量）→ 触发压缩
    assert sizes == [1, 3, 5]
    # 写回后最终状态 = 快照 + 最近 2 条 + 最终回复；未写回则会保留全部 6 条
    assert len(loop.last_messages) == 4


async def test_same_length_compaction_is_written_back() -> None:
    """只替换一条消息时长度不变，也必须写回 state。"""

    async def handler(_: dict[str, Any]) -> str:
        return "ok"

    def compactor(messages: list[Any], run_id: str, turn_id: str, tools: list[Any]) -> list[Any]:
        if len(messages) == 3:
            return [HumanMessage(content="[journey:run] 替换了首条"), *messages[1:]]
        return list(messages)

    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": "a"}, "id": "c1", "type": "tool_call"}],
            ),
            AIMessage(content="完成"),
        ]
    )
    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_steps=4,
        journey_compactor=compactor,
    )
    result = await loop.run([{"role": "user", "content": "任务"}])

    assert result["status"] == "ok"
    assert str(loop.last_messages[0].content) == "[journey:run] 替换了首条"


async def test_identical_compaction_does_not_emit_event() -> None:
    """压缩器返回内容完全一致的新对象时不算变化，不虚报 `context_compacted`。"""

    async def handler(_: dict[str, Any]) -> str:
        return "ok"

    def compactor(messages: list[Any], run_id: str, turn_id: str, tools: list[Any]) -> list[Any]:
        # 每条都克隆成新对象（内容不变），模拟「重建快照但内容一样」的压缩器。
        if len(messages) < 3:
            return list(messages)
        return [message.model_copy() for message in messages]

    events: list[dict[str, Any]] = []
    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": "a"}, "id": "c1", "type": "tool_call"}],
            ),
            AIMessage(content="完成"),
        ]
    )
    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_steps=4,
        journey_compactor=compactor,
        emit=lambda **payload: events.append(payload),
    )
    result = await loop.run([{"role": "user", "content": "任务"}])

    assert result["status"] == "ok"
    assert not [item for item in events if item.get("kind") == "context_compacted"]


async def test_agent_folds_old_tool_segments_mid_run() -> None:
    """超过上下文预算时才折叠当前 Run 的旧工具段，只保留最近一个工具段原文。"""
    from promptbook_copilot.store.journey import compact as compact_journey

    async def handler(args: dict[str, Any]) -> str:
        return "结果:" + str(args.get("path")) + " " + "x" * 200 + " TAIL-" + str(args.get("path"))

    def compactor(
        messages: list[Any], run_id: str, turn_id: str, tools: list[Any]
    ) -> list[Any]:
        return compact_journey(
            messages,
            run_id=run_id,
            turn_id=turn_id,
            current_tools=tools,
            run_budget=400,
            keep_tokens=100,
        )

    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_file", "args": {"path": "a"}, "id": "c1", "type": "tool_call"}
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_file", "args": {"path": "b"}, "id": "c2", "type": "tool_call"}
                ],
            ),
            AIMessage(content="完成"),
        ]
    )
    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_steps=6,
        run_id="r1",
        turn_id="t1",
        journey_compactor=compactor,
    )
    result = await loop.run([{"role": "user", "content": "读文件"}])

    assert result["status"] == "ok"
    # 第三次模型调用：第一轮工具段已经折叠成快照，第二轮原文仍在。
    third = [str(message.content) for message in model.seen[2]]
    snapshots = [text for text in third if text.startswith("[journey:run]")]
    assert len(snapshots) == 1
    assert "c1" in snapshots[0] and "c2" not in snapshots[0]
    # 第一轮 200 字工具原文已被折叠掉（只剩 60 字以内的结论），第二轮原文仍在。
    assert not any("TAIL-a" in text for text in third)
    assert any("TAIL-b" in text for text in third)
    # 最终状态里也不再保留第一轮的 200 字工具结果。
    assert not any("TAIL-a" in str(message.content) for message in loop.last_messages)
    assert any(item.call_id == "c1" for item in loop.last_journey_tools)


async def test_agent_keeps_tool_segments_until_budget_is_exceeded() -> None:
    """预算内保留全部工具段原文（不做 Run 级摘要），避免模型看不到先前读过的内容。"""
    from promptbook_copilot.store.journey import compact as compact_journey

    async def handler(args: dict[str, Any]) -> str:
        return "结果:" + str(args.get("path")) + " " + "x" * 200 + " TAIL-" + str(args.get("path"))

    def compactor(
        messages: list[Any], run_id: str, turn_id: str, tools: list[Any]
    ) -> list[Any]:
        return compact_journey(
            messages,
            run_id=run_id,
            turn_id=turn_id,
            current_tools=tools,
            run_budget=400,
            keep_tokens=100_000,
        )

    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_file", "args": {"path": "a"}, "id": "c1", "type": "tool_call"}
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_file", "args": {"path": "b"}, "id": "c2", "type": "tool_call"}
                ],
            ),
            AIMessage(content="完成"),
        ]
    )
    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_steps=6,
        run_id="r1",
        turn_id="t1",
        journey_compactor=compactor,
    )
    result = await loop.run([{"role": "user", "content": "读文件"}])

    assert result["status"] == "ok"
    third = [str(message.content) for message in model.seen[2]]
    # 未超预算：两轮工具结果原文都还在，没有提前生成快照
    assert not any(text.startswith("[journey:run]") for text in third)
    assert any("TAIL-a" in text for text in third)
    assert any("TAIL-b" in text for text in third)


def test_message_roundtrip_preserves_tool_calls() -> None:
    from promptbook_copilot.agent import _to_message, messages_to_payloads

    original = AIMessage(
        content="",
        tool_calls=[{"name": "read_file", "args": {"path": "a"}, "id": "c1", "type": "tool_call"}],
    )
    payload = messages_to_payloads([original])
    restored = _to_message(payload[0])

    assert getattr(restored, "tool_calls", None) == [
        {"name": "read_file", "args": {"path": "a"}, "id": "c1", "type": "tool_call"}
    ]


def test_message_roundtrip_preserves_invalid_tool_calls() -> None:
    from promptbook_copilot.agent import _to_message, messages_to_payloads

    original = AIMessage(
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
    payload = messages_to_payloads([original])
    restored = _to_message(payload[0])

    assert getattr(restored, "invalid_tool_calls", None) == [
        {
            "name": "write_file",
            "args": "{bad",
            "id": "c2",
            "error": "x",
            "type": "invalid_tool_call",
        }
    ]


def test_message_fingerprint_distinguishes_invalid_tool_calls() -> None:
    from promptbook_copilot.agent import _message_fingerprint

    with_bad = AIMessage(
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
    plain = AIMessage(content="")

    assert _message_fingerprint(with_bad) != _message_fingerprint(plain)


def test_message_payload_includes_invalid_tool_calls() -> None:
    from promptbook_copilot.agent import _message_payload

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

    assert _message_payload(message)["invalid_tool_calls"] == [
        {"id": "c2", "name": "write_file", "args": "{bad", "error": "x"}
    ]


async def test_agent_parks_and_wakes_on_background_task() -> None:
    """模型说完了但后台任务还在跑：park → 任务完成 → 同一轮继续。"""
    notifier = Notifier(max_pending=4, max_wallclock_s=60)

    async def handler(_: dict[str, Any]) -> str:
        record = notifier.create("conv-1", label="build", command="make", log_path="/tmp/t.log")
        asyncio.get_running_loop().create_task(_finish_later(notifier, record.id))
        return f"已启动 task:{record.id}"

    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_file", "args": {"path": "x"}, "id": "call_1", "type": "tool_call"}
                ],
            ),
            AIMessage(content="等后台构建完成"),
            AIMessage(content="构建成功，继续下一步"),
        ]
    )
    events: list[dict[str, Any]] = []

    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_rounds=6,
        emit=lambda **payload: events.append(payload),
        notifier=notifier,
        conversation_id="conv-1",
        park_timeout_s=5.0,
    )
    result = await loop.run([{"role": "user", "content": "构建一下"}])

    assert result["status"] == "ok"
    assert result["content"] == "构建成功，继续下一步"
    # 三次模型调用：工具 → 说明在等 → 看到结果后继续
    assert model.calls == 3
    kinds = [event["kind"] for event in events]
    assert "task_wait" in kinds and "task_wake" in kinds
    # 唤醒结果作为一条消息回灌进上下文
    last_request = "\n".join(str(message.content) for message in model.seen[-1])
    assert "[background] 1 个后台任务已结束" in last_request
    assert "done!" in last_request
    # 后台结果必须进 tool_trace，否则 critic 会把看不到的事实当成幻觉
    names = [entry["name"] for entry in loop.last_tool_trace]
    assert "background_task" in names
    entry = next(item for item in loop.last_tool_trace if item["name"] == "background_task")
    assert entry["ok"] is True
    assert "exit=0" in entry["result"]


async def test_agent_park_timeout_returns_park_timeout() -> None:
    """park 超时只结束本轮 Run，任务不杀。"""
    notifier = Notifier(max_pending=4, max_wallclock_s=60)
    cancelled: list[list[str]] = []

    async def handler(_: dict[str, Any]) -> str:
        record = notifier.create("conv-1", label="slow", command="sleep 99", log_path="/tmp/t.log")
        return f"已启动 task:{record.id}"

    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_file", "args": {"path": "x"}, "id": "call_1", "type": "tool_call"}
                ],
            ),
            AIMessage(content="等它跑完"),
        ]
    )
    loop = AgentLoop(
        model=model,
        registry=_registry(handler),
        system_prompt="sys",
        max_rounds=6,
        emit=lambda **_: None,
        notifier=notifier,
        conversation_id="conv-1",
        park_timeout_s=0.3,
        task_cancel=cancelled.append,
    )
    result = await loop.run([{"role": "user", "content": "跑个长任务"}])

    assert result["status"] == "park_timeout"
    # 超时会请求宿主终止任务，但状态本身不在这里改
    assert cancelled and len(cancelled[0]) == 1


async def _finish_later(notifier: Notifier, task_id: str) -> None:
    await asyncio.sleep(0.05)
    notifier.finish(task_id, exit_code=0, tail="done!")
