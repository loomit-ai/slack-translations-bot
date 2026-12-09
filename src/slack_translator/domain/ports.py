"""The ports (IF-02, IF-03, IF-05 and the test seams of section 12).

Adapters in `infrastructure/` implement them; `actions/` receive them by injection from
`delivery/`. This module is the shared contract between the developers: a change here needs the
Project lead's agreement.
"""

from collections.abc import Sequence
from typing import Literal, Protocol

from slack_translator.domain.detection import Detection
from slack_translator.domain.errors import FailureDetail, ModelCallRecord
from slack_translator.domain.home_tab import AddError, HomeTab, ViewKind
from slack_translator.domain.language_settings import (
    ChangeRequest,
    LanguageList,
    ListProblem,
    RefusalCode,
    RequestAction,
    SettingsHealth,
    SettingsState,
)
from slack_translator.domain.languages import LanguageCandidate, LanguageCode, Role
from slack_translator.domain.messages import (
    MessageRef,
    OfferRequest,
    PrivateMessage,
    ReadOutcome,
    ResponseUrl,
    SourceMessage,
    UserFacts,
)
from slack_translator.domain.tokens import UserToken

Entry = Literal["shortcut", "offer", "retry", "reply", "command", "home"]
AckKind = Literal["shortcut", "action"]
RefusalReason = Literal["workspace", "guest", "email_domain", "unverified", "channel", "not_owner"]
DropReason = Literal["not_allowlisted", "subtype", "bot", "empty", "too_short", "duplicate"]
ClassifyResult = Literal["customer", "team", "other", "low_confidence", "error"]
TranslateOutcome = Literal[
    "shown",
    "already_read_language",
    "message_unavailable",
    "nothing_to_translate",
    "failed",
    "delivery_failed",
]
TraceStep = Literal[
    "received",
    "member_checked",
    "channel_checked",
    "admitted",
    "source_read",
    "accepted",
    "detection_decided",
    "progress_shown",
    "retry_waited",
    "retry_note_shown",
    "output_checked",
    "delivered_via",
    "offers_selected",
    "rate_limit_waited",
    "draft_changed",
    "token_checked",
    "send_decided",
    "posted",
    "verified",
]
OfferOutcome = Literal["sent", "failed", "expired"]
# Who wrote the message an offer is about, for the 0.2 review of decision 1.
AuthorKind = Literal["x3m_member", "outside", "unverified"]
SlackCallOutcome = Literal["ok", "rate_limited", "error", "timeout"]
PublishOutcome = Literal["ok", "rate_limited", "failed"]
# IF-11 · how a settings change ended. The refusal codes are `apply_change`'s.
ChangeOutcome = (
    Literal["saved", "unchanged", "conflict", "unavailable", "not_editable"] | RefusalCode
)
SettingsSource = Literal["startup", "refresh", "conflict", "change"]
SettingsReadOutcome = Literal["loaded", "unchanged", "seeded", "invalid", "error"]
SettingsInvalidReason = ListProblem | Literal["json", "shape", "too_large"]


class LanguageClassifier(Protocol):
    """IF-02. Same text and configuration give the same result; no side effects.

    `text` is the cleaned text. A result outside `candidates` is returned as `other`.
    Failure raises `ModelError` with category `timeout` or `invalid_response`. It never guesses.
    """

    async def detect(self, text: str, candidates: Sequence[LanguageCandidate]) -> Detection: ...


class Translator(Protocol):
    """IF-03. `target_language` is a BCP 47 tag such as `en`, `ko` or `zh-Hans`.

    Raises `ModelError` on failure. Retrying is not the adapter's job: the action makes the one
    retry (`domain/retry.py`).
    """

    async def translate(
        self,
        text: str,
        target_language: str,
        source_language_hint: LanguageCode | None = None,
    ) -> str: ...


class PrivateResponder(Protocol):
    """IF-05 and ADR-006: the only way the bot shows anything.

    There is deliberately no method that posts to a channel.
    """

    async def via_response_url(
        self,
        url: ResponseUrl,
        message: PrivateMessage,
        mode: Literal["new", "replace", "delete"],
        thread_ts: str | None = None,
    ) -> None: ...

    async def ephemeral(
        self,
        channel: str,
        user: str,
        message: PrivateMessage,
        thread_ts: str | None = None,
    ) -> None: ...

    async def open_modal(self, trigger_id: str, view: dict[str, object]) -> None: ...


class MessageReader(Protocol):
    """IF-05. Returns exactly the message asked for, or `None` when it cannot be read."""

    async def fetch(self, ref: MessageRef) -> SourceMessage | None: ...


class MemberDirectory(Protocol):
    """IF-05. Lookups are cached by the adapter."""

    async def user_facts(self, user_id: str, *, fresh: bool = False) -> UserFacts | None:
        """`fresh=True` skips the cache and refreshes it with the answer (IF-12): every
        settings change looks the person up again (REQ-18)."""
        ...

    def is_cached(self, user_id: str) -> bool:
        """Whether `user_facts` would answer from memory. Only for the debug trace (LOG-04)."""
        ...

    async def channel_members(self, channel_id: str) -> Sequence[str]: ...


class OfferSender(Protocol):
    """FLOW-02 step 5: one private offer per eligible member of the channel.

    Never raises: every failure is counted and ends in silence for that member. It can take up to
    the 60-second cut-off plus any rate-limit wait, so the caller starts it as background work
    and does not wait for it inside an event handler.
    """

    async def send(self, request: OfferRequest) -> None: ...


class ServedChannels(Protocol):
    """Decision 25 / CR-11: a channel is served when the bot is a member of it.

    `is_served` asks Slack and remembers the answer (yes for 10 minutes, no for 60 seconds); an
    error or a channel Slack will not show means "not served" and is not remembered.
    `note_event_from` records that an event arrived from the channel, which proves the bot is in
    it. `forget` drops a channel the bot has left.
    """

    async def is_served(self, channel_id: str) -> bool: ...

    def is_remembered(self, channel_id: str) -> bool:
        """Whether `is_served` would answer from memory. Only for the debug trace (LOG-04)."""
        ...

    def note_event_from(self, channel_id: str) -> None: ...

    def forget(self, channel_id: str) -> None: ...


class ReadPresenter(Protocol):
    """Turns an outcome into the private message for it (Design UI-03 to UI-09, UI-18)."""

    def present(self, outcome: ReadOutcome) -> PrivateMessage: ...


class Clock(Protocol):
    """TS-06. Everything that depends on time uses this, so tests can control it."""

    def now(self) -> float:
        """Seconds on a monotonic clock."""
        ...

    async def sleep(self, seconds: float) -> None: ...


class Telemetry(Protocol):
    """ADR-008 and LOG-01. One typed method per log event; none can carry message text.

    An implementation writes the JSON log line and updates the counters (MET-01 to MET-09) in
    the same call. Slack identifiers are plain strings; they are never counter labels.
    """

    def startup_ready(self) -> None: ...

    def startup_channel_not_member(self, *, channel_id: str) -> None: ...

    def shutdown(self) -> None: ...

    def trace(
        self,
        step: TraceStep,
        *,
        correlation_id: str | None = None,
        entry: Entry | None = None,
        channel_id: str | None = None,
        message_ts: str | None = None,
        thread_ts: str | None = None,
        slack_event_id: str | None = None,
        language: str | None = None,
        script: str | None = None,
        confidence: float | None = None,
        attempt: int | None = None,
        latency_ms: int | None = None,
        input_chars: int | None = None,
        outcome: str | None = None,
        error_category: str | None = None,
        refusal_reason: RefusalReason | None = None,
        recipient_count: int | None = None,
        author_kind: AuthorKind | None = None,
        slack_method: str | None = None,
    ) -> None:
        """LOG-04: one step of a flow, written only at DEBUG. One named parameter per allowed
        field and no catch-all: a person ID or a text cannot be passed in by mistake. Callers pass
        only values they already hold. A trace never changes a counter."""
        ...

    def startup_serving(self, *, channel_count: int) -> None: ...

    def startup_posting_off(self, *, missing: Sequence[str]) -> None:
        """B-01: posting as a member is off (no token store). `missing` holds setting names
        only, never values."""
        ...

    def channel_changed(
        self, *, change: Literal["joined", "left"], channel_id: str, user_id: str | None
    ) -> None: ...

    def request_refused(
        self,
        *,
        reason: RefusalReason,
        entry: Entry,
        correlation_id: str,
        team_id: str | None,
        channel_id: str | None,
    ) -> None:
        """`channel_id` is None for the Home tab, which has no channel (entry `home`)."""
        ...

    def event_dropped(
        self,
        *,
        reason: DropReason,
        slack_event_id: str | None,
        channel_id: str | None,
    ) -> None: ...

    def classify_completed(
        self,
        *,
        language: str,
        result: ClassifyResult,
        confidence: float | None,
        script: str | None,
        entry: Entry | None,
        correlation_id: str,
        channel_id: str | None,
    ) -> None: ...

    def offer_finished(
        self,
        *,
        correlation_id: str,
        channel_id: str,
        message_ts: str,
        sent: int,
        failed: int,
        expired: int,
        author_kind: AuthorKind,
    ) -> None: ...

    def translate_requested(
        self,
        *,
        entry: Entry,
        correlation_id: str,
        team_id: str | None,
        channel_id: str,
        user_id: str,
        message_ts: str,
        thread_ts: str | None,
    ) -> None: ...

    def model_call(self, record: ModelCallRecord, *, correlation_id: str | None = None) -> None: ...

    def translate_completed(
        self,
        *,
        entry: Entry,
        outcome: TranslateOutcome,
        correlation_id: str,
        target_language: str | None,
        language: str | None,
    ) -> None: ...

    def slack_call(
        self,
        *,
        method: str,
        outcome: SlackCallOutcome,
        slack_error: str | None = None,
        correlation_id: str | None = None,
    ) -> None: ...

    def ack_observed(self, *, kind: AckKind, seconds: float) -> None: ...

    def internal_error(self, *, exception_type: str, correlation_id: str | None) -> None: ...

    def token_store_call(
        self,
        *,
        operation: Literal["read", "write"],
        outcome: Literal["ok", "conflict", "error"],
        error_category: str | None = None,
        detail: FailureDetail | None = None,
    ) -> None:
        """MET-14, and the `token_store.failed` line when the outcome is `error`. `detail` is
        logged only with LOG_ERROR_DETAIL on."""
        ...

    def tokens_stored(self, *, count: int) -> None:
        """MET-15 gauge: how many members have a stored token."""
        ...

    def drafts_open(self, *, count: int) -> None:
        """MET-15 gauge: unsent drafts in memory (CR-14)."""
        ...

    def token_changed(
        self,
        *,
        outcome: Literal["stored", "deleted"],
        reason: Literal["authorized", "revoked", "uninstalled", "refused_on_send", "not_member"],
        user_id: str | None,
    ) -> None:
        """The `token.changed` line. The caller says why; the store does not know. `user_id` is
        None when every token went at once (`uninstalled`)."""
        ...

    def oauth_finished(
        self,
        *,
        outcome: Literal[
            "stored",
            "cancelled",
            "bad_state",
            "user_mismatch",
            "team_mismatch",
            "not_member",
            "exchange_failed",
            "store_failed",
        ],
        user_id: str | None,
        slack_error: str | None = None,
        detail: FailureDetail | None = None,
    ) -> None:
        """MET-13 and the `oauth.finished` line. `user_id` only when the state verified.
        `slack_error` is Slack's code for a refused exchange; `detail` is logged only with
        LOG_ERROR_DETAIL on (B-01 M1)."""
        ...

    def startup_settings_off(self) -> None:
        """`startup.settings_off`: no SETTINGS_URI, so the seed serves the whole run (21.5)."""
        ...

    def settings_read(self, *, source: SettingsSource, outcome: SettingsReadOutcome) -> None:
        """MET-18: one read of the settings object, by what it found."""
        ...

    def settings_loaded(
        self, *, source: SettingsSource, seeded: bool, languages: Sequence[Role]
    ) -> None:
        """`settings.loaded` and the MET-19 gauge: memory now holds a list with these roles."""
        ...

    def settings_invalid(self, *, source: SettingsSource, reason: SettingsInvalidReason) -> None:
        """`settings.invalid`, once per stored version. `reason` only with LOG_ERROR_DETAIL on."""
        ...

    def settings_unavailable(
        self, *, source: SettingsSource, detail: FailureDetail | None = None
    ) -> None:
        """`settings.unavailable`, once when an outage starts."""
        ...

    def settings_changed(
        self,
        *,
        correlation_id: str | None,
        action: RequestAction,
        language: str,
        role: Role | None,
        outcome: ChangeOutcome | Literal["not_admin"],
        attempts: int,
        health: SettingsHealth | None = None,
    ) -> None:
        """`settings.changed` and MET-17: exactly one per change call (21.7). Never a user ID.
        `health` is passed with `not_editable` and logged only with LOG_ERROR_DETAIL on (21.18)."""
        ...

    def home_published(
        self,
        *,
        view: ViewKind,
        outcome: PublishOutcome,
        slack_error: str | None = None,
    ) -> None:
        """`home.published` and MET-20: one `views.publish` ended (21.8, D-3)."""
        ...

    def reply_previewed(
        self,
        *,
        entry: Literal["reply", "command"],
        outcome: Literal["ready", "failed"],
        target_language: str,
        edited: bool,
        channel_id: str,
    ) -> None:
        """`reply.previewed` and MET-11: a draft reached `ready` or `failed`."""
        ...

    def reply_verified(
        self,
        *,
        outcome: Literal["shown", "failed", "dropped", "busy"],
        entry: Literal["reply", "command"],
        language: str | None,
        target_language: str,
        edited: bool,
        channel_id: str,
    ) -> None:
        """`reply.verified` and MET-16: a Verify translation click ended (decision 6)."""
        ...

    def reply_send(
        self,
        *,
        outcome: Literal[
            "posted",
            "rejected",
            "unknown",
            "auth_required",
            "stale",
            "busy",
            "unavailable",
            "not_owner",
            "store_error",
            "posting_disabled",
        ],
        edited: bool,
        verification: Literal["none", "running", "fresh", "failed", "stale"],
        entry: Literal["reply", "command"],
        channel_id: str | None,
        user_id: str | None,
        message_ts: str | None,
        slack_error: str | None,
        detail: FailureDetail | None = None,
    ) -> None:
        """`reply.send` and MET-12: a Send or Send again ended. `user_id` is on purpose: a post in
        someone's name must be attributable (20.12). `detail` is logged only with
        LOG_ERROR_DETAIL on."""
        ...


class LanguageSettings(Protocol):
    """IF-11 · The configured languages (ADR-015). Every request reads `current()` once, at its
    start, and keeps that snapshot to the end (CR-17)."""

    def current(self) -> LanguageList:
        """Memory only. Never waits, never raises."""
        ...

    def state(self) -> SettingsState:
        """Memory only (21.18, D-4): the list's origin and the storage's health."""
        ...

    async def change(
        self, request: ChangeRequest, *, by: str, correlation_id: str | None = None
    ) -> ChangeOutcome: ...


class HomeTabPublisher(Protocol):
    """FLOW-12 · `views.publish` for one person. Never raises: the answer says how it went and
    carries Slack's error code when Slack gave one (21.8, `home.published`)."""

    async def publish_home(
        self, user_id: str, view: dict[str, object]
    ) -> tuple[PublishOutcome, str | None]: ...


class SettingsPresenter(Protocol):
    """The Designer's blocks for the Home tab and its dialogs (UI-41 to UI-50)."""

    def home(self, tab: HomeTab) -> dict[str, object]: ...

    def empty_home(self) -> dict[str, object]:
        """D-3: one blank section, naming nothing."""
        ...

    def add_dialog(self, languages: LanguageList) -> dict[str, object]: ...

    def remove_dialog(self, languages: LanguageList, code: LanguageCode) -> dict[str, object]: ...

    def add_errors(self, error: AddError, code: LanguageCode | None) -> dict[str, str]:
        """UI-45: `response_action: "errors"` keyed by the language block."""
        ...


class UserTokenStore(Protocol):
    """IF-07. `get` and `put` raise `TokenStoreUnavailable`; so do `delete` and `delete_all`,
    because a token that could not be removed must not look removed."""

    async def get(self, user_id: str) -> UserToken | None: ...

    async def put(self, user_id: str, token: UserToken) -> None: ...

    async def delete(self, user_id: str) -> None: ...

    async def delete_all(self) -> None: ...
