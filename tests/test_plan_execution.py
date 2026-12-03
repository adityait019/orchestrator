import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from google.adk.events.event import Event
from google.genai import types as genai_types

from services.invocation_context import InvocationContext
from services.plan_execution_service import PlanExecutionService
from state.orchestration_state import OrchestrationState
from websocket.event_processor import EventProcessor


class _FakeDbContext:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def add(self, _item):
        return None

    async def commit(self):
        return None


class _FakeAgentService:
    def __init__(self):
        self._next_id = 100
        self.started = []
        self.completed = []
        self.failed = []

    async def start_invocation(self, **kwargs):
        self._next_id += 1
        inv_id = self._next_id
        self.started.append((inv_id, kwargs))
        return SimpleNamespace(id=inv_id, agent_name=kwargs["agent_name"]), f"sess::{inv_id}"

    async def complete_invocation(self, invocation_id, output, *_tokens):
        self.completed.append((invocation_id, output))

    async def fail_invocation(self, invocation_id, error_msg, *_tokens):
        self.failed.append((invocation_id, error_msg))

    async def add_token_usage(self, *_args):
        return None

    async def record_event(self, *_args):
        return None


class _FakeEmitter:
    def __init__(self):
        self.events = []

    async def status(self, stage, **kwargs):
        self.events.append(("status", stage, kwargs))

    async def debug_meta(self, *_args):
        return None

    async def agent_progress(self, **kwargs):
        self.events.append(("progress", kwargs))

    async def bot_message(self, text, **kwargs):
        self.events.append(("bot_message", text, kwargs))

    async def token_usage(self, **kwargs):
        self.events.append(("token_usage", kwargs))


class _FakeAdapter:
    def __init__(self, handler):
        self._handler = handler
        self.calls = []

    async def stream_message(self, **kwargs):
        self.calls.append(kwargs)
        async for item in self._handler(kwargs):
            yield item


class _FakeAgent:
    def __init__(self, name, handler):
        self.name = name
        self._adapter = _FakeAdapter(handler)

    def _build_adk_event(self, parsed, ctx):
        parts = [genai_types.Part(text=parsed.text)] if parsed.text else []
        return Event(
            author=self.name,
            content=genai_types.Content(role="model", parts=parts),
            invocation_id=ctx.invocation_id,
            custom_metadata={
                "a2a:task_id": parsed.task_id,
                "a2a:context_id": parsed.context_id,
                "a2a:response": parsed.response_dump,
                **(parsed.metadata or {}),
            },
            partial=False,
        )


def _parsed_event(text, state="completed", task_id="t1", context_id="c1"):
    return SimpleNamespace(
        text=text,
        task_id=task_id,
        context_id=context_id,
        request_dump=None,
        response_dump={"status": {"state": state, "message": {"parts": [{"text": text}]}}},
        metadata={},
    )


class PlanExecutionServiceTests(unittest.IsolatedAsyncioTestCase):
    def _make_processor(self, agent_service):
        return EventProcessor(
            emitter=_FakeEmitter(),
            agent_service=agent_service,
            artifact_service=None,
            file_service=None,
            session_manager=None,
            state_manager=None,
        )

    async def test_independent_nodes_execute_in_parallel_before_dependent_node(self):
        agent_service = _FakeAgentService()
        processor = self._make_processor(agent_service)
        executor = PlanExecutionService(
            lambda: _FakeDbContext(),
            agent_service,
            max_parallel_nodes=2,
            max_retries=0,
        )

        both_running = asyncio.Event()
        release = asyncio.Event()
        active = 0

        async def parallel_handler(kwargs):
            nonlocal active
            active += 1
            if active == 2:
                both_running.set()
            await asyncio.wait_for(release.wait(), timeout=1.0)
            yield _parsed_event(f"out:{kwargs['message']}")

        async def merge_handler(kwargs):
            yield _parsed_event(f"merged:{kwargs['message']}")

        agents = [
            _FakeAgent("AgentA", parallel_handler),
            _FakeAgent("AgentB", parallel_handler),
            _FakeAgent("AgentC", merge_handler),
        ]
        plan = {
            "plan_id": "plan-parallel",
            "status": "running",
            "tool_context": {"user_request": "secret pan 4111", "user_id": "u1"},
            "nodes": [
                {"node_id": "n1", "agent_name": "AgentA", "query": "step 1", "depends_on": [], "status": "pending"},
                {"node_id": "n2", "agent_name": "AgentB", "query": "step 2", "depends_on": [], "status": "pending"},
                {"node_id": "n3", "agent_name": "AgentC", "query": "combine", "depends_on": ["n1", "n2"], "status": "pending"},
            ],
        }
        inv_ctx = InvocationContext(root_invocation_id=1, orch_state=OrchestrationState({}))

        task = asyncio.create_task(
            executor.execute(
                plan=plan,
                root_invocation_id=1,
                workflow_id="wf-1",
                user_id="u1",
                session_id="s1",
                agents=agents,
                processor=processor,
                invocation_ctx=inv_ctx,
                tenant_id="t1",
            )
        )
        await asyncio.wait_for(both_running.wait(), timeout=1.0)
        release.set()
        outputs = await task

        self.assertEqual(plan["status"], "completed")
        self.assertEqual(outputs["n1"], {"text": "out:step 1"})
        self.assertEqual(outputs["n2"], {"text": "out:step 2"})
        self.assertIn("out:step 1", outputs["n3"]["text"])
        self.assertIn("out:step 2", outputs["n3"]["text"])
        self.assertEqual(
            agents[0]._adapter.calls[0]["request_metadata"],
            {"tool_context": {"user_request": "secret pan 4111", "user_id": "u1"}},
        )
        self.assertNotIn("4111", agents[0]._adapter.calls[0]["message"])

    async def test_transient_transport_error_is_retried(self):
        agent_service = _FakeAgentService()
        processor = self._make_processor(agent_service)
        executor = PlanExecutionService(
            lambda: _FakeDbContext(),
            agent_service,
            max_retries=1,
            retry_backoff_seconds=0.01,
        )
        attempts = 0

        async def flaky_handler(_kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise httpx.ConnectError("temporary drop")
            yield _parsed_event("recovered")

        agent = _FakeAgent("FlakyAgent", flaky_handler)
        plan = {
            "plan_id": "plan-retry",
            "status": "running",
            "nodes": [
                {"node_id": "n1", "agent_name": "FlakyAgent", "query": "check", "depends_on": [], "status": "pending"},
            ],
        }
        inv_ctx = InvocationContext(root_invocation_id=1, orch_state=OrchestrationState({}))

        outputs = await executor.execute(
            plan=plan,
            root_invocation_id=1,
            workflow_id="wf-1",
            user_id="u1",
            session_id="s1",
            agents=[agent],
            processor=processor,
            invocation_ctx=inv_ctx,
            tenant_id="t1",
        )

        self.assertEqual(attempts, 2)
        self.assertEqual(plan["status"], "completed")
        self.assertEqual(outputs["n1"], {"text": "recovered"})

    async def test_input_required_pauses_and_resumes_with_user_response(self):
        agent_service = _FakeAgentService()
        processor = self._make_processor(agent_service)
        executor = PlanExecutionService(lambda: _FakeDbContext(), agent_service, max_retries=0)
        calls = []

        async def interactive_handler(kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                yield _parsed_event("Which warehouse?", state="input-required", task_id="task-9", context_id="ctx-9")
            else:
                yield _parsed_event("reserved at WH-1", state="completed", task_id="task-9", context_id="ctx-9")

        agent = _FakeAgent("InventoryAgent", interactive_handler)
        plan = {
            "plan_id": "plan-pause",
            "status": "running",
            "nodes": [
                {"node_id": "n1", "agent_name": "InventoryAgent", "query": "reserve item", "depends_on": [], "status": "pending"},
            ],
        }
        inv_ctx = InvocationContext(root_invocation_id=1, orch_state=OrchestrationState({}))

        await executor.execute(
            plan=plan,
            root_invocation_id=1,
            workflow_id="wf-1",
            user_id="u1",
            session_id="s1",
            agents=[agent],
            processor=processor,
            invocation_ctx=inv_ctx,
            tenant_id="t1",
        )

        self.assertEqual(plan["status"], "awaiting_input")
        self.assertEqual(plan["current_node_id"], "n1")
        self.assertEqual(inv_ctx.orch_state.task["task_id"], "task-9")

        outputs = await executor.execute(
            plan=plan,
            root_invocation_id=1,
            workflow_id="wf-1",
            user_id="u1",
            session_id="s1",
            agents=[agent],
            processor=processor,
            invocation_ctx=inv_ctx,
            tenant_id="t1",
            resume_input="WH-1",
        )

        self.assertEqual(plan["status"], "completed")
        self.assertEqual(calls[1]["task_id"], "task-9")
        self.assertEqual(calls[1]["context_id"], "ctx-9")
        self.assertIn("WH-1", calls[1]["message"])
        self.assertEqual(outputs["n1"], {"text": "reserved at WH-1"})
