# agents/hitl_handler.py
"""ADK model callbacks: tool ID safety net and native delegation enforcement."""
from __future__ import annotations

import logging
import uuid

logger = logging.getLogger(__name__)


def ensure_tool_ids(llm_request) -> None:
    """Ensure every function_call/function_response carries a non-empty ID for LiteLLM."""
    for content in getattr(llm_request, "contents", None) or []:
        for part in getattr(content, "parts", None) or []:
            if getattr(part, "function_call", None):
                if not part.function_call.id:
                    part.function_call.id = f"call_{uuid.uuid4().hex}"
                    logger.warning("[PATCHED function_call.id]")

            if getattr(part, "function_response", None):
                if not part.function_response.id:
                    part.function_response.id = f"call_{uuid.uuid4().hex}"
                    logger.warning("[PATCHED function_response.id]")


def _hide_transfer_to_agent_when_delegate_tool_present(llm_request) -> None:
    """Prefer ADK-native `delegate_to_remote_agent` (with ToolConfirmation) over raw `transfer_to_agent`."""
    tools_dict = getattr(llm_request, "tools_dict", None)
    if not isinstance(tools_dict, dict) or "delegate_to_remote_agent" not in tools_dict:
        return

    tools_dict.pop("transfer_to_agent", None)
    config = getattr(llm_request, "config", None)
    config_tools = getattr(config, "tools", None) if config else None
    if isinstance(config_tools, list):
        for tool in config_tools:
            decls = getattr(tool, "function_declarations", None)
            if isinstance(decls, list):
                tool.function_declarations = [
                    d for d in decls if getattr(d, "name", None) != "transfer_to_agent"
                ]


async def hitl_after_model_callback(callback_context, llm_response):
    """No-op: dynamic HITL is handled natively via ADK ToolConfirmation & get_user_choice."""
    return None


async def hitl_before_model_callback(callback_context, llm_request):
    """Sanitize tool call IDs and enforce tool-based delegation."""
    ensure_tool_ids(llm_request)
    _hide_transfer_to_agent_when_delegate_tool_present(llm_request)
    return None
