---
name: performance-optimization
description: '先测量再优化的性能排查流程：定位长任务、重排、反复渲染等瓶颈，修复后复测并防回归。Use when: UI 卡顿、渲染慢、掉帧、性能优化、profiling、performance、慢、lag、切换会话卡顿、长任务。'
allowed-tools: [read_file, write_file, safe_run_command]
metadata:
  upstream: https://github.com/addyosmani/agent-skills/tree/main/skills/performance-optimization
  upstream-license: MIT
---

# 性能优化（measure → identify → fix → verify → guard）

上游要点与 Core Web Vitals 阈值见
[references/performance-checklist.md](references/performance-checklist.md)。

**先测量再优化**。没有测量的性能工作都是猜——猜出来的改动只会加复杂度。

## 五步流程

1. **MEASURE（基线）**：用真实数据建立基线。合成（DevTools Performance、Lighthouse）
   与真实用户（web-vitals）互补。
2. **IDENTIFY（定位）**：找到真正的瓶颈，而非假设。用症状决定先量什么（见下）。
3. **FIX（修）**：只修第 2 步指出的那一处，其他都不动。
4. **VERIFY（复测）**：同条件复测；赢了才留，落在噪声里 / 更差 / 测试变红 → 回滚。
5. **GUARD（防回归）**：给用户真正感知的那个指标加预算或监控。

## 按症状找入口

```text
什么慢？
├── 首次加载慢 → 包体？服务响应（TTFB、DNS、TLS）？阻塞渲染的 CSS/JS？
├── 交互迟滞
│   ├── 点击后界面卡住 → 主线程长任务（>50ms）
│   ├── 输入卡顿 → 重渲染、受控组件开销
│   └── 动画卡 → layout thrashing、强制回流
├── 切页面之后
│   ├── 数据加载？ → API 耗时、请求瀑布
│   └── 客户端渲染？ → 组件渲染耗时、N+1 次请求
└── 后端 / API → 单端点？所有端点（连接池）？间歇性（锁、GC）
```

## 前端常见瓶颈

| 症状 | 常见原因 | 查什么 |
| --- | --- | --- |
| 交互差（INP 差） | 主线程上的重 JS、大 DOM 更新 | Performance 里的长任务 |
| 慢 LCP | 大图、阻塞渲染的资源 | 网络瀑布、图片大小 |
| CLS（布局偏移） | 图片没写尺寸、迟到的内容 | layout shift 归因 |
| 首屏慢 | 包太大、请求多 | bundle size、code splitting |

要点：大列表（>50 项）要虚拟化；渲染里不读布局属性
（`getBoundingClientRect` / `offsetHeight` / `scrollTop`），读写要批处理；
每个 `setState` 都让整个列表重渲是常见的坑。

## 复测纪律

- 同条件复测（同一命令、同一环境、同一预算）；冷缓存基线 vs 热缓存结果 = 在量缓存。
- 一次只改一件事；低于 run-to-run 噪声的「提升」不算提升，要回滚。
- 「中性」= 回滚。没证明赚钱的复杂度，要养它一辈子。
- 正确性先于指标：靠删掉该做的工作换来的「胜利」是回归。
- 记录每次尝试（含回滚的），免得下个人再试一遍。

## 本项目的线索（切旧会话必卡几秒）

- `src/chat/controller.ts:231` `switchSession()` → `session.load` RPC
  取回整份 turns → `this.post(this.initMessage())`。
- `src/webview/main.ts:1118` `applyInit()`：`messagesEl.innerHTML = ""` 清空后
  `for (record of message.turns) renderTurn(record)`，每条 turn 再
  `for (event of record.events) applyEvent(event)`。
- `applyEvent` 的 `delta` 分支 → `appendDelta()`：`text += ...` 后
  `scheduleTextRender()` 在 rAF 里 `item.el.innerHTML = renderMarkdown(item.text)`
  （全量重解析）。每个 `tool_call` 还会 `endText() → flushText() →
  innerHTML = renderMarkdown(...)`（又一次全量）。
- `append()` 会走 `scrollToBottom()` 读 `messagesEl.scrollHeight`
  （`src/webview/main.ts:94`）→ 强制同步布局。
- 整段是同一个同步任务，期间主线程被占满，卡几秒就出在这里。

先量（`performance.mark` 夹 `applyInit`，或 DevTools Performance 录一次），
再按上面流程修：分批 / 让出主线程（`setTimeout`、`requestIdleCallback` 切片）、
只渲染可见消息（虚拟化）、合并渲染（不要每个事件都重解析整段 Markdown）。改完同法复测。
