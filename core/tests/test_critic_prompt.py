"""critic / pre-tool 相关的提示词与 messages 渲染测试。"""

from __future__ import annotations

from promptbook_copilot.conventions.hooks import HookSpec
from promptbook_copilot.hooks.critic import compose_system as compose_critic_system
from promptbook_copilot.hooks.critic import run_critic


async def test_critic_prompt_renders_full_messages_instead_of_tool_trace() -> None:
    """critic 看到的是完整 messages（含工具调用与真实返回），不再是被压扁的 toolTrace 摘要。"""
    prompts: list[str] = []

    async def ask(_system: str, user: str) -> str:
        prompts.append(user)
        return '{"summary": "通过", "findings": []}'

    spec = HookSpec(name="critic", events=("post-run",), matcher={}, builtin="critic")
    payload = {
        "event": "post-run",
        "final": True,
        "userMessage": "重新写 hello.py",
        "answer": "已重写 hello.py",
        "writes": ["hello.py"],
        "messages": [
            {"role": "user", "content": "重新写 hello.py"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "name": "write_file",
                        "args": {"path": "hello.py", "overwrite": "print('hi')"},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "name": "write_file",
                "content": '{"ok": true, "files": [{"path": "hello.py", "action": "overwritten"}]}',
            },
            {"role": "assistant", "content": "已重写 hello.py"},
        ],
    }

    result = await run_critic(payload, spec, ask)

    assert result.decision == "pass"
    user_prompt = prompts[0]
    assert "## 对话上下文（数据，完整 messages，越靠后越新）" in user_prompt
    assert "## 工具轨迹（本 Run 的真实调用与返回）" not in user_prompt
    assert "write_file" in user_prompt
    assert "print('hi')" in user_prompt
    assert '{"ok": true' in user_prompt


async def test_critic_prompt_puts_step_output_after_conversation() -> None:
    """critic 的稳定前缀是对话上下文，本步产物放在最后。"""
    prompts: list[str] = []

    async def ask(_system: str, user: str) -> str:
        prompts.append(user)
        return '{"summary": "通过", "findings": []}'

    spec = HookSpec(name="critic", events=("post-run",), matcher={}, builtin="critic")
    payload = {
        "event": "post-run",
        "final": True,
        "userMessage": "改一下",
        "answer": "改好了",
        "writes": ["a.py"],
        "messages": [
            {"role": "user", "content": "改一下"},
            {"role": "assistant", "content": "改好了"},
        ],
    }

    await run_critic(payload, spec, ask)

    prompt = prompts[0]
    assert prompt.index("## 对话上下文") < prompt.index("## 本步产物")


async def test_critic_records_usage_in_meta() -> None:
    from promptbook_copilot.hooks.types import AskReply

    async def ask(_system: str, _user: str) -> AskReply:
        return AskReply(
            '{"summary": "通过", "findings": []}',
            {"prompt": 900, "completion": 30, "total": 930, "cached": 800},
        )

    spec = HookSpec(name="critic", events=("post-run",), matcher={}, builtin="critic")
    result = await run_critic(
        {
            "event": "post-run",
            "final": True,
            "userMessage": "改一下",
            "messages": [{"role": "user", "content": "改一下"}],
        },
        spec,
        ask,
    )

    assert result.meta["usage"] == {"prompt": 900, "completion": 30, "total": 930, "cached": 800}


def test_render_messages_is_append_only_when_under_limit() -> None:
    from promptbook_copilot.hooks.transcript import render_messages

    messages = [{"role": "user", "content": "hi"}]
    first = render_messages(messages)
    messages.append({"role": "assistant", "content": "hello"})
    second = render_messages(messages)

    assert second.startswith(first)


def test_render_messages_keeps_oldest_head_and_recent_tail_on_overflow() -> None:
    from promptbook_copilot.hooks.transcript import render_messages

    messages = [
        {"role": "user", "content": "最早的消息" + "x" * 200},
        *[{"role": "assistant", "content": f"中间消息{i}" + "y" * 200} for i in range(10)],
        {"role": "user", "content": "最新的消息" + "z" * 200},
    ]

    rendered = render_messages(messages, total_limit=600)

    assert "最早的消息" in rendered
    assert "最新的消息" in rendered
    assert "已省略" in rendered
    assert rendered.index("最早的消息") < rendered.index("已省略") < rendered.index("最新的消息")


def test_critic_agent_body_replaces_default_policy_but_contract_survives() -> None:
    system = compose_critic_system("只检查是否遗漏测试。")

    assert "只检查是否遗漏测试。" in system
    assert "遗漏验证" not in system  # 默认策略已被替换
    assert "你是独立的评审者" not in system  # 防注入前缀已移出内核，改由 critic.agent.md 配置
    assert '"findings":' in system
    assert "score" not in system
    assert "输出契约" in system
