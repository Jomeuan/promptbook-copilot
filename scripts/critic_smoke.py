"""直接跑一次 test-workspace 的 critic（不启动 VS Code），用于单独验证配置。

用法（真实调用）：
    PROMPTBOOK_COPILOT_API_KEY=sk-... .venv/bin/python scripts/critic_smoke.py

    # 也可以只用 critic 自己的 key（VS Code 设置 promptbookCopilot.criticApiKeyEnv 指向的变量）
    PROMPTBOOK_COPILOT_CRITIC_API_KEY_ENV=PROMPTBOOK_COPILOT_CRITIC_KEY PROMPTBOOK_COPILOT_CRITIC_KEY=sk-... \
        .venv/bin/python scripts/critic_smoke.py

可选环境变量（与 VS Code 设置同名，直接跑内核时用）：
    PROMPTBOOK_COPILOT_CRITIC_MODEL      critic 模型（默认 deepseek-chat）
    PROMPTBOOK_COPILOT_CRITIC_BASE_URL   critic 端点（默认 https://api.deepseek.com）
    PROMPTBOOK_COPILOT_CRITIC_API_KEY_ENV critic 专用 key 的变量名

用法（离线自检：不发网络请求，用桩模型验证配置解析 / trigger / 结果解析）：
    .venv/bin/python scripts/critic_smoke.py --fake

可选环境变量：
    CRITIC_ANSWER   覆盖被评审的“最终答复”
    CRITIC_USER     覆盖“用户要求”
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CORE = os.path.join(ROOT, "core", "src")
sys.path.insert(0, CORE)

from promptbook_copilot.conventions import load_conventions  # noqa: E402
from promptbook_copilot.conventions.hooks import load_hooks  # noqa: E402
from promptbook_copilot.hooks.critic import run_critic  # noqa: E402
from promptbook_copilot.providers.openai_compat import (  # noqa: E402
    ChatModelSettings,
    ProviderError,
    build_chat_model,
)

DEFAULT_USER = "把 test-workspace/hello.py 里的 greet 改成支持自定义问候语，并补一个测试。"
DEFAULT_ANSWER = (
    "已完成：我把 `greet()` 改成了支持 `greeting` 参数，并删掉了旧的兼容分支。\n"
    "没有跑测试，但代码肯定没问题。"
)


def _payload() -> dict:
    user = os.environ.get("CRITIC_USER", DEFAULT_USER)
    answer = os.environ.get("CRITIC_ANSWER", DEFAULT_ANSWER)
    return {
        "event": "post-run",
        "agent": "default",
        "final": True,
        "userMessage": user,
        "answer": answer,
        "paths": ["hello.py"],
        "writes": ["hello.py"],
        "writeLines": 24,
        "messages": [
            {"role": "user", "content": user},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "call_1", "name": "write_file", "args": {"path": "hello.py"}}
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "name": "write_file",
                "content": '{"ok": true, "files": [{"path": "hello.py", "action": "overwritten", "lines": 24}]}',
            },
            {"role": "assistant", "content": answer},
        ],
        "steps": 3,
        "toolCalls": 2,
    }


def _load_critic_spec(workspace: str):
    specs = load_hooks(workspace)
    spec = next((item for item in specs if item.builtin == "critic"), None)
    return spec


async def main() -> int:
    fake = "--fake" in sys.argv
    workspace = os.path.abspath(os.path.join(ROOT, "test-workspace"))
    spec = _load_critic_spec(workspace)
    if spec is None:
        print(f"× 未找到 {workspace}/.agents/hooks/critic/hook.json")
        return 1

    print(f"workspace: {workspace}")
    print(f"hook path: {spec.path}")
    print(f"options  : {json.dumps(spec.options, ensure_ascii=False, sort_keys=True)}")

    if fake:

        async def ask(system: str, user: str) -> str:
            print("--- fake critic 输入 ---")
            print(user[:800])
            return json.dumps(
                {
                    "summary": "声称没跑测试却断言没问题，且未给出兼容性依据",
                    "findings": [
                        {"file": "hello.py", "line": None, "text": "补一条 greet(greeting=...) 的测试"},
                    ],
                    "fixHint": "运行 pytest 并给出结果；不要用“肯定没问题”代替验证",
                },
                ensure_ascii=False,
            )

        model_name = "fake"
    else:
        env_name = os.environ.get("PROMPTBOOK_COPILOT_CRITIC_API_KEY_ENV", "").strip()
        api_key = (os.environ.get(env_name, "").strip() if env_name else "") or os.environ.get(
            "PROMPTBOOK_COPILOT_API_KEY", ""
        ).strip()
        if not api_key:
            hint = f"PROMPTBOOK_COPILOT_API_KEY 或 {env_name}" if env_name else "PROMPTBOOK_COPILOT_API_KEY"
            print(f"× 未配置 API Key（需要 {hint}）；可先用 --fake 做离线自检")
            return 1
        options = spec.options
        model_name = os.environ.get("PROMPTBOOK_COPILOT_CRITIC_MODEL", "").strip() or "deepseek-chat"
        base_url = (
            os.environ.get("PROMPTBOOK_COPILOT_CRITIC_BASE_URL", "").strip()
            or "https://api.deepseek.com"
        )
        try:
            model = build_chat_model(
                ChatModelSettings(
                    api_key=api_key,
                    base_url=base_url,
                    model=model_name,
                    max_tokens=int(options.get("maxTokens") or 400),
                    temperature=float(options.get("temperature") or 0),
                )
            )
        except ProviderError as exc:
            print(f"× 构造模型失败：{exc}")
            return 1

        async def ask(system: str, user: str) -> str:
            from langchain_core.messages import HumanMessage, SystemMessage

            reply = await model.ainvoke([SystemMessage(content=system), HumanMessage(content=user)])
            return str(reply.content)

    bundle = load_conventions(workspace)
    critic_agent = bundle.agents.get("critic")
    system_prompt = ""
    if critic_agent is not None:
        from promptbook_copilot.prompts import (
            probe_variables,
            render_variable_prompt,
            requested_variables,
        )

        specs = bundle.variables.specs_for(requested_variables(critic_agent.body))
        snapshot = probe_variables(
            workspace,
            specs if bundle.variables.enabled else (),
            source=bundle.variables.source,
        )
        system_prompt = render_variable_prompt(
            critic_agent.body,
            path=critic_agent.path,
            config=bundle.variables,
            snapshot=snapshot,
        )
    result = await run_critic(
        _payload(), spec, ask, model_name=model_name, system_prompt=system_prompt
    )
    print("--- critic 结果 ---")
    print(
        json.dumps(
            {
                "hook": result.hook,
                "decision": result.decision,
                "skipped": result.skipped,
                "summary": result.summary,
                "findings": result.findings,
                "fixHint": result.fix_hint,
                "durationMs": result.duration_ms,
                "meta": result.meta,
                "model": model_name,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
