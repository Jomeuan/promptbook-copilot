# Promptbook Copilot

## 项目定位

Promptbook Copilot —— 自建 agent：**Python 内核 + VS Code 薄壳，提示词完全可控**。
这个项目要把这些掌控权拿回来——system 提示词、
技能、指令、hook、MCP 全部由工作区 `.agents/` 下的文件决定；内核几乎不夹带任何
自带文案，只保留少量固定的 JSON 输出格式。

- **提示词完全可控**：`.agents/agents/<name>.agent.md` 的正文就是本 Run 的
  system 提示词，逐字生效（没有隐藏的协议层或工具索引层）。
- **内核与外壳解耦**：agent 循环 / 提示词装配 / 上下文压缩都在 Python 内核
  （`core/`，无 VS Code 依赖，可独立运行与测试）；`src/` 是 VS Code 薄壳，
  只做 Webview 聊天视图 + 宿主能力桥（写文件、终端、诊断）。两者用
  JSON-RPC 2.0 / NDJSON（stdio）双向通信。
- **约定优先**：只认工作区根目录的 `.agents/`；不读 `~/`，不向父 / 子目录
  继承，不读 `.github/copilot-instructions.md`。
- **可观测**：每次请求、每条事件、每次 hook 调用都落盘，可回放、可 diff
  （见「log」）。

## ai声明

许愿式编程^o^

## quick-start

### 一次性安装

```bash
bash scripts/setup.sh
```

脚本做五件事：创建 `.venv` → `pip install -e "./core[dev]"` →
`npm install` → `npm run build` → 内核单测。

### 跑起来

1. 命令面板 → **「Promptbook Copilot: 设置 API Key」**
   （存进 VS Code 加密存储，内核会自动重启）。
2. 命令面板 → **「Promptbook Copilot: 校验 .agents 约定」**，确认
   agent / 工具 / hook / 变量合法。
3. 点活动栏的 Promptbook 图标（或命令 **「打开聊天视图」**）开始聊天。
4. 排障用 **「诊断：内核握手与环境自检」**；看请求用
   **「查看交互明细（发给模型的完整提示词）」** / **「打开 requests.jsonl」**。

不开 VS Code 也能验证内核（模拟宿主回调）：

```bash
PROMPTBOOK_COPILOT_API_KEY=sk-xxx npm run e2e -- \
  "用 safe_run_command 跑 ls 看一眼 core 目录"
```

### 常用开发命令

| 命令 | 作用 |
| --- | --- |
| `npm run build` | 打包扩展 + Webview 前端 + dev MCP（esbuild） |
| `npm run watch` | 监听构建 |
| `npm run typecheck` | `tsc --noEmit` |
| `npm run test:core` | 内核 pytest |
| `npm run test:host` | 宿主侧 node:test |
| `npm run e2e` | 不起 VS Code 的端到端脚本 |
| `npm run dev:mcp` | tsx 直跑 dev MCP |

## 特性总览

- **自建 Webview 聊天视图**（不依赖 GitHub Copilot 登录）：流式回复、
  可折叠工具 / 后台任务卡片、hook / 压缩 / 错误提示、用量页脚、
  Enter 发送 / Shift+Enter 换行、代码块复制、外链打开、停止按钮。
- **写盘有可审阅的变更卡片**：`N files changed +X -Y` + Keep / Undo
  （先落盘、后审阅）；`write_file` / `delete_file` 经宿主 `WorkspaceEdit`，
  可在编辑器撤销。
- **会话管理与持久化**：多会话并行、切换、重命名、删除；日志落盘、
  可恢复——见「会话管理」。
- **`.agents` 全栈约定**：agent / instruction / skill / hook / mcp /
  变量注入，见以下各节。
- **长任务**：`run_in_background` + 通知器（任务完成自动唤醒）、事件溯源
  的会话日志、`run.resume` 续跑、上下文压缩。
- **会话终端条**：`safe_run_command` 运行不再自动弹出并抢走终端焦点；
  顶部常驻条显示该会话终端最近一条命令（运行中实时刷新时长/输出；结束后
  保留命令、耗时与退出码），可展开看输出、打开终端、Ctrl-C 终止。
- **可观测**：`requests.jsonl` / `events.jsonl` / `transcript.md`，见「log」。

### 会话管理

- **多会话**：会话列表按 `updatedMs` 倒序，显示标题、预览、轮数、
  相对时间、`● 运行中`。
- **操作**：切换、重命名（✎，标题最多 120 字）、删除（🗑，二次确认）、
  新会话。新会话在发第一条消息时创建，标题从第一条 prompt 派生（前 60 字）。
- **并发**：每个会话有独立的 run；运行中可以先输入（等本轮结束后发送），
  也可以切到别的会话新建 / 继续，互不影响。
- **会话即目录**：`<workspace>/.agents/logs/promptbook/<conversationId>/`
  （见「log」）。会话列表、加载都基于它。
- **重开可回放**：`session.load` 把会话日志还原成 Webview 可重放的
  turns + history（切换旧会话时用）。
- **续跑**：`run.resume` / 命令「续跑上次任务（恢复上下文）」读会话日志
  恢复上下文，从断点接着做。
- **按会话的终端**：`safe_run_command` 的终端按 conversationId 复用；不再自动弹出
  抢焦点，状态改由顶部「会话终端」条展示（见特性总览）。该条常驻：跑完不消失，
  保留「已结束 · 耗时 · 退出码」，切换会话 / 重开 webview 也能看到（init.terminalRun）。
  终端显式建在终端面板
  （`createTerminal({ location: TerminalLocation.Panel })`）：若用户设置
  `terminal.integrated.defaultLocation: "editor"`，不传 location 的 `createTerminal`
  会直接打开终端编辑器并抢走焦点（不经 `show()`），所以这里必须 pin 到 Panel。

### 配置

配置以 VS Code 设置为入口（前缀 `promptbookCopilot.`，完整定义见
`package.json` 的 `contributes.configuration`）：

- `promptbookCopilot.baseUrl`（默认 `https://api.deepseek.com`）：
  OpenAI 兼容端点。
- `promptbookCopilot.model`（默认 `deepseek-chat`）：主模型。
- `promptbookCopilot.agent`（默认 `default`）：用哪个
  `.agents/agents/<name>.agent.md`。
- `promptbookCopilot.python.path`（默认 `""`）：Python 解释器；留空依次试
  设置 → 工作区 `.venv` → PATH 的 python3。
- `promptbookCopilot.maxSteps`（默认 `512`）：单次 Run 的模型调用（Step）上限。
- `promptbookCopilot.maxToolCalls`（默认 `512`）：单次 Run 的工具调用上限。
- `promptbookCopilot.contextWindowTokens`（默认 `128000`）：模型最大上下文
  窗口（token），不自动探测，换模型要改。
- `promptbookCopilot.contextTokens`（默认 `0.6`）：触发上下文压缩的阈值
  （小数 = 窗口比例；>1 的整数 = 绝对 token）。
- `promptbookCopilot.contextTargetTokens`（默认 `0.3`）：压缩目标阈值，
  触发后继续折叠直到回落到它以下。
- `promptbookCopilot.toolScope`（默认 `standard`）：工具权限，
  `readonly` / `standard`。
- `promptbookCopilot.logRequests`（默认 `true`）：把每次模型调用的完整
  payload 写 `requests.jsonl`。
- `promptbookCopilot.router`（默认 `off`）：技能路由，`off` 全量索引；
  `llm` 每 Turn 模型直选（fail-open）。
- `promptbookCopilot.routerModel`（默认 `""`）：Router 用的模型。
- `promptbookCopilot.criticModel`（默认 `""`）：critic 评审模型
  （留空 = 本轮主模型）。
- `promptbookCopilot.criticBaseUrl`（默认 `""`）：critic 的 base_url。
- `promptbookCopilot.criticApiKeyEnv`（默认 `""`）：critic 专用 API Key
  的环境变量名（只写变量名）。
- `promptbookCopilot.reasoningEffort`（默认 `none`）：思考模式与强度。

- **API Key**：命令「设置 API Key」存进 VS Code 加密存储；命令行直接跑
  内核时用环境变量 `PROMPTBOOK_COPILOT_API_KEY`。**不要**写进任何文件。
- `contextTokens` / `contextTargetTokens` 的取值：`(0,1)` 的小数 = 占
  `contextWindowTokens` 的比例；`1` = 整个窗口；`>1` 的整数 = 绝对
  token 数；其余回落默认。
- 内核配置全走环境变量（`PROMPTBOOK_COPILOT_*`），由扩展 spawn 时注入；
  常改的还有 `PROMPTBOOK_COPILOT_SESSIONS_DIR`（会话日志根，扩展设为工作区
  `.agents/logs/promptbook`）、`PROMPTBOOK_COPILOT_WORKSPACE`、
  `PROMPTBOOK_COPILOT_JOURNEY`。
- `contextWindowTokens` / `contextTokens` / `contextTargetTokens` /
  `reasoningEffort` 修改后内核会自动重启。
- 解释器预检失败时，「Promptbook Copilot: 安装 Python 依赖」会用该解释器
  把扩展自带的 `core/` 装好并重启内核。

### .agents 目录结构

```text
<workspace>/
└── .agents/
    ├── agents/
    │   ├── <name>.agent.md          # 一个 agent = 一份 system 提示词
    │   └── variable-injection.json  # 变量定义（{{var:<name>}} 的数据源）
    ├── instructions/<topic>.instructions.md  # 规则（applyTo / alwaysApply）
    ├── skills/<name>/SKILL.md       # 其他 harness 也可共用
    ├── hooks/<name>/                # 一个 hook 一个目录，自带脚本
    │   ├── hook.json                # 事件 / matcher / timeout
    │   └── scripts/
    └── mcp/<name>.json              # 每个 MCP server 一个文件
```

只认工作区根目录的 `.agents/`（不读 `~/`，不向父 / 子目录继承）。改完用
命令「校验 .agents 约定」（或 dev MCP 的 `agent.validate`）自查。运行期日志在
`.agents/logs/promptbook/<conversationId>/`，不是约定输入。

### .agent.md

`.agents/agents/<name>.agent.md`：一个 agent = 一份 system 提示词，
`promptbookCopilot.agent` 按名字选用（默认 `default`）。

- frontmatter 必填 `name`（= 文件名，kebab-case）/ `description`；可选
  `model` / `tools` / `hooks`。**`model` 会覆盖 `promptbookCopilot.model`**
  （内核取 `agent.model or config.model`）：写了它，设置里的主模型就不生效。
- **正文就是 system 提示词**，逐字生效：没有 L0 协议层、没有 tool 索引层。
- `tools` 是**声明即权限**：`['*']` 当前策略下全部可用工具；`[read, edit]`
  按工具组；`[read_file, safe_run_command]` 按工具名；不写 = 沿用当前
  策略下全部可用；`[]` = 明确不给任何工具；引用不存在的工具 = 启动错误。
- 工具组：`read` / `edit` / `shell` / `search` / `mcp` / `rag`（`execute`
  等价 `shell`）。按工具名时也接受
  `jomeuan.promptbook-copilot/read_file` 完整引用。
- 工具说明与参数 schema 由 function calling 的 `tools[]` 下发；
  **正文别罗列工具签名**，只写「什么时候用、什么时候别用」这类策略。
- `hooks` 只能引用已声明的 hook 名（详见「hook」）；引用不存在的 hook
  = 启动错误。
- 占位符只有两种：`{{var:<name>}}`（见「插值注入」）与 `{{skills:index}}`
  （技能索引）。未知 / 重复占位符 = 编译错误。`{{tools:*}}`、
  `{{instructions}}`、`{{env}}` 等已移除，写了报错。
- 辅助 agent（只提供提示词，不参与主循环，不能声明 `tools` / `hooks`）：
  `critic.agent.md`（post-run 评审策略）。

#### 插值注入

`.agents/agents/variable-injection.json` 定义 `{{var:<name>}}` 的值：
**每个变量是用户自己写的一条命令**，内核不内置任何变量；只有 agent 正文
实际写了的占位符才会执行对应命令。

```json
{
  "enabled": true,
  "variables": {
    "workspace": { "command": "pwd" },
    "python": { "command": "python3 --version", "timeoutMs": 3000 },
    "project-tree": {
      "command": "find . -maxdepth 2 -type d | sort",
      "format": "block",
      "maxChars": 2000
    }
  }
}
```

- `variables.<name>.command`：shell 字符串或 argv 数组，在 workspace 根下
  执行；非 0 退出 / 超时 / 空输出 → 渲染为「未知」。
- `format`：`inline`（默认，压成一行，默认上限 300 字）或 `block`
  （保留多行，默认上限 4000 字）；`maxChars` 可覆盖。
- 文件缺失或 `variables` 为空 ⇒ 不注入任何变量；`enabled: false` ⇒
  占位符渲染为空。
- 变量在 Turn 级快照：一个 Turn 内不会每 Step 重跑命令。
- 不要把密钥 / 环境变量放进 JSON 或命令输出（进 prompt 就等于泄露）。

### hook

- **7 个事件**：`conversation.open`（首轮首个 Step 前）、`turn.start`
  （每条用户消息进入）、`pre-step`（模型调用前）、`pre-tool`（工具执行前）、
  `post-tool`（工具执行后）、`post-run`（一次 Run 真正收尾时）、
  `turn.end`（最终答复前）。
- **契约**：hook 是子进程，stdin 收 JSON payload（工具名、参数、`goal`、
  `userMessage`、`messages` 等），stdout 回一行 JSON；`decision` 取
  `pass` / `warn` / `feedback` / `block`，另有 `summary`、`findings`、
  `fixHint`。`block` / `feedback` 时该次工具调用不执行（pre-tool），
  原因与 `fixHint` 作为 tool result 回给模型。
- **不是退出码说了算**：非 0 退出且无 JSON → 记 `warn` 并留 stderr，
  不中断 Run。
- **只读**：跑前跑后比对本轮涉及文件的 hash，发现修改即丢弃结果并 warn；
  要修复就返回 `feedback` 让模型走工具。
- `matcher` 支持 `tool` / `path`（glob）/ `language` / `final`；
  `timeoutMs` 默认 30s；`priority` 决定顺序。
- 每次调用与结果落 `events.jsonl`，交互明细里以 `🪝 <hook> · 调用 /
  结果` 展示。
- **唯一内置 hook 是 `critic`**（默认不跑，在 agent.md 的 `hooks.post-run`
  里写 `critic` 才启用）：独立提示词（`.agents/agents/critic.agent.md`）
  做一次独立 LLM 评审，只看产物（diff / 文件清单 / 最终答复）。
  `findings` 非空即 `feedback`，为空即 `pass`；每 Turn 最多修订一次
  （`maxRevisions`）。
- critic 的行为参数在 `.agents/hooks/critic/hook.json`：`temperature` /
  `maxTokens` / `triggers` / `maxFindings` / `maxRevisions`；模型 / 端点 /
  密钥走 VS Code 设置（`criticModel` / `criticBaseUrl` /
  `criticApiKeyEnv`）。`critic` 的 `hook.json` 不写 `command`，写了 =
  启动错误。
- 其余检查器（ruff / markdownlint / 类型检查）都不内置，由用户在
  `.agents/hooks/` 自写。

### skill

技能是「按需加载的 SOP / 说明书」，采用三级渐进披露：

| 级别 | 内容 | 在哪 | 何时 |
| --- | --- | --- | --- |
| 1 索引 | name + description + 路径 | system（`{{skills:index}}`） | 每个 Run |
| 2 正文 | SKILL.md 全文 | tool result | Router 选中 / 模型调 `load_skill` |
| 3 资源 | `assets/`、`references/` | 按需 read_file | 正文明确指向时 |

- **索引进 system，正文永不自动全量注入**；模型用 `load_skill(name)`
  取正文 + 资源清单。同一 Run 重复调用会提示「已加载」，避免上下文重复。
- `description` 必须含 `Use when:` 触发词：Router 只看它来挑技能。
- `allowed-tools` 是闭包：技能被选中后它的工具加入本 Run 可用集，但仍受
  全局 `ToolPolicy` 与 agent 的 `tools:` 约束。
- **Router（可选）**：`promptbookCopilot.router = llm` 时每 Turn 用模型
  直选要注入的技能（用户消息 + 工作集 + 候选清单）；失败 / 空结果
  fail-open 全量注入；决策落 `router.decision` 事件。默认 `off` = 全量索引。
- 只认工作区 `.agents/skills/`；不向父目录 / `~/` 继承。
- 正文 ≤3000 tok；长模板放 `assets/` / `references/`，正文只写指针。

### tools

工具走统一 `ToolRegistry`：内置工具、MCP 工具、RAG 同一条链路；工具只由
内核 agent 循环调用（不向 VS Code 暴露工具集合，不依赖 Copilot 登录）。
**所有工具都必填 `goal`**：说明这次调用的背景与原因，进日志，也是
pre-tool hook 判断的依据。

- `read_file`：读工作区文本文件，返回带行号内容。`files` 数组一次最多
  20 个文件，可分别给 `start_line` / `end_line`；单次最多 800 行，会告知
  总行数与下一段起点；`serial=true` 串行读。读文件一律用它，用 `cat` /
  `head` / `sed` 会被 `prefer-read-file` 拦。
- `write_file`：批量写 / 改 / 新建文件。每个文件 `create` / `edits` /
  `overwrite` 三选一；`edits` 是精确字符串替换（`old_string` /
  `new_string` / `replace_all`）；声明与磁盘状态不符 → 整批不写；回执是
  JSON（`action` / `lines` / `previousLines`）。
- `delete_file`：删除工作区文件；登记到编辑会话，用户可在编辑器撤销。
- `safe_run_command`：前台跑 shell 命令。在会话终端执行（用户可见、
  可中断）；返回退出码 + 清洗后的输出（超过 8000 字截断）；执行前走
  pre-tool hook；`cwd` 只能在工作区内。
- `run_in_background`：耗时命令挂后台。立即返回 `taskId`；独立进程、
  不占会话终端；结束时自动唤醒并带回 exit code 与输出尾部。
- `task_status`：查看后台任务状态与最近输出。不传 `taskId` 列全部；
  验证任务结果的权威依据。
- `task_log`：读后台任务日志尾部。内核直读会话目录，不受工作区沙箱限制；
  `tailLines` 默认 80 最多 500；不要用 `read_file` / `cat` 读日志。
- `task_cancel`：终止后台任务。SIGTERM 整个进程组，3 秒后 SIGKILL；
  不传 `taskId` = 全部运行中任务。
- `load_skill`：按名字读技能正文 + 资源清单。技能索引只给摘要；同 Run
  重复调用提示「已加载」。
- `context_recall`：找回被压缩掉的原文。`ref` 支持 `tool:<call_id>` /
  `msg:<id>` / `run:<id>` / `turn:<id>`（也可直接填 call_id），或
  `query` 子串检索；`limit` 默认 3 最大 10。
- `search_files`：按内容搜工作区文件。参数 `query` / `mode`（`auto` 先精确
  后语义 / `exact` / `semantic`）/ `limit` / `regex` / `case_sensitive` /
  `path`；回执 `matches[]`。
  - **精确搜索**：用 `rg`（不兼容 `grep`，不照顾 Windows）。
  - **模糊匹配**：`onnxruntime` + `fastembed` + `intfloat/multilingual-e5-small`。
  - **边界感知 + token 预算**：先按结构边界切（markdown 标题 / 段落 / 代码块；
    代码的 `def` / `class` 或空行块）；相邻小块贪心装包到预算 ~480（507 可用，
    留余量）；单块仍超预算 → 按句子（散文）或按行（代码）递归再切；可加
    10–15% overlap 留边界上下文。
  - **索引时机**：pre-turn 和 post-tool（`write_file` / `delete_file`）时按需增量补充索引。
  - **索引落盘**：`.agents/.search-index/`（manifest + chunks + 向量，已 gitignore）；向量在查询时按需补。

### mcp

- **只认工作区 `.agents/mcp/<name>.json`**：一个文件一个 server（可直接写
  单个 server 对象，也可写 VS Code `mcp.json` 同键位的
  `{"servers": {...}}`）；同名 server 按文件名排序后读的覆盖先读的。
  不读 `.agents/mcp.json`，不兼容 `.vscode/mcp.json`。
- **两种传输**：`type: "stdio"` 用 `command` / `args` / `env` / `cwd`；
  `type: "http"`（或 `sse`）用 `url` / `headers`；`type` 缺省时按有没有
  `command` / `url` 推断。
- **工具注册名** `mcp__<server>__<tool>`（组 `mcp`）：agent 的 `tools`
  写 `[mcp]` 或具体名字即可见。
- server 启动失败 → 它的工具整体从 `tools[]` 下线并推送 `notice`。
- 每次 `agent.validate` / `prompt.inspect` / `chat.start` 重读配置；
  server 配置变了会重连。
- 密钥用 `${env:VAR}`，`${workspaceFolder}` 会换成工作区根；不要把
  token 写进仓库。
- MCP 工具与内置工具走同一 `ToolRegistry`，同样有 permission / 审计。

### instructions

- **懒加载 + 粘性**：`applyTo` 的 glob 命中工作集（用户 @ 的文件 ∪
  本轮 tool call 读 / 写过的文件 ∪ 编辑器当前打开 / 有诊断的文件）时注入；
  **首次命中就注入**并记进 `ContextLedger`，后续 step 当历史的一部分，
  不再重新判断。
- `alwaysApply: true` 的永远注入；多条命中按 `priority`（默认 50）降序
  消费预算；同一条（同 key）只注入一次，文件内容变了按 digest 出新版本。
- frontmatter 必填 `description`、`applyTo`（glob 数组，相对工作区根、
  正斜杠，不支持 `..` / 绝对路径 / `~`），另有 `alwaysApply`（默认 false）、
  `priority`（默认 50）。
- 一条规则一个文件，单文件 ≤400 tok。
- 没有全局 `AGENTS.md`（已取消）；没有内核自带 instruction——内核不夹带
  任何文案。
- 跨任务都成立的规则才写 `alwaysApply: true`；其余用 `applyTo` 限定到
  具体文件。

### log

会话日志根目录：`<workspace>/.agents/logs/promptbook/<conversationId>/`。

- `meta.json`：会话元数据（conversationId / title / createdAt /
  lastActivityAt / agent / model 等）。
- `events.jsonl`：事件溯源（带自增 `seq`）：`user.message` / `llm.request` /
  `tool.call` / `tool.result` / `hook_call` / `hook_result` /
  `context_compacted` / `router.decision` …
- `requests.jsonl`：每次模型调用的完整 payload：system / messages /
  tools（API key 脱敏）。
- `journey.jsonl`：行程树（Turn 根节点 / Run 摘要 / 工具链）——见「memory」。
- `context.jsonl`：原文归档（`context_recall` 的索引）。
- `transcript.md`：「查看交互明细」渲染出来的可读 markdown。
- `processes/<taskId>.log`：后台任务的输出。

- `promptbookCopilot.logRequests` 控制是否写 `requests.jsonl`。
- 关联命令：**「查看本次请求的 payload」**（原样看单次请求）、
  **「查看交互明细（发给模型的完整提示词）」**、**「打开 requests.jsonl」**。
- 删除会话即删除整个会话目录（含上述日志）。

#### 查看交互明细

命令 **「Promptbook Copilot: 查看交互明细（发给模型的完整提示词）」**
把 `requests.jsonl` 渲染成 markdown 落盘成会话目录的 `transcript.md`，
并直接打开这个文件：

- 逐 Step 展示 system / messages / tools / 本步注入的 instruction；system
  与上一 Step 完全相同时折叠为 `#### system（与上一步相同）`，messages
  只列相对上一 Step 的新增尾部。
- 按 `seq` 把 hook 结果（`🪝 <hook> · 结果`）与上下文压缩
  （`🗜 上下文压缩 · 内核历史 N → M 条`）插进对应位置，并完整列出压缩
  前后变化的消息原文。
- 只想看单次原始 payload：命令「查看本次请求的 payload」；看原始记录：
  命令「打开 requests.jsonl」。

### memory

本项目没有长期记忆 / 向量库 / 跨会话检索。memory 指**会话内的短期记忆
——行程树（Journey Tree）**：

- 结构：**Turn 根节点 → Run 摘要 → 工具链条目**，高度 3。会话是一片
  Turn **森林**（不做会话级聚合：用户目标会漂移）。
- Turn 根节点：turn id / 用户输入 / 最终回复（不调模型）。Run 摘要：
  status / steps / tool_calls + 工具链（每条 goal → conclusion，带 ref）
  以及失败清单「勿原样重试」。
- 注入：历史 Turn 根节点用 `[journey:turns]`，当前 Turn / Run 用
  `[journey:turn]` / `[journey:run]`；只在**非 tool_call 的 Step**以临时
  消息插入（不写回历史），Turn 预算 300 tok、Run 预算 400 tok。
- 全程确定性、不调模型；落盘 `journey.jsonl`。原文用 `context_recall`
  按 ref 找回。
- 开关：`PROMPTBOOK_COPILOT_JOURNEY`（默认开）、`JOURNEY_TURNS`（默认 8）、
  `JOURNEY_TURN_TOKENS`（300）、`JOURNEY_RUN_TOKENS`（400）。

#### 上下文压缩

- 每个 Step 调一次 `compact(history, journey)`（纯函数、不调 LLM），
  **惰性**：只有历史 token 超过 `contextTokens` 才折叠，预算内一律保留原文。
- 分区：`protected` = `[instruction:*]` / `[hook:*]` / `[origin]` /
  `[journey:run]` 快照，**永不压缩、永不丢弃**；`body` = 其余消息。
- 按「工具段」切 unit（`assistant(tool_calls)` + 紧随的连续 `tool` 消息
  = 1 unit），折叠 / 丢弃都以 unit 为单位，**绝不拆开 tool_call 与
  tool 的配对**。
- 超出预算才从最旧工具段开始折叠：已结束 Run 的 unit → 一条
  `[journey:run]` 快照；当前 Run 的 unit → 滚动快照；已结束 Turn 的
  body 直接丢弃；仍超预算就整 unit 丢最旧 body；当前 Run 至少保留最近
  1 个 unit（尾部是 `ToolMessage` 时最近 1 个工具段原文必留）。
- `contextTargetTokens` 是目标阈值：触发后继续折叠直到回落到它以下
  （0 = 不额外多压）。`contextTokens` / `contextTargetTokens` 支持
  「(0,1) 小数 = 窗口比例；1 = 全窗口；>1 整数 = 绝对 token」。
- 压缩写 `context_compacted` 事件；交互明细显示
  `🗜 上下文压缩 · 内核历史 N → M 条`。

### VS Code Remote SSH 支持

- `package.json` 声明 `"extensionKind": ["workspace"]`：连上 Remote-SSH 后，
  扩展整体跑在**远端 Extension Host**（不是本地 UI 侧）。`workspace.fs` /
  集成终端 / `child_process.spawn` 的 Python 内核 / git 都在远端，路径与
  shell 语义天然正确。
- Python 解释器按同一顺序在远端找：`promptbookCopilot.python.path` →
  工作区 `.venv` → PATH 的 `python3`；远端需要 Python ≥3.11，失败时同样
  有「安装 Python 依赖」入口。扩展自带的 `core/` 副本也在远端扩展目录。
- `.agents/` 只认远端工作区根：不读 `~/`、不向父 / 子目录继承。所以同
  一个仓库在 Remote SSH、Dev Container、本地三处装配结果完全一致。
- 写文件走远端 `WorkspaceEdit`，日志落远端
  `<workspace>/.agents/logs/promptbook/`；多根工作区只取第一个 folder
  （`workspaceFolders[0]`），不合并。
- 只支持 remote extension host 模式：`extensionKind` 固定为 `workspace`，
  不要改成 `ui`（本地 UI 侧读不到远端文件）。

### 注入 `#`

输入框里在行首或空白后打 `#` 触发补全（`#` 后可继续输入过滤串）：候选
是 `#selection`（当前选区）和工作区文件（相对路径），最多 20 条；↑ / ↓
选择，Enter / Tab 确认，Esc 关闭。选中后把 `#<path>` 写回输入框，发送时
由扩展解析成附件。

- `#path/to/file`：读该文件（已打开的优先读编辑器缓冲，避免未保存的修改
  被读成旧内容）→ `kind: "file"` 附件，内容上限 20,000 字（超出截断）。
  路径必须落在工作区根内且是普通文件；越界 / 不存在 / 目录 / 读不到都静默
  跳过。
- `#selection`：当前活动编辑器的非空选区 → `kind: "selection"` 附件，带
  `path` / `startLine` / `endLine` / `languageId`（选区文本上限 8,000 字）；
  没有选区就跳过。
- 同一个文件 / 同一段选区只附一次。附件和粘贴的图片（`dataUrl`）、文件选择
  器的产物合并去重后，经 `chat.start` 的 `attachments` 送给内核，渲染成
  `[attachment]` 区块（`### [附件] ...` 或 `### [当前选区] ...`，单块
  截到 12,000 字）；图片转多模态 image 区块。
- 补全数据走 `contextSuggest` → `contextSuggestions`：文件列表用
  `findFiles` 取（排除 node_modules / .git / .venv / dist / out / build /
  .agents/logs，最多 2000 个文件，缓存 15 秒）。
- 每次发送还会**自动**带工作区上下文（不依赖 `#`，见 `workspaceContext`）：
  打开的编辑器（最多 30 个，标「当前」「未保存」）+ 当前选区，渲染为
  `[workspace-context]` 的 `### 打开的编辑器` / `### 当前选区` 段（选区
  截 4,000 字）。默认不注入整个工作区目录树。
- `#` 引用的路径也会进 working set（instruction 的 `applyTo` 因此能命中）。
