"""IF-07 · A user token never shows its value, except through `reveal()`."""

import copy
import dataclasses
import pickle

import pytest

from slack_translator.domain.errors import TokenStoreUnavailable
from slack_translator.domain.tokens import UserToken

SECRET = "xoxp-test-secret-0123456789"


def test_the_value_is_only_available_through_reveal() -> None:
    token = UserToken(SECRET)

    assert token.reveal() == SECRET
    assert SECRET not in repr(token) and SECRET not in str(token) and SECRET not in f"{token}"
    assert str(token) == "[user-token]"


def test_a_token_in_a_container_or_a_dataclass_dump_still_hides_its_value() -> None:
    token = UserToken(SECRET)

    assert SECRET not in repr([token]) and SECRET not in repr({"t": token})
    assert SECRET not in repr(dataclasses.fields(token))


def test_a_token_cannot_be_pickled() -> None:
    with pytest.raises(TypeError):
        pickle.dumps(UserToken(SECRET))


def test_a_copy_is_still_hidden() -> None:
    assert SECRET not in repr(copy.copy(UserToken(SECRET)))


@pytest.mark.parametrize("blank", ["", "   ", "\n"])
def test_a_blank_token_is_refused(blank: str) -> None:
    with pytest.raises(ValueError):
        UserToken(blank)


def test_the_store_error_has_a_fixed_sentence() -> None:
    error = TokenStoreUnavailable("write")

    assert str(error) == "the token store is unavailable"
    assert error.operation == "write"
