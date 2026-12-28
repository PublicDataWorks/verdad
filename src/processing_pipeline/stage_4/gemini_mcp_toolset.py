"""Compatibility layer for MCP tools with Gemini's enum restrictions.

Gemini requires all enum values to be strings. MCP servers may expose tools
with integer enums (e.g., [0, 1, 2]), which Gemini rejects with a 400 error.

This module provides McpToolset/McpTool subclasses that:
- Convert integer enum values to strings in tool schemas before Gemini sees them
- Convert string enum values back to integers when calling the MCP server
- Hide named arguments from the model (schema and call), e.g. searxng's time_range (VER-392)
- Answer a failed web_url_read through Jina's reader (VER-556)
"""

import copy
from typing import Any, List, Optional

from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.mcp_tool.mcp_tool import McpTool
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
from google.adk.tools.mcp_tool.mcp_session_manager import retry_on_errors
from google.adk.tools.tool_context import ToolContext
from mcp.types import ListToolsResult

from processing_pipeline.stage_4.read_fallback import jina_read_result
from processing_pipeline.stage_4.tool_record import READ_TOOL, read_failed


def _coerce_int_enums_to_str(
    schema: dict[str, Any], path: str = ""
) -> dict[str, list]:
    """Walk a JSON schema in-place, converting integer enum values to strings.

    Returns a mapping of dotted property paths to original enum values,
    used later to reverse the conversion when calling the MCP tool.
    """
    int_enum_paths: dict[str, list] = {}

    if not isinstance(schema, dict):
        return int_enum_paths

    if "enum" in schema and isinstance(schema["enum"], list):
        if any(isinstance(v, (int, float)) and not isinstance(v, bool) for v in schema["enum"]):
            int_enum_paths[path] = schema["enum"]
            schema["enum"] = [str(v) for v in schema["enum"]]
            # Gemini only allows enum on STRING type properties
            schema["type"] = "string"

    if "properties" in schema and isinstance(schema["properties"], dict):
        for prop_name, prop_schema in schema["properties"].items():
            child_path = f"{path}.{prop_name}" if path else prop_name
            int_enum_paths.update(_coerce_int_enums_to_str(prop_schema, child_path))

    if "items" in schema and isinstance(schema["items"], dict):
        int_enum_paths.update(_coerce_int_enums_to_str(schema["items"], path))

    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema and isinstance(schema[key], list):
            for sub_schema in schema[key]:
                if isinstance(sub_schema, dict):
                    int_enum_paths.update(_coerce_int_enums_to_str(sub_schema, path))

    if "$defs" in schema and isinstance(schema["$defs"], dict):
        for def_schema in schema["$defs"].values():
            if isinstance(def_schema, dict):
                int_enum_paths.update(_coerce_int_enums_to_str(def_schema, path))

    return int_enum_paths


def _coerce_str_args_to_int(
    args: dict[str, Any], int_enum_paths: dict[str, list]
) -> dict[str, Any]:
    """Convert string argument values back to integers where the original schema had int enums."""
    if not int_enum_paths:
        return args

    converted = dict(args)
    for path, original_values in int_enum_paths.items():
        str_to_orig = {str(v): v for v in original_values if isinstance(v, (int, float)) and not isinstance(v, bool)}
        parts = path.split(".")
        key = parts[-1] if parts else ""
        if key in converted and isinstance(converted[key], str) and converted[key] in str_to_orig:
            converted[key] = str_to_orig[converted[key]]

    return converted


def _hide_args(schema: dict[str, Any], names: frozenset[str]) -> None:
    """Drop top-level ``names`` from a tool's input schema in-place so the model never sees them."""
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for name in names:
            properties.pop(name, None)
    if isinstance(schema.get("required"), list):
        schema["required"] = [r for r in schema["required"] if r not in names]


class GeminiSafeMcpTool(McpTool):
    """McpTool that converts string enum args back to integers and drops hidden args before the MCP call."""

    def __init__(self, *, int_enum_paths: dict[str, list], hidden_args: frozenset[str] = frozenset(), **kwargs):
        super().__init__(**kwargs)
        self._int_enum_paths = int_enum_paths
        self._hidden_args = hidden_args

    async def run_async(self, *, args: dict[str, Any], tool_context: ToolContext) -> Any:
        visible_args = {k: v for k, v in args.items() if k not in self._hidden_args}
        converted_args = _coerce_str_args_to_int(visible_args, self._int_enum_paths)
        if self.name != READ_TOOL:
            return await super().run_async(args=converted_args, tool_context=tool_context)
        try:
            result = await super().run_async(args=converted_args, tool_context=tool_context)
        except Exception:
            fallback = await jina_read_result(converted_args)
            if fallback is None:
                raise
            return fallback
        if read_failed(result):
            return await jina_read_result(converted_args) or result
        return result


class GeminiSafeMcpToolset(McpToolset):
    """McpToolset that sanitizes integer enum values for Gemini compatibility.

    ``hidden_args`` maps a tool name to argument names removed from its schema and from every call.
    """

    def __init__(self, *, hidden_args: dict[str, set[str]] | None = None, **kwargs):
        super().__init__(**kwargs)
        self._hidden_args = {tool: frozenset(names) for tool, names in (hidden_args or {}).items()}

    @retry_on_errors
    async def get_tools(
        self,
        readonly_context: Optional[ReadonlyContext] = None,
    ) -> List[BaseTool]:
        tools_response: ListToolsResult = await self._execute_with_session(
            lambda session: session.list_tools(),
            "Failed to get tools from MCP server",
            readonly_context,
        )

        tools = []
        for tool in tools_response.tools:
            schema = copy.deepcopy(tool.inputSchema)
            hidden_args = self._hidden_args.get(tool.name, frozenset())
            _hide_args(schema, hidden_args)
            int_enum_paths = _coerce_int_enums_to_str(schema)
            tool.inputSchema = schema

            mcp_tool = GeminiSafeMcpTool(
                mcp_tool=tool,
                mcp_session_manager=self._mcp_session_manager,
                auth_scheme=self._auth_scheme,
                auth_credential=self._auth_credential,
                require_confirmation=self._require_confirmation,
                header_provider=self._header_provider,
                int_enum_paths=int_enum_paths,
                hidden_args=hidden_args,
            )

            if self._is_tool_selected(mcp_tool, readonly_context):
                tools.append(mcp_tool)
        return tools
