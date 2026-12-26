"""First-party Model Context Protocol (MCP) server for eventlex.

Exposes read-only, fail-open telemetry ontology tools over JSON-RPC 2.0 stdio so AI detection
assistants (Claude Code, Cursor, Windsurf, Codex, custom SOC agents) can ground queries against
verified SIEM field paths, discriminator values, value formats, and analyst caveats.
"""

from eventlex.mcp.server import TOOLS, EventlexMCPServer, serve_stdio  # noqa: F401
