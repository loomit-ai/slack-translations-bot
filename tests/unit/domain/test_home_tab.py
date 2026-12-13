"""SLK-06 values, the Add dialog's checks from memory (D-2) and the last-change line (UI-48)."""

import json
from datetime import UTC, datetime

import pytest

from slack_translator.domain.home_tab import (
    HomeTab,
    check_add,
    encode_row_value,
    language_name,
    last_change,
    parse_code,
    parse_role,
    parse_row_value,
)
from slack_translator.domain.language_settings import (
    ChangeRequest,
    LanguageList,
    SettingsChange,
    SettingsState,
    seeded_list,
)
from slack_translator.domain.languages import (
    SUPPORTED_LANGUAGES,
    ConfiguredLanguage,
    LanguageCode,
)

EN = LanguageCode("en")
AT = datetime(2026, 12, 9, 14, 5, tzinfo=UTC)


def listed(*pairs: tuple[str, str]) -> LanguageList:
    languages = tuple(
        ConfiguredLanguage(
            LanguageCode(code), SUPPORTED_LANGUAGES[code], "team" if role == "team" else "customer"
        )
        for code, role in pairs
    )
    return LanguageList(languages=languages, updated_by=None, updated_at=None, history=())


SEED = listed(("en", "team"), ("es", "team"), ("ko", "customer"))


class TestRowValues:
    @pytest.mark.parametrize("op", ["to_team", "to_customer", "remove"])
    def test_a_value_round_trips(self, op: str) -> None:
        raw = encode_row_value(op, LanguageCode("ko"))  # type: ignore[arg-type]
        assert len(raw) < 100
        assert parse_row_value(raw) == ChangeRequest(action=op, code=LanguageCode("ko"))  # type: ignore[arg-type]

    def test_the_value_is_compact_json_version_1(self) -> None:
        assert (
            encode_row_value("to_team", LanguageCode("ko")) == '{"v":1,"op":"to_team","code":"ko"}'
        )

    @pytest.mark.parametrize(
        "raw",
        [
            None,
            42,
            "",
            "not json",
            "[]",
            '{"v":1,"op":"to_team"}',
            '{"v":2,"op":"to_team","code":"ko"}',
            '{"v":true,"op":"to_team","code":"ko"}',
            '{"v":"1","op":"to_team","code":"ko"}',
            '{"v":1,"op":"add","code":"ko"}',
            '{"v":1,"op":"to_team","code":"KO"}',
            '{"v":1,"op":"to_team","code":"kor"}',
            '{"v":1,"op":"to_team","code":7}',
            '{"v":1,"op":"to_team","code":"ko","x":1}',
            "make_team:ko",
            json.dumps({"v": 1, "op": "to_team", "code": "ko", "pad": "x" * 200}),
        ],
    )
    def test_anything_else_is_refused(self, raw: object) -> None:
        assert parse_row_value(raw) is None

    def test_a_well_formed_code_outside_the_catalog_is_left_to_apply_change(self) -> None:
        assert parse_row_value('{"v":1,"op":"remove","code":"xx"}') == ChangeRequest(
            action="remove", code=LanguageCode("xx")
        )


class TestFields:
    def test_codes_and_roles(self) -> None:
        assert parse_code("ja") == "ja"
        assert parse_code("JA") is None
        assert parse_code(None) is None
        assert parse_role("team") == "team"
        assert parse_role("customer") == "customer"
        assert parse_role("admin") is None
        assert parse_role(None) is None


class TestCheckAdd:
    def test_a_new_catalog_language_passes(self) -> None:
        assert check_add(SEED, LanguageCode("ja"), read_language=EN) is None

    @pytest.mark.parametrize("code", ["ko", "es"])
    def test_a_listed_language_with_either_role_is_already_listed(self, code: str) -> None:
        assert check_add(SEED, LanguageCode(code), read_language=EN) == "already_listed"

    def test_the_reading_language_comes_before_already_listed(self) -> None:
        assert check_add(SEED, EN, read_language=EN) == "reading_language"

    def test_outside_the_catalog(self) -> None:
        assert check_add(SEED, LanguageCode("xx"), read_language=EN) == "unknown_language"

    def test_the_limit(self) -> None:
        codes = [c for c in SUPPORTED_LANGUAGES if c != "en"][:19]
        full = listed(("en", "team"), *[(c, "customer") for c in codes])
        assert len(full.languages) == 20
        assert check_add(full, LanguageCode("zu"), read_language=EN) == "limit_reached"


class TestLastChange:
    def test_no_history_or_only_the_seed_is_no_change(self) -> None:
        assert last_change(SEED) is None
        assert last_change(seeded_list(SEED.languages, at=AT)) is None

    def test_the_newest_entry_made_from_slack(self) -> None:
        history = (
            SettingsChange(at=AT, by=None, action="seed", code=None, role=None),
            SettingsChange(
                at=AT, by="U0ADMIN01", action="add", code=LanguageCode("ja"), role="customer"
            ),
        )
        change = last_change(LanguageList(SEED.languages, "U0ADMIN01", AT, history))
        assert change is not None
        assert (change.by, change.action, change.code, change.role) == (
            "U0ADMIN01",
            "add",
            "ja",
            "customer",
        )


def test_controls_need_an_admin_and_an_editable_store() -> None:
    def tab(admin: bool, health: str) -> HomeTab:
        return HomeTab(SEED, SettingsState("stored", health), admin, EN)  # type: ignore[arg-type]

    assert tab(True, "ok").controls
    assert tab(True, "unreachable").controls
    assert not tab(True, "invalid").controls
    assert not tab(True, "off").controls
    assert not tab(False, "ok").controls


def test_names_come_from_the_catalog() -> None:
    assert language_name(LanguageCode("ja")) == "Japanese"
    assert language_name(LanguageCode("xx")) == "xx"
