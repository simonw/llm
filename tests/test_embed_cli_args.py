import runpy
import sys

import pytest


@pytest.mark.parametrize(
    "command,files_option",
    [
        (["embed-multi"], ["--files", "input files"]),
        (["embed-multi"], ["--files=input files"]),
        (["--", "embed-multi"], ["--files", "input files"]),
    ],
)
def test_embed_multi_globs_from_command_line(
    command, files_option, tmp_path, monkeypatch, db_factory
):
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "input files"
    directory.mkdir()
    for name in ("a.txt", "b.txt", "c.txt"):
        (tmp_path / name).write_text("wrong directory")
    for name in ("first.txt", "second.txt", "third.md"):
        (directory / name).write_text(name)

    db_path = tmp_path / "embeddings.db"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm",
            *command,
            "docs",
            *files_option,
            "*.txt",
            "--files",
            "input files",
            "*.md",
            "-m",
            "embed-demo",
            "-d",
            str(db_path),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        runpy.run_module("llm", run_name="__main__")
    assert exc.value.code == 0
    assert {row["id"] for row in db_factory(str(db_path))["embeddings"].rows} == {
        "first.txt",
        "second.txt",
        "third.md",
    }


@pytest.mark.skipif(sys.platform != "win32", reason="Windows shell expansion")
@pytest.mark.parametrize(
    "arguments",
    [["--prefix", "--files", "docs"], ["--", "--files=collection"]],
)
def test_embed_multi_expands_input_path_after_literal_files(
    arguments, tmp_path, monkeypatch, db_factory
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "items.json").write_text('[{"id": "1", "text": "hello"}]')
    db_path = tmp_path / "embeddings.db"
    args = ["llm", "embed-multi", "-m", "embed-demo", "-d", str(db_path)]
    monkeypatch.setattr(sys, "argv", [*args, *arguments, "items*.json"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_module("llm", run_name="__main__")
    assert exc.value.code == 0
    assert db_factory(str(db_path))["embeddings"].count == 1
