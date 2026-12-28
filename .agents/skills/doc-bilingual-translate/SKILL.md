---
name: doc-bilingual-translate
description: '将英文 Markdown 文档原地改写为中英逐段对照（原文段在上、中文译文段在下），保留链接、锚点、代码块与表格结构。Use when: 翻译 doc、翻译文档、中英对照、逐段翻译、双语、bilingual、translate markdown docs、把英文文档翻译成中文并写回文件。'
argument-hint: '要翻译的 md 文件路径（可多个）'
---

# Markdown 文档中英逐段对照翻译

## 适用场景

- 用户给出一个或多个英文 `.md` / `.mdx` 文档，要求翻译成中文并**直接写回文件**。
- 要求在原文每段之后紧跟中文译文（「上面段是原文，下面段是中文」）。
- 典型来源：`转型/doc/` 下从官方站点抓取的 LangChain / LangGraph / Python / OpenAI 等文档。

不适用：要求生成单独的中文文件、或要求替换原文为纯中文时，按用户指定方式处理（见「其他模式」）。

## 核心规则

1. **原地改写，不新建文件**：译文直接插入到对应原文段之后，两者之间空一行。
2. **逐段对应**：一个原文块后紧跟一个译文块，再进入下一个原文块。
3. **结构块逐项配对**：
   - 标题：**不要另起一行新建译文标题**（会破坏文档结构、重复锚点），而是直接把中文译文追加在原标题文本后面，用 ` / ` 分隔，保持同一行的 `#` 数量不变。
     - `# LangChain overview` → `# LangChain overview / LangChain 概览`
     - `## Create an agent` → `## Create an agent / 创建智能体`
     - 原有前缀写法（如 `## &#x20;Create an agent`）保持不变：`## &#x20;Create an agent / 创建智能体`
     - 已存在的双语标题不重复翻译，也不改回双行形式。
   - 引用块：原文 `> ...` 下紧跟 `> 中文`。
   - 列表：原文列表整体保留，其后紧跟对应的中文列表整体（不要逐条交错，否则破坏阅读）。
   - 表格：整张表保留，其后再放一张中文表（表头与行列对齐）。HTML `<table>` 可原样保留并在其后附一张 Markdown 中文表。
   - 多句连续段落视为同一块（按空行切分），不拆句。
4. **不翻译的内容**：
   - 代码块 ``` 内的原文完整保留、不得原地覆盖；其中英文注释与文档字符串的译文以新增注释行的方式写在原注释下方，见第 4.1 条。
   - 行内代码 `` `...` ``、URL、图片、文件路径、锚点 `#...` 保留原样。
   - 链接 `[text](url)`：译文块中同步翻译 `text`，`url` 保持不变。
   - 产品名/专有名词保留英文：LangChain、LangGraph、Deep Agents、LangSmith、Temporal、Inngest、CrewAI、LlamaIndex、Manus、Claude Agent SDK、OpenAI Agents SDK、Google ADK、AI SDK、MCP、bash、Token、StateBackend、`interrupt_on` 等。
   - 人名、许可证名、版本号保留。

**4.1 代码块内注释的翻译**

- 代码块同样遵循「不原地覆盖」原则：**不得删改或替换原有英文注释**，而是在原注释下方紧接新增一行中文注释；其余代码内容不复制、不重复。
  - 原文 `"""Get weather for a given city."""` → 其下新增 `# 获取指定城市的天气。`
  - 原文 `# US cross-region inference profile; use global.anthropic.claude-sonnet-4-6 for worldwide routing.` → 其下新增 `# 美国跨区域推理配置；全球路由请使用 global.anthropic.claude-sonnet-4-6。`
- 新增的中文注释保持与原注释相同的缩进与注释符号（`#`、`//`、`<!-- -->` 等），空行与代码结构不变。
- 作为可执行命令的注释（如 `# pip install -qU langchain "langchain[openai]"`）无需翻译，保持原样。
- 代码、变量名、函数名、模型 ID、包名、URL、命令参数不翻译。
- 切忌为代码块另附一份完整译文代码块（不要复制整段代码）。

5. **术语统一**：见 [术语表](./references/glossary.md)。核心译法：
   - agent → 智能体；subagent → 子代理；LLM → LLM；middleware → 中间件；checkpointer → 检查点存储器（依上下文）；
   - runtime → 运行时；framework → 框架；harness → 保留英文 harness（首次出现可写「harness」）；
   - durable execution → 持久化执行；streaming → 流式传输；persistence → 持久化；
   - human-in-the-loop → 人在环路（HITL）；interrupt → 中断；tools → 工具；prompt → 提示词；
   - short-term / long-term memory → 短期记忆 / 长期记忆；thread → 线程；state → 状态。
6. **保持语气**：技术文档直译为主，语句通顺即可，不添加原文没有的评论。
7. **标点**：中文使用全角标点；英文术语与中文之间不加空格（如「使用 LangChain」可保留英文前后空格以美观，保持一致即可）；列表项译文保留 `*` / `-` 符号与缩进。

## 执行步骤

1. **读取全文**：用 `read_file` 一次性读完整个文件（长文件分批读，记录行号），必要时用 `cat -n` 获取精确行与空白，确认文件行数与结尾。
2. **识别块结构**：按空行切分成块，标注每个块类型：front matter、heading、paragraph、blockquote、list、table、html-table、code、hr、image。
   - front matter（`---` 包裹的 YAML）不翻译，原样保留在最顶部。
   - `<table>...</table>` 保持原样，在其后追加一张等价的 Markdown 中文表。
3. **逐块翻译**：写出译文，按上面规则配对。
   - 译文块与原文块之间用空行分隔；原文块之间的原有空行保持不变。
   - 不要在原文前插入译文；永远保持「原文先、译文后」。
4. **写回文件**：使用 `multi_replace_string_in_file` 批量替换，一次替换一个或多个完整原文块，`oldString` 带足上下文（前后各 3–5 行），避免歧义。
5. **校验**：
   - `read_file` 通读结果，确认每个英文块后都有对应中文块、没有错位、链接与锚点完整。
   - 用 `get_errors` 检查该文件无错误。
   - 与原文对比块数量：原文块数 ≈ 译文块数，逐块对应。
6. **汇报**：简短说明改动的文件、采用的配对方式、是否保留链接/锚点。

## 检查清单

- [ ] 每个原文段后紧跟中文译文，无遗漏段落
- [ ] 标题为单行双语（`原文 / 中文`），未新增重复标题行
- [ ] 标题层级、列表符号、引用块前缀与原文一致
- [ ] 所有 URL、图片、行内代码、代码内容原封不动
- [ ] 代码块内英文注释/docstring 已在其下方新增一行中文注释（可执行命令注释除外），原英文注释保留未改动
- [ ] 未为代码块复制整段代码另附译文块
- [ ] 表格：原文表与译文表行数、列数一致
- [ ] HTML 块（`<table>` 等）未被破坏
- [ ] front matter 未被改动
- [ ] 术语与 [术语表](./references/glossary.md) 一致
- [ ] 文件已保存，`get_errors` 无报错

## 其他模式

若用户要求「只输出中文」「翻译到新文件」或「翻译某一段」，按用户要求调整：
- 新文件：`<原名>.zh.md` 或用户指定名，内容为纯译文（可用小标题组织，但不保留英文原文）。
- 只翻译选中区域：仅替换该区域，其余不动。

## 常见坑

- **标题**：只在原标题行末尾追加 ` / 中文`，不要为了「原文在上、译文在下」而复制一行标题；否则目录、锚点和文档结构都会乱。
- **Markdown 表格中的 `|`**：不要改动原文表，译文表用同样列数。
- **锚点链接**：原文 `[agent frameworks](#agent-frameworks-like-langchain)`，译文保留相同链接，保证页内跳转不失效。
- **YAML front matter 里的 `description` 含冒号**：若修改 front matter 需加引号，但默认不改。
- **代码块注释**：不要原地覆盖，也不要复制整段代码；在英文注释下方新增一行中文注释（保持同样缩进与 `#`）；`# pip install ...` 这类命令注释不翻译。
- **超长文件**：分批替换，避免一次 `oldString` 过大或丢失上下文；每批后核对。
- **重复段落**：若两处原文文本相同，务必用相邻上下文区分，防止替换错误。
