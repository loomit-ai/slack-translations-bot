"""IF-09 · The signed state: bound to member and draft, short-lived, single-use, one run."""

import base64
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import SecretStr
from tests.support.model_fakes import SteppingClock

from slack_translator.domain.authorization import STATE_LIFETIME
from slack_translator.infrastructure.authorization_links import (
    AUTHORIZE_URL,
    SignedAuthorizationLinks,
)

SECRET = SecretStr("s" * 40)
REDIRECT = "https://localhost:8443/slack/oauth/callback"
DRAFT = "q7Hc2mZ4T1yVb0sXw9KdLg"


def make(
    clock: SteppingClock | None = None, secret: SecretStr = SECRET, team: str | None = "T0HOME"
) -> tuple[SignedAuthorizationLinks, SteppingClock]:
    clock = clock or SteppingClock()
    links = SignedAuthorizationLinks(
        client_id="123.456",
        redirect_url=REDIRECT,
        state_secret=secret,
        clock=clock,
        team_id=lambda: team,
    )
    return links, clock


def state_of(link: str) -> str:
    return parse_qs(urlsplit(link).query)["state"][0]


def test_the_link_asks_for_the_user_scope_only_and_names_the_workspace() -> None:
    links, _ = make()

    link = links.link_for("U0ANA", DRAFT)

    parts = urlsplit(link)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == AUTHORIZE_URL
    query = parse_qs(parts.query)
    assert query["client_id"] == ["123.456"]
    assert query["user_scope"] == ["chat:write"]
    assert "scope" not in query, "no bot scope is requested"
    assert query["redirect_uri"] == [REDIRECT]
    assert query["team"] == ["T0HOME"]
    assert len(query["state"]) == 1


def test_a_link_before_the_workspace_is_known_leaves_the_team_out() -> None:
    links, _ = make(team=None)

    assert "team" not in parse_qs(urlsplit(links.link_for("U0ANA", DRAFT)).query)


def test_the_state_reads_back_the_member_and_the_draft() -> None:
    links, clock = make()

    state = links.read_state(state_of(links.link_for("U0ANA", DRAFT)))

    assert state is not None
    assert (state.user_id, state.draft_id) == ("U0ANA", DRAFT)
    assert state.expires_at == pytest.approx(clock.now() + STATE_LIFETIME)


def test_the_state_expires_after_ten_minutes() -> None:
    links, clock = make()
    state = state_of(links.link_for("U0ANA", DRAFT))

    clock._now += STATE_LIFETIME - 1  # pyright: ignore[reportPrivateUsage]
    assert links.read_state(state) is not None
    clock._now += 2  # pyright: ignore[reportPrivateUsage]
    assert links.read_state(state) is None


def test_a_state_works_for_one_authorization_only() -> None:
    links, _ = make()
    text = state_of(links.link_for("U0ANA", DRAFT))
    state = links.read_state(text)
    assert state is not None

    links.mark_used(state)

    assert links.read_state(text) is None


def test_two_links_for_the_same_draft_have_their_own_nonces() -> None:
    links, _ = make()
    first = state_of(links.link_for("U0ANA", DRAFT))
    second = state_of(links.link_for("U0ANA", DRAFT))
    used = links.read_state(first)
    assert used is not None

    links.mark_used(used)

    assert first != second
    assert links.read_state(second) is not None


def test_used_nonces_are_forgotten_once_they_could_not_be_used_anyway() -> None:
    links, clock = make()
    state = links.read_state(state_of(links.link_for("U0ANA", DRAFT)))
    assert state is not None
    links.mark_used(state)

    clock._now += STATE_LIFETIME + 1  # pyright: ignore[reportPrivateUsage]
    links.read_state(state_of(links.link_for("U0BEN", DRAFT)))

    assert links._used == {}  # pyright: ignore[reportPrivateUsage]


def test_a_state_signed_with_another_secret_is_refused() -> None:
    other, _ = make(secret=SecretStr("o" * 40))
    mine, _ = make()

    assert mine.read_state(state_of(other.link_for("U0ANA", DRAFT))) is None


def test_a_state_from_before_a_restart_is_refused() -> None:
    first, clock = make()
    text = state_of(first.link_for("U0ANA", DRAFT))
    after_restart, _ = make(clock)

    assert after_restart.read_state(text) is None


def test_changing_any_part_of_the_state_breaks_the_signature() -> None:
    links, _ = make()
    body, _, signature = state_of(links.link_for("U0ANA", DRAFT)).partition(".")
    raw = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    raw["u"] = "U0EVIL"
    forged = base64.urlsafe_b64encode(json.dumps(raw).encode()).rstrip(b"=").decode()

    assert links.read_state(f"{forged}.{signature}") is None
    assert links.read_state(f"{body}.{signature[:-2]}AA") is None


@pytest.mark.parametrize(
    "garbage",
    [
        "",
        ".",
        "abc",
        "abc.def",
        "a.b.c",
        "!!!.???",
        "x" * 5000,
        "e30.e30",
        "eyJ1IjoxfQ.AAAA",
    ],
)
def test_garbage_is_refused_without_an_error(garbage: str) -> None:
    links, _ = make()

    assert links.read_state(garbage) is None


def test_a_correctly_signed_state_with_the_wrong_shape_is_refused() -> None:
    links, clock = make()
    for payload in (
        {"u": "U0ANA"},
        {"u": 5, "d": DRAFT, "n": "n" * 22, "e": clock.now() + 60, "r": "x"},
        [1, 2],
    ):
        body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
        signature = links._sign(body)  # pyright: ignore[reportPrivateUsage]
        text = f"{body}.{base64.urlsafe_b64encode(signature).rstrip(b'=').decode()}"
        assert links.read_state(text) is None


@pytest.mark.parametrize(
    ("user", "draft"), [("", DRAFT), ("U0ANA", ""), ("bad id", DRAFT), ("U0ANA", "short")]
)
def test_a_link_for_something_that_is_not_an_id_is_refused(user: str, draft: str) -> None:
    links, _ = make()

    with pytest.raises(ValueError):
        links.link_for(user, draft)
