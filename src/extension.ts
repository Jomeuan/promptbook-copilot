import * as vscode from "vscode";

import { buildWorkspaceContext } from "./chat/context";
import { ChatController, activeWorkingSet } from "./chat/controller";
import { ChatViewProvider } from "./chat/view";
import { disposeSessionTerminal, registerHostTools } from "./rpc/hostTools";
import type { RpcPeer } from "./rpc/peer";
import { CoreSupervisor } from "./rpc/supervisor";
import { installCoreDependencies } from "./runtime/deps";
import { pythonCandidates, resolveCoreDir } from "./runtime/python";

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
      contextWindowTokens:
        supervisor.info?.contextWindowTokens ?? config.get<number>("contextWindowTokens") ?? 128000,
    };
  };

  // 内核启动失败若是「解释器缺第三方依赖」，给一个可点的「安装依赖」入口。
  const installDepsCommand = "promptbookCopilot.installDeps";
  let lastInstallOffer = "";
  const offerDependencyInstall = (error: unknown): boolean => {
    const target = supervisor.installTarget;
    if (!target) return false;
    const detail = error instanceof Error ? error.message : String(error);
    if (detail === lastInstallOffer) return true; // 同一个失败不反复弹
    lastInstallOffer = detail;
    const message =
      `内核未启动：Python 解释器 ${target.python}（${target.source}）缺依赖` +
      `${target.module ? `（${target.module}）` : ""}。`;
    void vscode.window.showErrorMessage(message, "安装依赖").then((choice) => {
      if (choice === "安装依赖") void vscode.commands.executeCommand(installDepsCommand);
    });
    return true;
  };

  const controller = new ChatController(supervisor, log, uiState, offerDependencyInstall);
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
      offerDependencyInstall(error);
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

    vscode.commands.registerCommand(installDepsCommand, async () => {
      const fallback = pythonCandidates(supervisor.workspaceRoot)[0];
      const target = supervisor.installTarget ?? fallback;
      if (!target) {
        void vscode.window.showWarningMessage(
          "没有可安装依赖的 Python 解释器：请安装 Python ≥3.11，或设置 `promptbookCopilot.python.path`。",
        );
        return;
      }
      const coreDir = resolveCoreDir(supervisor.workspaceRoot, context.extensionPath);
      const abort = new AbortController();
      log.info(`安装 Python 依赖：${target.python}（${target.source}）← ${coreDir}`);
      const result = await vscode.window.withProgress(
        {
          location: vscode.ProgressLocation.Notification,
          title: `安装 Promptbook Copilot 的 Python 依赖：${target.python}`,
          cancellable: true,
        },
        async (progress, token) => {
          token.onCancellationRequested(() => abort.abort());
          progress.report({ message: coreDir });
          return installCoreDependencies(target.python, coreDir, {
            signal: abort.signal,
            onLine: (line) => log.info(`[deps] ${line}`),
          });
        },
      );
      if (!result.ok) {
        log.error(`安装 Python 依赖失败：\n${result.output}`);
        void vscode.window.showErrorMessage(
          `安装 Python 依赖失败（${target.python}）：${result.output.split("\n").slice(-5).join("\n")}`,
        );
        return;
      }
      log.info(
        `已为 ${target.python} 安装 core 依赖` +
          (result.retriedBreakSystemPackages ? "（PEP 668，已用 --break-system-packages 重试）" : ""),
      );
      void vscode.window.showInformationMessage(
        `已为 ${target.python} 安装 Promptbook Copilot 的 Python 依赖，内核将重启。`,
      );
      try {
        controller.abortForRestart();
        const peer = await supervisor.restart();
        ensureHostTools(peer);
        controller.refreshConfig();
      } catch (error) {
        log.warn(`安装依赖后重启内核失败：${error instanceof Error ? error.message : String(error)}`);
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
        if (!offerDependencyInstall(error)) {
          void vscode.window.showErrorMessage(
            `内核启动失败：${error instanceof Error ? error.message : String(error)}`,
          );
        }
      }
    }),
  );
}

export function deactivate(): void {
  // 资源释放由 subscriptions 完成；终端需要显式关闭，避免留下孤儿 shell。
  disposeSessionTerminal();
}
