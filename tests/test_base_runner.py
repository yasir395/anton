import hashlib

from src.agents import base_runner


def test_digest_is_the_sha256_of_the_text():
    expected = hashlib.sha256(b"Plan it.").hexdigest()

    assert base_runner.digest("Plan it.") == expected


def test_equal_answers_get_one_digest_whatever_their_key_order():
    first = base_runner.digest({"a": 1, "b": {"c": 2, "d": 3}})
    second = base_runner.digest({"b": {"d": 3, "c": 2}, "a": 1})

    assert first == second


def test_no_answer_still_gets_a_digest():
    assert base_runner.digest(None) == base_runner.digest("null")
