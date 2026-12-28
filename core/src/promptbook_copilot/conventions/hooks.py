"""`.agents/hooks/<name>/hook.json`：声明 + 参数。

内核只内置 `critic` 的实现，但 critic 的声明位置与其他 hook 一致：
一个 hook 一个目录、一份 hook.json。critic 不写 command / script。
"""

from __future__ import annotations

import glob
import json
import os
import shlex
from dataclasses import dataclass, field
from typing import Any

from .agents import KNOWN_HOOK_EVENTS
from .errors import ConventionError

_ALLOWED_COMMON = {
    "name",
    "events",
    "matcher",
    "command",
    "timeoutMs",
    "blocking",
    "onFailure",
    "priority",
    "writes",
}
_ALLOWED_CRITIC = {
    "name",
    "events",
    "matcher",
    "priority",
    "temperature",
    "maxTokens",
    "triggers",
    "maxFindings",
    "maxRevisions",
}
_DECISIONS = {"pass", "warn", "feedback", "block"}


@dataclass(frozen=True)
class HookSpec:
    name: str
    events: tuple[str, ...]
    matcher: dict[str, Any]
    command: tuple[str, ...] = ()
    timeout_ms: int = 30_000
    blocking: bool = True
    on_failure: str = "feedback"
    priority: int = 50
    writes: bool = False
    builtin: str = ""
    options: dict[str, Any] = field(default_factory=dict)
    path: str = ""

    @property
    def directory(self) -> str:
        return os.path.dirname(self.path)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "events": list(self.events),
            "matcher": self.matcher,
            "command": list(self.command),
            "timeoutMs": self.timeout_ms,
            "blocking": self.blocking,
            "onFailure": self.on_failure,
            "priority": self.priority,
            "writes": self.writes,
            "builtin": self.builtin,
            "path": self.path,
        }


def _string_list(value: Any, *, field_name: str, path: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(value)
    raise ConventionError(f"`{field_name}` 必须是字符串或字符串数组", path=path)


def parse_hook(raw: dict[str, Any], *, path: str) -> HookSpec:
    if not isinstance(raw, dict):
        raise ConventionError("hook.json 顶层必须是对象", path=path)

    name = str(raw.get("name") or "").strip()
    if not name:
        raise ConventionError("缺少 `name`", path=path)

    builtin = "critic" if name == "critic" else ""
    if builtin:
        moved = [key for key in ("model", "baseUrl", "apiKeyEnv") if key in raw]
        if moved:
            raise ConventionError(
                f"critic 的 `{'` / `'.join(moved)}` 已迁移到 VS Code 设置："
                "promptbookCopilot.criticModel / promptbookCopilot.criticBaseUrl / promptbookCopilot.criticApiKeyEnv",
                path=path,
            )
    allowed = _ALLOWED_CRITIC if builtin else _ALLOWED_COMMON
    unknown = set(raw) - allowed
    if unknown:
        raise ConventionError(f"含未知字段：{', '.join(sorted(unknown))}", path=path)

    events = _string_list(raw.get("events"), field_name="events", path=path)
    if not events:
        raise ConventionError("缺少 `events`", path=path)
    for event in events:
        if event not in KNOWN_HOOK_EVENTS:
            raise ConventionError(f"未知事件 `{event}`", path=path)

    matcher = raw.get("matcher") or {}
    if not isinstance(matcher, dict):
        raise ConventionError("`matcher` 必须是对象", path=path)
    unknown_matcher = set(matcher) - {"tool", "path", "language", "final"}
    if unknown_matcher:
        raise ConventionError(f"matcher 含未知字段：{', '.join(sorted(unknown_matcher))}", path=path)

    priority_raw = raw.get("priority", 50)
    try:
        priority = int(priority_raw)
    except (TypeError, ValueError) as exc:
        raise ConventionError("`priority` 必须是整数", path=path) from exc

    if builtin:
        if not set(events) <= {"post-run"}:
            raise ConventionError("critic 的 events 只能是 [\"post-run\"]", path=path)
        if "command" in raw or "script" in raw:
            raise ConventionError("critic 是内置实现，禁止 command / script", path=path)
        options = {key: value for key, value in raw.items() if key in _ALLOWED_CRITIC}
        for key in ("maxTokens", "maxFindings", "maxRevisions"):
            if key in raw:
                try:
                    int(raw[key])
                except (TypeError, ValueError) as exc:
                    raise ConventionError(f"`{key}` 必须是整数", path=path) from exc
        if "temperature" in raw:
            try:
                float(raw["temperature"])
            except (TypeError, ValueError) as exc:
                raise ConventionError("`temperature` 必须是数字", path=path) from exc
        triggers = raw.get("triggers")
        if triggers is not None and (
            not isinstance(triggers, list) or any(not isinstance(item, str) for item in triggers)
        ):
            raise ConventionError("`triggers` 必须是字符串数组", path=path)
        return HookSpec(
            name=name,
            events=tuple(events),
            matcher=matcher,
            priority=priority,
            builtin="critic",
            options=options,
            path=path,
        )

    command_raw = raw.get("command")
    if isinstance(command_raw, str):
        command = tuple(shlex.split(command_raw))
    else:
        command = _string_list(command_raw, field_name="command", path=path)
    if not command:
        raise ConventionError("用户 hook 必须声明 `command`", path=path)

    try:
        timeout = int(raw.get("timeoutMs", 30_000))
    except (TypeError, ValueError) as exc:
        raise ConventionError("`timeoutMs` 必须是整数", path=path) from exc

    on_failure = str(raw.get("onFailure", "feedback"))
    if on_failure not in _DECISIONS:
        raise ConventionError(f"`onFailure` 必须是 {sorted(_DECISIONS)} 之一", path=path)

    return HookSpec(
        name=name,
        events=tuple(events),
        matcher=matcher,
        command=command,
        timeout_ms=timeout,
        blocking=bool(raw.get("blocking", True)),
        on_failure=on_failure,
        priority=priority,
        writes=bool(raw.get("writes", False)),
        path=path,
    )


def load_hooks(workspace: str) -> list[HookSpec]:
    pattern = os.path.join(workspace, ".agents", "hooks", "*", "hook.json")
    hooks: list[HookSpec] = []
    for path in sorted(glob.glob(pattern)):
        try:
            with open(path, encoding="utf-8") as handle:
                raw = json.load(handle)
        except json.JSONDecodeError as exc:
            raise ConventionError(f"JSON 解析失败：{exc}", path=path, line=exc.lineno) from exc
        spec = parse_hook(raw, path=path)
        expected = os.path.basename(os.path.dirname(path))
        if spec.name != expected:
            raise ConventionError(
                f"hook 名 `{spec.name}` 必须与目录名 `{expected}` 一致", path=path
            )
        hooks.append(spec)
    return hooks


__all__ = ["HookSpec", "parse_hook", "load_hooks"]
