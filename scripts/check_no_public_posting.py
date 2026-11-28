"""FF-02 and FF-09 · Fail if code under the given folders can post publicly with the bot token.

ADR-006 and REQ-06: the bot only shows private output. These names are the ways to post to a
channel, edit a posted message, schedule one or upload a file. Any appearance fails the build,
including in comments, so nobody can keep a "temporary" public write around.

FF-09: posting a reply in a member's name with their own token (ADR-012) is the one exception, and
only in `infrastructure/user_reply_poster.py`. Every other name stays forbidden there too.

Usage: python scripts/check_no_public_posting.py [folder ...]   (default: src)
"""

import re
import sys
from pathlib import Path

FORBIDDEN = re.compile(
    r"chat_postMessage|chat_update|chat_scheduleMessage|files_upload|\bsay\s*\(|\bin_channel\b"
)
# FF-09: the member's own post, from this one module only.
MEMBER_POSTER = ("slack_translator", "infrastructure", "user_reply_poster.py")
MEMBER_POST = "chat_postMessage"


def find_violations(roots: list[Path]) -> list[str]:
    violations: list[str] = []
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            allowed = path.parts[-3:] == MEMBER_POSTER
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                match = FORBIDDEN.search(line)
                if match and allowed and match.group(0) == MEMBER_POST:
                    match = FORBIDDEN.search(line.replace(MEMBER_POST, ""))
                if match:
                    violations.append(f"{path}:{number}: forbidden '{match.group(0)}' (FF-02)")
    return violations


def main(argv: list[str]) -> int:
    roots = [Path(arg) for arg in argv] or [Path("src")]
    violations = find_violations(roots)
    for violation in violations:
        sys.stderr.write(violation + "\n")
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
