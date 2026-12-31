import asyncio

import pytest

import llm


@pytest.mark.parametrize("async_", (False, True))
@pytest.mark.parametrize("stream_events", (False, True))
def test_chain_on_response_before_tools(
    mock_model, async_mock_model, monkeypatch, async_, stream_events
):
    events = []
    completed = []
    model = async_mock_model if async_ else mock_model
    monkeypatch.setattr(model, "supports_tools", True)

    def lookup():
        events.append("tool")
        return "found"

    def chunks(prompt, stream, response, conversation):
        if not prompt.tool_results:
            yield "Looking"
            response.add_tool_call(
                llm.ToolCall(name="lookup", arguments={}, tool_call_id="lookup-1")
            )
        else:
            yield "Found"
        response.set_usage(input=2, output=3)

    async def async_chunks(*args, **kwargs):
        for chunk in chunks(*args, **kwargs):
            yield chunk

    monkeypatch.setattr(model, "execute", async_chunks if async_ else chunks)
    chain = model.chain("Find it", tools=[lookup])

    def completed_response(response):
        assert response._done
        assert response.input_tokens == 2
        assert response.output_tokens == 3
        assert response._end is not None
        assert response.conversation.responses[-1] is response
        completed.append(response)
        events.append("response")

    chain.on_response(completed_response)

    if async_:

        async def async_completed(response):
            await asyncio.sleep(0)
            assert completed[-1] is response
            events.append("async callback")

        chain.on_response(async_completed)

        async def consume():
            if stream_events:
                return "".join(
                    [
                        event.chunk
                        async for event in chain.astream_events()
                        if event.type == "text"
                    ]
                )
            return await chain.text()

        output = asyncio.run(consume())
        assert events == [
            "response",
            "async callback",
            "tool",
            "response",
            "async callback",
        ]
    else:
        if stream_events:
            output = "".join(
                event.chunk for event in chain.stream_events() if event.type == "text"
            )
        else:
            output = chain.text()
        assert events == ["response", "tool", "response"]

    assert output == "Looking Found"
    assert completed == chain._responses


@pytest.mark.parametrize("async_", (False, True))
def test_chain_on_response_error_stops_before_tools(
    mock_model, async_mock_model, monkeypatch, async_
):
    model = async_mock_model if async_ else mock_model
    monkeypatch.setattr(model, "supports_tools", True)
    tools_called = []

    def lookup():
        tools_called.append(True)
        return "found"

    def chunks(prompt, stream, response, conversation):
        yield "Looking"
        response.add_tool_call(llm.ToolCall(name="lookup", arguments={}))

    async def async_chunks(*args, **kwargs):
        for chunk in chunks(*args, **kwargs):
            yield chunk

    monkeypatch.setattr(model, "execute", async_chunks if async_ else chunks)
    chain = model.chain("Find it", tools=[lookup])

    def fail(response):
        raise RuntimeError("Could not save response")

    chain.on_response(fail)
    with pytest.raises(RuntimeError, match="Could not save response"):
        if async_:
            asyncio.run(chain.text())
        else:
            chain.text()
    assert tools_called == []


@pytest.mark.parametrize("async_", (False, True))
def test_execute_tool_calls_uses_conversation_callbacks(async_):
    executed = []
    before_seen = []
    after_seen = []

    def blocked_tool(target: str) -> str:
        executed.append(("blocked_tool", target))
        return f"deleted {target}"

    def allowed_tool(path: str) -> str:
        executed.append(("allowed_tool", path))
        return f"read {path}"

    def before(tool, tool_call):
        before_seen.append(tool_call.name)
        if tool_call.name == "blocked_tool":
            raise llm.CancelToolCall("blocked by policy")

    def after(tool, tool_call, tool_result):
        after_seen.append((tool_call.name, tool_result.output))

    payload = (
        '{"tool_calls": ['
        '{"name": "blocked_tool", "arguments": {"target": "db"}}, '
        '{"name": "allowed_tool", "arguments": {"path": "readme.md"}}'
        "]}"
    )

    if async_:
        model = llm.get_async_model("echo")
        conv = model.conversation(
            tools=[blocked_tool, allowed_tool],
            before_call=before,
            after_call=after,
        )

        async def run():
            response = conv.prompt(payload)
            return await response.execute_tool_calls()

        results = asyncio.run(run())
    else:
        model = llm.get_model("echo")
        conv = model.conversation(
            tools=[blocked_tool, allowed_tool],
            before_call=before,
            after_call=after,
        )
        response = conv.prompt(payload)
        results = response.execute_tool_calls()

    assert executed == [("allowed_tool", "readme.md")]
    assert before_seen == ["blocked_tool", "allowed_tool"]
    assert after_seen == [("allowed_tool", "read readme.md")]
    assert [r.output for r in results] == [
        "Cancelled: blocked by policy",
        "read readme.md",
    ]


def test_sync_chain_rejects_async_callback_before_tools():
    executed = []

    def lookup():
        executed.append("lookup")
        return "found"

    async def save(response):
        await asyncio.sleep(0)

    chain = llm.get_model("echo").chain(
        '{"tool_calls": [{"name": "lookup", "arguments": {}}]}', tools=[lookup]
    )
    chain.on_response(save)
    with pytest.raises(TypeError, match="async callback"):
        chain.text()
    assert executed == []


def test_completed_sync_response_rejects_callback_returning_coroutine():
    response = llm.get_model("echo").prompt("hello")
    response.text()
    with pytest.raises(TypeError, match="async callback"):
        response.on_done(lambda response: asyncio.sleep(0))
