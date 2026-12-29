import pytest
import order_art_guard as g

PID = "gid://shopify/Product/812"
TEAM = "harbor-qa-81"
ART = "print_harbor-qa-81_blue.png"
URL = "https://cdn.shopify.com/s/files/1/files/" + ART
SCOPE = {"currentAppInstallation":{"accessScopes":[dict(handle=s) for s in
         ["read_all_orders", "read_orders", "write_draft_orders"]]}}


def page(nodes, cursor=None):
    return dict(nodes=nodes, pageInfo=dict(hasNextPage=bool(cursor), endCursor=cursor))


def order(pid=PID):
    return dict(id="o", displayFulfillmentStatus="UNFULFILLED", returnStatus="NO_RETURN",
                tags=[], fulfillments=[], job=None, mapping=None, customAttributes=[],
                lineItems=page([dict(product={"id":pid}, variant=None, customAttributes=[])]))


class Store:
    def __init__(self):
        self.orders = []
        self.drafts = []
        self.writes = []
        self.status = "ACTIVE"
        self.checkout = False

    def __call__(self, q, v):
        if q == g.SCOPES:
            return SCOPE
        if "ArtworkOrders" in q:
            if "draftOrders(" in q:
                return {"draftOrders":page(self.drafts)}
            return {"orders":page(self.orders)}
        if "ArtworkTargets" in q:
            return {"nodes":[dict(id=PID,status=self.status,tags=[TEAM,"custom-build--"+TEAM],
                                  collections=page([]))]}
        if q == g.STOP:
            self.writes.append(v["product"])
            self.status = v["product"]["status"]
            if self.checkout:
                self.orders.append(order())
            return dict(productUpdate=dict(product=v["product"],userErrors=[]))
        raise AssertionError(q)


@pytest.mark.parametrize("phase",["unpaid","dispatch","draft","shipped","partial","hold",
                                   "split","return","failed","missing","open-draft","review"])
def test_keep_originals(phase):
    s = Store()
    o = order()
    s.orders = [o]
    if phase == "open-draft":
        s.orders = []
        s.drafts = [dict(o,status="OPEN")]
    elif phase != "unpaid":
        o.update(displayFulfillmentStatus="FULFILLED",fulfillments=[
            dict(status="SUCCESS", deliveredAt="2026-01-01T12:00:00Z")])
        if phase in {"dispatch","draft","review"}:
            o["job"] = dict(value='{"status":"'+phase+'"}')
        if phase == "hold": o["tags"] = ["Reprint hold"]
        if phase == "missing": o["fulfillments"] = []
        if phase == "shipped": o["fulfillments"][0]["deliveredAt"] = None
        if phase == "split": o["fulfillments"].append(dict(status="SUCCESS",deliveredAt=None))
        if phase == "partial": o["displayFulfillmentStatus"] = "PARTIALLY_FULFILLED"
        if phase == "return": o["returnStatus"] = "IN_PROGRESS"
        if phase == "failed": o["fulfillments"][0]["status"] = "FAILURE"
    with pytest.raises(g.ArtworkHold, match="unfinished"):
        g.prepare(s,[PID],TEAM)
    assert not s.writes


def test_delivered_and_unrelated():
    s = Store()
    s.orders = [order("other"),dict(order(),displayFulfillmentStatus="FULFILLED",
        job=dict(value='{"status":"done"}'),
        fulfillments=[dict(status="SUCCESS", deliveredAt="2026-01-01T12:00:00Z")])]
    g.prepare(s,[PID],TEAM,entire=True)
    assert s.writes == [{"id":PID,"status":"DRAFT"}]


def test_race():
    s = Store()
    s.checkout = True
    with pytest.raises(g.ArtworkHold,match="retained"):
        g.prepare(s,[PID],TEAM)
    assert s.status == "DRAFT"


@pytest.mark.parametrize("source",["job","mapping","variant","line","order"])
def test_shared_url(source):
    s = Store()
    o = order("other")
    s.orders = [o]
    item = o["lineItems"]["nodes"][0]
    value = dict(value=URL+"?v=2")
    if source in ("job","mapping"): o[source] = value
    if source == "variant": item["variant"] = dict(art=value)
    if source == "line": item["customAttributes"] = [value]
    if source == "order": o["customAttributes"] = [value]
    with pytest.raises(g.ArtworkHold,match="unfinished"):
        g.prepare(s,[PID],TEAM,urls=[URL])
    assert not s.writes


@pytest.mark.parametrize("error",[{},None,{"currentAppInstallation":{"accessScopes":[]}}])
def test_no_permissions(error):
    with pytest.raises(g.ArtworkHold):
        g.prepare(lambda *args:error,[PID],TEAM)


def test_paginated():
    s = Store()
    def api(q,v):
        if "orders(" in q:
            if not v["after"]: return {"orders":page([], "second")}
            return {"orders":page([dict(order(),lineItems=page([], "last"))])}
        if "ArtworkLines" in q:
            assert v["after"]=="last"
            return {"order":dict(lineItems=order()["lineItems"])}
        return s(q,v)
    with pytest.raises(g.ArtworkHold,match="unfinished"):
        g.prepare(api,[PID],TEAM)
    assert not s.writes


def test_cycle():
    with pytest.raises(g.ArtworkHold):
        list(g._pages(lambda after: page([], "same")))


def test_deprovision_stops_before_first_delete(monkeypatch):
    for name in ("SHOP","API_VERSION","CLIENT_SECRET"):
        monkeypatch.setenv(name,"test")
    import shopify_deprovision as d
    s = Store()
    s.orders = [order()]
    def api(q,v):
        if "collectionByIdentifier" in q: return {"collectionByIdentifier":None}
        return s(q,v)
    monkeypatch.setattr(d,"shopify_graphql",api)
    monkeypatch.setattr(d,"get_metaobject_by_handle",lambda h:None)
    monkeypatch.setattr(d,"get_products_by_tag",lambda h:[dict(id=PID,tags=[h])])
    monkeypatch.setattr(d,"get_product_print_file_urls",lambda p:{URL})
    monkeypatch.setattr(d,"get_file_gids_for_urls",lambda u:set())
    monkeypatch.setattr(d,"get_store_named_file_gids",lambda h:set())
    monkeypatch.setattr(d,"delete_product",lambda p:pytest.fail("lost recipe"))
    monkeypatch.setattr(d,"delete_files",lambda ids:pytest.fail("lost files"))
    assert "unfinished" in str(d.deprovision(TEAM,[]))
    assert not s.writes
