"""Backend resilience: SQLite session released before external I/O, Observium
timeouts / 503 / backoff, bounded rrdtool queue, typed map settings, bounded
Observium ids, OAuth callback errors, SQLite pragmas, readiness probe and
audit logging of failed writes."""

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

os.environ.setdefault("APP_SECRET_KEY", "test-secret-key-for-tests")
os.environ.setdefault("AUTH_DISABLED", "true")
os.environ.setdefault("APP_DB_URL", "sqlite+aiosqlite:///:memory:")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client():
    from app.main import app
    from app.models.database import init_db

    await init_db()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
def fresh_observium(monkeypatch):
    """No real pool, no lock bound to another test's loop, no down window."""
    import app.datasources.observium as observium_mod

    monkeypatch.setattr(observium_mod, "_pool", None)
    monkeypatch.setattr(observium_mod, "_pool_lock", None)
    observium_mod.clear_cache()
    yield observium_mod
    observium_mod.clear_cache()


async def _make_map(client: AsyncClient) -> str:
    resp = await client.post("/api/maps", json={"name": "Resilience Map"})
    assert resp.status_code == 200
    return resp.json()["id"]


async def _make_node(client: AsyncClient, map_id: str, name: str, **extra) -> str:
    resp = await client.post(
        f"/api/maps/{map_id}/nodes",
        json={"name": name, "node_type": "router", **extra},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["id"]


async def _make_link(client: AsyncClient, map_id: str, a: str, b: str, **extra) -> str:
    resp = await client.post(
        f"/api/maps/{map_id}/links",
        json={"name": "l", "source_id": a, "target_id": b, **extra},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["id"]


# ── 1. SQLite session released before Observium / rrdtool ──────────────


@pytest.mark.anyio
async def test_session_released_before_external_io(client, monkeypatch):
    import app.datasources.observium as observium_mod
    import app.datasources.rrd as rrd_mod
    from app.main import app
    from app.models import get_db
    from app.models.database import async_session

    map_id = await _make_map(client)
    a = await _make_node(client, map_id, "A", observium_device_id=11)
    b = await _make_node(client, map_id, "B")
    link_id = await _make_link(
        client,
        map_id,
        a,
        b,
        observium_port_id_a=100,
        extra={"hostname": "rtr1", "port_identifier": "7"},
    )
    await client.put(
        f"/api/maps/{map_id}", json={"public_settings": {"show_graph": True}}
    )
    token = (await client.post(f"/api/maps/{map_id}/share")).json()["public_token"]

    sessions: list = []
    held: list[tuple[str, bool]] = []

    async def tracking_db():
        async with async_session() as session:
            sessions.append(session)
            yield session

    def record(what: str) -> None:
        held.append((what, any(s.in_transaction() for s in sessions)))

    async def fake_ports(port_ids):
        record("ports")
        return {}

    async def fake_devices(device_ids):
        record("devices")
        return {}

    async def fake_info(port_id):
        record("rrd_info")
        return {"hostname": "rtr1", "port_id": port_id, "ifIndex": 7}

    async def fake_history(hostname, port_identifier, start, end, resolution):
        record("rrdtool")
        return {"timestamps": [1], "in_bps": [1.0], "out_bps": [2.0]}

    monkeypatch.setattr(observium_mod, "get_ports_traffic", fake_ports)
    monkeypatch.setattr(observium_mod, "get_devices_status", fake_devices)
    monkeypatch.setattr(observium_mod, "get_port_rrd_info", fake_info)
    monkeypatch.setattr(rrd_mod, "fetch_history", fake_history)
    app.dependency_overrides[get_db] = tracking_db

    urls = [
        f"/api/datasources/traffic/live?map_id={map_id}",
        f"/api/datasources/traffic/nodes?map_id={map_id}",
        f"/api/datasources/traffic/history/by-port?port_id=100&map_id={map_id}",
        "/api/datasources/traffic/history"
        f"?hostname=rtr1&port_identifier=7&map_id={map_id}&start=-2h",
        f"/api/public/maps/{token}/traffic",
        f"/api/public/maps/{token}/nodes-status",
        f"/api/public/maps/{token}/links/{link_id}/history?start=-3h",
    ]
    for url in urls:
        observium_mod.clear_cache()
        resp = await client.get(url)
        assert resp.status_code == 200, (url, resp.text)

    assert {what for what, _ in held} == {
        "ports",
        "devices",
        "rrd_info",
        "rrdtool",
    }
    assert [what for what, in_tx in held if in_tx] == []


# ── 2/3. Observium timeouts, 503, backoff ───────────────────────────────


class _FakeConn:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _FakePool:
    def __init__(self):
        self.conn = _FakeConn()

    def acquire(self):
        pool = self

        @asynccontextmanager
        async def ctx():
            yield pool.conn

        return ctx()


@pytest.mark.anyio
async def test_observium_query_timeout_is_503_and_conn_discarded(
    fresh_observium, monkeypatch
):
    from fastapi import HTTPException

    from app.config import get_settings

    pool = _FakePool()
    monkeypatch.setattr(fresh_observium, "_pool", pool)
    monkeypatch.setattr(get_settings(), "observium_query_timeout", 0.05)

    async def slow_query(port_ids):
        async with fresh_observium.get_observium_db():
            await asyncio.sleep(5)

    monkeypatch.setattr(fresh_observium, "_query_ports_traffic", slow_query)

    started = time.monotonic()
    with pytest.raises(HTTPException) as exc_info:
        await fresh_observium.get_ports_traffic([1, 2])
    assert time.monotonic() - started < 2
    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Observium unavailable"
    # A half-read connection must never go back to the pool.
    assert pool.conn.closed


@pytest.mark.anyio
async def test_observium_pool_gets_connect_timeout(fresh_observium, monkeypatch):
    import asyncmy

    captured: dict = {}

    async def fake_create_pool(**kwargs):
        captured.update(kwargs)
        return _FakePool()

    monkeypatch.setattr(asyncmy, "create_pool", fake_create_pool)
    await fresh_observium._get_pool()
    assert captured["connect_timeout"] == 5


@pytest.mark.anyio
async def test_observium_down_fails_fast_with_backoff(
    fresh_observium, monkeypatch, caplog
):
    import asyncmy
    from fastapi import HTTPException

    calls = 0

    async def failing_create_pool(**kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        raise OSError("connection refused")

    monkeypatch.setattr(asyncmy, "create_pool", failing_create_pool)

    with caplog.at_level(logging.WARNING):
        results = await asyncio.gather(
            *(fresh_observium.get_devices_status([i]) for i in range(1, 6)),
            fresh_observium.get_devices(),
            return_exceptions=True,
        )
        # Pool creation is attempted once, not serially by every waiter.
        assert calls == 1
        for result in results:
            assert isinstance(result, HTTPException)
            assert result.status_code == 503

        # Inside the down window: no new connection attempt.
        with pytest.raises(HTTPException):
            await fresh_observium.get_devices_status([42])
        assert calls == 1

    warnings = [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING and r.name.startswith("netmap")
    ]
    assert len(warnings) == 1
    assert warnings[0].exc_info is None
    assert "Observium" in warnings[0].getMessage()

    # Window over: the next request tries again.
    monkeypatch.setattr(fresh_observium, "_down_until", 0.0)
    with pytest.raises(HTTPException):
        await fresh_observium.get_devices_status([43])
    assert calls == 2


@pytest.mark.anyio
async def test_observium_cache_hit_served_while_down(fresh_observium, monkeypatch):
    from fastapi import HTTPException

    monkeypatch.setattr(fresh_observium, "_pool", _FakePool())
    queries: list[list[int]] = []

    async def counting_query(port_ids):
        async with fresh_observium.get_observium_db():
            queries.append(port_ids)
            return {pid: {"port_id": pid} for pid in port_ids}

    monkeypatch.setattr(fresh_observium, "_query_ports_traffic", counting_query)

    assert await fresh_observium.get_ports_traffic([1]) == {1: {"port_id": 1}}
    monkeypatch.setattr(fresh_observium, "_down_until", time.monotonic() + 60)
    # Cached key: served without touching Observium.
    assert await fresh_observium.get_ports_traffic([1]) == {1: {"port_id": 1}}
    assert queries == [[1]]
    # Cache miss inside the down window: fails fast.
    with pytest.raises(HTTPException) as exc_info:
        await fresh_observium.get_ports_traffic([2])
    assert exc_info.value.status_code == 503
    assert queries == [[1]]


@pytest.mark.anyio
async def test_observium_endpoint_returns_503(client, fresh_observium, monkeypatch):
    import asyncmy

    async def failing_create_pool(**kwargs):
        raise asyncmy.errors.OperationalError(2003, "Can't connect")

    monkeypatch.setattr(asyncmy, "create_pool", failing_create_pool)
    map_id = await _make_map(client)
    a = await _make_node(client, map_id, "A")
    b = await _make_node(client, map_id, "B")
    await _make_link(client, map_id, a, b, observium_port_id_a=100)

    resp = await client.get(f"/api/datasources/traffic/live?map_id={map_id}")
    assert resp.status_code == 503
    assert resp.json() == {"detail": "Observium unavailable"}
    resp = await client.get("/api/datasources/observium/devices")
    assert resp.status_code == 503


# ── 4. rrdtool queue bound + legacy history cache ───────────────────────


@pytest.fixture
def rrd_file(tmp_path, monkeypatch):
    import app.datasources.rrd as rrd_mod

    (tmp_path / "rtr1").mkdir()
    (tmp_path / "rtr1" / "port-7.rrd").write_bytes(b"")
    monkeypatch.setattr(
        rrd_mod,
        "get_settings",
        lambda: SimpleNamespace(observium_rrd_path=str(tmp_path)),
    )
    return rrd_mod


@pytest.mark.anyio
async def test_rrdtool_queue_wait_is_bounded(rrd_file, monkeypatch):
    started_procs = 0

    async def fake_exec(*cmd, **kwargs):
        nonlocal started_procs
        started_procs += 1
        raise AssertionError("must not start rrdtool without a slot")

    monkeypatch.setattr(rrd_file.asyncio, "create_subprocess_exec", fake_exec)
    # All slots busy.
    monkeypatch.setattr(rrd_file, "_RRDTOOL_CONCURRENCY", asyncio.Semaphore(0))
    monkeypatch.setattr(rrd_file, "RRD_QUEUE_TIMEOUT_SECONDS", 0.05)

    started = time.monotonic()
    data = await rrd_file.fetch_history("rtr1", "7", "-1h", "now", 300)
    assert time.monotonic() - started < 2
    assert data == {"timestamps": [], "in_bps": [], "out_bps": []}
    assert started_procs == 0


@pytest.mark.anyio
async def test_legacy_history_is_cached(client, monkeypatch):
    import app.datasources.rrd as rrd_mod

    map_id = await _make_map(client)
    a = await _make_node(client, map_id, "A")
    b = await _make_node(client, map_id, "B")
    await _make_link(
        client, map_id, a, b, extra={"hostname": "rtr9", "port_identifier": "9"}
    )
    calls = 0

    async def fake_history(hostname, port_identifier, start, end, resolution):
        nonlocal calls
        calls += 1
        return {"timestamps": [1], "in_bps": [1.0], "out_bps": [2.0]}

    monkeypatch.setattr(rrd_mod, "fetch_history", fake_history)
    url = (
        "/api/datasources/traffic/history"
        f"?hostname=rtr9&port_identifier=9&map_id={map_id}"
    )
    for _ in range(3):
        resp = await client.get(url)
        assert resp.status_code == 200
        assert resp.json()["out_bps"] == [2.0]
    assert calls == 1


# ── 5. Typed map settings ───────────────────────────────────────────────


@pytest.mark.anyio
@pytest.mark.parametrize(
    "body",
    [
        b'{"settings": {"refresh_interval": 10}}',
        b'{"settings": {"refresh_interval": 7200}}',
        b'{"settings": {"refresh_interval": "300"}}',
        b'{"settings": {"refresh_interval": NaN}}',
        b'{"settings": {"refresh_interval": null}}',
        b'{"settings": {"refresh_interval": 60.5}}',
        b'{"settings": {"refresh_interval": true}}',
    ],
)
async def test_map_settings_rejects_bad_refresh_interval(client, body):
    map_id = await _make_map(client)
    resp = await client.put(
        f"/api/maps/{map_id}",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 422, resp.text


@pytest.mark.anyio
async def test_map_settings_round_trip_keeps_extra_keys(client):
    map_id = await _make_map(client)
    settings = {
        "kilo": 1024,
        "refresh_interval": 60,
        "default_link_width": 6,
        "scale_mode": None,
        "custom": {"nested": None, "x": 1},
    }
    resp = await client.put(f"/api/maps/{map_id}", json={"settings": settings})
    assert resp.status_code == 200, resp.text
    assert (await client.get(f"/api/maps/{map_id}")).json()["settings"] == settings

    # Settings without refresh_interval are still accepted as-is.
    resp = await client.put(
        f"/api/maps/{map_id}", json={"settings": {"scale_mode": "gradient"}}
    )
    assert resp.status_code == 200
    got = (await client.get(f"/api/maps/{map_id}")).json()["settings"]
    assert got == {"scale_mode": "gradient"}


@pytest.mark.anyio
async def test_stored_out_of_range_settings_still_readable(client):
    from sqlalchemy import update

    from app.models import Map
    from app.models.database import async_session

    map_id = await _make_map(client)
    async with async_session() as session:
        await session.execute(
            update(Map)
            .where(Map.id == map_id)
            .values(settings={"refresh_interval": 5, "kilo": 1000})
        )
        await session.commit()
    resp = await client.get(f"/api/maps/{map_id}")
    assert resp.status_code == 200
    assert resp.json()["settings"]["refresh_interval"] == 5
    token = (await client.post(f"/api/maps/{map_id}/share")).json()["public_token"]
    resp = await client.get(f"/api/public/maps/{token}")
    assert resp.status_code == 200
    assert resp.json()["settings"]["refresh_interval"] == 5


# ── 6. Bounded Observium ids ────────────────────────────────────────────


@pytest.mark.anyio
@pytest.mark.parametrize("bad", [0, -1, 2**31, 2**63])
async def test_observium_ids_are_bounded(client, bad):
    map_id = await _make_map(client)
    resp = await client.post(
        f"/api/maps/{map_id}/nodes",
        json={"name": "n", "node_type": "router", "observium_device_id": bad},
    )
    assert resp.status_code == 422
    a = await _make_node(client, map_id, "A")
    b = await _make_node(client, map_id, "B")
    for field in ("observium_port_id_a", "observium_port_id_b"):
        resp = await client.post(
            f"/api/maps/{map_id}/links",
            json={"name": "l", "source_id": a, "target_id": b, field: bad},
        )
        assert resp.status_code == 422
    link = await _make_link(client, map_id, a, b, observium_port_id_a=2**31 - 1)
    resp = await client.put(
        f"/api/maps/{map_id}/links/{link}", json={"observium_port_id_b": bad}
    )
    assert resp.status_code == 422
    resp = await client.put(
        f"/api/maps/{map_id}/nodes/{a}", json={"observium_device_id": bad}
    )
    assert resp.status_code == 422
    # Unbinding with null still works.
    resp = await client.put(
        f"/api/maps/{map_id}/links/{link}", json={"observium_port_id_a": None}
    )
    assert resp.status_code == 200


# ── 7. OAuth callback errors ────────────────────────────────────────────


@pytest.mark.anyio
async def test_oauth_callback_error_redirects_once(client, monkeypatch, caplog):
    import app.auth.oauth as oauth_mod
    from authlib.integrations.base_client.errors import MismatchingStateError
    from fastapi.responses import RedirectResponse

    async def authorize_redirect(request, redirect_uri):
        request.session["_state_provider_x"] = {"data": {}}
        return RedirectResponse("https://idp.example/authorize")

    async def authorize_access_token(request):
        raise MismatchingStateError()

    fake = SimpleNamespace(
        provider=SimpleNamespace(
            authorize_redirect=authorize_redirect,
            authorize_access_token=authorize_access_token,
        )
    )
    monkeypatch.setattr(oauth_mod, "oauth", fake)
    monkeypatch.setattr(oauth_mod.get_settings(), "oauth_client_id", "client")

    # Start a login: the session cookie now exists.
    resp = await client.get("/auth/login")
    assert resp.status_code in (302, 307)

    with caplog.at_level(logging.WARNING):
        resp = await client.get("/auth/callback?code=x&state=y")
    assert resp.status_code in (302, 303, 307)
    assert resp.headers["location"] == "/auth/login"
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert all(r.exc_info is None for r in caplog.records if r.name == "netmap.auth")

    # Second failure in a row: no redirect loop, an error page with a link.
    resp = await client.get("/auth/callback?code=x&state=y")
    assert resp.status_code == 400
    assert "/auth/login" in resp.text


@pytest.mark.anyio
async def test_oauth_callback_error_without_session_no_redirect(client, monkeypatch):
    import app.auth.oauth as oauth_mod
    from authlib.integrations.base_client.errors import OAuthError

    async def authorize_access_token(request):
        raise OAuthError(error="invalid_grant")

    monkeypatch.setattr(
        oauth_mod,
        "oauth",
        SimpleNamespace(
            provider=SimpleNamespace(authorize_access_token=authorize_access_token)
        ),
    )
    client.cookies.clear()
    resp = await client.get("/auth/callback?code=x&state=y")
    assert resp.status_code == 400
    assert "/auth/login" in resp.text


# ── 8. SQLite pragmas ───────────────────────────────────────────────────


@pytest.mark.anyio
async def test_sqlite_pragmas(tmp_path):
    from sqlalchemy import text

    from app.models.database import engine, make_engine

    file_engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'p.db'}")
    try:
        async with file_engine.connect() as conn:
            mode = (await conn.execute(text("PRAGMA journal_mode"))).scalar()
            busy = (await conn.execute(text("PRAGMA busy_timeout"))).scalar()
        assert str(mode).lower() == "wal"
        assert busy == 10000
    finally:
        await file_engine.dispose()

    # The app engine (in-memory in tests) gets the pragmas too.
    async with engine.connect() as conn:
        busy = (await conn.execute(text("PRAGMA busy_timeout"))).scalar()
    assert busy == 10000


# ── 9. Readiness ────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_health_ready_ok_with_observium_down(
    client, fresh_observium, monkeypatch
):
    import app.main as main_mod

    async def hanging_create_pool(**kwargs):
        await asyncio.sleep(10)

    import asyncmy

    monkeypatch.setattr(asyncmy, "create_pool", hanging_create_pool)
    monkeypatch.setattr(main_mod, "READY_OBSERVIUM_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(main_mod.shutil, "which", lambda name: "/usr/bin/rrdtool")

    started = time.monotonic()
    resp = await client.get("/health/ready")
    assert time.monotonic() - started < 2
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["sqlite"] == "ok"
    assert data["rrdtool"] is True
    assert data["observium"] == "unavailable"
    assert "localhost" not in resp.text

    # Liveness is unchanged.
    assert (await client.get("/health")).json() == {"status": "ok"}


@pytest.mark.anyio
async def test_health_ready_503_when_sqlite_fails(client, fresh_observium, monkeypatch):
    import app.main as main_mod

    async def ok_observium():
        return "ok"

    @asynccontextmanager
    async def broken_connect():
        raise RuntimeError("disk I/O error")
        yield  # pragma: no cover

    monkeypatch.setattr(main_mod, "_observium_ready", ok_observium)
    monkeypatch.setattr(main_mod, "engine", SimpleNamespace(connect=broken_connect))
    monkeypatch.setattr(main_mod.shutil, "which", lambda name: None)

    resp = await client.get("/health/ready")
    assert resp.status_code == 503
    data = resp.json()
    assert data["sqlite"] == "error"
    assert data["rrdtool"] is False
    assert data["observium"] == "ok"
    assert "disk I/O" not in resp.text


# ── 10. Audit log for failed writes ─────────────────────────────────────


@pytest.mark.anyio
async def test_audit_logs_failed_writes(monkeypatch, caplog):
    import app.api.maps as maps_mod
    from app.main import app
    from app.models.database import init_db

    await init_db()

    def boom(user):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(maps_mod, "is_editor", boom)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        with caplog.at_level(logging.INFO, logger="netmap"):
            resp = await c.post("/api/maps", json={"name": "x"})
    assert resp.status_code == 500
    audit = [r.getMessage() for r in caplog.records if "AUDIT" in r.getMessage()]
    assert audit == ["AUDIT anonymous POST /api/maps -> 500"]
