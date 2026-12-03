from typing import Any

from pydantic import BaseModel, Field


class AgentCreateRequest(BaseModel):
    name: str
    host: str
    port: int
    is_active: bool = True
    is_healthy: bool = False
    agent_card: dict[str, Any] = Field(default_factory=dict)


class AgentUpdateRequest(BaseModel):
    host: str | None = None
    port: int | None = None
    is_active: bool | None = None
    is_healthy: bool | None = None
    agent_card: dict[str, Any] | None = None