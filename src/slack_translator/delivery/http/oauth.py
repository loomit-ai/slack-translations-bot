"""FLOW-06 steps 4 and 5 · The callback route and its fixed pages (UI-38, REQ-18).

The pages contain no value taken from the request. Every answer carries the security headers of
the contract and `Cache-Control: no-store`. The query string is never logged: the runner is built
without an access log, and nothing here writes the request.
"""

from typing import Final

from aiohttp import web

from slack_translator.actions.complete_authorization import CallbackPage, CompleteAuthorization

APP_NAME: Final = "loomit Translator"
MAX_PARAMETER: Final = 2048

HEADERS: Final = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}

# UI-38 · heading, one paragraph, and the status the browser gets
PAGES: Final[dict[CallbackPage, tuple[str, str, int]]] = {
    "authorized": (
        "Authorization complete",
        "Return to Slack, review your reply and choose Send.",
        200,
    ),
    "authorized_draft_gone": (
        "Authorization complete. Your draft has expired.",
        "Return to Slack and start a new reply.",
        200,
    ),
    "cancelled": (
        "Authorization cancelled",
        "Return to Slack. Choose Authorize when you’re ready.",
        200,
    ),
    "expired": (
        "Authorization link expired",
        "Return to Slack and choose Send on your preview to get a new link. "
        "If your draft has expired, start again.",
        400,
    ),
    "failed": (
        "Authorization failed",
        "Return to Slack and try Authorize again using the Slack account that started this reply.",
        400,
    ),
}

_TEMPLATE: Final = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{heading} · {app}</title>
<style>
body {{ margin: 0; font: 1rem/1.5 system-ui, sans-serif; color: #1d1c1d; background: #fff; }}
main {{ max-width: 34rem; margin: 12vh auto 0; padding: 0 1.5rem; }}
h1 {{ font-size: 1.5rem; line-height: 1.3; margin: 0 0 .75rem; }}
p {{ margin: 0; }}
</style>
</head>
<body>
<main>
<h1>{heading}</h1>
<p>{paragraph}</p>
</main>
</body>
</html>
"""


def page(kind: CallbackPage) -> web.Response:
    heading, paragraph, status = PAGES[kind]
    body = _TEMPLATE.format(heading=heading, paragraph=paragraph, app=APP_NAME)
    return web.Response(
        text=body, status=status, content_type="text/html", charset="utf-8", headers=HEADERS
    )


def oauth_routes(action: CompleteAuthorization, path: str) -> list[web.RouteDef]:
    async def callback(request: web.Request) -> web.Response:
        def first(name: str) -> str | None:
            value = request.query.get(name)
            return value[:MAX_PARAMETER] if value is not None else None

        kind = await action.run(state=first("state"), code=first("code"), error=first("error"))
        return page(kind)

    return [web.get(path, callback)]
