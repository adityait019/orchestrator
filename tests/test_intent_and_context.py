import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from google.adk.events.event import Event
from google.genai import types as genai_types

from services.context_broker import ContextBroker
from services.planning_service import PlanningService
from state.orchestration_state import OrchestrationState


class IntentAndContextTests(unittest.IsolatedAsyncioTestCase):
    def test_context_broker_extracts_recent_turns_and_session_files(self):
        session = SimpleNamespace(
            events=[
                Event(
                    author="user",
                    content=genai_types.Content(
                        role="user",
                        parts=[genai_types.Part(text="[META:TOOL_TOKENS] secret"), genai_types.Part(text="Check SKU-001")],
                    ),
                ),
                Event(
                    author="Nexus",
                    content=genai_types.Content(
                        role="model",
                        parts=[genai_types.Part(text="SKU-001 has 50 units in stock.")],
                    ),
                ),
            ]
        )
        broker = ContextBroker(recent_turns_limit=4, max_context_chars=4000)
        recent = broker.extract_recent_turns(session)
        self.assertEqual(len(recent), 2)
        self.assertNotIn("secret", recent[0]["text"])
        self.assertEqual(recent[0]["text"], "Check SKU-001")

        state = OrchestrationState({
            "memory": {
                "rolling_summary": "User is checking electronics inventory.",
                "entities": {"last_sku": "SKU-001"},
                "session_files": ["https://files.example/invoice.pdf"],
            }
        })
        env = broker.build_planner_context(
            orchestration_state=state,
            prompt="Order 2 of those",
            recent_turns=recent,
            session_files=["https://files.example/invoice.pdf", "https://files.example/spec.pdf"],
        )
        self.assertEqual(len(env["recent_turns"]), 2)
        self.assertEqual(env["session_entities"]["last_sku"], "SKU-001")
        self.assertEqual(
            env["session_files"],
            ["https://files.example/invoice.pdf", "https://files.example/spec.pdf"],
        )

    async def test_analyze_and_plan_routes_direct_chat_without_plan(self):
        fake_response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps({
                            "route": "direct_chat",
                            "intent": "greeting",
                            "is_read_only": True,
                            "direct_response": "Hi! How can I help you today?",
                            "requires_plan": False,
                            "nodes": [],
                        })
                    )
                )
            ]
        )
        with patch.dict(os.environ, {"DEPLOYMENT_NAME": "gpt-4o"}, clear=False), patch(
            "services.planning_service.acompletion", new=AsyncMock(return_value=fake_response)
        ):
            decision = await PlanningService().analyze_and_plan(
                prompt="hello",
                agents=[SimpleNamespace(name="OrderAgent", description="Orders", capabilities=[], skills_full=[])],
                uploaded_file_urls=[],
                context={},
            )
        self.assertEqual(decision["route"], "direct_chat")
        self.assertEqual(decision["direct_response"], "Hi! How can I help you today?")
        self.assertIsNone(decision["plan"])

    async def test_analyze_and_plan_routes_clarify_without_plan(self):
        fake_response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps({
                            "route": "clarify",
                            "intent": "ambiguous_order",
                            "is_read_only": True,
                            "direct_response": "Which SKU and quantity would you like me to check or order?",
                            "requires_plan": False,
                            "nodes": [],
                        })
                    )
                )
            ]
        )
        with patch.dict(os.environ, {"DEPLOYMENT_NAME": "gpt-4o"}, clear=False), patch(
            "services.planning_service.acompletion", new=AsyncMock(return_value=fake_response)
        ):
            decision = await PlanningService().analyze_and_plan(
                prompt="handle that item",
                agents=[SimpleNamespace(name="InventoryAgent", description="Stock", capabilities=[], skills_full=[])],
                uploaded_file_urls=[],
                context={},
            )
        self.assertEqual(decision["route"], "clarify")
        self.assertIn("Which SKU", decision["direct_response"])
        self.assertIsNone(decision["plan"])

    async def test_fast_execute_allowed_for_readonly_single_agent_without_hitl_cap(self):
        agents = [SimpleNamespace(name="InventoryAgent", description="Stock", capabilities=["streaming"], skills_full=[])]
        fake_response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps({
                            "route": "fast_execute",
                            "intent": "check_stock",
                            "is_read_only": True,
                            "direct_response": None,
                            "requires_plan": True,
                            "summary": "Check stock for SKU-001",
                            "nodes": [
                                {
                                    "node_id": "n1",
                                    "agent_name": "InventoryAgent",
                                    "query": "Check stock for SKU-001",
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
            {"DEPLOYMENT_NAME": "gpt-4o", "AUTO_EXECUTE_READONLY_PLANS": "true"},
            clear=False,
        ), patch("services.planning_service.acompletion", new=AsyncMock(return_value=fake_response)):
            decision = await PlanningService().analyze_and_plan(
                prompt="check stock for SKU-001",
                agents=agents,
                uploaded_file_urls=[],
                context={},
            )
        self.assertEqual(decision["route"], "fast_execute")
        self.assertEqual(decision["plan"]["status"], "running")
        self.assertTrue(decision["plan"]["auto_executed"])

    async def test_requires_human_approval_capability_blocks_fast_execute(self):
        agents = [
            SimpleNamespace(
                name="OrderAgent",
                description="Orders",
                capabilities=["requires_human_approval"],
                skills_full=[],
            )
        ]
        fake_response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps({
                            "route": "fast_execute",
                            "intent": "check_order",
                            "is_read_only": True,
                            "direct_response": None,
                            "requires_plan": True,
                            "summary": "Check order",
                            "nodes": [
                                {
                                    "node_id": "n1",
                                    "agent_name": "OrderAgent",
                                    "query": "Check order ORD-1",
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
            {"DEPLOYMENT_NAME": "gpt-4o", "AUTO_EXECUTE_READONLY_PLANS": "true"},
            clear=False,
        ), patch("services.planning_service.acompletion", new=AsyncMock(return_value=fake_response)):
            decision = await PlanningService().analyze_and_plan(
                prompt="check order ORD-1",
                agents=agents,
                uploaded_file_urls=[],
                context={},
            )
        self.assertEqual(decision["route"], "planned_workflow")
        self.assertEqual(decision["plan"]["status"], "awaiting_approval")

    async def test_classify_approval_reply_supports_natural_modification(self):
        agents = [
            SimpleNamespace(name="InventoryAgent", description="Stock", capabilities=[], skills_full=[]),
            SimpleNamespace(name="OrderAgent", description="Orders", capabilities=[], skills_full=[]),
        ]
        pending_plan = {
            "plan_id": "p1",
            "summary": "Check SKU-001 and order 2",
            "root_invocation_id": 5,
            "tool_context": {"user_id": "u1"},
            "uploaded_file_urls": ["https://files.example/a.pdf"],
            "nodes": [
                {"node_id": "n1", "agent_name": "InventoryAgent", "query": "Check SKU-001", "depends_on": []},
                {"node_id": "n2", "agent_name": "OrderAgent", "query": "Order 2 SKU-001", "depends_on": ["n1"]},
            ],
        }
        fake_response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps({
                            "action": "modify",
                            "answer": None,
                            "requires_plan": True,
                            "summary": "Only check SKU-002 stock",
                            "nodes": [
                                {
                                    "node_id": "n1",
                                    "agent_name": "InventoryAgent",
                                    "query": "Check SKU-002 stock",
                                    "depends_on": [],
                                    "use_uploaded_files": False,
                                }
                            ],
                        })
                    )
                )
            ]
        )
        with patch.dict(os.environ, {"DEPLOYMENT_NAME": "gpt-4o"}, clear=False), patch(
            "services.planning_service.acompletion", new=AsyncMock(return_value=fake_response)
        ):
            result = await PlanningService().classify_approval_reply(
                pending_plan=pending_plan,
                user_reply="actually just check SKU-002",
                agents=agents,
            )
        self.assertEqual(result["action"], "modify")
        self.assertEqual(len(result["plan"]["nodes"]), 1)
        self.assertEqual(result["plan"]["nodes"][0]["query"], "Check SKU-002 stock")
        self.assertEqual(result["plan"]["root_invocation_id"], 5)

    async def test_synthesize_response_uses_llm_with_deterministic_fallback(self):
        plan = {
            "summary": "Check inventory",
            "nodes": [{"node_id": "n1", "agent_name": "InventoryAgent", "status": "completed"}],
        }
        outputs = {"n1": {"message": "SKU-001 has 50 units at $79.99."}}
        fake_response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content="SKU-001 is in stock with 50 units available at $79.99 each."
                    )
                )
            ]
        )
        with patch.dict(os.environ, {"DEPLOYMENT_NAME": "gpt-4o", "PLAN_SYNTHESIZE_RESPONSE": "true"}, clear=False), patch(
            "services.planning_service.acompletion", new=AsyncMock(return_value=fake_response)
        ):
            synthesized = await PlanningService().synthesize_response(
                user_request="check SKU-001",
                plan=plan,
                outputs=outputs,
            )
        self.assertEqual(synthesized, "SKU-001 is in stock with 50 units available at $79.99 each.")

        with patch.dict(os.environ, {"PLAN_SYNTHESIZE_RESPONSE": "false"}, clear=False):
            deterministic = await PlanningService().synthesize_response(
                user_request="check SKU-001",
                plan=plan,
                outputs=outputs,
            )
        self.assertIn("InventoryAgent: SKU-001 has 50 units at $79.99.", deterministic)
