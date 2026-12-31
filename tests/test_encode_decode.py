import struct

import numpy as np
import pytest

import llm


@pytest.mark.parametrize(
    "array",
    (
        (0.0, 1.0, 1.5),
        (3423.0, 222.0, -1234.5),
    ),
)
def test_roundtrip(array):
    encoded = llm.encode(array)
    decoded = llm.decode(encoded)
    assert decoded == array
    # Try with numpy as well
    numpy_decoded = np.frombuffer(encoded, "<f4")
    assert tuple(numpy_decoded.tolist()) == array


@pytest.mark.parametrize(
    "dtype,values",
    [
        ("float32", [0.5, -1.25, 3.0, 4.5]),
        ("int8", [-128, -1, 0, 127]),
        ("uint8", [0, 127, 128, 255]),
    ],
)
def test_embedding_dtype(dtype, values):
    expected = np.array(values, dtype=np.dtype(dtype).newbyteorder("<")).tobytes()
    assert llm.encode(values, dtype=dtype) == expected
    assert llm.decode(expected, dtype=dtype) == tuple(values)
    assert llm.decode(llm.encode([], dtype=dtype), dtype=dtype) == ()
    if dtype == "float32":
        assert llm.encode(values) == expected
        assert llm.decode(expected) == tuple(values)


@pytest.mark.parametrize(
    "dtype,value",
    [("int8", -129), ("int8", 128), ("uint8", -1), ("uint8", 256), ("int8", 1.5)],
)
def test_integer_embedding_rejects_invalid_values(dtype, value):
    with pytest.raises(struct.error):
        llm.encode([value], dtype=dtype)


def test_invalid_embedding_dtype():
    with pytest.raises(ValueError, match="Unsupported embedding dtype"):
        llm.encode([1], dtype="binary")
    with pytest.raises(ValueError, match="Unsupported embedding dtype"):
        llm.decode(b"abcd", dtype="binary")
