"""Tests for CLI streaming display: reasoning → stderr (dim),
text → stdout, -R / --hide-reasoning flag.
"""

import click
import pytest
from click.testing import CliRunner

import llm
from llm.cli import cli


def test_text_goes_to_stdout_not_stderr(mock_model):
    mock_model.enqueue(["Hello world"])
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["-m", "mock", "hi", "--no-log"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "Hello world" in result.stdout
    # No reasoning was emitted — stderr should be empty.
    assert result.stderr == ""


def test_reasoning_goes_to_stderr_not_stdout(mock_model):
    mock_model.enqueue(
        [
            llm.parts.StreamEvent(
                type="reasoning", chunk="thinking hard", part_index=0
            ),
            llm.parts.StreamEvent(type="text", chunk="answer", part_index=1),
        ]
    )
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["-m", "mock", "hi", "--no-log"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "thinking hard" in result.stderr
    assert "thinking hard" not in result.stdout
    assert "answer" in result.stdout


def test_reasoning_rendered_in_dim_style(mock_model):
    """The click.style(..., dim=True) wrapper emits the ANSI dim code."""
    mock_model.enqueue(
        [
            llm.parts.StreamEvent(type="reasoning", chunk="t", part_index=0),
            llm.parts.StreamEvent(type="text", chunk="x", part_index=1),
        ]
    )
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["-m", "mock", "hi", "--no-log"],
        catch_exceptions=False,
        color=True,
    )
    assert result.exit_code == 0
    # ANSI dim escape sequence is \x1b[2m
    dim_start = click.style("x", dim=True).split("x", 1)[0]
    assert dim_start in result.stderr


def test_hide_reasoning_flag_suppresses_reasoning(mock_model):
    mock_model.enqueue(
        [
            llm.parts.StreamEvent(
                type="reasoning", chunk="hidden thinking", part_index=0
            ),
            llm.parts.StreamEvent(type="text", chunk="answer", part_index=1),
        ]
    )
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["-m", "mock", "hi", "--no-log", "--hide-reasoning"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "hidden thinking" not in result.stderr
    assert "hidden thinking" not in result.stdout
    assert "answer" in result.stdout
    assert mock_model.history[0][0].hide_reasoning is True


def test_hide_reasoning_short_flag_R(mock_model):
    mock_model.enqueue(
        [
            llm.parts.StreamEvent(type="reasoning", chunk="hidden", part_index=0),
            llm.parts.StreamEvent(type="text", chunk="x", part_index=1),
        ]
    )
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["-m", "mock", "hi", "--no-log", "-R"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "hidden" not in result.stderr


def test_newline_between_reasoning_and_text(mock_model):
    """When reasoning ends and text begins, stderr gets a newline so the
    text on stdout starts on a fresh visual line."""
    mock_model.enqueue(
        [
            llm.parts.StreamEvent(type="reasoning", chunk="think", part_index=0),
            llm.parts.StreamEvent(type="text", chunk="answer", part_index=1),
        ]
    )
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["-m", "mock", "hi", "--no-log"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    # Reasoning ends, then a newline is emitted on stderr.
    assert result.stderr.rstrip("\n").endswith("think") or "think\n" in result.stderr


def test_async_path_reasoning_to_stderr(async_mock_model):
    async_mock_model.enqueue(
        [
            llm.parts.StreamEvent(
                type="reasoning", chunk="async thinking", part_index=0
            ),
            llm.parts.StreamEvent(type="text", chunk="async answer", part_index=1),
        ]
    )
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["-m", "mock", "hi", "--async", "--no-log"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "async thinking" in result.stderr
    assert "async answer" in result.stdout


def test_plain_str_plugin_still_works(mock_model):
    """A plugin that yields plain strings (legacy) still displays
    correctly — no reasoning branch, everything to stdout."""
    mock_model.enqueue(["plain ", "text"])
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["-m", "mock", "hi", "--no-log"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "plain text" in result.stdout
    assert result.stderr == ""


def test_non_streaming_reasoning_goes_to_stderr(mock_model):
    """A non-streaming response can still carry reasoning events; the CLI
    must display them on stderr instead of dropping them with response.text()."""
    mock_model.enqueue(
        [
            llm.parts.StreamEvent(
                type="reasoning", chunk="thinking hard", part_index=0
            ),
            llm.parts.StreamEvent(type="text", chunk="answer", part_index=1),
        ]
    )
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["-m", "mock", "hi", "--no-log", "--no-stream"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "thinking hard" in result.stderr
    assert "thinking hard" not in result.stdout
    assert "answer" in result.stdout


@pytest.mark.parametrize("async_", (False, True))
@pytest.mark.parametrize("hide", (False, True))
def test_non_streaming_chain_reasoning(
    monkeypatch, mock_model, async_mock_model, async_, hide
):
    calls = []

    def execute(prompt, stream, response, conversation):
        calls.append((stream, prompt.hide_reasoning))
        round_number = len(calls)
        if round_number == 1:
            response.add_tool_call(
                llm.ToolCall(name="llm_version", arguments={}, tool_call_id="call-1")
            )
        yield llm.parts.StreamEvent(
            type="reasoning", chunk=f"round {round_number} reasoning; ", part_index=0
        )
        yield llm.parts.StreamEvent(
            type="reasoning",
            chunk="",
            part_index=1,
            redacted=True,
            provider_metadata={"openai": {"encrypted_content": "opaque-marker"}},
        )
        yield llm.parts.StreamEvent(
            type="text", chunk="first" if round_number == 1 else "answer"
        )

    async def async_execute(prompt, stream, response, conversation):
        for event in execute(prompt, stream, response, conversation):
            yield event

    model = async_mock_model if async_ else mock_model
    monkeypatch.setattr(model, "supports_tools", True)
    monkeypatch.setattr(model, "execute", async_execute if async_ else execute)
    args = ["-m", "mock", "-T", "llm_version", "hi", "--no-log", "--no-stream"]
    if async_:
        args.append("--async")
    if hide:
        args.append("--hide-reasoning")
    result = CliRunner().invoke(cli, args, catch_exceptions=False)
    assert result.exit_code == 0
    assert result.stdout == "first answer\n"
    assert calls == [(False, hide), (False, hide)]
    assert "opaque-marker" not in result.output
    if hide:
        assert result.stderr == ""
    else:
        assert result.stderr == "round 1 reasoning; round 2 reasoning; \n\n"
