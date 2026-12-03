# state/models.py

from dataclasses import dataclass, field
from typing import Any


@dataclass
class RemoteAgentState:
    agent_name: str
    scope_key: str

    remote_context_id: str | None = None
    remote_task_id: str | None = None

    last_status: str | None = None

    metadata: dict[str, Any] = field(default_factory=dict)