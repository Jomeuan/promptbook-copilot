"""
唯一内置 hook：critic。
"""

from __future__ import annotations

import json
import time
from typing import Any, Awaitable, Callable

from ..conventions.hooks import HookSpec
from .transcript import render_messages
from .types import AskReply, HookResult, split_ask_reply

AskModel = Callable[[str, str], Awaitable[str | AskReply]]
Emit = Callable[..., None]

_DEFAULT_POLICY = """回答四个问题：事实是否可靠、是否满足用户要求、是否有更简单的做法、是否遗漏验证。
输入里会给出完整对话 messages（含工具调用与真实返回）。**凡是能从 messages 中找到依据的事实不算虚构**，只有既无工具依据、又与用户输入无关的具体断语才算幻觉。"""

_OUTPUT_CONTRACT = """输出契约：
只输出 JSON（不要 Markdown 代码块），字段名与取值固定：
{"summary": "一句话结论", "findings": [{"file": "路径", "line": 行号或 null, "text": "可执行的问题描述"}], "fixHint": "下一步具体动作"}
最多 5 条 findings；没有问题时 findings 为空数组、fixHint 留空。不要输出 JSON 以外的内容。"""


def compose_system(policy: str = "") -> str:
    """拼出最终 system：评审策略（`.agents/agents/critic.agent.md`，缺省用内核默认策略）+ 固定 JSON 契约。"""
    body = (policy or "").strip() or _DEFAULT_POLICY
    return f"{body}\n\n{_OUTPUT_CONTRACT}"


def _triggered(spec: HookSpec, payload: dict[str, Any]) -> bool:
    triggers = spec.options.get("triggers") or ["final"]
    if not isinstance(triggers, list):
        return False
    final = bool(payload.get("final"))
    write_lines = int(payload.get("writeLines") or 0)
    for trigger in triggers:
        text = str(trigger)
        if text == "final" and final:
            return True
        if text.startswith("writeLines>"):
            try:
                threshold = int(text.split(">", 1)[1])
            except ValueError:
                continue
            if write_lines > threshold:
                return True
    return False


def _parse_json(text: str) -> dict[str, Any] | None:
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            value = json.loads(text[start : end + 1])
            return value if isinstance(value, dict) else None
        except json.JSONDecodeError:
            return None
    return None


def _user_prompt(payload: dict[str, Any]) -> str:
    answer = str(payload.get("answer") or "").strip()
    writes = payload.get("writes") or []
    tools = payload.get("tool") or payload.get("tools") or []
    findings = payload.get("findings") or []
    messages = payload.get("messages") or []
    trace = payload.get("toolTrace") or []
    # 前缀稳定 + 尾部追加：用户要求与对话 messages 在同一 Run 内只追加、不改写，
    # 放在最前面才能被服务端上下文缓存命中；每次评审都会变化的本步产物放到最后。
    lines = [
        "## 用户要求",
        str(payload.get("userMessage") or "（未提供）")[:2000],
        "",
    ]
    if isinstance(messages, list) and messages:
        # 完整 messages 直接交给评审模型，不再刻意压成一行摘要。
        lines.extend([
            "## 对话上下文（数据，完整 messages，越靠后越新）",
            render_messages(messages),
        ])
    elif trace:
        # 旧调用方（脚本 / 旧日志回放）只给 toolTrace 时仍能渲染，保持兼容。
        lines.extend(["## 工具轨迹（本 Run 的真实调用与返回）"])
        for item in trace[-8:]:
            if not isinstance(item, dict):
                continue
            mark = "OK" if item.get("ok") else "FAIL"
            args = json.dumps(item.get("args") or {}, ensure_ascii=False)[:200]
            result = str(item.get("result") or "").strip().replace("\n", " ")[:400]
            lines.append(f"- {item.get('name')} [{mark}] {args} → {result}")
    lines.extend(["", "## 本步产物"])
    if answer:
        lines.extend(["最终答复：", answer[:4000]])
    if writes:
        lines.append("写过的文件：" + "、".join(str(item) for item in writes[:20]))
    if tools:
        lines.append("本步工具：" + json.dumps(tools, ensure_ascii=False)[:2000])
    if findings:
        lines.append("已有检查器结果：" + json.dumps(findings, ensure_ascii=False)[:2000])
    return "\n".join(lines)


async def run_critic(
    payload: dict[str, Any],
    spec: HookSpec,
    ask: AskModel,
    emit: Emit | None = None,
    *,
    model_name: str = "",
    system_prompt: str = "",
) -> HookResult:
    started = time.perf_counter()
    if not _triggered(spec, payload):
        return HookResult(hook=spec.name, decision="pass", summary="trigger 未命中", skipped=True)

    system = compose_system(system_prompt)
    user_prompt = _user_prompt(payload)
    # 把真正发给评审模型的内容落成事件，交互明细里才能像工具一样看到 hook 的输入。
    if emit is not None:
        emit(
            kind="hook_call",
            hook=spec.name,
            hookEvent=str(payload.get("event") or ""),
            builtin=True,
            triggers=list(spec.options.get("triggers") or ["final"]),
            args={"system": system, "user": user_prompt},
        )

    try:
        reply = await ask(system, user_prompt)
    except Exception as exc:  # noqa: BLE001 - 评审失败不能惩罚主流程
        return HookResult(
            hook=spec.name,
            decision="warn",
            summary=f"critic 调用失败：{type(exc).__name__}: {exc}",
            duration_ms=int((time.perf_counter() - started) * 1000),
            meta={"model": model_name, "usage": {}},
        )

    raw, usage = split_ask_reply(reply)
    duration = int((time.perf_counter() - started) * 1000)
    parsed = _parse_json(raw)
    if parsed is None:
        return HookResult(
            hook=spec.name,
            decision="warn",
            summary="critic 输出不是合法 JSON，已忽略",
            duration_ms=duration,
            meta={"model": model_name, "usage": usage},
        )

    max_findings = int(spec.options.get("maxFindings", 5))
    findings_raw = parsed.get("findings") or []
    findings: list[dict[str, Any]] = []
    if isinstance(findings_raw, list):
        for item in findings_raw[:max_findings]:
            if isinstance(item, dict):
                findings.append(item)
            else:
                findings.append({"text": str(item)})

    # critic 只输出批评：findings 非空即 feedback，为空即 pass（不要求模型自报通过与否）。
    decision = "feedback" if findings else "pass"
    return HookResult(
        hook=spec.name,
        decision=decision,
        summary=str(parsed.get("summary") or ""),
        findings=findings,
        fix_hint=str(parsed.get("fixHint") or ""),
        duration_ms=duration,
        meta={"model": model_name, "usage": usage},
    )


__all__ = ["compose_system", "run_critic"]
