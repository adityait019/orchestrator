#services/workflow_service.py
import logging
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from database.models import OrchestrationSession

logger = logging.getLogger(__name__)


class WorkflowService:
    """Responsible for
     - create orchestration_session
     - complete orchestration_session
     - workflow lifecycle
    """

    def __init__(self, db_session_factory):
        self.db=db_session_factory

    


    async def start_workflow(
        self,
        session_id: str,
        user_id: str,
        tenant_id: str | None = None,
        title: str | None = None,
    ):
        now = datetime.now(UTC)

        async with self.db() as db:

            # 🔹 Check if session already exists
            result = await db.execute(
                select(OrchestrationSession).where(
                    OrchestrationSession.session_id == session_id
                )
            )

            ws = result.scalar_one_or_none()

            # ✅ If exists → just return it
            if ws:
                return ws

            # ✅ Else → create new
            ws = OrchestrationSession(
                session_id=session_id,
                user_id=user_id,
                status="active",
                tenant_id=tenant_id,
                title=title or f"New Conversation {session_id[:8]}",
                message_count=0,
                last_message_at=now,
            )

            db.add(ws)
            await db.commit()
            await db.refresh(ws)

            return ws



    async def update_title_if_default(self, session_id: str, prompt: str) -> None:
        """Promote a default conversation title using the first meaningful user prompt."""
        clean = " ".join((prompt or "").strip().split())
        if not clean or clean.lower() in {"hi", "hello", "hey", "yes", "no", "ok", "okay", "thanks"}:
            return
        candidate = clean[:77] + "..." if len(clean) > 80 else clean
        default_prefix = f"New Conversation {session_id[:8]}"
        try:
            async with self.db() as db:
                result = await db.execute(
                    select(OrchestrationSession).where(
                        OrchestrationSession.session_id == session_id
                    )
                )
                ws = result.scalar_one_or_none()
                if ws and (not ws.title or ws.title == default_prefix or ws.title == "New conversation"):
                    ws.title = candidate
                    await db.commit()
        except (SQLAlchemyError, OSError, ValueError) as exc:
            # Non-critical metadata update
            logger.debug("Non-critical workflow title update skipped: %s", exc)
            return

    async def complete_workflow(self, workflow_id):
        async with self.db() as db:

            result = await db.execute(
                select(OrchestrationSession)
                .where(OrchestrationSession.session_id == str(workflow_id))
            )

            ws = result.scalar_one_or_none()

            if ws:
                ws.status = "completed"
                ws.completed_at = datetime.now(UTC)

                await db.commit()

