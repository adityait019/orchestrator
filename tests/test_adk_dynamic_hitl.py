import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from google.adk.events.event import Event
from google.adk.sessions import InMemorySessionService
from google.adk.tools.tool_confirmation import ToolConfirmation
from google.genai import types as genai_types

from agents.agent import root_agent
from agents.hitl_handler import hitl_before_model_callback
from core.runner_factory import create_runner
from services.invocation_context import AgentRuntime, InvocationContext
from state.orchestration_state import OrchestrationState
from tools.delegation_tool import delegate_to_remote_agent, should_require_confirmation
from websocket.event_processor import EventProcessor
from websocket.websocket_handler import _extract_input_payload, _resolve_adk_hitl_reply


class _FakeToolContext:
    def __init__(self, *, confirmation=None, session_state=None):
        self.function_call_id = "fc_123"
        self.tool_confirmation = confirmation
        self.state = session_state if session_state is not None else {}
        self.session = SimpleNamespace(user_id="u1", id="s1")
        self.actions = SimpleNamespace(skip_summarization=False)
        self.requested = []

    def request_confirmation(self, *, hint=None, payload=None):
        self.requested.append({"hint": hint, "payload": payload})


class _FakeAdapter:
    def __init__(self, events):
        self._events = events
        self.calls = []

    async def stream_message(self, **kwargs):
        self.calls.append(kwargs)
        for item in self._events:
            yield item


class _FakeEmitter:
    def __init__(self):
        self.waits = []
        self.tool_calls = []

    async def debug_meta(self, *_args):
        return None

    async def agent_progress(self, **_kwargs):
        return None

    async def bot_message(self, *_args, **_kwargs):
        return None

    async def tool_call(self, **kwargs):
        self.tool_calls.append(kwargs)

    async def waiting_for_input(self, question, **kwargs):
        self.waits.append((question, kwargs))


class _FakeAgentService:
    async def record_event(self, *_args):
        return None

    async def complete_invocation(self, *_args):
        return None


class ADKDynamicHITLTests(unittest.IsolatedAsyncioTestCase):
    def test_runner_uses_resumable_app(self):
        runner = create_runner(InMemorySessionService(), memory_service=None)
        self.assertIsNotNone(runner.resumability_config)
        self.assertTrue(runner.resumability_config.is_resumable)

    async def test_before_model_callback_hides_transfer_to_agent_when_delegate_tool_exists(self):
        llm_request = SimpleNamespace(
            contents=[],
            tools_dict={
                "delegate_to_remote_agent": object(),
                "transfer_to_agent": object(),
            },
            config=SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        function_declarations=[
                            SimpleNamespace(name="delegate_to_remote_agent"),
                            SimpleNamespace(name="transfer_to_agent"),
                        ]
                    )
                ]
            ),
        )
        await hitl_before_model_callback(None, llm_request)
        self.assertNotIn("transfer_to_agent", llm_request.tools_dict)
        decl_names = [d.name for d in llm_request.config.tools[0].function_declarations]
        self.assertEqual(decl_names, ["delegate_to_remote_agent"])

    def test_should_require_confirmation_policy(self):
        ro_agent = SimpleNamespace(capabilities=["streaming"], skills_full=[])
        strict_agent = SimpleNamespace(capabilities=["requires_human_approval"], skills_full=[])
        skill_flagged_agent = SimpleNamespace(
            capabilities=["streaming"],
            skills_full=[{"name": "deploy", "tags": ["requires_confirmation"]}],
        )

        self.assertFalse(
            should_require_confirmation(
                agent=ro_agent,
                requires_confirmation=False,
            )
        )
        self.assertTrue(
            should_require_confirmation(
                agent=ro_agent,
                requires_confirmation=True,
            )
        )
        self.assertTrue(
            should_require_confirmation(
                agent=strict_agent,
                requires_confirmation=False,
            )
        )
        self.assertTrue(
            should_require_confirmation(
                agent=skill_flagged_agent,
                requires_confirmation=False,
            )
        )

    async def test_delegate_tool_requests_dynamic_confirmation_and_executes_when_confirmed(self):
        adapter = _FakeAdapter([
            SimpleNamespace(
                text="Task completed.",
                task_id="t1",
                context_id="c1",
                state="completed",
                metadata={},
            )
        ])
        fake_agent = SimpleNamespace(
            name="ResearchAgent",
            capabilities=[],
            skills_full=[],
            _adapter=adapter,
            _session_manager=None,
        )

        with patch.object(root_agent, "sub_agents", [fake_agent]):
            ctx_ask = _FakeToolContext()
            pending = await delegate_to_remote_agent(
                agent_name="ResearchAgent",
                task_instruction="Run deep analysis on report.pdf",
                requires_confirmation=True,
                confirmation_hint="Run full analysis on report.pdf with ResearchAgent?",
                suggested_options=["Confirm analysis", "Summarize first", "Cancel"],
                tool_context=ctx_ask,
            )
            self.assertEqual(pending["status"], "confirmation_required")
            self.assertEqual(ctx_ask.requested[0]["hint"], "Run full analysis on report.pdf with ResearchAgent?")
            self.assertEqual(
                ctx_ask.requested[0]["payload"]["options"],
                ["Confirm analysis", "Summarize first", "Cancel"],
            )
            self.assertEqual(len(adapter.calls), 0)

            ctx_rejected = _FakeToolContext(
                confirmation=ToolConfirmation(confirmed=False, payload={"user_reply": "focus only on section 2"})
            )
            rejected = await delegate_to_remote_agent(
                agent_name="ResearchAgent",
                task_instruction="Run deep analysis on report.pdf",
                requires_confirmation=True,
                tool_context=ctx_rejected,
            )
            self.assertEqual(rejected["status"], "rejected")
            self.assertEqual(rejected["user_feedback"], "focus only on section 2")

            ctx_ok = _FakeToolContext(
                confirmation=ToolConfirmation(
                    confirmed=True,
                    payload={"modified_instruction": "Analyze only section 2 of report.pdf"},
                )
            )
            done = await delegate_to_remote_agent(
                agent_name="ResearchAgent",
                task_instruction="Run deep analysis on report.pdf",
                requires_confirmation=True,
                tool_context=ctx_ok,
            )
            self.assertEqual(done["status"], "completed")
            self.assertEqual(adapter.calls[0]["message"], "Analyze only section 2 of report.pdf")

    async def test_event_processor_captures_adk_confirmation_and_user_choice(self):
        emitter = _FakeEmitter()
        processor = EventProcessor(emitter, _FakeAgentService(), None, None, None, None)
        runtime = AgentRuntime(invocation_id=1, agent_name="Nexus")
        inv_ctx = InvocationContext(
            runtimes={1: runtime},
            active_invocation_id=1,
            orch_state=OrchestrationState({}),
        )
        ctx = {"invocation_ctx": inv_ctx, "runtime_invocation_id": 1, "workflow_id": "s1", "user_id": "u1", "session_id": "s1"}

        confirm_event = Event(
            author="Nexus",
            invocation_id="inv-adk-1",
            content=genai_types.Content(
                role="model",
                parts=[
                    genai_types.Part(
                        function_call=genai_types.FunctionCall(
                            id="confirm-call-1",
                            name="adk_request_confirmation",
                            args={
                                "originalFunctionCall": {"name": "delegate_to_remote_agent", "args": {}},
                                "toolConfirmation": {
                                    "hint": "Proceed with payment of $50?",
                                    "payload": {"options": ["Confirm payment", "Cancel"]},
                                },
                            },
                        )
                    )
                ],
            ),
            partial=False,
        )
        await processor.process(confirm_event, ctx)

        pending = inv_ctx.orch_state.memory["pending_adk_hitl"]
        self.assertEqual(pending["type"], "adk_confirmation")
        self.assertEqual(pending["invocation_id"], "inv-adk-1")
        self.assertEqual(pending["call_id"], "confirm-call-1")
        self.assertEqual(emitter.waits[0][0], "Proceed with payment of $50?")
        self.assertEqual(emitter.waits[0][1]["options"], ["Confirm payment", "Cancel"])
        self.assertEqual(emitter.waits[0][1]["hitl_mode"], "adk_confirmation")

    def test_resolve_adk_hitl_reply_and_extract_input_payload(self):
        pending = {"options": ["Confirm order", "Check stock first", "Cancel"]}
        self.assertEqual(
            _resolve_adk_hitl_reply(pending, "1")[0],
            True,
        )
        self.assertEqual(
            _resolve_adk_hitl_reply(pending, "3")[0],
            False,
        )
        confirmed, payload = _resolve_adk_hitl_reply(pending, "use SKU-002 instead")
        self.assertFalse(confirmed)
        self.assertEqual(payload["user_reply"], "use SKU-002 instead")

        q, opts = _extract_input_payload(
            '{"type":"question","questions":["Which warehouse?","Preferred carrier?"],"options":["WH-1","WH-2"]}'
        )
        self.assertIn("Which warehouse?", q)
        self.assertIn("Preferred carrier?", q)
        self.assertEqual(opts, ["WH-1", "WH-2"])
