"""Demo authentication: one shared API key in the X-API-Key header.

Good enough for a learning environment, not for a bank. The README lists
what a production bank would use instead.
"""

from __future__ import annotations

import hashlib
import hmac

from fastapi import Header, Request

from app.errors import Unauthorized


def require_api_key(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> str:
    """Check the API key in constant time and return the caller's client id."""
    settings = request.app.state.settings
    if x_api_key is None or not hmac.compare_digest(
        x_api_key.encode(), settings.api_key.encode()
    ):
        raise Unauthorized("missing or invalid X-API-Key header")
    return settings.client_id


def valid_webhook_signature(secret: str, body: bytes, header: str | None) -> bool:
    """Check a partner webhook (V5): ``X-Rail-Signature: sha256=<hex HMAC of the raw body>``.

    It proves the message came from someone holding the shared secret and was
    not changed on the way. A real integration also signs a timestamp and
    rejects old messages, so a captured webhook cannot be replayed later.
    """
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(header.removeprefix("sha256="), expected)
