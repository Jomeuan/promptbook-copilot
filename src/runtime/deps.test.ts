import assert from "node:assert/strict";
import { test } from "node:test";

import { isExternallyManaged, pipInstallArgs } from "./deps";

test("pipInstallArgs: 用目标解释器的 pip 装扩展自带的 core", () => {
  const args = pipInstallArgs("/ext/core");
  assert.deepEqual(args.slice(0, 3), ["-m", "pip", "install"]);
  assert.equal(args[args.length - 1], "/ext/core");
  assert.ok(!args.includes("--break-system-packages"));
});

test("pipInstallArgs: PEP 668 重试才带 --break-system-packages", () => {
  assert.ok(pipInstallArgs("/ext/core", true).includes("--break-system-packages"));
});

test("isExternallyManaged: 识别 pip 的 externally-managed-environment 报错", () => {
  assert.equal(
    isExternallyManaged("error: externally-managed-environment\n\n× This environment is externally managed"),
    true,
  );
  assert.equal(isExternallyManaged("ERROR: Could not find a version"), false);
});
