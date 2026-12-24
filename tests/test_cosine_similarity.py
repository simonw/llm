import math
import random

import pytest

import llm


def naive_cosine_similarity(a, b):
    dot_product = sum(x * y for x, y in zip(a, b))
    magnitude_a = sum(x * x for x in a) ** 0.5
    magnitude_b = sum(x * x for x in b) ** 0.5
    return dot_product / (magnitude_a * magnitude_b)


def random_vector(rng, length):
    # Round trip through encode/decode to get float32 values, same as
    # the vectors that are stored in a collection
    return llm.decode(llm.encode([rng.gauss(0, 1) for _ in range(length)]))


@pytest.mark.parametrize(
    "a,b,expected",
    (
        ([1, 0], [1, 0], 1.0),
        ([1, 0], [0, 1], 0.0),
        ([1, 0], [-1, 0], -1.0),
        ([1, 2, 3], [2, 4, 6], 1.0),
        ([3, 4], [4, 3], 0.96),
        ([1, 1], [1, 0], 1 / math.sqrt(2)),
    ),
)
def test_cosine_similarity(a, b, expected):
    assert llm.cosine_similarity(a, b) == pytest.approx(expected, abs=1e-15)
    assert llm.cosine_similarity(b, a) == pytest.approx(expected, abs=1e-15)


def test_cosine_similarity_matches_naive_implementation():
    rng = random.Random(1)
    for _ in range(200):
        length = rng.choice((2, 3, 16, 384))
        a = random_vector(rng, length)
        b = random_vector(rng, length)
        assert llm.cosine_similarity(a, b) == pytest.approx(
            naive_cosine_similarity(a, b), abs=1e-12
        )


def test_cosine_similarity_identical_vectors_is_exactly_one():
    # The naive implementation returns 1.0000000000000002 or
    # 0.9999999999999999 for around half of these
    rng = random.Random(2)
    for _ in range(2000):
        vector = random_vector(rng, rng.choice((2, 3, 16, 384)))
        assert llm.cosine_similarity(vector, vector) == 1.0
        assert llm.cosine_similarity(vector, [-x for x in vector]) == -1.0
        assert llm.cosine_similarity(vector, [x * 8 for x in vector]) == 1.0


def test_cosine_similarity_stays_in_range():
    rng = random.Random(3)
    for _ in range(2000):
        a = [rng.randint(-9, 9) or 1 for _ in range(rng.choice((2, 3, 5)))]
        scale = rng.choice((3, 7, 0.1, 1e-3, 1 / 3))
        b = [x * scale for x in a]
        assert -1.0 <= llm.cosine_similarity(a, b) <= 1.0
        assert llm.cosine_similarity(a, b) == pytest.approx(1.0, abs=1e-15)


@pytest.mark.parametrize(
    "a,b",
    (
        ([0, 0], [1, 2]),
        ([1, 2], [0, 0]),
        ([0.0, 0.0], [0.0, 0.0]),
        ([], []),
    ),
)
def test_cosine_similarity_zero_vector(a, b):
    # Used to raise ZeroDivisionError
    assert llm.cosine_similarity(a, b) == 0.0


@pytest.mark.parametrize(
    "a,b,expected",
    (
        # Squaring these overflows to infinity
        ([1e200, 1e200], [1e200, 1e200], 1.0),
        ([1e200, 0.0], [1e200, 1e200], 1 / math.sqrt(2)),
        ([1e200, 2e200], [-1e200, -2e200], -1.0),
        # The squares fit but adding them together overflows
        ([1e154] * 4, [1e154] * 4, 1.0),
        ([1e154] * 4, [1, 1, 1, -1], 0.5),
        ([1.7e308, 1.7e308], [1.7e308, -1.7e308], 0.0),
        # Squaring these underflows to zero
        ([1e-200, 1e-200], [1e-200, 1e-200], 1.0),
        ([1e-200, 0.0], [0.0, 1e-200], 0.0),
        ([5e-324, 5e-324], [5e-324, 5e-324], 1.0),
        # ... and one of each
        ([1e200, 1e200], [1e-200, 1e-200], 1.0),
        ([3e200, 4e200], [4e-200, 3e-200], 0.96),
    ),
)
def test_cosine_similarity_extreme_magnitudes(a, b, expected):
    assert llm.cosine_similarity(a, b) == pytest.approx(expected, abs=1e-15)
    assert llm.cosine_similarity(b, a) == pytest.approx(expected, abs=1e-15)


def test_cosine_similarity_nan():
    assert math.isnan(llm.cosine_similarity([1.0, math.nan], [1.0, 2.0]))
    assert math.isnan(llm.cosine_similarity([1.0, math.inf], [1.0, 2.0]))


def test_cosine_similarity_different_lengths():
    # Used to silently ignore the extra dimensions
    with pytest.raises(ValueError, match="same length, got 3 and 2"):
        llm.cosine_similarity([1, 2, 3], [1, 2])


def test_similar_with_zero_vector(collection):
    # embed-demo returns all zeros for an empty string
    collection.embed(3, "")
    assert (
        llm.decode(collection.db["embeddings"].get((collection.id, "3"))["embedding"])
        == (0.0,) * 16
    )
    results = collection.similar("hello world")
    assert [(entry.id, entry.score) for entry in results] == [
        ("1", pytest.approx(1.0)),
        ("2", pytest.approx(0.9863939238321437)),
        ("3", 0.0),
    ]
