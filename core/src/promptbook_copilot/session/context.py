"""工作区上下文 / 附件渲染与 working set 解析。"""

from __future__ import annotations

import os
import re
from typing import Any

from ..workspace import Workspace
from .storage import clip_text

AT_FILE = re.compile(r"(?:^|\s)@([\w./\\-]+)")
HASH_FILE = re.compile(r"(?:^|\s)#([\w./\\-]+)")


def normalize_attachments(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip().lower()
        if kind in {"file", "selection", "image"}:
            out.append(item)
    return out


def render_workspace_context(raw: Any) -> str:
    """把扩展传来的工作区上下文渲染成模型可读的一段文本（有界）：打开的编辑器与当前选区。"""
    if not isinstance(raw, dict):
        return ""
    lines: list[str] = []
    open_editors = raw.get("openEditors")
    if isinstance(open_editors, list) and open_editors:
        entries: list[str] = []
        for item in open_editors[:30]:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "").strip()
            if not path:
                continue
            flags = []
            if item.get("active"):
                flags.append("当前")
            if item.get("dirty"):
                flags.append("未保存")
            suffix = f"（{'，'.join(flags)}）" if flags else ""
            entries.append(f"- `{path}`{suffix}")
        if entries:
            lines.append("### 打开的编辑器")
            lines.extend(entries)
    selection = raw.get("selection")
    if isinstance(selection, dict):
        path = str(selection.get("path") or "").strip()
        text = str(selection.get("text") or "")
        if path and text.strip():
            start = selection.get("startLine")
            end = selection.get("endLine")
            span = f" L{start}-{end}" if start is not None and end is not None else ""
            language = str(selection.get("languageId") or "text")
            lines.append(f"### 当前选区：`{path}`{span}")
            lines.append(f"```{language}")
            lines.append(clip_text(text, 4000))
            lines.append("```")
    if not lines:
        return ""
    return "[workspace-context]\n" + "\n".join(lines)


def build_context_sections(
    workspace: Workspace, params: dict[str, Any]
) -> tuple[str, list[dict[str, str]]]:
    """把 workspaceContext 与 attachments 渲染成上下文文本 + 图片列表。"""
    sections: list[str] = []
    workspace_text = render_workspace_context(params.get("workspaceContext"))
    if workspace_text:
        sections.append(workspace_text)
    attachment_blocks: list[str] = []
    images: list[dict[str, str]] = []
    for item in normalize_attachments(params.get("attachments")):
        kind = str(item.get("kind") or "")
        if kind == "image":
            data_url = str(item.get("dataUrl") or "")
            if data_url.startswith("data:image/"):
                images.append(
                    {
                        "name": str(item.get("name") or "image"),
                        "mimeType": str(item.get("mimeType") or ""),
                        "dataUrl": data_url,
                    }
                )
            continue
        path = str(item.get("path") or "").strip()
        content = str(item.get("content") or "")
        if not content and path:
            try:
                absolute = workspace.resolve(path)
                if os.path.isfile(absolute):
                    with open(absolute, encoding="utf-8", errors="replace") as handle:
                        content = handle.read(200_000)
            except Exception:  # noqa: BLE001 - 读不到附件由下面统一跳过
                content = ""
        if not content.strip():
            continue
        name = str(item.get("name") or path or kind)
        span = ""
        if item.get("startLine") is not None and item.get("endLine") is not None:
            span = f" L{item.get('startLine')}-{item.get('endLine')}"
        language = str(item.get("languageId") or "")
        label = "当前选区" if kind == "selection" else "附件"
        attachment_blocks.append(f"### [{label}] `{name}`{span}")
        if path and path != name:
            attachment_blocks.append(f"路径：`{path}`")
        attachment_blocks.append("```" + language)
        attachment_blocks.append(clip_text(content, 12000))
        attachment_blocks.append("```")
    if attachment_blocks:
        sections.append("[attachment]\n" + "\n".join(attachment_blocks))
    return "\n\n".join(sections), images


def working_set(params: dict[str, Any]) -> list[str]:
    """收集本轮工作集：扩展传入 + 工作区上下文 + 附件 + prompt 里的 @/# 引用。"""
    raw = params.get("workingSet") or []
    paths: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and item.strip():
                paths.append(item.replace("\\", "/"))
    workspace_context = params.get("workspaceContext")
    if isinstance(workspace_context, dict):
        for item in workspace_context.get("openEditors") or []:
            if isinstance(item, dict) and item.get("path"):
                paths.append(str(item["path"]).replace("\\", "/"))
        selection = workspace_context.get("selection")
        if isinstance(selection, dict) and selection.get("path"):
            paths.append(str(selection["path"]).replace("\\", "/"))
    for item in normalize_attachments(params.get("attachments")):
        path = str(item.get("path") or "").strip()
        if path and path != "selection":
            paths.append(path.replace("\\", "/"))
    prompt = str(params.get("prompt") or "")
    for pattern in (AT_FILE, HASH_FILE):
        for match in pattern.finditer(prompt):
            path = match.group(1).strip().strip("`'\"")
            if path and path != "selection":
                paths.append(path.replace("\\", "/"))
    # 稳定去重，保留顺序
    seen: set[str] = set()
    out: list[str] = []
    for path in paths:
        if path not in seen:
            seen.add(path)
            out.append(path)
    return out


__all__ = [
    "AT_FILE",
    "HASH_FILE",
    "build_context_sections",
    "normalize_attachments",
    "render_workspace_context",
    "working_set",
]
