# Frontend Design（上游原文要点）

- 上游：[anthropics/skills · frontend-design](https://github.com/anthropics/skills/blob/main/skills/frontend-design/SKILL.md)
- 许可证：Apache-2.0（skill 目录的 LICENSE.txt）
- 抓取：2026-12-29
- 说明：下文为原文要点整理（非逐字）；原文与 license 以链接为准。

## 原文的核心主张

把任务当成设计工作室的主创：给这个客户一套不会被认错的视觉身份。
客户已经否决过「俗套或模板化」的方案，并为一个鲜明的观点付费：
对调色板、字体、布局做刻意且有主见的取舍，必要时承担审美风险。

## Ground your designs in the subject matter

花力气研究主题本身：它的材料、工具、行话。是主题自己的词汇（而不是
通用的网页 app 套路）决定布局、命名与细节。
如果目标受众之外的人认不出这个引用，那就是没扎根。

## Design principles（原文列举）

- **The hero is a thesis**：开场要展示这个主题最有特色的样子——交互 demo、
  实时结果、可视化、动画，或其它不可能属于别家的东西。别用装饰性的壳。
- **Typography carries the personality**：排版和布局一样重要。别顺手用同一套
  sans-serif；有意识地选字体（独特的展示字体 + 安静的正文字体），定好字号阶梯。
- **Structure is information**：分隔线、编号要表达真实的分组或顺序，
  不能只是装饰。
- **Motion**：一次编排好的入场（而不是散落的特效）更有设计感；
  回应用户动作的动效可以有。
- **Writing is design**：用用户的语言命名；按钮写它真正做的事
  （“Save changes” 不是 “Submit”）；错误要说清发生了什么、下一步怎么办。

## The process

1. 先在回复里写一份紧凑的设计计划（不是写进代码）：Color（4–6 个命名 hex）、
   Type（字体及角色，最多两种）、Layout（一句概念 + ASCII 线框，2 个候选）、
   Principles（1–3 条「为什么这一页有辨识度」）。
2. 然后对照「AI 默认款」自查，改掉不假思索就会写的那几条，并说明改了什么。
3. 通过后才写代码。

## 原文列出的「AI 默认款」（反模式，长度版在原文）

- 米白背景 + 高对比衬线标题 + 陶土橙强调色；或近黑底 + 单一荧光绿 / 朱红；
- 报纸风：发丝线、零圆角、密栏；
- SaaS 卡片套件：圆角卡、柔灰阴影、渐变洗底；
- 模板 chrome：全大写 eyebrow、`A · B · C` 中点点缀、`WORD — fragment` 破折号、
  非纯黑 `#0B0B0B`、等宽小数据、按钮后的 `→`；
- 标题只给一个词加斜体 / 加粗 / 换色；全大写标签；多余的小标签；
- 每节 fade-and-slide-up；每张卡 hover 过渡；非序列内容的 01 / 02 / 03 编号。

> 完整原文及随附参考见上游仓库的 `skills/frontend-design` 目录。
