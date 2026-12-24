"""Read-only deletion preflight. Any incomplete read blocks the mutation."""
import json
from urllib.parse import unquote


def pages(api, field, selection, extra=""):
    cursor = None
    seen = set()
    while True:
        query = ("query Check($cursor:String){" + field + "(first:12,after:$cursor" + extra +
                 "){nodes{" + selection + "} pageInfo{hasNextPage endCursor}}}")
        page = api(query, {"cursor": cursor})[field]
        for row in page["nodes"]:
            yield row
        if page["pageInfo"]["hasNextPage"] is False:
            return
        cursor = page["pageInfo"]["endCursor"]
        if not cursor or cursor in seen:
            raise RuntimeError("Incomplete dependency scan")
        seen.add(cursor)


def complete(node):
    if isinstance(node, dict):
        if "pageInfo" in node and node["pageInfo"]["hasNextPage"] is not False:
            raise RuntimeError("Nested references incomplete")
        for child in node.values():
            complete(child)
    elif isinstance(node, list):
        for child in node:
            complete(child)


def check_orders(api, targets, matches):
    scopes = api("{currentAppInstallation{accessScopes{handle}}}", {})["currentAppInstallation"]["accessScopes"]
    if "read_all_orders" not in {s["handle"] for s in scopes}:
        raise RuntimeError("Full order visibility required")
    for row in pages(api, "orders", """
      id cancelledAt displayFulfillmentStatus customAttributes{value}
      lineItems(first:50){nodes{product{id} customAttributes{value}} pageInfo{hasNextPage}}
    """):
        if row["cancelledAt"] or row["displayFulfillmentStatus"] == "FULFILLED":
            continue
        complete(row)
        for line in row["lineItems"]["nodes"]:
            if not line["product"] or line["product"]["id"] in targets:
                raise RuntimeError("Pending or unresolved order line")
        if matches(row):
            raise RuntimeError("Pending order references artwork")


def preflight(api, handle, targets, files, collection=None, removing_store=False):
    keys = set(files)
    ids = sorted(files)
    for i in range(0, len(ids), 50):
        chunk = ids[i:i+50]
        nodes = api("""query Art($ids:[ID!]!){nodes(ids:$ids){
          id ... on MediaImage{image{url}} ... on GenericFile{url}
        }}""", {"ids":chunk})["nodes"]
        if len(nodes) != len(chunk):
            raise RuntimeError("Missing file metadata")
        for gid, node in zip(chunk, nodes):
            if not node or node["id"] != gid:
                raise RuntimeError("Unresolved file reference")
            url = node.get("url") or (node.get("image") or {}).get("url")
            if not url:
                raise RuntimeError("Unresolved file URL")
            keys.add(unquote(url.split("?")[0].split("/")[-1]))
    def matches(row):
        body = unquote(json.dumps(row, ensure_ascii=False)).replace("\\/", "/").lower()
        return any(k.lower() in body for k in keys)
    stores = set()
    for row in pages(api,"metaobjects","handle fields{value}",',type:"custom_shop"'):
        stores.add(row["handle"])
        if removing_store and row["handle"] == handle:
            continue
        if matches(row):
            raise RuntimeError("Shared storefront artwork")
    if handle not in stores:
        raise RuntimeError("Cannot establish store ownership")
    for row in pages(api,"collections","id handle image{url} descriptionHtml metafields(first:25){nodes{value} pageInfo{hasNextPage}}"):
        complete(row)
        if collection and row["id"] == collection:
            if row["handle"] != handle:
                raise RuntimeError("Collection ownership mismatch")
            continue
        if matches(row):
            raise RuntimeError("Collection reference")
    found = set()
    for row in pages(api,"products","""id tags descriptionHtml
      collections(first:15){nodes{id handle} pageInfo{hasNextPage}}
      media(first:25){nodes{id} pageInfo{hasNextPage}}
      metafields(first:25){nodes{value} pageInfo{hasNextPage}}"""):
        complete(row)
        if row["id"] in targets:
            found.add(row["id"])
            if set(row["tags"]) & stores != {handle} or any(
                    c["handle"] in stores - {handle} for c in row["collections"]["nodes"]):
                raise RuntimeError("Shared product or ownership mismatch")
        elif matches(row) or (removing_store and handle in row["tags"]):
            raise RuntimeError("Product still in use")
    if found != targets:
        raise RuntimeError("Product inventory changed")
    for row in pages(api,"productVariants","product{id} metafields(first:20){nodes{value} pageInfo{hasNextPage}}"):
        complete(row)
        if row["product"]["id"] not in targets and matches(row):
            raise RuntimeError("Variant still uses artwork")
    check_orders(api, targets, matches)
