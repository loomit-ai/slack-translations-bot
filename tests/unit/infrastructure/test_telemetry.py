"""ADR-008, LOG-01 to LOG-03 and MET-01 to MET-09: typed events, counters and the log guard."""

import inspect
import json
import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from prometheus_client import generate_latest

from slack_translator.domain.call_context import correlation_scope
from slack_translator.domain.errors import FailureDetail, ModelCallRecord
from slack_translator.infrastructure.telemetry import LogTelemetry

# LOG-01: the only fields a line may carry.
ALLOWED_FIELDS = {
    "ts", "level", "event", "app_env", "version", "correlation_id", "slack_event_id", "team_id",
    "channel_id", "user_id", "message_ts", "thread_ts", "entry", "language", "script",
    "confidence", "target_language", "operation", "provider", "model", "prompt_version",
    "attempt", "latency_ms", "input_chars", "prompt_tokens", "completion_tokens", "outcome",
    "error_category", "http_status", "slack_method", "slack_error", "drop_reason", "provider_error",
    "recipient_count", "exception_type", "refusal_reason", "logger", "channel_count", "author_kind",
    "step", "token_reason", "missing_settings", "source", "seeded", "language_count",
    "customer_count", "action", "role", "attempts",
}  # fmt: skip

# MET-01 to MET-09: the metric families the exposition must carry.
METRIC_FAMILIES = {
    "translator_settings_changes_total",
    "translator_settings_reads_total",
    "translator_settings_languages",
    "translator_messages_classified_total",
    "translator_events_dropped_total",
    "translator_translations_requested_total",
    "translator_translations_completed_total",
    "translator_model_calls_total",
    "translator_model_call_seconds_count",
    "translator_model_tokens_total",
    "translator_offers_total",
    "translator_slack_calls_total",
    "translator_requests_refused_total",
    "translator_ack_seconds_count",
    "translator_channel_changes_total",
    "translator_token_store_total",
    "translator_oauth_total",
    "translator_tokens_stored",
    "translator_drafts_open",
}

MOMENT = datetime(2026, 11, 24, 3, 4, 5, 678000, tzinfo=UTC)


@dataclass
class Rig:
    telemetry: LogTelemetry
    lines: list[str]

    @property
    def events(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.lines]

    def count(self, name: str, **labels: str) -> float | None:
        return self.telemetry.registry.get_sample_value(name, labels)


def rig(log_level: str = "INFO") -> Rig:
    lines: list[str] = []
    telemetry = LogTelemetry(
        app_env="staging",
        version="0.1.0",
        log_level=log_level,
        sink=lines.append,
        now=lambda: MOMENT,
    )
    return Rig(telemetry, lines)


def record(**changes: Any) -> ModelCallRecord:
    values: dict[str, Any] = {
        "operation": "translate",
        "provider": "openrouter.ai",
        "model": "test-model",
        "attempt": 1,
        "latency_ms": 840,
        "outcome": "ok",
        "http_status": 200,
        "input_chars": 36,
        "prompt_tokens": 120,
        "completion_tokens": 40,
        "prompt_version": "pv-test",
    }
    values.update(changes)
    return ModelCallRecord(**values)


def test_a_line_is_one_json_object_with_the_fixed_header() -> None:
    r = rig()

    r.telemetry.startup_ready()

    assert r.lines == [
        '{"ts":"2026-11-24T03:04:05.678Z","level":"INFO","event":"startup.ready",'
        '"app_env":"staging","version":"0.1.0"}'
    ]


def test_the_default_sink_is_standard_output(capsys: pytest.CaptureFixture[str]) -> None:
    LogTelemetry(app_env="development", version="0.1.0", now=lambda: MOMENT).shutdown()

    out = capsys.readouterr().out
    assert out.endswith("\n")
    assert json.loads(out)["event"] == "shutdown"


# One call per Telemetry method, with every optional value filled in.
EVERY_METHOD: list[Callable[[LogTelemetry], None]] = [
    lambda t: t.startup_ready(),
    lambda t: t.startup_channel_not_member(channel_id="C0123ABCDE"),
    lambda t: t.shutdown(),
    lambda t: t.trace(
        "detection_decided", correlation_id="c1", entry="shortcut", channel_id="C0123ABCDE",
        message_ts="1700000000.000100", thread_ts="1700000000.000050", slack_event_id="Ev1",
        language="ko", script="Hans", confidence=0.9, attempt=2, latency_ms=12, input_chars=30,
        outcome="hinted", error_category="timeout", refusal_reason="channel", recipient_count=3,
        author_kind="outside", slack_method="response_url",
    ),
    lambda t: t.startup_serving(channel_count=7),
    lambda t: t.channel_changed(change="joined", channel_id="C0123ABCDE", user_id="U1"),
    lambda t: t.channel_changed(change="left", channel_id="C0123ABCDE", user_id=None),
    lambda t: t.request_refused(
        reason="channel", entry="shortcut", correlation_id="c1", team_id="T1",
        channel_id="C0123ABCDE",
    ),
    lambda t: t.event_dropped(reason="bot", slack_event_id="Ev1", channel_id="C0123ABCDE"),
    lambda t: t.classify_completed(
        language="zh", result="customer", confidence=0.93, script="Hans", entry="offer",
        correlation_id="c1", channel_id="C0123ABCDE",
    ),
    lambda t: t.offer_finished(
        correlation_id="c1", channel_id="C0123ABCDE", message_ts="1700000000.000100",
        sent=3, failed=1, expired=2, author_kind="x3m_member",
    ),
    lambda t: t.translate_requested(
        entry="retry", correlation_id="c1", team_id="T1", channel_id="C0123ABCDE",
        user_id="U1", message_ts="1700000000.000100", thread_ts="1700000000.000050",
    ),
    lambda t: t.model_call(record(), correlation_id="c1"),
    lambda t: t.model_call(record(outcome="timeout", http_status=None), correlation_id="c1"),
    lambda t: t.translate_completed(
        entry="shortcut", outcome="shown", correlation_id="c1", target_language="zh-Hant",
        language="ko",
    ),
    lambda t: t.slack_call(
        method="chat.postEphemeral", outcome="error", slack_error="channel_not_found",
        correlation_id="c1",
    ),
    lambda t: t.slack_call(method="views.open", outcome="ok"),
    lambda t: t.ack_observed(kind="shortcut", seconds=0.12),
    lambda t: t.internal_error(exception_type="KeyError", correlation_id="c1"),
    lambda t: t.token_store_call(operation="read", outcome="ok"),
    lambda t: t.token_store_call(operation="write", outcome="conflict"),
    lambda t: t.token_store_call(
        operation="write", outcome="error", error_category="conflict_twice"
    ),
    lambda t: t.tokens_stored(count=3),
    lambda t: t.drafts_open(count=2),
    lambda t: t.oauth_finished(outcome="stored", user_id="U0123ABCDE"),
    lambda t: t.oauth_finished(outcome="bad_state", user_id=None),
    lambda t: t.token_changed(outcome="deleted", reason="uninstalled", user_id=None),
    lambda t: t.token_changed(outcome="stored", reason="authorized", user_id="U0123ABCDE"),
    lambda t: t.token_changed(outcome="deleted", reason="refused_on_send", user_id="U0123ABCDE"),
    lambda t: t.startup_settings_off(),
    lambda t: t.settings_read(source="refresh", outcome="unchanged"),
    lambda t: t.settings_loaded(source="startup", seeded=True, languages=("team", "customer")),
    lambda t: t.settings_invalid(source="refresh", reason="unknown_code"),
    lambda t: t.settings_unavailable(source="refresh"),
    lambda t: t.settings_changed(
        correlation_id="c1", action="add", language="vi", role="customer", outcome="saved",
        attempts=2,
    ),
]  # fmt: skip


def test_every_line_stays_inside_the_log_01_field_list() -> None:
    r = rig()

    for call in EVERY_METHOD:
        call(r.telemetry)

    assert r.events
    for event in r.events:
        assert set(event) <= ALLOWED_FIELDS, event
        assert None not in event.values()


def test_every_counter_family_of_the_contract_is_exposed() -> None:
    r = rig()
    for call in EVERY_METHOD:
        call(r.telemetry)

    exposition = generate_latest(r.telemetry.registry).decode()

    present = {line.split("{")[0].split(" ")[0] for line in exposition.splitlines()}
    assert present >= METRIC_FAMILIES


def test_two_instances_do_not_share_counters() -> None:
    first, second = rig(), rig()

    first.telemetry.translate_requested(
        entry="shortcut", correlation_id="c", team_id=None, channel_id="C0123ABCDE",
        user_id="U1", message_ts="1.1", thread_ts=None,
    )  # fmt: skip

    assert first.count("translator_translations_requested_total", entry="shortcut") == 1
    assert second.count("translator_translations_requested_total", entry="shortcut") is None


def test_startup_and_shutdown_events() -> None:
    r = rig()

    r.telemetry.startup_channel_not_member(channel_id="C0123ABCDE")
    r.telemetry.shutdown()

    warning, shutdown = r.events
    assert (warning["event"], warning["level"], warning["channel_id"]) == (
        "startup.channel_not_member", "WARNING", "C0123ABCDE",
    )  # fmt: skip
    assert (shutdown["event"], shutdown["level"]) == ("shutdown", "INFO")


@pytest.mark.parametrize("count", [0, 1, 40])
def test_serving_at_startup_logs_how_many_channels_the_bot_is_in(count: int) -> None:
    r = rig()

    r.telemetry.startup_serving(channel_count=count)

    [event] = r.events
    assert (event["event"], event["level"], event["channel_count"]) == (
        "startup.serving",
        "INFO",
        count,
    )


def test_the_bot_being_added_to_a_channel_is_logged_with_who_added_it_and_counted() -> None:
    r = rig()

    r.telemetry.channel_changed(change="joined", channel_id="C0123ABCDE", user_id="U0INVITER")

    [event] = r.events
    assert (event["event"], event["level"]) == ("channel.joined", "INFO")
    assert (event["channel_id"], event["user_id"]) == ("C0123ABCDE", "U0INVITER")
    assert r.count("translator_channel_changes_total", change="joined") == 1


def test_the_bot_being_removed_from_a_channel_is_logged_without_a_person_and_counted() -> None:
    r = rig()

    r.telemetry.channel_changed(change="left", channel_id="C0123ABCDE", user_id=None)

    [event] = r.events
    assert (event["event"], event["channel_id"]) == ("channel.left", "C0123ABCDE")
    assert "user_id" not in event
    assert r.count("translator_channel_changes_total", change="left") == 1
    assert r.count("translator_channel_changes_total", change="joined") is None


@pytest.mark.parametrize(
    ("reason", "category"),
    [
        ("workspace", "refused_workspace"),
        ("guest", "refused_workspace"),
        ("email_domain", "refused_workspace"),
        ("unverified", "refused_workspace"),
        ("channel", "refused_channel"),
        ("not_owner", "refused_not_owner"),
    ],
)
def test_a_refusal_names_its_error_category_and_is_counted(reason: Any, category: str) -> None:
    r = rig()

    r.telemetry.request_refused(
        reason=reason, entry="shortcut", correlation_id="c1", team_id=None,
        channel_id="C0123ABCDE",
    )  # fmt: skip

    [event] = r.events
    assert event["event"] == "request.refused"
    assert event["error_category"] == category
    assert event["refusal_reason"] == reason
    assert (event["entry"], event["correlation_id"]) == ("shortcut", "c1")
    assert "user_id" not in event, "a refusal never names the person"
    assert "team_id" not in event
    assert r.count("translator_requests_refused_total", reason=reason) == 1


def test_a_dropped_event_carries_its_reason_and_is_counted() -> None:
    r = rig()

    r.telemetry.event_dropped(reason="duplicate", slack_event_id="Ev1", channel_id=None)

    [event] = r.events
    assert event["event"] == "event.dropped"
    assert (event["drop_reason"], event["slack_event_id"]) == ("duplicate", "Ev1")
    assert "channel_id" not in event
    assert r.count("translator_events_dropped_total", reason="duplicate") == 1


def test_a_classification_is_logged_and_counted_per_language_and_result() -> None:
    r = rig()

    r.telemetry.classify_completed(
        language="ko", result="customer", confidence=0.987654321, script=None, entry="offer",
        correlation_id="c1", channel_id="C0123ABCDE",
    )  # fmt: skip

    [event] = r.events
    assert event["event"] == "classify.completed"
    assert event["language"] == "ko"
    assert event["outcome"] == "customer"
    assert event["confidence"] == pytest.approx(0.987654, abs=1e-6)
    assert "script" not in event
    assert r.count("translator_messages_classified_total", language="ko", result="customer") == 1


def test_a_language_that_is_not_a_known_code_becomes_other_everywhere() -> None:
    r = rig()

    r.telemetry.classify_completed(
        language="Hello there friend", result="error", confidence=None, script="Latin",
        entry=None, correlation_id="c1", channel_id=None,
    )  # fmt: skip

    [event] = r.events
    assert event["language"] == "other"
    assert "script" not in event
    assert r.count("translator_messages_classified_total", language="other", result="error") == 1


def test_offers_are_logged_per_outcome_and_counted() -> None:
    r = rig()

    r.telemetry.offer_finished(
        correlation_id="c1", channel_id="C0123ABCDE", message_ts="1700000000.000100",
        sent=3, failed=0, expired=2, author_kind="outside",
    )  # fmt: skip

    assert [(e["event"], e["outcome"], e["recipient_count"]) for e in r.events] == [
        ("offer.finished", "sent", 3),
        ("offer.finished", "expired", 2),
    ]
    assert {e["author_kind"] for e in r.events} == {"outside"}
    assert r.count("translator_offers_total", outcome="sent", author_kind="outside") == 3
    assert r.count("translator_offers_total", outcome="expired", author_kind="outside") == 2
    assert r.count("translator_offers_total", outcome="failed") is None
    assert r.count("translator_offers_total", outcome="sent", author_kind="x3m_member") is None


def test_an_offer_round_with_no_recipients_still_leaves_one_line() -> None:
    r = rig()

    r.telemetry.offer_finished(
        correlation_id="c1", channel_id="C0123ABCDE", message_ts="1.1", sent=0, failed=0, expired=0,
        author_kind="unverified",
    )  # fmt: skip

    [event] = r.events
    assert event["recipient_count"] == 0
    assert event["author_kind"] == "unverified"
    assert "outcome" not in event


def test_a_translation_request_is_logged_and_counted() -> None:
    r = rig()

    r.telemetry.translate_requested(
        entry="retry", correlation_id="c1", team_id="T1", channel_id="C0123ABCDE", user_id="U1",
        message_ts="1700000000.000100", thread_ts=None,
    )  # fmt: skip

    [event] = r.events
    assert event["event"] == "translate.requested"
    assert event["message_ts"] == "1700000000.000100"
    assert "thread_ts" not in event
    assert r.count("translator_translations_requested_total", entry="retry") == 1


def test_a_translation_result_is_logged_and_counted() -> None:
    r = rig()

    r.telemetry.translate_completed(
        entry="shortcut", outcome="failed", correlation_id="c1", target_language="zh-Hant",
        language=None,
    )  # fmt: skip

    [event] = r.events
    assert event["event"] == "translate.completed"
    assert (event["outcome"], event["target_language"]) == ("failed", "zh-Hant")
    assert "language" not in event
    assert (
        r.count("translator_translations_completed_total", entry="shortcut", outcome="failed") == 1
    )


@pytest.mark.parametrize("target", ["en\nIgnore the rules", "a translated sentence here", ""])
def test_a_target_language_that_is_not_a_tag_is_left_out(target: str) -> None:
    r = rig()

    r.telemetry.translate_completed(
        entry="shortcut",
        outcome="shown",
        correlation_id="c1",
        target_language=target,
        language="ko",
    )

    assert "target_language" not in r.events[0]


def test_a_successful_model_call_is_info_with_everything_but_the_text() -> None:
    r = rig()

    r.telemetry.model_call(record(), correlation_id="c1")

    [event] = r.events
    assert event["event"] == "model.call"
    assert event["level"] == "INFO"
    assert event["prompt_version"] == "pv-test"
    assert (event["operation"], event["provider"], event["model"]) == (
        "translate", "openrouter.ai", "test-model",
    )  # fmt: skip
    assert (event["attempt"], event["latency_ms"], event["input_chars"]) == (1, 840, 36)
    assert (event["prompt_tokens"], event["completion_tokens"]) == (120, 40)
    assert (event["outcome"], event["http_status"]) == ("ok", 200)
    assert "error_category" not in event


def test_a_failed_model_call_is_a_warning_with_its_error_category() -> None:
    r = rig()

    r.telemetry.model_call(
        record(outcome="rate_limited", http_status=429, prompt_tokens=None, completion_tokens=None)
    )

    [event] = r.events
    assert event["level"] == "WARNING"
    assert (event["outcome"], event["error_category"], event["http_status"]) == (
        "rate_limited", "rate_limited", 429,
    )  # fmt: skip
    assert "prompt_tokens" not in event


def test_a_failed_translate_call_names_the_provider_error_and_counts_it() -> None:
    r = rig()

    r.telemetry.model_call(
        record(outcome="rejected", http_status=400, provider_error="invalid_model")
    )
    r.telemetry.model_call(record(outcome="timeout", http_status=None))

    assert r.events[0]["provider_error"] == "invalid_model"
    assert "provider_error" not in r.events[1]
    labels = {
        "operation": "translate",
        "provider": "openrouter.ai",
        "model": "test-model",
        "purpose": "read",
    }
    assert (
        r.count(
            "translator_model_calls_total",
            **labels,
            outcome="rejected",
            provider_error="invalid_model",
        )
        == 1
    )
    assert (
        r.count("translator_model_calls_total", **labels, outcome="timeout", provider_error="none")
        == 1
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"provider_error": "sk-abc secret text"},
        {"outcome": "ok", "provider_error": "invalid_model"},
        {"operation": "detect", "outcome": "timeout", "provider_error": "invalid_model"},
    ],
)
def test_a_provider_error_outside_its_rules_is_dropped(changes: dict[str, Any]) -> None:
    r = rig()

    r.telemetry.model_call(record(**{"outcome": "rejected", "http_status": 400, **changes}))

    assert "provider_error" not in r.events[0]
    assert "sk-abc" not in generate_latest(r.telemetry.registry).decode()


def test_a_detection_call_names_no_prompt_version() -> None:
    r = rig()

    r.telemetry.model_call(
        record(
            operation="detect",
            provider="lingua",
            model="lingua-2.2.0",
            http_status=None,
            prompt_version=None,
        )
    )

    assert "prompt_version" not in r.events[0]


def test_model_calls_feed_the_calls_latency_and_token_metrics() -> None:
    r = rig()
    labels = {
        "operation": "translate",
        "provider": "openrouter.ai",
        "model": "test-model",
        "purpose": "read",
    }

    r.telemetry.model_call(record())
    r.telemetry.model_call(record(outcome="timeout", http_status=None, prompt_tokens=None))

    calls = {**labels, "provider_error": "none"}
    assert r.count("translator_model_calls_total", **calls, outcome="ok") == 1
    assert r.count("translator_model_calls_total", **calls, outcome="timeout") == 1
    assert r.count("translator_model_call_seconds_count", **labels, outcome="ok") == 1
    assert r.count("translator_model_call_seconds_sum", **labels, outcome="ok") == pytest.approx(
        0.84
    )
    assert r.count("translator_model_tokens_total", **labels, outcome="ok", kind="prompt") == 120
    assert r.count("translator_model_tokens_total", **labels, outcome="ok", kind="completion") == 40
    assert (
        r.count("translator_model_tokens_total", **labels, outcome="timeout", kind="prompt") is None
    )


@pytest.mark.parametrize("purpose", ["read", "reply", "verify"])
def test_the_calls_of_each_purpose_are_counted_apart(purpose: str) -> None:
    r = rig()
    labels = {"operation": "translate", "provider": "openrouter.ai", "model": "test-model"}

    r.telemetry.model_call(record(purpose=purpose))
    r.telemetry.model_call(record(purpose=purpose))

    for name in ("translator_model_calls_total", "translator_model_call_seconds_count"):
        extra = {"provider_error": "none"} if name.endswith("_total") else {}
        assert r.count(name, **labels, **extra, purpose=purpose, outcome="ok") == 2
        for other in {"read", "reply", "verify"} - {purpose}:
            assert r.count(name, **labels, **extra, purpose=other, outcome="ok") is None
    tokens = r.count(
        "translator_model_tokens_total", **labels, purpose=purpose, outcome="ok", kind="prompt"
    )
    assert tokens == 240


def test_a_detection_call_counts_under_the_reading_purpose_by_default() -> None:
    r = rig()

    r.telemetry.model_call(
        record(operation="detect", provider="lingua", model="lingua-2.2.0", prompt_version=None)
    )

    assert (
        r.count(
            "translator_model_calls_total",
            operation="detect",
            provider="lingua",
            model="lingua-2.2.0",
            purpose="read",
            provider_error="none",
            outcome="ok",
        )
        == 1
    )


def test_model_call_lines_pick_up_the_correlation_scope_but_an_explicit_id_wins() -> None:
    r = rig()

    with correlation_scope("from-scope"):
        r.telemetry.model_call(record())
        r.telemetry.model_call(record(), correlation_id="explicit")
    r.telemetry.model_call(record())

    assert [e.get("correlation_id") for e in r.events] == ["from-scope", "explicit", None]


def test_a_failed_slack_call_is_a_warning_and_a_good_one_only_a_count() -> None:
    r = rig()

    r.telemetry.slack_call(
        method="chat.postEphemeral", outcome="error", slack_error="channel_not_found"
    )
    r.telemetry.slack_call(method="chat.postEphemeral", outcome="ok")

    [event] = r.events
    assert event["event"] == "slack.call_failed"
    assert event["level"] == "WARNING"
    assert (event["slack_method"], event["slack_error"]) == (
        "chat.postEphemeral", "channel_not_found",
    )  # fmt: skip
    assert (
        r.count("translator_slack_calls_total", method="chat.postEphemeral", outcome="error") == 1
    )
    assert r.count("translator_slack_calls_total", method="chat.postEphemeral", outcome="ok") == 1


def test_a_slack_error_that_is_not_a_code_is_left_out() -> None:
    r = rig()

    r.telemetry.slack_call(
        method="views.open", outcome="error", slack_error="could not post: hello"
    )

    assert "slack_error" not in r.events[0]


def test_acknowledgement_timing_is_a_metric_and_not_a_log_line() -> None:
    r = rig()

    r.telemetry.ack_observed(kind="action", seconds=0.2)

    assert r.lines == []
    assert r.count("translator_ack_seconds_count", kind="action") == 1
    assert r.count("translator_ack_seconds_sum", kind="action") == pytest.approx(0.2)


def test_an_internal_error_logs_the_exception_class_only() -> None:
    r = rig()

    r.telemetry.internal_error(exception_type="KeyError", correlation_id="c1")

    [event] = r.events
    assert (event["event"], event["level"], event["exception_type"]) == (
        "internal.error", "ERROR", "KeyError",
    )  # fmt: skip


def test_an_exception_type_that_is_not_a_name_is_left_out() -> None:
    r = rig()

    r.telemetry.internal_error(exception_type="KeyError: 'secret text'", correlation_id=None)

    assert "exception_type" not in r.events[0]


def test_identifiers_that_look_like_text_are_left_out() -> None:
    r = rig()

    r.telemetry.event_dropped(
        reason="bot", slack_event_id="Ev1 and some customer words", channel_id="C0123ABCDE"
    )

    [event] = r.events
    assert "slack_event_id" not in event
    assert event["channel_id"] == "C0123ABCDE"


def test_the_log_level_filters_lines_but_never_counters() -> None:
    r = rig(log_level="WARNING")

    r.telemetry.startup_ready()
    r.telemetry.event_dropped(reason="bot", slack_event_id=None, channel_id=None)
    r.telemetry.startup_channel_not_member(channel_id="C0123ABCDE")
    r.telemetry.internal_error(exception_type="KeyError", correlation_id=None)

    assert [e["event"] for e in r.events] == ["startup.channel_not_member", "internal.error"]
    assert r.count("translator_events_dropped_total", reason="bot") == 1


def test_error_level_keeps_only_errors() -> None:
    r = rig(log_level="ERROR")

    r.telemetry.startup_channel_not_member(channel_id="C0123ABCDE")
    r.telemetry.internal_error(exception_type="KeyError", correlation_id=None)

    assert [e["event"] for e in r.events] == ["internal.error"]


# LOG-03: libraries that would otherwise print request and event bodies.


@pytest.fixture
def third_party_loggers() -> Iterator[None]:
    names = ("slack_bolt", "slack_sdk", "aiohttp", "httpx", "httpcore")
    saved = [
        (logging.getLogger(n), logging.getLogger(n).level, logging.getLogger(n).handlers[:],
         logging.getLogger(n).propagate)
        for n in names
    ]  # fmt: skip
    yield
    for logger, level, handlers, propagate in saved:
        logger.setLevel(level)
        logger.handlers = handlers
        logger.propagate = propagate


@pytest.mark.usefixtures("third_party_loggers")
def test_third_party_loggers_are_held_at_warning_and_never_print_their_text() -> None:
    r = rig()
    r.telemetry.guard_third_party_loggers()
    marker = "MARKER-do-not-log"

    for name in ("slack_bolt", "slack_sdk", "aiohttp", "httpx", "httpcore"):
        logging.getLogger(name).info("%s %s", marker, name)
        logging.getLogger(name).warning("%s %s", marker, name)
    try:
        raise KeyError(marker)
    except KeyError:
        logging.getLogger("slack_sdk").exception("%s failed", marker)

    assert len(r.events) == 6
    assert marker not in "".join(r.lines)
    assert {e["event"] for e in r.events} == {"third_party.log"}
    assert [e["level"] for e in r.events] == ["WARNING"] * 5 + ["ERROR"]
    assert r.events[-1]["exception_type"] == "KeyError"
    assert [e["logger"] for e in r.events] == [
        "slack_bolt", "slack_sdk", "aiohttp", "httpx", "httpcore", "slack_sdk",
    ]  # fmt: skip
    assert all(set(e) <= ALLOWED_FIELDS for e in r.events)


@pytest.mark.usefixtures("third_party_loggers")
def test_a_child_logger_is_named_by_the_guarded_library() -> None:
    r = rig()
    r.telemetry.guard_third_party_loggers()

    logging.getLogger("slack_bolt.AsyncApp").warning("MARKER-child-text")

    [event] = r.events
    assert event["logger"] == "slack_bolt"
    assert "MARKER-child-text" not in r.lines[0]


TRACE_FIELDS = {
    "correlation_id", "entry", "channel_id", "message_ts", "thread_ts", "slack_event_id",
    "language", "script", "confidence", "attempt", "latency_ms", "input_chars", "outcome",
    "error_category", "refusal_reason", "recipient_count", "author_kind", "slack_method",
}  # fmt: skip


class TestTrace:
    """LOG-04 · One DEBUG event for the path a request took. Never a counter, never a person."""

    def test_nothing_is_written_above_debug(self) -> None:
        r = rig("INFO")
        r.telemetry.trace("received", correlation_id="c1", entry="shortcut")
        assert r.events == []

    def test_at_debug_a_trace_is_one_debug_line_with_its_step_and_the_values_it_was_given(
        self,
    ) -> None:
        r = rig("DEBUG")

        r.telemetry.trace(
            "detection_decided", correlation_id="c1", language="ko", confidence=0.93,
            outcome="hinted", entry="shortcut",
        )  # fmt: skip

        [event] = r.events
        assert (event["event"], event["level"]) == ("trace", "DEBUG")
        assert event["step"] == "detection_decided"
        assert (event["language"], event["confidence"], event["outcome"]) == ("ko", 0.93, "hinted")
        assert event["correlation_id"] == "c1"

    def test_values_that_were_not_given_are_left_out(self) -> None:
        r = rig("DEBUG")
        r.telemetry.trace("admitted", correlation_id="c1")
        [event] = r.events
        assert set(event) == {
            "ts", "level", "event", "app_env", "version", "step", "correlation_id",
        }  # fmt: skip

    def test_a_trace_never_changes_a_counter(self) -> None:
        r = rig("DEBUG")
        before = generate_latest(r.telemetry.registry)
        r.telemetry.trace(
            "delivered_via", correlation_id="c1", outcome="ok", slack_method="response_url"
        )
        r.telemetry.trace(
            "offers_selected", correlation_id="c1", recipient_count=3, author_kind="outside"
        )
        assert generate_latest(r.telemetry.registry) == before

    def test_the_method_takes_exactly_the_allowed_fields_and_no_catch_all(self) -> None:
        parameters = inspect.signature(LogTelemetry.trace).parameters
        assert not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())
        assert set(parameters) - {"self", "step"} == TRACE_FIELDS

    @pytest.mark.parametrize(
        ("step", "outcome"),
        [
            ("member_checked", "cache"), ("member_checked", "lookup"),
            ("member_checked", "payload"),
            ("channel_checked", "list"), ("source_read", "missing"),
            ("detection_decided", "from_offer"), ("detection_decided", "no_offer"),
            ("progress_shown", "skipped"), ("retry_note_shown", "failed"),
            ("output_checked", "escaped"), ("delivered_via", "fallback_ok"),
        ],
    )  # fmt: skip
    def test_each_step_accepts_its_own_outcomes(self, step: Any, outcome: str) -> None:
        r = rig("DEBUG")
        r.telemetry.trace(step, correlation_id="c1", outcome=outcome)
        assert r.events[0]["outcome"] == outcome

    @pytest.mark.parametrize(
        ("step", "outcome"),
        [
            ("member_checked", "ok"), ("source_read", "cache"), ("output_checked", "ok"),
            ("delivered_via", "cache"), ("received", "ok"), ("admitted", "lookup"),
            ("detection_decided", "free text about a message"),
        ],
    )  # fmt: skip
    def test_an_outcome_outside_a_steps_list_is_a_bug_and_raises(
        self, step: Any, outcome: str
    ) -> None:
        r = rig("DEBUG")
        with pytest.raises(ValueError, match="outcome"):
            r.telemetry.trace(step, correlation_id="c1", outcome=outcome)
        assert r.events == []

    def test_identifiers_that_do_not_look_like_identifiers_are_dropped(self) -> None:
        r = rig("DEBUG")
        r.telemetry.trace("received", correlation_id="c1", channel_id="has a space and text")
        assert "channel_id" not in r.events[0]


class TestTokenEvents:
    def test_a_failed_token_store_call_is_a_warning_with_its_category_only(self) -> None:
        r = rig()

        r.telemetry.token_store_call(
            operation="write", outcome="error", error_category="storage_failed"
        )
        r.telemetry.token_store_call(operation="read", outcome="ok")
        r.telemetry.token_store_call(operation="write", outcome="conflict")

        [event] = r.events
        assert (event["event"], event["level"]) == ("token_store.failed", "WARNING")
        assert (event["operation"], event["error_category"]) == ("write", "storage_failed")
        assert r.count("translator_token_store_total", operation="write", outcome="error") == 1
        assert r.count("translator_token_store_total", operation="read", outcome="ok") == 1
        assert r.count("translator_token_store_total", operation="write", outcome="conflict") == 1

    def test_a_bad_error_category_is_dropped_not_logged(self) -> None:
        r = rig()

        r.telemetry.token_store_call(
            operation="read", outcome="error", error_category="xoxp-secret text with spaces"
        )

        assert "error_category" not in r.events[0]
        assert "xoxp" not in "".join(r.lines)

    def test_the_stored_gauge_follows_the_count_and_never_goes_below_zero(self) -> None:
        r = rig()

        r.telemetry.tokens_stored(count=4)
        assert r.count("translator_tokens_stored") == 4
        r.telemetry.tokens_stored(count=-1)
        assert r.count("translator_tokens_stored") == 0

    def test_a_token_change_names_the_member_and_the_reason_but_nothing_else(self) -> None:
        r = rig()

        r.telemetry.token_changed(outcome="stored", reason="authorized", user_id="U0123ABCDE")

        [event] = r.events
        assert event["event"] == "token.changed" and event["level"] == "INFO"
        assert (event["outcome"], event["token_reason"], event["user_id"]) == (
            "stored", "authorized", "U0123ABCDE",
        )  # fmt: skip

    def test_a_malformed_member_or_reason_is_dropped(self) -> None:
        r = rig()

        reason: Any = "because I said so"
        r.telemetry.token_changed(outcome="deleted", reason=reason, user_id="not an id")

        [event] = r.events
        assert "token_reason" not in event and "user_id" not in event


def test_a_reply_preview_is_logged_without_text_and_counted() -> None:
    r = rig()

    r.telemetry.reply_previewed(
        entry="reply", outcome="ready", target_language="zh-Hant", edited=False,
        channel_id="C0123ABCDE",
    )  # fmt: skip

    (event,) = r.events
    assert event["event"] == "reply.previewed"
    assert (event["entry"], event["outcome"], event["target_language"], event["edited"]) == (
        "reply",
        "ready",
        "zh-Hant",
        False,
    )
    assert r.count("translator_previews_total", entry="reply", outcome="ready") == 1


def test_a_verification_is_logged_and_counted_by_outcome() -> None:
    r = rig()

    r.telemetry.reply_verified(
        outcome="dropped", entry="reply", language="en", target_language="ko", edited=False,
        channel_id="C0123ABCDE",
    )  # fmt: skip

    (event,) = r.events
    assert (event["event"], event["outcome"], event["language"]) == (
        "reply.verified",
        "dropped",
        "en",
    )
    assert r.count("translator_verifications_total", outcome="dropped") == 1


def test_a_send_names_the_member_and_what_they_saw_and_is_counted() -> None:
    r = rig()

    r.telemetry.reply_send(
        outcome="rejected", edited=True, verification="stale", entry="reply",
        channel_id="C0123ABCDE", user_id="U0MEMBER", message_ts=None,
        slack_error="not_in_channel",
    )  # fmt: skip

    (event,) = r.events
    assert event["event"] == "reply.send"
    assert event["user_id"] == "U0MEMBER"
    assert (event["verification"], event["slack_error"], event["edited"]) == (
        "stale",
        "not_in_channel",
        True,
    )
    assert (
        r.count(
            "translator_replies_total",
            entry="reply",
            outcome="rejected",
            edited="true",
            verification="stale",
        )
        == 1
    )


def test_reply_trace_steps_take_only_their_own_outcomes() -> None:
    r = rig("DEBUG")

    r.telemetry.trace("send_decided", correlation_id="c1", entry="reply", outcome="claimed")

    assert r.events[0]["entry"] == "reply"
    with pytest.raises(ValueError, match="outcome"):
        r.telemetry.trace("verified", outcome="claimed")


class TestOAuthFinished:
    def test_a_stored_authorization_is_info_and_names_the_member(self) -> None:
        r = rig()

        r.telemetry.oauth_finished(outcome="stored", user_id="U0123ABCDE")

        [event] = r.events
        assert (event["event"], event["level"]) == ("oauth.finished", "INFO")
        assert (event["outcome"], event["user_id"]) == ("stored", "U0123ABCDE")
        assert r.count("translator_oauth_total", outcome="stored") == 1

    def test_a_refusal_is_a_warning_and_a_bad_state_names_nobody(self) -> None:
        r = rig()

        r.telemetry.oauth_finished(outcome="bad_state", user_id=None)
        r.telemetry.oauth_finished(outcome="user_mismatch", user_id="U0123ABCDE")

        assert [e["level"] for e in r.events] == ["WARNING", "WARNING"]
        assert "user_id" not in r.events[0]
        assert r.count("translator_oauth_total", outcome="bad_state") == 1
        assert r.count("translator_oauth_total", outcome="user_mismatch") == 1

    def test_an_unknown_outcome_is_counted_as_unknown_and_never_logged_raw(self) -> None:
        r = rig()
        outcome: Any = "xoxp-secret"

        r.telemetry.oauth_finished(outcome=outcome, user_id="not an id")

        assert r.count("translator_oauth_total", outcome="unknown") == 1
        assert "xoxp" not in "".join(r.lines) and "outcome" not in r.events[0]
        assert "user_id" not in r.events[0]

    def test_an_uninstall_has_no_member(self) -> None:
        r = rig()

        r.telemetry.token_changed(outcome="deleted", reason="uninstalled", user_id=None)

        [event] = r.events
        assert event["token_reason"] == "uninstalled" and "user_id" not in event


def test_the_open_drafts_gauge_follows_the_last_report() -> None:
    r = rig()
    r.telemetry.drafts_open(count=3)
    r.telemetry.drafts_open(count=1)
    assert r.count("translator_drafts_open") == 1
    assert r.lines == []


# --- B-01 · LOG_ERROR_DETAIL and the posting-off startup line --------------------------------

DETAIL_FIELDS = {"component", "backend", "object_exists"}
STORE_DETAIL = FailureDetail(
    component="token_store",
    operation="read",
    error_category="invalid_object",
    exception_type="JSONDecodeError",
    backend="file",
    object_exists=True,
)


def detail_rig(on: bool) -> Rig:
    lines: list[str] = []
    telemetry = LogTelemetry(
        app_env="development",
        version="0.1.0",
        sink=lines.append,
        now=lambda: MOMENT,
        error_detail=on,
    )
    return Rig(telemetry, lines)


def send(
    telemetry: LogTelemetry, outcome: Any, detail: FailureDetail | None = None, **kw: Any
) -> None:
    fields: dict[str, Any] = {
        "edited": False,
        "verification": "none",
        "entry": "reply",
        "channel_id": "C0CHAN",
        "user_id": "U0ANA",
        "message_ts": None,
        "slack_error": None,
    }
    fields.update(kw)
    telemetry.reply_send(outcome=outcome, detail=detail, **fields)


class TestErrorDetail:
    def test_a_store_error_send_line_carries_the_stores_detail_when_on(self) -> None:
        r = detail_rig(True)
        send(r.telemetry, "store_error", STORE_DETAIL)

        (line,) = r.events
        assert line["level"] == "WARNING"
        assert {k: line[k] for k in ("component", "operation", "error_category")} == {
            "component": "token_store",
            "operation": "read",
            "error_category": "invalid_object",
        }
        assert (line["exception_type"], line["backend"], line["object_exists"]) == (
            "JSONDecodeError",
            "file",
            True,
        )

    def test_nothing_of_the_detail_is_logged_when_off(self) -> None:
        r = detail_rig(False)
        send(r.telemetry, "store_error", STORE_DETAIL)
        r.telemetry.token_store_call(
            operation="read", outcome="error", error_category="invalid_object", detail=STORE_DETAIL
        )
        r.telemetry.slack_call(method="chat.postMessage", outcome="error", slack_error="not_authed")
        r.telemetry.model_call(record(outcome="timeout", http_status=None))

        for line in r.events:
            assert not DETAIL_FIELDS & set(line), line
            assert "exception_type" not in line

    def test_the_token_store_failure_line_carries_the_detail_when_on(self) -> None:
        r = detail_rig(True)
        r.telemetry.token_store_call(
            operation="read", outcome="error", error_category="invalid_object", detail=STORE_DETAIL
        )
        (line,) = r.events
        assert (line["component"], line["backend"], line["object_exists"]) == (
            "token_store",
            "file",
            True,
        )

    def test_a_slack_failure_names_slack_and_its_error_code_when_on(self) -> None:
        r = detail_rig(True)
        r.telemetry.slack_call(
            method="chat.postMessage", outcome="error", slack_error="channel_not_found"
        )
        (line,) = r.events
        assert (line["component"], line["slack_error"], line["operation"]) == (
            "slack",
            "channel_not_found",
            "chat.postMessage",
        )

    def test_a_rejected_send_names_slack_and_its_error_code_when_on(self) -> None:
        r = detail_rig(True)
        send(r.telemetry, "rejected", slack_error="not_in_channel")
        (line,) = r.events
        assert (line["component"], line["slack_error"]) == ("slack", "not_in_channel")

    def test_a_failed_model_call_names_the_translator_when_on(self) -> None:
        r = detail_rig(True)
        r.telemetry.model_call(
            record(outcome="timeout", http_status=None, exception_type="TimeoutError")
        )
        (line,) = r.events
        assert (line["component"], line["error_category"]) == ("translator", "timeout")
        assert line["exception_type"] == "TimeoutError"  # B-01 L1

    def test_a_failed_detection_names_the_classifier_when_on(self) -> None:
        """CR-15: Lingua detection is not the translator."""
        r = detail_rig(True)
        r.telemetry.model_call(
            record(
                operation="detect",
                provider="lingua",
                outcome="invalid_response",
                http_status=None,
                exception_type="RuntimeError",
            )
        )
        (line,) = r.events
        assert (line["component"], line["exception_type"]) == ("classifier", "RuntimeError")

    def test_a_model_call_exception_class_is_not_logged_when_off(self) -> None:
        r = detail_rig(False)
        r.telemetry.model_call(
            record(outcome="timeout", http_status=None, exception_type="TimeoutError")
        )
        (line,) = r.events
        assert "exception_type" not in line and "component" not in line

    def test_an_exception_class_outside_the_safe_shape_is_dropped(self) -> None:
        r = detail_rig(True)
        r.telemetry.model_call(
            record(outcome="timeout", http_status=None, exception_type="Bad Name: text")
        )
        (line,) = r.events
        assert "exception_type" not in line

    def test_an_oauth_exchange_failure_carries_slacks_code_and_the_detail(self) -> None:
        r = detail_rig(True)
        r.telemetry.oauth_finished(
            outcome="exchange_failed",
            user_id="U0ANA",
            slack_error="bad_redirect_uri",
            detail=FailureDetail(
                component="slack",
                operation="oauth.v2.access",
                error_category="exchange_failed",
                exception_type="SlackApiError",
            ),
        )
        (line,) = r.events
        assert line["slack_error"] == "bad_redirect_uri"
        assert (line["component"], line["operation"], line["exception_type"]) == (
            "slack",
            "oauth.v2.access",
            "SlackApiError",
        )

    def test_an_oauth_exchange_failure_keeps_slacks_code_when_off(self) -> None:
        r = detail_rig(False)
        r.telemetry.oauth_finished(
            outcome="exchange_failed", user_id="U0ANA", slack_error="invalid_code", detail=None
        )
        (line,) = r.events
        assert line["slack_error"] == "invalid_code"
        assert "component" not in line

    def test_a_posting_disabled_send_names_the_settings_when_on(self) -> None:
        r = detail_rig(True)
        send(r.telemetry, "posting_disabled")
        (line,) = r.events
        assert line["outcome"] == "posting_disabled"
        assert (line["component"], line["error_category"]) == ("settings", "posting_disabled")

    def test_success_lines_never_carry_detail(self) -> None:
        r = detail_rig(True)
        send(r.telemetry, "posted", message_ts="1700000000.000100")
        r.telemetry.model_call(record())
        for line in r.events:
            assert not DETAIL_FIELDS & set(line)

    def test_a_detail_value_outside_the_safe_shapes_is_dropped(self) -> None:
        r = detail_rig(True)
        unsafe = FailureDetail(
            component="token_store",
            operation="read /Users/someone/tokens.json",
            error_category="invalid object: {secret}",
            exception_type="Bad Name!",
            backend="/Users/someone",
        )
        send(r.telemetry, "store_error", unsafe)
        (line,) = r.events
        joined = json.dumps(line)
        assert "/Users" not in joined and "secret" not in joined and "Bad Name" not in joined
        assert line["component"] == "token_store"


class TestPostingOff:
    def test_the_startup_line_names_settings_only(self) -> None:
        r = rig()
        r.telemetry.startup_posting_off(missing=["TOKENS_URI", "SLACK_CLIENT_ID"])
        (line,) = r.events
        assert line["event"] == "startup.posting_off"
        assert line["level"] == "WARNING"
        assert line["missing_settings"] == ["TOKENS_URI", "SLACK_CLIENT_ID"]

    def test_anything_that_is_not_a_known_setting_name_is_dropped(self) -> None:
        r = rig()
        r.telemetry.startup_posting_off(missing=["TOKENS_URI", "file:///Users/someone", "xoxp-1"])
        (line,) = r.events
        assert line["missing_settings"] == ["TOKENS_URI"]


class TestSettingsEvents:
    """21.12: the settings lines carry fixed categories and counts, never a user ID or text."""

    def test_startup_without_settings_names_the_key_only(self) -> None:
        r = rig()
        r.telemetry.startup_settings_off()
        [line] = r.events
        assert (line["event"], line["level"], line["missing_settings"]) == (
            "startup.settings_off",
            "WARNING",
            ["SETTINGS_URI"],
        )

    def test_a_load_counts_the_languages_and_sets_the_gauge(self) -> None:
        r = rig()
        r.telemetry.settings_loaded(
            source="refresh", seeded=False, languages=("team", "team", "customer")
        )
        [line] = r.events
        assert {k: line[k] for k in ("event", "source", "seeded", "language_count",
                                     "customer_count")} == {
            "event": "settings.loaded", "source": "refresh", "seeded": False,
            "language_count": 3, "customer_count": 1,
        }  # fmt: skip
        assert r.count("translator_settings_languages", role="team") == 2
        assert r.count("translator_settings_languages", role="customer") == 1

    def test_reads_are_counted_by_source_and_outcome(self) -> None:
        r = rig()
        r.telemetry.settings_read(source="startup", outcome="seeded")
        r.telemetry.settings_read(source="refresh", outcome="error")
        r.telemetry.settings_read(source="refresh", outcome="error")
        assert r.count("translator_settings_reads_total", source="refresh", outcome="error") == 2
        assert r.count("translator_settings_reads_total", source="startup", outcome="seeded") == 1
        assert r.events == [], "reads are counted, not logged"

    def test_an_invalid_object_gives_its_reason_only_with_detail_on(self) -> None:
        off, on = detail_rig(False), detail_rig(True)
        for r in (off, on):
            r.telemetry.settings_invalid(source="refresh", reason="duplicate_code")
        assert off.events[0]["error_category"] == "invalid_object"
        assert "invalid_reason" not in off.events[0]
        assert (on.events[0]["invalid_reason"], on.events[0]["component"]) == (
            "duplicate_code",
            "settings",
        )

    def test_an_outage_line_carries_the_storage_detail_only_when_on(self) -> None:
        detail = FailureDetail(
            component="settings", operation="read", error_category="storage_failed",
            exception_type="PermissionError", backend="s3", object_exists=None,
        )  # fmt: skip
        off, on = detail_rig(False), detail_rig(True)
        for r in (off, on):
            r.telemetry.settings_unavailable(source="startup", detail=detail)
        assert off.events[0] == {
            **{k: off.events[0][k] for k in ("ts", "level", "app_env", "version")},
            "event": "settings.unavailable", "source": "startup", "error_category": "storage",
        }  # fmt: skip
        line = on.events[0]
        assert (line["component"], line["backend"], line["exception_type"]) == (
            "settings", "s3", "PermissionError",
        )  # fmt: skip
        assert line["error_category"] == "storage"

    def test_a_change_is_one_line_and_one_count_without_the_person(self) -> None:
        r = rig()
        r.telemetry.settings_changed(
            correlation_id="c-7", action="remove", language="ko", role="customer",
            outcome="not_admin", attempts=1,
        )  # fmt: skip
        [line] = r.events
        assert {k: line[k] for k in ("event", "action", "language", "role", "outcome",
                                     "attempts", "correlation_id")} == {
            "event": "settings.changed", "action": "remove", "language": "ko",
            "role": "customer", "outcome": "not_admin", "attempts": 1, "correlation_id": "c-7",
        }  # fmt: skip
        assert "user_id" not in line
        assert (
            r.count("translator_settings_changes_total", action="remove", outcome="not_admin") == 1
        )

    def test_values_outside_the_closed_sets_are_not_logged(self) -> None:
        r = rig()
        r.telemetry.settings_changed(
            correlation_id="has spaces", action="drop", language="U0123SECRET",  # type: ignore[arg-type]
            role="boss", outcome="whatever", attempts=7,  # type: ignore[arg-type]
        )  # fmt: skip
        [line] = r.events
        assert (line["action"], line["outcome"], line["language"]) == ("other", "other", "other")
        assert not {"role", "attempts", "correlation_id"} & set(line)
        assert "U0123SECRET" not in r.lines[0]


def test_not_editable_carries_the_health_only_with_detail_on() -> None:
    off, on = detail_rig(False), detail_rig(True)
    for r in (off, on):
        r.telemetry.settings_changed(
            correlation_id="c-1", action="add", language="vi", role="customer",
            outcome="not_editable", attempts=1, health="invalid",
        )  # fmt: skip
        r.telemetry.settings_changed(
            correlation_id="c-2", action="add", language="vi", role="customer",
            outcome="saved", attempts=1, health="ok",
        )  # fmt: skip
    assert "health" not in off.events[0] and "health" not in off.events[1]
    assert on.events[0]["health"] == "invalid" and "health" not in on.events[1]
