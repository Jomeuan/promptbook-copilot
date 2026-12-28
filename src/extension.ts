import * as vscode from "vscode";

import { buildWorkspaceContext } from "./chat/context";
import { ChatController, activeWorkingSet } from "./chat/controller";
import { ChatViewProvider } from "./chat/view";
import { disposeSessionTerminal, registerHostTools } from "./rpc/hostTools";
import type { RpcPeer } from "./rpc/peer";
import { CoreSupervisor } from "./rpc/supervisor";

const SECRET_KEY = "promptbookCopilot.apiKey";

export async function activate(context: vscode.ExtensionContext): Promise<void> {
  const log = vscode.window.createOutputChannel("Promptbook Copilot", { log: true });

  const supervisor = new CoreSupervisor(context, log, async () => {
    const secret = await context.secrets.get(SECRET_KEY);
    const envKey = process.env["PROMPTBOOK_COPILOT_API_KEY"] ?? "";
    const key = secret?.trim() || envKey.trim();
    const env: Record<string, string> = {};
    if (key) env["PROMPTBOOK_COPILOT_API_KEY"] = key;
    return env;
  });

  context.subscriptions.push(log, supervisor, supervisor.onNotification);

  let cachedHasApiKey = false;
  const refreshHasApiKey = async (): Promise<boolean> => {
    const secret = await context.secrets.get(SECRET_KEY);
    cachedHasApiKey = Boolean(secret?.trim() || (process.env["PROMPTBOOK_COPILOT_API_KEY"] ?? "").trim());
    return cachedHasApiKey;
  };
  await refreshHasApiKey();

  const uiState = () => {
    const config = vscode.workspace.getConfiguration("promptbookCopilot");
    return {
      agent: config.get<string>("agent") ?? "default",
      model: supervisor.info?.model ?? config.get<string>("model") ?? "deepseek-chat",
      workspace: vscode.workspace.workspaceFolders?.[0]?.name ?? "",
      hasApiKey: cachedHasApiKey,
      reasoningEffort: config.get<string>("reasoningEffort") ?? "none",
    };
  };

  const controller = new ChatController(supervisor, log, uiState);
  const chatView = new ChatViewProvider(context.extensionUri, controller, log);
  context.subscriptions.push(
    controller,
    vscode.window.registerWebviewViewProvider(ChatViewProvider.viewId, chatView),
  );

  // 每个内核 peer 只注册一次宿主工具；重启后仍由同一入口补注册。
  const hostToolsPeers = new WeakSet<RpcPeer>();
  const ensureHostTools = (peer: RpcPeer): void => {
    if (hostToolsPeers.has(peer)) return;
    hostToolsPeers.add(peer);
    context.subscriptions.push(...registerHostTools(peer, log, controller));
    log.info("宿主工具已注册：host.write_file / host.terminal.exec / host.terminal.interrupt");
  };
  const ensurePeerForTools = async (): Promise<RpcPeer> => {
    const peer = await supervisor.ensure();
    ensureHostTools(peer);
    return peer;
  };

  // 内核配置全部通过 spawn 时的环境变量注入：改了设置要重启内核才会生效。
  let kernelRestartTimer: NodeJS.Timeout | undefined;
  const scheduleKernelRestart = (): void => {
    if (kernelRestartTimer) clearTimeout(kernelRestartTimer);
    kernelRestartTimer = setTimeout(() => {
      kernelRestartTimer = undefined;
      void (async () => {
        try {
          controller.abortForRestart();
          const peer = await supervisor.restart();
          ensureHostTools(peer);
          controller.refreshConfig();
          log.info("检测到配置变更，内核已重启");
        } catch (error) {
          log.warn(
            `配置变更后重启内核失败：${error instanceof Error ? error.message : String(error)}`,
          );
        }
      })();
    }, 300);
  };
  context.subscriptions.push(
    vscode.workspace.onDidChangeConfiguration((event) => {
      if (!event.affectsConfiguration("promptbookCopilot")) return;
      controller.refreshConfig();
      scheduleKernelRestart();
    }),
    { dispose: () => { if (kernelRestartTimer) clearTimeout(kernelRestartTimer); } },
  );

  // 内核进程起来后才能注册宿主工具（需要 peer 实例）
  const hostToolsReady: Promise<void> = ensurePeerForTools()
    .then(() => {
      controller.refreshConfig();
    })
    .catch((error: unknown) => {
      // 首次启动失败不阻塞激活：用户点诊断时再给出具体原因
      log.warn(`内核未就绪，宿主工具暂不可用：${error instanceof Error ? error.message : String(error)}`);
    });
  void hostToolsReady;

  const focusChat = async (): Promise<void> => {
    try {
      await vscode.commands.executeCommand(`${ChatViewProvider.viewId}.focus`);
    } catch {
      try {
        await vscode.commands.executeCommand("workbench.view.extension.promptbook-copilot");
      } catch {
        // 视图聚焦失败不影响命令本身
      }
    }
  };

  // ------------------------------------------------------------ 命令

  context.subscriptions.push(
    vscode.commands.registerCommand("promptbookCopilot.openChat", async () => {
      await focusChat();
    }),

    vscode.commands.registerCommand("promptbookCopilot.setApiKey", async () => {
      const value = await vscode.window.showInputBox({
        title: "Promptbook Copilot: API Key",
        prompt: "DeepSeek / OpenAI 兼容服务的 API Key（存进 VS Code 加密存储）",
        password: true,
        ignoreFocusOut: true,
      });
      if (!value?.trim()) return;
      await context.secrets.store(SECRET_KEY, value.trim());
      cachedHasApiKey = true;
      controller.abortForRestart();
      const peer = await supervisor.restart();
      ensureHostTools(peer);
      controller.refreshConfig();
      const info = supervisor.info;
      await focusChat();
      void vscode.window.showInformationMessage(
        `已保存 API Key，内核已重启（${info?.model ?? "?"}）。在侧边栏 Promptbook 视图里输入消息开始聊天。`,
      );
    }),

    vscode.commands.registerCommand("promptbookCopilot.showRequest", async () => {
      try {
        const peer = await supervisor.ensure();
        const result = await peer.request<Record<string, unknown>>("prompt.inspect", {
          prompt: controller.promptForInspect || "（还没有发过请求，这是示例）",
          agent: vscode.workspace.getConfiguration("promptbookCopilot").get<string>("agent") ?? "default",
          workingSet: activeWorkingSet(),
          workspaceContext: await buildWorkspaceContext(),
          conversationId: controller.currentConversationId,
        });
        const document = await vscode.workspace.openTextDocument({
          language: "markdown",
          content: [
            "# 本次请求的最终 payload",
            "",
            "> 这是**内核实际发出去**的内容。`tools` 会被服务端按 chat template 重新渲染，那部分不可见。",
            "",
            "```json",
            JSON.stringify(result, null, 2),
            "```",
          ].join("\n"),
        });
        await vscode.window.showTextDocument(document, { preview: true });
      } catch (error) {
        void vscode.window.showErrorMessage(
          `读取请求快照失败：${error instanceof Error ? error.message : String(error)}`,
        );
      }
    }),

    vscode.commands.registerCommand("promptbookCopilot.showTranscript", async () => {
      try {
        const peer = await supervisor.ensure();
        const result = await peer.request<{
          ok: boolean;
          markdown?: string;
          markdownPath?: string;
          reason?: string;
          directory?: string;
          warning?: string;
        }>("session.transcript", { conversationId: controller.currentConversationId, limit: 0 });
        if (!result.ok || !result.markdown) {
          void vscode.window.showWarningMessage(`没有可展示的交互日志：${result.reason ?? "未知原因"}`);
          return;
        }
        if (result.warning) log.warn(result.warning);
        // 优先打开会话目录里已落盘的真实文件；内核没写成功时才退回未保存文档。
        if (result.markdownPath) {
          await vscode.window.showTextDocument(vscode.Uri.file(result.markdownPath), { preview: true });
          log.info(`交互明细已打开：${result.markdownPath}（${result.markdown.length} 字符）`);
          return;
        }
        const document = await vscode.workspace.openTextDocument({
          language: "markdown",
          content: result.markdown,
        });
        await vscode.window.showTextDocument(document, { preview: true });
        log.info(`交互明细已打开：${result.directory ?? ""}（${result.markdown.length} 字符）`);
      } catch (error) {
        void vscode.window.showErrorMessage(
          `读取交互日志失败：${error instanceof Error ? error.message : String(error)}`,
        );
      }
    }),

    vscode.commands.registerCommand("promptbookCopilot.resumeSession", async () => {
      try {
        const peer = await supervisor.ensure();
        const result = await peer.request<{
          ok: boolean;
          reason?: string;
          conversationId?: string;
          resumeNote?: string;
          hint?: string;
          historyLength?: number;
          status?: string;
        }>("run.resume", { conversationId: controller.currentConversationId });
        if (!result.ok) {
          void vscode.window.showWarningMessage(`无法续跑：${result.reason ?? "未知原因"}`);
          return;
        }
        controller.adoptResume(result.conversationId ?? "");
        const document = await vscode.workspace.openTextDocument({
          language: "markdown",
          content: [
            "# 续跑上下文已恢复",
            "",
            result.hint ?? "",
            "",
            `- 会话：\`${result.conversationId ?? ""}\``,
            `- 上次状态：\`${result.status ?? "?"}\``,
            `- 恢复历史：${result.historyLength ?? 0} 条`,
            "",
            "```markdown",
            result.resumeNote ?? "",
            "```",
          ].join("\n"),
        });
        await vscode.window.showTextDocument(document, { preview: true });
        await focusChat();
        void vscode.window.showInformationMessage(
          "上下文已恢复，在侧边栏 Promptbook 聊天里输入「继续」即可从断点接着干。",
        );
      } catch (error) {
        void vscode.window.showErrorMessage(
          `续跑失败：${error instanceof Error ? error.message : String(error)}`,
        );
      }
    }),

    vscode.commands.registerCommand("promptbookCopilot.openRequestLog", async () => {
      try {
        const peer = await supervisor.ensure();
        const paths = await peer.request<{
          ok: boolean;
          reason?: string;
          directory?: string;
          requests?: string;
        }>("session.paths", { conversationId: controller.currentConversationId });
        if (!paths.ok || !paths.requests) {
          void vscode.window.showWarningMessage(`没有可打开的日志：${paths.reason ?? "未知原因"}`);
          return;
        }
        const uri = vscode.Uri.file(paths.requests);
        await vscode.window.showTextDocument(uri, { preview: true });
      } catch (error) {
        void vscode.window.showErrorMessage(
          `打开日志失败：${error instanceof Error ? error.message : String(error)}`,
        );
      }
    }),

    vscode.commands.registerCommand("promptbookCopilot.validateAgent", async () => {
      try {
        const peer = await supervisor.ensure();
        const agent = vscode.workspace.getConfiguration("promptbookCopilot").get<string>("agent") ?? "default";
        const result = await peer.request<Record<string, unknown>>("agent.validate", {
          agent,
          workingSet: activeWorkingSet(),
        });
        const document = await vscode.workspace.openTextDocument({
          language: "json",
          content: JSON.stringify(result, null, 2),
        });
        await vscode.window.showTextDocument(document, { preview: true });
        if (result["ok"] !== true) {
          void vscode.window.showWarningMessage("`.agents` 校验未通过，详情见打开的报告。");
        }
      } catch (error) {
        void vscode.window.showErrorMessage(
          `校验失败：${error instanceof Error ? error.message : String(error)}`,
        );
      }
    }),

    vscode.commands.registerCommand("promptbookCopilot.cancelRun", async (targetRunId?: string) => {
      // 后台任务可能被 park 得比 UI 里的取消按钮更久，所以取消必须能按 runId 定点。
      try {
        const result = await controller.cancel(String(targetRunId ?? ""));
        if (result.tasksCancelled?.length) {
          log.info(`已终止后台任务：${result.tasksCancelled.join(", ")}`);
        }
      } catch (error) {
        log.warn(`取消失败：${error instanceof Error ? error.message : String(error)}`);
      }
    }),

    vscode.commands.registerCommand("promptbookCopilot.diagnostics", async () => {
      log.show();
      try {
        const peer = await supervisor.ensure();
        const pong = await peer.request("ping", { at: Date.now() });
        const info = supervisor.info;
        log.info(`ping → ${JSON.stringify(pong)}`);
        log.info(`内核解释器：${info?.pythonExecutable ?? "?"}（Python ${info?.python ?? "?"}）`);
        try {
          const paths = await peer.request<{ ok: boolean; directory?: string }>("session.paths", {
            conversationId: controller.currentConversationId,
          });
          if (paths.ok && paths.directory) log.info(`当前会话日志：${paths.directory}`);
        } catch {
          // 日志路径只是提示，失败不影响诊断
        }
        void vscode.window.showInformationMessage(
          `内核在线 · core ${info?.coreVersion} · ${info?.model} · 工具 ${info?.tools?.length ?? 0} 个（${
            info?.toolScope ?? "?"
          }） · Python ${info?.python ?? "?"} · key ${info?.hasApiKey ? "已配置" : "缺失"}`,
        );
      } catch (error) {
        log.error(error instanceof Error ? error : String(error));
        void vscode.window.showErrorMessage(
          `内核启动失败：${error instanceof Error ? error.message : String(error)}`,
        );
      }
    }),
  );
}

export function deactivate(): void {
  // 资源释放由 subscriptions 完成；终端需要显式关闭，避免留下孤儿 shell。
  disposeSessionTerminal();
}
