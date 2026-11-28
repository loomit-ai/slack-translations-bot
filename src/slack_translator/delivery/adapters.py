"""Where `create_app` gets the classifier, translator and telemetry when nothing is injected.

Tests inject fakes through `Overrides` instead. `AdaptersNotAvailable` is for an adapter that is
not built yet; every adapter exists now.
"""

from pathlib import Path
from urllib.parse import unquote, urlsplit

from slack_translator import __version__
from slack_translator.delivery.settings import Settings
from slack_translator.domain.ports import (
    Clock,
    LanguageClassifier,
    Telemetry,
    Translator,
    UserTokenStore,
)
from slack_translator.infrastructure.lingua_classifier import LinguaClassifier
from slack_translator.infrastructure.openai_translator import OpenAITranslator
from slack_translator.infrastructure.telemetry import LogTelemetry
from slack_translator.infrastructure.token_storage import (
    LocalFileStorage,
    TokenObjectStorage,
    build_s3_storage,
)
from slack_translator.infrastructure.token_store import ObjectTokenStore


class AdaptersNotAvailable(RuntimeError):
    """A real adapter is not built yet."""


def build_telemetry(settings: Settings) -> Telemetry:
    return LogTelemetry(app_env=settings.app_env, version=__version__, log_level=settings.log_level)


def build_classifier(settings: Settings, telemetry: Telemetry, clock: Clock) -> LanguageClassifier:
    return LinguaClassifier(telemetry=telemetry, clock=clock, timeout=settings.classifier_timeout)


def build_translator(settings: Settings, telemetry: Telemetry, clock: Clock) -> Translator:
    """One attempt per call. The one retry belongs to the action (CR-05)."""
    return OpenAITranslator(
        base_url=settings.translator_base_url,
        model=settings.translator_model,
        api_key=settings.translator_api_key,
        timeout=settings.translator_timeout,
        telemetry=telemetry,
        clock=clock,
        extra_body=settings.translator_extra_body,
    )


def build_token_store(
    settings: Settings, telemetry: Telemetry, clock: Clock
) -> UserTokenStore | None:
    """The members' tokens (ADR-010). None when `TOKENS_URI` is unset."""
    if settings.tokens_uri is None:
        return None
    parts = urlsplit(settings.tokens_uri)
    storage: TokenObjectStorage
    if parts.scheme == "file":
        storage = LocalFileStorage(Path(unquote(parts.path)))
    else:
        assert settings.kms_key_id is not None
        bucket, key = parts.hostname or "", parts.path.lstrip("/")
        storage = build_s3_storage(bucket, key, settings.kms_key_id)
    return ObjectTokenStore(storage=storage, telemetry=telemetry, clock=clock)
