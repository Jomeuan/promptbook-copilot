"""兼容入口：会话编排已拆分到 `session/` 包。

保留该模块是为了让旧导入路径
（`from promptbook_copilot.sessions import SessionManager` 等）保持不变。
新代码请直接使用 `promptbook_copilot.session`。
"""

from __future__ import annotations

from .session.manager import SessionManager
from .session.models import ConversationState, PreparedRun  # noqa: F401 - 兼容导出
from .session.storage import coerce_history as _coerce_history  # noqa: F401 - 旧测试/脚本引用
from .session.storage import flatten_error as _flatten_error  # noqa: F401 - 旧测试/脚本引用
from .session.transcript import render_transcript as _render_transcript  # noqa: F401 - 旧测试/脚本引用

__all__ = ["SessionManager"]
