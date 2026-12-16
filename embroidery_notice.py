"""Internal, metadata-only wake-up for a persisted embroidery request."""

from __future__ import annotations

from datetime import datetime, timezone
from email.headerregistry import Address
from email.message import EmailMessage
import json
import os
import re
from threading import Lock
from time import monotonic

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

import outreach_mail


_FIELDS = {
    "handle": re.compile(r"[a-z0-9][a-z0-9_-]{0,149}"),
    "collection_id": re.compile(r"[1-9][0-9]{0,19}"),
    "request_id": re.compile(r"[0-9a-f]{32}"),
}


def _fields(pairs):
    values = dict(pairs)
    if len(pairs) != len(_FIELDS) or values.keys() != _FIELDS.keys():
        raise ValueError
    for field, pattern in _FIELDS.items():
        if not isinstance(values[field], str) or not pattern.fullmatch(values[field]):
            raise ValueError
    return values


def _message(destination, handle, collection_id, request_id):
    sender = outreach_mail.display_from()
    if not outreach_mail.configured() or not sender:
        raise ValueError
    to = destination.strip()
    recipient = Address(addr_spec=to)
    if recipient.addr_spec != to or not recipient.domain or not recipient.username:
        raise ValueError
    started = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = recipient
    msg["Subject"] = f"Stella & Sage | Embroidery request | {handle} | {request_id}"
    msg.set_content(
        f"Handle: {handle}\nCollection ID: {collection_id}\n"
        f"Request: {request_id}\nStarted: {started}\n"
    )
    return msg


def install_embroidery_notice(app, core):
    # Short replay protection inside a single uploader worker. The caller owns
    # durable request IDs and the transfer of artwork, never the SMTP message.
    lock = Lock()
    attempts = {}

    def deliver(handle, collection_id, request_id):
        identity = handle, collection_id
        with lock:
            now = monotonic()
            expired = [k for k, (_, _, end) in attempts.items() if end <= now]
            for key in expired:
                del attempts[key]
            if request_id in attempts:
                prior, status, _ = attempts[request_id]
                return status if prior == identity else 409
            if len(attempts) >= 4096:
                return 503
            try:
                msg = _message(core.NOTIFY_EMAIL, handle, collection_id, request_id)
            except Exception:
                return 503
            attempts[request_id] = identity, 409, float("inf")

        # Keep the event loop and other requests free while awaiting SMTP.
        # A disconnect can occur after acceptance, so suppress immediate retries.
        status = 502
        try:
            outreach_mail.send(msg)
            status = 200
        except Exception:
            pass  # SMTP errors can contain private addresses or credentials.
        finally:
            with lock:
                attempts[request_id] = identity, status, monotonic() + 300
        return status

    @app.post("/admin/embroidery/notify", include_in_schema=False)
    async def notify(request: Request):
        if not (os.getenv("ADMIN_SECRET") or "").strip():
            return JSONResponse({"ok": False}, status_code=503)
        try:
            denied = core._require_admin_secret(request)
        except (TypeError, ValueError):
            return JSONResponse({"ok": False}, status_code=401)
        if denied is not None:
            return denied
        if request.query_params:
            return JSONResponse({"ok": False}, status_code=400)
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return JSONResponse({"ok": False}, status_code=415)
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 1024:
                return JSONResponse({"ok": False}, status_code=413)
            raw.extend(chunk)
        try:
            fields = json.loads(raw.decode("utf-8"), object_pairs_hook=_fields)
            if not isinstance(fields, dict):
                raise ValueError
        except (ValueError, RecursionError):
            return JSONResponse({"ok": False}, status_code=400)
        status = await run_in_threadpool(deliver, **fields)
        return JSONResponse({"ok": status == 200}, status_code=status)
