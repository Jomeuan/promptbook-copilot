"""hook 包：调度 / 用户 hook 子进程 / 内置单轮 LLM hook。

- `manager.py`      —— 事件过滤、优先级、预算与只读约束
- `runner.py`       —— 用户 hook 子进程执行器
- `critic.py`       —— 内置 post-run 评审（`critic`）
"""

from __future__ import annotations

from .critic import AskModel, compose_system, run_critic
from .manager import Emit, HookManager
from .runner import run_user_hook
from .types import DECISIONS, AskReply, HookResult, coerce_result, split_ask_reply

__all__ = [
    "DECISIONS",
    "AskModel",
    "AskReply",
    "Emit",
    "HookManager",
    "HookResult",
    "coerce_result",
    "compose_system",
    "run_critic",
    "run_user_hook",
    "split_ask_reply",
]
