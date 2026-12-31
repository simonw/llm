(embeddings-storage)=
# Embedding storage format

The default output format of the `llm embed` command is a JSON array of floating point numbers.

By default LLM stores embeddings as little-endian sequences of 32-bit floating point numbers, each represented using 4 bytes.

These are stored in a `BLOB` column in a SQLite database.

The following Python functions can be used to convert between this format and an array of floating point numbers:

```python
import struct

def encode(values):
    return struct.pack("<" + "f" * len(values), *values)

def decode(binary):
    return struct.unpack("<" + "f" * (len(binary) // 4), binary)
```

This is the default behavior of `llm.encode()` and `llm.decode()`.

If you are using [NumPy](https://numpy.org/) you can decode one of these binary values like this:

```python
import numpy as np

numpy_array = np.frombuffer(value, "<f4")
```
The `<f4` format string here ensures NumPy will treat the data as a little-endian sequence of 32-bit floats.

## Integer embeddings

For a model that returns dense 8-bit integers, [create a collection](embeddings-python-collections) with `dtype="int8"` (signed) or `dtype="uint8"` (unsigned). A 1,024-dimensional vector then takes 1,024 bytes in the `BLOB` instead of 4,096. Existing collections retain their `float32` encoding.

The `collections.dtype` column records how to read each collection. Individual blobs have no header. When reading raw bytes, pass the same type to both functions:

```python
import llm

value = llm.encode([-128, 0, 127], dtype="int8")
assert llm.decode(value, dtype="int8") == (-128, 0, 127)
```

For NumPy use `np.frombuffer(value, dtype="int8")` or `dtype="uint8"` as appropriate. The integer formats require in-range integers and use cosine similarity on those values. They do not support bit-packed binary embeddings.

Only use integer collections with versions of LLM that understand `collections.dtype`. Older versions assume that all blobs contain 32-bit floats.
