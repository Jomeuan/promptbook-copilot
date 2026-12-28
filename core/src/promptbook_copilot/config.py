"""运行期配置：一律从环境变量读，由扩展在 spawn 时注入。

不落盘、不写进日志：API key 只存在于进程内存里。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _bool(name: str, default: bool = True) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _positive_int(name: str, default: int) -> int:
    """读正整数：<=0 或非法（非数字）时回落 default。"""
    value = _int(name, default)
    return value if value > 0 else default


# 模型最大上下文窗口的默认值（token）；换模型时用 PROMPTBOOK_COPILOT_CONTEXT_WINDOW_TOKENS 覆盖。
DEFAULT_CONTEXT_WINDOW_TOKENS = 128_000
# 压缩阈值默认在模型窗口的 70% 处触发（设计 §4.4：单 Step 上下文 = 模型窗口的 70%）。
DEFAULT_CONTEXT_RATIO = Decimal("0.70")


def _ratio_tokens(value: Decimal, window_tokens: int) -> int:
    """按比例精确换算 token 数（Decimal，四舍五入到整数）。"""
    return int((value * window_tokens).to_integral_value(rounding=ROUND_HALF_UP))


def _context_tokens(name: str, window_tokens: int) -> int:
    """读压缩阈值：0~1 的小数 = 占最大上下文窗口的比例；大于 1 的整数 = 绝对 token 数。

    其余（<=0、非整数且 >1、非数字、nan/inf）回落默认比例 DEFAULT_CONTEXT_RATIO。
    """
    fallback = _ratio_tokens(DEFAULT_CONTEXT_RATIO, window_tokens)
    raw = os.environ.get(name, "").strip()
    if not raw:
        return fallback
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        return fallback
    if not value.is_finite():
        return fallback
    if value <= 0:
        return fallback
    if value <= 1:
        return _ratio_tokens(value, window_tokens)
    if value == value.to_integral_value():
        return int(value)
    return fallback


def _optional_context_tokens(name: str, window_tokens: int) -> int:
    """读可选的压缩目标阈值：语义同 `_context_tokens`，未设置 / 非法 / <=0 回落 0（不启用）。

    0 表示压缩只压到触发阈值（`context_tokens`）即停，不额外多压。
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return 0
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        return 0
    if not value.is_finite() or value <= 0:
        return 0
    if value <= 1:
        return _ratio_tokens(value, window_tokens)
    if value == value.to_integral_value():
        return int(value)
    return 0


@dataclass(frozen=True)
class Config:
    api_key: str
    base_url: str
    model: str
    max_steps: int
    max_tool_calls: int
    temperature: float
    workspace: str
    tool_scope: str
    agent: str
    sessions_dir: str
    router_mode: str
    log_requests: bool = True
    # 单 Step / 上下文的硬边界。
    step_wallclock_s: int = 180
    # 模型最大上下文窗口（token）；压缩阈值默认取它的 70%。
    context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS
    # 可写绝对 token 数，也可写 0~1 的小数（按 context_window_tokens 的比例换算）。
    context_tokens: int = _ratio_tokens(
        DEFAULT_CONTEXT_RATIO, DEFAULT_CONTEXT_WINDOW_TOKENS
    )
    # 压缩目标阈值：触发压缩后一直折叠直到回落到它以下；0 = 不额外多压（同 context_tokens）。
    context_target_tokens: int = 0
    # 行程树（§行程树）：总开关 + 预算 / 根节点数量（turns 列表完整注入，无预算）。
    journey: bool = True
    journey_turns: int = 8
    journey_turn_tokens: int = 300
    journey_run_tokens: int = 400
    router_model: str = ""
    router_max_candidates: int = 200
    # critic（§9.4）：与 router / 命令审查同一种配置形式，留空一律回落主模型。
    critic_model: str = ""
    critic_base_url: str = ""
    critic_api_key_env: str = ""
    # 后台任务通知器（§13）：park 期间不消耗 Step，超时只结束本轮 Run 不杀任务。
    max_background_tasks: int = 8
    background_wallclock_s: int = 7200
    park_timeout_s: int = 1800
    # 思考模式（主模型）：none 表示关闭；其余取值开启，按厂商映射到 thinking / reasoning_effort。
    reasoning_effort: str = "none"

    @classmethod
    def from_env(cls) -> Config:
        legacy_rounds = _int("PROMPTBOOK_COPILOT_MAX_ROUNDS", 512)
        workspace = os.environ.get("PROMPTBOOK_COPILOT_WORKSPACE", os.getcwd())
        sessions_dir = os.environ.get("PROMPTBOOK_COPILOT_SESSIONS_DIR", "").strip()
        if not sessions_dir:
            sessions_dir = os.path.join(workspace, ".agents", "logs", "promptbook")
        context_window_tokens = _positive_int(
            "PROMPTBOOK_COPILOT_CONTEXT_WINDOW_TOKENS", DEFAULT_CONTEXT_WINDOW_TOKENS
        )
        return cls(
            api_key=os.environ.get("PROMPTBOOK_COPILOT_API_KEY", "").strip(),
            base_url=os.environ.get(
                "PROMPTBOOK_COPILOT_BASE_URL", "https://api.deepseek.com"
            ).rstrip("/"),
            model=os.environ.get("PROMPTBOOK_COPILOT_MODEL", "deepseek-chat"),
            max_steps=_int("PROMPTBOOK_COPILOT_MAX_STEPS", legacy_rounds),
            max_tool_calls=_int("PROMPTBOOK_COPILOT_MAX_TOOL_CALLS", 512),
            temperature=float(os.environ.get("PROMPTBOOK_COPILOT_TEMPERATURE", "0.2")),
            workspace=workspace,
            tool_scope=os.environ.get("PROMPTBOOK_COPILOT_TOOL_SCOPE", "standard")
            .strip()
            .lower(),
            agent=os.environ.get("PROMPTBOOK_COPILOT_AGENT", "default").strip()
            or "default",
            sessions_dir=sessions_dir,
            router_mode=os.environ.get("PROMPTBOOK_COPILOT_ROUTER", "off")
            .strip()
            .lower()
            or "off",
            log_requests=_bool("PROMPTBOOK_COPILOT_LOG_REQUESTS", True),
            step_wallclock_s=_int("PROMPTBOOK_COPILOT_STEP_WALLCLOCK_S", 180),
            context_window_tokens=context_window_tokens,
            context_tokens=_context_tokens(
                "PROMPTBOOK_COPILOT_CONTEXT_TOKENS", context_window_tokens
            ),
            context_target_tokens=_optional_context_tokens(
                "PROMPTBOOK_COPILOT_CONTEXT_TARGET_TOKENS", context_window_tokens
            ),
            journey=_bool("PROMPTBOOK_COPILOT_JOURNEY", True),
            journey_turns=_int("PROMPTBOOK_COPILOT_JOURNEY_TURNS", 8),
            journey_turn_tokens=_int("PROMPTBOOK_COPILOT_JOURNEY_TURN_TOKENS", 300),
            journey_run_tokens=_int("PROMPTBOOK_COPILOT_JOURNEY_RUN_TOKENS", 400),
            router_model=os.environ.get("PROMPTBOOK_COPILOT_ROUTER_MODEL", "").strip(),
            router_max_candidates=_int("PROMPTBOOK_COPILOT_ROUTER_MAX_CANDIDATES", 200),
            critic_model=os.environ.get("PROMPTBOOK_COPILOT_CRITIC_MODEL", "").strip(),
            critic_base_url=os.environ.get("PROMPTBOOK_COPILOT_CRITIC_BASE_URL", "")
            .strip()
            .rstrip("/"),
            critic_api_key_env=os.environ.get(
                "PROMPTBOOK_COPILOT_CRITIC_API_KEY_ENV", ""
            ).strip(),
            max_background_tasks=_int("PROMPTBOOK_COPILOT_MAX_BACKGROUND_TASKS", 8),
            background_wallclock_s=_int(
                "PROMPTBOOK_COPILOT_BACKGROUND_WALLCLOCK_S", 7200
            ),
            park_timeout_s=_int("PROMPTBOOK_COPILOT_PARK_TIMEOUT_S", 1800),
            reasoning_effort=(
                os.environ.get("PROMPTBOOK_COPILOT_REASONING_EFFORT", "none")
                .strip()
                .lower()
                or "none"
            ),
        )

    @property
    def has_key(self) -> bool:
        return bool(self.api_key)

    @property
    def max_rounds(self) -> int:
        """旧字段兼容：等价于 Step 上限。"""
        return self.max_steps
