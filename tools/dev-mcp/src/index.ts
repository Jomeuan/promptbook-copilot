/**
 * 开发用 MCP server。
 *
 * 目的：让 agent 能自己完成「改代码 → 构建 → 单测 → 驱动内核 → 看扩展宿主日志」这一圈，
 * 不必每次都让人肉去敲命令、翻面板。
 *
 * 传输：stdio（stdout 只走协议帧；调试输出一律 stderr）。
 * 注册方式见 `.agents/mcp/promptbook-copilot-dev.json`。
 */
import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { readdir, readFile, stat } from "node:fs/promises";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { createInterface } from "node:readline";

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";

// ---------------------------------------------------------------- 基础设施

function findRoot(start: string): string {
  let dir = start;
  for (let depth = 0; depth < 8; depth += 1) {
    const pkgPath = path.join(dir, "package.json");
    if (existsSync(pkgPath)) {
      try {
        const pkg = JSON.parse(readFileSync(pkgPath, "utf8")) as { name?: string };
        if (pkg.name === "promptbook-copilot") return dir;
      } catch {
        /* 不是我们要找的 package.json */
      }
    }
    const parent = path.dirname(dir);
    if (parent === dir) break;
    dir = parent;
  }
  return process.cwd();
}

const ROOT = findRoot(path.dirname(fileURLToPath(import.meta.url)));
const PYTHON = process.platform === "win32"
  ? path.join(ROOT, ".venv", "Scripts", "python.exe")
  : path.join(ROOT, ".venv", "bin", "python");
const CORE_SRC = path.join(ROOT, "core", "src");

interface RunResult {
  code: number;
  stdout: string;
  stderr: string;
  durationMs: number;
  timedOut: boolean;
}

function run(command: string, args: string[], timeoutMs = 180_000): Promise<RunResult> {
  const startedAt = Date.now();
  return new Promise((resolve) => {
    let timedOut = false;
    const child = spawn(command, args, { cwd: ROOT, env: process.env, stdio: ["ignore", "pipe", "pipe"] });
    let stdout = "";
    let stderr = "";

    const cap = (current: string, chunk: Buffer, limit: number): string => {
      const next = current + chunk.toString();
      return next.length > limit ? next.slice(-limit) : next;
    };

    child.stdout.on("data", (chunk: Buffer) => {
      stdout = cap(stdout, chunk, 400_000);
    });
    child.stderr.on("data", (chunk: Buffer) => {
      stderr = cap(stderr, chunk, 200_000);
    });

    const timer = setTimeout(() => {
      timedOut = true;
      child.kill("SIGKILL");
    }, timeoutMs);

    child.on("error", (error) => {
      clearTimeout(timer);
      resolve({ code: -1, stdout, stderr: `${stderr}\n${error.message}`, durationMs: Date.now() - startedAt, timedOut });
    });
    child.on("close", (code) => {
      clearTimeout(timer);
      resolve({ code: code ?? -1, stdout, stderr, durationMs: Date.now() - startedAt, timedOut });
    });
  });
}

function text(value: string): { content: { type: "text"; text: string }[] } {
  return { content: [{ type: "text" as const, text: value }] };
}

function failure(value: string): {
  isError: true;
  content: { type: "text"; text: string }[];
} {
  return { isError: true, content: [{ type: "text" as const, text: value }] };
}

// ------------------------------------------------------- 内核 RPC 驱动（关键工具）

interface PendingCall {
  resolve(value: unknown): void;
  reject(error: Error): void;
  timer: NodeJS.Timeout;
}

interface CoreHandle {
  proc: ChildProcessWithoutNullStreams;
  pending: Map<number, PendingCall>;
  events: { method: string; params: unknown }[];
  stderr: string[];
  nextId: number;
}

let core: CoreHandle | undefined;

function stopCore(): void {
  if (!core) return;
  for (const pending of core.pending.values()) {
    clearTimeout(pending.timer);
    pending.reject(new Error("内核已停止"));
  }
  core.pending.clear();
  core.proc.stdin.end();
  if (!core.proc.killed) core.proc.kill("SIGTERM");
  core = undefined;
}

function startCore(): CoreHandle {
  if (core && !core.proc.killed && core.proc.exitCode === null) return core;

  if (!existsSync(PYTHON)) {
    throw new Error(`未找到 ${PYTHON}，请先在工作区执行 python3 -m venv .venv && .venv/bin/pip install -e ./core[dev]`);
  }

  const proc = spawn(PYTHON, ["-m", "promptbook_copilot"], {
    cwd: ROOT,
    env: {
      ...process.env,
      PYTHONPATH: [CORE_SRC, process.env["PYTHONPATH"]].filter(Boolean).join(path.delimiter),
      PYTHONUNBUFFERED: "1",
    },
    stdio: ["pipe", "pipe", "pipe"],
  });

  const handle: CoreHandle = { proc, pending: new Map(), events: [], stderr: [], nextId: 1 };

  createInterface({ input: proc.stdout, crlfDelay: Infinity }).on("line", (line) => {
    const raw = line.trim();
    if (!raw) return;
    let frame: Record<string, unknown>;
    try {
      frame = JSON.parse(raw) as Record<string, unknown>;
    } catch {
      handle.stderr.push(`[stdout 非协议帧] ${raw}`);
      return;
    }
    const id = frame["id"];
    const isResponse = frame["result"] !== undefined || frame["error"] !== undefined;
    if (typeof id === "number" && isResponse) {
      const pending = handle.pending.get(id);
      if (!pending) return;
      handle.pending.delete(id);
      clearTimeout(pending.timer);
      const error = frame["error"] as { message?: string } | undefined;
      if (error) pending.reject(new Error(error.message ?? "rpc error"));
      else pending.resolve(frame["result"]);
      return;
    }
    if (typeof frame["method"] === "string") {
      handle.events.push({ method: frame["method"] as string, params: frame["params"] });
      if (handle.events.length > 500) handle.events.shift();
    }
  });

  createInterface({ input: proc.stderr, crlfDelay: Infinity }).on("line", (line) => {
    handle.stderr.push(line);
    if (handle.stderr.length > 300) handle.stderr.shift();
  });

  proc.once("exit", () => {
    for (const pending of handle.pending.values()) {
      clearTimeout(pending.timer);
      pending.reject(new Error("内核进程已退出"));
    }
    handle.pending.clear();
  });

  core = handle;
  return handle;
}

function callCore(
  handle: CoreHandle,
  method: string,
  params: unknown,
  timeoutMs: number,
): Promise<unknown> {
  const id = handle.nextId++;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      handle.pending.delete(id);
      reject(new Error(`rpc "${method}" 超时（${timeoutMs}ms）`));
    }, timeoutMs);
    handle.pending.set(id, { resolve, reject, timer });
    handle.proc.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", id, method, params })}\n`);
  });
}

// ------------------------------------------------------------- 扩展宿主日志

function codeLogsRoot(): string {
  switch (process.platform) {
    case "darwin":
      return path.join(os.homedir(), "Library", "Application Support", "Code", "logs");
    case "win32":
      return path.join(process.env["APPDATA"] ?? os.homedir(), "Code", "logs");
    default:
      return path.join(os.homedir(), ".config", "Code", "logs");
  }
}

async function newestDir(root: string): Promise<string | undefined> {
  if (!existsSync(root)) return undefined;
  const entries = await readdir(root, { withFileTypes: true });
  const scored: { dir: string; mtime: number }[] = [];
  for (const entry of entries) {
    if (!entry.isDirectory()) continue;
    const dir = path.join(root, entry.name);
    const info = await stat(dir).catch(() => undefined);
    if (info) scored.push({ dir, mtime: info.mtimeMs });
  }
  scored.sort((a, b) => b.mtime - a.mtime);
  return scored[0]?.dir;
}

async function collectFiles(dir: string, pattern: RegExp, depth = 3): Promise<string[]> {
  if (depth < 0) return [];
  const found: string[] = [];
  const entries = await readdir(dir, { withFileTypes: true }).catch(() => []);
  for (const entry of entries) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      found.push(...(await collectFiles(full, pattern, depth - 1)));
    } else if (pattern.test(entry.name)) {
      found.push(full);
    }
  }
  return found;
}

async function tailFile(file: string, lines: number): Promise<string> {
  const content = await readFile(file, "utf8").catch(() => "");
  const all = content.split(/\r?\n/);
  return all.slice(Math.max(0, all.length - lines)).join("\n");
}

// ------------------------------------------------------------------- MCP 服务

const server = new McpServer({ name: "promptbook-copilot-dev", version: "0.1.0" });

server.registerTool(
  "dev_status",
  {
    title: "环境与构建状态",
    description:
      "检查 Python 解释器/.venv、core 可导入性、node_modules、构建产物是否就绪。改动环境或首次拉仓库后先跑它。",
  },
  async () => {
    const checks: string[] = [];
    const pythonOk = existsSync(PYTHON);
    checks.push(`python: ${pythonOk ? PYTHON : `缺失（${PYTHON}）`}`);

    if (pythonOk) {
      const probe = await run(PYTHON, ["-c", "import promptbook_copilot, sys; print(sys.version.split()[0], promptbook_copilot.__version__)"], 20_000);
      checks.push(`core 可导入: ${probe.code === 0 ? probe.stdout.trim() : `失败 → ${probe.stderr.trim().split("\n").slice(-2).join(" ")}`}`);
      const pytest = await run(PYTHON, ["-c", "import pytest; print(pytest.__version__)"], 20_000);
      checks.push(`pytest: ${pytest.code === 0 ? pytest.stdout.trim() : "未安装（pip install -e ./core[dev]）"}`);
    }

    checks.push(`node: ${process.version} / ${process.execPath}`);
    checks.push(`node_modules: ${existsSync(path.join(ROOT, "node_modules")) ? "已安装" : "缺失（npm install）"}`);

    for (const artifact of ["out/extension.js", "out/dev-mcp.mjs"]) {
      const full = path.join(ROOT, artifact);
      checks.push(`${artifact}: ${existsSync(full) ? `已构建（${(await stat(full)).size} bytes）` : "缺失（npm run build）"}`);
    }

    const coreState = core
      ? `运行中 pid=${core.proc.pid ?? "-"}，缓存事件 ${core.events.length} 条`
      : "未启动";
    checks.push(`core 进程: ${coreState}`);
    checks.push(`workspace: ${ROOT}`);

    return text(checks.join("\n"));
  },
);

server.registerTool(
  "dev_build",
  {
    title: "构建 / 类型检查",
    description:
      "运行 esbuild 打包（扩展 + dev MCP），可选先跑 tsc --noEmit。返回错误输出，便于直接定位。",
    inputSchema: {
      typecheck: z.boolean().optional().describe("是否额外运行 tsc --noEmit，默认 true"),
    },
  },
  async ({ typecheck }) => {
    const lines: string[] = [];

    if (typecheck !== false) {
      const tsc = await run(path.join(ROOT, "node_modules", ".bin", "tsc"), ["--noEmit"]);
      lines.push(`## tsc --noEmit (${tsc.durationMs}ms, exit=${tsc.code})`);
      lines.push(tsc.code === 0 ? "✅ 类型检查通过" : tsc.stdout.trim() || tsc.stderr.trim());
      if (tsc.code !== 0) return failure(lines.join("\n"));
    }

    const build = await run(process.execPath, ["esbuild.mjs"]);
    lines.push(`## esbuild (${build.durationMs}ms, exit=${build.code})`);
    lines.push(build.code === 0 ? "✅ 构建完成 → out/extension.js, out/dev-mcp.mjs" : build.stderr.trim() || build.stdout.trim());

    return build.code === 0 ? text(lines.join("\n")) : failure(lines.join("\n"));
  },
);

server.registerTool(
  "core_rpc",
  {
    title: "驱动 Python 内核（JSON-RPC）",
    description:
      "启动/复用内核进程并发送一条 JSON-RPC 请求，返回结果、期间收到的通知，以及最近的 stderr 日志。" +
      "用于在不起 VS Code 的情况下调试 agent 循环与工具调用。",
    inputSchema: {
      method: z.string().describe("RPC 方法名，如 hello / ping / echo"),
      params: z.record(z.string(), z.unknown()).optional().describe("请求参数对象"),
      restart: z.boolean().optional().describe("先杀掉旧进程再启动，默认 false"),
      timeoutMs: z.number().optional().describe("超时毫秒，默认 15000"),
    },
  },
  async ({ method, params, restart, timeoutMs }) => {
    if (restart) stopCore();
    let handle: CoreHandle;
    try {
      handle = startCore();
    } catch (error) {
      return failure(`启动内核失败：${error instanceof Error ? error.message : String(error)}`);
    }

    const eventsBefore = handle.events.length;
    try {
      const result = await callCore(handle, method, params ?? {}, timeoutMs ?? 15_000);
      const newEvents = handle.events.slice(eventsBefore);
      const sections = [
        `## ${method} → result`,
        "```json",
        JSON.stringify(result, null, 2),
        "```",
      ];
      if (newEvents.length > 0) {
        sections.push(`## 期间通知（${newEvents.length}）`, "```json", JSON.stringify(newEvents, null, 2), "```");
      }
      if (handle.stderr.length > 0) {
        sections.push("## 最近 stderr", "```", handle.stderr.slice(-15).join("\n"), "```");
      }
      return text(sections.join("\n"));
    } catch (error) {
      return failure(
        `调用失败：${error instanceof Error ? error.message : String(error)}\n\n## 最近 stderr\n\`\`\`\n${handle.stderr.slice(-15).join("\n")}\n\`\`\``,
      );
    }
  },
);

server.registerTool(
  "vscode_launch",
  {
    title: "启动扩展开发宿主",
    description:
      "以 --extensionDevelopmentPath 启动一个 Extension Development Host，用于人眼验证 UI。返回 pid，不阻塞。",
    inputSchema: {
      folder: z.string().optional().describe("附加打开的工作区目录，默认 test-workspace"),
      disableExtensions: z.boolean().optional().describe("是否 --disable-extensions，默认 true"),
      extraArgs: z.array(z.string()).optional().describe("额外命令行参数"),
    },
  },
  async ({ folder, disableExtensions, extraArgs }) => {
    const args = [
      "--extensionDevelopmentPath",
      ROOT,
    ];
    args.push("--new-window");
    if (disableExtensions !== false) args.push("--disable-extensions");
    args.push(folder ?? path.join(ROOT, "test-workspace"));
    if (extraArgs?.length) args.push(...extraArgs);

    const child = spawn("code", args, { cwd: ROOT, detached: true, stdio: "ignore" });
    const pid = child.pid;
    child.unref();

    if (!pid) return failure("启动失败：未能拿到 pid（检查 `code` 是否在 PATH 中）");
    return text(
      `已启动 EDH，pid=${pid}\n命令：code ${args.join(" ")}\n\n` +
        "提示：改动源码后需要 Reload Window 才会生效；日志可用 edh_logs 工具查看。",
    );
  },
);

server.registerTool(
  "edh_logs",
  {
    title: "读取扩展宿主日志",
    description:
      "定位最新的 VS Code 日志会话，读取 exthost 日志尾部并按正则过滤。用于排查扩展激活失败、内核拉起失败等。",
    inputSchema: {
      lines: z.number().optional().describe("读取尾部行数，默认 120"),
      filter: z.string().optional().describe("正则过滤，默认只保留包含 promptbook/core/error 的行"),
      session: z.string().optional().describe("指定日志会话目录名（logs/ 下的子目录），默认取最新的"),
    },
  },
  async ({ lines, filter, session }) => {
    const logsRoot = codeLogsRoot();
    const sessionDir = session
      ? path.join(logsRoot, session)
      : await newestDir(logsRoot);
    if (!sessionDir || !existsSync(sessionDir)) {
      return failure(`未找到日志目录：${logsRoot}。请先启动一次 VS Code 并打开过窗口。`);
    }

    const files = await collectFiles(sessionDir, /exthost.*\.log$/i);
    if (files.length === 0) {
      return failure(`在 ${sessionDir} 下没找到 exthost 日志。`);
    }

    const withMtime = await Promise.all(
      files.map(async (file) => ({ file, mtime: (await stat(file)).mtimeMs })),
    );
    withMtime.sort((a, b) => b.mtime - a.mtime);

    const picked = withMtime[0]!;
    const tail = await tailFile(picked.file, lines ?? 120);
    const pattern = new RegExp(filter ?? "promptbook|core|error|fail", "i");
    const filtered = tail
      .split(/\r?\n/)
      .filter((line) => pattern.test(line))
      .join("\n");

    return text(
      `日志：${picked.file}\n（会话 ${path.basename(sessionDir)}，共 ${files.length} 个 exthost 日志）\n\n` +
        "```\n" +
        (filtered.trim() || "（过滤后为空，尝试去掉 filter 参数）") +
        "\n```",
    );
  },
);

// ------------------------------------------------------------------ 启动

const transport = new StdioServerTransport();
await server.connect(transport);

const shutdown = (): void => {
  stopCore();
  process.exit(0);
};

// 客户端断开（stdin EOF）时必须主动退出：否则子进程与句柄会把进程吊住
transport.onclose = shutdown;
process.on("SIGINT", shutdown);
process.on("SIGTERM", shutdown);
process.on("exit", stopCore);
