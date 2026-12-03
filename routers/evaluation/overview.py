from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.deps import verify_admin_token
from database.models import (
    AgentEvent,
    AgentInvocation,
    Artifact,
)
from database.session import AsyncSessionLocal


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session


router = APIRouter(
    prefix="/admin/evaluation",
    tags=["Evaluation"],
    dependencies=[Depends(verify_admin_token)],
)


# -------------------------------------------------------------------
# 15. Evaluation Overview
# GET /admin/evaluation/overview
# -------------------------------------------------------------------
@router.get("/overview")
async def get_evaluation_overview(
    db: Annotated[AsyncSession, Depends(get_db)],
    _: Annotated[None, Depends(verify_admin_token)],
):
    invocation_stats_query = select(
        func.count(AgentInvocation.id).label("total_invocations"),
        func.coalesce(
            func.sum(case((AgentInvocation.status == "completed", 1), else_=0)), 0
        ).label("completed_invocations"),
        func.coalesce(
            func.sum(case((AgentInvocation.status == "failed", 1), else_=0)), 0
        ).label("failed_invocations"),
        func.avg(
            func.extract(
                "epoch",
                AgentInvocation.completed_at - AgentInvocation.started_at,
            )
        ).label("avg_invocation_latency_sec"),
        func.avg(AgentInvocation.total_tokens).label("avg_tokens"),
        func.coalesce(func.sum(AgentInvocation.total_tokens), 0).label("total_tokens"),
    )

    root_invocation_stats_query = select(
        func.count(AgentInvocation.id).label("total_turns"),
        func.coalesce(
            func.sum(case((AgentInvocation.status == "completed", 1), else_=0)), 0
        ).label("completed_turns"),
        func.coalesce(
            func.sum(case((AgentInvocation.status == "failed", 1), else_=0)), 0
        ).label("failed_turns"),
        func.avg(
            func.extract(
                "epoch",
                AgentInvocation.completed_at - AgentInvocation.started_at,
            )
        ).label("avg_turn_latency_sec"),
    ).where(AgentInvocation.parent_invocation_id.is_(None))

    event_stats_query = select(
        func.count(AgentEvent.id).label("total_events"),
    )

    artifact_stats_query = select(
        func.count(Artifact.id).label("total_artifacts"),
    )

    invocation_stats = (await db.execute(invocation_stats_query)).mappings().one()
    root_invocation_stats = (await db.execute(root_invocation_stats_query)).mappings().one()
    event_stats = (await db.execute(event_stats_query)).mappings().one()
    artifact_stats = (await db.execute(artifact_stats_query)).mappings().one()

    total_invocations = invocation_stats["total_invocations"] or 0
    completed_invocations = invocation_stats["completed_invocations"] or 0
    failed_invocations = invocation_stats["failed_invocations"] or 0

    total_tokens = invocation_stats["total_tokens"] or 0
    avg_tokens = invocation_stats["avg_tokens"] or 0

    total_events = event_stats["total_events"] or 0
    total_artifacts = artifact_stats["total_artifacts"] or 0

    completed_turns = root_invocation_stats["completed_turns"] or 0
    failed_turns = root_invocation_stats["failed_turns"] or 0
    terminal_turns = completed_turns + failed_turns
    terminal_invocations = completed_invocations + failed_invocations

    task_success_rate = (
        (completed_turns / terminal_turns) * 100
        if terminal_turns > 0
        else 0
    )

    invocation_success_rate = (
        (completed_invocations / terminal_invocations) * 100
        if terminal_invocations > 0
        else 0
    )

    failure_rate = (
        (failed_invocations / terminal_invocations) * 100
        if terminal_invocations > 0
        else 0
    )

    event_density = (
        total_events / total_invocations
        if total_invocations > 0
        else 0
    )

    artifact_generation_rate = (
        total_artifacts / total_invocations
        if total_invocations > 0
        else 0
    )

    cost_per_successful_task = (
        total_tokens / completed_turns
        if completed_turns > 0
        else 0
    )

    throughput_per_hour_query = select(
        func.count(AgentInvocation.id)
        / func.greatest(
            func.extract(
                "epoch",
                func.max(AgentInvocation.started_at)
                - func.min(AgentInvocation.started_at),
            )
            / 3600,
            1,
        )
    ).where(AgentInvocation.parent_invocation_id.is_(None))

    throughput_per_hour = (await db.execute(throughput_per_hour_query)).scalar() or 0

    return {
        "task_success_rate": round(task_success_rate, 2),
        "invocation_success_rate": round(invocation_success_rate, 2),
        "failure_rate": round(failure_rate, 2),
        "avg_turn_latency_sec": round(root_invocation_stats["avg_turn_latency_sec"] or 0, 2),
        "avg_invocation_latency_sec": round(invocation_stats["avg_invocation_latency_sec"] or 0, 2),
        "avg_tokens_per_invocation": round(avg_tokens or 0, 2),
        "total_tokens": total_tokens,
        "cost_per_successful_task": round(cost_per_successful_task, 2),
        "artifact_generation_rate": round(artifact_generation_rate, 2),
        "event_density": round(event_density, 2),
        "throughput_per_hour": round(throughput_per_hour, 2),
    }
