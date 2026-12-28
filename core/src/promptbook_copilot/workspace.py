"""路径沙箱：所有工具的文件操作都必须经过这里。

规则：`realpath` 必须落在工作区根目录内，`..` 与符号链接都在解析后判断。
"""

from __future__ import annotations

import os


class PathEscapeError(ValueError):
    """试图越出工作区。"""


class Workspace:
    def __init__(self, root: str) -> None:
        self.root = os.path.realpath(root)

    def resolve(self, relative: str) -> str:
        if not relative or relative.strip() == "":
            raise PathEscapeError("路径为空")
        candidate = relative if os.path.isabs(relative) else os.path.join(self.root, relative)
        real = os.path.realpath(candidate)
        if real != self.root and not real.startswith(self.root + os.sep):
            raise PathEscapeError(f"路径越界：{relative}（解析为 {real}，工作区 {self.root}）")
        return real

    def relative(self, absolute: str) -> str:
        return os.path.relpath(absolute, self.root)
