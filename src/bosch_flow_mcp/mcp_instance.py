"""Shared MCP server instance for the Bosch Flow MCP server."""

from importlib.metadata import version

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("bosch-flow-mcp", version=version("bosch-flow-mcp"))
