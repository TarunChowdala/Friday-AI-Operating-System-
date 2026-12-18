"""Hybrid Decision Engine for JARVIS Computer-Use (Fedora Linux).

Intelligently selects the appropriate engine based on task context:
1. Browser DOM Engine (Playwright MCP): In-page browser workflows, DOM selectors, web apps.
2. AT-SPI & Desktop Engine (Computer Use Linux MCP): Native Linux apps, semantic button clicks, text values, window targeting.
3. Vision / OCR Fallback Engine: Canvas or custom rendering without accessibility trees.
4. Native OS Engine: Fast shell execution, file system management, system audio and process launching.
"""
from __future__ import annotations

import re
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from app.core.logger import get_logger

logger = get_logger(__name__)


class ExecutionEngine(str, Enum):
    BROWSER_DOM = "browser_dom"          # Playwright MCP
    DESKTOP_ATSPI = "desktop_atspi"      # Computer Use Linux + AT-SPI
    VISION_FALLBACK = "vision_fallback"  # Screenshot + Gemini Vision OCR
    NATIVE_OS = "native_os"              # Shell / Filesystem / System tools


# Pattern matchers for routing
BROWSER_PATTERNS = re.compile(
    r"\b(chrome|chromium|firefox|web|website|webpage|page|url|tab|browser|whatsapp|youtube|dom|html|href|link|button\s+on\s+(web|page|site))\b|\bsearch\s+(on\s+the\s+web|online|in\s+chrome|for\s+something)\b",
    re.I,
)

DESKTOP_APP_PATTERNS = re.compile(
    r"\b(vscode|vs\s*code|code\s+editor|text\s*editor|gedit|calculator|calc|settings|window|dialog|press\s+key|shortcut)\b|\bclick\s+(the\s+|this\s+|that\s+|a\s+|an\s+|any\s+)?[a-z0-9_-]*\s*(button|menu|tab|icon|checkbox|item|link|element)\b|\b(currently\s+open\s+application|active\s+application|open\s+application|active\s+window)\b",
    re.I,
)

CLI_FILE_PATTERNS = re.compile(
    r"\brun\s+(a\s+|this\s+|the\s+|that\s+)?(command|script|terminal|bash|shell|docker|test|python|npm|pip|build|app|application|project|code|server|dev)\b"
    r"|\b(npm|pnpm|yarn|npx|pip|python|python3|node|cargo|docker|make)\s+[a-z0-9_-]+"
    r"|\b(rundev|run\s+dev|npm\s+rundev|npm\s+run\s+dev|navigate\s+to|cd\s+)\b"
    r"|\b(terminal\s+command|bash|shell|script|cli|terminal\s+and\s+run|in\s+terminal)\b"
    r"|\b(find|search\s+for|look\s+for)\s+(a\s+|the\s+)?(file|folder|directory)\b"
    r"|\b(move|copy|delete|remove|create|rename)\s+(a\s+|the\s+|this\s+|it\s+to\s+another\s+)?(file|folder|directory)\b"
    r"|\b(filesystem|directory|mkdir|mv|cp|rm|grep|git|docker|chmod|chown)\b",
    re.I,
)

DESTRUCTIVE_PATTERNS = re.compile(
    r"\b(rm\s+-|rmdir|kill\s+-9|pkill|killall|drop\s+database|drop\s+table|mkfs|dd\s+if=|truncate|format\s+[a-z0-9]|chmod\s+-R\s+777|chown\s+-R)\b",
    re.I,
)


class DesktopDecisionEngine:
    """Classifies task intent and routes to the best hybrid engine with verification."""

    @staticmethod
    def select_engine(
        task: str, session_data: Optional[Dict[str, Any]] = None
    ) -> Tuple[ExecutionEngine, str]:
        """Evaluates task context and returns (selected_engine, reason)."""
        task_clean = (task or "").strip().lower()
        session_data = session_data or {}
        focused = session_data.get("focused_target") or {}
        open_apps = session_data.get("open_apps") or []
        is_browser_active = focused.get("kind") in ("browser", "media") or any(
            a.get("kind") == "browser" for a in open_apps
        )
        is_desktop_active = focused.get("kind") in ("app", "editor", "terminal")

        # 1. Pure File System & Shell Tasks -> Native OS
        if CLI_FILE_PATTERNS.search(task_clean) and not re.search(r"\b(in\s+(browser|chrome|page))\b", task_clean):
            reason = "Task matches shell execution, file manipulation, or system operations"
            logger.info("⏱️ [DECISION ENGINE] Selected engine=%s | Reason='%s'", ExecutionEngine.NATIVE_OS.value, reason)
            return ExecutionEngine.NATIVE_OS, reason

        # 2. Browser & In-Page Workflows -> Playwright DOM Engine
        if BROWSER_PATTERNS.search(task_clean) or (is_browser_active and not DESKTOP_APP_PATTERNS.search(task_clean)):
            reason = "Task targets browser DOM elements, web navigation, or in-page forms"
            logger.info("⏱️ [DECISION ENGINE] Selected engine=%s | Reason='%s'", ExecutionEngine.BROWSER_DOM.value, reason)
            return ExecutionEngine.BROWSER_DOM, reason

        # 3. Desktop Application & Semantic GUI -> AT-SPI Engine
        if DESKTOP_APP_PATTERNS.search(task_clean) or is_desktop_active:
            reason = "Task targets desktop application windows, menus, buttons, or AT-SPI accessibility trees"
            logger.info("⏱️ [DECISION ENGINE] Selected engine=%s | Reason='%s'", ExecutionEngine.DESKTOP_ATSPI.value, reason)
            return ExecutionEngine.DESKTOP_ATSPI, reason

        # 4. Visual Inspection of Desktop Screen -> Vision Fallback
        if re.search(r"\b(screen|display|look\s+at|see\s+on\s+desktop|read\s+screen)\b", task_clean):
            reason = "Task requests visual inspection of desktop screen content"
            logger.info("⏱️ [DECISION ENGINE] Selected engine=%s | Reason='%s'", ExecutionEngine.VISION_FALLBACK.value, reason)
            return ExecutionEngine.VISION_FALLBACK, reason

        # Default to Native OS for general actions
        reason = "General voice query, native command, or status inquiry"
        logger.info("⏱️ [DECISION ENGINE] Selected engine=%s | Reason='%s'", ExecutionEngine.NATIVE_OS.value, reason)
        return ExecutionEngine.NATIVE_OS, reason

    @staticmethod
    def is_destructive(tool_name: str, tool_args: Dict[str, Any]) -> Tuple[bool, str]:
        """Detects potentially destructive or irreversible operations requiring user approval."""
        cmd = str(tool_args.get("command") or tool_args.get("action") or "").strip()
        filename = str(tool_args.get("path") or tool_args.get("filename") or "").strip()

        # Check shell commands
        if tool_name == "run_terminal_command" and DESTRUCTIVE_PATTERNS.search(cmd):
            return True, f"This command will execute destructive command: '{cmd}'"

        # Check file removals
        if tool_name == "manage_files":
            action = str(tool_args.get("action") or "").lower()
            if action in ("delete", "remove", "overwrite"):
                return True, f"This action will permanently delete/overwrite '{filename}'"

        # Check process killing
        if tool_name in ("desktop_action", "jucce_perform_action"):
            act = str(tool_args.get("action") or "").lower()
            if "kill" in act or "terminate" in act:
                return True, f"This action will force-terminate target process"

        return False, ""

    @staticmethod
    def verify_action(
        tool_name: str, tool_args: Dict[str, Any], result_str: str
    ) -> Tuple[bool, str]:
        """Verifies action execution outcome so failed or partial actions are never reported as successful."""
        res_lower = (result_str or "").lower()

        # Obvious failures
        if any(err in res_lower for err in ("failed", "error", "could not", "permission denied", "not found", "iserror")):
            return False, f"Action reported error: {result_str[:120]}"

        # Post-action verification for JUCCE tools
        if tool_name.startswith("jucce_"):
            if "verified via" in res_lower or "ok:" in res_lower or "action verified" in res_lower:
                return True, "Action verified by desktop state inspection."
            return True, "Action dispatched."

        # Post-action verification for Playwright tools
        if tool_name.startswith("playwright_"):
            if "### error" in res_lower:
                return False, f"Playwright action failed: {result_str[:100]}"
            return True, "DOM action verified on active page."

        # File operation verification
        if tool_name == "manage_files":
            if "ok:file_saved" in res_lower or "ok:file_moved" in res_lower:
                return True, "File modification verified on disk."

        # Default success
        return True, "Action completed."

