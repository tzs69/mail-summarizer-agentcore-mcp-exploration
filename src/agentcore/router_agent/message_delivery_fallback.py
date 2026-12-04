import json
import uuid

from typing import Any, Dict, List, TYPE_CHECKING

if TYPE_CHECKING:
    from strands.tools.mcp.mcp_client import MCPClient


TELEGRAM_TOOL = "router-agent-tools___send_telegram_message"


# =======================================================================
#   DELIVERY RESULT VALIDATION
# =======================================================================


def _telegram_accepted(value: Any) -> bool:
    """
    Recursively inspect a send_telegram_message tool result for an explicit ok=True value.
    MCP results may wrap the Telegram response in content blocks or JSON strings.

    Args:
        value: A tool result, nested content block, or JSON-encoded response.

    Returns:
        True when a nested Telegram response confirms acceptance. Error wrappers,
        malformed JSON, unsupported values, and unconfirmed results return False.
    """
    # Decode JSON strings before inspecting the nested response.
    if isinstance(value, str):
        try:
            return _telegram_accepted(json.loads(value))
        except (ValueError, TypeError):
            return False
    if isinstance(value, list):
        return any(_telegram_accepted(item) for item in value)
    if isinstance(value, dict):
        # A failed tool result must not be treated as a successful delivery.
        if value.get("isError") or value.get("status") == "error":
            return False
        if "ok" in value:
            return value["ok"] is True
        # Unwrap only the content fields used by MCP and the Telegram tool.
        return any(
            _telegram_accepted(value[key])
            for key in ("content", "text", "json", "structuredContent")
            if key in value
        )
    return False


# =======================================================================
#   TELEGRAM DELIVERY
# =======================================================================


def ensure_telegram_delivery(
    response_message: Dict,
    current_messages: List[Dict],
    mcp_client: "MCPClient",
    sender_id: str | int
) -> str:
    """
    Confirm the model's Telegram message delivery or send its reply through the MCP tool.
    An existing delivery attempt is never repeated by this fallback, even when
    its result is missing or failed, because that could send a duplicate message.

    Args:
        response_message: The model's final assistant message and content blocks.
        current_messages: Messages from this invocation only, excluding history.
        mcp_client: An open MCP client connected to the AgentCore Gateway.
        sender_id: The validated Telegram chat ID for the current request.

    Returns:
        The final assistant text blocks joined with newlines and trimmed.
        Text content is preserved without interpreting model-specific tags.
        When the model already sent a message, this may differ from the tool's
        actual message text; the fallback does not send this returned text again.

    Raises:
        ValueError: No usable fallback text exists.
        RuntimeError: A delivery attempt does not confirm Telegram acceptance.
        Exception: The MCP client may also raise connection or tool-call errors.
    """
    # Read standard text blocks only; ignore reasoning, tool, and other blocks.
    text = "\n".join(
        block["text"]
        for block in response_message.get("content", [])
        if isinstance(block.get("text"), str)
    ).strip()

    # Match tool calls by their Gateway-qualified name and collect their IDs.
    attempts = {
        block["toolUse"]["toolUseId"]
        for message in current_messages
        for block in message.get("content", [])
        if block.get("toolUse", {}).get("name") == TELEGRAM_TOOL
    }
    if attempts:
        # Check only results belonging to this invocation's delivery attempts.
        results = [
            block["toolResult"]
            for message in current_messages
            for block in message.get("content", [])
            if block.get("toolResult", {}).get("toolUseId") in attempts
        ]
        if not any(_telegram_accepted(result) for result in results):
            raise RuntimeError("Telegram delivery was attempted but not confirmed")
        # Telegram already accepted a message; do not send another one.
        return text

    # Reject empty replies before sending anything.
    if not text:
        raise ValueError("Agent produced no usable Telegram reply")
    # The model skipped delivery, so call the same Gateway tool directly.
    result = mcp_client.call_tool_sync(
        tool_use_id=str(uuid.uuid4()),
        name=TELEGRAM_TOOL,
        arguments={"text": text, "sender_id": int(sender_id)},
    )
    # A completed MCP request alone does not prove Telegram accepted the message.
    if not _telegram_accepted(result):
        raise RuntimeError("Telegram fallback delivery was not confirmed")
    return text
