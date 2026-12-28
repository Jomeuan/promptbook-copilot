import * as path from "node:path";
import * as vscode from "vscode";

import type { Attachment, WorkspaceContext } from "./protocol";

/**
 * 工作区上下文与附件解析（只有扩展能读到编辑器状态）。
 *
 * - 工作区上下文：打开的编辑器、当前选区（默认不注入工作区目录结构）；
 * - `#` 引用：`#path/to/file` 与 `#selection` 在发送前解析为附件；
 * - 粘贴图片 / 文件选择器由 webview / 扩展命令分别产出图片或文本附件。
 */

const WORKSPACE_FILE_EXCLUDE = "**/{node_modules,.git,.venv,dist,out,build,.agents/logs}/**";
const WORKSPACE_FILE_LIMIT = 2000;
const FILE_CACHE_MS = 15_000;
const TEXT_LIMIT = 20_000;
const SELECTION_LIMIT = 8000;
const IMAGE_EXT = new Set([".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"]);

interface FileCache {
  at: number;
  files: string[];
}

let fileCache: FileCache | undefined;

export function invalidateWorkspaceFiles(): void {
  fileCache = undefined;
}

/** 工作区文件列表（仅用于 `#` 补全，带短 TTL 缓存）。 */
export async function listWorkspaceFiles(force = false): Promise<string[]> {
  if (!force && fileCache && Date.now() - fileCache.at < FILE_CACHE_MS) {
    return fileCache.files;
  }
  const folder = vscode.workspace.workspaceFolders?.[0];
  if (!folder) {
    fileCache = { at: Date.now(), files: [] };
    return [];
  }
  const root = path.resolve(folder.uri.fsPath);
  let uris: vscode.Uri[] = [];
  try {
    uris = await vscode.workspace.findFiles("**/*", WORKSPACE_FILE_EXCLUDE, WORKSPACE_FILE_LIMIT);
  } catch {
    uris = [];
  }
  const files = uris
    .map((uri) => path.relative(root, uri.fsPath).replace(/\\/g, "/"))
    .filter((value) => value && !value.startsWith("..") && !path.isAbsolute(value))
    .sort();
  fileCache = { at: Date.now(), files };
  return files;
}

function toRelative(uri: vscode.Uri): string | undefined {
  const folder = vscode.workspace.workspaceFolders?.[0];
  if (!folder || uri.scheme !== "file") return undefined;
  const root = path.resolve(folder.uri.fsPath);
  const relative = path.relative(root, uri.fsPath).replace(/\\/g, "/");
  if (!relative || relative.startsWith("..") || path.isAbsolute(relative)) return undefined;
  return relative;
}

function currentSelection(): WorkspaceContext["selection"] | undefined {
  const editor = vscode.window.activeTextEditor;
  if (!editor || editor.selection.isEmpty) return undefined;
  const relative = toRelative(editor.document.uri);
  if (!relative) return undefined;
  const text = editor.document.getText(editor.selection);
  if (!text.trim()) return undefined;
  return {
    path: relative,
    startLine: editor.selection.start.line + 1,
    endLine: editor.selection.end.line + 1,
    text: text.length > SELECTION_LIMIT ? `${text.slice(0, SELECTION_LIMIT)}\n…（已截断）` : text,
    languageId: editor.document.languageId,
  };
}

/** 采集当前工作区上下文：默认只自动注入打开的编辑器（与当前选区）。 */
export async function buildWorkspaceContext(): Promise<WorkspaceContext> {
  const active = vscode.window.activeTextEditor;
  const activeKey = active?.document.uri.toString() ?? "";
  const openEditors: WorkspaceContext["openEditors"] = [];
  const seen = new Set<string>();
  for (const document of vscode.workspace.textDocuments) {
    if (document.uri.scheme !== "file") continue;
    const relative = toRelative(document.uri);
    if (!relative || seen.has(relative)) continue;
    seen.add(relative);
    openEditors.push({
      path: relative,
      languageId: document.languageId,
      dirty: document.isDirty,
      active: document.uri.toString() === activeKey,
    });
    if (openEditors.length >= 30) break;
  }
  const selection = currentSelection();
  return {
    openEditors,
    selection,
    activeFile: active ? toRelative(active.document.uri) : undefined,
  };
}

/** `#` 补全：文件路径 + `#selection`。 */
export async function suggestContext(
  query: string,
): Promise<Array<{ path: string; label: string }>> {
  const needle = query.trim().toLowerCase();
  const items: Array<{ path: string; label: string }> = [];
  if (!needle || "selection".startsWith(needle)) {
    items.push({ path: "selection", label: "selection（当前选区）" });
  }
  const files = await listWorkspaceFiles();
  for (const file of files) {
    if (needle && !file.toLowerCase().includes(needle)) continue;
    items.push({ path: file, label: file });
    if (items.length >= 20) break;
  }
  return items;
}

async function readText(uri: vscode.Uri): Promise<string> {
  // 优先读打开的文档，避免未保存修改（脏缓冲区）造成陈旧内容。
  const document = vscode.workspace.textDocuments.find(
    (item) => item.uri.toString() === uri.toString(),
  );
  if (document) return document.getText();
  const bytes = await vscode.workspace.fs.readFile(uri);
  return Buffer.from(bytes).toString("utf8");
}

function clipText(text: string): string {
  return text.length > TEXT_LIMIT ? `${text.slice(0, TEXT_LIMIT)}\n…（已截断）` : text;
}

const HASH_TOKEN = /(?:^|\s)#([^\s#]+)/g;

/** 把输入里的 `#path` / `#selection` 解析成附件（去重、只读文件）。 */
export async function resolveHashAttachments(text: string): Promise<Attachment[]> {
  const folder = vscode.workspace.workspaceFolders?.[0];
  if (!folder) return [];
  const root = path.resolve(folder.uri.fsPath);
  const tokens = [...text.matchAll(HASH_TOKEN)]
    .map((match) => (match[1] ?? "").trim())
    .filter(Boolean);
  if (tokens.length === 0) return [];

  const out: Attachment[] = [];
  const seen = new Set<string>();
  for (const token of tokens) {
    if (token === "selection") {
      const selection = currentSelection();
      if (!selection) continue;
      const key = `selection:${selection.path}:${selection.startLine}:${selection.endLine}`;
      if (seen.has(key)) continue;
      seen.add(key);
      out.push({
        kind: "selection",
        name: `${selection.path}:${selection.startLine}-${selection.endLine}`,
        path: selection.path,
        startLine: selection.startLine,
        endLine: selection.endLine,
        languageId: selection.languageId,
        content: selection.text,
      });
      continue;
    }
    const normalized = token.replace(/\\/g, "/").replace(/^\.\//, "");
    const target = path.resolve(root, normalized);
    if (target !== root && !target.startsWith(root + path.sep)) continue;
    const uri = vscode.Uri.file(target);
    let stat: vscode.FileStat;
    try {
      stat = await vscode.workspace.fs.stat(uri);
    } catch {
      continue;
    }
    if ((stat.type & vscode.FileType.File) === 0) continue;
    const key = `file:${normalized}`;
    if (seen.has(key)) continue;
    seen.add(key);
    try {
      out.push({
        kind: "file",
        name: normalized,
        path: normalized,
        content: clipText(await readText(uri)),
      });
    } catch {
      // 读不到就跳过，不阻塞发送
    }
  }
  return out;
}

/** 文件选择器：图片读成 data URL，文本文件直接带内容。 */
export async function pickAttachments(): Promise<Attachment[]> {
  const picked = await vscode.window.showOpenDialog({
    canSelectMany: true,
    openLabel: "附加到对话",
    title: "选择要附加的文件或图片",
  });
  if (!picked || picked.length === 0) return [];
  const out: Attachment[] = [];
  for (const uri of picked) {
    const name = path.basename(uri.fsPath);
    const ext = path.extname(name).toLowerCase();
    if (IMAGE_EXT.has(ext)) {
      try {
        const bytes = await vscode.workspace.fs.readFile(uri);
        const mime =
          ext === ".jpg" ? "image/jpeg" : ext === ".svg" ? "image/svg+xml" : `image/${ext.slice(1)}`;
        out.push({
          kind: "image",
          name,
          mimeType: mime,
          dataUrl: `data:${mime};base64,${Buffer.from(bytes).toString("base64")}`,
        });
      } catch {
        // 读取失败时忽略该文件
      }
      continue;
    }
    try {
      const content = clipText(await readText(uri));
      const relative = toRelative(uri) ?? uri.fsPath;
      out.push({ kind: "file", name, path: relative, content });
    } catch {
      // 读取失败时忽略该文件
    }
  }
  return out;
}
