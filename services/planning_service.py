"""Intent-aware routing, DAG planning, plan refinement, and response synthesis."""
from __future__ import annotations

import json
import logging
import os
import uuid
from typing import Any

from litellm import acompletion

logger = logging.getLogger(__name__)

_APPROVE_WORDS = {"yes", "y", "approve", "approved", "proceed", "go ahead", "ok", "okay", "sure", "run it", "do it"}
_CANCEL_WORDS = {"no", "n", "cancel", "stop", "abort", "never mind", "nevermind", "skip"}


class PlanningService:
    """Understand user intent first, then route directly, clarify, fast-execute, or plan."""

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

    @staticmethod
    def _model_kwargs() -> tuple[str | None, dict[str, Any]]:
        custom_model = os.getenv("NEXUS_MODEL", "").strip()
        deployment = os.getenv("DEPLOYMENT_NAME", "").strip()
        if not custom_model and not deployment:
            return None, {}
        model_name = custom_model or f"azure/{deployment}"
        kwargs: dict[str, Any] = {}
        if custom_model:
            if os.getenv("LITELLM_API_KEY") or os.getenv("AZURE_API_KEY"):
                kwargs["api_key"] = os.getenv("LITELLM_API_KEY") or os.getenv("AZURE_API_KEY")
            if os.getenv("LITELLM_API_BASE") or os.getenv("AZURE_API_BASE"):
                kwargs["api_base"] = os.getenv("LITELLM_API_BASE") or os.getenv("AZURE_API_BASE")
            if os.getenv("AZURE_API_VERSION"):
                kwargs["api_version"] = os.getenv("AZURE_API_VERSION")
        else:
            kwargs["api_key"] = os.getenv("AZURE_API_KEY")
            kwargs["api_base"] = os.getenv("AZURE_API_BASE")
            kwargs["api_version"] = os.getenv("AZURE_API_VERSION")
        return model_name, kwargs

    async def _complete_json(self, *, system: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        model_name, model_kwargs = self._model_kwargs()
        if not model_name:
            return None
        response: Any = await acompletion(
            model=model_name,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(payload, default=str)},
            ],
            response_format={"type": "json_object"},
            temperature=0,
            **model_kwargs,
        )
        content = response.choices[0].message.content or "{}"
        parsed = json.loads(content)
        return parsed if isinstance(parsed, dict) else None

    @staticmethod
    def _agent_requires_approval(agent: Any) -> bool:
        from tools.delegation_tool import should_require_confirmation

        return should_require_confirmation(agent=agent, requires_confirmation=False)

    @staticmethod
    def _auto_execute_enabled() -> bool:
        return os.getenv("AUTO_EXECUTE_READONLY_PLANS", "true").strip().lower() == "true"

    async def analyze_and_plan(
        self,
        *,
        prompt: str,
        agents: list[Any],
        uploaded_file_urls: list[str],
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Classify user intent and return route, optional direct_response, or validated plan."""
        model_name, _ = self._model_kwargs()
        if not model_name:
            logger.warning("Planner skipped: NEXUS_MODEL / DEPLOYMENT_NAME is not configured")
            return {"route": "fallback", "intent": "unconfigured", "direct_response": None, "plan": None}

        request = {
            "user_request": prompt,
            "uploaded_files": uploaded_file_urls,
            "agent_catalog": self._catalog(agents),
            "context": context or {},
        }
        instruction = """You are Nexus, an intelligent multi-agent assistant and orchestrator.
First understand the user's true intent using `context` (recent_turns, rolling_summary,
session_entities, session_files, active_plan, relevant_memories) and `agent_catalog`.
Return JSON ONLY with this exact schema:
{
  "route": "direct_chat" | "clarify" | "fast_execute" | "planned_workflow",
  "intent": "short snake_case intent label",
  "is_read_only": true | false,
  "direct_response": "helpful conversational reply when route is direct_chat or clarify, else null",
  "requires_plan": true | false,
  "summary": "short user-facing plan summary when requires_plan is true",
  "nodes": [{
    "node_id": "n1",
    "agent_name": "exact catalog name",
    "query": "specific instruction",
    "depends_on": [],
    "use_uploaded_files": false
  }]
}

Routing rules:
1. "direct_chat": Use for greetings, thanks, general knowledge, math/explanations, questions about
   available agents/capabilities, or follow-up questions already answered in `recent_turns`,
   `active_plan`, or `relevant_memories`. Answer naturally, concisely, and helpfully in
   `direct_response` (set requires_plan=false, nodes=[]).
2. "clarify": Use when the user's goal is ambiguous or missing essential direction before choosing
   an agent. Ask 1-2 focused questions in `direct_response` (set requires_plan=false, nodes=[]).
3. "fast_execute": Use ONLY when exactly ONE remote agent is needed for a low-risk, read-only
   query/analysis (is_read_only=true, no external state mutation or side effects) and that agent
   does NOT advertise human-approval flags in its capabilities/skills. Provide 1 node.
4. "planned_workflow": Use for multi-agent workflows OR any single-agent state-mutating /
   high-impact action OR when the target agent card requires human approval. Provide a topological
   DAG of nodes (independent nodes may have depends_on: []).

Node rules (when fast_execute or planned_workflow):
- Preserve every material operation explicitly requested by the user.
- Resolve pronoun/follow-up references ("the same", "that record", "the uploaded file") using
  `recent_turns`, `session_entities`, and `session_files` when writing concrete non-confidential
  node queries.
- Confidential/request-specific values (credentials, tokens, secrets, sensitive fields) are passed
  separately via tool_context metadata; NEVER copy them into node queries.
- Set `use_uploaded_files: true` only for nodes that need uploaded files.
- Never invent agents or include markdown."""

        try:
            raw = await self._complete_json(system=instruction, payload=request)
        except Exception:
            logger.exception("Intent analysis & planning failed; falling back to reactive routing")
            return {"route": "fallback", "intent": "error", "direct_response": None, "plan": None}

        if not raw:
            return {"route": "fallback", "intent": "empty", "direct_response": None, "plan": None}

        route = str(raw.get("route") or "").strip().lower()
        intent = str(raw.get("intent") or "general").strip()
        direct_response = raw.get("direct_response")
        if isinstance(direct_response, str):
            direct_response = direct_response.strip() or None
        else:
            direct_response = None

        if route in {"direct_chat", "clarify"}:
            return {
                "route": route,
                "intent": intent,
                "direct_response": direct_response,
                "plan": None,
            }

        plan = self._validate(raw, agents, uploaded_file_urls, prompt)
        if not plan:
            if direct_response:
                return {
                    "route": "direct_chat",
                    "intent": intent,
                    "direct_response": direct_response,
                    "plan": None,
                }
            return {"route": "fallback", "intent": intent, "direct_response": None, "plan": None}

        plan["intent"] = intent
        agent_by_name = {a.name: a for a in agents}
        is_single_node = len(plan["nodes"]) == 1
        target_agent = agent_by_name.get(plan["nodes"][0]["agent_name"]) if is_single_node else None
        is_read_only = bool(raw.get("is_read_only", False))

        if (
            route == "fast_execute"
            and is_single_node
            and is_read_only
            and self._auto_execute_enabled()
            and target_agent is not None
            and not self._agent_requires_approval(target_agent)
        ):
            plan["status"] = "running"
            plan["auto_executed"] = True
            return {
                "route": "fast_execute",
                "intent": intent,
                "direct_response": None,
                "plan": plan,
            }

        plan["status"] = "awaiting_approval"
        plan["auto_executed"] = False
        return {
            "route": "planned_workflow",
            "intent": intent,
            "direct_response": None,
            "plan": plan,
        }

    async def create_plan(
        self,
        *,
        prompt: str,
        agents: list[Any],
        uploaded_file_urls: list[str],
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Backwards-compatible wrapper returning a plan dict only when execution/approval is needed."""
        if not agents:
            return None
        decision = await self.analyze_and_plan(
            prompt=prompt,
            agents=agents,
            uploaded_file_urls=uploaded_file_urls,
            context=context,
        )
        return decision.get("plan")

    async def classify_approval_reply(
        self,
        *,
        pending_plan: dict[str, Any],
        user_reply: str,
        agents: list[Any],
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Handle natural replies while a plan is awaiting_approval (approve, cancel, modify, question)."""
        normalized = user_reply.lower().strip().rstrip(".!")
        if normalized in _APPROVE_WORDS:
            return {"action": "approve"}
        if normalized in _CANCEL_WORDS:
            return {"action": "cancel"}

        model_name, _ = self._model_kwargs()
        if not model_name:
            return {"action": "remind"}

        instruction = """A plan is waiting for user approval. Interpret the user's reply.
Return JSON ONLY with this schema:
{
  "action": "approve" | "cancel" | "modify" | "question",
  "answer": "helpful answer when action is question, else null",
  "requires_plan": true | false,
  "summary": "updated plan summary when action is modify",
  "nodes": [{
    "node_id": "n1", "agent_name": "exact catalog name", "query": "specific instruction",
    "depends_on": [], "use_uploaded_files": false
  }]
}
Use "modify" if the user asks to change, add, remove, or tweak steps/parameters in the pending plan.
Use "question" if they are asking about the plan/agents before deciding (keep the draft plan intact)."""
        payload = {
            "pending_plan": {
                "summary": pending_plan.get("summary"),
                "nodes": [
                    {
                        "node_id": n.get("node_id"),
                        "agent_name": n.get("agent_name"),
                        "query": n.get("query"),
                        "depends_on": n.get("depends_on", []),
                        "use_uploaded_files": bool(n.get("use_uploaded_files")),
                    }
                    for n in pending_plan.get("nodes", [])
                ],
            },
            "user_reply": user_reply,
            "agent_catalog": self._catalog(agents),
            "context": context or {},
        }
        try:
            raw = await self._complete_json(system=instruction, payload=payload)
        except Exception:
            logger.exception("Approval reply classification failed")
            return {"action": "remind"}

        if not raw:
            return {"action": "remind"}

        action = str(raw.get("action") or "").strip().lower()
        if action in {"approve", "cancel"}:
            return {"action": action}
        if action == "question":
            return {"action": "question", "answer": str(raw.get("answer") or "").strip() or None}
        if action == "modify":
            raw["requires_plan"] = True
            updated = self._validate(
                raw,
                agents,
                list(pending_plan.get("uploaded_file_urls", [])),
                str(pending_plan.get("summary") or ""),
            )
            if updated:
                if pending_plan.get("root_invocation_id") is not None:
                    updated["root_invocation_id"] = pending_plan["root_invocation_id"]
                if isinstance(pending_plan.get("tool_context"), dict):
                    updated["tool_context"] = dict(pending_plan["tool_context"])
                updated["intent"] = pending_plan.get("intent")
                return {"action": "modify", "plan": updated}

        return {"action": "remind"}

    async def synthesize_response(
        self,
        *,
        user_request: str,
        plan: dict[str, Any],
        outputs: dict[str, Any],
    ) -> str:
        """Turn executed plan outputs into a concise, natural user-facing response."""
        deterministic = self._deterministic_summary(plan, outputs)
        if os.getenv("PLAN_SYNTHESIZE_RESPONSE", "true").strip().lower() != "true":
            return deterministic

        model_name, _ = self._model_kwargs()
        if not model_name or not outputs:
            return deterministic

        instruction = """You are Nexus. Summarize the completed multi-agent execution clearly and concisely
for the user, like a helpful AI assistant.
Rules:
- Ground every claim strictly in the provided node outputs. Do not invent IDs, amounts, or statuses.
- Highlight the key outcome, important identifiers/results, and any error or caveat clearly.
- Keep it concise (2-5 sentences or clean bullets) and never include raw internal JSON dumps unless helpful."""
        payload = {
            "user_request": user_request,
            "plan_summary": plan.get("summary"),
            "nodes": [
                {
                    "node_id": n.get("node_id"),
                    "agent_name": n.get("agent_name"),
                    "status": n.get("status"),
                    "output": outputs.get(n.get("node_id"), n.get("output")),
                }
                for n in plan.get("nodes", [])
            ],
        }
        try:
            model, model_kwargs = self._model_kwargs()
            if not model:
                return deterministic
            response: Any = await acompletion(
                model=model,
                messages=[
                    {"role": "system", "content": instruction},
                    {"role": "user", "content": json.dumps(payload, default=str)},
                ],
                temperature=0.2,
                max_tokens=350,
                **model_kwargs,
            )
            text = (response.choices[0].message.content or "").strip()
            return text or deterministic
        except Exception:
            logger.exception("Plan response synthesis failed; using deterministic summary")
            return deterministic

    @staticmethod
    def _deterministic_summary(plan: dict[str, Any], outputs: dict[str, Any]) -> str:
        lines = []
        for node in plan.get("nodes", []):
            nid = node.get("node_id")
            out = outputs.get(nid, node.get("output"))
            if isinstance(out, dict):
                msg = out.get("message") or out.get("text") or out.get("error")
                if msg:
                    lines.append(f"- {node.get('agent_name')}: {str(msg).strip()}")
                    continue
            if out:
                lines.append(f"- {node.get('agent_name')}: {str(out).strip()[:300]}")
        if not lines:
            return "Plan completed."
        return "Here are the results:\n" + "\n".join(lines)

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

        model_name, _ = self._model_kwargs()
        if not model_name:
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
            raw = await self._complete_json(system=instruction, payload=request)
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
