"""内置工具包：按工具族分模块，`build_registry` 负责组装默认注册表。

- `file_tools.py`   —— `read_file` / `write_file` / `delete_file`
- `command_tools.py` —— `safe_run_command` / `run_in_background` / `task_status` / `task_log` / `task_cancel`
- `skill_tools.py`  —— `load_skill`
- `context_tools.py` —— `context_recall`
- `search_tools.py`  —— `search_files`（rg 精确搜索 + e5-small 语义搜索）
"""

from __future__ import annotations

from typing import Any, Callable

from ..conventions.skills import SkillSpec
from ..host import HostBridge
from ..tasks import Notifier
from ..workspace import Workspace
from .command_tools import command_tool_specs
from .context_tools import context_recall_spec
from .file_tools import file_tool_specs
from .registry import (
    POLICIES,
    Permission,
    ToolPolicy,
    ToolRegistry,
    ToolSpec,
    Where,
    policy_for,
)
from .search_tools import search_files_spec
from .skill_tools import skill_tool_spec


def build_registry(
    workspace: Workspace,
    host: HostBridge,
    policy: ToolPolicy | None = None,
    skills: dict[str, SkillSpec] | None = None,
    notifier_getter: Callable[[], Notifier | None] | None = None,
    conversation_getter: Callable[[], str] | None = None,
    log_dir_getter: Callable[[], str] | None = None,
    journey_getter: Callable[[], Any] | None = None,
    search_index: Any | None = None,
) -> ToolRegistry:
    """组装默认注册表：命令行工具 + 技能工具 + 文件工具 + 上下文找回 + 内容搜索。"""
    registry = ToolRegistry(policy)
    for spec in command_tool_specs(
        workspace,
        host,
        notifier_getter=notifier_getter,
        conversation_getter=conversation_getter,
        log_dir_getter=log_dir_getter,
    ):
        registry.register(spec)
    registry.register(skill_tool_spec(workspace, skills=skills))
    for spec in file_tool_specs(workspace, host):
        registry.register(spec)
    registry.register(context_recall_spec(journey_getter or (lambda: None)))
    registry.register(search_files_spec(search_index))
    return registry


__all__ = [
    "build_registry",
    "ToolRegistry",
    "ToolSpec",
    "ToolPolicy",
    "POLICIES",
    "policy_for",
    "Where",
    "Permission",
]
