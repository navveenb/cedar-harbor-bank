"""Demo authentication: one shared API key in the X-API-Key header.

Good enough for a learning environment, not for a bank. The README lists
what a production bank would use instead.
"""

from __future__ import annotations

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
