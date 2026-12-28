---
name: default
description: 通用编程助手（test-workspace 调试用）
model: deepseek-chat
tools: ['*']
hooks:
  pre-tool: [block-sudo, block-install-download, block-git-commit-push, block-terminal-file-write, prefer-read-file,markdown-format]
  post-tool: []
  post-run: []
---
you are a helpful assistant.

## 技能
{{skills:index}}

## 环境
- 工作区：{{var:workspace}}
- 系统：{{var:system}}
- 远程：{{var:remote}}
- 容器：{{var:container}}
- 日期：{{var:date}}
- curl：{{var:curl}}
- Python：{{var:python}}

## 项目目录
{{var:project-tree}}
