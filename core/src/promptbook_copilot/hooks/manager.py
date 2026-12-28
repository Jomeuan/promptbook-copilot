"""HookManager：事件过滤、优先级、预算与只读约束。"""

from __future__ import annotations

import json
from typing import Any, Callable, Iterable

from ..conventions.hooks import HookSpec
from ..conventions.instructions import glob_match
from .critic import AskModel, run_critic
from .runner import run_user_hook
from .types import HookResult

Emit = Callable[..., None]


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return []


class HookManager:
    def __init__(
        self,
        specs: dict[str, HookSpec],
        agent_hooks: dict[str, tuple[str, ...]],
        *,
        workspace: str,
        emit: Emit | None = None,
        critic_ask: AskModel | None = None,
        critic_model: str = "",
        critic_system: str | Callable[[], str] = "",
        max_feedback_per_turn: int = 3,
    ) -> None:
        self._specs = specs
        self._agent_hooks = agent_hooks
        self._workspace = workspace
        self._emit = emit or (lambda **_: None)
        self._critic_ask = critic_ask
        self._critic_model = critic_model
        self._critic_system = critic_system
        self._max_feedback = max_feedback_per_turn
        self._turn_feedback = 0
        self._seen: dict[str, int] = {}

    def reset_turn(self) -> None:
        self._turn_feedback = 0
        self._seen.clear()

    def names_for(self, event: str) -> list[str]:
        return list(self._agent_hooks.get(event, ()))

    def _matches(self, spec: HookSpec, payload: dict[str, Any]) -> bool:
        matcher = spec.matcher
        if not matcher:
            return True
        tools = set(_as_list(payload.get("tool"))) | set(_as_list(payload.get("tools")))
        if "tool" in matcher and not (set(_as_list(matcher["tool"])) & tools):
            return False
        paths = _as_list(payload.get("paths"))
        if "path" in matcher:
            patterns = _as_list(matcher["path"])
            if not any(glob_match(path, pattern) for path in paths for pattern in patterns):
                return False
        if "language" in matcher:
            languages = _as_list(matcher["language"])
            actual = str(payload.get("language") or "")
            if actual and actual not in languages:
                return False
        if "final" in matcher and bool(matcher["final"]) != bool(payload.get("final")):
            return False
        return True

    async def _run_one(self, spec: HookSpec, payload: dict[str, Any], touched: Iterable[str]) -> HookResult:
        if spec.builtin == "critic":
            if self._critic_ask is None:
                return HookResult(hook=spec.name, decision="warn", summary="critic 未配置模型，已跳过")
            system_prompt = (
                self._critic_system()
                if callable(self._critic_system)
                else self._critic_system
            )
            return await run_critic(
                payload,
                spec,
                self._critic_ask,
                emit=self._emit,
                model_name=self._critic_model,
                system_prompt=system_prompt,
            )
        # 用户 hook 的输入就是 stdin 上的 payload + 实际执行的命令。
        self._emit(
            kind="hook_call",
            hook=spec.name,
            hookEvent=str(payload.get("event") or ""),
            builtin=False,
            args={"command": list(spec.command), "input": payload},
        )
        return await run_user_hook(spec, payload, workspace=self._workspace, touched_files=touched)

    async def run(
        self,
        event: str,
        payload: dict[str, Any],
        *,
        touched_files: Iterable[str] = (),
    ) -> list[HookResult]:
        return await self._run_specs(event, payload, touched_files)

    async def run_pre_tool_batch(
        self, payloads: list[dict[str, Any]]
    ) -> list[list[HookResult]]:
        """逐个跑同一步的 `pre-tool` hook；返回与每个调用对应的结果列表。"""
        if not payloads:
            return []
        per_call: list[list[HookResult]] = []
        for payload in payloads:
            raw_paths = payload.get("paths")
            touched = [str(item) for item in raw_paths] if isinstance(raw_paths, list) else []
            per_call.append(await self._run_specs("pre-tool", payload, touched))
        return per_call

    async def _run_specs(
        self,
        event: str,
        payload: dict[str, Any],
        touched_files: Iterable[str] = (),
    ) -> list[HookResult]:
        names = self.names_for(event)
        specs = (
            [
                self._specs[name]
                for name in names
                if name in self._specs and event in self._specs[name].events
            ]
            if names
            else []
        )
        specs.sort(key=lambda item: -item.priority)
        results: list[HookResult] = []
        touched = list(touched_files)
        if not specs:
            return results
        for spec in specs:
            if not self._matches(spec, payload):
                continue
            result = await self._run_one(spec, payload, touched)
            if result.skipped:
                # 跳过也要落事件：交互明细里才能看出 hook 被评估过、为什么没跑。
                self._emit(
                    kind="hook_result",
                    hookEvent=str(payload.get("event") or ""),
                    **result.to_event(),
                )
                continue

            if result.decision == "feedback" and event != "pre-tool":
                stable = {
                    "summary": result.summary,
                    "findings": result.findings,
                    "fixHint": result.fix_hint,
                }
                key = spec.name + "|" + json.dumps(stable, ensure_ascii=False, sort_keys=True)
                self._seen[key] = self._seen.get(key, 0) + 1
                if self._seen[key] > 2:
                    result = HookResult(
                        hook=result.hook,
                        decision="warn",
                        summary=f"同一问题已反馈 2 次仍未解决：{result.summary}",
                        findings=result.findings,
                        fix_hint=result.fix_hint,
                        duration_ms=result.duration_ms,
                        meta=result.meta,
                    )
                elif self._turn_feedback >= self._max_feedback:
                    result = HookResult(
                        hook=result.hook,
                        decision="warn",
                        summary=f"本 Turn 修正次数已达上限（{self._max_feedback}）：{result.summary}",
                        findings=result.findings,
                        fix_hint=result.fix_hint,
                        duration_ms=result.duration_ms,
                        meta=result.meta,
                    )
                else:
                    self._turn_feedback += 1

            self._emit(
                kind="hook_result",
                hookEvent=str(payload.get("event") or ""),
                **result.to_event(),
            )
            results.append(result)
            if result.decision == "block":
                break
            if event == "pre-tool" and result.decision == "feedback":
                break
        return results


__all__ = ["Emit", "HookManager"]
