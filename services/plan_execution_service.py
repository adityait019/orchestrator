"""Dependency-aware DAG execution of an approved agent plan with bounded parallelism and retries."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from types import SimpleNamespace
from typing import Any

import httpx
from google.genai.types import FileData, Part

from database.models import AgentDependency
from observability import trace_span
from services.invocation_context import AgentRuntime, InvocationContext
from state.orchestration_state import OrchestrationState

logger = logging.getLogger(__name__)

_TRANSIENT_EXCEPTIONS = (
    httpx.TransportError,
    httpx.TimeoutException,
    TimeoutError,
    ConnectionError,
)


class PlanExecutionService:
    def __init__(
        self,
        db_session_factory,
        agent_service,
        *,
        max_parallel_nodes: int | None = None,
        max_retries: int | None = None,
        retry_backoff_seconds: float | None = None,
        node_timeout_seconds: float | None = None,
    ):
        self.db = db_session_factory
        self.agent_service = agent_service
        self.max_parallel_nodes = max(
            1,
            max_parallel_nodes
            if max_parallel_nodes is not None
            else int(os.getenv("MAX_PARALLEL_PLAN_NODES", "4")),
        )
        self.max_retries = max(
            0,
            max_retries
            if max_retries is not None
            else int(os.getenv("PLAN_NODE_MAX_RETRIES", "1")),
        )
        self.retry_backoff_seconds = (
            retry_backoff_seconds
            if retry_backoff_seconds is not None
            else float(os.getenv("PLAN_NODE_RETRY_BACKOFF_SECONDS", "0.5"))
        )
        env_timeout = os.getenv("PLAN_NODE_TIMEOUT_SECONDS", "").strip()
        self.node_timeout_seconds = (
            node_timeout_seconds
            if node_timeout_seconds is not None
            else (float(env_timeout) if env_timeout else None)
        )

    async def _record_dependency(self, parent_id: int, child_id: int) -> None:
        async with self.db() as db:
            db.add(
                AgentDependency(
                    parent_invocation_id=parent_id,
                    child_invocation_id=child_id,
                    dependency_type="plan_output",
                )
            )
            await db.commit()

    @staticmethod
    def _upstream_text(node: dict[str, Any], outputs: dict[str, Any]) -> str:
        upstream = {dep: outputs.get(dep) for dep in node.get("depends_on", [])}
        sections = [node["query"]]
        if upstream:
            serialized = json.dumps(upstream, default=str)
            sections.append("Upstream outputs (use these as input):\n" + serialized)
        return "\n\n".join(sections)

    @staticmethod
    def _file_parts(urls: list[str]) -> list[Part]:
        return [
            Part(file_data=FileData(file_uri=url, mime_type="application/octet-stream"))
            for url in urls
        ]

    @staticmethod
    def _failure_message(output: Any) -> str:
        """Keep plan failure messages concise and user-actionable."""
        if isinstance(output, dict):
            if output.get("error"):
                return str(output["error"])
            if output.get("message"):
                return str(output["message"])
            text = output.get("text")
            if isinstance(text, str) and text.strip():
                return text.strip()[-1000:]
        return str(output or "Plan node failed")[-1000:]

    async def _stream_node_with_retry(
        self,
        *,
        agent: Any,
        stream_kwargs: dict[str, Any],
        adapter_context: Any,
        processor: Any,
        event_context: dict[str, Any],
        runtime: AgentRuntime,
    ) -> None:
        """Stream A2A events with transient transport retries before any output is committed."""
        attempt = 0
        while True:
            try:
                async def _consume() -> None:
                    async for parsed in agent._adapter.stream_message(**stream_kwargs):
                        await processor.process(
                            agent._build_adk_event(parsed, adapter_context),
                            event_context,
                        )

                if self.node_timeout_seconds and self.node_timeout_seconds > 0:
                    await asyncio.wait_for(_consume(), timeout=self.node_timeout_seconds)
                else:
                    await _consume()
                return
            except _TRANSIENT_EXCEPTIONS as exc:
                has_emitted_output = bool(runtime.buffer or runtime.output_payload)
                if attempt >= self.max_retries or has_emitted_output:
                    raise
                attempt += 1
                delay = self.retry_backoff_seconds * (2 ** (attempt - 1))
                logger.warning(
                    "Transient error on agent %s (attempt %d/%d): %s; retrying in %.2fs",
                    runtime.agent_name,
                    attempt,
                    self.max_retries,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)

    async def _execute_single_node(
        self,
        *,
        node: dict[str, Any],
        plan: dict[str, Any],
        outputs: dict[str, Any],
        parent_by_node: dict[str, int],
        fallback_parent_id: int,
        workflow_id: str,
        user_id: str,
        session_id: str,
        agent: Any,
        processor: Any,
        invocation_ctx: Any,
        tenant_id: str | None,
        resume_input: str | None,
        resume_node_id: str | None,
        initial_task: dict[str, Any],
    ) -> tuple[str, Any, int, dict[str, Any] | None]:
        """Execute a single plan node with an isolated node-scoped InvocationContext."""
        query = self._upstream_text(node, outputs)
        if resume_input is not None and node["node_id"] == resume_node_id:
            query = f"{query}\n\nUser response to the requested input:\n{resume_input}"
        input_urls = plan.get("uploaded_file_urls", []) if node.get("use_uploaded_files") else []

        deps = node.get("depends_on", [])
        if resume_input is not None and node["node_id"] == resume_node_id and node.get("invocation_id"):
            parent_invocation_id = int(node["invocation_id"])
        elif deps and deps[-1] in parent_by_node:
            parent_invocation_id = parent_by_node[deps[-1]]
        else:
            parent_invocation_id = fallback_parent_id

        invocation, _ = await self.agent_service.start_invocation(
            workflow_id=workflow_id,
            user_id=user_id,
            session_id=session_id,
            agent_name=node["agent_name"],
            prompt=query,
            args={
                "plan_id": plan["plan_id"],
                "task_node_id": node["node_id"],
                "trace_id": invocation_ctx.trace_id,
                "turn_id": invocation_ctx.turn_id,
                "parent_span_id": invocation_ctx.active_span_id,
            },
            plan_id=plan["plan_id"],
            task_node_id=node["node_id"],
            parent_invocation_id=parent_invocation_id,
            input_artifacts=[{"url": url} for url in input_urls],
        )
        for dependency in deps:
            if dependency in parent_by_node:
                await self._record_dependency(parent_by_node[dependency], invocation.id)

        runtime = AgentRuntime(invocation_id=invocation.id, agent_name=node["agent_name"])
        invocation_ctx.runtimes[invocation.id] = runtime

        node_orch_state = OrchestrationState(
            {
                "current_step": node["node_id"],
                "active_agent": node["agent_name"],
                "task": dict(initial_task)
                if resume_input is not None and node["node_id"] == resume_node_id
                else None,
            }
        )
        node_inv_ctx = InvocationContext(
            runtimes=invocation_ctx.runtimes,
            active_invocation_id=invocation.id,
            root_invocation_id=invocation_ctx.root_invocation_id,
            orch_state=node_orch_state,
            plan_id=plan["plan_id"],
            task_node_id=node["node_id"],
            state_manager=invocation_ctx.state_manager,
            trace_id=invocation_ctx.trace_id,
            turn_id=invocation_ctx.turn_id,
            active_span_id=invocation_ctx.active_span_id,
        )

        node["status"] = "running"
        adapter_context = SimpleNamespace(invocation_id=str(invocation.id), branch=None)
        event_context = {
            "workflow_id": workflow_id,
            "user_id": user_id,
            "session_id": session_id,
            "prompt": query,
            "tenant_id": tenant_id,
            "invocation_ctx": node_inv_ctx,
            "runtime_invocation_id": invocation.id,
            "trace_id": invocation_ctx.trace_id,
            "turn_id": invocation_ctx.turn_id,
        }
        await processor.emitter.status("plan_node_started", agent=node["agent_name"], node_id=node["node_id"])

        stream_kwargs: dict[str, Any] = {
            "message": query,
            "extra_genai_parts": self._file_parts(input_urls),
        }
        tool_context = plan.get("tool_context")
        if isinstance(tool_context, dict) and tool_context:
            stream_kwargs["request_metadata"] = {"tool_context": tool_context}
        if (
            resume_input is not None
            and node["node_id"] == resume_node_id
            and initial_task.get("owner") == node["agent_name"]
        ):
            if initial_task.get("task_id"):
                stream_kwargs["task_id"] = initial_task["task_id"]
            if initial_task.get("context_id"):
                stream_kwargs["context_id"] = initial_task["context_id"]

        with trace_span(
            "a2a.agent.invoke",
            **{
                "agent.name": node["agent_name"],
                "plan.id": plan["plan_id"],
                "task.node.id": node["node_id"],
                "invocation.id": str(invocation.id),
            },
        ):
            try:
                await self._stream_node_with_retry(
                    agent=agent,
                    stream_kwargs=stream_kwargs,
                    adapter_context=adapter_context,
                    processor=processor,
                    event_context=event_context,
                    runtime=runtime,
                )
            except Exception as exc:
                error = f"A2A invocation failed: {exc}"
                await self.agent_service.fail_invocation(
                    runtime.invocation_id,
                    error,
                    runtime.input_tokens,
                    runtime.output_tokens,
                    runtime.total_tokens,
                )
                runtime.failed = True
                runtime.completed = True
                node["status"] = "failed"
                node["invocation_id"] = invocation.id
                node["output"] = {"status": "failed", "error": error}
                logger.exception("Plan node %s failed during A2A streaming", node["node_id"])
                return "failed", node["output"], invocation.id, None

        node_task = node_orch_state.task or {}
        if node_task.get("interaction") == "request_input" and not runtime.completed:
            node["status"] = "awaiting_input"
            node["invocation_id"] = invocation.id
            node["output"] = runtime.output_payload or runtime.buffer
            return "awaiting_input", node["output"], invocation.id, node_task

        if runtime.failed:
            node["status"] = "failed"
            node["invocation_id"] = invocation.id
            node["output"] = runtime.output_payload or runtime.buffer
            return "failed", node["output"], invocation.id, None

        if not runtime.completed:
            await self.agent_service.complete_invocation(
                runtime.invocation_id,
                runtime.output_payload or runtime.buffer,
                runtime.input_tokens,
                runtime.output_tokens,
                runtime.total_tokens,
            )
            runtime.completed = True

        result = runtime.output_payload or runtime.buffer
        node["invocation_id"] = invocation.id
        node["output"] = result
        node["status"] = "completed"
        return "completed", result, invocation.id, None

    async def execute(
        self,
        *,
        plan: dict[str, Any],
        root_invocation_id: int,
        workflow_id: str,
        user_id: str,
        session_id: str,
        agents: list[Any],
        processor: Any,
        invocation_ctx: Any,
        tenant_id: str | None,
        resume_input: str | None = None,
    ) -> dict[str, Any]:
        agent_map = {agent.name: agent for agent in agents}
        nodes: list[dict[str, Any]] = plan.get("nodes", [])
        outputs: dict[str, Any] = {
            n["node_id"]: n.get("output")
            for n in nodes
            if n.get("status") == "completed" and "output" in n
        }
        parent_by_node: dict[str, int] = {
            n["node_id"]: int(n["invocation_id"])
            for n in nodes
            if n.get("status") == "completed" and n.get("invocation_id")
        }
        previous_invocation_id = root_invocation_id
        for n in nodes:
            if n.get("status") == "completed" and n.get("invocation_id"):
                previous_invocation_id = int(n["invocation_id"])

        resume_node_id = plan.get("current_node_id")
        if resume_input is not None and not resume_node_id:
            resume_node_id = next(
                (n["node_id"] for n in nodes if n.get("status") == "awaiting_input"),
                None,
            )
        if resume_input is not None and not resume_node_id:
            raise RuntimeError("Plan is awaiting input but has no resumable node")

        initial_task = dict(getattr(invocation_ctx.orch_state, "task", None) or {})
        pending_resume = resume_input is not None
        sem = asyncio.Semaphore(self.max_parallel_nodes)

        while True:
            for n in nodes:
                if n.get("status") in {"failed", "cancelled"}:
                    plan["status"] = "failed"
                    plan["error"] = n.get("output") or f"Plan node {n['node_id']} is {n['status']}"
                    return outputs

            completed_ids = {n["node_id"] for n in nodes if n.get("status") == "completed"}
            if len(completed_ids) == len(nodes):
                break

            if pending_resume:
                ready_nodes = [n for n in nodes if n["node_id"] == resume_node_id]
                if not ready_nodes:
                    raise RuntimeError(f"Resumable node {resume_node_id} not found in plan")
            else:
                ready_nodes = [
                    n
                    for n in nodes
                    if n.get("status") == "pending"
                    and all(dep in completed_ids for dep in n.get("depends_on", []))
                ]

            if not ready_nodes:
                plan["status"] = "failed"
                plan["error"] = "Plan execution stalled: unresolved node dependencies."
                return outputs

            for node in ready_nodes:
                if node["agent_name"] not in agent_map:
                    raise RuntimeError(f"Planned agent is no longer available: {node['agent_name']}")

            async def _run_guarded(
                node: dict[str, Any],
                fallback_parent_id=previous_invocation_id,
                node_resume_input=resume_input if pending_resume else None,
                node_resume_id=resume_node_id if pending_resume else None,
            ):
                async with sem:
                    return node, await self._execute_single_node(
                        node=node,
                        plan=plan,
                        outputs=dict(outputs),
                        parent_by_node=dict(parent_by_node),
                        fallback_parent_id=fallback_parent_id,
                        workflow_id=workflow_id,
                        user_id=user_id,
                        session_id=session_id,
                        agent=agent_map[node["agent_name"]],
                        processor=processor,
                        invocation_ctx=invocation_ctx,
                        tenant_id=tenant_id,
                        resume_input=node_resume_input,
                        resume_node_id=node_resume_id,
                        initial_task=initial_task,
                    )

            wave_results = await asyncio.gather(*[_run_guarded(node) for node in ready_nodes])
            pending_resume = False

            awaiting_node: tuple[dict[str, Any], dict[str, Any]] | None = None
            failed_node: tuple[dict[str, Any], Any] | None = None

            for node, (status, result, inv_id, node_task) in wave_results:
                invocation_ctx.active_invocation_id = inv_id
                if status == "completed":
                    outputs[node["node_id"]] = result
                    parent_by_node[node["node_id"]] = inv_id
                    previous_invocation_id = inv_id
                    invocation_ctx.orch_state.current_step = node["node_id"]
                    invocation_ctx.orch_state.active_agent = node["agent_name"]
                    invocation_ctx.orch_state.last_output = result
                elif status == "awaiting_input" and awaiting_node is None:
                    awaiting_node = (node, node_task or {})
                elif status == "failed" and failed_node is None:
                    failed_node = (node, result)

            if awaiting_node is not None:
                node, node_task = awaiting_node
                invocation_ctx.orch_state.task = node_task
                invocation_ctx.orch_state.active_agent = node["agent_name"]
                invocation_ctx.orch_state.current_step = node["node_id"]
                plan["status"] = "awaiting_input"
                plan["current_node_id"] = node["node_id"]
                return outputs

            if failed_node is not None:
                node, err_output = failed_node
                plan["status"] = "failed"
                plan["error"] = self._failure_message(err_output)
                logger.warning(
                    "Plan %s stopped after failed node %s (%s)",
                    plan.get("plan_id"),
                    node["node_id"],
                    node["agent_name"],
                )
                return outputs

        invocation_ctx.orch_state.task = None
        plan["status"] = "completed"
        plan.pop("current_node_id", None)
        return outputs
