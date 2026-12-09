"""21.4 · The settings object's format, its one validator and the committed schema (FF-13)."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from slack_translator.domain.language_settings import LanguageList
from slack_translator.domain.languages import LanguageCode
from slack_translator.infrastructure.settings_file import MAX_BYTES, json_schema, parse, serialize

ROOT = Path(__file__).resolve().parents[3]
EN = LanguageCode("en")


def document(**changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schemaVersion": 1,
        "languages": [
            {"code": "en", "name": "English", "role": "team"},
            {"code": "ko", "name": "Korean", "role": "customer"},
        ],
        "updatedBy": "U0123ABCD",
        "updatedAt": "2026-11-23T20:10:00Z",
        "history": [
            {"at": "2026-11-23T20:00:00Z", "by": None, "action": "seed", "code": None,
             "role": None},
            {"at": "2026-11-23T20:10:00Z", "by": "U0123ABCD", "action": "add", "code": "ko",
             "role": "customer"},
        ],
    }  # fmt: skip
    body.update(changes)
    return body


def encoded(body: dict[str, Any]) -> bytes:
    return json.dumps(body).encode()


class TestParse:
    def test_the_flow_specifications_example_is_valid(self) -> None:
        parsed = parse(encoded(document()), read_language=EN)

        assert isinstance(parsed, LanguageList)
        assert [(lang.code, lang.role) for lang in parsed.languages] == [
            ("en", "team"),
            ("ko", "customer"),
        ]
        assert parsed.updated_by == "U0123ABCD"
        assert [change.action for change in parsed.history] == ["seed", "add"]

    def test_the_catalogs_name_replaces_a_hand_written_one(self) -> None:
        body = document(languages=[{"code": "en", "name": "Inglés", "role": "team"}])
        parsed = parse(encoded(body), read_language=EN)
        assert isinstance(parsed, LanguageList) and parsed.languages[0].name == "English"

    def test_any_history_length_is_accepted_on_read(self) -> None:
        entry = {"at": "2026-11-23T20:10:00Z", "by": "U0123ABCD", "action": "remove",
                 "code": "vi", "role": "customer"}  # fmt: skip
        parsed = parse(encoded(document(history=[entry] * 120)), read_language=EN)
        assert isinstance(parsed, LanguageList) and len(parsed.history) == 120

    def test_after_seeding_nobody_is_named(self) -> None:
        parsed = parse(encoded(document(updatedBy=None, updatedAt=None)), read_language=EN)
        assert isinstance(parsed, LanguageList) and parsed.updated_by is None

    @pytest.mark.parametrize(
        ("data", "reason"),
        [
            (b"{not json", "json"),
            (b"\xff\xfe", "json"),
            (b"[]", "shape"),
            (encoded(document(schemaVersion=2)), "shape"),
            (encoded(document(schemaVersion="1")), "shape"),
            (encoded(document(schemaVersion=True)), "shape"),
            (encoded({**document(), "extra": 1}), "shape"),
            (encoded(document(updatedBy="someone")), "shape"),
            (encoded(document(updatedAt="2026-11-23T21:10:00+01:00")), "shape"),
            (encoded(document(updatedAt="yesterday")), "shape"),
            (encoded(document(languages=[{"code": "en", "name": "", "role": "team"}])), "shape"),
            (encoded(document(languages=[{"code": "en", "name": "x" * 65, "role": "team"}])),
             "shape"),
            (encoded(document(languages=[{"code": "en", "name": "E", "role": "admin"}])), "shape"),
            (encoded(document(languages=[{"code": "en", "name": "E", "role": "team", "x": 1}])),
             "shape"),
            (encoded(document(history=[{"at": "2026-11-23T20:00:00Z", "by": "U0123ABCD",
                                        "action": "seed", "code": None, "role": None}])), "shape"),
            (encoded(document(history=[{"at": "2026-11-23T20:00:00Z", "by": "U0123ABCD",
                                        "action": "add", "code": None, "role": None}])), "shape"),
            (encoded(document(languages=[{"code": "en", "name": "E", "role": "team"},
                                         {"code": "xx", "name": "X", "role": "customer"}])),
             "unknown_code"),
            (encoded(document(languages=[{"code": "en", "name": "E", "role": "team"},
                                         {"code": "en", "name": "E", "role": "team"}])),
             "duplicate_code"),
            (encoded(document(languages=[])), "count"),
            (encoded(document(languages=[{"code": "es", "name": "S", "role": "team"}])),
             "read_language"),
            (b" " * (MAX_BYTES + 1), "too_large"),
        ],
    )  # fmt: skip
    def test_an_invalid_object_is_named_by_a_fixed_reason(self, data: bytes, reason: str) -> None:
        assert parse(data, read_language=EN) == reason


def test_serialize_round_trips_and_is_readable_by_hand() -> None:
    parsed = parse(encoded(document()), read_language=EN)
    assert isinstance(parsed, LanguageList)

    data = serialize(parsed)

    assert parse(data, read_language=EN) == parsed
    text = data.decode()
    assert text.endswith("}\n") and '\n  "languages": [' in text
    assert '"updatedAt": "2026-11-23T20:10:00Z"' in text
    assert list(json.loads(data)) == [
        "schemaVersion",
        "languages",
        "updatedBy",
        "updatedAt",
        "history",
    ]


def test_ff13_the_committed_schema_is_the_one_the_model_generates(tmp_path: Path) -> None:
    generated = tmp_path / "settings.schema.json"
    subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "settings_schema.py"), str(generated)],
        check=True,
        capture_output=True,
    )

    committed = ROOT / "docs" / "settings.schema.json"
    assert committed.read_text(encoding="utf-8") == generated.read_text(encoding="utf-8"), (
        "docs/settings.schema.json is stale: run make settings-schema"
    )
    assert json.loads(committed.read_text(encoding="utf-8")) == json_schema()


def test_the_schema_tells_hand_editors_the_codes_and_the_bounds() -> None:
    schema = json_schema()
    languages = schema["properties"]["languages"]
    language = schema["$defs"]["StoredLanguage"]["properties"]

    assert (languages["minItems"], languages["maxItems"]) == (1, 20)
    assert "ko" in language["code"]["enum"] and "xx" not in language["code"]["enum"]
    assert schema["additionalProperties"] is False
