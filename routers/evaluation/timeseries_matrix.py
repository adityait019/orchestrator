from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.deps import verify_admin_token
from database.models import AgentInvocation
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
# 17. Evaluation - Time Series Metrics
# GET /admin/evaluation/timeseries
# -------------------------------------------------------------------
@router.get("/timeseries")
async def get_timeseries_metrics(
    db: Annotated[AsyncSession, Depends(get_db)],
    _: Annotated[None, Depends(verify_admin_token)],
    metric: Annotated[str, Query(pattern="^(success_rate|latency|tokens|invocations)$")] = "success_rate",
    interval: Annotated[str, Query(pattern="^(hour|day)$")] = "hour",
):
    # A conversation can stay active for days; invocation timestamps represent
    # the actual prompt/agent execution time for evaluation.
    bucket = func.date_trunc(interval, AgentInvocation.started_at).label("bucket")

    if metric == "success_rate":
        query = (
            select(
                bucket,
                (
                    func.coalesce(
                        func.sum(
                            case(
                                (AgentInvocation.status == "completed", 1),
                                else_=0,
                            )
                        ),
                        0,
                    )
                    * 100.0
                    / func.nullif(
                        func.sum(
                            case(
                                (AgentInvocation.status.in_(["completed", "failed"]), 1),
                                else_=0,
                            )
                        ),
                        0,
                    )
                ).label("value"),
            )
            .where(AgentInvocation.parent_invocation_id.is_(None))
            .group_by(bucket)
        )
    elif metric == "latency":
        query = (
            select(
                bucket,
                func.avg(
                    func.extract(
                        "epoch",
                        AgentInvocation.completed_at - AgentInvocation.started_at,
                    )
                ).label("value"),
            )
            .where(AgentInvocation.parent_invocation_id.is_(None))
            .group_by(bucket)
        )
    elif metric == "tokens":
        query = (
            select(
                bucket,
                func.coalesce(
                    func.sum(AgentInvocation.total_tokens),
                    0,
                ).label("value"),
            )
            .group_by(bucket)
        )
    elif metric == "invocations":
        query = (
            select(
                bucket,
                func.count(AgentInvocation.id).label("value"),
            )
            .group_by(bucket)
        )
    else:
        raise HTTPException(status_code=400, detail="Invalid metric")

    result = await db.execute(query.order_by(bucket))
    rows = result.mappings().all()

    data = [
        {
            "timestamp": row["bucket"],
            "value": round(row["value"] or 0, 2),
        }
        for row in rows
    ]

    return {
        "metric": metric,
        "interval": interval,
        "data": data,
    }
