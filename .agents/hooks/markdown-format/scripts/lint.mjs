// markdown-format hook：用 markdownlint 检查 Markdown 规范，只报告、不写盘。
//
// stdin  : 内核 post-tool payload（`paths` 是本次写入的文件）
// stdout : {"decision": ..., "summary": ..., "findings": [...], "fixHint": ...}
//
// markdownlint-cli2 没有 JSON 输出，这里直接调 markdownlint 库拿结构化结果。
// 库不在工作区依赖里，从 npx 缓存（~/.npm/_npx/*/node_modules/markdownlint）里找。

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";

const MAX_FINDINGS = 10;

function respond(payload) {
  process.stdout.write(JSON.stringify(payload) + "\n");
  return 0;
}

function readStdin() {
  return fs.readFileSync(0, "utf8");
}

function markdownFiles(payload) {
  const paths = payload?.paths;
  if (!Array.isArray(paths)) return [];
  return paths
    .map((item) => String(item))
    .filter((item) => /\.(md|markdown)$/i.test(item) && fs.existsSync(item));
}

// 在 npx 缓存里找 markdownlint 的 exports-promise.mjs（提供 lint）。
function findMarkdownlint() {
  const base = path.join(os.homedir(), ".npm", "_npx");
  let entries = [];
  try {
    entries = fs.readdirSync(base);
  } catch {
    return null;
  }
  for (const entry of entries) {
    const candidate = path.join(
      base,
      entry,
      "node_modules",
      "markdownlint",
      "lib",
      "exports-promise.mjs",
    );
    if (fs.existsSync(candidate)) return candidate;
  }
  return null;
}

function toFinding(file, item) {
  const rule = Array.isArray(item.ruleNames) ? item.ruleNames[0] : "";
  const detail = item.errorDetail ? ` [${item.errorDetail}]` : "";
  return {
    file,
    line: item.lineNumber,
    rule,
    text: `${item.ruleDescription}${detail}`,
  };
}

async function main() {
  let payload;
  try {
    payload = JSON.parse(readStdin());
  } catch {
    return respond({ decision: "warn", summary: "stdin 不是 JSON" });
  }
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    return respond({ decision: "warn", summary: "stdin 不是 JSON 对象" });
  }

  const files = markdownFiles(payload);
  if (files.length === 0) {
    return respond({ decision: "pass", summary: "没有需要检查的 Markdown 文件" });
  }

  const modulePath = findMarkdownlint();
  if (!modulePath) {
    return respond({
      decision: "warn",
      summary: "markdownlint 未安装，markdown-format 没有执行（hook 未生效）",
      fixHint: "安装 markdownlint：npx markdownlint-cli2 --version（或 npm i -D markdownlint）",
    });
  }

  let lint;
  try {
    ({ lint } = await import(pathToFileURL(modulePath).href));
  } catch (error) {
    return respond({
      decision: "warn",
      summary: `markdownlint 加载失败：${String(error?.message || error).slice(0, 300)}`,
    });
  }

  let results;
  try {
    results = await lint({ files, config: { default: true } });
  } catch (error) {
    return respond({
      decision: "warn",
      summary: `markdownlint 执行失败：${String(error?.message || error).slice(0, 300)}`,
    });
  }

  const findings = [];
  for (const [file, items] of Object.entries(results)) {
    for (const item of items) findings.push(toFinding(file, item));
  }

  if (findings.length === 0) {
    return respond({ decision: "pass", summary: "markdownlint 通过" });
  }

  return respond({
    decision: "feedback",
    summary: `markdownlint 发现 ${findings.length} 个问题`,
    findings: findings.slice(0, MAX_FINDINGS),
    fixHint: "按 markdownlint 的建议修正（空行 / 标题层级 / 列表缩进等）；不要用注释关闭规则掩盖。",
  });
}

main().then(
  (code) => process.exit(code),
  (error) => {
    process.stdout.write(
      JSON.stringify({
        decision: "warn",
        summary: `markdown-format 异常：${String(error?.message || error).slice(0, 300)}`,
      }) + "\n",
    );
    process.exit(0);
  },
);
