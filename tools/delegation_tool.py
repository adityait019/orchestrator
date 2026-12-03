"""ADK-native remote A2A delegation tool with dynamic Agent-Card-driven HITL confirmation."""
from __future__ import annotations

import logging
import mimetypes
from typing import Any, Optional

from google.adk.tools import FunctionTool, ToolContext
from google.genai import types as genai_types

logger = logging.getLogger(__name__)

_INPUT_REQUIRED_STATES = {"input-required", "input_required", "inputrequired"}
_TERMINAL_STATES = {"completed", "complete", "done", "failed", "canceled", "cancelled", "unknown"}
_APPROVAL_FLAGS = {
    "requires_human_approval",
    "human_in_loop",
    "require_confirmation",
    "requires_confirmation",
}


def should_require_confirmation(
    *,
    agent: Any,
    requires_confirmation: bool = False,
) -> bool:
    """Decide whether delegating to `agent` requires user confirmation.

    Policy is strictly Agent-Card-driven plus the LLM's per-call risk signal,
    with no domain-specific keyword hardcoding.
    """
    caps = {str(c).lower().strip() for c in (getattr(agent, "capabilities", []) or [])}
    if caps.intersection(_APPROVAL_FLAGS):
        return True

    for skill in getattr(agent, "skills_full", []) or []:
        if not isinstance(skill, dict):
            continue
        if any(bool(skill.get(flag)) for flag in _APPROVAL_FLAGS):
            return True
        tags = {str(t).lower().strip() for t in (skill.get("tags") or [])}
        if tags.intersection(_APPROVAL_FLAGS):
            return True

    return bool(requires_confirmation)


def _extract_session_file_parts(tool_context: ToolContext) -> list[genai_types.Part]:
    parts: list[genai_types.Part] = []
    orch = tool_context.state.get("orchestrator") or {}
    memory = orch.get("memory") if isinstance(orch, dict) else {}
    urls = list((memory or {}).get("session_files") or [])
    for url in urls:
        clean_url = str(url).split("?")[0]
        mime, _ = mimetypes.guess_type(clean_url)
        parts.append(
            genai_types.Part(
                file_data=genai_types.FileData(
                    file_uri=str(url),
                    mime_type=mime or "application/octet-stream",
                )
            )
        )
    return parts


async def delegate_to_remote_agent(
    agent_name: str,
    task_instruction: str,
    tool_context: ToolContext,
    requires_confirmation: bool = False,
    confirmation_hint: Optional[str] = None,
    suggested_options: Optional[list[str]] = None,
    use_uploaded_files: bool = False,
) -> dict[str, Any]:
    """Delegate a task to any registered A2A remote agent.

    Args:
        agent_name: Exact name of the target remote agent from AVAILABLE AGENTS.
        task_instruction: Clear, self-contained instruction for the remote agent.
            Never copy confidential credentials or private user fields here; Nexus
            forwards protected metadata separately.
        requires_confirmation: Set true when, based on the target agent's card and
            the user's request, this action has external/state-changing impact or
            benefits from explicit user confirmation before execution. Set false for
            low-risk read-only or informational queries unless the agent card
            requires approval.
        confirmation_hint: Natural, context-specific question to ask the user when
            confirming this delegation.
        suggested_options: Optional 2-4 concise, relevant next-step choices for the
            user tailored to this specific request and agent.
        use_uploaded_files: Set true if the remote agent needs the session's uploaded files.
    """
    from agents.agent import root_agent

    agents = {a.name: a for a in list(getattr(root_agent, "sub_agents", []) or [])}
    target = agents.get(agent_name)
    if target is None:
        return {
            "status": "error",
            "error": f"Agent '{agent_name}' is not currently active.",
            "available_agents": sorted(agents.keys()),
        }

    # Check if an existing A2A input-required task is active for this agent
    orch = dict(tool_context.state.get("orchestrator") or {})
    active_task = dict(orch.get("task") or {})
    is_resuming_a2a = (
        active_task.get("owner") == agent_name
        and str(active_task.get("state") or "").lower() in _INPUT_REQUIRED_STATES
    )

    needs_confirm = (
        not is_resuming_a2a
        and should_require_confirmation(
            agent=target,
            requires_confirmation=requires_confirmation,
        )
    )

    effective_instruction = task_instruction
    if needs_confirm:
        confirmation = tool_context.tool_confirmation
        if confirmation is None:
            dynamic_hint = (
                confirmation_hint.strip()
                if isinstance(confirmation_hint, str) and confirmation_hint.strip()
                else f"Should I delegate this to {agent_name}: {task_instruction}?"
            )
            options = [str(o) for o in (suggested_options or []) if str(o).strip()][:4]
            if not options:
                options = ["Yes, proceed", "Cancel"]
            tool_context.request_confirmation(
                hint=dynamic_hint,
                payload={
                    "agent_name": agent_name,
                    "task_instruction": task_instruction,
                    "options": options,
                },
            )
            tool_context.actions.skip_summarization = True
            return {
                "status": "confirmation_required",
                "agent": agent_name,
                "question": dynamic_hint,
                "options": options,
            }

        if not confirmation.confirmed:
            payload = confirmation.payload if isinstance(confirmation.payload, dict) else {}
            user_feedback = payload.get("user_reply") or payload.get("reason")
            return {
                "status": "rejected",
                "agent": agent_name,
                "user_feedback": user_feedback,
                "message": "User did not approve this action; adapt or ask a follow-up.",
            }

        if isinstance(confirmation.payload, dict) and confirmation.payload.get("modified_instruction"):
            effective_instruction = str(confirmation.payload["modified_instruction"]).strip()

    # Fetch protected request metadata if available
    request_metadata: dict[str, Any] = {}
    session_manager = getattr(target, "_session_manager", None)
    if session_manager is not None:
        sess_user = getattr(tool_context.session, "user_id", None)
        sess_id = getattr(tool_context.session, "id", None)
        if sess_user and sess_id:
            tc = await session_manager.consume_tool_context(sess_user, sess_id)
            if tc:
                request_metadata = tc

    file_parts = _extract_session_file_parts(tool_context) if use_uploaded_files else []
    task_id = active_task.get("task_id") if is_resuming_a2a else None
    context_id = active_task.get("context_id") if is_resuming_a2a else None

    collected_text: list[str] = []
    last_state: str | None = None
    last_task_id: str | None = task_id
    last_context_id: str | None = context_id
    interaction: str | None = None

    async for parsed in target._adapter.stream_message(
        message=effective_instruction,
        task_id=task_id,
        context_id=context_id,
        extra_genai_parts=file_parts or None,
        request_metadata=request_metadata or None,
    ):
        if parsed.task_id:
            last_task_id = parsed.task_id
        if parsed.context_id:
            last_context_id = parsed.context_id
        if parsed.state:
            last_state = str(parsed.state).lower().strip()
        meta = parsed.metadata or {}
        if meta.get("interaction"):
            interaction = str(meta["interaction"]).lower().strip()
        if parsed.text and parsed.text.strip():
            collected_text.append(parsed.text.strip())

    # Update orchestrator task state for A2A input-required or completion
    if last_state in _INPUT_REQUIRED_STATES or interaction == "request_input":
        question_text = collected_text[-1] if collected_text else "Please provide the requested input."
        orch["task"] = {
            "owner": agent_name,
            "state": last_state or "input-required",
            "task_id": last_task_id,
            "context_id": last_context_id,
            "interaction": "request_input",
            "question": question_text,
        }
        tool_context.state["orchestrator"] = orch
        return {
            "status": "input_required",
            "agent": agent_name,
            "question": question_text,
            "task_id": last_task_id,
            "context_id": last_context_id,
        }

    if last_state in _TERMINAL_STATES or not last_state:
        orch["task"] = None
        tool_context.state["orchestrator"] = orch

    if last_state == "failed":
        return {
            "status": "failed",
            "agent": agent_name,
            "error": "\n".join(collected_text) or "Remote agent task failed.",
        }

    return {
        "status": "completed",
        "agent": agent_name,
        "output": "\n".join(collected_text) or "Completed.",
        "task_id": last_task_id,
        "context_id": last_context_id,
    }


delegate_to_remote_agent_tool = FunctionTool(delegate_to_remote_agent)
