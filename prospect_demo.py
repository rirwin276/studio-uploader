"""Server-owned state and APIs for unclaimed prospect-store demos.

The browser never talks to these routes directly.  Printful_Automation's
signed Shopify App Proxy relay calls them with ``X-Admin-Secret`` after it has
verified the proxy signature.  Keeping the product allowance in this
service makes the limit durable and independent of browser state.
"""

from __future__ import annotations

import re
import threading
import uuid
from typing import Any, Dict

from fastapi import Request
from fastapi.responses import JSONResponse

import outreach_tracking
from product_visibility import initial_build_pending


_SAFE_HANDLE = re.compile(r"^[a-z0-9][a-z0-9-]{0,127}$")
_SAFE_MODEL = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_INSTALL_LOCK = threading.Lock()
_INSTALLED_APP_IDS: set[int] = set()
_STORE_LOCKS: Dict[str, threading.Lock] = {}
_STORE_LOCKS_GUARD = threading.Lock()
_MAX_EVENTS = 100

ALLOWED_EVENTS = {
    "anonymous_demo_started",
    "prospect_store_opened",
    "admin_demo_opened",
    "store_customizer_opened",
    "store_appearance_changed",
    "add_product_opened",
    "product_selected",
    "artwork_step_reached",
    "product_preview_completed",
    "demo_product_publish_clicked",
    "authentication_started",
    "store_successfully_claimed",
    "demo_product_successfully_created",
    "demo_product_build_failed",
}


def _store_lock(handle: str) -> threading.Lock:
    with _STORE_LOCKS_GUARD:
        lock = _STORE_LOCKS.get(handle)
        if lock is None:
            lock = threading.Lock()
            _STORE_LOCKS[handle] = lock
        return lock


def default_demo_state() -> Dict[str, Any]:
    return {
        "enabled": True,
        "product_limit": 1,
        "product_status": "available",
        "reservation_id": None,
        "product_model": None,
        "product_job_id": None,
        "product_id": None,
        "product_handle": None,
        "reserved_at": None,
        "completed_at": None,
        "event_counts": {},
        "events": [],
    }


def _normalize_handle(raw: Any) -> str:
    handle = str(raw or "").strip().lower()
    return handle if _SAFE_HANDLE.fullmatch(handle) else ""


def _is_unclaimed_prospect(state: Dict[str, Any]) -> bool:
    """Cheap ledger check. Says "maybe" — see _confirm_unclaimed for the answer."""
    return outreach_tracking.is_unclaimed_demo_state(state)


def _shopify_owner(core: Any, handle: str) -> str:
    """The store's real owner id from Shopify, or "" when still unclaimed."""
    reader = getattr(core, "_fr_get_owner_from_custom_shop", None)
    if not callable(reader):
        return ""
    try:
        return str(reader(handle) or "").strip()
    except Exception as exc:
        print(f"[prospect-demo] owner lookup failed for {handle}: {exc}")
        return ""


def _confirm_unclaimed(core: Any, handle: str, state: Dict[str, Any]) -> bool:
    """Whether this store may still be demoed, with Shopify as the authority.

    claim_status is bookkeeping, and deliberately unreliable: the join route
    grants the claim atomically in Shopify and only then calls mark_claimed,
    inside a try/except that swallows failures so demo bookkeeping can never
    fail a claim that already succeeded. That is the right trade for the claim
    and the wrong one to authorize against — a dropped mark_claimed leaves a
    genuinely claimed store reading "unclaimed" here forever, and the demo is
    what a member invited by the new admin would then be handed.

    So the ledger is only allowed to deny. Granting is checked against the
    custom_shop owner field, which the claim writes before it reports success,
    and a store found already claimed heals its own ledger on the way out.
    """
    if not _is_unclaimed_prospect(state):
        return False
    if outreach_tracking.is_anonymous_demo_source(state.get("source")):
        expiry = outreach_tracking.parse_iso(state.get('expires_at'))
        if expiry and expiry <= outreach_tracking.parse_iso(outreach_tracking.utc_iso()):
            return False
        # Anonymous previews have no signed-in owner to fall back on. Refuse
        # design access if the authoritative Shopify check is unavailable.
        try:
            shop = core._get_custom_shop(handle)
            if not shop:
                return False
            fields = shop.get("fields") or {}
            if initial_build_pending(fields, state):
                return False
            owner = core._normalize_store_owner(fields.get("owner_customer_id") or "")
            collection = fields.get("collection_gid")
            marker = core._get_collection_claim_owner(collection) if collection else ""
            return not owner and not marker
        except Exception:
            return False
    if not _shopify_owner(core, handle):
        return True

    try:
        state["claim_status"] = "claimed"
        state["store_status"] = "claimed"
        state.setdefault("claimed_at", outreach_tracking.utc_iso())
        outreach_tracking.upsert(core, handle, state)
    except Exception as exc:
        print(f"[prospect-demo] could not heal claim status for {handle}: {exc}")
    return False


def _demo(state: Dict[str, Any]) -> Dict[str, Any]:
    current = state.get("prospect_demo")
    merged = default_demo_state()
    if isinstance(current, dict):
        merged.update(current)
    if not isinstance(merged.get("event_counts"), dict):
        merged["event_counts"] = {}
    if not isinstance(merged.get("events"), list):
        merged["events"] = []
    return merged


def _product_limit(state: Dict[str, Any], demo: Dict[str, Any]) -> int:
    if outreach_tracking.is_anonymous_demo_source(state.get("source")):
        return 10
    try:
        return max(1, int(demo.get("product_limit") or 1))
    except (TypeError, ValueError):
        return 1


def _products_created(demo: Dict[str, Any]) -> int:
    counts = demo.get("event_counts") or {}
    try:
        return max(0, int(counts.get("demo_product_successfully_created") or 0))
    except (TypeError, ValueError):
        return 0


_QUICK_ITEMS = {"aop_hoodie", "aop_beanie"}


def _quick_ready(core, handle, state):
    """Verify the original live unclaimed preview, including on delayed callbacks."""
    from datetime import datetime, timezone
    expiry = outreach_tracking.parse_iso(state.get("expires_at"))
    if (not expiry or expiry <= datetime.now(timezone.utc)
            or state.get("handle") != handle or state.get("status") != "ready"
            or not outreach_tracking.is_anonymous_demo_source(state.get("source"))
            or not outreach_tracking.is_unclaimed_demo_state(state)
            or not _demo(state).get("enabled", True)):
        return False
    try:
        fields = (core._get_custom_shop(handle) or {}).get("fields") or {}
        return (fields.get("owner_customer_id") == "unclaimed"
                and fields.get("collection_handle") == handle
                and fields.get("status") == "active"
                and fields.get("is_fully_ready") == "true"
                and bool(fields.get("collection_gid"))
                and not core._get_collection_claim_owner(fields["collection_gid"]))
    except Exception:
        return False


def _quick_deadline(handle, token, state, request):
    """Only the issuer holds its signing key. Match the *entire* issued token first."""
    from anonymous_demo import _token_hash, _b64decode
    import json
    import hmac
    import time
    expiry = outreach_tracking.parse_iso(state.get("expires_at"))
    if not expiry or expiry.timestamp() <= time.time():
        return 0
    deadline = int(expiry.timestamp())
    if not token:
        # This header is generated by the existing authenticated super-admin
        # relay, never read directly from the storefront's browser request.
        return deadline if is_staff_request(request) else 0
    issued = state.get("resume_token_hash")
    if (not isinstance(issued, str) or not re.fullmatch("[a-f0-9]{64}", issued)
            or not re.fullmatch(r"[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]{43}", token)
            or not hmac.compare_digest(issued, _token_hash(token))):
        return 0
    try:
        payload = json.loads(_b64decode(token.split(".", 1)[0]).decode("utf-8"))
        if (not isinstance(payload, dict) or payload.get("v") != 1
                or payload.get("h") != handle or type(payload.get("exp")) is not int):
            return 0
        return min(deadline, payload["exp"]) if payload["exp"] > time.time() else 0
    except (TypeError, ValueError):
        return 0


def _reconcile_completed_anonymous_product(core: Any, handle: str, state: Dict[str, Any]) -> Dict[str, Any]:
    """Finish a product whose builder callback reached Shopify but not us.

    The completion route stores the returned product id before applying the
    anonymous-preview tag. If that final Shopify operation has a transient
    failure, a later state poll can safely retry it and clear the stale
    ``building`` badge without asking the visitor to build the product again.
    """
    if not outreach_tracking.is_anonymous_demo_source(state.get("source")):
        return state
    demo = _demo(state)
    product_id = str(demo.get("product_id") or "").strip()
    if demo.get("product_status") != "building" or not product_id:
        return state
    if demo.get("product_model") in _QUICK_ITEMS and not _quick_ready(core, handle, state):
        return state
    try:
        from anonymous_demo import tag_product_if_anonymous

        tag_product_if_anonymous(core, state, product_id)
    except Exception as exc:
        print(
            f"[prospect-demo] product reconciliation pending for {handle} "
            f"({product_id[:80]}): {type(exc).__name__}: {exc}"
        )
        return state
    demo["product_status"] = "completed"
    demo.setdefault("completed_at", outreach_tracking.utc_iso())
    state["prospect_demo"] = demo
    outreach_tracking.upsert(core, handle, state)
    print(f"[prospect-demo] reconciled completed product for {handle} ({product_id[:80]})")
    return state


def _public_state(
    handle: str,
    state: Dict[str, Any],
    *,
    unclaimed: bool | None = None,
) -> Dict[str, Any]:
    """Pass ``unclaimed`` from _confirm_unclaimed wherever the answer must be
    authoritative. Without it this falls back to the ledger, which can only be
    stale in the permissive direction."""
    demo = _demo(state)
    product_limit = _product_limit(state, demo)
    products_created = _products_created(demo)
    stored_status = demo.get("product_status") or "available"
    can_build_another = products_created < product_limit
    if unclaimed is None:
        unclaimed = _is_unclaimed_prospect(state)
    return {
        "ok": True,
        "handle": handle,
        "demo_source": str(state.get("source") or ""),
        "store_status": state.get("store_status") or "",
        "claim_status": state.get("claim_status") or "unclaimed",
        "enabled": unclaimed and bool(demo.get("enabled", True)),
        "product_limit": product_limit,
        "products_created": products_created,
        "products_remaining": max(0, product_limit - products_created),
        "expires_at": state.get("expires_at") if outreach_tracking.is_anonymous_demo_source(state.get("source")) else None,
        "last_product_status": stored_status,
        "product_status": (
            "available" if outreach_tracking.is_anonymous_demo_source(state.get("source"))
            and stored_status == "completed" and can_build_another else stored_status
        ),
        "product_model": demo.get("product_model"),
        "product_id": demo.get("product_id"),
        "product_handle": demo.get("product_handle"),
        "completed_at": demo.get("completed_at"),
        "event_counts": dict(demo.get("event_counts") or {}),
    }


# Set by the relay once it has verified the visitor is a super-admin. These
# routes are already behind the admin secret, so nothing but the relay can
# supply it.
STAFF_HEADER = "X-SS-Staff"


def is_staff_request(request: Any) -> bool:
    try:
        return str(request.headers.get(STAFF_HEADER, "")).strip() == "1"
    except Exception:
        return False


def _append_event(
    state: Dict[str, Any],
    event: str,
    *,
    session_id: str = "",
    details: Dict[str, Any] | None = None,
    staff: bool = False,
) -> Dict[str, Any]:
    """Record one thing that happened, and whether it counts.

    Staff events are kept but never counted. Checking your own work is not
    traction, and it must not read as it: the funnel would report interest
    nobody had, and retention would keep a store alive because its owner was
    the one poking at it.
    """
    demo = _demo(state)
    now = outreach_tracking.utc_iso()
    counts = dict(demo.get("event_counts") or {})
    if not staff:
        counts[event] = int(counts.get(event) or 0) + 1
    row: Dict[str, Any] = {"event": event, "at": now}
    if staff:
        row["staff"] = True
    if session_id:
        row["session_id"] = session_id[:80]
    if details:
        row["details"] = {
            str(key)[:50]: str(value)[:200]
            for key, value in details.items()
            if value is not None
        }
    events = list(demo.get("events") or [])
    events.append(row)
    demo["event_counts"] = counts
    demo["events"] = events[-_MAX_EVENTS:]
    if not staff:
        # Retention reads these. A staff visit refreshing one would keep a
        # store alive on the strength of its owner looking at it.
        demo[f"last_{event}_at"] = now
    state["prospect_demo"] = demo
    return row


def record_event(
    core: Any,
    handle: str,
    event: str,
    *,
    session_id: str = "",
    details: Dict[str, Any] | None = None,
    require_unclaimed: bool = True,
    staff: bool = False,
) -> Dict[str, Any]:
    normalized = _normalize_handle(handle)
    if not normalized:
        raise ValueError("invalid store handle")
    if event not in ALLOWED_EVENTS:
        raise ValueError("unsupported prospect demo event")
    with _store_lock(normalized):
        state = outreach_tracking.read(core, normalized)
        if not state:
            raise LookupError("Outreach tracking not found")
        if require_unclaimed and not _confirm_unclaimed(core, normalized, state):
            raise PermissionError("Store is not an unclaimed prospect")
        row = _append_event(
            state,
            event,
            session_id=str(session_id or ""),
            details=details,
            staff=staff,
        )
        outreach_tracking.upsert(core, normalized, state)
        return row


def mark_claimed(core: Any, handle: str, customer_id: str) -> None:
    """Best-effort transition called after the atomic store claim succeeds."""
    normalized = _normalize_handle(handle)
    if not normalized:
        return
    with _store_lock(normalized):
        state = outreach_tracking.read(core, normalized)
        if not state or not outreach_tracking.is_demo_source(state.get("source")):
            return
        if str(state.get("claim_status") or "").strip().lower() == "claimed":
            return
        state["claim_status"] = "claimed"
        state["store_status"] = "claimed"
        state["claimed_at"] = outreach_tracking.utc_iso()
        state["claimed_customer_id"] = str(customer_id or "")[:80]
        # Anonymous demos expire strictly 48 hours after they become ready.
        # Claiming turns the exact same store into a permanent one, so clear the
        # deadline in the same best-effort transition that records the claim.
        if outreach_tracking.is_anonymous_demo_source(state.get("source")):
            state["expires_at"] = None
            state["delete_due_at"] = None
        _append_event(
            state,
            "store_successfully_claimed",
            details={"customer_id": str(customer_id or "")[:80]},
        )
        outreach_tracking.upsert(core, normalized, state)


def install_prospect_demo_routes(app: Any, core: Any) -> bool:
    app_id = id(app)
    with _INSTALL_LOCK:
        if app_id in _INSTALLED_APP_IDS:
            return False
        _INSTALLED_APP_IDS.add(app_id)

    def denied(request: Request):
        return core._require_admin_secret(request)

    @app.post("/api/outreach/store/{handle}/quick-verify")
    def quick_verify(handle: str, request: Request, body: dict):
        """Only the original return link or the authenticated operator relay can enter."""
        rejection = denied(request)
        if rejection is not None:
            return rejection
        private = {"Cache-Control": "private, no-store"}
        refuse = JSONResponse({"verified": False}, status_code=403, headers=private)
        token = body.get("resume_token")
        if (not re.fullmatch("[a-z0-9-]+-demo-[0-9a-f]{6}", handle) or handle != _normalize_handle(handle)
                or request.query_params
                or set(body) != {"resume_token"} or not isinstance(token, str) or len(token) > 4096):
            return refuse
        state = outreach_tracking.read(core, handle)
        deadline = _quick_deadline(handle, token, state, request)
        if not deadline or not _quick_ready(core, handle, state):
            return refuse
        summary = _public_state(handle, state, unclaimed=True)
        if (not summary["enabled"] or summary["products_remaining"] < 1
                or summary["product_status"] not in ("available", "failed")):
            return refuse
        return JSONResponse({"verified": True, "handle": handle, "valid_until": deadline,
                             "product_status": summary["product_status"],
                             "products_remaining": summary["products_remaining"]}, headers=private)

    @app.get("/api/outreach/store/{handle}/demo-state")
    def demo_state(handle: str, request: Request):
        rejection = denied(request)
        if rejection is not None:
            return rejection
        normalized = _normalize_handle(handle)
        if not normalized:
            return JSONResponse({"error": "invalid store handle"}, status_code=400)
        state = outreach_tracking.read(core, normalized)
        if not state:
            return JSONResponse({"error": "Outreach tracking not found"}, status_code=404)
        state = _reconcile_completed_anonymous_product(core, normalized, state)
        # This response is what unhides Try the admin and what mints the demo
        # token, so the claim check here has to be the authoritative one.
        return _public_state(
            normalized,
            state,
            unclaimed=_confirm_unclaimed(core, normalized, state),
        )

    @app.post("/api/outreach/store/{handle}/demo-event")
    async def demo_event(handle: str, request: Request):
        rejection = denied(request)
        if rejection is not None:
            return rejection
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Request body must be JSON"}, status_code=400)
        try:
            row = record_event(
                core,
                handle,
                str((body or {}).get("event") or ""),
                session_id=str((body or {}).get("session_id") or ""),
                details=(body or {}).get("details") if isinstance((body or {}).get("details"), dict) else None,
                staff=is_staff_request(request),
            )
            return {"ok": True, "event": row}
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)

    @app.post("/api/outreach/store/{handle}/demo-product/reserve")
    async def reserve_demo_product(handle: str, request: Request):
        rejection = denied(request)
        if rejection is not None:
            return rejection
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Request body must be JSON"}, status_code=400)
        normalized = _normalize_handle(handle)
        model = str((body or {}).get("model") or "").strip().lower()
        request_id = str((body or {}).get("request_id") or "").strip()[:120]
        job_id = str((body or {}).get("job_id") or "").strip()[:120]
        if not normalized or not _SAFE_MODEL.fullmatch(model) or not request_id or not job_id:
            return JSONResponse({"error": "handle, model, request_id, and job_id are required"}, status_code=400)

        staff = is_staff_request(request)

        with _store_lock(normalized):
            state = outreach_tracking.read(core, normalized)
            if not state:
                return JSONResponse({"error": "Outreach tracking not found"}, status_code=404)
            if model in _QUICK_ITEMS and not _quick_ready(core, normalized, state):
                return JSONResponse({"error": "Reopen the store to continue."}, status_code=409)
            if not _confirm_unclaimed(core, normalized, state):
                return JSONResponse({"error": "Store is not an unclaimed prospect"}, status_code=409)
            demo = _demo(state)
            status = str(demo.get("product_status") or "available")
            product_limit = _product_limit(state, demo)
            products_created = _products_created(demo)
            # Staff testing must not spend either of the prospect's free
            # products. Finding the preview used by someone they never met is
            # a worse first impression than the demo is a good one.
            if staff and status in {"reserved", "building", "completed"}:
                status = "available"
            if not staff and products_created >= product_limit:
                return JSONResponse(
                    {
                        "error": f"You’ve created all {product_limit} preview products. Claim your free store to build more.",
                        "product_status": "completed",
                        "product_limit": product_limit,
                        "products_created": products_created,
                    },
                    status_code=409,
                )
            if (status == "completed" and outreach_tracking.is_anonymous_demo_source(state.get("source"))
                    and demo.get("request_id") != request_id):
                status = "available"
            if status in {"reserved", "building", "completed"}:
                if status != "completed" and demo.get("request_id") == request_id:
                    return {
                        "ok": True,
                        "status": status,
                        "reservation_id": demo.get("reservation_id"),
                        "idempotent": True,
                    }
                return JSONResponse(
                    {
                        "error": "Want to build more? Claim your free store to unlock unlimited product creation.",
                        "product_status": status,
                    },
                    status_code=409,
                )

            reservation_id = str(uuid.uuid4())
            now = outreach_tracking.utc_iso()
            demo.update({
                "product_status": "reserved",
                "reservation_id": reservation_id,
                "request_id": request_id,
                "product_model": model,
                "product_job_id": job_id,
                "reserved_at": now,
                "product_id": None,
                "product_handle": None,
                "completed_at": None,
            })
            if not staff:
                state["prospect_demo"] = demo
            _append_event(
                state,
                "demo_product_publish_clicked",
                session_id=request_id,
                details={"model": model, "job_id": job_id},
                staff=staff,
            )
            outreach_tracking.upsert(core, normalized, state)
            return {"ok": True, "status": "reserved", "reservation_id": reservation_id}

    @app.post("/api/outreach/store/{handle}/demo-product/complete")
    async def complete_demo_product(handle: str, request: Request):
        rejection = denied(request)
        if rejection is not None:
            return rejection
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Request body must be JSON"}, status_code=400)
        normalized = _normalize_handle(handle)
        reservation_id = str((body or {}).get("reservation_id") or "").strip()
        product_id = str((body or {}).get("product_id") or "").strip()[:160]
        product_handle = str((body or {}).get("product_handle") or "").strip()[:160]
        if not normalized or not reservation_id or not product_id:
            return JSONResponse({"error": "reservation_id and product_id are required"}, status_code=400)
        with _store_lock(normalized):
            state = outreach_tracking.read(core, normalized)
            if not state:
                return JSONResponse({"error": "Outreach tracking not found"}, status_code=404)
            demo = _demo(state)
            if demo.get("product_status") == "completed" and demo.get("reservation_id") == reservation_id:
                return {"ok": True, "status": "completed", "idempotent": True}
            if demo.get("reservation_id") != reservation_id or demo.get("product_status") not in {"reserved", "building"}:
                return JSONResponse({"error": "Demo product reservation is not active"}, status_code=409)
            if demo.get("product_model") in _QUICK_ITEMS and not _quick_ready(core, normalized, state):
                return JSONResponse({"error": "Reopen the store to continue."}, status_code=409)
            now = outreach_tracking.utc_iso()
            demo.update({
                "product_status": "completed",
                "product_id": product_id,
                "product_handle": product_handle or None,
                "completed_at": now,
            })
            state["prospect_demo"] = demo
            _append_event(
                state,
                "demo_product_successfully_created",
                details={"product_id": product_id, "product_handle": product_handle},
            )
            # Products created before an anonymous visitor owns the store must
            # be viewable but not purchasable. The theme enforces this marker
            # while custom_shop still says unclaimed.
            try:
                from anonymous_demo import tag_product_if_anonymous

                tag_product_if_anonymous(core, state, product_id)
            except Exception as exc:
                if outreach_tracking.is_anonymous_demo_source(state.get("source")):
                    print(
                        f"[prospect-demo] product protection pending for {normalized} "
                        f"({product_id[:80]}): {type(exc).__name__}: {exc}"
                    )
                    demo["product_status"] = "building"
                    state["prospect_demo"] = demo
                    outreach_tracking.upsert(core, normalized, state)
                    return JSONResponse(
                        {"error": "Product built, but checkout protection could not be applied"},
                        status_code=502,
                    )
            outreach_tracking.upsert(core, normalized, state)
            return {"ok": True, "status": "completed", "product_id": product_id, "product_handle": product_handle}

    @app.post("/api/outreach/store/{handle}/demo-product/fail")
    async def fail_demo_product(handle: str, request: Request):
        rejection = denied(request)
        if rejection is not None:
            return rejection
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Request body must be JSON"}, status_code=400)
        normalized = _normalize_handle(handle)
        reservation_id = str((body or {}).get("reservation_id") or "").strip()
        if not normalized or not reservation_id:
            return JSONResponse({"error": "reservation_id is required"}, status_code=400)
        with _store_lock(normalized):
            state = outreach_tracking.read(core, normalized)
            if not state:
                return JSONResponse({"error": "Outreach tracking not found"}, status_code=404)
            demo = _demo(state)
            if demo.get("reservation_id") != reservation_id:
                return JSONResponse({"error": "Demo product reservation is not active"}, status_code=409)
            if demo.get("product_status") == "completed":
                return JSONResponse({"error": "Completed demo products cannot be released"}, status_code=409)
            _append_event(
                state,
                "demo_product_build_failed",
                details={"error": str((body or {}).get("error") or "Build failed")[:200]},
            )
            demo = _demo(state)
            demo.update({
                "product_status": "available",
                "reservation_id": None,
                "request_id": None,
                "product_job_id": None,
                "reserved_at": None,
            })
            state["prospect_demo"] = demo
            outreach_tracking.upsert(core, normalized, state)
            return {"ok": True, "status": "available"}

    return True
