"""BookOrbit sync auth: API keys alongside the legacy username/password.

BookOrbit gained API keys (``bok_`` prefixed, sent as ``X-Api-Key``). The sync
must prefer a key when one is configured and keep the password flow working
untouched for installations that never set one. Settings are per-user here.
"""

import pytest
import pytest_asyncio

from app.services import bookorbit_sync as bos
from app.services import user_settings


# ── Fakes ───────────────────────────────────────────────────────────────────


class _FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body
        self.text = "{}" if body is None else "x"

    def json(self):
        return self._body


class _FakeClient:
    """Records every request the sync makes; replies from a lookup table."""

    def __init__(self, routes, calls):
        self._routes = routes
        self._calls = calls

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def request(self, method, url, json=None, headers=None):
        self._calls.append({"method": method, "url": url, "json": json, "headers": headers or {}})
        for fragment, response in self._routes.items():
            if fragment in url:
                return response
        return _FakeResponse(404, {"message": "not found"})


class _SessionCtx:
    def __init__(self, session):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def fake_http(monkeypatch):
    routes = {}
    calls = []
    monkeypatch.setattr(bos.httpx, "AsyncClient", _FakeClient(routes, calls))
    return routes, calls


# ── Pure helpers ────────────────────────────────────────────────────────────


def test_auth_headers_uses_x_api_key():
    assert bos.auth_headers("bok_abc") == {"X-Api-Key": "bok_abc"}


def test_auth_headers_strips_pasted_whitespace():
    assert bos.auth_headers("  bok_abc\n") == {"X-Api-Key": "bok_abc"}


def test_auth_headers_empty_when_no_key():
    assert bos.auth_headers("") == {}
    assert bos.auth_headers(None) == {}


@pytest.mark.parametrize(
    "config,expected",
    [
        ({"url": "http://bo", "api_key": "bok_x"}, True),
        ({"url": "http://bo", "username": "u", "password": "pw"}, True),
        ({"url": "http://bo", "api_key": "bok_x", "username": "u", "password": "pw"}, True),
        ({"url": "http://bo", "username": "u"}, False),
        ({"url": "", "api_key": "bok_x"}, False),
        ({"url": "http://bo"}, False),
        ({}, False),
    ],
)
def test_has_credentials(config, expected):
    assert bos.has_credentials(config) is expected


# ── test_connection ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_connection_with_api_key_hits_auth_me(fake_http):
    routes, calls = fake_http
    routes["/api/v1/auth/me"] = _FakeResponse(200, {"username": "brandon"})

    result = await bos.test_connection("http://bo/", api_key="bok_key")

    assert result["ok"] is True
    assert result["method"] == "api_key"
    assert result["username"] == "brandon"
    assert calls[0]["url"] == "http://bo/api/v1/auth/me"
    assert calls[0]["headers"] == {"X-Api-Key": "bok_key"}
    assert not any("/auth/login" in c["url"] for c in calls)


@pytest.mark.asyncio
async def test_connection_rejected_api_key_surfaces_server_message(fake_http):
    routes, _ = fake_http
    routes["/api/v1/auth/me"] = _FakeResponse(401, {"message": "Invalid API key"})

    result = await bos.test_connection("http://bo", api_key="bok_bad")

    assert result["ok"] is False
    assert "Invalid API key" in result["error"]


@pytest.mark.asyncio
async def test_connection_key_wins_over_password(fake_http):
    routes, calls = fake_http
    routes["/api/v1/auth/me"] = _FakeResponse(200, {"username": "brandon"})
    routes["/api/v1/auth/login"] = _FakeResponse(200, {})

    result = await bos.test_connection(
        "http://bo", username="u", password="pw", api_key="bok_key"
    )

    assert result["method"] == "api_key"
    assert not any("/auth/login" in c["url"] for c in calls)


@pytest.mark.asyncio
async def test_connection_falls_back_to_password_login(fake_http):
    routes, calls = fake_http
    routes["/api/v1/auth/login"] = _FakeResponse(200, {})

    result = await bos.test_connection("http://bo", username="u", password="pw")

    assert result["ok"] is True
    assert result["method"] == "password"
    assert calls[0]["method"] == "POST"


@pytest.mark.asyncio
async def test_connection_needs_some_credential(fake_http):
    routes, calls = fake_http

    result = await bos.test_connection("http://bo", username="u")

    assert result["ok"] is False
    assert "API key" in result["error"]
    assert calls == []


# ── sync_from_bookorbit (per-user) ──────────────────────────────────────────


async def _configure(db, user_id, **values):
    defaults = {
        "bookorbit_url": "http://bo",
        "bookorbit_api_key": "bok_key",
        "bookorbit_username": "",
        "bookorbit_password": "",
        "bookorbit_sync_enabled": True,
    }
    defaults.update(values)
    for key, value in defaults.items():
        await user_settings.set_(db, user_id, key, value)
    await db.commit()


@pytest.mark.asyncio
async def test_sync_sends_api_key_on_every_annotation_page(fake_http, db_session):
    routes, calls = fake_http
    await _configure(db_session, 7)
    routes["/api/v1/auth/me"] = _FakeResponse(200, {"username": "brandon"})
    routes["/api/v1/annotations"] = _FakeResponse(200, {"items": [], "total": 0})

    result = await bos.sync_from_bookorbit(db_session, user_id=7)

    assert result["posted"] == 0
    ann_calls = [c for c in calls if "/api/v1/annotations" in c["url"]]
    assert ann_calls
    assert all(c["headers"] == {"X-Api-Key": "bok_key"} for c in ann_calls)
    assert not any("/auth/login" in c["url"] for c in calls)
    config = await bos._get_config(db_session, 7)
    assert config["disabled_reason"] == ""


@pytest.mark.asyncio
async def test_sync_records_rejected_key_as_disabled_reason(fake_http, db_session):
    routes, calls = fake_http
    await _configure(db_session, 7)
    routes["/api/v1/auth/me"] = _FakeResponse(401, {"message": "Invalid API key"})

    result = await bos.sync_from_bookorbit(db_session, user_id=7)

    assert result["posted"] == 0
    config = await bos._get_config(db_session, 7)
    assert config["disabled_reason"].startswith("auth_failed:")
    assert not any("/api/v1/annotations" in c["url"] for c in calls)


@pytest.mark.asyncio
async def test_sync_legacy_password_flow_still_works(fake_http, db_session):
    routes, calls = fake_http
    await _configure(db_session, 7, bookorbit_api_key="",
                     bookorbit_username="u", bookorbit_password="pw")
    routes["/api/v1/auth/login"] = _FakeResponse(200, {})
    routes["/api/v1/annotations"] = _FakeResponse(200, {"items": [], "total": 0})

    result = await bos.sync_from_bookorbit(db_session, user_id=7)

    assert result["posted"] == 0
    login = [c for c in calls if "/auth/login" in c["url"]]
    assert len(login) == 1 and login[0]["method"] == "POST"
    ann_calls = [c for c in calls if "/api/v1/annotations" in c["url"]]
    assert all(c["headers"] == {} for c in ann_calls)


@pytest.mark.asyncio
async def test_sync_without_credentials_makes_no_requests(fake_http, db_session):
    routes, calls = fake_http
    await _configure(db_session, 7, bookorbit_api_key="")

    result = await bos.sync_from_bookorbit(db_session, user_id=7)

    assert result["posted"] == 0
    assert calls == []


@pytest.mark.asyncio
async def test_sync_persists_watermark(fake_http, db_session):
    """The status panel reads last_synced_at/last_synced_id from user_settings.

    _save_config's allowlist used to omit both keys, so the watermark was
    dropped on every run and the panel showed "Never" with ID 0 while imports
    kept working off fingerprint dedup.
    """
    routes, _ = fake_http
    await _configure(db_session, 7)
    routes["/api/v1/auth/me"] = _FakeResponse(200, {"username": "brandon"})
    routes["/api/v1/annotations"] = _FakeResponse(200, {
        "items": [{
            "id": 42,
            "text": "A highlight worth keeping.",
            "bookTitle": "Some Book",
            "author": "Some Author",
            "origin": "koreader",
            "createdAt": "2026-01-01T00:00:00Z",
        }],
        "total": 1,
    })

    result = await bos.sync_from_bookorbit(db_session, user_id=7)

    assert result["posted"] == 1
    assert result["last_id"] == 42
    config = await bos._get_config(db_session, 7)
    assert config["last_synced_id"] == 42
    assert config["last_synced_at"] != ""


# ── Settings routes ─────────────────────────────────────────────────────────
#
# The JSON settings routes sit behind AuthMiddleware, which verifies an
# ``Authorization: Token ...`` header against its own async_session.


@pytest_asyncio.fixture
async def api_headers(db_session, monkeypatch):
    import app.auth
    from app.auth import generate_api_token
    from app.models import ApiToken, User

    user = User(username="bouser", password_hash="x")
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    plaintext, token_hash, prefix = generate_api_token("test")
    db_session.add(ApiToken(
        user_id=user.id, name="test", token_hash=token_hash, token_prefix=prefix,
    ))
    await db_session.commit()

    monkeypatch.setattr(app.auth, "async_session", lambda: _SessionCtx(db_session))
    return {"Authorization": f"Token {plaintext}"}


@pytest.mark.asyncio
async def test_save_settings_persists_api_key(client, api_headers):
    resp = await client.post(
        "/api/settings/bookorbit-sync",
        json={
            "bookorbit_url": "http://bo",
            "bookorbit_api_key": "bok_saved",
            "bookorbit_sync_enabled": True,
        },
        headers=api_headers,
    )
    assert resp.json()["ok"] is True
