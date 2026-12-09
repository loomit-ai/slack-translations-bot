"""FLOW-06 / TS-11 · The callback driven through the real web application (REQ-18).

Real signed links, real Slack OAuth client against the fake Slack, the real object token store on
a fake object, and the real aiohttp routes with their headers.
"""

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from aiohttp.test_utils import TestClient, TestServer
from prometheus_client import generate_latest
from pydantic import SecretStr
from tests.support.fake_object_storage import FakeObjectStorage
from tests.support.fake_ports import FakeClock, FakeDirectory
from tests.support.fake_slack import FakeSlackServer

from slack_translator.actions.complete_authorization import CompleteAuthorization
from slack_translator.actions.translate_message import HomeWorkspace
from slack_translator.delivery.http.health import Readiness, build_health_app
from slack_translator.delivery.http.oauth import HEADERS, oauth_routes
from slack_translator.domain.messages import UserFacts
from slack_translator.infrastructure.authorization_links import SignedAuthorizationLinks
from slack_translator.infrastructure.slack_oauth import SlackOAuth
from slack_translator.infrastructure.telemetry import LogTelemetry
from slack_translator.infrastructure.token_store import ObjectTokenStore

ANA = "U0ANA"
DRAFT = "q7Hc2mZ4T1yVb0sXw9KdLg"
PATH = "/slack/oauth/callback"
TOKEN = "xoxp-granted-secret"
CLIENT_SECRET = "client-secret-value"
STATE_SECRET = "s" * 40
MEMBER = UserFacts("T0HOME", False, False, False, "x3mads.com")


@dataclass
class Rig:
    client: TestClient
    slack: FakeSlackServer
    links: SignedAuthorizationLinks
    storage: FakeObjectStorage
    store: ObjectTokenStore
    telemetry: LogTelemetry
    detail: bool
    lines: list[str]
    resumed: list[str]
    clock: FakeClock

    def state(self, user: str = ANA) -> str:
        return parse_qs(urlsplit(self.links.link_for(user, DRAFT)).query)["state"][0]


@pytest.fixture(
    params=[("INFO", False), ("DEBUG", False), ("DEBUG", True)],
    ids=["INFO", "DEBUG", "DEBUG-detail_on"],
)
async def rig(request: pytest.FixtureRequest) -> AsyncIterator[Rig]:
    lines: list[str] = []
    level, detail = request.param
    telemetry = LogTelemetry(
        app_env="development",
        version="test",
        log_level=level,
        sink=lines.append,
        error_detail=detail,
    )
    clock = FakeClock()
    slack = FakeSlackServer()
    await slack.start()
    storage = FakeObjectStorage()
    store = ObjectTokenStore(storage=storage, telemetry=telemetry, clock=clock)
    await store.start("T0HOME")
    home = HomeWorkspace()
    home.team_id = "T0HOME"
    links = SignedAuthorizationLinks(
        client_id="123.456",
        redirect_url=f"https://localhost:8443{PATH}",
        state_secret=SecretStr(STATE_SECRET),
        clock=clock,
        team_id=lambda: "T0HOME",
    )
    resumed: list[str] = []

    async def after(draft_id: str) -> bool:
        resumed.append(draft_id)
        return True

    action = CompleteAuthorization(
        links=links,
        slack=SlackOAuth(
            client_id="123.456",
            client_secret=SecretStr(CLIENT_SECRET),
            redirect_url=f"https://localhost:8443{PATH}",
            api_base_url=slack.api_base_url,
        ),
        tokens=store,
        directory=FakeDirectory([], {ANA: MEMBER}),
        home=home,
        allowed_domains={"x3mads.com"},
        telemetry=telemetry,
        after_authorization=after,
    )
    app = build_health_app(Readiness(), telemetry.registry, oauth_routes(action, PATH))
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield Rig(client, slack, links, storage, store, telemetry, detail, lines, resumed, clock)
    finally:
        await client.close()
        await slack.stop()


async def test_a_member_who_authorizes_gets_the_success_page_and_a_stored_token(rig: Rig) -> None:
    rig.slack.grant("good-code", user=ANA, token=TOKEN)

    response = await rig.client.get(PATH, params={"state": rig.state(), "code": "good-code"})

    assert response.status == 200
    body = await response.text()
    assert "<h1>Authorization complete</h1>" in body
    assert "Return to Slack, review your reply and choose Send." in body
    assert (await rig.store.get(ANA)) is not None
    assert rig.storage.data is not None and TOKEN in rig.storage.data.decode()
    assert rig.resumed == [DRAFT]
    assert rig.slack.revoked_tokens == []
    assert [c.method for c in rig.slack.oauth_calls()] == ["oauth.v2.access"]


async def test_every_page_carries_the_security_headers_and_fixed_text(rig: Rig) -> None:
    rig.slack.grant("good-code", user=ANA, token=TOKEN)
    responses = [
        await rig.client.get(PATH, params={"state": rig.state(), "code": "good-code"}),
        await rig.client.get(PATH, params={"state": rig.state(), "error": "access_denied"}),
        await rig.client.get(PATH, params={"state": "forged", "code": "x"}),
        await rig.client.get(PATH),
    ]

    for response in responses:
        for name, value in HEADERS.items():
            assert response.headers[name] == value
        assert response.headers["Content-Type"].startswith("text/html")
    texts = [await r.text() for r in responses]
    assert "<h1>Authorization cancelled</h1>" in texts[1]
    assert "<h1>Authorization link expired</h1>" in texts[2] and responses[2].status == 400
    assert "<h1>Authorization link expired</h1>" in texts[3]
    assert all("<title>" in t and "loomit Translator" in t and "<main>" in t for t in texts)


async def test_a_forged_state_costs_no_call_to_slack(rig: Rig) -> None:
    rig.slack.grant("good-code", user=ANA, token=TOKEN)

    for state in ("forged", rig.state().replace(".", ".AA", 1), ""):
        response = await rig.client.get(PATH, params={"state": state, "code": "good-code"})
        assert response.status == 400

    assert rig.slack.oauth_calls() == []
    assert rig.slack.calls == []
    assert rig.storage.write_attempts == 0


async def test_a_state_cannot_be_replayed(rig: Rig) -> None:
    rig.slack.grant("good-code", user=ANA, token=TOKEN)
    params = {"state": rig.state(), "code": "good-code"}

    first = await rig.client.get(PATH, params=params)
    second = await rig.client.get(PATH, params=params)

    assert (first.status, second.status) == (200, 400)
    assert len(rig.slack.oauth_calls()) == 1


async def test_a_token_for_another_member_is_revoked_and_never_stored(rig: Rig) -> None:
    rig.slack.grant("code", user="U0OTHER", token=TOKEN)

    response = await rig.client.get(PATH, params={"state": rig.state(), "code": "code"})

    assert response.status == 400
    assert "<h1>Authorization failed</h1>" in await response.text()
    assert rig.slack.revoked_tokens == [TOKEN]
    assert rig.storage.write_attempts == 0 and rig.resumed == []


async def test_a_token_that_cannot_be_stored_is_revoked(rig: Rig) -> None:
    rig.slack.grant("code", user=ANA, token=TOKEN)
    rig.storage.fail_writes = 5

    response = await rig.client.get(PATH, params={"state": rig.state(), "code": "code"})

    assert response.status == 400
    assert rig.slack.revoked_tokens == [TOKEN]
    assert rig.storage.data is None


async def test_nothing_from_the_request_is_echoed_or_logged(rig: Rig) -> None:
    marker = "MARKER-8f2c1a"
    state = rig.state()
    rig.slack.grant(marker, user=ANA, token=TOKEN)

    responses = [
        await rig.client.get(PATH, params={"state": state, "code": marker}),
        await rig.client.get(PATH, params={"state": f"{marker}{state}", "code": marker}),
        await rig.client.get(f"{PATH}?error={quote(marker)}&state={quote(marker)}"),
        await rig.client.get(PATH, params={"state": state, "error": marker}),
    ]

    everything = "\n".join(
        [*rig.lines, generate_latest(rig.telemetry.registry).decode()]
        + [await r.text() for r in responses]
    )
    for secret in (marker, state, TOKEN, CLIENT_SECRET, STATE_SECRET):
        assert secret not in everything
        assert json.dumps(secret)[1:-1] not in everything
    assert "token.changed" in everything, "the safe control is visible"


def finished(rig: Rig) -> dict[str, object]:
    (line,) = [json.loads(x) for x in rig.lines if '"oauth.finished"' in x]
    return line


async def test_oauth_exchange_failure_slack_code_with_detail_on(rig: Rig) -> None:
    """B-01 M1: Slack's error code for a refused exchange is logged; detail names the call."""
    response = await rig.client.get(PATH, params={"state": rig.state(), "code": "ungranted"})

    assert response.status == 400
    line = finished(rig)
    assert line["outcome"] == "exchange_failed"
    assert line["slack_error"] == "bad_code"
    if rig.detail:
        assert (line["component"], line["operation"], line["error_category"]) == (
            "slack",
            "oauth.v2.access",
            "exchange_failed",
        )
        assert line["exception_type"] == "SlackApiError"
    else:
        assert not {"component", "exception_type", "backend"} & set(line)
    assert "ungranted" not in "\n".join(rig.lines)


@pytest.mark.parametrize("code", ["bad_redirect_uri", "invalid_code", "invalid_client_id"])
async def test_each_slack_exchange_error_code_is_logged(rig: Rig, code: str) -> None:
    rig.slack.oauth_codes["c"] = {"ok": False, "error": code}

    await rig.client.get(PATH, params={"state": rig.state(), "code": "c"})

    assert finished(rig)["slack_error"] == code


async def test_a_token_store_failure_on_authorization_carries_the_stores_detail(rig: Rig) -> None:
    rig.slack.grant("code", user=ANA, token=TOKEN)
    rig.storage.fail_writes = 5

    await rig.client.get(PATH, params={"state": rig.state(), "code": "code"})

    line = finished(rig)
    assert line["outcome"] == "store_failed"
    if rig.detail:
        assert (line["component"], line["operation"], line["error_category"]) == (
            "token_store",
            "write",
            "storage_failed",
        )
    else:
        assert "component" not in line
