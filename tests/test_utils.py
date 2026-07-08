import json
import threading
from types import SimpleNamespace

import click
import pytest

import llm.utils
from llm import Toolbox, get_key
from llm.utils import (
    dicts_to_table_string,
    extract_fenced_code_block,
    find_unused_key,
    has_plugin_prefix,
    instantiate_from_spec,
    make_schema_id,
    maybe_fenced_code,
    monotonic_ulid,
    output_rows_as_json,
    remove_dict_none_values,
    resolve_schema_input,
    schema_dsl,
    schema_summary,
    simplify_usage_dict,
    token_usage_string,
    truncate_string,
)


@pytest.mark.parametrize(
    "input_data,expected_output",
    [
        (
            {
                "prompt_tokens_details": {"cached_tokens": 0, "audio_tokens": 0},
                "completion_tokens_details": {
                    "reasoning_tokens": 0,
                    "audio_tokens": 1,
                    "accepted_prediction_tokens": 0,
                    "rejected_prediction_tokens": 0,
                },
            },
            {"completion_tokens_details": {"audio_tokens": 1}},
        ),
        (
            {
                "details": {"tokens": 5, "audio_tokens": 2},
                "more_details": {"accepted_tokens": 3},
            },
            {
                "details": {"tokens": 5, "audio_tokens": 2},
                "more_details": {"accepted_tokens": 3},
            },
        ),
        ({"details": {"tokens": 0, "audio_tokens": 0}, "more_details": {}}, {}),
        ({"level1": {"level2": {"value": 0, "another_value": {}}}}, {}),
        (
            {
                "level1": {"level2": {"value": 0, "another_value": 1}},
                "level3": {"empty_dict": {}, "valid_token": 10},
            },
            {"level1": {"level2": {"another_value": 1}}, "level3": {"valid_token": 10}},
        ),
    ],
)
def test_simplify_usage_dict(input_data, expected_output):
    # This utility function is used by at least one plugin - llm-openai-plugin
    assert simplify_usage_dict(input_data) == expected_output


@pytest.mark.parametrize(
    "input,last,expected",
    [
        ["This is a sample text without any code blocks.", False, None],
        [
            "Here is some text.\n\n```\ndef foo():\n    return 'bar'\n```\n\nMore text.",
            False,
            "def foo():\n    return 'bar'\n",
        ],
        [
            "Here is some text.\n\n```python\ndef foo():\n    return 'bar'\n```\n\nMore text.",
            False,
            "def foo():\n    return 'bar'\n",
        ],
        [
            "Here is some text.\n\n````\ndef foo():\n    return 'bar'\n````\n\nMore text.",
            False,
            "def foo():\n    return 'bar'\n",
        ],
        [
            "Here is some text.\n\n````javascript\nfunction foo() {\n    return 'bar';\n}\n````\n\nMore text.",
            False,
            "function foo() {\n    return 'bar';\n}\n",
        ],
        [
            "Here is some text.\n\n```python\ndef foo():\n    return 'bar'\n````\n\nMore text.",
            False,
            None,
        ],
        [
            (
                "First code block:\n\n```python\ndef foo():\n    return 'bar'\n```\n\n"
                "Second code block:\n\n```javascript\nfunction foo() {\n    return 'bar';\n}\n```"
            ),
            False,
            "def foo():\n    return 'bar'\n",
        ],
        [
            (
                "First code block:\n\n```python\ndef foo():\n    return 'bar'\n```\n\n"
                "Second code block:\n\n```javascript\nfunction foo() {\n    return 'bar';\n}\n```"
            ),
            True,
            "function foo() {\n    return 'bar';\n}\n",
        ],
        [
            (
                "First code block:\n\n```python\ndef foo():\n    return 'bar'\n```\n\n"
                # This one has trailing whitespace after the second code block:
                # https://github.com/simonw/llm/pull/718#issuecomment-2613177036
                "Second code block:\n\n```javascript\nfunction foo() {\n    return 'bar';\n}\n``` "
            ),
            True,
            "function foo() {\n    return 'bar';\n}\n",
        ],
        [
            "Here is some text.\n\n```python\ndef foo():\n    return `bar`\n```\n\nMore text.",
            False,
            "def foo():\n    return `bar`\n",
        ],
        [
            "Here is some text.\r\n\r\n```python\r\ndef foo():\r\n    return 'bar'\r\n```\r\n\r\nMore text.",
            False,
            "def foo():\r\n    return 'bar'\r\n",
        ],
        [
            (
                "First code block:\r\n\r\n```python\r\nfirst()\r\n```\r\n\r\n"
                "Second code block:\n\n```javascript\nsecond();\r\n```\n"
            ),
            False,
            "first()\r\n",
        ],
        [
            (
                "First code block:\r\n\r\n```python\r\nfirst()\r\n```\r\n\r\n"
                "Second code block:\n\n```javascript\nsecond();\r\n```\n"
            ),
            True,
            "second();\r\n",
        ],
    ],
)
def test_extract_fenced_code_block(input, last, expected):
    actual = extract_fenced_code_block(input, last=last)
    assert actual == expected


@pytest.mark.parametrize(
    "schema, expected",
    [
        # Test case 1: Basic comma-separated fields, default string type
        (
            "name, bio",
            {
                "type": "object",
                "properties": {"name": {"type": "string"}, "bio": {"type": "string"}},
                "required": ["name", "bio"],
            },
        ),
        # Test case 2: Comma-separated fields with types
        (
            "name, age int, balance float, active bool",
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "age": {"type": "integer"},
                    "balance": {"type": "number"},
                    "active": {"type": "boolean"},
                },
                "required": ["name", "age", "balance", "active"],
            },
        ),
        # Test case 3: Comma-separated fields with descriptions
        (
            "name: full name, age int: years old",
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "full name"},
                    "age": {"type": "integer", "description": "years old"},
                },
                "required": ["name", "age"],
            },
        ),
        # Test case 4: Newline-separated fields
        (
            """
        name
        bio
        age int
        """,
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "bio": {"type": "string"},
                    "age": {"type": "integer"},
                },
                "required": ["name", "bio", "age"],
            },
        ),
        # Test case 5: Newline-separated with descriptions containing commas
        (
            """
        name: the person's name
        age int: their age in years, must be positive
        bio: a short bio, no more than three sentences
        """,
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "the person's name"},
                    "age": {
                        "type": "integer",
                        "description": "their age in years, must be positive",
                    },
                    "bio": {
                        "type": "string",
                        "description": "a short bio, no more than three sentences",
                    },
                },
                "required": ["name", "age", "bio"],
            },
        ),
        # Test case 6: Empty schema
        ("", {"type": "object", "properties": {}, "required": []}),
        # Test case 7: Explicit string type
        (
            "name str, description str",
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                },
                "required": ["name", "description"],
            },
        ),
        # Test case 8: Extra whitespace
        (
            "  name  ,  age   int  :  person's age  ",
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "age": {"type": "integer", "description": "person's age"},
                },
                "required": ["name", "age"],
            },
        ),
    ],
)
def test_schema_dsl(schema, expected):
    result = schema_dsl(schema)
    assert result == expected


def test_schema_dsl_multi():
    result = schema_dsl("name, age int: The age", multi=True)
    assert result == {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "age": {"type": "integer", "description": "The age"},
                    },
                    "required": ["name", "age"],
                },
            }
        },
        "required": ["items"],
    }


@pytest.mark.parametrize(
    ("schema", "invalid_field"),
    (
        (":just a description", ":just a description"),
        ("name, :description", ":description"),
    ),
)
def test_schema_dsl_missing_field_name(schema, invalid_field):
    with pytest.raises(ValueError) as ex:
        schema_dsl(schema)
    assert str(ex.value) == (
        f"Invalid schema DSL: field {invalid_field!r} is missing a name before ':'"
    )


@pytest.mark.parametrize(
    ("schema", "field_name", "unknown_type"),
    (
        ("name string", "name", "string"),
        ("name, age integer", "age", "integer"),
        ("active boolean: whether active", "active", "boolean"),
    ),
)
def test_schema_dsl_unknown_type(schema, field_name, unknown_type):
    with pytest.raises(ValueError) as ex:
        schema_dsl(schema)
    assert str(ex.value) == (
        f"Invalid schema DSL: unknown type {unknown_type!r} for field {field_name!r}"
    )


def test_schema_dsl_duplicate_field_name():
    with pytest.raises(ValueError) as ex:
        schema_dsl("name, age int, name")
    assert str(ex.value) == "Invalid schema DSL: duplicate field name 'name'"


def test_resolve_schema_input_invalid_dsl_raises_bad_parameter():
    with pytest.raises(click.BadParameter) as ex:
        resolve_schema_input(None, "name, age badtype", load_template=None)
    assert "badtype" in str(ex.value)


@pytest.mark.parametrize(
    "text, max_length, normalize_whitespace, keep_end, expected",
    [
        # Basic truncation tests
        ("Hello, world!", 100, False, False, "Hello, world!"),
        ("Hello, world!", 5, False, False, "He..."),
        ("", 10, False, False, ""),
        (None, 10, False, False, None),
        # Normalize whitespace tests
        ("Hello   world!", 100, True, False, "Hello world!"),
        ("Hello \n\t world!", 100, True, False, "Hello world!"),
        ("Hello   world!", 5, True, False, "He..."),
        # Keep end tests
        ("Hello, world!", 10, False, True, "He... d!"),
        ("Hello, world!", 7, False, False, "Hell..."),  # Now using regular truncation
        ("1234567890", 7, False, False, "1234..."),  # Now using regular truncation
        # Combinations of parameters
        ("Hello   world!", 10, True, True, "He... d!"),
        # Note: After normalization, "Hello world!" is exactly 12 chars, so no truncation
        ("Hello \n\t world!", 12, True, True, "Hello world!"),
        # Edge cases
        ("12345", 5, False, False, "12345"),
        ("123456", 5, False, False, "12..."),  # Regular truncation for small max_length
        # Very long string
        ("A" * 200, 10, False, False, "AAAAAAA..."),
        ("A" * 200, 10, False, True, "AA... AA"),  # keep_end with adequate length
        # Exact boundary cases
        ("123456789", 9, False, False, "123456789"),  # Exact fit
        ("1234567890", 9, False, False, "123456..."),  # Simple truncation
        ("123456789", 9, False, True, "123456789"),  # Exact fit with keep_end
        ("1234567890", 9, False, True, "12... 90"),  # keep_end truncation
        # Minimum sensible length tests for keep_end
        (
            "1234567890",
            8,
            False,
            True,
            "12345...",
        ),  # Too small for keep_end, use regular
    ],
)
def test_truncate_string(text, max_length, normalize_whitespace, keep_end, expected):
    """Test the truncate_string function with various inputs and parameters."""
    result = truncate_string(
        text=text,
        max_length=max_length,
        normalize_whitespace=normalize_whitespace,
        keep_end=keep_end,
    )
    assert result == expected


@pytest.mark.parametrize(
    "text, max_length, keep_end, prefix_len, expected_full",
    [
        # Test cases when the length is just right (string fits)
        ("0123456789", 10, True, None, "0123456789"),
        # Test cases with enough room for the ellipsis
        ("012345678901234", 14, True, 4, "0123... 1234"),
        # Test cases with different cutoffs
        ("abcdefghijklmnopqrstuvwxyz", 10, True, 2, "ab... yz"),
        ("abcdefghijklmnopqrstuvwxyz", 12, True, 3, "abc... xyz"),
        # Test cases below minimum threshold
        ("abcdefghijklmnopqrstuvwxyz", 8, True, None, "abcde..."),
    ],
)
def test_test_truncate_string_keep_end(
    text, max_length, keep_end, prefix_len, expected_full
):
    """Test the specific behavior of the keep_end parameter."""
    result = truncate_string(
        text=text,
        max_length=max_length,
        keep_end=keep_end,
    )

    assert result == expected_full

    # Only check prefix/suffix when we expect truncation with keep_end
    if prefix_len is not None and len(text) > max_length >= 9:
        assert result[:prefix_len] == text[:prefix_len]
        assert result[-prefix_len:] == text[-prefix_len:]
        assert "... " in result


@pytest.mark.parametrize(
    "content,expected_fenced",
    [
        # Case 1: Contains many angle brackets (>10)
        (
            "<div><p>Test</p><span>Test</span><a>Test</a><b>Test</b><i>Test</i><u>Test</u>",
            True,
        ),
        # Case 2: Short content with few angle brackets
        ("<p>Just a paragraph</p>", False),
        # Case 3: Many short lines (>3 lines, 90% under 120 chars)
        ("line1\nline2\nline3\nline4\nline5", True),
        # Case 4: Many long lines (>3 lines, <90% under 120 chars)
        ("x" * 130 + "\n" + "x" * 130 + "\n" + "x" * 130 + "\n" + "x" * 50, False),
        # Case 5: Mixed case (many angle brackets and short lines)
        ("<div>\n<p>Line 1</p>\n<p>Line 2</p>\n<p>Line 3</p>\n</div>", True),
        # Case 6: Mixed case with few lines
        ("<div><p>Only two</p></div>", False),
        # Case 7: Empty string
        ("", False),
        # Case 8: Content with existing backticks (should use more backticks)
        ("```\ndef test():\n    pass\n```", True),
    ],
)
def test_maybe_fenced_code(content: str, expected_fenced: bool):
    result = maybe_fenced_code(content)

    if expected_fenced:
        # Should be wrapped in fenced code block
        assert result != content
        assert result.strip().startswith("```")
        assert result.strip().endswith("```")
        assert content.strip() in result
    else:
        # Should remain unchanged
        assert result == content


@pytest.mark.parametrize(
    "content,backtick_count",
    [
        # Content with no backticks should use 3 backticks
        ("def test():\n    pass", 3),
        # Content with 3 backticks should use 4 backticks
        ("```\ndef test():\n    pass\n```", 4),
        # Content with 4 backticks should use 5 backticks
        ("````\ndef test():\n    pass\n````", 5),
    ],
)
def test_backtick_count_adjustment(content: str, backtick_count: int):
    # Force the content to be treated as code by adding many angle brackets
    content_with_brackets = content + "<" * 11

    result = maybe_fenced_code(content_with_brackets)

    # Check if the correct number of backticks is used
    expected_start = "\n" + "`" * backtick_count + "\n"
    expected_end = "\n" + "`" * backtick_count

    assert result.startswith(expected_start)
    assert result.endswith(expected_end)


class Files:
    def __init__(self, dir="."):
        self.dir = dir


class ValueFlag:
    def __init__(self, value=None, flag=False):
        self.value = value
        self.flag = flag


class Nullable:
    def __init__(self, nullable=False):
        self.nullable = nullable


@pytest.mark.parametrize(
    "spec, expected_cls, expected_attrs",
    [
        ("Files", Files, {"dir": "."}),
        ("Files()", Files, {"dir": "."}),
        ('Files("tmp")', Files, {"dir": "tmp"}),
        ('Files({"dir": "/tmp"})', Files, {"dir": "/tmp"}),
        ('Files(dir="/data")', Files, {"dir": "/data"}),
        (
            'ValueFlag({"value": 123, "flag": true})',
            ValueFlag,
            {"value": 123, "flag": True},
        ),
        ("ValueFlag(flag=true)", ValueFlag, {"flag": True}),
        ("ValueFlag(value=123, flag=false)", ValueFlag, {"value": 123, "flag": False}),
        ("Nullable(nullable=true)", Nullable, {"nullable": True}),
    ],
)
def test_instantiate_valid(spec, expected_cls, expected_attrs):
    obj = instantiate_from_spec(
        {"Files": Files, "ValueFlag": ValueFlag, "Nullable": Nullable}, spec
    )
    assert isinstance(obj, expected_cls)
    for key, val in expected_attrs.items():
        assert getattr(obj, key) == val


@pytest.mark.parametrize(
    "spec",
    [
        'Files({"dir":})',
        "Files(",
        "Files(dir=)",
        'Files({"dir": [})',
        "Files(.)",
        "Files(this is invalid)",
        "ValueFlag(value=123, flag=falseTypo)",
    ],
)
def test_instantiate_invalid(spec):
    with pytest.raises(ValueError):
        instantiate_from_spec({"Files": Files, "ValueFlag": ValueFlag}, spec)


def test_get_key(user_path, monkeypatch):
    monkeypatch.setenv("ENV", "from-env")
    (user_path / "keys.json").write_text(json.dumps({"testkey": "TEST"}), "utf-8")
    assert get_key(alias="testkey") == "TEST"
    assert get_key(input="testkey") == "TEST"
    assert get_key(alias="missing", env="ENV") == "from-env"
    assert get_key(alias="missing") is None
    # found key should over-ride env
    assert get_key(input="testkey", env="ENV") == "TEST"
    # explicit key should over-ride alias
    assert get_key(input="explicit", alias="testkey") == "explicit"
    assert get_key(input="explicit", alias="testkey", env="ENV") == "explicit"


def test_monotonic_ulids():
    ulids = [monotonic_ulid() for i in range(1000)]
    assert ulids == sorted(ulids)


def _pin_clock(monkeypatch, time_ns):
    monkeypatch.setattr(llm.utils, "_last", None)
    monkeypatch.setattr(llm.utils, "time", SimpleNamespace(time_ns=time_ns))


def test_monotonic_ulids_when_clock_steps_backwards(monkeypatch):
    readings = iter([2_000_000_000, 1_999_000_000])
    _pin_clock(monkeypatch, lambda: next(readings))
    first = monotonic_ulid()
    second = monotonic_ulid()
    assert second > first
    # The earlier timestamp is discarded rather than encoded into the ULID
    assert second.timestamp == first.timestamp


def test_monotonic_ulids_across_threads(monkeypatch):
    # time_ns() is read outside the lock, so the thread holding the earlier
    # reading can reach the lock after the thread holding the later one
    readings = {"early": 3_000_000_000, "late": 3_001_000_000}
    _pin_clock(monkeypatch, lambda: readings[threading.current_thread().name])

    late_is_done = threading.Event()
    generated = {}

    def generate():
        name = threading.current_thread().name
        if name == "early":
            assert late_is_done.wait(timeout=10)
        generated[name] = monotonic_ulid()
        late_is_done.set()

    threads = [threading.Thread(target=generate, name=name) for name in readings]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert generated["early"] > generated["late"]


def test_toolbox_config_capture():
    """Test that Toolbox captures __init__ parameters in _config"""

    # Single positional arg
    class Tool1(Toolbox):
        def __init__(self, value):
            pass

    assert Tool1(42)._config == {"value": 42}

    # Multiple positional args
    class Tool2(Toolbox):
        def __init__(self, a, b, c):
            pass

    assert Tool2(1, 2, 3)._config == {"a": 1, "b": 2, "c": 3}

    # Keyword args with defaults
    class Tool3(Toolbox):
        def __init__(self, name="default", count=10):
            pass

    assert Tool3()._config == {"name": "default", "count": 10}
    assert Tool3(name="custom", count=20)._config == {"name": "custom", "count": 20}

    # Mixed args
    class Tool4(Toolbox):
        def __init__(self, required, optional="default"):
            pass

    assert Tool4("hello")._config == {"required": "hello", "optional": "default"}
    assert Tool4("world", optional="custom")._config == {
        "required": "world",
        "optional": "custom",
    }

    # Var args excluded
    class Tool5(Toolbox):
        def __init__(self, regular, *args, **kwargs):
            pass

    assert Tool5("test", 1, 2, extra="value")._config == {"regular": "test"}

    # No init
    class Tool6(Toolbox):
        pass

    assert Tool6()._config == {}


def test_toolbox_config_capture_inherited():
    class BaseTools(Toolbox):
        def __init__(self, root):
            self.root = root

            def dynamic():
                return self.root

            self.add_tool(dynamic)

    class LimitedTools(BaseTools):
        def __init__(self, root, *, limit=10):
            super().__init__(root)
            self.limit = limit

    class InheritedTools(LimitedTools):
        pass

    tools = InheritedTools("example", limit=2)
    assert next(iter(tools.tools())).implementation() == "example"
    assert tools._config == {"root": "example", "limit": 2}
    assert LimitedTools("example")._config == {"root": "example", "limit": 10}


@pytest.mark.parametrize("allowed", [True, False])
@pytest.mark.parametrize("nested", [False, True])
def test_schema_summary_boolean_properties(allowed, nested):
    schema = {"type": "object", "properties": {"value": allowed}}
    expected = "{value}"
    if nested:
        schema = {"type": "object", "properties": {"nested": schema}}
        expected = "{nested: {value}}"
    assert llm.utils.schema_summary(schema) == expected


@pytest.mark.parametrize("allowed", [True, False])
def test_schema_summary_boolean_array_items(allowed):
    schema = {
        "type": "object",
        "properties": {"values": {"type": "array", "items": allowed}},
    }
    assert llm.utils.schema_summary(schema) == "{values: []}"


@pytest.mark.parametrize(
    "schema, expected",
    [
        ({}, ""),
        (None, ""),
        ({"type": "string"}, ""),
        (
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                },
            },
            "{name, tags: []}",
        ),
        (
            {
                "type": "object",
                "properties": {
                    "user": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "age": {"type": "integer"},
                        },
                    }
                },
            },
            "{user: {name, age}}",
        ),
        (
            {"type": "array", "items": {"type": "integer"}},
            "",
        ),
    ],
)
def test_schema_summary(schema, expected):
    assert schema_summary(schema) == expected


@pytest.mark.parametrize(
    "value, expected",
    [
        ("plugin:fragment", True),
        ("my-plugin:path/to/file", True),
        ("abc123:foo", True),
        ("no-prefix-here", False),
        (":starts-with-colon", False),
        ("", False),
        ("relative/path.txt", False),
    ],
)
def test_has_plugin_prefix(value, expected):
    assert has_plugin_prefix(value) == expected


@pytest.mark.parametrize(
    "item, key, expected",
    [
        ({"id": "1"}, "id", "id_"),
        ({"id": "1", "id_": "2"}, "id", "id__"),
        ({"name": "test"}, "name", "name_"),
        ({}, "key", "key"),
    ],
)
def test_find_unused_key(item, key, expected):
    assert find_unused_key(item, key) == expected


@pytest.mark.parametrize(
    "input_data, expected",
    [
        ({"a": 1, "b": None}, {"a": 1}),
        ({"a": {"b": None, "c": 1}}, {"a": {"c": 1}}),
        ({"a": [{"b": None, "c": 2}]}, {"a": [{"c": 2}]}),
        ({"a": None, "b": {"c": None}}, {}),
        ("not a dict", "not a dict"),
    ],
)
def test_remove_dict_none_values(input_data, expected):
    assert remove_dict_none_values(input_data) == expected


@pytest.mark.parametrize(
    "input_tokens, output_tokens, token_details, expected",
    [
        (100, 50, None, "100 input, 50 output"),
        (1000, None, None, "1,000 input"),
        (None, 2500, None, "2,500 output"),
        (None, None, None, ""),
        (10, 20, {"reasoning": 5}, '10 input, 20 output, {"reasoning": 5}'),
    ],
)
def test_token_usage_string(input_tokens, output_tokens, token_details, expected):
    assert token_usage_string(input_tokens, output_tokens, token_details) == expected


def test_make_schema_id():
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    schema_id, schema_json = make_schema_id(schema)
    assert len(schema_id) == 32
    assert schema_json == '{"type":"object","properties":{"name":{"type":"string"}}}'
    # Same schema should produce the same id
    schema_id2, _ = make_schema_id(schema)
    assert schema_id == schema_id2


def test_dicts_to_table_string():
    headings = ["name", "age"]
    dicts = [{"name": "Alice", "age": "30"}, {"name": "Bob", "age": "25"}]
    result = dicts_to_table_string(headings, dicts)
    assert result == [
        "name     age",
        "Alice    30 ",
        "Bob      25 ",
    ]


@pytest.mark.parametrize(
    "rows, nl, compact, json_cols, expected",
    [
        ([{"a": 1}, {"b": 2}], True, False, (), ['{"a": 1}', '{"b": 2}']),
        ([], False, False, (), ["[]"]),
        (
            [{"a": 1}, {"b": 2}],
            False,
            True,
            (),
            ['[{"a": 1},', ' {"b": 2}]'],
        ),
        (
            [{"data": '{"x": 1}'}],
            True,
            False,
            ("data",),
            ['{"data": {"x": 1}}'],
        ),
    ],
)
def test_output_rows_as_json(rows, nl, compact, json_cols, expected):
    assert (
        list(output_rows_as_json(rows, nl=nl, compact=compact, json_cols=json_cols))
        == expected
    )
