"""Promptbook Copilot agent 内核。

设计约束（见 readme.md）：
- 内核必须能脱离 VS Code 独立运行（`python -m promptbook_copilot`），以便调试与跑评测。
- stdout 只走协议帧（NDJSON），所有日志/调试输出一律走 stderr。
"""

__version__ = "0.0.1"

PROTOCOL_VERSION = 1
