import pytest

import llm


def _setup(model, monkeypatch, executed, model_calls):
    monkeypatch.setattr(model, "supports_tools", True)

    def lookup():
        executed.append("lookup")
        return "found"

    def chunks(prompt, stream, response, conversation):
        model_calls.append(1)
        if not prompt.tool_results:
            yield "Looking"
            response.add_tool_call(
                llm.ToolCall(name="lookup", arguments={}, tool_call_id="lookup-1")
            )
        else:
            yield "Found"

    async def async_chunks(*args, **kwargs):
        for chunk in chunks(*args, **kwargs):
            yield chunk

    monkeypatch.setattr(
        model, "execute", async_chunks if isinstance(model, llm.AsyncModel) else chunks
    )
    return lookup


def test_chain_text_twice_does_not_rerun_the_chain(mock_model, monkeypatch):
    executed, model_calls = [], []
    lookup = _setup(mock_model, monkeypatch, executed, model_calls)
    conversation = mock_model.conversation()
    chain = conversation.chain("Find it", tools=[lookup])

    first = chain.text()
    assert first == "Looking Found"
    assert executed == ["lookup"]
    assert len(model_calls) == 2
    assert len(conversation.responses) == 2

    # Asking again replays the finished chain
    assert chain.text() == first
    assert executed == ["lookup"]
    assert len(model_calls) == 2
    assert len(conversation.responses) == 2
    assert len(chain._responses) == 2


def test_chain_responses_after_text_replays_the_same_responses(mock_model, monkeypatch):
    executed, model_calls = [], []
    lookup = _setup(mock_model, monkeypatch, executed, model_calls)
    chain = mock_model.chain("Find it", tools=[lookup])

    text = chain.text()
    responses = list(chain.responses())
    assert responses == chain._responses
    assert [response.text() for response in responses] == ["Looking", "Found"]
    assert "".join(chain) == text
    assert executed == ["lookup"]
    assert len(model_calls) == 2


@pytest.mark.asyncio
async def test_async_chain_text_twice_does_not_rerun_the_chain(
    async_mock_model, monkeypatch
):
    executed, model_calls = [], []
    lookup = _setup(async_mock_model, monkeypatch, executed, model_calls)
    conversation = async_mock_model.conversation()
    chain = conversation.chain("Find it", tools=[lookup])

    first = await chain.text()
    assert first == "Looking Found"
    assert await chain.text() == first
    responses = [response async for response in chain.responses()]
    assert responses == chain._responses
    assert executed == ["lookup"]
    assert len(model_calls) == 2
    assert len(conversation.responses) == 2


def test_failed_chain_is_not_marked_complete(mock_model, monkeypatch):
    executed, model_calls = [], []
    lookup = _setup(mock_model, monkeypatch, executed, model_calls)
    chain = mock_model.conversation().chain("Find it", tools=[lookup], chain_limit=1)

    with pytest.raises(ValueError, match="Chain limit of 1 exceeded"):
        chain.text()
    assert not chain._complete
    # Still raises when asked again, rather than replaying a partial chain
    with pytest.raises(ValueError, match="Chain limit of 1 exceeded"):
        chain.text()
