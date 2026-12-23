import os
import sys
from unittest.mock import ANY

import httpx2
import pytest
from click.testing import CliRunner

import llm
from llm import cli

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\xa6\x00\x00\x01\x1a"
    b"\x02\x03\x00\x00\x00\xe6\x99\xc4^\x00\x00\x00\tPLTE\xff\xff\xff"
    b"\x00\xff\x00\xfe\x01\x00\x12t\x01J\x00\x00\x00GIDATx\xda\xed\xd81\x11"
    b"\x000\x08\xc0\xc0.]\xea\xaf&Q\x89\x04V\xe0>\xf3+\xc8\x91Z\xf4\xa2\x08EQ\x14E"
    b"Q\x14EQ\x14EQ\xd4B\x91$I3\xbb\xbf\x08EQ\x14EQ\x14EQ\x14E\xd1\xa5"
    b"\xd4\x17\x91\xc6\x95\x05\x15\x0f\x9f\xc5\t\x9f\xa4\x00\x00\x00\x00IEND\xaeB`"
    b"\x82"
)

TINY_WAV = b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00D\xac\x00\x00"


@pytest.mark.parametrize(
    "attachment_type,attachment_content",
    [
        ("image/png", TINY_PNG),
        ("audio/wav", TINY_WAV),
    ],
)
def test_prompt_attachment(mock_model, logs_db, attachment_type, attachment_content):
    runner = CliRunner()
    mock_model.enqueue(["two boxes"])
    result = runner.invoke(
        cli.cli,
        ["prompt", "-m", "mock", "describe file", "-a", "-"],
        input=attachment_content,
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    assert result.output == "two boxes\n"
    assert mock_model.history[0][0].attachments[0] == llm.Attachment(
        type=attachment_type, path=None, url=None, content=attachment_content, _id=ANY
    )

    # Check it was logged correctly
    threads = list(logs_db["threads"].rows)
    assert len(threads) == 1
    assert threads[0]["name"] == "describe file"
    turn = next(iter(logs_db["turns"].rows))
    assert turn["model"] == "mock"
    attachment = next(iter(logs_db["attachments"].rows))
    assert attachment == {
        "id": ANY,
        "type": attachment_type,
        "path": None,
        "url": None,
        "content": attachment_content,
    }
    # The attachment hangs off a part of the stored user message
    part_attachment = next(iter(logs_db["part_attachments"].rows))
    assert part_attachment["attachment_id"] == attachment["id"]


@pytest.mark.skipif(
    sys.platform not in ("darwin", "linux"),
    reason="File descriptor paths only supported on macOS and Linux",
)
@pytest.mark.parametrize("attachment_option", ("-a", "--at"))
def test_prompt_attachment_from_pipe(mock_model, logs_db, attachment_option):
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, TINY_PNG)
    finally:
        os.close(write_fd)
    try:
        mock_model.enqueue(["two boxes"])
        attachment_args = [attachment_option, f"/dev/fd/{read_fd}"]
        if attachment_option == "--at":
            attachment_args.append("image/png")
        result = CliRunner().invoke(
            cli.cli,
            ["prompt", "-m", "mock", "describe file", *attachment_args],
            catch_exceptions=False,
        )
        assert result.exit_code == 0, result.output
        assert result.output == "two boxes\n"
        attachment = mock_model.history[0][0].attachments[0]
        assert attachment.resolve_type() == "image/png"
        assert attachment.content_bytes() == TINY_PNG
        assert attachment.content_bytes() == TINY_PNG
        stored = next(iter(logs_db["attachments"].rows))
        assert stored["content"] == TINY_PNG
        assert stored["path"] is None
    finally:
        os.close(read_fd)


@pytest.mark.parametrize("source", ("stdin", "file"))
def test_prompt_attachment_empty(mock_model, tmp_path, source):
    # An empty attachment is a usage error, not a traceback:
    # https://github.com/simonw/llm/issues/1853
    runner = CliRunner()
    if source == "stdin":
        attachment, input, name = "-", b"", "stdin"
    else:
        path = tmp_path / "empty.bin"
        path.write_bytes(b"")
        attachment, input, name = str(path), None, str(path)
    result = runner.invoke(
        cli.cli,
        ["prompt", "-m", "mock", "describe file", "-a", attachment],
        input=input,
    )
    assert result.exit_code == 2, result.output
    assert f"Could not determine mimetype of {name}" in result.output
    assert mock_model.history == []


def test_mimetype_of_empty_content(tmp_path):
    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    assert llm.utils.mimetype_from_string(b"") is None
    assert llm.utils.mimetype_from_path(str(empty)) is None


def _count_open_fds():
    """Count open file descriptors (macOS and Linux only)."""
    if sys.platform == "darwin":
        fd_dir = "/dev/fd"
    elif sys.platform == "linux":
        fd_dir = "/proc/self/fd"
    else:
        return None
    return len(os.listdir(fd_dir))


@pytest.mark.skipif(
    sys.platform not in ("darwin", "linux"),
    reason="File descriptor counting only supported on macOS and Linux",
)
def test_attachment_no_file_descriptor_leak(tmp_path):
    """Verify reading attachments from paths doesn't leak file descriptors."""
    test_file = tmp_path / "test.bin"
    test_file.write_bytes(b"x" * 1000)

    # Warm up - first call may open other resources
    attachment = llm.Attachment(path=str(test_file))
    _ = attachment.id()
    _ = attachment.content_bytes()

    baseline = _count_open_fds()

    # Create many attachments and read them
    for _ in range(100):
        a = llm.Attachment(path=str(test_file))
        _ = a.id()
        _ = a.content_bytes()

    # File descriptor count should not have grown significantly
    assert _count_open_fds() <= baseline + 5


def test_attachment_content_bytes_follows_redirects(httpx2_mock):
    httpx2_mock.add_response(
        url="https://example.com/redirected.png",
        status_code=301,
        headers={"Location": "https://example.com/actual.png"},
    )
    httpx2_mock.add_response(
        url="https://example.com/actual.png",
        content=TINY_PNG,
    )
    attachment = llm.Attachment(url="https://example.com/redirected.png")
    assert attachment.content_bytes() == TINY_PNG


def test_attachment_content_bytes_limits_redirects(httpx2_mock):
    for redirect in range(4):
        httpx2_mock.add_response(
            url=f"https://example.com/redirect-{redirect}",
            status_code=301,
            headers={"Location": f"https://example.com/redirect-{redirect + 1}"},
        )

    attachment = llm.Attachment(url="https://example.com/redirect-0")
    with pytest.raises(httpx2.TooManyRedirects):
        attachment.content_bytes()

    assert len(httpx2_mock.get_requests()) == 4


def test_attachment_resolve_type_follows_redirects(httpx2_mock):
    httpx2_mock.add_response(
        method="HEAD",
        url="https://example.com/redirected.png",
        status_code=301,
        headers={"Location": "https://example.com/actual.png"},
    )
    httpx2_mock.add_response(
        method="HEAD",
        url="https://example.com/actual.png",
        headers={"content-type": "image/png"},
    )
    attachment = llm.Attachment(url="https://example.com/redirected.png")
    assert attachment.resolve_type() == "image/png"


def test_attachment_resolve_type_limits_redirects(httpx2_mock):
    for redirect in range(4):
        httpx2_mock.add_response(
            method="HEAD",
            url=f"https://example.com/redirect-{redirect}",
            status_code=301,
            headers={"Location": f"https://example.com/redirect-{redirect + 1}"},
        )

    attachment = llm.Attachment(url="https://example.com/redirect-0")
    with pytest.raises(httpx2.TooManyRedirects):
        attachment.resolve_type()

    assert len(httpx2_mock.get_requests()) == 4


def test_cli_attachment_url_follows_redirects(httpx2_mock, mock_model):
    httpx2_mock.add_response(
        method="HEAD",
        url="https://example.com/redirected.png",
        status_code=302,
        headers={"Location": "https://example.com/actual.png"},
    )
    httpx2_mock.add_response(
        method="HEAD",
        url="https://example.com/actual.png",
        headers={"content-type": "image/png"},
    )
    mock_model.enqueue(["one red pixel"])
    result = CliRunner().invoke(
        cli.cli,
        [
            "prompt",
            "-m",
            "mock",
            "describe",
            "-a",
            "https://example.com/redirected.png",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    assert mock_model.history[0][0].attachments == [
        llm.Attachment(
            type="image/png",
            path=None,
            url="https://example.com/redirected.png",
            content=None,
            _id=ANY,
        )
    ]


def test_cli_attachment_url_limits_redirects(httpx2_mock, mock_model):
    for redirect in range(4):
        httpx2_mock.add_response(
            method="HEAD",
            url=f"https://example.com/redirect-{redirect}",
            status_code=302,
            headers={"Location": f"https://example.com/redirect-{redirect + 1}"},
        )
    result = CliRunner().invoke(
        cli.cli,
        ["prompt", "-m", "mock", "describe", "-a", "https://example.com/redirect-0"],
        catch_exceptions=False,
    )
    assert result.exit_code == 2
    assert "Invalid value for '-a' / '--attachment'" in result.output
    assert mock_model.history == []
    assert len(httpx2_mock.get_requests()) == 4


UNSUPPORTED_ATTACHMENT_CASES = (
    ((), "This model does not support attachments"),
    (
        ("audio/wav",),
        "This model does not support attachments of type 'image/png', only audio/wav",
    ),
)


@pytest.mark.parametrize(
    "attachment_types,expected_message", UNSUPPORTED_ATTACHMENT_CASES
)
def test_conversation_prompt_rejects_unsupported_attachment_before_execute(
    mock_model, attachment_types, expected_message
):
    mock_model.attachment_types = frozenset(attachment_types)
    mock_model.enqueue(["sent"])
    conversation = mock_model.conversation()
    attachment = llm.Attachment(type="image/png", content=TINY_PNG)

    with pytest.raises(ValueError) as ex:
        conversation.prompt("describe", attachments=[attachment]).text()

    assert str(ex.value) == expected_message
    assert mock_model.history == []
    assert conversation.responses == []


@pytest.mark.parametrize(
    "attachment_types,expected_message", UNSUPPORTED_ATTACHMENT_CASES
)
@pytest.mark.asyncio
async def test_async_conversation_prompt_rejects_unsupported_attachment_before_execute(
    async_mock_model, attachment_types, expected_message
):
    async_mock_model.attachment_types = frozenset(attachment_types)
    async_mock_model.enqueue(["sent"])
    conversation = async_mock_model.conversation()
    attachment = llm.Attachment(type="image/png", content=TINY_PNG)

    with pytest.raises(ValueError) as ex:
        await conversation.prompt("describe", attachments=[attachment]).text()

    assert str(ex.value) == expected_message
    assert async_mock_model.history == []
    assert conversation.responses == []


def test_conversation_prompt_preserves_supported_attachment_in_follow_up_chain(
    mock_model,
):
    mock_model.enqueue(["describe"])
    mock_model.enqueue(["follow up"])
    conversation = mock_model.conversation()
    attachment = llm.Attachment(type="image/png", content=TINY_PNG)

    assert (
        conversation.prompt("describe", attachments=[attachment]).text() == "describe"
    )
    assert conversation.prompt("follow up").text() == "follow up"

    assert mock_model.history[0][0].attachments == [attachment]
    assert mock_model.history[1][0].messages == [
        llm.Message(
            role="user",
            parts=[
                llm.parts.TextPart(text="describe"),
                llm.parts.AttachmentPart(attachment=attachment),
            ],
        ),
        llm.assistant("describe"),
        llm.user("follow up"),
    ]


@pytest.mark.asyncio
async def test_async_conversation_prompt_preserves_supported_attachment_in_follow_up_chain(
    async_mock_model,
):
    async_mock_model.attachment_types = frozenset({"image/png"})
    async_mock_model.enqueue(["describe"])
    async_mock_model.enqueue(["follow up"])
    conversation = async_mock_model.conversation()
    attachment = llm.Attachment(type="image/png", content=TINY_PNG)

    assert (
        await conversation.prompt("describe", attachments=[attachment]).text()
        == "describe"
    )
    assert await conversation.prompt("follow up").text() == "follow up"

    assert async_mock_model.history[0][0].attachments == [attachment]
    assert async_mock_model.history[1][0].messages == [
        llm.Message(
            role="user",
            parts=[
                llm.parts.TextPart(text="describe"),
                llm.parts.AttachmentPart(attachment=attachment),
            ],
        ),
        llm.assistant("describe"),
        llm.user("follow up"),
    ]
