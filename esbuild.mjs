// 三个构建目标：
//   out/extension.js  —— 扩展本体（CJS，vscode 外部化）
//   out/webview.js    —— 自建聊天 UI（浏览器 IIFE，无 Node 依赖）
//   out/dev-mcp.mjs   —— 开发用 MCP server（ESM，SDK 打包进去，自包含）
import * as esbuild from "esbuild";

const watch = process.argv.includes("--watch");

/** @type {import('esbuild').BuildOptions} */
const common = {
  bundle: true,
  sourcemap: true,
  logLevel: "info",
  platform: "node",
};

/** @type {import('esbuild').BuildOptions} */
const extension = {
  ...common,
  entryPoints: ["src/extension.ts"],
  outfile: "out/extension.js",
  format: "cjs",
  target: "node20",
  external: ["vscode"],
};

/** @type {import('esbuild').BuildOptions} */
const webview = {
  ...common,
  entryPoints: ["src/webview/main.ts"],
  outfile: "out/webview.js",
  format: "iife",
  target: "es2022",
  platform: "browser",
  banner: {
    js: "// webview 聊天前端 —— 由 `npm run build` 生成，请勿手改",
  },
};

/** @type {import('esbuild').BuildOptions} */
const devMcp = {
  ...common,
  entryPoints: ["tools/dev-mcp/src/index.ts"],
  outfile: "out/dev-mcp.mjs",
  format: "esm",
  target: "node20",
  banner: {
    js: "// dev MCP server —— 由 `npm run build` 生成，请勿手改",
  },
};

if (watch) {
  const ctxs = await Promise.all([
    esbuild.context(extension),
    esbuild.context(webview),
    esbuild.context(devMcp),
  ]);
  await Promise.all(ctxs.map((c) => c.watch()));
  console.error("[esbuild] watching…");
} else {
  await Promise.all([esbuild.build(extension), esbuild.build(webview), esbuild.build(devMcp)]);
}
