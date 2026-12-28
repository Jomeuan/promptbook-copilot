"""工具注册表。

关键约束（readme §7）：内置工具与宿主工具走**同一条链路**，
模型侧只看到 `tools[]`，循环里不做分支。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal

from langchain_core.tools import BaseTool, StructuredTool

Where = Literal["core", "host"]
Permission = Literal["auto", "ask", "deny"]

ToolHandler = Callable[[dict[str, Any]], Awaitable[str]]

# 所有工具调用都必须带 `goal`：写清这次调用的原因与背景，便于审计与 pre-tool hook 判断。
GOAL_DESCRIPTION = (
    "说明这次调用的原因与背景（所有工具必填）：为什么现在要做、想解决什么、不做会怎样，"
    "不要只写「查看」「检查」这类空话。"
)


def goal_field() -> dict[str, str]:
    """所有工具 schema 共享的 `goal` 字段定义（每次返回新 dict，避免共享可变对象）。"""
    return {"type": "string", "description": GOAL_DESCRIPTION}


@dataclass
class ToolSpec:
    name: str
    description: str
    schema: dict[str, Any]
    where: Where
    permission: Permission
    handler: ToolHandler
    tags: list[str] = field(default_factory=list)
    group: str = ""
    timeout_s: float = 120.0

    def to_openai(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.schema,
            },
        }


@dataclass(frozen=True)
class ToolPolicy:
    """一个 agent 的工具权限范围。

    所有 agent 跑同一条循环，差异只体现在这里：策略决定哪些工具会出现在
    它的 `tools[]` 里。被策略挡掉的工具模型既看不见，也无法调用。
    """

    name: str = "standard"
    allow_tags: frozenset[str] | None = None  # None 表示不限标签
    deny_tags: frozenset[str] = frozenset()

    def allows(self, spec: ToolSpec) -> bool:
        if spec.permission == "deny":
            return False
        tags = set(spec.tags)
        if self.allow_tags is not None and not (tags & self.allow_tags):
            return False
        if tags & self.deny_tags:
            return False
        return True


POLICIES: dict[str, ToolPolicy] = {
    "readonly": ToolPolicy(name="readonly", allow_tags=frozenset({"read"})),
    "standard": ToolPolicy(name="standard"),
}


def policy_for(name: str) -> ToolPolicy:
    """按名字取策略；未知名字回落到 standard，避免配置笔误把 agent 直接锁死。"""
    return POLICIES.get(name, POLICIES["standard"])


class ToolRegistry:
    def __init__(self, policy: ToolPolicy | None = None, allowed: set[str] | None = None) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self._policy = policy or POLICIES["standard"]
        self._allowed = allowed

    @property
    def policy(self) -> ToolPolicy:
        return self._policy

    @property
    def allowed(self) -> set[str] | None:
        return self._allowed

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"工具重名：{spec.name}")
        self._tools[spec.name] = spec

    def replace_prefix(self, prefix: str, specs: list[ToolSpec]) -> None:
        """整组换掉以 `prefix` 开头的工具（MCP 刷新用：`mcp__` 前缀）。"""
        for name in [name for name in self._tools if name.startswith(prefix)]:
            del self._tools[name]
        for spec in specs:
            self.register(spec)

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def allows(self, spec: ToolSpec) -> bool:
        if self._allowed is not None and spec.name not in self._allowed:
            return False
        return self._policy.allows(spec)

    def all(self) -> list[ToolSpec]:
        """当前策略下可用的工具。"""
        return [spec for spec in self._tools.values() if self.allows(spec)]

    def names(self) -> list[str]:
        return [spec.name for spec in self.all()]

    def restrict(self, names: list[str] | set[str]) -> "ToolRegistry":
        """按 agent allowlist 收窄可见工具；执行侧同样受收窄限制。"""
        view = ToolRegistry(self._policy, set(names))
        view._tools = dict(self._tools)
        return view

    def to_openai(self) -> list[dict[str, Any]]:
        """发给模型的工具声明。策略外的工具根本不给模型看。"""
        return [spec.to_openai() for spec in self.all()]

    def to_langchain(self) -> list[BaseTool]:
        """转成 LangChain 工具，供 `bind_tools` 使用。

        执行仍走 `invoke`（权限 / 超时 / 错误回传都在那里），这里的 handler
        只用于满足 schema 转换，不会被 LangChain 直接调度。
        """
        tools: list[BaseTool] = []
        for spec in self.all():
            handler = spec.handler

            async def _run(_handler: ToolHandler = handler, **kwargs: Any) -> str:
                return await _handler(dict(kwargs))

            tools.append(
                StructuredTool(
                    name=spec.name,
                    description=spec.description,
                    args_schema=spec.schema,
                    coroutine=_run,
                )
            )
        return tools

    async def invoke(self, name: str, arguments: dict[str, Any]) -> str:
        spec = self._tools.get(name)
        if spec is None:
            available = ", ".join(item.name for item in self.all())
            return f"错误：不存在名为 `{name}` 的工具。可用工具：{available}"
        if not self.allows(spec):
            return f"错误：工具 `{name}` 不在当前权限范围（{self._policy.name}）内。"
        try:
            return await asyncio.wait_for(spec.handler(arguments), timeout=spec.timeout_s)
        except asyncio.TimeoutError:
            return f"错误：工具 `{name}` 执行超时（{int(spec.timeout_s)}s）。"
        except Exception as exc:  # noqa: BLE001 - 失败信息要回传给模型让它自己修
            return f"错误：工具 `{name}` 执行失败：{type(exc).__name__}: {exc}"
