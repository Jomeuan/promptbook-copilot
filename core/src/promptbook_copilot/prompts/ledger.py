"""粘性注入记账：同一 key 只注入一次，文件变化时允许新版本。"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class LedgerEntry:
    key: str
    digest: str
    seq: int
    reason: str


@dataclass
class ContextLedger:
    entries: dict[str, LedgerEntry] = field(default_factory=dict)
    seq: int = 0

    def has(self, key: str, digest: str) -> bool:
        entry = self.entries.get(key)
        return entry is not None and entry.digest == digest

    def mark(self, key: str, digest: str, reason: str) -> LedgerEntry:
        self.seq += 1
        entry = LedgerEntry(key=key, digest=digest, seq=self.seq, reason=reason)
        self.entries[key] = entry
        return entry

    def clear(self) -> None:
        self.entries.clear()
        self.seq = 0

    def copy(self) -> "ContextLedger":
        return ContextLedger(entries=dict(self.entries), seq=self.seq)

    def snapshot(self) -> list[dict[str, object]]:
        return [
            {"key": item.key, "digest": item.digest, "seq": item.seq, "reason": item.reason}
            for item in self.entries.values()
        ]


__all__ = ["ContextLedger", "LedgerEntry"]
