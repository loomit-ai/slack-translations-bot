"""IF-06, ADR-009 · A reply is a draft with a version and a state, held behind `DraftStore`.

Pure types and rules. The store adapter lives in `infrastructure/`; the flows in `actions/`.

Also here: the two values Slack hands back to the bot for a draft, SLK-03 (a draft button) and
SLK-04 (the `private_metadata` of the reply dialog). Both are untrusted input (REQ-09, REQ-17):
`parse_*` accepts exactly the schema and nothing else, and its errors never contain the value.
"""

import json
import re
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol, cast

from slack_translator.domain.languages import (
    SUPPORTED_LANGUAGES,
    ConfiguredLanguage,
    LanguageCode,
    Script,
)
from slack_translator.domain.messages import ResponseUrl
from slack_translator.domain.text import neutralize_controls

DraftState = Literal["preparing", "failed", "ready", "sending", "unknown"]
VerificationStatus = Literal["running", "fresh", "failed", "stale"]
Finished = Literal["sent", "cancelled"]
DraftRefusal = Literal["missing", "sent", "cancelled", "not_owner", "stale", "busy", "not_ready"]
Entry = Literal["reply", "command"]
FailureReason = Literal["error", "too_long"]

# UI-22 and the Design spec's bounds: what a member types, and what a translation may be.
MAX_INPUT_CHARS: Final = 3000
MAX_TRANSLATION_CHARS: Final = 12_000

# 20.11 and decision 10 (Federico, 28 Nov 2026): Simplified, when the characters do not decide.
DEFAULT_CHINESE_SCRIPT: Final[Script] = "Hans"

REFUSALS: Final[frozenset[str]] = frozenset(
    {"missing", "sent", "cancelled", "not_owner", "stale", "busy", "not_ready"}
)


@dataclass(slots=True)
class Verification:
    """Decision 6, ADR-013: the member asked to see the reply translated back. Not a state of the
    draft; it never changes what the member may do."""

    version: int  # the draft version it was asked for
    status: VerificationStatus
    text: str | None  # only while status is "fresh"
    # While a new check runs after a failed or stale one, the Send warning of that earlier
    # result stays (Design UI-24, UI-29). An addition to IF-06; display state only.
    earlier: Literal["failed", "stale"] | None = None

    def __repr__(self) -> str:
        return f"Verification(version={self.version}, status={self.status!r})"

    def warning(self) -> Literal["failed", "stale"] | None:
        """The warning Send carries (UI-29): after a failed or stale check, until one succeeds."""
        if self.status in ("failed", "stale"):
            return "failed" if self.status == "failed" else "stale"
        if self.status == "running":
            return self.earlier
        return None


@dataclass(slots=True)
class Draft:
    draft_id: str  # 128 random bits, URL-safe text
    version: int  # 1, then +1 on every accepted change of source or translation
    state: DraftState
    owner_id: str
    entry: Entry
    channel: str
    thread_ts: str | None  # where the reply goes; None means top level (/translate)
    source_ts: str | None  # the message being answered; None for /translate
    preview_in_thread: bool  # true only when the answered message was itself a thread reply
    target: str  # BCP 47: "ko", "zh-Hant"
    source_text: str  # the member's own words
    source_language: LanguageCode | None  # detected locally from source_text; None when unsure
    translated_text: str | None  # already passed through REQ-13
    edited: bool
    verification: Verification | None  # decision 6; None: never asked for
    response_url: ResponseUrl | None  # latest address of the private preview
    touched_at: float  # Clock.now() at the member's last action
    # Why the last preparation failed: drives UI-23's extra sentence. Not in IF-06's listing;
    # it is display state only and never leaves memory.
    failure: FailureReason | None = None

    def __repr__(self) -> str:
        # The member's words never reach a log line or a traceback through a repr.
        return (
            f"Draft(draft_id=[draft], version={self.version}, state={self.state!r}, "
            f"entry={self.entry!r}, preview_in_thread={self.preview_in_thread})"
        )


def verification_seen(draft: Draft) -> Literal["none", "running", "fresh", "failed", "stale"]:
    """What the member had in front of them about verification (`reply.send`, MET-12)."""
    return draft.verification.status if draft.verification is not None else "none"


def outbound_text(draft: Draft) -> str:
    """Decision 7, confirmed: the translation only. The one source of the preview's
    "Message to send" block and of the post, so the two cannot differ."""
    return draft.translated_text or ""


def safe_translation(translated: str, source_text: str) -> str:
    """REQ-13: a Slack control sequence that is not character for character in the member's
    original becomes plain characters. Applied to the model's output and to a member's edit."""
    return neutralize_controls(translated, source=source_text)


class DraftStore(Protocol):
    """Every method is synchronous and atomic: no method waits for anything (ADR-009)."""

    def create(self, draft: Draft) -> None: ...

    def get(self, draft_id: str) -> Draft | Finished | None: ...

    def begin_change(
        self,
        draft_id: str,
        owner_id: str,
        version: int,
        *,
        source_text: str | None = None,
        target: str | None = None,
    ) -> Draft | DraftRefusal:
        """Edit original passes the new words and language: they are stored in the same atomic
        step that raises the version (an addition to IF-06, which has no other way to change
        them). Retry and the meaning-check retry pass neither."""
        ...

    def complete(
        self,
        draft_id: str,
        version: int,
        *,
        state: DraftState,
        translated_text: str | None,
        edited: bool,
        failure: FailureReason | None = None,
        source_language: LanguageCode | None = None,
    ) -> bool:
        """`failure` and `source_language` are additions to IF-06: the language is detected
        after the dialog closed, in the same background work as the translation."""
        ...

    def begin_verification(
        self, draft_id: str, owner_id: str, version: int
    ) -> Draft | DraftRefusal: ...

    def complete_verification(self, draft_id: str, version: int, text: str | None) -> bool: ...

    def claim(
        self,
        draft_id: str,
        owner_id: str,
        version: int,
        from_state: Literal["ready", "unknown"],
    ) -> Draft | DraftRefusal: ...

    def release(self, draft_id: str, to_state: Literal["ready", "unknown"]) -> None: ...

    def finish(self, draft_id: str, outcome: Finished) -> None: ...

    def cancel(self, draft_id: str, owner_id: str) -> Finished | DraftRefusal: ...

    def note_response_url(self, draft_id: str, url: ResponseUrl) -> None: ...

    def owner_of(self, draft_id: str) -> str | None:
        """Whose draft this is or was, while remembered. An addition to IF-06 so a click on a
        finished draft is answered only to its owner (REQ-15)."""
        ...

    def entry_of(self, draft_id: str) -> Entry | None:
        """Reply or command, while remembered, so UI-33 can word a finished draft (F04-1)."""
        ...

    def open_count(self) -> int: ...


def is_refusal(value: object) -> bool:
    return isinstance(value, str) and value in REFUSALS


# --- Targets -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReplyTarget:
    """One option of the reply dialog's language list: its value is the BCP 47 target tag."""

    tag: str
    name: str


def reply_targets(
    languages: Collection[ConfiguredLanguage], chinese_script: Script | None
) -> tuple[ReplyTarget, ...]:
    """The configured customer languages (UI-21). Chinese is one option, already resolved to a
    script: the answered message's when its characters decided, otherwise the default (20.11)."""
    targets: list[ReplyTarget] = []
    for language in languages:
        if language.role != "customer":
            continue
        if language.code == "zh":
            script = chinese_script or DEFAULT_CHINESE_SCRIPT
            label = "Simplified" if script == "Hans" else "Traditional"
            targets.append(ReplyTarget(f"zh-{script}", f"Chinese ({label})"))
        else:
            targets.append(ReplyTarget(str(language.code), language.name))
    return tuple(targets)


def target_name(tag: str, languages: Collection[ConfiguredLanguage]) -> str:
    """The name a member reads for a target tag, with the script for Chinese. A draft keeps its
    language after the language is removed from the list, so the catalog names it then (CR-17)."""
    base, _, script = tag.partition("-")
    if base == "zh":
        return "Chinese (Traditional)" if script == "Hant" else "Chinese (Simplified)"
    configured = next((lang.name for lang in languages if lang.code == base), None)
    return configured or SUPPORTED_LANGUAGES.get(base, tag)


def with_draft_target(targets: tuple[ReplyTarget, ...], tag: str) -> tuple[ReplyTarget, ...]:
    """The dialog's options for an open draft: its own target stays selectable even after its
    language was removed from the list (flow specification: open drafts keep their language)."""
    if any(target.tag == tag for target in targets):
        return targets
    return (*targets, ReplyTarget(tag, target_name(tag, ())))


# --- Validation (UI-22) --------------------------------------------------------------------

InputProblem = Literal["blank", "too_long"]


def input_problem(text: str) -> InputProblem | None:
    """What is wrong with a text the member typed, or `None`. Shared by the reply source and
    the manual translation; the server checks again whatever the dialog allowed."""
    if not text.strip():
        return "blank"
    if len(text) > MAX_INPUT_CHARS:
        return "too_long"
    return None


# --- SLK-03 · draft button value -----------------------------------------------------------

_VERSION: Final = 1
_DRAFT_ID = re.compile(r"^[A-Za-z0-9_-]{22}$")
_CHANNEL = re.compile(r"^[CG][A-Z0-9]{8,}$")
_TS = re.compile(r"^\d{10}\.\d{6}$")
_BUTTON_KEYS: Final = frozenset({"v", "d", "n"})
_METADATA_KEYS: Final = frozenset({"v", "c", "tr", "ts", "pt", "d", "n"})
_MAX_VERSION: Final = 1_000_000


class DraftValueError(ValueError):
    """A draft button value or dialog metadata is not valid. Never contains the value."""


@dataclass(frozen=True, slots=True)
class DraftButton:
    draft_id: str
    version: int


def encode_button(draft_id: str, version: int) -> str:
    return json.dumps({"v": _VERSION, "d": draft_id, "n": version}, separators=(",", ":"))


def parse_button(raw: str) -> DraftButton:
    data = _load(raw, _BUTTON_KEYS)
    draft_id, version = _draft_ref(data, required=True)
    assert draft_id is not None and version is not None
    return DraftButton(draft_id, version)


# --- SLK-04 · private_metadata of the two dialogs ------------------------------------------


@dataclass(frozen=True, slots=True)
class NewReplyMetadata:
    """A new reply: where it goes and what it answers (flow step 13)."""

    channel: str
    thread_ts: str
    source_ts: str
    preview_in_thread: bool


@dataclass(frozen=True, slots=True)
class EditMetadata:
    """Edit original or Edit translation: only the draft. Everything else comes from the store."""

    draft_id: str
    version: int


DialogMetadata = NewReplyMetadata | EditMetadata


def encode_metadata(metadata: DialogMetadata) -> str:
    data: dict[str, object] = {"v": _VERSION}
    if isinstance(metadata, NewReplyMetadata):
        data |= {
            "c": metadata.channel,
            "tr": metadata.thread_ts,
            "ts": metadata.source_ts,
            "pt": metadata.preview_in_thread,
        }
    else:
        data |= {"d": metadata.draft_id, "n": metadata.version}
    return json.dumps(data, separators=(",", ":"))


def parse_metadata(raw: str) -> DialogMetadata:
    data = _load(raw, _METADATA_KEYS)
    draft_id, version = _draft_ref(data, required=False)
    reply_keys = {"c", "tr", "ts", "pt"} & set(data)
    if draft_id is not None and version is not None:
        if reply_keys:
            raise DraftValueError("the dialog metadata has an unexpected shape")
        return EditMetadata(draft_id, version)
    if reply_keys != {"c", "tr", "ts", "pt"}:
        raise DraftValueError("the dialog metadata is missing a field")
    channel = _matching(data["c"], _CHANNEL)
    thread_ts = _matching(data["tr"], _TS)
    source_ts = _matching(data["ts"], _TS)
    in_thread = data["pt"]
    if not isinstance(in_thread, bool):
        raise DraftValueError("the dialog metadata has an invalid field")
    # A thread root is never later than the message it contains; for a top-level message the
    # reply goes into the message's own new thread, so the two are equal.
    if in_thread == (thread_ts == source_ts):
        raise DraftValueError("the dialog metadata has an invalid field")
    return NewReplyMetadata(channel, thread_ts, source_ts, in_thread)


def _load(raw: str, keys: frozenset[str]) -> dict[str, Any]:
    try:
        loaded: object = json.loads(raw)
    except ValueError:
        raise DraftValueError("the value is not JSON") from None
    if not isinstance(loaded, dict):
        raise DraftValueError("the value has an unexpected shape")
    data = cast(dict[str, Any], loaded)
    if set(data) - keys:
        raise DraftValueError("the value has an unexpected shape")
    version = data.get("v")
    if type(version) is not int or version != _VERSION:
        raise DraftValueError("the value has an unsupported version")
    return data


def _draft_ref(data: dict[str, Any], *, required: bool) -> tuple[str | None, int | None]:
    if "d" not in data and "n" not in data and not required:
        return None, None
    if "d" not in data or "n" not in data:
        raise DraftValueError("the value is missing a field")
    draft_id = _matching(data["d"], _DRAFT_ID)
    version = data["n"]
    if type(version) is not int or not 1 <= version <= _MAX_VERSION:
        raise DraftValueError("the value has an invalid field")
    return draft_id, version


def _matching(value: object, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not pattern.match(value):
        raise DraftValueError("the value has an invalid field")
    return value
