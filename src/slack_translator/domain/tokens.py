"""IF-07 · A member's permission to post in their name (ADR-010, THR-02).

The value of a token never appears in a log, a trace, an exception or a repr. It leaves the store
only as an argument to `UserReplyPoster.post` and to the revoke call.
"""

from dataclasses import dataclass, field
from typing import Final

TOKEN_TEXT: Final = "[user-token]"


@dataclass(frozen=True, slots=True)
class UserToken:
    _value: str = field(repr=False)

    def __post_init__(self) -> None:
        if not self._value.strip():
            raise ValueError("a user token must not be blank")

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return TOKEN_TEXT

    def __str__(self) -> str:
        return TOKEN_TEXT

    def __copy__(self) -> "UserToken":
        return self

    def __deepcopy__(self, memo: dict[int, object]) -> "UserToken":
        return self

    def __reduce__(self) -> str | tuple[object, ...]:
        raise TypeError("a user token cannot be pickled")
