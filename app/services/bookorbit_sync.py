"""
BookOrbit to Commonplace sync engine.

Imports annotations (kobo, koreader, web) from a BookOrbit server
into Commonplace's local database using SHA256 fingerprint dedup
and watermark tracking.

Now supports per-user sync for the multi-user fork.
"""

import logging
import secrets
from datetime import datetime
from typing import Any

import httpx

from app.services.import_service import highlight_fingerprint

logger = logging.getLogger(__name__)

ORIGIN_SOURCE_TYPE = {
    "kobo": "kobo",
    "koreader": "koreader",
    "web": "web",
}

_PAGE_SIZE = 100
_LOGIN_TIMEOUT = 15
_ANNOTATION_TIMEOUT = 30

# BookOrbit API routes used by the sync
_AUTH_ME = "/api/v1/auth/me"
_ANNOTATIONS = "/api/v1/annotations"


# ── Auth helpers ────────────────────────────────────────────────────────────
#
# Two supported auth modes, resolved per request:
#   1. API key  (BookOrbit >= the api-keys release) — stateless, sent as
#      ``X-Api-Key``. Preferred: no password stored, revocable, scoped.
#   2. Username + password — the original login flow, kept so existing
#      installations keep working without any migration.
# An API key wins when both are present.


def auth_headers(api_key: str | None) -> dict:
    """Header dict for API-key auth, or ``{}`` when no key is configured."""
    key = (api_key or "").strip()
    return {"X-Api-Key": key} if key else {}


def has_credentials(config: dict) -> bool:
    """Whether ``config`` has enough to attempt a sync."""
    if not (config.get("url") or "").strip():
        return False
    if (config.get("api_key") or "").strip():
        return True
    return bool(
        (config.get("username") or "").strip()
        and (config.get("password") or "").strip()
    )


def _error_message(status: int, body: Any) -> str:
    """Human-readable message from a BookOrbit error response."""
    if not isinstance(body, dict):
        return f"HTTP {status}"
    msg = body.get("message") or body.get("error") or f"HTTP {status}"
    code = body.get("errorCode") or ""
    if code == "API_KEYS_DISABLED":
        return "API keys are disabled on this BookOrbit server"
    if code == "API_KEY_ROUTE_FORBIDDEN":
        return "This BookOrbit route refuses API keys"
    if code == "API_KEY_READ_ONLY":
        return "This API key is read-only and the route needs write access"
    if status == 429:
        return "Too many invalid key attempts — BookOrbit is rate limiting"
    return msg if isinstance(msg, str) else str(msg)


async def _get_config(db, user_id: int) -> dict:
    from app.services.user_settings import get as _ug
    return {
        "url": await _ug(db, user_id, "bookorbit_url", ""),
        "api_key": await _ug(db, user_id, "bookorbit_api_key", ""),
        "username": await _ug(db, user_id, "bookorbit_username", ""),
        "password": await _ug(db, user_id, "bookorbit_password", ""),
        "enabled": await _ug(db, user_id, "bookorbit_sync_enabled", False),
        "last_synced_id": await _ug(db, user_id, "bookorbit_last_synced_id", 0),
        "last_synced_at": await _ug(db, user_id, "bookorbit_last_synced_at", ""),
        "disabled_reason": await _ug(db, user_id, "bookorbit_disabled_reason", ""),
    }


async def _save_config(db, user_id: int, config: dict) -> None:
    from app.services.user_settings import set_ as _us
    # Both the settings form (url/credentials/enabled) and the sync's own
    # bookkeeping (watermark, failure reason) go through here, so every key
    # either path writes must be allowed — otherwise the watermark is silently
    # dropped and the status panel shows "Never" forever.
    allowed = {
        "bookorbit_url", "bookorbit_api_key", "bookorbit_username",
        "bookorbit_password", "bookorbit_sync_enabled", "bookorbit_disabled_reason",
        "bookorbit_last_synced_id", "bookorbit_last_synced_at",
    }
    for k in allowed:
        if k in config:
            await _us(db, user_id, k, config[k])


async def _json_request(
    client: httpx.AsyncClient,
    url: str,
    method: str = "GET",
    json_data: dict | None = None,
    headers: dict | None = None,
) -> tuple[int, Any]:
    try:
        resp = await client.request(method, url, json=json_data, headers=headers)
        body = resp.json() if resp.text else {}
        return resp.status_code, body
    except httpx.TimeoutException:
        return 0, {"error": "Request timed out"}
    except httpx.RequestError as e:
        return 0, {"error": str(e)}
    except Exception as e:
        return 0, {"error": str(e)}


async def test_connection(
    url: str,
    username: str = "",
    password: str = "",
    api_key: str = "",
) -> dict:
    """Test BookOrbit credentials.

    Validates an API key against ``GET /api/v1/auth/me`` when one is given,
    otherwise falls back to the username/password login POST. Returns
    ``{"ok": True, "method": "api_key"|"password"}`` on success, or
    ``{"ok": False, "method": ..., "error": "..."}``.
    """
    url = (url or "").strip()
    if not url:
        return {"ok": False, "error": "Server URL is required"}

    clean_url = url.rstrip("/")
    key = (api_key or "").strip()

    if key:
        async with httpx.AsyncClient(timeout=_LOGIN_TIMEOUT) as client:
            status, body = await _json_request(
                client, f"{clean_url}{_AUTH_ME}", headers=auth_headers(key),
            )
        if status == 200:
            info = body if isinstance(body, dict) else {}
            return {
                "ok": True,
                "method": "api_key",
                "username": info.get("username") or info.get("email") or "",
                "access": info.get("access") or info.get("apiKeyAccess") or "",
            }
        return {"ok": False, "method": "api_key", "error": _error_message(status, body)}

    if not username or not password:
        return {"ok": False, "error": "Provide an API key, or a username and password"}

    async with httpx.AsyncClient(timeout=_LOGIN_TIMEOUT) as client:
        status, body = await _json_request(
            client, f"{clean_url}/api/v1/auth/login",
            method="POST",
            json_data={"username": username, "password": password},
        )
    if status == 200:
        return {"ok": True, "method": "password"}
    return {"ok": False, "method": "password", "error": _error_message(status, body)}


async def sync_from_bookorbit(db, user_id: int = 1) -> dict:
    """Run a sync pass for a given user. Returns stats dict."""
    config = await _get_config(db, user_id)
    if not config["enabled"]:
        return {"posted": 0, "skipped": 0, "errors": 0, "last_id": config["last_synced_id"]}
    if not has_credentials(config):
        return {"posted": 0, "skipped": 0, "errors": 0, "last_id": config["last_synced_id"]}

    clean_url = config["url"].rstrip("/")
    watermark = config["last_synced_id"]
    headers = auth_headers(config["api_key"])

    from sqlalchemy import text as sqltext

    async with httpx.AsyncClient(timeout=_ANNOTATION_TIMEOUT) as client:
        # An API key needs no login round-trip, but a cheap /auth/me call gives
        # the same "credentials rejected" signal the settings page shows.
        if headers:
            status, body = await _json_request(
                client, f"{clean_url}{_AUTH_ME}", headers=headers,
            )
            if status != 200:
                msg = _error_message(status, body)
                logger.warning("BookOrbit API key rejected (user %d): %s", user_id, msg)
                await _save_config(db, user_id, {"bookorbit_disabled_reason": f"auth_failed: {msg}"})
                await db.commit()
                return {"posted": 0, "skipped": 0, "errors": 0, "last_id": watermark}
        else:
            status, body = await _json_request(
                client, f"{clean_url}/api/v1/auth/login",
                method="POST",
                json_data={"username": config["username"], "password": config["password"]},
            )
            if status != 200:
                msg = _error_message(status, body)
                logger.warning("BookOrbit login failed (user %d): %s", user_id, msg)
                await _save_config(db, user_id, {"bookorbit_disabled_reason": f"login_failed: {msg}"})
                await db.commit()
                return {"posted": 0, "skipped": 0, "errors": 0, "last_id": watermark}

        await _save_config(db, user_id, {"bookorbit_disabled_reason": ""})

        all_annotations = []
        page = 1
        while True:
            url = (
                f"{clean_url}{_ANNOTATIONS}"
                f"?status=active&sortBy=createdAt&sortDir=asc"
                f"&page={page}&pageSize={_PAGE_SIZE}"
            )
            status, body = await _json_request(client, url, headers=headers)
            if status != 200:
                msg = _error_message(status, body)
                logger.warning(
                    "BookOrbit annotations fetch failed (user %d, page %d): %s",
                    user_id, page, msg,
                )
                # A credential/scope failure on the first page is a config
                # problem, not an empty library — surface it instead of
                # reporting a silent 0/0/0.
                if page == 1 and status in (401, 403, 404):
                    await _save_config(
                        db, user_id, {"bookorbit_disabled_reason": f"fetch_failed: {msg}"},
                    )
                    await db.commit()
                break
            items = body.get("items", [])
            if not items:
                break
            all_annotations.extend(items)
            total = body.get("total", 0)
            if page * _PAGE_SIZE >= total:
                break
            page += 1

    posted = 0
    skipped = 0
    errors = 0
    max_id = watermark

    result = await db.execute(
        sqltext("SELECT fingerprint FROM highlights WHERE fingerprint IS NOT NULL AND user_id = :uid"),
        {"uid": user_id},
    )
    existing_fingerprints = {row[0] for row in result.fetchall()}

    result = await db.execute(
        sqltext("SELECT source_id FROM highlights WHERE source_id LIKE 'bookorbit:%' AND user_id = :uid"),
        {"uid": user_id},
    )
    existing_source_ids = {row[0] for row in result.fetchall()}

    for ann in all_annotations:
        ann_id = int(ann["id"])
        if ann_id <= watermark:
            continue

        source_id = f"bookorbit:{ann_id}"
        if source_id in existing_source_ids:
            if ann_id > max_id:
                max_id = ann_id
            skipped += 1
            continue

        text = (ann.get("text") or "").strip()
        if not text:
            skipped += 1
            continue

        book_title = ann.get("bookTitle") or "Untitled"
        book_author = ann.get("author") or ""
        fp = highlight_fingerprint(text, book_title, book_author)

        if fp in existing_fingerprints:
            if ann_id > max_id:
                max_id = ann_id
            skipped += 1
            continue

        origin = ann.get("origin", "kobo")
        source_type = ORIGIN_SOURCE_TYPE.get(origin, origin)

        try:
            highlighted_at = None
            if ann.get("createdAt"):
                try:
                    highlighted_at = datetime.fromisoformat(ann["createdAt"].replace("Z", "+00:00"))
                except (ValueError, AttributeError):
                    pass

            stmt = sqltext("""
                INSERT INTO highlights
                    (user_id, text, note, page, chapter, source_type, source_id,
                     book_title, book_author, color, category, favorite,
                     highlighted_at, created_at, share_token, fingerprint)
                VALUES
                    (:user_id, :text, :note, :page, :chapter, :source_type, :source_id,
                     :book_title, :book_author, :color, :category, 0,
                     :highlighted_at, :created_at, :share_token, :fingerprint)
            """)

            await db.execute(stmt, {
                "user_id": user_id,
                "text": text,
                "note": ann.get("note") or None,
                "page": None,
                "chapter": ann.get("chapterTitle") or None,
                "source_type": source_type,
                "source_id": source_id,
                "book_title": book_title,
                "book_author": book_author,
                "color": ann.get("color") or None,
                "category": "books",
                "highlighted_at": highlighted_at,
                "created_at": datetime.utcnow(),
                "share_token": secrets.token_urlsafe(16),
                "fingerprint": fp,
            })

            await db.commit()
            posted += 1
            existing_fingerprints.add(fp)
            existing_source_ids.add(source_id)
            if ann_id > max_id:
                max_id = ann_id

        except Exception as e:
            await db.rollback()
            errors += 1
            logger.warning("Failed to import BookOrbit annotation %d (user %d): %s", ann_id, user_id, e)

    if posted > 0 or max_id > watermark:
        await _save_config(db, user_id, {
            "bookorbit_last_synced_id": max_id,
            "bookorbit_last_synced_at": datetime.utcnow().isoformat(),
        })
        await db.commit()

    logger.info(
        "BookOrbit sync (user %d): posted=%d skipped=%d errors=%d last_id=%d",
        user_id, posted, skipped, errors, max_id,
    )
    return {"posted": posted, "skipped": skipped, "errors": errors, "last_id": max_id}
