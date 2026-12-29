import importlib
import pytest
from product_visibility import can_delete


@pytest.fixture
def api(monkeypatch):
    for key, value in dict(SHOP="example.myshopify.com", API_VERSION="2026-01", CLIENT_SECRET="test").items():
        monkeypatch.setenv(key, value)
    return importlib.import_module("shopify_deprovision")


def test_exact_paginated_access(api, monkeypatch):
    tag = "storefront-member--team"
    def query(q, v):
        assert v["query"] == 'tag:"' + tag + '"'
        first = v["after"] is None
        return {"customers": {"edges": [
            {"node": {"id": "1" if first else "2", "tags": [tag.upper()]}},
            {"node": {"id": "3", "tags": [tag + "-2906"]}},
        ], "pageInfo": {"hasNextPage": first, "endCursor": "next"}}}
    monkeypatch.setattr(api, "shopify_graphql", query)
    assert [c["id"] for c in api.get_customers_with_tag(tag)] == ["1", "2"]


def test_preserve_concurrent_changes(api, monkeypatch):
    tags = ["VIP", "storefront-member--team-2906", "storefront-admin--team"]
    def query(q, v):
        if "getCustomer" in q:
            return {"customer": {"id": "1", "tags": tags.copy()}}
        assert "tagsRemove" in q and v["tags"] == ["storefront-admin--team"]
        tags.append("concurrent")
        tags.remove(v["tags"][0])
        return {"tagsRemove": {"node": {"id": "1", "tags": tags}, "userErrors": []}}
    monkeypatch.setattr(api, "shopify_graphql", query)
    for _ in range(2):
        api.customer_remove_tags("1", ["storefront-admin--team", "storefront-member--team"])
    assert tags == ["VIP", "storefront-member--team-2906", "concurrent"]


def test_pagination_and_deletion_fail_closed(api, monkeypatch):
    monkeypatch.setattr(api, "shopify_graphql", lambda *_: {
        "customers": {"edges": [], "pageInfo": {"hasNextPage": True}},
        "productDelete": {"userErrors": [], "deletedProductId": "other"}})
    with pytest.raises(RuntimeError):
        api.get_customers_with_tag("storefront-admin--team")
    with pytest.raises(RuntimeError):
        api.delete_product("id")


@pytest.mark.parametrize("tags,private,more,ok", [
    (["team"], ["team"], False, True),
    (["team"], ["team","team-2"], False, False),
    (["team"], ["team"], True, False),
    (["team"], [], False, False),
    (["team-2"], ["team"], False, False),
    (["team","custom-build--team-2"], ["team"], False, False),
    (["team","custom-build--team"], [], False, True),
])
def test_ownership(tags, private, more, ok):
    product = {"id": "p", "tags": tags, "collections": {
        "nodes": [{"templateSuffix": "private-store", "handle": h} for h in private],
        "pageInfo": {"hasNextPage": more}}}
    assert can_delete(lambda *_: {"product": product}, "p", "team") is ok
