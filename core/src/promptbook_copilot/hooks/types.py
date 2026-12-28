"""hook 结果的统一形状与 message 渲染。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

DECISIONS = ("pass", "warn", "feedback", "block")


@dataclass(frozen=True)
class AskReply:
    """单轮问答的返回：正文 + 归一化 usage（`prompt` / `completion` / `total` / `cached`）。"""

    text: str
    usage: dict[str, int] = field(default_factory=dict)


def split_ask_reply(value: Any) -> tuple[str, dict[str, int]]:
    """兼容旧 `ask -> str` 与新的 `ask -> AskReply`。"""
    if isinstance(value, AskReply):
        return value.text, dict(value.usage)
    return str(value), {}


@dataclass
class HookResult:
    hook: str
    decision: str = "pass"
    summary: str = ""
    findings: list[dict[str, Any]] = field(default_factory=list)
    fix_hint: str = ""
    duration_ms: int = 0
    skipped: bool = False
    meta: dict[str, Any] = field(default_factory=dict)

    def message(self, limit: int = 2200) -> str:
        lines = [f"[hook:{self.hook}]"]
        if self.summary:
            lines.append(self.summary)
        shown = 0
        for finding in self.findings:
            if shown >= 5:
                break
            if isinstance(finding, dict):
                location = ":".join(
                    str(finding[key])
                    for key in ("file", "line")
                    if finding.get(key) not in (None, "")
                )
                rule = str(finding.get("rule") or "")
                text = str(finding.get("text") or finding.get("message") or "")
                parts = [part for part in (location, rule, text) if part]
                lines.append("- " + " · ".join(parts))
            else:
                lines.append(f"- {finding}")
            shown += 1
        if self.fix_hint:
            lines.append(f"修复建议：{self.fix_hint}")
        lines.append("请修改后继续；不要用 noqa / 跳过检查来掩盖问题。")
        text = "\n".join(lines)
        return text[:limit]

    def to_event(self) -> dict[str, Any]:
        return {
            "hook": self.hook,
            "decision": self.decision,
            "summary": self.summary,
            "findings": self.findings[:10],
            "fixHint": self.fix_hint,
            "durationMs": self.duration_ms,
            "skipped": self.skipped,
            "meta": self.meta,
        }


def coerce_result(hook: str, raw: dict[str, Any], *, duration_ms: int = 0) -> HookResult:
    decision = str(raw.get("decision") or "pass").strip().lower()
    if decision not in DECISIONS:
        decision = "warn"
    findings_raw = raw.get("findings") or []
    findings: list[dict[str, Any]] = []
    if isinstance(findings_raw, list):
        for item in findings_raw[:20]:
            findings.append(item if isinstance(item, dict) else {"text": str(item)})
    return HookResult(
        hook=hook,
        decision=decision,
        summary=str(raw.get("summary") or ""),
        findings=findings,
        fix_hint=str(raw.get("fixHint") or raw.get("fix_hint") or ""),
        duration_ms=duration_ms,
        meta={key: raw[key] for key in ("model", "latencyMs", "usage") if key in raw},
    )


__all__ = ["DECISIONS", "AskReply", "HookResult", "coerce_result", "split_ask_reply"]
