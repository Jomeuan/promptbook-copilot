import { spawn } from "node:child_process";
import { StringDecoder } from "node:string_decoder";

/** 自动 / 手动安装 core 依赖的结果。 */
export interface DepsInstallResult {
  ok: boolean;
  /** 是否是 PEP 668 的 externally-managed-environment，且已自动加 --break-system-packages 重试。 */
  retriedBreakSystemPackages: boolean;
  /** 子进程输出尾部（失败时定位用）。 */
  output: string;
}

export interface InstallCoreOptions {
  onLine?: (line: string) => void;
  signal?: AbortSignal;
  /** 已识别为 externally-managed-environment 时是否自动加 --break-system-packages 重试（默认 true）。 */
  allowBreakSystemPackages?: boolean;
}

/** 传给 `python` 的 pip 安装参数：装扩展自带的 core（及其第三方依赖）。 */
export function pipInstallArgs(coreDir: string, breakSystemPackages = false): string[] {
  return [
    "-m",
    "pip",
    "install",
    "--disable-pip-version-check",
    "--no-input",
    ...(breakSystemPackages ? ["--break-system-packages"] : []),
    coreDir,
  ];
}

export function isExternallyManaged(output: string): boolean {
  return /externally-managed-environment/i.test(output);
}

/**
 * 用目标解释器自己的 pip，安装扩展自带的 core（`<extensionPath>/core`）及其依赖。
 * 装到该解释器自己的环境里，下次预检 `import promptbook_copilot.__main__` 就能过。
 */
export async function installCoreDependencies(
  python: string,
  coreDir: string,
  options: InstallCoreOptions = {},
): Promise<DepsInstallResult> {
  const first = await runPip(python, pipInstallArgs(coreDir), options);
  if (first.ok) return { ok: true, retriedBreakSystemPackages: false, output: first.output };

  if (options.allowBreakSystemPackages !== false && isExternallyManaged(first.output)) {
    const retry = await runPip(python, pipInstallArgs(coreDir, true), options);
    return { ok: retry.ok, retriedBreakSystemPackages: true, output: retry.output };
  }

  return { ok: false, retriedBreakSystemPackages: false, output: first.output };
}

interface RunPipResult {
  ok: boolean;
  output: string;
}

const TIMEOUT_MS = 10 * 60_000;
const TAIL_LINES = 40;

function runPip(python: string, args: string[], options: InstallCoreOptions): Promise<RunPipResult> {
  return new Promise((resolve) => {
    const child = spawn(python, args, {
      env: {
        ...process.env,
        PYTHONUTF8: "1",
        PYTHONIOENCODING: "utf-8",
        PIP_DISABLE_PIP_VERSION_CHECK: "1",
      },
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
    });

    const tail: string[] = [];
    const pushLine = (line: string): void => {
      const text = line.trimEnd();
      if (!text) return;
      tail.push(text);
      if (tail.length > TAIL_LINES) tail.shift();
      options.onLine?.(text);
    };

    const decoder = new StringDecoder("utf8");
    let pending = "";
    const feed = (chunk: Buffer): void => {
      pending += decoder.write(chunk);
      const parts = pending.split(/\r?\n/);
      pending = parts.pop() ?? "";
      for (const line of parts) pushLine(line);
    };
    child.stdout.on("data", feed);
    child.stderr.on("data", feed);

    let settled = false;
    let timer: NodeJS.Timeout | undefined;
    const finish = (ok: boolean, extra?: string): void => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      const rest = pending + decoder.end();
      if (rest.trim()) pushLine(rest);
      if (extra) tail.push(extra);
      resolve({ ok, output: tail.join("\n") });
    };

    timer = setTimeout(() => {
      child.kill("SIGKILL");
      finish(false, `（pip install 超时 ${TIMEOUT_MS / 1000} 秒）`);
    }, TIMEOUT_MS);

    child.on("error", (error) => finish(false, error.message));
    child.on("close", (code) => finish(code === 0, code === 0 ? undefined : `（pip 退出码 ${code ?? "?"}）`));

    options.signal?.addEventListener("abort", () => {
      child.kill("SIGKILL");
      finish(false, "（已取消）");
    });
  });
}
