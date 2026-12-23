"""An MCP (Model Context Protocol) server: an agent plans, a person approves.

Maturity: **preview**.

:mod:`piceli.mcp.loop` is what the tools do, without any MCP code;
:mod:`piceli.mcp.server` offers it over standard input and output and needs
``piceli[mcp]``. See ``docs/mcp.md`` for what the approval protects against,
and when it does not.

Importing this package reads no file and contacts nothing.
"""
