"""FF-13 · Write `docs/settings.schema.json` from the settings model (21.4).

The schema is for people editing the language settings by hand; the bot validates with the model
itself. A test fails when the committed file differs from what this writes.
"""

import json
import sys
from pathlib import Path

from slack_translator.infrastructure.settings_file import json_schema

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "docs" / "settings.schema.json"


def render() -> str:
    return json.dumps(json_schema(), indent=2, ensure_ascii=False) + "\n"


def main() -> None:
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else SCHEMA_PATH
    target.write_text(render(), encoding="utf-8")
    print(f"wrote {target.name}")


if __name__ == "__main__":
    main()
