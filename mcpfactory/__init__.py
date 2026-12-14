"""MCP Server Factory: describe what an agent needs, get a validated, hot-reloadable MCP server.

The LLM (or an importer) produces a declarative ServerSpec; fixed, tested handlers run it.
"""
from .spec import Param, ServerSpec, ToolSpec, dump_yaml, explain_errors, load_spec

__all__ = ["Param", "ServerSpec", "ToolSpec", "dump_yaml", "explain_errors", "load_spec"]
