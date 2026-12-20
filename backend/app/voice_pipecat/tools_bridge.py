"""Converts JARVIS LangChain @tool functions into Pipecat FunctionSchema tools.

Reuses all existing tool implementations in app/tools/ (zero duplicate logic),
runs synchronous tools off the event loop via asyncio.to_thread, and keeps
per-turn tool schemas lean for fast voice TTFT.
"""
from __future__ import annotations

import asyncio
import re
from typing import Any

from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.services.llm_service import FunctionCallParams

from app.core.config import get_settings
from app.core.logger import get_logger
from app.managers.session_manager import session_manager

logger = get_logger(__name__)

_DESTRUCTIVE_RE = re.compile(
    r"\b(rm\s+-|rmdir|kill\s+-9|pkill|killall|drop\s+database|drop\s+table|mkfs|dd\s+if=|truncate|chmod\s+-R\s+777|chown\s+-R)\b",
    re.I,
)
_DESKTOP_TRIGGERS = re.compile(
    r"\b(window|screen|desktop|button|menu|click|press\s+key|shortcut|focus|active\s+app|focused|tab|scroll|type\s+into|switch\s+to|screenshot|visible|what.?s\s+on|what\s+is\s+open)\b",
    re.I,
)
_BROWSER_TRIGGERS = re.compile(
    r"\b(browser|chrome|webpage|website|page|dom|whatsapp|youtube|snapshot|navigate|fill\s+form|playwright)\b",
    re.I,
)


def _clean_json_schema(schema: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Strip Pydantic metadata noise so Groq and Gemini both accept every property."""
    raw_props = schema.get("properties") or {}
    required = list(schema.get("required") or [])
    defs = schema.get("$defs") or {}
    props: dict[str, Any] = {}

    for pname, pdef in raw_props.items():
        if not isinstance(pdef, dict):
            continue
        cleaned = _clean_prop(pdef, defs)
        props[pname] = cleaned

    required = [r for r in required if r in props]
    return props, required


def _clean_prop(pdef: dict[str, Any], defs: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "$ref" in pdef:
        ref_name = str(pdef["$ref"]).rsplit("/", 1)[-1]
        if ref_name in defs and isinstance(defs[ref_name], dict):
            pdef = {**defs[ref_name], **{k: v for k, v in pdef.items() if k != "$ref"}}

    # Collapse Optional[T] represented as anyOf: [T, {"type": "null"}]
    if "anyOf" in pdef and isinstance(pdef["anyOf"], list):
        non_null = [x for x in pdef["anyOf"] if isinstance(x, dict) and x.get("type") != "null"]
        if non_null:
            merged = dict(non_null[0])
            if "description" in pdef:
                merged.setdefault("description", pdef["description"])
            if "default" in pdef:
                merged.setdefault("default", pdef["default"])
            pdef = merged

    ptype = pdef.get("type", "string")
    if isinstance(ptype, list):
        non_null_t = [t for t in ptype if t != "null"]
        ptype = non_null_t[0] if non_null_t else "string"
    out["type"] = ptype

    if pdef.get("description"):
        out["description"] = str(pdef["description"])
    if "enum" in pdef and isinstance(pdef["enum"], list):
        out["enum"] = pdef["enum"]
    if ptype == "array":
        items = pdef.get("items")
        out["items"] = _clean_prop(items, defs) if isinstance(items, dict) else {"type": "string"}
    return out


def _langchain_to_function_schema(lc_tool: Any) -> FunctionSchema:
    name = lc_tool.name
    description = (getattr(lc_tool, "description", "") or name).strip()
    args_schema = getattr(lc_tool, "args_schema", None)
    props: dict[str, Any] = {}
    required: list[str] = []

    if args_schema is not None and hasattr(args_schema, "model_json_schema"):
        try:
            js = args_schema.model_json_schema()
            props, required = _clean_json_schema(js)
        except Exception as e:
            logger.debug("Schema conversion fallback for %s: %s", name, e)

    return FunctionSchema(
        name=name,
        description=description[:500],
        properties=props,
        required=required,
    )


def _load_tool_groups() -> tuple[list[Any], list[Any], list[Any]]:
    """Load core, JUCCE (desktop/AT-SPI), and Playwright MCP LangChain tools."""
    from app.tools.applications import open_application
    from app.tools.browser import open_url, play_youtube, search_google
    from app.tools.camera import camera_control
    from app.tools.filesystem import manage_files
    from app.tools.media import media_control
    from app.tools.search import web_search
    from app.tools.system import system_info
    from app.tools.terminal import run_terminal_command
    from app.tools.volume import change_volume

    core_tools = [
        web_search,
        open_application,
        open_url,
        search_google,
        play_youtube,
        run_terminal_command,
        manage_files,
        camera_control,
        system_info,
        change_volume,
        media_control,
    ]

    cfg = get_settings()
    jucce_tools: list[Any] = []
    playwright_tools: list[Any] = []

    if cfg.JUCCE_ENABLED:
        try:
            from app.tools.jucce.tools import ALL_JUCCE_TOOLS

            jucce_tools = list(ALL_JUCCE_TOOLS)
        except Exception as e:
            logger.warning("Pipecat could not load JUCCE tools: %s", e)

    if cfg.PLAYWRIGHT_MCP_ENABLED:
        try:
            from app.tools.playwright_mcp import ALL_PLAYWRIGHT_TOOLS

            playwright_tools = list(ALL_PLAYWRIGHT_TOOLS)
        except Exception as e:
            logger.warning("Pipecat could not load Playwright MCP tools: %s", e)

    return core_tools, jucce_tools, playwright_tools


class JarvisToolRegistry:
    """Manages Pipecat schemas and safe async execution for all JARVIS tools."""

    def __init__(self, client_id: str) -> None:
        self._client_id = client_id
        self._core, self._jucce, self._playwright = _load_tool_groups()
        self._all_lc = self._core + self._jucce + self._playwright
        self._tool_map: dict[str, Any] = {t.name: t for t in self._all_lc}
        self._schemas: dict[str, FunctionSchema] = {
            t.name: _langchain_to_function_schema(t) for t in self._all_lc
        }
        logger.info(
            "Pipecat tools loaded: core=%d jucce=%d playwright=%d",
            len(self._core),
            len(self._jucce),
            len(self._playwright),
        )

    def select_tools_schema(self, user_text: str) -> ToolsSchema:
        """Select minimal relevant tool set for the current utterance."""
        selected = [self._schemas[t.name] for t in self._core]
        if self._jucce and _DESKTOP_TRIGGERS.search(user_text or ""):
            selected.extend(self._schemas[t.name] for t in self._jucce)
        if self._playwright and _BROWSER_TRIGGERS.search(user_text or ""):
            selected.extend(self._schemas[t.name] for t in self._playwright)
        return ToolsSchema(standard_tools=selected)

    def all_tools_schema(self) -> ToolsSchema:
        return ToolsSchema(standard_tools=list(self._schemas.values()))

    async def handle_function_call(self, params: FunctionCallParams) -> None:
        """Catch-all Pipecat function call handler."""
        name = params.function_name
        args = dict(params.arguments or {})
        lc_tool = self._tool_map.get(name)

        if lc_tool is None:
            logger.warning("Pipecat unknown tool requested: %s", name)
            await params.result_callback(f"Error: unknown tool '{name}'.")
            return

        # Guard destructive shell commands unless explicitly confirmed.
        if name == "run_terminal_command":
            cmd = str(args.get("command") or "")
            if _DESTRUCTIVE_RE.search(cmd) and not args.get("confirmed"):
                msg = (
                    f"NEEDS_PERMISSION: Refused to run destructive command '{cmd}' "
                    "without explicit confirmation from Tarun. Ask him to confirm first."
                )
                logger.warning("Blocked destructive command via Pipecat: %s", cmd)
                await params.result_callback(msg)
                return

        logger.info("🔧 [PIPECAT TOOL] %s args=%s", name, args)
        try:
            if hasattr(lc_tool, "ainvoke") and getattr(lc_tool, "coroutine", None):
                result = await asyncio.wait_for(lc_tool.ainvoke(args), timeout=25.0)
            else:
                result = await asyncio.wait_for(
                    asyncio.to_thread(lc_tool.invoke, args), timeout=25.0
                )
            result_str = str(result) if result is not None else "OK"
            if len(result_str) > 1800:
                result_str = result_str[:1800] + "\n...[truncated]"
            logger.info("🔧 [PIPECAT TOOL RESULT] %s → %s", name, result_str[:220].replace("\n", " "))
            try:
                status = "error" if result_str.lower().startswith(("failed", "error")) else "success"
                await session_manager.add_tool_result(
                    self._client_id, name, result_str[:300], status=status
                )
            except Exception as rec_err:
                logger.debug("add_tool_result skipped: %s", rec_err)
            await params.result_callback(result_str)
        except asyncio.TimeoutError:
            msg = f"Failed: tool '{name}' timed out after 25s."
            logger.error("Pipecat tool timeout: %s", name)
            await params.result_callback(msg)
        except Exception as e:
            msg = f"Failed: tool '{name}' raised {type(e).__name__}: {e}"
            logger.error("Pipecat tool error %s: %s", name, e)
            await params.result_callback(msg)
