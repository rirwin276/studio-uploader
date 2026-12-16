"""The uploader's internal embroidery wake-up, with no network or live mail."""

from concurrent.futures import ThreadPoolExecutor
from email import policy
from email.parser import BytesParser
import json
import re
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest

import embroidery_notice as notice


PATH = "/admin/embroidery/notify"
AUTH = {"X-Admin-Secret": "unit-secret"}
JOB = {"handle": "sample_2-team", "collection_id": "123456789", "request_id": "ab12" * 8}


@pytest.fixture()
def relay(monkeypatch):
    def require(request):
        if request.headers.get("X-Admin-Secret") != "unit-secret":
            return JSONResponse({"error": "Unauthorized"}, status_code=401)

    for k, v in {
        "ADMIN_SECRET": "unit-secret",
        "SMTP_USER": "example", "SMTP_HOST": "smtp.invalid", "SMTP_PASS": "fixture",
        "OUTREACH_FROM_EMAIL": "Alerts <alerts@example.org>",
    }.items():
        monkeypatch.setenv(k, v)
    app = FastAPI()
    core = SimpleNamespace(_require_admin_secret=Mock(side_effect=require), NOTIFY_EMAIL="operator@example.org")
    clock, send = Mock(return_value=20), Mock()
    monkeypatch.setattr(notice, "monotonic", clock)
    monkeypatch.setattr(notice.outreach_mail.smtplib, "SMTP", Mock(side_effect=AssertionError("No SMTP")))
    monkeypatch.setattr(notice.outreach_mail, "send", send)
    notice.install_embroidery_notice(app, core)
    assert PATH not in app.openapi()["paths"]
    with TestClient(app) as client:
        yield SimpleNamespace(core=core, client=client, clock=clock, send=send,
                              submit=lambda job=JOB: client.post(PATH, headers=AUTH, json=job))
    notice.outreach_mail.smtplib.SMTP.assert_not_called()


@pytest.mark.parametrize("handle", ["a", "sample_2-team", "h" * 150])
def test_envelope_for_any_store_and_synchronous_receipt(relay, handle, capsys):
    response = relay.submit(dict(JOB, handle=handle))
    assert response.status_code == 200 and response.json() == {"ok": True}
    relay.core._require_admin_secret.assert_called_once()
    relay.send.assert_called_once()
    msg, = relay.send.call_args.args
    # Check the folded subject and body as they would arrive at the inbox.
    decoded = BytesParser(policy=policy.default).parsebytes(msg.as_bytes())
    assert decoded["From"] == "Alerts <alerts@example.org>"
    assert decoded["To"] == "operator@example.org"
    assert not any(decoded[h] for h in ("Cc", "Bcc", "Reply-To"))
    assert decoded["Subject"] == f"Stella & Sage | Embroidery request | {handle} | {JOB['request_id']}"
    assert re.fullmatch(
        f"Handle: {handle}\nCollection ID: 123456789\nRequest: {JOB['request_id']}\n"
        r"Started: \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\n", decoded.get_content(),
    )
    assert JOB["request_id"] not in capsys.readouterr().out


def test_auth_precedes_body_validation(relay):
    for headers in ({}, {"X-Admin-Secret": "wrong"}, {"X-SS-Superadmin": "1"}):
        assert relay.client.post(PATH, headers=headers, content=b"invalid").status_code == 401
    assert relay.client.get(PATH, headers=AUTH).status_code == 405
    relay.send.assert_not_called()


@pytest.mark.parametrize("invalid", [
    {"handle": "-team"}, {"handle": "BAD"}, {"handle": "a" * 151}, {"handle": "bad\nBcc: attacker"},
    {"collection_id": "0001"}, {"collection_id": "1a"}, {"collection_id": 123}, {"collection_id": "９"},
    {"request_id": "AB" * 16}, {"request_id": "a" * 31}, {"request_id": "a" * 33}, {"request_id": None},
    {"to": "other@example.org"}, {"image": "malicious"}, {"subject": "Build started"},
])
def test_reject_malformed_or_extra_fields(relay, invalid):
    assert relay.submit(dict(JOB, **invalid)).status_code == 400
    relay.send.assert_not_called()


def test_only_small_unambiguous_json(relay):
    headers = {**AUTH, "Content-Type": "application/json"}
    for bad in (b"[]", b"null", b"{}", b"false", b"{", b"\xff",
                ('{"handle":"other",' + json.dumps(JOB)[1:]).encode()):
        assert relay.client.post(PATH, headers=headers, content=bad).status_code == 400
    assert relay.client.post(PATH, headers=headers, content=b"x" * 1025).status_code == 413
    assert relay.client.post(PATH, headers=AUTH, data=JOB).status_code == 415
    assert relay.client.post(PATH + "?to=other", headers=AUTH, json=JOB).status_code == 400
    relay.send.assert_not_called()


@pytest.mark.parametrize("destination", ["", "a@example.org,b@example.org", "a@example.org\nBcc: b@example.org",
                                        "User <a@example.org>", "missing-domain"])
def test_recipient_must_be_single_fixed_mailbox(relay, destination):
    relay.core.NOTIFY_EMAIL = destination
    assert relay.submit().status_code == 503
    relay.send.assert_not_called()


def test_offline_and_ambiguous_delivery_do_not_claim_success(relay, capsys, monkeypatch):
    monkeypatch.delenv("SMTP_PASS")
    assert relay.submit().status_code == 503
    relay.send.assert_not_called()
    monkeypatch.setenv("SMTP_PASS", "fixture")
    relay.send.side_effect = RuntimeError("private address operator@example.org")
    for _ in range(2):
        response = relay.submit()
        assert response.status_code == 502 and response.json() == {"ok": False}
    relay.send.assert_called_once()
    captured = capsys.readouterr()
    assert not captured.out and not captured.err
    relay.clock.return_value += 301
    relay.send.side_effect = None
    assert relay.submit().status_code == 200
    assert relay.send.call_count == 2


def test_replay_window_and_conflicting_identity(relay):
    assert relay.submit().status_code == 200
    relay.clock.return_value += 299
    assert relay.submit().status_code == 200
    assert relay.submit(dict(JOB, handle="another-store")).status_code == 409
    assert relay.submit(dict(JOB, collection_id="99")).status_code == 409
    relay.send.assert_called_once()
    relay.clock.return_value += 1
    assert relay.submit().status_code == 200
    assert relay.send.call_count == 2


def test_concurrent_request_does_not_repeat_or_report_early_success(relay):
    started, finish = Event(), Event()

    def block(message):
        started.set()
        assert finish.wait(4)

    relay.send.side_effect = block
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(relay.submit)
        try:
            assert started.wait(2)
            assert relay.submit().status_code == 409
        finally:
            finish.set()
        assert future.result().status_code == 200
    relay.send.assert_called_once()
