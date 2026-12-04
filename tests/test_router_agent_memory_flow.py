import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, Mock, call

import pytest


@pytest.fixture
def router_agent(monkeypatch):
    """
    Load the real runtime entry point with external services mocked.
    Keep the real delivery fallback so tool-only replies exercise its integration.
    """
    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(repo_root / "src" / "shared"))
    monkeypatch.syspath_prepend(str(repo_root / "src" / "agentcore" / "router_agent"))
    from message_delivery_fallback import TELEGRAM_TOOL

    monkeypatch.setenv("AGENT_RUNTIME_MODEL_ID", "test-model")
    monkeypatch.setenv("AGENTCORE_GATEWAY_URL", "https://gateway.example.com")

    memory = Mock()
    memory.fetch_conversation_history.return_value = [
        {"role": "user", "content": [{"text": "Previous question"}]},
        {"role": "assistant", "content": [{"text": "Previous answer"}]}
    ]
    app = Mock()
    app.entrypoint.side_effect = lambda function: function
    client = MagicMock()
    client.list_tools_sync.return_value = []
    response = Mock(message={"content": []})
    response.to_dict.return_value = {"message": response.message}
    request_agent = Mock(return_value=response)
    request_agent.messages = [
        *memory.fetch_conversation_history.return_value,
        {"role": "user", "content": [{"text": "Remember: Thursday at 9 pm"}]},
        {"role": "assistant", "content": [{"toolUse": {
            "name": TELEGRAM_TOOL,
            "toolUseId": "ack-1",
            "input": {"text": "Noted: Thursday at 9 pm", "sender_id": 123}
        }}]},
        {"role": "user", "content": [{"toolResult": {
            "toolUseId": "ack-1",
            "content": [{"json": {"ok": True}}]
        }}]}
    ]
    agent_factory = Mock(return_value=request_agent)

    # Patch import boundaries without initializing live clients or credentials.
    modules = {
        "bedrock_agentcore": {"BedrockAgentCoreApp": Mock(return_value=app)},
        "agentcore_memory": {"MemoryManagementService": Mock(return_value=memory)},
        "memory_tools": {"create_long_term_memory_tool": Mock()},
        "mcp_proxy_for_aws": {},
        "mcp_proxy_for_aws.client": {"aws_iam_streamablehttp_client": Mock()},
        "aws_bedrock_token_generator": {"provide_token": Mock()}
    }
    for name, attributes in modules.items():
        module = ModuleType(name)
        for key, value in attributes.items():
            setattr(module, key, value)
        monkeypatch.setitem(sys.modules, name, module)

    import strands
    from strands.tools.mcp import mcp_client

    monkeypatch.setattr(strands, "Agent", agent_factory)
    client_factory = Mock()
    client_factory.return_value.__enter__ = Mock(return_value=client)
    client_factory.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(mcp_client, "MCPClient", client_factory)

    spec = importlib.util.spec_from_file_location(
        "router_agent_under_test", repo_root / "src" / "agentcore" / "router_agent" / "agent.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    order = Mock()
    order.attach_mock(memory, "memory")
    order.attach_mock(agent_factory, "agent_factory")
    order.attach_mock(request_agent, "request_agent")
    return module, memory, request_agent, agent_factory, client, order


def make_payload():
    return {"sender_id": "123", "text": "Remember: Thursday at 9 pm", "date": "05122026"}


@pytest.mark.parametrize("final_content", [[], [{"text": "Message delivered!"}]])
def test_tool_only_reply_stores_user_first_and_actual_delivered_text(router_agent, final_content):
    module, memory, request_agent, agent_factory, client, order = router_agent
    request_agent.return_value.message = {"content": final_content}

    assert module.invoke(make_payload()) == {"text": "Noted: Thursday at 9 pm"}

    assert memory.add_memory_event.call_args_list == [
        call(sender_id="123", text="Remember: Thursday at 9 pm", role="USER"),
        call(sender_id="123", text="Noted: Thursday at 9 pm", role="ASSISTANT")
    ]
    calls = order.mock_calls
    assert calls.index(call.memory.fetch_conversation_history(sender_id="123", max_user_messages=10)) < (
        calls.index(call.memory.add_memory_event(sender_id="123", text="Remember: Thursday at 9 pm", role="USER"))
    )
    assert calls.index(call.memory.add_memory_event(sender_id="123", text="Remember: Thursday at 9 pm", role="USER")) < (
        calls.index(call.request_agent("Remember: Thursday at 9 pm"))
    )
    assert "Remember: Thursday at 9 pm" not in json.dumps(agent_factory.call_args.kwargs["messages"])
    client.call_tool_sync.assert_not_called()


def test_generation_failure_keeps_user_message_without_an_assistant_event(router_agent):
    module, memory, request_agent, agent_factory, client, order = router_agent
    request_agent.side_effect = RuntimeError("Model unavailable")

    assert module.invoke(make_payload()) == {"text": "Agent runtime invocation failed."}

    memory.add_memory_event.assert_called_once_with(
        sender_id="123", text="Remember: Thursday at 9 pm", role="USER"
    )


def test_failed_user_write_stops_generation_and_acknowledgement(router_agent, caplog):
    module, memory, request_agent, agent_factory, client, order = router_agent
    memory.add_memory_event.side_effect = RuntimeError("Memory write failed")

    assert module.invoke(make_payload()) == {"text": "Agent runtime invocation failed."}

    agent_factory.assert_not_called()
    request_agent.assert_not_called()
    client.call_tool_sync.assert_not_called()
    assert "Memory write failed" in caplog.text


def test_failed_delivery_keeps_user_message_without_storing_a_false_reply(router_agent):
    module, memory, request_agent, agent_factory, client, order = router_agent
    request_agent.messages[-1]["content"][0]["toolResult"]["content"] = [{"json": {"ok": False}}]

    assert module.invoke(make_payload()) == {"text": "Agent runtime invocation failed."}

    memory.add_memory_event.assert_called_once_with(
        sender_id="123", text="Remember: Thursday at 9 pm", role="USER"
    )
    client.call_tool_sync.assert_not_called()


def test_fallback_delivery_stores_the_sent_text(router_agent):
    module, memory, request_agent, agent_factory, client, order = router_agent
    request_agent.messages = memory.fetch_conversation_history.return_value.copy()
    request_agent.return_value.message = {"content": [{"text": "  Actual fallback answer  "}]}
    client.call_tool_sync.return_value = {"content": [{"json": {"ok": True}}]}

    assert module.invoke(make_payload()) == {"text": "Actual fallback answer"}

    assert memory.add_memory_event.call_args_list == [
        call(sender_id="123", text="Remember: Thursday at 9 pm", role="USER"),
        call(sender_id="123", text="Actual fallback answer", role="ASSISTANT")
    ]
    client.call_tool_sync.assert_called_once()
