import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from langchain_core.messages import AIMessage
from app.agents.planner import PlannerAgent


class PlannerCentralBrainTests(unittest.IsolatedAsyncioTestCase):
    async def test_conversational_turn_streams_without_tool_calls(self):
        agent = PlannerAgent()
        agent.llm_with_tools = MagicMock()

        # Mock an AI message without tool calls
        mock_resp = AIMessage(content="Good morning, Sir. All systems operating at peak performance.")
        agent.llm_with_tools.ainvoke = AsyncMock(return_value=mock_resp)

        with patch("app.managers.session_manager.session_manager.get_or_create") as mock_session:
            mock_session.return_value = {
                "client_id": "test_client",
                "messages": [{"role": "user", "content": "Good morning"}],
                "focused_target": {},
                "open_apps": [],
            }

            chunks = []
            async for chunk in agent.stream("Good morning"):
                chunks.append(chunk)

            self.assertEqual(
                "".join(chunks),
                "Good morning, Sir. All systems operating at peak performance.",
            )

    async def test_action_tool_call_executes_and_yields_voice_line(self):
        agent = PlannerAgent()
        agent.llm_with_tools = MagicMock()

        # Mock an AI message requesting tool call open_application(app_name="notepad")
        mock_resp = AIMessage(
            content="",
            tool_calls=[{"id": "call_app_1", "name": "open_application", "args": {"app_name": "notepad"}}],
        )
        agent.llm_with_tools.ainvoke = AsyncMock(return_value=mock_resp)

        with patch.object(agent, "_invoke_tool", new_callable=AsyncMock) as mock_invoke:
            mock_invoke.return_value = "OK:opened app=gedit kind=editor alias=notepad"

            chunks = []
            async for chunk in agent.stream("open notepad"):
                chunks.append(chunk)

            mock_invoke.assert_awaited_once_with("open_application", {"app_name": "notepad"}, "default")
            result = "".join(chunks)
            self.assertIn("Opened notepad for you, Sir.", result)

    async def test_search_tool_call_synthesizes_natural_spoken_sentence(self):
        agent = PlannerAgent()
        agent.llm_with_tools = MagicMock()

        mock_tool_resp = AIMessage(
            content="",
            tool_calls=[{"id": "call_search_1", "name": "web_search", "args": {"query": "cricket winner today"}}],
        )
        agent.llm_with_tools.ainvoke = AsyncMock(return_value=mock_tool_resp)

        # Mock the secondary synthesis LLM
        mock_synth_resp = AIMessage(content="India won the match by 5 wickets today, Sir.")
        agent.llm = MagicMock()
        agent.llm.ainvoke = AsyncMock(return_value=mock_synth_resp)

        with patch.object(agent, "_invoke_tool", new_callable=AsyncMock) as mock_invoke:
            mock_invoke.return_value = "Cricket Match Result: India defeated Australia by 5 wickets in final over."

            chunks = []
            async for chunk in agent.stream("who won cricket today?"):
                chunks.append(chunk)

            mock_invoke.assert_awaited_once_with("web_search", {"query": "cricket winner today"}, "default")
            result = "".join(chunks)
            self.assertEqual(result, "India won the match by 5 wickets today, Sir.")

    async def test_llm_failure_falls_back_gracefully(self):
        agent = PlannerAgent()
        agent.llm_with_tools = MagicMock()
        agent.llm_with_tools.ainvoke = AsyncMock(side_effect=RuntimeError("API error"))

        with patch("app.llms.factory._make_ollama") as mock_make_ollama:
            mock_backup = MagicMock()
            async def mock_backup_stream(msgs):
                yield AIMessage(content="Offline mode active, Sir.")
            mock_backup.astream = mock_backup_stream
            mock_make_ollama.return_value = mock_backup

            chunks = []
            async for chunk in agent.stream("status check"):
                chunks.append(chunk)

            self.assertIn("Offline mode active, Sir.", "".join(chunks))

    def test_dynamic_tool_scoping_reduces_token_schemas(self):
        agent = PlannerAgent()

        # Pure conversational / audio / system turns get minimal core tools
        core_tools = agent.select_tools_for_task("Hello JARVIS, good morning")
        core_names = {t.name for t in core_tools}
        self.assertIn("web_search", core_names)
        self.assertIn("open_url", core_names)
        self.assertNotIn("playwright_click", core_names)
        self.assertNotIn("run_terminal_command", core_names)

        # Volume command gets core tools
        vol_tools = agent.select_tools_for_task("Volume up to 70%")
        self.assertNotIn("playwright_snapshot", {t.name for t in vol_tools})

        # Web / browser automation turn dynamically includes Playwright tools
        browser_tools = agent.select_tools_for_task("Can you click on the chat on WhatsApp?")
        browser_names = {t.name for t in browser_tools}
        self.assertIn("playwright_click", browser_names)
        self.assertIn("playwright_snapshot", browser_names)

        # Terminal / dev turn dynamically includes dev tools
        dev_tools = agent.select_tools_for_task("Run ls -la in terminal and save document")
        dev_names = {t.name for t in dev_tools}
        self.assertIn("run_terminal_command", dev_names)
        self.assertIn("manage_files", dev_names)


if __name__ == "__main__":
    unittest.main()
