import json

import pydantic
import pytest
from click.testing import CliRunner

import llm
from llm.cli import cli
from llm.plugins import pm


@pytest.mark.parametrize(
    "args,expected_options,expected_error",
    (
        (
            ["gpt-4o-mini", "temperature", "0.5"],
            {"gpt-4o-mini": {"temperature": "0.5"}},
            None,
        ),
        (
            ["gpt-4o-mini", "temperature", "invalid"],
            {},
            "Error: temperature\n  Input should be a valid number",
        ),
        (
            ["gpt-4o-mini", "not-an-option", "invalid"],
            {},
            "Extra inputs are not permitted",
        ),
    ),
)
def test_set_model_default_options(user_path, args, expected_options, expected_error):
    path = user_path / "model_options.json"
    assert not path.exists()
    runner = CliRunner()
    result = runner.invoke(cli, ["models", "options", "set"] + args)
    if not expected_error:
        assert result.exit_code == 0
        assert path.exists()
        data = json.loads(path.read_text("utf-8"))
        assert data == expected_options
    else:
        assert result.exit_code == 1
        assert expected_error in result.output


@pytest.mark.parametrize("command", ("prompt", "save", "chat", "set"))
def test_nested_model_option_validation_error(user_path, command):
    class NestedOptionsModel(llm.Model):
        model_id = "nested-options"

        class Options(llm.Options):
            numbers: pydantic.Json[list[int]]

        def execute(self, prompt, stream, response, conversation):
            pytest.fail("Invalid options should not execute the model")
            yield

    class Plugin:
        @llm.hookimpl
        def register_models(self, register):
            register(NestedOptionsModel())

    plugin = Plugin()
    pm.register(plugin)
    try:
        if command == "set":
            args = ["models", "options", "set", "nested-options", "numbers", '["bad"]']
        else:
            args = [
                "chat" if command == "chat" else "prompt",
                "-m",
                "nested-options",
                "-o",
                "numbers",
                '["bad"]',
            ]
            if command == "save":
                args += ["--save", "invalid-options"]
        result = CliRunner().invoke(cli, args, catch_exceptions=False)
    finally:
        pm.unregister(plugin)

    assert result.exit_code == 1
    assert "numbers, 0\n  Input should be a valid integer" in result.output
    assert not (user_path / "model_options.json").exists()
    assert not (user_path / "templates" / "invalid-options.yaml").exists()


@pytest.mark.parametrize(
    "action, original, message",
    [
        ("set", b'{"other-model": {"temperature": 0.7},}', "Invalid JSON"),
        ("set", b'{"other-model": {"note": "\xff"}}', "UTF-8"),
        ("clear", b'{"gpt-4o-mini": {"temperature": "\xff"}}', "UTF-8"),
        ("set", b"[]", "JSON object"),
        ("set", b'{"gpt-4o-mini": null}', "JSON object"),
    ],
)
def test_model_options_preserve_invalid_file(user_path, action, original, message):
    path = user_path / "model_options.json"
    path.write_binary(original)
    args = ["models", "options", action, "gpt-4o-mini", "temperature"]
    if action == "set":
        args.append("0.5")

    result = CliRunner().invoke(cli, args, catch_exceptions=False)

    assert path.read_binary() == original
    assert result.exit_code == 1
    assert "model_options.json" in result.output
    assert message in result.output


@pytest.mark.parametrize(
    "args",
    [
        ["list"],
        ["show", "other-model"],
        ["set", "gpt-4o-mini", "temperature", "0.5"],
        ["clear", "gpt-4o-mini", "top_p"],
    ],
)
def test_model_options_preserve_utf8(user_path, args):
    path = user_path / "model_options.json"
    expected = {"other-model": {"note": "café"}, "gpt-4o-mini": {"top_p": 0.9}}
    path.write_text(json.dumps(expected, ensure_ascii=False), "utf-8")

    result = CliRunner().invoke(cli, ["models", "options", *args])

    assert result.exit_code == 0
    if args[0] == "set":
        expected["gpt-4o-mini"]["temperature"] = "0.5"
    elif args[0] == "clear":
        del expected["gpt-4o-mini"]
    else:
        assert "note: café" in result.output
    assert json.loads(path.read_binary()) == expected


def test_model_options_list_and_show(user_path):
    (user_path / "model_options.json").write_text(
        json.dumps(
            {"gpt-4o-mini": {"temperature": 0.5}, "gpt-4o": {"temperature": 0.7}}
        ),
        "utf-8",
    )
    runner = CliRunner()
    result = runner.invoke(cli, ["models", "options", "list"])
    assert result.exit_code == 0
    assert (
        result.output
        == "gpt-4o-mini:\n  temperature: 0.5\ngpt-4o:\n  temperature: 0.7\n"
    )
    result = runner.invoke(cli, ["models", "options", "show", "gpt-4o-mini"])
    assert result.exit_code == 0
    assert result.output == "temperature: 0.5\n"


def test_model_options_clear(user_path):
    path = user_path / "model_options.json"
    path.write_text(
        json.dumps(
            {
                "gpt-4o-mini": {"temperature": 0.5},
                "gpt-4o": {"temperature": 0.7, "top_p": 0.9},
            }
        ),
        "utf-8",
    )
    assert path.exists()
    runner = CliRunner()
    # Clear all for gpt-4o-mini
    result = runner.invoke(cli, ["models", "options", "clear", "gpt-4o-mini"])
    assert result.exit_code == 0
    # Clear just top_p for gpt-4o
    result2 = runner.invoke(cli, ["models", "options", "clear", "gpt-4o", "top_p"])
    assert result2.exit_code == 0
    data = json.loads(path.read_text("utf-8"))
    assert data == {"gpt-4o": {"temperature": 0.7}}


def test_prompt_uses_model_options(user_path):
    path = user_path / "model_options.json"
    path.write_text("{}", "utf-8")
    # Prompt should not use an option
    runner = CliRunner()
    result = runner.invoke(cli, ["-m", "echo", "prompt"])
    assert result.exit_code == 0
    assert json.loads(result.output) == {
        "prompt": "prompt",
        "system": "",
        "attachments": [],
        "stream": True,
        "previous": [],
    }

    # Now set an option
    path.write_text(json.dumps({"echo": {"example_bool": True}}), "utf-8")

    result2 = runner.invoke(cli, ["-m", "echo", "prompt"])
    assert result2.exit_code == 0
    assert json.loads(result2.output) == {
        "prompt": "prompt",
        "system": "",
        "attachments": [],
        "stream": True,
        "previous": [],
        "options": {"example_bool": True},
    }

    # Option can be over-ridden
    result3 = runner.invoke(
        cli, ["-m", "echo", "prompt", "-o", "example_bool", "false"]
    )
    assert result3.exit_code == 0
    assert json.loads(result3.output) == {
        "prompt": "prompt",
        "system": "",
        "attachments": [],
        "stream": True,
        "previous": [],
        "options": {"example_bool": False},
    }
    # Using an alias should also pick up that option
    aliases_path = user_path / "aliases.json"
    aliases_path.write_text('{"e": "echo"}', "utf-8")
    result4 = runner.invoke(cli, ["-m", "e", "prompt"])
    assert result4.exit_code == 0
    assert json.loads(result4.output) == {
        "prompt": "prompt",
        "system": "",
        "attachments": [],
        "stream": True,
        "previous": [],
        "options": {"example_bool": True},
    }
