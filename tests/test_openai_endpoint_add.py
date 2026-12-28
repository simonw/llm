import json

import pytest
import yaml
from click.testing import CliRunner

import llm
from llm.cli import cli
from llm.default_plugins import openai_models


def _invoke(*args):
    return CliRunner().invoke(
        cli, ["openai", "endpoint", *args], catch_exceptions=False
    )


def _read_yaml(user_path):
    return yaml.safe_load((user_path / "extra-openai-models.yaml").read_text("utf-8"))


def test_endpoint_add_minimal(user_path):
    result = _invoke("add", "http://localhost:8080", "-m", "orca-mini-3b")
    assert result.exit_code == 0, result.output
    path = user_path / "extra-openai-models.yaml"
    assert result.output == (
        f"Saved orca-mini-3b to {path}\n"
        "Run a prompt with: llm -m orca-mini-3b 'Hello'\n"
    )
    assert path.read_text("utf-8") == (
        "- model_id: orca-mini-3b\n"
        "  model_name: orca-mini-3b\n"
        "  api_base: http://localhost:8080\n"
    )
    # The model should now be available
    model = llm.get_model("orca-mini-3b")
    assert model.model_name == "orca-mini-3b"
    assert model.api_base == "http://localhost:8080"
    assert model.needs_key is None
    assert not model.supports_tools


@pytest.mark.parametrize("default_encoding", ["cp1252", "gbk"])
@pytest.mark.parametrize("alias", ["\u4e2d", "\u6d4b\u8bd5", "caf\u00e9"])
def test_endpoint_unicode_alias_non_utf8_locale(
    user_path, monkeypatch, default_encoding, alias
):
    # Simulate a non-UTF-8 default without changing the process-wide locale.
    def open_with_locale(path, mode="r", encoding=None):
        return open(path, mode, encoding=encoding or default_encoding)

    monkeypatch.setattr(openai_models, "open", open_with_locale, raising=False)

    result = _invoke(
        "add", "http://localhost:8080", "-m", "local-model", "--alias", alias
    )
    assert result.exit_code == 0, result.output

    result = _invoke("list", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == [
        {
            "model_id": "local-model",
            "model_name": "local-model",
            "aliases": [alias],
            "api_base": "http://localhost:8080",
        }
    ]
    assert llm.get_model(alias).model_id == "local-model"


def test_endpoint_add_all_options(user_path):
    (user_path / "keys.json").write_text(json.dumps({"openrouter": "sk-x"}), "utf-8")
    result = _invoke(
        "add",
        "https://openrouter.ai/api/v1",
        "-m",
        "anthropic/claude-sonnet-4.5",
        "--id",
        "claude-sonnet",
        "--alias",
        "claude",
        "--alias",
        "sonnet",
        "--key",
        "openrouter",
        "-H",
        "X-Title",
        "LLM",
        "--header",
        "HTTP-Referer",
        "https://llm.datasette.io/",
        "--responses",
        "--supports-tools",
        "--supports-schema",
        "--vision",
        "--audio",
        "--reasoning",
        "--service-tier",
        "--no-stream",
        "--api-type",
        "azure",
        "--api-version",
        "2024-02-01",
        "--api-engine",
        "engine",
    )
    assert result.exit_code == 0, result.output
    assert _read_yaml(user_path) == [
        {
            "model_id": "claude-sonnet",
            "model_name": "anthropic/claude-sonnet-4.5",
            "aliases": ["claude", "sonnet"],
            "api_base": "https://openrouter.ai/api/v1",
            "api_key_name": "openrouter",
            "headers": {"X-Title": "LLM", "HTTP-Referer": "https://llm.datasette.io/"},
            "api_type": "azure",
            "api_version": "2024-02-01",
            "api_engine": "engine",
            "responses": True,
            "supports_tools": True,
            "supports_schema": True,
            "vision": True,
            "audio": True,
            "reasoning": True,
            "service_tier": True,
            "can_stream": False,
        }
    ]
    from llm.default_plugins.openai_models import Responses

    model = llm.get_model("claude")
    assert isinstance(model, Responses)
    assert model.model_id == "claude-sonnet"
    assert model.needs_key == "openrouter"
    assert model.headers == {
        "X-Title": "LLM",
        "HTTP-Referer": "https://llm.datasette.io/",
    }
    assert model.supports_tools
    assert not model.can_stream


def test_endpoint_add_default_openai_url_omits_api_base(user_path):
    result = _invoke(
        "add", "https://api.openai.com/v1/", "-m", "gpt-5-new", "--alias", "new"
    )
    assert result.exit_code == 0, result.output
    assert _read_yaml(user_path) == [
        {"model_id": "gpt-5-new", "model_name": "gpt-5-new", "aliases": ["new"]}
    ]
    model = llm.get_model("new")
    assert model.api_base is None
    assert model.needs_key == "openai"


def test_endpoint_add_appends_preserving_existing_content(user_path):
    path = user_path / "extra-openai-models.yaml"
    path.write_text(
        "# My hand-written models\n"
        "- model_id: first\n"
        "  model_name: first-model  # trailing comment\n"
        "  api_base: http://localhost:1234",
        "utf-8",
    )
    result = _invoke("add", "http://localhost:8080", "-m", "second")
    assert result.exit_code == 0, result.output
    assert path.read_text("utf-8") == (
        "# My hand-written models\n"
        "- model_id: first\n"
        "  model_name: first-model  # trailing comment\n"
        "  api_base: http://localhost:1234\n"
        "- model_id: second\n"
        "  model_name: second\n"
        "  api_base: http://localhost:8080\n"
    )
    assert [record["model_id"] for record in _read_yaml(user_path)] == [
        "first",
        "second",
    ]


@pytest.mark.parametrize(
    "existing", ["# My models\n", "# My models", "---\n# My models\n"]
)
def test_endpoint_add_to_comment_only_file(user_path, existing):
    path = user_path / "extra-openai-models.yaml"
    path.write_text(existing, "utf-8")

    result = _invoke("add", "http://localhost:8080", "-m", "first")
    assert result.exit_code == 0, result.output
    assert path.read_text("utf-8").startswith(existing)
    result = _invoke("list", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == [
        {
            "model_id": "first",
            "model_name": "first",
            "api_base": "http://localhost:8080",
        }
    ]


@pytest.mark.parametrize(
    "existing",
    [
        "# My models\n[] # End of models\n",
        "# My models\n[{model_id: first, model_name: first-model}] # End of models\n",
        (
            "# My models\n[{model_id: first, model_name: first-model}, # Keep this\n]"
            " # End of models\n"
        ),
        (
            "# My models\n[&first {model_id: first, model_name: first-model}, *first,]"
            " # End of models\n"
        ),
    ],
)
def test_endpoint_add_to_flow_sequence_preserves_content(user_path, existing):
    path = user_path / "extra-openai-models.yaml"
    path.write_text(existing, "utf-8")
    records = _read_yaml(user_path)

    result = _invoke("add", "http://localhost:8080", "-m", "second")
    assert result.exit_code == 0, result.output
    result = _invoke("list", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == [
        *records,
        {
            "model_id": "second",
            "model_name": "second",
            "api_base": "http://localhost:8080",
        },
    ]
    text = path.read_text("utf-8")
    assert text.startswith("# My models\n[")
    assert text.endswith("] # End of models\n")
    if records:
        assert "{model_id: first, model_name: first-model}" in text
    if "# Keep this" in existing:
        assert "# Keep this\n" in text
    if "*first" in existing:
        assert "&first" in text and "*first" in text
    assert llm.get_model("second").api_base == "http://localhost:8080"


def test_endpoint_add_duplicate_requires_replace(user_path):
    assert _invoke("add", "http://localhost:8080", "-m", "orca").exit_code == 0
    assert _invoke("add", "http://localhost:8080", "-m", "other").exit_code == 0
    result = _invoke("add", "http://localhost:9999", "-m", "orca")
    assert result.exit_code == 1
    assert "A model with ID 'orca' already exists" in result.output
    assert "--replace" in result.output
    # Unchanged
    assert _read_yaml(user_path)[0]["api_base"] == "http://localhost:8080"

    result = _invoke(
        "add", "http://localhost:9999", "-m", "orca-v2", "--id", "orca", "--replace"
    )
    assert result.exit_code == 0, result.output
    assert result.output.startswith("Replaced orca in ")
    # Replaced in place, other record untouched
    assert _read_yaml(user_path) == [
        {
            "model_id": "orca",
            "model_name": "orca-v2",
            "api_base": "http://localhost:9999",
        },
        {
            "model_id": "other",
            "model_name": "other",
            "api_base": "http://localhost:8080",
        },
    ]


def test_endpoint_add_key_must_be_stored(user_path):
    result = _invoke("add", "http://localhost:8080", "-m", "orca", "--key", "nope")
    assert result.exit_code == 1
    assert "No stored key named 'nope' - run 'llm keys set nope' first" in result.output
    assert not (user_path / "extra-openai-models.yaml").exists()


def test_endpoint_add_responses_and_completion_conflict(user_path):
    result = _invoke(
        "add", "http://localhost:8080", "-m", "orca", "--responses", "--completion"
    )
    assert result.exit_code == 1
    assert "--responses and --completion cannot be used together" in result.output


def test_endpoint_add_rejects_non_list_file(user_path):
    path = user_path / "extra-openai-models.yaml"
    path.write_text("model_id: not-a-list\n", "utf-8")
    result = _invoke("add", "http://localhost:8080", "-m", "orca")
    assert result.exit_code == 1
    assert "should contain a YAML list of models" in result.output
    assert path.read_text("utf-8") == "model_id: not-a-list\n"


def test_endpoint_list_json_preserves_yaml_timestamps(user_path):
    path = user_path / "extra-openai-models.yaml"
    path.write_text(
        "- model_id: azure-model\n"
        "  model_name: azure-deployment\n"
        "  api_version: 2024-02-01\n"
        "  updated_at: 2024-02-01T12:30:00+02:00\n",
        encoding="utf-8",
    )
    result = _invoke("list", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == [
        {
            "model_id": "azure-model",
            "model_name": "azure-deployment",
            "api_version": "2024-02-01",
            "updated_at": "2024-02-01T12:30:00+02:00",
        }
    ]


def test_endpoint_list(user_path):
    assert _invoke("list").output == ""
    assert _invoke("list", "--json").output == "[]\n"
    _invoke(
        "add",
        "http://localhost:8080",
        "-m",
        "orca-mini",
        "--id",
        "orca",
        "--alias",
        "o",
    )
    _invoke("add", "https://api.openai.com/v1", "-m", "gpt-5-new")
    result = _invoke("list")
    assert result.output == (
        "orca: orca-mini at http://localhost:8080 (aliases: o)\n"
        "gpt-5-new: gpt-5-new\n"
    )
    result = _invoke("list", "--json")
    assert json.loads(result.output) == [
        {
            "model_id": "orca",
            "model_name": "orca-mini",
            "aliases": ["o"],
            "api_base": "http://localhost:8080",
        },
        {"model_id": "gpt-5-new", "model_name": "gpt-5-new"},
    ]


def test_endpoint_remove(user_path):
    _invoke("add", "http://localhost:8080", "-m", "orca")
    _invoke("add", "http://localhost:8080", "-m", "other")
    result = _invoke("remove", "missing")
    assert result.exit_code == 1
    assert "No model with ID 'missing'" in result.output

    result = _invoke("remove", "orca")
    assert result.exit_code == 0, result.output
    assert result.output.startswith("Removed orca from ")
    assert _read_yaml(user_path) == [
        {
            "model_id": "other",
            "model_name": "other",
            "api_base": "http://localhost:8080",
        }
    ]
    with pytest.raises(llm.UnknownModelError):
        llm.get_model("orca")


def test_endpoint_add_after_removing_last_model(user_path):
    assert _invoke("add", "http://localhost:8080", "-m", "first").exit_code == 0
    assert _invoke("remove", "first").exit_code == 0
    assert _invoke("add", "http://localhost:8080", "-m", "second").exit_code == 0

    result = _invoke("list", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == [
        {
            "model_id": "second",
            "model_name": "second",
            "api_base": "http://localhost:8080",
        }
    ]
    assert llm.get_model("second").api_base == "http://localhost:8080"


def test_endpoint_add_after_removing_last_model_uses_block_style(user_path):
    # Removing the last model leaves "[]", which the next add replaces
    # rather than extending, so the file stays in block style
    path = user_path / "extra-openai-models.yaml"
    assert _invoke("add", "http://localhost:8080", "-m", "first").exit_code == 0
    assert _invoke("remove", "first").exit_code == 0
    assert path.read_text("utf-8") == "[]\n"
    assert _invoke("add", "http://localhost:8080", "-m", "second").exit_code == 0
    assert path.read_text("utf-8") == (
        "- model_id: second\n"
        "  model_name: second\n"
        "  api_base: http://localhost:8080\n"
    )


def test_endpoint_path(user_path):
    result = _invoke("path")
    assert result.output == f"{user_path / 'extra-openai-models.yaml'}\n"


def test_endpoint_group_help_lists_subcommands(user_path):
    result = _invoke("--help")
    assert result.exit_code == 0
    for name in ("prompt*", "add", "list", "remove", "path"):
        assert name in result.output
    # Explicit "prompt" subcommand works too
    result = _invoke("prompt", "--help")
    assert result.exit_code == 0
    assert "Usage: cli openai endpoint prompt [OPTIONS] URL [PROMPT]" in result.output


@pytest.mark.parametrize("indent", [0, 2, 4])
@pytest.mark.parametrize(
    "ending",
    ["", "\n# Keep this comment\n", "\n... # End of models\n# After document\n"],
)
def test_endpoint_add_preserves_block_layout(user_path, indent, ending):
    path = user_path / "extra-openai-models.yaml"
    prefix = (
        "# My models\n---\n"
        + " " * indent
        + "- model_id: first\n"
        + " " * indent
        + "  model_name: 'first-model' # Keep these quotes\n"
        + " " * indent
        + "  api_base: http://localhost:1234"
        + ending
    )
    path.write_text(prefix, "utf-8")
    records = _read_yaml(user_path)
    for model in ("second", "third"):
        result = _invoke("add", "http://localhost:8080", "-m", model)
        assert result.exit_code == 0, result.output
        records.append(
            {
                "model_id": model,
                "model_name": model,
                "api_base": "http://localhost:8080",
            }
        )
        result = _invoke("list", "--json")
        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == records
        assert llm.get_model(model).api_base == "http://localhost:8080"
    text = path.read_text("utf-8")
    original_prefix = prefix.split("...")[0]
    assert text.startswith(original_prefix)
    assert " " * indent + "- model_id: second\n" in text
    if "..." in ending:
        assert text.endswith("... # End of models\n# After document\n")
    assert llm.get_model("first").model_name == "first-model"


@pytest.mark.parametrize("properties", ["&models", "!!seq", "!!seq &models"])
def test_endpoint_add_preserves_indented_sequence_properties(user_path, properties):
    path = user_path / "extra-openai-models.yaml"
    existing = properties + "\n  - model_id: first\n    model_name: first-model\n"
    path.write_text(existing, "utf-8")
    result = _invoke("add", "http://localhost:8080", "-m", "second")
    assert result.exit_code == 0, result.output
    assert [record["model_id"] for record in _read_yaml(user_path)] == [
        "first",
        "second",
    ]
    assert path.read_text("utf-8").startswith(existing)
    assert llm.get_model("second").api_base == "http://localhost:8080"


def test_endpoint_add_to_empty_document_with_end_marker(user_path):
    path = user_path / "extra-openai-models.yaml"
    path.write_text("---\n# My models\n... # End\n", "utf-8")
    result = _invoke("add", "http://localhost:8080", "-m", "first")
    assert result.exit_code == 0, result.output
    assert [record["model_id"] for record in _read_yaml(user_path)] == ["first"]
    text = path.read_text("utf-8")
    assert text.startswith("---\n# My models\n")
    assert text.endswith("... # End\n")


@pytest.mark.parametrize(
    "new_id,new_alias,conflict",
    [
        ("short", "fresh", "short"),
        ("other", "original", "original"),
        ("other", "short", "short"),
    ],
)
def test_endpoint_add_name_collision(user_path, new_id, new_alias, conflict):
    assert (
        _invoke(
            "add", "http://localhost:8000", "-m", "original", "--alias", "short"
        ).exit_code
        == 0
    )
    path = user_path / "extra-openai-models.yaml"
    before = path.read_binary()
    result = _invoke(
        "add",
        "http://localhost:9000",
        "-m",
        "other",
        "--id",
        new_id,
        "--alias",
        new_alias,
    )
    assert result.exit_code == 1, result.output
    assert f"'{conflict}' is already used by model 'original'" in result.output
    assert path.read_binary() == before
    assert llm.get_model(conflict).api_base == "http://localhost:8000"


def test_endpoint_replace_can_keep_own_alias_but_not_take_another(user_path):
    for model in ("one", "two"):
        assert (
            _invoke(
                "add", "http://localhost:8000", "-m", model, "--alias", f"{model}-alias"
            ).exit_code
            == 0
        )
    args = ("add", "http://localhost:9000", "-m", "one", "--replace", "--alias")
    assert _invoke(*args, "one-alias").exit_code == 0
    assert llm.get_model("one-alias").api_base == "http://localhost:9000"
    result = _invoke(*args, "two-alias")
    assert result.exit_code == 1, result.output
    assert "'two-alias' is already used by model 'two'" in result.output
    assert llm.get_model("one-alias").api_base == "http://localhost:9000"
