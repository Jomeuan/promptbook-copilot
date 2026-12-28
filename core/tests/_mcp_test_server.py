"""测试用 stdio MCP server（`mcp.server.mcpserver.MCPServer`）。"""

from mcp.server.mcpserver import MCPServer

server = MCPServer("promptbook-test")


@server.tool()
def echo(text: str) -> str:
    """原样返回 text。"""
    return text


@server.tool()
def add(a: int, b: int) -> int:
    """两数相加。"""
    return a + b


@server.tool()
def explode() -> str:
    """总是抛错，用来验错误路径。"""
    raise RuntimeError("boom")


if __name__ == "__main__":
    server.run("stdio")
