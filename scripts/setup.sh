#!/usr/bin/env bash
# 一次性把开发环境装好：venv + core + npm 依赖 + 构建 + 单测
# 用法：bash scripts/setup.sh
set -euo pipefail

cd "$(dirname "$0")/.."

echo "==> 1/5 Python venv"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
fi

echo "==> 2/5 安装 core（可编辑）+ 开发依赖"
.venv/bin/python -m pip install --quiet --upgrade pip
.venv/bin/python -m pip install -e "./core[dev]"

echo "==> 3/5 安装 node 依赖"
npm install

echo "==> 4/5 构建扩展与 dev MCP"
npm run build

echo "==> 5/5 内核单测"
(cd core && ../.venv/bin/python -m pytest -q)

echo
echo "完成。接下来："
echo "  · 按 F5 启动扩展开发宿主（或 code --extensionDevelopmentPath=\$PWD）"
echo "  · 命令面板运行「诊断：内核握手与环境自检」验证链路"
echo "  · MCP 已注册在 .agents/mcp/promptbook-copilot-dev.json（需先 npm run build）"
