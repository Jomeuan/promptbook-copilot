/**
 * 预检在候选解释器里运行的代码 + 失败归类。
 *
 * 预检必须 `import promptbook_copilot.__main__`，不能只 `import promptbook_copilot`：
 * `__init__.py` 只有一个 `__version__`，第三方依赖缺失（如 langchain_core）时它照样能过，
 * 直到真正启动内核才 ModuleNotFoundError（握手失败，用户只看到 exit code=1）。
 */

/** 传给 `python` 的预检参数。 */
export const PROBE_ARGS = [
  "-c",
  "import promptbook_copilot.__main__, promptbook_copilot; print(promptbook_copilot.__version__)",
] as const;

export type ProbeFailureKind = "missing-core" | "missing-dependency" | "failed";

export interface ProbeFailure {
  kind: ProbeFailureKind;
  /** 缺的模块名（仅 missing-core / missing-dependency 有）。 */
  module?: string;
  /** 给用户看的细节（stderr 尾部）。 */
  error: string;
}

/**
 * 把预检的 stderr 归类：
 * - `missing-core`：连 promptbook_copilot 都 import 不到（PYTHONPATH 没带上 core）；
 * - `missing-dependency`：core 能 import，但缺第三方依赖 → 可以用 pip 自动装；
 * - `failed`：其它错误。
 */
export function classifyProbeFailure(stderr: string, fallback = ""): ProbeFailure {
  const text = stderr.trim() || fallback.trim() || "预检失败";
  const match = /ModuleNotFoundError: No module named ['"]([^'"]+)['"]/.exec(text);
  const module = match?.[1];
  if (!module) return { kind: "failed", error: text };
  if (module === "promptbook_copilot" || module.startsWith("promptbook_copilot.")) {
    return { kind: "missing-core", module, error: text };
  }
  return { kind: "missing-dependency", module, error: text };
}
