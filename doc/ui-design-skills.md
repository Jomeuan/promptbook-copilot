# UI 设计 skill 调研（2026-12-29）

需求：找开源、影响力大、适合本项目的 UI 设计 skill（VS Code Webview，
纯 vanilla TS + CSS，无框架）。本仓库已落地 3 个，均改写成符合
`.agents/skills/<name>/SKILL.md` 规范，并补了「本项目的落点」。

## 已落地

### frontend-design

- 上游：anthropics/skills · Apache-2.0
- 影响力：官方仓库 ~18–20 万 star；skills.sh ~99 万安装
- 为什么选：解决「UI 太丑」——先定视觉方向、避开 AI 默认款

### web-design-guidelines

- 上游：vercel-labs/agent-skills · MIT
- 影响力：全仓 ~3.6 万 star
- 为什么选：可执行的审查清单：无障碍、焦点、表单、动画、性能

### performance-optimization

- 上游：addyosmani/agent-skills · MIT
- 影响力：全仓 ~12.5 万 star
- 为什么选：解决「渲染卡顿」——measure → identify → fix → verify → guard

落盘位置：

- `.agents/skills/frontend-design/`（+ `references/upstream-frontend-design.md`）
- `.agents/skills/web-design-guidelines/`（+ `references/guidelines.md`）
- `.agents/skills/performance-optimization/`（+ `references/performance-checklist.md`）

## 评估过但未落地

- **ui-ux-pro-max**（nextlevelbuilder，MIT，~16 万 star）：设计数据库很强，但依赖
  `scripts/search.py` + CSV 数据（需 CLI 安装整包数据），不适合当前轻量引入。
- **impeccable**（pbakaus，Apache-2.0，~12.7 万 star）：多命令 toolkit、多文件，
  体量大；思路与 frontend-design 同源。

## 附：切换旧会话卡顿的线索

完整版在 `performance-optimization/SKILL.md` 的「本项目的线索」一节：
`switchSession`（`src/chat/controller.ts:231`）→ `session.load` → `init` 消息 →
`applyInit`（`src/webview/main.ts:1118`）同步全量重放所有 turn 的 event →
`renderMarkdown` 反复全量重解析 + `scrollToBottom` 读 `scrollHeight` 强制同步布局。
建议先 `performance.mark` 量一下再改（分片 / 虚拟化 / 合并渲染）。
