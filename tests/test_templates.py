import json
import os
import pathlib
import textwrap
from importlib.metadata import version
from unittest import mock

import pytest
import yaml
from click.testing import CliRunner

from llm import Attachment, Fragment, Template, Toolbox, hookimpl, user_dir
from llm.cli import cli
from llm.plugins import pm


@pytest.mark.parametrize(
    "prompt,system,defaults,params,expected_prompt,expected_system,expected_error",
    (
        ("S: $input", None, None, {}, "S: input", None, None),
        ("S: $input", "system", None, {}, "S: input", "system", None),
        ("No vars", None, None, {}, "No vars", None, None),
        ("$one and $two", None, None, {}, None, None, "Missing variables: one, two"),
        ("$one and $two", None, None, {"one": 1, "two": 2}, "1 and 2", None, None),
        ("$one and $two", None, {"one": 1}, {"two": 2}, "1 and 2", None, None),
        ("$one and $$2", None, None, {"one": 1}, "1 and $2", None, None),
        (
            "$one and $two",
            None,
            {"one": 99},
            {"one": 1, "two": 2},
            "1 and 2",
            None,
            None,
        ),
    ),
)
def test_template_evaluate(
    prompt, system, defaults, params, expected_prompt, expected_system, expected_error
):
    t = Template(name="t", prompt=prompt, system=system, defaults=defaults)
    if expected_error:
        with pytest.raises(Template.MissingVariables) as ex:
            prompt, system = t.evaluate("input", params)
        assert ex.value.args[0] == expected_error
    else:
        prompt, system = t.evaluate("input", params)
        assert prompt == expected_prompt
        assert system == expected_system


def test_templates_list_no_templates_found():
    runner = CliRunner()
    result = runner.invoke(cli, ["templates", "list"])
    assert result.exit_code == 0
    assert result.output == ""


@pytest.mark.parametrize("args", (["templates", "list"], ["templates"]))
def test_templates_list(templates_path, args):
    (templates_path / "one.yaml").write_text("template one", "utf-8")
    (templates_path / "two.yaml").write_text("template two", "utf-8")
    (templates_path / "three.yaml").write_text(
        "template three is very long " * 4, "utf-8"
    )
    (templates_path / "four.yaml").write_text(
        "'this one\n\nhas newlines in it'", "utf-8"
    )
    (templates_path / "both.yaml").write_text(
        "system: summarize this\nprompt: $input", "utf-8"
    )
    (templates_path / "sys.yaml").write_text("system: Summarize this", "utf-8")
    (templates_path / "invalid.yaml").write_text("system2: This is invalid", "utf-8")
    runner = CliRunner()
    result = runner.invoke(cli, args)
    assert result.exit_code == 0
    assert result.output == (
        "both  : system: summarize this prompt: $input\n"
        "four  : this one has newlines in it\n"
        "one   : template one\n"
        "sys   : system: Summarize this\n"
        "three : template three is very long template three is very long template thre...\n"
        "two   : template two\n"
    )


@pytest.mark.parametrize(
    "content,location",
    (
        ("attachments: [123]", "attachments, 0"),
        (
            "attachment_types: [{type: text/plain, value: 123}]",
            "attachment_types, 0, value",
        ),
    ),
)
@pytest.mark.parametrize("list_templates", (False, True))
def test_template_nested_validation_error(
    templates_path, content, location, list_templates
):
    (templates_path / "invalid.yaml").write_text(content, "utf-8")
    (templates_path / "valid.yaml").write_text("A valid prompt", "utf-8")
    args = ["templates", "list"] if list_templates else ["-t", "invalid", "hi"]
    result = CliRunner().invoke(cli, args, catch_exceptions=False)
    if list_templates:
        assert result.exit_code == 0
        assert result.output == "valid : A valid prompt\n"
    else:
        assert result.exit_code == 1
        assert location in result.output
        assert "Input should be a valid string" in result.output


@pytest.mark.parametrize(
    "args,expected,expected_error",
    (
        (["-m", "4o", "hello"], {"model": "gpt-4o", "prompt": "hello"}, None),
        (["hello $foo"], {"prompt": "hello $foo"}, None),
        (["--system", "system"], {"system": "system"}, None),
        (["-t", "template"], None, "--save cannot be used with --template"),
        pytest.param(
            ["--fragment-param", "code", "missing.txt"],
            None,
            "--save cannot be used with --fragment-param",
            id="fragment_param",
        ),
        (["--continue"], None, "--save cannot be used with --continue"),
        (["--cid", "123"], None, "--save cannot be used with --cid"),
        (["--conversation", "123"], None, "--save cannot be used with --cid"),
        (
            ["Say hello as $name", "-p", "name", "default-name"],
            {"prompt": "Say hello as $name", "defaults": {"name": "default-name"}},
            None,
        ),
        # Options
        (
            ["-o", "temperature", "0.5", "--system", "in french"],
            {"system": "in french", "options": {"temperature": 0.5}},
            None,
        ),
        # -x/--extract should be persisted:
        (
            ["--system", "write python", "--extract"],
            {"system": "write python", "extract": True},
            None,
        ),
        # So should schemas (and should not sort properties)
        (
            [
                "--schema",
                '{"properties": {"b": {"type": "string"}, "a": {"type": "string"}}}',
            ],
            {
                "schema_object": {
                    "properties": {"b": {"type": "string"}, "a": {"type": "string"}}
                }
            },
            None,
        ),
        # And fragments and system_fragments
        (
            ["--fragment", "f1.txt", "--system-fragment", "https://example.com/f2.txt"],
            {
                "fragments": ["f1.txt"],
                "system_fragments": ["https://example.com/f2.txt"],
            },
            None,
        ),
        # And attachments and attachment_types
        (
            ["--attachment", "a.txt", "--attachment-type", "b.txt", "text/plain"],
            {
                "attachments": ["a.txt"],
                "attachment_types": [{"type": "text/plain", "value": "b.txt"}],
            },
            None,
        ),
        # Model option using an enum: https://github.com/simonw/llm/issues/1237
        (
            ["-m", "gpt-5.1", "-o", "reasoning_effort", "minimal"],
            {
                "model": "gpt-5.1",
                "options": {"reasoning_effort": "minimal"},
            },
            None,
        ),
    ),
)
def test_templates_prompt_save(
    templates_path, args, expected, expected_error, tmp_path, monkeypatch
):
    assert not (templates_path / "saved.yaml").exists()
    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    # Create a file to test attachment
    pathlib.Path("a.txt").write_text("attachment", "utf-8")
    pathlib.Path("b.txt").write_text("attachment type", "utf-8")
    result = runner.invoke(cli, args + ["--save", "saved"], catch_exceptions=False)
    if not expected_error:
        assert result.exit_code == 0
        yaml_data = yaml.safe_load((templates_path / "saved.yaml").read_text("utf-8"))
        # Adjust attachment and attachment_types paths to be just the filename
        if "attachments" in yaml_data:
            yaml_data["attachments"] = [
                os.path.basename(path) for path in yaml_data["attachments"]
            ]
        for item in yaml_data.get("attachment_types", []):
            item["value"] = os.path.basename(item["value"])
        assert yaml_data == expected
    else:
        assert result.exit_code == 1
        assert expected_error in result.output


def test_templates_error_on_missing_schema(templates_path):
    runner = CliRunner()
    runner.invoke(
        cli, ["the-prompt", "--save", "prompt_no_schema"], catch_exceptions=False
    )
    # This should complain about no schema
    result = runner.invoke(
        cli, ["hi", "--schema", "t:prompt_no_schema"], catch_exceptions=False
    )
    assert result.output == "Error: Template 'prompt_no_schema' has no schema\n"
    # And this is just an invalid template
    result2 = runner.invoke(
        cli, ["hi", "--schema", "t:bad_template"], catch_exceptions=False
    )
    assert result2.output == "Error: Invalid template: bad_template\n"


@mock.patch.dict(os.environ, {"OPENAI_API_KEY": "X"})
@pytest.mark.parametrize(
    "template,input_text,extra_args,expected_model,expected_input,expected_error,expected_options",
    (
        (
            "'Summarize this: $input'",
            "Input text",
            ["-m", "gpt-4o-mini"],
            "gpt-4o-mini",
            "Summarize this: Input text",
            None,
            None,
        ),
        (
            "prompt: 'Summarize this: $input'\nmodel: gpt-4o",
            "Input text",
            [],
            "gpt-4o",
            "Summarize this: Input text",
            None,
            None,
        ),
        (
            "prompt: 'Summarize this: $input'",
            "Input text",
            ["-m", "4o"],
            "gpt-4o",
            "Summarize this: Input text",
            None,
            None,
        ),
        # -s system prompt should over-ride template system prompt
        pytest.param(
            "boo",
            "Input text",
            ["-m", "gpt-4o-mini", "-s", "custom system"],
            "gpt-4o-mini",
            [
                {"role": "system", "content": "custom system"},
                {"role": "user", "content": "boo\nInput text"},
            ],
            None,
            None,
            marks=pytest.mark.httpx2_mock(),
        ),
        pytest.param(
            "prompt: 'Say $hello'",
            "Input text",
            [],
            None,
            None,
            "Error: Missing variables: hello",
            None,
            marks=pytest.mark.httpx2_mock(),
        ),
        # Template generated prompt should combine with CLI prompt
        (
            "prompt: 'Say $hello'",
            "Input text",
            ["-m", "gpt-4o-mini", "-p", "hello", "Blah"],
            "gpt-4o-mini",
            "Say Blah\nInput text",
            None,
            None,
        ),
        (
            "prompt: 'Say pelican'",
            "",
            ["-m", "gpt-4o-mini"],
            "gpt-4o-mini",
            "Say pelican",
            None,
            None,
        ),
        # Template with just a system prompt
        (
            "system: 'Summarize this'",
            "Input text",
            ["-m", "gpt-4o-mini"],
            "gpt-4o-mini",
            [
                {"content": "Summarize this", "role": "system"},
                {"content": "Input text", "role": "user"},
            ],
            None,
            None,
        ),
        # Options
        (
            "prompt: 'Summarize this: $input'\noptions:\n  temperature: 0.5",
            "Input text",
            ["-m", "gpt-4o-mini"],
            "gpt-4o-mini",
            "Summarize this: Input text",
            None,
            {"temperature": 0.5},
        ),
        # Should be over-ridden by CLI
        (
            "prompt: 'Summarize this: $input'\noptions:\n  temperature: 0.5",
            "Input text",
            ["-m", "gpt-4o-mini", "-o", "temperature", "0.7"],
            "gpt-4o-mini",
            "Summarize this: Input text",
            None,
            {"temperature": 0.7},
        ),
    ),
)
def test_execute_prompt_with_a_template(
    templates_path,
    mocked_openai_chat,
    template,
    input_text,
    extra_args,
    expected_model,
    expected_input,
    expected_error,
    expected_options,
):
    (templates_path / "template.yaml").write_text(template, "utf-8")
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["--no-stream", "-t", "template"]
        + ([input_text] if input_text else [])
        + extra_args,
        catch_exceptions=False,
    )
    if isinstance(expected_input, str):
        expected_messages = [{"role": "user", "content": expected_input}]
    else:
        expected_messages = expected_input

    if expected_error is None:
        assert result.exit_code == 0
        last_request = mocked_openai_chat.get_requests()[-1]
        expected_data = {
            "model": expected_model,
            "messages": expected_messages,
            "stream": False,
        }
        if expected_options:
            expected_data.update(expected_options)
        assert json.loads(last_request.content) == expected_data
    else:
        assert result.exit_code == 1
        assert result.output.strip() == expected_error
        mocked_openai_chat.reset()


@mock.patch.dict(os.environ, {"OPENAI_API_KEY": "X"})
def test_execute_prompt_with_multiple_templates_in_order(
    templates_path, mocked_openai_chat
):
    (templates_path / "configuration.yaml").write_text(
        "model: gpt-4o\noptions:\n  temperature: 0.5", "utf-8"
    )
    (templates_path / "instruction.yaml").write_text(
        "prompt: 'Summarize this: $input'", "utf-8"
    )
    (templates_path / "wrapper.yaml").write_text(
        "prompt: 'Be concise. $input'", "utf-8"
    )

    result = CliRunner().invoke(
        cli,
        [
            "--no-stream",
            "-t",
            "configuration",
            "-t",
            "instruction",
            "-t",
            "wrapper",
            "Input text",
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    request = mocked_openai_chat.get_requests()[-1]
    assert json.loads(request.content) == {
        "model": "gpt-4o",
        "messages": [
            {
                "role": "user",
                "content": "Be concise. Summarize this: Input text",
            }
        ],
        "stream": False,
        "temperature": 0.5,
    }


@pytest.mark.parametrize(
    "template,expected",
    (
        (
            "system: system\nprompt: prompt",
            {
                "prompt": "prompt",
                "system": "system",
                "attachments": [],
                "stream": True,
                "previous": [],
            },
        ),
        (
            "prompt: |\n  This is\n  ```\n  code to extract\n  ```",
            {
                "prompt": "This is\n```\ncode to extract\n```",
                "system": "",
                "attachments": [],
                "stream": True,
                "previous": [],
            },
        ),
        # Now try that with extract: true
        (
            'extract: true\nprompt: |\n  {"raw": "This is\\n```\\ncode to extract\\n```"}',
            "code to extract",
        ),
    ),
)
def test_execute_prompt_from_template_url(httpx2_mock, template, expected):
    httpx2_mock.add_response(
        url="https://example.com/prompt.yaml",
        method="GET",
        text=template,
        status_code=200,
    )
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["-t", "https://example.com/prompt.yaml", "-m", "echo"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    if isinstance(expected, dict):
        assert json.loads(result.output.strip()) == expected
    else:
        assert result.output.strip() == expected


def test_fragment_params_place_each_source_in_its_block(
    templates_path, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (templates_path / "admin.yaml").write_text(
        "prompt: |-\n"
        "  <example-model>$example</example-model>\n"
        "  <example-model-admin>${admin}</example-model-admin>\n"
        "  <model>$target</model>\n"
        "  ${input}\n"
        "  $task",
        "utf-8",
    )
    (tmp_path / "example.py").write_text("class Book: ...", "utf-8")
    (tmp_path / "admin.py").write_text("class BookAdmin: ...", "utf-8")
    (tmp_path / "target.py").write_text('label = "$input {{ title }}"', "utf-8")
    (tmp_path / "context.txt").write_text("Django", "utf-8")

    result = CliRunner().invoke(
        cli,
        [
            "-m",
            "echo",
            "-t",
            "admin",
            "-f",
            "context.txt",
            "-p",
            "task",
            "Write an admin class.",
        ]
        + ["--fragment-param", "target", "target.py"]
        + ["--fragment-param", "admin", "admin.py"]
        + ["--fragment-param", "example", "example.py"],
        input="Use the same style.",
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["prompt"] == (
        "Django\n"
        "<example-model>class Book: ...</example-model>\n"
        "<example-model-admin>class BookAdmin: ...</example-model-admin>\n"
        '<model>label = "$input {{ title }}"</model>\n'
        "Use the same style.\n"
        "Write an admin class."
    )


@pytest.mark.parametrize("with_attachment", [False, True])
def test_fragment_param_loader(templates_path, monkeypatch, with_attachment):
    def load(argument):
        fragments = [Fragment(argument + " one"), Fragment(argument + " two")]
        if with_attachment:
            fragments.append(Attachment(content=b"image", type="image/png"))
        return fragments

    monkeypatch.setattr("llm.cli.get_fragment_loaders", lambda: {"sections": load})
    (templates_path / "summary.yaml").write_text("system: 'Context [$parts]'", "utf-8")

    result = CliRunner().invoke(
        cli,
        [
            "-m",
            "echo",
            "-t",
            "summary",
            "--fragment-param",
            "parts",
            "sections:Part",
            "Summarize",
        ],
        catch_exceptions=False,
    )

    if with_attachment:
        assert result.exit_code == 1
        assert "disallowed attachment" in result.output
    else:
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["system"] == "Context [Part one\nPart two]"


@pytest.mark.parametrize(
    "args,exit_code,error",
    (
        (
            ["--fragment-param", "code", "missing.txt"],
            2,
            "--fragment-param requires --template",
        ),
        (
            ["-t", "check", "--fragment-param", "input", "missing.txt"],
            2,
            "'input' is reserved",
        ),
        (
            ["-t", "check", "--fragment-param", "unused", "missing.txt"],
            2,
            "unused",
        ),
        (
            [
                "-t",
                "check",
                "-p",
                "code",
                "literal",
                "--fragment-param",
                "code",
                "missing.txt",
            ],
            2,
            "Multiple values for template parameter 'code'",
        ),
        (
            ["-t", "check", "--fragment-param", "code", "missing.txt"],
            1,
            "Could not load fragment for 'code': Fragment 'missing.txt' not found",
        ),
        (
            ["chat", "-t", "check", "--fragment-param", "code", "-"],
            2,
            "Standard input is already in use",
        ),
        (
            ["-t", "check", "-f", "-", "--fragment-param", "code", "-"],
            2,
            "Standard input is already in use",
        ),
        (
            [
                "-t",
                "check",
                "--fragment-param",
                "code",
                "-",
                "--fragment-param",
                "other",
                "-",
            ],
            2,
            "Standard input is already in use",
        ),
    ),
)
def test_fragment_param_errors(templates_path, mock_model, args, exit_code, error):
    (templates_path / "check.yaml").write_text(
        "prompt: 'Compare $code and $other'", "utf-8"
    )

    result = CliRunner().invoke(cli, [*args, "-m", "mock"], catch_exceptions=False)

    assert result.exit_code == exit_code
    assert error in result.output
    assert not mock_model.history


def test_fragment_param_from_stdin(templates_path):
    (templates_path / "check.yaml").write_text("prompt: '$input [$code]'", "utf-8")

    result = CliRunner().invoke(
        cli,
        ["-m", "echo", "-t", "check", "--fragment-param", "code", "-", "Review"],
        input="first line\nsecond line",
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["prompt"] == "Review [first line\nsecond line]"


def test_fragment_param_http_error(templates_path, httpx2_mock):
    (templates_path / "check.yaml").write_text("prompt: 'Check $code'", "utf-8")
    url = "https://example.com/snippet.py"
    httpx2_mock.add_response(url=url, status_code=404, is_optional=True)

    result = CliRunner().invoke(
        cli,
        ["-m", "echo", "-t", "check", "--fragment-param", "code", url],
        catch_exceptions=False,
    )

    assert result.exit_code == 1
    assert "Could not load fragment for 'code'" in result.output
    assert "404" in result.output


def test_execute_prompt_from_template_path(tmp_path):
    runner = CliRunner()
    path = tmp_path / "my-template.yaml"
    path.write_text("system: system\nprompt: prompt", "utf-8")
    result = runner.invoke(
        cli,
        ["-t", str(path), "-m", "echo"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "prompt": "prompt",
        "system": "system",
        "attachments": [],
        "stream": True,
        "previous": [],
    }


def test_template_respects_cli_extract_flag(
    mocked_openai_chat_returning_fenced_code, templates_path
):
    (templates_path / "code.yaml").write_text("prompt: Write code", "utf-8")
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["-t", "code", "-m", "gpt-4o-mini", "--key", "x", "-x"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "```" not in result.output
    assert result.output.strip() == "function foo() {\n  return 'bar';\n}"


FUNCTIONS_EXAMPLE = """
def greet(name: str) -> str:
    return f"Hello, {name}!"
"""


class Greeting(Toolbox):
    def __init__(self, greeting: str):
        self.greeting = greeting

    def greet(self, name: str) -> str:
        "Greet name with a greeting"
        return f"{self.greeting}, {name}!"


class GreetingsPlugin:
    __name__ = "GreetingsPlugin"

    @hookimpl
    def register_tools(self, register):
        register(Greeting)


@pytest.mark.parametrize(
    "source,expected_tool_success,expected_functions_success",
    (
        ("alias", True, True),
        ("file", True, True),
        # Loaded from URL or plugin = functions: should not work
        ("url", True, False),
        ("plugin", True, False),
    ),
)
def test_tools_in_templates(
    source, expected_tool_success, expected_functions_success, httpx2_mock, tmpdir
):
    template_yaml = textwrap.dedent("""
    name: test
    tools:
    - llm_version
    - Greeting("hi")
    functions: |
      def demo():
          return "Demo"
    """)
    args = []

    def before():
        pass

    def after():
        pass

    if source == "alias":
        args = ["-t", "test"]
        (user_dir() / "templates").mkdir(parents=True, exist_ok=True)
        (user_dir() / "templates" / "test.yaml").write_text(template_yaml, "utf-8")
    elif source == "file":
        (tmpdir / "test.yaml").write_text(template_yaml, "utf-8")
        args = ["-t", str(tmpdir / "test.yaml")]
    elif source == "url":
        httpx2_mock.add_response(
            url="https://example.com/test.yaml",
            method="GET",
            text=template_yaml,
            status_code=200,
            is_reusable=True,
        )
        args = ["-t", "https://example.com/test.yaml"]
    elif source == "plugin":

        class LoadTemplatePlugin:
            __name__ = "LoadTemplatePlugin"

            @hookimpl
            def register_template_loaders(self, register):
                register(
                    "tool-template",
                    lambda s: Template(
                        name="tool-template",
                        tools=["llm_version", 'Greeting("hi")'],
                        functions=FUNCTIONS_EXAMPLE,
                    ),
                )

        def before():
            pm.register(LoadTemplatePlugin(), name="test-tools-in-templates")

        def after():
            pm.unregister(name="test-tools-in-templates")

        args = ["-t", "tool-template:"]

    before()
    pm.register(GreetingsPlugin(), name="greetings-plugin")
    try:
        runner = CliRunner()
        # Test llm_version, then Greeting, then demo
        for tool_call, text, should_be_present in (
            ({"name": "llm_version"}, version("llm"), True),
            (
                {"name": "Greeting_greet", "arguments": {"name": "Alice"}},
                "hi, Alice",
                expected_tool_success,
            ),
            (
                {"name": "Greeting_greet", "arguments": {"name": "Bob"}},
                "hi, Bob!",
                expected_tool_success,
            ),
            ({"name": "demo"}, '"output": "Demo"', expected_functions_success),
        ):
            result = runner.invoke(
                cli,
                args
                + [
                    "-m",
                    "echo",
                    "--no-stream",
                    json.dumps({"tool_calls": [tool_call]}),
                ],
                catch_exceptions=False,
            )
            assert result.exit_code == 0
            if should_be_present:
                assert text in result.output
            else:
                assert text not in result.output
    finally:
        after()
        pm.unregister(name="greetings-plugin")


def test_templates_edit_invalid_yaml(templates_path, monkeypatch):
    # An edit that leaves invalid YAML is reported as an error, not a traceback
    def edit(filename):
        pathlib.Path(filename).write_text("prompt: [unclosed", "utf-8")

    monkeypatch.setattr("click.edit", edit)
    runner = CliRunner()
    result = runner.invoke(cli, ["templates", "edit", "broken"])
    assert result.exit_code == 1
    assert result.output.startswith("Error: Invalid YAML: ")
