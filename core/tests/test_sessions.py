"""SessionManager 端到端：约定 → 装配 → 循环 → 事件落盘（不打网络）。"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, AsyncIterator

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import Field

from promptbook_copilot.config import Config
from promptbook_copilot.conventions.hooks import HookSpec
from promptbook_copilot.rpc import RpcError
from promptbook_copilot.sessions import SessionManager


class FakeModel(BaseChatModel):
    responses: list[AIMessage] = Field(default_factory=list)
    calls: int = 0

    @property
    def _llm_type(self) -> str:
        return "fake"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        index = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        return ChatResult(generations=[ChatGeneration(message=self.responses[index])])

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        index = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        message = self.responses[index]
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content=message.content,
                usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
            )
        )


class FakePeer:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.done = threading.Event()

    def notify(self, method: str, params: Any = None) -> None:
        assert method == "chat.event"
        self.events.append(params)
        if params.get("kind") == "done":
            self.done.set()


def _config(workspace: Path) -> Config:
    return Config(
        api_key="test",
        base_url="https://example.invalid",
        model="fake",
        max_steps=4,
        max_tool_calls=10,
        temperature=0,
        workspace=str(workspace),
        tool_scope="standard",
        agent="default",
        sessions_dir=str(workspace / "sessions"),
        router_mode="off",
    )


def _write(workspace: Path, relative: str, text: str) -> None:
    path = workspace / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _agent(workspace: Path) -> None:
    _write(
        workspace,
        ".agents/agents/default.agent.md",
        "---\nname: default\ndescription: 测试\n"
        "tools: [read]\n"
        "---\n你是助手。\n",
    )
    _write(
        workspace,
        ".agents/instructions/python.instructions.md",
        "---\ndescription: Python\napplyTo: [\"**/*.py\"]\n---\n- 写类型注解\n",
    )
    _write(workspace, "sample.py", "def add(a, b):\n    return a + b\n")


def test_inspect_runs_variable_injection_commands(tmp_path: Path) -> None:
    _agent(tmp_path)
    _write(
        tmp_path,
        ".agents/agents/default.agent.md",
        "---\nname: default\ndescription: 测试\n"
        "tools: [read]\n"
        "---\n你是助手。\n环境：{{var:greeting}}\n",
    )
    _write(
        tmp_path,
        ".agents/agents/variable-injection.json",
        '{"variables":{"greeting":{"command":"printf hello"}}}',
    )
    peer = FakePeer()
    sessions = SessionManager(peer, _config(tmp_path))  # type: ignore[arg-type]

    result = sessions.inspect({"agent": "default", "prompt": "hi"})

    assert result["ok"] is True
    assert result["variables"]["names"] == ["greeting"]
    assert result["variableSnapshot"] == {"greeting": "hello"}
    assert "环境：hello" in result["systemPrompt"]


def test_start_runs_agent_and_writes_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _agent(tmp_path)
    model = FakeModel(responses=[AIMessage(content="完成")])
    monkeypatch.setattr("promptbook_copilot.session.runner.build_chat_model", lambda _settings: model)

    peer = FakePeer()
    sessions = SessionManager(peer, _config(tmp_path))  # type: ignore[arg-type]

    result = sessions.start(
        {
            "runId": "run-1",
            "prompt": "看看 @sample.py",
            "conversationId": "conv-1",
            "agent": "default",
            "workingSet": ["sample.py"],
        }
    )

    assert result["accepted"] is True
    assert result["agent"] == "default"
    assert "read_file" in result["tools"]
    assert peer.done.wait(5)
    done = [event for event in peer.events if event.get("kind") == "done"][-1]
    assert done["status"] == "ok"

    directory = tmp_path / "sessions" / "conv-1"
    assert (directory / "meta.json").is_file()

    def read_events() -> list[dict[str, Any]]:
        text = (directory / "events.jsonl").read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    # done 通知可能先于 run.status 落盘；轮询等待 append-only 日志追平。
    events: list[dict[str, Any]] = []
    for _ in range(100):
        events = read_events()
        if any(event["event"] == "run.status" for event in events):
            break
        threading.Event().wait(0.02)

    kinds = [event["event"] for event in events]
    assert "turn.start" in kinds
    assert "prompt.assembled" in kinds
    assert "run.status" in kinds
    # 首轮命中 applyTo 后只注入一次；第二轮由 ledger 阻止重复
    assert any(event["event"] == "prompt.assembled" for event in events)


def test_journey_tree_persists_across_turns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """行程树：每个 Turn 一个根节点（不聚合），下一 Turn 的系统提示词带上根节点列表。"""
    _agent(tmp_path)
    model = FakeModel(
        responses=[AIMessage(content="第一轮完成"), AIMessage(content="第二轮完成")]
    )
    monkeypatch.setattr("promptbook_copilot.session.runner.build_chat_model", lambda _settings: model)

    peer = FakePeer()
    sessions = SessionManager(peer, _config(tmp_path))  # type: ignore[arg-type]
    directory = tmp_path / "sessions" / "conv-j"

    def wait_status(run_id: str) -> None:
        path = directory / "events.jsonl"
        for _ in range(200):
            if path.is_file():
                for line in path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    if event.get("event") == "run.status" and event.get("runId") == run_id:
                        return
            threading.Event().wait(0.02)
        raise AssertionError(f"run.status 未落盘：{run_id}")

    sessions.start(
        {
            "runId": "run-1",
            "prompt": "第一轮问题",
            "conversationId": "conv-j",
            "agent": "default",
        }
    )
    assert peer.done.wait(5)
    wait_status("run-1")
    peer.done.clear()

    sessions.start(
        {
            "runId": "run-2",
            "prompt": "第二轮问题",
            "conversationId": "conv-j",
            "agent": "default",
        }
    )
    assert peer.done.wait(5)
    wait_status("run-2")

    journey: list[dict[str, Any]] = []
    for _ in range(200):
        lines = [
            line
            for line in (directory / "journey.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        journey = [json.loads(line) for line in lines]
        if sum(1 for frame in journey if frame["type"] == "turn") >= 2:
            break
        threading.Event().wait(0.02)
    kinds = [frame["type"] for frame in journey]
    assert kinds.count("turn") == 2
    assert kinds.count("run") == 2

    records = [
        json.loads(line)
        for line in (directory / "requests.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    plans = [record for record in records if record.get("phase") == "plan"]
    # 首个 Turn 还没有历史根节点；第二个 Turn 的 user 消息带上 [journey:turns]（不再进系统提示词）
    assert "[journey:turns]" not in plans[0]["system"]
    assert "[journey:turns]" not in plans[-1]["system"]
    assert not any(
        "[journey:turns]" in str(message.get("content"))
        for message in plans[0]["messages"]
    )
    assert any(
        message.get("role") == "user"
        and "[journey:turns]" in str(message.get("content"))
        for message in plans[-1]["messages"]
    )
    assert "第一轮问题" in "\n".join(
        str(message.get("content")) for message in plans[-1]["messages"]
    )

    # 原文归档（context.jsonl）可用于 context_recall 溯源
    context = (directory / "context.jsonl").read_text(encoding="utf-8")
    assert "第一轮问题" in context
    assert "第一轮完成" in context
    assert sessions.resume({"conversationId": "conv-j"})["journeyTurns"] == 2

    # prompt.inspect 与 start 同路径：历史概要是 messages 里的一条 user 消息，不再是 system 层
    inspected = sessions.inspect(
        {"agent": "default", "prompt": "第三轮问题", "conversationId": "conv-j"}
    )
    assert inspected["ok"] is True
    assert "journey.turns" not in inspected["layerKeys"]
    assert any(
        message.get("role") == "user"
        and "[journey:turns]" in str(message.get("content"))
        for message in inspected["messages"]
    )


def test_transcript_contains_full_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _agent(tmp_path)
    model = FakeModel(responses=[AIMessage(content="完成")])
    monkeypatch.setattr("promptbook_copilot.session.runner.build_chat_model", lambda _settings: model)

    peer = FakePeer()
    sessions = SessionManager(peer, _config(tmp_path))  # type: ignore[arg-type]

    sessions.start(
        {
            "runId": "run-1",
            "prompt": "看看 @sample.py",
            "conversationId": "conv-1",
            "agent": "default",
            "workingSet": ["sample.py"],
        }
    )
    assert peer.done.wait(5)

    result: dict[str, Any] = {}
    for _ in range(100):
        result = sessions.transcript({"conversationId": "conv-1"})
        if result.get("ok") and "### Step 1" in str(result.get("markdown")):
            break
        time.sleep(0.02)

    markdown = str(result.get("markdown") or "")
    assert result.get("ok") is True
    # 明细要落成磁盘上的真实文件，供编辑器直接打开
    markdown_path = Path(str(result.get("markdownPath") or ""))
    assert markdown_path.is_file()
    assert markdown_path.name == "transcript.md"
    assert markdown_path.read_text(encoding="utf-8") == markdown
    assert "## 装配快照" in markdown
    assert "### Step 1" in markdown
    assert "[instruction:python]" in markdown
    # system 单独成段，不能同时出现在 messages 里
    assert markdown.count("你是助手") == 1
    # 内核不注入任何自带提示词
    assert "# 协议" not in markdown
    assert "`read_file`" in markdown


def test_transcript_renders_hook_flow_in_order(tmp_path: Path) -> None:
    from promptbook_copilot.sessions import _render_transcript

    paths = {"conversationId": "conv-1", "directory": str(tmp_path)}
    records: list[dict[str, Any]] = [
        {"seq": 1, "runId": "r1", "phase": "plan", "step": 0, "layers": [], "injections": []},
        {
            "seq": 2,
            "runId": "r1",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "sys",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [],
        },
        {"seq": 6, "runId": "r1", "phase": "answer", "content": "done", "steps": 1, "toolCalls": 0},
    ]
    events: list[dict[str, Any]] = [
        {
            "seq": 3,
            "event": "hook_call",
            "runId": "r1",
            "hook": "critic",
            "hookEvent": "post-run",
            "triggers": ["final"],
            "args": {"system": "评审系统提示", "user": "## 用户要求\n改 greet"},
        },
        {
            "seq": 4,
            "event": "hook_result",
            "runId": "r1",
            "hook": "critic",
            "decision": "feedback",
            "summary": "遗漏验证",
            "findings": [{"file": "a.py", "line": 3, "text": "补测试"}],
            "fixHint": "跑 pytest",
            "durationMs": 12,
            "skipped": False,
            "meta": {"model": "cheap"},
        },
        {
            "seq": 5,
            "event": "hook_result",
            "runId": "r2",
            "hook": "critic",
            "decision": "pass",
            "summary": "别的 Run",
        },
    ]

    markdown = _render_transcript(records, paths, events)

    assert "- hook 结果：2 条" in markdown
    step = markdown.index("### Step 1")
    result = markdown.index("🪝 critic · 结果")
    answer = markdown.index("### 最终答复")
    # hook 结果按 seq 插在对应步骤与最终答复之间，其他 Run 的事件不串场
    assert step < result < answer
    # hook_call（调用入参）不渲染进 transcript，避免占篇幅
    assert "· 调用" not in markdown
    assert "评审系统提示" not in markdown
    assert "遗漏验证" in markdown
    assert "a.py:3 · 补测试" in markdown
    assert "跑 pytest" in markdown
    assert "model `cheap`" in markdown
    assert "别的 Run" not in markdown


def test_transcript_groups_by_turn_and_renders_each_snapshot(tmp_path: Path) -> None:
    from promptbook_copilot.sessions import _render_transcript

    paths = {"conversationId": "conv-1", "directory": str(tmp_path)}
    records: list[dict[str, Any]] = [
        {
            "seq": 1,
            "runId": "r1",
            "phase": "plan",
            "step": 0,
            "layers": [{"key": "agent", "tokens": 10}],
            "injections": [],
        },
        {
            "seq": 2,
            "runId": "r1",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "sys",
            "messages": [],
            "tools": [],
        },
        {"seq": 3, "runId": "r1", "phase": "answer", "content": "第一轮", "steps": 1, "toolCalls": 0},
        {
            "seq": 4,
            "runId": "r2",
            "phase": "plan",
            "step": 0,
            "layers": [{"key": "agent", "tokens": 10}, {"key": "skills.index", "tokens": 20}],
            "injections": [{"key": "instruction:python", "reason": "applyTo *.py 命中 a.py"}],
        },
        {
            "seq": 5,
            "runId": "r2",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "sys",
            "messages": [],
            "tools": [],
        },
        {"seq": 6, "runId": "r2", "phase": "answer", "content": "第二轮", "steps": 1, "toolCalls": 0},
    ]
    events: list[dict[str, Any]] = [
        {"seq": 0, "event": "turn.start", "runId": "r1", "turnId": "t1"},
        {"seq": 0, "event": "turn.start", "runId": "r2", "turnId": "t2"},
    ]

    markdown = _render_transcript(records, paths, events)

    # 标题按 Turn 分组，不再是 Run
    assert "## Turn `t1`" in markdown
    assert "## Turn `t2`" in markdown
    assert "## Run" not in markdown
    assert markdown.index("## Turn `t1`") < markdown.index("## Turn `t2`")
    # 每个 Turn 都有自己的装配快照，而不是只渲染全局第一条 plan
    assert markdown.count("### 装配快照（Turn 开始）") == 2
    turn2 = markdown.index("## Turn `t2`")
    assert "skills.index 20tok" in markdown[turn2:]
    assert "instruction:python" in markdown[turn2:]


def test_transcript_marks_extra_runs_inside_a_turn(tmp_path: Path) -> None:
    from promptbook_copilot.sessions import _render_transcript

    paths = {"conversationId": "conv-1", "directory": str(tmp_path)}
    records: list[dict[str, Any]] = [
        {"seq": 1, "runId": "r1", "phase": "plan", "step": 0, "layers": [], "injections": []},
        {
            "seq": 2,
            "runId": "r1",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "sys",
            "messages": [],
            "tools": [],
        },
        {"seq": 3, "runId": "r1", "phase": "answer", "content": "续跑前", "steps": 1, "toolCalls": 0},
        {
            "seq": 4,
            "runId": "r2",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "sys",
            "messages": [],
            "tools": [],
        },
        {"seq": 5, "runId": "r2", "phase": "answer", "content": "续跑后", "steps": 1, "toolCalls": 0},
    ]
    events: list[dict[str, Any]] = [
        {"seq": 0, "event": "turn.start", "runId": "r1", "turnId": "t1"},
        {"seq": 0, "event": "turn.start", "runId": "r2", "turnId": "t1"},
    ]

    markdown = _render_transcript(records, paths, events)

    # 同一个 Turn 续跑多个 Run：仍只有一个 Turn 标题，Run 作为子节标出
    assert markdown.count("## Turn `") == 1
    assert "## Turn `t1`" in markdown
    assert "### Run `r1`" in markdown
    assert "### Run `r2`" in markdown
    assert markdown.index("### Run `r1`") < markdown.index("续跑前") < markdown.index("### Run `r2`")


def test_assistant_history_strips_ui_artifacts() -> None:
    from promptbook_copilot.sessions import _coerce_history

    rendered = "\n".join(
        [
            "你好！我是助手。",
            "",
            "`🔧 list_dir` `path=.`",
            "",
            "`✅ list_dir`",
            "",
            "`🪝 critic feedback：虚构事实`",
            "",
            "你好！有什么可以帮你的吗？",
            "",
            "---",
            "模型 `deepseek-chat` · 3 steps · 工具 2 次",
            "",
            "_实际模型由内核决定，与输入框下拉选择无关。_",
        ]
    )

    history = _coerce_history(
        [
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": rendered},
        ]
    )

    assistant = history[-1]["content"]
    assert "🔧" not in assistant
    assert "🪝" not in assistant
    assert "模型 `deepseek-chat`" not in assistant
    assert "有什么可以帮你的吗" in assistant


def test_session_paths_point_at_the_session_dir(tmp_path: Path) -> None:
    peer = FakePeer()
    sessions = SessionManager(peer, _config(tmp_path))  # type: ignore[arg-type]
    _agent(tmp_path)

    paths = sessions.session_paths({"conversationId": "conv-x"})

    assert paths["ok"] is False  # 还没跑过任何 run，目录不存在


def test_start_without_agent_fails(tmp_path: Path) -> None:
    peer = FakePeer()
    sessions = SessionManager(peer, _config(tmp_path))  # type: ignore[arg-type]

    with pytest.raises(RpcError) as excinfo:
        sessions.start({"runId": "run-1", "prompt": "hi", "agent": "default"})

    assert "agent" in str(excinfo.value)


def test_resume_restores_history(tmp_path: Path) -> None:
    _agent(tmp_path)
    directory = tmp_path / "sessions" / "conv-x"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "meta.json").write_text(json.dumps({"agent": "default"}), encoding="utf-8")
    (directory / "events.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "seq": 1,
                        "event": "run.status",
                        "status": "max_rounds",
                        "steps": 60,
                        "toolCalls": 120,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (directory / "requests.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "seq": 1,
                        "phase": "plan",
                        "messages": [
                            {"role": "user", "content": "旧问题"},
                            {"role": "assistant", "content": "旧回答"},
                        ],
                    }
                ),
                json.dumps({"seq": 2, "phase": "answer", "content": "未完成的答复"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    peer = FakePeer()
    sessions = SessionManager(peer, _config(tmp_path))  # type: ignore[arg-type]
    result = sessions.resume({"conversationId": "conv-x"})

    assert result["ok"] is True
    assert result["conversationId"] == "conv-x"
    assert result["status"] == "max_rounds"
    assert "continued" not in result
    assert result["historyLength"] >= 3
    assert sessions._conversation_id == "conv-x"
    assert sessions._resume_note.startswith("[resume]")


def test_resume_without_sessions_dir_is_rejected(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config = Config(
        api_key="test",
        base_url="https://example.invalid",
        model="fake",
        max_steps=4,
        max_tool_calls=10,
        temperature=0,
        workspace=str(tmp_path),
        tool_scope="standard",
        agent="default",
        sessions_dir="",
        router_mode="off",
    )
    sessions = SessionManager(FakePeer(), config)  # type: ignore[arg-type]

    result = sessions.resume({})

    assert result["ok"] is False


def test_config_reads_critic_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROMPTBOOK_COPILOT_CRITIC_MODEL", "cheap")
    monkeypatch.setenv("PROMPTBOOK_COPILOT_CRITIC_BASE_URL", "https://critic.invalid/")
    monkeypatch.setenv("PROMPTBOOK_COPILOT_CRITIC_API_KEY_ENV", "CRITIC_KEY")

    config = Config.from_env()

    assert config.critic_model == "cheap"
    assert config.critic_base_url == "https://critic.invalid"
    assert config.critic_api_key_env == "CRITIC_KEY"


def test_critic_ask_uses_configured_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    def fake_build(settings: Any) -> Any:
        seen.append(settings)
        return object()

    monkeypatch.setattr("promptbook_copilot.session.runner.build_chat_model", fake_build)
    config = replace(
        _config(tmp_path),
        critic_model="cheap",
        critic_base_url="https://critic.invalid",
    )
    sessions = SessionManager(FakePeer(), config)  # type: ignore[arg-type]
    spec = HookSpec(name="critic", events=("post-run",), matcher={}, builtin="critic")

    sessions._critic_ask(spec, main_model="main")

    assert seen[-1].model == "cheap"
    assert seen[-1].base_url == "https://critic.invalid"


def test_critic_ask_falls_back_to_main_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    def fake_build(settings: Any) -> Any:
        seen.append(settings)
        return object()

    monkeypatch.setattr("promptbook_copilot.session.runner.build_chat_model", fake_build)
    sessions = SessionManager(FakePeer(), _config(tmp_path))  # type: ignore[arg-type]
    spec = HookSpec(name="critic", events=("post-run",), matcher={}, builtin="critic")

    sessions._critic_ask(spec, main_model="main")

    assert seen[-1].model == "main"
    assert seen[-1].base_url == "https://example.invalid"


def _transcript_paths(tmp_path: Path) -> dict[str, Any]:
    return {"conversationId": "conv-1", "directory": str(tmp_path)}


def test_transcript_skips_hook_call_events(tmp_path: Path) -> None:
    from promptbook_copilot.sessions import _render_transcript

    payload = {
        "event": "pre-tool",
        "agent": "default",
        "final": False,
        "tool": "read_file",
        "args": {"path": "a.py"},
        "purpose": "看 a.py",
        "paths": ["a.py"],
        "userMessage": "hi",
        "messages": [{"role": "user", "content": "MESSAGE-BODY-MUST-NOT-APPEAR"}],
        "toolTrace": [{"name": "list_dir"}],
        "steps": 1,
        "toolCalls": 0,
    }
    records: list[dict[str, Any]] = [
        {
            "seq": 1,
            "runId": "r1",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "sys",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [],
        }
    ]
    events: list[dict[str, Any]] = [
        {
            "seq": 2,
            "event": "hook_call",
            "runId": "r1",
            "hook": "block-sudo",
            "hookEvent": "pre-tool",
            "args": {"command": ["python", "check.py"], "input": payload},
        },
        {
            "seq": 3,
            "event": "hook_call",
            "runId": "r1",
            "hook": "prefer-read-file",
            "hookEvent": "pre-tool",
            "args": {"command": ["python", "check.py"], "input": payload},
        },
    ]

    markdown = _render_transcript(records, _transcript_paths(tmp_path), events)

    # hook_call（调用入参）整段不渲染，避免 transcript.md 被 hook 明细淹没
    assert "- hook 结果：0 条" in markdown
    assert "🪝" not in markdown
    assert "block-sudo" not in markdown
    assert "prefer-read-file" not in markdown
    assert "check.py" not in markdown
    assert "MESSAGE-BODY-MUST-NOT-APPEAR" not in markdown
    assert '"path": "a.py"' not in markdown


def test_transcript_messages_delta_renders_only_new_tail(tmp_path: Path) -> None:
    from promptbook_copilot.sessions import _render_transcript

    records: list[dict[str, Any]] = [
        {
            "seq": 1,
            "runId": "r1",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "sys",
            "messages": [
                {"role": "user", "content": "OLD-A"},
                {"role": "user", "content": "OLD-B"},
            ],
            "tools": [],
        },
        {
            "seq": 2,
            "runId": "r1",
            "phase": "request",
            "step": 2,
            "model": "fake",
            "system": "sys",
            "messages": [
                {"role": "user", "content": "OLD-A"},
                {"role": "user", "content": "OLD-B"},
                {"role": "assistant", "content": "NEW-C"},
            ],
            "tools": [],
        },
    ]
    events = [{"seq": 0, "event": "turn.start", "runId": "r1", "turnId": "t1"}]

    markdown = _render_transcript(records, _transcript_paths(tmp_path), events)

    assert "#### messages（+1 条，共 3 条；前 2 条与上一 Step 相同）" in markdown
    step2 = markdown[markdown.index("### Step 2") :]
    assert "NEW-C" in step2
    assert "OLD-A" not in step2  # 旧前缀不再重印
    assert "OLD-A" in markdown[: markdown.index("### Step 2")]


def test_transcript_messages_delta_falls_back_when_prefix_is_zero(tmp_path: Path) -> None:
    from promptbook_copilot.sessions import _render_transcript

    records: list[dict[str, Any]] = [
        {
            "seq": 1,
            "runId": "r1",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "sys",
            "messages": [{"role": "user", "content": "A1"}, {"role": "user", "content": "A2"}],
            "tools": [],
        },
        {
            "seq": 2,
            "runId": "r1",
            "phase": "request",
            "step": 2,
            "model": "fake",
            "system": "sys",
            "messages": [{"role": "user", "content": "B1"}, {"role": "user", "content": "B2"}],
            "tools": [],
        },
    ]
    events = [{"seq": 0, "event": "turn.start", "runId": "r1", "turnId": "t1"}]

    markdown = _render_transcript(records, _transcript_paths(tmp_path), events)
    step2 = markdown[markdown.index("### Step 2") :]
    assert "#### messages（2 条）" in step2
    assert "与上一 Step 相同" not in step2
    assert "B1" in step2 and "B2" in step2


def test_transcript_messages_delta_falls_back_when_list_shrinks(tmp_path: Path) -> None:
    from promptbook_copilot.sessions import _render_transcript

    records: list[dict[str, Any]] = [
        {
            "seq": 1,
            "runId": "r1",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "sys",
            "messages": [
                {"role": "user", "content": "A1"},
                {"role": "user", "content": "A2"},
                {"role": "user", "content": "A3"},
            ],
            "tools": [],
        },
        {
            "seq": 2,
            "runId": "r1",
            "phase": "request",
            "step": 2,
            "model": "fake",
            "system": "sys",
            "messages": [{"role": "user", "content": "A1"}],
            "tools": [],
        },
    ]
    events = [{"seq": 0, "event": "turn.start", "runId": "r1", "turnId": "t1"}]

    markdown = _render_transcript(records, _transcript_paths(tmp_path), events)
    step2 = markdown[markdown.index("### Step 2") :]
    assert "#### messages（1 条）" in step2
    assert "与上一 Step 相同" not in step2


def test_transcript_messages_delta_resets_per_turn(tmp_path: Path) -> None:
    from promptbook_copilot.sessions import _render_transcript

    records: list[dict[str, Any]] = [
        {
            "seq": 1,
            "runId": "r1",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "sys",
            "messages": [{"role": "user", "content": "A1"}],
            "tools": [],
        },
        {
            "seq": 2,
            "runId": "r2",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "sys",
            "messages": [{"role": "user", "content": "A1"}, {"role": "assistant", "content": "B2"}],
            "tools": [],
        },
    ]
    events = [
        {"seq": 0, "event": "turn.start", "runId": "r1", "turnId": "t1"},
        {"seq": 0, "event": "turn.start", "runId": "r2", "turnId": "t2"},
    ]

    markdown = _render_transcript(records, _transcript_paths(tmp_path), events)
    turn2 = markdown[markdown.index("## Turn `t2`") :]
    assert "#### messages（2 条）" in turn2
    assert "与上一 Step 相同" not in turn2


def test_transcript_system_folds_when_same_as_previous_step(tmp_path: Path) -> None:
    from promptbook_copilot.sessions import _render_transcript

    records: list[dict[str, Any]] = [
        {
            "seq": 1,
            "runId": "r1",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "SYSTEM-FULL",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [],
        },
        {
            "seq": 2,
            "runId": "r1",
            "phase": "request",
            "step": 2,
            "model": "fake",
            "system": "SYSTEM-FULL",
            "messages": [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "done"},
            ],
            "tools": [],
        },
        {
            "seq": 3,
            "runId": "r1",
            "phase": "request",
            "step": 3,
            "model": "fake",
            "system": "SYSTEM-CHANGED",
            "messages": [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "done"},
                {"role": "user", "content": "next"},
            ],
            "tools": [],
        },
    ]
    events = [{"seq": 0, "event": "turn.start", "runId": "r1", "turnId": "t1"}]

    markdown = _render_transcript(records, _transcript_paths(tmp_path), events)

    # system 与上一 Step 完全相同时只写占位行，不再重复整段全文
    assert markdown.count("SYSTEM-FULL") == 1
    step2 = markdown[markdown.index("### Step 2") : markdown.index("### Step 3")]
    assert "#### system（与上一步相同）" in step2
    assert "SYSTEM-FULL" not in step2
    # system 变了就照常展开全文
    step3 = markdown[markdown.index("### Step 3") :]
    assert "SYSTEM-CHANGED" in step3


def test_transcript_system_fold_disabled_by_full_flag(tmp_path: Path) -> None:
    from promptbook_copilot.sessions import _render_transcript

    records: list[dict[str, Any]] = [
        {
            "seq": 1,
            "runId": "r1",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "SYSTEM-FULL",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [],
        },
        {
            "seq": 2,
            "runId": "r1",
            "phase": "request",
            "step": 2,
            "model": "fake",
            "system": "SYSTEM-FULL",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [],
        },
    ]
    events = [{"seq": 0, "event": "turn.start", "runId": "r1", "turnId": "t1"}]

    markdown = _render_transcript(records, _transcript_paths(tmp_path), events, full=True)

    # full 也放开 system 折叠，每个 Step 都看得到全文
    assert markdown.count("SYSTEM-FULL") == 2
    assert "与上一 Step 相同" not in markdown


def test_transcript_system_fold_spans_turns(tmp_path: Path) -> None:
    from promptbook_copilot.sessions import _render_transcript

    records: list[dict[str, Any]] = [
        {
            "seq": 1,
            "runId": "r1",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "SYSTEM-SAME",
            "messages": [{"role": "user", "content": "A1"}],
            "tools": [],
        },
        {
            "seq": 2,
            "runId": "r2",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "SYSTEM-SAME",
            "messages": [{"role": "user", "content": "B1"}],
            "tools": [],
        },
    ]
    events = [
        {"seq": 0, "event": "turn.start", "runId": "r1", "turnId": "t1"},
        {"seq": 0, "event": "turn.start", "runId": "r2", "turnId": "t2"},
    ]

    markdown = _render_transcript(records, _transcript_paths(tmp_path), events)

    # system 折叠不按 Turn 重置：同一份 system 跨 Turn 相同也折叠
    assert markdown.count("SYSTEM-SAME") == 1
    turn2 = markdown[markdown.index("## Turn `t2`") :]
    assert "#### system（与上一步相同）" in turn2


def test_transcript_renders_context_compacted_with_message_diff(tmp_path: Path) -> None:
    from promptbook_copilot.sessions import _render_transcript

    records: list[dict[str, Any]] = [
        {
            "seq": 1,
            "runId": "r1",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "sys",
            "messages": [
                {"role": "user", "content": "目标"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "name": "read_file", "tool_call_id": "c1", "content": "OLD-TOOL-BODY"},
                {"role": "assistant", "content": "FINAL-A"},
            ],
            "tools": [],
        },
        {
            "seq": 4,
            "runId": "r1",
            "phase": "request",
            "step": 2,
            "model": "fake",
            "system": "sys",
            "messages": [
                {"role": "user", "content": "目标"},
                {"role": "user", "content": "[journey:run] run=r1 status=running … SNAPSHOT"},
                {"role": "assistant", "content": "FINAL-A"},
                {"role": "user", "content": "新问题"},
            ],
            "tools": [],
        },
    ]
    events = [
        {"seq": 0, "event": "turn.start", "runId": "r1", "turnId": "t1"},
        {"seq": 3, "event": "context_compacted", "runId": "r1", "before": 4, "after": 4},
    ]

    markdown = _render_transcript(records, _transcript_paths(tmp_path), events)

    assert "- 上下文压缩：1 次" in markdown
    assert "#### 🗜 上下文压缩 · 内核历史 4 → 4 条（条数不变）" in markdown
    assert "- 本步发送 messages 4 条（上一 Step 4 条） = 压缩后历史 4 条" in markdown
    assert "- 压缩前后变化：折叠 2 条 → 替换 / 新增 2 条" in markdown
    # 被折叠消息的完整原文（不只一行摘要）
    assert "##### 折叠 / 移除（2 条，压缩前原文）" in markdown
    assert "**原 #2 · assistant**" in markdown
    assert "**原 #3 · tool** `read_file`（tool_call_id=c1）" in markdown
    assert "OLD-TOOL-BODY" in markdown
    assert "##### 替换 / 新增（2 条，压缩后原文）" in markdown
    assert "**新 #2 · user**" in markdown
    assert "[journey:run] run=r1 status=running … SNAPSHOT" in markdown
    assert "**新 #4 · user**" in markdown
    assert "新问题" in markdown
    step2 = markdown[markdown.index("### Step 2") :]
    # 发生了压缩的 Step 不再按公共前缀省略，而是列出压缩后的完整上下文
    assert "上下文已压缩，下列为压缩后的完整上下文" in step2
    assert "SNAPSHOT" in step2
    assert "与上一 Step 相同" not in step2


def test_transcript_renders_context_compacted_without_previous_step(tmp_path: Path) -> None:
    from promptbook_copilot.sessions import _render_transcript

    records: list[dict[str, Any]] = [
        {
            "seq": 2,
            "runId": "r1",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "sys",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [],
        }
    ]
    events = [
        {"seq": 0, "event": "turn.start", "runId": "r1", "turnId": "t1"},
        {"seq": 1, "event": "context_compacted", "runId": "r1", "before": 6, "after": 4},
    ]

    markdown = _render_transcript(records, _transcript_paths(tmp_path), events)

    assert "#### 🗜 上下文压缩 · 内核历史 6 → 4 条（-2）" in markdown
    # 没有上一 Step 时不做对比，也不瞎配一句「内容折叠为快照」
    assert "折叠为快照" not in markdown
    assert "折叠 / 移除" not in markdown
    assert "替换 / 新增" not in markdown


def test_transcript_compaction_explains_sent_messages_composition(tmp_path: Path) -> None:
    from promptbook_copilot.sessions import _render_transcript

    records: list[dict[str, Any]] = [
        {
            "seq": 1,
            "runId": "r1",
            "phase": "request",
            "step": 28,
            "model": "fake",
            "system": "sys",
            "messages": [
                {"role": "user", "content": "目标"},
                {"role": "assistant", "content": "FINAL-A"},
            ],
            "tools": [],
        },
        {
            "seq": 2,
            "runId": "r1",
            "phase": "request",
            "step": 29,
            "model": "fake",
            "system": "sys",
            "injected": 0,
            "journey": 1,
            "messages": [
                {"role": "user", "content": "目标"},
                {"role": "user", "content": "[journey:run] run=r1"},
                {"role": "assistant", "content": "FINAL-A"},
            ],
            "tools": [],
        },
    ]
    events = [
        {"seq": 0, "event": "turn.start", "runId": "r1", "turnId": "t1"},
        {"seq": 1.5, "event": "context_compacted", "runId": "r1", "before": 4, "after": 2},
    ]

    markdown = _render_transcript(records, _transcript_paths(tmp_path), events)

    # 事件的 4 -> 2 是内核历史；实际发出的 3 条 = 压缩后历史 2 + 行程树 1
    assert "#### 🗜 上下文压缩 · 内核历史 4 → 2 条（-2）" in markdown
    assert "- 本步发送 messages 3 条（上一 Step 2 条） = 压缩后历史 2 条 + 行程树 1 条" in markdown
    # 插在 history 最后一条之前的临时行程树不属于压缩前后对比的增删项
    assert "- 压缩前后变化：折叠 2 条 → 替换 / 新增 0 条" in markdown
    assert "（压缩前 4 条 = 上一 Step 历史 2 条 + 本步新增 2 条）" in markdown
    assert "**原 #4 · assistant**" in markdown
    assert "##### 替换 / 新增" not in markdown


def test_transcript_limit_filters_events_to_kept_records(tmp_path: Path) -> None:
    from promptbook_copilot.session.management import SessionFiles

    directory = tmp_path / "conv-1"
    directory.mkdir()
    records = [
        {
            "seq": 1,
            "runId": "r1",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "sys",
            "messages": [{"role": "user", "content": "ONE"}],
            "tools": [],
        },
        {
            "seq": 10,
            "runId": "r1",
            "phase": "request",
            "step": 2,
            "model": "fake",
            "system": "sys",
            "messages": [{"role": "user", "content": "ONE"}, {"role": "user", "content": "TWO"}],
            "tools": [],
        },
    ]
    events = [
        {"seq": 0, "event": "turn.start", "runId": "r1", "turnId": "t1"},
        {
            "seq": 2,
            "event": "hook_result",
            "runId": "r1",
            "hook": "block-sudo",
            "hookEvent": "pre-tool",
            "decision": "pass",
            "summary": "read_file 检查",
        },
        {
            "seq": 11,
            "event": "hook_result",
            "runId": "r1",
            "hook": "block-sudo",
            "hookEvent": "pre-tool",
            "decision": "pass",
            "summary": "list_dir 检查",
        },
    ]
    (directory / "requests.jsonl").write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in records), encoding="utf-8"
    )
    (directory / "events.jsonl").write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in events), encoding="utf-8"
    )

    files = SessionFiles(str(tmp_path))
    result = files.render_transcript({"conversationId": "conv-1", "limit": 1}, "")
    markdown = str(result.get("markdown") or "")

    assert "### Step 2" in markdown
    assert "### Step 1" not in markdown
    assert "list_dir" in markdown
    assert "read_file" not in markdown


def test_transcript_full_flag_expands_messages_but_still_skips_hook_call(tmp_path: Path) -> None:
    from promptbook_copilot.sessions import _render_transcript

    payload = {
        "event": "pre-tool",
        "tool": "read_file",
        "args": {"path": "a.py"},
        "messages": [{"role": "user", "content": "MESSAGE-BODY-MUST-NOT-APPEAR"}],
        "toolTrace": [{"name": "list_dir"}],
    }
    records: list[dict[str, Any]] = [
        {
            "seq": 1,
            "runId": "r1",
            "phase": "request",
            "step": 1,
            "model": "fake",
            "system": "sys",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [],
        },
        {
            "seq": 2,
            "runId": "r1",
            "phase": "request",
            "step": 2,
            "model": "fake",
            "system": "sys",
            "messages": [{"role": "user", "content": "hi"}, {"role": "user", "content": "again"}],
            "tools": [],
        },
    ]
    events: list[dict[str, Any]] = [
        {
            "seq": 2,
            "event": "hook_call",
            "runId": "r1",
            "hook": "block-sudo",
            "hookEvent": "pre-tool",
            "args": {"command": ["python", "check.py"], "input": payload},
        },
        {
            "seq": 3,
            "event": "hook_call",
            "runId": "r1",
            "hook": "prefer-read-file",
            "hookEvent": "pre-tool",
            "args": {"command": ["python", "check.py"], "input": payload},
        },
    ]

    markdown = _render_transcript(records, _transcript_paths(tmp_path), events, full=True)

    # full 只放开 messages 增量省略，不再渲染 hook_call
    assert "MESSAGE-BODY-MUST-NOT-APPEAR" not in markdown
    assert "与前" not in markdown
    assert "🪝" not in markdown
    assert '"path": "a.py"' not in markdown
