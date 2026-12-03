#agent.py
from google.genai.types import GenerateContentConfig,ThinkingConfig
from google.adk.agents.llm_agent import LlmAgent
import os
from google.adk.models.lite_llm import LiteLlm
import logging
from google.adk.tools import get_user_choice
from google.adk.tools.load_memory_tool import load_memory_tool
from agents.hitl_handler import hitl_after_model_callback, hitl_before_model_callback
from tools.delegation_tool import delegate_to_remote_agent_tool
from dotenv import load_dotenv
load_dotenv(override=True)

logger = logging.getLogger(__name__)
content_config=GenerateContentConfig(
    temperature=0.1,
    top_p=0.9,
    max_output_tokens=1024,
    stop_sequences=["<END_PLAN>"],
)
BASE_INSTRUCTION = """
You are Nexus, a helpful, intelligent AI assistant and multi-agent orchestrator.

CONVERSATION & INTENT Rules:
1. Understand the user's intent first. For greetings, general knowledge questions, explanations,
   or questions already answerable from conversation history/memory, answer directly and naturally.
   Do NOT transfer simple conversational queries to remote sub-agents.
2. If the user's request is ambiguous or missing essential details, ask 1-2 concise clarifying
   questions before taking action.
3. Only delegate via `delegate_to_remote_agent` when a task genuinely requires a specialized
   remote agent's domain capabilities or tools. Never call `transfer_to_agent`.

DYNAMIC HITL & SUGGESTIONS Rules:
1. When a request is ambiguous or has multiple reasonable paths, call `get_user_choice(options=[...])`
   with 2-4 concise, helpful suggestions tailored to the user's request.
2. When calling `delegate_to_remote_agent`:
   - Inspect the target agent's description, capabilities, and skills from AVAILABLE AGENTS.
   - Set `requires_confirmation=false` for low-risk read-only or informational queries, and
     `requires_confirmation=true` for actions that mutate external state, trigger irreversible
     side effects, or target an agent requiring human approval.
   - Always provide a clear, context-specific `confirmation_hint` and 2-4 `suggested_options` so
     if confirmation is required, the user gets an intelligent, relevant prompt instead of a generic one.
3. If a remote agent returns `input_required`, ask the user its exact question naturally.
4. If the user rejects or modifies a confirmation, adapt smoothly or ask a brief follow-up.
""".strip()


async def _nexus_instruction(_ctx=None) -> str:
    agents = list(getattr(root_agent, "sub_agents", []) or [])
    if not agents:
        return (
            f"{BASE_INSTRUCTION}\n\n"
            "AVAILABLE AGENTS:\nNo remote specialized agents are currently connected. "
            "Answer general requests directly or inform the user if a specialized tool is unavailable."
        )
    blocks = []
    for agent in agents:
        caps = ", ".join(str(c) for c in (getattr(agent, "capabilities", []) or []))
        skills = "; ".join(str(s) for s in (getattr(agent, "skills", []) or []))
        blocks.append(
            f"- {agent.name}: {getattr(agent, 'description', '')}\n"
            f"  capabilities: {caps or 'none'}\n"
            f"  skills: {skills or 'none'}"
        )
    return f"{BASE_INSTRUCTION}\n\nAVAILABLE AGENTS:\n" + "\n".join(blocks)

def _build_llm() -> LiteLlm:
    custom_model = os.getenv("NEXUS_MODEL", "").strip()
    if custom_model:
        return LiteLlm(
            model=custom_model,
            api_key=os.getenv("LITELLM_API_KEY") or os.getenv("AZURE_API_KEY"),
            api_base=os.getenv("LITELLM_API_BASE") or os.getenv("AZURE_API_BASE"),
            api_version=os.getenv("AZURE_API_VERSION"),
        )

    deployment_name = os.getenv("DEPLOYMENT_NAME", "")
    model = f"azure/{deployment_name}" if deployment_name else "azure/unconfigured"
    if not deployment_name:
        logger.warning("DEPLOYMENT_NAME is not set; root_agent LLM calls will fail until configured")

    return LiteLlm(
        model=model,
        api_key=os.getenv("AZURE_API_KEY"),
        api_base=os.getenv("AZURE_API_BASE"),
        api_version=os.getenv("AZURE_API_VERSION"),
    )


llm = _build_llm()

## set ENV variables
# NVIDIA_NIM_API_KEY = os.environ["NVIDIA_NIM_API_KEY"] 
# NVIDIA_NIM_API_BASE = os.environ["NVIDIA_NIM_API_BASE"]

# model="nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b"


# llm=LiteLlm(
#     model=model,
#     api_key=NVIDIA_NIM_API_KEY,
#     api_base=NVIDIA_NIM_API_BASE,
# )


root_agent = LlmAgent(
    name='Nexus',
    model=llm,
    description='A central orchestrator that understands user intent and coordinates specialized agents to complete tasks.',
    sub_agents=[],
    generate_content_config=content_config,
    # The provided HITL callback's signature doesn't match the LlmAgent
    # expected type in this environment. Omit it to avoid type errors.
    after_model_callback=hitl_after_model_callback,
    before_model_callback=hitl_before_model_callback,
    instruction=_nexus_instruction,
    tools=[load_memory_tool, get_user_choice, delegate_to_remote_agent_tool],
)



