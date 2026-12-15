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
