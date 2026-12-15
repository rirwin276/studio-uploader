"""Exercise the deployed uploader wrappers and preview routes without external I/O."""
import os
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ.setdefault("SHOP", "example.invalid")
os.environ.setdefault("CLIENT_SECRET", "fixture")
os.environ.setdefault("API_VERSION", "2026-01")

import anonymous_demo as demo
import anonymous_preview_api as preview
import app as core
# Register the deployed routes, but never start production scheduling workers
# in the test process. They would compete with isolated intake queue tests.
with patch("threading.Thread.start"):
    import fixed_app as wrapper

STORE = "testing-demo-aabbcc"
REASONS = ("ss-incomplete-mockups", "ss-incomplete-print-recipe", "ss-incomplete-art")


def product(n, *tags, status="DRAFT"):
    return {"id": f"gid://shopify/Product/{n}", "status": status, "title": "Test",
            "tags": [STORE, *tags], "images": {"nodes": [{"id": "img"}]}}


@pytest.fixture
def rows(monkeypatch):
    monkeypatch.setattr(wrapper, "_CACHE", {})
    monkeypatch.setattr(core, "_require_admin_secret", lambda request: None)
    monkeypatch.setattr(core, "_get_custom_shop", lambda handle: {"fields": {}})
    monkeypatch.setattr(core.requests.sessions.Session, "request", Mock(side_effect=AssertionError("Unexpected HTTP")))
    return [product(1, status="ACTIVE"), product(2, "ss-preview-hidden"), product(3),
            product(4, REASONS[0]), product(5, REASONS[1], "ss-preview-hidden"),
            product(6, REASONS[2], status="ACTIVE")]


def test_admin_lists_and_cached_result_keep_intentionally_hidden(rows, monkeypatch):
    assert wrapper.app is core.app
    fetch = Mock(return_value={"products": {"edges": [{"node": p} for p in rows]}})
    monkeypatch.setattr(wrapper, "_graphql_products", fetch)
    client = TestClient(wrapper.app)
    for cached in (False, True):
        body = client.get(f"/admin/store/{STORE}/products").json()
        assert body["cached"] is cached
        assert [(p["id"], p["hidden"]) for p in body["products"]] == [
            (rows[0]["id"], False), (rows[1]["id"], True), (rows[2]["id"], True)]
    fetch.assert_called_once()


@pytest.mark.parametrize("index", [1, 2, 3, 4, 5])
def test_stale_admin_show_requires_current_eligible_product(rows, monkeypatch, index):
    p = rows[index]
    graph = Mock(side_effect=[{"product": p}, {"productUpdate": {"product": {"id": p["id"], "status": "ACTIVE"}}}])
    monkeypatch.setattr(core, "_shopify_graphql", graph)
    result = TestClient(wrapper.app).post(f"/admin/store/{STORE}/products/{p['id']}/hide", json={"hidden": False})
    assert result.status_code == (200 if index < 3 else 404)
    assert graph.call_count == (2 if index < 3 else 1)


def test_preview_filters_both_admin_and_shop_and_cannot_unhide_failed_product(rows, monkeypatch):
    source = Mock(return_value={"products": {"nodes": rows}})
    stub = SimpleNamespace(_shopify_graphql=source)
    assert preview.products(stub, STORE) == rows[:3]
    app = FastAPI()
    monkeypatch.setattr(preview, "authorize", lambda *a, **kw: (STORE, {}, {}))
    preview.install(app, stub)
    client = TestClient(app)
    for p in rows[3:]:
        response = client.post("/api/demo/product", json={"id": p["id"], "action": "show"})
        assert response.status_code == 403
    assert all("mutation" not in args[0] for args, _ in source.call_args_list)
    source.side_effect = [{"products": {"nodes": rows}}, {"productUpdate": {"product": rows[1]}}]
    assert client.post("/api/demo/product", json={"id": rows[1]["id"], "action": "show"}).status_code == 200
    assert source.call_args.args[1]["input"]["tags"] == [STORE]


def test_automatic_publication_skips_all_incomplete_and_intentionally_hidden(rows, monkeypatch):
    graph = Mock(return_value={"products": {"nodes": rows}})
    stub = SimpleNamespace(_shopify_graphql=graph, _shopify_rest_put=Mock())
    monkeypatch.setattr(demo, "_tag_products", Mock())
    demo._activate_store_products(stub, STORE)
    stub._shopify_rest_put.assert_called_once_with("products/3.json", {"product": {"id": 3, "status": "active", "published": True}})
    graph.return_value = {"products": {"nodes": rows[3:]}}
    with pytest.raises(RuntimeError):
        demo._activate_store_products(stub, STORE)
    assert stub._shopify_rest_put.call_count == 1


def test_ready_demo_callback_cannot_reactivate_failed_product(rows, monkeypatch):
    p = rows[4]
    graph = Mock(return_value={"product": p, "products": {"nodes": [rows[0], p]}})
    stub = SimpleNamespace(_shopify_graphql=graph, _shopify_rest_put=Mock())
    monkeypatch.setattr(demo, "_tag_products", Mock())
    demo.tag_product_if_anonymous(stub, {"source": demo.SOURCE, "handle": STORE, "status": "ready"}, p["id"])
    stub._shopify_rest_put.assert_not_called()


BUILDING = {"status": "building", "is_fully_ready": "false", "owner_customer_id": "unclaimed"}


def test_pending_admin_results_are_not_cached_and_unlock_at_readiness(rows, monkeypatch):
    graph = Mock(side_effect=[
        {"shop": {"status": {"value": "building"}, "ready": {"value": flag}},
         "products": {"edges": [{"node": rows[0]}]}} for flag in ("false", "true")
    ])
    monkeypatch.setattr(wrapper, "_graphql_products", graph)
    client = TestClient(wrapper.app)
    url = f"/admin/store/{STORE}/products"
    assert client.get(url).json()["products"] == []
    assert client.get(url).json()["products"][0]["id"] == rows[0]["id"]


def test_pre_review_admin_edits_and_ownerless_claim_do_not_write(rows, monkeypatch):
    monkeypatch.setattr(core, "_get_custom_shop", lambda handle: {"fields": dict(BUILDING)})
    monkeypatch.setattr(core, "_get_customer_tags", lambda gid: [])
    monkeypatch.setattr(core, "_ADMIN_SECRET", "testing")
    graph, claim = Mock(), Mock()
    monkeypatch.setattr(core, "_shopify_graphql", graph)
    monkeypatch.setattr(core, "_try_create_collection_claim", claim)
    client = TestClient(wrapper.app)
    url = f"/admin/store/{STORE}/products/{rows[0]['id']}"
    assert client.post(url + "/hide", json={"hidden": True}).status_code == 409
    assert client.post(url + "/hide", json={"hidden": False}).status_code == 409
    assert client.post(url + "/pin", json={"pinned": True}).status_code == 409
    assert client.delete(url).status_code == 409
    assert client.post(f"/admin/store/{STORE}/color-selections", json={"colors": ["Blue"], "secret": "testing"}).status_code == 409
    assert client.post(f"/api/storefront/{STORE}/join", json={"customer_id": "123"}).status_code == 409
    claim.assert_not_called()
    graph.assert_not_called()


def test_guest_progress_remains_available_until_product_edits_unlock(rows, monkeypatch):
    import prospect_demo
    token = "local"
    fields = dict(BUILDING)
    state = {"status": "anonymous_building", "source": demo.SOURCE, "store_status": demo.STORE_STATUS,
             "resume_token_hash": demo._token_hash(token)}
    monkeypatch.setattr(demo, "_verify_token", lambda raw: {"h": STORE})
    monkeypatch.setattr(demo, "_origin_allowed", lambda req: True)
    monkeypatch.setattr(demo.outreach_tracking, "read", lambda *a: state)
    monkeypatch.setattr(core, "_get_custom_shop", lambda handle: {"fields": fields})
    graph = Mock()
    monkeypatch.setattr(core, "_shopify_graphql", graph)
    app = FastAPI()
    demo.install_anonymous_demo_routes(app, core)
    preview.install(app, core)
    client = TestClient(app, headers={"Authorization": "Bearer " + token})
    assert client.get("/api/demo/status").json()["phase"] == "building"
    data = client.get("/api/demo/store").json()
    assert data["products"] == [] and data["products_ready"] is False
    for endpoint in ("product", "builder"):
        assert client.post("/api/demo/" + endpoint, json={"id": rows[0]["id"], "action": "delete"}).status_code == 409
    assert client.get("/api/demo/catalog").status_code == 409
    assert not prospect_demo._confirm_unclaimed(core, STORE, state)
    graph.assert_not_called()
    fields.update(status="active", is_fully_ready="true")
    assert prospect_demo._confirm_unclaimed(core, STORE, state)
    graph.side_effect = [{"products": {"nodes": rows}}, {"productUpdate": {"product": rows[1]}}]
    assert client.post("/api/demo/product", json={"id": rows[1]["id"], "action": "show"}).status_code == 200
