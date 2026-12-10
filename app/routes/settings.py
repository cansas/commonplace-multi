"""Settings page routes + API token management.

Settings storage has moved to app.services.user_settings for per-user
settings (theme, review_count, hardcover_api_key, push prefs).
Global settings (Mailjet config, BookOrbit config) stay file-backed
in app.services.settings_service.
"""
from fastapi import APIRouter, Depends, Request, Form, HTTPException, status, Header
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, delete
from app.database import get_db
from app.models import Highlight, Source, User, ApiToken
from app.auth import generate_api_token, hash_password, verify_password, get_current_user_id
from app.routes.share import get_share_token, external_base_url
from app.csrf import template_context, csrf_guard
from app.services.settings_service import (
    get_all as get_file_settings,
    get_email_config,
    save_email_config,
    set as _set_file,
    get as _get_file,
)
from app.services.user_settings import get as _user_get, set_ as _user_set
from app.template import render
from io import BytesIO
import base64
import qrcode

router = APIRouter(tags=["settings"])


def generate_qr_data_url(base_url: str, token: str) -> str:
    """Return a base64 data URI of a QR code PNG encoding the deep-link URL.

    The QR encodes `commonplace://setup?server=<base_url>&token=<token>`
    so the iOS Camera app can open it via the custom URL scheme.
    """
    qr_data = f"commonplace://setup?server={base_url}&token={token}"
    img = qrcode.make(qr_data, box_size=10)
    buf = BytesIO()
    img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode()
    return f"data:image/png;base64,{b64}"




@router.get("/settings", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    saved: str = "",
    new_token: str = "",
):
    # Read new_token from session (more secure than URL param)
    if not new_token:
        new_token = request.session.pop("new_token", "")
    new_token_qr = request.session.pop("new_token_qr", "")

    user_id = request.session.get("user_id", 1)

    result = await db.execute(select(func.count(Highlight.id)))
    total = result.scalar() or 0

    result = await db.execute(select(func.count(func.distinct(Highlight.book_title))))
    books = result.scalar() or 0

    # Fetch API tokens for display
    tokens = []
    if user_id:
        result = await db.execute(
            select(ApiToken).where(ApiToken.user_id == user_id)
            .order_by(ApiToken.created_at.desc())
        )
        tokens = result.scalars().all()

    # Per-user settings from DB
    review_count = await _user_get(db, user_id, "review_count", 10)
    theme = await _user_get(db, user_id, "theme", "modern")
    hc_key = await _user_get(db, user_id, "hardcover_api_key", "")
    push_enabled = await _user_get(db, user_id, "push_enabled", False)
    push_reminder_time = await _user_get(db, user_id, "push_reminder_time", "09:00")
    push_streak_alert_enabled = await _user_get(db, user_id, "push_streak_alert_enabled", False)
    push_streak_alert_time = await _user_get(db, user_id, "push_streak_alert_time", "20:00")

    # BookOrbit sync config (per-user DB-backed)
    bookorbit_config = {
        "url": await _user_get(db, user_id, "bookorbit_url", ""),
        "api_key": await _user_get(db, user_id, "bookorbit_api_key", ""),
        "username": await _user_get(db, user_id, "bookorbit_username", ""),
        "password": await _user_get(db, user_id, "bookorbit_password", ""),
        "enabled": await _user_get(db, user_id, "bookorbit_sync_enabled", False),
        "last_synced_id": await _user_get(db, user_id, "bookorbit_last_synced_id", 0),
        "last_synced_at": await _user_get(db, user_id, "bookorbit_last_synced_at", ""),
        "disabled_reason": await _user_get(db, user_id, "bookorbit_disabled_reason", ""),
    }

    # Readeck sync config (per-user DB-backed)
    readeck_config = {
        "url": await _user_get(db, user_id, "readeck_url", ""),
        "api_token": await _user_get(db, user_id, "readeck_api_token", ""),
        "enabled": await _user_get(db, user_id, "readeck_sync_enabled", False),
        "last_synced_at": await _user_get(db, user_id, "readeck_last_synced_at", ""),
        "last_imported_count": await _user_get(db, user_id, "readeck_last_imported_count", 0),
        "disabled_reason": await _user_get(db, user_id, "readeck_disabled_reason", ""),
    }

    return render(
        request,
        "settings.html",
        template_context(
            request,
            active_page="settings",
            tokens=tokens,
            total_highlights=total,
            total_books=books,
            review_count=review_count,
            saved=saved,
            new_token=new_token,
            new_token_qr=new_token_qr,
            username=request.session.get("username", ""),
            hardcover_key=hc_key,
            email_config=get_email_config(),
            bookorbit_config=bookorbit_config,
            readeck_config=readeck_config,
            user_theme=theme,
            push_enabled=push_enabled,
            push_reminder_time=push_reminder_time,
            push_streak_alert_enabled=push_streak_alert_enabled,
            push_streak_alert_time=push_streak_alert_time,
        ),
    )


# ── BookOrbit Sync Settings ────────────────────────────────────────────────


@router.post("/api/settings/bookorbit-sync")
async def save_bookorbit_sync_settings(
    request: Request,
    body: dict,
    db: AsyncSession = Depends(get_db),
):
    """Save BookOrbit sync configuration (per-user DB-backed).

    Two credential styles are stored side by side: an API key (preferred) and
    the legacy username/password pair. An empty API key falls back to the
    password pair, so existing setups keep working.
    """
    user_id = await get_current_user_id(request)
    from app.services.user_settings import set_ as _us
    allowed = {"bookorbit_url", "bookorbit_api_key", "bookorbit_username",
               "bookorbit_password", "bookorbit_sync_enabled"}
    for k in allowed:
        if k in body:
            await _us(db, user_id, k, body[k])
    if ({"bookorbit_api_key", "bookorbit_password", "bookorbit_sync_enabled"} & set(body)):
        await _us(db, user_id, "bookorbit_disabled_reason", "")
    await db.commit()
    return {"ok": True}


@router.post("/api/settings/bookorbit-test")
async def test_bookorbit_connection(
    request: Request,
    body: dict,
    db: AsyncSession = Depends(get_db),
):
    """Test BookOrbit connection with an API key or username/password."""
    from app.services.bookorbit_sync import test_connection
    user_id = await get_current_user_id(request)
    from app.services.user_settings import get as _ug

    url = (body.get("bookorbit_url") or "").strip()
    api_key = (body.get("bookorbit_api_key") or "").strip()
    username = (body.get("bookorbit_username") or "").strip()
    password = (body.get("bookorbit_password") or "").strip()

    if not url:
        url = await _ug(db, user_id, "bookorbit_url", "")
    if not api_key:
        api_key = await _ug(db, user_id, "bookorbit_api_key", "")
    if not username:
        username = await _ug(db, user_id, "bookorbit_username", "")
    if not password:
        password = await _ug(db, user_id, "bookorbit_password", "")

    return await test_connection(url, username, password, api_key)


@router.post("/api/settings/bookorbit-sync-now")
async def trigger_bookorbit_sync(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Manually trigger a BookOrbit sync for the current user."""
    from app.services.bookorbit_sync import sync_from_bookorbit, _get_config, has_credentials
    user_id = await get_current_user_id(request)
    config = await _get_config(db, user_id)
    if not config["enabled"]:
        return {"ok": False, "error": "BookOrbit sync is not enabled. Save settings first."}
    if not has_credentials(config):
        return {
            "ok": False,
            "error": "BookOrbit sync needs a server URL plus an API key or username and password.",
        }
    result = await sync_from_bookorbit(db, user_id=user_id)
    return {"ok": True, "result": result}


# ── Readeck Sync Settings ───────────────────────────────────────────────────


@router.post("/api/settings/readeck-sync")
async def save_readeck_sync_settings(
    request: Request,
    body: dict,
    db: AsyncSession = Depends(get_db),
):
    """Save Readeck sync configuration (per-user DB-backed)."""
    user_id = await get_current_user_id(request)
    from app.services.user_settings import set_ as _us
    allowed = {"readeck_url", "readeck_api_token", "readeck_sync_enabled"}
    for k in allowed:
        if k in body:
            await _us(db, user_id, k, body[k])
    if "readeck_api_token" in body or "readeck_sync_enabled" in body:
        await _us(db, user_id, "readeck_disabled_reason", "")
    await db.commit()
    return {"ok": True}


@router.post("/api/settings/readeck-test")
async def test_readeck_connection(
    request: Request,
    body: dict,
    db: AsyncSession = Depends(get_db),
):
    """Test Readeck connection."""
    from app.services.readeck_sync import test_connection
    user_id = await get_current_user_id(request)
    from app.services.user_settings import get as _ug

    url = body.get("readeck_url", "").strip()
    api_token = body.get("readeck_api_token", "").strip()

    if not url:
        url = await _ug(db, user_id, "readeck_url", "")
    if not api_token:
        api_token = await _ug(db, user_id, "readeck_api_token", "")

    result = await test_connection(url, api_token)
    return result


@router.post("/api/settings/readeck-sync-now")
async def trigger_readeck_sync(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Manually trigger a Readeck sync for the current user."""
    user_id = await get_current_user_id(request)
    from app.services.readeck_sync import sync_from_readeck, _get_config

    config = await _get_config(db, user_id)
    if not config["enabled"]:
        return {"ok": False, "error": "Readeck sync is not enabled. Save settings first."}
    if not config["url"] or not config["api_token"]:
        return {"ok": False, "error": "Readeck URL and API token are not configured."}

    result = await sync_from_readeck(db, user_id=user_id)
    return {"ok": True, "result": result}


# ── Review count ───────────────────────────────────────────────────────────


@router.post("/settings/review-count")
async def set_review_count(
    request: Request,
    csrf_token: str = Form(default=""),
    count: int = Form(default=10),
    db: AsyncSession = Depends(get_db),
):
    csrf_guard(request, csrf_token)
    user_id = request.session.get("user_id", 1)
    n = max(5, min(30, count))
    await _user_set(db, user_id, "review_count", n)
    await db.commit()
    return RedirectResponse(url="/settings?saved=1", status_code=303)


@router.post("/settings/theme")
async def set_theme(
    request: Request,
    csrf_token: str = Form(default=""),
    theme: str = Form(default="modern"),
    db: AsyncSession = Depends(get_db),
):
    csrf_guard(request, csrf_token)
    user_id = request.session.get("user_id", 1)
    t = theme.strip().lower()
    from app.services.theme_service import get_all_themes
    valid = {th["name"] for th in get_all_themes()}
    if t not in valid:
        t = "modern"
    await _user_set(db, user_id, "theme", t)
    await db.commit()
    request.session["theme"] = t
    return {"ok": True, "theme": t}


@router.post("/settings/cover-source")
async def set_cover_source(
    request: Request,
    csrf_token: str = Form(default=""),
    hardcover_key: str = Form(default=""),
    action: str = Form(default="set"),
    db: AsyncSession = Depends(get_db),
):
    csrf_guard(request, csrf_token)
    user_id = request.session.get("user_id")
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)

    if action == "clear":
        await _user_set(db, user_id, "hardcover_api_key", "")
        await db.commit()
        return {"ok": True, "message": "Hardcover API key removed"}

    key = hardcover_key.strip()
    if key and len(key) < 4:
        raise HTTPException(status_code=400, detail="Key too short")
    if len(key) > 2048:
        raise HTTPException(status_code=400, detail="Key too long")

    await _user_set(db, user_id, "hardcover_api_key", key)
    await db.commit()

    if key:
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                test_resp = await client.post(
                    "https://api.hardcover.app/v1/graphql",
                    json={"query": "{ me { id } }"},
                    headers={"Authorization": f"Bearer {key}"},
                )
            if test_resp.status_code == 200:
                return {"ok": True, "connected": True, "message": "Key saved and verified"}
            else:
                return {"ok": True, "connected": False, "message": "Key saved but connection test failed"}
        except Exception:
            return {"ok": True, "connected": False, "message": "Key saved but could not reach Hardcover API"}

    return {"ok": True, "connected": False, "message": "Key cleared"}


# ── Password change ────────────────────────────────────────────────────────


@router.post("/settings/change-password")
async def change_password(
    request: Request,
    csrf_token: str = Form(default=""),
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    csrf_guard(request, csrf_token)
    user_id = request.session.get("user_id")
    if not user_id:
        return RedirectResponse(url="/login", status_code=303)

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        return RedirectResponse(url="/login", status_code=303)

    if not verify_password(current_password, user.password_hash):
        return RedirectResponse(url="/settings?error=wrong-password", status_code=303)

    if len(new_password) < 8:
        return RedirectResponse(url="/settings?error=weak-password", status_code=303)

    if new_password != confirm_password:
        return RedirectResponse(url="/settings?error=mismatch", status_code=303)

    user.password_hash = hash_password(new_password)
    await db.commit()

    return RedirectResponse(url="/settings?saved=1", status_code=303)


# ── Token management API ──────────────────────────────────────────────────


@router.get("/api/tokens")
async def list_tokens(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """List device tokens (prefix only, no secrets)."""
    user_id = request.session.get("user_id")
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)

    result = await db.execute(
        select(ApiToken).where(ApiToken.user_id == user_id)
        .order_by(ApiToken.created_at.desc())
    )
    tokens = result.scalars().all()
    return [
        {
            "id": t.id,
            "name": t.name,
            "prefix": t.token_prefix,
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "last_used_at": t.last_used_at.isoformat() if t.last_used_at else None,
        }
        for t in tokens
    ]


@router.post("/api/tokens")
async def create_token(
    request: Request,
    body: dict,
    db: AsyncSession = Depends(get_db),
):
    """Create a new named device token. Returns plaintext exactly once."""
    user_id = request.session.get("user_id")
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)

    name = body.get("name", "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Token name is required")
    if len(name) > 128:
        raise HTTPException(status_code=400, detail="Token name too long")

    plaintext, token_hash, token_prefix = generate_api_token(name)
    tok = ApiToken(
        user_id=user_id,
        name=name,
        token_hash=token_hash,
        token_prefix=token_prefix,
    )
    db.add(tok)
    await db.commit()

    # Generate QR data URL for mobile setup
    base_url = external_base_url(request)
    qr_data_url = generate_qr_data_url(base_url, plaintext)

    return {"name": name, "prefix": token_prefix, "token": plaintext, "qr_data_url": qr_data_url}


@router.delete("/api/tokens/{token_id}")
async def revoke_token(
    request: Request,
    token_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Revoke (delete) a device token."""
    user_id = request.session.get("user_id")
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)

    result = await db.execute(
        select(ApiToken).where(
            ApiToken.id == token_id,
            ApiToken.user_id == user_id,
        )
    )
    tok = result.scalar_one_or_none()
    if not tok:
        raise HTTPException(status_code=404, detail="Token not found")

    await db.delete(tok)
    await db.commit()
    return {"ok": True}


@router.post("/settings/create-token")
async def create_token_form(
    request: Request,
    csrf_token: str = Form(default=""),
    token_name: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    csrf_guard(request, csrf_token)
    """Create a token from the settings page form."""
    user_id = request.session.get("user_id")
    if not user_id:
        return RedirectResponse(url="/login", status_code=303)

    name = token_name.strip()
    if not name:
        return RedirectResponse(url="/settings?error=Name+required", status_code=303)

    plaintext, token_hash, token_prefix = generate_api_token(name)
    tok = ApiToken(
        user_id=user_id,
        name=name,
        token_hash=token_hash,
        token_prefix=token_prefix,
    )
    db.add(tok)
    await db.commit()

    request.session["new_token"] = plaintext

    # Generate QR data URL for mobile setup
    base_url = external_base_url(request)
    request.session["new_token_qr"] = generate_qr_data_url(base_url, plaintext)

    return RedirectResponse(url="/settings?saved=1", status_code=303)


@router.post("/settings/revoke-token/{token_id}")
async def revoke_token_form(
    request: Request,
    token_id: int,
    csrf_token: str = Form(default=""),
    db: AsyncSession = Depends(get_db),
):
    csrf_guard(request, csrf_token)
    """Revoke a token from the settings page form."""
    user_id = request.session.get("user_id")
    if not user_id:
        return RedirectResponse(url="/login", status_code=303)

    result = await db.execute(
        select(ApiToken).where(
            ApiToken.id == token_id,
            ApiToken.user_id == user_id,
        )
    )
    tok = result.scalar_one_or_none()
    if tok:
        await db.delete(tok)
        await db.commit()

    return RedirectResponse(url="/settings?saved=1", status_code=303)


@router.post("/settings/reset")
async def reset_database(
    request: Request,
    csrf_token: str = Form(default=""),
    confirm: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    csrf_guard(request, csrf_token)
    """Delete all highlights and review history. Requires typing 'reset'."""
    if confirm.strip().lower() != "reset":
        return RedirectResponse(url="/settings?error=Type+%22reset%22+to+confirm", status_code=303)

    from app.models import Highlight, ReviewLog, Source, Tag, highlight_tags
    await db.execute(highlight_tags.delete())
    await db.execute(ReviewLog.__table__.delete())
    await db.execute(Highlight.__table__.delete())
    await db.execute(Tag.__table__.delete())
    await db.execute(Source.__table__.delete())
    await db.commit()
    return RedirectResponse(url="/", status_code=303)


# ── Email Settings ─────────────────────────────────────────────────────────


@router.post("/api/digest/trigger")
async def trigger_digest(
    request: Request,
    x_digest_secret: str = Header(default=""),
):
    """Trigger a digest check on-demand (for external cron)."""
    from os import environ as _environ
    expected = _environ.get("DIGEST_SECRET", "")
    if expected and x_digest_secret != expected:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid digest secret")

    from app.services.digest_scheduler import check_and_send_digest
    await check_and_send_digest()
    return {"ok": True}


@router.post("/api/settings/email")
async def save_email_settings(
    request: Request,
    body: dict,
):
    """Save email/Mailjet configuration (global/file-backed)."""
    config = {k: v for k, v in body.items()
              if k in ("mailjet_api_key", "mailjet_secret_key", "email_from_name",
                       "email_from_addr", "email_to_addr", "email_digest_enabled",
                       "email_digest_time", "base_url")}
    save_email_config(config)
    return {"ok": True}


@router.post("/api/settings/email/test")
async def send_test_email(
    request: Request,
    body: dict,
):
    """Send a test email using current Mailjet config."""
    from app.services.email_digest import send_test_email as _send_test
    from os import environ

    api_key = body.get("mailjet_api_key") or _get_file("mailjet_api_key", "")
    secret_key = body.get("mailjet_secret_key") or _get_file("mailjet_secret_key", "")
    from_name = body.get("email_from_name") or _get_file("email_from_name", "Commonplace")
    from_email = body.get("email_from_addr") or _get_file("email_from_addr", "")
    to_email = body.get("email_to_addr") or _get_file("email_to_addr", "")

    if not api_key or not secret_key:
        raise HTTPException(status_code=400, detail="Mailjet API credentials required")

    try:
        await _send_test(
            api_key=api_key,
            secret_key=secret_key,
            from_name=from_name,
            from_email=from_email,
            to_email=to_email,
        )
        return {"ok": True, "message": "Test email sent successfully"}
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))


# ── Push notification settings ─────────────────────────────────────────────


@router.post("/api/settings/push")
async def save_push_settings(
    request: Request,
    body: dict,
    db: AsyncSession = Depends(get_db),
):
    """Save push notification preferences per-user."""
    user_id = request.session.get("user_id", 1)

    for key in ("push_enabled", "push_reminder_time",
                "push_streak_alert_enabled", "push_streak_alert_time",
                "last_push_reminder_sent", "last_push_streak_alert_sent"):
        if key in body:
            await _user_set(db, user_id, key, body[key])
    await db.commit()
    return {"ok": True}
