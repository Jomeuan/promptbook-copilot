---
name: package-extension
description: "重新打包 promptbook-copilot VS Code 扩展（npm run build → vsce package → code --install-extension）并验证安装结果，区分本地桌面与 Remote SSH 两种安装环境。Use when: 用户说「重新打包扩展并安装」「重新打包并安装」「打包 vsix」「重新安装扩展」「rebuild and install extension」。"
allowed-tools: [safe_run_command, read_file]
---

# 重新打包并安装扩展

一条龙：**build → package → install → verify**。全程在工作区根目录执行。
**安装前先判断环境（本地桌面 / Remote SSH 远端）**，两者的 `code` CLI 与扩展目录不同，装错位置会「明明装了却看不到扩展」。

## 1. 构建

```bash
npm run build
```

= `node esbuild.mjs`：
- esbuild 产出 `out/extension.js`（CJS）、`out/webview.js`（浏览器 IIFE，自建聊天 UI）与 `out/dev-mcp.mjs`（ESM）。

## 2. 打包

```bash
npx --yes @vscode/vsce package --no-dependencies --allow-missing-repository --skip-license
```

- `vsce` 不在 PATH，用 `npx @vscode/vsce`（已缓存在 `~/.npm/_npx/`）。
- `--no-dependencies`：本扩展无 runtime 依赖（`dependencies` 为空），跳过依赖打包。
- `--allow-missing-repository`：`package.json` 没有 `repository` 字段时，跳过「是否继续」的交互确认。
- `--skip-license`：没有 `LICENSE` 文件时，跳过「是否继续」的交互确认。
  这两个参数一起加，`vsce package` 就完全非交互（stdin 关闭也能跑通），不用手动输入 `y`。
- 产物：`promptbook-copilot-<version>.vsix`（版本取自 `package.json`，当前 0.0.1）。
- 打包内容由 `.vscodeignore` 白名单控制：`**` 排除，再按文件类型逐条 `!` 放行（package.json / readme.md / out/* / media/** / core/pyproject.toml / core/src/promptbook_copilot/**/*.py / .agents 各子目录的约定文件，详见文件内注释）。

## 3. 判断安装环境（先做这一步）

```bash
echo "SSH_CONNECTION=${SSH_CONNECTION:-<unset>}"; which -a code
```

- **Remote SSH 远端终端**：`SSH_CONNECTION` 非空，且 `code` 第一个命中
  `~/.vscode-server/cli/servers/<commit>/server/bin/remote-cli/code`。
  在 VS Code 远程窗口的集成终端里，它会被自动放到 PATH 最前面，所以裸 `code` 就是远端 CLI。
- **本地桌面**：`SSH_CONNECTION` 为空；Linux 上为 `/usr/bin/code`（或 `/usr/share/code/bin/code`），
  macOS 为 `/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code`。
- **同一台机器同时两者都有时**（例如本机既是 SSH 主机又装了桌面版）：
  `which -a code` 会列出两条；裸 `code` 走 PATH 第一条，**要装到哪边就用哪边的绝对路径**。
  本次实测：`/usr/bin/code` → `~/.vscode/extensions/`；remote-cli 的 `code` → `~/.vscode-server/extensions/`。

> 本扩展声明了 `extensionKind: ["workspace"]`：连接到 Remote SSH 时它运行在远端，
> **必须装在远端（`~/.vscode-server/extensions/`）才会在远程窗口出现**；只装本地不会生效。
> 远程窗口与本地窗口是两个独立扩展宿主，各自的扩展目录互不可见。

## 4. 安装

### A. Remote SSH（远程窗口要用的场景，推荐）

在**远端终端**（工作区根目录）执行，用远端 CLI：

```bash
code --install-extension promptbook-copilot-0.0.1.vsix --force
```

- 成功输出类似：`Installing extensions on SSH: <host>...` + `was successfully installed`。
- 若 VSIX 是在本地打的，先 `scp` 到远端同一路径，再在远端执行；或直接用远程窗口的
  扩展面板「... → Install from VSIX...」。
- 装完在远程窗口执行 **Developer: Reload Window** 才会加载新版本。

### B. 本地桌面窗口

在**本地终端**（工作区根目录）执行，用本地 CLI：

```bash
/usr/bin/code --install-extension promptbook-copilot-0.0.1.vsix --force
# macOS: "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code" --install-extension ... --force
```

- 装完在本地窗口执行 **Developer: Reload Window**。

> 两边都要用就**分别装两次**：`/usr/bin/code` 装本地，远端终端 `code` 装远端。
> `--force` 覆盖已装版本（同版本号重装必须加）。

## 5. 验证

```bash
# 看 CLI 自身报告（两边分别跑）
code --list-extensions --show-versions | grep -i promptbook

# 看实际落盘目录（远端 / 本地二选一，或都查）
ls ~/.vscode-server/extensions/ | grep -i promptbook   # Remote SSH：jomeuan.promptbook-copilot-0.0.1
ls ~/.vscode/extensions/ | grep -i promptbook          # 本地桌面
```

再确认版本内容对得上（避免「目录是旧版」）：

```bash
node -e "const p=require(process.env.HOME+'/.vscode-server/extensions/jomeuan.promptbook-copilot-0.0.1/package.json'); console.log(p.contributes.views, p.contributes.chatParticipants)"
```

- 新版应有 `contributes.views['promptbook-copilot']`（Webview 聊天视图），且 `chatParticipants` 为 `undefined`。
- 可选：`cmp` 比对安装目录的 `out/extension.js` / `out/webview.js` 与工作区 `out/` 是否一致。

## 已知坑（汇报时顺带提，别擅自改）

- **装了却看不到扩展**：多半是装到了另一个扩展宿主（本地 `~/.vscode/extensions/` vs 远端
  `~/.vscode-server/extensions/`）。Remote SSH 窗口只认后者；用上面的「判断环境」步骤定位，别猜。
- **`.vscodeignore` 的 `!` 规则没有顺序语义**：vsce 把所有 `!` 规则单独收集成 negate 列表，
  文件只要命中任一 negate 就重新纳入，后面的排除行无效。因此不能写
  `!core/src/promptbook_copilot/**` 再靠 `__pycache__` 排除行兜底（会混进约 42 个 `.pyc`）；
  应写成 `!core/src/promptbook_copilot/**/*.py` 按后缀精确放行。
- 同理**不能写 `!.agents/**`**：它会把 `.agents/logs/`（会话日志，几十 ~ 上百 MB）一起打进
  vsix（实测 17 个日志文件 / 解压 ~12.9 MB）。也不能只按子目录写 `!.agents/hooks/**`——
  `**` 会把 hooks 的 `scripts/__pycache__/*.pyc` 一起带上。应按「子目录 + 文件类型」逐条放行
  （如 `!.agents/agents/*.md`、`!.agents/hooks/*/scripts/*.py`）；改完用
  `npx @vscode/vsce ls | grep -E 'logs/|__pycache__|\.pyc$'` 确认为空。
- `vsce package` 缺 `repository` / `LICENSE` 时会弹两次交互确认（`Do you want to continue? [y/N]`）。**加 `--allow-missing-repository --skip-license` 即可跳过**（见第 2 节命令），不要靠手动输入 `y`；或在 `package.json` 补齐字段 / 建 LICENSE 文件。
- 打包后 `package.json` 的 `__metadata` 字段是 vsce 临时加的，不影响语义。

## 汇报要点

1. 构建结果（esbuild 产物大小）
2. vsix 文件名与大小
3. 安装到哪个环境（本地 / Remote SSH，及对应扩展目录）
4. 安装确认（`--list-extensions` 输出 + 落盘目录检查）
5. 上述已知坑
