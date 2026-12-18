import unittest
from unittest.mock import MagicMock, patch

from app.agents.decision_engine import DesktopDecisionEngine, ExecutionEngine
from app.tools.jucce.tools import (
    jucce_click,
    jucce_set_value,
    jucce_perform_action,
    jucce_activate_window,
    ALL_JUCCE_TOOLS,
)


class HybridComputerUseTests(unittest.TestCase):
    def test_decision_engine_routes_browser_dom(self):
        engine, reason = DesktopDecisionEngine.select_engine("Open Chrome and search on this webpage")
        self.assertEqual(engine, ExecutionEngine.BROWSER_DOM)
        self.assertIn("browser", reason.lower())

    def test_decision_engine_routes_desktop_atspi_for_apps(self):
        engine, reason = DesktopDecisionEngine.select_engine("Open VS Code and click the Run button")
        self.assertEqual(engine, ExecutionEngine.DESKTOP_ATSPI)
        self.assertIn("desktop", reason.lower())

    def test_decision_engine_routes_desktop_atspi_for_button_clicks(self):
        engine, reason = DesktopDecisionEngine.select_engine("Click the Save button in the editor")
        self.assertEqual(engine, ExecutionEngine.DESKTOP_ATSPI)

    def test_decision_engine_routes_native_os_for_cli_commands(self):
        engine, reason = DesktopDecisionEngine.select_engine("Open the terminal and run git status")
        self.assertEqual(engine, ExecutionEngine.NATIVE_OS)
        self.assertIn("shell", reason.lower())

    def test_decision_engine_routes_native_os_for_file_management(self):
        engine, reason = DesktopDecisionEngine.select_engine("Find a file and move it to another folder")
        self.assertEqual(engine, ExecutionEngine.NATIVE_OS)
        self.assertIn("file", reason.lower())

    def test_decision_engine_routes_vision_fallback_for_screen_reading(self):
        engine, reason = DesktopDecisionEngine.select_engine("Look at the screen and tell me what is displayed")
        self.assertEqual(engine, ExecutionEngine.VISION_FALLBACK)
        self.assertIn("visual", reason.lower())

    def test_destructive_action_detection(self):
        # Destructive rm command
        is_destr, reason = DesktopDecisionEngine.is_destructive(
            "run_terminal_command", {"command": "rm -rf /tmp/test"}
        )
        self.assertTrue(is_destr)
        self.assertIn("destructive", reason.lower())

        # Destructive file removal
        is_destr, reason = DesktopDecisionEngine.is_destructive(
            "manage_files", {"action": "delete", "path": "/home/tarun/data.txt"}
        )
        self.assertTrue(is_destr)

        # Harmless command
        is_destr, _ = DesktopDecisionEngine.is_destructive(
            "run_terminal_command", {"command": "ls -la"}
        )
        self.assertFalse(is_destr)

    def test_action_verification(self):
        # Success verification
        verified, note = DesktopDecisionEngine.verify_action(
            "jucce_click",
            {"name": "Save"},
            "OK:click completed | Verified via UI state",
        )
        self.assertTrue(verified)
        self.assertIn("verified", note.lower())

        # Failure verification
        verified, note = DesktopDecisionEngine.verify_action(
            "jucce_click",
            {"name": "Save"},
            "Failed: Element not found in accessibility tree",
        )
        self.assertFalse(verified)
        self.assertIn("error", note.lower())

    def test_semantic_jucce_tools_registered(self):
        tool_names = {t.name for t in ALL_JUCCE_TOOLS}
        self.assertIn("jucce_click", tool_names)
        self.assertIn("jucce_set_value", tool_names)
        self.assertIn("jucce_perform_action", tool_names)
        self.assertIn("jucce_activate_window", tool_names)
        self.assertIn("jucce_get_app_state", tool_names)

    def test_five_user_scenarios_decision_engine_routing(self):
        # Scenario 1: "Open Chrome and search for something."
        eng1, _ = DesktopDecisionEngine.select_engine("Open Chrome and search for something.")
        self.assertEqual(eng1, ExecutionEngine.BROWSER_DOM)

        # Scenario 2: "Open VS Code and modify this file."
        eng2, _ = DesktopDecisionEngine.select_engine("Open VS Code and modify this file.")
        self.assertEqual(eng2, ExecutionEngine.DESKTOP_ATSPI)

        # Scenario 3: "Open the terminal and run this command."
        eng3, _ = DesktopDecisionEngine.select_engine("Open the terminal and run this command.")
        self.assertEqual(eng3, ExecutionEngine.NATIVE_OS)

        # Scenario 4: "Find a file and move it to another folder."
        eng4, _ = DesktopDecisionEngine.select_engine("Find a file and move it to another folder.")
        self.assertEqual(eng4, ExecutionEngine.NATIVE_OS)

        # Scenario 5: "Click this button in the currently open application."
        eng5, _ = DesktopDecisionEngine.select_engine("Click this button in the currently open application.")
        self.assertEqual(eng5, ExecutionEngine.DESKTOP_ATSPI)

    def test_planner_tool_scoping_for_scenarios(self):
        from app.agents.planner import PlannerAgent
        planner = PlannerAgent()

        # Scenario 1 tools should contain browser navigation/DOM
        tools1 = {t.name for t in planner.select_tools_for_task("Open Chrome and search for something.")}
        self.assertTrue(any(name.startswith("playwright_") for name in tools1) or "open_url" in tools1)

        # Scenario 2 tools should contain desktop AT-SPI & dev tools
        tools2 = {t.name for t in planner.select_tools_for_task("Open VS Code and modify this file.")}
        self.assertIn("open_application", tools2)
        self.assertIn("manage_files", tools2)

        # Scenario 3 tools should contain terminal command execution
        tools3 = {t.name for t in planner.select_tools_for_task("Open the terminal and run this command.")}
        self.assertIn("run_terminal_command", tools3)

        # Scenario 4 tools should contain file management
        tools4 = {t.name for t in planner.select_tools_for_task("Find a file and move it to another folder.")}
        self.assertIn("manage_files", tools4)

        # Scenario 5 tools should contain jucce_click or desktop action
        tools5 = {t.name for t in planner.select_tools_for_task("Click this button in the currently open application.")}
        self.assertTrue("jucce_click" in tools5 or "desktop_action" in tools5)


if __name__ == "__main__":
    unittest.main()

