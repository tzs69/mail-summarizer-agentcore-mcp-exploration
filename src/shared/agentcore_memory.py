import logging
from typing import Any, Dict, List
from bedrock_agentcore.memory import MemoryClient


class MemoryManagementService:
    def __init__(self, memory_id: str, region: str, logger: logging.Logger):
        self.memory_id = memory_id
        self.__memory_client: MemoryClient = MemoryClient(region_name=region)
        self.logger = logger

    def retrieve_relevant_memories(
        self,
        sender_id: str,
        query: str,
        top_k: int = 5
    ) -> str:
        """
        Perform semantic retrieval of extracted long-term memory records.

        Sample retrieval response obj:
        [ 
            { 
                "content": { ... },
                "createdAt": number,
                "memoryRecordId": "string",
                "memoryStrategyId": "string",
                "metadata": { 
                    "string" : { ... }
                },
                "namespaces": [ "string" ],
                "score": number
            }, 
            { 
            ...
        ]
        """
        if not isinstance(sender_id, str) or len(sender_id) == 0:
            self.logger.warning("Invalid sender_id, long-term memory retrieval aborted")
            return ""
        if not isinstance(query, str) or len(query.strip()) == 0:
            self.logger.warning("Invalid query, long-term memory retrieval aborted")
            return ""
        if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k <= 0:
            self.logger.warning("Invalid top_k, long-term memory retrieval aborted")
            return ""

        try:
            retrieve_response: List[Dict[str, Any]] = self.__memory_client.retrieve_memories(
                memory_id=self.memory_id,
                namespace_path=f"/actor/{sender_id}",
                query=query,
                top_k=top_k,
            )
        except Exception as e:
            self.logger.exception(f"{type(e).__name__}: Failed to retrieve relevant memories.")
            return ""

        if not isinstance(retrieve_response, list):
            self.logger.error(f"Invalid memory retrieval response format, expected list, got {type(retrieve_response)}")
            return ""
        
        if len(retrieve_response) == 0:
            self.logger.info("Memory retrieval returned empty results list")
            return ""
        
        relevant_memories = []
        for memory_record in retrieve_response:
            if not isinstance(memory_record, dict):
                continue

            content = memory_record.get("content", {})
            if not isinstance(content, dict):
                continue

            text = content.get("text", "")
            if isinstance(text, str) and len(text) > 0:
                relevant_memories.append(text)

        if len(relevant_memories) == 0:
            self.logger.warning("Memory retrieval response contained no usable content fields")
            return ""
        
        relevant_memories_ranked = [
            f"{i}) {memory_content}"
            for i, memory_content in enumerate(relevant_memories, start=1)
        ]
        return "\n".join(relevant_memories_ranked)


    def fetch_conversation_history(self, sender_id: str, max_user_messages: int) -> List[Dict[str, Any]]:
        """
        Load recent user messages and their following replies for Strands.
        User and assistant messages may be stored in separate events. Older
        paired events are also supported, preserving their payload order.

        Args:
            sender_id: Telegram sender/chat ID used as the memory actor.
            max_user_messages: Maximum number of previous user messages to load.
                Include the assistant replies that follow those messages. This
                limits user messages, not stored events or total message count.

        Returns:
            Strands messages with role and content fields, oldest first.
            Returns an empty list when no history exists or retrieval fails.
        """
        if not isinstance(sender_id, str) or len(sender_id) <= 0:
            self.logger.warning("Invalid sender_id (must be a non-empty string), conversation history fetch aborted")
            return []
        if not isinstance(max_user_messages, int) or isinstance(max_user_messages, bool) or max_user_messages <= 0:
            self.logger.warning("Invalid max_user_messages (must be an int > 0), conversation history fetch aborted")
            return []

        try:
            # AgentCore lists newest events first. Read back to the oldest
            # required user message, including any newer assistant-only events.
            events = []
            user_message_count = 0
            next_token = None
            while user_message_count < max_user_messages:
                params = {
                    "memoryId": self.memory_id,
                    "actorId": sender_id,
                    "sessionId": self._get_session_id(sender_id),
                    "includePayloads": True,
                    "maxResults": 100
                }
                if next_token:
                    params["nextToken"] = next_token

                response = self.__memory_client.gmdp_client.list_events(**params)
                for event in response.get("events", []):
                    events.append(event)
                    for item in event.get("payload", []):
                        message = item.get("conversational", {})
                        text = message.get("content", {}).get("text")
                        if message.get("role") == "USER" and isinstance(text, str) and text.strip():
                            user_message_count += 1
                    if user_message_count >= max_user_messages:
                        break

                next_token = response.get("nextToken")
                if not next_token:
                    break

            if len(events) == 0:
                self.logger.info("Conversation history fetch returned empty results list")
                return []

            # Reverse event order only; paired payloads already have user-first order.
            event_messages = [
                [item["conversational"] for item in event.get("payload", []) if "conversational" in item]
                for event in events
            ]
            messages = self._to_strands_messages(event_messages)

            # One event can contain several user messages; keep at most max_user_messages.
            user_indices = [i for i, message in enumerate(messages) if message["role"] == "user"]
            if user_indices:
                messages = messages[user_indices[-max_user_messages]:]

            if len(messages) == 0:
                self.logger.warning("Conversation history fetch response contained no usable messages")
            return messages
        except Exception as e:
            self.logger.exception(f"{type(e).__name__}: Failed to fetch conversation history")
            return []


    def add_memory_event(
        self,
        sender_id: str,
        text: str,
        role: str
    ) -> None:
        """
        Persist one conversation message independently of the other role.
        Save USER messages before generation and ASSISTANT messages only after
        Telegram confirms delivery. Long-term extraction happens asynchronously.

        Args:
            sender_id: Validated Telegram sender/chat ID for the memory actor.
            text: User input or the actual assistant text delivered to Telegram.
            role: USER or ASSISTANT.

        Raises:
            ValueError: The sender, text, or role is invalid.
            Exception: Memory write errors are logged and propagated to the caller.
        """
        if not isinstance(sender_id, str) or not sender_id:
            raise ValueError("Invalid sender_id, memory event creation aborted")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Invalid text, memory event creation aborted")
        if role not in {"USER", "ASSISTANT"}:
            raise ValueError("Invalid role, expected USER or ASSISTANT")

        try:
            self.__memory_client.create_event(
                memory_id = self.memory_id,
                actor_id = sender_id,
                session_id = self._get_session_id(sender_id),
                messages = [(text, role)]
            )
            self.logger.info(f"Persisted {role} message to conversation memory")
        except Exception as e:
            self.logger.exception(f"{type(e).__name__}: Failed to create {role} memory event")
            raise


    def _get_session_id(self, sender_id: str):
        return f"telegram_{sender_id}"


    def _to_strands_messages(
        self,
        event_messages: List[List[Dict[str, Any]]]
    ) -> List[Dict[str, Any]]:
        """
        Convert newest-first event payloads to chronological Strands messages.
        Preserve payload order within each event so older paired messages remain
        user-first, while separately stored messages follow event chronology.
        """
        messages: List[Dict[str, Any]] = []

        # AgentCore returns the latest event first; Strands expects chronological history.
        for payload_messages in reversed(event_messages):
            if not isinstance(payload_messages, list):
                continue

            for item in payload_messages:
                if not isinstance(item, dict):
                    continue

                role = item.get("role", "")
                content = item.get("content", {})
                if not isinstance(role, str) or not isinstance(content, dict):
                    continue

                text = content.get("text", "")
                role = role.lower()
                if role not in {"user", "assistant"} or not isinstance(text, str) or not text.strip():
                    continue

                messages.append({
                    "role": role,
                    "content": [{"text": text}]
                })

        return messages
