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
        The actual text confirmed as delivered to the current Telegram chat.
        Successful model tool calls are read from their input arguments, in order.
        Fallback text is read from final assistant text blocks and trimmed.
        Text is preserved without interpreting model-specific tags.

    Raises:
        ValueError: No usable fallback text exists.
        RuntimeError: Delivery is unconfirmed or the delivered text cannot be found.
        Exception: The MCP client may also raise connection or tool-call errors.
    """
    # Read standard text blocks only; ignore reasoning, tool, and other blocks.
    text = "\n".join(
        block["text"]
        for block in response_message.get("content", [])
        if isinstance(block.get("text"), str)
    ).strip()

    # Collect this invocation's delivery calls using their Gateway-qualified name.
    attempts = [
        block["toolUse"]
        for message in current_messages
        for block in message.get("content", [])
        if block.get("toolUse", {}).get("name") == TELEGRAM_TOOL
    ]
    if attempts:
        # Check only results belonging to this invocation's delivery attempts.
        attempt_ids = {attempt["toolUseId"] for attempt in attempts}
        results = [
            block["toolResult"]
            for message in current_messages
            for block in message.get("content", [])
            if block.get("toolResult", {}).get("toolUseId") in attempt_ids
        ]
        accepted_ids = {
            result["toolUseId"] for result in results if _telegram_accepted(result)
        }
        if not accepted_ids:
            raise RuntimeError("Telegram delivery was attempted but not confirmed")

        # Final model text may be empty or only say "Message delivered". The
        # confirmed tool arguments contain what the user actually received.
        delivered_messages = []
        for attempt in attempts:
            if attempt["toolUseId"] not in accepted_ids:
                continue
            arguments = attempt.get("input", {})
            delivered_text = arguments.get("text")
            if str(arguments.get("sender_id")) != str(sender_id):
                raise RuntimeError("Confirmed Telegram delivery was for a different chat")
            if not isinstance(delivered_text, str) or not delivered_text.strip():
                raise RuntimeError("Confirmed Telegram delivery has no usable message text")
            delivered_messages.append(delivered_text)

        # Telegram already accepted these messages; do not send them again.
        return "\n".join(delivered_messages)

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
