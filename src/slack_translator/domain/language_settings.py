"""IF-10 · The language list as stored and changed (ADR-015, 21.3).

Pure: imports only `domain/languages.py`. `apply_change` holds the whole rule set of the flow
specification; `check_list` holds the invariants of a list read from storage. Both return a fixed
refusal code instead of raising, so callers branch on the answer and nothing carries user text.
"""

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Final, Literal

from slack_translator.domain.languages import (
    MAX_CONFIGURED_LANGUAGES,
    SUPPORTED_LANGUAGES,
    ConfiguredLanguage,
    LanguageCode,
    Role,
)

ChangeAction = Literal["seed", "add", "to_team", "to_customer", "remove"]
RequestAction = Literal["add", "to_team", "to_customer", "remove"]
SettingsOrigin = Literal["stored", "seed"]
SettingsHealth = Literal["ok", "unreachable", "invalid", "off"]
RefusalCode = Literal["unknown_language", "reading_language", "limit_reached", "not_listed"]
# Why a stored list breaks an invariant; the `settings.invalid` reasons of 21.12.
ListProblem = Literal["unknown_code", "duplicate_code", "count", "read_language"]

MAX_HISTORY: Final = 50


@dataclass(frozen=True, slots=True)
class SettingsChange:
    """One history entry. `by`, `code` and `role` are None only for `seed`. `role` is the role
    after the change, or the role the language had for `remove`."""

    at: datetime
    by: str | None
    action: ChangeAction
    code: LanguageCode | None
    role: Role | None


@dataclass(frozen=True, slots=True)
class LanguageList:
    languages: tuple[ConfiguredLanguage, ...]
    updated_by: str | None
    updated_at: datetime | None
    history: tuple[SettingsChange, ...]

    @property
    def customer_count(self) -> int:
        return sum(1 for lang in self.languages if lang.role == "customer")


@dataclass(frozen=True, slots=True)
class SettingsState:
    """21.18 (D-4) · Where the list in memory came from and how storage is doing.

    `origin` is `stored` when `current()` is a version read from or written to storage, else
    `seed`. `health`: `ok` after a successful read or write; `unreachable` after a failed read, or
    when the object was absent and the seed could not be written; `invalid` while the stored
    object fails validation; `off` without SETTINGS_URI."""

    origin: SettingsOrigin
    health: SettingsHealth

    @property
    def editable(self) -> bool:
        """A save is tried only when ok or unreachable; invalid and off refuse with no call."""
        return self.health in ("ok", "unreachable")


@dataclass(frozen=True, slots=True)
class ChangeRequest:
    action: RequestAction
    code: LanguageCode
    role: Role | None = None


def seeded_list(seed: tuple[ConfiguredLanguage, ...], *, at: datetime) -> LanguageList:
    """The first stored list (21.6): the seed, nobody named as its author, one `seed` entry."""
    return LanguageList(
        languages=_with_catalog_names(seed),
        updated_by=None,
        updated_at=None,
        history=(SettingsChange(at=at, by=None, action="seed", code=None, role=None),),
    )


def apply_change(
    current: LanguageList,
    request: ChangeRequest,
    *,
    read_language: LanguageCode,
    by: str,
    at: datetime,
) -> LanguageList | RefusalCode | None:
    """The whole rule set, in the contract's order. None means the end state already holds (the
    language is already there with that role, or already gone): nothing to write."""
    code = request.code
    if code not in SUPPORTED_LANGUAGES:
        return "unknown_language"
    if code == read_language:
        return "reading_language"
    listed = next((lang for lang in current.languages if lang.code == code), None)

    if request.action == "add":
        role: Role = request.role or "customer"
        if listed is not None:
            # A listed language is "already listed" whatever its role; the row menu changes roles.
            return None
        if len(current.languages) >= MAX_CONFIGURED_LANGUAGES:
            return "limit_reached"
        added = ConfiguredLanguage(code=code, name=SUPPORTED_LANGUAGES[code], role=role)
        return _changed(current, (*current.languages, added), by, at, "add", code, role)

    if request.action == "remove":
        if listed is None:
            return None
        kept = tuple(lang for lang in current.languages if lang.code != code)
        return _changed(current, kept, by, at, "remove", code, listed.role)

    target: Role = "team" if request.action == "to_team" else "customer"
    if listed is None:
        return "not_listed"
    if listed.role == target:
        return None
    moved = tuple(
        replace(lang, role=target) if lang.code == code else lang for lang in current.languages
    )
    return _changed(current, moved, by, at, request.action, code, target)


def check_list(list_: LanguageList, *, read_language: LanguageCode) -> ListProblem | None:
    """Invariants for a list read from storage: every code in the catalog, codes unique, 1 to 20
    entries, the reading language present with role team. The answer names the broken one."""
    codes = [lang.code for lang in list_.languages]
    if any(code not in SUPPORTED_LANGUAGES for code in codes):
        return "unknown_code"
    if len(set(codes)) != len(codes):
        return "duplicate_code"
    if not 1 <= len(codes) <= MAX_CONFIGURED_LANGUAGES:
        return "count"
    if not any(lang.code == read_language and lang.role == "team" for lang in list_.languages):
        return "read_language"
    return None


def with_catalog_names(list_: LanguageList) -> LanguageList:
    """The catalog's names replace hand-written ones: the bot shows and writes back its own."""
    return replace(list_, languages=_with_catalog_names(list_.languages))


def _with_catalog_names(
    languages: tuple[ConfiguredLanguage, ...],
) -> tuple[ConfiguredLanguage, ...]:
    return tuple(
        replace(lang, name=SUPPORTED_LANGUAGES.get(lang.code, lang.name)) for lang in languages
    )


def _changed(
    current: LanguageList,
    languages: tuple[ConfiguredLanguage, ...],
    by: str,
    at: datetime,
    action: ChangeAction,
    code: LanguageCode,
    role: Role,
) -> LanguageList:
    entry = SettingsChange(at=at, by=by, action=action, code=code, role=role)
    history = (*current.history, entry)[-MAX_HISTORY:]
    return LanguageList(
        languages=_with_catalog_names(languages),
        updated_by=by,
        updated_at=at,
        history=history,
    )
