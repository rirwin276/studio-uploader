"""Retain originals, including variant recipes, while a checkout still needs them.

Always use a fresh Shopify read, never a webhook cache or an order-tag search.
No order/customer contents are logged. A hold does not schedule a future delete.
"""
import json
import re
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit

from product_visibility import exclusively_owned


class ArtworkHold(RuntimeError):
    pass


PENDING = "Artwork protected for an unfinished order. Retry after confirmed delivery."
UNKNOWN = "Deletion paused. Could not verify order artwork safety."
SCOPES = "{currentAppInstallation{accessScopes{handle}}}"
LINE = """product{id} customAttributes{value}
  variant{id art:metafield(namespace:"custom",key:"print_map"){value}}"""
PAGE = "pageInfo{hasNextPage endCursor}"
COMMON = """id customAttributes{value}
 lineItems(first:10){nodes{%s}%s}""" % (LINE, PAGE)
FIELDS = {
    "draftOrders": "status " + COMMON,
    "orders": """displayFulfillmentStatus returnStatus tags
      fulfillments(first:50){status deliveredAt}
      job:metafield(namespace:"custom",key:"printful_dispatch_v1"){value}
      mapping:metafield(namespace:"custom",key:"printful_line_item_map"){value}
      """ + COMMON
}


def _pages(fetch):
    seen = set()
    after = None
    while True:
        page = fetch(after)
        if not isinstance(page["nodes"], list):
            raise ArtworkHold(UNKNOWN)
        yield from page["nodes"]
        info = page["pageInfo"]
        if info["hasNextPage"] is False:
            return
        after = info["endCursor"]
        if info["hasNextPage"] is not True or not after or after in seen:
            raise ArtworkHold(UNKNOWN)
        seen.add(after)


def _finished(order):
    if (order["displayFulfillmentStatus"] != "FULFILLED" or
            order["returnStatus"] != "NO_RETURN" or
            any(re.search("hold|reprint|replacement|dispute|review|mistake|issue", t, re.I)
                for t in order["tags"])):
        return False
    parcels = order["fulfillments"]
    if not parcels or len(parcels) >= 50:
        return False
    for parcel in parcels:
        if parcel["status"] != "SUCCESS" or not parcel["deliveredAt"]:
            return False
        at = datetime.fromisoformat(parcel["deliveredAt"].replace("Z", "+00:00"))
        if not at.tzinfo or at > datetime.now(timezone.utc):
            return False
    if order["job"] and json.loads(order["job"]["value"]).get("status") != "done":
        return False
    return True


def _check(api, ids, handle, keys):
    scopes = {x["handle"] for x in api(SCOPES, {})["currentAppInstallation"]["accessScopes"]}
    if not ("read_all_orders" in scopes and scopes & {"read_orders", "write_orders"}
            and scopes & {"read_draft_orders", "write_draft_orders"}):
        raise ArtworkHold(UNKNOWN)
    # Custom attributes, dispatch retries and other products' variant maps
    # may refer to the same art even under different product IDs.
    def inspect(value):
        body = unquote(json.dumps(value, ensure_ascii=False)).casefold()
        if any(key in body for key in keys):
            raise ArtworkHold(PENDING)
        if handle and re.search(r"(?<![a-z0-9-])" + re.escape(handle) + r"(?![a-z0-9-])", body):
            raise ArtworkHold(PENDING)

    for root, fields in FIELDS.items():
        q = "query ArtworkOrders($after:String){%s(first:8,after:$after,reverse:true){nodes{%s}%s}}" % (root, fields, PAGE)
        for row in _pages(lambda after: api(q, {"after": after})[root]):
            draft = root == "draftOrders"
            if (row["status"] == "COMPLETED" if draft else _finished(row)):
                continue
            inspect(row["customAttributes"])
            if not draft:
                inspect([row["job"], row["mapping"]])
            kind = "draftOrder" if draft else "order"
            more = "query ArtworkLines($id:ID!,$after:String!){%s(id:$id){lineItems(first:50,after:$after){nodes{%s}%s}}}" % (kind, LINE, PAGE)
            def lines(after):
                if after is None:
                    return row["lineItems"]
                return api(more, {"id": row["id"], "after": after})[kind]["lineItems"]
            for line in _pages(lines):
                if line["product"] and line["product"]["id"] in ids:
                    raise ArtworkHold(PENDING)
                inspect(line["customAttributes"])
                if line["variant"]:
                    inspect(line["variant"]["art"])


def _keys(files, urls):
    keys = set(files)
    for url in urls:
        name = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        if name:
            keys.add(name)
    return {k.casefold() for k in keys if k}


def verify(api, ids, *, handle=None, files=(), urls=()):
    try:
        _check(api, set(ids), handle, _keys(files, urls))
    except ArtworkHold:
        raise
    except Exception as exc:
        raise ArtworkHold(UNKNOWN) from exc


PRODUCTS = """query ArtworkTargets($ids:[ID!]!){nodes(ids:$ids){
 ... on Product{id status tags collections(first:25){nodes{handle templateSuffix}pageInfo{hasNextPage}}}
}}"""
STOP = """mutation PauseCheckout($product:ProductUpdateInput!){
 productUpdate(product:$product){product{id status}userErrors{message}}
}"""


def prepare(api, ids, handle, *, entire=False, files=(), urls=()):
    """Check before changing anything, then stop sales and rescan for racing orders.

    If a late order or API error intervenes, keep the recipe and files in place.
    Never automatically republish a product an admin requested to remove.
    """
    ids = sorted(set(ids))
    args = dict(handle=handle if entire else None, files=files, urls=urls)
    verify(api, ids, **args)
    paused = False
    try:
        for offset in range(0, len(ids), 20):
            batch = ids[offset:offset+20]
            products = api(PRODUCTS, {"ids": batch})["nodes"]
            if [p["id"] for p in products] != batch:
                raise ArtworkHold(UNKNOWN)
            for product in products:
                if not exclusively_owned(product, handle):
                    raise ArtworkHold("Cannot verify exclusive product ownership.")
                if product["status"] in {"DRAFT", "ARCHIVED"}:
                    continue
                if product["status"] not in {"ACTIVE", "UNLISTED"}:
                    raise ArtworkHold(UNKNOWN)
                target = {"id": product["id"], "status": "DRAFT"}
                paused = True
                result = api(STOP, {"product": target})["productUpdate"]
                if result["userErrors"] or result["product"] != target:
                    raise ArtworkHold(UNKNOWN)
        if paused:
            verify(api, ids, **args)
    except Exception as exc:
        if paused:
            raise ArtworkHold("Deletion paused. Check the store for products left in draft. "
                              "Artwork retained. Retry after order verification.") from exc
        if isinstance(exc, ArtworkHold):
            raise
        raise ArtworkHold(UNKNOWN) from exc


def file_urls(api, files):
    """Resolve logo and generated file IDs too, not only variant artwork."""
    ids = sorted(files)
    urls = set()
    for offset in range(0, len(ids), 60):
        batch = ids[offset:offset+60]
        nodes = api("""query ArtworkNames($ids:[ID!]!){nodes(ids:$ids){
          id ... on MediaImage{image{url}} ... on GenericFile{url}
        }}""", {"ids": batch})["nodes"]
        if len(nodes) != len(batch):
            raise ArtworkHold(UNKNOWN)
        for expected, node in zip(batch, nodes):
            if node is None:  # Already deleted during an earlier attempt.
                continue
            url = node.get("url") or (node.get("image") or {}).get("url")
            if node["id"] != expected or not url:
                raise ArtworkHold(UNKNOWN)
            urls.add(url)
    return urls
