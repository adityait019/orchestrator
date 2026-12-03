import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from google.adk.events.event import Event
from google.genai import types as genai_types

from auth.deps import get_current_user, verify_admin_token
from services import agent_runtime, agent_sync_service
from services.file_service import FileService
from services.invocation_context import AgentRuntime, InvocationContext
from state.orchestration_state import OrchestrationState
from websocket.event_processor import EventProcessor


class _FakeEmitter:
    def __init__(self):
        self.messages = []
        self.tokens = []

    async def debug_meta(self, *_args):
        return None

    async def agent_progress(self, **_kwargs):
        return None

    async def bot_message(self, text, **kwargs):
        self.messages.append((text, kwargs))

    async def token_usage(self, **kwargs):
        self.tokens.append(kwargs)


class _FakeAgentService:
    def __init__(self):
        self.token_calls = []

    async def add_token_usage(self, invocation_id, inp, out, tot):
        self.token_calls.append((invocation_id, inp, out, tot))

    async def complete_invocation(self, *_args):
        return None

    async def record_event(self, *_args):
        return None


class SecurityAndRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_bff_headers_without_matching_secret_are_rejected(self):
        with patch.dict(
            os.environ,
            {"DEV_AUTH_ENABLED": "false", "BFF_SHARED_SECRET": "real-secret"},
            clear=False,
        ):
            with self.assertRaises(HTTPException) as ctx:
                await get_current_user(
                    creds=None,
                    x_middleware="bff",
                    x_forwarded_user="spoofed",
                    x_forwarded_tenant="tenant-x",
                    x_bff_secret="wrong-secret",
                    x_dev_user_id=None,
                    x_dev_tenant_id=None,
                    x_dev_roles=None,
                )
        self.assertEqual(ctx.exception.status_code, 401)

    async def test_bff_headers_with_matching_secret_succeed(self):
        with patch.dict(
            os.environ,
            {"DEV_AUTH_ENABLED": "false", "BFF_SHARED_SECRET": "real-secret"},
            clear=False,
        ):
            user = await get_current_user(
                creds=None,
                x_middleware="bff",
                x_forwarded_user="u1",
                x_forwarded_tenant="t1",
                x_bff_secret="real-secret",
                x_dev_user_id=None,
                x_dev_tenant_id=None,
                x_dev_roles=None,
            )
        self.assertEqual(user["user_id"], "u1")
        self.assertEqual(user["tenant_id"], "t1")

    async def test_verify_admin_token_rejects_mismatch(self):
        with patch.dict(os.environ, {"SECRET_KEY": "expected-secret"}, clear=False):
            await verify_admin_token("expected-secret")
            with self.assertRaises(HTTPException) as ctx:
                await verify_admin_token("bad-secret")
        self.assertEqual(ctx.exception.status_code, 403)

    def test_agent_sync_uses_shared_runtime_lock(self):
        self.assertIs(agent_sync_service.agent_lock, agent_runtime.agent_runtime_lock)

    def test_file_service_signed_url_round_trip(self):
        fs = FileService(signing_secret="shared-secret", base_url="http://localhost:8000", ttl=60)
        url = fs.make_signed_url("t1", "u1", "s1", "f1", "report final.pdf")
        query = url.split("?", 1)[1]
        params = dict(item.split("=", 1) for item in query.split("&"))
        self.assertTrue(
            fs.verify_sig("t1", "u1", "s1", "f1", "report final.pdf", int(params["exp"]), params["sig"])
        )
        self.assertFalse(
            fs.verify_sig("t1", "u2", "s1", "f1", "report final.pdf", int(params["exp"]), params["sig"])
        )


class EventProcessorTests(unittest.IsolatedAsyncioTestCase):
    async def test_suppresses_echo_and_deduplicates_token_usage(self):
        emitter = _FakeEmitter()
        agent_service = _FakeAgentService()
        processor = EventProcessor(emitter, agent_service, None, None, None, None)

        runtime = AgentRuntime(invocation_id=7, agent_name="OrderAgent")
        inv_ctx = InvocationContext(
            runtimes={7: runtime},
            active_invocation_id=7,
            orch_state=OrchestrationState({}),
        )
        ctx = {
            "prompt": "Create order",
            "invocation_ctx": inv_ctx,
            "runtime_invocation_id": 7,
            "user_id": "u1",
            "session_id": "s1",
            "workflow_id": "s1",
        }

        echo_event = Event(
            author="OrderAgent",
            content=genai_types.Content(role="model", parts=[genai_types.Part(text="Create order")]),
            invocation_id="7",
            custom_metadata={
                "a2a:task_id": "t1",
                "a2a:response": {
                    "status": {"state": "working", "message": {"parts": [{"text": "Create order"}]}},
                    "metadata": {"token_usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}},
                },
            },
            partial=False,
        )
        await processor.process(echo_event, ctx)

        duplicate_tokens_event = Event(
            author="OrderAgent",
            content=genai_types.Content(role="model", parts=[genai_types.Part(text="Done")]),
            invocation_id="7",
            custom_metadata={
                "a2a:task_id": "t1",
                "a2a:response": {
                    "status": {"state": "completed", "message": {"parts": [{"text": "Done"}]}},
                    "metadata": {"token_usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}},
                },
            },
            partial=False,
        )
        await processor.process(duplicate_tokens_event, ctx)

        self.assertEqual([m[0] for m in emitter.messages], ["Done"])
        self.assertEqual(len(agent_service.token_calls), 1)
        self.assertEqual(runtime.total_tokens, 15)
