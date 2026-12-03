from google.adk.apps.app import App, ResumabilityConfig
from google.adk.runners import Runner

from agents.agent import root_agent
from core.config import APP_NAME


def create_runner(session_service, memory_service):
    app = App(
        name=APP_NAME,
        root_agent=root_agent,
        resumability_config=ResumabilityConfig(is_resumable=True),
    )
    return Runner(
        app=app,
        session_service=session_service,
        memory_service=memory_service,
    )
