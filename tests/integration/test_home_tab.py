"""FLOW-12 to FLOW-14 through Bolt and the fake Slack: acknowledgements first (REQ-01), the
dialogs' answers, `users.info` admin facts and fresh lookups (IF-12), `views.publish` and its
rate limit (21.8), and the manifests (MAN-04). Make drill rows H1 to H7 cover the whole flows."""

import json
from pathlib import Path
from typing import Any

import pytest
from slack_sdk.web.async_client import AsyncWebClient
from tests.integration.conftest import Harness
from tests.support.fake_ports import FakeClock, RecordingTelemetry
from tests.support.fake_slack import FakeSlackServer
from tests.support.home_payloads import (
    add_click,
    add_submission,
    home_opened,
    remove_submission,
    row_click,
)
from tests.support.payloads import MEMBER

from slack_translator.infrastructure.slack_gateway import SlackGateway
from slack_translator.infrastructure.telemetry import LogTelemetry

ADMIN = "U0ADMIN001"
ROOT = Path(__file__).resolve().parents[2]


def published(h: Harness) -> list[dict[str, Any]]:
    views = [c.payload.get("view") for c in h.slack.calls_of("views.publish")]
    return [json.loads(v) if isinstance(v, str) else v for v in views]  # type: ignore[misc]


class TestAcknowledgedFirst:
    @pytest.mark.parametrize(
        "payload",
        [
            add_click(user=ADMIN),
            row_click("to_team", "ko", user=ADMIN),
            row_click("remove", "ko", user=ADMIN),
        ],
        ids=["settings_add", "settings_row", "settings_row remove"],
    )
    async def test_buttons_and_menus_acknowledge_before_any_slack_call(
        self, h: Harness, payload: dict[str, Any]
    ) -> None:
        h.slack.add_user(ADMIN, is_admin=True)
        response, elapsed = await h.deliver(payload)
        await h.app.registry.drain()

        assert response is not None and response.status == 200 and not response.body
        assert elapsed < 1
        assert h.timeline[0] == "telemetry:ack_observed"
        h.slack.assert_no_public_writes()

    async def test_the_tab_opening_is_acknowledged_by_bolt_then_published(self, h: Harness) -> None:
        response = await h.deliver_and_settle(home_opened(MEMBER))

        assert response is not None and response.status == 200
        assert len(h.slack.calls_of("views.publish")) == 1
        assert h.slack.calls_of("views.publish")[0].payload["user_id"] == MEMBER

    async def test_the_remove_dialog_closes_at_once(self, h: Harness) -> None:
        response = await h.deliver_and_settle(remove_submission("ko", user=MEMBER))

        assert response is not None and response.status == 200 and not response.body

    async def test_the_add_dialog_answers_errors_inside_its_acknowledgement(
        self, h: Harness
    ) -> None:
        h.slack.add_user(ADMIN, is_admin=True)

        response, elapsed = await h.deliver(add_submission("ko", user=ADMIN))

        assert response is not None and elapsed < 2.5
        assert json.loads(response.body) == {
            "response_action": "errors",
            "errors": {
                "language_pick": "Korean is already in the list. To change its role, use the "
                "menu on its row."
            },
        }
        assert not h.slack.calls_of("views.publish")


class TestTamperedPayloads:
    @pytest.mark.parametrize(
        "payload",
        [
            row_click("to_team", "ko", value="make_team:ko"),
            row_click("to_team", "ko", value='{"v":1,"op":"delete","code":"ko"}'),
            remove_submission("KO"),
            remove_submission(""),
        ],
    )
    async def test_are_counted_and_ignored_without_output(
        self, h: Harness, payload: dict[str, Any]
    ) -> None:
        response = await h.deliver_and_settle(payload)

        assert response is not None and response.status == 200
        assert [c.method for c in h.slack.calls if c.kind != "read"] == []
        assert h.telemetry.named("internal_error")[0].fields["exception_type"] == "InvalidPayload"

    async def test_a_payload_without_a_user_is_ignored(self, h: Harness) -> None:
        payload = add_click()
        del payload["user"]
        await h.deliver_and_settle(payload)
        assert not h.slack.calls_of("views.open")


class TestWithoutSettingsUri:
    async def test_an_admin_sees_the_not_set_up_line_and_no_controls(self, h: Harness) -> None:
        h.slack.add_user(ADMIN, is_admin=True)

        await h.deliver_and_settle(home_opened(ADMIN))

        (view,) = published(h)
        status = next(b for b in view["blocks"] if b.get("block_id") == "settings_status")
        assert status["elements"][0]["text"].startswith("Language changes aren’t set up")
        assert not any("accessory" in b for b in view["blocks"])
        assert [e.fields["view"] for e in h.telemetry.named("home_published")] == ["admin"]


@pytest.fixture(name="slack")
async def fake_slack() -> Any:
    server = FakeSlackServer()
    await server.start()
    yield server
    await server.stop()


def gateway(slack: FakeSlackServer) -> tuple[SlackGateway, FakeClock, RecordingTelemetry]:
    clock, telemetry = FakeClock(), RecordingTelemetry()
    client = AsyncWebClient(token="xoxb-test", base_url=slack.api_base_url)
    return SlackGateway(client, telemetry, clock), clock, telemetry


class TestGateway:
    @pytest.mark.parametrize(
        ("flags", "admin"),
        [
            ({"is_admin": True}, True),
            ({"is_owner": True}, True),
            ({"is_primary_owner": True}, True),
            ({}, False),
            ({"is_admin": "yes"}, False),
        ],
    )
    async def test_the_admin_flag_comes_from_users_info(
        self, slack: FakeSlackServer, flags: dict[str, Any], admin: bool
    ) -> None:
        slack.add_user(ADMIN, **flags)
        directory, _, _ = gateway(slack)

        found = await directory.user_facts(ADMIN)

        assert found is not None and found.is_workspace_admin is admin

    async def test_a_fresh_lookup_skips_the_cache_and_refreshes_it(
        self, slack: FakeSlackServer
    ) -> None:
        slack.add_user(ADMIN, is_admin=True)
        directory, _, _ = gateway(slack)
        await directory.user_facts(ADMIN)
        slack.users[ADMIN]["is_admin"] = False

        cached = await directory.user_facts(ADMIN)
        fresh = await directory.user_facts(ADMIN, fresh=True)
        after = await directory.user_facts(ADMIN)

        assert cached is not None and cached.is_workspace_admin
        assert fresh is not None and not fresh.is_workspace_admin
        assert after is not None and not after.is_workspace_admin
        assert len(slack.calls_of("users.info")) == 2

    async def test_publish_sends_the_view_for_one_person(self, slack: FakeSlackServer) -> None:
        publisher, _, telemetry = gateway(slack)

        answer = await publisher.publish_home(MEMBER, {"type": "home", "blocks": []})

        assert answer == ("ok", None)
        (call,) = slack.calls_of("views.publish")
        assert call.payload["user_id"] == MEMBER and call.kind == "private_write"
        assert telemetry.named("slack_call")[0].fields["outcome"] == "ok"

    async def test_a_short_rate_limit_is_waited_out_once(self, slack: FakeSlackServer) -> None:
        slack.fail_next("views.publish", "ratelimited", status=429, retry_after=10)
        publisher, clock, _ = gateway(slack)

        answer = await publisher.publish_home(MEMBER, {"type": "home", "blocks": []})

        assert answer == ("ok", None)
        assert clock.slept == [10.0]
        assert len(slack.calls_of("views.publish")) == 2

    @pytest.mark.parametrize("retry_after", [11, None])
    async def test_a_long_or_unknown_rate_limit_gives_up(
        self, slack: FakeSlackServer, retry_after: float | None
    ) -> None:
        slack.fail_next("views.publish", "ratelimited", status=429, retry_after=retry_after)
        publisher, clock, _ = gateway(slack)

        answer = await publisher.publish_home(MEMBER, {"type": "home", "blocks": []})

        assert answer == ("rate_limited", "ratelimited")
        assert clock.slept == [] and len(slack.calls_of("views.publish")) == 1

    async def test_a_second_rate_limit_gives_up(self, slack: FakeSlackServer) -> None:
        for _ in range(2):
            slack.fail_next("views.publish", "ratelimited", status=429, retry_after=1)
        publisher, clock, _ = gateway(slack)

        answer = await publisher.publish_home(MEMBER, {"type": "home", "blocks": []})

        assert answer == ("rate_limited", "ratelimited")
        assert clock.slept == [1.0]

    async def test_any_other_failure_gives_up_with_slack_s_code(
        self, slack: FakeSlackServer
    ) -> None:
        slack.fail_next("views.publish", "invalid_blocks")
        publisher, _, _ = gateway(slack)

        assert await publisher.publish_home(MEMBER, {"type": "home"}) == (
            "failed",
            "invalid_blocks",
        )

    async def test_an_unexpected_error_gives_up(
        self, slack: FakeSlackServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        publisher, _, _ = gateway(slack)

        async def broken(**_: Any) -> None:
            raise OSError("connection reset")

        monkeypatch.setattr(publisher._client, "views_publish", broken)  # pyright: ignore[reportPrivateUsage]

        assert await publisher.publish_home(MEMBER, {"type": "home"}) == ("failed", None)


class TestHomePublishedEvent:
    def test_the_line_and_the_counter(self) -> None:
        lines: list[str] = []
        telemetry = LogTelemetry(app_env="staging", version="t", sink=lines.append)

        telemetry.home_published(view="admin", outcome="ok")
        telemetry.home_published(view="empty", outcome="failed", slack_error="invalid_blocks")
        telemetry.home_published(view="bogus", outcome="odd", slack_error="Not A Code!")  # type: ignore[arg-type]

        events = [json.loads(line) for line in lines]
        assert [(e["event"], e["level"], e["view"], e["outcome"]) for e in events] == [
            ("home.published", "INFO", "admin", "ok"),
            ("home.published", "WARNING", "empty", "failed"),
            ("home.published", "WARNING", "read_only", "failed"),
        ]
        assert events[1]["slack_error"] == "invalid_blocks" and "slack_error" not in events[2]
        sample = telemetry.registry.get_sample_value
        assert sample("translator_home_publishes_total", {"view": "admin", "outcome": "ok"}) == 1
        assert (
            sample("translator_home_publishes_total", {"view": "read_only", "outcome": "failed"})
            == 1
        )

    def test_a_home_refusal_has_no_channel(self) -> None:
        lines: list[str] = []
        telemetry = LogTelemetry(app_env="staging", version="t", sink=lines.append)

        telemetry.request_refused(
            reason="email_domain", entry="home", correlation_id="c1", team_id="T0HOME",
            channel_id=None,
        )  # fmt: skip

        event = json.loads(lines[0])
        assert event["entry"] == "home" and "channel_id" not in event


@pytest.mark.parametrize("env", ["development", "staging"])
def test_man_04_each_manifest_enables_the_home_tab(env: str) -> None:
    text = (ROOT / "slack" / f"manifest.{env}.yaml").read_text("utf-8")
    lines = [line.split("#")[0].rstrip() for line in text.splitlines()]

    app_home = lines.index("  app_home:")
    assert lines[app_home + 1].strip() == "home_tab_enabled: true"
    events = lines.index("    bot_events:")
    subscribed = []
    for line in lines[events + 1 :]:
        if not line.startswith("      - "):
            break
        subscribed.append(line.removeprefix("      - "))
    assert "app_home_opened" in subscribed
    assert "    is_enabled: true" in lines  # interactivity: buttons, menus and dialogs
    # ADR-016: a static_select needs no options endpoint.
    assert "message_menu_options_url" not in text


async def test_a_slow_lookup_at_the_add_dialog_still_saves_in_the_background(
    h: Harness,
) -> None:
    h.slack.add_user(ADMIN, is_admin=True)
    h.slack.delay_next("users.info", 3.0)

    response, elapsed = await h.deliver(add_submission("ja", user=ADMIN))
    await h.app.registry.drain()

    assert response is not None and not response.body and elapsed < 3
    (view,) = published(h)
    notice = next(b for b in view["blocks"] if b.get("block_id") == "settings_notice")
    # Settings are off in this harness, so the background path answers with its notice.
    assert notice["text"]["text"] == (
        "Your change to Japanese wasn’t saved because language changes aren’t set up here."
    )
