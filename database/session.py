from sqlalchemy.ext.asyncio import async_sessionmaker

from database.engine import engine

if engine is not None:
    AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False)
else:
    def AsyncSessionLocal(*_args, **_kwargs):
        raise RuntimeError(
            "PostgreSQL is required for SQL-backed orchestration tables "
            "(AgentRegistry, WorkflowService, AgentInvocation, Artifact). "
            "Configure DATABASE_URL or set DBMODE=postgres."
        )
