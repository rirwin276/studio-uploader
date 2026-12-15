"""New store receipts, including the provision subprocess boundary. No network."""
from contextlib import redirect_stdout
from io import StringIO
import os
import re
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("SHOP", "example.myshopify.com")
os.environ.setdefault("CLIENT_SECRET", "fixture")
os.environ.setdefault("API_VERSION", "2026-01")
import anonymous_demo
import app as core
import build_notice
import shopify_provision as provision


HANDLE = "sample-team"
GID = "gid://shopify/Collection/123456789"
CREATED = {"collectionCreate": {"collection": {"id": GID, "handle": HANDLE}, "userErrors": []}}


@pytest.fixture
def flow(monkeypatch, tmp_path):
    for key, value in {
        "SMTP_USER": "resend", "SMTP_HOST": "smtp.invalid", "SMTP_PASS": "fixture-secret",
        "OUTREACH_FROM_EMAIL": "Alerts <alerts@example.org>", "OUTREACH_REPLY_TO": "ignored@example.org",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(core, "_JOBS", {})
    monkeypatch.setattr(core, "UPLOAD_DIR", tmp_path)
    monkeypatch.setattr(core, "NOTIFY_EMAIL", "operator@example.org")
    monkeypatch.setattr(core, "_get_customer_tags", Mock(return_value=[]))
    monkeypatch.setattr(core.requests.sessions.Session, "request", Mock(side_effect=AssertionError("HTTP")))
    monkeypatch.setattr(build_notice.outreach_mail.smtplib, "SMTP", Mock(side_effect=AssertionError("SMTP")))
    f = SimpleNamespace(
        send=Mock(), create=Mock(return_value=CREATED), existing=Mock(return_value=None),
        answer={"status": "ok", "deduped": False, "store_handle": HANDLE, "job_id": "remote"},
        exit_code=0,
    )
    monkeypatch.setattr(build_notice.outreach_mail, "send", f.send)
    monkeypatch.setattr(build_notice, "Thread", lambda *, target, args, **kw: SimpleNamespace(start=lambda: target(*args)))
    for name, stub in {
        "read_session_png": Mock(return_value=b"x"),
        "upload_png_to_shopify_files": Mock(return_value=("image-id", "private-image-url")),
        "collection_by_handle": f.existing, "collection_update_smart": Mock(),
        "shopify_graphql": f.create, "publish_to_all_publications": Mock(),
        "customer_add_tags": Mock(), "metaobject_upsert_custom_shop": Mock(return_value="private-id"),
        "_post_json": Mock(return_value=SimpleNamespace(status_code=200, json=lambda: f.answer, text="")),
    }.items():
        monkeypatch.setattr(provision, name, stub)

    def child(cmd, *, env, **kwargs):
        with monkeypatch.context() as scope, redirect_stdout(StringIO()) as buffer:
            scope.setattr(sys, "argv", cmd[1:])
            scope.setenv("SS_INTRO_CORRELATION", env["SS_INTRO_CORRELATION"])
            provision.main()
        return SimpleNamespace(stdout=buffer.getvalue(), stderr="", returncode=f.exit_code)

    monkeypatch.setattr(core.subprocess, "run", child)
    return f


def submit(source="signed_storefront"):
    core._job_set("job", source=source, status="queued")
    core._run_shopify_provision_job("job", "Private Name", HANDLE, "", "soccer", "Navy", "private-session", None)
    return core._job_get("job")


@pytest.mark.parametrize("kind", ["signed", "demo"])
def test_one_private_notice_after_first_queue_receipt(flow, monkeypatch, kind, capsys):
    if kind == "signed":
        monkeypatch.setattr(core, "threading", SimpleNamespace(Thread=Mock()))
        response = TestClient(core.app).post("/api/storefront-request", data={
            "customer_id": "101", "customer_email": "private@example.org",
            "storefront_name": "Private Name", "storefront_handle": HANDLE,
            "main_session_id": "private-session", "type_of_store_direct": "soccer",
        })
        assert response.status_code == 200
        kwargs = core.threading.Thread.call_args.kwargs
        kwargs["target"](*kwargs["args"])
        job = core._job_get(response.json()["job_id"])
    else:
        job = submit(anonymous_demo.SOURCE)
    assert job["status"] == "succeeded"
    flow.create.assert_called_once()
    marker, = flow.create.call_args.args[1]["input"]["metafields"]
    correlation = re.fullmatch("pending:([a-f0-9]{32})", marker["value"])[1]
    assert marker == {"namespace": "custom", "key": "ss_intro_v1", "type": "single_line_text_field",
                      "value": "pending:" + correlation}
    assert correlation not in str(job) + capsys.readouterr().out
    flow.send.assert_called_once()
    msg, = flow.send.call_args.args
    assert msg["Subject"] == f"Stella & Sage | Build started | {kind} | {HANDLE}"
    assert msg["From"] == "Alerts <alerts@example.org>"
    assert msg["To"] == "operator@example.org"
    assert not any(msg[h] for h in ("Cc", "Bcc", "Reply-To"))
    assert re.fullmatch(
        f"Handle: {HANDLE}\nBuild type: {kind}\nCollection ID: 123456789\nCorrelation: {correlation}\n"
        r"Started: \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\n", msg.get_content(),
    )


@pytest.mark.parametrize("source", [None, "direct_outreach_api", "claimable_api"])
def test_no_marker_or_email_for_other_sources(flow, source):
    assert submit(source)["status"] == "succeeded"
    assert "metafields" not in flow.create.call_args.args[1]["input"]
    flow.send.assert_not_called()


def test_no_marker_or_email_for_reprovision(flow):
    flow.existing.return_value = {"id": GID}
    assert submit()["status"] == "succeeded"
    flow.create.assert_not_called()
    flow.send.assert_not_called()


@pytest.mark.parametrize("answer", [{"deduped": True}, {"status": "error"}, {"store_handle": "other"}, {"job_id": None}])
def test_no_notice_without_confirmed_new_queue_entry(flow, answer):
    flow.answer.update(answer)
    assert submit()["status"] == "succeeded"
    flow.send.assert_not_called()


def test_no_notice_for_failed_process(flow):
    flow.exit_code = 1
    assert submit()["status"] == "failed"
    flow.send.assert_not_called()


def test_rejected_marker_falls_back_without_mail(flow):
    flow.create.side_effect = [
        {"collectionCreate": {"collection": None, "userErrors": [{"field": ["input", "metafields", "0"]}]}},
        CREATED,
    ]
    assert submit()["status"] == "succeeded"
    first, second = [call.args[1]["input"] for call in flow.create.call_args_list]
    assert "metafields" in first and second == {k: v for k, v in first.items() if k != "metafields"}
    flow.send.assert_not_called()


def test_no_retry_after_handle_conflict(flow):
    flow.create.return_value = {"collectionCreate": {"collection": None, "userErrors": [{"field": ["input", "handle"]}]}}
    assert submit()["status"] == "failed"
    flow.create.assert_called_once()
    flow.send.assert_not_called()


@pytest.mark.parametrize("to", ["", "x@example.org,y@example.org", "x@example.org\nBcc: y@example.org"])
def test_invalid_destination_never_uses_customer_or_fallback(flow, monkeypatch, to):
    monkeypatch.setattr(core, "NOTIFY_EMAIL", to)
    assert submit()["status"] == "succeeded"
    flow.send.assert_not_called()


def test_no_credentials(flow, monkeypatch):
    monkeypatch.delenv("SMTP_PASS")
    assert submit()["status"] == "succeeded"
    flow.send.assert_not_called()


def test_mail_failure_is_redacted_and_does_not_block(flow, monkeypatch, capsys):
    entered, release = threading.Event(), threading.Event()
    workers = []

    def slow_send(msg):
        workers.append(threading.current_thread())
        entered.set()
        release.wait(3)
        raise RuntimeError("sensitive-failure")

    flow.send.side_effect = slow_send
    monkeypatch.setattr(build_notice, "Thread", threading.Thread)
    try:
        assert submit()["status"] == "succeeded"
        assert entered.wait(2)
        assert workers[0].daemon and workers[0].is_alive()
    finally:
        release.set()
    workers[0].join(2)
    output = capsys.readouterr().out
    assert "SMTP delivery failed" in output and "sensitive-failure" not in output


@pytest.mark.parametrize("source,expected", [(anonymous_demo.SOURCE, True), ("direct_outreach_api", None)])
def test_automated_appearance_marked_only_for_anonymous_demo(source, expected):
    import json
    import outreach_appearance
    fake = Mock()
    fake._get_custom_shop.return_value = {"id": "test"}
    fake._shopify_graphql.return_value = {"metaobjectUpdate": {"metaobject": {"id": "test"}}}
    assert outreach_appearance.apply(fake, HANDLE, {"source": source})
    field, = fake._shopify_graphql.call_args.args[1]["metaobject"]["fields"]
    assert json.loads(field["value"]).get("initial_look_v1") is expected
