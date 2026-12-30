import { renderMarkdown } from "./markdown";
import { DEFAULT_SESSION_TITLE } from "../chat/protocol";
import type {
  Attachment,
  ChatEvent,
  ChatUsage,
  FileChange,
  HostMessage,
  NoticeTone,
  SessionSummary,
  TerminalRunState,
  TurnRecord,
  UiState,
  WebviewMessage,
} from "../chat/protocol";

declare function acquireVsCodeApi(): {
  postMessage(message: WebviewMessage): void;
  getState(): unknown;
  setState(state: unknown): void;
};

const vscode = acquireVsCodeApi();

function requireEl<T extends HTMLElement = HTMLElement>(id: string): T {
  const node = document.getElementById(id);
  if (!node) throw new Error(`webview 缺少元素 #${id}`);
  return node as T;
}

const messagesEl = requireEl("messages");
const statusEl = requireEl("status");
const statusTextEl = requireEl("statusText");
const statusDotEl = requireEl("statusDot");
const changesBarEl = requireEl("changesBar");
const metaEl = requireEl("meta");
const bannerEl = requireEl("banner");
const bannerTextEl = requireEl("bannerText");
const bannerBtn = requireEl<HTMLButtonElement>("bannerBtn");
const inputEl = requireEl<HTMLTextAreaElement>("input");
const composerEl = requireEl<HTMLFormElement>("composer");
const sendBtn = requireEl<HTMLButtonElement>("sendBtn");
const stopBtn = requireEl<HTMLButtonElement>("stopBtn");
const newBtn = requireEl<HTMLButtonElement>("newBtn");
const sessionTitleBtn = requireEl<HTMLButtonElement>("sessionTitleBtn");
const sessionsCloseBtn = requireEl<HTMLButtonElement>("sessionsCloseBtn");
const sessionsPanelEl = requireEl("sessionsPanel");
const sessionsListEl = requireEl("sessionsList");
const attachmentsBarEl = requireEl("attachmentsBar");
const contextMenuEl = requireEl("contextMenu");
const terminalBarEl = requireEl("terminalBar");
const terminalToggleBtn = requireEl<HTMLButtonElement>("terminalToggleBtn");
const terminalCaretEl = requireEl("terminalCaret");
const terminalLiveEl = requireEl("terminalLive");
const terminalCommandEl = requireEl("terminalCommand");
const terminalElapsedEl = requireEl("terminalElapsed");
const terminalRevealBtn = requireEl<HTMLButtonElement>("terminalRevealBtn");
const terminalStopBtn = requireEl<HTMLButtonElement>("terminalStopBtn");
const terminalOutputEl = requireEl<HTMLPreElement>("terminalOutput");

// ---------------------------------------------------------------- DOM 小工具

function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  className?: string,
  text?: string,
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function truncate(text: string, limit: number): string {
  return text.length <= limit ? text : `${text.slice(0, limit)}…`;
}

function summarizeArgs(args?: Record<string, unknown>): string {
  if (!args) return "";
  const parts = Object.entries(args).map(([key, value]) => {
    const text = typeof value === "string" ? value : JSON.stringify(value);
    return `${key}=${truncate(String(text).replace(/\s+/g, " "), 60)}`;
  });
  return truncate(parts.join(" "), 160);
}

function post(message: WebviewMessage): void {
  vscode.postMessage(message);
}

// ---------------------------------------------------------------- 滚动

let autoScroll = true;

function nearBottom(): boolean {
  return messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 90;
}

messagesEl.addEventListener("scroll", () => {
  autoScroll = nearBottom();
});

function scrollToBottom(force = false): void {
  if (force || autoScroll) messagesEl.scrollTop = messagesEl.scrollHeight;
}

// ---------------------------------------------------------------- 状态

interface TextRender {
  /** 承载 markdown 的正文节点。 */
  el: HTMLElement;
  /** 包住 el 的 .msg.assistant 容器：旁白被收进步骤组时要整个摘掉。 */
  wrapper: HTMLElement;
  text: string;
  scheduled: boolean;
}

interface OpenTool {
  name: string;
  el: HTMLDetailsElement;
  icon: HTMLElement;
  status: HTMLElement;
}

/** 步骤组里的一项：只存原始载荷，展开时才建 DOM。 */
interface StepItem {
  kind: "reasoning" | "text" | "tool_call" | "tool_result" | "notice" | "task";
  text?: string;
  tone?: NoticeTone;
  cancelAction?: boolean;
  event?: ChatEvent;
  task?: Record<string, unknown>;
  rendered: boolean;
  /** reasoning 卡片正文节点（展开后追加文本时原地更新）。 */
  body?: HTMLElement;
  /** reasoning 卡片标题节点（字数随流式碎片累加时同步刷新）。 */
  title?: HTMLElement;
  /** 历史重放的 reasoning 只带字数时用它显示标题（正文展开后才知道）。 */
  chars?: number;
  /** 懒加载定位：`turnIndex:eventIndex`（多个用逗号拼）。 */
  locator?: string;
  loading?: boolean;
}

/**
 * 一轮的「过程」折叠组（对齐 Copilot Chat 的 “Completed N steps” 行）。
 * 已结束的轮次默认折叠：折叠期间只攒事件、不建任何子节点；用户展开时才一次性物化 DOM。
 * 正在运行的轮次（最后一个）默认展开，等它结束（最终答复 / 中止 / 出错）再折叠。
 */
interface StepGroup {
  details: HTMLDetailsElement;
  title: HTMLElement;
  meta: HTMLElement;
  body: HTMLElement;
  items: StepItem[];
  /** 展开后 tool_call / tool_result 的配对表。 */
  openTools: OpenTool[];
}

interface ChangeCardHandle {
  batchId: string;
  el: HTMLElement;
  summary: HTMLElement;
  stats: HTMLElement;
  keepBtn: HTMLButtonElement;
  undoBtn: HTMLButtonElement;
  diffBtn: HTMLButtonElement;
  status: HTMLElement;
  list: HTMLElement;
  expanded: boolean;
  decided: boolean;
  changes: FileChange[];
  decide: (action: "keep" | "undo") => void;
}

interface TurnState {
  prompt: string;
  modelLabel: string;
  modelCalls: number;
  toolsUsed: number;
  /** done 事件 / llm.request 给出的步数（模型调用轮次），写进步骤组摘要。 */
  stepCount: number;
  routerSelected: string[];
  shownTasks: Set<string>;
  lastText?: TextRender;
  done: boolean;
  /** 是否是当前正在运行的轮次（历史重放里只有最后一个、且 run 还没结束的轮次为 true）。 */
  live: boolean;
  /** 本轮「过程」折叠组：首次出现步骤事件时创建。 */
  stepGroup?: StepGroup;
  /** 本轮 critic 等 hook 模型调用的累计 usage。 */
  hookCalls: number;
  hookUsage: { prompt: number; completion: number; cached: number };
}

let running = false;
let turn: TurnState | undefined;
/** 变更卡片按 batchId 全局索引：后续 Keep / Undo（包括跨轮次）都更新同一张卡。 */
const changeCards = new Map<string, ChangeCardHandle>();

// ---------------------------------------------------------------- 会话 / 附件状态

let sessions: SessionSummary[] = [];
let activeSessionId = "";
let sessionTitle = DEFAULT_SESSION_TITLE;
let pendingAttachments: Attachment[] = [];
let contextRequestSeq = 0;
let contextItems: Array<{ path: string; label: string }> = [];
let contextIndex = -1;
let contextTokenRange: { start: number; end: number } | undefined;
let renamingSessionId = "";
let pendingDeleteId = "";
let pendingDeleteTimer: number | undefined;

function showEmpty(): void {
  messagesEl.innerHTML = "";
  const box = el("div", "empty");
  box.innerHTML = `
    <div class="empty-title">Promptbook Copilot</div>
    <p>自建 agent：模型、循环、提示词全部由本地 Python 内核控制，不依赖 GitHub Copilot 登录。</p>
    <ul>
      <li>在下方输入消息开始对话。</li>
      <li>写 / 删文件会直接落盘并在对话里出现变更卡片，可事后 Keep（确认）或 Undo（回滚）。</li>
      <li>命令在会话终端里执行；顶部「会话终端」条可展开看输出、打开终端或终止。</li>
      <li>命令面板可打开「查看本次请求的 payload」「查看交互明细」。</li>
    </ul>`;
  messagesEl.append(box);
}

function removeEmpty(): void {
  const empty = messagesEl.querySelector(".empty");
  if (empty) empty.remove();
}

function append(node: HTMLElement): void {
  removeEmpty();
  messagesEl.append(node);
  scrollToBottom();
}

function setRunning(value: boolean): void {
  running = value;
  document.body.classList.toggle("is-running", value);
  sendBtn.disabled = value;
  stopBtn.classList.toggle("hidden", !value);
  statusDotEl.classList.toggle("busy", value);
  inputEl.placeholder = value
    ? "正在运行…（可以先输入，结束后发送；可切换或新建其他会话并行）"
    : "输入消息…（# 引用文件，可粘贴图片；Enter 发送，Shift+Enter 换行）";
}

function setStatus(text: string | null): void {
  if (!text) {
    statusEl.classList.add("hidden");
    statusTextEl.textContent = "";
    return;
  }
  statusEl.classList.remove("hidden");
  statusTextEl.textContent = text;
}

// ---------------------------------------------------------------- 会话终端条

let terminalRun: TerminalRunState | null = null;
let terminalOutputExpanded = false;

function formatElapsed(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 1000));
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

function formatTerminalResult(run: TerminalRunState): string {
  const duration = Math.max(0, (run.endedAt ?? Date.now()) - run.startedAt);
  const spent = duration < 10_000 ? `${(duration / 1000).toFixed(1)}s` : formatElapsed(duration);
  if (run.interrupted) return `已中断 · ${spent}`;
  if (typeof run.exitCode === "number") {
    return `${run.exitCode === 0 ? "✓" : "✗"} ${spent} · 退出码 ${run.exitCode}`;
  }
  return `已结束 · ${spent}`;
}

function renderTerminalBar(): void {
  if (!terminalRun) {
    terminalBarEl.classList.add("hidden");
    terminalBarEl.classList.remove("is-finished");
    terminalOutputEl.classList.add("hidden");
    terminalOutputEl.textContent = "";
    terminalCommandEl.textContent = "";
    terminalElapsedEl.textContent = "";
    return;
  }
  const running = terminalRun.running;
  terminalBarEl.classList.remove("hidden");
  terminalBarEl.classList.toggle("is-finished", !running);
  terminalBarEl.title = terminalRun.terminalName ? `本会话终端：${terminalRun.terminalName}` : "本会话终端";
  terminalCommandEl.textContent = terminalRun.command;
  terminalCommandEl.title = terminalRun.command;
  terminalElapsedEl.textContent = running
    ? formatElapsed(Date.now() - terminalRun.startedAt)
    : formatTerminalResult(terminalRun);
  terminalLiveEl.classList.toggle("hidden", !running);
  terminalStopBtn.classList.toggle("hidden", !running);
  const output = terminalRun.output ?? "";
  terminalOutputEl.textContent = output.trim() ? output : "（暂无输出）";
  terminalOutputEl.classList.toggle("hidden", !terminalOutputExpanded);
  terminalToggleBtn.setAttribute("aria-expanded", String(terminalOutputExpanded));
  terminalToggleBtn.setAttribute(
    "aria-label",
    `${terminalOutputExpanded ? "折叠" : "展开"}终端输出：${truncate(terminalRun.command, 120)}`,
  );
  terminalCaretEl.classList.toggle("collapsed", !terminalOutputExpanded);
  if (terminalOutputExpanded) terminalOutputEl.scrollTop = terminalOutputEl.scrollHeight;
}

function setTerminalRun(run: TerminalRunState | null): void {
  const previous = terminalRun;
  terminalRun = run;
  // 新命令开始（或清空）时回到折叠状态；同一命令的运行中 → 已结束保持用户的展开选择。
  if (!run || (previous !== null && previous.command !== run.command)) terminalOutputExpanded = false;
  renderTerminalBar();
}

function formatContextWindow(tokens: number): string {
  if (tokens >= 1_000_000) return `${Number((tokens / 1_000_000).toFixed(1))}M`;
  if (tokens >= 1_000) return `${Math.round(tokens / 1_000)}K`;
  return String(tokens);
}

/** 输入框下方的一行：模型 · @agent · 思考强度 · 上下文 · 工作区。 */
function updateMeta(state: UiState): void {
  const effort = state.reasoningEffort ?? "none";
  const parts: Array<{ className: string; text: string }> = [];
  if (state.model) parts.push({ className: "composer-meta-model", text: state.model });
  if (state.agent) parts.push({ className: "composer-meta-agent", text: `@${state.agent}` });
  if (effort !== "none") {
    parts.push({
      className: "composer-meta-thinking",
      text: `思考:${effort === "default" ? "默认" : effort}`,
    });
  }
  if (typeof state.contextWindowTokens === "number" && state.contextWindowTokens > 0) {
    parts.push({
      className: "composer-meta-context",
      text: formatContextWindow(state.contextWindowTokens),
    });
  }
  if (state.workspace) {
    parts.push({ className: "composer-meta-workspace", text: state.workspace });
  }

  const nodes: HTMLElement[] = [];
  for (const part of parts) {
    if (nodes.length > 0) {
      const separator = el("span", "composer-meta-sep", "·");
      separator.setAttribute("aria-hidden", "true");
      nodes.push(separator);
    }
    nodes.push(el("span", `composer-meta-item ${part.className}`, part.text));
  }
  metaEl.replaceChildren(...nodes);
  metaEl.title = parts.map((part) => part.text).join(" · ");
}

function updateUiState(state: UiState): void {
  updateMeta(state);
  if (state.hasApiKey) {
    bannerEl.classList.add("hidden");
  } else {
    bannerEl.classList.remove("hidden");
    bannerTextEl.textContent = "尚未配置 API Key。";
  }
}

// ---------------------------------------------------------------- 一轮的开始 / 文本

function attachmentLabel(item: Attachment): string {
  const kind = item.kind === "image" ? "图片" : item.kind === "selection" ? "选区" : "文件";
  return `${kind}：${item.name ?? item.path ?? ""}`;
}

function renderAttachmentItems(container: HTMLElement, attachments?: Attachment[]): void {
  if (!attachments || attachments.length === 0) return;
  const box = el("div", "msg-attachments");
  for (const item of attachments) {
    if (item.kind === "image" && item.dataUrl) {
      const image = document.createElement("img");
      image.src = item.dataUrl;
      image.alt = item.name ?? "image";
      image.className = "msg-image";
      box.append(image);
    } else {
      box.append(el("span", "msg-attachment-chip", attachmentLabel(item)));
    }
  }
  container.append(box);
}

function startTurn(prompt: string, attachments?: Attachment[], live = false): void {
  const userEl = el("div", "msg user");
  if (prompt) userEl.append(el("div", "user-text", prompt));
  renderAttachmentItems(userEl, attachments);
  append(userEl);

  turn = {
    prompt,
    modelLabel: "?",
    modelCalls: 0,
    toolsUsed: 0,
    stepCount: 0,
    routerSelected: [],
    shownTasks: new Set(),
    done: false,
    live,
    hookCalls: 0,
    hookUsage: { prompt: 0, completion: 0, cached: 0 },
  };
  setRunning(true);
  setStatus("正在准备…");
}

function flushText(target: TurnState): void {
  const item = target.lastText;
  if (!item) return;
  item.el.innerHTML = renderMarkdown(item.text);
  item.scheduled = false;
}

function endText(target: TurnState): void {
  flushText(target);
  target.lastText = undefined;
}

/**
 * 把刚流出来的 assistant 正文收进「过程」步骤组。
 *
 * 模型调工具的那一步常同时带 content 和 tool_calls（如「我来排查一下…」这类旁白）。
 * 这句不是最终答复，留在正文里会夹在步骤组中间、看起来像模型半路吐了句答案。
 * tool_call 到来时把它从正文摘掉，作为步骤项放进步骤组，折叠后随过程一起收起。
 */
function demoteTextToStep(target: TurnState): void {
  const item = target.lastText;
  if (!item) return;
  target.lastText = undefined;
  item.scheduled = false;
  item.wrapper.remove();
  const text = item.text.trim();
  if (text) recordStep(target, { kind: "text", text });
}

function scheduleTextRender(target: TurnState, item: TextRender): void {
  if (item.scheduled) return;
  item.scheduled = true;
  requestAnimationFrame(() => {
    item.scheduled = false;
    item.el.innerHTML = renderMarkdown(item.text);
    if (turn === target && target.lastText === item && autoScroll) scrollToBottom();
  });
}

function appendDelta(target: TurnState, text: string): void {
  if (!text) return;
  if (!target.lastText) {
    const wrapper = el("div", "msg assistant");
    const body = el("div", "md");
    wrapper.append(body);
    append(wrapper);
    target.lastText = { el: body, wrapper, text: "", scheduled: false };
  }
  target.lastText.text += text;
  scheduleTextRender(target, target.lastText);
}

// ---------------------------------------------------------------- 步骤折叠组

/** 展开思考卡片时按 locator 懒加载正文：requestId → 待回填的节点。 */
const reasoningWaiters = new Map<
  string,
  { item: StepItem; body: HTMLElement; title: HTMLElement }
>();
let reasoningRequestSeq = 0;

function reasoningTitle(text: string, chars?: number): string {
  const count = chars ?? text.length;
  return count ? `思考过程 · ${count} 字` : "思考过程";
}

function buildReasoningCard(
  text: string,
  chars?: number,
): {
  el: HTMLDetailsElement;
  body: HTMLElement;
  title: HTMLElement;
} {
  const details = el("details", "card reasoning");
  const summary = el("summary", "card-summary");
  const title = el("span", "reasoning-title", reasoningTitle(text, chars));
  summary.append(el("span", "card-icon", "💭"), title);
  const body = el("div", "reasoning-body");
  body.textContent = text;
  details.append(summary, body);
  return { el: details, body, title };
}

/** 用户展开一条只有字数的思考卡片时，回宿主拉正文（结果走 reasoningText 消息）。 */
function requestReasoningText(item: StepItem, body: HTMLElement, title: HTMLElement): void {
  if (item.text || item.loading || !item.locator) return;
  item.loading = true;
  const requestId = `reasoning-${++reasoningRequestSeq}`;
  reasoningWaiters.set(requestId, { item, body, title });
  body.textContent = "加载中…";
  post({
    type: "reasoningLoad",
    requestId,
    locator: item.locator,
    conversationId: activeSessionId,
  });
}

function applyReasoningText(requestId: string, text: string): void {
  const waiter = reasoningWaiters.get(requestId);
  if (!waiter) return;
  reasoningWaiters.delete(requestId);
  waiter.item.loading = false;
  waiter.item.text = text;
  waiter.item.chars = text.length;
  waiter.body.textContent = text || "（思考过程已不可用）";
  waiter.title.textContent = reasoningTitle(text);
}

/** 步骤组里的一段模型旁白（content 与 tool_calls 同现时从正文收进来的那句）。 */
function buildStepText(text: string): HTMLElement {
  const node = el("div", "step-text md");
  node.innerHTML = renderMarkdown(text);
  return node;
}

/**
 * 一轮的「过程」折叠组（对齐 Copilot Chat 的 “Completed N steps” 行）。
 * 折叠时只把事件记进 items，不建任何 DOM；用户展开时才 renderStepItem 物化。
 */
function stepGroupTitle(target: TurnState): { title: string; meta: string } {
  const steps = target.stepCount || target.modelCalls;
  const meta = target.toolsUsed > 0 ? `· 工具 ${target.toolsUsed} 次` : "";
  if (target.done) return { title: `已完成 ${steps} 步`, meta };
  return { title: steps > 0 ? `执行中 · ${steps} 步` : "执行中…", meta };
}

function refreshStepSummary(target: TurnState): void {
  const group = target.stepGroup;
  if (!group) return;
  const { title, meta } = stepGroupTitle(target);
  if (group.title.textContent !== title) group.title.textContent = title;
  if (group.meta.textContent !== meta) group.meta.textContent = meta;
}

/** 轮次结束（最终答复 / 中止 / 出错）后折叠步骤组。 */
function collapseStepGroup(target: TurnState): void {
  const group = target.stepGroup;
  if (group && group.details.open) group.details.open = false;
}

function ensureStepGroup(target: TurnState): StepGroup {
  if (target.stepGroup) return target.stepGroup;
  const details = el("details", "card steps");
  const summary = el("summary", "card-summary");
  const title = el("span", "steps-title", "执行中…");
  const meta = el("span", "steps-meta");
  summary.append(title, meta);
  const body = el("div", "steps-body");
  details.append(summary, body);
  const group: StepGroup = { details, title, meta, body, items: [], openTools: [] };
  details.addEventListener("toggle", () => {
    if (details.open) materializeSteps(group);
  });
  target.stepGroup = group;
  // 正在运行的轮次默认展开（展开才会物化步骤 DOM）；结束事件到达时再折叠。
  if (target.live) details.open = true;
  append(details);
  refreshStepSummary(target);
  return group;
}

/** 把还没物化的步骤一次性渲染进组内（展开时 / 展开状态下的新增）。 */
function materializeSteps(group: StepGroup): void {
  let appended = false;
  for (const item of group.items) {
    if (item.rendered) continue;
    renderStepItem(group, item);
    appended = true;
  }
  if (appended) scrollToBottom();
}

function renderStepItem(group: StepGroup, item: StepItem): void {
  if (item.rendered) return;
  item.rendered = true;
  switch (item.kind) {
    case "reasoning": {
      const card = buildReasoningCard(item.text ?? "", item.chars);
      item.body = card.body;
      item.title = card.title;
      if (item.locator && !item.text) {
        card.el.addEventListener("toggle", () => {
          if (card.el.open) requestReasoningText(item, card.body, card.title);
        });
      }
      group.body.append(card.el);
      break;
    }
    case "text": {
      group.body.append(buildStepText(item.text ?? ""));
      break;
    }
    case "tool_call": {
      const tool = buildToolCard(item.event as ChatEvent);
      group.openTools.push(tool);
      group.body.append(tool.el);
      break;
    }
    case "tool_result": {
      applyToolResult(group, item.event as ChatEvent);
      break;
    }
    case "notice": {
      group.body.append(
        buildNotice(item.text ?? "", item.tone ?? "info", { cancelAction: item.cancelAction }),
      );
      break;
    }
    case "task": {
      group.body.append(buildTaskCard(item.task ?? {}));
      break;
    }
  }
}

/** 记一条「过程」步骤：折叠时只入队，展开（或已展开）时才渲染 DOM。 */
function recordStep(target: TurnState, item: Omit<StepItem, "rendered">): void {
  const group = ensureStepGroup(target);
  const last = group.items[group.items.length - 1];
  if (item.kind === "reasoning" && last?.kind === "reasoning") {
    // 流式 reasoning 是碎片：并到上一张思考卡片里，不产生 N 条。
    const before = last.chars ?? (last.text ?? "").length;
    const added = item.chars ?? (item.text ?? "").length;
    const lazy = last.chars !== undefined || item.chars !== undefined;
    last.text = `${last.text ?? ""}${item.text ?? ""}`;
    if (lazy) last.chars = before + added;
    if (item.locator) {
      last.locator = last.locator ? `${last.locator},${item.locator}` : item.locator;
    }
    if (last.body) last.body.textContent = last.text;
    if (last.title) last.title.textContent = reasoningTitle(last.text, last.chars);
  } else {
    group.items.push({ ...item, rendered: false });
  }
  refreshStepSummary(target);
  if (group.details.open) materializeSteps(group);
}

// ---------------------------------------------------------------- 卡片 / 提示

function buildNotice(
  text: string,
  tone: NoticeTone = "info",
  options: { cancelAction?: boolean } = {},
): HTMLElement {
  const node = el("div", `notice ${tone}`);
  const body = el("div", "notice-body");
  body.innerHTML = renderMarkdown(text);
  node.append(body);
  if (options.cancelAction) {
    const button = el("button", "link-btn", "终止本轮与后台任务");
    button.type = "button";
    button.addEventListener("click", () => post({ type: "cancel" }));
    node.append(button);
  }
  return node;
}

function appendNotice(
  text: string,
  tone: NoticeTone = "info",
  options: { cancelAction?: boolean } = {},
): HTMLElement {
  const node = buildNotice(text, tone, options);
  append(node);
  return node;
}

function usageTokens(usage?: ChatUsage): string {
  if (!usage || !(usage.prompt || usage.completion || usage.total)) return "";
  const prompt = usage.prompt ?? 0;
  const completion = usage.completion ?? 0;
  const cached = usage.cached ?? 0;
  const base = `tokens ${prompt}/${completion}`;
  if (prompt <= 0) return base;
  const pct = Math.round((cached * 100) / prompt);
  return `${base} · 缓存命中 ${cached}（${pct}%）`;
}

function usageOfMeta(meta?: Record<string, unknown>): ChatUsage | undefined {
  const raw = meta?.["usage"];
  if (!raw || typeof raw !== "object") return undefined;
  const item = raw as Record<string, unknown>;
  return {
    prompt: Number(item["prompt"] ?? 0),
    completion: Number(item["completion"] ?? 0),
    total: Number(item["total"] ?? 0),
    cached: Number(item["cached"] ?? 0),
  };
}

function appendFooter(target: TurnState, event: ChatEvent): void {
  const usage = event.usage ?? {};
  const stepCount = target.modelCalls || event.steps || event.rounds || 0;
  const parts = [
    `模型 ${event.model ?? target.modelLabel}`,
    `模型调用 ${stepCount} 次`,
    `工具 ${event.toolCalls ?? target.toolsUsed} 次`,
  ];
  const mainUsage = usageTokens(usage);
  if (mainUsage) parts.push(mainUsage);
  if (target.hookCalls > 0) {
    const hookUsage: ChatUsage = {
      prompt: target.hookUsage.prompt,
      completion: target.hookUsage.completion,
      total: target.hookUsage.prompt + target.hookUsage.completion,
      cached: target.hookUsage.cached,
    };
    const hookTokens = usageTokens(hookUsage);
    if (hookTokens) parts.push(`评审 ${target.hookCalls} 次 ${hookTokens}`);
  }
  if (target.routerSelected.length > 0) parts.push(`技能 ${target.routerSelected.join("、")}`);
  if (event.status && event.status !== "ok") parts.push(`状态 ${event.status}`);
  append(el("div", "footer", parts.join(" · ")));
}

function buildToolCard(event: ChatEvent): OpenTool {
  const details = el("details", "card tool running");
  const summary = el("summary", "card-summary");
  const icon = el("span", "card-icon", "🔧");
  const name = el("code", "tool-name", event.name ?? "tool");
  const args = el("span", "tool-args", summarizeArgs(event.args));
  const status = el("span", "tool-status", "…");
  summary.append(icon, name, args, status);
  details.append(summary);
  return { name: event.name ?? "", el: details, icon, status };
}

function applyToolResult(group: StepGroup, event: ChatEvent): void {
  const name = event.name ?? "";
  let entry: OpenTool | undefined;
  for (let i = group.openTools.length - 1; i >= 0; i -= 1) {
    const candidate = group.openTools[i];
    if (candidate && candidate.name === name) {
      entry = candidate;
      group.openTools.splice(i, 1);
      break;
    }
  }
  if (!entry) {
    // 没有配对 tool_call（例如 invalid_tool_calls 只发 tool_result）：补一张卡
    entry = buildToolCard({ runId: event.runId, kind: "tool_call", name });
    group.body.append(entry.el);
  }

  const ok = event.ok !== false;
  entry.el.classList.remove("running");
  entry.el.classList.add(ok ? "ok" : "failed");
  entry.icon.textContent = ok ? "✅" : "⚠️";
  entry.status.textContent = ok ? "完成" : "失败";

  const preview = event.preview ?? "";
  if (preview) {
    const body = el("div", "card-body");
    const pre = el("pre", "tool-preview", truncate(preview, 400));
    body.append(pre);
    entry.el.append(body);
  }
  if (!ok) entry.el.open = true;
}

function buildTaskCard(item: Record<string, unknown>): HTMLElement {
  const id = String(item["taskId"] ?? "");
  const label = String(item["label"] ?? "");
  const state = String(item["state"] ?? "done");
  const ok = item["ok"] === true;
  const exitCode = item["exitCode"];
  const seconds = item["durationS"];
  const statusBits = [state];
  if (typeof exitCode === "number") statusBits.push(`exit=${exitCode}`);
  if (typeof seconds === "number") statusBits.push(`${seconds}s`);

  const details = el("details", "card task");
  const summary = el("summary", "card-summary");
  summary.append(
    el("span", "card-icon", ok ? "✅" : "⚠️"),
    el("code", "tool-name", `task:${id}`),
    el("span", "tool-args", label),
    el("span", "tool-status", statusBits.join(" · ")),
  );
  details.append(summary);

  const logPath = String(item["logPath"] ?? "");
  if (logPath) {
    const body = el("div", "card-body");
    body.append(el("div", "task-log-path", `日志：${logPath}`));
    details.append(body);
  }
  return details;
}

// ---------------------------------------------------------------- 变更卡片（Keep / Undo）

const DIFF_ICON =
  '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" ' +
  'stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
  '<rect x="2.2" y="2.2" width="8" height="10" rx="1"/><path d="M5 5.2h2.4M5 7.6h2.4M5 10h1.6M11.2 5.6v7.4M8 12.2h6.2"/></svg>';

function createChangeCard(batchId: string): ChangeCardHandle {
  const card = el("div", "change-card");
  const head = el("div", "change-head");

  const toggle = el("button", "change-toggle");
  toggle.type = "button";
  toggle.title = "展开 / 折叠";
  toggle.setAttribute("aria-expanded", "true");
  const caret = el("span", "change-caret", "▾");
  const summary = el("span", "change-summary");
  const stats = el("span", "change-stats");
  // 整个头部摘要都可点击折叠，对齐 Copilot Chat 的「N files changed」标题。
  toggle.append(caret, summary, stats);

  const spacer = el("span", "change-spacer");
  const status = el("span", "change-status");

  const keepBtn = el("button", "change-btn keep", "Keep");
  keepBtn.type = "button";
  keepBtn.title = "保留这些修改（清除待审阅状态）";
  const undoBtn = el("button", "change-btn undo", "Undo");
  undoBtn.type = "button";
  undoBtn.title = "撤销这些修改（恢复写入前的内容）";
  const diffBtn = el("button", "change-btn icon");
  diffBtn.type = "button";
  diffBtn.title = "打开差异";
  diffBtn.setAttribute("aria-label", "打开差异");
  diffBtn.innerHTML = DIFF_ICON;

  head.append(toggle, spacer, status, keepBtn, undoBtn, diffBtn);
  const list = el("div", "change-list");
  card.append(head, list);

  const handle: ChangeCardHandle = {
    batchId,
    el: card,
    summary,
    stats,
    keepBtn,
    undoBtn,
    diffBtn,
    status,
    list,
    expanded: true,
    decided: false,
    changes: [],
    decide: () => undefined,
  };

  toggle.addEventListener("click", () => {
    handle.expanded = !handle.expanded;
    card.classList.toggle("collapsed", !handle.expanded);
    toggle.setAttribute("aria-expanded", String(handle.expanded));
  });

  handle.decide = (action: "keep" | "undo"): void => {
    if (handle.decided) return;
    handle.decided = true;
    keepBtn.disabled = true;
    undoBtn.disabled = true;
    status.textContent = "处理中…";
    refreshChangesBar();
    post({ type: "changeDecision", batchId, action });
  };
  keepBtn.addEventListener("click", () => handle.decide("keep"));
  undoBtn.addEventListener("click", () => handle.decide("undo"));
  diffBtn.addEventListener("click", () => {
    const first = handle.changes[0];
    if (first) post({ type: "openChangeDiff", changeId: first.id });
  });

  return handle;
}

function updateChangeCard(handle: ChangeCardHandle, changes: FileChange[]): void {
  handle.changes = changes;
  const added = changes.reduce((sum, item) => sum + item.added, 0);
  const removed = changes.reduce((sum, item) => sum + item.removed, 0);
  handle.summary.textContent = `${changes.length} file${changes.length === 1 ? "" : "s"} changed`;
  handle.stats.replaceChildren(
    el("span", "change-stat add", `+${added}`),
    el("span", "change-stat del", `-${removed}`),
  );

  const pendingCount = changes.filter((item) => item.status === "pending").length;
  const applied = changes.filter((item) => item.status === "applied").length;
  const discarded = changes.filter((item) => item.status === "discarded").length;
  const failed = changes.some((item) => item.status === "failed");
  const showActions = pendingCount > 0;

  // 每次收到宿主回传的新快照都恢复按钮：Keep / Undo 都可能分批生效。
  handle.decided = false;
  handle.keepBtn.classList.toggle("hidden", !showActions);
  handle.undoBtn.classList.toggle("hidden", !showActions);
  handle.keepBtn.disabled = false;
  handle.undoBtn.disabled = false;

  let statusText = "";
  if (failed) statusText = "应用失败";
  else if (showActions && handle.decided) statusText = "处理中…";
  else if (showActions && discarded > 0) statusText = `已撤销 ${discarded} · 待审阅 ${pendingCount}`;
  else if (showActions) statusText = "待审阅 · 可 Undo";
  else if (discarded === changes.length) statusText = "已撤销";
  else if (applied === changes.length) statusText = "已保留";
  else if (applied > 0 && discarded > 0) statusText = `已保留 ${applied} · 已撤销 ${discarded}`;
  handle.status.textContent = statusText;

  handle.el.classList.toggle("pending", showActions);
  handle.el.classList.toggle("applied", !showActions && applied > 0 && !failed);
  handle.el.classList.toggle("discarded", !showActions && discarded === changes.length);

  refreshChangesBar();
  handle.list.replaceChildren(...changes.map(buildChangeRow));
}

/** 单条变更文件行：点击打开差异（卡片列表与输入框上方的待审阅条共用）。 */
function buildChangeRow(change: FileChange): HTMLButtonElement {
  const row = el("button", "change-file");
  row.type = "button";
  row.title = "打开差异";

  const kindLabel = change.kind === "new" ? "新建" : change.kind === "deleted" ? "删除" : "修改";
  row.append(el("span", `change-kind ${change.kind}`, kindLabel));
  row.append(el("span", "change-path", change.path));
  if (change.added > 0) row.append(el("span", "change-stat add", `+${change.added}`));
  if (change.removed > 0) row.append(el("span", "change-stat del", `-${change.removed}`));
  if (change.status === "failed") row.append(el("span", "change-file-status", "失败"));
  else if (change.status === "discarded") row.append(el("span", "change-file-status", "已撤销"));

  row.addEventListener("click", () => post({ type: "openChangeDiff", changeId: change.id }));
  return row;
}

/** 输入框上方待审阅条里的文件清单是否展开。 */
let changesBarExpanded = false;

/**
 * 输入框上方的待审阅条（对应 Copilot Chat 的 working set）：
 * 把当前未 Keep / Undo 的变更固定在输入框上方，永远看得见，不会被消息流滚走。
 * 点击「N files changed」在条内展开 / 折叠被修改的文件清单。
 */
function refreshChangesBar(): void {
  let pending: ChangeCardHandle | undefined;
  for (const handle of changeCards.values()) {
    if (handle.changes.some((item) => item.status === "pending")) pending = handle;
  }
  if (!pending) {
    changesBarExpanded = false;
    changesBarEl.classList.add("hidden");
    changesBarEl.replaceChildren();
    return;
  }

  const changes = pending.changes;
  const pendingChanges = changes.filter((item) => item.status === "pending");
  const added = pendingChanges.reduce((sum, item) => sum + item.added, 0);
  const removed = pendingChanges.reduce((sum, item) => sum + item.removed, 0);

  const head = el("div", "changes-bar-head");
  const summary = el("button", "change-btn link");
  summary.type = "button";
  summary.title = changesBarExpanded ? "折叠修改的文件" : "展开修改的文件";
  summary.setAttribute("aria-expanded", String(changesBarExpanded));
  summary.append(
    el("span", `change-caret${changesBarExpanded ? "" : " collapsed"}`, "▾"),
    el("span", "change-summary-text", `${pendingChanges.length} file${pendingChanges.length === 1 ? "" : "s"} changed`),
  );
  summary.addEventListener("click", () => {
    changesBarExpanded = !changesBarExpanded;
    refreshChangesBar();
  });

  const keepBtn = el("button", "change-btn keep", "Keep");
  keepBtn.type = "button";
  keepBtn.title = "保留这些修改（清除待审阅状态）";
  const undoBtn = el("button", "change-btn undo", "Undo");
  undoBtn.type = "button";
  undoBtn.title = "撤销这些修改（恢复写入前的内容）";
  keepBtn.disabled = pending.decided;
  undoBtn.disabled = pending.decided;
  keepBtn.addEventListener("click", () => pending.decide("keep"));
  undoBtn.addEventListener("click", () => pending.decide("undo"));

  const status = el("span", "change-status", pending.decided ? "处理中…" : "待审阅");

  head.append(
    summary,
    el("span", "change-stat add", `+${added}`),
    el("span", "change-stat del", `-${removed}`),
    el("span", "change-spacer"),
    status,
    keepBtn,
    undoBtn,
  );

  const children: HTMLElement[] = [head];
  if (changesBarExpanded) {
    const list = el("div", "changes-bar-list");
    list.append(...pendingChanges.map(buildChangeRow));
    children.push(list);
  }

  changesBarEl.replaceChildren(...children);
  changesBarEl.classList.remove("hidden");
}

function applyChangeCard(event: ChatEvent): void {
  const batchId = event.batchId ?? "";
  const changes = event.changes ?? [];
  if (!batchId) return;

  const existing = changeCards.get(batchId);
  if (changes.length === 0) {
    // 空批次（例如批次内新建后又删除）：把卡片移掉。
    if (existing) {
      existing.el.remove();
      changeCards.delete(batchId);
    }
    refreshChangesBar();
    return;
  }

  let handle = existing;
  if (!handle) {
    // 只在首次出现时切分消息流；跨轮次的 Keep / Undo 更新原地改卡片，不打断当前流式输出。
    if (turn) endText(turn);
    handle = createChangeCard(batchId);
    changeCards.set(batchId, handle);
    append(handle.el);
  }
  updateChangeCard(handle, changes);
}

// ---------------------------------------------------------------- 事件分发

function applyEvent(event: ChatEvent): void {
  if (!turn) return;
  const target = turn;

  switch (event.kind) {
    case "started": {
      target.modelLabel = event.model ?? target.modelLabel;
      for (const warning of event.warnings ?? []) {
        recordStep(target, { kind: "notice", text: `⚠️ ${warning}`, tone: "warn" });
      }
      setStatus("思考中…");
      break;
    }
    case "reasoning": {
      recordStep(target, {
        kind: "reasoning",
        text: event.text ?? "",
        chars: event.chars,
        locator: event.locator,
      });
      setStatus("思考中…");
      break;
    }
    case "delta": {
      appendDelta(target, event.text ?? "");
      break;
    }
    case "llm.request": {
      target.modelCalls += 1;
      refreshStepSummary(target);
      setStatus(`第 ${event.step ?? target.modelCalls} 次模型调用…`);
      break;
    }
    case "tool_call": {
      // content 与 tool_calls 同现：这句 content 是过程旁白，不是正文。
      demoteTextToStep(target);
      setStatus(`执行工具 ${event.name ?? ""}…`);
      target.toolsUsed += 1;
      recordStep(target, { kind: "tool_call", event });
      break;
    }
    case "tool_result": {
      setStatus("正在处理工具结果…");
      recordStep(target, { kind: "tool_result", event });
      break;
    }
    case "file_changes": {
      applyChangeCard(event);
      break;
    }
    case "hook_result": {
      const hookUsage = usageOfMeta(event.meta);
      const used = hookUsage?.prompt || hookUsage?.completion || hookUsage?.total;
      if (hookUsage && used) {
        target.hookCalls += 1;
        target.hookUsage.prompt += hookUsage.prompt ?? 0;
        target.hookUsage.completion += hookUsage.completion ?? 0;
        target.hookUsage.cached += hookUsage.cached ?? 0;
      }
      if (event.decision === "feedback" || event.decision === "block" || event.decision === "warn") {
        endText(target);
        const detail = event.summary ? `：${event.summary}` : "";
        const tokens = hookUsage ? usageTokens(hookUsage) : "";
        const cost = tokens ? `（${tokens}）` : "";
        recordStep(target, {
          kind: "notice",
          text: `🪝 ${event.hook ?? "hook"} ${event.decision}${detail}${cost}`,
          tone: event.decision === "block" ? "error" : "hook",
        });
      }
      break;
    }
    case "notice": {
      endText(target);
      recordStep(target, { kind: "notice", text: event.text ?? "", tone: "info" });
      break;
    }
    case "router_decision": {
      if (event.selected?.length) target.routerSelected = event.selected;
      break;
    }
    case "context_compacted": {
      endText(target);
      const counts =
        typeof event.before === "number" && typeof event.after === "number"
          ? `（${event.before} → ${event.after} 条）`
          : "";
      recordStep(target, { kind: "notice", text: `🗜️ 上下文已压缩${counts}，粘性规则保留`, tone: "info" });
      break;
    }
    case "task_wait": {
      endText(target);
      const pending = event.pending ?? [];
      const minutes = event.timeoutS ? `（最多 ${Math.round(event.timeoutS / 60)} 分钟）` : "";
      const names = pending.map(
        (item) => `- \`task:${String(item["taskId"] ?? "")}\` ${String(item["label"] ?? "")}`,
      );
      const text = `⏳ 等待 ${pending.length} 个后台任务${minutes}${names.length ? `\n\n${names.join("\n")}` : ""}`;
      recordStep(target, { kind: "notice", text, tone: "info", cancelAction: true });
      break;
    }
    case "task_wake":
    case "task_done": {
      const tasks: Array<Record<string, unknown>> =
        event.tasks ?? (event.taskId ? [event as unknown as Record<string, unknown>] : []);
      for (const item of tasks) {
        const id = String(item["taskId"] ?? "");
        if (!id || target.shownTasks.has(id)) continue;
        target.shownTasks.add(id);
        recordStep(target, { kind: "task", task: item });
      }
      break;
    }
    case "blocked": {
      endText(target);
      recordStep(target, { kind: "notice", text: `⛔ ${event.hook ?? "hook"}：${event.message ?? ""}`, tone: "error" });
      break;
    }
    case "error": {
      endText(target);
      recordStep(target, { kind: "notice", text: `❌ ${event.message ?? "未知错误"}`, tone: "error" });
      break;
    }
    case "done": {
      if (event.model) target.modelLabel = event.model;
      target.done = true;
      if (typeof event.steps === "number" && event.steps > 0) target.stepCount = event.steps;
      endText(target);
      refreshStepSummary(target);
      collapseStepGroup(target);
      appendFooter(target, event);
      setStatus(null);
      setRunning(false);
      break;
    }
    default:
      // llm.response 等内部事件不直接渲染
      break;
  }
}

// ---------------------------------------------------------------- 会话列表 / 附件 / 上下文补全

function formatRelativeTime(ms?: number): string {
  if (!ms) return "";
  const diff = Date.now() - ms;
  if (diff < 60_000) return "刚刚";
  if (diff < 3_600_000) return `${Math.max(1, Math.round(diff / 60_000))} 分钟前`;
  if (diff < 86_400_000) return `${Math.max(1, Math.round(diff / 3_600_000))} 小时前`;
  const date = new Date(ms);
  return `${date.getMonth() + 1}/${date.getDate()}`;
}

function renderSessionTitle(): void {
  const title = sessionTitle || DEFAULT_SESSION_TITLE;
  sessionTitleBtn.textContent = title;
  sessionTitleBtn.title = `当前会话：${title}（点击打开会话列表）`;
}

function closeSessionsPanel(): void {
  sessionsPanelEl.classList.add("hidden");
}

function renderSessions(): void {
  sessionsListEl.replaceChildren();
  if (sessions.length === 0) {
    sessionsListEl.append(el("div", "sessions-empty", "还没有会话，发送一条消息即可创建。"));
    return;
  }
  for (const session of sessions) {
    const row = el(
      "div",
      `session-item${session.conversationId === activeSessionId ? " active" : ""}`,
    );
    const main = el("button", "session-main");
    main.type = "button";
    main.title = session.preview || session.title;
    const titleRow = el("div", "session-title-row");
    if (session.running) titleRow.append(el("span", "session-running", "●"));
    if (renamingSessionId === session.conversationId) {
      const input = document.createElement("input");
      input.className = "session-rename-input";
      input.value = session.title;
      input.addEventListener("click", (event) => event.stopPropagation());
      input.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          const value = input.value.trim();
          if (value) {
            post({ type: "renameSession", conversationId: session.conversationId, title: value });
          }
          renamingSessionId = "";
          renderSessions();
        } else if (event.key === "Escape") {
          renamingSessionId = "";
          renderSessions();
        }
      });
      input.addEventListener("blur", () => {
        if (renamingSessionId !== session.conversationId) return;
        const value = input.value.trim();
        if (value && value !== session.title) {
          post({ type: "renameSession", conversationId: session.conversationId, title: value });
        }
        renamingSessionId = "";
        renderSessions();
      });
      titleRow.append(input);
      queueMicrotask(() => {
        input.focus();
        input.select();
      });
    } else {
      titleRow.append(el("span", "session-title", session.title || DEFAULT_SESSION_TITLE));
    }
    const metaBits: string[] = [];
    if (typeof session.turnCount === "number" && session.turnCount > 0) {
      metaBits.push(`${session.turnCount} 轮`);
    }
    if (session.running) metaBits.push("运行中");
    const when = formatRelativeTime(session.updatedMs);
    if (when) metaBits.push(when);
    main.append(titleRow, el("div", "session-meta", metaBits.join(" · ")));
    if (session.preview) {
      main.append(el("div", "session-preview", truncate(session.preview, 80)));
    }
    main.addEventListener("click", () => {
      closeSessionsPanel();
      post({ type: "switchSession", conversationId: session.conversationId });
    });

    const actions = el("div", "session-actions");
    const renameBtn = el("button", "icon-btn session-action", "✎");
    renameBtn.type = "button";
    renameBtn.title = "重命名";
    renameBtn.addEventListener("click", (event) => {
      event.stopPropagation();
      renamingSessionId = session.conversationId;
      pendingDeleteId = "";
      renderSessions();
    });
    const deleting = pendingDeleteId === session.conversationId;
    const deleteBtn = el("button", `icon-btn session-action${deleting ? " danger" : ""}`, deleting ? "确认删除" : "🗑");
    deleteBtn.type = "button";
    deleteBtn.title = "删除会话";
    deleteBtn.addEventListener("click", (event) => {
      event.stopPropagation();
      if (pendingDeleteId === session.conversationId) {
        if (pendingDeleteTimer) window.clearTimeout(pendingDeleteTimer);
        pendingDeleteId = "";
        post({ type: "deleteSession", conversationId: session.conversationId });
        renderSessions();
        return;
      }
      pendingDeleteId = session.conversationId;
      if (pendingDeleteTimer) window.clearTimeout(pendingDeleteTimer);
      pendingDeleteTimer = window.setTimeout(() => {
        pendingDeleteId = "";
        renderSessions();
      }, 3000);
      renderSessions();
    });
    actions.append(renameBtn, deleteBtn);
    row.append(main, actions);
    sessionsListEl.append(row);
  }
}

function applySessions(incoming: SessionSummary[], activeId: string): void {
  sessions = incoming;
  if (activeId) activeSessionId = activeId;
  const active = sessions.find((item) => item.conversationId === activeSessionId);
  if (active?.title) sessionTitle = active.title;
  renderSessions();
  renderSessionTitle();
}

function renderPendingAttachments(): void {
  if (pendingAttachments.length === 0) {
    attachmentsBarEl.classList.add("hidden");
    attachmentsBarEl.replaceChildren();
    return;
  }
  attachmentsBarEl.replaceChildren();
  pendingAttachments.forEach((item, index) => {
    const chip = el("div", "attachment-chip");
    if (item.kind === "image" && item.dataUrl) {
      const image = document.createElement("img");
      image.src = item.dataUrl;
      image.className = "attachment-thumb";
      image.alt = item.name ?? "image";
      chip.append(image);
    }
    chip.append(el("span", "attachment-name", attachmentLabel(item)));
    const remove = el("button", "attachment-remove", "×");
    remove.type = "button";
    remove.title = "移除附件";
    remove.addEventListener("click", () => {
      pendingAttachments.splice(index, 1);
      renderPendingAttachments();
    });
    chip.append(remove);
    attachmentsBarEl.append(chip);
  });
  attachmentsBarEl.classList.remove("hidden");
}

function currentHashToken(): { query: string; start: number; end: number } | undefined {
  const position = inputEl.selectionStart ?? inputEl.value.length;
  const before = inputEl.value.slice(0, position);
  const match = /(?:^|\s)#([^\s#]*)$/.exec(before);
  if (!match) return undefined;
  const query = match[1] ?? "";
  return { query, start: position - query.length - 1, end: position };
}

function hideContextMenu(): void {
  contextItems = [];
  contextIndex = -1;
  contextTokenRange = undefined;
  contextMenuEl.classList.add("hidden");
  contextMenuEl.replaceChildren();
}

function showContextMenu(items: Array<{ path: string; label: string }>): void {
  contextItems = items;
  contextIndex = items.length > 0 ? 0 : -1;
  contextMenuEl.replaceChildren();
  if (items.length === 0) {
    contextMenuEl.classList.add("hidden");
    return;
  }
  items.forEach((item, index) => {
    const row = el("button", `context-item${index === 0 ? " active" : ""}`);
    row.type = "button";
    row.append(
      el("span", "context-item-path", `#${item.path}`),
      el("span", "context-item-label", item.label === item.path ? "" : item.label),
    );
    row.addEventListener("mousedown", (event) => {
      event.preventDefault();
      chooseContext(index);
    });
    contextMenuEl.append(row);
  });
  contextMenuEl.classList.remove("hidden");
}

function chooseContext(index: number): void {
  const item = contextItems[index];
  if (!item) return;
  const insert = `#${item.path} `;
  const range = contextTokenRange;
  if (range) {
    inputEl.value = inputEl.value.slice(0, range.start) + insert + inputEl.value.slice(range.end);
    const caret = range.start + insert.length;
    inputEl.selectionStart = inputEl.selectionEnd = caret;
  } else {
    inputEl.value = `${inputEl.value}${insert}`;
  }
  hideContextMenu();
  autosize();
  inputEl.focus();
}

function moveContext(delta: number): void {
  if (contextItems.length === 0) return;
  contextIndex = (contextIndex + delta + contextItems.length) % contextItems.length;
  const rows = contextMenuEl.querySelectorAll(".context-item");
  rows.forEach((row, index) => row.classList.toggle("active", index === contextIndex));
  (rows[contextIndex] as HTMLElement | undefined)?.scrollIntoView({ block: "nearest" });
}

function maybeSuggestContext(): void {
  const token = currentHashToken();
  if (!token) {
    hideContextMenu();
    return;
  }
  const requestId = String(++contextRequestSeq);
  contextTokenRange = { start: token.start, end: token.end };
  post({ type: "contextSuggest", requestId, query: token.query });
}

// ---------------------------------------------------------------- 初始化 / 重放

function renderTurn(record: TurnRecord, live = false): void {
  startTurn(record.prompt, record.attachments, live);
  for (const event of record.events) applyEvent(event);
}

function applyInit(message: Extract<HostMessage, { type: "init" }>): void {
  messagesEl.innerHTML = "";
  turn = undefined;
  changeCards.clear();
  reasoningWaiters.clear();
  refreshChangesBar();
  updateUiState(message);
  setTerminalRun(message.terminalRun ?? null);
  activeSessionId = message.conversationId;
  sessionTitle = message.title || DEFAULT_SESSION_TITLE;
  sessions = message.sessions ?? [];
  renamingSessionId = "";
  pendingDeleteId = "";
  renderSessions();
  renderSessionTitle();
  message.turns.forEach((record, index) => {
    // 只有最后一个且 run 还没结束的那一轮属于「正在运行」，默认展开步骤组。
    renderTurn(record, message.running && index === message.turns.length - 1);
  });
  setRunning(message.running);
  setStatus(message.running ? "运行中…" : null);
  if (message.turns.length === 0) showEmpty();
  scrollToBottom(true);
}

function applyReset(message: Extract<HostMessage, { type: "reset" }>): void {
  turn = undefined;
  changeCards.clear();
  reasoningWaiters.clear();
  refreshChangesBar();
  setRunning(false);
  setStatus(null);
  updateUiState(message);
  setTerminalRun(null);
  activeSessionId = message.conversationId;
  if (message.title) sessionTitle = message.title;
  renderSessionTitle();
  showEmpty();
  autoScroll = true;
  inputEl.focus();
}

window.addEventListener("message", (event: MessageEvent) => {
  const message = event.data as HostMessage | undefined;
  if (!message || typeof message !== "object") return;
  switch (message.type) {
    case "init":
      applyInit(message);
      break;
    case "config":
      updateUiState(message);
      break;
    case "sessions":
      applySessions(message.sessions, message.activeConversationId);
      break;
    case "contextSuggestions":
      if (message.requestId === String(contextRequestSeq)) {
        showContextMenu(message.items ?? []);
      }
      break;
    case "turnStart":
      startTurn(message.prompt, message.attachments, true);
      autoScroll = true;
      scrollToBottom(true);
      break;
    case "event":
      applyEvent(message.event);
      break;
    case "reset":
      applyReset(message);
      break;
    case "notice":
      appendNotice(message.text, message.tone ?? "info");
      break;
    case "reasoningText":
      applyReasoningText(message.requestId, message.text);
      break;
    case "terminalRun":
      setTerminalRun(message.run);
      break;
  }
});

// ---------------------------------------------------------------- 输入 / 按钮

function autosize(): void {
  inputEl.style.height = "auto";
  inputEl.style.height = `${Math.min(inputEl.scrollHeight, 200)}px`;
}

function submit(): void {
  const text = inputEl.value.trim();
  if ((!text && pendingAttachments.length === 0) || running) return;
  hideContextMenu();
  const attachments = pendingAttachments.slice();
  inputEl.value = "";
  pendingAttachments = [];
  renderPendingAttachments();
  autosize();
  autoScroll = true;
  post({ type: "send", text, attachments });
  inputEl.focus();
}

composerEl.addEventListener("submit", (event) => {
  event.preventDefault();
  submit();
});

inputEl.addEventListener("keydown", (event) => {
  if (!contextMenuEl.classList.contains("hidden") && contextItems.length > 0) {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      moveContext(1);
      return;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      moveContext(-1);
      return;
    }
    if (event.key === "Enter" || event.key === "Tab") {
      event.preventDefault();
      chooseContext(contextIndex);
      return;
    }
    if (event.key === "Escape") {
      event.preventDefault();
      hideContextMenu();
      return;
    }
  }
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    submit();
  }
});

inputEl.addEventListener("input", () => {
  autosize();
  maybeSuggestContext();
});

// 粘贴图片（截图 / 剪贴板图片）：转成 data URL 作为图片附件。
inputEl.addEventListener("paste", (event) => {
  const data = event.clipboardData;
  if (!data) return;
  const files: File[] = [];
  for (let index = 0; index < data.items.length; index += 1) {
    const item = data.items[index];
    if (!item || !item.type.startsWith("image/")) continue;
    const file = item.getAsFile();
    if (file) files.push(file);
  }
  if (files.length === 0) return;
  event.preventDefault();
  files.forEach((file, index) => {
    const reader = new FileReader();
    reader.onload = () => {
      const dataUrl = typeof reader.result === "string" ? reader.result : "";
      if (!dataUrl) return;
      const extension = (file.type.split("/")[1] ?? "png")
        .replace("+xml", "")
        .replace("jpeg", "jpg");
      const name =
        file.name && file.name !== "image.png"
          ? file.name
          : `pasted-${Date.now()}-${index + 1}.${extension}`;
      pendingAttachments.push({ kind: "image", name, mimeType: file.type, dataUrl });
      renderPendingAttachments();
    };
    reader.readAsDataURL(file);
  });
});

stopBtn.addEventListener("click", () => post({ type: "cancel" }));

terminalToggleBtn.addEventListener("click", () => {
  terminalOutputExpanded = !terminalOutputExpanded;
  renderTerminalBar();
});
terminalRevealBtn.addEventListener("click", () => post({ type: "revealTerminal" }));
terminalStopBtn.addEventListener("click", () => post({ type: "interruptTerminal" }));

window.setInterval(() => {
  if (terminalRun?.running) terminalElapsedEl.textContent = formatElapsed(Date.now() - terminalRun.startedAt);
}, 1000);

newBtn.addEventListener("click", () => {
  closeSessionsPanel();
  post({ type: "newConversation" });
});

function toggleSessionsPanel(): void {
  sessionsPanelEl.classList.toggle("hidden");
  if (!sessionsPanelEl.classList.contains("hidden")) renderSessions();
}

sessionTitleBtn.addEventListener("click", toggleSessionsPanel);
sessionsCloseBtn.addEventListener("click", closeSessionsPanel);

bannerBtn.addEventListener("click", () => {
  post({ type: "command", name: "promptbookCopilot.setApiKey" });
});

// 代码块复制、外链打开（事件委托）
messagesEl.addEventListener("click", (event) => {
  const target = event.target as HTMLElement | null;
  if (!target) return;

  const copyBtn = target.closest("[data-copy]") as HTMLButtonElement | null;
  if (copyBtn) {
    const block = copyBtn.closest(".code-block");
    const code = block?.querySelector("pre code");
    const text = code?.textContent ?? "";
    void navigator.clipboard
      .writeText(text)
      .then(() => {
        copyBtn.textContent = "已复制";
        window.setTimeout(() => {
          copyBtn.textContent = "复制";
        }, 1200);
      })
      .catch(() => {
        copyBtn.textContent = "复制失败";
      });
    return;
  }

  const anchor = target.closest("a[href]") as HTMLAnchorElement | null;
  if (anchor) {
    event.preventDefault();
    post({ type: "openExternal", url: anchor.getAttribute("href") ?? "" });
  }
});

// 启动：先显示空状态，再向扩展要完整会话状态
renderSessionTitle();
renderPendingAttachments();
showEmpty();
post({ type: "ready" });
inputEl.focus();
