# app.py — Studio Uploader (FastAPI) — neutral initial selector + required selection warning + faster transition to review screen
from __future__ import annotations

import os
import json
import re
import uuid
import time
import secrets
import hashlib
import threading
import subprocess
from datetime import datetime, timezone, timedelta
from io import BytesIO
from pathlib import Path
from typing import Optional, Dict, Any

import cv2
import cairosvg
import numpy as np
import requests
from PIL import Image, ImageOps, UnidentifiedImageError

from fastapi import FastAPI, UploadFile, File, Query, Request, Form
from product_visibility import is_incomplete, can_show, initial_build_pending
from fastapi.responses import JSONResponse, Response, HTMLResponse, RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool


# ----------------------------
# App
# ----------------------------
app = FastAPI(title="Studio Uploader", version="5.2.0")


# ----------------------------
# CORS (Railway / Shopify)
# ----------------------------
ALLOW_ORIGINS = os.getenv("ALLOW_ORIGINS", "*").strip()
allow_origins_list = ["*"] if ALLOW_ORIGINS == "*" else [o.strip() for o in ALLOW_ORIGINS.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allow_origins_list,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*", "X-Admin-Secret"],
)


# ----------------------------
# Storage + Config
# ----------------------------
ROOT = Path(__file__).resolve().parent
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", str(ROOT / "uploads")))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

TARGET_PX = int(os.getenv("TARGET_PX", "3000"))
PREVIEW_PX = int(os.getenv("PREVIEW_PX", "1400"))
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "12"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
MAX_IMAGE_PIXELS = int(os.getenv("MAX_IMAGE_PIXELS", str(40_000_000)))  # 40MP

# Printful Automation proxy (for Shopify file uploads)
PRINTFUL_AUTOMATION_URL = (os.getenv("PRINTFUL_AUTOMATION_URL") or "https://printfulautomation-production.up.railway.app").strip().rstrip("/")
EDITOR_SECRET = (os.getenv("EDITOR_SECRET") or "stellasage-god-mode-2026-xK9mP").strip()
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASS", "")
NOTIFY_EMAIL = os.getenv("NOTIFY_EMAIL", "ryan.irwin@stellaandsagecompany.com")

# PhotoRoom
PHOTOROOM_API_KEY = (os.getenv("PHOTOROOM_API_KEY") or "").strip()
PHOTOROOM_ENDPOINT = (os.getenv("PHOTOROOM_ENDPOINT") or "https://sdk.photoroom.com/v1/segment").strip()
PHOTOROOM_TIMEOUT = int(os.getenv("PHOTOROOM_TIMEOUT", "60"))
PHOTOROOM_SIZE = (os.getenv("PHOTOROOM_SIZE") or "hd").strip()
PHOTOROOM_CROP = os.getenv("PHOTOROOM_CROP", "false").strip().lower() in ("1", "true", "yes", "y")
PHOTOROOM_FORMAT = (os.getenv("PHOTOROOM_FORMAT") or "png").strip()
PHOTOROOM_MAX_DIM = int(os.getenv("PHOTOROOM_MAX_DIM", "2000"))

# Cleanup
AI_ALPHA_CUTOFF = int(os.getenv("AI_ALPHA_CUTOFF", "8"))
AI_LOW_ALPHA_RATIO_WARN = float(os.getenv("AI_LOW_ALPHA_RATIO_WARN", "0.22"))
AI_TINY_SUBJECT_RATIO_WARN = float(os.getenv("AI_TINY_SUBJECT_RATIO_WARN", "0.08"))
DEHALO_ENABLED = os.getenv("DEHALO_ENABLED", "false").strip().lower() in ("1", "true", "yes", "y")
DEHALO_SOLID_ALPHA = int(os.getenv("DEHALO_SOLID_ALPHA", "210"))

# True upscale
UPSCALE_ENABLED = os.getenv("UPSCALE_ENABLED", "true").strip().lower() in ("1", "true", "yes", "y")
UPSCALE_ENGINE = (os.getenv("UPSCALE_ENGINE") or "realesrgan").strip().lower()
UPSCALE_TARGET_PX = int(os.getenv("UPSCALE_TARGET_PX", str(TARGET_PX)))

# Real-ESRGAN external runner
REALESRGAN_BIN = (os.getenv("REALESRGAN_BIN") or "").strip()
REALESRGAN_MODEL = (os.getenv("REALESRGAN_MODEL") or "realesrgan-x4plus").strip()
REALESRGAN_SCALE = int(os.getenv("REALESRGAN_SCALE", "4"))
REALESRGAN_TILE = int(os.getenv("REALESRGAN_TILE", "0"))
REALESRGAN_TIMEOUT = int(os.getenv("REALESRGAN_TIMEOUT", "180"))

PROVISION_SCRIPT = Path(os.getenv("PROVISION_SCRIPT", str(ROOT / "shopify_provision.py")))
DEPROVISION_SCRIPT = Path(os.getenv("DEPROVISION_SCRIPT", str(ROOT / "shopify_deprovision.py")))
DEPROVISION_TIMEOUT = int(os.getenv("DEPROVISION_TIMEOUT", "900"))  # 15 min: nuke can touch many customers

# Shopify Admin API (used by leave/nuke endpoints directly)
_SHOPIFY_SHOP = os.getenv("SHOP", "").strip()
_SHOPIFY_API_VERSION = os.getenv("API_VERSION", "2026-01").strip()
_SHOPIFY_ACCESS_TOKEN = os.getenv("CLIENT_SECRET", "").strip()


def _send_new_store_email(handle: str, store_name: str) -> None:
    """Send a notification email when a new store finishes building. Never raises."""
    if not SMTP_HOST or not SMTP_USER or not SMTP_PASS:
        print(f"[email] SMTP not configured — skipping notification for {handle}")
        return
    try:
        import smtplib
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText

        store_url = f"https://stellasageco.com/collections/{handle}"
        god_mode_url = "https://stellasageco.com/pages/super-admin"
        subject = f"🆕 New store built: {store_name}"
        body = (
            f"New store finished building on Stella & Sage.\n\n"
            f"Store: {store_name}\n"
            f"Handle: {handle}\n\n"
            f"View storefront: {store_url}\n"
            f"God Mode: {god_mode_url}\n\n"
            f"This is an automated notification from Studio Uploader."
        )
        msg = MIMEMultipart()
        msg["From"] = SMTP_USER
        msg["To"] = NOTIFY_EMAIL
        msg["Subject"] = subject
        msg.attach(MIMEText(body, "plain"))

        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.ehlo()
            server.starttls()
            server.login(SMTP_USER, SMTP_PASS)
            server.sendmail(SMTP_USER, NOTIFY_EMAIL, msg.as_string())
        print(f"[email] Notification sent for store {handle}")
    except Exception as exc:
        print(f"[email] Failed to send notification for {handle}: {exc}")


def _queue_social_engine_post(handle: str, store_name: str) -> None:
    """Ask Social Engine to draft a "store is live" Facebook post. Never raises.

    Social Engine looks the store up by handle to fill in its category and pull
    a real product photo, and queues the result for manual approval — nothing
    is published automatically. Configured via SOCIAL_ENGINE_URL and
    SOCIAL_ENGINE_SECRET (the Social Engine app's ADMIN_SECRET/CRON_SECRET);
    when either is unset this is a no-op so store-ready is unaffected.
    """
    base = os.getenv("SOCIAL_ENGINE_URL", "").strip().rstrip("/")
    secret = os.getenv("SOCIAL_ENGINE_SECRET", "").strip()

    if not base or not secret:
        print(f"[social] Social Engine not configured — skipping post for {handle}")
        return

    try:
        r = requests.post(
            f"{base}/tasks/new-store",
            params={"key": secret, "store_handle": handle, "store_name": store_name},
            timeout=90,
        )
        if r.status_code >= 400:
            print(f"[social] Social Engine HTTP {r.status_code} for {handle}: {r.text[:300]}")
            return
        print(f"[social] Queued new-store draft for {handle}: {r.text[:200]}")
    except Exception as exc:
        print(f"[social] Failed to queue post for {handle}: {exc}")


# ----------------------------
# Job + session status tracking
# ----------------------------
_JOBS: Dict[str, Dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()

_SESS: Dict[str, Dict[str, Any]] = {}
_SESS_LOCK = threading.Lock()


def _job_set(job_id: str, **kwargs):
    with _JOBS_LOCK:
        j = _JOBS.get(job_id, {})
        j.update(kwargs)
        _JOBS[job_id] = j


def _job_get(job_id: str) -> Dict[str, Any]:
    with _JOBS_LOCK:
        return dict(_JOBS.get(job_id, {}))


def _sess_set(session_id: str, **kwargs):
    with _SESS_LOCK:
        s = _SESS.get(session_id, {})
        s.update(kwargs)
        _SESS[session_id] = s


def _sess_get(session_id: str) -> Dict[str, Any]:
    with _SESS_LOCK:
        return dict(_SESS.get(session_id, {}))


# ----------------------------
# Shopify Admin API helpers
# ----------------------------
def _shopify_graphql(query: str, variables: Dict[str, Any], *, timeout: int = 60) -> Dict[str, Any]:
    """Direct Shopify Admin GraphQL call (used by leave/nuke endpoints)."""
    if not _SHOPIFY_SHOP or not _SHOPIFY_ACCESS_TOKEN:
        raise RuntimeError("Shopify Admin API credentials not configured (SHOP / CLIENT_SECRET)")
    url = f"https://{_SHOPIFY_SHOP}/admin/api/{_SHOPIFY_API_VERSION}/graphql.json"
    headers = {
        "Content-Type": "application/json",
        "X-Shopify-Access-Token": _SHOPIFY_ACCESS_TOKEN,
    }
    r = requests.post(url, headers=headers, json={"query": query, "variables": variables}, timeout=timeout)
    r.raise_for_status()
    payload = r.json()
    if payload.get("errors"):
        raise RuntimeError(f"Shopify GraphQL errors: {json.dumps(payload['errors'])}")
    data = payload.get("data")
    if data is None:
        raise RuntimeError(f"Shopify GraphQL returned no data: {json.dumps(payload)}")
    return data


def _get_customer_tags(customer_gid: str) -> Optional[list]:
    """Return the tag list for a customer, or None if not found."""
    q = """
    query getCustomerTags($id: ID!) {
      customer(id: $id) {
        id
        tags
      }
    }
    """
    data = _shopify_graphql(q, {"id": customer_gid})
    cust = data.get("customer")
    if not cust:
        return None
    return cust.get("tags") or []


def _ensure_gid_customer(customer_id: str) -> str:
    cid = (customer_id or "").strip()
    if cid.startswith("gid://"):
        return cid
    cid_num = cid.split("/")[-1]
    return f"gid://shopify/Customer/{cid_num}"


def _normalize_customer_id(customer_id: str) -> str:
    """Return the bare customer id from a Shopify GID or plain value."""
    return (customer_id or "").strip().split("/")[-1]


def _customer_remove_tag(customer_gid: str, tag: str) -> None:
    """Remove a single tag from a customer (merge-safe)."""
    existing = _get_customer_tags(customer_gid)
    if existing is None:
        raise RuntimeError(f"Customer not found: {customer_gid}")
    if tag not in existing:
        return
    new_tags = [t for t in existing if t != tag]
    q = """
    mutation customerUpdate($input: CustomerInput!) {
      customerUpdate(input: $input) {
        customer { id tags }
        userErrors { field message }
      }
    }
    """
    res = _shopify_graphql(q, {"input": {"id": customer_gid, "tags": new_tags}})
    errs = (res.get("customerUpdate") or {}).get("userErrors") or []
    if errs:
        raise RuntimeError(f"customerUpdate userErrors: {json.dumps(errs)}")


def _customer_add_tag(customer_gid: str, tag: str) -> None:
    """Add a single tag to a customer (merge-safe)."""
    existing = _get_customer_tags(customer_gid)
    if existing is None:
        raise RuntimeError(f"Customer not found: {customer_gid}")
    if tag in existing:
        return
    new_tags = existing + [tag]
    q = """
    mutation customerUpdate($input: CustomerInput!) {
      customerUpdate(input: $input) {
        customer { id tags }
        userErrors { field message }
      }
    }
    """
    res = _shopify_graphql(q, {"input": {"id": customer_gid, "tags": new_tags}})
    errs = (res.get("customerUpdate") or {}).get("userErrors") or []
    if errs:
        raise RuntimeError(f"customerUpdate userErrors: {json.dumps(errs)}")


def _customer_add_tags(customer_gid: str, tags: list[str]) -> None:
    """Atomically add access tags without a read/replace race.

    Claiming used to call ``_customer_add_tag`` twice. Shopify customer-tag
    reads can lag a just-finished write, so the member-tag call could read the
    old list and overwrite the admin tag that had been added milliseconds
    earlier. ``tagsAdd`` merges both tags in one mutation and cannot erase an
    existing tag.
    """
    wanted = list(dict.fromkeys(str(tag).strip() for tag in tags if str(tag).strip()))
    if not wanted:
        return
    q = """
    mutation addCustomerStoreTags($id: ID!, $tags: [String!]!) {
      tagsAdd(id: $id, tags: $tags) {
        node { id }
        userErrors { field message }
      }
    }
    """
    res = _shopify_graphql(q, {"id": customer_gid, "tags": wanted})
    errs = (res.get("tagsAdd") or {}).get("userErrors") or []
    if errs:
        raise RuntimeError(f"tagsAdd userErrors: {json.dumps(errs)}")


_STORE_CLAIM_NAMESPACE = "stella_sage"
_STORE_CLAIM_KEY = "claim_owner_customer_id"
_STORE_UNCLAIMED_OWNER = "unclaimed"
_STORE_CLAIM_LOCKS: Dict[str, threading.Lock] = {}
_STORE_CLAIM_LOCKS_GUARD = threading.Lock()


def _store_claim_lock(handle: str) -> threading.Lock:
    """Return a process-local lock that keeps claim retries orderly per store."""
    with _STORE_CLAIM_LOCKS_GUARD:
        lock = _STORE_CLAIM_LOCKS.get(handle)
        if lock is None:
            lock = threading.Lock()
            _STORE_CLAIM_LOCKS[handle] = lock
        return lock


def _normalize_store_owner(customer_id: str) -> str:
    """Return an actual owner id, treating the provisioning sentinel as empty."""
    owner_id = _normalize_customer_id(customer_id)
    if owner_id.lower() == _STORE_UNCLAIMED_OWNER:
        return ""
    return owner_id


def _is_platform_operator(tags: list) -> bool:
    """Platform access is independent of a store's customer ownership.

    Use the same Shopify-maintained tag as the storefront access gate. A
    store-specific admin tag is deliberately NOT an operator designation.
    Callers must supply tags read from Shopify, never form/body role flags.
    """
    return any(str(tag).strip().lower() == "super-admin" for tag in tags)


def _get_custom_shop(handle: str) -> Optional[Dict[str, Any]]:
    """Return a custom_shop metaobject and its fields, or None when absent."""
    metaobject_type = os.getenv("METAOBJECT_TYPE", "custom_shop").strip()
    q = """
    query GetCustomShopForClaim($handle: MetaobjectHandleInput!) {
      metaobjectByHandle(handle: $handle) {
        id
        fields { key value }
      }
    }
    """
    data = _shopify_graphql(
        q,
        {"handle": {"type": metaobject_type, "handle": handle}},
    )
    node = data.get("metaobjectByHandle")
    if not node:
        return None
    return {
        "id": node["id"],
        "fields": {f["key"]: f.get("value", "") for f in (node.get("fields") or [])},
    }


def _set_custom_shop_owner(metaobject_id: str, customer_id: str) -> None:
    """Persist the winning claimant on the existing custom_shop metaobject."""
    q = """
    mutation SetCustomShopOwner($id: ID!, $metaobject: MetaobjectUpdateInput!) {
      metaobjectUpdate(id: $id, metaobject: $metaobject) {
        metaobject { id }
        userErrors { field message }
      }
    }
    """
    data = _shopify_graphql(
        q,
        {
            "id": metaobject_id,
            "metaobject": {
                "fields": [
                    {"key": "owner_customer_id", "value": _normalize_customer_id(customer_id)}
                ]
            },
        },
    )
    errs = (data.get("metaobjectUpdate") or {}).get("userErrors") or []
    if errs:
        raise RuntimeError(f"metaobjectUpdate userErrors: {json.dumps(errs)}")


def _get_collection_claim_owner(collection_gid: str) -> str:
    """Return the atomic claim marker stored on a collection, or an empty string."""
    q = """
    query GetStoreClaimOwner($id: ID!) {
      node(id: $id) {
        ... on Collection {
          metafield(namespace: "stella_sage", key: "claim_owner_customer_id") {
            value
          }
        }
      }
    }
    """
    data = _shopify_graphql(q, {"id": collection_gid})
    raw = (((data.get("node") or {}).get("metafield") or {}).get("value") or "").strip()
    return _normalize_customer_id(raw)


def _try_create_collection_claim(collection_gid: str, customer_id: str) -> bool:
    """Atomically create the claim marker; return True only for the first writer."""
    q = """
    mutation ClaimStore($metafields: [MetafieldsSetInput!]!) {
      metafieldsSet(metafields: $metafields) {
        metafields { id value compareDigest }
        userErrors { field message code }
      }
    }
    """
    data = _shopify_graphql(
        q,
        {
            "metafields": [
                {
                    "namespace": _STORE_CLAIM_NAMESPACE,
                    "key": _STORE_CLAIM_KEY,
                    "ownerId": collection_gid,
                    "type": "single_line_text_field",
                    "value": _normalize_customer_id(customer_id),
                    "compareDigest": None,
                }
            ]
        },
    )
    result = data.get("metafieldsSet") or {}
    errs = result.get("userErrors") or []
    if errs:
        # A compare-and-set mismatch means another verified customer won the
        # race. Everything else is an operational error and must fail closed.
        codes = {str(e.get("code") or "").upper() for e in errs}
        messages = " | ".join(str(e.get("message") or "") for e in errs)
        if "STALE_OBJECT" in codes or "compare" in messages.lower():
            return False
        raise RuntimeError(f"metafieldsSet userErrors: {json.dumps(errs)}")
    return bool(result.get("metafields"))


# ----------------------------
# Helpers: file read
# ----------------------------
async def _read_upload_limited(file: UploadFile, limit_bytes: int) -> bytes:
    buf = bytearray()
    chunk_size = 1024 * 1024
    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > limit_bytes:
            raise ValueError("too_large")
    return bytes(buf)


# ----------------------------
# Helpers: paths
# ----------------------------
def _paths(session_id: str) -> Dict[str, Path]:
    return {
        "orig_master": UPLOAD_DIR / f"{session_id}_orig_master.png",
        "orig_preview": UPLOAD_DIR / f"{session_id}_orig_preview.png",
        "orig_curr": UPLOAD_DIR / f"{session_id}_orig_curr.png",
        "ai_preview": UPLOAD_DIR / f"{session_id}_ai_preview.png",
        "ai_curr": UPLOAD_DIR / f"{session_id}_ai_curr.png",
        "curr": UPLOAD_DIR / f"{session_id}_curr.png",
        "final": UPLOAD_DIR / f"{session_id}_final.png",
    }


def _session_exists(session_id: str) -> bool:
    p = _paths(session_id)
    return p["orig_master"].exists() and p["orig_preview"].exists() and p["orig_curr"].exists()


def _processed_exists(session_id: str) -> bool:
    p = _paths(session_id)
    return p["ai_preview"].exists() and p["ai_curr"].exists()


# ----------------------------
# Helpers: image IO
# ----------------------------
def _save_png(img: Image.Image, path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(path), "PNG", optimize=True)


def _pil_open_safe(data: bytes) -> Image.Image:
    try:
        img = Image.open(BytesIO(data))
        w, h = img.size
        if (w * h) > MAX_IMAGE_PIXELS:
            raise ValueError("too_many_pixels")
        img = ImageOps.exif_transpose(img)
        return img.convert("RGBA")
    except UnidentifiedImageError:
        raise ValueError("bad_image")
    except OSError:
        raise ValueError("bad_image")


def _is_svg_data(data: bytes) -> bool:
    head = data[:4096].lstrip().lower()
    return head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head)


def _svg_open_safe(data: bytes) -> Image.Image:
    """Render an SVG to a transparent PNG for the existing image pipeline."""
    lowered = data.lower()
    if any(token in lowered for token in (b"<script", b"<foreignobject", b"<!entity")):
        raise ValueError("bad_svg")
    if re.search(rb"(?:href|xlink:href)\s*=\s*['\"]\s*(?:https?:)?//", lowered):
        raise ValueError("bad_svg")
    try:
        png = cairosvg.svg2png(bytestring=data, output_width=TARGET_PX)
        return _pil_open_safe(png)
    except ValueError:
        raise
    except Exception:
        raise ValueError("bad_svg")


def _pil_to_png_bytes(img: Image.Image) -> bytes:
    out = BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def _scale_to_fit(img: Image.Image, max_dim: int) -> Image.Image:
    w, h = img.size
    if w <= max_dim and h <= max_dim:
        return img
    scale = min(max_dim / w, max_dim / h)
    return img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)


def _trim_transparent_padding(img: Image.Image, alpha_threshold: int = 6) -> Image.Image:
    img = img.convert("RGBA")
    a = img.split()[-1]
    bbox = a.point(lambda p: 255 if p > alpha_threshold else 0).getbbox()
    if not bbox:
        return img
    return img.crop(bbox)


def _center_preview(img: Image.Image, canvas_size: int = PREVIEW_PX, fill_ratio: float = 0.92) -> Image.Image:
    img = img.convert("RGBA")
    canvas = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    w, h = img.size
    target = max(1, int(canvas_size * fill_ratio))
    scale = min(target / w, target / h)
    nw = max(1, int(w * scale))
    nh = max(1, int(h * scale))
    fitted = img.resize((nw, nh), Image.LANCZOS)
    x = (canvas_size - nw) // 2
    y = (canvas_size - nh) // 2
    canvas.alpha_composite(fitted, (x, y))
    return canvas


def _normalize_logo(img: Image.Image, pad_ratio: float = 0.06, target_size: int = TARGET_PX) -> Image.Image:
    img = _trim_transparent_padding(img.convert("RGBA"))
    canvas = Image.new("RGBA", (target_size, target_size), (0, 0, 0, 0))

    w, h = img.size
    if w <= 0 or h <= 0:
        return canvas

    max_dim = int(target_size * (1.0 - pad_ratio * 2.0))
    scale = min(max_dim / w, max_dim / h)
    new_w = max(1, int(w * scale))
    new_h = max(1, int(h * scale))

    img2 = img.resize((new_w, new_h), Image.LANCZOS)
    x = (target_size - new_w) // 2
    y = (target_size - new_h) // 2
    canvas.alpha_composite(img2, (x, y))
    return canvas


def _normalize_preserve_original(img: Image.Image, pad_ratio: float = 0.06, target_size: int = TARGET_PX) -> Image.Image:
    img = img.convert("RGBA")
    canvas = Image.new("RGBA", (target_size, target_size), (0, 0, 0, 0))

    w, h = img.size
    if w <= 0 or h <= 0:
        return canvas

    max_dim = int(target_size * (1.0 - pad_ratio * 2.0))
    scale = min(max_dim / w, max_dim / h)
    new_w = max(1, int(w * scale))
    new_h = max(1, int(h * scale))

    img2 = img.resize((new_w, new_h), Image.LANCZOS)
    x = (target_size - new_w) // 2
    y = (target_size - new_h) // 2
    canvas.alpha_composite(img2, (x, y))
    return canvas


# ----------------------------
# PhotoRoom BG removal
# ----------------------------
def _photoroom_remove_bg(img: Image.Image) -> Image.Image:
    if not PHOTOROOM_API_KEY:
        raise RuntimeError("PHOTOROOM_API_KEY not set")

    work = _scale_to_fit(img.convert("RGBA"), PHOTOROOM_MAX_DIM)
    png_bytes = _pil_to_png_bytes(work)

    headers = {"x-api-key": PHOTOROOM_API_KEY}
    files = {"image_file": ("image.png", png_bytes, "image/png")}
    data = {
        "crop": "true" if PHOTOROOM_CROP else "false",
        "format": PHOTOROOM_FORMAT,
        "size": PHOTOROOM_SIZE,
    }

    r = requests.post(
        PHOTOROOM_ENDPOINT,
        headers=headers,
        files=files,
        data=data,
        timeout=PHOTOROOM_TIMEOUT,
    )

    if r.status_code != 200:
        snippet = (r.text or "")[:500]
        raise RuntimeError(f"PhotoRoom failed ({r.status_code}): {snippet}")

    return Image.open(BytesIO(r.content)).convert("RGBA")


# ----------------------------
# Cleanup / QC
# ----------------------------
def _cleanup_cutout_light(img: Image.Image) -> Image.Image:
    rgba = np.array(img.convert("RGBA"))
    alpha = rgba[:, :, 3].copy()

    alpha[alpha < AI_ALPHA_CUTOFF] = 0

    mask = (alpha > 0).astype(np.uint8) * 255
    if mask.max() > 0:
        kernel = np.ones((3, 3), np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=1)
        alpha = np.where(mask > 0, alpha, 0).astype(np.uint8)

    rgba[:, :, 3] = alpha
    return Image.fromarray(rgba, "RGBA")


def _dehalo_cutout(img: Image.Image) -> Image.Image:
    arr = np.array(img.convert("RGBA")).astype(np.float32)
    rgb = arr[:, :, :3]
    alpha = arr[:, :, 3]

    if alpha.max() <= 0:
        return Image.fromarray(arr.astype(np.uint8), "RGBA")

    solid = (alpha >= float(DEHALO_SOLID_ALPHA)).astype(np.float32)
    if solid.max() <= 0:
        return Image.fromarray(arr.astype(np.uint8), "RGBA")

    weighted = rgb * solid[:, :, None]
    blur_weighted = cv2.GaussianBlur(weighted, (0, 0), sigmaX=2.0, sigmaY=2.0)
    blur_solid = cv2.GaussianBlur(solid, (0, 0), sigmaX=2.0, sigmaY=2.0)
    blur_solid_3 = np.repeat(np.maximum(blur_solid[:, :, None], 1e-5), 3, axis=2)
    rebuilt_rgb = blur_weighted / blur_solid_3

    edge = (alpha > 0) & (alpha < float(DEHALO_SOLID_ALPHA))
    rgb[edge] = rebuilt_rgb[edge]

    out = np.dstack([np.clip(rgb, 0, 255), np.clip(alpha, 0, 255)]).astype(np.uint8)
    return Image.fromarray(out, "RGBA")


def _apply_cutout_alpha_to_original(original_rgba: Image.Image, cutout_rgba: Image.Image) -> Image.Image:
    original_rgba = original_rgba.convert("RGBA")
    cutout_rgba = cutout_rgba.convert("RGBA")
    from PIL import ImageChops
    cutout_alpha = cutout_rgba.getchannel("A").resize(original_rgba.size, Image.LANCZOS)
    out = original_rgba.copy()
    out.putalpha(ImageChops.darker(original_rgba.getchannel("A"), cutout_alpha))
    return out


def _quality_flags(img: Image.Image) -> list[str]:
    flags: list[str] = []
    rgba = np.array(img.convert("RGBA"))
    alpha = rgba[:, :, 3]

    mask = (alpha > 0).astype(np.uint8)
    total_px = mask.shape[0] * mask.shape[1]
    subject_px = int(mask.sum())

    if total_px > 0:
        subject_ratio = subject_px / total_px
        if subject_ratio < AI_TINY_SUBJECT_RATIO_WARN:
            flags.append("subject_too_small")

    nonzero = alpha[alpha > 0]
    if nonzero.size > 0:
        low_alpha_ratio = float((nonzero < 40).sum()) / float(nonzero.size)
        if low_alpha_ratio > AI_LOW_ALPHA_RATIO_WARN:
            flags.append("heavy_soft_edges")

    ys, xs = np.where(mask > 0)
    if xs.size > 0 and ys.size > 0:
        x1, x2 = xs.min(), xs.max()
        y1, y2 = ys.min(), ys.max()
        bw = max(1, x2 - x1 + 1)
        bh = max(1, y2 - y1 + 1)
        box_ratio = (bw * bh) / float(total_px)
        if box_ratio > 0.75 and subject_px / max(1, (bw * bh)) < 0.18:
            flags.append("possible_matte_box")

    return flags


# ----------------------------
# True upscale helpers
# ----------------------------
def _needs_upscale(img: Image.Image, target_px: int) -> bool:
    w, h = img.size
    return max(w, h) < target_px


def _resize_to_max_dim(img: Image.Image, target_px: int) -> Image.Image:
    w, h = img.size
    if max(w, h) == target_px:
        return img
    scale = target_px / float(max(w, h))
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    return img.resize((nw, nh), Image.LANCZOS)


def _upscale_with_realesrgan(img: Image.Image, target_px: int) -> Image.Image:
    if not REALESRGAN_BIN:
        raise RuntimeError("REALESRGAN_BIN not set")

    temp_id = str(uuid.uuid4())
    in_path = UPLOAD_DIR / f"{temp_id}_sr_in.png"
    out_dir = UPLOAD_DIR / f"{temp_id}_sr_out"
    out_dir.mkdir(parents=True, exist_ok=True)

    _save_png(img.convert("RGBA"), in_path)

    cmd = [
        REALESRGAN_BIN,
        "-i", str(in_path),
        "-o", str(out_dir),
        "-n", REALESRGAN_MODEL,
        "-s", str(REALESRGAN_SCALE),
    ]

    if REALESRGAN_TILE > 0:
        cmd += ["-t", str(REALESRGAN_TILE)]

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=REALESRGAN_TIMEOUT,
    )

    if proc.returncode != 0:
        raise RuntimeError(f"Real-ESRGAN failed: {(proc.stderr or proc.stdout or '').strip()[:500]}")

    candidates = list(out_dir.glob("*.png"))
    if not candidates:
        raise RuntimeError("Real-ESRGAN did not produce an output file")

    sr = Image.open(candidates[0]).convert("RGBA")

    if max(sr.size) > target_px:
        sr = _resize_to_max_dim(sr, target_px)

    try:
        in_path.unlink(missing_ok=True)
        for f in out_dir.glob("*"):
            f.unlink(missing_ok=True)
        out_dir.rmdir()
    except Exception:
        pass

    return sr


def _true_upscale_if_needed(img: Image.Image, target_px: int) -> Image.Image:
    img = img.convert("RGBA")

    if not _needs_upscale(img, target_px):
        return img

    if UPSCALE_ENABLED and UPSCALE_ENGINE == "realesrgan":
        try:
            return _upscale_with_realesrgan(img, target_px)
        except Exception as e:
            print("⚠️ True upscale failed, falling back to Lanczos:", e)

    return _resize_to_max_dim(img, target_px)


# ----------------------------
# Build original / AI assets
# ----------------------------
def _build_original_assets(session_id: str):
    p = _paths(session_id)
    master = Image.open(p["orig_master"]).convert("RGBA")
    # Resizing is for the preview only. The active Shopify asset must retain
    # the real source dimensions, including for uploads smaller than TARGET_PX.
    original_preview = _center_preview(master, canvas_size=PREVIEW_PX)
    _save_png(original_preview, p["orig_preview"])
    p["orig_curr"].write_bytes(p["orig_master"].read_bytes())


def _write_active_files(session_id: str, version: str):
    p = _paths(session_id)
    if version == "original":
        p["curr"].write_bytes(p["orig_curr"].read_bytes())
    elif version == "processed":
        p["curr"].write_bytes(p["ai_curr"].read_bytes())
    else:
        raise ValueError("Invalid version")


# ----------------------------
# Final save helper
# ----------------------------
def _finalize_session_image(session_id: str) -> Dict[str, Any]:
    p = _paths(session_id)
    s = _sess_get(session_id)
    active_version = s.get("active_version", "")

    if active_version not in ("original", "processed"):
        raise RuntimeError("Choose original or processed image before saving")

    _write_active_files(session_id, active_version)

    curr = p["curr"]
    final = p["final"]

    if not curr.exists():
        raise FileNotFoundError("Final image not found for session")

    final.write_bytes(curr.read_bytes())

    _sess_set(
        session_id,
        finalized=True,
        finalized_at=time.time(),
        final_path=str(final),
        final_version=active_version,
    )

    return {
        "status": "ok",
        "saved": True,
        "session_id": session_id,
        "finalize_url": f"/finalize/{session_id}",
        "final_image_url": f"/final-file/{session_id}",
        "active_version": active_version,
    }


# ----------------------------
# Core AI processing
# ----------------------------
def _process_session_ai(session_id: str):
    try:
        p = _paths(session_id)
        s = _sess_get(session_id)

        if not p["orig_master"].exists():
            _sess_set(session_id, status="failed", stage="failed", error="orig_master missing")
            return

        if s.get("processing"):
            return

        _sess_set(
            session_id,
            processing=True,
            status="processing",
            stage="loading_image",
            started_at=time.time(),
            error="",
        )

        master = Image.open(p["orig_master"]).convert("RGBA")

        _sess_set(session_id, stage="removing_background")
        removed = _photoroom_remove_bg(master)

        _sess_set(session_id, stage="cleaning_edges")
        result = _apply_cutout_alpha_to_original(master, removed)
        result = _cleanup_cutout_light(result)
        if DEHALO_ENABLED:
            result = _dehalo_cutout(result)

        _sess_set(session_id, stage="checking_quality")
        flags = _quality_flags(result)

        _sess_set(session_id, stage="trimming")
        result = _trim_transparent_padding(result, alpha_threshold=6)

        # Keep the native, trimmed cutout for production. Interpolating or
        # generating pixels here makes placement resolution checks unreliable.
        _sess_set(session_id, stage="building_final")
        preview_img = _center_preview(result, canvas_size=PREVIEW_PX)
        _save_png(preview_img, p["ai_preview"])
        _save_png(result, p["ai_curr"])

        _write_active_files(session_id, "processed")

        _sess_set(
            session_id,
            processing=False,
            processed_available=True,
            status="ready",
            stage="ready",
            quality_flags=flags,
            active_version="processed",
            selected=True,
            finished_at=time.time(),
        )

    except Exception as e:
        print("❌ process_session_ai failed:", e)
        _sess_set(
            session_id,
            processing=False,
            status="failed",
            stage="failed",
            error=str(e),
            finished_at=time.time(),
        )


# ----------------------------
# Endpoints
# ----------------------------
@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url="/ui")


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"ok": True, "version": app.version}


@app.get("/status/{session_id}")
def session_status(session_id: str):
    s = _sess_get(session_id)
    if not s:
        if _session_exists(session_id):
            return {
                "status": "uploaded",
                "stage": "uploaded",
                "session_id": session_id,
                "processed_available": _processed_exists(session_id),
                "active_version": "processed" if _processed_exists(session_id) else "",
                "selected": False,
                "quality_flags": [],
            }
        return {"status": "unknown"}
    return s


@app.get("/session-info/{session_id}")
def session_info(session_id: str):
    if not _session_exists(session_id):
        return JSONResponse({"error": "Not found"}, status_code=404)

    s = _sess_get(session_id)
    active_version = s.get("active_version", "")
    selected = bool(s.get("selected", False))
    processed_available = _processed_exists(session_id) or bool(s.get("processed_available", False))

    return {
        "status": s.get("status", "uploaded"),
        "stage": s.get("stage", "uploaded"),
        "quality_flags": s.get("quality_flags", []),
        "session_id": session_id,
        "preview_url": f"/preview/{session_id}",
        "preview_original_url": f"/preview/{session_id}?version=original",
        "preview_processed_url": f"/preview/{session_id}?version=processed",
        "finalize_url": f"/finalize/{session_id}",
        "final_image_url": f"/final-file/{session_id}",
        "status_url": f"/status/{session_id}",
        "finalized": bool(s.get("finalized")),
        "processed_available": processed_available,
        "is_svg": bool(s.get("is_svg", False)),
        "active_version": active_version,
        "selected": selected,
        "processing": bool(s.get("processing", False)),
        "error": s.get("error", ""),
    }


# Hold the original only until the reviewed logo is provisioned. Never serve
# untrusted SVGs from the uploader or use them in place of the print master.
from collections import OrderedDict
import hashlib
_vector_sources = OrderedDict()
_vector_lock = threading.Lock()


def _remember_vector(sid, data, png):
    if len(data) > 2 * 1024 * 1024:
        return
    with _vector_lock:
        now = time.monotonic()
        while _vector_sources and (len(_vector_sources) >= 16 or
                                   next(iter(_vector_sources.values()))[0] < now):
            _vector_sources.popitem(last=False)
        _vector_sources[sid] = (now + 3600, hashlib.sha256(png).digest(), data)


def _vector_for(sid, png):
    with _vector_lock:
        item = _vector_sources.get(sid)
    if item and item[0] >= time.monotonic() and item[1] == hashlib.sha256(png).digest():
        return item[2]


def _save_editable_copy(handle, sid):
    try:
        with _vector_lock:
            if sid not in _vector_sources:
                return
        data = _vector_for(sid, _paths(sid)["curr"].read_bytes())
        if not data or not handle:
            return
        # Reuse the library's own normalization and GenericFile upload.
        response = requests.post(
            PRINTFUL_AUTOMATION_URL + "/pro-builder-assets/designs/store-svg",
            params={"secret": EDITOR_SECRET},
            files={"file": ("store-logo-editable.svg", data, "image/svg+xml")},
            allow_redirects=False, timeout=(4, 45))
        response.raise_for_status()
        url = response.json()["svg_url"]
        if not url.startswith("https://cdn.shopify.com/") or not url.split("?")[0].lower().endswith(".svg"):
            raise ValueError("Unexpected vector file")
        saved = requests.post(PRINTFUL_AUTOMATION_URL + "/editor/logo-library/add",
            json={"secret": EDITOR_SECRET, "shop_handle": handle,
                  "url": url, "filename": "store-logo-editable.svg", "creation_vector": True},
            allow_redirects=False, timeout=(4, 20))
        saved.raise_for_status()
        if saved.json().get("status") != "ok":
            raise ValueError("Library unavailable")
        with _vector_lock:
            _vector_sources.pop(sid, None)
    except Exception as exc:
        print("[logo] Editable copy unavailable", type(exc).__name__, flush=True)


def _prepare_upload(data, is_svg, sid):
    img = _svg_open_safe(data) if is_svg else _pil_open_safe(data)
    paths = _paths(sid)
    paths["orig_master"].parent.mkdir(parents=True, exist_ok=True)
    img.save(paths["orig_master"], "PNG", compress_level=3)
    _build_original_assets(sid)
    if is_svg:
        _remember_vector(sid, data, paths["orig_curr"].read_bytes())


@app.post("/upload")
async def upload_image(file: UploadFile = File(...)):
    try:
        data = await _read_upload_limited(file, MAX_UPLOAD_BYTES)
    except ValueError as e:
        if str(e) == "too_large":
            return JSONResponse({"error": f"File too large (max {MAX_UPLOAD_MB}MB)"}, status_code=413)
        return JSONResponse({"error": "Upload read failed"}, status_code=400)

    is_svg = _is_svg_data(data) or (file.content_type or "").lower() == "image/svg+xml"

    try:
        session_id = str(uuid.uuid4())
        await run_in_threadpool(_prepare_upload, data, is_svg, session_id)
    except ValueError as e:
        if str(e) == "too_many_pixels":
            return JSONResponse({"error": "Image resolution too large. Please upload a smaller image."}, status_code=413)
        return JSONResponse({"error": "Unsupported image. Please upload an SVG, PNG, JPG, or WebP."}, status_code=400)
    except Exception:
        return JSONResponse({"error": "Unsupported image. Please upload an SVG, PNG, JPG, or WebP."}, status_code=400)

    _sess_set(
        session_id,
        status="uploaded",
        stage="uploaded",
        created_at=time.time(),
        quality_flags=[],
        finalized=False,
        processing=False,
        processed_available=False,
        is_svg=is_svg,
        active_version="",
        selected=False,
        error="",
    )

    return {
        "status": "ok",
        "session_id": session_id,
        "preview_url": f"/preview/{session_id}?version=original",
        "preview_original_url": f"/preview/{session_id}?version=original",
        "preview_processed_url": f"/preview/{session_id}?version=processed",
        "finalize_url": f"/finalize/{session_id}",
        "final_image_url": f"/final-file/{session_id}",
        "status_url": f"/status/{session_id}",
        "processed_available": False,
        "is_svg": is_svg,
        "active_version": "",
        "selected": False,
    }


@app.post("/process/{session_id}")
def process_session(session_id: str):
    if not _session_exists(session_id):
        return JSONResponse({"error": "Not found"}, status_code=404)

    s = _sess_get(session_id)
    if s.get("is_svg"):
        return JSONResponse({"error": "SVG artwork already has transparency; AI cleanup is disabled."}, status_code=409)
    if s.get("processing"):
        return {"status": "ok", "session_id": session_id, "processing": True, "cached": False}

    if _processed_exists(session_id):
        _write_active_files(session_id, "processed")
        _sess_set(
            session_id,
            status="ready",
            stage="ready",
            processing=False,
            processed_available=True,
            active_version="processed",
            selected=True,
            error="",
        )
        return {
            "status": "ok",
            "session_id": session_id,
            "processing": False,
            "cached": True,
            "active_version": "processed",
            "processed_available": True,
        }

    t = threading.Thread(target=_process_session_ai, args=(session_id,), daemon=True)
    t.start()

    return {
        "status": "ok",
        "session_id": session_id,
        "processing": True,
        "cached": False,
    }


@app.post("/set-active/{session_id}")
def set_active_version(session_id: str, version: str = Query(...)):
    if not _session_exists(session_id):
        return JSONResponse({"error": "Not found"}, status_code=404)

    version = (version or "").strip().lower()
    if version not in ("original", "processed"):
        return JSONResponse({"error": "Invalid version"}, status_code=400)

    if version == "processed" and not _processed_exists(session_id):
        return JSONResponse({"error": "Processed image not available yet"}, status_code=409)

    try:
        _write_active_files(session_id, version)
        _sess_set(
            session_id,
            active_version=version,
            selected=True,
            status="ready" if version == "processed" else "uploaded",
            stage="ready" if version == "processed" else "uploaded",
            error="",
        )
        return {
            "status": "ok",
            "session_id": session_id,
            "active_version": version,
            "selected": True,
            "processed_available": _processed_exists(session_id),
            "preview_url": f"/preview/{session_id}?version={version}",
        }
    except FileNotFoundError:
        return JSONResponse({"error": "Version not found"}, status_code=404)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/preview/{session_id}")
def get_preview(session_id: str, version: str = Query("active")):
    if not _session_exists(session_id):
        return JSONResponse({"error": "Not found"}, status_code=404)

    version = (version or "active").strip().lower()
    p = _paths(session_id)

    try:
        if version == "original":
            path = p["orig_preview"]
            if not path.exists():
                return JSONResponse({"error": "Not found"}, status_code=404)
            return Response(content=path.read_bytes(), media_type="image/png")

        if version == "processed":
            path = p["ai_preview"]
            if not path.exists():
                return JSONResponse({"error": "Not found"}, status_code=404)
            return Response(content=path.read_bytes(), media_type="image/png")

        s = _sess_get(session_id)
        active_version = s.get("active_version", "")
        if active_version == "processed" and p["ai_preview"].exists():
            return Response(content=p["ai_preview"].read_bytes(), media_type="image/png")
        return Response(content=p["orig_preview"].read_bytes(), media_type="image/png")

    except Exception:
        return JSONResponse({"error": "Not found"}, status_code=404)


@app.get("/finalize/{session_id}")
def finalize_get(session_id: str):
    p = _paths(session_id)
    s = _sess_get(session_id)
    version = s.get("active_version", "")

    if version == "processed" and p["ai_curr"].exists():
        return Response(content=p["ai_curr"].read_bytes(), media_type="image/png")
    if p["orig_curr"].exists():
        return Response(content=p["orig_curr"].read_bytes(), media_type="image/png")
    return JSONResponse({"error": "Not found"}, status_code=404)


@app.post("/finalize/{session_id}")
def finalize_post(session_id: str):
    try:
        result = _finalize_session_image(session_id)
        return result
    except FileNotFoundError:
        return JSONResponse({"error": "Not found"}, status_code=404)
    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/upload-to-files/{session_id}")
async def upload_to_files(session_id: str):
    """
    Upload the finalized PNG for this session to Shopify Files via
    Printful_Automation's /editor/pro-shirt/bc3413/upload-logo proxy endpoint.
    Returns {"cdn_url": "https://cdn.shopify.com/..."}.

    Requires env var PRINTFUL_AUTOMATION_URL (e.g. https://printful-automation.up.railway.app)
    and EDITOR_SECRET to be set.
    """
    if not _session_exists(session_id):
        return JSONResponse({"error": "Not found"}, status_code=404)

    s = _sess_get(session_id)
    if not s.get("finalized"):
        return JSONResponse({"error": "Session not finalized — call /finalize first"}, status_code=409)

    p = _paths(session_id)
    if p["final"].exists():
        final_file_path = p["final"]
    elif p["curr"].exists():
        final_file_path = p["curr"]
    else:
        final_file_path = None

    if not final_file_path:
        return JSONResponse({"error": "Final PNG not found on disk"}, status_code=404)

    try:
        png_bytes = final_file_path.read_bytes()
        filename = f"logo_{session_id[:8]}.png"

        resp = requests.post(
            f"{PRINTFUL_AUTOMATION_URL}/editor/pro-shirt/bc3413/upload-logo",
            params={"secret": EDITOR_SECRET},
            files={"file": (filename, png_bytes, "image/png")},
            timeout=120,
        )

        if resp.status_code != 200:
            return JSONResponse(
                {"error": f"upload-logo proxy failed: HTTP {resp.status_code}: {resp.text[:300]}"},
                status_code=502,
            )

        data = resp.json()
        cdn_url = data.get("cdn_url") or ""
        if not cdn_url:
            return JSONResponse({"error": "No cdn_url in upload-logo response"}, status_code=502)

        _sess_set(session_id, cdn_url=cdn_url)

        return {"status": "ok", "cdn_url": cdn_url}

    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/final-file/{session_id}")
def final_file(session_id: str):
    p = _paths(session_id)
    if p["final"].exists():
        return Response(content=p["final"].read_bytes(), media_type="image/png")

    s = _sess_get(session_id)
    active_version = s.get("active_version", "")
    if active_version == "processed" and p["ai_curr"].exists():
        return Response(content=p["ai_curr"].read_bytes(), media_type="image/png")
    if p["orig_curr"].exists():
        return Response(content=p["orig_curr"].read_bytes(), media_type="image/png")

    return JSONResponse({"error": "Not found"}, status_code=404)


# ----------------------------
# Provisioning runner
# ----------------------------
def _summarize_provision_error(stderr: str) -> str:
    """The one line worth reading out of a provision traceback.

    Shopify reports schema problems as a JSON blob nested inside a RuntimeError,
    so the exception line alone says "Shopify GraphQL errors:" and nothing
    useful. Pulling the first message out of that blob is the difference between
    a log you can act on and one you have to decode.
    """
    text = stderr or ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return ""

    headline = ""
    for line in reversed(lines):
        if re.match(r"^[A-Za-z_][A-Za-z0-9_.]*(Error|Exception)\b", line):
            headline = line
            break
    if not headline:
        headline = lines[-1]

    # Where it broke. The deepest frame is usually a generic helper, so name its
    # caller too — "collection_update_smart" says what was being attempted in a
    # way "shopify_graphql" never does.
    app_frames = []
    for line in lines:
        m = re.match(r'^File "([^"]+)", line (\d+), in (\S+)', line)
        if m and "/app/" in m.group(1):
            app_frames.append(f"{m.group(3)}:{m.group(2)}")
    frame = " -> ".join(app_frames[-2:])

    detail = " | ".join(dict.fromkeys(re.findall(r'"message":\s*"([^"]+)"', text)))
    parts = [p for p in (headline, detail, frame) if p]
    return " — ".join(parts)[:600]


def _run_shopify_provision_job(
    job_id: str,
    storefront_name: str,
    storefront_handle: str,
    owner_customer_id: str,
    type_of_store: Optional[str],
    primary_color: Optional[str],
    main_session_id: str,
    secondary_session_id: Optional[str],
    placement_profile: Optional[Dict[str, Any]] = None,
    dashboard_creator_id: str = "",
):
    _job_set(job_id, status="running", started_at=time.time())

    if not PROVISION_SCRIPT.exists():
        _job_set(job_id, status="failed", error=f"Provision script not found: {PROVISION_SCRIPT}")
        return

    cmd = [
        "python",
        str(PROVISION_SCRIPT),
        "--name",
        storefront_name,
        "--handle",
        storefront_handle,
        "--owner_customer_id",
        owner_customer_id,
        "--main_session_id",
        main_session_id,
        "--uploads_dir",
        str(UPLOAD_DIR),
    ]

    if secondary_session_id:
        cmd += ["--secondary_session_id", secondary_session_id]
    if type_of_store:
        cmd += ["--type_of_store", type_of_store]
    if primary_color:
        cmd += ["--primary_color", primary_color]
    if placement_profile:
        cmd += ["--placement_profile", json.dumps(placement_profile, separators=(",", ":"))]

    print("🚀 Provision cmd:", " ".join(cmd))

    # A per-attempt correlation code travels only in the child environment,
    # never in the public job status, logged command, or provision result.
    source = _job_get(job_id).get("source")
    correlation = secrets.token_hex(16) if source in ("signed_storefront", "anonymous_demo") else ""
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env={**os.environ, "SS_INTRO_CORRELATION": correlation},
            timeout=900,
        )

        stdout = proc.stdout or ""
        stderr = proc.stderr or ""

        if stdout.strip():
            print("📄 Provision stdout:\n", stdout[-12000:])
        if stderr.strip():
            print("🧯 Provision stderr:\n", stderr[-12000:])

        if proc.returncode != 0:
            # Lead with the one line worth reading. Two multi-thousand-character
            # blocks land interleaved in the platform log, so a raw traceback is
            # effectively unreadable and it is not obvious the run even failed.
            summary = _summarize_provision_error(stderr) or f"exit {proc.returncode}"
            print(f"❌ PROVISION FAILED — {summary}", flush=True)
            print(f"❌ No build was triggered. Store was NOT created or updated.", flush=True)
            _job_set(
                job_id,
                status="failed",
                finished_at=time.time(),
                error=f"Provision failed (exit {proc.returncode}): {summary}",
                stdout=stdout[-12000:],
                stderr=stderr[-12000:],
            )
            return

        # Do not block build acceptance, email delivery or store readiness.
        if _sess_get(main_session_id).get("is_svg"):
            threading.Thread(target=_save_editable_copy,
                             args=(storefront_handle.strip(), main_session_id), daemon=True).start()

        # Use the long-lived uploader process. The provisioner exits immediately.
        try:
            from build_notice import enqueue_build_notice
            enqueue_build_notice(source, storefront_handle.strip(), stdout, correlation, NOTIFY_EMAIL)
        except Exception:
            print("[build-notice] could not enqueue", flush=True)

        # The founder can track a claimable store without consuming its
        # first customer ownership slot. Provisioning already creates the
        # collection/metaobject and queues the garment build before returning.
        if dashboard_creator_id:
            try:
                _customer_add_tags(
                    _ensure_gid_customer(dashboard_creator_id),
                    [f"storefront-admin--{storefront_handle.strip()}",
                     f"storefront-member--{storefront_handle.strip()}"],
                )
            except Exception as exc:
                print(f"⚠️ Store provisioned but creator dashboard tagging failed: {exc}", flush=True)
                _job_set(job_id, dashboard_tag_error="Could not add creator dashboard tags")

        _job_set(
            job_id,
            status="succeeded",
            finished_at=time.time(),
            stdout=stdout[-12000:],
            stderr=stderr[-12000:],
        )

    except subprocess.TimeoutExpired:
        _job_set(job_id, status="failed", finished_at=time.time(), error="Provision timed out")
    except Exception as e:
        _job_set(job_id, status="failed", finished_at=time.time(), error=str(e))


# ----------------------------
# Shopify Provisioning Endpoint
# ----------------------------
@app.post("/api/storefront-request")
async def storefront_request(
    request: Request,
    customer_id: str = Form(""),
    customer_email: str = Form(...),
    storefront_name: str = Form(...),
    storefront_handle: str = Form(...),
    org_type: str = Form(None),
    military_branch: str = Form(None),
    sport_type: str = Form(None),
    type_of_store_direct: Optional[str] = Form(None),
    primary_color: Optional[str] = Form(None),
    main_session_id: Optional[str] = Form(None),
    secondary_session_id: Optional[str] = Form(None),
    storefront_logo_file: Optional[UploadFile] = File(None),
    storefront_logo_secondary: Optional[UploadFile] = File(None),
    claimable: bool = Form(False),
):
    if not storefront_name.strip():
        return JSONResponse({"error": "storefront_name is required"}, status_code=400)
    if not storefront_handle.strip():
        return JSONResponse({"error": "storefront_handle is required"}, status_code=400)
    customer_id = (customer_id or "").strip()
    # Preserve the submission path even when the founder creates a claimable store.
    submission_source = "claimable_api" if claimable else "signed_storefront"
    dashboard_creator_id = ""
    if claimable:
        denied = _require_admin_secret(request)
        if denied is not None:
            return denied
        owner_customer_id = ""
    else:
        if not customer_id:
            return JSONResponse({"error": "customer_id is required"}, status_code=400)
        owner_customer_id = customer_id.split("/")[-1].strip()
        # The usual form is also the founder's build-for-someone form. His
        # global management access must not consume the first CUSTOMER claim.
        # Resolve the creator's existing role on Shopify; do not accept a
        # browser-supplied role or weaken the explicit claimable API above.
        try:
            creator_tags = _get_customer_tags(_ensure_gid_customer(owner_customer_id))
            if creator_tags is None:
                return JSONResponse({"error": "Customer not found"}, status_code=404)
            if _is_platform_operator(creator_tags):
                # Never turn an existing customer store into an unclaimed one
                # when the operator submits a duplicate name/handle.
                if _get_custom_shop(storefront_handle.strip()) is not None:
                    return JSONResponse(
                        {"error": "A store already uses this handle. Choose a different store name to build a new store."},
                        status_code=409,
                    )
                dashboard_creator_id = owner_customer_id
                owner_customer_id = ""
                claimable = True
        except Exception:
            # Do not guess ownership when Shopify is unavailable. Retrying
            # here is safe: no upload/provisioning job has been started yet.
            return JSONResponse(
                {"error": "Could not verify store ownership. Please try again."},
                status_code=502,
            )
    # type_of_store_direct is the pre-computed slug from the hidden field added by the Shopify form.
    # Use it when present; otherwise derive the slug from org_type + sub-field.
    if type_of_store_direct and type_of_store_direct.strip():
        type_of_store = type_of_store_direct.strip()
    elif (org_type or "").strip() == "Sports Team":
        type_of_store = (sport_type or "").strip() or None
    elif (org_type or "").strip() == "Military Unit":
        type_of_store = (military_branch or "").strip() or None
    else:
        type_of_store = (org_type or "").strip() or None
    primary_color_norm = (primary_color or "").strip() or "No preference"
    print("🎨 primary_color received:", repr(primary_color), "-> normalized:", repr(primary_color_norm))

    if not main_session_id:
        if not storefront_logo_file:
            return JSONResponse({"error": "main_session_id or storefront_logo_file required"}, status_code=400)

        try:
            main_bytes = await _read_upload_limited(storefront_logo_file, MAX_UPLOAD_BYTES)
            if not main_bytes:
                return JSONResponse({"error": "Main logo upload was empty"}, status_code=400)
            img_main = _pil_open_safe(main_bytes)
        except ValueError as e:
            if str(e) == "too_large":
                return JSONResponse({"error": f"File too large (max {MAX_UPLOAD_MB}MB)"}, status_code=413)
            if str(e) == "too_many_pixels":
                return JSONResponse({"error": "Image resolution too large. Please upload a smaller image."}, status_code=413)
            return JSONResponse({"error": "Main logo is not a valid image"}, status_code=400)

        main_session_id = str(uuid.uuid4())
        mp = _paths(main_session_id)
        _save_png(img_main, mp["orig_master"])
        _build_original_assets(main_session_id)
        _write_active_files(main_session_id, "original")

        _sess_set(
            main_session_id,
            status="uploaded",
            stage="uploaded",
            created_at=time.time(),
            quality_flags=[],
            finalized=False,
            processing=False,
            processed_available=False,
            active_version="original",
            selected=True,
            error="",
        )

        if storefront_logo_secondary:
            try:
                if not (storefront_logo_secondary.filename or "").strip():
                    raise ValueError("empty_part")

                ct = (storefront_logo_secondary.content_type or "").lower()
                if ct and not ct.startswith("image/"):
                    raise ValueError("not_image_content_type")

                sec_bytes = await _read_upload_limited(storefront_logo_secondary, MAX_UPLOAD_BYTES)
                if not sec_bytes:
                    raise ValueError("empty_bytes")

                img_sec = _pil_open_safe(sec_bytes)

                secondary_session_id = str(uuid.uuid4())
                sp = _paths(secondary_session_id)

                _save_png(img_sec, sp["orig_master"])
                _build_original_assets(secondary_session_id)
                _write_active_files(secondary_session_id, "original")

                _sess_set(
                    secondary_session_id,
                    status="uploaded",
                    stage="uploaded",
                    created_at=time.time(),
                    quality_flags=[],
                    finalized=False,
                    processing=False,
                    processed_available=False,
                    active_version="original",
                    selected=True,
                    error="",
                )

            except Exception as e:
                print("⚠️ Secondary logo skipped:", str(e))
                secondary_session_id = None

    job_id = str(uuid.uuid4())
    _job_set(
        job_id,
        status="queued",
        source=submission_source,
        storefront_name=storefront_name,
        storefront_handle=storefront_handle,
        owner_customer_id=owner_customer_id,
        main_session_id=main_session_id,
        secondary_session_id=secondary_session_id,
        customer_email=customer_email,
        claimable=claimable,
        primary_color=primary_color_norm,
        created_at=time.time(),
    )

    t = threading.Thread(
        target=_run_shopify_provision_job,
        args=(
            job_id,
            storefront_name,
            storefront_handle,
            owner_customer_id,
            type_of_store,
            primary_color_norm,
            main_session_id,
            secondary_session_id,
        ),
        kwargs={"dashboard_creator_id": dashboard_creator_id} if dashboard_creator_id else {},
        daemon=True,
    )
    t.start()

    return {"status": "ok", "job_id": job_id}


@app.get("/api/job/{job_id}")
def job_status(job_id: str):
    j = _job_get(job_id)
    if not j:
        return JSONResponse({"error": "Job not found"}, status_code=404)
    return j


@app.get("/admin/job/{job_id}")
def admin_job_status(job_id: str):
    """Admin-accessible job status endpoint. Returns status, log, and error fields."""
    j = _job_get(job_id)
    if not j:
        return JSONResponse({"error": "Job not found"}, status_code=404)
    return {"status": j.get("status"), "log": j.get("log", []), "error": j.get("error")}


# ----------------------------
# Deprovision (nuke) runner
# ----------------------------
def _run_shopify_deprovision_job(job_id: str, handle: str):
    _job_set(job_id, status="running", started_at=time.time())

    # Defense-in-depth: re-check for an active fundraiser before shelling out.
    # This guards against a race where the route check passed but the fundraiser
    # was launched in the tiny window before the background thread ran, and also
    # ensures a direct call (not through the route) cannot bypass the guard.
    try:
        fr_check = _fr_get_state(handle)
        if fr_check.get("enabled"):
            print(
                f"🛑 [deprovision] Aborting job {job_id} for {handle!r}: "
                f"fundraiser is still active. Stop it before nuking."
            )
            _job_set(
                job_id,
                status="error",
                finished_at=time.time(),
                error="Active fundraiser detected — nuke aborted. Stop the fundraiser first.",
            )
            return
    except Exception as e:
        # If the check itself fails, log and continue rather than silently abort
        # a legitimate nuke (the route guard already ran).
        print(f"[deprovision] fundraiser pre-check warning for {handle}: {e}")

    if not DEPROVISION_SCRIPT.exists():
        _job_set(job_id, status="error", error=f"Deprovision script not found: {DEPROVISION_SCRIPT}")
        return

    cmd = ["python", str(DEPROVISION_SCRIPT), "--handle", handle]
    print("💣 Deprovision cmd:", " ".join(cmd))

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=os.environ.copy(),
            timeout=DEPROVISION_TIMEOUT,
        )

        stdout = proc.stdout or ""
        stderr = proc.stderr or ""

        # Parse log lines from stdout
        log_lines = [ln for ln in stdout.splitlines() if ln.strip()]

        if stdout.strip():
            print("📄 Deprovision stdout:\n", stdout[-12000:])
        if stderr.strip():
            print("🧯 Deprovision stderr:\n", stderr[-12000:])

        if proc.returncode != 0:
            _job_set(
                job_id,
                status="error",
                finished_at=time.time(),
                error=f"Deprovision failed (exit {proc.returncode})",
                log=log_lines,
                stdout=stdout[-12000:],
                stderr=stderr[-12000:],
            )
            return

        _job_set(
            job_id,
            status="done",
            finished_at=time.time(),
            log=log_lines,
            stdout=stdout[-12000:],
            stderr=stderr[-12000:],
        )

    except subprocess.TimeoutExpired:
        _job_set(job_id, status="error", finished_at=time.time(), error="Deprovision timed out", log=[])
    except Exception as e:
        _job_set(job_id, status="error", finished_at=time.time(), error=str(e), log=[])


# ----------------------------
# Storefront: Leave + Nuke
# ----------------------------
@app.post("/api/storefront/{handle}/leave")
async def storefront_leave(handle: str, request: Request):
    """
    Member self-removal from a store.
    Body JSON: {"customer_id": "<id>"}
    Returns 403 if the customer is also an admin (must nuke instead).
    Returns 200 {"ok": true} on success.

    Auth: requires X-Admin-Secret. Reached only through the Printful_Automation
    relay, which verifies the App Proxy signature and injects the VERIFIED
    logged-in customer id — so the customer_id here is trusted and a caller can
    only remove themselves, not an arbitrary member by guessing their id.
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    body = {}
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Request body must be JSON"}, status_code=400)

    customer_id = (body.get("customer_id") or "").strip()
    if not customer_id:
        return JSONResponse({"error": "customer_id is required"}, status_code=400)

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    customer_gid = _ensure_gid_customer(customer_id)
    admin_tag = f"storefront-admin--{handle}"
    member_tag = f"storefront-member--{handle}"

    try:
        tags = _get_customer_tags(customer_gid)
    except Exception as e:
        return JSONResponse({"error": f"Failed to fetch customer tags: {e}"}, status_code=502)

    if tags is None:
        return JSONResponse({"error": "Customer not found"}, status_code=404)

    if admin_tag in tags:
        return JSONResponse(
            {"error": "Admins cannot leave a store — use the nuke endpoint instead"},
            status_code=403,
        )

    if member_tag not in tags:
        return JSONResponse({"error": "Customer is not a member of this store"}, status_code=404)

    try:
        _customer_remove_tag(customer_gid, member_tag)
    except Exception as e:
        return JSONResponse({"error": f"Failed to remove member tag: {e}"}, status_code=502)

    return {"ok": True}


@app.post("/api/storefront/{handle}/join")
async def storefront_join(handle: str, request: Request):
    """
    Verified self-join for a store.
    Body JSON: {"customer_id": "<id>"}
    Returns 200 {"ok": true} on success.

    Auth: requires X-Admin-Secret. Reached only through the Printful_Automation
    relay, which verifies the App Proxy signature and injects the VERIFIED
    logged-in customer id — so the customer_id here is trusted.
    Normal owner-backed stores grant MEMBER access exactly as before. An
    explicitly ownerless outreach store is claimable: Shopify's compare-and-set
    metafield operation selects exactly one first claimant, who receives ADMIN
    and MEMBER access. Later joiners receive MEMBER access only.
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        print(f"[join] DENIED (bad/missing X-Admin-Secret) handle={handle!r}")
        return denied

    body = {}
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Request body must be JSON"}, status_code=400)

    customer_id = (body.get("customer_id") or "").strip()
    if not customer_id:
        return JSONResponse({"error": "customer_id is required"}, status_code=400)

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    customer_id = _normalize_customer_id(customer_id)
    print(f"[join] handle={handle!r} customer_id={customer_id!r}")

    customer_gid = _ensure_gid_customer(customer_id)
    member_tag = f"storefront-member--{handle}"
    admin_tag = f"storefront-admin--{handle}"

    try:
        tags = _get_customer_tags(customer_gid)
    except Exception as e:
        print(f"[join] FAILED to fetch tags handle={handle!r} gid={customer_gid!r}: {e}")
        return JSONResponse({"error": f"Failed to fetch customer tags: {e}"}, status_code=502)

    if tags is None:
        print(f"[join] customer not found gid={customer_gid!r}")
        return JSONResponse({"error": "Customer not found"}, status_code=404)

    platform_operator = _is_platform_operator(tags)

    with _store_claim_lock(handle):
        try:
            custom_shop = _get_custom_shop(handle)
        except Exception as e:
            print(f"[join] FAILED to load store handle={handle!r}: {e}")
            return JSONResponse({"error": f"Failed to load store: {e}"}, status_code=502)

        if custom_shop is None:
            return JSONResponse({"error": "Store not found"}, status_code=404)

        if platform_operator:
            # Global management access must not consume the first customer's
            # claim or record an operator inspection as a customer conversion.
            return {
                "ok": True,
                "role": "admin",
                "claimed_admin": False,
                "already_member": member_tag in tags,
                "already_admin": True,
                "member_tag": member_tag if member_tag in tags else None,
                "admin_tag": admin_tag if admin_tag in tags else None,
                "platform_operator": True,
            }

        fields = custom_shop["fields"]
        owner_id = _normalize_store_owner(fields.get("owner_customer_id") or "")
        collection_gid = (fields.get("collection_gid") or "").strip()
        if not owner_id and initial_build_pending(fields):
            return JSONResponse({"error": "Store is not ready to be claimed"}, status_code=409)
        claimed_admin = False

        if owner_id:
            # Preserve the existing member-only join behavior for normal stores.
            # A claim marker exists only on outreach stores, and lets a retry
            # repair missing admin tags after a partial first-claim failure.
            claimed_admin = admin_tag in tags
            if owner_id == customer_id and collection_gid:
                try:
                    claimed_admin = (
                        _get_collection_claim_owner(collection_gid) == customer_id
                        or claimed_admin
                    )
                except Exception as e:
                    print(f"[join] claim-marker lookup warning handle={handle!r}: {e}")
        else:
            if not collection_gid:
                return JSONResponse(
                    {"error": "Store is not ready to be claimed"},
                    status_code=409,
                )
            try:
                claim_owner_id = _get_collection_claim_owner(collection_gid)
                if not claim_owner_id:
                    won_claim = _try_create_collection_claim(collection_gid, customer_id)
                    claim_owner_id = customer_id if won_claim else _get_collection_claim_owner(collection_gid)
                if not claim_owner_id:
                    raise RuntimeError("Claim marker was not available after claim attempt")

                from anonymous_lifecycle import is_deletion_claim
                if is_deletion_claim(claim_owner_id):
                    return JSONResponse(
                        {"error": "This unclaimed preview has expired and is being removed. Please start a new store.", "code": "preview_expired"},
                        status_code=410,
                    )

                claimed_admin = claim_owner_id == customer_id
                # Keep the public custom_shop owner field in sync with the
                # atomic collection marker. Retried requests safely repair a
                # partial failure from an earlier attempt.
                _set_custom_shop_owner(custom_shop["id"], claim_owner_id)
            except Exception as e:
                print(f"[join] FAILED claim handle={handle!r} gid={customer_gid!r}: {e}")
                return JSONResponse({"error": f"Failed to claim store: {e}"}, status_code=502)

        try:
            access_tags = [member_tag]
            if claimed_admin:
                access_tags.insert(0, admin_tag)
            _customer_add_tags(customer_gid, access_tags)
        except Exception as e:
            role = "admin/member" if claimed_admin else "member"
            print(f"[join] FAILED to add {role} tags handle={handle!r} gid={customer_gid!r}: {e}")
            return JSONResponse({"error": f"Failed to grant store access: {e}"}, status_code=502)

    # Report the access that now exists, not only the stale pre-mutation tag
    # snapshot read at the start of the request.
    already_member = True
    already_admin = claimed_admin or admin_tag in tags
    role = "admin" if claimed_admin else "member"
    if claimed_admin:
        # Outreach/demo bookkeeping is additive and must never turn a
        # successful atomic Shopify claim into a failed join response.
        try:
            from prospect_demo import mark_claimed

            mark_claimed(__import__(__name__), handle, customer_id)
        except Exception as e:
            print(f"[join] prospect-demo claim tracking warning handle={handle!r}: {e}")
    print(f"[join] SUCCESS role={role} handle={handle!r} gid={customer_gid!r}")
    return {
        "ok": True,
        "role": role,
        "claimed_admin": claimed_admin,
        "already_member": already_member,
        "already_admin": already_admin,
        "member_tag": member_tag,
        "admin_tag": admin_tag if claimed_admin else None,
        "platform_operator": platform_operator,
    }


@app.post("/api/storefront/{handle}/nuke")
async def storefront_nuke(handle: str, request: Request):
    """
    Admin-only store nuke (destructive). Runs as a background job.

    Authorization (required):
      - Send header  X-Admin-Secret: <ADMIN_SECRET>.
      A request without it is rejected with 401.

    Legitimate storefront-admin / super-admin nukes arrive through the
    Printful_Automation App Proxy relay, which verifies the Shopify proxy
    signature + the customer's admin tag server-side, then forwards here with
    the private ADMIN_SECRET. The relay is the only authorized initiator.

    Fundraiser guard:
      - Returns 409 if the store has an active fundraiser (enabled=true).
        The fundraiser must be stopped before nuking.
      - Returns 409 if the store has unpaid ledger rows.
        Payouts must be settled before nuking.
      - Super-admin force override: send {"force": true} in the body AND the
        request must carry a super-admin signal (X-SS-Superadmin: 1 or a
        matching id in FUNDRAISING_SUPERADMIN_CUSTOMER_IDS). Force nukes are
        logged loudly so they are always auditable.

    Returns {"job_id": "<uuid>"}; poll GET /api/job/{job_id} for status + log lines.
    """
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}  # Empty body is fine — the relay sends no body

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    customer_id = (body.get("customer_id") or "").strip()

    # Authorization — require a valid X-Admin-Secret header.
    #
    # The previous "customer_id in body holds the admin tag" path was removed: it
    # trusted an unverified customer_id, so anyone who knew a store-admin's numeric
    # customer id could nuke that store with a direct call, bypassing the App Proxy
    # signature. Store-admin nukes now go through the relay (which proves identity
    # via the proxy signature) and reach here with the private admin secret.
    if _require_admin_secret(request) is not None:
        return JSONResponse(
            {"error": "Unauthorized: a valid admin secret is required to nuke a store"},
            status_code=401,
        )

    # ── Fundraiser guard ─────────────────────────────────────────────────────
    # Do NOT deprovision a store that has an active fundraiser or unpaid ledger
    # rows — money could still be owed.  A super-admin can force-override with
    # {"force": true} in the body; this is logged loudly for auditability.
    force = bool(body.get("force"))
    try:
        fr_state = _fr_get_state(handle)
    except Exception as e:
        print(f"[nuke] could not load fundraiser state for {handle}: {e}")
        fr_state = {}

    if fr_state.get("enabled"):
        if force and _fr_caller_is_superadmin(request):
            print(
                f"⚠️ [nuke] SUPER-ADMIN FORCE NUKE for {handle!r} — "
                f"fundraiser is ACTIVE (force=True). Proceeding."
            )
        else:
            return JSONResponse(
                {"error": "This store has an active fundraiser. Stop the fundraiser before deleting the store."},
                status_code=409,
            )
    elif any(not r.get("paid") for r in (fr_state.get("ledger") or [])):
        if force and _fr_caller_is_superadmin(request):
            print(
                f"⚠️ [nuke] SUPER-ADMIN FORCE NUKE for {handle!r} — "
                f"store has UNPAID ledger rows (force=True). Proceeding."
            )
        else:
            return JSONResponse(
                {"error": "This store has unpaid fundraiser payouts in the ledger. Settle payouts before deleting the store."},
                status_code=409,
            )

    job_id = str(uuid.uuid4())
    _job_set(
        job_id,
        status="running",
        handle=handle,
        customer_id=customer_id,
        created_at=time.time(),
        log=[],
    )

    t = threading.Thread(
        target=_run_shopify_deprovision_job,
        args=(job_id, handle),
        daemon=True,
    )
    t.start()

    return {"job_id": job_id}


# ----------------------------
# Fundraising — metaobject persistence (type: store_fundraising)
# ----------------------------
# One singleton metaobject per store, keyed by the store handle. The full
# wizard/launch state is stored as a single JSON blob in the `data` field. This
# is deliberately schemaless (like global_pricing's `prices` field) so partial
# drafts — empty goal, empty end date, Stripe connected but not launched — all
# round-trip without per-field type validation headaches.
#
# Reached only through the Printful_Automation relay, which verifies the App
# Proxy signature + admin tag and injects X-Admin-Secret. We re-check the secret
# here so a direct call without it is rejected.
_FR_METAOBJECT_TYPE = "store_fundraising"

# Platform fee added on top of the fundraising amount on launch.
# Defined once here so both the POST handler and _fr_sync_pricing stay in sync.
_FR_PLATFORM_FEE = 1

# The bounds the wizard advertises ("$1–$8 range", "Max 1 year from today").
# Enforced server-side too — see the validation in fundraising_post.
_FR_MIN_AMOUNT = 1
_FR_MAX_AMOUNT = 8
_FR_MAX_END_DATE_DAYS = 366

# Fields the client is allowed to set. Anything else in the body is ignored so a
# caller can't write arbitrary keys into the metaobject.
_FR_ALLOWED_FIELDS = (
    "cause_name", "amount", "goal", "end_date", "show_bar",
    "setup_step",
)
# stripe_account_id and stripe_connected are intentionally excluded — they are
# server-managed truth written ONLY by fundraising_stripe_connect /
# fundraising_stripe_status. A browser POST body cannot overwrite them.

# Fields returned to the browser by fundraising_get(). Internal tracking data
# (base_prices, ledger, markup_add, total_paid_out) is never sent to the client.
_FR_PUBLIC_FIELDS = frozenset({
    "ok", "enabled", "cause_name", "amount", "goal", "end_date", "show_bar",
    "total_raised", "stripe_account_id", "stripe_connected", "setup_step",
    "pricing_status", "pricing_error", "pricing_updated_at",
    "created_at", "updated_at",
    "owner_customer_id", "owner_email",
})

# ----------------------------
# Fundraising — owner / super-admin enforcement
# ----------------------------
# Comma-separated list of numeric Shopify customer IDs that are always allowed
# to manage any fundraiser (the platform founder / support team).
# Example: FUNDRAISING_SUPERADMIN_CUSTOMER_IDS=12345,67890
_FR_SUPERADMIN_IDS: frozenset = frozenset(
    cid.strip()
    for cid in os.getenv("FUNDRAISING_SUPERADMIN_CUSTOMER_IDS", "").split(",")
    if cid.strip()
)


def _fr_normalize_customer_id(raw: str) -> str:
    """Return the bare numeric id from a gid:// or plain numeric string."""
    return _normalize_customer_id(raw)


def _fr_caller_is_superadmin(request: Request) -> bool:
    """
    Returns True when the caller is a super-admin.

    Super-admin signals (checked in order):
    1. X-SS-Customer-Id header matches a numeric id in FUNDRAISING_SUPERADMIN_CUSTOMER_IDS.
    2. X-SS-Superadmin header is the literal string "1" (relay may set this for
       the platform founder — the relay must be behind _require_admin_secret).

    Both headers are ONLY honored when the request also passed _require_admin_secret,
    i.e. the call came through the authenticated relay.  Do not call this helper
    before that check.
    """
    caller_id = _fr_normalize_customer_id(request.headers.get("X-SS-Customer-Id", ""))
    if caller_id and caller_id in _FR_SUPERADMIN_IDS:
        return True
    if request.headers.get("X-SS-Superadmin", "").strip() == "1":
        return True
    return False


def _fr_require_owner(handle: str, request: Request, state: Dict[str, Any]) -> Optional[JSONResponse]:
    """
    Ownership gate for fundraiser mutations.

    Contract
    --------
    - Call ONLY after _require_admin_secret has already passed (so the relay
      has verified the App Proxy signature and the request is trusted).
    - Returns None when the caller is allowed to mutate; returns a 403
      JSONResponse otherwise.

    Allowed when ANY of:
    a) There is no owner yet (first launch — let through so owner can be stamped).
    b) Caller's X-SS-Customer-Id matches the stored owner_customer_id.
    c) Caller is a super-admin (FUNDRAISING_SUPERADMIN_CUSTOMER_IDS env var or
       X-SS-Superadmin: 1 header set by the relay for the platform founder).

    If an owner IS set and neither (b) nor (c) applies, deny with 403 and a
    message that names the rule clearly.  This ensures non-owner co-admins
    cannot mutate an owned fundraiser, but the platform founder can always
    intervene via the super-admin override.
    """
    owner_id = _fr_normalize_customer_id(state.get("owner_customer_id") or "")
    if not owner_id:
        # No owner yet — allow (owner will be stamped on launch by the caller).
        return None

    # Super-admin bypass.
    if _fr_caller_is_superadmin(request):
        return None

    # Owner match.
    caller_id = _fr_normalize_customer_id(request.headers.get("X-SS-Customer-Id", ""))
    if caller_id and caller_id == owner_id:
        return None

    return JSONResponse(
        {"ok": False, "error": "Only the fundraiser organizer can change this."},
        status_code=403,
    )


def _fr_get_owner_from_custom_shop(handle: str) -> str:
    """
    Fallback: read owner_customer_id from the store's custom_shop metaobject
    (set during provisioning).  Returns the bare numeric id string, or "".
    """
    try:
        metaobject_type = os.getenv("METAOBJECT_TYPE", "custom_shop").strip()
        q = """
        query GetCustomShop($handle: MetaobjectHandleInput!) {
          metaobjectByHandle(handle: $handle) {
            fields { key value }
          }
        }
        """
        data = _shopify_graphql(q, {"handle": {"type": metaobject_type, "handle": handle}})
        node = data.get("metaobjectByHandle")
        if not node:
            return ""
        fields = {f["key"]: f["value"] for f in (node.get("fields") or [])}
        raw = (fields.get("owner_customer_id") or "").strip()
        return _normalize_store_owner(raw)
    except Exception as e:
        print(f"[fundraising] could not read custom_shop owner for {handle}: {e}")
        return ""


def _fr_get_customer_email(customer_id: str) -> str:
    """
    Best-effort: return the email for a Shopify customer id.  Returns "" on any
    error so callers can proceed without the email.
    """
    try:
        gid = _ensure_gid_customer(customer_id)
        q = """
        query GetCustomerEmail($id: ID!) {
          customer(id: $id) { email }
        }
        """
        data = _shopify_graphql(q, {"id": gid})
        email = ((data.get("customer") or {}).get("email") or "").strip()
        return email
    except Exception as e:
        print(f"[fundraising] could not fetch email for customer {customer_id}: {e}")
        return ""


def _fr_desired_markup(state: Dict[str, Any]) -> int:
    """Dollar markup that should be applied given the current fundraiser state."""
    if not bool(state.get("enabled")):
        return 0
    return int(state.get("amount") or 0) + _FR_PLATFORM_FEE


def _fr_applied_markup(state: Dict[str, Any]) -> int:
    """Dollar markup currently recorded as applied in the state."""
    return int(state.get("markup_add") or 0)


# ----------------------------
# Fundraising — edit (merge-update) helpers
# ----------------------------
# The edit flow changes ONLY goal / end_date / show_bar on an already-active
# fundraiser. It never touches enabled, amount, cause, owner, Stripe, or raised
# totals, and it never reprices products. Field-name aliases are normalized here
# so the backend has one canonical data model regardless of frontend version.
_FR_EDIT_ALLOWED_FIELDS = ("goal", "end_date", "show_bar")


def _fr_is_edit_request(body: Dict[str, Any]) -> bool:
    """True when the POST body explicitly asks to edit an existing fundraiser
    (as opposed to launching a new one or stopping one)."""
    if str(body.get("action") or "").strip().lower() == "update":
        return True
    if str(body.get("mode") or "").strip().lower() == "edit":
        return True
    for flag in ("edit_existing", "edit_only", "update_existing"):
        if bool(body.get(flag)):
            return True
    return False


def _fr_normalize_edit_fields(body: Dict[str, Any]) -> Dict[str, Any]:
    """Extract the editable fields from a request body, accepting legacy aliases.

    Only keys actually present in the body are returned, so a partial edit never
    clobbers a field the caller did not send.
    """
    out: Dict[str, Any] = {}

    for k in ("goal", "fundraising_goal", "fundraiser_goal", "goal_amount"):
        if k in body and body[k] is not None:
            try:
                out["goal"] = int(float(body[k]))
            except (TypeError, ValueError):
                out["goal"] = 0
            break

    for k in ("end_date", "fundraiser_end_date", "fundraising_end_date", "endDate"):
        if k in body and body[k] is not None:
            out["end_date"] = str(body[k]).strip()
            break

    if "visibility" in body and body["visibility"] is not None:
        out["show_bar"] = str(body["visibility"]).strip().lower() == "public"
    else:
        for k in ("show_bar", "show_progress_bar", "public_progress", "display_progress"):
            if k in body and body[k] is not None:
                out["show_bar"] = bool(body[k])
                break

    return out


def _fr_days_left(end_date: str) -> Optional[int]:
    """Whole days remaining until end_date (YYYY-MM-DD or ISO), or None if unset."""
    end_date = (end_date or "").strip()
    if not end_date:
        return None
    d = None
    try:
        d = datetime.fromisoformat(end_date.replace("Z", "+00:00"))
    except ValueError:
        try:
            d = datetime.strptime(end_date[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    delta = d - datetime.now(timezone.utc)
    days = delta.days
    if delta.total_seconds() > 0 and days == 0:
        days = 1  # less than a day left still counts as 1 day
    return max(0, days)


# One writer per store at a time.
#
# Every fundraiser write is read-modify-write against a single JSON blob, and
# Shopify's metaobject upsert has no version to check, so two orders paid
# seconds apart both read the same state, both append their own row, and the
# second write erases the first. The contribution is gone with nothing logged.
#
# A process-local lock closes that for the case that actually happens — several
# webhooks landing on one instance at once. It is not a distributed lock; if
# this service is ever run multi-instance, the ledger needs to move out of the
# blob rather than gain a bigger lock here.
_FR_STATE_LOCKS: Dict[str, threading.Lock] = {}
_FR_LOCKS_GUARD = threading.Lock()


def _fr_lock(handle: str) -> threading.Lock:
    with _FR_LOCKS_GUARD:
        lock = _FR_STATE_LOCKS.get(handle)
        if lock is None:
            lock = threading.Lock()
            _FR_STATE_LOCKS[handle] = lock
        return lock


def _fr_campaign_ended(state: Dict[str, Any]) -> bool:
    """True when an active fundraiser is past the end date it advertised.

    Not built on _fr_days_left: that clamps to max(0, days) so a campaign can
    read "0 days left" forever and never look finished. It is right to clamp
    for display and wrong to reuse for a decision.

    The end date is inclusive, through 23:59:59 UTC. That is what the
    storefront progress bar counts down to, and a campaign must never close
    earlier than the day shoppers were shown.
    """
    if not state.get("enabled"):
        return False
    raw = (state.get("end_date") or "").strip()
    if not raw:
        return False
    try:
        end = datetime.strptime(raw[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return datetime.now(timezone.utc) > end + timedelta(days=1)


def _fr_validate_end_date(end_date: str) -> str:
    """Return an error message for an unusable end date, or "" if it's fine."""
    raw = (end_date or "").strip()
    if not raw:
        return ""
    try:
        d = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        try:
            d = datetime.strptime(raw[:10], "%Y-%m-%d")
        except Exception:
            return "End date must be a date (YYYY-MM-DD)."
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    days = (d - datetime.now(timezone.utc)).days
    if days > _FR_MAX_END_DATE_DAYS:
        return "End date cannot be more than a year from today."
    return ""


def _fr_log(action: str, handle: str, **fields: Any) -> None:
    """Structured one-line log for fundraiser actions (visible in Railway logs)."""
    try:
        parts = [f"action={action}", f"handle={handle}"]
        for k, v in fields.items():
            val = json.dumps(v) if isinstance(v, (dict, list)) else v
            parts.append(f"{k}={val}")
        print("[fundraising] " + " ".join(str(p) for p in parts))
    except Exception:
        pass


def _fr_public_view(state: Dict[str, Any]) -> Dict[str, Any]:
    """Build the normalized, client-facing fundraiser object from stored state.

    Guarantees a consistent shape: ok, enabled, active (mirror of enabled),
    cause_name, amount, goal, end_date, show_bar, total_raised, days_left, plus
    any other whitelisted public fields (Stripe status, pricing status, etc.).
    """
    out = {k: v for k, v in state.items() if k in _FR_PUBLIC_FIELDS}
    enabled = bool(state.get("enabled"))
    out["ok"] = True
    out["enabled"] = enabled
    out["active"] = enabled
    out["cause_name"] = state.get("cause_name") or ""
    out["amount"] = int(state.get("amount") or 0)
    out["goal"] = float(state.get("goal") or 0)
    out["end_date"] = state.get("end_date") or ""
    out["show_bar"] = bool(state.get("show_bar"))
    out["total_raised"] = float(state.get("total_raised") or 0)
    out["days_left"] = _fr_days_left(out["end_date"])
    return out


def _ensure_fundraising_definition() -> None:
    """Idempotently create the store_fundraising metaobject definition."""
    check = """
    query CheckFundraisingDef($type: String!) {
      metaobjectDefinitionByType(type: $type) { id }
    }
    """
    data = _shopify_graphql(check, {"type": _FR_METAOBJECT_TYPE})
    existing = data.get("metaobjectDefinitionByType") or {}
    if existing.get("id"):
        return

    create = """
    mutation CreateFundraisingDef($definition: MetaobjectDefinitionCreateInput!) {
      metaobjectDefinitionCreate(definition: $definition) {
        metaobjectDefinition { id }
        userErrors { field message code }
      }
    }
    """
    variables = {
        "definition": {
            "type": _FR_METAOBJECT_TYPE,
            "name": "Store Fundraising",
            # Storefront PUBLIC_READ so the public progress bar can read it later
            # via Liquid / the Storefront API without going through the relay.
            "access": {"storefront": "PUBLIC_READ"},
            "fieldDefinitions": [
                {"key": "data", "name": "Data", "type": "json", "required": False},
            ],
        }
    }
    res = _shopify_graphql(create, variables)
    errs = ((res.get("metaobjectDefinitionCreate") or {}).get("userErrors")) or []
    if errs:
        raise RuntimeError(f"metaobjectDefinitionCreate userErrors: {json.dumps(errs)}")


def _fr_get_state(handle: str) -> Dict[str, Any]:
    """Return the stored fundraising state dict for a store, or {} if none."""
    q = """
    query GetFundraising($handle: MetaobjectHandleInput!) {
      metaobjectByHandle(handle: $handle) {
        id
        fields { key value }
      }
    }
    """
    data = _shopify_graphql(q, {"handle": {"type": _FR_METAOBJECT_TYPE, "handle": handle}})
    node = data.get("metaobjectByHandle")
    if not node:
        return {}
    fields = {f["key"]: f["value"] for f in (node.get("fields") or [])}
    raw = fields.get("data")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _fr_set_state(handle: str, state: Dict[str, Any]) -> None:
    """Upsert the fundraising metaobject for a store with the given state dict."""
    m = """
    mutation UpsertFundraising($handle: MetaobjectHandleInput!, $metaobject: MetaobjectUpsertInput!) {
      metaobjectUpsert(handle: $handle, metaobject: $metaobject) {
        metaobject { id handle }
        userErrors { field message code }
      }
    }
    """
    variables = {
        "handle": {"type": _FR_METAOBJECT_TYPE, "handle": handle},
        "metaobject": {"fields": [{"key": "data", "value": json.dumps(state)}]},
    }
    res = _shopify_graphql(m, variables)
    errs = ((res.get("metaobjectUpsert") or {}).get("userErrors")) or []
    if errs:
        raise RuntimeError(f"metaobjectUpsert userErrors: {json.dumps(errs)}")


@app.get("/api/fundraising/{handle}")
async def fundraising_get(handle: str, request: Request):
    """Load a store's fundraising state. Requires X-Admin-Secret (via relay)."""
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = (handle or "").strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    try:
        _ensure_fundraising_definition()
        state = _fr_get_state(handle)
    except Exception as e:
        print(f"[fundraising/get] state load error for {handle}: {e}")
        return JSONResponse({"ok": False, "error": f"Failed to load fundraising state: {e}"})

    if not state:
        _fr_log("get", handle, found=False)
        return JSONResponse({"ok": True, "enabled": False, "active": False,
                             "stripe_livemode": _fr_stripe_livemode()})

    out = _fr_public_view(state)
    out["stripe_livemode"] = _fr_stripe_livemode()
    _fr_log(
        "get", handle, found=True, enabled=out["enabled"], amount=out["amount"],
        goal=out["goal"], end_date=out["end_date"], show_bar=out["show_bar"],
    )
    return JSONResponse(out)


@app.post("/api/fundraising/{handle}")
async def fundraising_post(handle: str, request: Request):
    """
    Save / launch / stop a store's fundraiser. Requires X-Admin-Secret (via relay).

    Body is merged onto the stored state (so a partial draft save doesn't wipe
    fields). `enabled` drives launch (true) vs stop (false). Whitelisted fields
    only — see _FR_ALLOWED_FIELDS.

    Owner / super-admin enforcement
    --------------------------------
    - First launch (no owner yet): anyone with admin secret can launch; the
      caller's X-SS-Customer-Id is stamped as owner_customer_id.
    - Once an owner is set: only the owner or a super-admin may mutate the
      fundraiser (launch again, stop, or edit).
    - X-SS-Customer-Id is only honored when the request passes _require_admin_secret.

    One-at-a-time rule
    ------------------
    A new launch (enabled=true in body) is rejected 409 if a fundraiser is
    already running (current enabled=true). Editing an already-active fundraiser
    by the owner is still allowed.
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = (handle or "").strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Request body must be JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "Body must be a JSON object"}, status_code=400)

    try:
        _ensure_fundraising_definition()
        current = _fr_get_state(handle)
    except Exception as e:
        _fr_log("read:error", handle, error=str(e))
        return JSONResponse({"error": f"Failed to read current state: {e}"}, status_code=502)

    # ── Edit an existing active fundraiser (merge-update) ─────────────────────
    # An explicit edit/update request changes ONLY goal / end_date / show_bar.
    # It never disables the fundraiser, never changes amount / cause / owner /
    # Stripe / raised totals, and never reprices products. This is a true merge,
    # not a replace — fields the caller omits are preserved from current state.
    if _fr_is_edit_request(body):
        edits = _fr_normalize_edit_fields(body)
        _fr_log("edit:request", handle, payload=edits,
                currently_enabled=bool(current.get("enabled")))

        # Must have an active fundraiser to edit. If the GET-confirmed record is
        # missing or already stopped, refuse rather than silently re-creating or
        # re-enabling — the caller should use the start flow instead.
        if not current or not bool(current.get("enabled")):
            _fr_log("edit:reject", handle, reason="no_active_fundraiser")
            return JSONResponse(
                {"ok": False, "code": "no_active_fundraiser",
                 "error": "No active fundraiser to edit. Start one first."},
                status_code=409,
            )

        # Owner / super-admin gate (relay already verified the App Proxy sig).
        denied = _fr_require_owner(handle, request, current)
        if denied is not None:
            _fr_log("edit:reject", handle, reason="not_owner")
            return denied

        before = {
            "enabled": current.get("enabled"), "amount": current.get("amount"),
            "goal": current.get("goal"), "end_date": current.get("end_date"),
            "show_bar": current.get("show_bar"), "cause_name": current.get("cause_name"),
            "total_raised": current.get("total_raised"),
        }

        state = dict(current)                  # preserve EVERYTHING by default
        for k in _FR_EDIT_ALLOWED_FIELDS:      # overlay only the editable keys
            if k in edits:
                state[k] = edits[k]

        # Hard invariants for an edit: stays enabled, never reprices.
        state["enabled"] = True
        state["total_raised"] = current.get("total_raised", 0)
        state["updated_at"] = datetime.now(timezone.utc).isoformat()
        state["pricing_status"] = "skipped"
        state["pricing_error"] = ""
        state["pricing_updated_at"] = state["updated_at"]

        try:
            _fr_set_state(handle, state)
        except Exception as e:
            _fr_log("edit:error", handle, error=str(e))
            return JSONResponse(
                {"ok": False, "error": f"Failed to save fundraiser edit: {e}"},
                status_code=502,
            )

        after = {
            "enabled": state.get("enabled"), "amount": state.get("amount"),
            "goal": state.get("goal"), "end_date": state.get("end_date"),
            "show_bar": state.get("show_bar"), "cause_name": state.get("cause_name"),
            "total_raised": state.get("total_raised"),
        }
        _fr_log("edit:saved", handle, before=before, after=after)
        return JSONResponse(_fr_public_view(state))

    incoming_enabled = bool(body.get("enabled"))
    currently_enabled = bool(current.get("enabled"))
    _fr_log("post", handle, incoming_enabled=incoming_enabled,
            currently_enabled=currently_enabled,
            mode=("stop" if (currently_enabled and not incoming_enabled) else
                  "launch" if incoming_enabled else "save"))

    # ── One-at-a-time check ──────────────────────────────────────────────────
    # Reject a NEW launch if a fundraiser is already running.  Editing an
    # already-active fundraiser (owner or super-admin) is allowed.
    if incoming_enabled and currently_enabled and not current.get("owner_customer_id"):
        # No owner yet but already enabled — treat as a re-launch attempt.
        return JSONResponse(
            {"ok": False, "error": "A fundraiser is already running for this store. Stop it before starting a new one."},
            status_code=409,
        )
    if incoming_enabled and currently_enabled and current.get("owner_customer_id"):
        # There is already an active fundraiser with an owner.  Only allowed if
        # caller is owner/super-admin (editing, not starting a second one).
        # If the caller is NOT owner/super-admin _fr_require_owner will deny below;
        # for clarity also return the one-at-a-time error for non-owner callers.
        caller_id = _fr_normalize_customer_id(request.headers.get("X-SS-Customer-Id", ""))
        owner_id = _fr_normalize_customer_id(current.get("owner_customer_id") or "")
        is_owner = caller_id and caller_id == owner_id
        if not is_owner and not _fr_caller_is_superadmin(request):
            return JSONResponse(
                {"ok": False, "error": "A fundraiser is already running for this store. Stop it before starting a new one."},
                status_code=409,
            )

    # ── The limits the wizard promises must hold on the server ───────────────
    #
    # "$1–$8 range" and "Max 1 year from today" are enforced only by the browser
    # form. `amount` drives the price markup on every product in the store and
    # the per-unit debt recorded against the cause, so a request that skips the
    # form could raise an entire catalogue by an arbitrary amount.
    if "amount" in body:
        try:
            amount_val = int(body["amount"])
        except (TypeError, ValueError):
            return JSONResponse(
                {"ok": False, "error": "Fundraising amount must be a whole dollar amount."},
                status_code=400)
        if amount_val and not (_FR_MIN_AMOUNT <= amount_val <= _FR_MAX_AMOUNT):
            return JSONResponse(
                {"ok": False, "error": f"Fundraising amount must be between "
                                       f"${_FR_MIN_AMOUNT} and ${_FR_MAX_AMOUNT} per item."},
                status_code=400)
        body["amount"] = amount_val

    if body.get("end_date"):
        bad_end = _fr_validate_end_date(str(body["end_date"]))
        if bad_end:
            return JSONResponse({"ok": False, "error": bad_end}, status_code=400)

    # ── No launch without somewhere to send the money ────────────────────────
    #
    # The admin wizard already blocks this and says exactly why: "prevents money
    # from being collected without a payout account." That check lives in the
    # browser, so any request that does not come from the wizard skips it — and
    # the result is the worst possible state. Prices go up, the ledger fills,
    # and the payout run skips the store forever with "no connected stripe
    # account", so money is collected from shoppers on a cause's behalf with no
    # route to the cause.
    if incoming_enabled and not currently_enabled:
        if not (current.get("stripe_connected") and current.get("stripe_account_id")):
            _fr_log("launch:reject", handle, reason="stripe_not_connected")
            return JSONResponse(
                {"ok": False, "code": "stripe_not_connected",
                 "error": "Connect Stripe before launching this fundraiser. "
                          "Without a payout account the money cannot reach the cause."},
                status_code=409,
            )

    # ── Owner / super-admin enforcement ──────────────────────────────────────
    # For a stop or an edit of an owned fundraiser the caller must be
    # owner or super-admin.  The very first launch where no owner exists yet is
    # exempted (owner will be stamped below).
    if not (incoming_enabled and not current.get("owner_customer_id")):
        denied = _fr_require_owner(handle, request, current)
        if denied is not None:
            return denied

    now_iso = datetime.now(timezone.utc).isoformat()

    state = dict(current)
    for k in _FR_ALLOWED_FIELDS:
        if k in body:
            state[k] = body[k]

    state["enabled"] = incoming_enabled
    # total_raised is owned by the order webhook; never clobber it here.
    state["total_raised"] = current.get("total_raised", 0)

    # A new campaign starts from zero.
    #
    # Stopping preserved the running total and nothing reset it, so a school's
    # second fundraiser opened already showing last season's number on the
    # storefront bar — and goal_met_notified was still set, so the new goal
    # never triggered its email. The ledger is untouched: unpaid rows from the
    # previous campaign are still owed and still have to reach the cause.
    if incoming_enabled and not currently_enabled:
        state["total_raised"] = 0
        state["goal_met_notified"] = False
        state["created_at"] = now_iso
        _fr_log("launch:new_campaign", handle,
                previous_total=current.get("total_raised", 0))
    elif incoming_enabled and not current.get("created_at"):
        state["created_at"] = now_iso
    state["updated_at"] = now_iso

    # ── Owner capture on first launch ────────────────────────────────────────
    # Stamp owner_customer_id exactly once — on the first launch.
    # Priority: (1) trusted X-SS-Customer-Id header; (2) custom_shop metaobject.
    if incoming_enabled and not current.get("owner_customer_id"):
        header_id = _fr_normalize_customer_id(request.headers.get("X-SS-Customer-Id", ""))
        if header_id:
            owner_id = header_id
        else:
            owner_id = _fr_get_owner_from_custom_shop(handle)

        if owner_id:
            state["owner_customer_id"] = owner_id
            # Best-effort email lookup — do not fail launch if it errors.
            email = _fr_get_customer_email(owner_id)
            if email:
                state["owner_email"] = email

    # ── Pricing ──────────────────────────────────────────────────────────────
    # Determine whether pricing will actually need to change so we can set the
    # right initial pricing_status before the background thread runs.
    desired_add = _fr_desired_markup(state)
    applied_add = _fr_applied_markup(current)
    pricing_will_run = desired_add != applied_add
    state["pricing_status"] = "pending" if pricing_will_run else "skipped"
    state["pricing_error"] = ""
    state["pricing_updated_at"] = now_iso

    try:
        _fr_set_state(handle, state)
    except Exception as e:
        print(f"[fundraising/post] state save error for {handle}: {e}")
        return JSONResponse({"ok": False, "error": f"Failed to save fundraising state: {e}"})

    # Reprice products to match the new state (raise on launch, restore on stop).
    # Runs in the background so the launch/stop response stays fast; the metaobject
    # already reflects the committed state above. Idempotent (see _fr_sync_pricing).
    if pricing_will_run:
        threading.Thread(target=_fr_sync_pricing, args=(handle,), daemon=True).start()

    _fr_log("post:saved", handle, enabled=state.get("enabled"),
            amount=state.get("amount"), goal=state.get("goal"),
            end_date=state.get("end_date"), show_bar=state.get("show_bar"),
            pricing_status=state.get("pricing_status"))
    return JSONResponse(_fr_public_view(state))


# ----------------------------
# Fundraising — Stripe Connect (Express) onboarding + payouts
# ----------------------------
# The platform (Stella & Sage) collects on every sale via Shopify Payments, then
# routes each cause's accumulated share to a connected Express account with a
# Stripe Transfer. Recipients onboard their own bank through Stripe-hosted
# onboarding — we never see their banking details.
#
# STRIPE_SECRET_KEY (sk_test_… / sk_live_…) lives ONLY on this service.
_STRIPE_KEY = os.getenv("STRIPE_SECRET_KEY", "").strip()
# Days a contribution is held before it's eligible for payout.
_FR_HOLD_DAYS = int(os.getenv("FUNDRAISING_HOLD_DAYS", "7"))


def _fr_stripe_livemode() -> bool:
    """Whether Stripe is configured with a live key.

    The wizard shows "Test mode active — no real money moves" next to the
    Connect button. That warning was hardcoded, so it kept reassuring
    organizers that nothing was real long after the key went live. It has to be
    driven by the key that will actually process the money.
    """
    return _STRIPE_KEY.startswith("sk_live_")


def _stripe():
    """Return the configured stripe module, or raise if not set up."""
    if not _STRIPE_KEY:
        raise RuntimeError("STRIPE_SECRET_KEY is not configured on this service")
    import stripe  # lazy import so the app boots even before the dep is installed
    stripe.api_key = _STRIPE_KEY
    return stripe


def _fr_next_friday(today: Optional[Any] = None) -> Any:
    """Return the date of the upcoming Friday (UTC).

    If today is already Friday, today is returned (same-day payout date).
    Pass a datetime.date for testing; defaults to today in UTC.
    """
    from datetime import date as _date
    d = today if today is not None else datetime.now(timezone.utc).date()
    # weekday(): Monday=0 … Friday=4 … Sunday=6
    days_ahead = (4 - d.weekday()) % 7
    return d + timedelta(days=days_ahead)


def _fr_summarize_rows(state: Dict[str, Any], as_of_friday: Any) -> Dict[str, Any]:
    """Compute per-store payout eligibility relative to the given Friday date.

    A ledger row is "eligible by Friday" when its 7-day hold has elapsed by
    that Friday, i.e.  created_at <= (as_of_friday - HOLD_DAYS).
    Rows already marked paid are excluded.

    Returns a dict with keys:
        eligible_by_friday  (float USD)
        on_hold             (float USD)
        total_unpaid        (float USD)
        eligible_row_count  (int)
    """
    cutoff = datetime(
        as_of_friday.year, as_of_friday.month, as_of_friday.day,
        tzinfo=timezone.utc,
    ) - timedelta(days=_FR_HOLD_DAYS)

    eligible_cents = 0
    on_hold_cents = 0
    eligible_row_count = 0

    for row in (state.get("ledger") or []):
        if row.get("paid"):
            continue
        created = row.get("created_at") or ""
        try:
            when = datetime.fromisoformat(created)
        except Exception:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        cents = int(round(float(row.get("amount", 0)) * 100))
        if when <= cutoff:
            eligible_cents += cents
            eligible_row_count += 1
        else:
            on_hold_cents += cents

    return {
        "eligible_by_friday": round(eligible_cents / 100.0, 2),
        "on_hold": round(on_hold_cents / 100.0, 2),
        "total_unpaid": round((eligible_cents + on_hold_cents) / 100.0, 2),
        "eligible_row_count": eligible_row_count,
    }


@app.get("/api/fundraising/{handle}/public")
async def fundraising_public(handle: str):
    """
    Public, unauthenticated read for the storefront progress bar and the
    seller dashboard "Active Fundraiser" badge. No secret required — this is the
    same info shoppers can already infer from prices.

    When a fundraiser is enabled we always report enabled:true plus the show_bar
    flag (shoppers always see that a fundraiser is "Active"). The cause name,
    amounts, goal, and end date are only included when the seller chose to show
    the progress bar publicly — otherwise those stay private.
    """
    handle = (handle or "").strip()
    if not handle:
        return JSONResponse({"ok": True, "enabled": False})
    try:
        state = _fr_get_state(handle)
    except Exception:
        return JSONResponse({"ok": True, "enabled": False})

    if not state.get("enabled"):
        return JSONResponse({"ok": True, "enabled": False})

    show_bar = bool(state.get("show_bar"))
    # Include the handle so the browser can verify the response matches the
    # store it requested — guards against CDN caching one store's response
    # and serving it to a different store's request from the same page URL.
    out = {"ok": True, "enabled": True, "show_bar": show_bar, "handle": handle}
    if show_bar:
        out["cause_name"] = state.get("cause_name") or ""
        out["goal"] = float(state.get("goal") or 0)
        out["total_raised"] = float(state.get("total_raised") or 0)
        out["end_date"] = state.get("end_date") or ""
    return JSONResponse(out, headers={"Cache-Control": "no-store, no-cache"})


@app.post("/api/fundraising/{handle}/stripe/connect")
async def fundraising_stripe_connect(handle: str, request: Request):
    """
    Create (or reuse) the recipient's Stripe Express account and return a hosted
    onboarding URL. Body may include {"return_url": "...", "refresh_url": "..."}.
    Requires X-Admin-Secret (via relay).

    Owner enforcement: once a fundraiser has an owner, only the owner or a
    super-admin may trigger Stripe onboarding.
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = (handle or "").strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    return_url = (body.get("return_url") or "").strip()
    refresh_url = (body.get("refresh_url") or return_url).strip()
    if not return_url:
        return JSONResponse({"error": "return_url is required"}, status_code=400)

    try:
        stripe = _stripe()
        _ensure_fundraising_definition()
        state = _fr_get_state(handle)

        # Owner / super-admin enforcement (once owner is set).
        denied = _fr_require_owner(handle, request, state)
        if denied is not None:
            return denied

        acct_id = state.get("stripe_account_id")
        if not acct_id:
            acct = stripe.Account.create(
                type="express",
                business_type="individual",
                capabilities={"transfers": {"requested": True}},
                business_profile={
                    "name": state.get("cause_name") or handle,
                    "url": "https://stellasageco.com",
                },
                metadata={"store_handle": handle},
            )
            acct_id = acct.id
            state["stripe_account_id"] = acct_id
            state["stripe_connected"] = False
            _fr_set_state(handle, state)

        link = stripe.AccountLink.create(
            account=acct_id,
            refresh_url=refresh_url,
            return_url=return_url,
            type="account_onboarding",
        )
    except Exception as e:
        # Log the full error so it appears in Railway logs — the App Proxy
        # swallows non-200 response bodies before they reach the browser.
        print(f"[stripe/connect] error for {handle}: {type(e).__name__}: {e}")
        # Return 200 so the App Proxy forwards the JSON body to the browser.
        # The frontend checks j.ok rather than HTTP status.
        return JSONResponse({"ok": False, "error": f"Stripe connect failed: {e}"})

    return JSONResponse({"ok": True, "url": link.url, "account_id": acct_id})


@app.get("/api/fundraising/{handle}/stripe/status")
async def fundraising_stripe_status(handle: str, request: Request):
    """
    Re-check the connected account and persist stripe_connected. 'connected' means
    the account can receive payouts (details submitted + payouts enabled).
    Requires X-Admin-Secret (via relay).

    Owner enforcement: once a fundraiser has an owner, only the owner or a
    super-admin may poll Stripe status (this triggers a state write).
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = (handle or "").strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    try:
        _ensure_fundraising_definition()
        state = _fr_get_state(handle)
    except Exception as e:
        return JSONResponse({"error": f"Failed to read state: {e}"}, status_code=502)

    # Owner / super-admin enforcement (once owner is set).
    denied = _fr_require_owner(handle, request, state)
    if denied is not None:
        return denied

    acct_id = state.get("stripe_account_id")
    if not acct_id:
        return JSONResponse({"ok": True, "connected": False})

    try:
        stripe = _stripe()
        acct = stripe.Account.retrieve(acct_id)
        connected = bool(getattr(acct, "details_submitted", False) and getattr(acct, "payouts_enabled", False))
        if connected != bool(state.get("stripe_connected")):
            state["stripe_connected"] = connected
            _fr_set_state(handle, state)
    except Exception as e:
        print(f"[stripe/status] error for {handle}: {type(e).__name__}: {e}")
        return JSONResponse({"ok": False, "connected": False, "error": f"Stripe status failed: {e}"})

    return JSONResponse({
        "ok": True,
        "connected": connected,
        "account_id": acct_id,
        "details_submitted": bool(getattr(acct, "details_submitted", False)),
        "payouts_enabled": bool(getattr(acct, "payouts_enabled", False)),
    })


# Paid rows are kept in full for this long, then collapsed into a running total.
#
# The whole fundraiser lives in one metaobject JSON field with a hard size
# limit, and the ledger only ever grew. A store with a few hundred variants
# already spends a chunk of that budget on base_prices, so a campaign that goes
# well is the one that hits the ceiling — and the write failure surfaces inside
# the order webhook's except block, where it prints a line and drops the
# contribution. Successful fundraising must not be the thing that breaks it.
_FR_LEDGER_KEEP_DAYS = int(os.getenv("FUNDRAISING_LEDGER_KEEP_DAYS", "120"))


def _fr_compact_ledger(state: Dict[str, Any]) -> int:
    """Fold settled, aged-out rows into a summary. Returns how many were folded.

    Only rows that are paid AND older than the retention window are touched, so
    nothing owed is ever summarised away and a recent payout can still be
    reconciled line by line against its Stripe transfer. payout_batches keeps
    the full transfer history regardless — that is the audit trail.
    """
    ledger = state.get("ledger") or []
    if not ledger:
        return 0

    cutoff = datetime.now(timezone.utc) - timedelta(days=_FR_LEDGER_KEEP_DAYS)
    keep, folded_amount, folded_qty, folded_rows = [], 0.0, 0, 0

    for row in ledger:
        if not row.get("paid"):
            keep.append(row)
            continue
        try:
            when = datetime.fromisoformat(row.get("created_at") or "")
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
        except Exception:
            keep.append(row)  # undatable: never fold what we cannot age
            continue
        if when > cutoff:
            keep.append(row)
            continue
        folded_amount += float(row.get("amount") or 0)
        folded_qty += int(row.get("qty") or 0)
        folded_rows += 1

    if not folded_rows:
        return 0

    archive = state.get("ledger_archive") or {"rows": 0, "amount": 0.0, "qty": 0}
    archive["rows"] = int(archive.get("rows") or 0) + folded_rows
    archive["amount"] = round(float(archive.get("amount") or 0) + folded_amount, 2)
    archive["qty"] = int(archive.get("qty") or 0) + folded_qty
    archive["through"] = cutoff.isoformat()
    state["ledger_archive"] = archive
    state["ledger"] = keep
    return folded_rows


def _fr_send_campaign_ended_email(handle: str, state: Dict[str, Any]) -> None:
    """Tell the organizer their campaign closed on schedule. Never raises."""
    if not SMTP_HOST or not SMTP_USER or not SMTP_PASS:
        return
    try:
        import smtplib
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText
        cause = state.get("cause_name") or handle
        raised = float(state.get("total_raised", 0))
        msg = MIMEMultipart()
        msg["From"] = SMTP_USER
        msg["To"] = NOTIFY_EMAIL
        msg["Subject"] = f"Fundraiser ended: {cause} raised ${raised:.0f}"
        msg.attach(MIMEText(
            f"The fundraiser for {cause} ({handle}) reached its end date and has been closed.\n\n"
            f"Raised: ${raised:.2f}\n\n"
            f"Product prices have been restored to normal. Any contributions still inside\n"
            f"their 7-day hold will go out on the next weekly payout.\n",
            "plain"))
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as s:
            s.starttls()
            s.login(SMTP_USER, SMTP_PASS)
            s.sendmail(SMTP_USER, [NOTIFY_EMAIL], msg.as_string())
    except Exception as e:
        print(f"[email] campaign-ended email failed for {handle}: {e}")


def _fr_close_if_ended(handle: str) -> Dict[str, Any]:
    """Stop a fundraiser that has passed its end date, and restore its prices.

    The end date was shown to shoppers on the progress bar and used for "days
    left", but nothing acted on it: past the advertised close, prices stayed
    raised and every sale kept adding to what the cause was owed. A campaign
    that says it ends has to end.

    Contributions already in the ledger are untouched — they were collected and
    are still owed, and the payout run settles them on the normal schedule.
    """
    with _fr_lock(handle):
        state = _fr_get_state(handle)
        if not _fr_campaign_ended(state):
            return {"handle": handle, "closed": False}
        state["enabled"] = False
        state["ended_at"] = datetime.now(timezone.utc).isoformat()
        state["updated_at"] = state["ended_at"]
        state["pricing_status"] = "pending"
        _fr_set_state(handle, state)

    _fr_log("campaign:auto_closed", handle, end_date=state.get("end_date"),
            total_raised=state.get("total_raised"))
    # Restores prices from the base_prices snapshot; idempotent.
    _fr_sync_pricing(handle)
    _fr_send_campaign_ended_email(handle, state)
    return {"handle": handle, "closed": True, "total_raised": state.get("total_raised")}


@app.post("/api/fundraising/maintenance")
async def fundraising_maintenance(request: Request):
    """Daily housekeeping: close ended campaigns, keep the ledger bounded.

    Separate from the payout run so it can run every day while payouts stay
    weekly — a campaign that ended on Saturday should not stay live, and its
    prices should not stay raised, until Friday.
    """
    denied = _require_cron_secret(request)
    if denied is not None:
        return denied

    results = []
    for h in _fr_all_handles():
        entry: Dict[str, Any] = {"handle": h}
        try:
            entry.update(_fr_close_if_ended(h))
        except Exception as e:
            entry["close_error"] = str(e)
        try:
            with _fr_lock(h):
                state = _fr_get_state(h)
                folded = _fr_compact_ledger(state)
                if folded:
                    _fr_set_state(h, state)
            entry["ledger_rows_archived"] = folded
        except Exception as e:
            entry["compact_error"] = str(e)
        results.append(entry)

    return JSONResponse({"ok": True, "results": results})


def _fr_send_underfunded_email(underfunded: list, total_shortfall: float, friday_iso: str) -> None:
    """Tell someone the payouts did not go out. Never raises.

    Without this the run returns ok:true with a skip buried in the results
    array, which is indistinguishable from a quiet week. The causes are waiting
    on money that is sitting in Shopify, and nobody finds out until one of them
    asks.
    """
    if not SMTP_HOST or not SMTP_USER or not SMTP_PASS:
        print(f"[email] SMTP not configured — cannot send underfunded payout alert "
              f"(${total_shortfall:.2f} short for {len(underfunded)} store(s))")
        return
    try:
        import smtplib
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText

        lines = [
            f"{len(underfunded)} fundraiser payout(s) did NOT go out on {friday_iso} "
            f"because the platform Stripe balance was too low.",
            "",
            f"Load at least ${total_shortfall:.2f} into Stripe, then re-run the payout job.",
            "(Re-running is safe — the same eligible set on the same Friday cannot pay twice.)",
            "",
            "Stores waiting:",
        ]
        for u in underfunded:
            label = u["cause_name"] or u["handle"]
            lines.append(f"  - {label} ({u['handle']}): ${u['due']:.2f} due, ${u['shortfall']:.2f} short")
        lines += [
            "",
            "Storefront sales settle through Shopify Payments, so the Stripe balance",
            "these transfers draw on is not funded automatically.",
        ]

        msg = MIMEMultipart()
        msg["From"] = SMTP_USER
        msg["To"] = NOTIFY_EMAIL
        msg["Subject"] = f"⚠️ Fundraiser payouts blocked — load ${total_shortfall:.0f} into Stripe"
        msg.attach(MIMEText("\n".join(lines), "plain"))
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as s:
            s.starttls()
            s.login(SMTP_USER, SMTP_PASS)
            s.sendmail(SMTP_USER, [NOTIFY_EMAIL], msg.as_string())
    except Exception as e:
        print(f"[email] underfunded payout alert failed: {e}")


@app.post("/api/fundraising/markup/reconcile")
async def fundraising_markup_reconcile(request: Request):
    """Re-apply the fundraiser markup to anything that is missing it.

    Products published after a fundraiser launches never had it, and a price
    write that failed mid-apply leaves the store half-marked-up with no way to
    notice. Safe to run on any schedule; it only touches variants whose live
    price disagrees with base + markup.
    """
    denied = _require_cron_secret(request)
    if denied is not None:
        return denied
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    one = (body.get("handle") or "").strip()
    handles = [one] if one else _fr_all_handles()
    return JSONResponse({"ok": True, "results": [_fr_reconcile_markup(h) for h in handles]})


@app.post("/api/fundraising/payouts/run")
async def fundraising_payouts_run(request: Request):
    """
    Weekly batched payout job (cron-triggered; requires X-Cron-Secret).

    For every store fundraiser, sum unpaid ledger contributions whose 7-day hold
    has elapsed and issue ONE Stripe Transfer per connected account (never per
    order). Marks those ledger rows paid and bumps total_paid_out.

    The ledger lives in the metaobject `data.ledger` array, appended by the
    order-paid webhook. Pass {"handle": "..."} to run a single store, or omit to
    run all stores that have a fundraiser metaobject.
    """
    denied = _require_cron_secret(request)
    if denied is not None:
        return denied

    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}

    handles = []
    one = (body.get("handle") or "").strip()
    if one:
        handles = [one]
    else:
        try:
            handles = _fr_all_handles()
        except Exception as e:
            print(f"[payouts/run] failed to enumerate fundraisers: {e}")
            return JSONResponse({"ok": False, "error": f"Failed to enumerate fundraisers: {e}"})

    now = datetime.now(timezone.utc)
    friday = _fr_next_friday()
    friday_iso = friday.isoformat()
    # Real-time cutoff for the payout run (now, not Friday) — rows must have
    # cleared the hold by the time we actually run the job.
    cutoff = now - timedelta(days=_FR_HOLD_DAYS)

    results = []
    underfunded: list = []

    # Bring prices back in line before deciding what is owed. A product added
    # mid-campaign is not charging the markup yet, and every week it stays that
    # way is a week of sales the cause is owed for but nobody collected.
    for h in handles:
        try:
            rec = _fr_reconcile_markup(h)
            if rec.get("added") or rec.get("repaired"):
                print(f"[payouts/run] markup reconciled for {h}: {rec}")
        except Exception as e:
            print(f"[payouts/run] markup reconcile failed for {h} (non-fatal): {e}")

    for h in handles:
        try:
            state = _fr_get_state(h)
            acct_id = state.get("stripe_account_id")
            if not acct_id or not state.get("stripe_connected"):
                results.append({"handle": h, "skipped": "no connected stripe account"})
                continue

            ledger = state.get("ledger") or []
            due_cents = 0
            due_idx = []
            for i, row in enumerate(ledger):
                if row.get("paid"):
                    continue
                created = row.get("created_at") or ""
                try:
                    when = datetime.fromisoformat(created)
                except Exception:
                    continue
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                if when <= cutoff:
                    due_cents += int(round(float(row.get("amount", 0)) * 100))
                    due_idx.append(i)

            if due_cents <= 0:
                results.append({"handle": h, "transferred": 0})
                continue

            stripe = _stripe()

            # Guard: Stripe Transfers require available balance in the platform
            # account. Storefront payments go through Shopify Payments, so the
            # platform Stripe balance may not be funded. Skip rather than fail
            # with a Stripe error and leave ledger rows unpaid.
            balance = stripe.Balance.retrieve()
            available_usd = next(
                (b["amount"] for b in (balance.get("available") or []) if b.get("currency") == "usd"),
                0,
            )
            if available_usd < due_cents:
                # Storefront sales settle through Shopify Payments, which funds
                # Shopify — not this platform's Stripe balance. So this branch is
                # not an edge case, it is the normal state until the balance is
                # topped up, and a silent skip means money accrues week after
                # week while the cron reports success.
                shortfall_cents = due_cents - available_usd
                underfunded.append({
                    "handle": h,
                    "cause_name": state.get("cause_name") or "",
                    "due": round(due_cents / 100.0, 2),
                    "shortfall": round(shortfall_cents / 100.0, 2),
                })
                results.append({
                    "handle": h,
                    "skipped": "insufficient_stripe_balance",
                    "due_cents": due_cents,
                    "available_cents": available_usd,
                    "shortfall_cents": shortfall_cents,
                })
                # Do NOT write a pending marker for a skipped handle.
                continue

            # --- Money-safety: idempotency key + durable batch marker ---
            #
            # Derive a stable batch id from (handle, friday, eligible order ids).
            # The same eligible set on the same Friday always produces the same key,
            # so re-running the cron on the same Friday cannot double-pay.
            import hashlib as _hashlib
            sorted_order_ids = sorted(str(ledger[i].get("order_id", i)) for i in due_idx)
            ids_hash = _hashlib.md5("|".join(sorted_order_ids).encode()).hexdigest()[:12]
            batch_id = f"fr-payout:{h}:{friday_iso}:{ids_hash}"

            # Check for an existing batch record for this key.
            batches: list = state.get("payout_batches") or []
            existing_batch = next((b for b in batches if b.get("batch_id") == batch_id), None)
            if existing_batch and existing_batch.get("status") == "paid":
                # Already paid on a previous run — skip without creating a transfer.
                results.append({"handle": h, "skipped": "already_paid_this_batch", "batch_id": batch_id})
                continue

            if not existing_batch:
                # Write a "pending" marker BEFORE creating the transfer so a
                # crash after transfer creation but before the second persist
                # does NOT cause a duplicate transfer on retry (the idempotency
                # key is the backstop; the marker tells us a transfer attempt
                # was made).
                batch_record: Dict[str, Any] = {
                    "batch_id": batch_id,
                    "handle": h,
                    "friday": friday_iso,
                    "order_ids": sorted_order_ids,
                    "amount": round(due_cents / 100.0, 2),
                    "status": "pending",
                    "created_at": now.isoformat(),
                }
                batches.append(batch_record)
                state["payout_batches"] = batches
                _fr_set_state(h, state)  # persist pending marker first
            else:
                # Existing pending marker — a previous run created a transfer but
                # the second persist may have failed.  Re-use the same record;
                # the idempotency key below will return the original transfer.
                batch_record = existing_batch

            transfer = stripe.Transfer.create(
                amount=due_cents,
                currency="usd",
                destination=acct_id,
                metadata={"store_handle": h, "rows": str(len(due_idx)), "batch_id": batch_id},
                idempotency_key=batch_id,
            )

            # Mark rows paid and update the batch record atomically in one persist.
            batch_record["status"] = "paid"
            batch_record["transfer_id"] = transfer.id
            for i in due_idx:
                ledger[i]["paid"] = True
                ledger[i]["transfer_id"] = transfer.id
            state["ledger"] = ledger
            state["total_paid_out"] = float(state.get("total_paid_out", 0)) + (due_cents / 100.0)
            _fr_set_state(h, state)
            results.append({"handle": h, "transferred": round(due_cents / 100.0, 2), "transfer_id": transfer.id})
        except Exception as e:
            results.append({"handle": h, "error": str(e)})

    total_shortfall = round(sum(u["shortfall"] for u in underfunded), 2)
    if underfunded:
        _fr_send_underfunded_email(underfunded, total_shortfall, friday_iso)

    return JSONResponse({
        "ok": True,
        "results": results,
        "underfunded": underfunded,
        "load_needed": total_shortfall,
    })


@app.get("/api/fundraising/payouts/summary")
async def fundraising_payouts_summary(request: Request):
    """
    Read-only super-admin payout dashboard.

    Returns per-store eligibility breakdown relative to the upcoming Friday
    payout date, plus the platform Stripe balance and how much needs to be
    loaded by Thursday.

    Auth: X-Admin-Secret must pass AND the caller must be a super-admin
    (X-SS-Superadmin: 1  OR  X-SS-Customer-Id in FUNDRAISING_SUPERADMIN_CUSTOMER_IDS).

    This endpoint NEVER moves money.  The only Stripe call is Balance.retrieve().
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied
    if not _fr_caller_is_superadmin(request):
        return JSONResponse({"ok": False, "error": "Super-admin access required"}, status_code=403)

    friday = _fr_next_friday()
    friday_iso = friday.isoformat()

    # Enumerate all fundraiser stores.
    try:
        handles = _fr_all_handles()
    except Exception as e:
        print(f"[payouts/summary] failed to enumerate fundraisers: {e}")
        return JSONResponse({"ok": False, "error": "Failed to enumerate fundraisers"}, status_code=500)

    stores = []
    for h in handles:
        try:
            state = _fr_get_state(h)
        except Exception as e:
            _fr_log("summary:state_error", h, error=str(e))
            state = {}
        try:
            summary = _fr_summarize_rows(state, friday)
        except Exception as e:
            # One malformed store must never break the whole Hub. Skip its rows.
            _fr_log("summary:rows_error", h, error=str(e))
            summary = {"eligible_by_friday": 0.0, "on_hold": 0.0,
                       "total_unpaid": 0.0, "eligible_row_count": 0}
        stores.append({
            "handle": h,
            "cause_name": state.get("cause_name") or "",
            "stripe_connected": bool(state.get("stripe_connected")),
            "stripe_account_id": state.get("stripe_account_id") or "",
            "eligible_by_friday": summary["eligible_by_friday"],
            "on_hold": summary["on_hold"],
            "total_unpaid": summary["total_unpaid"],
            "eligible_row_count": summary["eligible_row_count"],
        })

    # Read platform Stripe balance (best-effort — don't 500 if Stripe is down).
    stripe_available = None
    stripe_error = None
    try:
        stripe_mod = _stripe()
        balance = stripe_mod.Balance.retrieve()
        stripe_available = round(
            sum(
                b["amount"] for b in (balance.get("available") or [])
                if b.get("currency") == "usd"
            ) / 100.0,
            2,
        )
    except Exception as e:
        print(f"[payouts/summary] stripe balance error: {e}")
        stripe_error = "Stripe balance unavailable"

    # Totals — only stripe_connected stores count toward what can actually be paid.
    total_eligible_connected = round(
        sum(s["eligible_by_friday"] for s in stores if s["stripe_connected"]), 2
    )
    total_eligible_all = round(sum(s["eligible_by_friday"] for s in stores), 2)
    total_on_hold = round(sum(s["on_hold"] for s in stores), 2)
    load_needed = (
        round(max(0.0, total_eligible_connected - stripe_available), 2)
        if stripe_available is not None
        else None
    )

    return JSONResponse({
        "ok": True,
        "next_payday": friday_iso,
        "stripe_available": stripe_available,
        "stripe_error": stripe_error,
        "totals": {
            "total_eligible_by_friday": total_eligible_connected,
            "total_eligible_including_unconnected": total_eligible_all,
            "total_on_hold": total_on_hold,
            "load_needed": load_needed,
        },
        "stores": stores,
    })


@app.get("/healthz/fundraising")
async def fundraising_health(request: Request):
    """
    Readiness probe for the fundraiser money path on THIS service.

    Path is under /healthz (not /api/fundraising) so the /api/fundraising/{handle}
    route never shadows it.

    Reports whether each required environment variable is configured WITHOUT
    ever revealing a value. Run this before a live test to confirm wiring.

    Auth: X-Cron-Secret OR X-Admin-Secret (either accepted). Fails closed —
    if neither secret is configured/valid, returns 401. No values are leaked.
    """
    # Accept either secret so the operator can probe with whichever is handy.
    cron_hdr = request.headers.get("X-Cron-Secret", "").strip()
    admin_hdr = request.headers.get("X-Admin-Secret", "").strip()
    cron_ok = bool(_CRON_SECRET) and bool(cron_hdr) and secrets.compare_digest(cron_hdr, _CRON_SECRET)
    admin_ok = bool(admin_hdr) and secrets.compare_digest(admin_hdr, _ADMIN_SECRET)
    if not (cron_ok or admin_ok):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    # Required env vars for the fundraiser money path on studio-uploader.
    # CLIENT_SECRET = Shopify Admin API access token; SHOP = *.myshopify.com domain.
    required = [
        "ADMIN_SECRET",
        "CRON_SECRET",
        "SHOPIFY_WEBHOOK_SECRET",
        "STRIPE_SECRET_KEY",
        "SHOP",
        "CLIENT_SECRET",
        "FUNDRAISING_SUPERADMIN_CUSTOMER_IDS",
    ]
    env_status: Dict[str, str] = {}
    missing: list = []
    for name in required:
        present = bool((os.getenv(name) or "").strip())
        env_status[name] = "present" if present else "missing"
        if not present:
            missing.append(name)

    stripe_mode = None
    _sk = (os.getenv("STRIPE_SECRET_KEY") or "").strip()
    if _sk.startswith("sk_live_"):
        stripe_mode = "live"
    elif _sk.startswith("sk_test_"):
        stripe_mode = "test"
    elif _sk:
        stripe_mode = "unknown"

    return JSONResponse({
        "ok": True,
        "service": "studio-uploader",
        "ready_for_test": len(missing) == 0,
        "env": env_status,
        "missing": missing,
        "stripe_mode": stripe_mode,
        "payout_hold_days": _FR_HOLD_DAYS,
        "next_payday": _fr_next_friday().isoformat(),
    })


def _fr_all_handles() -> list:
    """Return all store handles that have a store_fundraising metaobject."""
    q = """
    query AllFundraisers($type: String!, $cursor: String) {
      metaobjects(type: $type, first: 100, after: $cursor) {
        edges { node { handle } }
        pageInfo { hasNextPage endCursor }
      }
    }
    """
    handles = []
    cursor = None
    while True:
        data = _shopify_graphql(q, {"type": _FR_METAOBJECT_TYPE, "cursor": cursor})
        mo = data.get("metaobjects") or {}
        for edge in (mo.get("edges") or []):
            h = (edge.get("node") or {}).get("handle")
            if h:
                handles.append(h)
        page = mo.get("pageInfo") or {}
        if page.get("hasNextPage") and page.get("endCursor"):
            cursor = page["endCursor"]
        else:
            break
    return handles


# ----------------------------
# Fundraising — product repricing (launch raises prices, stop restores them)
# ----------------------------
# A store's products are scoped by the bare tag == handle (same filter the
# storefront product list and sleep mode use). On launch we snapshot each
# active variant's price into the metaobject's `base_prices` map, then raise it
# by (amount + $1 fee). On stop we restore from the snapshot exactly. The whole
# thing is idempotent and keyed on `markup_add` so editing the amount re-syncs.

def _shopify_rest_put(path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    if not _SHOPIFY_SHOP or not _SHOPIFY_ACCESS_TOKEN:
        raise RuntimeError("Shopify Admin API credentials not configured (SHOP / CLIENT_SECRET)")
    url = f"https://{_SHOPIFY_SHOP}/admin/api/{_SHOPIFY_API_VERSION}/{path.lstrip('/')}"
    headers = {"Content-Type": "application/json", "X-Shopify-Access-Token": _SHOPIFY_ACCESS_TOKEN}
    for attempt in range(5):
        r = requests.put(url, headers=headers, json=payload, timeout=30)
        if r.status_code == 429:  # rate limited — back off and retry
            time.sleep(1.5 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"Shopify REST PUT rate-limited after retries: {path}")


def _variant_set_price(variant_gid: str, price: str) -> None:
    vid = str(variant_gid).split("/")[-1]
    _shopify_rest_put(f"variants/{vid}.json", {"variant": {"id": int(vid), "price": str(price)}})


def _fr_list_variants(handle: str) -> list:
    """All active variants for a store: [{'gid':..., 'price':'20.00'}]."""
    q = """
    query StoreVariants($query: String!, $cursor: String) {
      products(first: 50, query: $query, after: $cursor) {
        edges { node { id variants(first: 100) { edges { node { id price } } } } }
        pageInfo { hasNextPage endCursor }
      }
    }
    """
    out = []
    cursor = None
    while True:
        data = _shopify_graphql(q, {"query": f"tag:{handle} status:active", "cursor": cursor})
        prods = data.get("products") or {}
        for edge in (prods.get("edges") or []):
            node = edge.get("node") or {}
            for ve in ((node.get("variants") or {}).get("edges") or []):
                vn = ve.get("node") or {}
                if vn.get("id") and vn.get("price") is not None:
                    out.append({"gid": vn["id"], "price": str(vn["price"])})
        page = prods.get("pageInfo") or {}
        if page.get("hasNextPage") and page.get("endCursor"):
            cursor = page["endCursor"]
        else:
            break
    return out


def _fr_restore_prices(state: Dict[str, Any]) -> None:
    """
    Restore every variant to its snapshotted base price (mutates state).
    Only clears base_prices/markup_add after ALL restores succeed so the
    snapshot is preserved for retry if any individual restore fails.
    """
    base = state.get("base_prices") or {}
    errors = []
    for vgid, price in base.items():
        try:
            _variant_set_price(vgid, str(price))
        except Exception as e:
            errors.append(f"{vgid}: {e}")
        time.sleep(0.3)
    if errors:
        raise RuntimeError("; ".join(errors[:10]))
    # Only clear after full success — partial failure leaves snapshot intact for retry.
    state["base_prices"] = {}
    state["markup_add"] = 0


def _fr_apply_markup(handle: str, add: int, state: Dict[str, Any]) -> None:
    """
    Snapshot all base prices, persist them to the metaobject, then raise
    every variant price by `add` (mutates state).

    The snapshot is persisted BEFORE any Shopify price writes so that a
    mid-loop failure still leaves base_prices in the metaobject, allowing
    a subsequent Stop to restore prices correctly.
    """
    variants = _fr_list_variants(handle)
    base = {}
    for v in variants:
        try:
            orig = float(v["price"])
        except Exception:
            continue
        base[v["gid"]] = f"{orig:.2f}"

    # Persist snapshot before touching any live prices.
    state["base_prices"] = base
    state["markup_add"] = add
    _fr_set_state(handle, state)

    errors = []
    for gid, orig_str in base.items():
        try:
            _variant_set_price(gid, f"{float(orig_str) + add:.2f}")
        except Exception as e:
            errors.append(f"{gid}: {e}")
        time.sleep(0.3)
    if errors:
        raise RuntimeError("; ".join(errors[:10]))


def _fr_variant_gid(variant_id: Any) -> str:
    """Shopify variant GID from either a numeric id or an existing GID."""
    raw = str(variant_id or "").strip()
    if not raw:
        return ""
    return raw if raw.startswith("gid://") else f"gid://shopify/ProductVariant/{raw}"


def _fr_reconcile_markup(handle: str) -> Dict[str, Any]:
    """Restore the invariant: while a fundraiser runs, every live variant price
    equals its snapshotted base plus the markup.

    Two ways that invariant breaks, both of which cost real money:

    1. A product published after launch. _fr_apply_markup snapshots the
       variants that existed at launch and nothing revisits the list, so a
       garment added mid-campaign sells at base price — while the order webhook
       used to credit the cause for it anyway. Money owed that was never
       collected.

    2. A price write that failed partway through apply. `markup_add` is
       persisted before the writes, so _fr_sync_pricing then sees
       desired == applied and reports "skipped" forever. Some products carry
       the markup and some do not, and nothing repairs it short of a full stop
       and relaunch.

    Both are handled the same way: compare every live variant against
    base + markup and fix whatever disagrees. Idempotent, so it is safe to run
    on a schedule, and it is the mechanism that lets the order webhook trust
    base_prices as the record of what was actually charged.
    """
    state = _fr_get_state(handle)
    if not state.get("enabled"):
        return {"handle": handle, "skipped": "not_enabled"}

    add = _fr_applied_markup(state)
    if add <= 0:
        # Launched but the background reprice has not run (or failed) yet.
        # Adding a snapshot here would race it.
        return {"handle": handle, "skipped": "markup_not_applied_yet"}

    base = dict(state.get("base_prices") or {})
    try:
        variants = _fr_list_variants(handle)
    except Exception as e:
        return {"handle": handle, "error": f"could not list variants: {e}"}

    added: list = []
    repaired: list = []
    for v in variants:
        gid = v["gid"]
        try:
            live_cents = int(round(float(v["price"]) * 100))
        except Exception:
            continue

        snap = base.get(gid)
        if snap is None:
            # New since launch: today's price is its true base.
            base[gid] = f"{live_cents / 100.0:.2f}"
            added.append((gid, live_cents))
            continue

        try:
            want_cents = int(round(float(snap) * 100)) + add * 100
        except Exception:
            continue
        if live_cents != want_cents:
            repaired.append((gid, want_cents))

    if not added and not repaired:
        return {"handle": handle, "added": 0, "repaired": 0}

    # Persist the widened snapshot BEFORE touching live prices, so a crash
    # mid-loop still leaves a Stop able to restore every variant it raised.
    if added:
        state["base_prices"] = base
        _fr_set_state(handle, state)

    errors = []
    for gid, base_cents in added:
        try:
            _variant_set_price(gid, f"{(base_cents + add * 100) / 100.0:.2f}")
        except Exception as e:
            errors.append(f"{gid}: {e}")
        time.sleep(0.3)
    for gid, want_cents in repaired:
        try:
            _variant_set_price(gid, f"{want_cents / 100.0:.2f}")
        except Exception as e:
            errors.append(f"{gid}: {e}")
        time.sleep(0.3)

    out = {"handle": handle, "added": len(added), "repaired": len(repaired)}
    if errors:
        out["errors"] = errors[:10]
    _fr_log("markup:reconcile", handle, added=len(added), repaired=len(repaired),
            errors=len(errors))
    return out


def _fr_sync_pricing(handle: str) -> None:
    """
    Bring a store's product prices in line with current fundraiser state.
    Idempotent: compares desired markup against the markup already applied.
    Runs in a background thread off launch/stop.
    Writes pricing_status / pricing_error / pricing_updated_at when done.
    """
    def _save_pricing_status(st: Dict[str, Any], status: str, error: str = "") -> None:
        st["pricing_status"] = status
        st["pricing_error"] = error
        st["pricing_updated_at"] = datetime.now(timezone.utc).isoformat()
        try:
            _fr_set_state(handle, st)
        except Exception as ex:
            print(f"[fundraising] failed to persist pricing_status for {handle}: {ex}")

    state: Optional[Dict[str, Any]] = None
    try:
        state = _fr_get_state(handle)
        desired_add = _fr_desired_markup(state)
        applied_add = _fr_applied_markup(state)
        if desired_add == applied_add:
            _save_pricing_status(state, "skipped")
            return
        if applied_add > 0:
            _fr_restore_prices(state)
        if desired_add > 0:
            _fr_apply_markup(handle, desired_add, state)
        _save_pricing_status(state, "succeeded")
        print(f"[fundraising] reprice synced for {handle}: add={desired_add}")
    except Exception as e:
        print(f"[fundraising] reprice sync failed for {handle}: {e}")
        try:
            # Use the in-memory state if available — it may contain a freshly
            # computed base_prices snapshot that was not yet persisted. Only
            # fall back to a fresh metaobject read if state was never fetched.
            if state is None:
                state = _fr_get_state(handle)
            _save_pricing_status(state, "failed", str(e)[:500])
        except Exception as ex:
            print(f"[fundraising] could not persist pricing failure for {handle}: {ex}")


# ----------------------------
# Fundraising — order-paid webhook (grows total_raised + escrow ledger)
# ----------------------------
_SHOPIFY_WEBHOOK_SECRET = os.getenv("SHOPIFY_WEBHOOK_SECRET", "").strip()


def _verify_shopify_webhook(raw: bytes, header_hmac: str) -> bool:
    if not _SHOPIFY_WEBHOOK_SECRET:
        return False
    import hmac as _hmac, hashlib, base64
    digest = _hmac.new(_SHOPIFY_WEBHOOK_SECRET.encode("utf-8"), raw, hashlib.sha256).digest()
    computed = base64.b64encode(digest).decode("utf-8")
    return _hmac.compare_digest(computed, header_hmac or "")


def _product_tags(product_id) -> list:
    pid = str(product_id)
    gid = pid if pid.startswith("gid://") else f"gid://shopify/Product/{pid}"
    q = "query($id: ID!) { product(id: $id) { tags } }"
    try:
        data = _shopify_graphql(q, {"id": gid})
    except Exception:
        return []
    return (data.get("product") or {}).get("tags") or []


def _fr_send_goal_email(handle: str, state: Dict[str, Any]) -> None:
    """Notify the admin when a fundraiser hits its goal. Never raises."""
    if not SMTP_HOST or not SMTP_USER or not SMTP_PASS:
        print(f"[email] SMTP not configured — skipping goal-met email for {handle}")
        return
    try:
        import smtplib
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText
        cause = state.get("cause_name") or handle
        raised = float(state.get("total_raised", 0))
        goal = float(state.get("goal", 0))
        subject = f"🎉 Goal met: {cause} raised ${raised:.0f}"
        body = (
            f"The fundraiser for {cause} ({handle}) just hit its goal.\n\n"
            f"Raised: ${raised:.2f}\n"
            f"Goal:   ${goal:.2f}\n\n"
            f"You can close it or set a new goal from Admin Powers.\n\n"
            f"This is an automated notification from Studio Uploader."
        )
        msg = MIMEMultipart()
        msg["From"] = SMTP_USER
        msg["To"] = NOTIFY_EMAIL
        msg["Subject"] = subject
        msg.attach(MIMEText(body, "plain"))
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as s:
            s.starttls()
            s.login(SMTP_USER, SMTP_PASS)
            s.sendmail(SMTP_USER, [NOTIFY_EMAIL], msg.as_string())
    except Exception as e:
        print(f"[email] goal-met email failed for {handle}: {e}")


def _fr_collected_qty(state: Dict[str, Any], lines: list) -> int:
    """How many units on these lines were actually sold at the fundraiser price.

    A contribution is only owed on a sale that collected it. base_prices is the
    record of what each variant cost before the markup, so a line qualifies when
    the price paid is at least base + markup. Anything else — a product created
    after launch and never reconciled, a variant whose price write failed, an
    order placed in the seconds between "enabled" and the background reprice
    finishing — is not credited, because the money was never taken.

    Compared in whole cents. Shopify sends prices as strings and float
    arithmetic on money invents a fraction of a cent, which at exact equality
    is the difference between crediting a sale and silently dropping it.
    """
    base = state.get("base_prices") or {}
    add = int(state.get("markup_add") or 0)
    if add <= 0 or not base:
        return 0

    total = 0
    for variant_gid, price, qty in lines:
        if qty <= 0 or not variant_gid:
            continue
        snapshot = base.get(variant_gid)
        if snapshot is None:
            continue
        try:
            paid_cents = int(round(float(price) * 100))
            owed_cents = int(round(float(snapshot) * 100)) + add * 100
        except (TypeError, ValueError):
            continue
        if paid_cents >= owed_cents:
            total += qty
    return total


@app.post("/webhooks/fundraising/order-paid")
async def fundraising_order_paid(request: Request):
    """
    Shopify orders/paid webhook. Verifies HMAC (SHOPIFY_WEBHOOK_SECRET), then for
    each line item whose product carries a fundraiser-active store tag, adds
    amount × qty to that store's total_raised and appends an escrow ledger row.
    Idempotent per order id.

    Idempotency key derivation (order_id may be empty on some test payloads):
    1. Use order["id"] (numeric Shopify order id) when present.
    2. Fall back to order["admin_graphql_api_id"] (e.g. gid://shopify/Order/N).
    3. Fall back to order["order_number"] as a string.
    4. If truly nothing identifying exists, skip appending and log a warning —
       never blind-append an unidentifiable row.
    """
    raw = await request.body()
    if not _verify_shopify_webhook(raw, request.headers.get("X-Shopify-Hmac-Sha256", "")):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    try:
        order = json.loads(raw.decode("utf-8"))
    except Exception:
        return JSONResponse({"error": "bad json"}, status_code=400)

    # Derive a stable idempotency key — never fall through to an empty string.
    _raw_order_id = str(order.get("id") or "").strip()
    if not _raw_order_id:
        _raw_order_id = str(order.get("admin_graphql_api_id") or "").strip()
    if not _raw_order_id:
        _raw_order_id = str(order.get("order_number") or "").strip()
    if not _raw_order_id:
        print(
            "[fundraising] order-paid webhook received with no identifiable order id — "
            "skipping to prevent uncounted duplicate rows."
        )
        return JSONResponse({"ok": True, "skipped": "no_order_id"})
    order_id = _raw_order_id

    # Group by product, keeping each line's variant and the price actually paid.
    #
    # Quantity alone is not enough to credit a cause. This used to add
    # amount × qty for anything carrying a fundraiser-active store tag, whether
    # or not that product's price had ever been raised — so a garment published
    # after launch sold at base price and still accrued a payout obligation.
    prod_lines: Dict[str, list] = {}
    for li in (order.get("line_items") or []):
        pid = li.get("product_id")
        if pid is None:
            continue
        prod_lines.setdefault(str(pid), []).append((
            _fr_variant_gid(li.get("variant_id")),
            li.get("price"),
            int(li.get("quantity") or 0),
        ))
    if not prod_lines:
        return JSONResponse({"ok": True, "skipped": "no products"})

    # Which fundraiser-active store(s) do this order's products belong to, and
    # how many units of each actually carried the markup?
    #
    # States are cached per tag: this used to refetch the metaobject for every
    # tag on every product, which on a multi-line order is dozens of GraphQL
    # round trips inside Shopify's webhook timeout.
    state_cache: Dict[str, Dict[str, Any]] = {}
    handle_qty: Dict[str, int] = {}
    for pid, lines in prod_lines.items():
        for tag in _product_tags(pid):
            if tag not in state_cache:
                state_cache[tag] = _fr_get_state(tag)
            st = state_cache[tag]
            if not st.get("enabled"):
                continue
            paid_qty = _fr_collected_qty(st, lines)
            if paid_qty > 0:
                handle_qty[tag] = handle_qty.get(tag, 0) + paid_qty

    if not handle_qty:
        return JSONResponse({"ok": True, "updated": []})

    now_iso = datetime.now(timezone.utc).isoformat()
    updated = []
    for handle, qty in handle_qty.items():
        try:
            hit_goal = False
            # Re-read inside the lock. The state fetched above to decide which
            # stores this order touches is already stale by the time we write,
            # and the window between them is exactly where a concurrent order's
            # contribution used to disappear.
            with _fr_lock(handle):
                state = _fr_get_state(handle)
                if not state.get("enabled"):
                    continue
                ledger = state.get("ledger") or []
                if any(r.get("order_id") == order_id for r in ledger):
                    continue  # already counted this order
                amount = int(state.get("amount") or 0)
                contribution = amount * qty
                if contribution <= 0:
                    continue
                ledger.append({
                    "order_id": order_id, "amount": contribution, "qty": qty,
                    "created_at": now_iso, "paid": False,
                })
                state["ledger"] = ledger
                state["total_raised"] = float(state.get("total_raised", 0)) + contribution

                goal = float(state.get("goal") or 0)
                hit_goal = goal > 0 and state["total_raised"] >= goal and not state.get("goal_met_notified")
                if hit_goal:
                    state["goal_met_notified"] = True

                _fr_set_state(handle, state)

            # Outside the lock: SMTP is slow and must not hold up the next order.
            if hit_goal:
                _fr_send_goal_email(handle, state)
            updated.append(handle)
        except Exception as e:
            print(f"[fundraising] order-paid update failed for {handle}: {e}")

    return JSONResponse({"ok": True, "updated": updated})


# ----------------------------
# Fundraising — refunds and cancellations (reverse what was never earned)
# ----------------------------
# Only orders/paid was ever handled, so a refunded or cancelled order kept its
# ledger row and was transferred to the cause on Friday: the shopper got their
# money back and the cause got paid anyway, out of the platform's pocket.
#
# Reversals are appended as negative ledger rows rather than edited into the
# originals. That keeps the ledger an append-only record of what happened, makes
# the webhook idempotent on Shopify's retries (the reversal carries its own
# order_id), and works identically whether or not the original row has already
# been paid out — an unpaid row is cancelled out inside the same batch, and a
# paid one nets against the next.

def _fr_reverse_order(handle: str, state: Dict[str, Any], *, original_order_id: str,
                      reversal_id: str, refunded_qty: int) -> Optional[Dict[str, Any]]:
    """Build the negative ledger row for a refund, or None if nothing to do."""
    ledger = state.get("ledger") or []
    if any(r.get("order_id") == reversal_id for r in ledger):
        return None  # already reversed (webhook retry)

    original = next(
        (r for r in ledger if r.get("order_id") == original_order_id and float(r.get("amount", 0)) > 0),
        None,
    )
    if original is None:
        return None  # never credited — nothing to give back

    credited_qty = int(original.get("qty") or 0)
    credited_amount = float(original.get("amount") or 0)
    if credited_qty <= 0 or credited_amount <= 0:
        return None

    # Never reverse more than was credited. A shopper can be refunded for units
    # bought before the fundraiser started, or for a product that never carried
    # the markup, and neither put anything in the ledger.
    qty = min(int(refunded_qty), credited_qty)
    if qty <= 0:
        return None
    amount = round(credited_amount * (qty / credited_qty), 2)

    return {
        "order_id": reversal_id,
        "reverses": original_order_id,
        "amount": -amount,
        "qty": -qty,
        # Dated to the original contribution, not to now: a reversal must be
        # eligible to offset at least as soon as the row it cancels, otherwise
        # the refunded money is paid out on Friday and clawed back a week later.
        "created_at": original.get("created_at") or datetime.now(timezone.utc).isoformat(),
        "paid": False,
        "kind": "reversal",
    }


def _fr_apply_reversals(reversal_id: str, order_id: str, prod_qty: Dict[str, int]) -> list:
    """Reverse a refund/cancellation across every fundraiser it touched."""
    state_cache: Dict[str, Dict[str, Any]] = {}
    handle_qty: Dict[str, int] = {}
    for pid, qty in prod_qty.items():
        if qty <= 0:
            continue
        for tag in _product_tags(pid):
            if tag not in state_cache:
                state_cache[tag] = _fr_get_state(tag)
            # Deliberately not gated on enabled: a fundraiser that has since
            # been stopped can still hold unpaid rows for this order.
            if not state_cache[tag]:
                continue
            handle_qty[tag] = handle_qty.get(tag, 0) + qty

    reversed_handles = []
    for handle, qty in handle_qty.items():
        try:
            with _fr_lock(handle):
                state = _fr_get_state(handle)
                row = _fr_reverse_order(handle, state, original_order_id=order_id,
                                        reversal_id=reversal_id, refunded_qty=qty)
                if row is None:
                    continue
                ledger = state.get("ledger") or []
                ledger.append(row)
                state["ledger"] = ledger
                state["total_raised"] = round(
                    max(0.0, float(state.get("total_raised", 0)) + float(row["amount"])), 2
                )
                _fr_set_state(handle, state)
            _fr_log("ledger:reversed", handle, order_id=order_id,
                    reversal_id=reversal_id, amount=row["amount"])
            reversed_handles.append(handle)
        except Exception as e:
            print(f"[fundraising] reversal failed for {handle} ({reversal_id}): {e}")
    return reversed_handles


@app.post("/webhooks/fundraising/refund")
async def fundraising_refund(request: Request):
    """Shopify refunds/create webhook — reverse the refunded units."""
    raw = await request.body()
    if not _verify_shopify_webhook(raw, request.headers.get("X-Shopify-Hmac-Sha256", "")):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    try:
        refund = json.loads(raw.decode("utf-8"))
    except Exception:
        return JSONResponse({"error": "bad json"}, status_code=400)

    refund_id = str(refund.get("id") or "").strip()
    order_id = str(refund.get("order_id") or "").strip()
    if not refund_id or not order_id:
        return JSONResponse({"ok": True, "skipped": "no_refund_or_order_id"})

    prod_qty: Dict[str, int] = {}
    for rli in (refund.get("refund_line_items") or []):
        li = (rli or {}).get("line_item") or {}
        pid = li.get("product_id")
        if pid is None:
            continue
        prod_qty[str(pid)] = prod_qty.get(str(pid), 0) + int((rli or {}).get("quantity") or 0)
    if not prod_qty:
        return JSONResponse({"ok": True, "skipped": "no_refunded_line_items"})

    handles = _fr_apply_reversals(f"refund:{refund_id}", order_id, prod_qty)
    return JSONResponse({"ok": True, "reversed": handles})


@app.post("/webhooks/fundraising/order-cancelled")
async def fundraising_order_cancelled(request: Request):
    """Shopify orders/cancelled webhook — reverse the whole order.

    A cancellation is not always accompanied by a refunds/create event (an
    unfulfilled order can be cancelled without one), so this is handled
    separately. Its reversal id is distinct from any refund's, and
    _fr_reverse_order caps the total at what was credited, so an order that is
    both cancelled and refunded cannot be reversed twice over.
    """
    raw = await request.body()
    if not _verify_shopify_webhook(raw, request.headers.get("X-Shopify-Hmac-Sha256", "")):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    try:
        order = json.loads(raw.decode("utf-8"))
    except Exception:
        return JSONResponse({"error": "bad json"}, status_code=400)

    order_id = str(order.get("id") or "").strip() or str(order.get("order_number") or "").strip()
    if not order_id:
        return JSONResponse({"ok": True, "skipped": "no_order_id"})

    prod_qty: Dict[str, int] = {}
    for li in (order.get("line_items") or []):
        pid = li.get("product_id")
        if pid is None:
            continue
        prod_qty[str(pid)] = prod_qty.get(str(pid), 0) + int(li.get("quantity") or 0)
    if not prod_qty:
        return JSONResponse({"ok": True, "skipped": "no products"})

    handles = _fr_apply_reversals(f"cancel:{order_id}", order_id, prod_qty)
    return JSONResponse({"ok": True, "reversed": handles})


# ----------------------------
# Admin secret + cron secret helpers
# ----------------------------
# Fail closed: if ADMIN_SECRET is not explicitly configured, fall back to an
# unguessable random value (NOT the public editor secret) so the X-Admin-Secret
# path can never authenticate until the env var is set. Store-admin auth via the
# customer's storefront-admin--{handle} tag still works independently. This
# removes the previous footgun where ADMIN_SECRET defaulted to the editor secret,
# which is published in the storefront page source.
_ADMIN_SECRET = (os.getenv("ADMIN_SECRET") or "").strip()
if not _ADMIN_SECRET:
    print(
        "⚠️ ADMIN_SECRET not set — admin-secret auth disabled (fail closed). "
        "Set ADMIN_SECRET to enable the Admin Powers / relay path."
    )
    _ADMIN_SECRET = "unset-" + secrets.token_urlsafe(32)
_CRON_SECRET = os.getenv("CRON_SECRET", "").strip()


def _require_admin_secret(request: Request) -> Optional[JSONResponse]:
    """Return a 401 JSONResponse if X-Admin-Secret header is missing or wrong."""
    secret = request.headers.get("X-Admin-Secret", "").strip()
    if not secrets.compare_digest(secret, _ADMIN_SECRET):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    return None


def _require_cron_secret(request: Request) -> Optional[JSONResponse]:
    """Return a 401 JSONResponse if X-Cron-Secret header is missing or wrong."""
    secret = request.headers.get("X-Cron-Secret", "").strip()
    if not _CRON_SECRET:
        return JSONResponse({"error": "CRON_SECRET not configured on server"}, status_code=401)
    if not secrets.compare_digest(secret, _CRON_SECRET):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    return None


# ----------------------------
# Sleep-mode background runner
# ----------------------------
def _run_sleep_check_job(job_id: str) -> None:
    from shopify_sleep import run_sleep_check  # imported here to keep top-level imports clean

    _job_set(job_id, status="running", started_at=time.time())
    log: list = []
    try:
        run_sleep_check(log)
        _job_set(job_id, status="done", finished_at=time.time(), log=log)
    except Exception as e:
        _job_set(job_id, status="error", finished_at=time.time(), error=str(e), log=log)


def _run_store_sleep_job(job_id: str, handle: str) -> None:
    """Sleep a single store in the background."""
    from shopify_sleep import sleep_store
    from shopify_wakeup import _get_metaobject_id_by_handle

    _job_set(job_id, status="running", started_at=time.time())
    log: list = []

    def _log(msg: str) -> None:
        log.append(msg)
        print(msg)

    try:
        mo_id = _get_metaobject_id_by_handle(handle)
        if not mo_id:
            raise RuntimeError(f"Metaobject not found for handle {handle!r}")
        sleep_store(handle, mo_id, log)
        _job_set(job_id, status="done", finished_at=time.time(), log=log)
    except Exception as e:
        _job_set(job_id, status="error", finished_at=time.time(), error=str(e), log=log)


def _run_store_wakeup_job(job_id: str, handle: str) -> None:
    from shopify_wakeup import wakeup

    _job_set(job_id, status="running", started_at=time.time())
    log: list = []
    try:
        printful_job_id = wakeup(handle, log)
        _job_set(
            job_id,
            status="done",
            finished_at=time.time(),
            log=log,
            printful_job_id=printful_job_id,
        )
    except Exception as e:
        _job_set(job_id, status="failed", finished_at=time.time(), error=str(e), log=log)


def _delete_placement_overrides_for_store(handle: str, log: list, deleted_handles: set) -> int:
    """
    Clear overrides only for products actually removed from this store.
    Handle prefixes alone can match another store's products.
    """
    def _log(msg: str) -> None:
        log.append(msg)
        print(msg)

    list_query = """
    query ListPlacementOverrides($after: String) {
      metaobjects(type: "placement_override", first: 50, after: $after) {
        edges {
          node {
            id
            handle
            fields { key value }
          }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
    """

    delete_mutation = """
    mutation DeleteMetaobject($id: ID!) {
      metaobjectDelete(id: $id) {
        deletedId
        userErrors { field message }
      }
    }
    """

    to_delete = []
    cursor = None

    try:
        while True:
            variables: Dict[str, Any] = {}
            if cursor:
                variables["after"] = cursor
            data = _shopify_graphql(list_query, variables)
            metaobjects = (data.get("metaobjects") or {})

            for edge in (metaobjects.get("edges") or []):
                node = edge["node"]
                fields = {f["key"]: f["value"] for f in (node.get("fields") or [])}
                product_handle = fields.get("product_handle", "")
                if product_handle and product_handle in deleted_handles:
                    to_delete.append({"id": node["id"], "handle": node["handle"]})

            page_info = metaobjects.get("pageInfo") or {}
            if page_info.get("hasNextPage"):
                cursor = page_info.get("endCursor")
            else:
                break
    except Exception as e:
        _log(f"⚠️ Failed to list placement overrides: {e}")
        return 0

    if not to_delete:
        _log(f"ℹ️ No placement overrides found for store {handle!r} — nothing to clear")
        return 0

    _log(f"🗑️ Clearing {len(to_delete)} placement override(s) for {handle!r} (logo changed)")

    deleted = 0
    for item in to_delete:
        try:
            result = _shopify_graphql(delete_mutation, {"id": item["id"]})
            errs = (result.get("metaobjectDelete") or {}).get("userErrors") or []
            if errs:
                _log(f"  ⚠️ Delete {item['handle']}: userErrors {errs}")
            else:
                _log(f"  ✅ Deleted override: {item['handle']}")
                deleted += 1
        except Exception as e:
            _log(f"  ⚠️ Failed to delete {item['handle']}: {e}")

    _log(f"✅ Cleared {deleted}/{len(to_delete)} placement overrides for {handle!r}")
    return deleted


def _identity_store(handle: str, confirmation: Optional[str]):
    """Check current store state, including the saved name before any simultaneous rename."""
    try:
        store = _get_custom_shop(handle)
        if not store or not store.get("id"):
            return JSONResponse({"error": "Store not found."}, status_code=404)
        fields = store["fields"]
        if initial_build_pending(fields) or (fields.get("status") or "").strip().lower() == "waking":
            return JSONResponse({"error": "Wait for your store to finish building before saving."}, status_code=409)
        if confirmation is not None:
            current_name = (fields.get("name") or "").strip() or handle
            if confirmation.strip().casefold() != current_name.casefold():
                return JSONResponse({"error": "Type the current store name to replace all products."}, status_code=422)
            if _fr_get_state(handle).get("enabled"):
                return JSONResponse({"error": "End the active fundraiser before rebuilding your catalog."}, status_code=409)
        return store
    except Exception:
        return JSONResponse({"error": "Could not verify the store status. Try again."}, status_code=503)


def _run_store_update_settings_job(
    job_id: str,
    handle: str,
    store_name: Optional[str],
    logo_png: Optional[bytes],
    confirm_name: Optional[str],
    mo_id: str,
    primary_color: Optional[str] = None,
) -> None:
    """Update store display name, primary color, and/or main logo; optionally trigger sleep+rebuild."""
    _job_set(job_id, status="running", started_at=time.time())
    log: list = []

    def _log(msg: str) -> None:
        log.append(msg)
        print(msg)

    try:
        if confirm_name is not None and not logo_png:
            raise RuntimeError("Catalog replacement requires a finalized logo.")
        logo_file_gid: Optional[str] = None
        if logo_png:
            from shopify_provision import upload_png_to_shopify_files
            _log("⬆️  Uploading logo to Shopify Files…")
            logo_file_gid, logo_file_url = upload_png_to_shopify_files(
                logo_png,
                filename=f"{handle}_logo.png",
                alt=f"{handle} logo",
            )
            if not logo_file_gid or not logo_file_url:
                raise RuntimeError("Logo upload was not confirmed.")
            _log(f"✅ Logo uploaded: {logo_file_gid}")

        if confirm_name is not None:
            # The upload can take time. Revalidate before the first store mutation.
            store = _identity_store(handle, confirm_name)
            if isinstance(store, JSONResponse) or store["id"] != mo_id:
                raise RuntimeError("The store changed while the logo was being uploaded.")
            from shopify_sleep import sleep_store
            from shopify_wakeup import wakeup

        fields_to_update = []
        if store_name:
            fields_to_update.append({"key": "name", "value": store_name})
        if primary_color:
            fields_to_update.append({"key": "primary_color", "value": primary_color})
        if logo_file_gid:
            fields_to_update.append({"key": "logo", "value": logo_file_gid})

        if fields_to_update:
            update_q = """
            mutation metaobjectUpdate($id: ID!, $metaobject: MetaobjectUpdateInput!) {
              metaobjectUpdate(id: $id, metaobject: $metaobject) {
                metaobject { id }
                userErrors { field message }
              }
            }
            """
            upd = _shopify_graphql(update_q, {"id": mo_id, "metaobject": {"fields": fields_to_update}})
            result = upd.get("metaobjectUpdate") or {}
            errs = result.get("userErrors") or []
            if errs:
                raise RuntimeError(f"metaobjectUpdate userErrors: {json.dumps(errs)}")
            if (result.get("metaobject") or {}).get("id") != mo_id:
                raise RuntimeError("Shopify did not confirm this store update.")
            _log(f"✅ Metaobject updated: {[f['key'] for f in fields_to_update]}")
        else:
            _log("ℹ️  No metaobject fields to update")

        if confirm_name is not None:
            _log("😴 Starting sleep (deleting products)…")
            deleted = sleep_store(handle, mo_id, log, strict=True)
            if deleted:
                _delete_placement_overrides_for_store(handle, log, deleted)
            _log("✅ Store slept — triggering wakeup/rebuild…")
            printful_job_id = wakeup(handle, log)
            _log(f"✅ Wakeup triggered (Printful job: {printful_job_id})")

        _job_set(job_id, status="done", finished_at=time.time(), log=log)

    except Exception as e:
        _log(f"❌ Error: {e}")
        _job_set(job_id, status="error", finished_at=time.time(), error=str(e), log=log)

# ----------------------------
# Color-selection helpers
# ----------------------------
_COLOR_SELECTION_TYPE = "store_color_selection"
_VALID_SHIRT_VARIANTS = {"bc3413", "bc3001y", "nl6733", "mc1790", "cc1467y", "m2580"}


def _ensure_color_selection_definition() -> None:
    """
    Ensure the store_color_selection metaobject definition exists in Shopify.
    Creates it with the required fields if it does not exist yet.
    """
    check_q = """
    query GetMetaobjectDefinition($type: String!) {
      metaobjectDefinitionByType(type: $type) { id type }
    }
    """
    data = _shopify_graphql(check_q, {"type": _COLOR_SELECTION_TYPE})
    if (data.get("metaobjectDefinitionByType") or {}).get("id"):
        return  # already exists

    create_q = """
    mutation CreateMetaobjectDefinition($definition: MetaobjectDefinitionCreateInput!) {
      metaobjectDefinitionCreate(definition: $definition) {
        metaobjectDefinition { id type }
        userErrors { field message }
      }
    }
    """
    field_defs = [
        {"key": "store_handle", "type": "single_line_text_field"},
        {"key": "shirt_variant", "type": "single_line_text_field"},
        {"key": "color_1", "type": "single_line_text_field"},
        {"key": "color_2", "type": "single_line_text_field"},
        {"key": "color_3", "type": "single_line_text_field"},
        {"key": "updated_at", "type": "single_line_text_field"},
    ]
    result = _shopify_graphql(
        create_q,
        {
            "definition": {
                "type": _COLOR_SELECTION_TYPE,
                "name": "Store Color Selection",
                "fieldDefinitions": field_defs,
            }
        },
    )
    errs = (result.get("metaobjectDefinitionCreate") or {}).get("userErrors") or []
    if errs:
        raise RuntimeError(f"metaobjectDefinitionCreate userErrors: {json.dumps(errs)}")


def _upsert_color_selection(store_handle: str, shirt_variant: str, colors: list) -> None:
    """
    Upsert a store_color_selection metaobject for the given store + shirt variant.
    handle format: {store_handle}--{shirt_variant}
    """
    mo_handle = f"{store_handle}--{shirt_variant}"
    now_str = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    fields = [
        {"key": "store_handle", "value": store_handle},
        {"key": "shirt_variant", "value": shirt_variant},
        {"key": "color_1", "value": colors[0] if len(colors) > 0 else ""},
        {"key": "color_2", "value": colors[1] if len(colors) > 1 else ""},
        {"key": "color_3", "value": colors[2] if len(colors) > 2 else ""},
        {"key": "updated_at", "value": now_str},
    ]

    # Check if it already exists
    find_q = """
    query GetColorSelection($handle: MetaobjectHandleInput!) {
      metaobjectByHandle(handle: $handle) { id }
    }
    """
    data = _shopify_graphql(find_q, {"handle": {"type": _COLOR_SELECTION_TYPE, "handle": mo_handle}})
    existing = (data.get("metaobjectByHandle") or {}).get("id")

    if existing:
        update_q = """
        mutation UpdateColorSelection($id: ID!, $metaobject: MetaobjectUpdateInput!) {
          metaobjectUpdate(id: $id, metaobject: $metaobject) {
            metaobject { id }
            userErrors { field message }
          }
        }
        """
        result = _shopify_graphql(update_q, {"id": existing, "metaobject": {"fields": fields}})
        errs = (result.get("metaobjectUpdate") or {}).get("userErrors") or []
        if errs:
            raise RuntimeError(f"metaobjectUpdate userErrors: {json.dumps(errs)}")
    else:
        create_q = """
        mutation CreateColorSelection($metaobject: MetaobjectCreateInput!) {
          metaobjectCreate(metaobject: $metaobject) {
            metaobject { id }
            userErrors { field message }
          }
        }
        """
        result = _shopify_graphql(
            create_q,
            {
                "metaobject": {
                    "type": _COLOR_SELECTION_TYPE,
                    "handle": mo_handle,
                    "fields": fields,
                }
            },
        )
        errs = (result.get("metaobjectCreate") or {}).get("userErrors") or []
        if errs:
            raise RuntimeError(f"metaobjectCreate userErrors: {json.dumps(errs)}")


def _run_store_color_rebuild_job(job_id: str, handle: str) -> None:
    """Sleep then wake up a store to apply new color selections."""
    from shopify_sleep import sleep_store
    from shopify_wakeup import wakeup, _get_metaobject_id_by_handle

    _job_set(job_id, status="running", started_at=time.time())
    log: list = []

    def _log(msg: str) -> None:
        log.append(msg)
        print(msg)

    try:
        mo_id = _get_metaobject_id_by_handle(handle)
        if not mo_id:
            raise RuntimeError(f"Metaobject not found for handle {handle!r}")

        _log("😴 Starting sleep (deleting products)…")
        sleep_store(handle, mo_id, log)
        _log("✅ Store slept — triggering wakeup/rebuild…")
        printful_job_id = wakeup(handle, log)
        _log(f"✅ Wakeup triggered (Printful job: {printful_job_id})")

        _job_set(job_id, status="done", finished_at=time.time(), log=log)
    except Exception as e:
        _log(f"❌ Error: {e}")
        _job_set(job_id, status="error", finished_at=time.time(), error=str(e), log=log)


# ----------------------------
# Sleep-mode endpoints
# ----------------------------
@app.post("/admin/sleep-check")
async def admin_sleep_check(request: Request):
    """
    Admin-only. Run the full sleep check across all stores in the background.
    Header: X-Admin-Secret: <ADMIN_SECRET>
    Returns: {"status": "ok", "job_id": "..."}
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    job_id = str(uuid.uuid4())
    _job_set(job_id, status="queued", created_at=time.time(), log=[])
    t = threading.Thread(target=_run_sleep_check_job, args=(job_id,), daemon=True)
    t.start()
    return {"status": "ok", "job_id": job_id}


@app.post("/admin/sleep-check/cron")
async def admin_sleep_check_cron(request: Request):
    """
    Cron-triggered sleep check. Validate with X-Cron-Secret header.
    Called by Railway cron or an external scheduler once per day.
    Returns: {"status": "ok", "job_id": "..."}
    """
    denied = _require_cron_secret(request)
    if denied is not None:
        return denied

    job_id = str(uuid.uuid4())
    _job_set(job_id, status="queued", created_at=time.time(), log=[])
    t = threading.Thread(target=_run_sleep_check_job, args=(job_id,), daemon=True)
    t.start()
    return {"status": "ok", "job_id": job_id}


@app.post("/admin/store/{handle}/sleep")
async def admin_store_sleep(handle: str, request: Request):
    """
    Admin-only. Manually put a specific store to sleep immediately.
    Header: X-Admin-Secret: <ADMIN_SECRET>
    Returns: {"status": "ok", "job_id": "..."}
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    job_id = str(uuid.uuid4())
    _job_set(job_id, status="queued", handle=handle, created_at=time.time(), log=[])
    t = threading.Thread(target=_run_store_sleep_job, args=(job_id, handle), daemon=True)
    t.start()
    return {"status": "ok", "job_id": job_id}


@app.post("/admin/store/{handle}/wakeup")
@app.post("/api/store/{handle}/wakeup")
async def admin_store_wakeup(handle: str, request: Request):
    """
    Admin-only. Wake up a sleeping store by re-running Printful Automation.
    Also accessible at POST /api/store/{handle}/wakeup (alias).
    Header: X-Admin-Secret: <ADMIN_SECRET>
    Returns: {"status": "ok", "job_id": "..."}
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    job_id = str(uuid.uuid4())
    _job_set(job_id, status="queued", handle=handle, created_at=time.time(), log=[])
    t = threading.Thread(target=_run_store_wakeup_job, args=(job_id, handle), daemon=True)
    t.start()
    return {"status": "ok", "job_id": job_id}


@app.post("/admin/store/{handle}/update-identity")
@app.post("/admin/store/{handle}/update-settings")
async def admin_store_update_settings(
    handle: str,
    request: Request,
    store_name: Optional[str] = Form(None),
    primary_color: Optional[str] = Form(None),
    main_session_id: Optional[str] = Form(None),
    storefront_logo_file: Optional[UploadFile] = File(None),
    logo_mode: Optional[str] = Form(None),
    confirm_rebuild: Optional[str] = Form(None),
    confirm_name: Optional[str] = Form(None),
):
    """Save store identity. Only an explicitly confirmed logo replacement rebuilds the catalog.

    For a rebuild, send logo_mode=rebuild, confirm_rebuild=<store handle> and
    confirm_name=<current display name>. A rename in the same request is allowed.
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = handle.strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", handle):
        return JSONResponse({"error": "Invalid store handle."}, status_code=400)
    form = await request.form()
    if any(len(form.getlist(key)) != 1 for key in form):
        return JSONResponse({"error": "Submit each setting only once."}, status_code=422)
    store_name = (store_name or "").strip() or None
    primary_color = (primary_color or "").strip() or None
    main_session_id = (main_session_id or "").strip() or None

    has_file = storefront_logo_file is not None and (storefront_logo_file.filename or "").strip()
    if not any([store_name, primary_color, main_session_id, has_file]):
        return JSONResponse(
            {"error": "At least one of store_name, primary_color, main_session_id, or storefront_logo_file is required"},
            status_code=400,
        )

    # Fail closed for old tabs and malformed input: a logo upload must never implicitly delete products.
    has_logo = bool(main_session_id or has_file)
    if has_logo and logo_mode not in ("storefront_only", "rebuild"):
        return JSONResponse({"error": "Choose how to change your logo. Refresh Admin Powers and try again."}, status_code=422)
    if (not has_logo and logo_mode) or (has_file and main_session_id):
        return JSONResponse({"error": "Choose one new logo."}, status_code=422)
    needs_rebuild = logo_mode == "rebuild"
    if needs_rebuild and (confirm_rebuild != handle or not (confirm_name or "").strip()):
        return JSONResponse({"error": "Confirm that you want to replace this store’s entire product catalog."}, status_code=422)
    if not needs_rebuild and (confirm_name or confirm_rebuild):
        return JSONResponse({"error": "Check the logo change option and try again."}, status_code=422)
    if primary_color and (has_logo or request.url.path.endswith("/update-identity")):
        return JSONResponse({"error": "Save color changes separately from a logo-only update."}, status_code=422)
    logo_png = None
    if main_session_id:
        # Freeze the exact version chosen in the uploader, never a mutable working copy.
        try:
            if str(uuid.UUID(main_session_id)) != main_session_id:
                raise ValueError("Invalid upload session.")
            logo_png = await run_in_threadpool(_paths(main_session_id)["final"].read_bytes)
            if not logo_png:
                raise ValueError("Empty upload.")
        except (ValueError, OSError):
            return JSONResponse({"error": "Upload expired or unfinished. Choose the logo again."}, status_code=422)
    elif has_file:
        try:
            ct = (storefront_logo_file.content_type or "").lower()
            if ct and not ct.startswith("image/"):
                return JSONResponse({"error": "storefront_logo_file is not a valid image"}, status_code=400)

            file_bytes = await _read_upload_limited(storefront_logo_file, MAX_UPLOAD_BYTES)
            if not file_bytes:
                return JSONResponse({"error": "storefront_logo_file upload was empty"}, status_code=400)
            img = await run_in_threadpool(_pil_open_safe, file_bytes)
        except ValueError as e:
            if str(e) == "too_large":
                return JSONResponse({"error": f"File too large (max {MAX_UPLOAD_MB}MB)"}, status_code=413)
            if str(e) == "too_many_pixels":
                return JSONResponse({"error": "Image resolution too large. Please upload a smaller image."}, status_code=413)
            return JSONResponse({"error": "storefront_logo_file is not a valid image"}, status_code=400)

        logo_png = await run_in_threadpool(_pil_to_png_bytes, img)

    confirmation = confirm_name if needs_rebuild else None
    store = await run_in_threadpool(_identity_store, handle, confirmation)
    if isinstance(store, JSONResponse):
        return store
    # Suppress duplicate rebuilds from a retried form. Do not put upload IDs or
    # artwork in job records shared with the general status endpoint.
    rebuild_key = None
    if needs_rebuild:
        token = main_session_id or hashlib.sha256(logo_png).hexdigest()
        rebuild_key = hashlib.sha256(json.dumps([handle, token, store_name]).encode()).hexdigest()
    job_id = str(uuid.uuid4())
    with _JOBS_LOCK:
        for existing_id, job in _JOBS.items():
            if job.get("handle") != handle:
                continue
            if rebuild_key and job.get("rebuild_key") == rebuild_key:
                return {"status": "ok", "job_id": existing_id, "needs_rebuild": True}
            if job.get("status") in ("queued", "running"):
                return JSONResponse({"error": "A store update is already running."}, status_code=409)
        _JOBS[job_id] = dict(status="queued", handle=handle, kind="identity", created_at=time.time(),
                             rebuild_key=rebuild_key, log=[])
    t = threading.Thread(
        target=_run_store_update_settings_job,
        args=(job_id, handle, store_name, logo_png, confirmation, store["id"], primary_color),
        daemon=True,
    )
    try:
        t.start()
    except RuntimeError:
        with _JOBS_LOCK:
            _JOBS.pop(job_id, None)
        return JSONResponse({"error": "Could not start this update. Please try again."}, status_code=503)
    return {"status": "ok", "job_id": job_id, "needs_rebuild": needs_rebuild}


@app.get("/admin/store/{handle}/identity-job/{job_id}")
def admin_identity_job(handle: str, job_id: str, request: Request):
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied
    job = _job_get(job_id)
    if not job or job.get("handle") != handle or job.get("kind") != "identity":
        return JSONResponse({"error": "Update not found."}, status_code=404)
    status = job.get("status")
    return {"status": status, "error": "Settings update failed. Contact Stella & Sage before retrying." if status == "error" else None}


@app.post("/admin/store/{handle}/color-selections")
async def admin_store_color_selections(handle: str, request: Request):
    """
    Admin-only. Save up to 3 shirt color selections for a store to a Shopify metaobject,
    then optionally trigger a sleep+rebuild.
    Auth: X-Admin-Secret header OR "secret" key in JSON body.
    Body JSON:
      {
        "shirt_variant": "bc3413",   (optional — defaults to "bc3413")
        "colors": ["Solid Black Triblend", "Navy Triblend", "Grey Triblend"],
        "rebuild": true,
        "secret": "<ADMIN_SECRET>"   (optional — alternative to X-Admin-Secret header)
      }
    Returns: {"status": "ok", "saved_colors": [...], "job_id": "..." or null}
    """
    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    # Auth: accept X-Admin-Secret header OR "secret" field in the JSON body
    header_secret = request.headers.get("X-Admin-Secret", "").strip()
    body_secret = (body.get("secret") or "").strip()
    if not secrets.compare_digest(header_secret, _ADMIN_SECRET) and not secrets.compare_digest(body_secret, _ADMIN_SECRET):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    shirt_variant = (body.get("shirt_variant") or "").strip()
    if not shirt_variant:
        shirt_variant = "bc3413"
    if shirt_variant not in _VALID_SHIRT_VARIANTS:
        return JSONResponse(
            {"error": f"shirt_variant must be one of: {sorted(_VALID_SHIRT_VARIANTS)}"},
            status_code=400,
        )

    colors = body.get("colors")
    if not isinstance(colors, list) or not (1 <= len(colors) <= 3):
        return JSONResponse({"error": "colors must be a list of 1–3 items"}, status_code=400)
    colors = [str(c).strip() for c in colors]
    if any(not c for c in colors):
        return JSONResponse({"error": "colors must not contain empty strings"}, status_code=400)

    rebuild = body.get("rebuild", True)
    if not isinstance(rebuild, bool):
        rebuild = bool(rebuild)

    locked = _initial_product_lock(handle)
    if locked is not None:
        return locked

    try:
        _ensure_color_selection_definition()
        _upsert_color_selection(store_handle=handle, shirt_variant=shirt_variant, colors=colors)
    except Exception as e:
        print(f"[color-selections] Failed to save: {e}")
        return JSONResponse({"error": "Failed to save color selections"}, status_code=500)

    job_id = None
    if rebuild:
        job_id = str(uuid.uuid4())
        _job_set(job_id, status="queued", handle=handle, created_at=time.time(), log=[])
        t = threading.Thread(
            target=_run_store_color_rebuild_job,
            args=(job_id, handle),
            daemon=True,
        )
        t.start()

    return {"status": "ok", "saved_colors": colors, "job_id": job_id}


@app.get("/admin/store/{handle}/color-selections")
async def admin_store_get_color_selections(handle: str, request: Request, shirt_variant: str = Query(...)):
    """
    Admin-only. Return the current saved color selections for a store + shirt variant.
    Header: X-Admin-Secret: <ADMIN_SECRET>
    Query param: shirt_variant (e.g. bc3413)
    Returns: {"colors": ["...", "..."] or null}
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    shirt_variant = (shirt_variant or "").strip()
    if shirt_variant not in _VALID_SHIRT_VARIANTS:
        return JSONResponse(
            {"error": f"shirt_variant must be one of: {sorted(_VALID_SHIRT_VARIANTS)}"},
            status_code=400,
        )

    mo_handle = f"{handle}--{shirt_variant}"
    find_q = """
    query GetColorSelection($handle: MetaobjectHandleInput!) {
      metaobjectByHandle(handle: $handle) {
        fields { key value }
      }
    }
    """
    try:
        data = _shopify_graphql(find_q, {"handle": {"type": _COLOR_SELECTION_TYPE, "handle": mo_handle}})
    except Exception as e:
        print(f"[color-selections] Shopify request failed: {e}")
        return JSONResponse({"error": "Shopify request failed"}, status_code=502)

    mo = data.get("metaobjectByHandle")
    if not mo:
        return {"colors": None}

    fields = {f["key"]: f["value"] for f in (mo.get("fields") or [])}
    colors = [fields[k] for k in ("color_1", "color_2", "color_3") if fields.get(k)]
    return {"colors": colors if colors else None}


@app.get("/admin/store/{handle}/color-rebuild-status")
async def admin_store_color_rebuild_status(
    handle: str,
    request: Request,
    job_id: str = Query(...),
    secret: str = Query(...),
):
    """
    Poll the status of a color-rebuild job launched by POST /admin/store/{handle}/color-selections.
    Auth: secret query param validated against ADMIN_SECRET (no custom header needed — browser-safe).
    Query params:
      job_id  — the job UUID returned by the color-selections POST
      secret  — ADMIN_SECRET value
    Returns:
      {"status": "queued"|"running"|"done"|"error", "log": [...], "error": null|"..."}
      {"status": "not_found"} when job_id is unknown
    """
    if not secrets.compare_digest((secret or "").strip(), _ADMIN_SECRET):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    job = _job_get((job_id or "").strip())
    if not job:
        return {"status": "not_found"}

    return {
        "status": job.get("status", "unknown"),
        "log": job.get("log", []),
        "error": job.get("error", None),
    }


@app.get("/admin/store/{handle}/status")
async def admin_store_status(handle: str, request: Request):
    """
    Admin-only. Returns metaobject status fields and last 20 log lines from wakeup jobs.
    Header: X-Admin-Secret: <ADMIN_SECRET>
    Returns: {"handle", "status", "slept_at", "last_active", "printful_automation_url", "recent_log"}
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    shop = os.getenv("SHOP", "").strip()
    api_version = os.getenv("API_VERSION", "2026-01").strip()
    access_token = os.getenv("CLIENT_SECRET", "").strip()
    metaobject_type = os.getenv("METAOBJECT_TYPE", "custom_shop").strip()
    printful_automation_url = os.getenv(
        "PRINTFUL_AUTOMATION_URL",
        "https://printfulautomation-production.up.railway.app",
    ).strip()

    if not shop or not access_token:
        return JSONResponse({"error": "Shopify not configured"}, status_code=503)

    q = """
    query getMetaobject($handle: MetaobjectHandleInput!) {
      metaobjectByHandle(handle: $handle) {
        id
        handle
        fields { key value }
      }
    }
    """
    gql_url = f"https://{shop}/admin/api/{api_version}/graphql.json"
    gql_headers = {
        "Content-Type": "application/json",
        "X-Shopify-Access-Token": access_token,
    }
    try:
        r = requests.post(
            gql_url,
            headers=gql_headers,
            json={"query": q, "variables": {"handle": {"type": metaobject_type, "handle": handle}}},
            timeout=30,
        )
        r.raise_for_status()
        payload = r.json()
    except Exception as e:
        return JSONResponse({"error": f"Shopify request failed: {e}"}, status_code=502)

    mo = (payload.get("data") or {}).get("metaobjectByHandle")
    if not mo:
        return JSONResponse({"error": "Store not found"}, status_code=404)

    def _field(key: str) -> Optional[str]:
        for f in (mo.get("fields") or []):
            if f.get("key") == key:
                return f.get("value") or None
        return None

    # Collect last 20 log lines from any wakeup jobs for this handle
    recent_log: list = []
    with _JOBS_LOCK:
        jobs_snapshot = list(_JOBS.values())
    for j in jobs_snapshot:
        if j.get("handle") == handle:
            recent_log.extend(j.get("log") or [])
    recent_log = recent_log[-20:]

    return {
        "handle": handle,
        "status": _field("status"),
        "slept_at": _field("slept_at"),
        "last_active": _field("last_active"),
        "printful_automation_url": printful_automation_url,
        "recent_log": recent_log,
    }


@app.post("/admin/store/{handle}/reset-status")
async def admin_store_reset_status(handle: str, request: Request):
    """
    Admin-only. Reset a store's metaobject status back to 'sleeping'.
    Useful for stores stuck in 'waking' due to a failed wakeup attempt.
    Header: X-Admin-Secret: <ADMIN_SECRET>
    Body JSON (optional): {"status": "sleeping"}  -- defaults to "sleeping"
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    try:
        body = await request.json()
    except Exception:
        body = {}

    new_status = (body.get("status") or "sleeping").strip()
    allowed = {"sleeping", "active", "waking"}
    if new_status not in allowed:
        return JSONResponse({"error": f"status must be one of: {allowed}"}, status_code=400)

    shop = os.getenv("SHOP", "").strip()
    api_version = os.getenv("API_VERSION", "2026-01").strip()
    access_token = os.getenv("CLIENT_SECRET", "").strip()
    metaobject_type = os.getenv("METAOBJECT_TYPE", "custom_shop").strip()

    find_q = """
    query getMetaobject($handle: MetaobjectHandleInput!) {
      metaobjectByHandle(handle: $handle) { id }
    }
    """
    update_q = """
    mutation metaobjectUpdate($id: ID!, $metaobject: MetaobjectUpdateInput!) {
      metaobjectUpdate(id: $id, metaobject: $metaobject) {
        metaobject { id }
        userErrors { field message }
      }
    }
    """

    url = f"https://{shop}/admin/api/{api_version}/graphql.json"
    headers_gql = {"Content-Type": "application/json", "X-Shopify-Access-Token": access_token}

    try:
        r = requests.post(
            url,
            headers=headers_gql,
            json={"query": find_q, "variables": {"handle": {"type": metaobject_type, "handle": handle}}},
            timeout=30,
        )
        r.raise_for_status()
        mo = (r.json().get("data") or {}).get("metaobjectByHandle")
        if not mo:
            return JSONResponse({"error": "Store not found"}, status_code=404)
        mo_id = mo["id"]

        r2 = requests.post(
            url,
            headers=headers_gql,
            json={"query": update_q, "variables": {"id": mo_id, "metaobject": {"fields": [{"key": "status", "value": new_status}]}}},
            timeout=30,
        )
        r2.raise_for_status()
        errs = ((r2.json().get("data") or {}).get("metaobjectUpdate") or {}).get("userErrors") or []
        if errs:
            return JSONResponse({"error": f"userErrors: {errs}"}, status_code=500)

        return {"status": "ok", "handle": handle, "new_status": new_status}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.post("/admin/store/{handle}/add-member")
async def admin_store_add_member(handle: str, request: Request):
    """
    Admin-only. Add a customer to a store by email (God Mode).
    Header: X-Admin-Secret: <ADMIN_SECRET>
    Body JSON: {"email": "user@example.com"}
    Returns: {"ok": true, "customer_id": "...", "email": "...", "tag_added": "storefront-member--{handle}"}
         or: {"ok": true, "already_member": true}
         or: {"error": "..."} with status 502
    Returns 404 with a helpful message if the customer does not exist in Shopify.
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    email = (body.get("email") or "").strip()
    if not email:
        return JSONResponse({"error": "email is required"}, status_code=400)

    member_tag = f"storefront-member--{handle}"

    try:
        # Look up customer by email
        find_q = """
        query findCustomerByEmail($query: String!) {
          customers(first: 1, query: $query) {
            edges {
              node {
                id
                email
                tags
              }
            }
          }
        }
        """
        data = _shopify_graphql(find_q, {"query": f"email:{email}"})
        edges = (data.get("customers") or {}).get("edges") or []

        if not edges:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "No account found. Ask them to create an account at stellasageco.com then try again.",
                    "not_found": True,
                },
                status_code=404,
            )

        customer = edges[0]["node"]
        customer_gid = customer["id"]
        customer_email = customer["email"]
        existing_tags = customer.get("tags") or []

        if member_tag in existing_tags:
            return JSONResponse({"ok": True, "already_member": True})

        # Add the tag (merge-safe)
        new_tags = existing_tags + [member_tag]
        update_q = """
        mutation customerUpdate($input: CustomerInput!) {
          customerUpdate(input: $input) {
            customer { id tags }
            userErrors { field message }
          }
        }
        """
        res = _shopify_graphql(update_q, {"input": {"id": customer_gid, "tags": new_tags}})
        errs = (res.get("customerUpdate") or {}).get("userErrors") or []
        if errs:
            raise RuntimeError(f"customerUpdate userErrors: {json.dumps(errs)}")

        return {"ok": True, "customer_id": customer_gid, "email": customer_email, "tag_added": member_tag}

    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.post("/admin/store/{handle}/add-admin")
async def admin_store_add_admin(handle: str, request: Request):
    """
    Admin-only. Add a customer as an admin of a store by email.
    Adds BOTH storefront-admin--{handle} AND storefront-member--{handle} tags.
    Header: X-Admin-Secret: <ADMIN_SECRET>
    Body JSON: {"email": "user@example.com"}
    Returns 404 with a helpful message if the customer does not exist in Shopify.
    Returns: {"ok": true, "email": "...", "tags_added": [...]}
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    email = (body.get("email") or "").strip()
    if not email:
        return JSONResponse({"error": "email is required"}, status_code=400)

    member_tag = f"storefront-member--{handle}"
    admin_tag = f"storefront-admin--{handle}"
    desired_tags = [member_tag, admin_tag]

    try:
        find_q = """
        query findCustomerByEmail($query: String!) {
          customers(first: 1, query: $query) {
            edges {
              node {
                id
                email
                tags
              }
            }
          }
        }
        """
        data = _shopify_graphql(find_q, {"query": f"email:{email}"})
        edges = (data.get("customers") or {}).get("edges") or []

        if not edges:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "No account found. Ask them to create an account at stellasageco.com then try again.",
                    "not_found": True,
                },
                status_code=404,
            )

        customer = edges[0]["node"]
        customer_gid = customer["id"]
        customer_email = customer["email"]
        existing_tags = customer.get("tags") or []

        tags_added = [t for t in desired_tags if t not in existing_tags]
        if not tags_added:
            return {"ok": True, "email": customer_email, "tags_added": []}

        new_tags = existing_tags + tags_added
        update_q = """
        mutation customerUpdate($input: CustomerInput!) {
          customerUpdate(input: $input) {
            customer { id tags }
            userErrors { field message }
          }
        }
        """
        res = _shopify_graphql(update_q, {"input": {"id": customer_gid, "tags": new_tags}})
        errs = (res.get("customerUpdate") or {}).get("userErrors") or []
        if errs:
            raise RuntimeError(f"customerUpdate userErrors: {json.dumps(errs)}")

        return {"ok": True, "email": customer_email, "tags_added": tags_added}

    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.post("/admin/store/{handle}/remove-member")
async def admin_store_remove_member(handle: str, request: Request):
    """
    Admin-only. Fully remove a customer from a store (removes both member and admin tags).
    Header: X-Admin-Secret: <ADMIN_SECRET>
    Body JSON: {"email": "user@example.com"}
    Returns 404 if customer not found.
    Returns: {"ok": true, "email": "..."}
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    email = (body.get("email") or "").strip()
    if not email:
        return JSONResponse({"error": "email is required"}, status_code=400)

    member_tag = f"storefront-member--{handle}"
    admin_tag = f"storefront-admin--{handle}"

    try:
        find_q = """
        query findCustomerByEmail($query: String!) {
          customers(first: 1, query: $query) {
            edges {
              node {
                id
                email
                tags
              }
            }
          }
        }
        """
        data = _shopify_graphql(find_q, {"query": f"email:{email}"})
        edges = (data.get("customers") or {}).get("edges") or []
        if not edges:
            return JSONResponse({"error": "Customer not found"}, status_code=404)

        customer = edges[0]["node"]
        customer_gid = customer["id"]
        customer_email = customer["email"]
        existing_tags = customer.get("tags") or []

        tags_to_remove = {member_tag, admin_tag}
        new_tags = [t for t in existing_tags if t not in tags_to_remove]

        if len(new_tags) < len(existing_tags):
            update_q = """
            mutation customerUpdate($input: CustomerInput!) {
              customerUpdate(input: $input) {
                customer { id tags }
                userErrors { field message }
              }
            }
            """
            res = _shopify_graphql(update_q, {"input": {"id": customer_gid, "tags": new_tags}})
            errs = (res.get("customerUpdate") or {}).get("userErrors") or []
            if errs:
                raise RuntimeError(f"customerUpdate userErrors: {json.dumps(errs)}")

        return {"ok": True, "email": customer_email}

    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.post("/admin/store/{handle}/remove-admin")
async def admin_store_remove_admin(handle: str, request: Request):
    """
    Admin-only. Demote an admin to a regular member (removes admin tag, keeps member tag).
    Blocked if the customer is the last admin of the store.
    Header: X-Admin-Secret: <ADMIN_SECRET>
    Body JSON: {"email": "user@example.com"}
    Returns: {"ok": true, "email": "..."}
         or: {"error": "Cannot remove the last admin of a store"} with status 400
         or: {"error": "Customer not found"} with status 404
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    email = (body.get("email") or "").strip()
    if not email:
        return JSONResponse({"error": "email is required"}, status_code=400)

    admin_tag = f"storefront-admin--{handle}"

    try:
        find_q = """
        query findCustomerByEmail($query: String!) {
          customers(first: 1, query: $query) {
            edges {
              node {
                id
                email
                tags
              }
            }
          }
        }
        """
        data = _shopify_graphql(find_q, {"query": f"email:{email}"})
        edges = (data.get("customers") or {}).get("edges") or []
        if not edges:
            return JSONResponse({"error": "Customer not found"}, status_code=404)

        customer = edges[0]["node"]
        customer_gid = customer["id"]
        customer_email = customer["email"]
        existing_tags = customer.get("tags") or []

        admins_q = f"""
        query {{
          customers(first: 10, query: "tag:{admin_tag}") {{
            edges {{
              node {{
                id
                email
              }}
            }}
          }}
        }}
        """
        admins_data = _shopify_graphql(admins_q, {})
        all_admin_edges = (admins_data.get("customers") or {}).get("edges") or []
        if len(all_admin_edges) == 1 and all_admin_edges[0]["node"]["id"] == customer_gid:
            return JSONResponse({"error": "Cannot remove the last admin of a store"}, status_code=400)

        if admin_tag not in existing_tags:
            return {"ok": True, "email": customer_email}

        # Remove only the admin tag
        new_tags = [t for t in existing_tags if t != admin_tag]
        update_q = """
        mutation customerUpdate($input: CustomerInput!) {
          customerUpdate(input: $input) {
            customer { id tags }
            userErrors { field message }
          }
        }
        """
        res = _shopify_graphql(update_q, {"input": {"id": customer_gid, "tags": new_tags}})
        errs = (res.get("customerUpdate") or {}).get("userErrors") or []
        if errs:
            raise RuntimeError(f"customerUpdate userErrors: {json.dumps(errs)}")

        return {"ok": True, "email": customer_email}

    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.get("/admin/store/{handle}/members")
async def admin_store_list_members(handle: str, request: Request):
    """
    Admin-only. List all members and admins for a store.
    Header: X-Admin-Secret: <ADMIN_SECRET>
    Returns: {"ok": true, "members": [{"email": "...", "is_admin": bool}], "total": N}
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    member_tag = f"storefront-member--{handle}"
    admin_tag = f"storefront-admin--{handle}"

    try:
        search_q = """
        query findCustomersByTag($query: String!) {
          customers(first: 250, query: $query) {
            edges {
              node {
                id
                email
                tags
              }
            }
          }
        }
        """

        # Fetch members and admins in parallel via separate queries
        members_data = _shopify_graphql(search_q, {"query": f"tag:{member_tag}"})
        admins_data = _shopify_graphql(search_q, {"query": f"tag:{admin_tag}"})

        member_edges = (members_data.get("customers") or {}).get("edges") or []
        admin_edges = (admins_data.get("customers") or {}).get("edges") or []

        # Build a combined deduplicated map keyed by customer GID
        customer_map: Dict[str, Dict[str, Any]] = {}
        for edge in member_edges:
            node = edge["node"]
            customer_map[node["id"]] = {"email": node["email"], "is_admin": False}
        for edge in admin_edges:
            node = edge["node"]
            if node["id"] in customer_map:
                customer_map[node["id"]]["is_admin"] = True
            else:
                customer_map[node["id"]] = {"email": node["email"], "is_admin": True}

        members_list = sorted(customer_map.values(), key=lambda x: x["email"])
        return {"ok": True, "members": members_list, "total": len(members_list)}

    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)




@app.get("/admin/setup-blog")
async def admin_setup_blog(request: Request):
    """One-time blog seeder for SEO/AI discoverability.

    Creates the "News" blog (if missing) and publishes the prefilled articles
    from blog_seed.py. Idempotent: articles whose handle already exists are
    skipped, so re-running is always safe.

    Auth: X-Admin-Secret header OR ?secret= query param (same ADMIN_SECRET).
    """
    supplied = (request.headers.get("X-Admin-Secret") or request.query_params.get("secret") or "").strip()
    if not secrets.compare_digest(supplied, _ADMIN_SECRET):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    shop = os.getenv("SHOP", "").strip()
    api_version = os.getenv("API_VERSION", "2026-01").strip()
    access_token = os.getenv("CLIENT_SECRET", "").strip()
    if not shop or not access_token:
        return JSONResponse({"error": "Shopify not configured"}, status_code=503)

    from blog_seed import BLOG_TITLE, BLOG_HANDLE, AUTHOR, SEED_ARTICLES

    base = f"https://{shop}/admin/api/{api_version}"
    hdrs = {"Content-Type": "application/json", "X-Shopify-Access-Token": access_token}

    created, skipped, errors, updated = [], [], [], []
    try:
        # 1) Find or create the blog
        r = requests.get(f"{base}/blogs.json", headers=hdrs, timeout=30)
        r.raise_for_status()
        blogs = (r.json() or {}).get("blogs") or []
        blog = next((b for b in blogs if (b.get("handle") or "") == BLOG_HANDLE), None)
        if blog is None and blogs:
            blog = blogs[0]  # any existing blog beats creating a duplicate
        if blog is None:
            r = requests.post(f"{base}/blogs.json", headers=hdrs,
                              json={"blog": {"title": BLOG_TITLE, "handle": BLOG_HANDLE}}, timeout=30)
            if r.status_code not in (200, 201):
                return JSONResponse({"error": f"Could not create blog: HTTP {r.status_code} {r.text[:300]}"}, status_code=502)
            blog = (r.json() or {}).get("blog") or {}
        blog_id = blog.get("id")
        if not blog_id:
            return JSONResponse({"error": "No blog id resolved"}, status_code=502)

        # 2) Existing articles (handle -> id) for idempotency / updates
        r = requests.get(f"{base}/blogs/{blog_id}/articles.json?limit=250&fields=id,handle", headers=hdrs, timeout=30)
        r.raise_for_status()
        existing = {(a.get("handle") or ""): a.get("id") for a in (r.json() or {}).get("articles") or []}

        do_update = str(request.query_params.get("update") or "").strip() in ("1", "true", "yes")
        blog_url = f"/blogs/{blog.get('handle') or BLOG_HANDLE}"

        # 3) Publish (and optionally refresh) the seed articles
        for art in SEED_ARTICLES:
            body_html = art["body_html"].replace("{{BLOG_URL}}", blog_url)
            article_fields = {
                "title": art["title"],
                "author": AUTHOR,
                "tags": art["tags"],
                "body_html": body_html,
                "summary_html": art.get("summary_html", ""),
                "published": True,
            }
            if art["handle"] in existing:
                if not do_update:
                    skipped.append(art["handle"])
                    continue
                aid = existing[art["handle"]]
                r = requests.put(f"{base}/blogs/{blog_id}/articles/{aid}.json", headers=hdrs,
                                 json={"article": dict(article_fields, id=aid)}, timeout=30)
                if r.status_code == 200:
                    updated.append(art["handle"])
                else:
                    errors.append({"handle": art["handle"], "status": r.status_code, "body": r.text[:300]})
                continue
            payload = {"article": dict(article_fields, handle=art["handle"])}
            r = requests.post(f"{base}/blogs/{blog_id}/articles.json", headers=hdrs, json=payload, timeout=30)
            if r.status_code in (200, 201):
                created.append(art["handle"])
            else:
                errors.append({"handle": art["handle"], "status": r.status_code, "body": r.text[:300]})
    except Exception as e:
        return JSONResponse({"error": str(e), "created": created, "skipped": skipped, "errors": errors}, status_code=502)

    return {
        "ok": True,
        "blog": {"id": blog_id, "handle": blog.get("handle"), "title": blog.get("title")},
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "errors": errors,
        "blog_url": f"/blogs/{blog.get('handle')}",
    }


def _initial_product_lock(handle: str):
    """Recheck the authoritative state on writes, including an already-open editor."""
    try:
        fields = (_get_custom_shop(handle) or {}).get("fields") or {}
    except Exception:
        return JSONResponse({"error": "Unable to check store status"}, status_code=503)
    if initial_build_pending(fields):
        return JSONResponse({"error": "Your store is still being prepared"}, status_code=409)
    return None


@app.get("/admin/store/{handle}/products")
async def admin_store_list_products(handle: str, request: Request):
    """
    Admin-only. List all products tagged with the given store handle.
    Header: X-Admin-Secret: <ADMIN_SECRET>
    Returns: {"handle": "...", "products": [{"id", "title", "status", "hidden", "featured_image"}, ...]}
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    locked = _initial_product_lock(handle)
    if locked is not None:
        if locked.status_code == 409:
            return {"handle": handle, "products": []}
        return locked

    shop = os.getenv("SHOP", "").strip()
    api_version = os.getenv("API_VERSION", "2026-01").strip()
    access_token = os.getenv("CLIENT_SECRET", "").strip()

    if not shop or not access_token:
        return JSONResponse({"error": "Shopify not configured"}, status_code=503)

    gql_url = f"https://{shop}/admin/api/{api_version}/graphql.json"
    gql_headers = {
        "Content-Type": "application/json",
        "X-Shopify-Access-Token": access_token,
    }

    q = """
    query getProductsByTag($query: String!, $after: String) {
      products(first: 50, query: $query, after: $after) {
        edges {
          node {
            id
            handle
            title
            status
            featuredImage { url }
            tags
          }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
    """

    products = []
    cursor = None
    try:
        while True:
            variables: Dict[str, Any] = {"query": f"tag:{handle}"}
            if cursor:
                variables["after"] = cursor
            r = requests.post(
                gql_url,
                headers=gql_headers,
                json={"query": q, "variables": variables},
                timeout=30,
            )
            r.raise_for_status()
            payload = r.json()
            if payload.get("errors"):
                raise RuntimeError(f"Shopify GraphQL errors: {json.dumps(payload['errors'])}")
            data = (payload.get("data") or {}).get("products") or {}
            for edge in data.get("edges") or []:
                node = edge["node"]
                if is_incomplete(node):
                    continue
                products.append({
                    "id": node["id"],
                    "handle": node.get("handle") or "",
                    "title": node["title"],
                    "status": node["status"],
                    "hidden": node["status"] != "ACTIVE",
                    "featured_image": (node.get("featuredImage") or {}).get("url"),
                    "tags": node.get("tags") or [],
                })
            page_info = data.get("pageInfo") or {}
            if page_info.get("hasNextPage"):
                cursor = page_info.get("endCursor")
            else:
                break
    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)

    return {"handle": handle, "products": products}


@app.post("/admin/store/{handle}/products/{product_id:path}/hide")
async def admin_store_hide_product(handle: str, product_id: str, request: Request):
    """
    Admin-only. Toggle a product between hidden (DRAFT) and visible (ACTIVE).
    Header: X-Admin-Secret: <ADMIN_SECRET>
    Body JSON: {"hidden": true|false}
    Returns: {"ok": true, "id": "...", "status": "DRAFT"|"ACTIVE", "hidden": true|false}
    """
    from urllib.parse import unquote

    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    product_gid = unquote(product_id).strip()
    if not product_gid:
        return JSONResponse({"error": "product_id is required"}, status_code=400)
    locked = _initial_product_lock(handle)
    if locked is not None:
        return locked

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    hidden = body.get("hidden")
    if hidden is None:
        return JSONResponse({"error": "hidden field is required"}, status_code=400)

    new_status = "DRAFT" if hidden else "ACTIVE"

    mutation = """
    mutation productUpdate($input: ProductInput!) {
      productUpdate(input: $input) {
        product { id status }
        userErrors { field message }
      }
    }
    """

    try:
        if new_status == "ACTIVE" and not can_show(_shopify_graphql, product_gid, handle):
            return JSONResponse({"error": "Product unavailable"}, status_code=404)
        data = _shopify_graphql(mutation, {"input": {"id": product_gid, "status": new_status}})
        result = (data.get("productUpdate") or {})
        errs = result.get("userErrors") or []
        if errs:
            raise RuntimeError(f"productUpdate userErrors: {json.dumps(errs)}")
        product = result.get("product") or {}
        final_status = product.get("status", new_status)
        return {"ok": True, "id": product.get("id", product_gid), "status": final_status, "hidden": final_status != "ACTIVE"}
    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.delete("/admin/store/{handle}/products/{product_id:path}")
async def admin_store_delete_product(handle: str, product_id: str, request: Request):
    """
    Admin-only. Permanently delete a product.
    Header: X-Admin-Secret: <ADMIN_SECRET>
    Returns: {"ok": true, "deleted_id": "gid://shopify/Product/123"}
    """
    from urllib.parse import unquote

    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    product_gid = unquote(product_id).strip()
    if not product_gid:
        return JSONResponse({"error": "product_id is required"}, status_code=400)
    locked = _initial_product_lock(handle)
    if locked is not None:
        return locked

    mutation = """
    mutation productDelete($id: ID!) {
      productDelete(input: { id: $id }) {
        deletedProductId
        userErrors { field message }
      }
    }
    """

    try:
        data = _shopify_graphql(mutation, {"id": product_gid})
        result = (data.get("productDelete") or {})
        errs = result.get("userErrors") or []
        if errs:
            raise RuntimeError(f"productDelete userErrors: {json.dumps(errs)}")
        deleted_id = result.get("deletedProductId", product_gid)
        return {"ok": True, "deleted_id": deleted_id}
    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.post("/admin/store/{handle}/products/{product_id:path}/pin")
async def admin_store_pin_product(handle: str, product_id: str, request: Request):
    """
    Admin-only. Pin or unpin a product so it shows first on the storefront.
    Header: X-Admin-Secret: <ADMIN_SECRET>
    Body JSON: {"pinned": true|false}
    Returns: {"ok": true, "id": "...", "pinned": true|false, "tag": "pinned--<handle>"}

    The pin is stored as a TAG, not a new field. Tags already carry every other
    per-product fact this system depends on — collection membership, editor
    routing, pricing keys — so this needs no schema change and no new store.

    It has to live outside Shopify's own ordering because each store's
    collection is a SMART collection (auto-populated by the store-handle tag),
    and Shopify smart collections cannot hold a manual product order at all.
    The storefront applies the order instead.

    tagsAdd / tagsRemove are used rather than productUpdate(tags: [...]) on
    purpose: they are additive, so they cannot clobber the build tags that
    editor routing and pricing rely on. A full tags array would require a
    read-modify-write and would lose any tag written concurrently by a builder.
    """
    from urllib.parse import unquote

    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    product_gid = unquote(product_id).strip()
    if not product_gid:
        return JSONResponse({"error": "product_id is required"}, status_code=400)
    locked = _initial_product_lock(handle)
    if locked is not None:
        return locked

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    pinned = body.get("pinned")
    if pinned is None:
        return JSONResponse({"error": "pinned field is required"}, status_code=400)
    pinned = bool(pinned)

    tag = f"pinned--{handle}"

    mutation = """
    mutation pin($id: ID!, $tags: [String!]!) {
      tagsAdd(id: $id, tags: $tags) { userErrors { field message } }
    }
    """ if pinned else """
    mutation unpin($id: ID!, $tags: [String!]!) {
      tagsRemove(id: $id, tags: $tags) { userErrors { field message } }
    }
    """
    field = "tagsAdd" if pinned else "tagsRemove"

    try:
        data = _shopify_graphql(mutation, {"id": product_gid, "tags": [tag]})
        errs = ((data.get(field) or {}).get("userErrors")) or []
        if errs:
            raise RuntimeError(f"{field} userErrors: {json.dumps(errs)}")
        return {"ok": True, "id": product_gid, "pinned": pinned, "tag": tag}
    except RuntimeError as e:
        log.exception("pin product failed: %s", e)
        return JSONResponse({"error": str(e)}, status_code=502)
    except Exception as e:
        log.exception("pin product failed: %s", e)
        return JSONResponse({"error": f"pin failed: {e}"}, status_code=500)


@app.get("/store/{handle}/status")
async def store_status(handle: str):
    """
    Public. Returns the current sleep status of a store from its metaobject.
    Response: {"handle": "...", "status": "active"|"sleeping", "slept_at": "...|null", "last_active": "...|null"}
    """
    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    # Inline metaobject lookup using the same env vars as shopify_sleep/deprovision
    shop = os.getenv("SHOP", "").strip()
    api_version = os.getenv("API_VERSION", "2026-01").strip()
    access_token = os.getenv("CLIENT_SECRET", "").strip()
    metaobject_type = os.getenv("METAOBJECT_TYPE", "custom_shop").strip()

    if not shop or not access_token:
        return JSONResponse({"error": "Shopify not configured"}, status_code=503)

    q = """
    query getMetaobject($handle: MetaobjectHandleInput!) {
      metaobjectByHandle(handle: $handle) {
        id
        handle
        fields { key value }
      }
    }
    """
    url = f"https://{shop}/admin/api/{api_version}/graphql.json"
    headers = {
        "Content-Type": "application/json",
        "X-Shopify-Access-Token": access_token,
    }
    try:
        r = requests.post(
            url,
            headers=headers,
            json={"query": q, "variables": {"handle": {"type": metaobject_type, "handle": handle}}},
            timeout=30,
        )
        r.raise_for_status()
        payload = r.json()
    except Exception as e:
        return JSONResponse({"error": f"Shopify request failed: {e}"}, status_code=502)

    mo = (payload.get("data") or {}).get("metaobjectByHandle")
    if not mo:
        return JSONResponse({"error": "Store not found"}, status_code=404)

    def _field(key: str) -> Optional[str]:
        for f in (mo.get("fields") or []):
            if f.get("key") == key:
                return f.get("value") or None
        return None

    status_val = _field("status") or "active"
    slept_at = _field("slept_at")
    last_active = _field("last_active")

    return {
        "handle": handle,
        "status": status_val,
        "slept_at": slept_at,
        "last_active": last_active,
    }


from dashboard_state import dashboard_router

app.include_router(dashboard_router(
    lambda query, variables: _shopify_graphql(query, variables, timeout=12),
    lambda: os.getenv("METAOBJECT_TYPE", "custom_shop").strip(),
    lambda: _FR_METAOBJECT_TYPE,
))


@app.get("/store/{handle}/ready-status")
async def store_ready_status(handle: str):
    """
    Public. Polling endpoint for the Shopify dashboard frontend.
    Returns {"ready": true, "handle": "..."} if is_fully_ready == "true",
    or {"ready": false, "handle": "...", "status": "building"} otherwise.
    Also returns can_show_card=true as soon as the store metaobject exists so
    UI handoff can end without waiting for full readiness.
    No authentication required.
    """
    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    shop = os.getenv("SHOP", "").strip()
    api_version = os.getenv("API_VERSION", "2026-01").strip()
    access_token = os.getenv("CLIENT_SECRET", "").strip()
    metaobject_type = os.getenv("METAOBJECT_TYPE", "custom_shop").strip()

    if not shop or not access_token:
        return JSONResponse({"error": "Shopify not configured"}, status_code=503)

    q = """
    query getMetaobject($handle: MetaobjectHandleInput!) {
      metaobjectByHandle(handle: $handle) {
        id
        handle
        fields { key value }
      }
    }
    """
    url = f"https://{shop}/admin/api/{api_version}/graphql.json"
    headers = {
        "Content-Type": "application/json",
        "X-Shopify-Access-Token": access_token,
    }
    try:
        r = requests.post(
            url,
            headers=headers,
            json={"query": q, "variables": {"handle": {"type": metaobject_type, "handle": handle}}},
            timeout=30,
        )
        r.raise_for_status()
        payload = r.json()
    except Exception:
        return JSONResponse({"error": "Shopify request failed"}, status_code=502)

    mo = (payload.get("data") or {}).get("metaobjectByHandle")
    if not mo:
        return JSONResponse({"error": "Store not found"}, status_code=404)

    def _field(key: str) -> Optional[str]:
        for f in (mo.get("fields") or []):
            if f.get("key") == key:
                return f.get("value") or None
        return None

    is_ready = (_field("is_fully_ready") or "").lower() == "true"
    status_val = (_field("status") or "").strip().lower() or ("active" if is_ready else "building")

    if is_ready:
        return {
            "ready": True,
            "is_fully_ready": True,
            "can_show_card": True,
            "status": status_val,
            "handle": handle,
        }
    return {
        "ready": False,
        "is_fully_ready": False,
        "can_show_card": True,
        "status": "building" if status_val == "building" else status_val,
        "handle": handle,
    }


@app.post("/store/{handle}/store-ready")
async def store_mark_ready(handle: str, request: Request):
    """
    Called by Printful Automation when products are fully built.
    Sets is_fully_ready = true on the metaobject for the given handle.
    Header: X-Admin-Secret: <ADMIN_SECRET>
    Returns: {"status": "ok", "handle": "...", "is_fully_ready": true}
    """
    denied = _require_admin_secret(request)
    if denied is not None:
        return denied

    handle = handle.strip()
    if not handle:
        return JSONResponse({"error": "handle is required"}, status_code=400)

    shop = os.getenv("SHOP", "").strip()
    api_version = os.getenv("API_VERSION", "2026-01").strip()
    access_token = os.getenv("CLIENT_SECRET", "").strip()
    metaobject_type = os.getenv("METAOBJECT_TYPE", "custom_shop").strip()

    if not shop or not access_token:
        return JSONResponse({"error": "Shopify not configured"}, status_code=503)

    # Look up the metaobject ID by handle
    lookup_q = """
    query getMetaobject($handle: MetaobjectHandleInput!) {
      metaobjectByHandle(handle: $handle) {
        id
        fields { key value }
      }
    }
    """
    gql_url = f"https://{shop}/admin/api/{api_version}/graphql.json"
    gql_headers = {
        "Content-Type": "application/json",
        "X-Shopify-Access-Token": access_token,
    }
    try:
        r = requests.post(
            gql_url,
            headers=gql_headers,
            json={"query": lookup_q, "variables": {"handle": {"type": metaobject_type, "handle": handle}}},
            timeout=30,
        )
        r.raise_for_status()
        payload = r.json()
    except Exception:
        return JSONResponse({"error": "Shopify request failed"}, status_code=502)

    mo = (payload.get("data") or {}).get("metaobjectByHandle")
    if not mo:
        return JSONResponse({"error": "Store not found"}, status_code=404)

    store_name = handle
    for f in (mo.get("fields") or []):
        if f.get("key") in ("name", "title"):
            maybe_name = (f.get("value") or "").strip()
            if maybe_name:
                store_name = maybe_name
                break

    mo_id = mo.get("id")

    # Update is_fully_ready and status to active
    update_q = """
    mutation metaobjectUpdate($id: ID!, $metaobject: MetaobjectUpdateInput!) {
      metaobjectUpdate(id: $id, metaobject: $metaobject) {
        metaobject { id }
        userErrors { field message }
      }
    }
    """
    try:
        r = requests.post(
            gql_url,
            headers=gql_headers,
            json={
                "query": update_q,
                "variables": {
                    "id": mo_id,
                    "metaobject": {
                        "fields": [
                            {"key": "is_fully_ready", "value": "true"},
                            {"key": "status", "value": "active"},
                        ]
                    },
                },
            },
            timeout=30,
        )
        r.raise_for_status()
        update_payload = r.json()
    except Exception:
        return JSONResponse({"error": "Shopify update failed"}, status_code=502)

    errs = ((update_payload.get("data") or {}).get("metaobjectUpdate") or {}).get("userErrors") or []
    if errs:
        return JSONResponse({"error": "Metaobject update errors", "details": errs}, status_code=500)

    threading.Thread(
        target=_send_new_store_email,
        args=(handle, store_name),
        daemon=True,
    ).start()

    # Draft the "store is live" social post. Separate thread so a Social Engine
    # outage can never delay or fail the store-ready response.
    threading.Thread(
        target=_queue_social_engine_post,
        args=(handle, store_name),
        daemon=True,
    ).start()

    return {"status": "ok", "handle": handle, "is_fully_ready": True}


# ----------------------------
# Notice acknowledgement routes
# ----------------------------
_NOTICE_ACK_ALLOWED = {"admin-review", "member-store"}


@app.post("/store/{handle}/notice-ack")
async def store_notice_ack(handle: str, request: Request):
    """Record that a customer has seen a one-time notice for a store.

    Auth: X-Admin-Secret (relay-injected) + X-SS-Customer-Id (relay-verified).
    The customer_id is NEVER accepted from the request body — only from the
    trusted relay header so a browser cannot forge another customer's ack.

    Adds exactly one tag of the form:
        ss-ack-admin-review--<handle>
        ss-ack-member-store--<handle>
    All other existing customer tags are preserved.
    """
    denied = _require_admin_secret(request)
    if denied:
        return denied

    raw_cid = request.headers.get("X-SS-Customer-Id", "").strip()
    if not raw_cid:
        return JSONResponse({"error": "X-SS-Customer-Id header required"}, status_code=403)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)

    notice = (body.get("notice") or "").strip()
    if notice not in _NOTICE_ACK_ALLOWED:
        return JSONResponse(
            {"error": f"notice must be one of: {', '.join(sorted(_NOTICE_ACK_ALLOWED))}"},
            status_code=400,
        )

    # Sanitize handle — only lowercase alphanumeric, dashes, and underscores
    # allowed in ack tags. Underscores must be preserved: the storefront theme
    # decodes %5F -> "_" in store handles, so stripping them here would make the
    # backend write a tag that never matches the Liquid tag check (popup would
    # show forever for any store whose handle contains an underscore).
    clean_handle = "".join(c for c in handle.lower().strip() if c.isalnum() or c in "-_")
    if not clean_handle:
        return JSONResponse({"error": "invalid handle"}, status_code=400)

    ack_tag = f"ss-ack-{notice}--{clean_handle}"
    customer_gid = _ensure_gid_customer(raw_cid)

    try:
        current_tags = _get_customer_tags(customer_gid)
    except Exception as e:
        return JSONResponse({"error": f"Failed to fetch customer tags: {e}"}, status_code=502)

    if current_tags is None:
        return JSONResponse({"error": "Customer not found"}, status_code=404)

    if ack_tag in current_tags:
        return JSONResponse({
            "ok": True,
            "handle": clean_handle,
            "notice": notice,
            "acknowledged": True,
            "tag_added": False,
        })

    new_tags = current_tags + [ack_tag]
    _ack_mutation = """
    mutation customerUpdate($input: CustomerInput!) {
      customerUpdate(input: $input) {
        customer { id tags }
        userErrors { field message }
      }
    }
    """
    try:
        res = _shopify_graphql(_ack_mutation, {"input": {"id": customer_gid, "tags": new_tags}})
        errs = (res.get("customerUpdate") or {}).get("userErrors") or []
        if errs:
            return JSONResponse({"error": f"Tag update failed: {json.dumps(errs)}"}, status_code=502)
    except Exception as e:
        return JSONResponse({"error": f"Failed to update customer tags: {e}"}, status_code=502)

    return JSONResponse({
        "ok": True,
        "handle": clean_handle,
        "notice": notice,
        "acknowledged": True,
        "tag_added": True,
    })


@app.get("/store/{handle}/notice-ack/status")
async def store_notice_ack_status(
    handle: str,
    request: Request,
    notice: str = Query(""),
):
    """Check whether a customer has already acked a notice for a store.

    Auth: same trusted path as POST (X-Admin-Secret + X-SS-Customer-Id).
    """
    denied = _require_admin_secret(request)
    if denied:
        return denied

    raw_cid = request.headers.get("X-SS-Customer-Id", "").strip()
    if not raw_cid:
        return JSONResponse({"error": "X-SS-Customer-Id header required"}, status_code=403)

    notice = notice.strip()
    if notice not in _NOTICE_ACK_ALLOWED:
        return JSONResponse(
            {"error": f"notice must be one of: {', '.join(sorted(_NOTICE_ACK_ALLOWED))}"},
            status_code=400,
        )

    # Same sanitize rule as the POST route — preserve underscores so the tag
    # matches the storefront theme's Liquid tag check (handles may contain "_").
    clean_handle = "".join(c for c in handle.lower().strip() if c.isalnum() or c in "-_")
    if not clean_handle:
        return JSONResponse({"error": "invalid handle"}, status_code=400)

    ack_tag = f"ss-ack-{notice}--{clean_handle}"
    customer_gid = _ensure_gid_customer(raw_cid)

    try:
        current_tags = _get_customer_tags(customer_gid)
    except Exception as e:
        return JSONResponse({"error": f"Failed to fetch customer tags: {e}"}, status_code=502)

    if current_tags is None:
        return JSONResponse({"error": "Customer not found"}, status_code=404)

    return JSONResponse({
        "ok": True,
        "handle": clean_handle,
        "notice": notice,
        "acknowledged": ack_tag in current_tags,
    })


@app.get("/ui", response_class=HTMLResponse)
def ui(
    request: Request,
    embed: int = Query(0),
    return_mode: str = Query("postmessage", alias="return"),
    slot: str = Query("main"),
    return_to: str = Query("", alias="return_to"),
    session_id: str = Query("", alias="session_id"),
):
    html = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=0" />
  <title>Studio Uploader</title>
  <style>
    :root {
      --bg0: #fbf8f1;
      --bg1: #f6efdf;
      --card: rgba(255,255,255,0.84);
      --card-2: rgba(255,255,255,0.72);
      --border: rgba(183,163,106,0.26);
      --text: #1c1710;
      --muted: #75654a;
      --muted-2: #6d5b3c;
      --shadow-lg: 0 28px 80px rgba(17,16,14,0.10);
      --gold: #b7a36a;
      --gold-soft: rgba(183,163,106,0.22);
      --green1: #34d399;
      --green2: #10b981;
      --blue1: #0f172a;
      --blue2: #1f2937;
      --blue3: #334155;
      --warn-bg: rgba(245,158,11,0.10);
      --warn-border: rgba(245,158,11,0.20);
      --warn-text: #a16207;
      --danger: #dc2626;
      --danger-soft: rgba(220,38,38,0.08);
      --danger-border: rgba(220,38,38,0.18);
    }

    * { box-sizing: border-box; }

    html, body {
      height: 100%;
      margin: 0;
    }

    body {
      min-height: 100vh;
      overflow: auto;
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", sans-serif;
      color: var(--text);
      background:
        radial-gradient(circle at 8% -6%, rgba(183,163,106,0.20), rgba(183,163,106,0) 36%),
        radial-gradient(circle at 92% 0%, rgba(255,255,255,0.95), rgba(255,255,255,0) 28%),
        radial-gradient(circle at 50% 105%, rgba(183,163,106,0.12), rgba(183,163,106,0) 34%),
        linear-gradient(180deg, var(--bg0) 0%, #fffdfa 44%, var(--bg1) 100%);
      -webkit-font-smoothing: antialiased;
      text-rendering: optimizeLegibility;
    }

    .app {
      min-height: 100vh;
      display: flex;
      flex-direction: column;
      padding: 10px;
      gap: 10px;
    }

    .topbar {
      flex: 0 0 auto;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 2px 4px 2px;
    }

    .topbar-left {
      display: flex;
      align-items: center;
      gap: 8px;
      min-width: 0;
    }

    .step-label {
      font-size: 13px;
      font-weight: 800;
      letter-spacing: -0.02em;
      color: #334155;
    }

    .slot-pill {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-height: 28px;
      padding: 0 10px;
      border-radius: 999px;
      background: rgba(15,23,42,0.05);
      color: #475569;
      border: 1px solid rgba(15,23,42,0.06);
      font-size: 12px;
      font-weight: 800;
      line-height: 1;
      white-space: nowrap;
    }

    .btn-done {
      display: none;
      align-items: center;
      justify-content: center;
      border: none;
      border-radius: 999px;
      min-height: 42px;
      height: 42px;
      min-width: 92px;
      padding: 0 18px;
      background: linear-gradient(180deg, var(--green1), var(--green2));
      color: white;
      font-size: 13px;
      font-weight: 800;
      line-height: 1;
      letter-spacing: -0.01em;
      box-shadow: 0 12px 26px rgba(16,185,129,0.18);
      cursor: pointer;
      white-space: nowrap;
      transition: transform 0.12s ease, opacity 0.15s ease, box-shadow 0.15s ease;
    }

    .btn-done:hover { transform: translateY(-1px); }
    .btn-done:disabled {
      opacity: 0.56;
      cursor: not-allowed;
      box-shadow: none;
      transform: none;
    }

    .main {
      flex: 1 1 auto;
      min-height: 0;
      display: flex;
      align-items: stretch;
      justify-content: center;
    }

    .shell,
    .review-wrap {
      width: min(980px, 100%);
      background: var(--card);
      backdrop-filter: blur(22px) saturate(1.05);
      border: 1px solid var(--border);
      border-radius: 30px;
      box-shadow: var(--shadow-lg);
      padding: 16px;
    }

    .shell {
      display: flex;
      flex-direction: column;
      justify-content: center;
      gap: 12px;
    }

    .upload-box {
      position: relative;
      border-radius: 24px;
      padding: 28px 18px;
      text-align: center;
      border: 1.5px dashed rgba(183,163,106,0.34);
      background: var(--card-2);
      overflow: hidden;
      box-shadow: inset 0 1px 0 rgba(255,255,255,0.85);
    }

    .upload-box input {
      position: absolute;
      inset: 0;
      opacity: 0;
      cursor: pointer;
      width: 100%;
      height: 100%;
    }

    .upload-emoji {
      font-size: 28px;
      line-height: 1;
    }

    .title {
      font-size: 19px;
      font-weight: 800;
      letter-spacing: -0.03em;
      margin-top: 8px;
    }

    .muted {
      color: var(--muted);
      font-size: 13px;
      line-height: 1.5;
    }

    .guidance {
      display: grid;
      gap: 10px;
    }

    .guide-card {
      border-radius: 20px;
      background: linear-gradient(145deg, rgba(255,255,255,0.88), rgba(249,245,236,0.82));
      border: 1px solid var(--border);
      padding: 11px 13px;
      box-shadow: inset 0 1px 0 rgba(255,255,255,0.82);
    }

    .guide-title {
      font-size: 13px;
      font-weight: 800;
      color: #2a1f10;
      margin-bottom: 4px;
      letter-spacing: -0.01em;
    }

    .guide-text {
      font-size: 12px;
      line-height: 1.52;
      color: #475569;
    }

    .status-row {
      min-height: 22px;
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      flex-wrap: wrap;
      color: var(--muted-2);
      font-size: 13px;
      font-weight: 700;
      text-align: center;
    }

    .review-wrap {
      display: none;
      flex-direction: column;
      gap: 12px;
      min-height: 0;
    }

    .warning-banner {
      display: flex;
      align-items: flex-start;
      gap: 10px;
      border-radius: 20px;
      padding: 12px 14px;
      background: linear-gradient(145deg, rgba(255,255,255,0.75), var(--warn-bg));
      border: 1px solid var(--warn-border);
      color: var(--warn-text);
      font-size: 12px;
      line-height: 1.5;
      font-weight: 700;
      box-shadow: inset 0 1px 0 rgba(255,255,255,0.55);
    }

    .preview-stage {
      position: relative;
      border-radius: 26px;
      min-height: 380px;
      display: flex;
      align-items: center;
      justify-content: center;
      border: 1px solid var(--border);
      background: #ffffff;
      overflow: hidden;
      box-shadow:
        inset 0 1px 0 rgba(255,255,255,0.95),
        0 10px 24px rgba(15,23,42,0.05);
    }

    .preview-stage img {
      width: min(88vw, 62vh, 760px);
      height: min(88vw, 62vh, 760px);
      object-fit: contain;
      display: block;
      filter: drop-shadow(0 10px 22px rgba(15,23,42,0.07));
    }

    .preview-stage.bg-checker {
      background-color: #fff;
      background-image:
        linear-gradient(45deg, #eceef2 25%, transparent 25%),
        linear-gradient(-45deg, #eceef2 25%, transparent 25%),
        linear-gradient(45deg, transparent 75%, #eceef2 75%),
        linear-gradient(-45deg, transparent 75%, #eceef2 75%);
      background-size: 20px 20px;
      background-position: 0 0, 0 10px, 10px -10px, -10px 0px;
    }

    .preview-stage.bg-white {
      background: #ffffff;
      background-image: none;
    }

    .preview-stage.bg-dark {
      background: #0f172a;
      background-image: none;
    }

    .toolbar-card {
      border-radius: 22px;
      background: rgba(255,255,255,0.74);
      border: 1px solid var(--border);
      padding: 12px;
      box-shadow: inset 0 1px 0 rgba(255,255,255,0.82);
      transition: border-color 0.15s ease, background 0.15s ease;
    }

    .toolbar-card.needs-attention {
      border-color: var(--danger-border);
      background: linear-gradient(180deg, rgba(255,255,255,0.76), var(--danger-soft));
    }

    .toolbar-label {
      text-align: center;
      color: #475569;
      font-size: 11px;
      font-weight: 800;
      letter-spacing: 0.02em;
      text-transform: uppercase;
      margin-bottom: 10px;
    }

    .toolbar-label .req-star {
      color: var(--danger);
      margin-left: 4px;
      display: none;
    }

    .toolbar-card.needs-attention .toolbar-label .req-star {
      display: inline;
    }

    .segmented {
      display: flex;
      gap: 8px;
      width: 100%;
      justify-content: center;
      align-items: center;
      flex-wrap: wrap;
    }

    .seg-btn,
    .ghost-btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      text-align: center;
      border-radius: 999px;
      font-size: 13px;
      font-weight: 800;
      line-height: 1;
      white-space: nowrap;
      cursor: pointer;
      transition: transform 0.10s ease, opacity 0.15s ease, box-shadow 0.15s ease, background 0.15s ease, color 0.15s ease, border-color 0.15s ease;
      user-select: none;
    }

    .seg-btn:hover,
    .ghost-btn:hover {
      transform: translateY(-1px);
    }

    .seg-btn:disabled,
    .ghost-btn:disabled {
      opacity: 0.56;
      cursor: not-allowed;
      transform: none;
    }

    .seg-btn {
      min-height: 44px;
      height: 44px;
      padding: 0 16px;
      border: 1px solid var(--border);
      background: rgba(255,255,255,0.96);
      color: #334155;
      box-shadow: 0 8px 18px rgba(15,23,42,0.05);
      min-width: 220px;
    }

    .seg-btn.active {
      background: linear-gradient(180deg, var(--blue2), var(--blue1));
      color: white;
      border-color: rgba(15,23,42,0.16);
      box-shadow: 0 12px 24px rgba(15,23,42,0.16);
    }

    .seg-btn.process {
      background: rgba(255,255,255,0.96);
      color: #334155;
      border-color: var(--border);
      box-shadow: 0 8px 18px rgba(15,23,42,0.05);
    }

    .bg-row {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      justify-content: center;
      align-items: center;
    }

    .ghost-btn {
      min-height: 40px;
      height: 40px;
      padding: 0 14px;
      border: 1px solid var(--border);
      background: rgba(255,255,255,0.88);
      color: #334155;
      box-shadow: 0 6px 16px rgba(15,23,42,0.04);
    }

    .ghost-btn.active {
      background: #0f172a;
      color: white;
      border-color: rgba(15,23,42,0.16);
      box-shadow: 0 10px 18px rgba(15,23,42,0.12);
    }

    .small-note {
      text-align: center;
      color: var(--muted-2);
      font-size: 12px;
      line-height: 1.5;
      font-weight: 650;
      max-width: 680px;
      margin: 0 auto;
    }

    .warn-badge {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      padding: 7px 11px;
      border-radius: 999px;
      background: rgba(245,158,11,0.12);
      border: 1px solid rgba(245,158,11,0.22);
      color: #b45309;
      font-size: 12px;
      font-weight: 800;
      line-height: 1;
      white-space: nowrap;
    }

    .processing-overlay {
      position: absolute;
      inset: 0;
      display: none;
      z-index: 5;
      align-items: center;
      justify-content: center;
      flex-direction: column;
      gap: 12px;
      text-align: center;
      background:
        radial-gradient(circle at 50% 6%, rgba(183,163,106,0.24), rgba(183,163,106,0) 42%),
        linear-gradient(180deg, rgba(255,255,255,0.80), rgba(255,253,248,0.94));
      backdrop-filter: blur(8px);
      padding: 22px;
    }

    .processing-overlay.show { display: flex; }

    .spinner {
      width: 46px;
      height: 46px;
      border-radius: 999px;
      border: 3px solid var(--gold-soft);
      border-top-color: var(--gold);
      animation: spin 0.9s linear infinite;
    }

    @keyframes spin {
      from { transform: rotate(0deg); }
      to { transform: rotate(360deg); }
    }

    .overlay-title {
      font-size: 16px;
      font-weight: 800;
      letter-spacing: -0.02em;
      color: #2a1f10;
    }

    .overlay-sub {
      max-width: 430px;
      font-size: 13px;
      color: var(--muted-2);
      line-height: 1.45;
      font-weight: 650;
    }

    @media (max-width: 640px) {
      .app {
        padding: 6px;
        gap: 8px;
      }

      .shell,
      .review-wrap {
        border-radius: 22px;
        padding: 12px;
      }

      .upload-box {
        border-radius: 18px;
        padding: 18px 12px;
      }

      .preview-stage {
        min-height: 250px;
        border-radius: 20px;
      }

      .preview-stage img {
        width: min(84vw, 54vh, 420px);
        height: min(84vw, 54vh, 420px);
      }

      .warning-banner {
        padding: 10px 11px;
        font-size: 11px;
      }

      .seg-btn {
        min-width: 100%;
        width: 100%;
        height: 42px;
        min-height: 42px;
        font-size: 12px;
      }

      .ghost-btn,
      .btn-done {
        min-height: 40px;
        height: 40px;
        font-size: 12px;
      }

      .guide-title {
        font-size: 12px;
      }

      .guide-text,
      .small-note,
      .muted {
        font-size: 11px;
      }

      .slot-pill {
        display: none;
      }
    }
  </style>
</head>
<body>
  <div class="app">
    <div class="topbar">
      <div class="topbar-left">
        <div class="step-label" id="stepLabel">Upload logo</div>
        <div class="slot-pill" id="slotPill">main</div>
      </div>
      <button class="btn-done" id="btnDone" disabled>Done</button>
    </div>

    <div class="main">
      <div class="shell" id="uploadShell">
        <div class="upload-box">
          <input id="file" type="file" accept="image/*" />
          <div class="upload-emoji">✨</div>
          <div class="title">Upload your logo</div>
          <div class="muted" style="margin-top:6px;">
            Upload first. Then choose either <strong>Use original image</strong> or <strong>Send for AI cleanup</strong>.
          </div>
        </div>

        <div class="guidance">
          <div class="guide-card">
            <div class="guide-title">Best results</div>
            <div class="guide-text">
              Use a clean image when possible. The better the upload, the better the final result.
            </div>
          </div>

          <div class="guide-card">
            <div class="guide-title">AI is optional</div>
            <div class="guide-text">
              Keep your original or remove the background. Both use your full-resolution artwork.
            </div>
          </div>

          <div class="guide-card">
            <div class="guide-title">Check carefully</div>
            <div class="guide-text">
              If it looks wrong here, it will look wrong on the final product. Review it before you click <strong>Done</strong>.
            </div>
          </div>
        </div>

        <div class="status-row" id="uploadStatus"></div>
      </div>

      <div class="review-wrap" id="reviewWrap">
        <div class="warning-banner">
          <div>⚠️</div>
          <div>
            Choose one version before saving. If the cleanup or edges look wrong here, they will look wrong on your products.
          </div>
        </div>

        <div class="preview-stage bg-checker" id="previewStage">
          <img id="previewImg" alt="Logo preview" />
          <div class="processing-overlay" id="processingOverlay">
            <div class="spinner"></div>
            <div class="overlay-title" id="overlayTitle">Preparing your image…</div>
            <div class="overlay-sub" id="overlaySub">Please wait while we prepare your preview.</div>
          </div>
        </div>

        <div class="toolbar-card" id="toolbarCard">
          <div class="toolbar-label" id="versionToolbarLabel">
            Choose image version <span class="req-star" id="reqStar">*</span>
          </div>
          <div class="segmented" id="versionSelector"></div>
        </div>

        <div class="bg-row">
          <button class="ghost-btn active" id="bgChecker">Grid</button>
          <button class="ghost-btn" id="bgWhite">White</button>
          <button class="ghost-btn" id="bgDark">Dark</button>
        </div>

        <div class="status-row" id="previewStatus"></div>
        <div class="small-note" id="bottomNote">
          Choose original or AI before saving. Done stays locked until you pick one.
        </div>
      </div>
    </div>
  </div>

<script>
  const API_BASE = window.location.origin;

  let sessionId = null;
  let stageCycleTimer = null;
  let qualityFlags = [];
  let processedAvailable = false;
  let selectedVersion = "";
  let activePreviewVersion = "original";
  let isProcessing = false;

  const fileEl = document.getElementById('file');

  const uploadShell = document.getElementById('uploadShell');
  const reviewWrap = document.getElementById('reviewWrap');
  const previewStage = document.getElementById('previewStage');
  const previewImg = document.getElementById('previewImg');

  const btnDone = document.getElementById('btnDone');
  const uploadStatus = document.getElementById('uploadStatus');
  const previewStatus = document.getElementById('previewStatus');

  const processingOverlay = document.getElementById('processingOverlay');
  const overlayTitle = document.getElementById('overlayTitle');
  const overlaySub = document.getElementById('overlaySub');

  const bgChecker = document.getElementById('bgChecker');
  const bgWhite = document.getElementById('bgWhite');
  const bgDark = document.getElementById('bgDark');

  const versionSelector = document.getElementById('versionSelector');
  const versionToolbarLabel = document.getElementById('versionToolbarLabel');
  const toolbarCard = document.getElementById('toolbarCard');

  const params = new URLSearchParams(window.location.search);
  const SLOT = params.get('slot') || 'main';
  const RETURN_TO = params.get('return_to') || '';
  const EXISTING_SESSION_ID = (params.get('session_id') || '').trim();

  document.getElementById('slotPill').textContent = SLOT;

  const STAGE_LABELS = {
    uploaded: "Preparing preview…",
    loading_image: "Loading image…",
    removing_background: "Removing background…",
    cleaning_edges: "Cleaning edges…",
    checking_quality: "Checking quality…",
    trimming: "Trimming spacing…",
    upscaling: "Checking artwork…",
    building_final: "Building final image…",
    ready: "Processed image ready ✓",
    failed: "Processing failed"
  };

  const CYCLE_MESSAGES = [
    "Preparing preview…",
    "Sending to AI cleanup…",
    "Cleaning edges…",
    "Checking artwork…",
    "Building final image…"
  ];

  function notifyDone(payload) {
    try {
      if (window.parent && window.parent !== window) {
        window.parent.postMessage(payload, "*");
        return true;
      }
    } catch (e) {}
    try {
      if (window.opener && !window.opener.closed) {
        window.opener.postMessage(payload, "*");
        return true;
      }
    } catch (e) {}
    return false;
  }

  function setStepLabel(text) {
    document.getElementById('stepLabel').textContent = text;
  }

  function setBgMode(mode) {
    previewStage.classList.remove('bg-checker', 'bg-white', 'bg-dark');
    bgChecker.classList.remove('active');
    bgWhite.classList.remove('active');
    bgDark.classList.remove('active');

    if (mode === 'checker') {
      previewStage.classList.add('bg-checker');
      bgChecker.classList.add('active');
    } else if (mode === 'white') {
      previewStage.classList.add('bg-white');
      bgWhite.classList.add('active');
    } else if (mode === 'dark') {
      previewStage.classList.add('bg-dark');
      bgDark.classList.add('active');
    }
  }

  bgChecker.addEventListener('click', () => setBgMode('checker'));
  bgWhite.addEventListener('click', () => setBgMode('white'));
  bgDark.addEventListener('click', () => setBgMode('dark'));

  function showOverlay(title, sub = "Please wait while we prepare your preview.") {
    processingOverlay.classList.add('show');
    overlayTitle.textContent = title || "Preparing your image…";
    overlaySub.textContent = sub;
  }

  function hideOverlay() {
    processingOverlay.classList.remove('show');
  }

  function startStageCycle() {
    stopStageCycle();
    let i = 0;
    showOverlay(CYCLE_MESSAGES[0], "Please wait while we prepare your preview.");
    stageCycleTimer = setInterval(() => {
      i = (i + 1) % CYCLE_MESSAGES.length;
      overlayTitle.textContent = CYCLE_MESSAGES[i];
    }, 5000);
  }

  function stopStageCycle() {
    if (stageCycleTimer) {
      clearInterval(stageCycleTimer);
      stageCycleTimer = null;
    }
  }

  function setSelectionError(show) {
    toolbarCard.classList.toggle('needs-attention', !!show);
  }

  function renderQualityFlags(flags) {
    qualityFlags = Array.isArray(flags) ? flags : [];
    const warnings = [];

    if (qualityFlags.includes("possible_matte_box")) warnings.push("Possible edge artifact detected");
    if (qualityFlags.includes("heavy_soft_edges")) warnings.push("Soft edges detected");
    if (qualityFlags.includes("subject_too_small")) warnings.push("Logo looks small");

    if (warnings.length && selectedVersion === "processed") {
      previewStatus.innerHTML = warnings.map(w => `<span class="warn-badge">⚠ ${w}</span>`).join(" ");
    } else if (selectedVersion === "processed") {
      previewStatus.textContent = "AI processed image selected ✓";
    } else if (selectedVersion === "original") {
      previewStatus.textContent = "Original image selected ✓";
    } else {
      previewStatus.textContent = "Choose a version before saving.";
    }
  }

  function setDoneState() {
    const ready = !!selectedVersion && !isProcessing;
    btnDone.disabled = !ready;
    btnDone.style.display = reviewWrap.style.display === 'flex' ? 'inline-flex' : 'none';
  }

  function setBottomNote(text) {
    document.getElementById('bottomNote').textContent = text;
  }

  function renderVersionSelector() {
    versionSelector.innerHTML = "";

    const makeBtn = ({ label, version = "", mode = "select", active = false }) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "seg-btn";
      if (active) btn.classList.add("active");
      if (mode === "process") btn.classList.add("process");
      btn.textContent = label;

      if (mode === "process") {
        btn.addEventListener("click", runAiProcessing);
        btn.disabled = isProcessing;
      } else {
        btn.addEventListener("click", async () => {
          if (isProcessing) return;
          try {
            setSelectionError(false);
            await switchPreview(version, true);
          } catch (e) {
            console.error(e);
            alert(e.message || "Could not switch image version.");
          }
        });
        btn.disabled = isProcessing;
      }

      versionSelector.appendChild(btn);
    };

    if (!processedAvailable) {
      versionToolbarLabel.childNodes[0].nodeValue = "Choose image version ";
      makeBtn({
        label: "Use original image",
        version: "original",
        mode: "select",
        active: selectedVersion === "original"
      });
      makeBtn({
        label: "Send for AI cleanup",
        mode: "process",
        active: false
      });
      return;
    }

    versionToolbarLabel.childNodes[0].nodeValue = "Choose image version ";
    makeBtn({
      label: "Use original image",
      version: "original",
      mode: "select",
      active: selectedVersion === "original"
    });
    makeBtn({
      label: "Use AI processed image",
      version: "processed",
      mode: "select",
      active: selectedVersion === "processed"
    });
  }

  async function loadPreviewImage(src) {
    return new Promise((resolve, reject) => {
      previewImg.onload = () => resolve();
      previewImg.onerror = () => reject(new Error("Failed to load preview"));
      previewImg.src = src;
    });
  }

  async function switchPreview(version, chooseIt = false) {
    if (!sessionId) return;

    const src = `${API_BASE}/preview/${sessionId}?version=${encodeURIComponent(version)}&t=${Date.now()}`;
    await loadPreviewImage(src);

    activePreviewVersion = version;

    if (chooseIt) {
      const r = await fetch(`${API_BASE}/set-active/${sessionId}?version=${encodeURIComponent(version)}`, {
        method: 'POST',
        cache: 'no-store'
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "Failed to select image version");
      selectedVersion = version;
      setSelectionError(false);
    }

    if (version === 'original') {
      setBottomNote(processedAvailable
        ? "Original image selected. You can switch back to the AI processed version instantly."
        : "Original image selected. You can hit Done now, or send it for AI cleanup first.");
    } else {
      setBottomNote("AI processed image selected. Review it carefully on different backgrounds before clicking Done.");
    }

    renderQualityFlags(version === 'processed' ? qualityFlags : []);
    renderVersionSelector();
    setDoneState();
  }

  async function moveToReviewScreen(showLoader = false, loaderText = "Preparing preview…") {
    uploadShell.style.display = 'none';
    reviewWrap.style.display = 'flex';
    setStepLabel('Review logo');
    renderVersionSelector();
    setDoneState();
    if (showLoader) {
      showOverlay(loaderText, "Please wait while we load your image.");
    }
  }

  async function loadExistingSession(existingId) {
    const r = await fetch(`${API_BASE}/session-info/${existingId}?t=${Date.now()}`, { cache: "no-store" });
    const j = await r.json();
    if (!r.ok) throw new Error(j.error || "Saved session not found");

    sessionId = existingId;
    processedAvailable = !!j.processed_available;
    selectedVersion = j.selected ? (j.active_version || "") : "";
    qualityFlags = Array.isArray(j.quality_flags) ? j.quality_flags : [];
    isProcessing = !!j.processing;

    await moveToReviewScreen(true, "Loading saved image…");

    if (selectedVersion === 'processed' && processedAvailable) {
      await switchPreview('processed', false);
    } else {
      await switchPreview('original', false);
    }

    if (isProcessing) {
      startStageCycle();
      await pollReady(j.status_url);
    } else {
      hideOverlay();
      renderQualityFlags(selectedVersion === 'processed' ? qualityFlags : []);
      renderVersionSelector();
      setDoneState();
    }
  }

  async function pollReady(statusUrl) {
    for (let i = 0; i < 240; i++) {
      try {
        const r = await fetch(statusUrl + '?t=' + Date.now(), { cache: "no-store" });
        const j = await r.json();

        const stage = j.stage || j.status || "processing";
        overlayTitle.textContent = STAGE_LABELS[stage] || "Preparing your image…";

        if (j.status === 'ready' && j.processed_available) {
          stopStageCycle();
          processedAvailable = true;
          isProcessing = false;
          qualityFlags = Array.isArray(j.quality_flags) ? j.quality_flags : [];
          await switchPreview('processed', true);
          hideOverlay();
          return;
        }

        if (j.status === 'failed') {
          stopStageCycle();
          isProcessing = false;
          hideOverlay();
          previewStatus.innerHTML = `<span class="warn-badge">⚠ Processing failed — use original image or try again later</span>`;
          selectedVersion = "";
          renderVersionSelector();
          setDoneState();
          setSelectionError(true);
          return;
        }
      } catch (e) {
        console.warn("Status poll error:", e);
      }

      await new Promise(res => setTimeout(res, 800));
    }

    stopStageCycle();
    isProcessing = false;
    overlayTitle.textContent = "Still processing…";
    overlaySub.textContent = "This is taking longer than usual. Please wait a little longer.";
    renderVersionSelector();
    setDoneState();
  }

  async function handlePickedFile() {
    const f = fileEl.files && fileEl.files[0];
    if (!f) return;

    uploadStatus.textContent = "Uploading image…";

    const fd = new FormData();
    fd.append('file', f);

    try {
      const r = await fetch(`${API_BASE}/upload`, {
        method: 'POST',
        body: fd,
        cache: 'no-store'
      });

      const ct = (r.headers.get("content-type") || "").toLowerCase();
      if (!ct.includes("application/json")) {
        const text = await r.text();
        throw new Error("Upload failed (non-JSON response): " + text.slice(0, 200));
      }

      const j = await r.json();
      if (!r.ok) throw new Error(j.error || 'Upload failed');

      sessionId = j.session_id;
      processedAvailable = false;
      selectedVersion = "";
      qualityFlags = [];
      isProcessing = false;

      await moveToReviewScreen(true, "Loading preview…");
      activePreviewVersion = 'original';
      await loadPreviewImage(`${API_BASE}/preview/${sessionId}?version=original&t=${Date.now()}`);
      hideOverlay();

      renderVersionSelector();
      renderQualityFlags([]);
      setDoneState();
      setSelectionError(false);
      setBottomNote("Choose original or AI before saving. If it looks wrong here, it will look wrong on products.");

    } catch (err) {
      console.error(err);
      alert(err.message || "Upload failed");
      location.reload();
    }
  }

  async function runAiProcessing() {
    if (!sessionId || isProcessing || processedAvailable) return;

    try {
      isProcessing = true;
      setSelectionError(false);
      renderVersionSelector();
      setDoneState();

      const resp = await fetch(`${API_BASE}/process/${sessionId}`, {
        method: 'POST',
        cache: 'no-store'
      });
      const json = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(json.error || "Processing failed to start");

      if (json.cached) {
        processedAvailable = true;
        isProcessing = false;
        await switchPreview('processed', true);
        hideOverlay();
        return;
      }

      startStageCycle();
      await pollReady(`${API_BASE}/status/${sessionId}`);
    } catch (e) {
      console.error(e);
      isProcessing = false;
      stopStageCycle();
      hideOverlay();
      renderVersionSelector();
      setDoneState();
      alert(e.message || "AI processing failed.");
    }
  }

  fileEl.addEventListener('click', () => { fileEl.value = ""; });
  fileEl.addEventListener('change', handlePickedFile);
  fileEl.addEventListener('input', handlePickedFile);

  btnDone.addEventListener('click', async () => {
    if (!sessionId) {
      alert("No image session found.");
      return;
    }

    if (!selectedVersion) {
      setSelectionError(true);
      alert("Please choose either the original image or the AI processed image before continuing.");
      return;
    }

    btnDone.textContent = "Saving…";
    btnDone.disabled = true;

    try {
      const saveResp = await fetch(`${API_BASE}/finalize/${sessionId}`, {
        method: "POST",
        headers: { "Accept": "application/json" },
        cache: "no-store"
      });

      const saveJson = await saveResp.json().catch(() => ({}));
      if (!saveResp.ok) {
        throw new Error(saveJson.error || "Save failed");
      }

      const payload = {
        type: "studio-uploader:done",
        slot: SLOT,
        session_id: sessionId,
        finalize_url: `${API_BASE}/finalize/${sessionId}`,
        final_image_url: `${API_BASE}/final-file/${sessionId}`,
        saved: true,
        active_version: selectedVersion
      };

      const sent = notifyDone(payload);
      if (!sent) {
        if (RETURN_TO) {
          const url = new URL(RETURN_TO, API_BASE);
          url.searchParams.set("slot", SLOT);
          url.searchParams.set("session_id", sessionId);
          url.searchParams.set("finalize_url", payload.finalize_url);
          url.searchParams.set("final_image_url", payload.final_image_url);
          url.searchParams.set("saved", "1");
          url.searchParams.set("active_version", selectedVersion);
          window.location.href = url.toString();
        } else {
          btnDone.textContent = "Saved ✓";
        }
      } else {
        btnDone.textContent = "Saved ✓";
      }
    } catch (e) {
      console.error(e);
      alert(e.message || "Done failed — try again.");
      btnDone.textContent = "Done";
      btnDone.disabled = false;
      setDoneState();
    }
  });

  setBgMode('checker');

  (async function boot() {
    try {
      if (EXISTING_SESSION_ID) {
        await loadExistingSession(EXISTING_SESSION_ID);
      }
    } catch (e) {
      console.warn("Failed to load existing session:", e);
    }
  })();
</script>
</body>
</html>"""
    return HTMLResponse(content=html)
