"""Public, reversible try-before-signup storefront demos.

This module deliberately sits beside the normal website request form and the
cold-outreach pipeline.  It reuses their proven Shopify provisioner and the
one-product prospect demo, but only records rows with the exact
``anonymous_demo`` source/state pair.  The public start route is inert unless
``ANONYMOUS_DEMO_ENABLED`` is explicitly enabled.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import smtplib
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, Iterable
from email.mime.text import MIMEText
from urllib.parse import quote

from fastapi import File, Form, Request, UploadFile
from fastapi.responses import JSONResponse

import outreach_appearance
import outreach_tracking
from product_visibility import is_incomplete
from anonymous_demo_retention import overnight_deadline


SOURCE = outreach_tracking.ANONYMOUS_DEMO_SOURCE
STORE_STATUS = outreach_tracking.ANONYMOUS_DEMO_STORE_STATUS
_SAFE_HANDLE = re.compile(r"^[a-z0-9][a-z0-9-]{0,127}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_INSTALL_LOCK = threading.Lock()
_INSTALL_ATTRIBUTE = "_stella_anonymous_demo_routes_installed"
_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: Dict[str, Deque[float]] = defaultdict(deque)
_RATE_WINDOW_SECONDS = 60 * 60
_DEFAULT_RATE_LIMIT = 2
_ACTIVE_BUILD_STATUSES = frozenset({"anonymous_building", "building", "queued", "provisioned"})
_TOKEN_VERSION = 1
_TOKEN_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
_PRODUCT_TAG = "ss-anonymous-demo"


def enabled() -> bool:
    return os.getenv("ANONYMOUS_DEMO_ENABLED", "").strip().lower() in {"1", "true", "yes"}


def _secret() -> bytes:
    value = os.getenv("ANONYMOUS_DEMO_SECRET", "").strip()
    return value.encode("utf-8") if len(value) >= 32 else b""


def _allowed_origins() -> set[str]:
    raw = os.getenv(
        "ANONYMOUS_DEMO_ALLOWED_ORIGINS",
        "https://stellasageco.com,https://www.stellasageco.com",
    )
    return {item.strip().rstrip("/").lower() for item in raw.split(",") if item.strip()}


def _origin_allowed(request: Request) -> bool:
    origin = str(request.headers.get("origin") or "").strip().rstrip("/").lower()
    # Non-browser clients omit Origin.  The route still has rate/global caps;
    # tests and server-to-server health probes must remain possible.
    return not origin or origin in _allowed_origins()


def _client_key(request: Request) -> str:
    return str(getattr(getattr(request, "client", None), "host", "unknown") or "unknown")[:120]


def _rate_allowed(request: Request) -> bool:
    now = time.time()
    limit_raw = os.getenv("ANONYMOUS_DEMO_RATE_LIMIT_PER_HOUR", str(_DEFAULT_RATE_LIMIT))
    try:
        limit = max(1, min(20, int(limit_raw)))
    except ValueError:
        limit = _DEFAULT_RATE_LIMIT
    key = _client_key(request)
    with _RATE_LOCK:
        bucket = _RATE_BUCKETS[key]
        while bucket and bucket[0] <= now - _RATE_WINDOW_SECONDS:
            bucket.popleft()
        if len(bucket) >= limit:
            return False
        bucket.append(now)
        return True


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _make_token(handle: str) -> str:
    secret = _secret()
    if not secret:
        raise RuntimeError("Anonymous demo signing secret is not configured")
    now = int(time.time())
    payload = {
        "v": _TOKEN_VERSION,
        "h": handle,
        "n": secrets.token_urlsafe(18),
        "iat": now,
        "exp": now + _TOKEN_MAX_AGE_SECONDS,
    }
    encoded = _b64encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = _b64encode(hmac.new(secret, encoded.encode("ascii"), hashlib.sha256).digest())
    return f"{encoded}.{signature}"


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _verify_token(token: str) -> Dict[str, Any]:
    secret = _secret()
    if not secret or not token or "." not in token:
        raise ValueError("invalid return link")
    encoded, supplied = token.split(".", 1)
    expected = _b64encode(hmac.new(secret, encoded.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(supplied, expected):
        raise ValueError("invalid return link")
    try:
        payload = json.loads(_b64decode(encoded).decode("utf-8"))
    except Exception as exc:
        raise ValueError("invalid return link") from exc
    if payload.get("v") != _TOKEN_VERSION or int(payload.get("exp") or 0) < int(time.time()):
        raise ValueError("return link expired")
    handle = str(payload.get("h") or "").strip().lower()
    if not _SAFE_HANDLE.fullmatch(handle):
        raise ValueError("invalid return link")
    return payload


def _bearer(request: Request) -> str:
    value = str(request.headers.get("authorization") or "").strip()
    return value[7:].strip() if value.lower().startswith("bearer ") else ""


def _slug(value: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    return (text or "team-store")[:72].rstrip("-")


def _store_urls(handle: str, *, claimed: bool = False) -> Dict[str, str]:
    if claimed:
        store = f"https://stellasageco.com/collections/{handle}"
        return {
            "preview_url": store,
            "store_url": store,
            "admin_url": f"https://stellasageco.com/pages/admin-powers?shop={handle}",
            "claim_url": store,
        }
    return {
        "preview_url": f"https://stellasageco.com/collections/{handle}?preview=1",
        "admin_url": f"https://stellasageco.com/pages/admin-powers?shop={handle}&prospect_demo=1",
        "claim_url": f"https://stellasageco.com/pages/join-store?shop={handle}",
    }


def _send_ready_email(email: str, name: str, token: str) -> None:
    """Send one transactional ready notice when the visitor opted in.

    The raw return token is never persisted server-side; it exists only in the
    browser and this short-lived worker argument. A failed email cannot make
    the build fail because the browser return link remains authoritative.
    """
    if not email:
        return
    host = os.getenv("SMTP_HOST", "").strip()
    user = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_PASS", "")
    if not host or not user or not password:
        print(f"[anonymous-demo] SMTP not configured; browser return link remains available for {name}")
        return
    try:
        port = int(os.getenv("SMTP_PORT", "587"))
    except ValueError:
        port = 587
    link = f"https://stellasageco.com/pages/request-storefront-form?view=start-team-store#resume={token}"
    message = MIMEText(
        f"Your temporary Stella & Sage store for {name} is ready.\n\n"
        f"Return to your demo: {link}\n\n"
        "You can customize it and build one product before signing in. "
        "Claim it within 48 hours of readiness to keep it.",
        "plain",
        "utf-8",
    )
    message["Subject"] = f"Your {name} demo store is ready"
    message["From"] = user
    message["To"] = email
    try:
        with smtplib.SMTP(host, port, timeout=30) as server:
            server.ehlo()
            server.starttls()
            server.login(user, password)
            server.sendmail(user, [email], message.as_string())
    except Exception as exc:
        print(f"[anonymous-demo] ready email failed for {name}: {exc}")


def _active_count(core: Any) -> int:
    count = 0
    now = datetime.now(timezone.utc)
    for state in outreach_tracking.list_all(core).values():
        if not outreach_tracking.is_anonymous_demo_source(state.get("source")):
            continue
        if str(state.get("claim_status") or "unclaimed").lower() == "claimed":
            continue
        if str(state.get("status") or "").lower() not in _ACTIVE_BUILD_STATUSES:
            continue
        expiry = outreach_tracking.parse_iso(state.get("expires_at"))
        if expiry and expiry <= now:
            continue
        count += 1
    return count


def _at_capacity(core: Any) -> bool:
    maximum_raw = os.getenv("ANONYMOUS_DEMO_MAX_ACTIVE", "20")
    try:
        maximum = max(1, min(200, int(maximum_raw)))
    except ValueError:
        maximum = 20
    return _active_count(core) >= maximum


def _unique_handle(core: Any, name: str) -> str:
    base = _slug(name)
    for _attempt in range(8):
        handle = f"{base}-demo-{secrets.token_hex(3)}"[:120].rstrip("-")
        if core._get_custom_shop(handle) is not None:
            continue
        if outreach_tracking.read(core, handle):
            continue
        return handle
    raise RuntimeError("Unable to reserve a unique demo store name")


async def _save_logo_session(core: Any, upload: UploadFile, handle: str, reviewed_session: str = "") -> str:
    raw = await core._read_upload_limited(upload, core.MAX_UPLOAD_BYTES)
    if not raw:
        raise ValueError("Logo upload was empty")
    from starlette.concurrency import run_in_threadpool
    vector = core._vector_for(reviewed_session, raw) if reviewed_session else None
    image = await run_in_threadpool(lambda: core._pil_open_safe(raw).convert("RGBA"))
    session_id = f"anonymous-{handle}-{uuid.uuid4().hex[:12]}"
    paths = core._paths(session_id)
    def prepare():
        paths["orig_master"].parent.mkdir(parents=True, exist_ok=True)
        image.save(paths["orig_master"], "PNG", compress_level=3)
        core._build_original_assets(session_id)
        core._write_active_files(session_id, "original")
        if vector:
            core._remember_vector(session_id, vector, paths["curr"].read_bytes())
    await run_in_threadpool(prepare)
    core._sess_set(
        session_id,
        status="uploaded",
        stage="uploaded",
        is_svg=bool(vector),
        created_at=time.time(),
        quality_flags=[],
        finalized=False,
        processing=False,
        processed_available=False,
        active_version="original",
        selected=True,
        error="",
    )
    return session_id


def _tag_products(core: Any, product_ids: Iterable[str], *extra_tags: str) -> None:
    mutation = """
    mutation TagAnonymousDemoProduct($id: ID!, $tags: [String!]!) {
      tagsAdd(id: $id, tags: $tags) { node { id } userErrors { field message } }
    }
    """
    for product_id in product_ids:
        if not product_id:
            continue
        normalized_id = str(product_id).strip()
        if normalized_id.isdigit():
            normalized_id = f"gid://shopify/Product/{normalized_id}"
        if not re.fullmatch(r"gid://shopify/Product/\d+", normalized_id):
            raise RuntimeError(f"Invalid Shopify product id: {normalized_id[:80]}")
        tags = list(dict.fromkeys([_PRODUCT_TAG, *[tag for tag in extra_tags if tag]]))
        last_error = ""
        for attempt in range(3):
            result = core._shopify_graphql(mutation, {"id": normalized_id, "tags": tags})
            errors = ((result.get("tagsAdd") or {}).get("userErrors")) or []
            if not errors:
                last_error = ""
                break
            last_error = "; ".join(str(error.get("message") or error) for error in errors)
            if attempt < 2:
                time.sleep(0.2 * (attempt + 1))
        if last_error:
            raise RuntimeError(f"Unable to mark anonymous demo product: {last_error[:300]}")


def tag_product_if_anonymous(core: Any, state: Dict[str, Any], product_id: str) -> None:
    if outreach_tracking.is_anonymous_demo_source(state.get("source")):
        handle = str(state.get("handle") or state.get("storefront_handle") or "").strip()
        if not handle:
            raise RuntimeError("Anonymous demo product has no store handle")
        _tag_products(core, [product_id], handle)
        if str(state.get("status") or "").lower() in {"ready", "claimed"}:
            # Re-read the store products before activating. Builders can return
            # an already-active product; the old unconditional REST write was
            # the reason a successfully-created product was left forever in
            # the UI's "building" state when Shopify rejected that extra write.
            _activate_store_products(core, handle)


def _tag_existing_store_products(core: Any, handle: str) -> None:
    query = """
    query AnonymousDemoProducts($query: String!, $after: String) {
      products(first: 100, query: $query, after: $after) {
        nodes { id }
        pageInfo { hasNextPage endCursor }
      }
    }
    """
    product_ids: list[str] = []
    cursor = None
    while True:
        result = core._shopify_graphql(query, {"query": f"tag:{handle}", "after": cursor})
        connection = result.get("products") or {}
        product_ids.extend(str(node.get("id") or "") for node in (connection.get("nodes") or []))
        page = connection.get("pageInfo") or {}
        if not page.get("hasNextPage") or not page.get("endCursor"):
            break
        cursor = str(page["endCursor"])
    # The smart collection is populated by the exact handle tag. Re-assert it
    # alongside the anonymous marker so a delayed builder callback or partial
    # tag write cannot leave a finished product outside its own collection.
    _tag_products(core, product_ids, handle)


def _activate_store_products(core: Any, handle: str) -> int:
    """Make a finished anonymous build render through the normal storefront.

    The isolated builder creates drafts while work is in progress. Once the
    normal readiness flag is true, the existing preview/checkout guards are the
    safety boundary, so the products must be active for Liquid to render the
    real collection and product pages.
    """
    query = """
    query AnonymousStoreProducts($query: String!, $after: String) {
      products(first: 100, query: $query, after: $after) {
        nodes { id status tags images(first:1) { nodes { id } } }
        pageInfo { hasNextPage endCursor }
      }
    }
    """
    products: list[Dict[str, Any]] = []
    cursor = None
    while True:
        result = core._shopify_graphql(query, {"query": f"tag:{handle}", "after": cursor})
        connection = result.get("products") or {}
        products.extend(p for p in (connection.get("nodes") or []) if not is_incomplete(p))
        page = connection.get("pageInfo") or {}
        if not page.get("hasNextPage") or not page.get("endCursor"):
            break
        cursor = str(page["endCursor"])
    visible = [p for p in products if handle in (p.get("tags") or []) and
               "ss-preview-hidden" not in p["tags"] and p.get("status") in ("DRAFT","ACTIVE")
               and (p.get("featuredMedia") or {}).get("status") == "READY"]
    if len(visible) < 2:
        return len(visible)
    _tag_products(core, [str(product.get("id") or "") for product in products], handle)
    activated_or_visible = 0
    for product in products:
        gid = str(product.get("id") or "")
        legacy_id = gid.rsplit("/", 1)[-1]
        if not legacy_id.isdigit():
            raise RuntimeError("Invalid product identifier in anonymous store")
        has_photo = bool(((product.get("images") or {}).get("nodes") or []))
        hidden = "ss-preview-hidden" in (product.get("tags") or [])
        if not has_photo:
            # A module may have failed AFTER creating its draft but BEFORE
            # returning its product ID to the orchestrator. Never rely solely
            # on its final created_products list for safety.
            if not hidden:
                _tag_products(core, [gid], "ss-preview-hidden", "ss-incomplete-mockups")
            if str(product.get("status") or "").upper() == "ACTIVE":
                core._shopify_rest_put(
                    f"products/{legacy_id}.json",
                    {"product": {"id": int(legacy_id), "status": "draft", "published": False}},
                )
            continue
        if hidden:
            continue
        if str(product.get("status") or "").upper() != "ACTIVE":
            core._shopify_rest_put(
                f"products/{legacy_id}.json",
                {"product": {"id": int(legacy_id), "status": "active", "published": True}},
            )
        activated_or_visible += 1
    if activated_or_visible <= 0:
        raise RuntimeError("Anonymous preview has no completed photo-backed products to show")
    return activated_or_visible

def _run_build(
    core: Any,
    *,
    job_id: str,
    handle: str,
    name: str,
    store_type: str,
    color: str,
    session_id: str,
    contact_email: str = "",
    resume_token: str = "",
) -> None:
    core._run_shopify_provision_job(
        job_id,
        name,
        handle,
        "",
        store_type,
        color,
        session_id,
        None,
    )
    job = core._job_get(job_id) or {}
    if str(job.get("status") or "").lower() != "succeeded":
        outreach_tracking.update(core, handle, {
            "status": "failed",
            "build_error": str(job.get("error") or "Store provisioning failed")[:500],
            "failed_at": outreach_tracking.utc_iso(),
        })
        return

    try:
        outreach_appearance.apply(core, handle)
    except Exception as exc:
        print(f"[anonymous-demo] appearance update failed for {handle}: {exc}")

    # Provision success only acknowledges the downstream build. Product readiness
    # is signaled later by Printful Automation on the custom_shop metaobject.
    outreach_tracking.update(core, handle, {"build_stage": "products"})
    _refresh_readiness(core, handle)


def _first_gear(core, handle, state, fields):
    """Read-only photos for the authenticated creator. Never publish a draft."""
    now = datetime.now(timezone.utc)
    created = outreach_tracking.parse_iso(state.get("created_at"))
    expires = outreach_tracking.parse_iso(state.get("expires_at"))
    if (not created or now-created < timedelta(minutes=5) or not expires or expires <= now
            or state.get("handle") != handle or not re.fullmatch(r"[a-z0-9-]+-demo-[a-f0-9]{6}", handle)
            or state.get("status") not in {"anonymous_building","building"}
            or state.get("claim_status") != "unclaimed" or state.get("store_status") != STORE_STATUS
            or fields.get("owner_customer_id") != "unclaimed" or fields.get("status") != "building"
            or fields.get("collection_handle",handle) != handle or fields.get("join_code") not in (None,"","1")):
        return []
    result = core._shopify_graphql("""
      query DemoFirstGear($q:String!) {
        products(first:40,query:$q,sortKey:CREATED_AT) {
          nodes { id title tags status
            a:metafield(namespace:"custom",key:"pro_artwork_sources"){value}
            b:metafield(namespace:"custom",key:"personalization"){value}
            media(first:32) { pageInfo { hasNextPage } nodes { status alt ... on MediaImage { image { url } } } } }
        }
      }""", {"q": f"tag:{handle} AND tag:ss-anonymous-demo AND status:draft"})
    items = {}
    for product in (result.get("products") or {}).get("nodes") or []:
        tags = set(product.get("tags") or [])
        if (product.get("status") != "DRAFT" or not {handle,"ss-anonymous-demo"} <= tags
                or "ss-preview-hidden" in tags or is_incomplete(product)
                or any(t.startswith(("custom-build--","store:")) and t not in
                       {"custom-build--"+handle,"store:"+handle} for t in tags)
                or any(re.fullmatch(r"[a-z0-9-]+-demo-[a-f0-9]{6}",t) and t!=handle
                       and not t.endswith("--"+handle) for t in tags)):
            continue
        gallery = product.get("media") or {}
        if (gallery.get("pageInfo") or {}).get("hasNextPage") or any(
                shot.get("status") != "READY" or not (shot.get("image") or {}).get("url")
                for shot in gallery.get("nodes") or []):
            continue
        fronts, backs = {}, {}
        for media in (product.get("media") or {}).get("nodes") or []:
            url = str((media.get("image") or {}).get("url") or "")
            label = str(media.get("alt") or "").strip().lower()
            file = "_" + url.split("?")[0].rsplit("/",1)[-1].lower()
            if (not url.startswith("https://cdn.shopify.com/") or "_"+handle+"_" not in file
                    or "_lifestyle_" in file or "_model_" in file):
                continue
            side, _, color = label.partition(":")
            if "_chest_left_dtf_" in file:
                side,color="front",file.split("_chest_left_dtf_",1)[1].split("_")[0]
            elif not label:
                view = re.search(r"_(front|back)_+([a-z0-9-]+)_",file.split("_"+handle+"_",1)[1])
                if not view:
                    continue
                side,color = view.groups()
            if side in ("front view","front mockup","front"):
                fronts.setdefault(color.strip(),url)
            elif side in ("back view","back mockup","back"):
                backs.setdefault(color.strip(),url)
        paired = bool({"ss-sport-starter", "personalized-back"} & tags) or any(
            t.startswith("ss-demo-starter-") or t.endswith("_front_back") for t in tags)
        color = next((c for c in fronts if c in backs),None)
        if not fronts or (paired and color is None):
            continue
        if color is None:
            color = next(iter(fronts))
        gid = product.get("id")
        if gid and product.get("title"):
            item = {"title":product["title"], "front":fronts[color], "back":backs.get(color)}
            model = next((t[7:].upper() for t in tags if t.startswith("model--")), "")
            if model in {"BC3001Y","BC3501Y","G5000B","CC1467Y"}:
                item["age"]="Youth"
            elif model in {"BC3001","BC3501","BC3413","G3719","CC1717","UNDERARMOUR","NL6733","MC1790","M2580","M2480","AS5161","IND4000"}:
                item["age"]="Adult"
            # Return only display fields, never production URLs or the full recipe.
            if item["back"]:
                try:
                    art = json.loads((product.get("a") or {}).get("value") or "{}")["sources"]["back"]
                    if re.fullmatch(r"(soft-(mom|dad|freedom|dip|plate|diamond|white)|stitch-(base|soft)|ice-(rush|shadow|salute|camo|glory)|camo-diamond|stars-plate|liberty-dip)-v1|soft-freedom-v[2345678]",art.get("template","")):
                        item["design"]=art["template"]
                        if art["template"] in ("camo-diamond-v1","ice-camo-v1") and re.fullmatch("[0-9a-f]{12}",art.get("camo") or ""):
                            item["camo"]=art["camo"]
                        if re.fullmatch("[A-Za-z]{3,12}",art.get("lettering") or ""):
                            item["ink"]=art["lettering"]
                except (ValueError,KeyError,TypeError,AttributeError):
                    pass
                try:
                    info = json.loads((product.get("b") or {}).get("value") or "{}")
                    if info.get("enabled") and not item.get("design"):
                        item["design"]="name" if info.get("name_only") else "number"
                        for k in ("color_hex","outline_color_hex"):
                            if re.fullmatch("#[a-fA-F0-9]{6}",info.get(k) or ""):
                                item[k]=info[k]
                except (ValueError,TypeError,AttributeError):
                    pass
            if "ss-lead-3413" in tags:
                item["lead"]=1
            elif "ss-lead-hockey-hoodie" in tags:
                item["lead"]=1.5
            elif "G3719_front" in tags and "personalized-back" not in tags and not paired:
                item["lead"]=2
            items[gid] = item
    return sorted(items.values(),key=lambda row:row.get("lead",3)) if len(items)>=2 else []


def _refresh_readiness(core: Any, handle: str, *, first_gear=False) -> Dict[str, Any]:
    state = outreach_tracking.read(core, handle)
    if str(state.get("status") or "") not in {"anonymous_building", "building", "queued", "provisioned"}:
        return state
    shop = core._get_custom_shop(handle)
    fields = (shop or {}).get("fields") or {}
    if str(fields.get("is_fully_ready") or "").lower() != "true":
        if first_gear:
            try:
                photos = _first_gear(core,handle,state,fields)
                if photos:
                    return {**state, "_first_gear": photos}
            except Exception as exc:
                print("[demo] optional first gear unavailable",type(exc).__name__,flush=True)
        return state
    # Reuse the existing readiness contract: optional module failures don't
    # block a store that the normal builder has already marked usable.
    created = outreach_tracking.parse_iso(state.get("created_at"))
    if created and datetime.now(timezone.utc)-created < timedelta(minutes=5):
        return state
    if _activate_store_products(core, handle) < 2:
        return state
    ready = datetime.now(timezone.utc)
    expires = ready + timedelta(hours=48)
    return outreach_tracking.update(core, handle, {
        "status": "ready", "build_stage": "ready", "built_at": ready.isoformat(),
        "ready_at": ready.isoformat(), "expires_at": expires.isoformat(),
        "delete_due_at": overnight_deadline(expires).isoformat(), "store_status": STORE_STATUS,
    })


def _public_status(handle: str, state: Dict[str, Any]) -> Dict[str, Any]:
    status = str(state.get("status") or "building").lower()
    phase = {
        "queued": "queued",
        "building": "building",
        "anonymous_building": "building",
        "ready": "ready",
        "failed": "failed",
        "deleted": "expired",
        "expired": "expired",
        "claimed": "claimed",
    }.get(status, "building")
    if str(state.get("claim_status") or "unclaimed").lower() == "claimed":
        phase = "claimed"
    elif phase == "ready":
        expiry = outreach_tracking.parse_iso(state.get("expires_at"))
        if expiry and expiry <= datetime.now(timezone.utc):
            phase = "expired"
    result: Dict[str, Any] = {
        "ok": True,
        "phase": phase,
        "storefront_name": state.get("storefront_name") or "Your team store",
        "storefront_handle": handle,
        "created_at": state.get("created_at"),
        "build_stage": state.get("build_stage") or "store",
        "delete_due_at": state.get("delete_due_at"),
        "ready_at": state.get("ready_at"),
        "expires_at": state.get("expires_at"),
        "error": state.get("build_error") if phase == "failed" else None,
    }
    logo_session_id = str(state.get("logo_session_id") or "").strip()
    if logo_session_id:
        result["logo_url"] = f"/preview/{quote(logo_session_id, safe='')}?version=original"
    if phase in {"ready", "claimed"}:
        result.update(_store_urls(handle, claimed=phase == "claimed"))
    return result


def install_anonymous_demo_routes(app: Any, core: Any) -> bool:
    with _INSTALL_LOCK:
        if getattr(app, _INSTALL_ATTRIBUTE, False):
            return False
        setattr(app, _INSTALL_ATTRIBUTE, True)

    @app.post("/api/demo/storefront-request")
    async def start_anonymous_demo(
        request: Request,
        storefront_name: str = Form(...),
        type_of_store: str = Form("team"),
        primary_color: str = Form("No preference"),
        email: str = Form(""),
        website: str = Form(""),
        storefront_logo_file: UploadFile = File(...),
        reviewed_session: str = Form(""),
    ):
        if not enabled():
            return JSONResponse({"error": "Try-before-signup is not available"}, status_code=404)
        from anonymous_preview_api import builder_ready
        if not builder_ready():
            return JSONResponse({"error": "The preview builder is temporarily unavailable. Please try again shortly."}, status_code=503)
        if not _secret():
            return JSONResponse({"error": "Try-before-signup is not configured"}, status_code=503)
        if not _origin_allowed(request):
            return JSONResponse({"error": "This request must start on Stella & Sage"}, status_code=403)
        if website.strip():
            # Honeypot: answer generically so automated form fillers learn
            # nothing about why the request was discarded.
            return JSONResponse({"error": "Unable to start demo"}, status_code=400)
        name = storefront_name.strip()
        store_type = type_of_store.strip() or "team"
        color = primary_color.strip() or "No preference"
        contact_email = email.strip().lower()
        if not name or len(name) > 120:
            return JSONResponse({"error": "Store name is required and must be under 120 characters"}, status_code=400)
        if len(store_type) > 80 or len(color) > 80:
            return JSONResponse({"error": "Store type or color is too long"}, status_code=400)
        if contact_email and (len(contact_email) > 254 or not _EMAIL.fullmatch(contact_email)):
            return JSONResponse({"error": "Email address is invalid"}, status_code=400)
        if not _rate_allowed(request):
            return JSONResponse({"error": "Please wait before starting another demo"}, status_code=429)
        try:
            if _at_capacity(core):
                return JSONResponse(
                    {"error": "All demo build slots are busy. Please try again later."},
                    status_code=503,
                )
        except Exception:
            return JSONResponse({"error": "Unable to check demo availability"}, status_code=503)

        try:
            handle = _unique_handle(core, name)
            session_id = await _save_logo_session(core, storefront_logo_file, handle, reviewed_session)
            token = _make_token(handle)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"error": "Unable to prepare demo", "detail": str(exc)[:200]}, status_code=502)

        job_id = str(uuid.uuid4())
        created_at = outreach_tracking.utc_iso()
        state = {
            "handle": handle,
            "job_id": job_id,
            "storefront_name": name,
            "contact_email": contact_email or None,
            "source": SOURCE,
            "created_at": created_at,
            "built_at": None,
            "ready_at": None,
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=48)).isoformat(),
            "delete_due_at": overnight_deadline(datetime.now(timezone.utc) + timedelta(hours=48)).isoformat(),
            "build_stage": "store",
            "status": "anonymous_building",
            "store_status": STORE_STATUS,
            "claim_status": "unclaimed",
            "resume_token_hash": _token_hash(token),
            "logo_session_id": session_id,
            "prospect_demo": {
                "enabled": True,
                "product_limit": 0,
                "product_status": "available",
                "event_counts": {"anonymous_demo_started": 1},
                "events": [{"event": "anonymous_demo_started", "at": created_at}],
            },
        }
        try:
            outreach_tracking.upsert(core, handle, state)
        except Exception as exc:
            return JSONResponse({"error": "Unable to save demo", "detail": str(exc)[:200]}, status_code=502)

        core._job_set(
            job_id,
            status="queued",
            source=SOURCE,
            storefront_name=name,
            storefront_handle=handle,
            claimable=True,
            primary_color=color,
            main_session_id=session_id,
            created_at=time.time(),
        )
        threading.Thread(
            target=_run_build,
            kwargs={
                "core": core,
                "job_id": job_id,
                "handle": handle,
                "name": name,
                "store_type": store_type,
                "color": color,
                "session_id": session_id,
                "contact_email": contact_email,
                "resume_token": token,
            },
            name=f"anonymous-demo-{handle}",
            daemon=True,
        ).start()
        return {
            "status": "queued",
            "phase": "building",
            "job_id": job_id,
            "storefront_handle": handle,
            "resume_token": token,
            "resume_fragment": f"#resume={token}",
        }

    @app.get("/api/demo/status")
    def anonymous_demo_status(request: Request):
        token = _bearer(request)
        try:
            payload = _verify_token(token)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=401)
        handle = str(payload["h"])
        state = outreach_tracking.read(core, handle)
        if not state or not outreach_tracking.is_anonymous_demo_source(state.get("source")):
            return JSONResponse({"error": "Demo not found"}, status_code=404)
        if not hmac.compare_digest(str(state.get("resume_token_hash") or ""), _token_hash(token)):
            return JSONResponse({"error": "invalid return link"}, status_code=401)
        if str(state.get("status") or "") in {"anonymous_building", "building", "queued", "provisioned"}:
            try:
                state = _refresh_readiness(core, handle, first_gear=request.query_params.get("gear")=="1")
            except Exception:
                return JSONResponse({"error": "Unable to verify product readiness. Please retry."}, status_code=503)
        elif str(state.get("status") or "") == "ready":
            try:
                if _activate_store_products(core, handle) < 2 and _public_status(handle,state)["phase"] == "ready":
                    state = {**state, "status":"building"}
            except Exception:
                return JSONResponse({"error": "Unable to prepare store products. Please retry."}, status_code=503)
        payload = _public_status(handle, state)
        payload["created_at"] = state.get("created_at")
        if payload["phase"]=="building" and state.get("_first_gear"):
            payload["first_gear"] = state["_first_gear"]
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    return True
