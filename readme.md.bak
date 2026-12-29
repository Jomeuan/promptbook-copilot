## 背景
我对vscode github copilot chat 的 agent流程 感到不满意，而且注入了许多奇怪的，不能被自定义的提示词，我想重新拿回这些掌控权；其他的东西我都非常满意；

## 基本要求

- 支持 vscode remote ssh
- 支持长任务
- 支持mcp / tools
- 设计和逻辑尽量和vscode github copilot chat 保持一致，减少我的学习负担
- 个人项目自用，所以也不涉及版权的问题

### github copilot chat 中我用习惯的特性
> 相对路径前缀为`doc/github-copilot-chat/`
**1. 聊天界面与消息交互（必看）**
- [ ] 聊天视图整体布局与交互 —— `agents/run/chat-view.md`; 语言模式不用支持
- [ ] 消息、响应、代码块、引用、进度等消息形态 —— `chat/chat-overview.md`；“通知”不做
- [ ] 请求进行中继续发消息 / 打断 / 排队 / 停止 —— `chat/chat-overview.md`
- [ ] 会话管理（新建、切换、删除） —— `agents/run/sessions/manage-sessions.md`
- [ ] 并发多会话 —— `agents/run/sessions/manage-sessions.md`
- [ ] 会话历史与回溯（session history / 时间线） —— `agents/run/sessions/session-history.md`
- [ ] 代码改动审阅（内联 diff、按文件、接受/拒绝、撤销） —— `agents/run/review-code-edits.md`
- [ ] 记忆（Memory）的生成与查看 —— `agents/run/memory.md`
- [ ] 产出物（Artifacts）的展示与打开 —— `agents/run/artifacts.md`
- [ ] 画布（Canvases）类富内容界面 —— `agents/run/canvases.md`

**2. 上下文与输入**

- [ ] `@` / `#` / `/` 等上下文引用与附件机制 —— `chat/copilot-chat-context.md`; 本项目只要`#`用来引入附件，包括要支持粘贴过来的图片
- [ ] 工作区上下文（默认只自动注入打开的编辑器与选区） —— `agents/reference/workspace-context.md`



## 技术路线

### 0. 决策记录

| 项 | 决策 | 被否掉的方案 | 理由 |
|---|---|---|---|
| agent 核心 | **Python**（`core/`） | 全 TS 单语言 | 循环、provider、MCP、评测脚本全在 Python；`llm.ipynb` 里跑通的 `run_agent` / 流式 / `tool_calls` 直接搬 |
| 扩展 | **自建整套**（`src/`，TS 薄壳） | fork Cline / Roo Code | 目标的分叉点太多，fork 后改比自建更贵 |
| UI 外壳 | **自建 Webview 聊天视图**（扩展内 `WebviewView`） | 原生 Chat 视图（`ChatParticipant` + `ChatResponseStream`） | GitHub Copilot 必须登录 GitHub 账号，大陆无代理环境必然失败；自建 Webview 完全走自己的 LLM 端点，不依赖 Copilot 登录（详见 §9） |
| 远程 | `"extensionKind": ["workspace"]` | 自己写 SSH 通道 | 声明后扩展整体在远端跑，`workspace.fs` / shell / git / Python 全在远端，语义天然正确 |

一句话架构：**Python 拥有 agent 循环与提示词，TS 拥有 VS Code 能力，两者用 JSON-RPC 对等通信。外壳只经 RPC 与内核通信，因此可随时替换。**

---

### 1. 进程与通信模型

```
┌─ 本地 VS Code（UI 侧） ─────────────┐
│  Webview（HTML/CSS/JS，渲染聊天）    │
└──────────────┬──────────────────────┘
               │ postMessage
┌──────────────▼──────────────────────┐
│  扩展宿主（远端；extensionKind=workspace）│
│  src/  ← 只做能力桥接，不做业务      │
└──────────────┬──────────────────────┘
               │ JSON-RPC 2.0 / NDJSON（stdio → 后期换 UDS）
┌──────────────▼──────────────────────┐
│  core/（Python）                     │
│  循环 · 提示词 · provider · MCP · 存储 │
└─────────────────────────────────────┘
```

- **协议：JSON-RPC 2.0 + NDJSON 帧**（一行一条 JSON）。双向：扩展可以 `request` 核心，核心也能 `request` 扩展（因为"应用编辑""展示变更文件""跑终端"只有 TS 能做）。
- **为什么不用 stdio 之外的东西起步**：`child_process.spawn` 的 stdin/stdout 在 remote 场景零配置；`print` 调试污染靠约定解决（日志一律走 stderr，stdout 只走协议帧）。
- **P3 换传输不改代码**：`transport` 抽一层接口（`readFrame` / `writeFrame`），stdio ↔ unix domain socket 只是换实现。

握手必须带版本，不匹配直接报错而不是静默降级：

```jsonc
// core → ext，启动第一帧
{"jsonrpc":"2.0","method":"hello","params":{"protocol":1,"coreVersion":"0.1.0","python":"3.12.4"}}
```

---

### 2. 职责切分（最重要的一张表）

Python 和扩展跑在**同一台远端机器**上，所以 Python 不必为"读文件"绕 RPC；但**写文件必须绕**，否则变更审批、变更文件展示、撤销、脏缓冲区全部失效。

| 能力 | 在哪执行 | 原因 |
|---|---|---|
| 读文件 | **Python 直接做** | 同机同盘，少一次 RPC；`read_file` 返回带行号内容并告知总行数 / 剩余行数 |
| 列目录 / 搜索 / git / 跑测试 | **宿主终端**（`safe_run_command`） | 直接调用机器上已有的 `ls` / `find` / `rg` / `grep` / `git` / `pytest` 等工具；执行前由 `pre-tool` hook 按规则检查参数、`goal` 与用户消息 |
| **写文件 / 打补丁** | **扩展**（`write_file`） | 要走 `WorkspaceEdit`，用户才能看到改了 / 新建 / 删除了哪些文件并事后 Keep / Undo |
| 内置终端执行 | **扩展**（`run_in_terminal`） | 用户要看得见、能接管、能 Ctrl-C |
| 后台长命令（dev server） | **Python** 自己 `spawn` | 不该占用用户的终端面板 |
| 诊断 / 当前选区 / 打开的文件 | **扩展** | 只有扩展能读编辑器状态 |
| MCP server 进程 | **Python** 管理 | 生命周期跟 agent 走，不跟窗口走 |
| 提示词组装 / token 估算 | **Python** | 纯函数，可快照、可 diff、可回放 |

一个必须注意的坑：**文件在编辑器里被改过但没保存时，磁盘内容是陈旧的**。处理方式——请求构建阶段由扩展推一份"脏文档快照"（路径 → 文本）给核心；核心读文件时优先用快照，命中不了才落盘读。这一条不做，agent 会基于旧内容改代码，冲突率极高。

---

### 3. 目录结构

```text
promptbook-copilot/
├── package.json               # 扩展清单：commands / views / configuration / extensionKind
├── tsconfig.json
├── esbuild.mjs
├── src/                       # ── TS 薄壳 ──
│   ├── extension.ts           # activate：注册命令、创建 view、拉起 core
│   ├── chatView.ts            # WebviewViewProvider + postMessage 桥
│   ├── webview/               # 前端（原生 TS 或 React，见 §8）
│   ├── rpc/
│   │   ├── peer.ts            # JSON-RPC 帧编解码（双向）
│   │   ├── hostTools.ts       # apply_edit / changed-files / terminal / diagnostics / selection
│   │   └── supervisor.ts      # core 进程生命周期、自动重启、P3 socket 版
│   └── runtime/               # 解释器解析（python.ts）+ 预检分类（probeCode.ts）+ 依赖安装（deps.ts）
├── core/                      # ── Python agent 内核 ──
│   ├── pyproject.toml
│   ├── src/promptbook_copilot/
│   │   ├── __main__.py        # 入口：stdio server
│   │   ├── rpc.py             # 帧 + 对等 peer
│   │   ├── session.py         # 会话 + 事件溯源 + 状态机
│   │   ├── harness.py         # agent loop（决策只看 tool_calls）
│   │   ├── providers/         # openai 兼容（DeepSeek / Qwen / Kimi …）
│   │   ├── prompts/           # 分层模板：base / tools / env / instructions
│   │   ├── tools/             # 注册表 + 内置工具 + 审批策略
│   │   ├── mcp/               # MCP client（stdio + streamable http）
│   │   ├── edit/              # 补丁生成、冲突检测
│   │   └── store/             # sqlite：会话、事件、usage
│   └── tests/
├── tools/dev-mcp/              # 开发用 MCP server（构建/驱动内核/读日志）
├── scripts/setup.sh            # 一次性装好 venv + 依赖 + 构建 + 单测
├── .vscode/                    # launch.json / settings.json / tasks.json
└── media/                     # 图标、webview 静态资源
```

`core/` 能被单独 `python -m promptbook_copilot` 跑起来（无 VS Code 时降级为 CLI），这是刻意的：**内核必须可以在没有扩展的情况下调试和跑评测**。

---

### 4. Python 运行时怎么来

**不打包 Python 本体，也不读 `ms-python.python` 选中的解释器**（按设计只认自己的设置）。
候选解释器按优先级依次尝试（`src/runtime/python.ts` 的 `pythonCandidates`）：

| 优先级 | 来源 | 说明 |
|---|---|---|
| 1 | 设置项 `promptbookCopilot.python.path` | 手动指定，最高优先 |
| 2 | `${workspaceFolder}/.venv/bin/python` | 常见约定 |
| 3 | PATH 里的 `python3` / `python` | 兜底 |

每个候选先跑一次预检（`src/runtime/probeCode.ts`）：`python -c "import promptbook_copilot.__main__; print(...)"`。
只 `import promptbook_copilot` 不够——`__init__.py` 只有 `__version__`，缺第三方依赖也能过，要等真正启动
内核才 `ModuleNotFoundError`。预检把失败归类为 `missing-core`（PYTHONPATH 没带对）/
`missing-dependency`（缺第三方依赖，可自动装）/ `failed`。

**依赖不用手动装**：`missing-dependency` 时扩展弹「安装依赖」（命令 `promptbookCopilot.installDeps`），
用该解释器自己的 `python -m pip install <extensionPath>/core` 把 VSIX 自带的 `core/` 装进它的环境
（PEP 668 的 externally-managed-environment 会自动加 `--break-system-packages` 重试），装完自动重启内核。
配好 `promptbookCopilot.python.path` + API key，装完扩展就能直接用。

---

### 5. 长任务：事件溯源而不是 try/catch

扩展宿主的生死不由你控制（重载窗口、装扩展、崩溃都会杀进程）。所以"支持长任务"的正确含义是**断了能续**，不是"永不退出"。

1. **append-only 事件日志**：`<workspace>/.agents/logs/promptbook/<id>/events.jsonl`，每个 step 一条（`user.message` / `llm.request` / `tool.call` / `tool.result` / `edit.applied` / `assistant.message`），带自增 `seq`。
2. **循环是状态机**：`IDLE → THINKING → TOOL_RUNNING → WAIT_APPROVAL → …`，恢复时按最后一条事件重建，而不是靠内存里的栈。
3. **UI 重连按 `seq` 补拉**：Webview 隐藏/重开只需 `since: lastSeq`，不重放全量。
4. **P3 抽成常驻进程**：`python -m promptbook_copilot.daemon --socket <globalStorage>/agent.sock`，扩展用 `detached + setsid` 拉起，只做客户端。**这一步前面把 transport 抽象好，就是换十行代码。**

保险丝（缺一不可，`llm.ipynb` 里那个"无上限重试烧 40s"在 agent 里会放大百倍）：

- `max_rounds` / `max_tool_calls` / 单步超时（Turn token 预算不设上限）
- 重复调用熔断：模型连续重复完全相同的工具调用时先注入提醒，仍重复（默认第 3 次）即中止本轮并上报 `loop`
- 取消链路：Webview → `cancel` notification → `asyncio.Task.cancel()` → 同时中断 LangChain/LangGraph 的流式迭代（**必须传到 HTTP 层，否则只是 UI 停了、token 还在烧**）
- 工具执行超时 + 输出截断上限（防止 `cat` 一个 GB 级文件撑爆上下文）

---

### 6. 提示词：可控性是一等功能

这是项目存在的理由，所以按"可覆盖、可快照、可 diff"来设计，而不是写死在代码里。

**分层组装**（每层独立文件，纯函数拼接，便于逐层开关）：

```text
① agent           .agents/agents/<name>.agent.md（用户编写，内核不加任何文本）
② environment     用户自定义命令采集的变量（.agents/agents/variable-injection.json）
③ skills.index    .agents/skills/*/SKILL.md 的索引（正文靠 load_skill 按需读取）
④ instructions    *.instructions.md（applyTo 命中后才进 messages，粘性）
⑤ context         选中文本、@file、诊断、最近编辑
⑥ history         裁剪后的会话（system + 最近 N 轮 + 摘要）
```

没有"模式"这一层：所有请求都是同一个 agent 循环。不同 agent 的差异只体现在**工具权限范围**（`ToolPolicy` + `.agent.md` frontmatter 的 `tools:` 声明，遵循 VS Code `.agent.md` 规范）——策略外的工具不会出现在它的 `tools[]` 里，也无法调用。内置工具只由内核 agent 循环调用，不再向 VS Code Configure Tools 暴露（不依赖 Copilot）。

优先级：只认工作区 `.agents/`（不读 `~/`、不读根 `AGENTS.md`）。

规则审批统一前置到 `pre-tool`：工具调用执行前由 `.agents/hooks/` 下的 pre-tool hook 按规则检查工具名、参数、`goal` 与用户消息（当前内置 5 条规则：`block-sudo`、`block-install-download`、`block-git-commit-push`、`block-terminal-file-write`、`prefer-read-file`），不再用 LLM 做规则审批。hook 写在 agent 的 `hooks.pre-tool` 里声明；返回 `block` / `feedback` 时该次工具调用不执行且不弹确认框，由模型把原因转告用户，`pass` 直接执行。每次 hook 调用的输入与结果落进 `events.jsonl`，并在「查看交互明细」生成的 `transcript.md` 里以 `🪝 <hook> · 调用 / 结果` 小节展示。`post-run` 的 critic 提示词可用 `.agents/agents/critic.agent.md` 覆盖（不带 `tools` / `hooks`，内核固定追加 JSON 契约）。

**两个必须做出来的"看得见"：**

- 命令 `promptbookCopilot.showRequest`：原样弹出本次请求的最终 payload（`messages` / `tools` / 每段 token 估算 / 命中缓存的前缀长度）。
- `<session>/requests.jsonl`：每次请求落盘（API key 脱敏），可回放、可 diff。"这次和上次差别在哪"能直接看出来。

注意 `llm.ipynb §5.3` 的结论：`tools` 是被服务端渲染进 chat template 的，那部分你看不见。所以检查器要**明确标注边界**——哪些是"我发出去的"，哪些是"服务端可能改写的"，不要给人虚假的确定感。

---

### 7. 工具系统与审批

统一注册表，内置工具和 MCP 工具走同一条链路（模型侧只看到 `tools[]`，不要在循环里分支）：

```python
class Tool(Protocol):
    name: str
    description: str
    schema: dict          # JSON Schema
    where: Literal["core", "host"]   # 在 Python 跑还是在扩展里跑
    permission: Literal["auto", "ask", "deny"]
    async def run(self, args: dict, ctx: Context) -> ToolResult: ...
```

- **MCP 配置沿用 VS Code 的 `mcp.json` 键位**（`servers`），直接少一套心智负担；只认工作区 `.agents/mcp/*.json`（单个 server 对象或 `{"servers": {...}}` 文档，同名 server 覆盖），不读 `.agents/mcp.json`，不兼容 `.vscode/mcp.json`。MCP 工具注册为 `mcp__<server>__<tool>`，归 `mcp` 组，和内置工具走同一条 `ToolRegistry` 链路。
- **权限模型只有一套**：每个工具声明 `permission`（auto / ask / deny）和 `tags`（read / write / shell），`ToolPolicy` 决定当前 agent 能用哪些工具。现有策略：`readonly`（只暴露 read 类）、`standard`（全部可用，写操作仍需 diff 审批）。策略在 `ToolRegistry` 的 `all()` / `to_openai()` / `invoke()` 三处统一生效。
- **危险操作前置到 `pre-tool` hook**：`sudo`、安装/下载、未获明确命令的 git commit/push、终端改文件等规则由 `.agents/hooks/` 实现，写文件始终走带 diff 审批的 `write_file` / `delete_file`。
- **路径沙箱**：所有写入的 `realpath` 必须落在 workspace folder 内，`..` 与符号链接都要解析后再判断。
- **参数强校验**：模型会幻觉出 `USD/RMB`、不存在的路径、超范围的行号——照 `llm.ipynb §5.2` 的教训，`json.loads` 和 schema 校验都要能失败并被兜住，且失败信息要回传给模型让它自己修。

---

### 8. 编辑、变更展示与回滚

- **变更展示（不是 git diff）**：写文件后像 GitHub Copilot Chat 一样展示一张可折叠的变更卡片，**不是 git diff 视图**：
  - 卡片头部：`⌄ N files changed +X -Y`（整段可点击折叠 / 展开），右侧两个按钮 **Keep**（确认，清除待审阅状态）与 **Undo**（回滚本次变更到写入前快照），旁边有打开差异图标的按钮。
  - 展开后列出每个文件：图标 + 文件名（新建 / 修改 / 删除）+ 行数变化（如 `readme.md +12 -11`）。
  - 点击文件名才打开按需对比；数据来自本次写入的前后快照，不依赖 `git diff`，也不污染用户仓库。
  - 输入框上方另有一条**固定可见的待审阅条**（`N files changed +X -Y [Keep] [Undo]`，对应 Copilot 的 working set），不会被消息流滚走；点击「N files changed」在条内展开 / 折叠被修改的文件清单（点击文件打开差异）。
- **先落盘、后审阅（对齐 Copilot Chat）**：`write_file` / `delete_file` 默认直接生效——新建 / 修改走 `WorkspaceEdit` + `document.save()` 进入编辑器撤销栈，删除优先放回收站（远端没有回收站时降级为普通删除）——对话里随即出现变更卡片供事后 **Keep** / **Undo**，**不等待用户点击才落盘**。
  - **Keep**：只清除待审阅状态，不触碰磁盘（文件早已落盘）。
  - **Undo**：把本批次改过的文件回滚到写入前快照（新建的删除、删除的重建、修改的写回原文）。
  - 变更**持续累计到用户点 Keep / Undo 为止**（跨轮次不自动封口），也就是「Keep / Undo 作用于上次操作之后的所有修改」。
  - 若某文件在此后又被手动改过（内容既不是本批次写入的内容、也不是批次前快照，或编辑器里有未保存改动），Undo 会跳过并在对话里提示，而不是覆盖更新后的内容。
- **`write_file` 用三个并列字段把「新建 / 局部修改 / 整文件覆写」说清楚**：每项只允许 `path` / `create` / `edits` / `overwrite` 四个字段（多余字段报错），`create` / `edits` / `overwrite` **三选一**。`create`（新建）要求路径**还不存在**；`edits`（局部替换）要求路径已存在；`overwrite`（整文件覆写）要求路径已存在且会丢弃原内容（回执带 `previousLines` 与警告）。声明与实际磁盘状态不符一律报错、整批不写入，且判断靠**查盘**而不是模型自述——「想新建却覆盖了既有文件」在调用入口就被拦下。
- **`write_file` 的回执是 JSON**：`{"ok", "files": [{"path", "action", "lines", "previousLines"?, "error"?}]}`，`action` 取 `created` / `overwritten` / `edited` / `unchanged` / `failed`。校验失败时是 `{"ok": false, "error": "..."}`。agent 循环按 `ok` 字段判成败、按 `lines` 累计 `writeLines`（critic 触发条件），不再从中文措辞里认字样。
- 内核侧的 `pre-tool` 权限审查仍是第一道闸：审查不通过时工具根本不会调到宿主。
- **应用编辑**：`WorkspaceEdit` + `workspace.applyEdit`，保留 undo 栈；**核心永不直接写盘**。
- **回滚靠影子 git**，不靠 undo 栈（跨保存的 undo 不可靠）：`GIT_DIR=<globalStorage>/shadow-git`、`GIT_WORK_TREE=<workspace>`，每个 step 一次 commit，回滚 = `git checkout <sha> -- .`。这样既不污染用户仓库，又能整步回退。
- 冲突检测：应用前比对文件 `mtime` + 内容 hash，不一致就走"重新读取 → 重新生成补丁"，不要让 `applyEdit` 静默失败。

---

### 9. UI 外壳：自建 Webview 聊天视图

**决策已改**：原方案用原生 Chat 视图（`ChatParticipant`），但 GitHub Copilot 必须登录 GitHub 账号，在大陆无代理的网络环境下必然失败。因此外壳改为扩展自带的 Webview 聊天视图——不调用 `vscode.lm`、不注册 `languageModelTools`、不使用 proposed API，完全不依赖 Copilot 扩展或登录态。内核与外壳之间仍只走 JSON-RPC，模型走自己的 DeepSeek / OpenAI 兼容端点。

```text
┌─ 侧边栏 WebviewView（promptbookCopilot.chat）────┐
│  src/webview/{main,markdown}.ts + media/chat.css  │
│  流式 markdown / 工具卡片 / 任务卡片 / 停止按钮    │
└──────────────────┬────────────────────────────────┘
                   │ postMessage（协议见 src/chat/protocol.ts）
┌──────────────────▼────────────────────────────────┐
│  src/chat/{controller,view}.ts  会话与事件编排       │
└──────────────────┬────────────────────────────────┘
                   │ JSON-RPC 2.0 / NDJSON（stdio）
┌──────────────────▼────────────────────────────────┐
│  core/（Python，无 VS Code 依赖）                   │
└───────────────────────────────────────────────────┘
```

- **自建 UI 能力**：流式回复（扩展侧 50ms 合并 delta）、可折叠工具调用卡片、后台任务卡片、hook / 压缩 / 错误提示、用量页脚、Enter 发送 / Shift+Enter 换行、代码块复制、外链打开、新会话 / 终止按钮。
- **重新加载不丢内容**：扩展侧 `ChatController` 保存每轮事件（`TurnRecord`），Webview 每次 `ready` 时发 `init` 完整重放；不依赖 Webview 自己持久化。
- **写盘审阅**：没有 Chat 编辑会话的内联 diff，改用「N files changed +X -Y」变更卡片 + Keep / Undo（§8）：写入默认直接落盘，可事后确认或回滚。
- **取消**：Webview 停止按钮 → `chat.cancel` → 内核取消运行并终止后台任务与终端命令。
- **代价**：Markdown 渲染器、卡片、快捷键、主题适配都由自己维护；换来的是零 Copilot 依赖、可自由演进的消息组件。

**通用项（两种外壳都要）**：流式必须节流，Python 侧按 ~50ms 或 24 字符批量推 delta，不要一个 token 一条消息。

**终端捕获**（这块最容易翻车，先验证再开发）
- 能读的是 Shell Integration：`terminal.shellIntegration.executeCommand(cmd)` 返回 `TerminalShellExecution`，`read()` 是 `AsyncIterable<string>` 可流式读；**退出码从 `window.onDidEndTerminalShellExecution` 事件拿**（`execution.exitCode` 不在 `TerminalShellExecution` 上）。
- `terminal.sendText()` **只能写不能读**，不要用它做 agent 的观测通道。
- 兜底：远端 shell 没装 shell integration（`terminal.shellIntegration === undefined`）时，降级到 `child_process.spawn` + 自己的输出通道，并明确告知"命令在后台执行，不可交互"。

---

### 10. 里程碑

风险前置：**每个阶段先做能杀死方案的那个验证**，别在 UI 上先花两周。

| 阶段 | 时间 | 先验证什么（kill risk） | 产物 | 验收 |
|---|---|---|---|---|
| **P0 探针** | 2–3 天 | ① 扩展在 remote SSH 里拉起 Python 子进程并双向 RPC；② `applyEdit` + 变更文件展示 + undo 走得通；③ shell integration 能读到输出与退出码 | 一个"能改一个文件并跑一条命令"的最小扩展 | 三项全绿，否则换方案 |
| **P1 纯 CLI 内核** | 1 周 | — | `python -m promptbook_copilot`：读/写/改/grep/bash + 流式 + 事件日志 + 1 个 MCP server | 无 VS Code 下完成一次真实重构 |
| **P2 扩展成型** | 1–2 周 | 脏缓冲区快照、变更审批、流式节流 | 自建 Webview 聊天视图 + 变更文件展示与审批 + 终端执行 | remote SSH 里改文件、查看变更文件清单、Ctrl-C 全程可用 |
| **P3 长任务** | 1 周 | 进程重连、seq 补拉 | daemon + UDS + 会话恢复 | 关窗口重开、重载扩展，任务仍在跑且 UI 能续上 |
| **P4 对齐体验** | 持续 | 上下文膨胀；Webview 长会话性能 | checkpoint 回滚、诊断注入、repo map、成本面板、请求检查器 | 盲测愿意用它替代 Copilot |

P0 的顺序不要改：**先证明 Python 进程 + 编辑 + 终端三条链路都能打通，再写一行 UI。**

---

### 11. 已知风险

| 风险 | 影响 | 对策 |
|---|---|---|
| 只认 `promptbookCopilot.python.path`（按设计不读 `ms-python.python`） | 用户要自己填一次解释器路径 | 候选自动回退（设置 → 工作区 .venv → PATH）+ 缺依赖一键安装 |
| 远端出网/代理（`ALL_PROXY`/socks 那类问题） | 核心完全不可用 | 显式代理设置项 + 启动自检（发一次最小请求）+ 明确的错误文案 |
| 上下文膨胀 | 长任务中期就不可用 | `usage` 落库、历史摘要、工具输出截断、repo map 按需展开 |
| 扩展无 LSP 直通 | 无法做"精确跳转/引用" | 只用 `vscode.executeDefinitionProvider` 这类命令；不要把语义分析设计成核心依赖 |
| Webview 资源占用 | 长会话卡顿 | 消息虚拟滚动 + delta 节流 + 图片/日志折叠 |
| 自建 → 长期维护成本 | 只有你一个人维护 | 内核与 UI 严格解耦（CLI 可跑）、协议带版本号、评测集常跑 |

---

### 12. 开发环境与调试回路

#### 一次性安装

```bash
bash scripts/setup.sh     # venv + core[dev] + npm 依赖 + esbuild + pytest
```

等价于手工三步：

```bash
python3 -m venv .venv && .venv/bin/pip install -e "./core[dev]"
npm install
node esbuild.mjs
```

| 位置 | 内容 | 说明 |
|---|---|---|
| `.venv/` | Python 3.14 + core + pytest | 已在 `.gitignore` 中；扩展按 §4 优先级自动找到它 |
| `node_modules/` | TS 7 / esbuild / MCP SDK | 仅开发期依赖，无运行时依赖 |
| `out/extension.js` | 扩展宿主入口（CJS） | `main` 字段指向它 |
| `out/webview.js` | Webview 聊天前端（浏览器 IIFE） | 由 `src/webview/main.ts` 打包 |
| `out/dev-mcp.mjs` | 开发 MCP server（ESM，SDK 已打包） | `.agents/mcp/promptbook-copilot-dev.json` 指向它 |

常用命令：

| 命令 | 作用 |
|---|---|
| `npm run build` | 打包扩展 + Webview 前端 + dev MCP |
| `npm run watch` | 监听构建（F5 配合用） |
| `npm run typecheck` | `tsc --noEmit` |
| `npm run test:core` | 内核 pytest |
| `npm run test:host` | 宿主侧 `node:test`（如 Windows 输出解码） |

#### 启动与验证

1. **F5**（选 `Run Extension`）→ 开一个 Extension Development Host。因为声明了 `extensionKind: ["workspace"]`，在 Remote SSH 窗口里它会跑在远端。
2. 命令面板执行 **「诊断：内核握手与环境自检」**：它会拉起 `.venv/bin/python -m promptbook_copilot`、校验协议版本、发一次 `ping`，并把 stderr 打到 `Promptbook Copilot` 输出通道。
3. 点击活动栏的 Promptbook 图标（或命令「打开聊天视图」），输入「你好」：外壳是扩展自带的 Webview 聊天视图，回复内容来自 Python 内核。

不想开 VS Code 时，直接手工打协议帧最快：

```bash
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"hello","params":{}}' \
  | PYTHONPATH=core/src .venv/bin/python -m promptbook_copilot
```

#### dev MCP：让 agent 自己跑开发回路

注册在 `.agents/mcp/promptbook-copilot-dev.json`（**前置：`npm run build`**，因为它指向 `out/dev-mcp.mjs`）。它刻意放在 `tools/` 而不是 `core/`——**开发工具不属于产品依赖**，删掉不影响扩展运行。

| 工具 | 干什么 | 为什么需要它 |
|---|---|---|
| `dev_status` | 查解释器、core 可导入性、node_modules、构建产物、内核进程状态 | 环境坏了先定位，而不是瞎猜 |
| `dev_build` | `tsc --noEmit` + esbuild，回传完整错误 | agent 改完代码能自己闭环 |
| `core_rpc` | 启动/复用内核进程，发任意 JSON-RPC 请求，返回 result + 期间通知 + 最近 stderr | **核心工具**：不起 VS Code 就能调试 agent 循环与工具调用 |
| `vscode_launch` | 用 `--extensionDevelopmentPath` 拉起 EDH，返回 pid | 需要人眼验证 UI 时一键开窗 |
| `edh_logs` | 找最新日志会话，tail `exthost*.log` 并按正则过滤 | 排查激活失败、内核拉起失败 |

`core_rpc` 的一个实际用法——验证工具调用而不开 UI：

```jsonc
// tools/call
{"name":"core_rpc","arguments":{"method":"ping","params":{"probe":"mcp"}}}
// → result + stderr 一次性返回，超时/异常也带日志
```

调试 MCP 自身时用 `npm run dev:mcp`（tsx 直跑 TS，不用等构建），但**注册给 VS Code 的永远是构建产物**。

#### 两个已踩到的坑（写在这里省得再踩）

- **`out/dev-mcp.mjs` 必须在客户端断开时主动退出**。stdio MCP server 若只靠 stdin EOF 退出，会被子进程句柄吊住，客户端看起来像卡死。已在 `transport.onclose` 里接 `shutdown()`。
- **TS 的模块类型按最近的 `package.json` 判定**。根目录是 CJS（扩展必须是 CJS），所以 `tools/dev-mcp/package.json` 单独声明 `"type": "module"`，否则 `import.meta` 与顶层 `await` 直接编译报错。

#### Windows 上的 UTF-8

扩展拉内核时已在子进程 env 里设 `PYTHONUTF8=1`（Python UTF-8 模式，PEP 540）+ `PYTHONIOENCODING=utf-8`，内核入口还会 `_use_utf8_stdio()`——**不改 Windows 系统设置也能跑**。如果希望这台 Windows 机器本身也更 UTF-8：

| 范围 | 做法 | 说明 |
|---|---|---|
| 只给 Python | `setx PYTHONUTF8 1`（或 `scripts/enable-windows-utf8.ps1`） | 用户环境变量，新开终端 / 进程生效，最安全 |
| 整个系统 | 设置 → 时间和语言 → 语言和区域 → 管理语言设置 → 更改系统区域设置 → 勾「Beta: 使用 Unicode UTF-8 提供全球语言支持」→ 重启（等价 ACP/OEMCP=65001） | 老 Win32 程序可能乱码，慎用 |
| 单个终端 | `chcp 65001` | 只对当前会话有效 |

**命令输出的解码**：`safe_run_command` 在无 Shell Integration 时走 `spawn` 兜底，读子进程输出不能再 `Buffer.toString()`（默认按 UTF-8 解）——Windows 的 cmd.exe / 控制台程序输出的是系统 OEM 代码页（中文 Windows = 936/GBK），会乱码。`src/rpc/outputEncoding.ts` 用 `chcp` 探测一次 OEM 代码页（缓存），`TextDecoder` 按该代码页流式解码（非 Windows 一律 UTF-8），`run_in_background` 的日志也走它。另外 cmd.exe 没有 Shell Integration，直接走 spawn，不再白等 2.5 秒超时（也少建一个终端）。

---

### 13. Demo 已实现的能力

当前版本（0.0.1）已经不是 echo 骨架，而是一条**完整可跑的通路**：

| 能力 | 实现位置 | 状态 |
|---|---|---|
| 自建 Webview 聊天视图 | `src/chat/view.ts` + `src/webview/main.ts` | ✅ 流式 markdown、工具 / 任务卡片、进度、用量页脚、新会话与终止按钮；不依赖 Copilot 登录 |
| DeepSeek / OpenAI 兼容流式 | `core/.../providers/openai_compat.py` | ✅ `langchain-openai` + 官方 `openai` SDK，流式 / `tool_calls` / usage 由 SDK 处理 |
| agent 循环 | `core/.../agent.py` | ✅ LangGraph `StateGraph`（model ↔ tools），只看 `tool_calls`；`max_steps` / `max_tool_calls` 独立计数；hook feedback 回灌；chunk 级取消 |
| 读侧工具 | `core/.../tools/file_tools.py` / `skill_tools.py` | ✅ `read_file`（带路径沙箱、单次行数上限，并告知总行数 / 剩余行数 / 续读位置）、`write_file` / `delete_file`、`load_skill`；列目录、搜索、git 等改用 `safe_run_command` 调本机工具 |
| 写侧工具（走宿主） | `src/rpc/hostTools.ts` | ✅ `write_file`：先落盘（`WorkspaceEdit` + 保存），再展示「N files changed +X -Y」变更卡片（新建 / 修改 / 删除清单）+ 输入框上方的固定待审阅条，可事后 Keep / Undo |
| 删除（走宿主） | 同上 | ✅ `delete_file`：立即删除（优先回收站），同一张变更卡片 Undo 可恢复原文件 |
| 终端执行（走宿主） | 同上 | ✅ `safe_run_command`：列目录 / 搜索 / git / 跑测试等统一走它；执行前由 `pre-tool` hook 检查（拦截 sudo / 安装下载 / 未获明确命令的 git commit-push / 终端改文件等），`block` / `feedback` 只回模型不弹框；按 `conversationId` 复用终端；Shell Integration 流式读输出 + 退出码，可 `host.terminal.interrupt`，无 SI 时降级 spawn |
| 约定发现 | `core/.../conventions/` | ✅ 只认工作区 `.agents/`：agent / instruction / skill / hook / variable-injection；坏文件带文件与行号 |
| pre-tool 规则 hook | `.agents/hooks/*/hook.json` | ✅ `block-sudo` / `block-install-download` / `block-git-commit-push` / `block-terminal-file-write` / `prefer-read-file`；在 agent.md `hooks.pre-tool` 声明，`block` / `feedback` 拒绝执行；所有工具调用必带 `goal` |
| 提示词装配 | `core/.../prompts/` | ✅ agent / env / skills 分层；占位符渲染 + 预算 + 快照；Router（`router=llm`，缓存 + fail-open） |
| 变量注入 | `.agents/agents/variable-injection.json` | ✅ Turn 级按需快照；每个变量是一条用户命令（`variables.<name>.command`），agent.md 用 `{{var:<name>}}` 逐个声明并插值；支持 inline / block 格式；缺省不注入 |
| instruction 懒加载 | `core/.../conventions/instructions.py` | ✅ `applyTo` 首次命中注入，`ContextLedger` 粘性；**只认工作区 `.agents/instructions/`**（内核零内置文案，D25） |
| skill | `core/.../conventions/skills.py` | ✅ 索引进 system，正文用 `load_skill` 按需加载 |
| hook / critic | `core/.../hooks/` | ✅ 用户 hook 子进程契约 + 只读 hash 校验；内置 critic；feedback 回灌 |
| 长任务 | `core/.../agent.py` + `core/.../store/compact.py` | ✅ 上下文压缩保留粘性注入；`run.resume` 从会话日志恢复 |
| 工具权限范围 | `core/.../tools/registry.py` | ✅ `ToolPolicy`（readonly / standard）+ agent `.agent.md` frontmatter `tools:` 声明（`*` / 分组 / 工具名 / 扩展引用）：策略外工具不进 `tools[]`，也无法调用 |
| 事件日志 | `core/.../store/events.py` | ✅ `sessions/<id>/{meta,events,requests}.jsonl` |
| 请求检查器 | 命令 `查看本次请求的 payload` | ✅ 原样吐出 messages / tools / 分层 / token 估算 |
| 取消 | `chat.cancel` | ✅ 传到 HTTP 层，不是只停 UI |

#### 怎么试

```bash
npm run build          # 或按 F5
```

> F5 默认启动的开发宿主直接打开 `test-workspace/`（已带 `.agents/` 示例），不需要再手动选文件夹；
> 想换成干净环境用 `Run Extension (test-workspace, clean)`（额外带 `--disable-extensions`）。

1. 命令面板 → **`Promptbook Copilot: 设置 API Key`**（存进 VS Code 加密存储，内核会自动重启）
2. 用 VS Code 打开 `test-workspace/`（已带 `.agents/` 示例），或先在本仓库根目录试用
3. 命令面板 → **`Promptbook Copilot: 校验 .agents 约定`**，确认 agent / 工具 / hook / env 字段都合法
4. 点击活动栏的 Promptbook 图标（或命令「打开聊天视图」），输入 `看看 @sample.py`；改 `.py` 后会触发 `python-format` hook 与 `critic`
5. 命令面板 → **`Promptbook Copilot: 查看交互明细（发给模型的完整提示词）`**：把 `requests.jsonl` 渲染成 markdown 写入会话目录的 `transcript.md` 并直接打开该文件，逐 Step 展示 system / messages / tools / 本步注入的 instruction（system 与上一 Step 完全相同时折叠为 `#### system（与上一步相同）`，messages 只列相对上一 Step 的新增尾部），并按 `seq` 把 hook 结果（`hook_result`）与上下文压缩（`context_compacted`）插进对应位置；hook 显示为 `🪝 <hook> · 结果`，压缩显示为 `🗜 上下文压缩 · 内核历史 N → M 条`，并完整列出压缩前后变化的消息原文（折叠 / 移除 与 替换 / 新增 两块，含全文与 tool_calls）；UI 的压缩提示同为 `（N → M 条）` 口径
6. 命令面板 → **`Promptbook Copilot: 打开 requests.jsonl`**：看原始记录（含完整 tools schema，可 `jq`）
7. 日志在工作区 `.agents/logs/promptbook/<conversationId>/`：`meta.json` / `events.jsonl` / `requests.jsonl` / `journey.jsonl` / `context.jsonl` / `transcript.md`

解释器按以下顺序选：`promptbookCopilot.python.path` → 工作区 `.venv` → PATH 的 `python3`；每个候选都会先跑一次 `python -c "import promptbook_copilot.__main__"` 预检，全失败时聊天里会直接给出每个候选的失败原因。预检若是 `missing-dependency`（缺第三方依赖），命令「Promptbook Copilot: 安装 Python 依赖」会用该解释器的 pip 把扩展自带的 `core/` 装好并自动重启内核。打开没有自带 `.venv` 的子目录（例如 `test-workspace/`）时，在该目录的 `.vscode/settings.json` 里用 `promptbookCopilot.python.path` 指回仓库解释器。

不开 VS Code 也能验证内核（模拟扩展侧的宿主回调）：

```bash
PROMPTBOOK_COPILOT_API_KEY=sk-xxx npm run e2e -- "用 safe_run_command 跑 ls 看一眼 core 目录"
```

#### 已知边界（当前阶段刻意没做）

- **Router 默认仍 `off`**：设置 `promptbookCopilot.router = llm` 才启用 LLM 直选；失败 / 空结果一律 fail-open 全量注入。
- **上限即停**：`max_steps` / `max_tool_calls` 默认 512 / 512，命中即停并上报；不再有软限续跑。
- **上下文压缩已接**：历史估算超过 `promptbookCopilot.contextTokens` 时压缩较早轮次，粘性 instruction / hook 反馈不丢；恢复用命令「续跑上次任务（恢复上下文）」（`run.resume`，不做影子 git 重放）。`contextTokens` 写 (0,1) 的小数 = 占最大上下文窗口 `promptbookCopilot.contextWindowTokens`（默认 128000）的比例（默认 `0.7` → 89600），写 `1` = 整个窗口，写 >1 的整数 = 绝对 token 数，其余取值（<=0、非整数且 >1、非数字）回落默认；**默认值已从 120000 改为 89600**（窗口的 70%），要沿用旧值请显式设 `120000`。`contextWindowTokens` 不会从模型 / 供应商元数据自动探测，换模型请按模型实际窗口设置。`promptbookCopilot.contextTargetTokens` 是压缩的**目标阈值**（同一套取值规则，默认 `0` = 不启用）：超过 `contextTokens` 触发压缩后，会一直把旧工具段折叠进 Run 快照直到历史估算回落到它以下，避免每步都贴线重复压缩。
- **工具权限规则已前置到 `pre-tool` hook**：每次工具调用执行前由 agent 声明的 `.agents/hooks/` pre-tool hook 检查（sudo / 安装下载 / 未获明确命令的 git commit-push / 终端改文件 / 文件阅读）；`block` / `feedback` 不执行并把原因回给模型。旧的内置 LLM 权限审批与 `toolReviewModel` 设置已移除。
- **会话终端已按 conversationId 复用**：`host.terminal.exec` 流式执行，`host.terminal.interrupt` 发送 Ctrl-C；无 Shell Integration 时降级到后台进程。
- **不再提供 VS Code Configure Tools 的工具集合**：已移除 `contributes.languageModelTools` 与 `vscode.lm.registerTool`，工具只由内核 agent 循环调用；自建 Webview 外壳不依赖 Copilot。
- **SQLite 索引 / 成本面板 / 日志聚类没做**：JSONL 已是事实源，E5 再做索引与提炼。
