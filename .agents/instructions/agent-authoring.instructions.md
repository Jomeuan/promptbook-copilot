---
name: agent-authoring
description: 在本仓库 .agents/ 下编写 agent / instruction / skill / hook / mcp/<name>.json / variable-injection.json 的字段规则、校验方式与红线。
applyTo: [".agents/agents/**"]
alwaysApply: false
priority: 10
---

# 在 `.agents/` 下写配置

只认工作区根目录的 `.agents/`：不读 `~/`，不向父 / 子目录继承，**也不读
`.github/copilot-instructions.md`**。每次改完用 `agent.validate` 与
`prompt.inspect` 自查。

## 目录

```text
.agents/
├── agents/<name>.agent.md          # 一个 agent = 一份 system 提示词
├── agents/variable-injection.json  # 变量定义（变量名 -> 命令，缺省 = 不注入）
├── instructions/<topic>.instructions.md
├── skills/<name>/SKILL.md
├── hooks/<name>/hook.json + scripts/
└── mcp/<name>.json                 # 单个 MCP server（也可写 {"servers": {...}}）
```

## agent.md

- 路径 `.agents/agents/<name>.agent.md`，`name` 与文件名一致（kebab-case）。
- 遵循 VS Code `.agent.md` 规范：frontmatter 必填 `name` / `description`；
  可选 `model` / `tools` / `hooks`。
- `model` 会覆盖 `promptbookCopilot.model`（内核取 `agent.model or config.model`）：
  写了它，设置里的主模型就不生效；不需要就别写。
- `tools` 写字符串或字符串数组，在 frontmatter 中声明：
  - `tools: ['*']`：当前工具策略下的全部可用工具；
  - `tools: [read, edit]`：按工具组声明；
  - `tools: [read_file, safe_run_command]`：按具体工具名声明（也接受
    `jomeuan.promptbook-copilot/read_file` 这种扩展完整引用）；
  - 不写 `tools`：沿用当前策略下的全部可用工具；`tools: []`：明确不给任何工具。
- 可用工具：`load_skill` / `read_file` / `write_file` / `delete_file` /
  `safe_run_command` / `run_in_background` / `task_status` / `task_log` /
  `task_cancel` / `context_recall` / `search_files`；分组：`read` / `edit` /
  `shell` / `search` / `mcp` / `rag`；VS Code 别名 `execute` 等价于 `shell`。
  引用不存在的工具 = 编译错误。
- **没有 `{{tools:*}}` 占位符**：已移除，正文写了直接报错。工具说明由
  function calling 的 `tools[]` schema 提供，system 里不要重复罗列。
- 内置工具只由内核 agent 循环调用；扩展改用自建 Webview 外壳后不再向 VS Code Configure Tools 暴露工具（不依赖 Copilot）。
- `{{var:<name>}}` / `{{skills:index}}` 是占位符：`{{var:<name>}}` 必须逐个
  声明，**`{{env}}` / `{{env:all}}` 已移除**（写了 = 编译错误）；变量在
  `.agents/agents/variable-injection.json` 定义。同一占位符写两次 = 编译错误。
- **没有 `{{instructions}}`**（D24）：全局 `AGENTS.md` 已取消；跨任务都成立的
  规则写成 `.agents/instructions/<topic>.instructions.md`（`alwaysApply: true`，
  或写具体 `applyTo`）。
- `hooks` 只能引用已声明的 hook 名；`critic` 是唯一可在 `hook.json` 里声明的
  内置 hook，写了才跑。`pre-tool` 的工具权限规则由 `.agents/hooks/` 下的用户
  hook 实现（如 `block-sudo` / `block-terminal-file-write`），需要在 agent 的
  `hooks.pre-tool` 里声明才会执行。
- **辅助 agent**：`.agents/agents/critic.agent.md`（`post-run` critic 评审策略）
  与可选的 `.agents/agents/turn-summary.agent.md`（Turn 摘要策略）。它们只提供
  提示词（可选 `model`）、不参与主循环：**不能声明 `tools` / `hooks`**（写了 =
  启动错误），只支持 `{{var:<name>}}` 占位符；内核固定追加 JSON 输出契约
  （其余系统提示词全部写在 agent.md 里）。critic 接收并评审完整对话 messages
  （含工具调用与真实返回）。文件缺失则使用内核默认提示词。
- 正文别罗列工具签名；要写就写"什么时候用、什么时候别用"这种模型看不到的策略。

## variable-injection.json

每个变量 = 用户自己写的一条命令；内核与扩展都不内置变量（**没有默认变量集**）。
只有 `.agent.md` 里实际写了 `{{var:<name>}}` 的变量才会执行命令。

```json
{
  "enabled": true,
  "variables": {
    "workspace": { "command": "pwd" },
    "git": { "command": "git status --short --branch" },
    "python": { "command": "python --version", "timeoutMs": 3000 },
    "project-tree": {
      "command": "find . -maxdepth 2 -type d | sort",
      "format": "block",
      "maxChars": 2000
    }
  }
}
```

- `variables` 是对象：`变量名 -> { command, timeoutMs?, format?, maxChars? }`；
  `command` 可为 shell 字符串或 argv 数组，在 workspace 根下执行；非 0 / 超时
  / 空输出渲染为「未知」。
- `format`：`inline`（默认，压成单行，默认上限 300 字符）或 `block`（保留多行，
  默认上限 4000 字符）；`maxChars` 可覆盖上限。
- 文件缺失或 `variables` 为空 ⇒ **不注入任何变量**（没有内置兜底）。
- `enabled: false` 不执行任何变量命令，占位符渲染为空；`probes` / `fields` / `hide` / `agents` 都已移除，写了会报错。
- 旧路径 `.agents/env-injection.json` 会报迁移错误。**不要**把环境变量/密钥放进 JSON 或命令输出。

## instructions

- 只有 `<topic>.instructions.md`（`AGENTS.md` 已取消，D24）；必须带 frontmatter：
  `description`、`applyTo`（glob 数组）、`alwaysApply`（默认 false）、`priority`
  （默认 50）。
- `applyTo` 相对工作区根、正斜杠；不支持 `..`、绝对路径、`~`。
- 一条规则一个文件，单文件 ≤400 tok；只在命中文件时才注入，命中后常驻。
- 一个 topic 只在一种语言 / 目录上用；需要"永远生效"才设 `alwaysApply: true`。

## skills

- 路径 `.agents/skills/<name>/SKILL.md`，`name` 与目录同名（kebab-case）。
- frontmatter 必填 `name` / `description`；`description` 必须含 `Use when:` 触发词，
  Router 只靠它选择。
- 可选 `allowed-tools`（本技能需要的工具）；引用未在 agent 中放行的工具会被裁掉，不是报错。
- 正文 ≤3000 tok；长代码、模板、参考链接放 `assets/` 或 `references/`，正文只写指针。

## hooks

- 路径 `.agents/hooks/<name>/hook.json`，同名目录放 `scripts/`。
- 必填 `name` / `events` / `matcher` / `command`；可选 `timeoutMs`（默认 30s）、`blocking`、`onFailure`、`priority`、`writes`。
- **`critic` 是唯一例外**：它是内置实现，`hook.json` 只写参数、**不写
  `command` / `script`**（写了 = 启动错误）。行为参数可配 `temperature` /
  `maxTokens` / `triggers` / `maxFindings` / `maxRevisions`；模型 / 端点 /
  密钥走 VS Code 设置 `promptbookCopilot.criticModel` / `criticBaseUrl` /
  `criticApiKeyEnv`（`hook.json` 里写 `model` / `baseUrl` / `apiKeyEnv` =
  启动错误），文件不存在则用主模型。
- `events` 取值：`conversation.open` / `turn.start` / `pre-step` / `pre-tool` /
  `post-run` / `post-tool` / `turn.end`。`pre-tool` hook 在每次工具调用执行前收到
  payload（工具名、参数、`goal`、`userMessage`、`messages` 等）；返回 `block` /
  `feedback` 时该次工具调用不执行。
- `matcher` 支持 `tool` / `path`（glob）/ `language` / `final`（是否最终答复）。
- 输出走 stdout 的 JSON：`{"decision":"pass|warn|feedback|block","summary":"…","findings":[…],"fixHint":"…"}`。
- 只读：不得改工作区文件；需要修复就返回 `feedback` 让模型走工具（写文件仍受 diff 审批约束）。
- 非 0 退出且无 JSON → 记为 `warn` 并留 stderr，**不中断 Run**；别靠退出码表达"不通过"。
- `command` 用相对路径并基于 hook 目录解析（`${HOOK_DIR}`），不要写死本机绝对路径。

## mcp

- 只认工作区 `.agents/mcp/<name>.json`：每个文件一个 server，可直接写单个
  server 对象（名字取 `name` 或文件名），也可写 VS Code `mcp.json` 同键位的
  `{"servers": {...}}`。按 server 名覆盖（文件名排序后读的覆盖先读的）。
  不读 `.agents/mcp.json`，不兼容 `.vscode/mcp.json`。
- server 配置：`type: "stdio"` 用 `command` / `args` / `env` / `cwd`；
  `type: "http"`（或 `sse`）用 `url` / `headers`。`type` 缺省时按是否给了
  `command` / `url` 推断。
- 工具注册名 `mcp__<server>__<tool>`（组 `mcp`）：agent `tools: [mcp]` 或写
  具体工具名即可见；server 启动失败其工具整体下线并在 warnings 里提示。
- 密钥用 `${env:VAR}`，不要把 token 写进仓库；`${workspaceFolder}` 会换成本工作区根。
- 每次 `agent.validate` / `prompt.inspect` / `chat.start` 重读配置；server 的配置变了会重连。

## 自查

1. `agent.validate`：未知占位符 / 未知工具 / 未知 hook / frontmatter 缺失 / 超预算，都带文件与行号。
2. `prompt.inspect`：确认 layers、injections、tools 与预期一致。
3. 新 hook 先单独手跑一遍：`echo '{}' | <command>`，确认输出是合法 JSON。

## 红线

- 不写 `~/` 或跨工作区路径；不复制别人仓库的 hook 而不改路径。
- 不把密钥、绝对家目录写进任何 `.agents/` 文件。
- 引用不存在的工具 / hook / skill = 启动失败，不做静默降级。
- 不要在 `.agents/` 里放业务提示词之外的实现代码；脚本属于 hook 目录。
