import json
import pathlib
import sys
from unittest.mock import ANY

import pytest
from click.testing import CliRunner

from llm import Attachment, Collection, EmbeddingModel, encode, hookimpl
from llm.cli import cli
from llm.plugins import pm

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\xa6\x00\x00\x01\x1a"
    b"\x02\x03\x00\x00\x00\xe6\x99\xc4^\x00\x00\x00\tPLTE\xff\xff\xff"
    b"\x00\xff\x00\xfe\x01\x00\x12t\x01J\x00\x00\x00GIDATx\xda\xed\xd81\x11"
    b"\x000\x08\xc0\xc0.]\xea\xaf&Q\x89\x04V\xe0>\xf3+\xc8\x91Z\xf4\xa2\x08EQ\x14E"
    b"Q\x14EQ\x14EQ\xd4B\x91$I3\xbb\xbf\x08EQ\x14EQ\x14EQ\x14E\xd1\xa5"
    b"\xd4\x17\x91\xc6\x95\x05\x15\x0f\x9f\xc5\t\x9f\xa4\x00\x00\x00\x00IEND\xaeB`"
    b"\x82"
)


def capture_typed_attachments(monkeypatch, embed_demo):
    captured = []
    embed_demo.attachment_types = frozenset({"image/png", "audio/wav"})

    def embed_batch(items):
        for item in items:
            captured.append(item)
            yield [1.0] + [0.0] * 15

    monkeypatch.setattr(embed_demo, "embed_batch", embed_batch)
    return captured


@pytest.mark.parametrize(
    "format_,expected",
    (
        ("json", "[5, 5, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]\n"),
        (
            "base64",
            (
                "AACgQAAAoEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
                "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA==\n"
            ),
        ),
        (
            "hex",
            (
                "0000a0400000a04000000000000000000000000000000000000000000"
                "000000000000000000000000000000000000000000000000000000000"
                "00000000000000\n"
            ),
        ),
        (
            "blob",
            # Exact little-endian float32 bytes
            b"\x00\x00\xa0\x40\x00\x00\xa0\x40" + b"\x00" * 56,
        ),
    ),
)
@pytest.mark.parametrize("scenario", ("argument", "file", "stdin"))
def test_embed_output_format(tmpdir, format_, expected, scenario):
    runner = CliRunner()
    args = ["embed", "--format", format_, "-m", "embed-demo"]
    input = None
    if scenario == "argument":
        args.extend(["-c", "hello world"])
    elif scenario == "file":
        path = tmpdir / "input.txt"
        path.write_text("hello world", "utf-8")
        args.extend(["-i", str(path)])
    elif scenario == "stdin":
        input = "hello world"
        args.extend(["-i", "-"])
    result = runner.invoke(cli, args, input=input)
    assert result.exit_code == 0
    if format_ == "blob":
        assert result.stdout_bytes == expected
        assert result.stdout_bytes == encode([5, 5] + [0] * 14)
        assert len(result.stdout_bytes) == 16 * 4
    else:
        assert result.output == expected


@pytest.mark.parametrize(
    "args,expected_error",
    ((["-c", "Content", "stories"], "Must provide both collection and id"),),
)
def test_embed_errors(args, expected_error):
    runner = CliRunner()
    result = runner.invoke(cli, ["embed"] + args)
    assert result.exit_code == 1
    assert expected_error in result.output


@pytest.mark.parametrize(
    "metadata,metadata_error",
    (
        (None, None),
        ('{"foo": "bar"}', None),
        ('{"foo": [1, 2, 3]}', None),
        ("[1, 2, 3]", "metadata must be a JSON object"),  # Must be a dictionary
        ('{"foo": "incomplete}', "metadata must be valid JSON"),
    ),
)
def test_embed_store(db_factory, user_path, metadata, metadata_error):
    embeddings_db = user_path / "embeddings.db"
    assert not embeddings_db.exists()
    runner = CliRunner()
    result = runner.invoke(cli, ["embed", "-c", "hello", "-m", "embed-demo"])
    assert result.exit_code == 0
    # Should not have created the table
    assert not embeddings_db.exists()
    # Now run it to store
    args = ["embed", "-c", "hello", "-m", "embed-demo", "items", "1"]
    if metadata is not None:
        args.extend(("--metadata", metadata))
    result = runner.invoke(cli, args)
    if metadata_error:
        # Should have returned an error message about invalid metadata
        assert result.exit_code == 2
        assert metadata_error in result.output
        return
    # No error, should have succeeded and stored the data
    assert result.exit_code == 0
    assert embeddings_db.exists()
    # Check the contents
    db = db_factory(str(embeddings_db))
    rows = list(db["collections"].rows)
    assert rows == [{"id": 1, "name": "items", "model": "embed-demo"}]
    expected_metadata = None
    if metadata and not metadata_error:
        expected_metadata = metadata
    rows = list(db["embeddings"].rows)
    assert rows == [
        {
            "collection_id": 1,
            "id": "1",
            "embedding": (
                b"\x00\x00\xa0@\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
                b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
                b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
                b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
                b"\x00\x00\x00\x00\x00\x00\x00"
            ),
            "content": None,
            "content_blob": None,
            "content_type": None,
            "content_hash": Collection.content_hash("hello"),
            "metadata": expected_metadata,
            "updated": ANY,
        }
    ]
    # Should show up in 'llm collections list'
    for is_json in (False, True):
        args = ["collections"]
        if is_json:
            args.extend(["list", "--json"])
        result2 = runner.invoke(cli, args)
        assert result2.exit_code == 0
        if is_json:
            assert json.loads(result2.output) == [
                {"name": "items", "model": "embed-demo", "num_embeddings": 1}
            ]
        else:
            assert result2.output == "items: embed-demo\n  1 embedding\n"

    # And test deleting it too
    result = runner.invoke(cli, ["collections", "delete", "items"])
    assert result.exit_code == 0
    assert db["collections"].count == 0
    assert db["embeddings"].count == 0


def test_embed_store_binary(db_factory, user_path):
    runner = CliRunner()
    args = ["embed", "-m", "embed-demo", "items", "2", "--binary", "--store"]
    result = runner.invoke(cli, args, input=b"\x00\x01\x02")
    assert result.exit_code == 0
    db = db_factory(str(user_path / "embeddings.db"))
    rows = list(db["embeddings"].rows)
    assert rows == [
        {
            "collection_id": 1,
            "id": "2",
            "embedding": (
                b"\x00\x00@@\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
                b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
                b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
                b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
            ),
            "content": None,
            "content_blob": b"\x00\x01\x02",
            "content_type": None,
            "content_hash": b'\xb9_g\xf6\x1e\xbb\x03a\x96"\xd7\x98\xf4_\xc2\xd3',
            "metadata": None,
            "updated": ANY,
        }
    ]


@pytest.mark.parametrize("typed_option", ("detected", "explicit"))
def test_embed_typed_attachment_cli(monkeypatch, embed_demo, tmp_path, typed_option):
    captured = capture_typed_attachments(monkeypatch, embed_demo)
    image_path = tmp_path / "image.png"
    image_path.write_bytes(TINY_PNG)
    args = ["embed", "-m", "embed-demo"]
    if typed_option == "detected":
        args.extend(("-a", str(image_path)))
    else:
        args.extend(("--at", str(image_path), "image/png"))

    result = CliRunner().invoke(cli, args, catch_exceptions=False)

    assert result.exit_code == 0
    assert json.loads(result.output) == [1.0] + [0.0] * 15
    assert captured == [Attachment(type="image/png", path=str(image_path.resolve()))]


@pytest.mark.parametrize(
    "extra_args",
    (
        ("-c", "hello"),
        ("--binary",),
    ),
)
def test_embed_typed_attachment_conflicts(tmp_path, extra_args):
    image_path = tmp_path / "image.png"
    image_path.write_bytes(TINY_PNG)

    result = CliRunner().invoke(
        cli,
        ["embed", "-m", "embed-demo", "-a", str(image_path), *extra_args],
    )

    assert result.exit_code == 2
    assert (
        "Attachments cannot be combined with --content, --input or --binary"
        in result.output
    )


def test_embed_rejects_multiple_typed_attachments(tmp_path):
    paths = [tmp_path / "one.png", tmp_path / "two.png"]
    for path in paths:
        path.write_bytes(TINY_PNG)

    result = CliRunner().invoke(
        cli,
        [
            "embed",
            "-m",
            "embed-demo",
            "-a",
            str(paths[0]),
            "-a",
            str(paths[1]),
        ],
    )

    assert result.exit_code == 2
    assert "Only one attachment can be embedded at a time" in result.output


def test_embed_key_option(embed_key_demo):
    # --key should be passed through to the embedding model
    assert embed_key_demo.key is None
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "embed",
            "-c",
            "hello world",
            "-m",
            "embed-key-demo",
            "--key",
            "sekrit",
        ],
    )
    assert result.exit_code == 0
    assert embed_key_demo.keys == ["sekrit"]
    assert embed_key_demo.key is None


def test_embed_multi_key_option(db_factory, embed_key_demo, tmpdir):
    # --key should be passed through to the embedding model for embed-multi too
    assert embed_key_demo.key is None
    db_path = str(tmpdir / "embeddings.db")
    db = db_factory(db_path)
    db["content"].insert_all(
        [
            {"id": 1, "name": "cli", "description": "Command line interface"},
        ],
        pk="id",
    )
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "embed-multi",
            "stuff",
            "-d",
            db_path,
            "--sql",
            "select * from content",
            "-m",
            "embed-key-demo",
            "--key",
            "sekrit",
        ],
    )
    assert result.exit_code == 0
    assert embed_key_demo.keys == ["sekrit"]
    assert embed_key_demo.key is None


def test_collection_delete_errors(db_factory, user_path):
    db = db_factory(str(user_path / "embeddings.db"))
    collection = Collection("items", db, model_id="embed-demo")
    collection.embed("1", "hello")
    assert db["collections"].count == 1
    assert db["embeddings"].count == 1
    runner = CliRunner()
    result = runner.invoke(
        cli, ["collections", "delete", "does-not-exist"], catch_exceptions=False
    )
    assert result.exit_code == 1
    assert "Collection does not exist" in result.output
    assert db["collections"].count == 1


@pytest.mark.parametrize(
    "args,expected_error",
    (
        ([], "Missing argument 'COLLECTION'"),
        (["badcollection", "-c", "content"], "Collection does not exist"),
        (["demo", "bad-id"], "ID not found in collection"),
    ),
)
def test_similar_errors(args, expected_error, user_path_with_embeddings):
    runner = CliRunner()
    result = runner.invoke(cli, ["similar"] + args, catch_exceptions=False)
    assert result.exit_code != 0
    assert expected_error in result.output


def test_similar_by_id_cli(user_path_with_embeddings):
    runner = CliRunner()
    result = runner.invoke(cli, ["similar", "demo", "1"], catch_exceptions=False)
    assert result.exit_code == 0
    assert json.loads(result.output) == {
        "id": "2",
        "score": pytest.approx(0.9863939238321437),
        "content": "goodbye world",
        "metadata": None,
    }


@pytest.mark.parametrize("option", ("-p", "--plain"))
def test_similar_by_id_cli_output_plain(user_path_with_embeddings, option):
    runner = CliRunner()
    result = runner.invoke(
        cli, ["similar", "demo", "1", option], catch_exceptions=False
    )
    assert result.exit_code == 0
    # Replace score with a placeholder
    output = result.output.split("(")[0] + "(score)" + result.output.split(")")[1]
    assert output == "2 (score)\n\n  goodbye world\n\n"


@pytest.mark.parametrize("scenario", ("argument", "file", "stdin"))
def test_similar_by_content_cli(tmpdir, user_path_with_embeddings, scenario):
    runner = CliRunner()
    args = ["similar", "demo"]
    input = None
    if scenario == "argument":
        args.extend(["-c", "hello world"])
    elif scenario == "file":
        path = tmpdir / "content.txt"
        path.write_text("hello world", "utf-8")
        args.extend(["-i", str(path)])
    elif scenario == "stdin":
        input = "hello world"
        args.extend(["-i", "-"])
    result = runner.invoke(cli, args, input=input, catch_exceptions=False)
    assert result.exit_code == 0
    lines = [line for line in result.output.splitlines() if line.strip()]
    assert len(lines) == 2
    assert json.loads(lines[0]) == {
        "id": "1",
        "score": pytest.approx(0.9999999999999999),
        "content": "hello world",
        "metadata": None,
    }
    assert json.loads(lines[1]) == {
        "id": "2",
        "score": pytest.approx(0.9863939238321437),
        "content": "goodbye world",
        "metadata": None,
    }


@pytest.mark.parametrize(
    "prefix,expected_result",
    (
        (
            1,
            {
                "id": "1",
                "score": pytest.approx(0.7071067811865475),
                "content": "hello world",
                "metadata": None,
            },
        ),
        (
            2,
            {
                "id": "2",
                "score": pytest.approx(0.8137334712067349),
                "content": "goodbye world",
                "metadata": None,
            },
        ),
    ),
)
def test_similar_by_content_prefixed(
    user_path_with_embeddings, prefix, expected_result
):
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["similar", "demo", "-c", "world", "--prefix", prefix, "-n", "1"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert json.loads(result.output) == expected_result


@pytest.mark.parametrize("typed_option", ("detected", "explicit"))
def test_similar_by_typed_attachment_cli(
    monkeypatch,
    embed_demo,
    tmp_path,
    user_path_with_embeddings,
    typed_option,
):
    captured = capture_typed_attachments(monkeypatch, embed_demo)
    image_path = tmp_path / "query.png"
    image_path.write_bytes(TINY_PNG)
    args = ["similar", "demo", "-n", "1"]
    if typed_option == "detected":
        args.extend(("-a", str(image_path)))
    else:
        args.extend(("--at", str(image_path), "image/png"))

    result = CliRunner().invoke(cli, args, catch_exceptions=False)

    assert result.exit_code == 0
    assert json.loads(result.output)["id"] in {"1", "2"}
    assert [(item.type, item.path) for item in captured] == [
        ("image/png", str(image_path.resolve()))
    ]


def test_similar_json_includes_attachment_content_type(
    db_factory, monkeypatch, embed_demo, tmp_path
):
    capture_typed_attachments(monkeypatch, embed_demo)
    db_path = tmp_path / "embeddings.db"
    image_path = tmp_path / "image.png"
    image_path.write_bytes(TINY_PNG)
    attachment = Attachment(type="image/png", path=str(image_path.resolve()))
    collection = Collection("media", db_factory(str(db_path)), model_id="embed-demo")
    collection.embed("photo", attachment)

    result = CliRunner().invoke(
        cli,
        [
            "similar",
            "media",
            "-d",
            str(db_path),
            "-n",
            "1",
            "-a",
            str(image_path),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    assert json.loads(result.output) == {
        "id": "photo",
        "score": pytest.approx(1.0),
        "content": None,
        "content_type": "image/png",
        "metadata": None,
    }


@pytest.mark.parametrize(
    "extra_args",
    (
        ("-c", "hello"),
        ("--binary",),
        ("1",),
    ),
)
def test_similar_typed_attachment_conflicts(
    tmp_path, user_path_with_embeddings, extra_args
):
    image_path = tmp_path / "query.png"
    image_path.write_bytes(TINY_PNG)

    result = CliRunner().invoke(
        cli,
        ["similar", "demo", "-a", str(image_path), *extra_args],
    )

    assert result.exit_code == 2
    assert "Attachments cannot be combined with" in result.output


def test_similar_rejects_multiple_typed_attachments(
    tmp_path, user_path_with_embeddings
):
    paths = [tmp_path / "one.png", tmp_path / "two.png"]
    for path in paths:
        path.write_bytes(TINY_PNG)

    result = CliRunner().invoke(
        cli,
        [
            "similar",
            "demo",
            "-a",
            str(paths[0]),
            "-a",
            str(paths[1]),
        ],
    )

    assert result.exit_code == 2
    assert "Only one attachment can be used for comparison" in result.output


@pytest.mark.parametrize("use_stdin", (False, True))
@pytest.mark.parametrize("prefix", (None, "prefix"))
@pytest.mark.parametrize("prepend", (None, "search_document: "))
@pytest.mark.parametrize(
    "filename,content",
    (
        ("phrases.csv", "id,phrase\n1,hello world\n2,goodbye world"),
        ("phrases.tsv", "id\tphrase\n1\thello world\n2\tgoodbye world"),
        (
            "phrases.jsonl",
            '{"id": 1, "phrase": "hello world"}\n{"id": 2, "phrase": "goodbye world"}',
        ),
        (
            "phrases.json",
            '[{"id": 1, "phrase": "hello world"}, {"id": 2, "phrase": "goodbye world"}]',
        ),
    ),
)
def test_embed_multi_file_input(
    db_factory, tmpdir, use_stdin, prefix, prepend, filename, content
):
    db_path = tmpdir / "embeddings.db"
    args = ["embed-multi", "phrases", "-d", str(db_path), "-m", "embed-demo"]
    input = None
    if use_stdin:
        input = content
        args.append("-")
    else:
        path = tmpdir / filename
        path.write_text(content, "utf-8")
        args.append(str(path))
    if prefix:
        args.extend(("--prefix", prefix))
    if prepend:
        args.extend(("--prepend", prepend))
    # Auto-detection can't detect JSON-nl, so make that explicit
    if filename.endswith(".jsonl"):
        args.extend(("--format", "nl"))
    runner = CliRunner()
    result = runner.invoke(cli, args, input=input, catch_exceptions=False)
    assert result.exit_code == 0
    # Check that everything was embedded correctly
    db = db_factory(str(db_path))
    assert db["embeddings"].count == 2
    ids = [row["id"] for row in db["embeddings"].rows]
    expected_ids = ["1", "2"]
    if prefix:
        expected_ids = ["prefix1", "prefix2"]
    assert ids == expected_ids


def test_embed_multi_files_binary_store(db_factory, tmpdir):
    db_path = tmpdir / "embeddings.db"
    args = ["embed-multi", "binfiles", "-d", str(db_path), "-m", "embed-demo"]
    bin_path = tmpdir / "file.bin"
    bin_path.write(b"\x00\x01\x02")
    args.extend(("--files", str(tmpdir), "*.bin", "--store", "--binary"))
    runner = CliRunner()
    result = runner.invoke(cli, args, catch_exceptions=False)
    assert result.exit_code == 0
    db = db_factory(str(db_path))
    assert db["embeddings"].count == 1
    row = next(iter(db["embeddings"].rows))
    assert row == {
        "collection_id": 1,
        "id": "file.bin",
        "embedding": (
            b"\x00\x00@@\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
            b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
            b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
            b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
        ),
        "content": None,
        "content_blob": b"\x00\x01\x02",
        "content_type": None,
        "content_hash": b'\xb9_g\xf6\x1e\xbb\x03a\x96"\xd7\x98\xf4_\xc2\xd3',
        "metadata": None,
        "updated": ANY,
    }


def test_embed_multi_typed_attachments(db_factory, monkeypatch, embed_demo, tmp_path):
    captured = capture_typed_attachments(monkeypatch, embed_demo)
    db_path = tmp_path / "embeddings.db"
    image_path = tmp_path / "photo.png"
    audio_path = tmp_path / "recording.data"
    image_path.write_bytes(TINY_PNG)
    audio_path.write_bytes(b"not a complete wav")

    result = CliRunner().invoke(
        cli,
        [
            "embed-multi",
            "media",
            "-d",
            str(db_path),
            "-m",
            "embed-demo",
            "-a",
            str(image_path),
            "--at",
            str(audio_path),
            "audio/wav",
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    assert [(item.type, item.path) for item in captured] == [
        ("image/png", str(image_path.resolve())),
        ("audio/wav", str(audio_path.resolve())),
    ]
    db = db_factory(str(db_path))
    assert [row["id"] for row in db["embeddings"].rows] == [
        "photo.png",
        "recording.data",
    ]


@pytest.mark.parametrize(
    "extra_args,expected_error",
    (
        (("--binary",), "Attachments cannot be combined with --binary"),
        (
            ("--files", ".", "*.png"),
            "Attachments cannot be combined with an input path, --sql, --files or --format",
        ),
    ),
)
def test_embed_multi_typed_attachment_conflicts(tmp_path, extra_args, expected_error):
    image_path = tmp_path / "image.png"
    image_path.write_bytes(TINY_PNG)

    result = CliRunner().invoke(
        cli,
        [
            "embed-multi",
            "media",
            "-m",
            "embed-demo",
            "-a",
            str(image_path),
            *extra_args,
        ],
    )

    assert result.exit_code == 2
    assert expected_error in result.output


@pytest.mark.parametrize("use_other_db", (True, False))
@pytest.mark.parametrize("prefix", (None, "prefix"))
@pytest.mark.parametrize("prepend", (None, "search_document: "))
def test_embed_multi_sql(db_factory, tmpdir, use_other_db, prefix, prepend):
    db_path = str(tmpdir / "embeddings.db")
    db = db_factory(db_path)
    extra_args = []
    if use_other_db:
        db_path2 = str(tmpdir / "other.db")
        db = db_factory(db_path2)
        extra_args = ["--attach", "other", db_path2]

    if prefix:
        extra_args.extend(("--prefix", prefix))
    if prepend:
        extra_args.extend(("--prepend", prepend))

    db["content"].insert_all(
        [
            {"id": 1, "name": "cli", "description": "Command line interface"},
            {"id": 2, "name": "sql", "description": "Structured query language"},
        ],
        pk="id",
    )
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "embed-multi",
            "stuff",
            "-d",
            db_path,
            "--sql",
            "select * from content",
            "-m",
            "embed-demo",
            "--store",
        ]
        + extra_args,
    )
    assert result.exit_code == 0
    embeddings_db = db_factory(db_path)
    assert embeddings_db["embeddings"].count == 2
    rows = list(embeddings_db.query("select id, content from embeddings order by id"))
    assert rows == [
        {
            "id": (prefix or "") + "1",
            "content": (prepend or "") + "cli Command line interface",
        },
        {
            "id": (prefix or "") + "2",
            "content": (prepend or "") + "sql Structured query language",
        },
    ]


def test_embed_multi_batch_size(db_factory, embed_demo, tmpdir):
    db_path = str(tmpdir / "data.db")
    runner = CliRunner()
    sql = """
    with recursive cte (id) as (
      select 1
      union all
      select id+1 from cte where id < 100
    )
    select id, 'Row ' || cast(id as text) as value from cte
    """
    assert getattr(embed_demo, "batch_count", 0) == 0
    result = runner.invoke(
        cli,
        [
            "embed-multi",
            "rows",
            "--sql",
            sql,
            "-d",
            db_path,
            "-m",
            "embed-demo",
            "--store",
            "--batch-size",
            "8",
        ],
    )
    assert result.exit_code == 0
    db = db_factory(db_path)
    assert db["embeddings"].count == 100
    assert embed_demo.batch_count == 13


@pytest.fixture
def multi_files(tmpdir):
    db_path = str(tmpdir / "files.db")
    files = tmpdir / "files"
    for filename, content in (
        ("file1.txt", b"hello world"),
        ("file2.txt", b"goodbye world"),
        ("nested/one.txt", b"one"),
        ("nested/two.txt", b"two"),
        ("nested/more/three.txt", b"three"),
        # This tests the fallback to latin-1 encoding:
        ("nested/more/ignored.ini", b"Has weird \x96 character"),
    ):
        path = pathlib.Path(files / filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return db_path, tmpdir / "files"


@pytest.mark.xfail(sys.platform == "win32", reason="Expected to fail on Windows")
@pytest.mark.parametrize("scenario", ("single", "multi"))
@pytest.mark.parametrize("prepend", (None, "search_document: "))
def test_embed_multi_files(db_factory, multi_files, scenario, prepend):
    db_path, files = multi_files
    for filename, content in (
        ("file1.txt", b"hello world"),
        ("file2.txt", b"goodbye world"),
        ("nested/one.txt", b"one"),
        ("nested/two.txt", b"two"),
        ("nested/more/three.txt", b"three"),
        # This tests the fallback to latin-1 encoding:
        ("nested/more.txt/ignored.ini", b"Has weird \x96 character"),
    ):
        path = pathlib.Path(files / filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    extra_args = []

    if prepend:
        extra_args.extend(("--prepend", prepend))
    if scenario == "single":
        extra_args.extend(["--files", str(files), "**/*.txt"])
    else:
        extra_args.extend(
            [
                "--files",
                str(files / "nested" / "more"),
                "**/*.ini",
                "--files",
                str(files / "nested"),
                "*.txt",
            ]
        )

    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "embed-multi",
            "files",
            "-d",
            db_path,
            "-m",
            "embed-demo",
            "--store",
        ]
        + extra_args,
    )
    assert result.exit_code == 0
    embeddings_db = db_factory(db_path)
    rows = list(embeddings_db.query("select id, content from embeddings order by id"))
    if scenario == "single":
        assert rows == [
            {"id": "file1.txt", "content": (prepend or "") + "hello world"},
            {"id": "file2.txt", "content": (prepend or "") + "goodbye world"},
            {"id": "nested/more/three.txt", "content": (prepend or "") + "three"},
            {"id": "nested/one.txt", "content": (prepend or "") + "one"},
            {"id": "nested/two.txt", "content": (prepend or "") + "two"},
        ]
    else:
        assert rows == [
            {
                "id": "ignored.ini",
                "content": (prepend or "") + "Has weird \x96 character",
            },
            {"id": "one.txt", "content": (prepend or "") + "one"},
            {"id": "two.txt", "content": (prepend or "") + "two"},
        ]


@pytest.mark.parametrize(
    "args,expected_error",
    ((["not-a-dir", "*.txt"], "Invalid directory: not-a-dir"),),
)
def test_embed_multi_files_errors(multi_files, args, expected_error):
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["embed-multi", "files", "-m", "embed-demo", "--files"] + args,
    )
    assert result.exit_code == 2
    assert expected_error in result.output


@pytest.mark.parametrize(
    "extra_args,expected_error",
    (
        # With no args default utf-8 with latin-1 fallback should work
        ([], None),
        (["--encoding", "utf-8"], "Could not decode text in file"),
        (["--encoding", "latin-1"], None),
        (["--encoding", "latin-1", "--encoding", "utf-8"], None),
        (["--encoding", "utf-8", "--encoding", "latin-1"], None),
    ),
)
def test_embed_multi_files_encoding(
    db_factory, multi_files, extra_args, expected_error
):
    db_path, files = multi_files
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "embed-multi",
            "files",
            "-d",
            db_path,
            "-m",
            "embed-demo",
            "--files",
            str(files / "nested" / "more"),
            "*.ini",
            "--store",
        ]
        + extra_args,
    )
    if expected_error:
        # Should still succeed with 0, but show a warning
        assert result.exit_code == 0
        assert expected_error in result.stderr
    else:
        assert result.exit_code == 0
        assert not result.stderr
        embeddings_db = db_factory(db_path)
        rows = list(
            embeddings_db.query("select id, content from embeddings order by id")
        )
        assert rows == [
            {"id": "ignored.ini", "content": "Has weird \x96 character"},
        ]


@pytest.mark.parametrize(
    "encodings,content,expected",
    (
        ([], "Café résumé".encode(), "Café résumé"),
        (["utf-8", "latin-1"], "Café".encode(), "Café"),
        (["latin-1", "utf-8"], "Café".encode(), "CafÃ©"),
        (["ascii", "utf-8", "latin-1"], "Café".encode(), "Café"),
        ([], "Café".encode("latin-1"), "Café"),
        (["utf-16", "latin-1"], "雪".encode("utf-16"), "雪"),
    ),
)
def test_embed_multi_files_first_successful_encoding(
    db_factory, tmp_path, embed_demo, encodings, content, expected
):
    (tmp_path / "document.txt").write_bytes(content)
    db_path = tmp_path / "embeddings.db"
    args = [
        "embed-multi",
        "files",
        "-d",
        str(db_path),
        "-m",
        "embed-demo",
        "--files",
        str(tmp_path),
        "*.txt",
        "--store",
    ]
    for encoding in encodings:
        args.extend(("--encoding", encoding))
    result = CliRunner().invoke(cli, args, catch_exceptions=False)
    assert result.exit_code == 0
    assert not result.stderr
    assert embed_demo.embedded_content == [expected]
    embeddings_db = db_factory(str(db_path))
    assert list(embeddings_db.query("select id, content from embeddings")) == [
        {"id": "document.txt", "content": expected}
    ]


def test_default_embedding_model():
    runner = CliRunner()
    result = runner.invoke(cli, ["embed-models", "default"])
    assert result.exit_code == 0
    assert result.output == "<No default embedding model set>\n"
    result2 = runner.invoke(cli, ["embed-models", "default", "ada-002"])
    assert result2.exit_code == 0
    result3 = runner.invoke(cli, ["embed-models", "default"])
    assert result3.exit_code == 0
    assert result3.output == "text-embedding-ada-002\n"
    result4 = runner.invoke(cli, ["embed-models", "default", "--remove-default"])
    assert result4.exit_code == 0
    result5 = runner.invoke(cli, ["embed-models", "default"])
    assert result5.exit_code == 0
    assert result5.output == "<No default embedding model set>\n"
    # Now set the default and actually use it
    result6 = runner.invoke(cli, ["embed-models", "default", "embed-demo"])
    assert result6.exit_code == 0
    result7 = runner.invoke(cli, ["embed", "-c", "hello world"])
    assert result7.exit_code == 0
    assert result7.output == "[5, 5, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]\n"


def test_remove_unset_default_embedding_model():
    result = CliRunner().invoke(cli, ["embed-models", "default", "--remove-default"])
    assert result.exit_code == 0


@pytest.mark.parametrize(
    "args,expected_model_id",
    (
        (["-q", "text-embedding-3-large"], "text-embedding-3-large"),
        (["-q", "text", "-q", "3"], "text-embedding-3-large"),
    ),
)
def test_llm_embed_models_query(user_path, args, expected_model_id):
    runner = CliRunner()
    result = runner.invoke(cli, ["embed-models"] + args, catch_exceptions=False)
    assert result.exit_code == 0
    assert expected_model_id in result.output


@pytest.mark.parametrize("default_is_set", (False, True))
@pytest.mark.parametrize("command", ("embed", "embed-multi"))
def test_default_embed_model_errors(db_factory, user_path, default_is_set, command):
    runner = CliRunner()
    if default_is_set:
        (user_path / "default_embedding_model.txt").write_text(
            "embed-demo", encoding="utf8"
        )
    args = []
    input = None
    if command == "embed-multi":
        args = ["embed-multi", "example", "-"]
        input = "id,name\n1,hello"
    else:
        args = ["embed", "example", "1", "-c", "hello world"]
    result = runner.invoke(cli, args, input=input, catch_exceptions=False)
    if default_is_set:
        assert result.exit_code == 0
    else:
        assert result.exit_code == 1
        assert (
            "You need to specify an embedding model (no default model is set)"
            in result.output
        )
        # Now set the default model and try again
        result2 = runner.invoke(cli, ["embed-models", "default", "embed-demo"])
        assert result2.exit_code == 0
        result3 = runner.invoke(cli, args, input=input, catch_exceptions=False)
        assert result3.exit_code == 0
    # At the end of this, there should be 2 embeddings
    db = db_factory(str(user_path / "embeddings.db"))
    assert db["embeddings"].count == 1


@pytest.mark.parametrize(
    "args,input",
    (
        (["embed", "-m", "not-a-model", "-c", "hello"], None),
        (["embed", "-m", "not-a-model", "example", "1", "-c", "hello"], None),
        (["embed-multi", "-m", "not-a-model", "example", "-"], "id,name\n1,hello"),
        # A default that names a model which is no longer installed
        (["embed", "-c", "hello"], None),
        (["embed", "example", "1", "-c", "hello"], None),
        (["embed-multi", "example", "-"], "id,name\n1,hello"),
    ),
)
def test_embed_unknown_model_error(db_factory, user_path, args, input):
    if "-m" not in args:
        (user_path / "default_embedding_model.txt").write_text(
            "not-a-model", encoding="utf8"
        )
    result = CliRunner().invoke(cli, args, input=input)
    assert result.exit_code == 1
    assert result.output == "Error: Unknown embedding model: not-a-model\n"
    # No collection was created for the unknown model
    db = db_factory(str(user_path / "embeddings.db"))
    assert not db["collections"].exists() or db["collections"].count == 0


@pytest.mark.parametrize(
    "args,input",
    (
        (["embed", "example", "2", "-c", "hello"], None),
        (["embed-multi", "example", "-"], "id,name\n2,hello"),
        (["similar", "example", "-c", "hello"], None),
    ),
)
def test_existing_collection_unknown_model_error(db_factory, user_path, args, input):
    # A collection whose embedding model plugin has since been uninstalled
    db = db_factory(str(user_path / "embeddings.db"))
    collection = Collection("example", db, model_id="embed-demo")
    collection.embed("1", "hello")
    db["collections"].update(collection.id, {"model": "not-a-model"})
    result = CliRunner().invoke(cli, args, input=input)
    assert result.exit_code == 1
    assert result.output == "Error: Unknown embedding model: not-a-model\n"
    assert db["embeddings"].count == 1


def test_embed_multi_existing_collection_without_default(db_factory, user_path):
    db = db_factory(str(user_path / "embeddings.db"))
    Collection("example", db, model_id="embed-demo")

    result = CliRunner().invoke(
        cli,
        ["embed-multi", "example", "-"],
        input="id,name\n1,hello",
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    assert db["embeddings"].count == 1


def test_duplicate_content_embedded_only_once(db_factory, embed_demo):
    # content_hash should avoid embedding the same content twice
    # per collection
    db = db_factory(memory=True)
    assert len(embed_demo.embedded_content) == 0
    collection = Collection("test", db, model_id="embed-demo")
    collection.embed("1", "hello world")
    assert len(embed_demo.embedded_content) == 1
    collection.embed("2", "goodbye world")
    assert db["embeddings"].count == 2
    assert len(embed_demo.embedded_content) == 2
    collection.embed("1", "hello world")
    assert db["embeddings"].count == 2
    assert len(embed_demo.embedded_content) == 2
    # The same string in another collection should be embedded
    c2 = Collection("test2", db, model_id="embed-demo")
    c2.embed("1", "hello world")
    assert db["embeddings"].count == 3
    assert len(embed_demo.embedded_content) == 3

    # Same again for embed_multi
    collection.embed_multi(
        (("1", "hello world"), ("2", "goodbye world"), ("3", "this is new"))
    )
    # Should have only embedded one more thing
    assert db["embeddings"].count == 4
    assert len(embed_demo.embedded_content) == 4


def test_embed_legacy_override_without_mode(user_path, embed_demo, monkeypatch):
    def legacy_embed(item, *, key=None):
        return [len(item)]

    monkeypatch.setattr(embed_demo, "embed", legacy_embed)
    result = CliRunner().invoke(cli, ["embed", "-m", "embed-demo", "-c", "hello"])
    assert result.exit_code == 0, result.exception
    assert json.loads(result.output) == [5]


class ModesCliModel(EmbeddingModel):
    model_id = "modes-cli"
    modes = ("document", "query", "clustering")
    default_document_mode = "document"
    default_query_mode = "query"

    def __init__(self):
        self.modes_used = []

    def embed_batch(self, items, *, key=None, mode=None):
        self.modes_used.append(mode)
        return ([1.0, 0.0] for _ in items)


@pytest.fixture
def modes_model():
    model = ModesCliModel()

    class ModesPlugin:
        __name__ = "ModesPlugin"

        @hookimpl
        def register_embedding_models(self, register):
            register(model)

    pm.register(ModesPlugin(), name="undo-modes-plugin")
    try:
        yield model
    finally:
        pm.unregister(name="undo-modes-plugin")


@pytest.mark.parametrize(
    "extra_args,expected",
    (
        ([], ["document", "document", "document", "query"]),
        (["--mode", "clustering"], ["clustering"] * 4),
    ),
)
def test_mode_option(user_path, modes_model, extra_args, expected):
    runner = CliRunner()
    for args, stdin in (
        (["embed", "-m", "modes-cli", "-c", "a"], None),
        (["embed", "docs", "1", "-m", "modes-cli", "-c", "a"], None),
        (["embed-multi", "docs", "-"], '[{"id": "2", "content": "b"}]'),
        (["similar", "docs", "-c", "a"], None),
    ):
        result = runner.invoke(
            cli, args + extra_args, input=stdin, catch_exceptions=False
        )
        assert result.exit_code == 0, result.output
    assert modes_model.modes_used == expected


@pytest.mark.parametrize(
    "args",
    (
        ["embed", "-c", "a", "-m", "modes-cli"],
        ["embed", "docs", "2", "-c", "a"],
        ["embed-multi", "docs", "-"],
        ["similar", "docs", "-c", "a"],
    ),
)
def test_mode_option_errors(user_path, modes_model, args):
    runner = CliRunner()
    result = runner.invoke(cli, ["embed", "docs", "1", "-m", "modes-cli", "-c", "a"])
    assert result.exit_code == 0, result.output
    result = runner.invoke(cli, args + ["--mode", "bad"], input="[]")
    assert result.exit_code == 1
    assert result.output == (
        "Error: Unknown mode 'bad', expected one of: document, query, clustering\n"
    )


def test_similar_mode_with_id_is_an_error(user_path):
    result = CliRunner().invoke(cli, ["similar", "docs", "1", "--mode", "query"])
    assert result.exit_code == 2
    assert "--mode cannot be used with an ID" in result.output
