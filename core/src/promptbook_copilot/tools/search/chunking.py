"""边界感知的 chunk 切分：结构边界 → token 预算 → 递归再切。

预算依据（readme / e5-small 召回实测）：

- e5-small 的窗口 512 token；扣掉 ``passage: `` 前缀与 special token 占 5 → 507 可用；
- 目标预算 480（留 ~5% 余量）；
- 相邻小块贪心装包，再补 10–15% overlap（60 token）保留边界上下文。

只依赖标准库；装了 ``tokenizers`` 且本地有 e5 模型缓存时用真 tokenizer 计数，
否则退回 ``estimate_tokens`` 的字符粗估。
"""

from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass

from ...prompts.layers import estimate_tokens

E5_MODEL = "intfloat/multilingual-e5-small"
E5_MAX_TOKENS = 512
# "passage: " 前缀（~4 token）+ 两个 special token → 占 5 token。
E5_PROMPT_OVERHEAD_TOKENS = 5
E5_AVAILABLE_TOKENS = E5_MAX_TOKENS - E5_PROMPT_OVERHEAD_TOKENS  # 507
TOKEN_BUDGET = 480
# TOKEN_BUDGET 的 12.5%，落在 readme 要求的 10–15% 区间。
OVERLAP_TOKENS = 60

MD_EXTENSIONS = frozenset({".md", ".markdown", ".mdx"})
CODE_EXTENSIONS = frozenset(
    {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".css", ".sh", ".ps1"}
)
INDEX_EXTENSIONS = MD_EXTENSIONS | CODE_EXTENSIONS


@dataclass(frozen=True)
class Chunk:
    """一个切块：1-based 闭区间行号 + 正文。"""

    start_line: int
    end_line: int
    text: str


def is_markdown(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in MD_EXTENSIONS


# ---------------------------------------------------------------- token 计数

_tokenizer: object | None = None
_tokenizer_checked = False


def _load_tokenizer() -> object | None:
    """找 e5 的 tokenizer.json（fastembed 缓存里）；找不到退回字符粗估。"""
    global _tokenizer, _tokenizer_checked
    if _tokenizer_checked:
        return _tokenizer
    _tokenizer_checked = True
    try:
        from tokenizers import Tokenizer  # type: ignore[import-not-found]

        roots = [
            os.environ.get("FASTEMBED_CACHE_PATH", ""),
            os.path.expanduser("~/.cache/fastembed"),
        ]
        for root in roots:
            if not root:
                continue
            pattern = os.path.join(
                root, "models--*multilingual-e5-small", "snapshots", "*", "tokenizer.json"
            )
            found = sorted(glob.glob(pattern))
            if found:
                _tokenizer = Tokenizer.from_file(found[0])
                break
    except Exception:  # noqa: BLE001 - tokenizer 只是精度优化
        _tokenizer = None
    return _tokenizer


def count_tokens(text: str) -> int:
    """token 数：优先 e5 真 tokenizer（跨语言更准），不可用时退回字符粗估。"""
    tokenizer = _load_tokenizer()
    if tokenizer is not None:
        try:
            return len(tokenizer.encode(text, add_special_tokens=False).ids)
        except Exception:  # noqa: BLE001 - 计数出错就退回字符粗估
            tokenizer = None
    return estimate_tokens(text)


# ---------------------------------------------------------------- 结构边界

_FENCE_RE = re.compile(r"^\s*(?:```+|~~~+)")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s")
_DEF_CLASS_RE = re.compile(r"^\s*(?:async\s+)?(?:def|class)\b")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;])")


@dataclass(frozen=True)
class _Unit:
    start_line: int
    end_line: int
    text: str


def _unit(lines: list[str], start: int, end: int) -> _Unit:
    return _Unit(start + 1, end, "\n".join(lines[start:end]).strip("\n"))


def _markdown_units(lines: list[str]) -> list[_Unit]:
    """markdown：标题 / 段落 / 围栏代码块各成一块。"""
    units: list[_Unit] = []
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        fence = _FENCE_RE.match(line)
        if fence:
            marker = fence.group(0).strip()[0]
            j = i + 1
            while j < n and not lines[j].lstrip().startswith(marker * 3):
                j += 1
            if j < n:
                j += 1
            units.append(_unit(lines, i, j))
            i = j
            continue
        if _HEADING_RE.match(line):
            units.append(_unit(lines, i, i + 1))
            i += 1
            continue
        j = i
        while (
            j < n
            and lines[j].strip()
            and not _HEADING_RE.match(lines[j])
            and not _FENCE_RE.match(lines[j])
        ):
            j += 1
        units.append(_unit(lines, i, j))
        i = j
    return units


def _code_units(lines: list[str]) -> list[_Unit]:
    """代码：空行块；块内再按 ``def`` / ``class``（含装饰器）切。"""
    units: list[_Unit] = []
    i, n = 0, len(lines)
    while i < n:
        if not lines[i].strip():
            i += 1
            continue
        j = i
        while j < n and lines[j].strip():
            j += 1
        starts = [i]
        for k in range(i + 1, j):
            if _DEF_CLASS_RE.match(lines[k]):
                b = k
                while b - 1 >= starts[-1] and lines[b - 1].lstrip().startswith("@"):
                    b -= 1
                if b > starts[-1]:
                    starts.append(b)
        for idx, s in enumerate(starts):
            e = starts[idx + 1] if idx + 1 < len(starts) else j
            units.append(_unit(lines, s, e))
        i = j
    return units


# ---------------------------------------------------------------- 递归再切


def _hard_split(text: str) -> list[str]:
    """字符窗口硬切，保证每段 ≤ TOKEN_BUDGET。"""
    out: list[str] = []
    cur = ""
    for ch in text:
        if cur and count_tokens(cur + ch) > TOKEN_BUDGET:
            out.append(cur)
            cur = ch
        else:
            cur += ch
    if cur:
        out.append(cur)
    return out or [text]


def _merge_pieces(pieces: list[str]) -> list[str]:
    out: list[str] = []
    cur = ""
    for piece in pieces:
        if cur and count_tokens(cur + piece) > TOKEN_BUDGET:
            out.append(cur)
            cur = piece
        else:
            cur += piece
    if cur:
        out.append(cur)
    final: list[str] = []
    for piece in out:
        if count_tokens(piece) > TOKEN_BUDGET:
            final.extend(_hard_split(piece))
        else:
            final.append(piece)
    return final


def _split_oversized(unit: _Unit, markdown: bool) -> list[_Unit]:
    """单块仍超预算 → 散文按句子、代码按行递归再切。"""
    if count_tokens(unit.text) <= TOKEN_BUDGET:
        return [unit]
    if markdown:
        pieces = [p for p in _SENTENCE_SPLIT_RE.split(unit.text) if p.strip()]
        if len(pieces) > 1:
            return [
                _Unit(unit.start_line, unit.end_line, p) for p in _merge_pieces(pieces)
            ]
    if "\n" in unit.text:
        out: list[_Unit] = []
        for offset, line in enumerate(unit.text.split("\n")):
            line_no = min(unit.start_line + offset, unit.end_line)
            out.extend(_split_oversized(_Unit(line_no, line_no, line), markdown))
        return out
    return [_Unit(unit.start_line, unit.end_line, p) for p in _hard_split(unit.text)]


# ---------------------------------------------------------------- 贪心装包


def _pack(units: list[_Unit]) -> list[Chunk]:
    chunks: list[Chunk] = []
    cur: list[_Unit] = []
    for unit in units:
        if cur and count_tokens("\n".join([u.text for u in cur] + [unit.text])) > TOKEN_BUDGET:
            chunks.append(_make_chunk(cur))
            cur = []
        cur.append(unit)
    if cur:
        chunks.append(_make_chunk(cur))
    return chunks


def _make_chunk(units: list[_Unit]) -> Chunk:
    return Chunk(
        start_line=min(u.start_line for u in units),
        end_line=max(u.end_line for u in units),
        text="\n".join(u.text for u in units),
    )


def _tail_lines(text: str, budget: int) -> list[str]:
    tail: list[str] = []
    for line in reversed(text.splitlines()):
        candidate = "\n".join([line] + tail)
        if count_tokens(candidate) > budget:
            break
        tail.insert(0, line)
    return tail


def _add_overlap(chunks: list[Chunk], overlap: int) -> list[Chunk]:
    """相邻 chunk 之间补上一段上一块的尾巴（最多 overlap token）。"""
    out: list[Chunk] = [chunks[0]]
    for index in range(1, len(chunks)):
        prev, cur = chunks[index - 1], chunks[index]
        room = TOKEN_BUDGET - count_tokens(cur.text)
        tail = _tail_lines(prev.text, min(overlap, max(room, 0)))
        if not tail:
            out.append(cur)
            continue
        out.append(
            Chunk(
                start_line=max(1, cur.start_line - len(tail)),
                end_line=cur.end_line,
                text="\n".join(tail) + "\n" + cur.text,
            )
        )
    return out


def chunk_text(
    text: str, path: str = "", *, overlap: int = OVERLAP_TOKENS
) -> list[Chunk]:
    """把一份文件文本切成 ≤ TOKEN_BUDGET 的 chunk（带行号）。"""
    lines = text.splitlines()
    if not lines:
        return []
    markdown = is_markdown(path)
    units = _markdown_units(lines) if markdown else _code_units(lines)
    fitted: list[_Unit] = []
    for unit in units:
        fitted.extend(_split_oversized(unit, markdown))
    chunks = _pack(fitted)
    if overlap > 0 and len(chunks) > 1:
        chunks = _add_overlap(chunks, overlap)
    return chunks


__all__ = [
    "E5_AVAILABLE_TOKENS",
    "E5_MAX_TOKENS",
    "E5_MODEL",
    "INDEX_EXTENSIONS",
    "OVERLAP_TOKENS",
    "TOKEN_BUDGET",
    "Chunk",
    "chunk_text",
    "count_tokens",
    "is_markdown",
]
