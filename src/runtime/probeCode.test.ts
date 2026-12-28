import assert from "node:assert/strict";
import { test } from "node:test";

import { classifyProbeFailure, PROBE_ARGS } from "./probeCode";

test("预检脚本 import promptbook_copilot.__main__（才会连带加载第三方依赖）", () => {
  const code = PROBE_ARGS.join(" ");
  assert.match(code, /import promptbook_copilot\.__main__/);
});

test("缺第三方依赖 → missing-dependency，并带模块名", () => {
  const stderr = [
    "Traceback (most recent call last):",
    '  File ".../promptbook_copilot/tools/registry.py", line 13, in <module>',
    "    from langchain_core.tools import BaseTool, StructuredTool",
    "ModuleNotFoundError: No module named 'langchain_core'",
  ].join("\n");
  const failure = classifyProbeFailure(stderr);
  assert.equal(failure.kind, "missing-dependency");
  assert.equal(failure.module, "langchain_core");
});

test("找不到 promptbook_copilot → missing-core（是 PYTHONPATH 的问题，不是缺依赖）", () => {
  const failure = classifyProbeFailure("ModuleNotFoundError: No module named 'promptbook_copilot'");
  assert.equal(failure.kind, "missing-core");
  assert.equal(failure.module, "promptbook_copilot");
});

test("其它错误 → failed", () => {
  const failure = classifyProbeFailure("SyntaxError: invalid syntax", "(empty)");
  assert.equal(failure.kind, "failed");
  assert.match(failure.error, /SyntaxError/);
});
