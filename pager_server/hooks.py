"""Integrations: other services send pages over HTTPS with their own token.

    POST /api/hooks/page
    Authorization: Bearer <integration token>
    {"text": "Disk almost full on backup server"}

Integrations are created on the admin page (or with manage.py). Each has its own
token, can be disabled or deleted at any time, and is rate limited, so a
misbehaving tool can't flood the pagers. Pages arrive as sent by "hook:<name>"
(the colon can't appear in usernames, so it can't be mistaken for a person).
"""

import time
from collections import deque

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from . import config, db, paging
from .auth import client_ip, recent_failures, record_failure

router = APIRouter()

SENDER_PREFIX = "hook:"

# Recent page times per integration id, in memory (resets on restart).
_sent: dict[int, deque] = {}


class HookPageIn(BaseModel):
    text: str


def _rate_limited(integration_id: int) -> bool:
    q = _sent.setdefault(integration_id, deque())
    cutoff = time.monotonic() - config.HOOK_WINDOW_SECONDS
    while q and q[0] < cutoff:
        q.popleft()
    return len(q) >= config.HOOK_MAX_PAGES


def _truncate(text: str) -> str:
    limit = config.MAX_MESSAGE_LENGTH
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


@router.post("/api/hooks/page")
async def hook_page(body: HookPageIn, request: Request):
    ip_key = f"hook-ip:{client_ip(request)}"
    if recent_failures(ip_key) >= config.LOGIN_MAX_FAILURES:
        raise HTTPException(status_code=429, detail="Too many failed attempts. Try again later.")

    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    integration = db.integration_by_token(token) if token else None
    if integration is None:
        record_failure(ip_key)
        raise HTTPException(status_code=401, detail="Invalid or missing integration token")
    if not integration["enabled"]:
        raise HTTPException(status_code=403, detail="This integration is disabled")

    # Webhook texts come from other software and can be long: shorten rather than reject.
    text = _truncate(paging.clean_text(body.text))
    if not text:
        raise HTTPException(status_code=400, detail="Message is empty")
    if _rate_limited(integration["id"]):
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit: at most {config.HOOK_MAX_PAGES} pages per "
                   f"{config.HOOK_WINDOW_SECONDS} seconds",
        )

    _sent[integration["id"]].append(time.monotonic())
    db.touch_integration(integration["id"])
    page_id, delivered = await paging.send(SENDER_PREFIX + integration["name"], text)
    return {"id": page_id, "sent_to": delivered}
