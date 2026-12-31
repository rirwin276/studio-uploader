"""Small directory responses; expensive Shopify scans refresh off-request."""
from __future__ import annotations

import copy
import json
import os
from datetime import datetime, timedelta, timezone
import threading
import time

from fastapi import Request
from fastapi.responses import JSONResponse

import command_center as cc

_lock = threading.Lock()
_directory_lock = threading.Lock()
_directory = None
_running = False
_last_attempt = 0.0
_last_error = False


def _snapshot():
    with cc._CACHE_LOCK:
        return copy.deepcopy(cc._SUMMARY_CACHE[1]) if cc._SUMMARY_CACHE else None


def _refresh(core, force=False):
    global _running, _last_attempt, _last_error
    with _lock:
        if _running or time.monotonic() - _last_attempt < 30:
            return
        if not force and cc._cache_get() is not None:
            return
        _running = True
        _last_attempt = time.monotonic()

    def build():
        global _running, _last_error
        try:
            with cc._SUMMARY_BUILD_LOCK:
                cc._cache_set(cc._build_summary(core))
            _last_error = False
        except Exception:
            _last_error = True
            core.log.exception("Command Center background refresh failed")
        finally:
            with _lock:
                _running = False
    threading.Thread(target=build, daemon=True, name="command-center-refresh").start()


# Public display fields only. Never expose raw tracking states or return links.
_ACTIONS = set("""prospect_store_opened admin_demo_opened store_customizer_opened
store_appearance_changed add_product_opened product_selected artwork_step_reached
product_preview_completed demo_product_publish_clicked authentication_started
store_successfully_claimed demo_product_successfully_created demo_product_build_failed""".split())


def _signals(core, handles):
    result = {}
    for start in range(0, len(handles), 24):
        group = handles[start:start+24]
        definitions = ", ".join(f"$s{i}: String!" for i in range(len(group)))
        parts = [f's{i}:metaobjectByHandle(handle:{{type:"outreach_tracking",handle:$s{i}}})'
                 '{ handle field(key:"data"){value} }' for i in range(len(group))]
        data = core._shopify_graphql("query RecentStoreEvents("+definitions+") {"+" ".join(parts)+"}",
                                     {f"s{i}":h for i,h in enumerate(group)})
        for i, handle in enumerate(group):
            record = data.get(f"s{i}")
            if not record or record.get("handle") != handle:
                continue
            try:
                state = json.loads((record.get("field") or {}).get("value") or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(state, dict) and state.get("handle",handle)==handle:
                result[handle] = state
    return result


def _row(node, state, now):
    f = cc._field_map(node)
    handle = cc._normalized_handle(node.get("handle") or "")
    owner = str(f.get("owner_customer_id") or "").strip().lower()
    claimed = owner not in ("","unclaimed","0","none")
    source = state.get("source")
    demo = source == "anonymous_demo"
    kind = ("Claimed demo" if claimed else "Demo") if demo else (
        "Claimed" if claimed else "Unclaimed" if owner=="unclaimed" else "Unknown")
    status = str(f.get("status") or "unknown").strip().lower()
    created = cc._parse_datetime(node.get("createdAt") or f.get("created_at"))
    ready = cc._parse_datetime(state.get("ready_at"))
    expires = cc._parse_datetime(state.get("expires_at"))
    verified = (status=="active" and str(f.get("is_fully_ready")).lower()=="true"
                and bool(f.get("collection_handle")) and kind!="Unknown"
                and (claimed or state.get("status") not in ("deleted","expired","failed","declined"))
                and (claimed or not expires or expires>now))
    if demo and not claimed and not ready:
        verified = False
    # A wakeup, claim or later product never resets the initial creation window.
    stamp = ready or created
    recent = bool(verified and created and stamp and now-timedelta(days=7)<=created<=stamp<=now)
    signals = state.get("prospect_demo") or {}
    if not isinstance(signals,dict):
        signals = {}
    events = {}
    for e in signals.get("events") or []:
        if not isinstance(e,dict) or e.get("event") not in _ACTIONS:
            continue
        at = cc._parse_datetime(e.get("at"))
        if at and created and created-timedelta(minutes=2)<=at<=now:
            events[e["event"]] = max(at, events.get(e["event"],at))
    counts = signals.get("event_counts") or {}
    made = str(counts.get("demo_product_successfully_created") or 0) if isinstance(counts,dict) else "0"
    logo = (((node.get("logo") or {}).get("reference") or {}).get("image") or {}).get("url") or ""
    return dict(handle=handle, name=f.get("name") or node.get("displayName") or handle,
                collection_handle=f.get("collection_handle") or handle, status=status,
                created_at=created.isoformat() if created else None,
                logo=logo if logo.startswith("https://cdn.shopify.com/") else "",
                ownership=kind, program=f.get("type_of_store") or "",
                build_at=stamp.isoformat() if recent else None,
                ready_time=bool(ready), is_ready=verified,
                expires_at=expires.isoformat() if expires and not claimed else None,
                demo_products=int(made) if made.isdigit() and len(made)<5 else 0,
                actions=[dict(event=k,at=t.isoformat()) for k,t in
                         sorted(events.items(),key=lambda x:x[1],reverse=True)])


def _stores(core, force=False):
    global _directory
    with _directory_lock:
        if not force and _directory and time.monotonic()-_directory[0]<30:
            return copy.deepcopy(_directory[1])
        query = """query CommandDirectory($type:String!, $after:String) {
          metaobjects(type:$type,first:50,after:$after){
            nodes{handle displayName createdAt fields{key value}
              logo:field(key:"logo"){reference{...on MediaImage{image{url(transform:{maxWidth:144})}}}}}
            pageInfo{hasNextPage endCursor}}}"""
        nodes = cc._page_all(core,query,"metaobjects",{"type":os.getenv("METAOBJECT_TYPE","custom_shop").strip()})
        now = datetime.now(timezone.utc)
        handles = [n["handle"] for n in nodes if n.get("handle") and
                   (cc._parse_datetime(n.get("createdAt")) or now-timedelta(days=31)) >= now-timedelta(days=30)]
        try:
            states = _signals(core,handles)
        except Exception:
            core.log.exception("Recent store actions unavailable")
            states = None
        rows = []
        for n in nodes:
            if not n.get("handle"):
                continue
            row = _row(n,(states or {}).get(n["handle"],{}),now)
            if states is None and not row["ownership"].startswith("Claimed"):
                row["build_at"] = None
            row["events_available"] = states is not None and n["handle"] in handles
            if row["handle"] and row["status"]!="deleted":
                rows.append(row)
        _directory = (time.monotonic(),rows)
        return copy.deepcopy(rows)


def _compact(store):
    """Keep ranking and compact milestones without member lists or sessions."""
    row = {k: copy.deepcopy(v) for k, v in store.items() if k in {
        "logo","ownership","build_at","ready_time","is_ready","actions","expires_at","demo_products","program","events_available",
        "handle", "name", "collection_handle", "status", "created_at", "source",
        "observability", "decision", "products", "sales", "activity", "customers"}}
    row["customers"] = {k: v for k, v in row.get("customers", {}).items() if k not in {"store_admins", "platform_admins"}}
    row.get("sales", {}).pop("recent_purchases", None)
    row.get("activity", {}).pop("recent_sessions", None)
    activity = row.get("activity", {})
    stamps = [
        *((e.get('at') for e in row.get('actions',[]) if isinstance(e,dict))),
        (activity.get("last_non_super_admin_session") or {}).get("at"),
        (activity.get("last_authenticated_customer_activity") or {}).get("at"),
        (row.get("sales", {}).get("last_purchase") or {}).get("created_at"),
        (row.get("products", {}).get("newest_product") or {}).get("created_at"),
    ]
    row["last_engagement_at"] = max((s for s in stamps if s), default=None)
    return row


def _denied(core, request):
    denied = core._require_admin_secret(request)
    if denied is not None:
        return denied
    if request.headers.get("X-SS-Superadmin") != "1":
        return JSONResponse({"ok": False, "error": "super-admin access required"}, status_code=403)


# Keep expensive file pagination separate from sales, storefronts and checkout.
_storage_lock = threading.Lock()
_storage_state = {}
_storage_next = 0.0

def _measure_files(query):
    import datetime
    import os
    seen, cursors = set(), set()
    total = unknown = personalized = 0
    after = None
    while True:
        page = query("""query Storage($after:String){
          files(first:100,after:$after,sortKey:ID){
            nodes{id
              ... on MediaImage{image{url} originalSource{fileSize}}
              ... on GenericFile{originalFileSize}
              ... on Video{originalSource{fileSize}}
              ... on Model3d{originalSource{filesize}}
            } pageInfo{hasNextPage endCursor}
          }}""", {"after":after})["files"]
        for item in page["nodes"]:
            if item["id"] in seen:
                continue
            seen.add(item["id"])
            src = item.get("originalSource") or {}
            size = item.get("originalFileSize", src.get("fileSize", src.get("filesize")))
            if size is None:
                unknown += 1
            else:
                total += int(size)
            if "_personalize_" in ((item.get("image") or {}).get("url") or ""):
                personalized += 1
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
        if not after or after in cursors:
            raise RuntimeError("Incomplete file scan")
        cursors.add(after)
        time.sleep(0.65)
    return dict(bytes=total, files=len(seen), unknown=unknown,
                personalized=personalized, limit_gb=int(os.getenv("SHOPIFY_STORAGE_GB","100")),
                measured_at=datetime.datetime.now(datetime.timezone.utc).isoformat())

def _storage(core):
    global _storage_next
    def build():
        global _storage_next
        try:
            result = _measure_files(core._shopify_graphql)
            delay = 21600
        except Exception:
            core.log.warning("Storage scan incomplete")
            result, delay = {"failed":True}, 900
        with _storage_lock:
            _storage_state.update(result, scanning=False, failed=result.get("failed",False))
            _storage_next = time.monotonic()+delay
    with _storage_lock:
        if not _storage_state.get("scanning") and time.monotonic() >= _storage_next:
            _storage_state["scanning"] = True
            try:
                threading.Thread(target=build, daemon=True, name="storage-inventory").start()
            except RuntimeError:
                _storage_state.update(scanning=False, failed=True)
                _storage_next = time.monotonic()+900
        return dict(_storage_state)


def install_fast_routes(app, core):
    @app.get("/admin/command-center/index")
    def index(request: Request, refresh: bool = False, brief: bool = False):
        denied = _denied(core, request)
        if denied is not None:
            return denied
        try:
            directory = _stores(core, force=refresh)
            if brief:
                # Only use a recent snapshot. The dashboard never starts the costly scans.
                with cc._CACHE_LOCK:
                    snapshot = cc._SUMMARY_CACHE
                    cached = snapshot[1] if snapshot and time.monotonic()-snapshot[0]<=cc._SUMMARY_CACHE_TTL else {}
                by_store = {s["handle"]:s for s in cached.get("stores",[])}
                for r in directory:
                    old = by_store.get(r["handle"],{})
                    seen = ((old.get("activity") or {}).get("last_non_super_admin_session") or {}).get("at")
                    if seen and cc._parse_datetime(seen) and r.get("created_at") and cc._parse_datetime(seen)>=cc._parse_datetime(r["created_at"]):
                        r["visit_at"] = seen
                    if (old.get("sales") or {}).get("observable") and old.get("collection_handle")==r["collection_handle"]:
                        r["order_count"] = old["sales"].get("order_count")
                return {"ok":True, "server_time":cc._utc_now(),
                        "stores":[r for r in directory if r.get("build_at")],
                        "partial":any(not r["events_available"] and r.get("created_at") and
                                      (cc._age_days(r["created_at"]) or 0)<7 for r in directory)}
            snapshot = _snapshot()
            _refresh(core, refresh)
            by_handle = {s["handle"]: s for s in (snapshot or {}).get("stores", [])}
            rows = [_compact({**by_handle.get(s["handle"], {}), **s}) for s in directory]
            # Preserve observed collection dates when the directory has no date field.
            for row in rows:
                row["created_at"] = row.get("created_at") or by_handle.get(row["handle"], {}).get("created_at")
            rows.sort(key=lambda s: (s.get("last_engagement_at") or "", s.get("created_at") or ""), reverse=True)
            return {"ok": True, "server_time": cc._utc_now(), "stores": rows, "highlights": (snapshot or {}).get("highlights", {}),
                    "generated_at": (snapshot or {}).get("generated_at"), "refreshing": _running,
                    "metrics_ready": bool(snapshot), "stale": cc._cache_get() is None,
                    "refresh_failed": _last_error, "data_quality": (snapshot or {}).get("data_quality", {})}
        except Exception:
            core.log.exception("Command Center directory failed")
            return JSONResponse({"ok": False, "error": "Store directory unavailable"}, status_code=502)

    @app.get("/admin/command-center/store/{handle}")
    def detail(handle: str, request: Request):
        denied = _denied(core, request)
        if denied is not None:
            return denied
        if not cc._normalized_handle(handle):
            return JSONResponse({"ok": False, "error": "Invalid store"}, status_code=400)
        snapshot = _snapshot()
        _refresh(core)
        if not snapshot:
            return JSONResponse({"ok": True, "pending": True}, status_code=202)
        row = next((s for s in snapshot["stores"] if s["handle"] == handle), None)
        if not row:
            return JSONResponse({"ok": False, "error": "Store not in snapshot yet", "pending": _running}, status_code=404)
        return {"ok": True, "store": row, "generated_at": snapshot["generated_at"], "stale": cc._cache_get() is None}

    @app.get("/admin/command-center/report")
    def report(request: Request):
        denied = _denied(core, request)
        if denied is not None:
            return denied
        storage = _storage(core)
        snapshot = _snapshot()
        _refresh(core)
        if not snapshot:
            return JSONResponse({"ok": True, "pending": True, "storage":storage}, status_code=202)
        return {"ok": True, "storage":storage, "totals": snapshot["totals"], "generated_at": snapshot["generated_at"],
                "data_quality": snapshot["data_quality"], "stale": cc._cache_get() is None}
