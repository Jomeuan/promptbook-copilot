import { spawn } from "node:child_process";
import { createWriteStream } from "node:fs";
import { promises as fsp } from "node:fs";
import { randomBytes } from "node:crypto";
import * as path from "node:path";
import * as vscode from "vscode";

import type { FileChange, FileChangeKind, FileChangeStatus, TerminalRunState } from "../chat/protocol";
import { createOutputDecoder } from "./outputEncoding";
import type { RpcPeer } from "./peer";

interface Proposal {
  changeId: string;
  batchId: string;
  uri: vscode.Uri;
  relPath: string;
  /** 本批次首次写入前的快照（新建为 ""，删除为原文）；用于撤销与差异左侧。 */
  original: string;
  /** 最新内容（删除为 ""）；用于差异右侧与撤销前冲突校验。 */
  content: string;
  isNew: boolean;
  deleted: boolean;
  status: FileChangeStatus;
}

interface ChangeBatch {
  batchId: string;
  conversationId: string;
  state: "pending" | "kept" | "undone";
  /** relPath → changeId：同一批次里同一文件只占一行（累计差异）。 */
  rows: Map<string, string>;
}

const ORIGINAL_SCHEME = "promptbook-copilot-original";
const PROPOSAL_SCHEME = "promptbook-copilot-proposal";

/**
 * 变更卡片回调：由 ChatController 实现。
 *
 * 对齐 GitHub Copilot Chat：写入**先落盘**并保存，对话里随即出现
 * 「N files changed」卡片供事后审阅。Keep 只清除待审阅状态，
 * Undo 才把文件回滚到本批次写入前的快照。
 */
export interface ChangeUi {
  /** 写入已落盘：新增 / 更新该批次的变更卡片。`conversationId` 用于路由到对应会话。 */
  publishChanges(batchId: string, changes: FileChange[], conversationId?: string): void;
}

/**
 * 会话终端运行状态回调：由 ChatController 实现。
 *
 * 顶部「会话终端」条不靠弹 VS Code 终端来告知，而由宿主在 `runInTerminal`
 * 的生命周期里上报（开始 / 输出更新 / 结束；结束后保留结束态）。
 */
export interface TerminalUi {
  /** 会话终端的前台命令状态；`null` 表示该会话终端已空闲。 */
  publishTerminalRun(run: TerminalRunState | null, conversationId?: string): void;
}

export type HostUi = ChangeUi & TerminalUi;

/** 模块级共享：内核重启时只换 peer，文档内容提供器只注册一次。 */
const proposals = new Map<string, Proposal>();
const batches = new Map<string, ChangeBatch>();
/**
 * 每个会话当前正在累计写入的批次（conversationId → batchId）。
 *
 * 对齐 GitHub Copilot Chat：变更持续累计（跨轮次）到用户点 Keep / Undo 为止，
 * 也就是「Keep / Undo 作用于上次操作之后的所有修改」；并发会话之间互不干扰。
 */
const activeBatchIds = new Map<string, string>();
let providersRegistered = false;

function newChangeId(): string {
  return `${Date.now()}-${randomBytes(4).toString("hex")}`;
}

function toLines(text: string): string[] {
  if (text === "") return [];
  const lines = text.split("\n");
  if (lines[lines.length - 1] === "") lines.pop();
  return lines;
}

/**
 * 估算前后快照的增删行数（不是 git diff，只是卡片上的 +X -Y）。
 *
 * 先裁掉公共前后缀，再对中间段做 LCS；超大段（> 4M 格）退化为整段增删，
 * 避免在巨大文件上卡死扩展主机。
 */
function diffStats(before: string, after: string): { added: number; removed: number } {
  const a = toLines(before);
  const b = toLines(after);
  let start = 0;
  while (start < a.length && start < b.length && a[start] === b[start]) start += 1;
  let endA = a.length;
  let endB = b.length;
  while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) {
    endA -= 1;
    endB -= 1;
  }
  const n = endA - start;
  const m = endB - start;
  if (n === 0 && m === 0) return { added: 0, removed: 0 };
  if (n === 0) return { added: m, removed: 0 };
  if (m === 0) return { added: 0, removed: n };
  if (n * m > 4_000_000) return { added: m, removed: n };

  let prev = new Uint32Array(m + 1);
  let cur = new Uint32Array(m + 1);
  for (let i = 1; i <= n; i += 1) {
    const ai = a[start + i - 1];
    for (let j = 1; j <= m; j += 1) {
      if (ai === b[start + j - 1]) {
        cur[j] = (prev[j - 1] ?? 0) + 1;
      } else {
        cur[j] = Math.max(prev[j] ?? 0, cur[j - 1] ?? 0);
      }
    }
    [prev, cur] = [cur, prev];
    cur.fill(0);
  }
  const lcs = prev[m] ?? 0;
  return { added: m - lcs, removed: n - lcs };
}

/** 构建某条变更的左右快照 URI（用于按需打开 `vscode.diff`）。 */
function changeDiffUris(changeId: string): { original: vscode.Uri; proposed: vscode.Uri } | undefined {
  const proposal = proposals.get(changeId);
  if (!proposal) return undefined;
  const query = `k=${encodeURIComponent(changeId)}`;
  return {
    original: vscode.Uri.from({ scheme: ORIGINAL_SCHEME, path: proposal.uri.path, query }),
    proposed: vscode.Uri.from({ scheme: PROPOSAL_SCHEME, path: proposal.uri.path, query }),
  };
}

/** Webview 里点击文件名 / 差异按钮时按需打开对比页（不自动弹，不阻塞流程）。 */
export async function openChangeDiff(changeId: string): Promise<void> {
  const proposal = proposals.get(changeId);
  const uris = changeDiffUris(changeId);
  if (!proposal || !uris) return;
  const label = proposal.deleted ? "（删除）" : proposal.isNew ? "（新建）" : "";
  const title = `Promptbook Copilot: ${proposal.relPath}${label}`;
  await vscode.commands.executeCommand("vscode.diff", uris.original, uris.proposed, title, {
    preview: true,
  });
}

function ensurePendingBatch(conversationId = ""): ChangeBatch {
  const currentId = activeBatchIds.get(conversationId);
  const current = currentId ? batches.get(currentId) : undefined;
  if (current && current.state === "pending") return current;
  const batch: ChangeBatch = {
    batchId: newChangeId(),
    conversationId,
    state: "pending",
    rows: new Map(),
  };
  batches.set(batch.batchId, batch);
  activeBatchIds.set(conversationId, batch.batchId);
  return batch;
}

/** 结束「累计窗口」（恢复对话时）：后续写入另起一张卡片；不传则清空全部会话。 */
export function sealChangeBatch(conversationId?: string): void {
  if (conversationId === undefined) {
    activeBatchIds.clear();
    return;
  }
  activeBatchIds.delete(conversationId);
}

function changeToFileChange(proposal: Proposal): FileChange {
  const kind: FileChangeKind = proposal.deleted ? "deleted" : proposal.isNew ? "new" : "modified";
  const after = proposal.deleted ? "" : proposal.content;
  const stats = diffStats(proposal.original, after);
  return {
    id: proposal.changeId,
    path: proposal.relPath,
    kind,
    added: stats.added,
    removed: stats.removed,
    status: proposal.status,
  };
}

function publishBatch(batchId: string, ui?: ChangeUi, conversationId = ""): void {
  const batch = batches.get(batchId);
  const changes: FileChange[] = [];
  if (batch) {
    for (const changeId of batch.rows.values()) {
      const proposal = proposals.get(changeId);
      if (proposal) changes.push(changeToFileChange(proposal));
    }
  }
  ui?.publishChanges(batchId, changes, batch?.conversationId || conversationId);
}

function recordWrite(
  uri: vscode.Uri,
  relPath: string,
  original: string,
  content: string,
  isNew: boolean,
  ui?: ChangeUi,
  conversationId = "",
): void {
  const batch = ensurePendingBatch(conversationId);
  const existingId = batch.rows.get(relPath);
  let proposal = existingId ? proposals.get(existingId) : undefined;
  if (proposal) {
    // 同一批次里同一文件再次写入：original 保留批次前快照，只更新最终内容。
    proposal.content = content;
    proposal.deleted = false;
  } else {
    const changeId = newChangeId();
    proposal = {
      changeId,
      batchId: batch.batchId,
      uri,
      relPath,
      original,
      content,
      isNew,
      deleted: false,
      status: "pending",
    };
    proposals.set(changeId, proposal);
    batch.rows.set(relPath, changeId);
  }
  publishBatch(batch.batchId, ui, batch.conversationId);
}

function recordDelete(
  uri: vscode.Uri,
  relPath: string,
  original: string,
  ui?: ChangeUi,
  conversationId = "",
): void {
  const batch = ensurePendingBatch(conversationId);
  const existingId = batch.rows.get(relPath);
  const proposal = existingId ? proposals.get(existingId) : undefined;

  if (proposal?.isNew) {
    // 本批次新建后又删除：净变化为零，从卡片里移除。
    proposals.delete(proposal.changeId);
    batch.rows.delete(relPath);
    if (batch.rows.size === 0) {
      batches.delete(batch.batchId);
      if (activeBatchIds.get(batch.conversationId) === batch.batchId) {
        activeBatchIds.delete(batch.conversationId);
      }
    }
    publishBatch(batch.batchId, ui, batch.conversationId);
    return;
  }

  if (proposal) {
    proposal.deleted = true;
    proposal.content = "";
  } else {
    const changeId = newChangeId();
    proposals.set(changeId, {
      changeId,
      batchId: batch.batchId,
      uri,
      relPath,
      original,
      content: "",
      isNew: false,
      deleted: true,
      status: "pending",
    });
    batch.rows.set(relPath, changeId);
  }
  publishBatch(batch.batchId, ui, batch.conversationId);
}

async function readText(uri: vscode.Uri): Promise<string | null> {
  try {
    return Buffer.from(await vscode.workspace.fs.readFile(uri)).toString("utf8");
  } catch {
    return null;
  }
}

/** 把内容写进编辑器并保存（走 WorkspaceEdit，保留撤销栈）。 */
async function applyContent(uri: vscode.Uri, isNew: boolean, content: string): Promise<void> {
  let edit: vscode.WorkspaceEdit;
  if (isNew) {
    edit = new vscode.WorkspaceEdit();
    edit.createFile(uri, {
      contents: Buffer.from(content, "utf8"),
      ignoreIfExists: false,
      overwrite: false,
    });
  } else {
    const document = await vscode.workspace.openTextDocument(uri);
    edit = new vscode.WorkspaceEdit();
    edit.replace(uri, new vscode.Range(0, 0, document.lineCount, 0), content);
  }
  const ok = await vscode.workspace.applyEdit(edit);
  if (!ok) throw new Error("编辑器拒绝应用修改");
  const document = await vscode.workspace.openTextDocument(uri);
  await document.save();
}

/** 是否有打开且未保存的同 URI 文档（有则不动，避免覆盖用户正在编辑的内容）。 */
function hasDirtyDocument(uri: vscode.Uri): boolean {
  return vscode.workspace.textDocuments.some(
    (document) => document.uri.toString() === uri.toString() && document.isDirty,
  );
}

/**
 * 删除文件：优先放回收站；Remote SSH 等环境没有可用回收站时（`useTrash` 会抛错）
 * 回退到永久删除，否则 Undo 会把新建文件变成「撤销不了」。
 */
async function deleteFile(uri: vscode.Uri): Promise<void> {
  try {
    await vscode.workspace.fs.delete(uri, { useTrash: true, recursive: false });
  } catch {
    await vscode.workspace.fs.delete(uri, { useTrash: false, recursive: false });
  }
}

/** 把单个文件回滚到批次前快照（新建→删除，删除→重建，修改→写回原文）。 */
async function restoreProposal(proposal: Proposal): Promise<void> {
  if (proposal.isNew) {
    await deleteFile(proposal.uri);
    return;
  }
  if (proposal.deleted) {
    const edit = new vscode.WorkspaceEdit();
    edit.createFile(proposal.uri, {
      contents: Buffer.from(proposal.original, "utf8"),
      ignoreIfExists: false,
      overwrite: false,
    });
    const ok = await vscode.workspace.applyEdit(edit);
    if (!ok) throw new Error("编辑器拒绝恢复文件");
    const document = await vscode.workspace.openTextDocument(proposal.uri);
    await document.save();
    return;
  }
  await applyContent(proposal.uri, false, proposal.original);
}

/**
 * Keep / Undo 一批变更（对应卡片上的两个按钮）。
 *
 * - Keep：只清除待审阅状态，不触碰磁盘（文件早已落盘）。
 * - Undo：把本批次改过的文件回滚到批次前快照。若某文件在此后又被手动修改过
 *   （内容既不是本批次写入的内容、也不是批次前快照，或编辑器里有未保存改动），
 *   跳过它而不是覆盖，并把被跳过的路径回报给 UI。
 *
 * 任何分支都会重新发布一次快照，避免 UI 停在「处理中…」。
 */
export async function resolveChangeBatch(
  batchId: string,
  action: "keep" | "undo",
  ui?: ChangeUi,
): Promise<{
  ok: boolean;
  reverted: string[];
  skipped: string[];
  reason?: "missing" | "resolved";
}> {
  const batch = batches.get(batchId);
  if (!batch) return { ok: false, reverted: [], skipped: [], reason: "missing" };
  if (batch.state !== "pending") {
    // 已经 Keep / Undo 过（例如双击）：重新发一次快照让按钮复位。
    publishBatch(batchId, ui, batch.conversationId);
    return { ok: false, reverted: [], skipped: [], reason: "resolved" };
  }

  if (action === "keep") {
    batch.state = "kept";
    if (activeBatchIds.get(batch.conversationId) === batchId) {
      activeBatchIds.delete(batch.conversationId);
    }
    for (const changeId of batch.rows.values()) {
      const proposal = proposals.get(changeId);
      if (proposal && proposal.status === "pending") proposal.status = "applied";
    }
    publishBatch(batchId, ui, batch.conversationId);
    return { ok: true, reverted: [], skipped: [] };
  }

  const reverted: string[] = [];
  const skipped: string[] = [];
  for (const [relPath, changeId] of batch.rows) {
    const proposal = proposals.get(changeId);
    if (!proposal || proposal.status !== "pending") continue;
    if (hasDirtyDocument(proposal.uri)) {
      // 编辑器里有未保存改动：不覆盖用户正在编辑的内容。
      skipped.push(relPath);
      continue;
    }
    const current = await readText(proposal.uri);
    const expected = proposal.deleted ? null : proposal.content;
    const alreadyRestored = proposal.isNew ? current === null : current === proposal.original;
    if (current !== expected && !alreadyRestored) {
      // 文件在此后又被外部修改过：跳过，避免覆盖更新的内容。
      skipped.push(relPath);
      continue;
    }
    try {
      if (!alreadyRestored) await restoreProposal(proposal);
      proposal.status = "discarded";
      reverted.push(relPath);
    } catch {
      skipped.push(relPath);
    }
  }

  if (skipped.length === 0) {
    batch.state = "undone";
    if (activeBatchIds.get(batch.conversationId) === batchId) {
      activeBatchIds.delete(batch.conversationId);
    }
  }
  publishBatch(batchId, ui, batch.conversationId);
  return { ok: true, reverted, skipped };
}

/** 一个 Conversation 一个终端：用户能看到连续上下文、能接管、能 Ctrl-C。 */
interface SessionTerminal {
  terminal: vscode.Terminal;
  cwd: string | undefined;
}
const sessionTerminals = new Map<string, SessionTerminal>();
/** 正在执行的命令的「中断」回调，按 conversationId 记录。 */
const activeExecutions = new Map<string, () => void>();

/**
 * 后台任务的「终止」回调，按 taskId 记录。
 *
 * 后台任务**不在会话终端里跑**：Shell Integration 的一次 executeCommand 会独占 shell
 * 直到命令结束，若把长任务放进去，同一个会话的终端在整个任务期间都不可用。
 * 所以这里用独立进程组（`detached: true`），终端保持空闲，用户随时能跑别的命令。
 */
const backgroundExecutions = new Map<string, { kill: (signal?: NodeJS.Signals) => void }>();

function terminalKey(conversationId: string | undefined): string {
  const key = String(conversationId ?? "").trim();
  return key || "default";
}

/** 会话终端在 VS Code 终端面板里的名字（与终端标签页一致，也显示在顶部终端条上）。 */
function sessionTerminalName(conversationId: string | undefined): string {
  const key = terminalKey(conversationId);
  return key === "default" ? "Promptbook Copilot" : `Promptbook Copilot · ${key.slice(0, 8)}`;
}

function getSessionTerminal(conversationId: string | undefined, cwd: string | undefined): vscode.Terminal {
  const key = terminalKey(conversationId);
  const current = sessionTerminals.get(key);
  const cwdChanged = current !== undefined && current.cwd !== cwd;
  if (!current || current.terminal.exitStatus !== undefined || cwdChanged) {
    current?.terminal.dispose();
    const terminal = vscode.window.createTerminal({
      name: sessionTerminalName(conversationId),
      cwd,
      // 必须显式指定 Panel：用户设置 terminal.integrated.defaultLocation="editor" 时，
      // 不传 location 的 createTerminal 会在内部走 editor 分支（_terminalEditorService.openEditor）
      // 直接打开终端编辑器并抢走焦点 —— 哪怕我们一次 show() 都没调。
      // 传 Panel 只是在终端面板里建组，不显示面板、不抢焦点。
      location: vscode.TerminalLocation.Panel,
    });
    // 不再自动 `show()`：命令异步跑，用户正在编辑/切标签时弹终端会把焦点和面板
    // 抢回去。顶部「会话终端」条会展示这条命令（展开看输出 / 打开终端 / 终止），
    // 只有用户主动点「打开终端」时才通过 revealSessionTerminal 显式 show。
    sessionTerminals.set(key, { terminal, cwd });
  }
  return sessionTerminals.get(key)!.terminal;
}

/** 用户显式点「打开终端」时才 show：会切到终端面板并聚焦该终端标签。 */
export function revealSessionTerminal(conversationId: string | undefined): boolean {
  const entry = sessionTerminals.get(terminalKey(conversationId));
  if (!entry) return false;
  entry.terminal.show();
  return true;
}

export function disposeSessionTerminal(): void {
  for (const entry of sessionTerminals.values()) entry.terminal.dispose();
  sessionTerminals.clear();
  activeExecutions.clear();
  // 后台任务是 detached 进程组：这里只丢弃句柄，**不杀进程**。
  // 用户关窗口时正在跑的构建/测试应该继续，日志也还在会话目录里；
  // 代价是它们会变成内核已不认识的孤儿（重载后无法 task_status / task_cancel）。
  backgroundExecutions.clear();
}

function ensureProviders(): vscode.Disposable[] {
  if (providersRegistered) return [];
  providersRegistered = true;
  const provider = new (class implements vscode.TextDocumentContentProvider {
    provideTextDocumentContent(uri: vscode.Uri): string {
      const key = new URLSearchParams(uri.query).get("k") ?? "";
      const proposal = proposals.get(key);
      if (!proposal) return "（提案已失效）";
      return uri.scheme === ORIGINAL_SCHEME ? proposal.original : proposal.content;
    }
  })();
  return [
    vscode.workspace.registerTextDocumentContentProvider(PROPOSAL_SCHEME, provider),
    vscode.workspace.registerTextDocumentContentProvider(ORIGINAL_SCHEME, provider),
  ];
}

/**
 * 宿主能力：只有 TS 能做的事。
 *
 * 两侧分工见 readme §2：读文件在 Python 做，**写文件必须绕宿主**，
 * 否则变更卡片、撤销、脏缓冲区全部失效。
 */
export function registerHostTools(
  peer: RpcPeer,
  log: vscode.LogOutputChannel,
  ui?: HostUi,
): vscode.Disposable[] {
  const registrations = ensureProviders();
  registrations.push(
    vscode.window.onDidCloseTerminal((terminal) => {
      for (const [key, entry] of sessionTerminals) {
        if (entry.terminal === terminal) {
          sessionTerminals.delete(key);
          activeExecutions.delete(key);
          // 终端没了，顶部「会话终端」条里那条状态也一并清掉。
          ui?.publishTerminalRun(null, key);
        }
      }
      // 后台任务与会话终端解耦（独立进程组），关终端不影响它们；
      // 它们在任务结束时自己回调 task.event，不依赖终端事件。
    }),
  );

  peer.handle("host.write_file", async (raw) => {
    const params = raw as { path?: string; content?: string; conversationId?: string };
    const relPath = String(params.path ?? "");
    const content = String(params.content ?? "");
    const conversationId = String(params.conversationId ?? "");

    const folder = vscode.workspace.workspaceFolders?.[0];
    if (!folder) throw new Error("没有打开的工作区");

    const root = path.resolve(folder.uri.fsPath);
    const target = path.resolve(root, relPath);
    if (target !== root && !target.startsWith(root + path.sep)) {
      throw new Error(`路径越界：${relPath}`);
    }

    const uri = vscode.Uri.file(target);
    const existing = await readText(uri);
    if (existing === content) {
      return { applied: false, reason: "内容与磁盘一致，无需修改" };
    }

    // 对齐 GitHub Copilot Chat：先落盘（WorkspaceEdit + save），再让用户事后审阅。
    // 内核侧的 pre-tool 权限审查仍是第一道闸；写入失败直接回给模型。
    try {
      await applyContent(uri, existing === null, content);
    } catch (error) {
      return { applied: false, reason: error instanceof Error ? error.message : String(error) };
    }

    recordWrite(uri, relPath, existing ?? "", content, existing === null, ui, conversationId);
    const lines = content.split("\n").length;
    log.info(`已写入：${relPath}（${lines} 行，待审阅）`);
    return { applied: true, lines };
  });

  peer.handle("host.delete_file", async (raw) => {
    const params = raw as { path?: string; conversationId?: string };
    const relPath = String(params.path ?? "");
    const conversationId = String(params.conversationId ?? "");

    const folder = vscode.workspace.workspaceFolders?.[0];
    if (!folder) throw new Error("没有打开的工作区");

    const root = path.resolve(folder.uri.fsPath);
    const target = path.resolve(root, relPath);
    if (target !== root && !target.startsWith(root + path.sep)) {
      throw new Error(`路径越界：${relPath}`);
    }

    const uri = vscode.Uri.file(target);
    if (!(await fileExists(uri))) return { deleted: false, reason: "文件不存在" };

    const original = (await readText(uri)) ?? "";
    try {
      await deleteFile(uri);
    } catch (error) {
      return { deleted: false, reason: error instanceof Error ? error.message : String(error) };
    }

    recordDelete(uri, relPath, original, ui, conversationId);
    log.info(`已删除：${relPath}（待审阅）`);
    return { deleted: true };
  });

  // 会话终端：一个 Conversation 一个终端，命令串行、可中断。
  // 是否执行完全由内核的命令审查（allow / rewrite / block）决定，宿主不再二次弹框。
  peer.handle("host.terminal.exec", async (raw) => {
    const params = raw as {
      conversationId?: string;
      command?: string;
      cwd?: string;
      background?: boolean;
      taskId?: string;
      logPath?: string;
    };
    const command = String(params.command ?? "").trim();
    if (!command) throw new Error("命令为空");
    const conversationId = String(params.conversationId ?? "");

    const folder = vscode.workspace.workspaceFolders?.[0];
    const cwd = params.cwd ? path.resolve(folder?.uri.fsPath ?? process.cwd(), params.cwd) : folder?.uri.fsPath;

    // 后台任务：独立进程组，**不占用会话终端**（终端保持可用来跑前台命令），
    // 结束时反向通知内核（§13）。
    if (params.background) {
      const taskId = String(params.taskId ?? "").trim();
      const logPath = String(params.logPath ?? "").trim();
      if (!taskId) throw new Error("后台任务缺少 taskId");
      void runInBackgroundTask(taskId, command, cwd, logPath, log, peer);
      return { started: true, taskId, logPath };
    }

    return runInTerminal(conversationId, command, cwd, log, ui);
  });

  peer.handle("host.terminal.interrupt", async (raw) => {
    const params = raw as { conversationId?: string; taskId?: string };
    const taskId = String(params.taskId ?? "").trim();
    if (taskId) {
      const entry = backgroundExecutions.get(taskId);
      if (entry) {
        entry.kill("SIGTERM");
        // 宽限期后强杀整个进程组：构建/测试常带子进程，只杀 shell 会留下孤儿。
        setTimeout(() => entry.kill("SIGKILL"), 3_000);
        return { interrupted: true, reason: "已中断该后台任务" };
      }
      return { interrupted: false, reason: "该后台任务已结束或不可中断" };
    }
    const key = terminalKey(params.conversationId);
    const interrupt = activeExecutions.get(key);
    if (interrupt) {
      interrupt();
      return { interrupted: true, reason: "已中断当前命令" };
    }
    const entry = sessionTerminals.get(key);
    if (entry) {
      // 没有登记中的执行（例如用户手动跑的命令）：直接把 Ctrl-C 送进终端。
      entry.terminal.sendText("\u0003", false);
      return { interrupted: true, reason: "已向终端发送 Ctrl-C" };
    }
    return { interrupted: false, reason: "没有正在执行的命令" };
  });

  // 兼容旧内核：`host.run_command` 走同一条会话终端路径（同样不再弹框）。
  peer.handle("host.run_command", async (raw) => {
    const params = raw as { command?: string; cwd?: string };
    const command = String(params.command ?? "").trim();
    if (!command) throw new Error("命令为空");

    const folder = vscode.workspace.workspaceFolders?.[0];
    const cwd = params.cwd ? path.resolve(folder?.uri.fsPath ?? process.cwd(), params.cwd) : folder?.uri.fsPath;

    return runInTerminal("", command, cwd, log, ui);
  });

  return registrations;
}

async function fileExists(uri: vscode.Uri): Promise<boolean> {
  try {
    await vscode.workspace.fs.stat(uri);
    return true;
  } catch {
    return false;
  }
}

/** 支持 ANSI-C 引用（`$'...'`）的 shell：可以把多行命令安全压成单行。 */
const ANSI_C_SHELLS = new Set(["bash", "zsh", "ksh", "ksh93", "mksh", "pdksh"]);

function ansiCQuote(text: string): string {
  let out = "$'";
  for (const ch of text) {
    const code = ch.codePointAt(0) ?? 0;
    if (ch === "\\") out += "\\\\";
    else if (ch === "'") out += "\\'";
    else if (ch === "\n") out += "\\n";
    else if (ch === "\r") out += "\\r";
    else if (ch === "\t") out += "\\t";
    else if (code < 0x20 || code === 0x7f) out += `\\x${code.toString(16).padStart(2, "0")}`;
    else out += ch;
  }
  return `${out}'`;
}

/**
 * VS Code 的 Shell Integration 对多行命令的命令行匹配并不可靠：
 * extHost 会用 `unresolvedCommandLines` 逐行比对，而 promptInputModel 会把续行拼成一行，
 * 一旦 shell 上报的命令行与传入文本不完全一致，`onDidEndTerminalShellExecution` 会带上
 * 另一个 execution 对象（甚至被直接吞掉），表现为命令已经跑完但 `safe_run_command` 永远
 * 不返回、agent 卡住不进入下一步。
 *
 * 这里把多行命令包成单行 `eval $'...'`：在当前 shell 内原样解析执行，保留 cwd / alias /
 * 环境变量与退出码，同时让 VS Code 看到的始终是单行文本。仅 bash/zsh 系支持 `$'...'`；
 * 其他 shell 保持原样，避免破坏语义。
 */
function toSingleLineCommand(command: string, shellPath: string): string {
  if (!/[\r\n]/.test(command)) return command;
  const name = path.basename(shellPath).toLowerCase().replace(/^-/, "");
  if (!ANSI_C_SHELLS.has(name)) return command;
  return `eval ${ansiCQuote(command)}`;
}

function normalizeCommandLine(text: string): string {
  return text.replace(/\r\n?/g, "\n").replace(/[ \t]+$/gm, "").trim();
}

/** VS Code 的 Shell Integration 不支持 cmd.exe；这类 shell 直接走 spawn，不必白等 2.5 秒超时。 */
function isCmdShell(shellPath: string): boolean {
  const name = path.basename(shellPath).toLowerCase().replace(/\.(?:exe|cmd|bat)$/, "");
  return name === "cmd";
}

/** 优先用 Shell Integration（用户能看到、能接管、能 Ctrl-C）；不可用时降级到 spawn。 */
async function runInTerminal(
  conversationId: string,
  command: string,
  cwd: string | undefined,
  log: vscode.LogOutputChannel,
  ui?: HostUi,
): Promise<{ exitCode: number | null; output: string; interrupted?: boolean }> {
  const key = terminalKey(conversationId);
  const terminalName = sessionTerminalName(conversationId);
  const startedAt = Date.now();
  let latestOutput = "";
  let lastPublished = 0;
  // 顶部「会话终端」条的状态源：开始（running:true）→ 输出更新（节流）→ 结束（running:false，保留）。
  const emit = (patch: Partial<TerminalRunState>): void => {
    if (!ui) return;
    ui.publishTerminalRun(
      { conversationId: key, command, cwd, terminalName, startedAt, running: true, ...patch },
      key,
    );
  };
  const publish = (force = false): void => {
    const now = Date.now();
    if (!force && now - lastPublished < 250) return;
    lastPublished = now;
    emit({ running: true, output: latestOutput.slice(-4000) });
  };
  publish(true);

  let outcome: { exitCode: number | null; output: string; interrupted?: boolean } | undefined;
  let terminalAlive = false;
  try {
    const shellPath =
      vscode.env.shell || process.env["SHELL"] || (process.platform === "win32" ? process.env["ComSpec"] ?? "cmd.exe" : "/bin/sh");

    // cmd.exe 没有 Shell Integration（VS Code 只给 bash / zsh / fish / PowerShell 注入）：
    // 走 waitForIntegration 只会白等 2.5 秒再降级，还先建后毁一个终端。直接走 spawn。
    if (isCmdShell(shellPath)) {
      const spawned = await runWithSpawn(command, cwd);
      outcome = spawned;
      return spawned;
    }

    const terminal = getSessionTerminal(conversationId, cwd);
    terminalAlive = true;

    let integration = await waitForIntegration(terminal, 2500);
    if (!integration) {
      // 极少数环境（旧版 VS Code / 隐藏终端不注入 Shell Integration）：以 preserveFocus
      // 兜底露出终端一次让它初始化，仍不抢键盘焦点；只有这一步会显示终端面板。
      log.info("[terminal] 未拿到 Shell Integration，terminal.show(true) 兜底初始化");
      terminal.show(true);
      integration = await waitForIntegration(terminal, 2500);
    }
    if (!integration) {
      log.warn(`该终端没有 Shell Integration（shell=${shellPath}），降级到后台进程`);
      terminal.dispose();
      sessionTerminals.delete(key);
      terminalAlive = false;
      const spawned = await runWithSpawn(command, cwd);
      outcome = spawned;
      return spawned;
    }

    const wireCommand = toSingleLineCommand(command, shellPath);

    const result = await new Promise<{ exitCode: number | null; output: string; interrupted?: boolean }>((resolve, reject) => {
      let output = "";
      let settled = false;
      let requested = false;
      // `executeCommand` 返回的对象；extHost 成功关联时它就是真正执行中的 execution。
      let returned: vscode.TerminalShellExecution | undefined;
      // 从 start 事件里锁定的「真正执行中」的 execution。
      let observed: vscode.TerminalShellExecution | undefined;
      let reading: vscode.TerminalShellExecution | undefined;
      let timer: NodeJS.Timeout | undefined;
      let startListener: vscode.Disposable | undefined;
      let endListener: vscode.Disposable | undefined;
      let closeListener: vscode.Disposable | undefined;
      const finish = (exitCode: number | null, interrupted = false): void => {
        if (settled) return;
        settled = true;
        if (timer) clearTimeout(timer);
        startListener?.dispose();
        endListener?.dispose();
        closeListener?.dispose();
        if (activeExecutions.get(key) === interrupt) activeExecutions.delete(key);
        resolve({ exitCode, output, interrupted });
      };
      const interrupt = (): void => {
        // Ctrl-C 中断进程组；用户也可以直接在终端里按 Ctrl-C。
        terminal.sendText("\u0003", false);
        finish(null, true);
      };
      activeExecutions.set(key, interrupt);

      const consume = (exec: vscode.TerminalShellExecution): void => {
        if (reading === exec) return;
        reading = exec;
        void (async () => {
          try {
            for await (const chunk of exec.read()) {
              if (settled) break;
              output += chunk;
              if (output.length > 200_000) output = output.slice(-200_000);
              latestOutput = output;
              publish();
            }
          } catch (error) {
            log.warn(`读取终端输出失败：${error instanceof Error ? error.message : String(error)}`);
          }
        })();
      };

      const matches = (event: vscode.TerminalShellExecutionEndEvent): boolean =>
        event.terminal === terminal &&
        ((observed !== undefined && event.execution === observed) ||
          (returned !== undefined && event.execution === returned) ||
          normalizeCommandLine(event.execution.commandLine?.value ?? "") === normalizeCommandLine(wireCommand));

      // 监听先于 executeCommand 注册，避免极快命令的 start/end 事件抢在监听器之前。
      //
      // 为什么还要用 start 事件锁定 execution：当 shell 上报的命令行与 API 传入的不完全一致时
      // （bash 在 history 不可验证时只上报 `&&`/`;` 列表的第一个简单命令，或别名展开后不同
      // 等），extHost 会给这次执行新建 execution 对象。此时 `executeCommand` 返回的对象既
      // 不等于 end 事件里的对象、也收不到任何输出 —— 表现就是命令已经跑完、prompt 已经回来，
      // 但 Promise 永远不 resolve、模型卡在下一步之前。以「请求后该终端的第一个 start」为准
      // 绑定实际执行对象，输出与结束事件都能对上，不再依赖命令行文本比较。
      startListener = vscode.window.onDidStartTerminalShellExecution((event) => {
        if (event.terminal !== terminal) return;
        if (settled || !requested || observed !== undefined) return;
        observed = event.execution;
        if (returned !== undefined && observed !== returned) {
          log.info(
            `终端 start 事件与 executeCommand 返回对象不一致，按事件绑定：` +
              `${observed.commandLine?.value?.slice(0, 160) ?? "?"}`,
          );
        }
        consume(observed);
      });
      endListener = vscode.window.onDidEndTerminalShellExecution((event) => {
        if (!matches(event)) return;
        finish(event.exitCode ?? null);
      });
      closeListener = vscode.window.onDidCloseTerminal((closed) => {
        if (closed === terminal) finish(null);
      });

      requested = true;
      try {
        returned = integration.executeCommand(wireCommand);
      } catch (error) {
        startListener.dispose();
        endListener.dispose();
        closeListener.dispose();
        if (activeExecutions.get(key) === interrupt) activeExecutions.delete(key);
        reject(error);
        return;
      }

      timer = setTimeout(() => {
        log.warn(`命令超时：${command}`);
        finish(null);
      }, 600_000);
    });
    outcome = result;
    return result;
  } finally {
    if (outcome && terminalAlive) {
      // 跑完不置 null：把「已结束」的状态留在条上（命令 / 耗时 / 退出码 / 最后输出），
      // 这样该会话的终端在 UI 上一直看得到，而不是一闪而过。
      emit({
        running: false,
        endedAt: Date.now(),
        exitCode: outcome.exitCode,
        interrupted: outcome.interrupted ?? false,
        output: outcome.output.slice(-4000),
      });
    } else {
      ui?.publishTerminalRun(null, key);
    }
  }
}

/** bash / zsh 在非 tty 下开 `-i` 会多打这两行，属噪声，过滤掉别污染日志尾巴。 */
const SHELL_NOISE = /cannot set terminal process group|no job control in this shell/i;

/**
 * 构造带 profile 的启动脚本。
 *
 * 为什么不直接 `-ilc`：交互 shell 在管道里会打印 `bash: no job control...` 和退出时的
 * `exit` / `logout`，这些噪声会混进输出尾部。改为 `-c` + 先 source 对应 rc：
 * 既拿到与终端一致的 PATH / venv / nvm，又不会把 shell 自己的提示写进日志。
 */
function shellScript(command: string, shellPath: string): string {
  const name = path.basename(shellPath).toLowerCase();
  const rc = name.startsWith("zsh")
    ? '[ -f "$HOME/.zshrc" ] && . "$HOME/.zshrc" >/dev/null 2>&1; '
    : name.startsWith("bash")
      ? '[ -f "$HOME/.bashrc" ] && . "$HOME/.bashrc" >/dev/null 2>&1; '
      : "";
  return `${rc}${command}`;
}

/**
 * 后台任务：**独立进程组**，不占会话终端。
 *
 * 为什么不用终端：Shell Integration 的 `executeCommand` 会独占该 shell 直到命令结束，
 * 而本项目是「一个 Conversation 一个终端」——把 30 分钟的构建放进去，
 * 意味着这段时间用户没法在同一终端跑任何命令。改为 `detached: true` 的独立进程组后：
 *
 * - 终端保持空闲，用户随时能跑前台命令（仍走 SI，可见可 Ctrl-C）；
 * - 子进程自成进程组，`kill(-pid)` 能连构建派生出的子进程一起收掉；
 * - 结束时反向调内核的 `task.event`，这是「任务完成自动唤醒 agent」的唯一链路（§13）。
 *
 * 代价（要认清）：后台任务不在终端里可见，用户要停它只能点「终止本轮」或让模型调
 * `task_cancel`；输出统一进 `<session>/processes/<taskId>.log`，模型用 `task_log` 读。
 *
 * 用 `shell -c` 并在脚本开头 source 对应 rc（`.bashrc` / `.zshrc`），是为了拿到与终端
 * 一致的 PATH / venv / nvm；直接 `spawn(shell: true)` 会继承扩展宿主的精简环境，
 * `python` / `npm` 可能根本找不到。不走 `-i` 是为了避开交互 shell 的噪声输出。
 */
async function runInBackgroundTask(
  taskId: string,
  command: string,
  cwd: string | undefined,
  logPath: string,
  log: vscode.LogOutputChannel,
  peer: RpcPeer,
): Promise<void> {
  let sink: ReturnType<typeof createWriteStream> | undefined;
  let tail = "";
  let settled = false;

  const append = (chunk: string): void => {
    tail = (tail + chunk).slice(-4000);
    try {
      sink?.write(chunk);
    } catch {
      // 写日志失败不影响命令本身
    }
  };

  const report = (exitCode: number | null, note = ""): void => {
    if (settled) return;
    settled = true;
    backgroundExecutions.delete(taskId);
    try {
      // 必须在把 tail 交给内核之后再关：先关会丢掉最后一段输出。
      sink?.end();
    } catch {
      // 已关闭
    }
    void peer
      .request("task.event", { taskId, exitCode, tail, note, logPath }, 15_000)
      .catch((error: unknown) => {
        log.warn(`后台任务结果回传失败（${taskId}）：${error instanceof Error ? error.message : String(error)}`);
      });
  };

  try {
    if (logPath) {
      await fsp.mkdir(path.dirname(logPath), { recursive: true });
      sink = createWriteStream(logPath, { flags: "w" });
    }

    const shellPath = vscode.env.shell || process.env["SHELL"] || (process.platform === "win32" ? process.env["ComSpec"] ?? "cmd.exe" : "/bin/sh");
    log.info(`后台任务启动（独立进程组）：${taskId} ← ${command}`);
    // cmd.exe 不认 `-c`（是 /c）；其他 shell 用 -c。
    const shellArgs = isCmdShell(shellPath)
      ? ["/d", "/s", "/c", shellScript(command, shellPath)]
      : ["-c", shellScript(command, shellPath)];
    const child = spawn(shellPath, shellArgs, {
      cwd,
      // 自成进程组：既不抢会话终端，也让 `kill(-pid)` 能收掉整棵子树。
      detached: true,
      stdio: ["ignore", "pipe", "pipe"],
      env: { ...process.env, TERM: "dumb", NO_COLOR: "1" },
    });

    const kill = (signal: NodeJS.Signals = "SIGTERM"): void => {
      const pid = child.pid;
      if (pid === undefined) return;
      try {
        // 负 pid = 整个进程组（detached 保证它就是组长）。
        process.kill(-pid, signal);
      } catch {
        try {
          child.kill(signal);
        } catch {
          // 已经退出
        }
      }
    };
    backgroundExecutions.set(taskId, { kill });

    // Windows 上只有 cmd.exe 的输出是 OEM 代码页（中文 936 = GBK）；PowerShell 等 shell 输出 UTF-8。
    const decoder = isCmdShell(shellPath) ? createOutputDecoder() : createOutputDecoder("utf-8");
    const onData = (chunk: Buffer): void => {
      const text = decoder.write(chunk);
      if (SHELL_NOISE.test(text)) {
        // 只过滤噪声行，其余原样保留
        const kept = text
          .split(/\r?\n/)
          .filter((line) => !SHELL_NOISE.test(line))
          .join("\n");
        if (kept.trim()) append(kept + "\n");
        return;
      }
      append(text);
    };
    child.stdout.on("data", onData);
    child.stderr.on("data", onData);

    child.on("error", (error) => {
      const message = `${error.message}`;
      append(`\n${message}\n`);
      log.warn(`后台任务启动失败：${taskId} → ${message}`);
      report(-1, message);
    });

    child.on("close", (code, signal) => {
      const flushed = decoder.end();
      if (flushed) append(flushed);
      const exitCode = code ?? (signal ? 128 + (signalNumber(signal) || 15) : null);
      log.info(`后台任务结束：${taskId} exit=${exitCode ?? "-"} signal=${signal ?? "-"}`);
      report(exitCode, signal ? `被信号 ${signal} 终止` : "");
    });

    // 不 unref：我们要拿到 close 事件；扩展宿主本来就常驻。
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    log.warn(`后台任务失败：${taskId} → ${message}`);
    append(`\n${message}\n`);
    report(-1, message);
  }
}

function signalNumber(signal: NodeJS.Signals): number {
  const table: Record<string, number> = { SIGINT: 2, SIGKILL: 9, SIGTERM: 15, SIGHUP: 1 };
  return table[signal] ?? 0;
}

function waitForIntegration(
  terminal: vscode.Terminal,
  timeoutMs: number,
): Promise<vscode.TerminalShellIntegration | undefined> {
  if (terminal.shellIntegration) return Promise.resolve(terminal.shellIntegration);
  return new Promise((resolve) => {
    const timer = setTimeout(() => {
      listener.dispose();
      resolve(terminal.shellIntegration);
    }, timeoutMs);
    const listener = vscode.window.onDidChangeTerminalShellIntegration((event) => {
      if (event.terminal !== terminal) return;
      clearTimeout(timer);
      listener.dispose();
      resolve(event.shellIntegration);
    });
  });
}

function runWithSpawn(
  command: string,
  cwd: string | undefined,
): Promise<{ exitCode: number | null; output: string }> {
  return new Promise((resolve) => {
    const child = spawn(command, { cwd, shell: true, stdio: ["ignore", "pipe", "pipe"] });
    let output = "";
    // Windows 上 cmd.exe 的输出是 OEM 代码页（中文 936 = GBK），不是 UTF-8：
    // 直接 chunk.toString() 会乱码，统一走按代码页的流式解码器。
    const decoder = createOutputDecoder();
    const cap = (chunk: Buffer): void => {
      output += decoder.write(chunk);
      if (output.length > 200_000) output = output.slice(-200_000);
    };
    child.stdout.on("data", cap);
    child.stderr.on("data", cap);
    child.on("error", (error) => resolve({ exitCode: -1, output: `${output}\n${error.message}` }));
    child.on("close", (code) => resolve({ exitCode: code, output: output + decoder.end() }));
  });
}
