"""Build small, task-specific context envelopes for planners, intent routers, and agents."""
from __future__ import annotations

import json
import os
from typing import Any


class ContextBroker:
    """Context selection boundary owned by Nexus.

    Combines bounded recent conversation turns, rolling session summary,
    non-confidential entity memory, active task/plan state, session files,
    and scoped long-term memory within a strict character budget.
    """

    def __init__(
        self,
        *,
        recent_turns_limit: int | None = None,
        max_context_chars: int | None = None,
    ):
        self.recent_turns_limit = max(
            1,
            recent_turns_limit
            if recent_turns_limit is not None
            else int(os.getenv("CONTEXT_RECENT_TURNS", "6")),
        )
        self.max_context_chars = max(
            1000,
            max_context_chars
            if max_context_chars is not None
            else int(os.getenv("CONTEXT_MAX_CHARS", "6000")),
        )

    @staticmethod
    def _is_internal_noise(text: str) -> bool:
        stripped = (text or "").strip()
        if not stripped:
            return True
        return (
            stripped.startswith("[META:")
            or stripped.startswith("For context:")
            or stripped.startswith("[Tool]")
            or "`transfer_to_agent`" in stripped
        )

    def extract_recent_turns(self, session: Any) -> list[dict[str, str]]:
        """Extract a bounded window of recent user/assistant turns from an ADK session."""
        events = getattr(session, "events", None) or []
        turns: list[dict[str, str]] = []
        for event in events:
            author = getattr(event, "author", None)
            content = getattr(event, "content", None)
            role = getattr(content, "role", None) if content else None
            parts = getattr(content, "parts", None) or []
            chunks = []
            for part in parts:
                text = getattr(part, "text", None)
                if isinstance(text, str) and not self._is_internal_noise(text):
                    chunks.append(text.strip())
            if not chunks:
                continue
            speaker = "user" if (author == "user" or role == "user") else (author or role or "assistant")
            turns.append(
                {
                    "role": "user" if speaker == "user" else "assistant",
                    "speaker": str(speaker),
                    "text": self._bounded("\n".join(chunks), limit=600),
                }
            )
        return turns[-self.recent_turns_limit :]

    def build_planner_context(
        self,
        *,
        orchestration_state: Any,
        prompt: str,
        memories: list[str] | None = None,
        recent_turns: list[dict[str, str]] | None = None,
        session_files: list[str] | None = None,
    ) -> dict[str, Any]:
        state = orchestration_state
        task = getattr(state, "task", None) or {}
        plan = getattr(state, "plan", None) or {}
        memory_dict = getattr(state, "memory", None) or {}

        nodes = []
        for node in plan.get("nodes", []):
            if node.get("status") == "completed":
                nodes.append({
                    "node_id": node.get("node_id"),
                    "agent_name": node.get("agent_name"),
                    "output": self._bounded(node.get("output"), limit=1000),
                })

        bounded_memories = [
            self._bounded(m, limit=400)
            for m in (memories or [])[:3]
            if isinstance(m, str) and m.strip()
        ]
        bounded_turns = [
            {
                "role": t.get("role", "user"),
                "speaker": t.get("speaker", "user"),
                "text": self._bounded(t.get("text", ""), limit=500),
            }
            for t in (recent_turns or [])[-self.recent_turns_limit :]
            if t.get("text")
        ]

        stored_files = list(memory_dict.get("session_files") or [])
        all_files = list(dict.fromkeys([*(stored_files or []), *(session_files or [])]))

        envelope: dict[str, Any] = {
            "current_request": prompt,
            "recent_turns": bounded_turns,
            "rolling_summary": self._bounded(memory_dict.get("rolling_summary"), limit=800),
            "session_entities": memory_dict.get("entities") or {},
            "session_files": all_files[-5:],
            "active_task": {
                key: task.get(key)
                for key in ("owner", "state", "interaction", "task_id", "context_id")
                if task.get(key)
            },
            "active_plan": {
                "plan_id": plan.get("plan_id"),
                "status": plan.get("status"),
                "summary": plan.get("summary"),
                "current_node_id": plan.get("current_node_id"),
                "completed_nodes": nodes,
            } if plan else None,
            "relevant_memories": bounded_memories,
        }

        return self._fit_budget(envelope)

    def _fit_budget(self, envelope: dict[str, Any]) -> dict[str, Any]:
        """Trim lowest-priority context fields if the serialized envelope exceeds max_context_chars."""
        def _size(obj: dict[str, Any]) -> int:
            return len(json.dumps(obj, default=str))

        if _size(envelope) <= self.max_context_chars:
            return envelope

        # Trim oldest turns first, then memories, then completed node details
        turns = list(envelope.get("recent_turns") or [])
        while len(turns) > 2 and _size(envelope) > self.max_context_chars:
            turns.pop(0)
            envelope["recent_turns"] = turns

        if _size(envelope) > self.max_context_chars:
            envelope["relevant_memories"] = (envelope.get("relevant_memories") or [])[:1]

        if _size(envelope) > self.max_context_chars and envelope.get("rolling_summary"):
            envelope["rolling_summary"] = self._bounded(envelope["rolling_summary"], limit=300)

        return envelope

    @staticmethod
    def _bounded(value: Any, limit: int = 2000) -> Any:
        if value is None:
            return None
        if isinstance(value, str):
            return value[:limit]
        try:
            encoded = json.dumps(value, default=str)
            return json.loads(encoded[:limit]) if len(encoded) <= limit else encoded[:limit]
        except Exception:
            return str(value)[:limit]
