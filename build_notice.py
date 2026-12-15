"""Optional internal notice for new, accepted storefront builds only."""
from __future__ import annotations

from datetime import datetime, timezone
from email.message import EmailMessage
from email.headerregistry import Address
import json
import re
from threading import Thread

import outreach_mail

_KIND = {"signed_storefront": "signed", "anonymous_demo": "demo"}
_HANDLE = re.compile(r"[a-z0-9][a-z0-9_-]{0,149}")
_RESULT = "========== PROVISION RESULT =========="


def _deliver(message: EmailMessage) -> None:
    try:
        outreach_mail.send(message)
        print("[build-notice] accepted by SMTP", flush=True)
    except Exception:
        # A mail server error may include addresses or authentication details.
        print("[build-notice] SMTP delivery failed", flush=True)


def enqueue_build_notice(
    source: str | None, handle: str, stdout: str, correlation: str, destination: str,
) -> None:
    """Called once by the uploader after successful provisioning, before readiness."""
    kind = _KIND.get(source)
    to = destination.strip()
    if not kind or not to or not _HANDLE.fullmatch(handle):
        return

    # Trust only the final JSON receipt. A successful script exit alone can also
    # mean a re-provision, a deduplicated job or a non-queue HTTP response.
    _, marker, raw = stdout.rpartition(_RESULT + "\n")
    if not marker:
        return
    result = json.loads(raw)
    if result.get("new_build_queued") is not True or result.get("handle") != handle:
        return

    collection = re.fullmatch(r"gid://shopify/Collection/([1-9][0-9]{0,19})", result.get("collection_gid") or "")
    if result.get("intro_marked") is not True or not collection or not re.fullmatch(r"[0-9a-f]{32}", correlation):
        return

    sender = outreach_mail.display_from()
    if not outreach_mail.configured() or not sender:
        print("[build-notice] SMTP configuration incomplete", flush=True)
        return
    # Accept a single plain mailbox, never a comma list or a display string.
    recipient = Address(addr_spec=to)
    if recipient.addr_spec != to or not recipient.domain or not recipient.username:
        print("[build-notice] invalid destination", flush=True)
        return

    started = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = recipient
    msg["Subject"] = f"Stella & Sage | Build started | {kind} | {handle}"
    msg.set_content(
        f"Handle: {handle}\nBuild type: {kind}\nCollection ID: {collection[1]}\n"
        f"Correlation: {correlation}\nStarted: {started}\n"
    )
    # Never hand the SMTP worker the full job, upload session, or provision log.
    Thread(target=_deliver, args=(msg,), name="build-notice", daemon=True).start()
