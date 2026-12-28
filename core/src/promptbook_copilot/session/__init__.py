"""会话编排包。

按职责拆分：

- `models`     —— 会话状态与运行装配的数据模型
- `storage`    —— 会话日志读写、摘要、load / resume 视图
- `context`    —— 工作区上下文 / 附件渲染与 working set
- `transcript` —— transcript.md 渲染
- `assembly`   —— 约定加载、变量探测、PromptPlan 编译、技能路由
- `runner`     —— 单次 Run 的执行器（循环 / hook / 行程树 / 模型客户端）
- `management` —— 会话目录操作（路径 / transcript / 列表 / 重命名 / 删除 / 加载）
- `manager`    —— SessionManager 编排与 RPC 入口
"""

from .manager import SessionManager

__all__ = ["SessionManager"]
