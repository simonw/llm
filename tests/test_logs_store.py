"""Tests for llm.logs — the content-addressed message store.

The store keeps conversations as a parent-linked tree of messages, each
identified by a hash over its own content plus its parent's hash. Shared
prefixes are stored once, so forking a conversation and re-sending a
history from a stateless client both write only what is new.
"""

import json
import sqlite3

import pytest
import sqlite_utils
from click.testing import CliRunner

import llm
from llm.cli import cli
from llm.logs import (
    LogStore,
    canonical_json,
    log_row_extras,
    merged_log_rows,
    message_hash,
)
from llm.migrations import migrate
from llm.models import Attachment
from llm.parts import (
    AttachmentPart,
    Message,
    ReasoningPart,
    TextPart,
    ToolCallPart,
    ToolResultPart,
)
from llm.utils import ensure_fragment

NEW_TABLES = {
    "messages",
    "parts",
    "part_attachments",
    "part_fragments",
    "turns",
    "turn_tools",
    "turn_fragments",
    "threads",
}

# Tables the pre-existing logging path writes to. The new store must
# leave every one of them alone, so old logs stay readable without a
# backfill.
LEGACY_TABLES = {
    "conversations",
    "responses",
    "attachments",
    "prompt_attachments",
    "fragments",
    "tools",
    "tool_calls",
    "tool_results",
}


@pytest.fixture
def store(db_factory):
    return LogStore(db_factory(memory=True))


# ---- canonical form + hashing ----------------------------------------


class TestCanonicalJson:
    def test_key_order_does_not_matter(self):
        assert canonical_json({"b": 1, "a": 2}) == canonical_json({"a": 2, "b": 1})

    def test_is_compact(self):
        assert canonical_json({"a": 1, "b": 2}) == '{"a":1,"b":2}'

    def test_non_ascii_is_not_escaped(self):
        assert canonical_json({"a": "é"}) == '{"a":"é"}'

    def test_nested_keys_are_sorted(self):
        assert canonical_json({"a": {"z": 1, "y": 2}}) == '{"a":{"y":2,"z":1}}'


class TestMessageHash:
    def test_is_deterministic(self):
        message = llm.user("Hello")
        assert message_hash(message, None) == message_hash(message, None)

    def test_carries_algorithm_prefix(self):
        assert message_hash(llm.user("Hello"), None).startswith("b2:")

    def test_equal_content_hashes_equal(self):
        assert message_hash(llm.user("Hello"), None) == message_hash(
            llm.user("Hello"), None
        )

    def test_different_text_hashes_differently(self):
        assert message_hash(llm.user("Hello"), None) != message_hash(
            llm.user("Goodbye"), None
        )

    def test_role_participates(self):
        assert message_hash(llm.user("Hello"), None) != message_hash(
            llm.assistant("Hello"), None
        )

    def test_parent_participates(self):
        message = llm.user("Hello")
        root = message_hash(message, None)
        assert message_hash(message, root) != root

    def test_part_order_participates(self):
        one = Message(role="user", parts=[TextPart(text="a"), TextPart(text="b")])
        two = Message(role="user", parts=[TextPart(text="b"), TextPart(text="a")])
        assert message_hash(one, None) != message_hash(two, None)

    def test_provider_metadata_participates(self):
        plain = Message(role="assistant", parts=[TextPart(text="Hi")])
        with_meta = Message(
            role="assistant",
            parts=[TextPart(text="Hi", provider_metadata={"openai": {"id": "rs_1"}})],
        )
        assert message_hash(plain, None) != message_hash(with_meta, None)

    def test_provider_metadata_key_order_does_not_matter(self):
        one = Message(
            role="assistant",
            parts=[TextPart(text="Hi", provider_metadata={"a": 1, "b": 2})],
        )
        two = Message(
            role="assistant",
            parts=[TextPart(text="Hi", provider_metadata={"b": 2, "a": 1})],
        )
        assert message_hash(one, None) == message_hash(two, None)

    def test_redacted_reasoning_differs_from_empty_reasoning(self):
        redacted = Message(role="assistant", parts=[ReasoningPart(redacted=True)])
        empty = Message(role="assistant", parts=[ReasoningPart()])
        assert message_hash(redacted, None) != message_hash(empty, None)


# ---- schema ----------------------------------------------------------


class TestSchema:
    def test_creates_new_tables(self, store):
        assert NEW_TABLES <= set(store.db.table_names())

    def test_leaves_legacy_tables_in_place(self, store):
        assert LEGACY_TABLES <= set(store.db.table_names())

    def test_migrating_twice_is_a_noop(self, store):
        before = store.db.schema
        LogStore(store.db)
        assert store.db.schema == before

    def test_messages_are_keyed_by_hash(self, store):
        assert store.db["messages"].pks == ["hash"]

    def test_parts_are_ordered_within_a_message(self, store):
        indexes = {tuple(index.columns) for index in store.db["parts"].indexes}
        assert ("message_hash", "position") in indexes


# ---- chain round-trip ------------------------------------------------


def round_trip(store, messages):
    "Write a chain, read it straight back."
    return store.load_chain(store.ensure_chain(messages))


class TestChainRoundTrip:
    def test_empty_chain_has_no_tip(self, store):
        assert store.ensure_chain([]) is None

    def test_load_chain_of_none_is_empty(self, store):
        assert store.load_chain(None) == []

    def test_tip_is_the_hash_of_the_last_message(self, store):
        messages = [llm.user("Hi"), llm.assistant("Hello")]
        tip = store.ensure_chain(messages)
        root = message_hash(messages[0], None)
        assert tip == message_hash(messages[1], root)

    def test_single_message(self, store):
        messages = [llm.user("Hi")]
        assert round_trip(store, messages) == messages

    def test_multiple_turns(self, store):
        messages = [
            llm.system("Be brief"),
            llm.user("Hi"),
            llm.assistant("Hello"),
            llm.user("Again"),
            llm.assistant("Hello again"),
        ]
        assert round_trip(store, messages) == messages

    def test_reasoning_including_redacted(self, store):
        messages = [
            llm.user("Think"),
            llm.assistant(
                ReasoningPart(redacted=True),
                ReasoningPart(text="Considering it"),
                TextPart(text="Done"),
            ),
        ]
        assert round_trip(store, messages) == messages

    def test_metadata_only_opaque_reasoning_round_trips(self, store):
        # Anthropic omitted thinking (empty text + signature) and
        # redacted_thinking (opaque data) as adjacent, distinct parts:
        # exact metadata and ordering must survive the database so the
        # blocks can be replayed byte-for-byte on continuation.
        messages = [
            llm.user("Think"),
            llm.assistant(
                ReasoningPart(
                    text="",
                    provider_metadata={
                        "anthropic": {"type": "thinking", "signature": "sig-a"}
                    },
                ),
                ReasoningPart(
                    text="",
                    provider_metadata={
                        "anthropic": {"type": "redacted_thinking", "data": "blob-b"}
                    },
                ),
                ToolCallPart(name="search", arguments={"q": "x"}, tool_call_id="tc1"),
            ),
        ]
        assert round_trip(store, messages) == messages

    def test_interleaved_parts_keep_their_order(self, store):
        # The ordering the old schema could not express: reasoning, a
        # tool call, more reasoning, then text, all in one message.
        messages = [
            llm.user("Search"),
            llm.assistant(
                ReasoningPart(text="first"),
                ToolCallPart(name="search", arguments={"q": "a"}, tool_call_id="tc1"),
                ReasoningPart(text="second"),
                TextPart(text="answer"),
                ToolCallPart(name="search", arguments={"q": "b"}, tool_call_id="tc2"),
            ),
        ]
        assert round_trip(store, messages) == messages

    def test_tool_call_with_server_executed(self, store):
        messages = [
            llm.assistant(
                ToolCallPart(
                    name="web_search",
                    arguments={"query": "pelicans"},
                    tool_call_id="tc1",
                    server_executed=True,
                )
            )
        ]
        assert round_trip(store, messages) == messages

    def test_tool_result_with_exception(self, store):
        messages = [
            llm.tool_message(
                ToolResultPart(
                    name="lookup",
                    output="",
                    tool_call_id="tc1",
                    exception="ValueError: nope",
                )
            )
        ]
        assert round_trip(store, messages) == messages

    def test_provider_metadata_survives(self, store):
        messages = [
            Message(
                role="assistant",
                parts=[
                    ReasoningPart(
                        redacted=True,
                        provider_metadata={
                            "openai": {"id": "rs_1", "encrypted_content": "xyz"}
                        },
                    )
                ],
                provider_metadata={"openai": {"response_id": "resp_1"}},
            )
        ]
        assert round_trip(store, messages) == messages

    def test_attachment_part(self, store):
        messages = [
            llm.user(
                "Describe",
                Attachment(type="image/png", content=b"fake-png-bytes"),
            )
        ]
        assert round_trip(store, messages) == messages

    def test_attachment_part_with_provider_metadata(self, store):
        messages = [
            llm.user(
                AttachmentPart(
                    attachment=Attachment(type="image/png", content=b"bytes"),
                    provider_metadata={"openai": {"file_id": "file_1"}},
                )
            )
        ]
        assert round_trip(store, messages) == messages

    def test_attachment_part_without_an_attachment(self, store):
        messages = [llm.user(AttachmentPart())]
        assert round_trip(store, messages) == messages

    def test_tool_result_attachments_keep_their_order(self, store):
        messages = [
            llm.tool_message(
                ToolResultPart(
                    name="render",
                    output="two images",
                    tool_call_id="tc1",
                    attachments=[
                        Attachment(type="image/png", content=b"first"),
                        Attachment(type="image/png", content=b"second"),
                    ],
                )
            )
        ]
        assert round_trip(store, messages) == messages

    def test_attachment_content_is_shared_with_legacy_table(self, store):
        store.ensure_chain(
            [llm.user("Describe", Attachment(type="image/png", content=b"bytes"))]
        )
        assert store.db["attachments"].count == 1

    def test_unknown_tip_raises(self, store):
        with pytest.raises(KeyError):
            store.load_chain("b2:does-not-exist")


# ---- dedup -----------------------------------------------------------


class TestDedup:
    def test_writing_the_same_chain_twice_adds_nothing(self, store):
        messages = [llm.user("Hi"), llm.assistant("Hello")]
        first = store.ensure_chain(messages)
        second = store.ensure_chain(messages)
        assert first == second
        assert store.db["messages"].count == 2
        assert store.db["parts"].count == 2

    def test_extending_a_chain_only_writes_the_new_message(self, store):
        messages = [llm.user("Hi"), llm.assistant("Hello")]
        store.ensure_chain(messages)
        store.ensure_chain(messages + [llm.user("More")])
        assert store.db["messages"].count == 3

    def test_stateless_client_resending_history_writes_only_the_tail(self, store):
        # What an OpenAI Chat Completions style server sees: the client
        # holds the conversation and posts the whole thing every turn.
        history = []
        for turn in range(5):
            history.append(llm.user(f"question {turn}"))
            history.append(llm.assistant(f"answer {turn}"))
            store.ensure_chain(history)
        assert store.db["messages"].count == 10

    def test_diverging_chains_share_their_prefix(self, store):
        prefix = [llm.user("Hi"), llm.assistant("Hello")]
        store.ensure_chain(prefix + [llm.user("left")])
        store.ensure_chain(prefix + [llm.user("right")])
        # Two shared messages plus one for each branch.
        assert store.db["messages"].count == 4

    def test_appending_to_a_known_tip_skips_the_prefix_entirely(self, store):
        tip = store.ensure_chain([llm.user("Hi"), llm.assistant("Hello")])
        new_tip = store.ensure_chain([llm.user("More")], parent=tip)
        assert store.db["messages"].count == 3
        assert [message.parts[0].text for message in store.load_chain(new_tip)] == [
            "Hi",
            "Hello",
            "More",
        ]

    def test_same_content_under_a_different_parent_is_a_different_message(self, store):
        store.ensure_chain([llm.user("Hi"), llm.assistant("Same")])
        store.ensure_chain([llm.user("Different"), llm.assistant("Same")])
        assert store.db["messages"].count == 4


# ---- threads and forking ---------------------------------------------


class TestThreads:
    def test_new_thread_has_no_tip(self, store):
        thread_id = store.create_thread(name="Empty")
        assert store.thread_messages(thread_id) == []

    def test_appending_advances_the_tip(self, store):
        thread_id = store.create_thread(name="Chat")
        store.append(thread_id, [llm.user("Hi")])
        store.append(thread_id, [llm.assistant("Hello")])
        assert [message.role for message in store.thread_messages(thread_id)] == [
            "user",
            "assistant",
        ]

    def test_thread_records_its_name(self, store):
        thread_id = store.create_thread(name="Named")
        assert store.db["threads"].get(thread_id)["name"] == "Named"

    def test_unknown_thread_raises(self, store):
        with pytest.raises(KeyError):
            store.append("nope", [llm.user("Hi")])


class TestForking:
    def test_fork_shares_history_up_to_the_fork_point(self, store):
        thread_id = store.create_thread(name="Original")
        store.append(thread_id, [llm.user("Hi"), llm.assistant("Hello")])
        fork_point = store.append(thread_id, [llm.user("Original branch")])

        forked = store.fork(fork_point, name="What if")
        assert [message.parts[0].text for message in store.thread_messages(forked)] == [
            "Hi",
            "Hello",
            "Original branch",
        ]

    def test_forking_writes_no_new_messages(self, store):
        thread_id = store.create_thread()
        tip = store.append(thread_id, [llm.user("Hi"), llm.assistant("Hello")])
        before = store.db["messages"].count
        store.fork(tip, name="Copy")
        assert store.db["messages"].count == before

    def test_forked_branches_diverge_without_copying_the_prefix(self, store):
        original = store.create_thread(name="Original")
        fork_point = store.append(original, [llm.user("Hi"), llm.assistant("Hello")])
        forked = store.fork(fork_point, name="Alternative")

        store.append(original, [llm.user("down one path")])
        store.append(forked, [llm.user("down another")])

        # Two shared messages, plus one new message per branch.
        assert store.db["messages"].count == 4
        assert len(store.thread_messages(original)) == 3
        assert len(store.thread_messages(forked)) == 3

    def test_fork_records_where_it_came_from(self, store):
        original = store.create_thread(name="Original")
        tip = store.append(original, [llm.user("Hi")])
        forked = store.fork(tip, name="Copy", forked_from=original)
        assert store.db["threads"].get(forked)["forked_from"] == original

    def test_fork_of_an_interior_message_drops_the_later_history(self, store):
        thread_id = store.create_thread()
        fork_point = store.append(thread_id, [llm.user("Hi")])
        store.append(thread_id, [llm.assistant("Hello"), llm.user("More")])
        forked = store.fork(fork_point)
        assert len(store.thread_messages(forked)) == 1


# ---- pending tool calls ----------------------------------------------


class TestPendingToolCalls:
    def test_trailing_tool_calls_are_pending(self, store):
        tip = store.ensure_chain(
            [
                llm.user("Search"),
                llm.assistant(
                    ToolCallPart(name="search", arguments={}, tool_call_id="tc1")
                ),
            ]
        )
        assert [call.tool_call_id for call in store.pending_tool_calls(tip)] == ["tc1"]

    def test_tool_calls_followed_by_results_are_not_pending(self, store):
        tip = store.ensure_chain(
            [
                llm.user("Search"),
                llm.assistant(
                    ToolCallPart(name="search", arguments={}, tool_call_id="tc1")
                ),
                llm.tool_message(
                    ToolResultPart(name="search", output="done", tool_call_id="tc1")
                ),
            ]
        )
        assert store.pending_tool_calls(tip) == []

    def test_a_plain_reply_has_nothing_pending(self, store):
        tip = store.ensure_chain([llm.user("Hi"), llm.assistant("Hello")])
        assert store.pending_tool_calls(tip) == []

    def test_server_executed_tool_calls_are_not_pending(self, store):
        tip = store.ensure_chain(
            [
                llm.user("Search"),
                llm.assistant(
                    ToolCallPart(
                        name="web_search",
                        arguments={"q": "pelicans"},
                        tool_call_id="tc1",
                        server_executed=True,
                    )
                ),
            ]
        )
        assert store.pending_tool_calls(tip) == []


# ---- logging a response ----------------------------------------------


class TestLogResponse:
    def test_writes_a_turn(self, store, mock_model):
        mock_model.enqueue(["Hello"])
        response = mock_model.prompt("Hi")
        response.text()
        turn_id = store.log(response)
        assert store.db["turns"].get(turn_id)["model"] == "mock"

    def test_turn_records_usage(self, store, mock_model):
        mock_model.enqueue(["Hello"])
        response = mock_model.prompt("Hi there")
        response.text()
        turn = store.db["turns"].get(store.log(response))
        assert turn["input_tokens"] == 2
        assert turn["output_tokens"] == 1

    def test_turn_spans_from_its_parent_to_its_tip(self, store, mock_model):
        mock_model.enqueue(["Hello"])
        response = mock_model.prompt("Hi")
        response.text()
        turn = store.db["turns"].get(store.log(response))
        chain = store.load_chain(turn["tip_message_hash"])
        assert [message.role for message in chain] == ["user", "assistant"]
        assert chain[-1].parts[0].text == "Hello"

    def test_logging_advances_the_thread(self, store, mock_model):
        thread_id = store.create_thread(name="Chat")
        mock_model.enqueue(["Hello"])
        response = mock_model.prompt("Hi")
        response.text()
        store.log(response, thread_id=thread_id)
        assert [
            message.parts[0].text for message in store.thread_messages(thread_id)
        ] == [
            "Hi",
            "Hello",
        ]

    def test_logging_the_same_response_twice_is_idempotent(self, store, mock_model):
        # A turn is identified by the response it records, so re-logging
        # one updates it in place rather than duplicating the event.
        mock_model.enqueue(["Hello"])
        response = mock_model.prompt("Hi")
        response.text()
        assert store.log(response) == store.log(response)
        assert store.db["messages"].count == 2
        assert store.db["turns"].count == 1


# ---- conversations map onto threads ----------------------------------


class TestConversationThreads:
    def test_log_uses_the_conversation_id_as_the_thread_id(self, store, mock_model):
        conversation = mock_model.conversation()
        mock_model.enqueue(["Hello"])
        response = conversation.prompt("Hi")
        response.text()
        store.log(response)
        assert store.db["threads"].get(conversation.id) is not None

    def test_successive_turns_extend_the_same_thread(self, store, mock_model):
        conversation = mock_model.conversation()
        for reply in ("Hello", "Hello again"):
            mock_model.enqueue([reply])
            response = conversation.prompt("Hi")
            response.text()
            store.log(response)
        assert store.db["threads"].count == 1
        assert [
            message.parts[0].text for message in store.thread_messages(conversation.id)
        ] == ["Hi", "Hello", "Hi", "Hello again"]

    def test_a_response_without_a_conversation_gets_its_own_thread(
        self, store, mock_model
    ):
        # Parity with the legacy tables, which recorded a conversation
        # for every response - without this, a response logged through
        # the library API could never be continued with `llm -c`.
        mock_model.enqueue(["Hello"])
        response = mock_model.prompt("Hi")
        response.text()
        store.log(response)
        assert store.db["threads"].count == 1

    def test_an_explicit_thread_id_wins(self, store, mock_model):
        thread_id = store.create_thread(name="Mine")
        conversation = mock_model.conversation()
        mock_model.enqueue(["Hello"])
        response = conversation.prompt("Hi")
        response.text()
        store.log(response, thread_id=thread_id)
        assert store.db["threads"].count == 1
        assert len(store.thread_messages(thread_id)) == 2


# ---- CLI integration -------------------------------------------------


@pytest.fixture
def cli_store(db_factory, user_path):
    "A LogStore over the same database the CLI logs to."
    return LogStore(db_factory(str(user_path / "logs.db")))


def run(*args):
    result = CliRunner().invoke(cli, list(args), catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result


class TestCliWrites:
    def test_a_prompt_writes_a_turn(self, cli_store):
        run("-m", "echo", "Hi")
        assert cli_store.db["turns"].count == 1

    def test_a_prompt_does_not_write_the_legacy_tables(self, cli_store):
        run("-m", "echo", "Hi")
        assert cli_store.db["responses"].count == 0
        assert cli_store.db["conversations"].count == 0

    def test_the_turn_points_at_the_stored_chain(self, cli_store):
        run("-m", "echo", "Hi")
        turn = next(iter(cli_store.db["turns"].rows))
        chain = cli_store.load_chain(turn["tip_message_hash"])
        assert [message.role for message in chain] == ["user", "assistant"]

    def test_the_thread_has_a_tip(self, cli_store):
        run("-m", "echo", "Hi")
        conversation_id = next(iter(cli_store.db["threads"].rows))["id"]
        assert cli_store.thread_tip(conversation_id) is not None

    def test_no_log_writes_nothing(self, cli_store):
        run("-m", "echo", "Hi", "--no-log")
        assert cli_store.db["turns"].count == 0
        assert cli_store.db["messages"].count == 0


class TestCliContinuation:
    def test_continuing_extends_the_same_thread(self, cli_store):
        run("-m", "echo", "First")
        run("-m", "echo", "Second", "-c")
        assert cli_store.db["threads"].count == 1
        conversation_id = next(iter(cli_store.db["threads"].rows))["id"]
        assert len(cli_store.thread_messages(conversation_id)) == 4

    def test_history_comes_from_the_new_tables(self, db_factory, user_path):
        run("-m", "echo", "First")

        db = db_factory(str(user_path / "logs.db"))
        conversation_id = next(iter(db["threads"].rows))["id"]
        db.close()

        run("-m", "echo", "Second", "-c")

        # Four messages only if the second turn was built on top of the
        # first. Had the history been lost, the second turn would have
        # started a fresh root and the thread would hold just two.
        store = LogStore(db_factory(str(user_path / "logs.db")))
        chain = store.thread_messages(conversation_id)
        assert len(chain) == 4
        assert chain[0].parts[0].text == "First"

    def test_continuing_writes_only_the_new_messages(self, cli_store):
        run("-m", "echo", "First")
        before = cli_store.db["messages"].count
        run("-m", "echo", "Second", "-c")
        assert cli_store.db["messages"].count == before + 2


# ---- history loaded from storage -------------------------------------


class TestLoadedMessages:
    def test_loaded_messages_supply_the_history(self, mock_model):
        conversation = mock_model.conversation()
        conversation.loaded_messages = [llm.user("Earlier"), llm.assistant("Reply")]
        mock_model.enqueue(["Next"])
        response = conversation.prompt("Now")
        response.text()
        assert [message.parts[0].text for message in response.prompt.messages] == [
            "Earlier",
            "Reply",
            "Now",
        ]

    def test_a_completed_response_supersedes_them(self, mock_model):
        conversation = mock_model.conversation()
        conversation.loaded_messages = [llm.user("Earlier"), llm.assistant("Reply")]
        mock_model.enqueue(["First"])
        conversation.prompt("One").text()
        mock_model.enqueue(["Second"])
        response = conversation.prompt("Two")
        response.text()
        # The live response takes over; the loaded history is not
        # replayed a second time.
        assert [message.parts[0].text for message in response.prompt.messages] == [
            "Earlier",
            "Reply",
            "One",
            "First",
            "Two",
        ]


class TestLegacyConversations:
    def test_continuing_a_conversation_with_no_thread_still_works(
        self, db_factory, user_path
    ):
        # Conversations logged before this schema existed have no thread,
        # so `-c` has to fall back to rebuilding from the legacy rows.
        # Nothing writes those rows any more - seed them the way an
        # older version of llm would have.
        path = str(user_path / "logs.db")
        db = db_factory(path)
        migrate(db)
        db["conversations"].insert(
            {"id": "01aaaaaaaaaaaaaaaaaaaaaaaa", "name": "First", "model": "echo"}
        )
        db["responses"].insert(
            {
                "id": "01aaaaaaaaaaaaaaaaaaaaaaab",
                "model": "echo",
                "prompt": "First",
                "system": None,
                "prompt_json": None,
                "options_json": "{}",
                "response": "First response",
                "response_json": None,
                "conversation_id": "01aaaaaaaaaaaaaaaaaaaaaaaa",
                "duration_ms": 1,
                "datetime_utc": "2025-01-01T00:00:00",
                "schema_id": None,
            },
            alter=True,
        )
        db.close()

        result = run("-m", "echo", "Second", "-c")
        assert "First" in result.output


# ---- logging through the library API ---------------------------------


class TestLibraryLogging:
    """`log_to_db` is what plugins call, so the store write belongs there
    rather than in the CLI - otherwise anything that is not `llm` itself
    writes only the legacy tables."""

    def test_log_to_db_writes_the_store_too(self, store, mock_model):
        mock_model.enqueue(["Hello"])
        response = mock_model.prompt("Hi")
        response.text()
        response.log_to_db(store.db)
        assert store.db["turns"].count == 1
        assert store.db["messages"].count == 2

    def test_log_to_db_leaves_the_legacy_tables_alone(self, store, mock_model):
        mock_model.enqueue(["Hello"])
        response = mock_model.prompt("Hi")
        response.text()
        response.log_to_db(store.db)
        assert store.db["responses"].count == 0
        assert store.db["conversations"].count == 0

    def test_log_to_db_without_conversation_still_gets_a_thread(
        self, store, mock_model
    ):
        # The legacy path recorded a conversation for every response;
        # the store keeps that guarantee with a thread, so `llm -c` can
        # continue a response logged through the library API.
        mock_model.enqueue(["Hello"])
        response = mock_model.prompt("Hi")
        response.text()
        response.log_to_db(store.db)
        assert store.db["threads"].count == 1
        turn = next(iter(store.db["turns"].rows))
        assert turn["thread_id"] is not None

    def test_a_chain_writes_the_store_too(self, store, mock_model):
        conversation = mock_model.conversation()
        mock_model.enqueue(["Hello"])
        chain = conversation.chain("Hi")
        chain.text()
        chain.log_to_db(store.db)
        assert store.db["turns"].count == 1
        assert len(store.thread_messages(conversation.id)) == 2

    def test_messages_plus_prompt_both_reach_the_chain(self, store, mock_model):
        """prompt= alongside messages= used to vanish from the logged
        chain: Prompt.messages returned the explicit list verbatim, so
        the text the model answered was absent from the store."""
        mock_model.enqueue(["Hello"])
        response = mock_model.prompt("follow-up", messages=[llm.user("original")])
        response.text()
        response.log_to_db(store.db)
        turn = next(iter(store.db["turns"].rows))
        chain = store.load_chain(turn["tip_message_hash"])
        texts = [part.text for message in chain for part in message.parts]
        assert texts == ["original", "follow-up", "Hello"]
        assert store.verify() == []

    def test_log_to_db_records_tool_instantiations(self, store, mock_model):
        class Notes(llm.Toolbox):
            def __init__(self, path: str):
                self.path = path

        mock_model.enqueue(["ok"])
        response = mock_model.prompt(
            "next",
            tool_results=[
                llm.ToolResult(
                    name="Notes_read",
                    output="hello",
                    tool_call_id="tc_1",
                    instance=Notes("/tmp/notes"),
                )
            ],
        )
        response.text()
        response.log_to_db(store.db)
        turn_id = next(iter(store.db["turns"].rows))["id"]
        link = next(iter(store.db["tool_instantiations"].rows))
        assert link["turn_id"] == turn_id
        assert link["tool_call_id"] == "tc_1"
        instance = store.db["tool_instances"].get(link["instance_id"])
        assert instance["name"] == "Notes"
        assert instance["plugin"] is None
        assert instance["arguments"] == '{"path": "/tmp/notes"}'

    def test_turn_tools_reference_the_configured_instance(self, store, mock_model):
        class Notes(llm.Toolbox):
            def __init__(self, path: str):
                self.path = path

            def read(self) -> str:
                "Read the notes"
                return "hi"

        for prompt in ("first", "second"):
            mock_model.enqueue(["ok"])
            response = mock_model.prompt(prompt, tools=[Notes("/tmp/x")])
            response.text()
            response.log_to_db(store.db)

        # One instance row however many turns it serves
        assert store.db["tool_instances"].count == 1
        instance_ids = {row["instance_id"] for row in store.db["turn_tools"].rows}
        assert len(instance_ids) == 1

        # And the tools list in the display carries it
        rows = merged_log_rows(store)
        tools = log_row_extras(store, rows[0])["tools"]
        assert tools[0]["instance"] == {
            "name": "Notes",
            "arguments": '{"path": "/tmp/x"}',
        }

    def test_tool_instantiations_are_scoped_by_turn(self, store, mock_model):
        # Providers with per-request counters can reuse a tool_call_id
        # across turns - each turn keeps its own provenance row.
        class Notes(llm.Toolbox):
            def __init__(self, path: str):
                self.path = path

        for path in ("/tmp/one", "/tmp/two"):
            mock_model.enqueue(["ok"])
            response = mock_model.prompt(
                "next",
                tool_results=[
                    llm.ToolResult(
                        name="Notes_read",
                        output="hello",
                        tool_call_id="call_0",
                        instance=Notes(path),
                    )
                ],
            )
            response.text()
            response.log_to_db(store.db)
        arguments = sorted(row["arguments"] for row in store.db.query("""
                select tool_instances.arguments from tool_instantiations
                join tool_instances
                    on tool_instances.id = tool_instantiations.instance_id
                """))
        assert arguments == ['{"path": "/tmp/one"}', '{"path": "/tmp/two"}']

    def test_successive_library_turns_extend_the_thread(self, store, mock_model):
        conversation = mock_model.conversation()
        for reply in ("One", "Two"):
            mock_model.enqueue([reply])
            response = conversation.prompt("Ask")
            response.text()
            response.log_to_db(store.db)
        assert len(store.thread_messages(conversation.id)) == 4


# ---- storage by reference --------------------------------------------


class TestPerTurnToolResolution:
    def test_same_name_different_definitions_resolve_per_turn(self, store, mock_model):
        # Two turns using tools that share a name but differ in
        # definition - each turn's extras must report its own tool_id.
        def make_tool(description):
            return llm.Tool(name="lookup", description=description, input_schema={})

        for description in ("first definition", "second definition"):
            mock_model.enqueue(["ok"])
            response = mock_model.prompt("hi", tools=[make_tool(description)])
            response.text()
            response.log_to_db(store.db)

        rows = merged_log_rows(store)
        rows.reverse()
        for row in rows:
            extras = log_row_extras(store, row)
            assert len(extras["tools"]) == 1
        descriptions_to_ids = {
            log_row_extras(store, row)["tools"][0]["description"]: log_row_extras(
                store, row
            )["tools"][0]["id"]
            for row in rows
        }
        assert len(descriptions_to_ids) == 2
        assert len(set(descriptions_to_ids.values())) == 2


class TestRepeatedFragments:
    def test_passing_the_same_fragment_twice_keeps_both_rows(self, store, mock_model):
        mock_model.enqueue(["ok"])
        response = mock_model.prompt("hi", fragments=["CONTEXT", "CONTEXT"])
        response.text()
        response.log_to_db(store.db)
        rows = list(
            store.db["turn_fragments"].rows_where("kind = 'prompt'", order_by='"order"')
        )
        assert [row["order"] for row in rows] == [0, 1]
        assert rows[0]["fragment_id"] == rows[1]["fragment_id"]


class TestAtomicWrites:
    """sqlite-utils runs in autocommit, so `with db.conn` was never a
    transaction - a crash mid-write could strand a message without its
    parts, and the dedup check would then skip it forever."""

    def test_failed_part_write_rolls_back_the_message(self, store, monkeypatch):
        message = Message(role="user", parts=[TextPart(text="a"), TextPart(text="b")])
        original = LogStore._write_part

        def flaky(self, hash_, position, part, fragment_map):
            if position == 1:
                raise RuntimeError("disk full")
            return original(self, hash_, position, part, fragment_map)

        monkeypatch.setattr(LogStore, "_write_part", flaky)
        with pytest.raises(RuntimeError):
            store.ensure_chain([message])
        monkeypatch.undo()
        assert store.db["messages"].count == 0
        assert store.db["parts"].count == 0
        # A retry can now write the whole message
        tip = store.ensure_chain([message])
        assert store.load_chain(tip) == [message]
        assert store.verify() == []

    def test_failed_turn_write_rolls_back_the_whole_turn(
        self, store, mock_model, monkeypatch
    ):
        mock_model.enqueue(["ok"])
        response = mock_model.prompt("Hi")
        response.text()
        # Fail at the search refresh, one of the last steps of log()
        monkeypatch.setattr("llm.logs.TURN_SEARCH_INSERT_SQL", "this is not sql")
        with pytest.raises(sqlite3.OperationalError):
            store.log(response)
        monkeypatch.undo()
        assert store.db["turns"].count == 0
        assert store.db["messages"].count == 0
        assert store.db["threads"].count == 0
        # And the retry writes everything
        store.log(response)
        assert store.db["turns"].count == 1
        assert store.verify() == []

    def test_log_does_not_commit_outer_transaction(self, store, mock_model):
        mock_model.enqueue(["reply"])
        response = mock_model.prompt("hello")
        response.text()
        store.db.conn.execute("BEGIN")
        store.log(response)
        assert store.db.conn.in_transaction
        assert store.db["turns"].count == 1
        store.db.conn.rollback()
        assert store.db["turns"].count == 0
        assert store.db["messages"].count == 0
        assert store.db["threads"].count == 0

    def test_failed_log_preserves_outer_transaction(
        self, store, mock_model, monkeypatch
    ):
        mock_model.enqueue(["reply"])
        response = mock_model.prompt("hello")
        response.text()
        store.db.conn.execute("BEGIN")
        existing_thread = store.create_thread(name="caller's work")
        monkeypatch.setattr("llm.logs.TURN_SEARCH_INSERT_SQL", "this is not sql")
        with pytest.raises(sqlite3.OperationalError):
            store.log(response)
        assert store.db.conn.in_transaction
        assert store.db["turns"].count == 0
        assert store.db["messages"].count == 0
        assert [r["id"] for r in store.db["threads"].rows] == [existing_thread]
        store.db.conn.commit()
        assert store.db["threads"].count == 1


class TestConcurrentWriters:
    @pytest.mark.parametrize("existing_thread", [False, True])
    def test_log_reserves_writer_before_reading(
        self, db_factory, tmp_path, mock_model, monkeypatch, existing_thread
    ):
        path = str(tmp_path / "logs.db")
        # Each db_factory call opens a separate connection to the same file.
        logger_db = db_factory(path)
        store = LogStore(logger_db)  # Wraps the existing connection.
        competitor_db = db_factory(path)
        competitor_db.execute("PRAGMA busy_timeout=0")
        assert store.db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        thread_id = store.create_thread() if existing_thread else None
        mock_model.enqueue(["reply"])
        response = mock_model.prompt("hello")
        response.text()

        original_count = sqlite_utils.db.Table.count_where
        attempted = []
        blocked = []

        # Patch count_where() to try starting a competing writer on the other
        # connection just after the logger's first read, before its first write.
        def count_where(table, *args, **kwargs):
            result = original_count(table, *args, **kwargs)
            if (
                table.db is store.db
                and table.name == ("messages" if existing_thread else "threads")
                and not attempted
            ):
                attempted.append(True)
                try:
                    competitor_db.execute("BEGIN IMMEDIATE")
                    competitor_db.execute(
                        "INSERT INTO threads(id) VALUES ('competing-writer')"
                    )
                except sqlite3.OperationalError as ex:
                    assert str(ex) == "database is locked"
                    blocked.append(True)
            return result

        monkeypatch.setattr(sqlite_utils.db.Table, "count_where", count_where)
        try:
            store.log(response, thread_id=thread_id)
        finally:
            competitor_db.conn.rollback()

        assert attempted == [True]
        assert blocked == [True]
        assert store.db["turns"].count == 1
        assert store.db["threads"].count == 1
        assert not store.db.conn.in_transaction
        assert store.verify() == []

    def test_losing_the_insert_race_neither_raises_nor_duplicates(
        self, db_factory, tmp_path, monkeypatch
    ):
        # Two connections to the same database. B checks for the hash
        # while it is absent - simulated by disabling its fast-path
        # check - then A wins the insert. B's own insert must quietly
        # lose: no UNIQUE error, no second set of parts.
        path = str(tmp_path / "logs.db")
        store_a = LogStore(db_factory(path))
        store_b = LogStore(db_factory(path))
        message = llm.user("Hi")
        tip = store_a.ensure_chain([message])
        monkeypatch.setattr(
            sqlite_utils.db.Table, "count_where", lambda *args, **kwargs: 0
        )
        assert store_b.ensure_chain([message]) == tip
        monkeypatch.undo()
        assert store_a.db["messages"].count == 1
        assert store_a.db["parts"].count == 1
        assert store_a.verify() == []


class TestTurnInputBoundary:
    """A turn whose input ends [tool results, user prompt] owns both -
    the tool results must not vanish from display or the -T filter just
    because a user message follows them."""

    def _log_turn_with_results_and_prompt(self, store, mock_model):
        mock_model.enqueue(["ok"])
        response = mock_model.prompt(
            "next question",
            messages=[llm.user("orig"), llm.assistant("first answer")],
            tool_results=[llm.ToolResult(name="t", output="RESULT", tool_call_id="c9")],
        )
        response.text()
        response.log_to_db(store.db)

    def test_tool_results_and_prompt_both_display(self, store, mock_model):
        self._log_turn_with_results_and_prompt(store, mock_model)
        row = merged_log_rows(store)[0]
        assert row["prompt"] == "next question"
        extras = log_row_extras(store, row)
        assert [result["output"] for result in extras["tool_results"]] == ["RESULT"]
        # The parts row id resolves even though the result sits one
        # message above the parent.
        assert extras["tool_results"][0]["id"] is not None

    def test_tool_filters_match(self, store, mock_model):
        self._log_turn_with_results_and_prompt(store, mock_model)
        assert len(merged_log_rows(store, any_tools=True)) == 1
        assert len(merged_log_rows(store, tool_names=["t"])) == 1
        assert merged_log_rows(store, tool_names=["other"]) == []


class TestUnsupportedBranchDatabases:
    def test_existing_message_store_tables_fail_loudly(self, db_factory, tmp_path):
        # The message store migration creates its tables in final form
        # and assumes they do not exist - a database carrying tables
        # from unreleased development revisions is an unsupported
        # state, and the migration fails loudly rather than dropping
        # or adapting whatever is there.
        db = db_factory(str(tmp_path / "old-branch.db"))
        db["messages"].create({"hash": str}, pk="hash")
        with pytest.raises(sqlite3.OperationalError):
            migrate(db)


class TestAttachmentHashing:
    """Message identity covers attachment content, never the filesystem
    path the bytes were loaded from."""

    def test_same_bytes_at_two_paths_are_one_identity(self, tmp_path):
        path_a = tmp_path / "a.png"
        path_b = tmp_path / "b.png"
        path_a.write_bytes(b"SAME BYTES")
        path_b.write_bytes(b"SAME BYTES")
        hashes = [
            message_hash(
                Message(
                    role="user",
                    parts=[
                        AttachmentPart(
                            attachment=Attachment(type="image/png", path=str(p))
                        )
                    ],
                ),
                None,
            )
            for p in (path_a, path_b)
        ]
        assert hashes[0] == hashes[1]

    def test_changed_bytes_at_the_same_path_change_the_hash(self, tmp_path):
        path = tmp_path / "x.png"

        def hash_now():
            return message_hash(
                Message(
                    role="user",
                    parts=[
                        AttachmentPart(
                            attachment=Attachment(type="image/png", path=str(path))
                        )
                    ],
                ),
                None,
            )

        path.write_bytes(b"first version")
        first = hash_now()
        path.write_bytes(b"second version")
        assert hash_now() != first

    def test_same_bytes_at_two_paths_share_the_stored_row(self, store, tmp_path):
        for name in ("a.png", "b.png"):
            path = tmp_path / name
            path.write_bytes(b"SAME BYTES")
            store.ensure_chain(
                [
                    Message(
                        role="user",
                        parts=[
                            AttachmentPart(
                                attachment=Attachment(type="image/png", path=str(path))
                            )
                        ],
                    )
                ]
            )
        assert store.db["messages"].count == 1

    def test_attachment_chain_verifies(self, store, tmp_path):
        path = tmp_path / "x.png"
        path.write_bytes(b"PNG BYTES")
        store.ensure_chain(
            [
                Message(
                    role="user",
                    parts=[
                        AttachmentPart(
                            attachment=Attachment(type="image/png", path=str(path))
                        )
                    ],
                ),
                llm.assistant("A fine image"),
            ]
        )
        assert store.verify() == []

    def test_media_type_participates_in_identity(self, tmp_path):
        path = tmp_path / "x.bin"
        path.write_bytes(b"SAME BYTES")

        def hash_as(type_):
            return message_hash(
                Message(
                    role="user",
                    parts=[
                        AttachmentPart(
                            attachment=Attachment(type=type_, path=str(path))
                        )
                    ],
                ),
                None,
            )

        # The model sees the media type: identical bytes sent as
        # different types are different requests.
        assert hash_as("image/png") != hash_as("text/plain")

    def test_cached_attachment_id_is_not_trusted(self, tmp_path):
        path = tmp_path / "x.png"
        path.write_bytes(b"first")
        attachment = Attachment(type="image/png", path=str(path))
        attachment.id()  # caches _id from the current bytes
        message = Message(role="user", parts=[AttachmentPart(attachment=attachment)])
        first = message_hash(message, None)
        path.write_bytes(b"second")
        assert message_hash(message, None) != first

    def test_editing_the_file_after_logging_breaks_verify(self, store, tmp_path):
        path = tmp_path / "x.png"
        path.write_bytes(b"ORIGINAL")
        tip = store.ensure_chain(
            [
                Message(
                    role="user",
                    parts=[
                        AttachmentPart(
                            attachment=Attachment(type="image/png", path=str(path))
                        )
                    ],
                )
            ]
        )
        assert store.verify() == []
        path.write_bytes(b"TAMPERED")
        assert store.verify() == [tip]

    def test_deleting_the_file_is_detected_not_fatal(self, store, tmp_path):
        path = tmp_path / "x.png"
        path.write_bytes(b"ORIGINAL")
        tip = store.ensure_chain(
            [
                Message(
                    role="user",
                    parts=[
                        AttachmentPart(
                            attachment=Attachment(type="image/png", path=str(path))
                        )
                    ],
                )
            ]
        )
        path.unlink()
        assert store.verify() == [tip]


class TestRepeatedAttachments:
    def test_a_tool_result_can_carry_the_same_attachment_twice(self, store):
        attachment = Attachment(type="image/png", content=b"PNG BYTES")
        message = Message(
            role="tool",
            parts=[
                ToolResultPart(
                    name="t",
                    output="ok",
                    tool_call_id="c1",
                    attachments=[attachment, attachment],
                )
            ],
        )
        tip = store.ensure_chain([message])
        assert store.db["part_attachments"].count == 2
        loaded = store.load_chain(tip)
        assert len(loaded[0].parts[0].attachments) == 2
        assert store.verify() == []


class TestPartStorageFormat:
    """Literal text is stored raw in its own column - never escaped,
    never parsed - and the JSON payload holds only structure, with the
    type key left to the type column."""

    def test_plain_text_stores_raw_text_and_no_payload(self, store):
        text = '{"looks": "like json", "but": "is text"}'
        store.ensure_chain([llm.user(text)])
        row = next(iter(store.db["parts"].rows))
        assert row["type"] == "text"
        assert row["text"] == text
        assert row["payload"] is None

    def test_redacted_reasoning_splits_text_from_structure(self, store):
        message = Message(
            role="assistant",
            parts=[ReasoningPart(text="thinking", redacted=True)],
        )
        tip = store.ensure_chain([message])
        row = next(iter(store.db["parts"].rows))
        assert row["text"] == "thinking"
        assert json.loads(row["payload"]) == {"redacted": True}
        assert store.load_chain(tip) == [message]

    def test_no_stored_payload_contains_a_type_key(self, store):
        messages = [
            llm.user("hi"),
            Message(
                role="assistant",
                parts=[
                    ReasoningPart(text="thinking", redacted=True),
                    ToolCallPart(name="t", arguments={"a": 1}, tool_call_id="c1"),
                ],
            ),
            Message(
                role="tool",
                parts=[ToolResultPart(name="t", output="ok", tool_call_id="c1")],
            ),
        ]
        tip = store.ensure_chain(messages)
        for row in store.db["parts"].rows:
            if row["payload"] is not None:
                assert "type" not in json.loads(row["payload"])
        assert store.load_chain(tip) == messages
        assert store.verify() == []

    def test_fragment_referencing_text_stays_structured(self, store):
        novel = "CALL ME ISHMAEL. " * 20
        ensure_fragment(store.db, novel)
        store.ensure_chain([llm.user(f"{novel}\nwho?")], fragments=[novel])
        row = next(iter(store.db["parts"].rows))
        assert row["text"] is None
        assert json.loads(row["payload"]) == {
            "text_ref": [{"fragment": 1}, {"literal": "\nwho?"}]
        }


class TestFragmentReferences:
    """The point of fragments is that a novel is stored once and pointed
    at from every prompt about it, so the text must not be expanded into
    each message that uses it."""

    NOVEL = "CALL ME ISHMAEL. " * 500

    def messages_using(self, fragment, question):
        # What Prompt.prompt builds: fragments joined to the prompt text.
        return [llm.user(f"{fragment}\n{question}")]

    def test_fragment_text_is_not_duplicated_into_the_part(self, store):
        ensure_fragment(store.db, self.NOVEL)
        store.ensure_chain(
            self.messages_using(self.NOVEL, "who is the narrator?"),
            fragments=[self.NOVEL],
        )
        payload = next(iter(store.db["parts"].rows))["payload"]
        assert self.NOVEL not in payload
        assert len(payload) < 200

    def test_many_prompts_about_one_fragment_store_it_once(self, store):
        ensure_fragment(store.db, self.NOVEL)
        for question in ("who?", "where?", "when?", "why?"):
            store.ensure_chain(
                self.messages_using(self.NOVEL, question), fragments=[self.NOVEL]
            )
        assert store.db["fragments"].count == 1
        assert store.db["parts"].count == 4
        total = sum(len(row["payload"]) for row in store.db["parts"].rows)
        assert total < len(self.NOVEL)

    def test_referenced_text_round_trips(self, store):
        ensure_fragment(store.db, self.NOVEL)
        messages = self.messages_using(self.NOVEL, "who is the narrator?")
        tip = store.ensure_chain(messages, fragments=[self.NOVEL])
        assert store.load_chain(tip) == messages

    def test_several_fragments_in_one_part_round_trip(self, store):
        one, two = "FIRST FRAGMENT", "SECOND FRAGMENT"
        for content in (one, two):
            ensure_fragment(store.db, content)
        messages = [llm.user(f"{one}\n{two}\ncompare them")]
        tip = store.ensure_chain(messages, fragments=[one, two])
        assert store.load_chain(tip) == messages

    def test_part_fragments_records_the_link(self, store):
        ensure_fragment(store.db, self.NOVEL)
        store.ensure_chain(
            self.messages_using(self.NOVEL, "who?"), fragments=[self.NOVEL]
        )
        assert store.db["part_fragments"].count == 1

    def test_messages_using_a_fragment_are_one_join_away(self, store):
        ensure_fragment(store.db, self.NOVEL)
        for question in ("who?", "where?"):
            store.ensure_chain(
                self.messages_using(self.NOVEL, question), fragments=[self.NOVEL]
            )
        fragment_id = next(iter(store.db["fragments"].rows))["id"]
        found = list(
            store.db.query(
                """
                select distinct parts.message_hash from part_fragments
                join parts on parts.id = part_fragments.part_id
                where part_fragments.fragment_id = ?
                """,
                [fragment_id],
            )
        )
        assert len(found) == 2

    def test_unknown_fragments_are_stored_inline(self, store):
        messages = [llm.user("just some text")]
        tip = store.ensure_chain(messages)
        assert store.db["part_fragments"].count == 0
        assert store.load_chain(tip) == messages

    def test_hashes_do_not_depend_on_where_the_bytes_live(self, store):
        # Identity is the resolved content, so storing by reference must
        # produce exactly the hash that storing inline would.
        messages = self.messages_using(self.NOVEL, "who?")
        inline = store.ensure_chain(messages)
        ensure_fragment(store.db, self.NOVEL)
        by_reference = store.ensure_chain(messages, fragments=[self.NOVEL])
        assert inline == by_reference


# ---- verification ----------------------------------------------------


class TestVerify:
    """Reads resolve references, so a reconstruction bug would produce a
    chain that differs from what was hashed - and would do it silently.
    Re-hashing every stored message catches the whole class at once."""

    def test_a_fresh_store_verifies(self, store):
        assert store.verify() == []

    def test_every_kind_of_part_verifies(self, store):
        novel = "CALL ME ISHMAEL. " * 100
        store.ensure_chain(
            [
                llm.system("be brief"),
                llm.user(
                    f"{novel}\nwho is the narrator?",
                    Attachment(type="image/png", content=b"bytes"),
                ),
                llm.assistant(
                    ReasoningPart(text="thinking", provider_metadata={"a": 1}),
                    ReasoningPart(redacted=True),
                    ToolCallPart(name="s", arguments={"q": 1}, tool_call_id="tc1"),
                    TextPart(text="answer"),
                ),
                llm.tool_message(
                    ToolResultPart(
                        name="s",
                        output="out",
                        tool_call_id="tc1",
                        exception="ValueError: x",
                        attachments=[Attachment(type="image/png", content=b"one")],
                    )
                ),
            ],
            fragments=[novel],
        )
        assert store.verify() == []

    def test_a_corrupted_part_is_caught(self, store):
        tip = store.ensure_chain([llm.user("Hi")])
        with store.db.conn:
            store.db.execute("update parts set text = 'tampered'")
        assert store.verify() == [tip]

    def test_a_missing_fragment_is_caught(self, store):
        novel = "CALL ME ISHMAEL. " * 100
        tip = store.ensure_chain([llm.user(f"{novel}\nwho?")], fragments=[novel])
        with store.db.conn:
            store.db.execute("delete from fragments")
        assert store.verify() == [tip]


class TestFragmentsEndToEnd:

    def test_a_conversation_chain_includes_fragment_text(self, mock_model):
        # prompt.messages is meant to be exactly what the model sees, and
        # what the model sees has the fragments concatenated in.
        conversation = mock_model.conversation()
        mock_model.enqueue(["ok"])
        response = conversation.prompt("question", fragments=["FRAGMENT-BODY"])
        response.text()
        assert response.prompt.messages[-1].parts[0].text == response.prompt.prompt

    def test_the_cli_stores_a_fragment_by_reference(
        self, db_factory, user_path, tmpdir
    ):
        novel = "CALL ME ISHMAEL. " * 3000
        path = tmpdir / "novel.txt"
        path.write_text(novel, "utf-8")
        for question in ("who?", "where?", "when?"):
            run("-m", "echo", question, "-f", str(path))

        db = db_factory(str(user_path / "logs.db"))
        assert db["fragments"].count == 1
        assert db["part_fragments"].count >= 3
        # Every question re-sends the novel; it must be stored once.
        user_payloads = sum(
            len(row["payload"])
            for row in db.query(
                "select payload from parts join messages"
                " on messages.hash = parts.message_hash"
                " where messages.role = 'user'"
            )
        )
        assert user_payloads < len(novel)
        assert LogStore(db).verify() == []


# ---- async ------------------------------------------------------------


class TestAsyncLogging:
    """The CLI converts an async response to a sync one before logging,
    so anything the conversion drops is dropped from the log."""

    def enqueue_reasoning(self, model):
        model.enqueue(
            [
                llm.parts.StreamEvent(
                    type="reasoning",
                    chunk="thinking hard",
                    provider_metadata={"anthropic": {"signature": "SIG"}},
                ),
                llm.parts.StreamEvent(type="text", chunk="the answer"),
            ]
        )

    async def respond(self, model, prompt="q"):
        response = model.prompt(prompt)
        await response.text()
        return response

    @pytest.mark.asyncio
    async def test_to_sync_response_keeps_the_parts(self, async_mock_model):
        self.enqueue_reasoning(async_mock_model)
        response = await self.respond(async_mock_model)
        before = response._messages_now()
        after = (await response.to_sync_response())._messages_now()
        assert after == before

    @pytest.mark.asyncio
    async def test_logging_an_async_response_keeps_reasoning(
        self, store, async_mock_model
    ):
        self.enqueue_reasoning(async_mock_model)
        response = await self.respond(async_mock_model)
        store.log(await response.to_sync_response())

        parts = store.load_chain(
            next(iter(store.db["turns"].rows))["tip_message_hash"]
        )[-1].parts
        assert [type(part).__name__ for part in parts] == [
            "ReasoningPart",
            "TextPart",
        ]
        assert parts[0].provider_metadata == {"anthropic": {"signature": "SIG"}}
        assert store.verify() == []

    @pytest.mark.asyncio
    async def test_async_response_log_to_db(self, store, async_mock_model):
        self.enqueue_reasoning(async_mock_model)
        conversation = async_mock_model.conversation()
        response = conversation.prompt("q")
        await response.text()

        response.log_to_db(store.db)

        turn = next(iter(store.db["turns"].rows))
        assert turn["id"] == response.id
        assert turn["thread_id"] == conversation.id
        parts = store.load_chain(turn["tip_message_hash"])[-1].parts
        assert [type(part).__name__ for part in parts] == [
            "ReasoningPart",
            "TextPart",
        ]
        assert parts[0].provider_metadata == {"anthropic": {"signature": "SIG"}}
        assert store.verify() == []

    @pytest.mark.asyncio
    async def test_async_response_log_to_db_requires_completion(
        self, store, async_mock_model
    ):
        response = async_mock_model.prompt("q")

        with pytest.raises(ValueError, match="Response not yet awaited"):
            response.log_to_db(store.db)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("empty", [False, True])
    @pytest.mark.parametrize("convert_first", [False, True])
    async def test_restored_async_response_preserves_output_when_logged(
        self, store, async_mock_model, empty, convert_first
    ):
        messages = (
            []
            if empty
            else [
                Message(
                    role="assistant",
                    parts=[
                        ReasoningPart(
                            text="thinking hard",
                            provider_metadata={"anthropic": {"signature": "SIG"}},
                        ),
                        ToolCallPart(
                            name="search",
                            arguments={"q": "pelicans"},
                            tool_call_id="call-1",
                        ),
                    ],
                ),
                Message(
                    role="assistant",
                    parts=[TextPart(text="the answer")],
                    provider_metadata={"provider": {"message_id": "answer-1"}},
                ),
            ]
        )
        response = llm.AsyncResponse.from_dict(
            {
                "model": async_mock_model.model_id,
                "prompt": {"messages": [llm.user("q").to_dict()]},
                "messages": [message.to_dict() for message in messages],
            },
            model=async_mock_model,
        )
        if convert_first:
            response = await response.to_sync_response()
            assert response.messages() == messages

        response.log_to_db(store.db)

        turn = store.db["turns"].get(response.id)
        assert store.load_chain(turn["tip_message_hash"])[1:] == messages
        assert store.verify() == []

    @pytest.mark.asyncio
    async def test_async_chain_log_to_db(self, store):
        async def lookup(city: str) -> str:
            "Look up a city"
            return "sunny"

        call = {"tool_calls": [{"name": "lookup", "arguments": {"city": "Berlin"}}]}
        chain = llm.get_async_model("echo").chain(json.dumps(call), tools=[lookup])
        await chain.text()

        chain.log_to_db(store.db)

        assert store.db["turns"].count == 2
        assert store.verify() == []


# ---- llm logs against the new tables ---------------------------------


def forget_legacy(user_path):
    """Empty the table the old `llm logs` reads from.

    Every test below runs this first, so a passing assertion can only
    have been served by the content-addressed tables. Without it these
    tests pass against the legacy path and prove nothing.
    """
    with sqlite_utils.Database(str(user_path / "logs.db")) as db, db.conn:
        db.execute("delete from responses")


class TestLogsCommand:
    """`llm logs` reads the content-addressed tables only. Conversations
    logged before this schema existed are deliberately not shown yet."""

    def test_shows_a_logged_prompt(self, user_path):
        run("-m", "echo", "hello there")
        forget_legacy(user_path)
        assert "hello there" in run("logs", "-n", "1").output

    def test_json_output_carries_the_turn(self, user_path):
        run("-m", "echo", "hello there")
        forget_legacy(user_path)
        rows = json.loads(run("logs", "-n", "1", "--json").output)
        assert len(rows) == 1
        assert rows[0]["model"] == "echo"
        assert rows[0]["prompt"] == "hello there"
        assert "hello there" in rows[0]["response"]

    def test_count_limits_results(self, user_path):
        for word in ("one", "two", "three"):
            run("-m", "echo", word)
        forget_legacy(user_path)
        assert len(json.loads(run("logs", "-n", "2", "--json").output)) == 2

    def test_results_are_chronological(self, user_path):
        for word in ("one", "two", "three"):
            run("-m", "echo", word)
        forget_legacy(user_path)
        rows = json.loads(run("logs", "-n", "0", "--json").output)
        assert [r["prompt"] for r in rows] == ["one", "two", "three"]

    def test_filters_by_model(self, user_path):
        run("-m", "echo", "hello")
        forget_legacy(user_path)
        assert json.loads(run("logs", "-m", "echo", "--json").output)
        assert json.loads(run("logs", "-m", "gpt-4o", "--json").output) == []

    def test_filters_to_a_conversation(self, db_factory, user_path):
        run("-m", "echo", "first")
        run("-c", "second")
        run("-m", "echo", "unrelated")
        forget_legacy(user_path)
        db = db_factory(str(user_path / "logs.db"))
        thread_id = next(
            iter(db.query("select thread_id from turns order by id limit 1"))
        )["thread_id"]
        rows = json.loads(run("logs", "--cid", thread_id, "--json").output)
        assert [r["prompt"] for r in rows] == ["first", "second"]

    def test_filters_by_fragment(self, db_factory, user_path, tmpdir):
        path = tmpdir / "frag.txt"
        path.write_text("FRAGMENT BODY", "utf-8")
        run("-m", "echo", "with fragment", "-f", str(path))
        run("-m", "echo", "without fragment")
        forget_legacy(user_path)

        db = db_factory(str(user_path / "logs.db"))
        fragment_hash = next(iter(db["fragments"].rows))["hash"]
        rows = json.loads(run("logs", "-f", fragment_hash, "--json").output)
        # The stored prompt is the resolved text the model was sent.
        assert [r["prompt"] for r in rows] == ["FRAGMENT BODY\nwith fragment"]

    def test_filters_by_tool(self, user_path):
        run(
            "-m",
            "echo",
            '{"tool_calls": [{"name": "llm_version"}]}',
            "-T",
            "llm_version",
        )
        run("-m", "echo", "no tools here")
        forget_legacy(user_path)
        assert len(json.loads(run("logs", "-T", "llm_version", "--json").output)) == 1

    def test_usage_is_reported(self, user_path):
        run("-m", "echo", "hello")
        forget_legacy(user_path)
        rows = json.loads(run("logs", "--json").output)
        assert "input_tokens" in rows[0]
        assert "datetime_utc" in rows[0]


class TestPayloadOrdering:
    def test_tool_call_argument_order_is_preserved(self, store):
        # canonical_json sorts keys - that is for hashing, not storage.
        # Arguments come back in the order the model produced them.
        messages = [
            llm.assistant(
                ToolCallPart(
                    name="demo",
                    arguments={"timeout": 120, "options": ["tick"]},
                    tool_call_id="tc1",
                )
            )
        ]
        tip = store.ensure_chain(messages)
        assert list(store.load_chain(tip)[0].parts[0].arguments) == [
            "timeout",
            "options",
        ]

    def test_hashing_still_ignores_key_order(self, store):
        one = store.ensure_chain(
            [llm.assistant(ToolCallPart(name="d", arguments={"a": 1, "b": 2}))]
        )
        two = store.ensure_chain(
            [llm.assistant(ToolCallPart(name="d", arguments={"b": 2, "a": 1}))]
        )
        assert one == two
        assert store.db["messages"].count == 1


# ---- the message_tree view -------------------------------------------


class TestMessageTreeView:
    def rows(self, store):
        return list(store.db.query("select * from message_tree order by path"))

    def test_forks_render_as_indented_siblings(self, store):
        thread = store.create_thread()
        fork_point = store.append(
            thread, [llm.user("Question"), llm.assistant("Answer")]
        )
        store.append(thread, [llm.user("Follow-up A")])
        forked = store.fork(fork_point)
        store.append(forked, [llm.user("Follow-up B")])

        assert [row["message"] for row in self.rows(store)] == [
            "Question",
            "    Answer",
            "        Follow-up A",
            "        Follow-up B",
        ]

    def test_every_message_carries_its_tree_root_hash(self, store):
        store.append(store.create_thread(), [llm.user("One"), llm.assistant("1")])
        store.append(store.create_thread(), [llm.user("Two")])

        rows = self.rows(store)
        assert [row["message"] for row in rows] == ["One", "    1", "Two"]
        one, reply, two = rows
        # A root is its own root; descendants inherit it; separate
        # conversations get separate roots.
        assert one["root_hash"] == one["message_hash"]
        assert reply["root_hash"] == one["message_hash"]
        assert two["root_hash"] == two["message_hash"]

    def test_tool_results_show_their_tool_names(self, store):
        store.append(
            store.create_thread(),
            [
                llm.user("Search"),
                Message(
                    role="tool",
                    parts=[
                        ToolResultPart(name="lookup", output="42", tool_call_id="c1"),
                        ToolResultPart(name="fetch", output="x", tool_call_id="c2"),
                    ],
                ),
            ],
        )
        prompt, tool = self.rows(store)
        assert prompt["tools"] == ""
        assert tool["message"].strip() == "[tool_result]"
        assert sorted(tool["tools"].split(", ")) == ["fetch", "lookup"]

    def test_fragment_referenced_text_is_resolved(self, store):
        novel = "Call me Ishmael, but keep this fragment out of the parts table."
        store.ensure_chain([llm.user(f"{novel}\nwho?")], fragments=[novel])
        (row,) = self.rows(store)
        # The stored part holds a text_ref, not the text itself; the view
        # displays the fragment's content in its place.
        assert row["message"] == novel[:60]

    def test_text_is_flattened_and_truncated(self, store):
        store.append(
            store.create_thread(), [llm.user("line one\nline two " + "x" * 100)]
        )
        (row,) = self.rows(store)
        assert row["message"] == ("line one line two " + "x" * 100)[:60]

    def test_datetime_comes_from_the_turn_that_logged_the_message(
        self, store, mock_model
    ):
        mock_model.enqueue(["Hello"])
        response = mock_model.prompt("Hi")
        response.text()
        store.log(response)
        rows = self.rows(store)
        # Both messages were recorded by the same turn, so they share
        # its timestamp.
        assert len({row["datetime"] for row in rows}) == 1
        assert rows[0]["datetime"] is not None

    def test_messages_no_turn_has_recorded_have_no_datetime(self, store):
        store.append(store.create_thread(), [llm.user("Hi")])
        (row,) = self.rows(store)
        assert row["datetime"] is None


# ---- condensed provider payloads -------------------------------------


class TestResponseJsonPayload:
    """The raw response.json() payload is stored on the turn, condensed
    against the strings the turn's own messages already hold, and
    resolved again on the way out."""

    LONG = "SQLite stores the whole database in a single file on disk. " * 3

    def logged(self, store, mock_model, payload, text=None):
        mock_model.enqueue([text if text is not None else self.LONG])
        response = mock_model.prompt("Tell me about SQLite")
        response.text()
        response.response_json = payload
        return store.log(response)

    def test_payload_is_stored_condensed(self, store, mock_model):
        turn_id = self.logged(
            store,
            mock_model,
            {"content": self.LONG, "id": "chatcmpl-1", "usage": {"total_tokens": 9}},
        )
        stored = store.db["turns"].get(turn_id)["response_json"]
        # The response text is a reference, not a second copy
        assert json.loads(stored)["content"] == {"$": "0.0.text"}
        assert self.LONG not in stored

    def test_turn_response_json_resolves_the_payload(self, store, mock_model):
        payload = {"content": self.LONG, "id": "chatcmpl-1"}
        turn_id = self.logged(store, mock_model, payload)
        assert store.turn_response_json(turn_id) == payload

    def test_no_payload_stores_null(self, store, mock_model):
        turn_id = self.logged(store, mock_model, None)
        assert store.db["turns"].get(turn_id)["response_json"] is None
        assert store.turn_response_json(turn_id) is None

    def test_unknown_turn_resolves_to_none(self, store):
        assert store.turn_response_json("nope") is None

    def test_short_strings_are_stored_verbatim(self, store, mock_model):
        # Below the length threshold a reference would cost as much as
        # the string it replaces.
        turn_id = self.logged(
            store, mock_model, {"content": "short answer"}, text="short answer"
        )
        stored = store.db["turns"].get(turn_id)["response_json"]
        assert json.loads(stored) == {"content": "short answer"}

    def test_marker_shaped_payload_round_trips(self, store, mock_model):
        # A payload that already contains {"$": ...} shapes must come
        # back exactly - condense-json escapes them with $raw.
        payload = {"tricky": {"$": "not-a-marker"}, "also": {"$r": ["x"]}}
        turn_id = self.logged(store, mock_model, payload)
        assert store.turn_response_json(turn_id) == payload

    def test_merged_log_rows_carry_the_resolved_payload(self, store, mock_model):
        payload = {"content": self.LONG, "id": "chatcmpl-1"}
        self.logged(store, mock_model, payload)
        (row,) = merged_log_rows(store)
        assert json.loads(row["response_json"]) == payload

    def test_a_payload_that_no_longer_resolves_is_absent_from_rows(
        self, store, mock_model
    ):
        turn_id = self.logged(store, mock_model, {"content": self.LONG})
        store.db["turns"].update(
            turn_id, {"response_json": json.dumps({"content": {"$": "9.9.text"}})}
        )
        (row,) = merged_log_rows(store)
        assert row["response_json"] is None
        # The API surfaces the failure instead of guessing
        from condense_json import UncondenseError

        with pytest.raises(UncondenseError):
            store.turn_response_json(turn_id)


class TestPayloadReplacements:
    """_payload_replacements builds the same dict at write and read time
    from the turn's chain segment - these pin down what it offers."""

    def test_part_strings_are_keyed_by_position(self):
        from llm.logs import _payload_replacements

        blob = "b" * 80
        messages = [
            llm.assistant(
                llm.parts.ReasoningPart(
                    text="r" * 70,
                    provider_metadata={"openai": {"encrypted_content": blob}},
                ),
                "t" * 64,
            )
        ]
        replacements = _payload_replacements(messages)
        # Leaf strings by path, plus each provider_metadata container
        # offered structurally so a payload embedding the whole object
        # condenses to one reference.
        assert replacements == {
            "0.0.text": "r" * 70,
            "0.0.pm": {"openai": {"encrypted_content": blob}},
            "0.0.pm.openai": {"encrypted_content": blob},
            "0.0.pm.openai.encrypted_content": blob,
            "0.1.text": "t" * 64,
        }

    def test_tool_arguments_offer_both_serializations(self):
        from llm.logs import _payload_replacements

        arguments = {"query": "x" * 64}
        messages = [
            llm.assistant(llm.parts.ToolCallPart(name="search", arguments=arguments))
        ]
        replacements = _payload_replacements(messages)
        assert replacements["0.0.args"] == json.dumps(arguments, separators=(",", ":"))
        assert replacements["0.0.args2"] == json.dumps(arguments)

    def test_tool_result_output_is_offered(self):
        from llm.logs import _payload_replacements

        output = "o" * 64
        messages = [
            llm.tool_message(llm.parts.ToolResultPart(name="search", output=output))
        ]
        assert _payload_replacements(messages) == {"0.0.output": output}

    def test_short_strings_are_excluded(self):
        from llm.logs import _payload_replacements

        assert _payload_replacements([llm.assistant("short")]) == {}

    def test_tool_descriptions_are_offered(self):
        from llm.logs import _payload_replacements

        description = "d" * 64
        replacements = _payload_replacements([], tools=[("search", description)])
        assert replacements == {"tool.search.description": description}

    def test_conflicting_tool_descriptions_are_dropped(self):
        from llm.logs import _payload_replacements

        # Whichever order the pairs arrive in, a name that carries two
        # different long descriptions is excluded on both sides.
        pairs = [("search", "a" * 64), ("search", "b" * 64), ("other", "c" * 64)]
        for ordering in (pairs, list(reversed(pairs))):
            assert _payload_replacements([], tools=ordering) == {
                "tool.other.description": "c" * 64
            }

    def test_short_or_missing_tool_descriptions_are_excluded(self):
        from llm.logs import _payload_replacements

        assert _payload_replacements([], tools=[("a", "short"), ("b", None)]) == {}


class TestResponseJsonToolEcho:
    """Providers echo the turn's tool definitions back in the payload;
    long descriptions condense against the tools table."""

    DESCRIPTION = (
        "Execute JavaScript code using a persistent context. State is "
        "maintained between calls, allowing variables to persist."
    )

    def logged(self, store, mock_model):
        def execute_javascript(javascript: str) -> str:
            return "ran"

        tool = llm.Tool.function(execute_javascript, description=self.DESCRIPTION)
        mock_model.enqueue(["ok"])
        response = mock_model.prompt("run it", tools=[tool])
        response.text()
        response.response_json = {
            "content": "ok",
            "tools": [
                {
                    "name": "execute_javascript",
                    "description": self.DESCRIPTION,
                    "parameters": {"type": "object"},
                }
            ],
        }
        return store.log(response), response.response_json

    def test_the_echoed_description_is_a_reference(self, store, mock_model):
        turn_id, _ = self.logged(store, mock_model)
        stored = json.loads(store.db["turns"].get(turn_id)["response_json"])
        assert stored["tools"][0]["description"] == {
            "$": "tool.execute_javascript.description"
        }

    def test_the_payload_resolves_via_the_turn_tools_join(self, store, mock_model):
        turn_id, payload = self.logged(store, mock_model)
        assert store.turn_response_json(turn_id) == payload
        (row,) = merged_log_rows(store)
        assert json.loads(row["response_json"]) == payload


def _structural_schema():
    return {
        "type": "object",
        "properties": {"name": {"type": "string", "description": "d" * 40}},
        "required": ["name"],
    }


class TestResponseJsonStructural:
    """Structural replacement values (condense-json 1.1): payload
    subtrees that equal stored content condense whole, regardless of
    key order or serialization."""

    def test_schema_echo_condenses_against_the_schemas_table(self, store, mock_model):
        schema = _structural_schema()
        mock_model.enqueue(['{"name": "Cleo"}'])
        response = mock_model.prompt("Extract", schema=schema)
        response.text()
        # The echo reorders keys, as providers do - structural equality
        # still matches
        echoed = {
            "required": ["name"],
            "properties": {"name": {"type": "string", "description": "d" * 40}},
            "type": "object",
        }
        payload = {"text": {"format": {"type": "json_schema", "schema": echoed}}}
        response.response_json = payload
        turn_id = store.log(response)
        stored = json.loads(store.db["turns"].get(turn_id)["response_json"])
        assert stored["text"]["format"]["schema"] == {"$": "schema"}
        # Resolves via the schemas table; the substituted form is the
        # stored schema's key order, structurally equal to the echo
        resolved = store.turn_response_json(turn_id)
        assert resolved["text"]["format"]["schema"] == schema
        (row,) = merged_log_rows(store)
        row_payload = json.loads(row["response_json"])
        assert row_payload["text"]["format"]["schema"] == schema

    def test_object_form_tool_arguments_condense(self, store, mock_model):
        # Anthropic and Gemini embed tool arguments as objects rather
        # than JSON-encoded strings
        arguments = {"javascript": "x" * 64}
        mock_model.enqueue(["ok"])
        response = mock_model.prompt(
            "run",
            tool_results=[
                llm.ToolResult(name="execute", output="42", tool_call_id="t1")
            ],
            messages=[
                llm.assistant(
                    llm.parts.ToolCallPart(
                        name="execute", arguments=arguments, tool_call_id="t1"
                    )
                )
            ],
        )
        response.text()
        payload = {"content": [{"type": "tool_use", "input": dict(arguments)}]}
        response.response_json = payload
        turn_id = store.log(response)
        assert store.turn_response_json(turn_id) == payload

    def test_provider_metadata_container_condenses_whole(self, store, mock_model):
        summary = [{"type": "summary_text", "text": "s" * 60}]
        mock_model.enqueue(
            [
                llm.parts.StreamEvent(
                    type="reasoning",
                    chunk="thinking",
                    provider_metadata={"openai": {"summary": summary}},
                ),
                "ok",
            ]
        )
        response = mock_model.prompt("hi")
        response.text()
        payload = {"output": [{"type": "reasoning", "summary": summary}]}
        response.response_json = payload
        turn_id = store.log(response)
        stored = store.db["turns"].get(turn_id)["response_json"]
        # One reference for the whole list, not one per inner string
        assert '"$": "0.0.pm.openai.summary"' in stored
        assert store.turn_response_json(turn_id) == payload


class TestModelJsonReplacements:
    """Model classes can declare a json_replacements dictionary of
    recurring payload boilerplate - like a zstd custom dictionary -
    resolved by looking the model up again at read time."""

    @staticmethod
    def boiler():
        return {
            "image_gen": {"input_tokens": 0, "output_tokens": 0},
            "web_search": {"num_requests": 0},
        }

    def test_model_boilerplate_condenses_and_resolves(self, store, mock_model):
        mock_model.json_replacements = {"tool_usage_0": self.boiler()}
        try:
            mock_model.enqueue(["ok"])
            response = mock_model.prompt("hi")
            response.text()
            payload = {
                "content": "ok",
                # Key order differs from the declared entry - structural
                # matching still applies
                "tool_usage": {
                    "web_search": {"num_requests": 0},
                    "image_gen": {"output_tokens": 0, "input_tokens": 0},
                },
            }
            response.response_json = payload
            turn_id = store.log(response)
            stored = store.db["turns"].get(turn_id)["response_json"]
            assert json.loads(stored)["tool_usage"] == {"$": "m.tool_usage_0"}
            resolved = store.turn_response_json(turn_id)
            assert resolved["tool_usage"] == self.boiler()
            (row,) = merged_log_rows(store)
            assert json.loads(row["response_json"])["tool_usage"] == self.boiler()
        finally:
            del mock_model.json_replacements

    def test_unknown_model_fails_closed(self, store, mock_model):
        mock_model.json_replacements = {"tool_usage_0": self.boiler()}
        try:
            mock_model.enqueue(["ok"])
            response = mock_model.prompt("hi")
            response.text()
            response.response_json = {"tool_usage": self.boiler()}
            turn_id = store.log(response)
        finally:
            del mock_model.json_replacements
        # The model is gone (or its plugin uninstalled) at read time
        store.db.execute(
            "update turns set model = 'gone-model' where id = ?", [turn_id]
        )
        from condense_json import UncondenseError

        with pytest.raises(UncondenseError):
            store.turn_response_json(turn_id)
        (row,) = merged_log_rows(store)
        assert row["response_json"] is None


class TestLogListingCost:
    """`llm logs -c` on a long conversation must not redo per-row work
    that only depends on the model or on messages it already loaded.
    https://github.com/simonw/llm/issues/1654"""

    @staticmethod
    def log_conversation(store, mock_model, turns, response_json=None):
        conversation = mock_model.conversation()
        for i in range(turns):
            mock_model.enqueue([f"reply {i}"])
            response = conversation.prompt(f"prompt {i}")
            response.text()
            if response_json is not None:
                response.response_json = response_json
            store.log(response)
        return conversation

    @staticmethod
    def count_get_model(monkeypatch):
        calls = []
        original = llm.get_model

        def counting_get_model(*args, **kwargs):
            # get_model() retries itself with _skip_async while deciding
            # how to describe an unknown model - count each lookup once
            if not kwargs.get("_skip_async"):
                calls.append(args)
            return original(*args, **kwargs)

        monkeypatch.setattr(llm, "get_model", counting_get_model)
        return calls

    def test_model_is_resolved_once_per_model_id(self, store, mock_model, monkeypatch):
        boiler = {"web_search": {"num_requests": 0}}
        mock_model.json_replacements = {"tool_usage_0": boiler}
        try:
            self.log_conversation(
                store, mock_model, 5, response_json={"tool_usage": boiler}
            )
            calls = self.count_get_model(monkeypatch)
            rows = merged_log_rows(store)
        finally:
            del mock_model.json_replacements
        assert len(rows) == 5
        assert all(
            json.loads(row["response_json"])["tool_usage"] == boiler for row in rows
        )
        assert len(calls) == 1

    def test_unknown_model_is_looked_up_once(self, store, mock_model, monkeypatch):
        boiler = {"web_search": {"num_requests": 0}}
        mock_model.json_replacements = {"tool_usage_0": boiler}
        try:
            self.log_conversation(
                store, mock_model, 4, response_json={"tool_usage": boiler}
            )
        finally:
            del mock_model.json_replacements
        store.db.execute("update turns set model = 'gone-model'")
        calls = self.count_get_model(monkeypatch)
        rows = merged_log_rows(store)
        assert [row["response_json"] for row in rows] == [None] * 4
        assert len(calls) == 1

    def test_model_is_not_resolved_when_no_marker_needs_it(
        self, store, mock_model, monkeypatch
    ):
        self.log_conversation(
            store, mock_model, 3, response_json={"content": "ok", "usage": {"in": 1}}
        )
        calls = self.count_get_model(monkeypatch)
        rows = merged_log_rows(store)
        assert [json.loads(row["response_json"])["usage"] for row in rows] == [
            {"in": 1}
        ] * 3
        assert calls == []

    def test_listing_a_conversation_loads_each_message_once(self, store, mock_model):
        turns = 6
        self.log_conversation(store, mock_model, turns)
        statements = []
        store.db.conn.set_trace_callback(statements.append)
        try:
            rows = merged_log_rows(store)
        finally:
            store.db.conn.set_trace_callback(None)
        assert [row["prompt"] for row in rows] == [
            f"prompt {i}" for i in reversed(range(turns))
        ]
        assert [row["response"] for row in rows] == [
            f"reply {i}" for i in reversed(range(turns))
        ]
        message_lookups = [s for s in statements if "from messages" in s]
        # One user and one assistant message per turn, each fetched once
        assert len(message_lookups) <= 2 * turns


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("consume_first", [False, True])
def test_log_to_db_consumes_response(store, mock_model, stream, consume_first):
    mock_model.enqueue(["Hello", " there"])
    mock_model.resolved_model_name = "mock-resolved"
    response = mock_model.prompt("Hi there", stream=stream)
    if consume_first:
        response.text()

    response.log_to_db(store.db)

    turn = store.db["turns"].get(response.id)
    chain = store.load_chain(turn["tip_message_hash"])
    assert {
        "messages": [message.to_dict() for message in chain],
        "input_tokens": turn["input_tokens"],
        "output_tokens": turn["output_tokens"],
        "resolved_model": turn["resolved_model"],
    } == {
        "messages": [
            llm.user("Hi there").to_dict(),
            llm.assistant("Hello there").to_dict(),
        ],
        "input_tokens": 2,
        "output_tokens": 2,
        "resolved_model": "mock-resolved",
    }
    assert len(mock_model.history) == 1
    assert response.text() == "Hello there"
    assert store.verify() == []


@pytest.mark.parametrize("error_class", [RuntimeError, KeyboardInterrupt])
def test_log_to_db_does_not_store_failed_response(store, error_class):
    class FailingModel(llm.Model):
        model_id = "failing"

        def execute(self, prompt, stream, response, conversation):
            yield "partial"
            raise error_class("stopped")

    response = FailingModel().prompt("Hi")
    with pytest.raises(error_class, match="stopped"):
        response.log_to_db(store.db)

    assert store.db["threads"].count == 0
    assert store.db["turns"].count == 0
    assert store.db["messages"].count == 0


class TestTurnSearchFragmentProvenance:
    @pytest.mark.parametrize("kind", ("prompt", "system"))
    def test_typed_text_matching_a_fragment_is_searchable(
        self, store, mock_model, kind
    ):
        mock_model.enqueue(["ok"])
        response = mock_model.prompt(
            "what are wombats?",
            **{"fragments" if kind == "prompt" else "system_fragments": ["wombats"]},
        )
        response.text()
        turn_id = store.log(response)
        assert store.verify() == []
        assert [row["id"] for row in merged_log_rows(store, query="wombats")] == [
            turn_id
        ]
        row = next(store.db["turn_search"].rows_where("turn_id = ?", [turn_id]))
        assert row["prompt"] == "what are wombats?"

    @pytest.mark.parametrize("fragment_first", (False, True))
    def test_shared_messages_use_each_turns_fragment_provenance(
        self, store, mock_model, fragment_first
    ):
        ids = {}
        for fragmented in (fragment_first, not fragment_first):
            mock_model.enqueue(["ok"])
            response = mock_model.prompt(
                "question" if fragmented else "wombats\nquestion",
                fragments=["wombats"] if fragmented else [],
            )
            response.text()
            ids[fragmented] = store.log(response)
        assert store.db["messages"].count == 2
        assert store.verify() == []
        assert {row["id"] for row in merged_log_rows(store, query="question")} == set(
            ids.values()
        )
        assert [row["id"] for row in merged_log_rows(store, query="wombats")] == [
            ids[False]
        ]

    def test_fragment_only_and_ordinary_text_controls(self, store, mock_model):
        mock_model.enqueue(["ok"])
        response = mock_model.prompt("question", fragments=["wombats"])
        response.text()
        turn_id = store.log(response)
        assert merged_log_rows(store, query="wombats") == []
        assert [row["id"] for row in merged_log_rows(store, query="question")] == [
            turn_id
        ]
        assert [row["id"] for row in merged_log_rows(store, query="ok")] == [turn_id]
        assert store.verify() == []

    @pytest.mark.parametrize(
        "fragments", (["wombats", "wombats"], ["", "wombats", ""], ["", ""])
    )
    @pytest.mark.parametrize("prompt", ("wombats are interesting", None))
    def test_only_the_joined_fragment_prefix_is_excluded(
        self, store, mock_model, fragments, prompt
    ):
        mock_model.enqueue(["ok"])
        response = mock_model.prompt(prompt, fragments=fragments)
        response.text()
        turn_id = store.log(response)
        row = next(store.db["turn_search"].rows_where("turn_id = ?", [turn_id]))
        assert row["prompt"] == (prompt or "")
        assert bool(merged_log_rows(store, query="wombats")) == bool(prompt)
        assert store.verify() == []

    def test_response_previously_stored_with_fragments_is_searchable(
        self, store, mock_model
    ):
        # Shared history can store the output by reference before its own
        # turn is logged. Compression must not decide search eligibility.
        store.ensure_chain(
            [llm.user("question"), llm.assistant("wombats")], fragments=["wombats"]
        )
        mock_model.enqueue(["wombats"])
        response = mock_model.prompt("question")
        response.text()
        turn_id = store.log(response)
        assert store.db["messages"].count == 2
        assert store.verify() == []
        assert [row["id"] for row in merged_log_rows(store, query="wombats")] == [
            turn_id
        ]

    @pytest.mark.parametrize("fragment", ("wombats", "absent"))
    def test_explicit_multipart_text_is_resolved_in_order(
        self, store, mock_model, fragment
    ):
        mock_model.enqueue(["ok"])
        response = llm.Response(
            llm.Prompt(
                None,
                mock_model,
                messages=[
                    Message(
                        role="user",
                        parts=[
                            TextPart(text="wombats"),
                            TextPart(text="what are wombats?"),
                        ],
                    )
                ],
                fragments=[fragment],
            ),
            mock_model,
            stream=False,
        )
        response.text()
        turn_id = store.log(response)
        # Direct Prompt(messages=...) is authoritative: fragment kwargs do
        # not describe generated input, even if the text happens to match.
        expected = "wombats\nwhat are wombats?"
        row = next(store.db["turn_search"].rows_where("turn_id = ?", [turn_id]))
        assert row["prompt"] == expected
        assert store.verify() == []

    @pytest.mark.parametrize("fragment_first", (False, True))
    def test_opening_existing_logs_preserves_unknown_historical_index(
        self, store, mock_model, fragment_first
    ):
        for fragmented in (fragment_first, not fragment_first):
            mock_model.enqueue(["ok"])
            response = mock_model.prompt(
                "question" if fragmented else "wombats\nquestion",
                fragments=["wombats"] if fragmented else [],
            )
            response.text()
            store.log(response)
        # Simulate the old first-writer-dependent index. The stored input
        # cannot distinguish generated prefixes from authoritative messages.
        store.db.execute(
            "update turn_search set prompt = ?",
            ["\nquestion" if fragment_first else "wombats\nquestion"],
        )
        before = {table: list(store.db[table].rows) for table in store.db.table_names()}
        LogStore(store.db)
        after = {table: list(store.db[table].rows) for table in before}
        assert before == after
        assert store.verify() == []

    def test_authoritative_messages_ignore_fragment_prompt_kwargs(
        self, store, mock_model
    ):
        mock_model.enqueue(["ok"])
        response = llm.Response(
            llm.Prompt(
                None,
                mock_model,
                messages=[llm.user("wombats\nquestion")],
                fragments=["wombats"],
            ),
            mock_model,
            stream=False,
        )
        response.text()
        turn_id = store.log(response)
        assert response.prompt.messages == [llm.user("wombats\nquestion")]
        assert store.verify() == []
        assert [row["id"] for row in merged_log_rows(store, query="wombats")] == [
            turn_id
        ]

    @pytest.mark.parametrize("conversation", (False, True))
    @pytest.mark.parametrize("chain", (False, True))
    @pytest.mark.parametrize(
        "prompt,fragments", [("what are wombats?", ["wombats"]), (None, [""])]
    )
    def test_sync_factories_preserve_search_provenance(
        self, store, mock_model, conversation, chain, prompt, fragments
    ):
        model = mock_model.conversation() if conversation else mock_model
        mock_model.enqueue(["ok"])
        call = model.chain if chain else model.prompt
        response = call(prompt, fragments=fragments, messages=[llm.user("lemurs")])
        if chain:
            (response,) = response.responses()
        response.text()
        turn_id = store.log(response)
        row = next(store.db["turn_search"].rows_where("turn_id = ?", [turn_id]))
        assert row["prompt"] == ("lemurs\n" + prompt if prompt else "lemurs")
        assert store.verify() == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("conversation", (False, True))
    @pytest.mark.parametrize("chain", (False, True))
    @pytest.mark.parametrize(
        "prompt,fragments", [("what are wombats?", ["wombats"]), (None, [""])]
    )
    async def test_async_factories_preserve_search_provenance(
        self, store, async_mock_model, conversation, chain, prompt, fragments
    ):
        model = async_mock_model.conversation() if conversation else async_mock_model
        async_mock_model.enqueue(["ok"])
        call = model.chain if chain else model.prompt
        response = call(prompt, fragments=fragments, messages=[llm.user("lemurs")])
        if chain:
            (response,) = [item async for item in response.responses()]
        await response.text()
        response = await response.to_sync_response()
        turn_id = store.log(response)
        row = next(store.db["turn_search"].rows_where("turn_id = ?", [turn_id]))
        assert row["prompt"] == ("lemurs\n" + prompt if prompt else "lemurs")
        assert store.verify() == []

    @pytest.mark.parametrize("prompt", ("what are 🦘 wombats?", None))
    @pytest.mark.parametrize("async_", (False, True))
    def test_wire_roundtrip_preserves_search_provenance(
        self, store, mock_model, prompt, async_
    ):
        mock_model.enqueue(["ok"])
        response = mock_model.prompt(prompt, fragments=["🦘 wombats"])
        response.text()
        data = response.to_dict()
        assert data["prompt"]["search_prompt"] == (prompt or "")
        cls = llm.AsyncResponse if async_ else llm.Response
        restored = cls.from_dict(data, model=mock_model)
        restored.log_to_db(store.db)
        assert bool(merged_log_rows(store, query="wombats")) == bool(prompt)
        assert store.verify() == []

    @pytest.mark.parametrize("changed_input", (False, True))
    def test_old_wire_relog_preserves_index_only_for_same_input(
        self, store, mock_model, changed_input
    ):
        mock_model.enqueue(["ok"])
        response = mock_model.prompt("question", fragments=["wombats"])
        response.text()
        turn_id = store.log(response)
        data = response.to_dict()
        data["id"] = turn_id
        data["prompt"].pop("search_prompt", None)
        if changed_input:
            data["prompt"]["messages"] = [llm.user("new wombats question").to_dict()]
        restored = llm.Response.from_dict(data, model=mock_model)
        assert "search_prompt" not in restored.to_dict()["prompt"]
        store.log(restored)
        row = next(store.db["turn_search"].rows_where("turn_id = ?", [turn_id]))
        assert row["prompt"] == (
            "new wombats question" if changed_input else "question"
        )
        assert bool(merged_log_rows(store, query="wombats")) == changed_input
        assert store.verify() == []

    def test_tool_result_does_not_hide_explicit_user_text(self, store, mock_model):
        mock_model.enqueue(["ok"])
        response = mock_model.prompt(
            messages=[llm.user("wombats")],
            tool_results=[llm.ToolResult(name="lookup", output="found badgers")],
            system_fragments=["wombats"],
        )
        response.text()
        turn_id = store.log(response)
        assert [row["id"] for row in merged_log_rows(store, query="wombats")] == [
            turn_id
        ]
        assert merged_log_rows(store, query="badgers") == []
        assert store.verify() == []

    def test_old_wire_relog_preserves_absent_search_row(self, store, mock_model):
        mock_model.enqueue([])
        response = mock_model.prompt(fragments=["wombats"])
        response.text()
        turn_id = store.log(response)
        assert store.db["turn_search"].count == 0
        data = response.to_dict()
        data["id"] = turn_id
        data["prompt"].pop("search_prompt", None)
        restored = llm.Response.from_dict(data, model=mock_model)
        store.log(restored)
        assert store.db["turn_search"].count == 0
        assert merged_log_rows(store, query="wombats") == []
        assert store.verify() == []

    def test_new_explicit_wire_does_not_reuse_old_fragment_exclusion(
        self, store, mock_model
    ):
        mock_model.enqueue(["ok"])
        generated = mock_model.prompt("question", fragments=["wombats"])
        generated.text()
        turn_id = store.log(generated)
        mock_model.enqueue(["ok"])
        explicit = llm.Response(
            llm.Prompt(None, mock_model, messages=[llm.user("wombats\nquestion")]),
            mock_model,
            stream=False,
        )
        explicit.text()
        explicit.id = turn_id
        data = explicit.to_dict()
        assert data["prompt"]["search_prompt"] is None
        restored = llm.Response.from_dict(data, model=mock_model)
        restored = llm.Response.from_dict(restored.to_dict(), model=mock_model)
        store.log(restored)
        assert [row["id"] for row in merged_log_rows(store, query="wombats")] == [
            turn_id
        ]
        assert store.verify() == []

    @pytest.mark.parametrize("restored", (False, True))
    def test_mutated_authoritative_input_does_not_use_stale_search_prompt(
        self, store, mock_model, restored
    ):
        mock_model.enqueue(["ok"])
        response = mock_model.prompt("question", fragments=["wombats"], messages=[])
        if restored:
            response.text()
            response = llm.Response.from_dict(response.to_dict(), model=mock_model)
        response.prompt.messages[-1].parts[0].text = "new wombats question"
        response.text()
        turn_id = store.log(response)
        row = next(store.db["turn_search"].rows_where("turn_id = ?", [turn_id]))
        assert row["prompt"] == "new wombats question"
        assert [row["id"] for row in merged_log_rows(store, query="new")] == [turn_id]
        assert response.to_dict()["prompt"]["search_prompt"] is None
        assert store.verify() == []
