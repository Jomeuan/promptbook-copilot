---
name: web-design-guidelines
description: '按 Vercel Web Interface Guidelines 审查界面代码的无障碍、焦点、表单、动画、排版、性能等规范，输出 file:line 级结论。Use when: 审查 UI、检查无障碍、design review、audit design、check accessibility、UI 规范检查、web design guidelines。'
allowed-tools: [read_file]
metadata:
  upstream: https://github.com/vercel-labs/agent-skills/tree/main/skills/web-design-guidelines
  upstream-license: MIT
---

# Web Interface Guidelines 审查

[references/guidelines.md](references/guidelines.md) 是
Vercel Web Interface Guidelines 的规则快照。**先读它，再按它审**——别凭记忆。

## 怎么审

1. 读 [references/guidelines.md](references/guidelines.md)。
2. 读用户给的路径 / 通配的文件（没给就先问）。本项目常见落点：
   `src/webview/main.ts`、`src/webview/markdown.ts`、`media/chat.css`。
3. 逐条对照规则，找违规。
4. 按 `file:line` 输出极简结果：位置 + 问题，非显而易见的修复才补一句解释。

```text
## src/Button.tsx
src/Button.tsx:42 - icon button missing aria-label
src/Button.tsx:67 - transition: all → list properties

## src/Card.tsx
✓ pass
```

## 注意

- 规则里的 `focus-visible:ring-*`、`line-clamp-*`、`min-w-0` 等是 Tailwind 示例；
  本项目是纯 CSS，给等价写法（`:focus-visible { outline: ... }`）即可。
- 只审用户给的代码，不要顺手改代码；要改另说。
- 源码审查不能代替真实页面检查；涉及渲染效果的问题说明需要跑起来看。
