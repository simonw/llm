import asyncio

import pytest

import llm


@pytest.mark.asyncio
async def test_async_model(async_mock_model):
    gathered = []
    async_mock_model.enqueue(["hello world"])
    async for chunk in async_mock_model.prompt("hello"):
        gathered.append(chunk)
    assert gathered == ["hello world"]
    # Not as an iterator
    async_mock_model.enqueue(["hello world"])
    response = await async_mock_model.prompt("hello")
    text = await response.text()
    assert text == "hello world"
    assert isinstance(response, llm.AsyncResponse)
    usage = await response.usage()
    assert usage.input == 1
    assert usage.output == 1
    assert usage.details is None


@pytest.mark.asyncio
async def test_async_model_conversation(async_mock_model):
    async_mock_model.enqueue(["joke 1"])
    conversation = async_mock_model.conversation()
    response = await conversation.prompt("joke")
    text = await response.text()
    assert text == "joke 1"
    async_mock_model.enqueue(["joke 2"])
    response2 = await conversation.prompt("again")
    text2 = await response2.text()
    assert text2 == "joke 2"


@pytest.mark.asyncio
async def test_async_on_done(async_mock_model):
    async_mock_model.enqueue(["hello world"])
    response = await async_mock_model.prompt(prompt="hello")
    caught = []

    def done(response):
        caught.append(response)

    assert len(caught) == 0
    await response.on_done(done)
    await response.text()
    assert response._done
    assert len(caught) == 1


@pytest.mark.asyncio
async def test_async_conversation(async_mock_model):
    async_mock_model.enqueue(["one"])
    conversation = async_mock_model.conversation()
    response1 = await conversation.prompt("hi").text()
    async_mock_model.enqueue(["two"])
    response2 = await conversation.prompt("hi").text()
    assert response1 == "one"
    assert response2 == "two"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["cancel_text", "cancel_events", "close_events"])
async def test_cancelled_response_cannot_finish_on_later_read(mode):
    waiting = asyncio.Event()

    class SlowModel(llm.AsyncModel):
        model_id = "slow"

        async def execute(self, prompt, stream, response, conversation):
            yield "partial"
            waiting.set()
            await asyncio.Event().wait()

    conversation = SlowModel().conversation()
    response = conversation.prompt("hello")
    completed = []
    await response.on_done(completed.append)
    chunks = aiter(response) if mode == "cancel_text" else response.astream_events()
    await anext(chunks)
    if mode == "close_events":
        await chunks.aclose()
    else:
        read = asyncio.create_task(anext(chunks))
        await asyncio.wait_for(waiting.wait(), timeout=2)
        read.cancel()
        with pytest.raises(asyncio.CancelledError):
            await read

    with pytest.raises(RuntimeError, match="cancelled"):
        await response.usage()
    with pytest.raises(RuntimeError, match="cancelled"):
        await response.text()
    assert not completed
    assert not conversation.responses


@pytest.mark.asyncio
@pytest.mark.parametrize("close_after_last_chunk", [True, False])
async def test_async_event_stream_completion(async_mock_model, close_after_last_chunk):
    async_mock_model.enqueue(["one ", "two"])
    conversation = async_mock_model.conversation()
    response = conversation.prompt("q")
    events = response.astream_events()
    seen = []
    async for event in events:
        seen.append(event.chunk)
        if close_after_last_chunk and len(seen) == 2:
            break
    await events.aclose()

    assert seen == ["one ", "two"]
    # The model reports usage only after yielding the last chunk.
    if close_after_last_chunk:
        with pytest.raises(RuntimeError, match="cancelled"):
            await response.text()
        assert response.output_tokens is None
        assert not conversation.responses
    else:
        assert await response.text() == "one two"
        assert (await response.usage()).output == 2
        assert conversation.responses == [response]
