import os
import json
import logging
from typing import Dict, List
from bedrock_agentcore import BedrockAgentCoreApp
from strands import Agent
from strands.agent import AgentResult
from mcp_proxy_for_aws.client import aws_iam_streamablehttp_client
from strands.tools.mcp.mcp_client import MCPClient
from strands.models.openai_responses import OpenAIResponsesModel
from aws_bedrock_token_generator import provide_token

from schemas import TelegramMessageAgentInput, TelegramMessageAgentResponse
from agentcore_memory import MemoryManagementService
from memory_tools import create_long_term_memory_tool
from system_prompt import SYSTEM_PROMPT
from message_delivery_fallback import ensure_telegram_delivery

logging.basicConfig(level=logging.INFO, force=True)
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
app = BedrockAgentCoreApp()

_SRC_CODE_SHA = os.environ.get("_CODE_SHA") # For update triggering in terraform script; not for use in py file
AGENT_RUNTIME_MODEL_ID = os.environ.get("AGENT_RUNTIME_MODEL_ID")
AGENT_MEMORY_ID = os.environ.get("AGENT_MEMORY_ID")
AGENT_MEMORY_REGION = os.environ.get("AGENT_MEMORY_REGION", "us-east-1")
MAX_SHORT_TERM_MEMORY_TURNS = 10

AGENTCORE_GATEWAY_URL = os.environ.get("AGENTCORE_GATEWAY_URL") + "/mcp"
AGENTCORE_GATEWAY_REGION = os.environ.get("AGENTCORE_GATEWAY_REGION")

model: str | OpenAIResponsesModel = OpenAIResponsesModel(
    model_id=AGENT_RUNTIME_MODEL_ID,
    client_args={
        "api_key": provide_token(region="us-east-1"),
        "base_url": f"https://bedrock-mantle.us-east-1.api.aws/openai/v1",
    }
) if AGENT_RUNTIME_MODEL_ID.startswith("openai.") else AGENT_RUNTIME_MODEL_ID

memory = MemoryManagementService(
    memory_id=AGENT_MEMORY_ID,
    region=AGENT_MEMORY_REGION,
    logger=logger
)

mcp_client_factory= lambda: aws_iam_streamablehttp_client(
    endpoint=AGENTCORE_GATEWAY_URL,
    aws_region=AGENTCORE_GATEWAY_REGION,
    aws_service="bedrock-agentcore",
)

@app.entrypoint
def invoke(payload):

    if not isinstance(payload, dict):
        return _raise_error_message_generic(
            error=TypeError,
            error_msg=f"Invalid AgentCore invocation payload format, expected dict, got {type(payload)}",
            logger=logger
        )

    
    sender_id = payload.get("sender_id")
    text = payload.get("text", "")
    if not sender_id:
        return _raise_error_message_generic(
            error=ValueError,
            error_msg="sender_id field is missing from AgentCore invocation payload",
            logger=logger
        )
    if not text:
        return _raise_error_message_generic(
            error=ValueError,
            error_msg="text field is missing from AgentCore invocation payload",
            logger=logger
        )

    logger.info(f"Valid AgentCore invocation payload received from webhook Lambda:\n{json.dumps(payload)}")
    user_message = TelegramMessageAgentInput.model_validate(payload)
    system_prompt_formatted = SYSTEM_PROMPT.format(telegram_sender_id=user_message.sender_id)

    try:
        short_term_messages = memory.fetch_short_term_memories(
            sender_id=str(user_message.sender_id),
            max_turns=MAX_SHORT_TERM_MEMORY_TURNS
        )
        logger.info(f"Loaded {len(short_term_messages)} short-term memory messages")
        history_length = len(short_term_messages)

        long_term_memory_tool = create_long_term_memory_tool(
            memory=memory,
            sender_id=str(user_message.sender_id)
        )

        with MCPClient(mcp_client_factory) as mcp_client:
            router_agent_tools = [
                tool for tool in mcp_client.list_tools_sync() if tool.tool_name.startswith("router-agent-tools___")
            ]
            request_agent = Agent(
                model=model,
                system_prompt=system_prompt_formatted,
                messages=short_term_messages,
                tools=[
                    long_term_memory_tool,
                    *router_agent_tools,
                ]
            )
            response: AgentResult = request_agent(user_message.text)
            delivered_text = ensure_telegram_delivery(
                response_message=response.message,
                current_messages=request_agent.messages[history_length:],
                mcp_client=mcp_client,
                sender_id=user_message.sender_id,
            )
            logger.info("Telegram delivery confirmed for current request")

    except Exception as e:
        return _raise_error_message_generic(
            error=e,
            error_msg="Agent runtime invocation failed.",
            logger=logger
        )

    # Log raw agent response
    debug_payload = response.to_dict()
    logger.info(f"Raw agent response:\n{json.dumps(debug_payload)}")
    
    # Parse agent response to obtain message string
    agent_message_content_wrapper = response.message.get("content", [])
    error_response = _agent_response_fails_validation(agent_message_content_wrapper)
    if error_response and isinstance(error_response, TelegramMessageAgentResponse):
        return error_response.model_dump()

    agent_message_content = delivered_text
    error_response = _agent_response_fails_validation(agent_message_content)
    if error_response and isinstance(error_response, TelegramMessageAgentResponse):
        return error_response.model_dump()
    
    agent_response = TelegramMessageAgentResponse(
        text = agent_message_content
    )

    memory.add_memory_event(user_query=user_message, agent_response=agent_response)

    return agent_response.model_dump()


if __name__ == "__main__":
    app.run()


def _agent_response_fails_validation(response: List | Dict) -> TelegramMessageAgentResponse | None:
    if len(response) == 0:
        response_validation_error_message = "Agent runtime returned an empty response."
        logger.error(response_validation_error_message)
        return TelegramMessageAgentResponse(
            text = response_validation_error_message
        )
    return None


def _raise_error_message_generic(
    error: BaseException | type[BaseException],
    error_msg: str, 
    logger: logging.Logger
) -> Dict:
    if isinstance(error, BaseException):
        logger.exception(error_msg)
    else:
        logger.error(error_msg)
    return TelegramMessageAgentResponse(
        text = error_msg
    ).model_dump()
