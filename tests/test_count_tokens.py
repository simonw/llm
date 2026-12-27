import json

import pytest
from click.testing import CliRunner

import llm
from llm.cli import cli


@pytest.fixture
def count_endpoint(httpx2_mock):
    httpx2_mock.add_response(
        method="POST",
        url="https://api.openai.com/v1/responses/input_tokens",
        json={"object": "response.input_tokens", "input_tokens": 42},
    )
    return httpx2_mock


@pytest.mark.parametrize("async_", [False, True])
def test_count_tokens(count_endpoint, async_, tmp_path, logs_db):
    image = tmp_path / "image.png"
    image.write_bytes(b"abc")
    args = [
        "-m",
        "gpt-5.6-luna",
        "Describe this",
        "-s",
        "Be brief",
        "--at",
        str(image),
        "image/png",
        "--tool",
        "llm_time",
        "-o",
        "max_tokens",
        "100",
        "--key",
        "test-key",
        "--count-tokens",
    ]
    if async_:
        args.append("--async")
    result = CliRunner().invoke(cli, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert result.output == "42\n"
    assert logs_db["turns"].count == 0
    [request] = count_endpoint.get_requests()
    assert request.headers["authorization"] == "Bearer test-key"
    body = json.loads(request.content)
    assert body["model"] == "gpt-5.6-luna"
    assert body["instructions"] == "Be brief"
    assert body["tools"][0]["name"] == "llm_time"
    [message] = body["input"]
    assert message["content"][0] == {"type": "input_text", "text": "Describe this"}
    assert message["content"][1]["image_url"] == "data:image/png;base64,YWJj"
    assert not {"max_output_tokens", "store", "stream", "include"} & body.keys()


def test_count_tokens_continue(count_endpoint, mock_openai_responses, logs_db):
    mock_openai_responses(text="Paris")
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "-m",
            "gpt-5.6-luna",
            "Capital of France?",
            "--no-stream",
            "--key",
            "test-key",
        ],
    )
    assert result.exit_code == 0, result.output
    result = runner.invoke(
        cli, ["-c", "And Spain?", "--count-tokens", "--key", "test-key"]
    )
    assert result.exit_code == 0, result.output
    assert result.output == "42\n"
    assert logs_db["turns"].count == 1
    body = json.loads(count_endpoint.get_requests()[-1].content)
    assert body["input"] == [
        {"role": "user", "content": "Capital of France?"},
        {"role": "assistant", "content": "Paris"},
        {"role": "user", "content": "And Spain?"},
    ]


def test_count_tokens_unsupported():
    result = CliRunner().invoke(
        cli, ["-m", "mock", "hello", "--count-tokens"], catch_exceptions=False
    )
    assert result.exit_code == 1
    assert "does not support token counting" in result.output
    with pytest.raises(NotImplementedError, match="does not support token counting"):
        llm.get_model("mock").count_tokens("hello")


def test_count_tokens_chat_completions(httpx2_mock, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    result = CliRunner().invoke(
        cli,
        [
            "-m",
            "gpt-5.6-luna",
            "hello",
            "-o",
            "chat_completions",
            "1",
            "--count-tokens",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 1
    assert "chat_completions" in result.output
    assert not httpx2_mock.get_requests()


def test_model_count_tokens(count_endpoint):
    model = llm.get_model("gpt-5.6-luna")
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    assert model.count_tokens("hello", schema=schema, key="test-key") == 42
    body = json.loads(count_endpoint.get_requests()[0].content)
    assert body["text"]["format"]["schema"] == schema


@pytest.mark.asyncio
async def test_async_model_count_tokens(count_endpoint):
    model = llm.get_async_model("gpt-5.6-luna")
    assert await model.count_tokens("hello", key="test-key") == 42


def test_count_tokens_plugin(monkeypatch):
    class CountingModel(llm.KeyModel):
        model_id = "counting"
        needs_key = "counting"
        key_env_var = "COUNTING_API_KEY"
        supports_count_tokens = True

        def count_prompt_tokens(self, prompt, *, key=None):
            assert key == "from-env"
            assert prompt.prompt == "test"
            return 0

        def execute(self, prompt, stream, response, conversation, key):
            pytest.fail("Counting must not execute the prompt")

    monkeypatch.setenv("COUNTING_API_KEY", "from-env")
    assert CountingModel().count_tokens("test") == 0
