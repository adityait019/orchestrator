#websocket/websocket_handler.py
import asyncio
import json
import logging
import os

from fastapi import HTTPException, WebSocketDisconnect
from google.genai.types import Content, FunctionResponse, Part

from agents.agent import root_agent
from auth.deps import get_current_user_from_token
from observability import trace_span
from services.chat_history_service import chat_history_service
from services.concurrency import session_execution_coordinator
from services.context_broker import ContextBroker
from services.invocation_context import AgentRuntime, InvocationContext
from services.plan_execution_service import PlanExecutionService
from services.planning_service import PlanningService
from services.trace_context import TraceContext
from websocket.event_processor import EventProcessor
from websocket.ws_emitter import WSEmitter

logger = logging.getLogger(__name__)

AUTH_TIMEOUT_SECONDS = 10

BREAK_WORDS = {
    "thanks",
    "thank you",
    "ok",
    "okay",
    "cool",
    "great",
    "fine",
    "bye"
}
INPUT_REQUIRED_STATES = {
    "input-required",
    "input_required",
    "inputrequired",
}


def _extract_input_payload(value) -> tuple[str, list[str]]:
    """Extract actionable question and optional suggested choices from A2A input payloads."""
    payload = value
    if isinstance(value, str):
        try:
            payload = json.loads(value)
        except (TypeError, ValueError):
            return value, []
    if isinstance(payload, dict):
        questions = payload.get("questions")
        options = payload.get("options") or payload.get("suggestions") or []
        opts = [str(o) for o in options if str(o).strip()] if isinstance(options, list) else []
        if isinstance(questions, list) and questions:
            q_text = "\n".join(f"- {q}" for q in questions) if len(questions) > 1 else str(questions[0])
            return q_text, opts
        q_text = str(payload.get("message") or payload.get("question") or payload.get("content") or value)
        return q_text, opts
    return str(value or "Please provide the requested input."), []


def _format_input_question(value) -> str:
    """Return the actionable question from an agent's input payload."""
    question, _ = _extract_input_payload(value)
    return question


def _resolve_adk_hitl_reply(pending: dict, user_reply: str) -> tuple[bool, dict]:
    """Convert a natural user reply into ADK ToolConfirmation (confirmed, payload)."""
    text = (user_reply or "").strip()
    lowered = text.lower().rstrip(".!")
    options = list(pending.get("options") or [])
    selected = None
    if text.isdigit() and options:
        idx = int(text) - 1
        if 0 <= idx < len(options):
            selected = str(options[idx])
    elif options:
        for opt in options:
            if str(opt).strip().lower() == lowered:
                selected = str(opt)
                break

    approve_words = {"yes", "y", "approve", "approved", "proceed", "go ahead", "confirm", "ok", "okay", "sure"}
    reject_words = {"no", "n", "reject", "cancel", "stop", "abort", "never mind", "nevermind"}

    if selected is not None:
        sel_lower = selected.lower()
        if any(w in sel_lower for w in ("cancel", "reject", "no", "abort")):
            return False, {"user_reply": text, "selected_option": selected}
        if any(w in sel_lower for w in ("confirm", "yes", "proceed", "approve")):
            return True, {"user_reply": text, "selected_option": selected}
        return False, {"user_reply": selected, "selected_option": selected}

    if lowered in approve_words:
        return True, {"user_reply": text}
    if lowered in reject_words:
        return False, {"user_reply": text}
    return False, {"user_reply": text}


def _log_message_shape(value) -> str:
    """Return non-sensitive diagnostics without logging message contents."""
    text = str(value)
    return f"<message length={len(text)}>"


def _parse_ws_message(raw: str) -> tuple[str | None, str]:
    """Extract (message_type, prompt) from a WebSocket text frame or plain text fallback."""
    try:
        obj = json.loads(raw)
        message_type = obj.get("type")
        prompt = (
            obj.get("prompt")
            or obj.get("content")
            or (obj.get("response") if message_type == "user_response" else "")
            or ""
        ).strip()
        return message_type, prompt
    except (json.JSONDecodeError, AttributeError, TypeError, ValueError):
        return None, raw.strip()


class WebSocketHandler:

    def __init__(self, runner, session_manager, workflow_service, agent_service, artifact_service, file_service, state_manager, memory_service=None):
        self.runner = runner
        self.session_manager = session_manager
        self.workflow = workflow_service
        self.agent_service = agent_service
        self.artifact_service = artifact_service
        self.file_service = file_service
        self.state_manager = state_manager
        self.memory_service = memory_service or getattr(runner, "memory_service", None)
        self.planner = PlanningService()
        self.context_broker = ContextBroker()
        self.plan_executor: PlanExecutionService | None = (
            PlanExecutionService(agent_service.db, agent_service)
            if agent_service is not None
            else None
        )

    async def _run_runner_turn(self, *, user_id, session_id, user_msg, processor, context, invocation_id=None):
        """Serialize ADK mutations for a conversation while allowing other sessions."""
        async with session_execution_coordinator.turn(user_id, session_id):
            with trace_span("nexus.turn", **{
                "conversation.id": session_id,
                "user.id": user_id,
                "orchestrator.workflow_id": context.get("workflow_id"),
            }):
                run_kwargs = {
                    "user_id": user_id,
                    "session_id": session_id,
                    "new_message": user_msg,
                }
                if invocation_id:
                    run_kwargs["invocation_id"] = invocation_id
                async for event in self.runner.run_async(**run_kwargs):
                    try:
                        await processor.process(event, context)
                        logger.info("Processed event: %s", event)
                    except Exception:
                        logger.exception("[STREAM ERROR]")
                    finally:
                        await asyncio.sleep(0)

    async def _execute_plan_turn(self, *, user_id, session_id, **kwargs):
        """Plan execution mutates the same conversation state as ADK turns."""
        if self.plan_executor is None:
            raise RuntimeError("Plan execution is unavailable because agent services are not configured")
        async with session_execution_coordinator.turn(user_id, session_id):
            with trace_span("orchestrator.plan.execute",
                            **{"conversation.id": session_id, "user.id": user_id,
                               "plan.id": kwargs.get("plan", {}).get("plan_id")}):
                return await self.plan_executor.execute(
                    user_id=user_id,
                    session_id=session_id,
                    **kwargs,
                )

    async def _sync_session_memory(self, user_id: str, session_id: str) -> None:
        """Persist ADK session events into long-term memory when configured."""
        if not self.memory_service or not self.session_manager:
            return
        try:
            session = await self.session_manager.get_session(user_id, session_id)
            if session is not None:
                await self.memory_service.add_session_to_memory(session)
        except Exception:
            logger.exception("[MEMORY SYNC FAILED]")

    async def _search_scoped_memories(self, user_id: str, query: str) -> list[str]:
        """Retrieve user-scoped memory snippets for bounded planner context."""
        if not self.memory_service or not query:
            return []
        try:
            app_name = getattr(self.session_manager, "app_name", "my_agent_app")
            res = await self.memory_service.search_memory(
                app_name=app_name,
                user_id=user_id,
                query=query,
            )
            snippets: list[str] = []
            for entry in getattr(res, "memories", []) or []:
                content = getattr(entry, "content", None)
                parts = getattr(content, "parts", None) or []
                text = " ".join(p.text for p in parts if getattr(p, "text", None)).strip()
                if text:
                    author = getattr(entry, "author", "") or "memory"
                    snippets.append(f"{author}: {text}")
            return snippets
        except Exception:
            logger.exception("[MEMORY SEARCH FAILED]")
            return []

    async def _persist_chat_pair(
        self,
        *,
        user_id: str,
        tenant_id: str | None,
        session_id: str,
        user_text: str,
        ai_text: str,
        agent_name: str = "Nexus",
    ) -> None:
        """Persist a turn to both ADK session history and chat_history_service."""
        try:
            if self.session_manager is not None:
                await self.session_manager.append_conversation_message(
                    user_id, session_id, role="user", text=user_text
                )
                await self.session_manager.append_conversation_message(
                    user_id, session_id, role="model", text=ai_text
                )
                await self._sync_session_memory(user_id, session_id)
        except Exception:
            logger.exception("[ADK CHAT HISTORY SAVE FAILED]")
        try:
            if user_text:
                await chat_history_service.append_message(
                    session_manager=self.session_manager,
                    user_id=user_id,
                    tenant_id=tenant_id,
                    session_id=session_id,
                    message={"type": "user", "content": user_text},
                )
            if ai_text:
                await chat_history_service.append_message(
                    session_manager=self.session_manager,
                    user_id=user_id,
                    tenant_id=tenant_id,
                    session_id=session_id,
                    message={"type": "ai", "content": ai_text, "agent_name": agent_name},
                )
        except Exception:
            logger.exception("[CHAT HISTORY DB SAVE FAILED]")

    async def _save_plan_conversation(self, *, user_id, session_id, prompt, plan, result, tenant_id=None, summary_text=None):
        """Make direct A2A plan turns visible to both ADK memory and chat history APIs."""
        if summary_text:
            text = summary_text
        elif plan.get("status") == "completed":
            text = "Plan completed.\n" + json.dumps(result or {}, default=str)
        elif plan.get("status") == "awaiting_approval":
            text = "Proposed plan: " + str(plan.get("summary") or "")
        elif plan.get("status") == "cancelled":
            text = "Cancelled the proposed plan."
        else:
            node_id = plan.get("current_node_id")
            node = next((n for n in plan.get("nodes", []) if n.get("node_id") == node_id), {})
            text = str(node.get("output") or "The plan is waiting for additional input.")
        await self._persist_chat_pair(
            user_id=user_id,
            tenant_id=tenant_id,
            session_id=session_id,
            user_text=prompt,
            ai_text=text,
            agent_name="Nexus",
        )

    async def _finalize_plan_turn(
        self,
        *,
        user_id: str,
        session_id: str,
        prompt: str,
        pending_plan: dict,
        orch_state,
        invocation_ctx: InvocationContext,
        emitter: WSEmitter,
        result: dict,
        agents: list,
        tenant_id: str | None = None,
    ) -> dict:
        """Emit plan outcome events, optionally propose recovery replan, and persist state."""
        total_tokens = sum(r.total_tokens or 0 for r in invocation_ctx.runtimes.values())
        status = pending_plan.get("status")
        if status == "awaiting_input":
            node_id = pending_plan.get("current_node_id")
            node = next((n for n in pending_plan.get("nodes", []) if n.get("node_id") == node_id), {})
            task_question = (orch_state.task or {}).get("question")
            q_text, q_opts = _extract_input_payload(task_question or node.get("output"))
            await emitter.waiting_for_input(
                q_text,
                node_id=node_id,
                agent=node.get("agent_name"),
                task_id=(orch_state.task or {}).get("task_id"),
                options=q_opts or None,
                hitl_mode="input_required",
            )
        elif status == "failed":
            error = pending_plan.get("error") or "Plan execution failed."
            failed_node = next((n for n in pending_plan.get("nodes", []) if n.get("status") == "failed"), {})
            recovery_plan = None
            if failed_node:
                recovery_plan = await self.planner.replan(
                    original_plan=pending_plan,
                    failed_node=failed_node,
                    error=str(error),
                    agents=agents,
                    context=self.context_broker.build_planner_context(
                        orchestration_state=orch_state,
                        prompt=prompt,
                    ),
                )
            if recovery_plan:
                steps = "\n".join(
                    f"{index}. {node['agent_name']}: {node['query']}"
                    for index, node in enumerate(recovery_plan["nodes"], start=1)
                )
                await emitter.bot_message(
                    f"⚠️ Previous step failed: {error}\n\nProposed recovery plan: {recovery_plan['summary']}\n\n{steps}\n\nProceed? (yes/no)",
                    agent="Nexus",
                )
                pending_plan = recovery_plan
            else:
                await emitter.bot_message(f"❌ Plan failed: {error}", agent="Nexus")
                await emitter.plan_failed(
                    error,
                    pending_plan.get("nodes"),
                    total_tokens,
                )
        else:
            answer = await self.planner.synthesize_response(
                user_request=prompt,
                plan=pending_plan,
                outputs=result or {},
            )
            await emitter.bot_message(answer, agent="Nexus")
            await emitter.plan_completed(
                result,
                pending_plan.get("nodes"),
                total_tokens,
            )
            await self._save_plan_conversation(
                user_id=user_id, session_id=session_id,
                prompt=prompt, plan=pending_plan, result=result,
                tenant_id=tenant_id, summary_text=answer,
            )
            return pending_plan
        await self._save_plan_conversation(
            user_id=user_id, session_id=session_id,
            prompt=prompt, plan=pending_plan, result=result,
            tenant_id=tenant_id,
        )
        return pending_plan

    async def handle(self, websocket, session_id: str):

        await websocket.accept()
        emitter = WSEmitter(websocket)
        await emitter.connection_established(session_id)

        # =========================
        # AUTH
        # =========================
        try:
            frame = await asyncio.wait_for(websocket.receive_json(), timeout=AUTH_TIMEOUT_SECONDS)
        except (TimeoutError, WebSocketDisconnect, ValueError, RuntimeError):
            await emitter._safe_send({"type": "auth_failed"})
            await websocket.close(code=4401)
            return
        
        if frame.get("type") != "auth":
            await websocket.close(code=4401)
            return

        token = str(frame.get("access_token") or "").strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()

        dev_auth = os.getenv("DEV_AUTH_ENABLED", "false").strip().lower() == "true"
        if dev_auth and not token and frame.get("user_id"):
            user_id = frame.get("user_id")
            tenant_id = frame.get("tenant_id") or "dev-tenant"
            roles = frame.get("roles", ["user"])
        else:
            try:
                identity = await get_current_user_from_token(token)
            except HTTPException:
                await emitter._safe_send({"type": "auth_failed"})
                await websocket.close(code=4401)
                return

            user_id = identity["user_id"]
            tenant_id = identity["tenant_id"]
            roles = identity.get("roles", [])

        await emitter._safe_send({"type": "auth_ok", "user_id": user_id, "tenant_id": tenant_id})
        logger.info(
            "WS authenticated: user=%s tenant=%s roles=%s session=%s",
            user_id, tenant_id, roles, session_id,
        )
        await self.session_manager.ensure_session(user_id, session_id)
        self.session_manager.mark_connected(user_id, session_id)
        logger.info("WS connected successfully")
        processor = EventProcessor(
            emitter,
            self.agent_service,
            self.artifact_service,
            self.file_service,
            self.session_manager,
            self.state_manager,
        )
        logger.info("Event processor initialized")
        try:
            while True:

                try:
                    raw = await websocket.receive_text()
                    logger.info("Received websocket message: %s", _log_message_shape(raw))
                except WebSocketDisconnect:
                    logger.info("Client disconnected")
                    break
                except Exception:
                    logger.exception("Receive failed")
                    continue

                message_type, prompt = _parse_ws_message(raw)

                if not prompt:
                    continue

                # =========================
                # START WORKFLOW
                # =========================
                workflow = await self.workflow.start_workflow(
                    session_id=session_id,
                    user_id=user_id,
                    tenant_id=tenant_id,
                )
                if hasattr(self.workflow, "update_title_if_default"):
                    await self.workflow.update_title_if_default(session_id, prompt)

                logger.info("Workflow started: %s", workflow.session_id)
                invocation_ctx = InvocationContext()
                invocation_ctx.state_manager = self.state_manager
                trace = TraceContext()
                invocation_ctx.trace_id = trace.trace_id
                invocation_ctx.turn_id = trace.turn_id
                invocation_ctx.active_span_id = trace.child_span().get("span_id")

                orch_state = await self.state_manager.load_orchestration_state(
                    user_id=user_id,
                    session_id=session_id
                )
                active_task = orch_state.task or {}
                
                logger.info(
                    "[TASK LOADED] %s",
                    orch_state.task
                )
                is_break_message = (
                    prompt.lower().strip() in BREAK_WORDS
                )

                task_state = str(active_task.get("state") or "").lower().strip()
                task_interaction = str(active_task.get("interaction") or "").lower().strip()

                is_input_required = (
                    task_interaction == "request_input"
                    or task_state in INPUT_REQUIRED_STATES
                )

                is_continuation = (
                    bool(active_task.get("owner"))
                    and is_input_required
                    and not is_break_message
                )

                logger.info("Loaded orchestration state: %s", orch_state)
                # ✅ CRITICAL SAFETY INIT

                invocation_ctx.orch_state = orch_state



                context = {
                    "workflow_id": workflow.session_id,
                    "user_id": user_id,
                    "session_id": session_id,
                    "prompt": prompt,
                    "invocation_ctx": invocation_ctx,
                    "tenant_id": tenant_id,
                }

                context.update({
                    "continuation": is_continuation,
                    "continued_task": active_task if is_continuation else None,
                })

                pending_adk_hitl = (orch_state.memory or {}).get("pending_adk_hitl")
                if isinstance(pending_adk_hitl, dict) and pending_adk_hitl.get("call_id") and pending_adk_hitl.get("invocation_id"):
                    if message_type == "cancel" or prompt.lower().strip() in {"/cancel", "cancel", "never mind", "nevermind", "stop", "new task"}:
                        orch_state.memory.pop("pending_adk_hitl", None)
                        await self.state_manager.save_orchestration_state(user_id, session_id, orch_state)
                        await emitter.bot_message("Okay, cancelled.", agent="Nexus")
                        await emitter.done()
                        continue
                    orch_state.memory.pop("pending_adk_hitl", None)
                    await self.state_manager.save_orchestration_state(user_id, session_id, orch_state)
                    root_invocation, _ = await self.agent_service.start_invocation(
                        workflow_id=workflow.session_id,
                        user_id=user_id,
                        session_id=session_id,
                        agent_name="Nexus",
                        prompt=prompt,
                        args={"adk_hitl_resume": pending_adk_hitl.get("type"), "trace_id": invocation_ctx.trace_id},
                    )
                    runtime = AgentRuntime(invocation_id=root_invocation.id, agent_name="Nexus")
                    invocation_ctx.runtimes[root_invocation.id] = runtime
                    invocation_ctx.active_invocation_id = root_invocation.id
                    await self.session_manager.set_tool_context(
                        user_id, session_id, {"access_token": token, "user_id": user_id, "role": roles, "user_request": prompt, "tenant_id": tenant_id},
                    )
                    if pending_adk_hitl.get("type") == "adk_confirmation":
                        confirmed, tc_payload = _resolve_adk_hitl_reply(pending_adk_hitl, prompt)
                        fr = FunctionResponse(
                            id=pending_adk_hitl["call_id"],
                            name="adk_request_confirmation",
                            response={
                                "confirmed": confirmed,
                                "hint": pending_adk_hitl.get("hint", ""),
                                "payload": tc_payload,
                            },
                        )
                    else:
                        options = list(pending_adk_hitl.get("options") or [])
                        selected_choice = prompt
                        if prompt.strip().isdigit() and options:
                            idx = int(prompt.strip()) - 1
                            if 0 <= idx < len(options):
                                selected_choice = str(options[idx])
                        fr = FunctionResponse(
                            id=pending_adk_hitl["call_id"],
                            name=pending_adk_hitl.get("tool_name") or "get_user_choice",
                            response={"result": selected_choice},
                        )
                    resume_msg = Content(role="user", parts=[Part(function_response=fr)])
                    await emitter.status("turn_started")
                    try:
                        await self._run_runner_turn(
                            user_id=user_id,
                            session_id=session_id,
                            user_msg=resume_msg,
                            processor=processor,
                            context=context,
                            invocation_id=pending_adk_hitl["invocation_id"],
                        )
                    except Exception:
                        logger.exception("[ADK HITL RESUME ERROR]")
                        await emitter.bot_message("❌ Failed to resume confirmation. Please try again.")
                        await emitter.done()
                        continue
                    active_inv = invocation_ctx.runtimes.get(invocation_ctx.active_invocation_id)
                    out = (active_inv.output_payload if active_inv and active_inv.output_payload else (active_inv.buffer if active_inv else ""))
                    if active_inv and not active_inv.completed and not (orch_state.memory or {}).get("pending_adk_hitl"):
                        await self.agent_service.complete_invocation(active_inv.invocation_id, out, active_inv.input_tokens, active_inv.output_tokens, active_inv.total_tokens)
                    if out:
                        await self._persist_chat_pair(user_id=user_id, tenant_id=tenant_id, session_id=session_id, user_text=prompt, ai_text=str(out), agent_name=active_inv.agent_name if active_inv else "Nexus")
                    await self.state_manager.save_orchestration_state(user_id, session_id, orch_state)
                    await emitter.done()
                    continue

                pending_plan = orch_state.plan or {}
                if pending_plan.get("status") == "awaiting_input":
                    if message_type == "cancel" or prompt.lower().strip() in {"/cancel", "cancel", "never mind", "nevermind", "stop", "new task"}:
                        pending_plan["status"] = "cancelled"
                        orch_state.plan = pending_plan
                        orch_state.task = None
                        orch_state.active_agent = None
                        await self.state_manager.save_orchestration_state(user_id, session_id, orch_state)
                        await emitter._safe_send({"type": "plan_cancelled", "plan_id": pending_plan.get("plan_id")})
                        await emitter.bot_message("Cancelled the pending task.", agent="Nexus")
                        await emitter.done()
                        continue
                    if message_type not in (None, "user_response"):
                        await emitter._safe_send({
                            "type": "error",
                            "message": "This plan is waiting for a user_response message.",
                        })
                        await emitter.done()
                        continue
                    try:
                        agents_snapshot = list(root_agent.sub_agents)
                        invocation_ctx.root_invocation_id = int(pending_plan["root_invocation_id"])
                        result = await self._execute_plan_turn(
                            user_id=user_id,
                            session_id=session_id,
                            plan=pending_plan,
                            root_invocation_id=invocation_ctx.root_invocation_id,
                            workflow_id=workflow.session_id,
                            agents=agents_snapshot,
                            processor=processor,
                            invocation_ctx=invocation_ctx,
                            tenant_id=tenant_id,
                            resume_input=prompt,
                        )
                        pending_plan = await self._finalize_plan_turn(
                            user_id=user_id,
                            session_id=session_id,
                            prompt=prompt,
                            pending_plan=pending_plan,
                            orch_state=orch_state,
                            invocation_ctx=invocation_ctx,
                            emitter=emitter,
                            result=result,
                            agents=agents_snapshot,
                            tenant_id=tenant_id,
                        )
                    except Exception as exc:
                        logger.exception("[PLAN RESUME ERROR]")
                        pending_plan["status"] = "failed"
                        pending_plan["error"] = str(exc)
                        await emitter.bot_message("Plan execution failed. Please try again.", agent="Nexus")
                    finally:
                        orch_state.plan = pending_plan
                        await self.state_manager.save_orchestration_state(user_id, session_id, orch_state)
                        await emitter.done()
                    continue

                if pending_plan.get("status") == "awaiting_approval":
                    agents_snapshot = list(root_agent.sub_agents)
                    adk_session = await self.session_manager.get_session(user_id, session_id)
                    recent_turns = self.context_broker.extract_recent_turns(adk_session)
                    approval_decision = await self.planner.classify_approval_reply(
                        pending_plan=pending_plan,
                        user_reply=prompt,
                        agents=agents_snapshot,
                        context=self.context_broker.build_planner_context(
                            orchestration_state=orch_state,
                            prompt=prompt,
                            recent_turns=recent_turns,
                        ),
                    )
                    action = approval_decision.get("action")
                    if action == "approve":
                        try:
                            pending_plan["status"] = "running"
                            invocation_ctx.root_invocation_id = int(pending_plan["root_invocation_id"])
                            result = await self._execute_plan_turn(
                                user_id=user_id,
                                session_id=session_id,
                                plan=pending_plan,
                                root_invocation_id=invocation_ctx.root_invocation_id,
                                workflow_id=workflow.session_id,
                                agents=agents_snapshot,
                                processor=processor,
                                invocation_ctx=invocation_ctx,
                                tenant_id=tenant_id,
                            )
                            pending_plan = await self._finalize_plan_turn(
                                user_id=user_id,
                                session_id=session_id,
                                prompt=prompt,
                                pending_plan=pending_plan,
                                orch_state=orch_state,
                                invocation_ctx=invocation_ctx,
                                emitter=emitter,
                                result=result,
                                agents=agents_snapshot,
                            tenant_id=tenant_id,
                            )
                        except Exception as exc:
                            logger.exception("[PLAN EXECUTION ERROR]")
                            pending_plan["status"] = "failed"
                            pending_plan["error"] = str(exc)
                            await emitter.bot_message("Plan execution failed. Please try again.", agent="Nexus")
                        finally:
                            orch_state.plan = pending_plan
                            await self.state_manager.save_orchestration_state(user_id, session_id, orch_state)
                            await emitter.done()
                        continue

                    if action == "cancel":
                        pending_plan["status"] = "cancelled"
                        orch_state.plan = pending_plan
                        orch_state.task = None
                        await self.state_manager.save_orchestration_state(user_id, session_id, orch_state)
                        cancel_msg = "Okay, I cancelled the proposed plan."
                        await emitter.bot_message(cancel_msg, agent="Nexus")
                        await self._persist_chat_pair(
                            user_id=user_id, tenant_id=tenant_id, session_id=session_id,
                            user_text=prompt, ai_text=cancel_msg,
                        )
                        await emitter.done()
                        continue

                    if action == "modify" and approval_decision.get("plan"):
                        updated_plan = approval_decision["plan"]
                        orch_state.plan = updated_plan
                        await self.state_manager.save_orchestration_state(user_id, session_id, orch_state)
                        steps = "\n".join(
                            f"{index}. {node['agent_name']}: {node['query']}"
                            for index, node in enumerate(updated_plan["nodes"], start=1)
                        )
                        msg = f"Updated plan: {updated_plan['summary']}\n\n{steps}\n\nProceed? (yes/no)"
                        await emitter.bot_message(msg, agent="Nexus")
                        await self._persist_chat_pair(
                            user_id=user_id, tenant_id=tenant_id, session_id=session_id,
                            user_text=prompt, ai_text=msg,
                        )
                        await emitter.done()
                        continue

                    if action == "question" and approval_decision.get("answer"):
                        q_answer = f"{approval_decision['answer']}\n\n(Your proposed plan is still waiting — reply 'yes' to proceed, 'no' to cancel, or tell me how to adjust it.)"
                        await emitter.bot_message(q_answer, agent="Nexus")
                        await self._persist_chat_pair(
                            user_id=user_id, tenant_id=tenant_id, session_id=session_id,
                            user_text=prompt, ai_text=q_answer,
                        )
                        await emitter.done()
                        continue

                    await emitter.bot_message(
                        "A plan is waiting for approval. Reply 'yes' to execute it, 'no' to cancel, or tell me how to modify it.",
                        agent="Nexus",
                    )
                    await emitter.done()
                    continue
                
                logger.info(
                    "[CONTINUATION] %s task=%s",
                    is_continuation,
                    active_task,
                )
                
                logger.info(
                    "[ROUTING] state=%s interaction=%s owner=%s input_required=%s",
                    active_task.get("state"),
                    active_task.get("interaction"),
                    active_task.get("owner"),
                    is_input_required,
                )
                # =========================
                # INITIAL AGENT
                # =========================

                agent_name = "Nexus"  # default agent
                if is_continuation:
                    agent_name = active_task.get("owner")
                    logger.info("Continuing with agent: %s", agent_name)
                root_invocation, _ = await self.agent_service.start_invocation(
                    workflow_id=workflow.session_id,
                    user_id=user_id,
                    session_id=session_id,
                    agent_name=agent_name,
                    prompt=prompt,
                    args={
                        "trace_id": invocation_ctx.trace_id,
                        "turn_id": invocation_ctx.turn_id,
                        "span_id": invocation_ctx.active_span_id,
                    },
                )

                logger.info("Started root invocation: %s", root_invocation.id)
                runtime = AgentRuntime(
                    invocation_id=root_invocation.id,
                    agent_name=root_invocation.agent_name,
                )

                invocation_ctx.runtimes[root_invocation.id] = runtime
                invocation_ctx.active_invocation_id = root_invocation.id

                logger.info("Initialized invocation context: %s", invocation_ctx)
                # =========================
                # BUILD MESSAGE
                # =========================
                parts = [Part(text=prompt)]
                peeked_upload = None
                if hasattr(self.session_manager, "peek_last_upload"):
                    peeked_upload = await self.session_manager.peek_last_upload(user_id, session_id)
                peeked_urls = list((peeked_upload or {}).get("file_urls", []) or [])
                existing_session_files = list((orch_state.memory or {}).get("session_files", []) or [])
                uploaded_file_urls = list(dict.fromkeys([*existing_session_files, *peeked_urls]))
                if peeked_urls:
                    if orch_state.memory is None:
                        orch_state.memory = {}
                    orch_state.memory["session_files"] = uploaded_file_urls[-10:]

                adk_session = await self.session_manager.get_session(user_id, session_id)
                recent_turns = self.context_broker.extract_recent_turns(adk_session)
                memories = await self._search_scoped_memories(user_id, prompt)
                planner_context = self.context_broker.build_planner_context(
                    orchestration_state=orch_state,
                    prompt=prompt,
                    memories=memories,
                    recent_turns=recent_turns,
                    session_files=uploaded_file_urls,
                )
                agents_snapshot = list(root_agent.sub_agents)
                decision = await self.planner.analyze_and_plan(
                    prompt=prompt,
                    agents=agents_snapshot,
                    uploaded_file_urls=uploaded_file_urls,
                    context=planner_context,
                )
                route_mode = decision.get("route", "fallback")
                intent_label = decision.get("intent", "general")
                logger.info("[INTENT ROUTE] route=%s intent=%s", route_mode, intent_label)

                if route_mode in {"direct_chat", "clarify"} and decision.get("direct_response"):
                    direct_answer = decision["direct_response"]
                    await self.agent_service.complete_invocation(
                        root_invocation.id,
                        {"route": route_mode, "intent": intent_label, "text": direct_answer},
                    )
                    runtime.completed = True
                    await self.state_manager.save_orchestration_state(user_id, session_id, orch_state)
                    await emitter.bot_message(direct_answer, agent="Nexus")
                    await self._persist_chat_pair(
                        user_id=user_id,
                        tenant_id=tenant_id,
                        session_id=session_id,
                        user_text=prompt,
                        ai_text=direct_answer,
                        agent_name="Nexus",
                    )
                    await emitter.done()
                    continue

                plan = decision.get("plan")
                if plan:
                    plan["root_invocation_id"] = root_invocation.id
                    plan["tool_context"] = {
                        "user_request": prompt,
                        "user_id": user_id,
                        "tenant_id": tenant_id,
                    }
                    if any(n.get("use_uploaded_files") for n in plan.get("nodes", [])):
                        await self.session_manager.consume_last_upload(user_id, session_id)
                    orch_state.plan = plan
                    await self.agent_service.complete_invocation(
                        root_invocation.id,
                        {"route": route_mode, "intent": intent_label, "plan": plan},
                    )
                    runtime.completed = True
                    if route_mode == "fast_execute":
                        await emitter.status("fast_execute_started", intent=intent_label)
                        try:
                            result = await self._execute_plan_turn(
                                user_id=user_id,
                                session_id=session_id,
                                plan=plan,
                                root_invocation_id=root_invocation.id,
                                workflow_id=workflow.session_id,
                                agents=agents_snapshot,
                                processor=processor,
                                invocation_ctx=invocation_ctx,
                                tenant_id=tenant_id,
                            )
                            plan = await self._finalize_plan_turn(
                                user_id=user_id,
                                session_id=session_id,
                                prompt=prompt,
                                pending_plan=plan,
                                orch_state=orch_state,
                                invocation_ctx=invocation_ctx,
                                emitter=emitter,
                                result=result,
                                agents=agents_snapshot,
                            tenant_id=tenant_id,
                            )
                        except Exception as exc:
                            logger.exception("[FAST EXECUTE ERROR]")
                            plan["status"] = "failed"
                            plan["error"] = str(exc)
                            await emitter.bot_message("Request execution failed. Please try again.", agent="Nexus")
                        finally:
                            orch_state.plan = plan
                            await self.state_manager.save_orchestration_state(user_id, session_id, orch_state)
                            await emitter.done()
                        continue

                    await self.state_manager.save_orchestration_state(user_id, session_id, orch_state)
                    steps = "\n".join(
                        f"{index}. {node['agent_name']}: {node['query']}"
                        for index, node in enumerate(plan["nodes"], start=1)
                    )
                    await emitter.bot_message(
                        f"Proposed plan: {plan['summary']}\n\n{steps}\n\nProceed? (yes/no)",
                        agent="Nexus",
                    )
                    await self._save_plan_conversation(
                        user_id=user_id,
                        session_id=session_id,
                        prompt=prompt,
                        plan=plan,
                        result={"summary": plan["summary"], "nodes": plan["nodes"]},
                        tenant_id=tenant_id,
                    )
                    await emitter.done()
                    continue

                parts = await self.session_manager.attach_last_upload(
                    parts, user_id, session_id
                )

                await self.session_manager.set_tool_context(
                    user_id, session_id,
                    {"access_token": token, "user_id": user_id, "role": roles},
                )

                user_msg = Content(role="user", parts=parts)

                await emitter.status("turn_started")

                logger.info("Starting agent loop for prompt: %s", _log_message_shape(prompt))
                # =========================
                # RUN AGENT LOOP
                # =========================
                try:
                    await self._run_runner_turn(
                        user_id=user_id,
                        session_id=session_id,
                        user_msg=user_msg,
                        processor=processor,
                        context=context,
                    )

                except Exception:
                    logger.exception("[RUN ERROR]")
                    await emitter.bot_message("❌ Internal error")
                    continue

                # =========================
                # FINAL OUTPUT
                # =========================
                active_invocation_id = invocation_ctx.active_invocation_id
                
                final_runtime=None
                if active_invocation_id:
                    final_runtime = invocation_ctx.runtimes.get(active_invocation_id)

                if not final_runtime:
                    logger.error("[NO FINAL RUNTIME]")
                    await emitter.done()
                    continue

                output = (
                    final_runtime.output_payload
                    if final_runtime.output_payload
                    else final_runtime.buffer
                )

                orch_state = invocation_ctx.orch_state
                orch_task = getattr(orch_state, "task", None) if orch_state else None
                # ✅ BLOCK completion for multi-turn
                if orch_task and orch_task.get("interaction") == "request_input":
                    logger.info("⏸ Waiting for user input")

                elif not getattr(final_runtime, "completed", False):
                    await self.agent_service.complete_invocation(
                        final_runtime.invocation_id,
                        output,
                        final_runtime.input_tokens,
                        final_runtime.output_tokens,
                        final_runtime.total_tokens,
                    )

                # ✅ SAVE CHAT
                if output:
                    await chat_history_service.append_message(
                        session_manager=self.session_manager,
                        user_id=user_id,
                        tenant_id=tenant_id,
                        session_id=session_id,
                        message={"type": "user", "content": prompt},
                    )

                    await chat_history_service.append_message(
                        session_manager=self.session_manager,
                        user_id=user_id,
                        tenant_id=tenant_id,
                        session_id=session_id,
                        message={
                            "type": "ai",
                            "content": str(output),
                            "agent_name": final_runtime.agent_name,
                        },
                    )

                # ✅ DONE SIGNAL (FIXED)
                if invocation_ctx.orch_state:
                    await self.state_manager.save_orchestration_state(
                        user_id=user_id,
                        session_id=session_id,
                        state=invocation_ctx.orch_state
                    )

                await self._sync_session_memory(user_id, session_id)
                await emitter.done()


        except WebSocketDisconnect:
            logger.info("Client disconnected")

        finally:
            self.session_manager.mark_disconnected(user_id, session_id)
            logger.info("Connection cleanup done; conversation remains active")
