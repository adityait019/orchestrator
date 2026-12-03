"""Structured, plan-first routing for multi-agent requests."""
from __future__ import annotations

import json
import logging
import os
import uuid
from typing import Any

from litellm import acompletion

logger = logging.getLogger(__name__)


class PlanningService:
    """Ask the configured model for a constrained sequential execution plan."""

    def _catalog(self, agents: list[Any]) -> list[dict[str, Any]]:
        return [
            {
                "name": agent.name,
                "description": getattr(agent, "description", ""),
                "capabilities": list(getattr(agent, "capabilities", []) or []),
                "skills": list(getattr(agent, "skills_full", []) or []),
            }
            for agent in agents
        ]

    async def create_plan(
        self,
        *,
        prompt: str,
        agents: list[Any],
        uploaded_file_urls: list[str],
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if not agents:
            return None

        custom_model = os.getenv("NEXUS_MODEL", "").strip()
        deployment = os.getenv("DEPLOYMENT_NAME")
        if not custom_model and not deployment:
            logger.warning("Planner skipped: NEXUS_MODEL / DEPLOYMENT_NAME is not configured")
            return None

        request = {
            "user_request": prompt,
            "uploaded_files": uploaded_file_urls,
            "agent_catalog": self._catalog(agents),
            # This is a bounded task envelope selected by Nexus, not a raw
            # transcript. The planner remains stateless.
            "context": context or {},
        }
        instruction = """You are Nexus's planning component. Decide whether this request needs one or more
remote agents. Return JSON only, with this exact shape:
{
  "requires_plan": true|false,
  "summary": "short user-facing plan summary",
  "nodes": [{
    "node_id": "n1", "agent_name": "exact catalog name", "query": "specific instruction",
    "depends_on": [], "use_uploaded_files": false
  }]
}
Use a plan only when a remote agent can materially help. Nexus owns the conversation and will
compose the final user-facing answer; do not ask the planner to summarize the transcript.
For a plan, build a topological DAG of nodes and preserve every material operation explicitly requested
by the user. Do not omit payment, shipping, inventory, notification, totals, or status-update
steps merely because another step is present. Independent nodes with no dependency between them may
declare empty depends_on so they can run in parallel; each dependency must refer to an earlier node,
and every node must list all earlier nodes whose output it needs. In particular, a notification
node that reports payment or shipping must depend on the payment and shipping nodes, not only
the order node. Do not pass internal upstream context in node queries; Nexus adds it at runtime.
Each node query must contain the non-confidential operational fields the remote agent needs.
Confidential/request-specific values are supplied separately through tool_context metadata; do
not copy them into the node query, summarize them into the node query, or ask the LLM to repeat
them. Never write "as mentioned above" for non-confidential fields. Preserve currency codes and
amounts exactly; do not convert currency symbols or invent values.
Set use_uploaded_files only for nodes that actually need the original files. Downstream nodes
receive the outputs of every declared dependency automatically. If a required user input is
missing, keep the node in the plan and let that agent return input-required.
Never invent agents or include markdown."""

        try:
            # LiteLLM's type stub exposes a stream wrapper even for non-streaming
            # calls; the configured JSON response is the regular completion shape.
            model_name = custom_model or f"azure/{deployment}"
            completion_kwargs: dict[str, Any] = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": instruction},
                    {"role": "user", "content": json.dumps(request)},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0,
            }
            if custom_model:
                if os.getenv("LITELLM_API_KEY") or os.getenv("AZURE_API_KEY"):
                    completion_kwargs["api_key"] = os.getenv("LITELLM_API_KEY") or os.getenv("AZURE_API_KEY")
                if os.getenv("LITELLM_API_BASE") or os.getenv("AZURE_API_BASE"):
                    completion_kwargs["api_base"] = os.getenv("LITELLM_API_BASE") or os.getenv("AZURE_API_BASE")
                if os.getenv("AZURE_API_VERSION"):
                    completion_kwargs["api_version"] = os.getenv("AZURE_API_VERSION")
            else:
                completion_kwargs["api_key"] = os.getenv("AZURE_API_KEY")
                completion_kwargs["api_base"] = os.getenv("AZURE_API_BASE")
                completion_kwargs["api_version"] = os.getenv("AZURE_API_VERSION")

            response: Any = await acompletion(**completion_kwargs)
            content = response.choices[0].message.content or "{}"
            raw = json.loads(content)
        except Exception:
            logger.exception("Plan generation failed; falling back to reactive routing")
            return None

        return self._validate(raw, agents, uploaded_file_urls, prompt)

    def _validate(
        self,
        raw: Any,
        agents: list[Any],
        uploaded_file_urls: list[str],
        prompt: str,
    ) -> dict[str, Any] | None:
        if not isinstance(raw, dict) or not raw.get("requires_plan"):
            return None

        names = {agent.name for agent in agents}
        nodes = raw.get("nodes")
        if not isinstance(nodes, list) or not nodes:
            return None

        validated: list[dict[str, Any]] = []
        known_ids: set[str] = set()
        for position, node in enumerate(nodes, start=1):
            if not isinstance(node, dict) or node.get("agent_name") not in names:
                return None
            node_id = str(node.get("node_id") or f"n{position}")
            if node_id in known_ids:
                return None
            dependencies = node.get("depends_on") or []
            if not isinstance(dependencies, list) or any(dep not in known_ids for dep in dependencies):
                return None
            # Never fall back to the complete user prompt here.  That would
            # copy confidential values into the LLM-visible A2A message when
            # the planner returns an incomplete node.
            query = str(node.get("query") or "").strip()
            if not query:
                return None
            validated.append(
                {
                    "node_id": node_id,
                    "agent_name": node["agent_name"],
                    "query": query,
                    "depends_on": dependencies,
                    "use_uploaded_files": bool(node.get("use_uploaded_files")),
                    "status": "pending",
                }
            )
            known_ids.add(node_id)

        return {
            "plan_id": str(uuid.uuid4()),
            "status": "awaiting_approval",
            "summary": str(raw.get("summary") or "Execute the proposed agent plan."),
            "uploaded_file_urls": uploaded_file_urls,
            "nodes": validated,
        }

    async def replan(
        self,
        *,
        original_plan: dict[str, Any],
        failed_node: dict[str, Any],
        error: str,
        agents: list[Any],
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Propose a recovery plan after a planned node fails."""
        if os.getenv("PLAN_DYNAMIC_REPLAN", "true").strip().lower() != "true":
            return None

        replan_count = int(original_plan.get("replan_count") or 0)
        max_replans = int(os.getenv("PLAN_MAX_REPLANS", "1"))
        if replan_count >= max_replans or not agents:
            return None

        custom_model = os.getenv("NEXUS_MODEL", "").strip()
        deployment = os.getenv("DEPLOYMENT_NAME")
        if not custom_model and not deployment:
            return None

        completed_outputs = {
            n["node_id"]: n.get("output")
            for n in original_plan.get("nodes", [])
            if n.get("status") == "completed"
        }
        remaining_nodes = [
            {
                "node_id": n.get("node_id"),
                "agent_name": n.get("agent_name"),
                "query": n.get("query"),
                "depends_on": n.get("depends_on", []),
            }
            for n in original_plan.get("nodes", [])
            if n.get("status") != "completed"
        ]
        request = {
            "original_summary": original_plan.get("summary"),
            "completed_outputs": completed_outputs,
            "failed_node": {
                "node_id": failed_node.get("node_id"),
                "agent_name": failed_node.get("agent_name"),
                "query": failed_node.get("query"),
                "error": error,
            },
            "remaining_nodes": remaining_nodes,
            "uploaded_files": original_plan.get("uploaded_file_urls", []),
            "agent_catalog": self._catalog(agents),
            "context": context or {},
        }
        instruction = """You are Nexus's recovery planner. A previous plan failed at one node.
Decide whether a modified plan using available agents can complete the remaining goal.
Return JSON only with this exact shape:
{
  "requires_plan": true|false,
  "summary": "short user-facing recovery plan summary",
  "nodes": [{
    "node_id": "r1", "agent_name": "exact catalog name", "query": "specific instruction",
    "depends_on": [], "use_uploaded_files": false
  }]
}
Do not repeat already-completed operations unless needed. Never copy confidential values into
node queries; Nexus injects tool_context metadata separately. Return requires_plan=false if the
failure is unrecoverable or requires user clarification first."""

        try:
            model_name = custom_model or f"azure/{deployment}"
            completion_kwargs: dict[str, Any] = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": instruction},
                    {"role": "user", "content": json.dumps(request, default=str)},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0,
            }
            if custom_model:
                if os.getenv("LITELLM_API_KEY") or os.getenv("AZURE_API_KEY"):
                    completion_kwargs["api_key"] = os.getenv("LITELLM_API_KEY") or os.getenv("AZURE_API_KEY")
                if os.getenv("LITELLM_API_BASE") or os.getenv("AZURE_API_BASE"):
                    completion_kwargs["api_base"] = os.getenv("LITELLM_API_BASE") or os.getenv("AZURE_API_BASE")
                if os.getenv("AZURE_API_VERSION"):
                    completion_kwargs["api_version"] = os.getenv("AZURE_API_VERSION")
            else:
                completion_kwargs["api_key"] = os.getenv("AZURE_API_KEY")
                completion_kwargs["api_base"] = os.getenv("AZURE_API_BASE")
                completion_kwargs["api_version"] = os.getenv("AZURE_API_VERSION")

            response: Any = await acompletion(**completion_kwargs)
            raw = json.loads(response.choices[0].message.content or "{}")
        except Exception:
            logger.exception("Dynamic replanning failed")
            return None

        recovery = self._validate(
            raw,
            agents,
            list(original_plan.get("uploaded_file_urls", [])),
            str(original_plan.get("summary") or ""),
        )
        if not recovery:
            return None

        recovery["replan_count"] = replan_count + 1
        recovery["parent_plan_id"] = original_plan.get("plan_id")
        if original_plan.get("root_invocation_id") is not None:
            recovery["root_invocation_id"] = original_plan["root_invocation_id"]
        if isinstance(original_plan.get("tool_context"), dict):
            recovery["tool_context"] = dict(original_plan["tool_context"])
        return recovery
