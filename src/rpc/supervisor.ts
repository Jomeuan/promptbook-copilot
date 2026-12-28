import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { createInterface } from "node:readline";
import * as path from "node:path";
import * as vscode from "vscode";

import { RpcPeer } from "./peer";
import { probeCore, pythonCandidates, resolveCorePath } from "../runtime/python";
import type { ProbeFailureKind } from "../runtime/probeCode";

/** 与 core/src/promptbook_copilot/__init__.py 的 PROTOCOL_VERSION 必须保持一致。 */
export const PROTOCOL_VERSION = 1;

export interface CoreInfo {
  protocol: number;
  coreVersion: string;
  python: string;
  pythonExecutable?: string;
  platform: string;
  model?: string;
  baseUrl?: string;
  hasApiKey?: boolean;
  workspace?: string;
  toolScope?: string;
  tools?: string[];
  agent?: string;
  maxSteps?: number;
  maxToolCalls?: number;
  contextTokens?: number;
  contextTargetTokens?: number;
  contextWindowTokens?: number;
  reasoningEffort?: string;
}

export type CoreNotification = { method: string; params: unknown };

export type ExtraEnvProvider = () => Promise<Record<string, string>>;

/** 一次解释器预检失败的明细（`#pickPython` 逐候选收集）。 */
export interface PythonProbeFailure {
  python: string;
  source: string;
  kind: ProbeFailureKind;
  module?: string;
  error: string;
}

/** 「安装依赖」的目标解释器：最近一次预检里缺第三方依赖的候选。 */
export interface DependencyInstallTarget {
  python: string;
  source: string;
  module?: string;
}

/** 负责内核进程的生命周期：懒启动、握手校验、stderr 转日志、退出清理。 */
export class CoreSupervisor implements vscode.Disposable {
  #proc?: ChildProcessWithoutNullStreams;
  #peer?: RpcPeer;
  #info?: CoreInfo;
  #starting?: Promise<RpcPeer>;
  #stderr?: ReturnType<typeof createInterface>;
  #disposed = false;
  #probeFailures: PythonProbeFailure[] = [];

  readonly onNotification = new vscode.EventEmitter<CoreNotification>();

  constructor(
    private readonly context: vscode.ExtensionContext,
    private readonly log: vscode.LogOutputChannel,
    private readonly extraEnv: ExtraEnvProvider,
  ) {}

  get info(): CoreInfo | undefined {
    return this.#info;
  }

  /** 最近一次选解释器时每个候选的预检失败明细（成功后清空）。 */
  get probeFailures(): readonly PythonProbeFailure[] {
    return this.#probeFailures;
  }

  /**
   * 「安装依赖」的目标：最近一次预检里 kind=missing-dependency 的候选（候选顺序优先）。
   * 没有可装的（或上次预检成功）时返回 undefined。
   */
  get installTarget(): DependencyInstallTarget | undefined {
    const hit = this.#probeFailures.find((failure) => failure.kind === "missing-dependency");
    if (!hit) return undefined;
    return hit.module
      ? { python: hit.python, source: hit.source, module: hit.module }
      : { python: hit.python, source: hit.source };
  }

  get workspaceRoot(): string {
    return vscode.workspace.workspaceFolders?.[0]?.uri.fsPath ?? this.context.extensionPath;
  }

  /** 幂等：并发调用共享同一次启动。 */
  ensure(): Promise<RpcPeer> {
    if (this.#peer && !this.#peer.closed) return Promise.resolve(this.#peer);
    this.#starting ??= this.#start().finally(() => {
      this.#starting = undefined;
    });
    return this.#starting;
  }

  /** 配置变更（改了 key / model）后重建进程。 */
  async restart(): Promise<RpcPeer> {
    this.dispose();
    this.#disposed = false;
    return this.ensure();
  }

  async #start(): Promise<RpcPeer> {
    const workspaceRoot = this.workspaceRoot;
    const corePath = resolveCorePath(workspaceRoot, this.context.extensionPath);
    const pythonPath = [corePath, process.env["PYTHONPATH"]].filter(Boolean).join(path.delimiter);
    const config = vscode.workspace.getConfiguration("promptbookCopilot");
    const reasoningEffort = config.get<string>("reasoningEffort") ?? "none";
    // 也接受 0~1 的小数（如 0.70）——内核按最大上下文窗口 contextWindowTokens 的比例换算。
    const contextTokens = config.get<number | string>("contextTokens") ?? 0.7;
    const contextTargetTokens = config.get<number | string>("contextTargetTokens") ?? 0;
    const contextWindowTokens = config.get<number>("contextWindowTokens") ?? 128000;
    const extra = await this.extraEnv();

    const { python, source } = await this.#pickPython(workspaceRoot, pythonPath);
    this.log.info(`启动内核：${python}（来源：${source}）`);

    const proc = spawn(python, ["-m", "promptbook_copilot"], {
      cwd: workspaceRoot,
      env: {
        ...process.env,
        PYTHONPATH: pythonPath,
        PYTHONUNBUFFERED: "1",
        // 协议是 UTF-8 NDJSON：Windows 默认按本地代码页（GBK）解编码子进程 stdio，
        // 模型输出一有 emoji（如 👋 U+1F44B）就 UnicodeEncodeError，整次 run 直接 error。
        // PYTHONUTF8=1 是 Python 的 UTF-8 模式（PEP 540）：不只是 stdio，open() 的默认
        // 编码、subprocess、文件名也都是 UTF-8；PYTHONIOENCODING 再兜一层 stdio。
        PYTHONUTF8: "1",
        PYTHONIOENCODING: "utf-8",
        PROMPTBOOK_COPILOT_WORKSPACE: workspaceRoot,
        PROMPTBOOK_COPILOT_BASE_URL: config.get<string>("baseUrl") ?? "https://api.deepseek.com",
        PROMPTBOOK_COPILOT_MODEL: config.get<string>("model") ?? "deepseek-chat",
        PROMPTBOOK_COPILOT_MAX_STEPS: String(config.get<number>("maxSteps") ?? 512),
        PROMPTBOOK_COPILOT_MAX_TOOL_CALLS: String(config.get<number>("maxToolCalls") ?? 512),
        PROMPTBOOK_COPILOT_CONTEXT_WINDOW_TOKENS: String(contextWindowTokens),
        PROMPTBOOK_COPILOT_CONTEXT_TOKENS: String(contextTokens),
        PROMPTBOOK_COPILOT_CONTEXT_TARGET_TOKENS: String(contextTargetTokens),
        PROMPTBOOK_COPILOT_TOOL_SCOPE: config.get<string>("toolScope") ?? "standard",
        PROMPTBOOK_COPILOT_AGENT: config.get<string>("agent") ?? "default",
        PROMPTBOOK_COPILOT_LOG_REQUESTS: config.get<boolean>("logRequests") ? "1" : "0",
        PROMPTBOOK_COPILOT_ROUTER: config.get<string>("router") ?? "off",
        PROMPTBOOK_COPILOT_ROUTER_MODEL: config.get<string>("routerModel") ?? "",
        PROMPTBOOK_COPILOT_CRITIC_MODEL: config.get<string>("criticModel") ?? "",
        PROMPTBOOK_COPILOT_CRITIC_BASE_URL: config.get<string>("criticBaseUrl") ?? "",
        PROMPTBOOK_COPILOT_CRITIC_API_KEY_ENV: config.get<string>("criticApiKeyEnv") ?? "",
        PROMPTBOOK_COPILOT_REASONING_EFFORT: reasoningEffort,
        // 会话日志 / 行程树（持久化记忆）与 transcript.md 统一落在工作区 .agents/logs/promptbook。
        PROMPTBOOK_COPILOT_SESSIONS_DIR: path.join(workspaceRoot, ".agents", "logs", "promptbook"),
        ...extra,
      },
      stdio: ["pipe", "pipe", "pipe"],
    });

    // 只保留尾部：进程直接崩溃时（缺依赖 / 语法错误）要把真实原因带回给用户。
    const stderrTail: string[] = [];
    const writeLog = (level: "info" | "warn" | "error", text: string): void => {
      // 关闭窗口时日志通道可能已关，此时再写会抛 `Channel has been closed`。
      if (this.#disposed) return;
      try {
        this.log[level](text);
      } catch {
        // 日志通道已关闭，忽略
      }
    };

    proc.on("error", (error) => {
      writeLog("error", `内核进程错误：${error.message}`);
      stderrTail.push(error.message);
    });

    const stderr = createInterface({ input: proc.stderr, crlfDelay: Infinity });
    stderr.on("line", (line) => {
      writeLog("info", `[core] ${line}`);
      stderrTail.push(line);
      if (stderrTail.length > 40) stderrTail.shift();
    });
    this.#stderr = stderr;

    const peer = new RpcPeer(proc);
    peer.onNotification = (method, params) => {
      if (method !== "chat.event") writeLog("info", `[core→ext] ${method}`);
      if (!this.#disposed) this.onNotification.fire({ method, params });
    };

    const info = await peer.request<CoreInfo>("hello", { protocol: PROTOCOL_VERSION }, 20_000).catch(
      (error: unknown) => {
        proc.kill("SIGKILL");
        const tail = stderrTail.slice(-8).join("\n");
        throw new Error(
          `内核握手失败：${error instanceof Error ? error.message : String(error)}。\n` +
            `解释器：${python}（${source}）\n` +
            (tail ? `[core] 输出：\n${tail}\n` : "") +
            "请确认该解释器已装好 core 依赖（命令面板「Promptbook Copilot: 安装 Python 依赖」），" +
            "或设置 `promptbookCopilot.python.path`。",
        );
      },
    );

    if (info.protocol !== PROTOCOL_VERSION) {
      proc.kill("SIGKILL");
      throw new Error(
        `协议版本不匹配：扩展期望 ${PROTOCOL_VERSION}，内核报告 ${info.protocol}。请重新构建扩展。`,
      );
    }

    this.#proc = proc;
    this.#peer = peer;
    this.#info = info;
    this.log.info(
      `内核就绪：core ${info.coreVersion} / Python ${info.python} / model ${info.model} / key ${
        info.hasApiKey ? "已配置" : "缺失"
      }`,
    );
    return peer;
  }

  /** 依次预检候选解释器，选第一个能 `import promptbook_copilot.__main__` 的。 */
  async #pickPython(
    workspaceRoot: string,
    pythonPath: string,
  ): Promise<{ python: string; source: string }> {
    const candidates = pythonCandidates(workspaceRoot);
    this.#probeFailures = [];
    if (candidates.length === 0) {
      throw new Error(
        "未找到 Python 解释器：请安装 Python ≥3.11，" +
          "或在设置 `promptbookCopilot.python.path` 中指定解释器路径。",
      );
    }

    const failures: string[] = [];
    for (const candidate of candidates) {
      const probe = await probeCore(candidate.python, pythonPath);
      if (probe.ok) {
        if (candidate !== candidates[0]) {
          this.log.warn(`首选解释器不可用，回退到 ${candidate.python}（${candidate.source}）`);
        }
        this.#probeFailures = [];
        return candidate;
      }
      this.log.warn(`解释器预检失败：${candidate.python}（${candidate.source}）→ ${probe.error}`);
      this.#probeFailures.push({
        python: candidate.python,
        source: candidate.source,
        kind: probe.kind,
        ...(probe.module ? { module: probe.module } : {}),
        error: probe.error,
      });
      failures.push(`- ${candidate.python}（${candidate.source}）：${probe.error.split("\n")[0]}`);
    }

    const installable = this.#probeFailures.some((failure) => failure.kind === "missing-dependency");
    throw new Error(
      "没有可用的 Python 解释器能 import promptbook_copilot（`import promptbook_copilot.__main__` 预检失败）。\n" +
        `${failures.join("\n")}\n` +
        (installable
          ? "缺少第三方依赖：命令面板运行「Promptbook Copilot: 安装 Python 依赖」可把它装进对应解释器。\n"
          : "") +
        "也可以用设置 `promptbookCopilot.python.path` 指定一个装好依赖的 Python 解释器。",
    );
  }

  dispose(): void {
    // 先断开 stderr 读取，再释放进程：否则退出时会继续往已关闭的日志通道写。
    try {
      this.#stderr?.close();
    } catch {
      // 已关闭
    }
    this.#stderr = undefined;
    this.#peer?.dispose();
    this.#peer = undefined;
    this.#info = undefined;
    if (this.#proc && !this.#proc.killed) {
      try {
        this.#proc.stdin.end();
      } catch {
        // stdin 可能已关闭
      }
      this.#proc.kill();
    }
    this.#proc = undefined;
    this.#disposed = true;
  }
}
