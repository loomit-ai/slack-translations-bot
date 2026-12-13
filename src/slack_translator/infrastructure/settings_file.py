"""21.4 · The language settings object: format, the one validator, and serialisation (CR-18).

`parse` turns stored bytes into IF-10 types or a fixed reason, and runs on every read and on the
bytes about to be written. `serialize` writes the flow specification's format with the catalog's
names. `json_schema` is what `make settings-schema` commits as `docs/settings.schema.json` for
people editing by hand (FF-13), so the model is the only source of the rules. Nothing here logs,
and no answer carries the object's text.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Final, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    field_validator,
    model_validator,
)

from slack_translator.domain.language_settings import (
    LanguageList,
    ListProblem,
    SettingsChange,
    check_list,
    with_catalog_names,
)
from slack_translator.domain.languages import (
    MAX_CONFIGURED_LANGUAGES,
    SUPPORTED_LANGUAGES,
    ConfiguredLanguage,
    LanguageCode,
)

SCHEMA_VERSION: Final = 1
MAX_BYTES: Final = 64 * 1024
MAX_NAME_CHARACTERS: Final = 64

InvalidReason = ListProblem | Literal["json", "shape", "too_large"]

_USER_ID: Final = r"^[UW][A-Z0-9]{2,}$"
_CODE: Final = r"^[a-z]{2,3}$"
_CATALOG: Final[list[JsonValue]] = [*sorted(SUPPORTED_LANGUAGES)]

UserId = Annotated[str, Field(pattern=_USER_ID)]
Code = Annotated[str, Field(pattern=_CODE, json_schema_extra={"enum": _CATALOG})]


def _utc(value: datetime) -> datetime:
    if value.utcoffset() != timedelta(0):
        raise ValueError("must be in UTC")
    return value.astimezone(UTC)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class StoredLanguage(_Model):
    code: Code
    name: Annotated[str, Field(min_length=1, max_length=MAX_NAME_CHARACTERS)]
    role: Literal["team", "customer"]


class StoredChange(_Model):
    at: AwareDatetime
    by: UserId | None
    action: Literal["seed", "add", "to_team", "to_customer", "remove"]
    # A history entry may name a code the catalog no longer has; only the list must use it.
    code: Annotated[str, Field(pattern=_CODE)] | None
    role: Literal["team", "customer"] | None

    @model_validator(mode="after")
    def _seed_names_nobody(self) -> "StoredChange":
        _utc(self.at)
        seed = self.action == "seed"
        if seed != (self.by is None) or seed != (self.code is None) or seed != (self.role is None):
            raise ValueError("by, code and role are null exactly for a seed entry")
        return self


class SettingsDocument(_Model):
    """The language settings object (flow specification, Language configuration)."""

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        title="loomit Translator language settings",
    )

    schemaVersion: Literal[1]
    # The count and the codes are checked by `check_list`, so the reason can name them; the
    # schema still states them for people editing by hand.
    languages: Annotated[
        list[StoredLanguage],
        Field(json_schema_extra={"minItems": 1, "maxItems": MAX_CONFIGURED_LANGUAGES}),
    ]
    updatedBy: UserId | None
    updatedAt: AwareDatetime | None
    history: list[StoredChange]

    @field_validator("schemaVersion", mode="before")
    @classmethod
    def _not_a_boolean(cls, value: object) -> object:
        # `true == 1` in Python; the stored value must be the number.
        if isinstance(value, bool):
            raise ValueError("must be the number 1")
        return value

    @model_validator(mode="after")
    def _times_are_utc(self) -> "SettingsDocument":
        if self.updatedAt is not None:
            _utc(self.updatedAt)
        return self


def parse(data: bytes, *, read_language: LanguageCode) -> LanguageList | InvalidReason:
    """Stored bytes to a list with the catalog's names, or why they are not a valid object.

    The caller treats zero bytes or whitespace as an absent object before calling this."""
    if len(data) > MAX_BYTES:
        return "too_large"
    try:
        document = SettingsDocument.model_validate_json(data)
    except ValidationError as error:
        kinds = {item["type"] for item in error.errors(include_input=False, include_url=False)}
        return "json" if kinds & {"json_invalid", "json_type"} else "shape"
    except ValueError:
        return "json"
    list_ = LanguageList(
        languages=tuple(
            ConfiguredLanguage(code=LanguageCode(lang.code), name=lang.name, role=lang.role)
            for lang in document.languages
        ),
        updated_by=document.updatedBy,
        updated_at=document.updatedAt.astimezone(UTC) if document.updatedAt else None,
        history=tuple(
            SettingsChange(
                at=change.at.astimezone(UTC),
                by=change.by,
                action=change.action,
                code=LanguageCode(change.code) if change.code is not None else None,
                role=change.role,
            )
            for change in document.history
        ),
    )
    problem = check_list(list_, read_language=read_language)
    if problem is not None:
        return problem
    return with_catalog_names(list_)


def serialize(list_: LanguageList) -> bytes:
    """The stored format, readable by hand: two-space indent, catalog names, UTC with `Z`."""
    named = with_catalog_names(list_)
    document: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "languages": [
            {"code": lang.code, "name": lang.name, "role": lang.role} for lang in named.languages
        ],
        "updatedBy": named.updated_by,
        "updatedAt": _time(named.updated_at),
        "history": [
            {
                "at": _time(change.at),
                "by": change.by,
                "action": change.action,
                "code": change.code,
                "role": change.role,
            }
            for change in named.history
        ],
    }
    return (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode()


def json_schema() -> dict[str, Any]:
    schema = SettingsDocument.model_json_schema()
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", **schema}


def _time(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
