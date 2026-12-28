import { execFile } from "node:child_process";
import { existsSync } from "node:fs";
import * as path from "node:path";
import * as vscode from "vscode";

import { classifyProbeFailure, PROBE_ARGS, type ProbeFailure } from "./probeCode";

export interface PythonResolution {
  python: string;
  source: string;
}

/**
 * 按优先级列出候选解释器。
 *
 * 按设计只认 `promptbookCopilot.python.path` + 常规约定（工作区 .venv → PATH），
 * 不读 `ms-python.python` 选中的解释器。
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

export type ProbeCoreResult = { ok: true; version: string } | ({ ok: false } & ProbeFailure);

/**
 * 预检：这个解释器能不能真正把内核跑起来。
 *
 * 必须 import promptbook_copilot.__main__（见 probeCode.ts）：只 import promptbook_copilot
 * 不够（`__init__.py` 只有 `__version__`，缺第三方依赖也能过）。失败时按
 * missing-core / missing-dependency / failed 归类，供上层决定是否提供「安装依赖」。
 */
export function probeCore(python: string, pythonPath: string): Promise<ProbeCoreResult> {
  return new Promise((resolve) => {
    execFile(
      python,
      [...PROBE_ARGS],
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
        const failure = classifyProbeFailure(String(stderr), error.message || String(error));
        resolve({ ok: false, ...failure });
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

/** core 包根目录（含 pyproject.toml）：`pip install <coreDir>` 的入参。 */
export function resolveCoreDir(workspaceRoot: string, extensionPath: string): string {
  return path.dirname(resolveCorePath(workspaceRoot, extensionPath));
}
