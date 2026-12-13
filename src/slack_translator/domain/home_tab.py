"""FLOW-12 to FLOW-14 · What the Home tab shows and what its controls may ask (21.8, 21.18).

Pure. Slack hands back the row menu's value and the dialogs' fields on every click, so they are
untrusted input (REQ-19): the parsers accept exactly the SLK-06 shapes and answer None otherwise.
The words for each case live in `delivery/views/home_tab.py`; this module only names the cases.
"""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal, cast

from slack_translator.domain.language_settings import (
    ChangeRequest,
    LanguageList,
    SettingsState,
)
from slack_translator.domain.languages import (
    MAX_CONFIGURED_LANGUAGES,
    SUPPORTED_LANGUAGES,
    LanguageCode,
    Role,
)

ViewKind = Literal["admin", "read_only", "empty"]

# UI-45: the dialog errors decided from memory and cached facts, inside Slack's 3 seconds (D-2).
AddError = Literal["already_listed", "limit_reached", "unknown_language", "reading_language",
                   "not_admin"]  # fmt: skip

# UI-47: one notice per outcome of the acting admin's own change.
NoticeKind = Literal[
    "saved",
    "unchanged",
    "not_saved",  # conflict or unavailable
    "paused",  # not_editable while the stored object is invalid
    "not_set_up",  # not_editable without SETTINGS_URI
    "limit_reached",
    "reading_language",
    "not_listed",  # unknown_language or not_listed
    "not_admin",  # the person's own action was refused: they are not (or no longer) an admin
]

_VERSION: Final = 1
_CODE: Final = re.compile(r"^[a-z]{2}$")
_OPS: Final = frozenset({"to_team", "to_customer", "remove"})
_ROLES: Final = frozenset({"team", "customer"})
ROW_VALUE_LIMIT: Final = 150


@dataclass(frozen=True, slots=True)
class Notice:
    """UI-47: the result of one change, shown only to the person who asked for it. `request` is
    None only for `not_admin`, which names no language."""

    kind: NoticeKind
    request: ChangeRequest | None = None


@dataclass(frozen=True, slots=True)
class HomeTab:
    """Everything a Home tab view is built from. `admin` is the decision-8 role; the controls
    also need `state.editable` (UI-40)."""

    languages: LanguageList
    state: SettingsState
    admin: bool
    read_language: LanguageCode
    notice: Notice | None = None

    @property
    def controls(self) -> bool:
        return self.admin and self.state.editable


@dataclass(frozen=True, slots=True)
class LastChange:
    """UI-48: the newest history entry made from Slack, or None for "no changes yet"."""

    by: str
    action: Literal["add", "to_team", "to_customer", "remove"]
    code: LanguageCode
    role: Role
    at: datetime


def encode_row_value(op: Literal["to_team", "to_customer", "remove"], code: LanguageCode) -> str:
    """SLK-06, version 1: compact JSON, well under Slack's 150 characters."""
    return json.dumps({"v": _VERSION, "op": op, "code": code}, separators=(",", ":"))


def parse_row_value(raw: object) -> ChangeRequest | None:
    """The row menu's value, or None for anything that is not exactly SLK-06 version 1."""
    if not isinstance(raw, str) or len(raw) > ROW_VALUE_LIMIT:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    fields = cast(dict[str, object], data)
    if set(fields) != {"v", "op", "code"}:
        return None
    version, op, code = fields["v"], fields["op"], fields["code"]
    if type(version) is not int or version != _VERSION or op not in _OPS:
        return None
    parsed = parse_code(code)
    if parsed is None:
        return None
    if op == "to_team":
        return ChangeRequest(action="to_team", code=parsed)
    if op == "to_customer":
        return ChangeRequest(action="to_customer", code=parsed)
    return ChangeRequest(action="remove", code=parsed)


def parse_code(raw: object) -> LanguageCode | None:
    """A two-letter code in the shape SLK-06 allows. Whether it is in the catalog is decided
    by `apply_change` (REQ-19), so a tampered code gets its own answer."""
    if not isinstance(raw, str) or not _CODE.fullmatch(raw):
        return None
    return LanguageCode(raw)


def parse_role(raw: object) -> Role | None:
    if raw == "team":
        return "team"
    if raw == "customer":
        return "customer"
    return None


def check_add(
    current: LanguageList, code: LanguageCode, *, read_language: LanguageCode
) -> AddError | None:
    """UI-45 dialog errors, from the list in memory only (D-2). None means close the dialog and
    save in the background. A language already listed with either role is an error here (the
    row menu changes roles), not the silent `unchanged` the store would give. The store runs
    `apply_change` again on the list it writes on top of (REQ-19)."""
    if code not in SUPPORTED_LANGUAGES:
        return "unknown_language"
    if code == read_language:
        return "reading_language"
    if any(lang.code == code for lang in current.languages):
        return "already_listed"
    if len(current.languages) >= MAX_CONFIGURED_LANGUAGES:
        return "limit_reached"
    return None


def last_change(languages: LanguageList) -> LastChange | None:
    """UI-48: the newest history entry, unless it is the seed entry or there is none."""
    if not languages.history:
        return None
    entry = languages.history[-1]
    if entry.action == "seed" or entry.by is None or entry.code is None or entry.role is None:
        return None
    return LastChange(by=entry.by, action=entry.action, code=entry.code, role=entry.role,
                      at=entry.at)  # fmt: skip


def language_name(code: LanguageCode) -> str:
    """Names always come from the catalog (21.10), whatever a hand edit wrote."""
    return SUPPORTED_LANGUAGES.get(code, code)
