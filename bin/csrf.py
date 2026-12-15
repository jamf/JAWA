"""Per-session CSRF token for every state-changing console request.

Device- and Jamf-facing receivers (/hooks/, /tap/) authenticate each
request with their own secret and are posted to by clients that never
saw a console page, so they are exempt.
"""

import hmac
import secrets

from flask import abort, current_app, request, session
from markupsafe import Markup

FIELD_NAME = "csrf_token"
EXEMPT_PREFIXES = ("/hooks/", "/tap/")
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def field() -> Markup:
    return Markup(
        f'<input type="hidden" name="{FIELD_NAME}" value="{token()}">'
    )


def check() -> None:
    if request.method in SAFE_METHODS:
        return
    if request.path.startswith(EXEMPT_PREFIXES):
        return
    if not current_app.config.get("CSRF_ENABLED", True):
        return
    sent = request.form.get(FIELD_NAME) or request.headers.get(
        "X-CSRF-Token", ""
    )
    expected = session.get("csrf", "")
    if not expected or not hmac.compare_digest(sent, expected):
        abort(400, description="Missing or invalid CSRF token.")
