"""B-01 · the entry point says which setting is wrong and how to fix it, never its value."""

from pathlib import Path

import pytest

from slack_translator.delivery import main as entry

ENVIRONMENT = {
    "CHANNEL_ALLOWLIST": "C0123ABCDE",
    "TRANSLATOR_BASE_URL": "https://translator.example.test/v1",
    "TRANSLATOR_MODEL": "test-model",
    "TRANSLATOR_API_KEY": "test-secret-translator-key",
    "SLACK_BOT_TOKEN": "xoxb-test-secret-bot",
    "SLACK_APP_TOKEN": "xapp-test-secret-app",
    "APP_ENV": "development",
}


def run_main(monkeypatch: pytest.MonkeyPatch, **extra: str) -> None:
    for key in list(entry.os.environ):
        monkeypatch.delenv(key)
    for key, value in {**ENVIRONMENT, **extra}.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(SystemExit) as stopped:
        entry.main()
    assert stopped.value.code == 1


def test_a_tilde_in_a_file_address_is_refused_with_how_to_write_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_main(monkeypatch, TOKENS_URI="file://~/private-place/tokens.json")

    err = capsys.readouterr().err
    assert err.splitlines()[0] == "config_invalid: TOKENS_URI"
    assert "TOKENS_URI: a file address has no host part: write file:///" in err
    assert "private-place" not in err


def test_a_partial_authorization_names_what_is_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_main(monkeypatch, SLACK_CLIENT_ID="1111.2222")

    err = capsys.readouterr().err
    assert "config_invalid: SETTINGS" in err
    assert "missing: TOKENS_URI, SLACK_CLIENT_SECRET, OAUTH_REDIRECT_URL, OAUTH_STATE_SECRET" in err
    assert "1111.2222" not in err


def test_a_token_file_inside_the_repository_is_refused_by_name(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: object
) -> None:
    from pathlib import Path

    inside = Path(__file__).resolve().parents[3] / "not-ignored-tokens-b01.json"
    run_main(
        monkeypatch,
        TOKENS_URI=f"file://{inside}",
        SLACK_CLIENT_ID="1111.2222",
        SLACK_CLIENT_SECRET="test-client-secret",
        OAUTH_REDIRECT_URL="https://localhost:8443/slack/oauth/callback",
        OAUTH_STATE_SECRET="s" * 40,
    )

    err = capsys.readouterr().err
    assert err.startswith("config_invalid: TOKENS_URI\n  TOKENS_URI: the file must be")
    assert str(inside) not in err


def test_a_settings_file_inside_the_repository_is_refused_by_name(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """21.5: the settings file follows the token file's guard and names its own key."""
    from pathlib import Path

    inside = Path(__file__).resolve().parents[3] / "not-ignored-settings.json"
    run_main(monkeypatch, SETTINGS_URI=f"file://{inside}")

    err = capsys.readouterr().err
    assert err.startswith("config_invalid: SETTINGS_URI\n  SETTINGS_URI: the file must be")
    assert str(inside) not in err


def test_f05_2_an_unreadable_folder_above_the_settings_file_is_a_named_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    locked = tmp_path / "locked"
    (locked / "inner").mkdir(parents=True)
    locked.chmod(0)
    try:
        run_main(monkeypatch, SETTINGS_URI=f"file://{locked}/inner/settings.json")
    finally:
        locked.chmod(0o700)

    err = capsys.readouterr().err
    assert err == (
        "config_invalid: SETTINGS_URI\n  SETTINGS_URI: a folder on the file's path cannot be read\n"
    )
