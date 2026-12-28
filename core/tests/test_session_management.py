"""会话管理与工作区上下文 / 附件注入测试（不打网络）。"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, AsyncIterator

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import Field

from promptbook_copilot.config import Config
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
        journey=False,
    )


def _write(workspace: Path, relative: str, text: str) -> None:
    path = workspace / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _agent(workspace: Path) -> None:
    _write(
        workspace,
        ".agents/agents/default.agent.md",
        "---\nname: default\ndescription: 测试\ntools: [read]\n---\n你是助手。\n",
    )
    _write(workspace, "sample.py", "def add(a, b):\n    return a + b\n")


def _wait_run_status(directory: Path, run_id: str, timeout: float = 5.0) -> None:
    path = directory / "events.jsonl"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                event = json.loads(line)
                if event.get("event") == "run.status" and event.get("runId") == run_id:
                    return
        threading.Event().wait(0.02)
    raise AssertionError(f"run.status 未落盘：{run_id}")


def test_inspect_injects_workspace_context_and_attachments(tmp_path: Path) -> None:
    _agent(tmp_path)
    sessions = SessionManager(FakePeer(), _config(tmp_path))  # type: ignore[arg-type]

    result = sessions.inspect(
        {
            "agent": "default",
            "prompt": "看 #sample.py 和 #selection",
            "workspaceContext": {
                "openEditors": [
                    {"path": "sample.py", "active": True, "dirty": True, "languageId": "python"}
                ],
                "selection": {
                    "path": "sample.py",
                    "startLine": 1,
                    "endLine": 2,
                    "text": "def add(a, b):\n    return a + b",
                    "languageId": "python",
                },
            },
            "attachments": [
                {
                    "kind": "selection",
                    "name": "sample.py:1-2",
                    "path": "sample.py",
                    "startLine": 1,
                    "endLine": 2,
                    "languageId": "python",
                    "content": "def add(a, b):\n    return a + b",
                },
                {
                    "kind": "image",
                    "name": "shot.png",
                    "mimeType": "image/png",
                    "dataUrl": "data:image/png;base64,AAAA",
                },
            ],
        }
    )

    assert result["ok"] is True
    assert result["workspaceContextIncluded"] is True
    assert result["imageAttachments"] == 1
    assert "sample.py" in result["workingSet"]
    messages = result["messages"]
    context_message = next(
        (item for item in messages if isinstance(item["content"], str) and "[workspace-context]" in item["content"]),
        None,
    )
    assert context_message is not None
    assert "打开的编辑器" in context_message["content"]
    assert "当前选区" in context_message["content"]
    assert "[attachment]" in context_message["content"]
    assert "def add(a, b):" in context_message["content"]
    assert "工作区结构" not in context_message["content"]
    prompt_message = next(
        (item for item in messages if isinstance(item["content"], list)),
        None,
    )
    assert prompt_message is not None
    blocks = prompt_message["content"]
    assert blocks[0]["type"] == "text"
    assert blocks[0]["text"].startswith("看 #sample.py")
    assert blocks[1]["type"] == "image_url"
    assert blocks[1]["image_url"]["url"] == "data:image/png;base64,AAAA"


def test_session_list_rename_load_and_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _agent(tmp_path)
    model = FakeModel(responses=[AIMessage(content="完成")])
    monkeypatch.setattr("promptbook_copilot.session.runner.build_chat_model", lambda _settings: model)
    peer = FakePeer()
    sessions = SessionManager(peer, _config(tmp_path))  # type: ignore[arg-type]
    directory = tmp_path / "sessions" / "conv-1"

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
    _wait_run_status(directory, "run-1")

    listed = sessions.list_sessions({})
    assert listed["ok"] is True
    assert [item["conversationId"] for item in listed["sessions"]] == ["conv-1"]
    item = listed["sessions"][0]
    assert item["title"].startswith("看看")
    assert item["turnCount"] == 1

    renamed = sessions.rename_session({"conversationId": "conv-1", "title": "我的会话"})
    assert renamed == {"ok": True, "conversationId": "conv-1", "title": "我的会话"}
    assert sessions.list_sessions({})["sessions"][0]["title"] == "我的会话"

    # answer 记录在 done 之后才落盘：轮询等它出现
    for _ in range(100):
        loaded = sessions.load_session({"conversationId": "conv-1"})
        if loaded.get("ok") and loaded.get("history"):
            break
        threading.Event().wait(0.02)
    assert loaded["ok"] is True
    assert loaded["title"] == "我的会话"
    assert len(loaded["turns"]) == 1
    assert loaded["turns"][0]["prompt"] == "看看 @sample.py"
    assert any(event["kind"] == "done" for event in loaded["turns"][0]["events"])
    assert loaded["history"][-1] == {"role": "assistant", "content": "完成"}

    assert sessions.delete_session({"conversationId": "../escape"})["ok"] is False
    deleted = sessions.delete_session({"conversationId": "conv-1"})
    assert deleted["ok"] is True
    assert not directory.exists()
    assert sessions.list_sessions({})["sessions"] == []


def test_concurrent_sessions_keep_separate_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _agent(tmp_path)
    model = FakeModel(
        responses=[
            AIMessage(content="A1完成"),
            AIMessage(content="B1完成"),
            AIMessage(content="A2完成"),
        ]
    )
    monkeypatch.setattr("promptbook_copilot.session.runner.build_chat_model", lambda _settings: model)
    peer = FakePeer()
    sessions = SessionManager(peer, _config(tmp_path))  # type: ignore[arg-type]

    sessions.start(
        {"runId": "run-a1", "prompt": "A1", "conversationId": "conv-a", "agent": "default"}
    )
    assert peer.done.wait(5)
    _wait_run_status(tmp_path / "sessions" / "conv-a", "run-a1")
    peer.done.clear()

    sessions.start(
        {"runId": "run-b1", "prompt": "B1", "conversationId": "conv-b", "agent": "default"}
    )
    assert peer.done.wait(5)
    _wait_run_status(tmp_path / "sessions" / "conv-b", "run-b1")
    peer.done.clear()

    sessions.start(
        {
            "runId": "run-a2",
            "prompt": "A2",
            "conversationId": "conv-a",
            "agent": "default",
            "historyLength": 2,
        }
    )
    assert peer.done.wait(5)
    _wait_run_status(tmp_path / "sessions" / "conv-a", "run-a2")

    history_a = [item["content"] for item in sessions._states["conv-a"].history]
    history_b = [item["content"] for item in sessions._states["conv-b"].history]
    assert history_a == ["A1", "A1完成", "A2", "A2完成"]
    assert history_b == ["B1", "B1完成"]
