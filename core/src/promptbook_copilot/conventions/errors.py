"""约定文件错误：必须带文件与行号，方便 `agent.validate` 直接定位。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ConventionError(ValueError):
    message: str
    path: str = ""
    line: int = 0

    def __str__(self) -> str:
        if self.path and self.line:
            return f"{self.path}:{self.line}: {self.message}"
        if self.path:
            return f"{self.path}: {self.message}"
        return self.message

    def to_dict(self) -> dict[str, Any]:
        return {"message": self.message, "path": self.path, "line": self.line, "text": str(self)}


def require(condition: bool, message: str, *, path: str = "", line: int = 0) -> None:
    if not condition:
        raise ConventionError(message, path=path, line=line)


__all__ = ["ConventionError", "require"]
