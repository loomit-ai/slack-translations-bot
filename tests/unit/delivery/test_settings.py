"""FF-08: every CFG rule has an accept case and a reject case; secrets never show in errors."""

from collections.abc import Mapping

import pytest
from pydantic import ValidationError

from slack_translator.delivery.settings import Settings, config_hints, invalid_keys

SECRETS = {
    "SLACK_BOT_TOKEN": "xoxb-test-secret-bot",
    "SLACK_APP_TOKEN": "xapp-test-secret-app",
    "TRANSLATOR_API_KEY": "test-secret-translator-key",
}

VALID: Mapping[str, str] = {
    "CHANNEL_ALLOWLIST": "C0123ABCDE",
    "TRANSLATOR_BASE_URL": "https://translator.example.test/v1",
    "TRANSLATOR_MODEL": "test-model",
    "APP_ENV": "development",
    **SECRETS,
}


def build(**overrides: str | None) -> Settings:
    env = dict(VALID)
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return Settings.from_environ(env)


def rejected_keys(**overrides: str | None) -> list[str]:
    with pytest.raises(ValidationError) as caught:
        build(**overrides)
    return invalid_keys(caught.value)


def test_minimal_environment_gets_the_documented_defaults() -> None:
    settings = build()
    assert [lang.code for lang in settings.language_seed] == ["en", "es", "ru", "ko", "vi", "zh"]
    assert settings.read_language == "en"
    assert settings.classifier_min_confidence == 0.7
    assert settings.classifier_timeout == 3
    assert settings.translator_timeout == 20
    assert settings.slack_mode == "socket"
    assert settings.log_level == "INFO"
    assert settings.port == 8000
    assert settings.translator_extra_body == {}


def test_empty_values_count_as_unset() -> None:
    assert build(PORT="", LOG_LEVEL="").port == 8000
    assert rejected_keys(TRANSLATOR_MODEL="") == ["TRANSLATOR_MODEL"]


REQUIRED_KEYS = [
    "CHANNEL_ALLOWLIST",
    "TRANSLATOR_BASE_URL",
    "TRANSLATOR_MODEL",
    "APP_ENV",
    *SECRETS,
]


@pytest.mark.parametrize("key", REQUIRED_KEYS)
def test_every_required_key_is_reported_by_name_when_missing(key: str) -> None:
    assert rejected_keys(**{key: None}) == [key]


def test_all_problems_are_reported_together() -> None:
    assert rejected_keys(PORT="80", TRANSLATOR_TIMEOUT="0") == ["TRANSLATOR_TIMEOUT", "PORT"]


class TestChannelAllowlist:
    def test_accepts_public_and_private_ids_and_removes_duplicates(self) -> None:
        settings = build(CHANNEL_ALLOWLIST="C0123ABCDE, G0123ABCDE,C0123ABCDE")
        assert settings.channel_allowlist == ("C0123ABCDE", "G0123ABCDE")

    @pytest.mark.parametrize("raw", ["C0123", "D0123ABCDE", "c0123abcde", "C0123ABCDE,oops"])
    def test_rejects_bad_ids(self, raw: str) -> None:
        assert rejected_keys(CHANNEL_ALLOWLIST=raw) == ["CHANNEL_ALLOWLIST"]

    @pytest.mark.parametrize("env", ["development", "staging"])
    @pytest.mark.parametrize("raw", [None, ""])
    def test_an_empty_list_is_refused_where_a_test_build_could_read_a_real_channel(
        self, env: str, raw: str | None
    ) -> None:
        assert rejected_keys(APP_ENV=env, CHANNEL_ALLOWLIST=raw) == ["CHANNEL_ALLOWLIST"]

    @pytest.mark.parametrize("raw", [None, ""])
    def test_production_may_run_without_a_list_and_then_membership_decides(
        self, raw: str | None
    ) -> None:
        assert build(APP_ENV="production", CHANNEL_ALLOWLIST=raw).channel_allowlist == ()

    def test_production_may_still_narrow_the_bot_to_a_few_channels(self) -> None:
        settings = build(APP_ENV="production", CHANNEL_ALLOWLIST="C0123ABCDE")
        assert settings.channel_allowlist == ("C0123ABCDE",)


class TestLanguageSeed:
    def test_accepts_a_custom_seed_that_includes_the_read_language(self) -> None:
        settings = build(LANGUAGE_SEED="en:team,ja:customer")
        assert [lang.code for lang in settings.language_seed] == ["en", "ja"]

    @pytest.mark.parametrize("raw", ["en:team,xx:customer", "en:team,en:customer", "en"])
    def test_rejects_bad_seeds(self, raw: str) -> None:
        assert rejected_keys(LANGUAGE_SEED=raw) == ["LANGUAGE_SEED"]


class TestReadLanguage:
    def test_accepts_another_team_language(self) -> None:
        assert build(READ_LANGUAGE="es").read_language == "es"

    @pytest.mark.parametrize("raw", ["ko", "fr", "english"])
    def test_rejects_a_customer_or_missing_language(self, raw: str) -> None:
        assert rejected_keys(READ_LANGUAGE=raw) == ["READ_LANGUAGE"]

    def test_the_default_must_also_be_a_team_language_in_the_seed(self) -> None:
        assert rejected_keys(LANGUAGE_SEED="ko:customer,ja:customer") == ["READ_LANGUAGE"]


class TestClassifierSettings:
    @pytest.mark.parametrize("raw", ["0.5", "0.7", "1"])
    def test_accepts_a_minimum_lead_from_half_to_one(self, raw: str) -> None:
        assert build(CLASSIFIER_MIN_CONFIDENCE=raw).classifier_min_confidence == float(raw)

    @pytest.mark.parametrize("raw", ["0.49", "0", "-0.1", "1.01", "high"])
    def test_rejects_a_minimum_lead_outside_the_range(self, raw: str) -> None:
        assert rejected_keys(CLASSIFIER_MIN_CONFIDENCE=raw) == ["CLASSIFIER_MIN_CONFIDENCE"]

    @pytest.mark.parametrize("raw", ["0.1", "10"])
    def test_accepts_timeouts_inside_the_range(self, raw: str) -> None:
        assert build(CLASSIFIER_TIMEOUT=raw).classifier_timeout == float(raw)

    @pytest.mark.parametrize("raw", ["0.05", "10.5"])
    def test_rejects_timeouts_outside_the_range(self, raw: str) -> None:
        assert rejected_keys(CLASSIFIER_TIMEOUT=raw) == ["CLASSIFIER_TIMEOUT"]


class TestTranslatorSettings:
    @pytest.mark.parametrize("raw", ["1", "60"])
    def test_accepts_timeouts_inside_the_range(self, raw: str) -> None:
        assert build(TRANSLATOR_TIMEOUT=raw).translator_timeout == float(raw)

    @pytest.mark.parametrize("raw", ["0.5", "61"])
    def test_rejects_timeouts_outside_the_range(self, raw: str) -> None:
        assert rejected_keys(TRANSLATOR_TIMEOUT=raw) == ["TRANSLATOR_TIMEOUT"]

    @pytest.mark.parametrize(
        "raw",
        [
            "https://openrouter.example.test/api/v1",
            "http://localhost:9000/v1",
            "http://127.0.0.1:9000",
        ],
    )
    def test_accepts_https_and_plain_http_only_for_local_fakes(self, raw: str) -> None:
        assert build(TRANSLATOR_BASE_URL=raw).translator_base_url == raw

    @pytest.mark.parametrize(
        "raw",
        [
            "http://translator.example.test/v1",
            "https://translator.example.test/v1/",
            "translator.example.test",
            "ftp://translator.example.test",
        ],
    )
    def test_rejects_insecure_or_malformed_urls(self, raw: str) -> None:
        assert rejected_keys(TRANSLATOR_BASE_URL=raw) == ["TRANSLATOR_BASE_URL"]

    def test_extra_body_accepts_a_json_object(self) -> None:
        settings = build(TRANSLATOR_EXTRA_BODY='{"provider": {"order": ["x"]}}')
        assert settings.translator_extra_body == {"provider": {"order": ["x"]}}

    @pytest.mark.parametrize("raw", ["[1]", "not json", '"text"'])
    def test_extra_body_rejects_anything_but_an_object(self, raw: str) -> None:
        assert rejected_keys(TRANSLATOR_EXTRA_BODY=raw) == ["TRANSLATOR_EXTRA_BODY"]


class TestSlackSettings:
    def test_accepts_tokens_with_the_right_prefix(self) -> None:
        settings = build()
        assert settings.slack_bot_token.get_secret_value() == SECRETS["SLACK_BOT_TOKEN"]
        assert settings.slack_app_token.get_secret_value() == SECRETS["SLACK_APP_TOKEN"]

    def test_rejects_swapped_tokens(self) -> None:
        keys = rejected_keys(
            SLACK_BOT_TOKEN=SECRETS["SLACK_APP_TOKEN"], SLACK_APP_TOKEN=SECRETS["SLACK_BOT_TOKEN"]
        )
        assert keys == ["SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"]

    def test_http_mode_is_not_accepted_before_milestone_0_6(self) -> None:
        assert rejected_keys(SLACK_MODE="http") == ["SLACK_MODE"]
        assert build(SLACK_MODE="socket").slack_mode == "socket"


class TestRuntimeSettings:
    @pytest.mark.parametrize("raw", ["development", "staging", "production"])
    def test_accepts_the_three_environments(self, raw: str) -> None:
        assert build(APP_ENV=raw).app_env == raw

    def test_rejects_an_unknown_environment(self) -> None:
        assert rejected_keys(APP_ENV="test") == ["APP_ENV"]

    @pytest.mark.parametrize("raw", ["INFO", "WARNING", "ERROR"])
    def test_accepts_log_levels_in_every_environment(self, raw: str) -> None:
        assert build(APP_ENV="production", LOG_LEVEL=raw).log_level == raw

    @pytest.mark.parametrize("env", ["development", "staging"])
    def test_debug_is_accepted_in_development_and_staging(self, env: str) -> None:
        assert build(APP_ENV=env, LOG_LEVEL="DEBUG").log_level == "DEBUG"

    def test_debug_is_refused_in_production(self) -> None:
        assert rejected_keys(APP_ENV="production", LOG_LEVEL="DEBUG") == ["LOG_LEVEL"]

    def test_rejects_unknown_log_levels(self) -> None:
        assert rejected_keys(LOG_LEVEL="TRACE") == ["LOG_LEVEL"]

    @pytest.mark.parametrize("raw", ["1024", "8000", "65535"])
    def test_accepts_ports_in_range(self, raw: str) -> None:
        assert build(PORT=raw).port == int(raw)

    @pytest.mark.parametrize("raw", ["1023", "65536", "eight"])
    def test_rejects_ports_out_of_range(self, raw: str) -> None:
        assert rejected_keys(PORT=raw) == ["PORT"]


class TestMemberEmailDomains:
    def test_the_default_is_the_two_x3m_domains(self) -> None:
        assert build().member_email_domains == frozenset({"x3mads.com", "loomit.ai"})

    def test_values_are_trimmed_lower_cased_and_deduplicated(self) -> None:
        settings = build(MEMBER_EMAIL_DOMAINS=" X3MADS.com, loomit.AI ,x3mads.com,partner.example")
        assert settings.member_email_domains == frozenset(
            {"x3mads.com", "loomit.ai", "partner.example"}
        )

    @pytest.mark.parametrize(
        "raw",
        [
            "x3mads",
            "@x3mads.com",
            "ana@x3mads.com",
            "x3mads..com",
            "-x3mads.com",
            "x3mads.com/path",
            "x3mads.com,",
            "x3mads.com loomit.ai",
        ],
    )
    def test_rejects_anything_that_is_not_a_plain_domain(self, raw: str) -> None:
        assert rejected_keys(MEMBER_EMAIL_DOMAINS=raw) == ["MEMBER_EMAIL_DOMAINS"]


def test_unknown_keys_are_ignored() -> None:
    settings = build(SOMETHING_ELSE="x")
    assert settings.port == 8000


def test_secret_values_never_appear_in_an_error_or_in_the_settings_text() -> None:
    with pytest.raises(ValidationError) as caught:
        build(SLACK_BOT_TOKEN="not-a-bot-token-SECRETMARKER", PORT="80")
    text = f"{caught.value}\n{caught.value!r}\n{invalid_keys(caught.value)}"
    assert "SECRETMARKER" not in text
    ok = build()
    for value in SECRETS.values():
        assert value not in f"{ok!r} {ok}"
        assert value not in ok.model_dump_json()


class TestTokensUri:
    def test_it_is_optional_and_unset_means_no_token_store(self) -> None:
        settings = build()
        assert settings.tokens_uri is None and settings.kms_key_id is None

    @pytest.mark.parametrize(
        "uri", ["file:///var/tmp/slack-tokens.json", "file:///home/dev/.local/tokens.json"]
    )
    def test_a_file_address_is_accepted_in_development(self, uri: str) -> None:
        assert build(**OAUTH_ONLY, TOKENS_URI=uri).tokens_uri == uri

    def test_an_s3_address_needs_a_kms_key(self) -> None:
        s3 = "s3://x3m-tokens/slack/tokens.json"
        settings = build(**OAUTH_ONLY, TOKENS_URI=s3, KMS_KEY_ID="alias/tokens")
        assert settings.kms_key_id == "alias/tokens"
        assert rejected_keys(**OAUTH_ONLY, TOKENS_URI=s3) == ["SETTINGS"]

    @pytest.mark.parametrize("env", ["staging", "production"])
    def test_a_file_address_is_refused_outside_development(self, env: str) -> None:
        overrides = {"APP_ENV": env, "TOKENS_URI": "file:///var/tmp/tokens.json"}
        assert rejected_keys(**overrides) == ["TOKENS_URI"]

    @pytest.mark.parametrize(
        "uri",
        [
            "https://example.test/tokens.json",
            "s3://",
            "s3://bucket",
            "s3://bucket/",
            "s3://bucket/key?versionId=1",
            "file://host/etc/tokens.json",
            "file://relative/tokens.json",
            "file:///var/tmp/",
            "/var/tmp/tokens.json",
        ],
    )
    def test_anything_else_is_rejected(self, uri: str) -> None:
        assert rejected_keys(TOKENS_URI=uri, KMS_KEY_ID="alias/tokens") == ["TOKENS_URI"]

    def test_a_blank_kms_key_counts_as_unset(self) -> None:
        assert build(KMS_KEY_ID="").kms_key_id is None


OAUTH_KEYS = {
    "SLACK_CLIENT_ID": "123.456",
    "SLACK_CLIENT_SECRET": "client-secret-value",
    "OAUTH_REDIRECT_URL": "https://localhost:8443/slack/oauth/callback",
    "OAUTH_STATE_SECRET": "s" * 40,
    "TOKENS_URI": "file:///var/tmp/slack-tokens.json",
}


# B-01 L2: TOKENS_URI needs these four too.
OAUTH_ONLY = {k: v for k, v in OAUTH_KEYS.items() if k != "TOKENS_URI"}


class TestAuthorizationSettings:
    def test_all_five_together_are_accepted(self) -> None:
        settings = build(**OAUTH_KEYS)
        assert settings.slack_client_id == "123.456"
        assert settings.oauth_redirect_url == OAUTH_KEYS["OAUTH_REDIRECT_URL"]
        assert settings.slack_client_secret is not None
        assert settings.slack_client_secret.get_secret_value() == "client-secret-value"

    def test_none_of_them_is_accepted(self) -> None:
        settings = build()
        assert settings.slack_client_id is None and settings.oauth_state_secret is None

    @pytest.mark.parametrize("missing", list(OAUTH_KEYS))
    def test_any_one_missing_is_rejected(self, missing: str) -> None:
        keys = {k: v for k, v in OAUTH_KEYS.items() if k != missing}
        assert rejected_keys(**keys) == ["SETTINGS"]

    def test_a_blank_value_counts_as_missing(self) -> None:
        assert rejected_keys(**{**OAUTH_KEYS, "SLACK_CLIENT_SECRET": "   "}) == ["SETTINGS"]

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("OAUTH_REDIRECT_URL", "http://localhost:8443/slack/oauth/callback"),
            ("OAUTH_REDIRECT_URL", "https://localhost:8443"),
            ("OAUTH_REDIRECT_URL", "https://localhost:8443/"),
            ("OAUTH_REDIRECT_URL", "https://localhost:8443/cb?x=1"),
            ("OAUTH_REDIRECT_URL", "https://localhost:8443/cb#frag"),
            ("OAUTH_REDIRECT_URL", "localhost/cb"),
            ("OAUTH_STATE_SECRET", "short"),
            ("OAUTH_STATE_SECRET", "s" * 31),
        ],
    )
    def test_a_bad_value_names_its_key(self, key: str, value: str) -> None:
        assert rejected_keys(**{**OAUTH_KEYS, key: value}) == [key]

    def test_the_secrets_never_show_in_the_settings_text(self) -> None:
        settings = build(**OAUTH_KEYS)
        text = f"{settings!r} {settings}"
        assert "client-secret-value" not in text and "s" * 40 not in text


class TestReplySettings:
    def test_defaults(self) -> None:
        settings = build()
        assert settings.back_translation is True
        assert settings.draft_ttl == 1800

    @pytest.mark.parametrize(("raw", "value"), [("on", True), ("OFF", False), (" off ", False)])
    def test_back_translation_is_on_or_off(self, raw: str, value: bool) -> None:
        assert build(BACK_TRANSLATION=raw).back_translation is value

    def test_back_translation_rejects_anything_else(self) -> None:
        assert rejected_keys(BACK_TRANSLATION="yes") == ["BACK_TRANSLATION"]

    @pytest.mark.parametrize("raw", ["59", "7201", "soon"])
    def test_draft_ttl_rejects_values_out_of_range(self, raw: str) -> None:
        assert rejected_keys(DRAFT_TTL=raw) == ["DRAFT_TTL"]

    def test_draft_ttl_accepts_its_range(self) -> None:
        assert build(DRAFT_TTL="60").draft_ttl == 60
        assert build(DRAFT_TTL="7200").draft_ttl == 7200


class TestSlashCommand:
    def test_default_is_the_production_name(self) -> None:
        assert build().slash_command == "/translate"

    @pytest.mark.parametrize("name", ["/translate-dev", "/translate-staging", "/t_1"])
    def test_accepts_a_command_name(self, name: str) -> None:
        assert build(SLASH_COMMAND=name).slash_command == name

    @pytest.mark.parametrize("name", ["translate", "/Translate", "/translate now", "/" + "a" * 32])
    def test_rejects_anything_else(self, name: str) -> None:
        assert rejected_keys(SLASH_COMMAND=name) == ["SLASH_COMMAND"]


def test_each_manifest_registers_its_own_command_with_escaping() -> None:
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[3] / "slack"
    commands = {}
    for env in ("development", "staging"):
        text = (root / f"manifest.{env}.yaml").read_text(encoding="utf-8")
        block = text.split("  slash_commands:", 1)[1].split("\noauth_config:", 1)[0]
        found = re.findall(r"- command: (\S+)", block)
        assert len(found) == 1
        assert "should_escape: true" in block
        assert 'usage_hint: \'"language" "message"\'' in block
        commands[env] = found[0]
    assert commands == {"development": "/translate-dev", "staging": "/translate-staging"}


def hints(**overrides: str | None) -> list[str]:
    with pytest.raises(ValidationError) as caught:
        build(**overrides)
    return config_hints(caught.value)


class TestB01SetupMistakes:
    """B-01: the mistakes that end a Send in `store_error` are refused at startup, by name."""

    @pytest.mark.parametrize(
        "uri", ["file://~/slack/tokens.json", "file://~user/tokens.json", "file://tokens.json"]
    )
    def test_a_file_address_with_a_host_part_is_refused_with_an_actionable_hint(
        self, uri: str
    ) -> None:
        (hint,) = hints(TOKENS_URI=uri)
        assert hint.startswith("TOKENS_URI: ")
        assert "file:///" in hint and "~ is not expanded" in hint
        assert uri not in hint and "tokens.json" not in hint

    def test_a_partial_authorization_names_the_settings_that_are_missing(self) -> None:
        partial = {k: v for k, v in OAUTH_KEYS.items() if k not in ("OAUTH_STATE_SECRET",)}
        (hint,) = hints(**partial)
        assert hint.endswith("missing: OAUTH_STATE_SECRET")
        assert "client-secret-value" not in hint

    def test_authorization_without_a_token_store_names_tokens_uri(self) -> None:
        partial = {k: v for k, v in OAUTH_KEYS.items() if k != "TOKENS_URI"}
        (hint,) = hints(**partial)
        assert hint.endswith("missing: TOKENS_URI")

    def test_hints_never_carry_a_value(self) -> None:
        lines = hints(
            SLACK_BOT_TOKEN="not-a-bot-token-secret",
            SLACK_APP_TOKEN="not-an-app-token-secret",
            TOKENS_URI="file://~/secret-place/tokens.json",
        )
        joined = "\n".join(lines)
        for value in ("not-a-bot-token-secret", "not-an-app-token-secret", "secret-place"):
            assert value not in joined
        assert [line.split(":")[0] for line in lines] == [
            "SLACK_BOT_TOKEN",
            "SLACK_APP_TOKEN",
            "TOKENS_URI",
        ]


class TestL2AllOrNone:
    """B-01 L2 (coordinator): the documented all-or-none rule holds for TOKENS_URI too."""

    def test_tokens_uri_without_the_oauth_settings_is_refused_by_name(self) -> None:
        assert rejected_keys(TOKENS_URI="file:///var/tmp/slack-tokens.json") == ["SETTINGS"]
        (hint,) = hints(TOKENS_URI="file:///var/tmp/slack-tokens.json")
        assert hint.endswith(
            "missing: SLACK_CLIENT_ID, SLACK_CLIENT_SECRET, OAUTH_REDIRECT_URL, OAUTH_STATE_SECRET"
        )
        assert "slack-tokens" not in hint

    def test_an_s3_tokens_uri_without_the_oauth_settings_is_refused(self) -> None:
        overrides = {"TOKENS_URI": "s3://x3m-tokens/slack/tokens.json", "KMS_KEY_ID": "alias/t"}
        assert rejected_keys(**overrides) == ["SETTINGS"]


class TestLogErrorDetail:
    def test_off_by_default(self) -> None:
        assert build().log_error_detail is False

    @pytest.mark.parametrize(("raw", "value"), [("on", True), ("OFF", False), (" on ", True)])
    @pytest.mark.parametrize("env", ["development", "staging"])
    def test_on_or_off_outside_production(self, raw: str, value: bool, env: str) -> None:
        assert build(APP_ENV=env, LOG_ERROR_DETAIL=raw).log_error_detail is value

    def test_refused_in_production_like_debug(self) -> None:
        assert rejected_keys(APP_ENV="production", LOG_ERROR_DETAIL="on") == ["LOG_ERROR_DETAIL"]
        assert build(APP_ENV="production", LOG_ERROR_DETAIL="off").log_error_detail is False

    def test_anything_else_is_rejected(self) -> None:
        assert rejected_keys(LOG_ERROR_DETAIL="true") == ["LOG_ERROR_DETAIL"]


class TestLanguageSettingsKeys:
    """CFG-28 to CFG-30 (21.5): where the language settings live, who may change them, and how
    often the object is read again."""

    def test_defaults_settings_off_no_extra_admins_and_a_minute(self) -> None:
        settings = build()
        assert settings.settings_uri is None
        assert settings.app_admins == frozenset()
        assert settings.config_cache_ttl == 60

    @pytest.mark.parametrize(
        "uri", ["s3://x3m-settings/slack/settings.json", "file:///var/tmp/settings.json"]
    )
    def test_settings_uri_takes_the_same_forms_as_tokens_uri(self, uri: str) -> None:
        assert build(SETTINGS_URI=uri).settings_uri == uri

    def test_an_s3_settings_uri_needs_no_kms_key(self) -> None:
        assert build(SETTINGS_URI="s3://bucket/settings.json").kms_key_id is None

    @pytest.mark.parametrize("env", ["staging", "production"])
    def test_a_file_is_refused_outside_development(self, env: str) -> None:
        overrides = {"APP_ENV": env, "SETTINGS_URI": "file:///var/tmp/settings.json"}
        if env == "production":
            overrides["CHANNEL_ALLOWLIST"] = "C0123ABCDE"
        assert rejected_keys(**overrides) == ["SETTINGS_URI"]

    @pytest.mark.parametrize(
        "uri",
        [
            "file://~/settings.json",
            "file://relative/settings.json",
            "file:///var/tmp/",
            "s3://x3m-settings",
            "s3://x3m-settings/",
            "https://example.test/settings.json",
            "settings.json",
        ],
    )
    def test_a_malformed_settings_uri_is_refused_by_name(self, uri: str) -> None:
        assert rejected_keys(SETTINGS_URI=uri) == ["SETTINGS_URI"]
        (hint,) = hints(SETTINGS_URI=uri)
        assert hint.startswith("SETTINGS_URI: ") and uri not in hint

    def test_the_settings_uri_is_not_part_of_the_posting_all_or_none_rule(self) -> None:
        assert build(SETTINGS_URI="file:///var/tmp/settings.json").tokens_uri is None

    @pytest.mark.parametrize(
        "settings_uri",
        ["file:///var/tmp/slack-tokens.json", "file:///var/tmp//slack-tokens.json"],
    )
    def test_settings_and_tokens_must_be_two_objects(self, settings_uri: str) -> None:
        with pytest.raises(ValidationError) as caught:
            build(**OAUTH_KEYS, SETTINGS_URI=settings_uri)
        assert invalid_keys(caught.value) == ["SETTINGS"]
        assert any("different object from TOKENS_URI" in h for h in config_hints(caught.value))

    def test_two_different_objects_are_accepted(self) -> None:
        settings = build(**OAUTH_KEYS, SETTINGS_URI="file:///var/tmp/slack-settings.json")
        assert settings.settings_uri != settings.tokens_uri

    def test_app_admins_are_user_ids_without_duplicates(self) -> None:
        settings = build(APP_ADMINS=" U0123ABCDE, W0123ABCDE ,U0123ABCDE")
        assert settings.app_admins == frozenset({"U0123ABCDE", "W0123ABCDE"})

    @pytest.mark.parametrize(
        "value", ["U0123", "C0123ABCDE", "u0123abcde", "U0123ABCDE,,", "@federico"]
    )
    def test_anything_else_in_app_admins_is_refused(self, value: str) -> None:
        assert rejected_keys(APP_ADMINS=value) == ["APP_ADMINS"]

    def test_at_most_fifty_app_admins(self) -> None:
        many = ",".join(f"U{i:09d}" for i in range(51))
        assert rejected_keys(APP_ADMINS=many) == ["APP_ADMINS"]
        assert len(build(APP_ADMINS=",".join(f"U{i:09d}" for i in range(50))).app_admins) == 50

    @pytest.mark.parametrize(("value", "ok"), [("10", True), ("3600", True), ("9", False),
                                               ("3601", False), ("soon", False)])  # fmt: skip
    def test_config_cache_ttl_is_ten_seconds_to_an_hour(self, value: str, ok: bool) -> None:
        if ok:
            assert build(CONFIG_CACHE_TTL=value).config_cache_ttl == int(value)
        else:
            assert rejected_keys(CONFIG_CACHE_TTL=value) == ["CONFIG_CACHE_TTL"]
