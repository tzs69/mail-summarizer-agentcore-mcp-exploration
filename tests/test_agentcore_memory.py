import importlib
import logging
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest


def make_memory_event(*messages):
    return {"payload": [{"conversational": message} for message in messages]}


@pytest.fixture
def memory_service(monkeypatch):
    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(repo_root / "src" / "shared"))

    memory_client = Mock()
    memory_module = ModuleType("bedrock_agentcore.memory")
    memory_module.MemoryClient = Mock(return_value=memory_client)
    agentcore_module = ModuleType("bedrock_agentcore")
    agentcore_module.memory = memory_module
    monkeypatch.setitem(sys.modules, "bedrock_agentcore", agentcore_module)
    monkeypatch.setitem(sys.modules, "bedrock_agentcore.memory", memory_module)

    import agentcore_memory

    module = importlib.reload(agentcore_memory)
    service = module.MemoryManagementService(
        memory_id="memory-id",
        region="us-east-1",
        logger=logging.getLogger(__name__)
    )
    return service, memory_client


def test_retrieve_relevant_memories_formats_extracted_text(memory_service):
    service, client = memory_service
    client.retrieve_memories.return_value = [
        {"content": {"text": "TZS prefers concise answers."}, "score": 0.95},
        {"content": {"text": "TZS uses OCBC."}, "score": 0.82},
        {"content": {}},
        "invalid",
    ]

    result = service.retrieve_relevant_memories(
        sender_id="123",
        query="banking preferences",
        top_k=3
    )

    assert result == "1) TZS prefers concise answers.\n2) TZS uses OCBC."
    client.retrieve_memories.assert_called_once_with(
        memory_id="memory-id",
        namespace_path="/actor/123",
        query="banking preferences",
        top_k=3
    )


@pytest.mark.parametrize(
    ("sender_id", "query", "top_k"),
    [("", "query", 1), ("123", "", 1), ("123", "query", 0), ("123", "query", True)]
)
def test_retrieve_relevant_memories_rejects_invalid_arguments(
    memory_service,
    sender_id,
    query,
    top_k
):
    service, client = memory_service

    assert service.retrieve_relevant_memories(sender_id, query, top_k) == ""
    client.retrieve_memories.assert_not_called()


def test_fetch_conversation_history_ignores_unsupported_or_empty_messages(memory_service):
    service, client = memory_service
    client.gmdp_client.list_events.return_value = {"events": [make_memory_event(
        {"role": "TOOL", "content": {"text": "Tool output"}},
        {"role": "USER", "content": {"text": ""}},
        {"role": "ASSISTANT", "content": {"text": "Usable answer"}},
    )]}

    assert service.fetch_conversation_history("123", 1) == [
        {"role": "assistant", "content": [{"text": "Usable answer"}]}
    ]


@pytest.mark.parametrize(
    ("sender_id", "max_user_messages"),
    [("", 1), (None, 1), ("123", 0), ("123", "1")]
)
def test_fetch_conversation_history_rejects_invalid_arguments(
    memory_service,
    sender_id,
    max_user_messages
):
    service, client = memory_service

    assert service.fetch_conversation_history(sender_id, max_user_messages) == []
    client.gmdp_client.list_events.assert_not_called()


def test_split_events_preserve_user_assistant_order_across_pages(memory_service):
    service, client = memory_service
    client.gmdp_client.list_events.side_effect = [
        {"events": [
            make_memory_event({"role": "ASSISTANT", "content": {"text": "Newest answer"}})
        ], "nextToken": "next-page"},
        {"events": [
            make_memory_event({"role": "USER", "content": {"text": "Newest question"}}),
            make_memory_event({"role": "USER", "content": {"text": "Older question"}},
                              {"role": "ASSISTANT", "content": {"text": "Older answer"}}),
            make_memory_event({"role": "USER", "content": {"text": "Outside window"}})
        ]}
    ]

    assert service.fetch_conversation_history("123", 2) == [
        {"role": "user", "content": [{"text": "Older question"}]},
        {"role": "assistant", "content": [{"text": "Older answer"}]},
        {"role": "user", "content": [{"text": "Newest question"}]},
        {"role": "assistant", "content": [{"text": "Newest answer"}]}
    ]
    assert client.gmdp_client.list_events.call_count == 2
    assert client.gmdp_client.list_events.call_args.kwargs["nextToken"] == "next-page"


def test_user_message_without_reply_remains_in_history(memory_service):
    service, client = memory_service
    client.gmdp_client.list_events.return_value = {"events": [make_memory_event(
        {"role": "USER", "content": {"text": "Remember the deployment window"}}
    )]}

    assert service.fetch_conversation_history("123", 1) == [
        {"role": "user", "content": [{"text": "Remember the deployment window"}]}
    ]


@pytest.mark.parametrize(("storage_format", "missing_reply"), [
    ("paired", False),
    ("separate", False),
    ("mixed", True)
])
def test_history_limit_counts_user_messages_independently_of_event_count(
    memory_service,
    storage_format,
    missing_reply
):
    service, client = memory_service
    events = []
    expected = []
    for index in range(12):
        user = {"role": "USER", "content": {"text": f"Question {index}"}}
        assistant = {"role": "ASSISTANT", "content": {"text": f"Answer {index}"}}
        messages = [user] if missing_reply and index == 5 else [user, assistant]

        if storage_format == "paired" or (storage_format == "mixed" and index % 2 == 0):
            events.append(make_memory_event(*messages))
        else:
            events.extend(make_memory_event(message) for message in messages)

        if index >= 2:
            expected.extend({
                "role": message["role"].lower(),
                "content": [{"text": message["content"]["text"]}]
            } for message in messages)

    client.gmdp_client.list_events.return_value = {"events": list(reversed(events))}

    history = service.fetch_conversation_history(sender_id="123", max_user_messages=10)

    assert history == expected
    assert sum(message["role"] == "user" for message in history) == 10
    assert len(history) == (19 if missing_reply else 20)


def test_invalid_user_text_does_not_consume_the_history_limit(memory_service):
    service, client = memory_service
    client.gmdp_client.list_events.return_value = {"events": [
        make_memory_event({"role": "USER", "content": {"text": 123}}),
        make_memory_event({"role": "USER", "content": {"text": "  "}}),
        make_memory_event({"role": "USER", "content": {"text": "Valid question"}})
    ]}

    assert service.fetch_conversation_history("123", 1) == [
        {"role": "user", "content": [{"text": "Valid question"}]}
    ]


@pytest.mark.parametrize("role", ["USER", "ASSISTANT"])
def test_add_memory_event_persists_each_role_independently(memory_service, role):
    service, client = memory_service

    service.add_memory_event(sender_id="123", text="Actual message", role=role)

    client.create_event.assert_called_once_with(
        memory_id="memory-id",
        actor_id="123",
        session_id="telegram_123",
        messages=[("Actual message", role)]
    )


def test_memory_write_failure_is_logged_and_propagated(memory_service, caplog):
    service, client = memory_service
    client.create_event.side_effect = RuntimeError("Memory unavailable")

    with pytest.raises(RuntimeError, match="Memory unavailable"):
        service.add_memory_event(sender_id="123", text="Remember this", role="USER")

    assert "Failed to create USER memory event" in caplog.text
