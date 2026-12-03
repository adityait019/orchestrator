import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from google.genai import types as genai_types

from services.context_broker import ContextBroker
from services.invocation_context import AgentRuntime, InvocationContext
from services.planning_service import PlanningService
from state.orchestration_state import OrchestrationState
from websocket.websocket_handler import WebSocketHandler


class _FakeEmitter:
    def __init__(self):
        self.events = []

    async def bot_message(self, text, **kwargs):
        self.events.append(("bot_message", text, kwargs))

    async def plan_completed(self, outputs, nodes=None, total_tokens=0):
        self.events.append(("plan_completed", outputs, nodes, total_tokens))

    async def plan_failed(self, error=None, nodes=None, total_tokens=0):
        self.events.append(("plan_failed", error, nodes, total_tokens))

    async def waiting_for_input(self, question, **kwargs):
        self.events.append(("waiting_for_input", question, kwargs))


class _FakeSessionManager:
    app_name = "my_agent_app"

    def __init__(self):
        self.messages = []

    async def append_conversation_message(self, user_id, session_id, *, role, text):
        self.messages.append((user_id, session_id, role, text))

    async def get_session(self, _user_id, _session_id):
        return SimpleNamespace(app_name=self.app_name, user_id="u1", events=[])


class _FakeMemoryService:
    def __init__(self, memories=None):
        self.search_calls = []
        self.added_sessions = []
        self._memories = memories or []

    async def search_memory(self, *, app_name, user_id, query):
        self.search_calls.append((app_name, user_id, query))
        return SimpleNamespace(memories=self._memories)

    async def add_session_to_memory(self, session):
        self.added_sessions.append(session)


class ReplanningAndMemoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_replan_builds_recovery_plan_and_respects_limit(self):
        agents = [SimpleNamespace(name="BackupAgent", description="Fallback", capabilities=[], skills_full=[])]
        original_plan = {
            "plan_id": "plan-1",
            "summary": "Check inventory then order",
            "root_invocation_id": 12,
            "uploaded_file_urls": ["https://files.example/a.pdf"],
            "tool_context": {"user_id": "u1"},
            "nodes": [
                {"node_id": "n1", "agent_name": "InventoryAgent", "query": "check", "status": "completed", "output": {"ok": True}},
                {"node_id": "n2", "agent_name": "OrderAgent", "query": "create", "status": "failed"},
            ],
        }
        fake_response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps({
                            "requires_plan": True,
                            "summary": "Use BackupAgent to complete order",
                            "nodes": [
                                {
                                    "node_id": "r1",
                                    "agent_name": "BackupAgent",
                                    "query": "Complete order using backup flow",
                                    "depends_on": [],
                                    "use_uploaded_files": False,
                                }
                            ],
                        })
                    )
                )
            ]
        )

        with patch.dict(
            os.environ,
            {"DEPLOYMENT_NAME": "gpt-4o", "PLAN_DYNAMIC_REPLAN": "true", "PLAN_MAX_REPLANS": "1"},
            clear=False,
        ), patch("services.planning_service.acompletion", new=AsyncMock(return_value=fake_response)):
            recovery = await PlanningService().replan(
                original_plan=original_plan,
                failed_node=original_plan["nodes"][1],
                error="OrderAgent unavailable",
                agents=agents,
            )

        self.assertIsNotNone(recovery)
        self.assertEqual(recovery["status"], "awaiting_approval")
        self.assertEqual(recovery["replan_count"], 1)
        self.assertEqual(recovery["parent_plan_id"], "plan-1")
        self.assertEqual(recovery["tool_context"], {"user_id": "u1"})

        # Second replan attempt is blocked by PLAN_MAX_REPLANS=1
        with patch.dict(os.environ, {"DEPLOYMENT_NAME": "gpt-4o", "PLAN_MAX_REPLANS": "1"}, clear=False):
            second = await PlanningService().replan(
                original_plan=recovery,
                failed_node=recovery["nodes"][0],
                error="Still failing",
                agents=agents,
            )
        self.assertIsNone(second)

    def test_context_broker_bounds_memories(self):
        long_mem = "user: " + ("x" * 500)
        ctx = ContextBroker().build_planner_context(
            orchestration_state=OrchestrationState({}),
            prompt="hello",
            memories=[long_mem, "model: two", "user: three", "user: four"],
        )
        self.assertEqual(len(ctx["relevant_memories"]), 3)
        self.assertEqual(len(ctx["relevant_memories"][0]), 400)

    async def test_finalize_plan_turn_proposes_recovery_plan_on_failure(self):
        session_mgr = _FakeSessionManager()
        memory_svc = _FakeMemoryService([
            SimpleNamespace(
                author="user",
                content=genai_types.Content(role="user", parts=[genai_types.Part(text="prefer express")]),
            )
        ])
        handler = WebSocketHandler(
            runner=None,
            session_manager=session_mgr,
            workflow_service=None,
            agent_service=None,
            artifact_service=None,
            file_service=None,
            state_manager=None,
            memory_service=memory_svc,
        )
        emitter = _FakeEmitter()
        failed_plan = {
            "plan_id": "p1",
            "status": "failed",
            "error": "timeout",
            "nodes": [{"node_id": "n1", "agent_name": "A", "query": "do", "status": "failed"}],
        }
        recovery_plan = {
            "plan_id": "p2",
            "status": "awaiting_approval",
            "summary": "Retry with B",
            "nodes": [{"node_id": "r1", "agent_name": "B", "query": "do via B", "depends_on": []}],
        }
        inv_ctx = InvocationContext(runtimes={1: AgentRuntime(1, "A", total_tokens=10)})
        orch_state = OrchestrationState({"plan": failed_plan})

        with patch.object(handler.planner, "replan", new=AsyncMock(return_value=recovery_plan)), patch(
            "websocket.websocket_handler.chat_history_service.append_message", new=AsyncMock(return_value=True)
        ):
            returned = await handler._finalize_plan_turn(
                user_id="u1",
                session_id="s1",
                prompt="yes",
                pending_plan=failed_plan,
                orch_state=orch_state,
                invocation_ctx=inv_ctx,
                emitter=emitter,
                result={},
                agents=[],
            )

        self.assertEqual(returned["plan_id"], "p2")
        self.assertTrue(any("Proposed recovery plan" in e[1] for e in emitter.events if e[0] == "bot_message"))
        self.assertEqual(len(memory_svc.added_sessions), 1)

        scoped = await handler._search_scoped_memories("u1", "express")
        self.assertEqual(scoped, ["user: prefer express"])
        self.assertEqual(memory_svc.search_calls[0], ("my_agent_app", "u1", "express"))
