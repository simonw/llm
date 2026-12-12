import asyncio
import json

import httpx2
import pytest
from pytest_httpx2 import IteratorStream

from llm.default_plugins.openai_models import AsyncChat, Chat
from llm.utils import _LogResponse


@pytest.mark.parametrize("async_", [False, True])
@pytest.mark.parametrize("stream", [False, True])
def test_debug_logging(monkeypatch, capsys, async_, stream):
    monkeypatch.setenv("LLM_OPENAI_SHOW_RESPONSES", "1")
    requests = []

    def respond(request):
        requests.append(request)
        return httpx2.Response(
            200,
            headers={"set-cookie": "session=response-secret"},
            content=b'{"result":"logged response"}',
        )

    transport = httpx2.MockTransport(respond)
    monkeypatch.setattr(httpx2, "HTTPTransport", lambda: transport)
    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", lambda: transport)
    model = AsyncChat("gpt-4o-mini") if async_ else Chat("gpt-4o-mini")
    client = model.get_client("key-secret", async_=async_)
    kwargs = {
        "json": {"prompt": "logged request"},
        "headers": {
            "cookie": "session=request-secret",
            "authorization": "Bearer key-secret",
        },
    }

    async def run_async():
        async with (
            client,
            client._client.stream(
                "POST", "https://example.com/test", **kwargs
            ) as response,
        ):
            if stream:
                return b"".join([chunk async for chunk in response.aiter_bytes()])
            return await response.aread()

    if async_:
        body = asyncio.run(run_async())
    else:
        with (
            client,
            client._client.stream(
                "POST", "https://example.com/test", **kwargs
            ) as response,
        ):
            body = b"".join(response.iter_bytes()) if stream else response.read()

    assert body == b'{"result":"logged response"}'
    assert "accept-encoding" not in requests[0].headers
    output = capsys.readouterr().err
    assert "Request: POST https://example.com/test" in output
    assert "Response: status_code=200" in output
    assert "logged request" in output
    assert "logged response" in output
    assert "session=..." in output
    assert "request-secret" not in output
    assert "response-secret" not in output
    assert "key-secret" not in output


@pytest.mark.parametrize("stream", [False, True])
def test_sync_debug_response_decodes_across_chunks(
    monkeypatch, httpx2_mock, capsys, stream
):
    monkeypatch.setenv("LLM_OPENAI_SHOW_RESPONSES", "1")
    text = "café 🌍"
    payload = {
        "id": "debug-response",
        "object": "chat.completion.chunk" if stream else "chat.completion",
        "created": 1,
        "model": "debug-model",
        "choices": [
            {
                "index": 0,
                "delta" if stream else "message": {
                    "role": "assistant",
                    "content": text,
                },
                "finish_reason": "stop",
            }
        ],
    }
    serialized = json.dumps(payload, ensure_ascii=False)
    body = (
        f"data: {serialized}\n\ndata: [DONE]\n\n" if stream else serialized
    ).encode()
    httpx2_mock.add_response(
        url="https://example.com/v1/chat/completions",
        headers={"content-type": "text/event-stream" if stream else "application/json"},
        stream=IteratorStream([body[index : index + 1] for index in range(len(body))]),
    )
    model = Chat("debug-model", api_base="https://example.com/v1")
    assert model.prompt("Hello", key="test-placeholder", stream=stream).text() == text
    assert serialized in capsys.readouterr().err


@pytest.mark.parametrize("body", [b"invalid\xff", b"unfinished\xf0\x9f"])
def test_sync_debug_does_not_change_response_bytes(body, capsys):
    response = _LogResponse(200, stream=IteratorStream([body]))
    try:
        assert response.read() == body
    finally:
        response.close()
    assert capsys.readouterr().err == body.decode("utf-8", errors="replace") + "\n"
