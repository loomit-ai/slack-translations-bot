"""CFG-01 to CFG-30 · Runtime configuration, read once at startup.

`Settings` reads nothing by itself: `from_environ` takes the mapping, so tests pass an explicit
dictionary (TS-08) and the process environment is read in one place only (`delivery/main.py`).
Empty values count as unset. Validation errors name keys and never echo values (SCR-01).
"""

import json
import posixpath
import re
from collections.abc import Mapping
from typing import Annotated, Any, Literal, Self, cast
from urllib.parse import unquote, urlsplit

from pydantic import (
    Field,
    SecretStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, PydanticBaseSettingsSource, SettingsConfigDict

from slack_translator.domain.languages import (
    ConfiguredLanguage,
    LanguageCode,
    LanguageConfigError,
    parse_language_seed,
)

DEFAULT_LANGUAGE_SEED = "en:team,es:team,ru:customer,ko:customer,vi:customer,zh:customer"

_CHANNEL_ID = re.compile(r"^[CG][A-Z0-9]{8,}$")
_USER_ID = re.compile(r"^[UW][A-Z0-9]{8,}$")
MAX_APP_ADMINS = 50
_COMMAND = re.compile(r"/[a-z0-9_-]{1,31}")
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1"})
_PLAIN_DOMAIN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
DEFAULT_MEMBER_EMAIL_DOMAINS = frozenset({"x3mads.com", "loomit.ai"})


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    # CFG-13 comes first: whether the channel list may be empty depends on it
    app_env: Literal["development", "staging", "production"]
    # CFG-01: with a list the bot serves only those of them it is in; with none it serves every
    # channel it is in (decision 25). Required in development and staging.
    channel_allowlist: Annotated[tuple[str, ...], Field(validate_default=True), NoDecode] = ()
    # CFG-02
    language_seed: Annotated[tuple[ConfiguredLanguage, ...], NoDecode] = parse_language_seed(
        DEFAULT_LANGUAGE_SEED
    )
    # CFG-03
    read_language: Annotated[LanguageCode, Field(validate_default=True)] = LanguageCode("en")
    # CFG-04: the minimum lead of the top language over the runner-up (IF-02), 0.5 to 1
    classifier_min_confidence: Annotated[float, Field(ge=0.5, le=1)] = 0.7
    # CFG-05
    classifier_timeout: Annotated[float, Field(ge=0.1, le=10)] = 3
    # CFG-06
    translator_timeout: Annotated[float, Field(ge=1, le=60)] = 20
    # CFG-07
    translator_base_url: str
    # CFG-08
    translator_model: Annotated[str, Field(min_length=1)]
    # CFG-09
    translator_api_key: SecretStr
    # CFG-10
    slack_bot_token: SecretStr
    # CFG-11
    slack_app_token: SecretStr
    # CFG-12
    slack_mode: Literal["socket", "http"] = "socket"
    # CFG-14
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    # B-01: failure lines also carry safe detail (component, operation, error category, exception
    # class, storage backend). on/off; refused in production, like DEBUG.
    log_error_detail: Annotated[bool, NoDecode] = False
    # CFG-15
    port: Annotated[int, Field(ge=1024, le=65535)] = 8000
    # CFG-16
    translator_extra_body: Annotated[dict[str, Any], NoDecode] = Field(default_factory=dict)
    # CFG-17
    member_email_domains: Annotated[frozenset[str], NoDecode] = DEFAULT_MEMBER_EMAIL_DOMAINS
    # CFG-22: where the members' tokens live. Unset: nobody can authorize and Send is unavailable.
    # `s3://bucket/key`, or `file:///absolute/path` in development only.
    tokens_uri: str | None = None
    # CFG-23: required with an S3 address
    kms_key_id: Annotated[str | None, Field(min_length=1)] = None
    # CFG-18 to CFG-21: one-time authorization. All four plus TOKENS_URI, or none.
    slack_client_id: Annotated[str | None, Field(min_length=1)] = None
    slack_client_secret: SecretStr | None = None
    oauth_redirect_url: str | None = None
    oauth_state_secret: SecretStr | None = None
    # CFG-24 (decision 6): only shows or hides the Verify translation button
    back_translation: Annotated[bool, NoDecode] = True
    # CFG-26: seconds an unsent draft lives after the member's last action
    draft_ttl: Annotated[int, Field(ge=60, le=7200)] = 1800
    # CFG-25: the installed environment's command. The apps share one workspace, so development
    # and staging each need their own name (/translate-dev, /translate-staging); see the manifests.
    slash_command: str = "/translate"
    # CFG-28: where the language settings live (ADR-015). Unset: the seed serves the whole run and
    # nothing can be changed from Slack. Same forms and rules as TOKENS_URI, never the same object.
    settings_uri: str | None = None
    # CFG-29: people who may change languages besides workspace owners and admins (REQ-18)
    app_admins: Annotated[frozenset[str], NoDecode] = frozenset()
    # CFG-30: seconds between reads of the settings object
    config_cache_ttl: Annotated[int, Field(ge=10, le=3600)] = 60

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings,)

    @classmethod
    def from_environ(cls, environ: Mapping[str, str]) -> Self:
        values = {key.lower(): value for key, value in environ.items() if value.strip() != ""}
        return cls.model_validate(values)

    @field_validator("slash_command")
    @classmethod
    def _command_name(cls, value: str) -> str:
        if not _COMMAND.fullmatch(value):
            raise ValueError("must look like /translate: a slash, then lowercase letters, - or _")
        return value

    @field_validator("back_translation", "log_error_detail", mode="before")
    @classmethod
    def _on_or_off(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        if value.strip().lower() not in ("on", "off"):
            raise ValueError("must be on or off")
        return value.strip().lower() == "on"

    @field_validator("channel_allowlist", mode="before")
    @classmethod
    def _parse_allowlist(cls, value: object) -> tuple[str, ...]:
        if isinstance(value, tuple) and not value:
            return ()
        if not isinstance(value, str):
            raise ValueError("must be a comma-separated list of channel IDs")
        ids = [part.strip() for part in value.split(",")]
        if not ids or any(not _CHANNEL_ID.match(channel) for channel in ids):
            raise ValueError("must list channel IDs such as C0123ABCDE or G0123ABCDE")
        return tuple(dict.fromkeys(ids))

    @field_validator("channel_allowlist")
    @classmethod
    def _list_required_where_a_test_build_could_read_a_real_channel(
        cls, value: tuple[str, ...], info: ValidationInfo
    ) -> tuple[str, ...]:
        if not value and info.data.get("app_env") in ("development", "staging"):
            raise ValueError("must list the channels a development or staging build may read")
        return value

    @field_validator("language_seed", mode="before")
    @classmethod
    def _parse_seed(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        try:
            return parse_language_seed(value)
        except LanguageConfigError as error:
            raise ValueError(str(error)) from None

    @field_validator("read_language")
    @classmethod
    def _read_language_is_a_team_language(
        cls, value: LanguageCode, info: ValidationInfo
    ) -> LanguageCode:
        seed: tuple[ConfiguredLanguage, ...] | None = info.data.get("language_seed")
        if seed is not None and not any(
            lang.code == value and lang.role == "team" for lang in seed
        ):
            raise ValueError("must be a team language in LANGUAGE_SEED")
        return value

    @field_validator("translator_base_url")
    @classmethod
    def _translator_url_is_safe(cls, value: str) -> str:
        parts = urlsplit(value)
        local = parts.scheme == "http" and parts.hostname in _LOCAL_HOSTS
        if not (parts.scheme == "https" or local) or not parts.hostname:
            raise ValueError("must be an https URL (http only for localhost)")
        if value.endswith("/"):
            raise ValueError("must not end with a slash")
        return value

    @field_validator("member_email_domains", mode="before")
    @classmethod
    def _parse_member_domains(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        domains = [part.strip().lower() for part in value.split(",")]
        if not domains or any(not _PLAIN_DOMAIN.match(domain) for domain in domains):
            raise ValueError("must list plain domains such as x3mads.com, without @")
        return frozenset(domains)

    @field_validator("tokens_uri", "settings_uri")
    @classmethod
    def _uri_is_s3_or_a_development_file(
        cls, value: str | None, info: ValidationInfo
    ) -> str | None:
        if value is None:
            return value
        parts = urlsplit(value)
        if parts.scheme == "s3":
            if not parts.hostname or parts.path in ("", "/") or parts.query or parts.fragment:
                raise ValueError("must look like s3://bucket/key")
            return value
        if parts.scheme == "file":
            if info.data.get("app_env") != "development":
                raise ValueError("a file address is accepted only when APP_ENV is development")
            if parts.netloc:
                # file://~/x and file://dir/x put `~` or `dir` in the host part (B-01).
                raise ValueError(
                    "a file address has no host part: write file:/// followed by the absolute "
                    "path (three slashes); ~ is not expanded"
                )
            if not parts.path.startswith("/") or parts.path.endswith("/"):
                raise ValueError("must look like file:///absolute/path")
            return value
        raise ValueError("must be s3://bucket/key or file:///absolute/path")

    @field_validator("app_admins", mode="before")
    @classmethod
    def _parse_app_admins(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        ids = list(dict.fromkeys(part.strip() for part in value.split(",")))
        if any(not _USER_ID.match(user) for user in ids):
            raise ValueError("must list Slack user IDs such as U0123ABCDE, separated by commas")
        if len(ids) > MAX_APP_ADMINS:
            raise ValueError(f"must list at most {MAX_APP_ADMINS} people")
        return frozenset(ids)

    @model_validator(mode="after")
    def _settings_and_tokens_are_two_objects(self) -> Self:
        if (
            self.settings_uri is not None
            and self.tokens_uri is not None
            and _object_address(self.settings_uri) == _object_address(self.tokens_uri)
        ):
            raise ValueError("SETTINGS_URI must name a different object from TOKENS_URI")
        return self

    @field_validator("oauth_redirect_url")
    @classmethod
    def _redirect_is_https_without_query(cls, value: str | None) -> str | None:
        if value is None:
            return value
        parts = urlsplit(value)
        if parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment:
            raise ValueError("must be an https address without a query or fragment")
        if not parts.path.startswith("/") or parts.path == "/":
            raise ValueError("must have a path, where the callback is served")
        return value

    @field_validator("slack_client_secret")
    @classmethod
    def _client_secret_is_not_blank(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not value.get_secret_value().strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("oauth_state_secret")
    @classmethod
    def _state_secret_is_long_enough(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and len(value.get_secret_value()) < 32:
            raise ValueError("must be at least 32 characters")
        return value

    @model_validator(mode="after")
    def _authorization_is_all_or_none(self) -> Self:
        """CFG-18 to CFG-22: posting as a member needs all five settings, or none (B-01 L2)."""
        parts = {
            "SLACK_CLIENT_ID": self.slack_client_id,
            "SLACK_CLIENT_SECRET": self.slack_client_secret,
            "OAUTH_REDIRECT_URL": self.oauth_redirect_url,
            "OAUTH_STATE_SECRET": self.oauth_state_secret,
        }
        given = [key for key, value in parts.items() if value is not None]
        # B-01 L2: TOKENS_URI alone is a partial setup too; nobody could ever authorize.
        if (given or self.tokens_uri is not None) and (
            len(given) != len(parts) or self.tokens_uri is None
        ):
            missing = [key for key, value in parts.items() if value is None]
            if self.tokens_uri is None:
                missing.insert(0, "TOKENS_URI")
            raise ValueError(
                "authorization needs "
                + ", ".join(parts)
                + " and TOKENS_URI, or none of them; missing: "
                + ", ".join(missing)
            )
        return self

    @field_validator("log_error_detail")
    @classmethod
    def _detail_not_in_production(cls, value: bool, info: ValidationInfo) -> bool:
        if value and info.data.get("app_env") not in ("development", "staging"):
            raise ValueError("on is accepted only when APP_ENV is development or staging")
        return value

    @model_validator(mode="after")
    def _s3_needs_its_key(self) -> Self:
        s3 = self.tokens_uri is not None and self.tokens_uri.startswith("s3://")
        if s3 and self.kms_key_id is None:
            raise ValueError("KMS_KEY_ID is required with an S3 TOKENS_URI")
        return self

    @field_validator("translator_extra_body", mode="before")
    @classmethod
    def _parse_extra_body(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        try:
            parsed = json.loads(value)
        except ValueError:
            raise ValueError("must be a JSON object") from None
        if not isinstance(parsed, dict):
            raise ValueError("must be a JSON object")
        return cast(dict[str, Any], parsed)

    @field_validator("translator_api_key")
    @classmethod
    def _api_key_is_not_blank(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("slack_bot_token")
    @classmethod
    def _bot_token_prefix(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith("xoxb-"):
            raise ValueError("must start with xoxb-")
        return value

    @field_validator("slack_app_token")
    @classmethod
    def _app_token_prefix(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith("xapp-"):
            raise ValueError("must start with xapp-")
        return value

    @field_validator("slack_mode")
    @classmethod
    def _only_socket_mode_before_0_6(cls, value: str) -> str:
        if value != "socket":
            raise ValueError("only socket is accepted before milestone 0.6")
        return value

    @field_validator("log_level")
    @classmethod
    def _debug_only_in_development(cls, value: str, info: ValidationInfo) -> str:
        if value == "DEBUG" and info.data.get("app_env") not in ("development", "staging"):
            raise ValueError("DEBUG is accepted only when APP_ENV is development or staging")
        return value


def _object_address(uri: str) -> tuple[str, str, str]:
    """What an object URI points at, so `file:///a//b` and `file:///a/b` count as one object."""
    parts = urlsplit(uri)
    path = unquote(parts.path)
    return (
        parts.scheme,
        parts.hostname or "",
        posixpath.normpath(path) if parts.scheme == "file" else path,
    )


def invalid_keys(error: ValidationError) -> list[str]:
    """The environment keys a validation error is about, in declaration order, without values."""
    keys: list[str] = []
    for item in error.errors(include_input=False, include_url=False, include_context=False):
        key = str(item["loc"][0]).upper() if item["loc"] else "SETTINGS"
        if key not in keys:
            keys.append(key)
    return keys


def config_hints(error: ValidationError) -> list[str]:
    """B-01: `KEY: reason` for each rule this module states itself. Those reasons are fixed
    sentences that never quote a value; pydantic's own messages are left out, so no input can
    show."""
    hints: list[str] = []
    for item in error.errors(include_input=False, include_url=False, include_context=False):
        if item["type"] != "value_error":
            continue
        key = str(item["loc"][0]).upper() if item["loc"] else "SETTINGS"
        reason = str(item["msg"]).removeprefix("Value error, ")
        hints.append(f"{key}: {reason}")
    return hints
