import { randomBytes } from "node:crypto";
import * as vscode from "vscode";

import { openChangeDiff } from "../rpc/hostTools";
import type { ChatController } from "./controller";
import type { HostMessage, WebviewMessage } from "./protocol";

/** Webview 只允许触发这些命令，避免前端任意执行 VS Code 命令。 */
const ALLOWED_COMMANDS = new Set([
  "promptbookCopilot.setApiKey",
  "promptbookCopilot.showRequest",
  "promptbookCopilot.showTranscript",
  "promptbookCopilot.openRequestLog",
  "promptbookCopilot.resumeSession",
  "promptbookCopilot.validateAgent",
  "promptbookCopilot.diagnostics",
]);

/**
 * 自建聊天壳：侧边栏 WebviewView（不依赖 GitHub Copilot / ChatParticipant）。
 *
 * 扩展侧只做两件事：生成带 CSP 的 HTML、在 Webview 与 ChatController 之间转发消息。
 */
export class ChatViewProvider implements vscode.WebviewViewProvider {
  static readonly viewId = "promptbookCopilot.chat";

  private view?: vscode.WebviewView;

  constructor(
    private readonly extensionUri: vscode.Uri,
    private readonly controller: ChatController,
    private readonly log: vscode.LogOutputChannel,
  ) {}

  resolveWebviewView(view: vscode.WebviewView): void {
    this.view = view;
    const mediaRoot = vscode.Uri.joinPath(this.extensionUri, "media");
    const outRoot = vscode.Uri.joinPath(this.extensionUri, "out");
    view.webview.options = {
      enableScripts: true,
      localResourceRoots: [mediaRoot, outRoot],
    };
    view.webview.html = this.renderHtml(view.webview, mediaRoot, outRoot);

    this.controller.attach((message) => this.post(message));

    const messageSub = view.webview.onDidReceiveMessage((raw: unknown) => {
      void this.handleMessage(raw as WebviewMessage).catch((error: unknown) => {
        this.log.error(
          `处理 webview 消息失败：${error instanceof Error ? error.stack ?? error.message : String(error)}`,
        );
      });
    });

    view.onDidDispose(() => {
      messageSub.dispose();
      this.controller.detach();
      if (this.view === view) this.view = undefined;
    });
  }

  private post(message: HostMessage): void {
    const view = this.view;
    if (!view) return;
    void view.webview.postMessage(message).then(undefined, (error: unknown) => {
      this.log.warn(`webview 消息发送失败：${error instanceof Error ? error.message : String(error)}`);
    });
  }

  private async handleMessage(message: WebviewMessage): Promise<void> {
    if (!message || typeof message !== "object") return;
    switch (message.type) {
      case "ready":
        this.controller.sendInit();
        break;
      case "send":
        await this.controller.send(
          String(message.text ?? ""),
          Array.isArray(message.attachments) ? message.attachments : [],
        );
        break;
      case "cancel":
        await this.controller.cancel();
        break;
      case "interruptTerminal":
        await this.controller.interruptTerminal();
        break;
      case "revealTerminal":
        this.controller.revealTerminal();
        break;
      case "newConversation":
        await this.controller.newConversation();
        break;
      case "switchSession":
        await this.controller.switchSession(String(message.conversationId ?? ""));
        break;
      case "renameSession":
        await this.controller.renameSession(
          String(message.conversationId ?? ""),
          String(message.title ?? ""),
        );
        break;
      case "deleteSession":
        await this.controller.deleteSession(String(message.conversationId ?? ""));
        break;
      case "contextSuggest": {
        const requestId = String(message.requestId ?? "");
        const query = String(message.query ?? "");
        const items = await this.controller.suggestContext(query);
        this.post({ type: "contextSuggestions", requestId, query, items });
        break;
      }
      case "reasoningLoad": {
        const requestId = String(message.requestId ?? "");
        const text = await this.controller.loadReasoning(
          String(message.conversationId ?? ""),
          String(message.locator ?? ""),
        );
        this.post({ type: "reasoningText", requestId, text });
        break;
      }
      case "command": {
        const name = String(message.name ?? "");
        if (!ALLOWED_COMMANDS.has(name)) {
          this.log.warn(`webview 请求了未授权的命令：${name}`);
          return;
        }
        await vscode.commands.executeCommand(name);
        break;
      }
      case "openExternal": {
        const url = String(message.url ?? "").trim();
        if (!/^(https?:|mailto:)/i.test(url)) {
          this.log.warn(`拒绝打开非 http(s)/mailto 链接：${url}`);
          return;
        }
        await vscode.env.openExternal(vscode.Uri.parse(url));
        break;
      }
      case "changeDecision": {
        const batchId = String(message.batchId ?? "");
        await this.controller.decideChange(batchId, message.action === "undo" ? "undo" : "keep");
        break;
      }
      case "openChangeDiff": {
        await openChangeDiff(String(message.changeId ?? ""));
        break;
      }
    }
  }

  private renderHtml(webview: vscode.Webview, mediaRoot: vscode.Uri, outRoot: vscode.Uri): string {
    const nonce = randomBytes(16).toString("base64");
    const scriptUri = webview.asWebviewUri(vscode.Uri.joinPath(outRoot, "webview.js"));
    const styleUri = webview.asWebviewUri(vscode.Uri.joinPath(mediaRoot, "chat.css"));
    const csp = [
      "default-src 'none'",
      `style-src ${webview.cspSource}`,
      `script-src 'nonce-${nonce}'`,
      `img-src ${webview.cspSource} https: data:`,
      `font-src ${webview.cspSource}`,
    ].join("; ");

    return `<!DOCTYPE html>
<html lang="zh-CN">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <meta http-equiv="Content-Security-Policy" content="${csp}" />
    <link rel="stylesheet" href="${styleUri.toString()}" />
    <title>Promptbook Copilot</title>
  </head>
  <body>
    <div id="app">
      <header class="topbar">
        <div class="brand">
          <span id="statusDot" class="dot" title="内核状态"></span>
          <button id="sessionTitleBtn" class="session-title" type="button" title="切换 / 管理会话"></button>
        </div>
        <div class="actions">
          <button id="newBtn" class="icon-btn" type="button" title="新会话" aria-label="新会话">＋</button>
          <button id="stopBtn" class="icon-btn stop hidden" type="button" title="终止本轮与后台任务" aria-label="终止">■</button>
        </div>
      </header>
      <div id="terminalBar" class="terminal-bar hidden" role="region" aria-label="本会话终端">
        <div class="terminal-bar-head">
          <button id="terminalToggleBtn" class="terminal-toggle" type="button" aria-expanded="false" aria-controls="terminalOutput" title="展开 / 折叠终端输出">
            <span id="terminalCaret" class="terminal-caret" aria-hidden="true">▾</span>
            <span id="terminalLive" class="terminal-live" aria-hidden="true"></span>
            <span class="terminal-prompt" aria-hidden="true">$</span>
            <code id="terminalCommand" class="terminal-command"></code>
          </button>
          <span id="terminalElapsed" class="terminal-elapsed"></span>
          <button id="terminalRevealBtn" class="terminal-btn" type="button" title="在 VS Code 终端中打开">打开终端</button>
          <button id="terminalStopBtn" class="terminal-btn danger" type="button" title="向终端发送 Ctrl-C，中断当前命令">终止</button>
        </div>
        <pre id="terminalOutput" class="terminal-output hidden" tabindex="0" aria-label="终端输出"></pre>
      </div>
      <div id="sessionsPanel" class="sessions-panel hidden">
        <div class="sessions-head">
          <span>会话列表</span>
          <button id="sessionsCloseBtn" class="icon-btn" type="button" title="关闭" aria-label="关闭">✕</button>
        </div>
        <div id="sessionsList" class="sessions-list"></div>
      </div>
      <div id="banner" class="banner hidden">
        <span id="bannerText"></span>
        <button id="bannerBtn" class="link-btn" type="button">设置 API Key</button>
      </div>
      <main id="messages" class="messages" aria-live="polite"></main>
      <div id="status" class="status hidden">
        <span class="spinner"></span>
        <span id="statusText"></span>
      </div>
      <div id="changesBar" class="changes-bar hidden"></div>
      <div id="attachmentsBar" class="attachments hidden"></div>
      <div id="contextMenu" class="context-menu hidden"></div>
      <form id="composer" class="composer">
        <div class="composer-box">
          <textarea
            id="input"
            rows="1"
            aria-label="消息输入框"
            placeholder="输入消息…（# 引用文件，可粘贴图片；Enter 发送，Shift+Enter 换行）"
            spellcheck="false"
          ></textarea>
          <div class="composer-bar">
            <div id="meta" class="composer-meta"></div>
            <button id="sendBtn" class="send-btn" type="submit" title="发送" aria-label="发送">
              <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 13V3M3.5 7.5 8 3l4.5 4.5" /></svg>
            </button>
          </div>
        </div>
      </form>
    </div>
    <script nonce="${nonce}" src="${scriptUri.toString()}"></script>
  </body>
</html>`;
  }
}
