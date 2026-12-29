"""A quarantined product must not appear as an ordinary owner-hidden item."""
_INCOMPLETE = frozenset({"ss-incomplete-mockups", "ss-incomplete-print-recipe", "ss-incomplete-art"})


def is_incomplete(product):
    return not _INCOMPLETE.isdisjoint(product.get("tags") or ())


def can_show(graphql, product_gid, handle, *, preview=False):
    """Check current Shopify tags even if an old admin tab still has a Show button."""
    result = graphql("query VisibilityGuard($id:ID!){product(id:$id){tags}}", {"id": product_gid})
    product = result.get("product") or {}
    tags = product.get("tags") or ()
    return handle in tags and not is_incomplete(product) and (not preview or "ss-preview-hidden" not in tags)


def initial_build_pending(fields, state=None):
    """Only the initial build state locks product access, never a missing legacy flag."""
    if str(fields.get("is_fully_ready") or "").strip().lower() == "true":
        return False
    return (str(fields.get("status") or "").strip().lower() == "building"
            or (state or {}).get("status") in {"anonymous_building", "queued", "building", "provisioned"})

def belongs_to_store(product, handle):
    """Shopify tag search can also return products of similarly named stores."""
    tags = product.get("tags") or ()
    if not handle or handle not in tags:
        return False
    for tag in tags:
        for prefix in ("custom-build--", "store:"):
            if tag.startswith(prefix) and tag[len(prefix):] != handle:
                return False
    return True


def exclusively_owned(product, handle):
    if not belongs_to_store(product, handle):
        return False
    groups = product.get("collections") or {}
    if (groups.get("pageInfo") or {}).get("hasNextPage") is not False:
        return False
    if not isinstance(groups.get("nodes"), list):
        return False
    private = {c["handle"] for c in groups["nodes"] if c["templateSuffix"] == "private-store"}
    if private:
        return private == {handle}
    # Drafts may not have joined a collection yet. Require a store marker
    # before treating a generic product tag as proof of ownership.
    return any(tag in product["tags"] for tag in ("custom-build--" + handle, "store:" + handle))


def can_delete(graphql, product_gid, handle):
    result = graphql("""query ProductOwnership($id:ID!){
      product(id:$id){id tags collections(first:50){
        nodes { handle templateSuffix } pageInfo {hasNextPage}
      }}
    }""", {"id": product_gid})
    product = result.get("product") or {}
    return product.get("id") == product_gid and exclusively_owned(product, handle)
