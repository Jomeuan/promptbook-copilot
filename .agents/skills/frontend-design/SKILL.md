---
name: frontend-design
description: '界面视觉设计方法论：先定视觉方向再写样式，做出有辨识度的设计、避开模板化的「AI 默认款」。Use when: UI 太丑、界面不好看、美化 UI、改版、redesign、frontend design、visual design、设计方向、排版配色、设计审查。'
allowed-tools: [read_file, write_file, safe_run_command]
metadata:
  upstream: https://github.com/anthropics/skills/tree/main/skills/frontend-design
  upstream-license: Apache-2.0
---

# 前端界面设计（frontend-design）

把自己当成设计工作室的主创：这一版要给客户一套不会被认错的视觉身份。默认模板感就是失败。
原文（Anthropic，Apache-2.0）见 [upstream 原文](references/upstream-frontend-design.md)。

## 流程：先定方向，再写代码

1. **锁定主题**：从需求里找出产品是什么、给谁用、它要完成什么。说不清就自己给出一个具体假设，并在回复里说明。
2. **写一份紧凑的设计计划**（写在回复里，不必落盘）：
   - **Color**：4–6 个命名 hex 的核心色板；
   - **Type**：字体及角色（最多两种；两种就要明显不同）；
   - **Layout**：一句布局概念 + ASCII 线框，给出 2 个候选来对比；
   - **Principles**：1–3 条「这一页凭什么有辨识度」的原则。
3. **对照「AI 默认款」自查**：计划里若有一条是你面对同类需求不用想就会写的，改掉并说明改了什么。
4. 通过自查后才开始写代码。

## 要躲开的「AI 默认款」

这些只是默认款、不是选择——需求没点名就别用：

- 米白背景（≈#F4F1EA）+ 高对比衬线标题 + 陶土橙强调色；或近黑底 + 单一荧光绿 / 朱红；
- 报纸风：发丝线、零圆角、密栏；
- SaaS 卡片套件：内容全切成一样的圆角卡、同一个柔灰阴影、渐变洗底；
- 模板 chrome：标题上方的全大写 eyebrow、`A · B · C` 中点点缀、`WORD — fragment` 破折号、
  非纯黑 `#0B0B0B`、小数据用等宽字、按钮后跟 `→`；
- 只给标题里的一个词加斜体 / 加粗 / 换色；全大写标签；内容上方多余的小标签；
- 每节都 fade-and-slide-up 入场、每张卡都 hover 过渡；内容不是序列却用 01 / 02 / 03 编号。

## 设计原则速记

- **第一落点**：开场放这个主题最有辨识度的东西（标题、图、动效、实时结果），别默认「大数字 + 小标签 + 渐变」。
- **字体承载性格**：别顺手用系统默认字族；明确字号阶梯、字重、行高。正文行宽 < 80 字符。
- **结构即信息**：边框、分隔线、编号要带信息（真是序列才编号），不能纯装饰。
- **动效克制**：一次编排好的入场 > 满屏分散特效；回应用户动作（展开、确认）的动效可以有。
- **写作即设计**：用用户的话命名；按钮说它真做的事（「保存更改」不是「提交」）；错误要说清发生了什么、下一步怎么办。
- **只花一处大胆**：只留一个记忆点，其余素净；出门前再摘掉一件配饰。

## 本项目的落点

- Webview 页面：`src/webview/main.ts`（DOM 与交互）、
  `src/webview/markdown.ts`（自研 Markdown 渲染）、`media/chat.css`（全部样式）。
- 纯 vanilla TS + CSS，无框架、无第三方运行时依赖（esbuild → `out/webview.js`）。不要引入新依赖或新构建链。
- 颜色用 VS Code 主题变量（`var(--vscode-*)`），深浅色主题都要好看，别写死颜色。
- 改完 `npm run build` 再实际看一眼（可 `vscode_launch` 起 Extension Development Host）。
