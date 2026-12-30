import { randomUUID } from "node:crypto";
import * as path from "node:path";
import * as vscode from "vscode";

import { resolveChangeBatch, revealSessionTerminal, sealChangeBatch } from "../rpc/hostTools";
import type { CoreSupervisor } from "../rpc/supervisor";
import {
  buildWorkspaceContext,
  resolveHashAttachments,
  suggestContext,
} from "./context";
import { DEFAULT_SESSION_TITLE, HISTORY_LIMIT, MAX_TURNS } from "./protocol";
import type {
  Attachment,
  ChatEvent,
  FileChange,
  HostMessage,
  SessionSummary,
  TerminalRunState,
  TurnRecord,
  UiState,
} from "./protocol";

/** 流式 delta 的合并窗口：避免每个 token 都跨一次 webview 通道。 */
const DELTA_FLUSH_MS = 50;
/** 空闲看门狗：后台任务可能 park 很久，按「多久没有任何事件」判定，而不是总时长。 */
const GUARD_IDLE_MS = 30 * 60_000;

interface ActiveRun {
  runId: string;
  prompt: string;
  turn: TurnRecord;
  answerText: string;
  reasoningText: string;
  pendingDelta: string;
  pendingReasoning: string;
  session: SessionRuntime;
  deltaTimer?: NodeJS.Timeout;
  reasoningTimer?: NodeJS.Timeout;
  guardTimer?: NodeJS.Timeout;
}

/** 一个会话的运行时状态：切换会话时保留在内存里，可并发运行。 */
interface SessionRuntime {
  conversationId: string;
  title: string;
  turns: TurnRecord[];
  history: Array<{ role: "user" | "assistant"; content: string; reasoning_content?: string }>;
  run?: ActiveRun;
  /** 每张变更卡片对应的 `file_changes` 事件（按 batchId 索引）。 */
  changeEvents: Map<string, ChatEvent>;
  lastPrompt: string;
  persisted: boolean;
  loaded: boolean;
  updatedMs: number;
}

/**
 * 会话与运行的编排层：与 UI 传输方式解耦。
 *
 * - 主持多会话（新建 / 切换 / 重命名 / 删除 / 并发运行）；
 * - 订阅内核 `chat.event`，按 runId 路由到各自会话；
 * - Webview 重新加载时用 `initMessage()` 完整重放当前会话。
 */
export class ChatController implements vscode.Disposable {
  private conversationId: string = "";
  private readonly sessions = new Map<string, SessionRuntime>();
  private readonly runByRunId = new Map<string, ActiveRun>();
  /** 磁盘已知会话摘要（来自 `session.list`，内存会话会覆盖它）。 */
  private knownSessions = new Map<string, SessionSummary>();
  /** 各会话终端里正在运行的前台命令（归一化 conversationId → 状态）。 */
  private readonly terminalRuns = new Map<string, TerminalRunState>();
  private post?: (message: HostMessage) => void;
  private readonly notificationSub: vscode.Disposable;

  constructor(
    private readonly supervisor: CoreSupervisor,
    private readonly log: vscode.LogOutputChannel,
    private readonly uiState: () => UiState,
    /** 内核启动失败时的回调（给「缺 Python 依赖 → 安装依赖」提供入口）。 */
    private readonly onKernelStartupError?: (error: unknown) => void,
  ) {
    this.createSession(randomUUID(), { activate: true, loaded: true });
    this.notificationSub = supervisor.onNotification.event(({ method, params }) => {
      if (method !== "chat.event") return;
      const event = params as ChatEvent;
      const run = this.runByRunId.get(event.runId);
      if (!run) return;
      this.handleEvent(run.session, run, event);
    });
  }

  attach(post: (message: HostMessage) => void): void {
    this.post = post;
  }

  detach(): void {
    this.post = undefined;
  }

  get currentConversationId(): string {
    return this.conversationId;
  }

  get promptForInspect(): string {
    return this.active()?.lastPrompt ?? "";
  }

  get activeRunId(): string {
    return this.active()?.run?.runId ?? "";
  }

  get isRunning(): boolean {
    return this.active()?.run !== undefined;
  }

  initMessage(): HostMessage {
    const session = this.active();
    return {
      type: "init",
      conversationId: this.conversationId,
      title: session?.title ?? DEFAULT_SESSION_TITLE,
      running: this.isRunning,
      turns: session?.turns ?? [],
      sessions: this.sessionSummaries(),
      terminalRun: this.terminalRuns.get(terminalStateKey(this.conversationId)) ?? null,
      ...this.uiState(),
    };
  }

  sendInit(): void {
    this.post?.(this.initMessage());
    void this.refreshSessions();
  }

  refreshConfig(): void {
    this.post?.({ type: "config", ...this.uiState() });
  }

  // ---------------------------------------------------------------- 会话状态

  private active(): SessionRuntime | undefined {
    return this.sessions.get(this.conversationId);
  }

  private createSession(
    conversationId: string,
    options: { title?: string; activate?: boolean; loaded?: boolean; persisted?: boolean } = {},
  ): SessionRuntime {
    const existing = this.sessions.get(conversationId);
    if (existing) {
      if (options.title) existing.title = options.title;
      if (options.activate) this.conversationId = conversationId;
      return existing;
    }
    const session: SessionRuntime = {
      conversationId,
      title: options.title ?? DEFAULT_SESSION_TITLE,
      turns: [],
      history: [],
      changeEvents: new Map(),
      lastPrompt: "",
      persisted: options.persisted ?? false,
      loaded: options.loaded ?? false,
      updatedMs: Date.now(),
    };
    this.sessions.set(conversationId, session);
    if (options.activate) this.conversationId = conversationId;
    return session;
  }

  private sessionSummaries(): SessionSummary[] {
    const merged = new Map<string, SessionSummary>();
    for (const [id, item] of this.knownSessions) merged.set(id, { ...item });
    for (const session of this.sessions.values()) {
      const existing = merged.get(session.conversationId);
      const lastPrompt = session.turns[session.turns.length - 1]?.prompt ?? "";
      merged.set(session.conversationId, {
        conversationId: session.conversationId,
        title: session.title || existing?.title || DEFAULT_SESSION_TITLE,
        preview: existing?.preview ?? lastPrompt,
        turnCount: session.turns.length || existing?.turnCount || 0,
        agent: existing?.agent,
        model: existing?.model,
        createdAt: existing?.createdAt,
        updatedAt: existing?.updatedAt,
        updatedMs: session.updatedMs || existing?.updatedMs,
        running: session.run !== undefined,
      });
    }
    return [...merged.values()].sort((left, right) => {
      const runningDiff = Number(Boolean(right.running)) - Number(Boolean(left.running));
      if (runningDiff !== 0) return runningDiff;
      return (right.updatedMs ?? 0) - (left.updatedMs ?? 0);
    });
  }

  private broadcastSessions(): void {
    this.post?.({
      type: "sessions",
      sessions: this.sessionSummaries(),
      activeConversationId: this.conversationId,
    });
  }

  async refreshSessions(): Promise<void> {
    try {
      const peer = await this.supervisor.ensure();
      const result = await peer.request<{
        ok: boolean;
        sessions?: SessionSummary[];
        reason?: string;
      }>("session.list", {});
      if (!result.ok || !Array.isArray(result.sessions)) return;
      const map = new Map<string, SessionSummary>();
      for (const item of result.sessions) {
        if (item && item.conversationId) map.set(item.conversationId, item);
      }
      this.knownSessions = map;
      this.broadcastSessions();
    } catch (error) {
      this.log.debug(
        `读取会话列表失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async newConversation(): Promise<void> {
    const id = randomUUID();
    this.createSession(id, { activate: true, loaded: true });
    this.post?.(this.initMessage());
    this.log.info(`已新建会话：${id}`);
  }

  async switchSession(conversationId: string): Promise<void> {
    const target = conversationId.trim();
    if (!target || target === this.conversationId) return;
    let session = this.sessions.get(target);
    if (!session) {
      session = this.createSession(target, { loaded: false, persisted: true });
    }
    if (!session.loaded) {
      try {
        const peer = await this.supervisor.ensure();
        const result = await peer.request<{
          ok: boolean;
          reason?: string;
          title?: string;
          turns?: TurnRecord[];
          history?: Array<{ role: "user" | "assistant"; content: string; reasoning_content?: string }>;
          turnCount?: number;
        }>("session.load", { conversationId: target });
        if (!result.ok) {
          this.sessions.delete(target);
          this.post?.({
            type: "notice",
            tone: "warn",
            text: `无法打开会话：${result.reason ?? "未知原因"}`,
          });
          return;
        }
        session.title = result.title || DEFAULT_SESSION_TITLE;
        session.turns = result.turns ?? [];
        session.history = result.history ?? [];
        session.loaded = true;
        session.persisted = true;
        session.updatedMs = Date.now();
      } catch (error) {
        this.sessions.delete(target);
        this.post?.({
          type: "notice",
          tone: "error",
          text: `加载会话失败：${error instanceof Error ? error.message : String(error)}`,
        });
        return;
      }
    }
    this.conversationId = target;
    this.post?.(this.initMessage());
    this.log.info(`已切换到会话：${target}`);
  }

  /** Webview 展开某条思考卡片时，按 locator 回内核懒加载 reasoning 正文。 */
  async loadReasoning(conversationId: string, locator: string): Promise<string> {
    try {
      const peer = await this.supervisor.ensure();
      const result = await peer.request<{ ok: boolean; text?: string; reason?: string }>(
        "session.reasoning",
        { conversationId: conversationId || this.conversationId, locator },
      );
      return result.ok ? result.text ?? "" : "";
    } catch (error) {
      this.log.debug(
        `加载思考过程失败：${error instanceof Error ? error.message : String(error)}`,
      );
      return "";
    }
  }

  async renameSession(conversationId: string, title: string): Promise<void> {
    const target = conversationId.trim();
    const cleaned = title.trim();
    if (!target || !cleaned) return;
    const session = this.sessions.get(target);
    if (session) session.title = cleaned;
    const known = this.knownSessions.get(target);
    if (known) known.title = cleaned;
    this.broadcastSessions();
    try {
      const peer = await this.supervisor.ensure();
      const result = await peer.request<{ ok: boolean; reason?: string }>("session.rename", {
        conversationId: target,
        title: cleaned,
      });
      if (!result.ok) {
        this.log.warn(`重命名会话失败：${result.reason ?? "未知原因"}`);
      } else if (session) {
        session.persisted = true;
      }
    } catch (error) {
      this.log.warn(
        `重命名会话失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async deleteSession(conversationId: string): Promise<void> {
    const target = conversationId.trim();
    if (!target) return;
    const session = this.sessions.get(target);
    if (session?.run) {
      await this.cancel(session.run.runId);
    }
    try {
      const peer = await this.supervisor.ensure();
      const result = await peer.request<{ ok: boolean; reason?: string }>("session.delete", {
        conversationId: target,
      });
      if (!result.ok) {
        this.post?.({
          type: "notice",
          tone: "warn",
          text: `无法删除会话：${result.reason ?? "未知原因"}`,
        });
        return;
      }
    } catch (error) {
      this.post?.({
        type: "notice",
        tone: "error",
        text: `删除会话失败：${error instanceof Error ? error.message : String(error)}`,
      });
      return;
    }
    sealChangeBatch(target);
    this.sessions.delete(target);
    this.knownSessions.delete(target);
    if (this.conversationId === target) {
      const next = this.sessionSummaries().find((item) => item.conversationId !== target);
      if (next) {
        this.conversationId = "";
        await this.switchSession(next.conversationId);
      } else {
        await this.newConversation();
      }
    } else {
      this.broadcastSessions();
    }
    this.log.info(`已删除会话：${target}`);
  }

  suggestContext(query: string): Promise<Array<{ path: string; label: string }>> {
    return suggestContext(query);
  }

  // ---------------------------------------------------------------- 变更卡片

  /**
   * 宿主写 / 删文件已经落盘：把变更挂到对应会话当前轮次的变更卡片上。
   *
   * 对齐 GitHub Copilot Chat：写入默认直接生效，卡片只用于事后审阅；
   * Keep 只清待审阅状态，Undo 才会在宿主侧回滚到批次前快照。
   */
  publishChanges(batchId: string, changes: FileChange[], conversationId?: string): void {
    const session =
      (conversationId ? this.sessions.get(conversationId) : undefined) ?? this.active();
    if (!session) return;
    let event = session.changeEvents.get(batchId);
    if (!event) {
      const turn = session.run?.turn ?? session.turns[session.turns.length - 1];
      if (!turn) {
        this.log.warn(`没有可挂载变更卡片的轮次：${batchId}`);
        return;
      }
      event = { runId: session.run?.runId ?? "", kind: "file_changes", batchId, changes: [] };
      session.changeEvents.set(batchId, event);
      turn.events.push(event);
    }
    event.changes = changes.map((item) => ({ ...item }));
    if (session.conversationId === this.conversationId) {
      this.post?.({ type: "event", event: this.snapshotChanges(event) });
    }
  }

  // ---------------------------------------------------------------- 会话终端条

  /** 宿主上报会话终端前台命令的开始 / 输出更新 / 结束（结束态保留；`null` 才清空）。 */
  publishTerminalRun(run: TerminalRunState | null, conversationId?: string): void {
    const key = terminalStateKey(conversationId ?? run?.conversationId ?? "");
    if (run) this.terminalRuns.set(key, run);
    else this.terminalRuns.delete(key);
    if (key !== terminalStateKey(this.conversationId)) return;
    this.post?.({ type: "terminalRun", run });
  }

  /** 顶部终端条的「终止」：向该会话终端发 Ctrl-C，只中断这条前台命令（Run 继续）。 */
  async interruptTerminal(): Promise<void> {
    try {
      const peer = await this.supervisor.ensure();
      const result = await peer.request<{ interrupted?: boolean; reason?: string }>(
        "host.terminal.interrupt",
        { conversationId: this.conversationId },
      );
      if (!result.interrupted) {
        this.post?.({
          type: "notice",
          tone: "info",
          text: result.reason ?? "没有正在执行的命令。",
        });
      }
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      this.log.warn(`中断终端失败：${detail}`);
      this.post?.({ type: "notice", tone: "warn", text: `中断终端失败：${detail}` });
    }
  }

  /** 顶部终端条的「打开终端」：用户点名才显式显示该会话终端。 */
  revealTerminal(): void {
    if (!revealSessionTerminal(this.conversationId)) {
      this.post?.({ type: "notice", tone: "info", text: "当前会话没有可显示的终端。" });
    }
  }

  /** Webview 点击 Keep / Undo：Keep 清状态，Undo 回滚到批次前快照。 */
  async decideChange(batchId: string, action: "keep" | "undo"): Promise<void> {
    const result = await resolveChangeBatch(batchId, action, this);
    const session = this.findSessionByBatch(batchId) ?? this.active();
    const isActive = session?.conversationId === this.conversationId;
    if (!result.ok) {
      if (result.reason === "missing") {
        this.log.warn(`变更批次已失效，无法 ${action}：${batchId}`);
        if (isActive) {
          this.post?.({
            type: "notice",
            tone: "warn",
            text: "这批变更记录已失效（扩展可能已重载），无法撤销。",
          });
          const event = session?.changeEvents.get(batchId);
          if (event) this.post?.({ type: "event", event: this.snapshotChanges(event) });
        }
      }
      return;
    }
    this.log.info(
      action === "keep"
        ? `已保留变更批次 ${batchId}（${session?.changeEvents.get(batchId)?.changes?.length ?? 0} 个文件）`
        : `已撤销变更批次 ${batchId}：reverted=[${result.reverted.join(", ")}] skipped=[${result.skipped.join(", ")}]`,
    );
    if (action !== "undo" || result.skipped.length === 0 || !isActive) return;
    // 撤销可能只成功一部分（文件在此后又被修改过）：明确告知，不静默吞掉。
    this.post?.({
      type: "notice",
      tone: "warn",
      text:
        `已撤销 ${result.reverted.length} 个文件；以下文件在此后被修改过，未撤销：` +
        result.skipped.map((item) => `\`${item}\``).join("、") +
        "（请先保存/关闭编辑器里的未保存改动，再重试）。",
    });
  }

  private findSessionByBatch(batchId: string): SessionRuntime | undefined {
    for (const session of this.sessions.values()) {
      if (session.changeEvents.has(batchId)) return session;
    }
    return undefined;
  }

  private snapshotChanges(event: ChatEvent): ChatEvent {
    return { ...event, changes: (event.changes ?? []).map((item) => ({ ...item })) };
  }

  /** 用户发来一条消息：立即返回，循环在内核独立线程里跑。 */
  async send(text: string, attachments: Attachment[] = []): Promise<void> {
    const prompt = text.trim();
    if (!prompt && attachments.length === 0) return;
    const session = this.active();
    if (!session) return;
    if (session.run) {
      this.log.info("该会话已有运行中的任务，忽略新的发送请求");
      return;
    }

    if (!session.title || session.title === DEFAULT_SESSION_TITLE) {
      const derived = prompt
        .split("\n")
        .map((line) => line.trim())
        .find(Boolean);
      if (derived) session.title = derived.slice(0, 60);
    }
    session.lastPrompt = prompt;
    const runId = randomUUID();
    const turn: TurnRecord = {
      prompt,
      events: [],
      attachments: attachments.length ? attachments.map((item) => ({ ...item })) : undefined,
    };
    session.turns.push(turn);
    if (session.turns.length > MAX_TURNS) session.turns.splice(0, session.turns.length - MAX_TURNS);

    const run: ActiveRun = {
      runId,
      prompt,
      turn,
      answerText: "",
      reasoningText: "",
      pendingDelta: "",
      pendingReasoning: "",
      session,
    };
    session.run = run;
    session.updatedMs = Date.now();
    this.runByRunId.set(runId, run);
    this.armGuard(run);
    this.post?.({ type: "turnStart", prompt, attachments: turn.attachments });
    this.broadcastSessions();

    let peer;
    try {
      peer = await this.supervisor.ensure();
    } catch (error) {
      this.failRun(run, `内核未启动：${error instanceof Error ? error.message : String(error)}`);
      this.onKernelStartupError?.(error);
      return;
    }

    try {
      const [workspaceContext, hashAttachments] = await Promise.all([
        buildWorkspaceContext(),
        resolveHashAttachments(prompt),
      ]);
      const merged = dedupeAttachments([...(turn.attachments ?? []), ...hashAttachments]);
      if (merged.length > 0) turn.attachments = merged;
      await peer.request("chat.start", {
        runId,
        prompt,
        conversationId: session.conversationId,
        history: session.history.slice(-HISTORY_LIMIT),
        historyLength: session.history.length,
        agent: vscode.workspace.getConfiguration("promptbookCopilot").get<string>("agent") ?? "default",
        workingSet: activeWorkingSet(),
        workspaceContext,
        attachments: merged,
        title: session.title,
      });
      session.persisted = true;
      session.updatedMs = Date.now();
      this.broadcastSessions();
      void this.refreshSessions();
    } catch (error) {
      this.failRun(run, error instanceof Error ? error.message : String(error));
    }
  }

  /** 终止当前（或指定）运行；与后台任务一起停是内核的默认语义。 */
  async cancel(runId?: string): Promise<{ cancelled?: boolean; tasksCancelled?: string[] }> {
    const explicit = runId?.trim() ?? "";
    const targetRun = explicit ? this.runByRunId.get(explicit) : this.active()?.run;
    const target = explicit || targetRun?.runId || "";
    // 取消只停循环 / 后台任务；已落盘的写入保持默认保留，仍可由变更卡片 Undo。
    try {
      const peer = await this.supervisor.ensure();
      const result = await peer.request<{ cancelled?: boolean; tasksCancelled?: string[] }>(
        "chat.cancel",
        { runId: target },
      );
      if (result.cancelled === false && targetRun) {
        this.failRun(targetRun, "内核里已经没有正在运行的该轮任务（可能已结束），已结束等待。");
      }
      return result;
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      this.log.warn(`取消失败：${detail}`);
      if (targetRun) this.failRun(targetRun, `取消失败：${detail}`);
      return {};
    }
  }

  /** 命令「续跑上次任务」成功后的状态接管。 */
  adoptResume(conversationId: string): void {
    const target = conversationId.trim() || this.conversationId;
    const session = this.createSession(target, {
      activate: true,
      loaded: true,
      persisted: true,
    });
    if (session.run) {
      this.cancelRunOnly(session.run.runId);
      this.finishRun(session.run);
    }
    sealChangeBatch(target);
    session.turns = [];
    session.history = [];
    session.lastPrompt = "";
    session.changeEvents.clear();
    this.conversationId = target;
    this.post?.(this.initMessage());
    this.post?.({
      type: "notice",
      text: `已恢复会话 \`${target}\` 的上下文，输入「继续」从断点接着干。`,
      tone: "info",
    });
  }

  /** 内核因配置变更重启：进行中的运行不会再收到事件，明确收尾。 */
  abortForRestart(): void {
    for (const session of this.sessions.values()) {
      if (session.run) this.failRun(session.run, "内核已重启，本轮运行已中断。");
    }
  }

  dispose(): void {
    for (const session of this.sessions.values()) {
      if (session.run) this.finishRun(session.run);
    }
    this.notificationSub.dispose();
  }

  // ---------------------------------------------------------------- 事件处理

  private handleEvent(session: SessionRuntime, run: ActiveRun, event: ChatEvent): void {
    if (event.kind === "reasoning") {
      const text = event.text ?? "";
      if (!text) return;
      run.reasoningText += text;
      run.pendingReasoning += text;
      if (!run.reasoningTimer) {
        run.reasoningTimer = setTimeout(() => this.flushReasoning(run), DELTA_FLUSH_MS);
      }
      this.armGuard(run);
      return;
    }
    if (event.kind === "delta") {
      const text = event.text ?? "";
      if (!text) return;
      this.flushReasoning(run);
      run.answerText += text;
      run.pendingDelta += text;
      if (!run.deltaTimer) {
        run.deltaTimer = setTimeout(() => this.flushDelta(run), DELTA_FLUSH_MS);
      }
      this.armGuard(run);
      return;
    }

    this.flushReasoning(run);
    this.flushDelta(run);
    this.pushEvent(run, event);
    this.armGuard(run);
    if (event.kind === "done") this.completeRun(run, event);
    else if (session.conversationId === this.conversationId && event.kind === "notice") {
      // notice 已通过 pushEvent 转发
    }
  }

  private flushReasoning(run: ActiveRun): void {
    if (run.reasoningTimer) {
      clearTimeout(run.reasoningTimer);
      run.reasoningTimer = undefined;
    }
    if (!run.pendingReasoning) return;
    const event: ChatEvent = {
      runId: run.runId,
      kind: "reasoning",
      text: run.pendingReasoning,
    };
    run.pendingReasoning = "";

    const last = run.turn.events[run.turn.events.length - 1];
    if (last && last.kind === "reasoning") {
      last.text = `${last.text ?? ""}${event.text ?? ""}`;
    } else {
      run.turn.events.push(event);
    }
    if (run.session.conversationId === this.conversationId) {
      this.post?.({ type: "event", event });
    }
  }

  private flushDelta(run: ActiveRun): void {
    if (run.deltaTimer) {
      clearTimeout(run.deltaTimer);
      run.deltaTimer = undefined;
    }
    if (!run.pendingDelta) return;
    const event: ChatEvent = { runId: run.runId, kind: "delta", text: run.pendingDelta };
    run.pendingDelta = "";

    const last = run.turn.events[run.turn.events.length - 1];
    if (last && last.kind === "delta") {
      last.text = `${last.text ?? ""}${event.text ?? ""}`;
    } else {
      run.turn.events.push(event);
    }
    if (run.session.conversationId === this.conversationId) {
      this.post?.({ type: "event", event });
    }
  }

  private pushEvent(run: ActiveRun, event: ChatEvent): void {
    run.turn.events.push(event);
    if (run.session.conversationId === this.conversationId) {
      this.post?.({ type: "event", event });
    }
  }

  private completeRun(run: ActiveRun, event: ChatEvent): void {
    const answer = run.answerText.trim();
    if (answer && (event.status === undefined || event.status === "ok")) {
      run.session.history.push({ role: "user", content: run.prompt });
      const assistant: { role: "assistant"; content: string; reasoning_content?: string } = {
        role: "assistant",
        content: answer,
      };
      const reasoning = run.reasoningText.trim();
      if (reasoning) assistant.reasoning_content = reasoning;
      run.session.history.push(assistant);
      run.session.history = run.session.history.slice(-HISTORY_LIMIT);
    }
    run.session.updatedMs = Date.now();
    this.finishRun(run);
    this.broadcastSessions();
  }

  private failRun(run: ActiveRun, detail: string, status = "error"): void {
    if (run.session.run !== run) return;
    this.flushReasoning(run);
    this.flushDelta(run);
    this.pushEvent(run, { runId: run.runId, kind: "error", message: detail });
    this.pushEvent(run, { runId: run.runId, kind: "done", status });
    run.session.updatedMs = Date.now();
    this.finishRun(run);
    this.broadcastSessions();
  }

  private finishRun(run: ActiveRun): void {
    if (run.deltaTimer) {
      clearTimeout(run.deltaTimer);
      run.deltaTimer = undefined;
    }
    if (run.reasoningTimer) {
      clearTimeout(run.reasoningTimer);
      run.reasoningTimer = undefined;
    }
    if (run.guardTimer) {
      clearTimeout(run.guardTimer);
      run.guardTimer = undefined;
    }
    this.runByRunId.delete(run.runId);
    if (run.session.run === run) run.session.run = undefined;
  }

  private armGuard(run: ActiveRun): void {
    if (run.guardTimer) clearTimeout(run.guardTimer);
    run.guardTimer = setTimeout(() => {
      if (run.session.run !== run) return;
      this.log.warn(`run ${run.runId} 超过 30 分钟没有事件，停止等待`);
      this.failRun(run, "长时间没有收到内核事件（30 分钟），已停止等待。", "timeout");
    }, GUARD_IDLE_MS);
  }

  private cancelRunOnly(runId: string): void {
    void this.supervisor
      .ensure()
      .then((peer) => peer.request("chat.cancel", { runId }, 15_000))
      .catch(() => undefined);
  }
}

/** 与宿主 hostTools.terminalKey 保持一致：空值归到 default。 */
function terminalStateKey(conversationId: string): string {
  return conversationId.trim() || "default";
}

/** 去重附件：图片保留全部；文件 / 选区按 kind + path/name 去重。 */
function dedupeAttachments(attachments: Attachment[]): Attachment[] {
  const seen = new Set<string>();
  const out: Attachment[] = [];
  for (const item of attachments) {
    const key =
      item.kind === "image"
        ? `image:${item.name ?? ""}:${(item.dataUrl ?? "").length}`
        : `${item.kind}:${item.path ?? item.name ?? ""}`;
    if (!item.kind) continue;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(item);
  }
  return out;
}

/** 当前编辑器可见文件作为 working set（按工作区相对路径去重，最多 10 个）。 */
export function activeWorkingSet(): string[] {
  const folder = vscode.workspace.workspaceFolders?.[0];
  if (!folder) return [];
  const root = path.resolve(folder.uri.fsPath);
  const active = vscode.window.activeTextEditor;
  const editors = active ? [active, ...vscode.window.visibleTextEditors] : vscode.window.visibleTextEditors;
  const out: string[] = [];
  for (const editor of editors) {
    if (editor.document.uri.scheme !== "file") continue;
    const relative = path.relative(root, editor.document.uri.fsPath).replace(/\\/g, "/");
    if (!relative || relative.startsWith("..") || path.isAbsolute(relative)) continue;
    if (!out.includes(relative)) out.push(relative);
    if (out.length >= 10) break;
  }
  return out;
}
