import sys

import pytest
from click.testing import CliRunner

import llm.cli
from llm.logs import LogStore, merged_log_rows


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
@pytest.mark.parametrize("option", ("--system", "--system-fragment"))
def test_chat_template_system_does_not_override_option_on_later_turns(
    option, tmp_path, mock_model, logs_db, templates_path
):
    (templates_path / "french.yaml").write_text("system: Speak in French\n", "utf-8")
    value = "Speak in German"
    if option == "--system-fragment":
        path = tmp_path / "german.txt"
        path.write_text(value, "utf-8")
        value = str(path)
    mock_model.enqueue(["first"])
    mock_model.enqueue(["second"])
    result = CliRunner().invoke(
        llm.cli.cli,
        ["chat", "-m", "mock", "-t", "french", option, value],
        input="one\ntwo\nquit\n",
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    first, second = [prompt.messages[0] for prompt, *_ in mock_model.history]
    assert "Speak in German" in first.parts[0].text
    assert second == first


@pytest.mark.parametrize("command", ("prompt", "chat"))
def test_continue_with_new_system_prompt(command, mock_model, logs_db):
    mock_model.enqueue(["first"])
    mock_model.enqueue(["second"])
    runner = CliRunner()
    result = runner.invoke(
        llm.cli.cli,
        ["prompt", "one", "-m", "mock", "-s", "Speak in French"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    args = [command, "-c", "-s", "Speak in German"]
    result = runner.invoke(
        llm.cli.cli,
        args + (["two"] if command == "prompt" else []),
        input="two\nquit\n" if command == "chat" else None,
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert mock_model.history[-1][0].messages == [
        llm.system("Speak in German"),
        llm.user("one"),
        llm.assistant("first"),
        llm.user("two"),
    ]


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
