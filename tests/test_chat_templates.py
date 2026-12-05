import sys

import pytest
from click.testing import CliRunner

import llm.cli
from llm.logs import LogStore, merged_log_rows


def test_chat_fragment_param_across_turns(templates_path, tmp_path, mock_model):
    (templates_path / "check.yaml").write_text(
        "prompt: '$task [$code] $input'", "utf-8"
    )
    path = tmp_path / "code.txt"
    path.write_text("example", "utf-8")

    result = CliRunner().invoke(
        llm.cli.cli,
        [
            "chat",
            "-t",
            "check",
            "-m",
            "mock",
            "-p",
            "task",
            "Review",
            "--fragment-param",
            "code",
            str(path),
        ],
        input="first\nsecond\nquit\n",
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    assert [prompt.prompt for prompt, _, _, _ in mock_model.history] == [
        "Review [example] first",
        "Review [example] second",
    ]


@pytest.mark.xfail(sys.platform == "win32", reason="Expected to fail on Windows")
def test_chat_template_system_only_no_duplicate_prompt(
    mock_model, logs_db, templates_path
):
    # Template that only sets a system prompt, no user prompt
    (templates_path / "wild-french.yaml").write_text(
        "system: Speak in French\n", "utf-8"
    )

    runner = CliRunner()
    mock_model.enqueue(["Bonjour !"])
    result = runner.invoke(
        llm.cli.cli,
        ["chat", "-m", "mock", "-t", "wild-french"],
        input="hi\nquit\n",
        catch_exceptions=False,
    )
    assert result.exit_code == 0

    # Ensure the logged prompt is not duplicated (no "hi\nhi")
    rows = merged_log_rows(LogStore(logs_db))
    assert len(rows) == 1
    assert rows[0]["prompt"] == "hi"
    assert rows[0]["system"] == "Speak in French"


@pytest.mark.xfail(sys.platform == "win32", reason="Expected to fail on Windows")
def test_chat_system_fragments_only_first_turn(tmpdir, mock_model, logs_db):
    # Create a system fragment file
    sys_frag_path = str(tmpdir / "sys.txt")
    with open(sys_frag_path, "w", encoding="utf-8") as fp:
        fp.write("System fragment content")

    runner = CliRunner()
    # Two responses queued for two turns
    mock_model.enqueue(["first"])
    mock_model.enqueue(["second"])
    result = runner.invoke(
        llm.cli.cli,
        ["chat", "-m", "mock", "--system-fragment", sys_frag_path],
        input="Hi\nHi two\nquit\n",
        catch_exceptions=False,
    )
    assert result.exit_code == 0

    # Verify only the first turn has the system fragment
    turns = list(logs_db["turns"].rows_where(order_by="id"))
    assert len(turns) == 2
    first_id = turns[0]["id"]
    second_id = turns[1]["id"]

    sys_frags = list(logs_db["turn_fragments"].rows_where("kind = 'system'"))
    # Exactly one system fragment row, attached to the first turn only
    assert len(sys_frags) == 1
    assert sys_frags[0]["turn_id"] == first_id
    assert sys_frags[0]["turn_id"] != second_id


@pytest.mark.xfail(sys.platform == "win32", reason="Expected to fail on Windows")
def test_chat_template_loads_tools_into_logs(logs_db, templates_path):
    # Template that specifies tools; ensure chat picks them up
    (templates_path / "mytools.yaml").write_text(
        "model: echo\n" "tools:\n" "- llm_version\n" "- llm_time\n",
        "utf-8",
    )

    runner = CliRunner()
    result = runner.invoke(
        llm.cli.cli,
        ["chat", "-t", "mytools"],
        input="hi\nquit\n",
        catch_exceptions=False,
    )
    assert result.exit_code == 0

    # Verify a single turn was logged for the conversation
    log_rows = merged_log_rows(LogStore(logs_db))
    assert len(log_rows) == 1
    assert log_rows[0]["prompt"] == "hi"
    turn_id = log_rows[0]["id"]

    # Tools from the template should be recorded against that turn
    rows = list(
        logs_db.query(
            """
            select tools.name from tools
            join turn_tools tt on tt.tool_id = tools.id
            where tt.turn_id = ?
            order by tools.name
            """,
            [turn_id],
        )
    )
    assert [r["name"] for r in rows] == ["llm_time", "llm_version"]
