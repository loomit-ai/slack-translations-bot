"""ADR-008, LOG-01 to LOG-03 and MET-01 to MET-09 · JSON log lines and Prometheus counters.

One typed method per log event (the `Telemetry` port). Each writes at most one JSON line, built
only from the LOG-01 field list, and updates the counters in the same call. No method takes free
text: values that could hold message text are enumerations, and free-form strings (identifiers,
Slack error codes, exception names, language tags) must match a short pattern or they are left
out of the line. Counters live in an injected registry, so nothing is global.
"""

import json
import logging
import re
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from math import isfinite
from typing import Any, Final, Literal, get_args

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

from slack_translator.domain.call_context import current_correlation_id
from slack_translator.domain.errors import (
    PROVIDER_ERRORS,
    ErrorCategory,
    FailureDetail,
    ModelCallRecord,
    ModelErrorCategory,
)
from slack_translator.domain.language_settings import RequestAction
from slack_translator.domain.languages import SUPPORTED_LANGUAGES, Role
from slack_translator.domain.ports import (
    AckKind,
    AuthorKind,
    ChangeOutcome,
    ClassifyResult,
    DropReason,
    Entry,
    RefusalReason,
    SettingsHealth,
    SettingsInvalidReason,
    SettingsReadOutcome,
    SettingsSource,
    SlackCallOutcome,
    TraceStep,
    TranslateOutcome,
)

LogSink = Callable[[str], None]

# LOG-01. Anything outside this list is a bug in this module and raises.
ALLOWED_LOG_FIELDS: Final = frozenset(
    {
        "ts", "level", "event", "app_env", "version", "correlation_id", "slack_event_id",
        "team_id", "channel_id", "user_id", "message_ts", "thread_ts", "entry", "language",
        "script", "confidence", "target_language", "operation", "provider", "model",
        "prompt_version", "attempt", "latency_ms", "input_chars", "prompt_tokens",
        "completion_tokens", "outcome", "error_category", "http_status", "slack_method",
        "slack_error", "drop_reason", "recipient_count", "exception_type", "refusal_reason",
        "author_kind", "logger", "channel_count", "step", "provider_error", "token_reason",
        "edited", "verification", "missing_settings", "component", "backend", "object_exists",
        "source", "seeded", "language_count", "customer_count", "action", "role", "attempts",
        "invalid_reason", "health", "view",
    }
)  # fmt: skip

# B-01 · fields only LOG_ERROR_DETAIL adds, on failure lines only.
DETAIL_ONLY_FIELDS: Final = frozenset(
    {"component", "backend", "object_exists", "invalid_reason", "health"}
)
_COMPONENTS: Final = frozenset({"token_store", "translator", "classifier", "slack", "settings"})
# CR-15: the part a model call belongs to, by its operation.
_MODEL_COMPONENT: Final = {"detect": "classifier", "translate": "translator"}
# B-01 M1: the part each failed authorization outcome points at.
_OAUTH_FAILURE_COMPONENT: Final[dict[str, str]] = {
    "exchange_failed": "slack",
    "store_failed": "token_store",
}
_BACKENDS: Final = frozenset({"file", "s3"})
# The settings a startup line may name (never their values).
POSTING_SETTINGS: Final = (
    "TOKENS_URI",
    "SLACK_CLIENT_ID",
    "SLACK_CLIENT_SECRET",
    "OAUTH_REDIRECT_URL",
    "OAUTH_STATE_SECRET",
)

# 21.12 · the closed sets the settings events may carry
_SETTINGS_SOURCES: Final = frozenset({"startup", "refresh", "conflict", "change"})
_SETTINGS_READ_OUTCOMES: Final = frozenset({"loaded", "unchanged", "seeded", "invalid", "error"})
_SETTINGS_INVALID_REASONS: Final = frozenset(
    {"json", "shape", "unknown_code", "duplicate_code", "read_language", "count", "too_large"}
)
_SETTINGS_ACTIONS: Final = frozenset({"add", "to_team", "to_customer", "remove"})
_SETTINGS_CHANGE_OUTCOMES: Final = frozenset(
    {
        "saved", "unchanged", "conflict", "unavailable", "not_editable", "not_admin",
        "unknown_language", "reading_language", "limit_reached", "not_listed",
    }
)  # fmt: skip
_ROLES: Final = frozenset({"team", "customer"})
_HEALTH: Final = frozenset({"ok", "unreachable", "invalid", "off"})

# LOG-03
THIRD_PARTY_LOGGERS: Final = ("slack_bolt", "slack_sdk", "aiohttp", "httpx", "httpcore")

_LEVELS: Final = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40}

_OAUTH_OUTCOMES: Final = frozenset(
    {
        "stored",
        "cancelled",
        "bad_state",
        "user_mismatch",
        "team_mismatch",
        "not_member",
        "exchange_failed",
        "store_failed",
    }
)
_TOKEN_REASONS: Final = frozenset(
    {"authorized", "revoked", "uninstalled", "refused_on_send", "not_member"}
)
_IDENTIFIER: Final = re.compile(r"[A-Za-z0-9._:-]{1,64}")
_LANGUAGE_TAG: Final = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")
_SLACK_ERROR: Final = re.compile(r"[a-z0-9_.:-]{1,80}")
_EXCEPTION_NAME: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,99}")
_SCRIPTS: Final = frozenset({"Hans", "Hant"})

_MODEL_BUCKETS: Final = (0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 30, 60)
_ACK_BUCKETS: Final = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5)

# LOG-04: what a trace line may carry besides its step, and the outcomes each step may use.
_TRACE_OUTCOMES: Final[dict[str, frozenset[str]]] = {
    "member_checked": frozenset({"cache", "lookup", "payload"}),
    "channel_checked": frozenset({"cache", "lookup", "list"}),
    "source_read": frozenset({"payload", "fetched", "missing"}),
    "detection_decided": frozenset(
        {"already_read", "hinted", "unhinted", "from_offer", "offer", "no_offer"}
    ),
    "progress_shown": frozenset({"shown", "skipped", "failed"}),
    "retry_note_shown": frozenset({"shown", "skipped", "failed"}),
    "output_checked": frozenset({"unchanged", "escaped"}),
    "delivered_via": frozenset({"ok", "fallback_ok", "failed"}),
    "draft_changed": frozenset({"created", "changed", "prepared", "cancelled"}),
    "token_checked": frozenset({"present", "absent", "store_error"}),
    "send_decided": frozenset({"claimed", "stale", "busy", "unavailable", "not_owner"}),
    "posted": frozenset({"posted", "rejected", "auth_invalid", "unknown"}),
    "verified": frozenset({"shown", "failed", "dropped", "busy"}),
}
_TRACE_STEPS: Final = frozenset(get_args(TraceStep))
_ENTRIES: Final = frozenset({"shortcut", "offer", "retry", "reply", "command", "home"})
_HOME_VIEWS: Final = frozenset({"admin", "read_only", "empty"})
_PUBLISH_OUTCOMES: Final = frozenset({"ok", "rate_limited", "failed"})
_REPLY_ENTRIES: Final = frozenset({"reply", "command"})
_PREVIEW_OUTCOMES: Final = frozenset({"ready", "failed"})
_VERIFY_OUTCOMES: Final = frozenset({"shown", "failed", "dropped", "busy"})
_SEND_OUTCOMES: Final = frozenset(
    {
        "posted", "rejected", "unknown", "auth_required", "stale", "busy", "unavailable",
        "not_owner", "store_error", "posting_disabled",
    }
)  # fmt: skip
# B-01 · the part each failed Send outcome points at, with LOG_ERROR_DETAIL on.
_SEND_FAILURE_COMPONENT: Final[dict[str, str]] = {
    "rejected": "slack",
    "unknown": "slack",
    "store_error": "token_store",
    "posting_disabled": "settings",
}
_VERIFICATIONS: Final = frozenset({"none", "running", "fresh", "failed", "stale"})
_AUTHOR_KINDS: Final = frozenset({"x3m_member", "outside", "unverified"})
_ERROR_CATEGORY_OF_REFUSAL: Final[dict[str, ErrorCategory]] = {
    "workspace": ErrorCategory.REFUSED_WORKSPACE,
    "guest": ErrorCategory.REFUSED_WORKSPACE,
    "email_domain": ErrorCategory.REFUSED_WORKSPACE,
    "unverified": ErrorCategory.REFUSED_WORKSPACE,
    "channel": ErrorCategory.REFUSED_CHANNEL,
    # Someone else's draft (REQ-15, CR-12): a verified member, so not ERR-01.
    "not_owner": ErrorCategory.REFUSED_NOT_OWNER,
}


_REFUSAL_REASONS: Final = frozenset(_ERROR_CATEGORY_OF_REFUSAL)
_ERROR_CATEGORIES: Final = frozenset(c.value for c in ErrorCategory) | frozenset(
    c.value for c in ModelErrorCategory
)


def _stdout(line: str) -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _identifier(value: str | None) -> str | None:
    return value if value is not None and _IDENTIFIER.fullmatch(value) else None


def _language(value: str | None) -> str:
    """A language code Lingua knows, or `other`. Keeps log values and label values bounded."""
    return value if value is not None and value in SUPPORTED_LANGUAGES else "other"


def _language_tag(value: str | None) -> str | None:
    return value if value is not None and _LANGUAGE_TAG.fullmatch(value) else None


def _count(value: int | None) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _confidence(value: float | None) -> float | None:
    if value is None or not isfinite(value):
        return None
    return round(min(max(value, 0.0), 1.0), 6)


class LogTelemetry:
    """The `Telemetry` port: JSON lines on standard output and Prometheus counters.

    `registry` is what `/metrics` exposes. `sink` takes one finished JSON line (tests pass
    `list.append`). `log_level` is CFG-14: it filters lines, never counters.
    """

    def __init__(
        self,
        *,
        app_env: str,
        version: str,
        log_level: str = "INFO",
        registry: CollectorRegistry | None = None,
        sink: LogSink | None = None,
        now: Callable[[], datetime] = _utc_now,
        error_detail: bool = False,
    ) -> None:
        self.registry = registry if registry is not None else CollectorRegistry()
        self._app_env = app_env
        self._error_detail = error_detail  # B-01 · LOG_ERROR_DETAIL
        self._version = version
        self._threshold = _LEVELS[log_level]
        self._sink = sink if sink is not None else _stdout
        self._now = now

        reg = self.registry
        call_labels = ["operation", "provider", "model", "purpose", "outcome"]
        self._classified = Counter(
            "translator_messages_classified_total",
            "Messages classified, by language and result",
            ["language", "result"],
            registry=reg,
        )
        self._dropped = Counter(
            "translator_events_dropped_total", "Message events dropped", ["reason"], registry=reg
        )
        self._requested = Counter(
            "translator_translations_requested_total",
            "Translations requested",
            ["entry"],
            registry=reg,
        )
        self._completed = Counter(
            "translator_translations_completed_total",
            "Translations that ended, by outcome",
            ["entry", "outcome"],
            registry=reg,
        )
        self._model_calls = Counter(
            "translator_model_calls_total",
            "Model calls",
            [*call_labels, "provider_error"],
            registry=reg,
        )
        self._model_seconds = Histogram(
            "translator_model_call_seconds",
            "Model call latency",
            call_labels,
            buckets=_MODEL_BUCKETS,
            registry=reg,
        )
        self._model_tokens = Counter(
            "translator_model_tokens_total",
            "Tokens reported by the model provider",
            [*call_labels, "kind"],
            registry=reg,
        )
        self._offers = Counter(
            "translator_offers_total",
            "Private offers, by outcome and by who wrote the message",
            ["outcome", "author_kind"],
            registry=reg,
        )
        self._slack_calls = Counter(
            "translator_slack_calls_total",
            "Slack Web API calls",
            ["method", "outcome"],
            registry=reg,
        )
        self._refused = Counter(
            "translator_requests_refused_total",
            "Requests refused at the boundary",
            ["reason"],
            registry=reg,
        )
        self._channel_changes = Counter(
            "translator_channel_changes_total",
            "The bot being added to or removed from a channel",
            ["change"],
            registry=reg,
        )
        self._oauth = Counter(
            "translator_oauth_total",
            "Authorization callbacks that ended, by outcome",
            ["outcome"],
            registry=reg,
        )
        self._token_store = Counter(
            "translator_token_store_total",
            "Reads and writes of the members' tokens object",
            ["operation", "outcome"],
            registry=reg,
        )
        self._previews = Counter(
            "translator_previews_total",
            "Reply previews shown (MET-11)",
            ["entry", "outcome"],
            registry=reg,
        )
        self._replies = Counter(
            "translator_replies_total",
            "Sends of a reply in a member's name, by outcome (MET-12)",
            ["entry", "outcome", "edited", "verification"],
            registry=reg,
        )
        self._drafts_open = Gauge(
            "translator_drafts_open",
            "Unsent drafts held in memory (MET-15)",
            registry=reg,
        )
        self._verifications = Counter(
            "translator_verifications_total",
            "Verify translation clicks, by outcome (MET-16)",
            ["outcome"],
            registry=reg,
        )
        self._tokens_stored = Gauge(
            "translator_tokens_stored",
            "Members with a stored token",
            registry=reg,
        )
        self._settings_changes = Counter(
            "translator_settings_changes_total",
            "Language settings changes, by action and outcome (MET-17)",
            ["action", "outcome"],
            registry=reg,
        )
        self._settings_reads = Counter(
            "translator_settings_reads_total",
            "Reads of the language settings object, by source and outcome (MET-18)",
            ["source", "outcome"],
            registry=reg,
        )
        self._settings_languages = Gauge(
            "translator_settings_languages",
            "Configured languages in memory, by role (MET-19)",
            ["role"],
            registry=reg,
        )
        self._home_publishes = Counter(
            "translator_home_publishes_total",
            "Home tab views published, by view and outcome (MET-20)",
            ["view", "outcome"],
            registry=reg,
        )
        self._ack = Histogram(
            "translator_ack_seconds",
            "Time to acknowledge a Slack interaction",
            ["kind"],
            buckets=_ACK_BUCKETS,
            registry=reg,
        )

    def guard_third_party_loggers(self) -> None:
        """LOG-03: hold the Slack, aiohttp and httpx loggers at WARNING and replace their text.

        Their records become `third_party.log` lines with level, the library's logger name (from
        the fixed list above) and exception class only, never the library's own message.
        """
        handler = _ThirdPartyHandler(self)
        for name in THIRD_PARTY_LOGGERS:
            logger = logging.getLogger(name)
            logger.setLevel(logging.WARNING)
            logger.handlers = [handler]
            logger.propagate = False

    # Startup and shutdown

    def startup_ready(self) -> None:
        self._emit("startup.ready", "INFO")

    def startup_channel_not_member(self, *, channel_id: str) -> None:
        self._emit("startup.channel_not_member", "WARNING", channel_id=_identifier(channel_id))

    def shutdown(self) -> None:
        self._emit("shutdown", "INFO")

    def startup_serving(self, *, channel_count: int) -> None:
        self._emit("startup.serving", "INFO", channel_count=max(channel_count, 0))

    def startup_posting_off(self, *, missing: Sequence[str]) -> None:
        """B-01: one line at startup when posting as a member is off."""
        self._emit(
            "startup.posting_off",
            "WARNING",
            missing_settings=[name for name in missing if name in POSTING_SETTINGS] or None,
        )

    # Language settings (21.12)

    def startup_settings_off(self) -> None:
        self._emit("startup.settings_off", "WARNING", missing_settings=["SETTINGS_URI"])

    def settings_read(self, *, source: SettingsSource, outcome: SettingsReadOutcome) -> None:
        self._settings_reads.labels(
            source if source in _SETTINGS_SOURCES else "other",
            outcome if outcome in _SETTINGS_READ_OUTCOMES else "other",
        ).inc()

    def settings_loaded(
        self, *, source: SettingsSource, seeded: bool, languages: Sequence[Role]
    ) -> None:
        team = sum(1 for role in languages if role == "team")
        customer = sum(1 for role in languages if role == "customer")
        self._settings_languages.labels("team").set(team)
        self._settings_languages.labels("customer").set(customer)
        self._emit(
            "settings.loaded",
            "INFO",
            source=source if source in _SETTINGS_SOURCES else None,
            seeded=bool(seeded),
            language_count=team + customer,
            customer_count=customer,
        )

    def settings_invalid(self, *, source: SettingsSource, reason: SettingsInvalidReason) -> None:
        self._emit(
            "settings.invalid",
            "WARNING",
            source=source if source in _SETTINGS_SOURCES else None,
            error_category="invalid_object",
            **self._detail_fields(
                component="settings",
                invalid_reason=reason if reason in _SETTINGS_INVALID_REASONS else None,
            ),
        )

    def settings_unavailable(
        self, *, source: SettingsSource, detail: FailureDetail | None = None
    ) -> None:
        fields: dict[str, Any] = {
            "source": source if source in _SETTINGS_SOURCES else None,
            "error_category": "storage",
        }
        extra = self._detail_of(detail, component="settings", error_category="storage")
        # The category stays `storage`; the detail's own category is the token store's word.
        extra.pop("error_category", None)
        fields.update(extra)
        self._emit("settings.unavailable", "WARNING", **fields)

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
        action_ = action if action in _SETTINGS_ACTIONS else "other"
        outcome_ = outcome if outcome in _SETTINGS_CHANGE_OUTCOMES else "other"
        self._settings_changes.labels(action_, outcome_).inc()
        self._emit(
            "settings.changed",
            "INFO",
            correlation_id=_identifier(correlation_id),
            action=action_,
            language=_language(language),
            role=role if role in _ROLES else None,
            outcome=outcome_,
            attempts=attempts if attempts in (0, 1, 2) else None,
            **self._detail_fields(
                health=health if outcome_ == "not_editable" and health in _HEALTH else None
            ),
        )

    def channel_changed(
        self, *, change: Literal["joined", "left"], channel_id: str, user_id: str | None
    ) -> None:
        self._channel_changes.labels(change).inc()
        self._emit(
            f"channel.{change}",
            "INFO",
            channel_id=_identifier(channel_id),
            user_id=_identifier(user_id),
        )

    # Requests and events

    def request_refused(
        self,
        *,
        reason: RefusalReason,
        entry: Entry,
        correlation_id: str,
        team_id: str | None,
        channel_id: str | None,
    ) -> None:
        self._refused.labels(reason).inc()
        self._emit(
            "request.refused",
            "INFO",
            error_category=_ERROR_CATEGORY_OF_REFUSAL[reason].value,
            refusal_reason=reason,
            entry=entry,
            correlation_id=_identifier(correlation_id),
            team_id=_identifier(team_id),
            channel_id=_identifier(channel_id),
        )

    def event_dropped(
        self, *, reason: DropReason, slack_event_id: str | None, channel_id: str | None
    ) -> None:
        self._dropped.labels(reason).inc()
        self._emit(
            "event.dropped",
            "INFO",
            drop_reason=reason,
            slack_event_id=_identifier(slack_event_id),
            channel_id=_identifier(channel_id),
        )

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
    ) -> None:
        label = _language(language)
        self._classified.labels(label, result).inc()
        self._emit(
            "classify.completed",
            "INFO",
            language=label,
            outcome=result,
            confidence=_confidence(confidence),
            script=script if script in _SCRIPTS else None,
            entry=entry,
            correlation_id=_identifier(correlation_id),
            channel_id=_identifier(channel_id),
        )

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
    ) -> None:
        # LOG-01 has one count field, so each non-empty outcome gets its own line.
        shared = {
            "correlation_id": _identifier(correlation_id),
            "channel_id": _identifier(channel_id),
            "message_ts": _identifier(message_ts),
            "author_kind": author_kind,
        }
        counts = (("sent", sent), ("failed", failed), ("expired", expired))
        for outcome, count in counts:
            if count > 0:
                self._offers.labels(outcome, author_kind).inc(count)
                self._emit(
                    "offer.finished", "INFO", outcome=outcome, recipient_count=count, **shared
                )
        if sent + failed + expired == 0:
            self._emit("offer.finished", "INFO", recipient_count=0, **shared)

    # Translation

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
    ) -> None:
        self._requested.labels(entry).inc()
        self._emit(
            "translate.requested",
            "INFO",
            entry=entry,
            correlation_id=_identifier(correlation_id),
            team_id=_identifier(team_id),
            channel_id=_identifier(channel_id),
            user_id=_identifier(user_id),
            message_ts=_identifier(message_ts),
            thread_ts=_identifier(thread_ts),
        )

    def model_call(self, record: ModelCallRecord, *, correlation_id: str | None = None) -> None:
        labels = (record.operation, record.provider, record.model, record.purpose, record.outcome)
        failed = record.outcome != "ok"
        reportable = failed and record.operation == "translate"
        provider_error = record.provider_error if reportable else None
        if provider_error not in PROVIDER_ERRORS:
            provider_error = None
        self._model_calls.labels(*labels, provider_error or "none").inc()
        self._model_seconds.labels(*labels).observe(max(record.latency_ms, 0) / 1000)
        for kind, tokens in (
            ("prompt", record.prompt_tokens),
            ("completion", record.completion_tokens),
        ):
            if tokens is not None and tokens >= 0:
                self._model_tokens.labels(*labels, kind).inc(tokens)

        self._emit(
            "model.call",
            "WARNING" if failed else "INFO",
            operation=record.operation,
            provider=record.provider,
            model=record.model,
            attempt=record.attempt,
            latency_ms=record.latency_ms,
            input_chars=record.input_chars,
            prompt_tokens=record.prompt_tokens,
            completion_tokens=record.completion_tokens,
            outcome=record.outcome,
            error_category=record.outcome if failed else None,
            http_status=record.http_status,
            correlation_id=_identifier(correlation_id or current_correlation_id()),
            prompt_version=record.prompt_version,
            provider_error=provider_error,
            **self._model_detail(record) if failed else {},
        )

    def translate_completed(
        self,
        *,
        entry: Entry,
        outcome: TranslateOutcome,
        correlation_id: str,
        target_language: str | None,
        language: str | None,
    ) -> None:
        self._completed.labels(entry, outcome).inc()
        self._emit(
            "translate.completed",
            "INFO",
            entry=entry,
            outcome=outcome,
            correlation_id=_identifier(correlation_id),
            target_language=_language_tag(target_language),
            language=_language(language) if language is not None else None,
        )

    # Slack and failures

    def slack_call(
        self,
        *,
        method: str,
        outcome: SlackCallOutcome,
        slack_error: str | None = None,
        correlation_id: str | None = None,
    ) -> None:
        self._slack_calls.labels(_identifier(method) or "other", outcome).inc()
        if outcome == "ok":
            return
        self._emit(
            "slack.call_failed",
            "WARNING",
            slack_method=_identifier(method),
            slack_error=slack_error
            if slack_error and _SLACK_ERROR.fullmatch(slack_error)
            else None,
            outcome=outcome,
            correlation_id=_identifier(correlation_id),
            **self._detail_fields(component="slack", operation=_identifier(method)),
        )

    def trace(
        self,
        step: TraceStep,
        *,
        correlation_id: str | None = None,
        entry: str | None = None,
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
        refusal_reason: str | None = None,
        recipient_count: int | None = None,
        author_kind: str | None = None,
        slack_method: str | None = None,
    ) -> None:
        """LOG-04. A step of a flow, at DEBUG only. It touches no counter. A step that is not in
        the list, or an outcome that is not one of the step's own, is a bug and raises."""
        if self._threshold > _LEVELS["DEBUG"]:
            return
        if step not in _TRACE_STEPS:
            raise ValueError("not a trace step")
        allowed = _TRACE_OUTCOMES.get(step, frozenset())
        if outcome is not None and outcome not in allowed:
            raise ValueError("an outcome that this trace step does not use")
        self._emit(
            "trace",
            "DEBUG",
            step=step,
            correlation_id=_identifier(correlation_id),
            entry=entry if entry in _ENTRIES else None,
            channel_id=_identifier(channel_id),
            message_ts=_identifier(message_ts),
            thread_ts=_identifier(thread_ts),
            slack_event_id=_identifier(slack_event_id),
            language=_language(language) if language is not None else None,
            script=script if script in _SCRIPTS else None,
            confidence=_confidence(confidence),
            attempt=_count(attempt),
            latency_ms=_count(latency_ms),
            input_chars=_count(input_chars),
            outcome=outcome,
            error_category=error_category if error_category in _ERROR_CATEGORIES else None,
            refusal_reason=refusal_reason if refusal_reason in _REFUSAL_REASONS else None,
            recipient_count=_count(recipient_count),
            author_kind=author_kind if author_kind in _AUTHOR_KINDS else None,
            slack_method=_identifier(slack_method),
        )

    def ack_observed(self, *, kind: AckKind, seconds: float) -> None:
        if isfinite(seconds) and seconds >= 0:
            self._ack.labels(kind).observe(seconds)

    def internal_error(self, *, exception_type: str, correlation_id: str | None) -> None:
        self._emit(
            "internal.error",
            "ERROR",
            exception_type=exception_type if _EXCEPTION_NAME.fullmatch(exception_type) else None,
            correlation_id=_identifier(correlation_id),
        )

    def token_store_call(
        self,
        *,
        operation: Literal["read", "write"],
        outcome: Literal["ok", "conflict", "error"],
        error_category: str | None = None,
        detail: FailureDetail | None = None,
    ) -> None:
        self._token_store.labels(operation, outcome).inc()
        if outcome == "error":
            fields: dict[str, Any] = {
                "operation": operation,
                "error_category": _identifier(error_category),
            }
            extra = self._detail_of(detail, component="token_store", error_category=error_category)
            fields.update({key: value for key, value in extra.items() if value is not None})
            self._emit("token_store.failed", "WARNING", **fields)

    def tokens_stored(self, *, count: int) -> None:
        self._tokens_stored.set(max(count, 0))

    def drafts_open(self, *, count: int) -> None:
        self._drafts_open.set(max(count, 0))

    def token_changed(
        self,
        *,
        outcome: Literal["stored", "deleted"],
        reason: Literal["authorized", "revoked", "uninstalled", "refused_on_send", "not_member"],
        user_id: str | None,
    ) -> None:
        self._emit(
            "token.changed",
            "INFO",
            outcome=outcome if outcome in ("stored", "deleted") else None,
            token_reason=reason if reason in _TOKEN_REASONS else None,
            user_id=_identifier(user_id),
        )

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
        known = outcome in _OAUTH_OUTCOMES
        self._oauth.labels(outcome if known else "unknown").inc()
        component = _OAUTH_FAILURE_COMPONENT.get(outcome)
        extra: dict[str, Any] = {}
        if component is not None:
            extra = self._detail_of(detail, component=component, error_category=outcome)
        self._emit(
            "oauth.finished",
            "INFO" if outcome in ("stored", "cancelled") else "WARNING",
            outcome=outcome if known else None,
            user_id=_identifier(user_id),
            slack_error=(
                slack_error
                if slack_error is not None and _SLACK_ERROR.fullmatch(slack_error)
                else None
            ),
            **extra,
        )

    def home_published(
        self,
        *,
        view: Literal["admin", "read_only", "empty"],
        outcome: Literal["ok", "rate_limited", "failed"],
        slack_error: str | None = None,
    ) -> None:
        view_ = view if view in _HOME_VIEWS else "read_only"
        outcome_ = outcome if outcome in _PUBLISH_OUTCOMES else "failed"
        self._home_publishes.labels(view_, outcome_).inc()
        self._emit(
            "home.published",
            "INFO" if outcome_ == "ok" else "WARNING",
            view=view_,
            outcome=outcome_,
            slack_error=(
                slack_error
                if slack_error is not None and _SLACK_ERROR.fullmatch(slack_error)
                else None
            ),
        )

    def reply_previewed(
        self,
        *,
        entry: Literal["reply", "command"],
        outcome: Literal["ready", "failed"],
        target_language: str,
        edited: bool,
        channel_id: str,
    ) -> None:
        entry_ = entry if entry in _REPLY_ENTRIES else "reply"
        outcome_ = outcome if outcome in _PREVIEW_OUTCOMES else "failed"
        self._previews.labels(entry_, outcome_).inc()
        self._emit(
            "reply.previewed",
            "INFO",
            entry=entry_,
            outcome=outcome_,
            target_language=_language_tag(target_language),
            edited=bool(edited),
            channel_id=_identifier(channel_id),
        )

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
        outcome_ = outcome if outcome in _VERIFY_OUTCOMES else "failed"
        self._verifications.labels(outcome_).inc()
        self._emit(
            "reply.verified",
            "INFO",
            outcome=outcome_,
            entry=entry if entry in _REPLY_ENTRIES else "reply",
            language=_language_tag(language),
            target_language=_language_tag(target_language),
            edited=bool(edited),
            channel_id=_identifier(channel_id),
        )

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
        outcome_ = outcome if outcome in _SEND_OUTCOMES else "unknown"
        component = _SEND_FAILURE_COMPONENT.get(outcome_)
        extra: dict[str, Any] = {}
        if component is not None:
            extra = self._detail_of(detail, component=component, error_category=outcome_)
        entry_ = entry if entry in _REPLY_ENTRIES else "reply"
        verification_ = verification if verification in _VERIFICATIONS else "none"
        self._replies.labels(entry_, outcome_, str(bool(edited)).lower(), verification_).inc()
        self._emit(
            "reply.send",
            "WARNING" if outcome_ == "store_error" else "INFO",
            outcome=outcome_,
            edited=bool(edited),
            verification=verification_,
            entry=entry_,
            channel_id=_identifier(channel_id),
            user_id=_identifier(user_id),
            message_ts=_identifier(message_ts),
            slack_error=(
                slack_error
                if slack_error is not None and _SLACK_ERROR.fullmatch(slack_error)
                else None
            ),
            **extra,
        )

    def emit_third_party(self, level: str, logger: str | None, exception_type: str | None) -> None:
        """Called by the LOG-03 guard. Not part of the `Telemetry` port."""
        self._emit(
            "third_party.log",
            level,
            logger=logger if logger in THIRD_PARTY_LOGGERS else None,
            exception_type=(
                exception_type
                if exception_type is not None and _EXCEPTION_NAME.fullmatch(exception_type)
                else None
            ),
        )

    def _model_detail(self, record: ModelCallRecord) -> dict[str, Any]:
        """B-01 L1 and CR-15: the part (classifier or translator) and the exception class."""
        exception = record.exception_type
        return self._detail_fields(
            component=_MODEL_COMPONENT.get(record.operation, "translator"),
            exception_type=exception
            if exception is not None and _EXCEPTION_NAME.fullmatch(exception)
            else None,
        )

    def _detail_fields(self, **fields: Any) -> dict[str, Any]:
        """B-01: `fields` when LOG_ERROR_DETAIL is on, else nothing."""
        return fields if self._error_detail else {}

    def _detail_of(
        self, detail: FailureDetail | None, *, component: str, error_category: str | None = None
    ) -> dict[str, Any]:
        """B-01: the safe parts of `detail`, each checked against a fixed shape, when
        LOG_ERROR_DETAIL is on. Without a detail, the component and the category alone."""
        if not self._error_detail:
            return {}
        if detail is None:
            return {
                "component": component,
                "error_category": _identifier(error_category),
            }
        exception = detail.exception_type
        return {
            "component": detail.component if detail.component in _COMPONENTS else component,
            "operation": detail.operation if _IDENTIFIER.fullmatch(detail.operation) else None,
            "error_category": _identifier(detail.error_category),
            "exception_type": exception
            if exception is not None and _EXCEPTION_NAME.fullmatch(exception)
            else None,
            "backend": detail.backend if detail.backend in _BACKENDS else None,
            "object_exists": detail.object_exists,
        }

    def _emit(self, event: str, level: str, **fields: Any) -> None:
        if _LEVELS[level] < self._threshold:
            return
        line: dict[str, Any] = {
            "ts": self._now()
            .astimezone(UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": level,
            "event": event,
            "app_env": self._app_env,
            "version": self._version,
        }
        line.update({key: value for key, value in fields.items() if value is not None})
        if not line.keys() <= ALLOWED_LOG_FIELDS:
            raise ValueError("a log line may only carry the LOG-01 fields")
        self._sink(json.dumps(line, separators=(",", ":"), allow_nan=False))


class _ThirdPartyHandler(logging.Handler):
    """Turns any record from a guarded library into a `third_party.log` line without its text."""

    def __init__(self, telemetry: LogTelemetry) -> None:
        super().__init__(level=logging.WARNING)
        self._telemetry = telemetry

    def emit(self, record: logging.LogRecord) -> None:
        exception = record.exc_info[0] if record.exc_info else None
        self._telemetry.emit_third_party(
            "ERROR" if record.levelno >= logging.ERROR else "WARNING",
            record.name.split(".")[0],
            exception.__name__ if exception is not None else None,
        )
