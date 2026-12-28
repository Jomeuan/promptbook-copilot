"""文件相关工具：`read_file` / `write_file` / `delete_file`。

读侧在 Python 直接做（同机同盘），写侧必须走宿主（见 readme §2 的职责切分表）。
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from ..host import HostBridge
from ..workspace import PathEscapeError, Workspace
from .registry import ToolSpec, goal_field

MAX_LINES = 800
# 一次 read_file 最多并行读多少个文件：防止模型一口气塞几百个路径把上下文撑爆。
MAX_PATHS = 20
# 一次 write_file 最多写多少个文件（按合并后的目标文件计数）。
MAX_FILES = 20

# 每个文件项只允许这几个字段（严格按 schema，多余字段报错）。
# `create` / `edits` / `overwrite` 三选一，分别对应新建、局部修改、整文件覆写既有文件。
_WRITE_ITEM_KEYS = frozenset({"path", "create", "edits", "overwrite"})
_WRITE_OPS = ("create", "overwrite", "edits")


def _rel(path: str) -> str:
    return path.replace("\\", "/")


def _line_count(text: str) -> int:
    """行数口径与宿主回执一致（按换行符切分，结尾的换行算一行）。"""
    return text.count("\n") + 1


def _probe_existing(absolute: str) -> tuple[bool, int | None]:
    """整文件覆写前探测目标是否已存在；已存在时顺带给出原行数（读不出内容时为 None）。"""
    if not os.path.isfile(absolute):
        return False, None
    try:
        with open(absolute, encoding="utf-8", newline="") as handle:
            return True, _line_count(handle.read())
    except (OSError, UnicodeDecodeError):
        return True, None


def _write_receipt(payload: dict[str, Any]) -> str:
    """`write_file` 的回执是 JSON。

    模型与 agent 循环都得靠字段（`ok` / `action` / `lines`）判断结果，而不是从中文措辞里
    猜；「新建」与「覆写既有文件」的差别也只有结构化字段能说清楚。
    """
    return json.dumps(payload, ensure_ascii=False)


def _write_error(message: str) -> str:
    return _write_receipt({"ok": False, "error": message})


_READ_ITEM_KEYS = frozenset({"path", "start_line", "end_line"})


def _as_bool(raw: Any) -> bool:
    """把 `serial` 参数归一成布尔值。

    模型可能传 true/false，也可能传 "true"/"1" 这类字符串；缺省 / 无法识别按 False。
    """
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(raw, (int, float)):
        return bool(raw)
    return False


def _normalize_newlines(text: str) -> str:
    """匹配前统一成 LF：`read_file` 返回给模型的内容已去掉 `\\r`，CRLF 文件也必须能匹配。"""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _parse_edit(raw: Any, index: int) -> tuple[str, str, bool] | str:
    """解析单条 edit；失败时返回可直接回给模型的原因文本（调用方拼上文件路径）。

    字段名以 snake_case（`old_string` / `new_string` / `replace_all`）为主，
    同时兼容 VS Code / Cursor 习惯的 camelCase 写法，减少模型因命名差异反复试错。
    """
    if not isinstance(raw, dict):
        return f"第 {index} 处编辑必须是对象，形如 {{old_string, new_string, replace_all?}}"
    old = raw.get("old_string")
    if old is None:
        old = raw.get("oldString")
    new = raw.get("new_string")
    if new is None:
        new = raw.get("newString")
    replace_all = raw.get("replace_all")
    if replace_all is None:
        replace_all = raw.get("replaceAll")
    if not isinstance(old, str) or not old:
        return f"第 {index} 处编辑缺少非空的 old_string；新建文件请改用 content"
    if not isinstance(new, str):
        return f"第 {index} 处编辑缺少 new_string"
    return old, new, _as_bool(replace_all)


def _read_one(workspace: Workspace, path: str, start: int, requested_end: int | None) -> str:
    """读单个文件的一段，返回带行号的文本。同步实现，由 `read_file` 调度。"""
    try:
        absolute = workspace.resolve(path)
    except PathEscapeError as exc:
        return f"错误：{exc}"
    if not os.path.isfile(absolute):
        return f"错误：`{path}` 不是文件或不存在。"
    rel = _rel(workspace.relative(absolute))
    size = os.path.getsize(absolute)

    # 单次最多返回 MAX_LINES 行；同时流式数出文件总行数，便于告知模型还有多少未读。
    end_target = start + MAX_LINES - 1
    if requested_end is not None:
        end_target = min(end_target, requested_end)
    total = 0
    chunk: list[str] = []
    with open(absolute, encoding="utf-8", errors="replace") as handle:
        for lineno, raw in enumerate(handle, 1):
            total += 1
            if start <= lineno <= end_target:
                chunk.append(raw.rstrip("\r\n"))

    if total == 0:
        return f"`{rel}` 第 0 行 / 共 0 行（{size} bytes）：文件为空。"
    if start > total:
        return f"错误：start_line={start} 超过文件总行数 {total}。"

    shown_end = start + len(chunk) - 1
    body = "\n".join(f"{start + i:>5}| {line}" for i, line in enumerate(chunk))
    if start == 1 and shown_end >= total:
        header = f"`{rel}` 第 1-{total} 行 / 共 {total} 行（{size} bytes）："
    else:
        remaining = max(0, total - shown_end)
        if remaining > 0:
            tail = f"，剩余 {remaining} 行未读；续读请在 files 该项里传 start_line={shown_end + 1}"
        else:
            tail = "，已到文件末尾"
        header = f"`{rel}` 第 {start}-{shown_end} 行 / 共 {total} 行（{size} bytes）{tail}："
    return f"{header}\n```\n{body}\n```"


def file_tool_specs(workspace: Workspace, host: HostBridge) -> list[ToolSpec]:
    """构造 `read_file` / `write_file` / `delete_file` 三个 ToolSpec。"""

    async def read_file(args: dict) -> str:
        if "path" in args:
            return (
                '错误：read_file 已改用 files 数组，请传 files: '
                '[{"path": "a.py", "start_line": 900, "end_line": 1060}, '
                '{"path": "b.py"}]；每个文件项可单独指定 start_line / end_line。'
            )
        extra = sorted(set(args) - {"files", "serial", "goal"})
        if extra:
            return (
                f"错误：read_file 只接受 files / serial / goal 参数，收到了多余字段 {extra}；"
                "请严格按 schema 传参。"
            )
        raw_files = args.get("files")
        if not isinstance(raw_files, list) or not raw_files:
            return (
                '错误：files 不能为空，请传文件数组，每项形如 '
                '{"path": "a.py"} 或 {"path": "a.py", "start_line": 900, "end_line": 1060}。'
            )
        if len(raw_files) > MAX_PATHS:
            return f"错误：一次最多读 {MAX_PATHS} 个文件（收到 {len(raw_files)} 个），请分批调用。"

        items: list[tuple[str, int, int | None]] = []
        for index, raw in enumerate(raw_files, 1):
            if not isinstance(raw, dict):
                return (
                    f'错误：files 第 {index} 项必须是对象，形如 '
                    '{"path": "a.py", "start_line": 1, "end_line": 80}。'
                )
            unknown = sorted(set(raw) - _READ_ITEM_KEYS)
            if unknown:
                return (
                    f"错误：files 第 {index} 项出现未知字段 {unknown}；"
                    "每项只允许 path / start_line / end_line。"
                )
            path = raw.get("path")
            if not isinstance(path, str) or not path.strip():
                return f"错误：files 第 {index} 项缺少非空的 path。"
            try:
                start = max(1, int(raw.get("start_line") or 1))
                raw_end = raw.get("end_line")
                requested_end = int(raw_end) if raw_end not in (None, "") else None
            except (TypeError, ValueError):
                return f"错误：`{path}` 的 start_line / end_line 必须是整数。"
            if requested_end is not None and requested_end < start:
                return f"错误：`{path}` 的 end_line（{requested_end}）小于 start_line（{start}）。"
            items.append((path, start, requested_end))

        serial = _as_bool(args.get("serial"))
        if serial:
            # 串行读：按传入顺序逐个读，前一个读完再读下一个（结果顺序与并行一致）。
            results = [
                await asyncio.to_thread(_read_one, workspace, path, start, requested_end)
                for path, start, requested_end in items
            ]
        else:
            # 并行读：每个文件一次 `to_thread`，互不阻塞；结果按传入顺序拼接。
            results = await asyncio.gather(
                *(
                    asyncio.to_thread(_read_one, workspace, path, start, requested_end)
                    for path, start, requested_end in items
                )
            )
        if len(results) == 1:
            return results[0]
        blocks = [f"### [{index}] {text}" for index, text in enumerate(results, 1)]
        return "\n\n".join(blocks)

    async def write_file(args: dict) -> str:
        extra_args = sorted(set(args) - {"files", "goal"})
        if extra_args:
            return _write_error(
                f"write_file 只接受 files（以及说明原因的 goal）参数，收到了多余字段 {extra_args}；"
                "请严格按 schema 传参。"
            )
        raw_files = args.get("files")
        if not isinstance(raw_files, list) or not raw_files:
            return _write_error(
                'files 不能为空，请传文件数组，每项形如 '
                '{"path": "a.py", "edits": [...]}、{"path": "new.py", "create": "..."} '
                '或 {"path": "b.py", "overwrite": "..."}。'
            )
        if len(raw_files) > MAX_FILES:
            return _write_error(
                f"一次最多写 {MAX_FILES} 个文件（收到 {len(raw_files)} 个），请分批调用。"
            )

        # 先做结构校验，并按 realpath 合并同一文件：
        # 模型常把同一文件的「段 1 / 段 2」拆成多条，合并后只写一次、只出一次 diff。
        merged: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for index, raw in enumerate(raw_files, 1):
            if not isinstance(raw, dict):
                return _write_error(
                    f"files 第 {index} 项必须是对象，形如 "
                    "{path, create?, edits?, overwrite?}。"
                )
            extra = sorted(set(raw) - _WRITE_ITEM_KEYS)
            if extra:
                return _write_error(
                    f"files 第 {index} 项出现未知字段 {extra}；每项只允许 "
                    '{"path", "create", "edits", "overwrite"}。'
                )
            path = str(raw.get("path") or "").strip()
            if not path:
                return _write_error(f"files 第 {index} 项缺少 path。")
            try:
                absolute = workspace.resolve(path)
            except PathEscapeError as exc:
                return _write_error(str(exc))

            present = [op for op in _WRITE_OPS if raw.get(op) is not None]
            if len(present) > 1:
                return _write_error(
                    f"`{path}` 的 create / edits / overwrite 只能三选一："
                    "新建用 create，局部修改用 edits，整文件覆写既有文件用 overwrite。"
                )
            if not present:
                return _write_error(
                    f"`{path}` 缺少操作参数：新建用 create，局部修改用 edits，"
                    "整文件覆写既有文件用 overwrite。"
                )
            op = present[0]
            if op in ("create", "overwrite") and not isinstance(raw[op], str):
                return _write_error(f"`{path}` 的 {op} 必须是字符串（完整文件内容）。")

            entry = merged.get(absolute)
            if entry is None:
                entry = {"path": path, "kind": "", "whole": "", "edits": []}
                merged[absolute] = entry
                order.append(absolute)
            if entry["kind"] and entry["kind"] != op:
                return _write_error(
                    f"`{path}` 在同一批里同时用了 {entry['kind']} 与 {op}；同一文件只能选一种操作。"
                )
            if entry["kind"] == op and op != "edits":
                return _write_error(
                    f"`{path}` 在同一批里出现多次 {op}；每个文件每批最多写一次。"
                )

            if op != "edits":
                entry["kind"] = op
                entry["whole"] = raw[op]
                continue

            raw_edits = raw.get("edits")
            if not isinstance(raw_edits, list) or not raw_edits:
                return _write_error(
                    f"`{path}` 的 edits 必须是非空数组，每项形如 {{old_string, new_string, replace_all?}}。"
                )
            offset = len(entry["edits"])
            for edit_index, raw_edit in enumerate(raw_edits, 1):
                item = _parse_edit(raw_edit, offset + edit_index)
                if isinstance(item, str):
                    return _write_error(f"`{path}` {item}。")
                entry["edits"].append(item)
            entry["kind"] = "edits"

        def _prepare(absolute: str) -> tuple[dict[str, Any] | None, str | None]:
            """读取并在内存里算出最终内容；失败返回错误文本（此时不调用宿主）。"""
            entry = merged[absolute]
            path = entry["path"]
            exists = os.path.isfile(absolute)
            kind = entry["kind"]
            if kind == "create":
                # 新建就要求路径确实不存在：否则「新建」会静默变成一个文件的整文件覆写。
                if exists:
                    return None, (
                        f"`{path}` 已经存在，不能用 create 新建（那样会丢原内容）。"
                        "改某几处用 edits（局部替换）；确实要整文件重写请用 overwrite；"
                        "只是想新建一个文件，就换一个不存在的路径。"
                    )
                return (
                    {
                        "path": path,
                        "content": entry["whole"],
                        "edits_used": 0,
                        "noop": False,
                        "existed": False,
                        "previous_lines": None,
                    },
                    None,
                )
            if kind == "overwrite":
                if not exists:
                    return None, (
                        f"`{path}` 不存在，不能用 overwrite 覆写既有文件；新建文件请用 create。"
                    )
                existed, previous_lines = _probe_existing(absolute)
                return (
                    {
                        "path": path,
                        "content": entry["whole"],
                        "edits_used": 0,
                        "noop": False,
                        "existed": existed,
                        "previous_lines": previous_lines,
                    },
                    None,
                )
            if not exists:
                return None, (
                    f"`{path}` 不存在或不是文件；修改既有文件请用 edits，新建文件请用 create。"
                )
            try:
                # newline="" 保留原始换行符（默认的通用换行会把 CRLF 归一成 LF，写回时丢信息）。
                with open(absolute, encoding="utf-8", newline="") as handle:
                    original = handle.read()
            except UnicodeDecodeError:
                return None, f"`{path}` 不是 UTF-8 文本文件，无法按字符串编辑。"

            newline = "\r\n" if "\r\n" in original else "\n"
            working = _normalize_newlines(original)
            # 同一次调用里的多处编辑都针对「原文」独立匹配，不按顺序串联：
            # 后一处不能依赖前一处改出的结果，避免“改了又改”的隐式顺序把结果变不可预期。
            spans: list[tuple[int, int, str, int]] = []
            for index, (old, new, replace_all) in enumerate(entry["edits"], 1):
                needle = _normalize_newlines(old)
                replacement = _normalize_newlines(new)
                positions: list[int] = []
                cursor = 0
                while True:
                    found = working.find(needle, cursor)
                    if found < 0:
                        break
                    positions.append(found)
                    cursor = found + len(needle)
                count = len(positions)
                if count == 0:
                    return None, (
                        f"`{path}` 第 {index} 处编辑的 old_string 找不到（必须逐字符一致，"
                        "含缩进与空行；先用 read_file 核对原文；同次编辑不能依赖其他编辑的结果）。"
                    )
                if count > 1 and not replace_all:
                    return None, (
                        f"`{path}` 第 {index} 处编辑的 old_string 出现 {count} 次。"
                        "请补充上下文使其唯一，或设置 replace_all=true。"
                    )
                targets = positions if replace_all else positions[:1]
                for start in targets:
                    spans.append((start, start + len(needle), replacement, index))

            # 按位置排序后检查重叠：同一段原文被两条编辑同时命中时无法确定结果。
            spans.sort(key=lambda item: (item[0], item[1]))
            for previous, current in zip(spans, spans[1:]):
                if current[0] < previous[1]:
                    return None, (
                        f"`{path}` 第 {previous[3]} 与第 {current[3]} 处编辑的 old_string 范围重叠。"
                        "同一次调用的多处编辑按原文独立匹配，不能互相覆盖。"
                    )

            pieces: list[str] = []
            cursor = 0
            for start, end, replacement, _ in spans:
                pieces.append(working[cursor:start])
                pieces.append(replacement)
                cursor = end
            pieces.append(working[cursor:])
            working = "".join(pieces)

            if newline == "\r\n":
                working = working.replace("\n", "\r\n")
            return (
                {
                    "path": path,
                    "content": working,
                    "edits_used": len(entry["edits"]),
                    "noop": working == original,
                    "existed": True,
                    "previous_lines": _line_count(original),
                },
                None,
            )

        # 文件和文件之间互不依赖：读盘 + 应用 edits 并发做。
        prepared_results = await asyncio.gather(
            *(asyncio.to_thread(_prepare, absolute) for absolute in order)
        )
        errors = [error for _, error in prepared_results if error]
        if errors:
            # 预校验全有或全无：任何文件失败都不写入任何文件。
            if len(errors) == 1:
                return _write_error(errors[0])
            details = "\n".join("- " + error for error in errors)
            return _write_error(f"以下文件校验失败，本次未写入任何文件：\n{details}")
        prepared = [item for item, _ in prepared_results if item is not None]

        async def _write(item: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | Exception]:
            try:
                return item, await host.write_file(item["path"], item["content"])
            except Exception as exc:  # noqa: BLE001 - 单个文件失败要回给模型，不拖垮同批
                return item, exc

        # 不同文件并发写入宿主；宿主侧各自登记编辑会话 / diff。
        to_write = [item for item in prepared if not item["noop"]]
        write_results = await asyncio.gather(*(_write(item) for item in to_write))
        outcomes: dict[str, dict[str, Any] | Exception] = {
            item["path"]: outcome for item, outcome in write_results
        }

        files: list[dict[str, Any]] = []
        for item in prepared:
            path = item["path"]
            entry: dict[str, Any] = {"path": path}
            if item["noop"]:
                entry.update(
                    action="unchanged",
                    note="内容未变化（edits 没有产生任何修改）。",
                )
                files.append(entry)
                continue
            outcome = outcomes[path]
            if isinstance(outcome, Exception):
                entry.update(
                    action="failed",
                    error=f"写入失败（{type(outcome).__name__}: {outcome}）",
                )
                files.append(entry)
                continue
            if outcome.get("applied"):
                total = outcome.get("lines", 0)
                if item["edits_used"]:
                    entry.update(
                        action="edited",
                        lines=total,
                        edits=item["edits_used"],
                        undoable=True,
                        note="已落盘，用户可在变更卡片上 Undo 回滚。",
                    )
                elif item["existed"]:
                    entry.update(
                        action="overwritten",
                        lines=total,
                        previousLines=item.get("previous_lines"),
                        undoable=True,
                        warning=(
                            "该路径原本就存在，整文件覆写已丢弃原内容；"
                            "若这可能是误改，先核对差异，再用 git 或变更卡片的 Undo 恢复。"
                        ),
                    )
                else:
                    entry.update(
                        action="created",
                        lines=total,
                        undoable=True,
                        note="已落盘，用户可在变更卡片上 Undo 回滚。",
                    )
                files.append(entry)
                continue
            entry.update(
                action="failed",
                error=outcome.get("reason") or "宿主未应用修改",
            )
            files.append(entry)

        return _write_receipt(
            {
                "ok": all(item["action"] != "failed" for item in files),
                "files": files,
            }
        )

    async def delete_file(args: dict) -> str:
        path = str(args["path"])
        absolute = workspace.resolve(path)  # 越界在此抛出
        if not os.path.isfile(absolute):
            return f"错误：`{path}` 不是文件或不存在。"
        outcome = await host.delete_file(path)
        if outcome.get("deleted"):
            return f"已删除：`{path}`。"
        reason = outcome.get("reason") or "宿主未删除"
        return f"未删除：`{path}` —— {reason}。"

    read_file_spec = ToolSpec(
        name="read_file",
        description=(
            "读工作区文件一律用本工具；不要用 safe_run_command 的 `cat`/`head`/`tail`/`sed`/`awk`"
            " 读文件（会被 prefer-read-file hook 拦截，该次调用不执行）；"
            "`files` 数组可一次并行读多个文件（最多 20）。"
            "读取工作区内的文本文件，返回带行号的内容，并告知文件总行数 / 字节数；"
            "files 传文件数组，每个文件项可单独指定 start_line / end_line（省略则读整文件），"
            "未读完时会给出剩余行数与下一段的 start_line。"
            "多个文件一次传入即可并行读取，结果按传入顺序拼接；即使每个文件的读取区间不同，"
            "也请尽量放进同一次调用。"
            "需要按顺序逐个读（例如前一个文件的结果决定后一个怎么读）时传 serial=true。"
        ),
        schema={
            "type": "object",
            "properties": {
                "files": {
                    "type": "array",
                    "description": "要读取的文件数组，每项可单独指定 start_line / end_line",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "相对工作区根目录的文件路径",
                            },
                            "start_line": {
                                "type": "integer",
                                "description": "起始行，从 1 开始（省略则从第 1 行开始）",
                            },
                            "end_line": {
                                "type": "integer",
                                "description": "结束行（含，省略则读到文件末尾或单次行数上限）",
                            },
                        },
                        "required": ["path"],
                    },
                },
                "serial": {
                    "type": "boolean",
                    "description": "true 时按传入顺序逐个串行读（默认 false = 并行读）",
                },
                "goal": goal_field(),
            },
            "required": ["files", "goal"],
        },
        where="core",
        permission="auto",
        handler=read_file,
        tags=["read"],
        group="read",
    )

    write_file_spec = ToolSpec(
        name="write_file",
        description=(
            "批量写入/修改工作区文件。files 传多个文件，不同文件会并发写入。"
            "**每个文件项在 create / edits / overwrite 里三选一**："
            "`create` 新建文件（路径必须还不存在）；`edits` 局部修改既有文件（精确字符串替换，"
            "不必重写整个文件）；`overwrite` 整文件覆写既有文件（会丢弃原内容，路径必须已存在）。"
            "声明与实际磁盘状态不符会直接报错、整批不写入。"
            "同一文件可在 files 里出现多次，其 edits 会合为一次写入。"
            "每项只允许 path / create / edits / overwrite 四个字段，多余字段报错。"
            "回执是 JSON：`ok` 为总结果，`files[]` 逐项给出 "
            "`action`（created / overwritten / edited / unchanged / failed）、`lines`、"
            "覆写时的 `previousLines`，失败看 `error`。"
        ),
        schema={
            "type": "object",
            "properties": {
                "files": {
                    "type": "array",
                    "minItems": 1,
                    "description": (
                        "要写入的文件列表。不同 path 并发写入；同一 path 可拆成多条，"
                        "其 edits 合并后一次写入；但同一文件只能选 create / edits / overwrite 之一。"
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "相对工作区根目录的路径"},
                            "create": {
                                "type": "string",
                                "description": (
                                    "新建文件的完整内容。路径必须还不存在；已存在会被拒绝"
                                    "（要改它请用 edits，要整文件重写请用 overwrite）。"
                                    "没先确认目标是否已占用时不要猜。"
                                ),
                            },
                            "edits": {
                                "type": "array",
                                "description": (
                                    "对已有文件做精确字符串替换（路径必须已存在）。"
                                    "同一次调用的多处编辑都针对原文独立匹配，"
                                    "不能依赖其他编辑的结果，命中范围重叠会报错。每项必须先读到原文再给出 old_string；"
                                    "old_string 必须在文件中唯一（除非 replace_all=true），否则整批报错且不写入任何修改。"
                                ),
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "old_string": {
                                            "type": "string",
                                            "description": "要被替换的原文，必须与文件内容逐字符一致（含缩进与空行），带足上下文保证唯一。",
                                        },
                                        "new_string": {
                                            "type": "string",
                                            "description": "替换成的新内容；删除时就传空字符串。",
                                        },
                                        "replace_all": {
                                            "type": "boolean",
                                            "description": "true 时替换文件中所有匹配；默认 false（要求唯一匹配）。",
                                        },
                                    },
                                    "required": ["old_string", "new_string"],
                                },
                            },
                            "overwrite": {
                                "type": "string",
                                "description": (
                                    "整文件覆写既有文件的完整内容。路径必须已存在；"
                                    "原内容会被丢弃（回执带 previousLines 与警告），"
                                    "能用 edits 做局部修改时优先用 edits。"
                                ),
                            },
                        },
                        "required": ["path"],
                    },
                },
                "goal": goal_field(),
            },
            "required": ["files", "goal"],
        },
        where="host",
        permission="ask",
        handler=write_file,
        tags=["write"],
        group="edit",
    )

    delete_file_spec = ToolSpec(
        name="delete_file",
        description="删除工作区内的文件。删除会登记到编辑会话，用户可在编辑器里撤销。",
        schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对工作区根目录的路径"},
                "goal": goal_field(),
            },
            "required": ["path", "goal"],
        },
        where="host",
        permission="ask",
        handler=delete_file,
        tags=["write"],
        group="edit",
    )

    return [read_file_spec, write_file_spec, delete_file_spec]


__all__ = ["file_tool_specs", "MAX_FILES", "MAX_LINES", "MAX_PATHS"]
