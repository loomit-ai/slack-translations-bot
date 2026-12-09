"""Where `create_app` gets the classifier, translator and telemetry when nothing is injected.

Tests inject fakes through `Overrides` instead. `AdaptersNotAvailable` is for an adapter that is
not built yet; every adapter exists now.
"""

from dataclasses import dataclass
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
from slack_translator.infrastructure.object_storage import (
    LocalFileStorage,
    ObjectStorage,
    build_s3_storage,
)
from slack_translator.infrastructure.openai_translator import (
    READING_PROMPT,
    REPLY_PROMPT,
    VERIFICATION_PROMPT,
    OpenAITranslator,
)
from slack_translator.infrastructure.telemetry import LogTelemetry
from slack_translator.infrastructure.token_store import ObjectTokenStore


class AdaptersNotAvailable(RuntimeError):
    """A real adapter is not built yet."""


def build_telemetry(settings: Settings) -> Telemetry:
    return LogTelemetry(
        app_env=settings.app_env,
        version=__version__,
        log_level=settings.log_level,
        error_detail=settings.log_error_detail,
    )


def build_classifier(settings: Settings, telemetry: Telemetry, clock: Clock) -> LanguageClassifier:
    return LinguaClassifier(telemetry=telemetry, clock=clock, timeout=settings.classifier_timeout)


@dataclass(frozen=True, slots=True)
class Translators:
    """The translator of each purpose (CR-13). They share one endpoint, model and connection and
    differ in prompt, `prompt_version` and the `purpose` of their model-call records. `owner` is
    the one that closes the connection."""

    read: Translator
    reply: Translator
    verify: Translator

    @property
    def owner(self) -> Translator:
        return self.read

    async def aclose(self) -> None:
        if isinstance(self.read, OpenAITranslator):
            await self.read.aclose()

    @classmethod
    def of(cls, translator: Translator) -> "Translators":
        """One translator serving all three purposes, as a test fake does."""
        return cls(read=translator, reply=translator, verify=translator)


def build_translators(settings: Settings, telemetry: Telemetry, clock: Clock) -> Translators:
    """One attempt per call. The one retry belongs to the action (CR-05)."""
    reading = OpenAITranslator(
        base_url=settings.translator_base_url,
        model=settings.translator_model,
        api_key=settings.translator_api_key,
        timeout=settings.translator_timeout,
        telemetry=telemetry,
        clock=clock,
        extra_body=settings.translator_extra_body,
        prompt=READING_PROMPT,
    )
    return Translators(
        read=reading,
        reply=reading.with_prompt(REPLY_PROMPT),
        verify=reading.with_prompt(VERIFICATION_PROMPT),
    )


def build_token_store(
    settings: Settings, telemetry: Telemetry, clock: Clock
) -> UserTokenStore | None:
    """The members' tokens (ADR-010). None when `TOKENS_URI` is unset."""
    if settings.tokens_uri is None:
        return None
    parts = urlsplit(settings.tokens_uri)
    storage: ObjectStorage
    if parts.scheme == "file":
        storage = LocalFileStorage(Path(unquote(parts.path)), prefix=".tokens-")
    else:
        assert settings.kms_key_id is not None
        bucket, key = parts.hostname or "", parts.path.lstrip("/")
        storage = build_s3_storage(bucket, key, settings.kms_key_id)
    return ObjectTokenStore(storage=storage, telemetry=telemetry, clock=clock)
