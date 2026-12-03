import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from google.genai.types import Content, Part
from pydantic import BaseModel

from auth.deps import get_current_user

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/run", tags=["Run Agent"])


class AgentRequest(BaseModel):
    prompt: str
    session_id: str = "default-session"


class AgentResponse(BaseModel):
    response: str


@router.post("/", response_model=AgentResponse)
async def run_agent(
    payload: AgentRequest,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
):
    session_manager = getattr(request.app.state, "session_manager", None)
    runner = getattr(request.app.state, "runner", None)
    if session_manager is None or runner is None:
        raise HTTPException(status_code=503, detail="Orchestrator runner is not initialized")

    user_id = current_user["user_id"]
    try:
        session = await session_manager.ensure_session(
            user_id=user_id,
            session_id=payload.session_id,
        )

        parts = [Part(text=payload.prompt)]
        user_msg = Content(role="user", parts=parts)
        full_text = ""

        async for event in runner.run_async(
            user_id=user_id, session_id=session.id, new_message=user_msg
        ):
            if getattr(event, "text", None):
                full_text += event.text  # type: ignore
                continue

            if event.content and event.content.parts:
                for p in event.content.parts:
                    if getattr(p, "text", None):
                        full_text += p.text  # type: ignore

        return AgentResponse(response=full_text)

    except Exception as e:
        logger.exception("Server Error in /run")
        raise HTTPException(status_code=500, detail=str(e))

