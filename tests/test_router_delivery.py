import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "agentcore" / "router_agent"))
from message_delivery_fallback import TELEGRAM_TOOL, ensure_telegram_delivery


def test_skipped_tool_sends_visible_reply_to_current_chat():
    client = Mock()
    client.call_tool_sync.return_value = {
        "status": "success",
        "content": [{"text": json.dumps({"content": json.dumps({"ok": True})})}],
    }
    text = ensure_telegram_delivery(
        {"content": [{"text": "Hello!"}]},
        [], client, "123",
    )
    assert text == "Hello!"
    client.call_tool_sync.assert_called_once()
    assert client.call_tool_sync.call_args.kwargs["name"] == TELEGRAM_TOOL
    assert client.call_tool_sync.call_args.kwargs["arguments"] == {"text": "Hello!", "sender_id": 123}


@pytest.mark.parametrize("accepted", [True, False])
def test_existing_delivery_attempt_is_never_duplicated(accepted):
    client = Mock()
    messages = [
        {"content": [{"toolUse": {
            "name": TELEGRAM_TOOL,
            "toolUseId": "send-1",
            "input": {"text": "Actual acknowledgement", "sender_id": 123}
        }}]},
        {"content": [{"toolResult": {"toolUseId": "send-1", "status": "success", "content": [{"json": {"ok": accepted}}]}}]},
    ]
    if accepted:
        assert ensure_telegram_delivery({"content": [{"text": "Done"}]}, messages, client, "123") == "Actual acknowledgement"
    else:
        with pytest.raises(RuntimeError, match="not confirmed"):
            ensure_telegram_delivery({"content": [{"text": "Done"}]}, messages, client, "123")
    client.call_tool_sync.assert_not_called()


def test_failed_fallback_is_not_reported_as_delivered():
    client = Mock()
    client.call_tool_sync.return_value = {"content": [{"json": {"ok": False}}]}
    with pytest.raises(RuntimeError, match="not confirmed"):
        ensure_telegram_delivery({"content": [{"text": "Hello"}]}, [], client, "123")


@pytest.mark.parametrize("content", [[], [{"text": "  \n  "}], [{"reasoningContent": {"reasoningText": {"text": "reasoning"}}}]])
def test_missing_visible_text_is_not_sent(content):
    client = Mock()
    with pytest.raises(ValueError):
        ensure_telegram_delivery({"content": content}, [], client, "123")
    client.call_tool_sync.assert_not_called()


@pytest.mark.parametrize("text", [
    "Use <response> and </response> in your XML.",
    "<thinking>Example text</thinking><response>Hello!</response>",
    "An opening tag looks like <thinking>",
])
def test_text_tags_are_preserved_without_model_specific_parsing(text):
    client = Mock()
    client.call_tool_sync.return_value = {"content": [{"json": {"ok": True}}]}

    assert ensure_telegram_delivery({"content": [{"text": text}]}, [], client, "123") == text
    assert client.call_tool_sync.call_args.kwargs["arguments"]["text"] == text


def test_only_standard_text_blocks_are_delivered_in_order():
    client = Mock()
    client.call_tool_sync.return_value = {"content": [{"json": {"ok": True}}]}
    content = [
        {"reasoningContent": {"reasoningText": {"text": "reasoning"}}},
        {"text": "First paragraph"},
        {"toolUse": {"name": "another_tool", "toolUseId": "other-1"}},
        {"text": None},
        {"text": "Second paragraph"},
    ]

    text = ensure_telegram_delivery({"content": content}, [], client, "123")

    assert text == "First paragraph\nSecond paragraph"
    assert client.call_tool_sync.call_args.kwargs["arguments"]["text"] == text


@pytest.mark.parametrize("result_blocks", [
    [],
    [{"toolResult": {
        "toolUseId": "unrelated-call",
        "content": [{"json": {"ok": True}}]
    }}],
])
def test_unconfirmed_existing_attempt_does_not_trigger_another_send(result_blocks):
    client = Mock()
    messages = [
        {"content": [{"toolUse": {"name": TELEGRAM_TOOL, "toolUseId": "send-1"}}]},
        {"content": result_blocks}
    ]

    with pytest.raises(RuntimeError, match="attempted but not confirmed"):
        ensure_telegram_delivery({"content": [{"text": "Hello"}]}, messages, client, "123")

    client.call_tool_sync.assert_not_called()


@pytest.mark.parametrize("result", [
    {"isError": True, "content": [{"json": {"ok": True}}]},
    {"status": "error", "content": [{"json": {"ok": True}}]},
    {"content": [{"text": "not JSON"}]},
    {"content": [{"json": {"ok": "true"}}]},
    {"status": "success", "content": []}
])
def test_mcp_success_or_nested_content_without_acceptance_is_not_enough(result):
    client = Mock()
    client.call_tool_sync.return_value = result

    with pytest.raises(RuntimeError, match="fallback delivery was not confirmed"):
        ensure_telegram_delivery({"content": [{"text": "Hello"}]}, [], client, "123")

    client.call_tool_sync.assert_called_once()


def test_tool_call_exception_propagates_without_retry():
    client = Mock()
    client.call_tool_sync.side_effect = TimeoutError("Delivery outcome unknown")

    with pytest.raises(TimeoutError, match="Delivery outcome unknown"):
        ensure_telegram_delivery({"content": [{"text": "Hello"}]}, [], client, "123")

    client.call_tool_sync.assert_called_once()


def test_only_successful_deliveries_are_returned_in_call_order():
    client = Mock()
    messages = []
    for tool_id, text, accepted in [("1", "First", True), ("2", "Failed", False), ("3", "Last", True)]:
        messages.extend([
            {"content": [{"toolUse": {
                "name": TELEGRAM_TOOL,
                "toolUseId": tool_id,
                "input": {"text": text, "sender_id": 123}
            }}]},
            {"content": [{"toolResult": {
                "toolUseId": tool_id,
                "content": [{"json": {"ok": accepted}}]
            }}]}
        ])

    assert ensure_telegram_delivery({"content": []}, messages, client, "123") == "First\nLast"
    client.call_tool_sync.assert_not_called()


@pytest.mark.parametrize("arguments", [
    {"text": "Hello", "sender_id": 999},
    {"text": "", "sender_id": 123}
])
def test_wrong_chat_or_missing_tool_text_is_not_stored_as_a_reply(arguments):
    client = Mock()
    messages = [
        {"content": [{"toolUse": {
            "name": TELEGRAM_TOOL, "toolUseId": "send-1", "input": arguments
        }}]},
        {"content": [{"toolResult": {
            "toolUseId": "send-1", "content": [{"json": {"ok": True}}]
        }}]}
    ]

    with pytest.raises(RuntimeError):
        ensure_telegram_delivery({"content": [{"text": "Done"}]}, messages, client, "123")

    client.call_tool_sync.assert_not_called()
