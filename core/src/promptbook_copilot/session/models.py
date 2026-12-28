"""会话运行期的数据模型。"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any

from ..conventions import AgentSpec, ConventionBundle
from ..conventions.hooks import HookSpec
from ..prompts import ContextLedger, PromptPlan, VariableSnapshot
from ..prompts.layers import InstructionInjection
from ..store import EventLog, JourneyStore


@dataclass
class ConversationState:
    """一个会话的内存状态；并发会话各自独立。"""

    conversation_id: str
    ledger: ContextLedger = field(default_factory=ContextLedger)
    sticky: dict[str, InstructionInjection] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)
    journey: JourneyStore | None = None
    event_log: EventLog | None = None
    resume_note: str = ""


@dataclass
class PreparedRun:
    """一次 Run 的装配结果，交给运行器线程执行。"""

    run_id: str
    turn_id: str
    prompt: str
    cancel: threading.Event
    conversation_id: str
    bundle: ConventionBundle
    agent: AgentSpec
    plan: PromptPlan
    working_set: list[str]
    messages: list[dict[str, Any]]
    variable_snapshot: VariableSnapshot
    variable_names: tuple[str, ...]
    model_name: str
    event_log: EventLog | None
    critic_spec: HookSpec | None
    critic_enabled: bool
    state: ConversationState
    extra_warnings: list[str] = field(default_factory=list)


__all__ = ["ConversationState", "PreparedRun"]
