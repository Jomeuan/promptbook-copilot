import { execFile } from "node:child_process";
import { existsSync } from "node:fs";
import * as path from "node:path";
import * as vscode from "vscode";

export interface PythonResolution {
  python: string;
  source: string;
}

/**
 * 按优先级列出候选解释器。
 *
 * 注意：这里刻意**不**调用 `ms-python.python` 的 exports API —— 那不是稳定接口，
 * 且失败时很难诊断。等 P2 需要时再加一档，且必须 try/catch 兜住。
 */
export function pythonCandidates(workspaceRoot: string): PythonResolution[] {
  const out: PythonResolution[] = [];
  const configured = vscode.workspace
    .getConfiguration("promptbookCopilot")
    .get<string>("python.path")
    ?.trim();
  if (configured) out.push({ python: configured, source: "设置 promptbookCopilot.python.path" });

  // 只认工作区自己的 .venv：打开 `test-workspace/` 这类子目录时，
  // 用工作区设置 promptbookCopilot.python.path 指回仓库的解释器。
  const venv =
    process.platform === "win32"
      ? path.join(workspaceRoot, ".venv", "Scripts", "python.exe")
      : path.join(workspaceRoot, ".venv", "bin", "python");
  if (existsSync(venv)) out.push({ python: venv, source: "工作区 .venv" });

  for (const name of ["python3", "python"]) {
    // 只判断命令名，交给 spawn 去 PATH 里找；找不到会在 spawn 时报错并提示
    if (which(name)) out.push({ python: name, source: `PATH 中的 ${name}` });
  }
  return out;
}

/**
 * 预检：这个解释器能不能 import promptbook_copilot。
 *
 * 打开一个没有 `.venv` 的目录时，PATH 里的 `python3` 往往没装依赖，
 * 直接 spawn 只会得到 `exit code=1` 和一行 stderr。这里提前跑一次
 * `python -c "import promptbook_copilot"`，把真实原因带回给用户。
 */
export function probeCore(
  python: string,
  pythonPath: string,
): Promise<{ ok: true; version: string } | { ok: false; error: string }> {
  return new Promise((resolve) => {
    execFile(
      python,
      ["-c", "import promptbook_copilot; print(promptbook_copilot.__version__)"],
      {
        env: {
          ...process.env,
          PYTHONPATH: pythonPath,
          PYTHONUNBUFFERED: "1",
          PYTHONUTF8: "1",
          PYTHONIOENCODING: "utf-8",
        },
        timeout: 20_000,
        encoding: "utf8",
      },
      (error, stdout, stderr) => {
        if (!error) {
          resolve({ ok: true, version: String(stdout).trim() });
          return;
        }
        const detail = String(stderr).trim() || error.message || String(error);
        resolve({ ok: false, error: detail.split("\n").slice(-3).join("\n") });
      },
    );
  });
}

function which(command: string): boolean {
  const dirs = (process.env.PATH ?? "").split(path.delimiter).filter(Boolean);
  const exts = process.platform === "win32" ? [".exe", ".cmd", ".bat", ""] : [""];
  return dirs.some((dir) => exts.some((ext) => existsSync(path.join(dir, command + ext))));
}

/** 内核源码目录：优先工作区 `core/src`，安装态回退到扩展自带副本。 */
export function resolveCorePath(workspaceRoot: string, extensionPath: string): string {
  const inWorkspace = path.join(workspaceRoot, "core", "src");
  if (existsSync(path.join(inWorkspace, "promptbook_copilot"))) return inWorkspace;
  return path.join(extensionPath, "core", "src");
}
