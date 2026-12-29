# Performance Optimization — 上游要点

- 上游：
  [addyosmani/agent-skills · performance-optimization](https://github.com/addyosmani/agent-skills/blob/main/skills/performance-optimization/SKILL.md)
- 许可证：MIT
- 抓取：2026-12-29（整理，非逐字）

## When to Use

- 规格里有性能要求（加载时间预算、响应时间 SLA）
- 用户或监控反馈慢
- Core Web Vitals 低于阈值
- 怀疑某次改动引入了回归
- 功能要处理大数据集或高流量

When NOT to use：没有证据证明有问题之前不要优化。
过早优化带来的复杂度，代价比它省下的性能还大。

## Core Web Vitals 阈值

| Metric | Good | Needs Improvement | Poor |
| --- | --- | --- | --- |
| LCP (Largest Contentful Paint) | ≤ 2.5s | ≤ 4.0s | > 4.0s |
| INP (Interaction to Next Paint) | ≤ 200ms | ≤ 500ms | > 500ms |
| CLS (Cumulative Layout Shift) | ≤ 0.1 | ≤ 0.25 | > 0.25 |

## The Optimization Workflow

1. **Measure**：Synthetic（Lighthouse、DevTools Performance）与 RUM
   （web-vitals、CrUX）两种互补，都要用。
2. **Identify**：按类别找瓶颈，不猜。
3. **Fix**：只修指出的那一处。
4. **Verify**：同条件复测；没改善就回滚。
5. **Guard**：把感知到的指标变成预算 / CI 检查，防回归。

## Where to Start Measuring

```text
什么慢？
├── 首次加载慢 → 包体？服务响应（TTFB、DNS、TLS）？阻塞渲染的 CSS/JS？
├── 交互迟滞
│   ├── 点击后界面卡住 → 主线程长任务
│   ├── 输入卡顿 → 重渲染
│   └── 动画卡 → layout thrashing
├── 切页面之后
│   ├── 数据加载？ → API 响应时间、请求瀑布
│   └── 客户端渲染？ → 组件渲染耗时、N+1 次请求
└── 后端 / API
    ├── 单端点慢 → 查数据库查询、索引
    ├── 所有端点慢 → 连接池、内存、CPU
    └── 间歇性慢 → 锁竞争、GC 停顿、外部依赖
```

## Performance Budget（原文示例）

- JavaScript bundle: < 200KB gzipped (initial load)
- CSS: < 50KB gzipped
- Images: < 200KB per image (above the fold)
- Fonts: < 100KB total
- API response time: < 200ms (p95)
- Time to Interactive: < 3.5s on 4G
- Lighthouse Performance score: ≥ 90

> 原文另有 references/performance-checklist.md，含详细检查表与命令。
