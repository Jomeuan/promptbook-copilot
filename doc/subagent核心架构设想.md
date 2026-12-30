# 
## sub-agent 核心架构设计(设想)

agent Leader 负责:和用户对话,最后收关用户的要求,只有一个工具--subagent,能通过一些参数动态创建Expert agent,
比如系统提示词
expert agent 就和现行(261230)
的agent一样,除了subagent工具,其他都一样,就是不允许递归创建subagent

### Leader 如何创建 Expert agent

Leader agent 通过 subagent 工具动态创建expert agent,所以Leader创建agent的偏好直接决定了整个任务的执行路线,
目前我并不知道这个偏好,所以

1. 弄清楚这个偏好:已有的一些开源项目的工程实践及外界评价,以及我使用后分析
2. 已知model有一些偏好:比如第一步总是在弄清楚用户的需求和问题,所以我的第一思路是可以人工配置一些
   expert agent,比如需求分析师,装备skill或者直接在system prompt中注入"根据以往用户的提问和项目现状
   (术语,设计)分析用户所用词汇及概念

创建subagent的模式,从轻到重,有:
1. 人写固定死某几种subagent
2. Leader模板化/参数化创建subagent:AOrchestra（arXiv 2602.03786，2026-02）——你的学术版：orchestrator 每一步把 subagent 当四元组 (instruction, context, tools, model) 现场实例化，原文叫 "on-the-fly automatic agent creation"；并明确批评 Claude Code 的 subagent 是"固定专家、还需人手设计"。GAIA / SWE-Bench-Verified / Terminal-Bench 上 +16.28% relative。
3. Leader自己编写生成脚本:Claude Code Dynamic Workflows（2026-05-28 起，v2.1.154，research preview）：Claude 自己写一份 JS 编排脚本 → 几十到几百（媒体报 1000）subagent、分阶段 gate、可 per-subagent 指定 model、可存成命名命令。团队吐槽的动机很关键：ad-hoc subagent "sometimes 4, sometimes 10 … very non-deterministic" → 用「生成脚本」来驯服随机性。
> 这里没明白「生成脚本」是如何驯服随机性

### subagent并行执行的问题

**并发问题**:比如Leader创建两个后端开发agent分别开发两个模块,这两个agent会分别操作文件,而操作文件(比如在公共模块新写了一些代码)会导致项目现状发生改变,最直观的问题就是代码报错,两个agent各自懵逼,重复解决这个问题,比如各自回退对方写的代码
**信息视野共享**:需要一个工具让所有agent能知道各自的message(这还有一个问题,Leader也得能这个工具...)
