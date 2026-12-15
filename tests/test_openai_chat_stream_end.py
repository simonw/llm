import json
import sys

import httpx2
import pytest
from click.testing import CliRunner
from pytest_httpx2 import IteratorStream

import llm
from llm.cli import cli


@pytest.mark.parametrize("async_", [False, True])
@pytest.mark.parametrize("ending", ["eof", "done", "finish", "finish-and-usage"])
def test_chat_stream_end(httpx2_mock, monkeypatch, async_, ending):
    # Exercise the same user-facing error handling as the installed CLI.
    monkeypatch.delattr(sys, "_called_from_test", raising=False)
    base = {
        "id": "chat-1",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "m",
    }

    def frame(choices, **fields):
        return (
            "data: " + json.dumps(dict(base, choices=choices, **fields)) + "\n\n"
        ).encode()

    frames = [frame([{"index": 0, "delta": {"content": "partial answer"}}])]
    if ending.startswith("finish"):
        frames.append(frame([{"index": 0, "delta": {}, "finish_reason": "length"}]))
    if ending == "finish-and-usage":
        frames.append(
            frame(
                [],
                usage={"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
            )
        )
    if ending == "done":
        frames.append(b"data: [DONE]\n\n")
    httpx2_mock.add_response(
        method="POST",
        url="https://api.openai.com/v1/chat/completions",
        headers={"Content-Type": "text/event-stream"},
        stream=IteratorStream(frames),
    )

    runner = CliRunner()
    args = ["-m", "gpt-4.1-mini", "--key", "test", "hello"]
    result = runner.invoke(cli, ["--async", *args] if async_ else args)
    assert "partial answer" in result.stdout
    logs = runner.invoke(cli, ["logs", "--json"], catch_exceptions=False)
    rows = json.loads(logs.output)
    if ending == "eof":
        assert result.exit_code == 1
        assert "stream ended" in result.stderr.lower()
        assert rows == []
    else:
        assert result.exit_code == 0, result.output
        assert [row["response"] for row in rows] == ["partial answer"]


@pytest.mark.asyncio
async def test_closing_chat_events_closes_http_stream(httpx2_mock):
    closed = False
    chunk = {
        "id": "chat-1",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "gpt-4.1-mini",
        "choices": [{"index": 0, "delta": {"content": "first chunk"}}],
    }

    class LiveStream(httpx2.AsyncByteStream):
        async def __aiter__(self):
            yield ("data: " + json.dumps(chunk) + "\n\n").encode()
            pytest.fail("The consumer should close the stream before reading again")

        async def aclose(self):
            nonlocal closed
            closed = True

    httpx2_mock.add_response(
        method="POST",
        url="https://api.openai.com/v1/chat/completions",
        headers={"Content-Type": "text/event-stream"},
        stream=LiveStream(),
    )
    response = llm.get_async_model("gpt-4.1-mini").prompt(
        "hello", key="test", stream=True
    )
    events = response.astream_events()
    event = await anext(events)
    assert event.type == "text"
    assert event.chunk == "first chunk"
    assert not closed
    await events.aclose()
    assert closed
