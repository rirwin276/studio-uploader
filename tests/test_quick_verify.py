from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from unittest.mock import Mock
import pytest
import anonymous_demo
import prospect_demo as pd

DEMO="club-demo-012abe"
URL=f"/api/outreach/store/{DEMO}/"
AUTH={"X-Admin-Secret":"fixture"}
STAFF={**AUTH, "X-SS-Staff":"1"}


@pytest.fixture
def fixture(monkeypatch):
    app=FastAPI()
    monkeypatch.setenv("ANONYMOUS_DEMO_SECRET", "a"*40)
    token=anonymous_demo._make_token(DEMO)
    state={"handle":DEMO,"store_status":"anonymous_demo_unclaimed","claim_status":"unclaimed",
           "source":"anonymous_demo","status":"ready","resume_token_hash":anonymous_demo._token_hash(token),
           "expires_at":(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()}
    mock=SimpleNamespace(state=state, token=token, claim="", owner="unclaimed", ready="true", tagged=Mock())
    monkeypatch.setattr(pd.outreach_tracking,"read",lambda c,h:dict(state) if h==DEMO else {})
    monkeypatch.setattr(pd.outreach_tracking,"upsert",lambda c,h,s:state.update(s))
    monkeypatch.setattr(anonymous_demo,"tag_product_if_anonymous",mock.tagged)
    mock._require_admin_secret=lambda r:None if r.headers.get("X-Admin-Secret")=="fixture" else JSONResponse({},status_code=401)
    mock._get_custom_shop=lambda h:dict(fields=dict(owner_customer_id=mock.owner,collection_gid="gid",collection_handle=h,
                                                 status="active",is_fully_ready=mock.ready))
    mock._get_collection_claim_owner=lambda gid:mock.claim
    mock._normalize_store_owner=lambda owner:"" if owner=="unclaimed" else owner
    pd.install_prospect_demo_routes(app,mock)
    mock.client=TestClient(app)
    mock.post=lambda t=token,h=AUTH:mock.client.post(URL+"quick-verify",headers=h,json={"resume_token":t})
    return mock


def test_only_staff_or_valid_resume(fixture):
    assert fixture.post("").status_code==403
    assert fixture.post("",{"X-SS-Staff":"1"}).status_code==401
    assert fixture.post(fixture.token+"x").status_code==403
    assert fixture.post(anonymous_demo._make_token(DEMO)).status_code==403
    assert fixture.post(anonymous_demo._make_token("other-demo-012abe")).status_code==403
    for r in (fixture.post(),fixture.post("",STAFF)):
        assert r.json()==dict(verified=True,handle=DEMO,products_remaining=10,product_status="available",
                              valid_until=int(pd.outreach_tracking.parse_iso(fixture.state["expires_at"]).timestamp()))
        assert "no-store" in r.headers["Cache-Control"]


@pytest.mark.parametrize("changed",["owner","claim","ready","expired","exhausted","locked","source","wrong-shop"])
def test_stale_preview(fixture,changed):
    m=fixture
    if changed=="owner": m.owner="55"
    elif changed=="claim": m.claim="55"
    elif changed=="ready": m.ready="false"
    elif changed=="locked": m.state["prospect_demo"]={"product_status":"reserved"}
    elif changed=="source": m.state["source"]="direct_outreach_api"
    elif changed=="wrong-shop": m.state["handle"]="other-demo-012abe"
    elif changed=="expired": m.state["expires_at"]="2024-08-04T00:00:00Z"
    elif changed=="exhausted": m.state["prospect_demo"]={"event_counts":{"demo_product_successfully_created":10}}
    assert m.post().status_code==403
    assert m.post("",STAFF).status_code==403


def test_claim_revokes_pending_publish(fixture):
    result=fixture.client.post(URL+"demo-product/reserve",headers=AUTH,
        json={"model":"aop_hoodie","job_id":"job","request_id":"uuid"})
    fixture.claim="55"
    assert result.status_code==200
    finished=fixture.client.post(URL+"demo-product/complete",headers=AUTH,
        json={"product_id":"gid://shopify/Product/100","reservation_id":result.json()["reservation_id"]})
    assert finished.status_code==409 and not fixture.tagged.called


def test_only_digest_of_issued_credential_may_pass_without_issuer_secret(fixture,monkeypatch):
    other=anonymous_demo._make_token(DEMO)
    monkeypatch.delenv("ANONYMOUS_DEMO_SECRET")
    assert fixture.post().status_code==200
    assert fixture.post(other).status_code==403
    assert fixture.post(fixture.state["resume_token_hash"]).status_code==403
    assert fixture.client.post(URL+"quick-verify?resume_token=wrong",headers=AUTH,json={"resume_token":fixture.token}).status_code==403
    fixture.state["resume_token_hash"]=""
    assert fixture.post().status_code==403


@pytest.mark.parametrize("fault",["expired","claimed","locked"])
def test_no_reactivation_after_store_change(fixture,fault):
    data=fixture.state
    data["prospect_demo"]={"product_model":"aop_beanie","product_id":"gid://shopify/Product/100","product_status":"building"}
    if fault=="expired": data["expires_at"]="2020-01-01T00:00:00Z"
    elif fault=="claimed": fixture.claim="88"
    else: data["prospect_demo"]["enabled"]=False
    fixture.client.get(URL+"demo-state",headers=AUTH)
    assert not fixture.tagged.called
    data["prospect_demo"]["product_status"]="available"
    assert fixture.client.post(URL+"demo-product/reserve",headers=AUTH,
        json={"model":"aop_beanie","job_id":"sample","request_id":"example"}).status_code==409
