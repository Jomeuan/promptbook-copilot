/**
 * 扩展 ↔ Webview 聊天壳共享的协议类型。
 *
 * 扩展侧负责与 Python 内核之间的 JSON-RPC；Webview 只认这里的消息，
 * 不直接接触进程、文件系统或网络。两侧都编译进同一个仓库，类型漂移会直接报错。
 */

export interface ChatUsage {
  prompt?: number;
  completion?: number;
  total?: number;
  /** 命中服务端上下文缓存的 prompt token 数。 */
  cached?: number;
}

export type FileChangeKind = "new" | "modified" | "deleted";
export type FileChangeStatus = "pending" | "applied" | "discarded" | "failed";

/**
 * 对话里变更卡片的一条文件记录（不是 git diff）。
 *
 * 对齐 GitHub Copilot Chat：修改已经落盘保存，卡片用于事后审阅。
 * - `pending`：已落盘、尚未 Keep / Undo（默认保留）
 * - `applied`：已 Keep（清除待审阅状态）
 * - `discarded`：已 Undo（文件已回滚到批次前快照）
 * - `failed`：操作失败
 *
 * 数据来自本次写入前后的快照：`added` / `removed` 只是行数统计，
 * 点开文件名才按需用 `vscode.diff` 查看原文与修改后的内容。
 */
export interface FileChange {
  /** 宿主侧提案 id，用于按需打开差异。 */
  id: string;
  /** 工作区相对路径。 */
  path: string;
  kind: FileChangeKind;
  added: number;
  removed: number;
  status: FileChangeStatus;
}

/** 内核 `chat.event` 通知的原样载荷（字段与 `session/manager.py` / `agent.py` 对齐）。 */
export interface ChatEvent {
  runId: string;
  kind: string;
  text?: string;
  name?: string;
  args?: Record<string, unknown>;
  ok?: boolean;
  preview?: string;
  message?: string;
  status?: string;
  rounds?: number;
  steps?: number;
  step?: number;
  toolCalls?: number;
  model?: string;
  agent?: string;
  layers?: string[];
  warnings?: string[];
  usage?: ChatUsage;
  /** hook 结果的附加信息（model / verdict / usage 等）。 */
  meta?: Record<string, unknown>;
  durationMs?: number;
  hook?: string;
  decision?: string;
  summary?: string;
  /** 上下文压缩（`context_compacted`）：内核历史压缩前后的条数。 */
  before?: number;
  after?: number;
  findings?: Array<Record<string, unknown>>;
  reason?: string;
  selected?: string[];
  candidates?: string[];
  // 后台任务（§13）
  taskId?: string;
  label?: string;
  state?: string;
  exitCode?: number | null;
  logPath?: string;
  durationS?: number;
  timeoutS?: number;
  pending?: Array<Record<string, unknown>>;
  tasks?: Array<Record<string, unknown>>;
  // 变更卡片（宿主 `file_changes` 事件）：同一 batchId 表示同一批 Keep / Undo。
  batchId?: string;
  changes?: FileChange[];
}

/** 上下文附件：`#` 引用的文件 / 选区、粘贴或选择的图片。 */
export interface Attachment {
  kind: "file" | "selection" | "image";
  name?: string;
  path?: string;
  startLine?: number;
  endLine?: number;
  languageId?: string;
  content?: string;
  mimeType?: string;
  dataUrl?: string;
}

/** 发送请求时附带的当前工作区上下文（打开的编辑器、选区）。 */
export interface WorkspaceContext {
  openEditors: Array<{
    path: string;
    languageId?: string;
    dirty?: boolean;
    active?: boolean;
  }>;
  selection?: {
    path: string;
    startLine: number;
    endLine: number;
    text: string;
    languageId?: string;
  };
  activeFile?: string;
}

/** 会话列表项（来自内核 `session.list` / 本地尚未落盘的新会话）。 */
export interface SessionSummary {
  conversationId: string;
  title: string;
  preview?: string;
  turnCount?: number;
  agent?: string;
  model?: string;
  createdAt?: string;
  updatedAt?: string;
  updatedMs?: number;
  running?: boolean;
}

/** 一轮对话：用户输入 + 内核事件序列。Webview 重新加载时据此完整重放。 */
export interface TurnRecord {
  prompt: string;
  events: ChatEvent[];
  attachments?: Attachment[];
}

export type NoticeTone = "info" | "warn" | "error" | "hook";

export interface UiState {
  agent: string;
  model: string;
  workspace: string;
  hasApiKey: boolean;
  reasoningEffort?: string;
  /** 当前模型的最大上下文窗口（token），显示在输入框下方。 */
  contextWindowTokens?: number;
}

/** 扩展 → Webview。 */
export type HostMessage =
  | ({
      type: "init";
      conversationId: string;
      title: string;
      running: boolean;
      turns: TurnRecord[];
      sessions: SessionSummary[];
    } & UiState)
  | ({ type: "config" } & UiState)
  | { type: "turnStart"; prompt: string; attachments?: Attachment[] }
  | { type: "event"; event: ChatEvent }
  | ({ type: "reset"; conversationId: string; title?: string } & UiState)
  | { type: "notice"; text: string; tone?: NoticeTone }
  | { type: "sessions"; sessions: SessionSummary[]; activeConversationId: string }
  | {
      type: "contextSuggestions";
      requestId: string;
      query: string;
      items: Array<{ path: string; label: string }>;
    }

/** Webview → 扩展。 */
export type WebviewMessage =
  | { type: "ready" }
  | { type: "send"; text: string; attachments?: Attachment[] }
  | { type: "cancel" }
  | { type: "newConversation" }
  | { type: "switchSession"; conversationId: string }
  | { type: "renameSession"; conversationId: string; title: string }
  | { type: "deleteSession"; conversationId: string }
  | { type: "contextSuggest"; requestId: string; query: string }
  | { type: "command"; name: string }
  | { type: "openExternal"; url: string }
  | { type: "changeDecision"; batchId: string; action: "keep" | "undo" }
  | { type: "openChangeDiff"; changeId: string };

/** 默认会话标题（用户未重命名且首轮未开始时）。 */
export const DEFAULT_SESSION_TITLE = "新会话";

/** 回传给内核的历史裁剪窗口（与旧 Chat 面板保持一致）。 */
export const HISTORY_LIMIT = 40;
/** 扩展内存里保留的最大轮数，避免长会话把事件全部堆在内存里。 */
export const MAX_TURNS = 50;
