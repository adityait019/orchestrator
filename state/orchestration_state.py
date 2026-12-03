# state/orchestration_state.py

from typing import Any, TypedDict


class TaskStateDict(TypedDict, total=False):
    owner: str
    state: str
    task_id: str
    context_id: str
    interaction: str


class OrchestrationState:

    def __init__(self, data: dict | None = None):
        data = data or {}

        self.current_step: str | None = data.get("current_step")
        self.active_agent: str | None = data.get("active_agent")
        self.last_output: str | None = data.get("last_output")

        self.artifacts: list[dict] = data.get("artifacts", [])
        self.memory: dict[str, Any] = data.get("memory", {})

        self.task: TaskStateDict | None = data.get("task")
        # Plan state is durable across the approval turn and sequential node
        # execution. ``task`` remains the compatibility view for an active
        # remote A2A continuation.
        self.plan: dict[str, Any] | None = data.get("plan")

    def to_dict(self):
        return {
            "current_step": self.current_step,
            "active_agent": self.active_agent,
            "last_output": self.last_output,
            "artifacts": self.artifacts,
            "memory": self.memory,
            "task": self.task,
            "plan": self.plan,
        }
