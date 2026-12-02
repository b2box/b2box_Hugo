"""QA del PR #73 (Descartar / Reverificar): bordes que no cubre test_semaforo_descartar_reverificar.py."""

from __future__ import annotations

import asyncio
import os

os.environ.setdefault("VENDURE_API_URL", "https://example.invalid/admin-api")

import httpx  # noqa: E402
import pytest  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

from app import auth, runtime  # noqa: E402
from app import main as main_mod  # noqa: E402
from app.clock import utcnow  # noqa: E402
from app.db.models import MarketPriceSnapshot, MlWebResult, PriceMonitorRun, PriceReviewItem  # noqa: E402
from app.db.session import engine  # noqa: E402
from app.pricing import apify_ml_search as ams  # noqa: E402
from app.pricing import daily_budget, descartes, oficina_ml, price_gate, price_monitor, reverify  # noqa: E402
from app.pricing import price_review as pr  # noqa: E402
from tests.test_apify_ml_search import FakeApify  # noqa: E402
from tests.test_price_monitor_routes import _seed  # noqa: E402
from tests.test_semaforo_descartar_reverificar import (  # noqa: E402,F401,F811
    _clean,
    _discard,
    _fake_measure,
    _one_snapshot,
    apify,  # noqa: F811
    client,  # noqa: F811
)


# ─── Descartar ─────────────────────────────────────────────────────────────


def test_undiscard_restores_every_count_exactly(client):
    _seed()
    keys = ("total", "colors", "estimated_colors", "states", "para_confirmar", "descartados")
    before = {k: client.get("/api/price-monitor/snapshots").json()[k] for k in keys}
    for pid in ("1", "11", "16", "20"):          # verde, amarillo, rojo, sin dato
        assert client.post(f"/api/price-monitor/products/{pid}/discard").status_code == 200
    mid = client.get("/api/price-monitor/snapshots").json()
    assert mid["total"] == 26 and mid["descartados"] == 4
    only = client.get("/api/price-monitor/snapshots", params={"discarded": "true"}).json()
    # Con el filtro, los chips de color cuentan solo a los descartados.
    assert only["total"] == 4
    assert only["colors"]["verde"] == 1 and only["colors"]["amarillo"] == 1 and only["colors"]["rojo"] == 1
    assert only["colors"]["sin_dato"] == 1
    assert only["descartados"] == 4
    assert all(i["discarded"] is not None for i in only["items"])
    for pid in ("1", "11", "16", "20"):
        assert client.delete(f"/api/price-monitor/products/{pid}/discard").status_code == 200
    after = {k: client.get("/api/price-monitor/snapshots").json()[k] for k in keys}
    assert after == before
    assert client.get("/api/price-monitor/snapshots", params={"discarded": "true"}).json()["total"] == 0


def test_empty_response_has_the_descartados_key(client):
    r = client.get("/api/price-monitor/snapshots").json()
    assert r["run_id"] is None and r["descartados"] == 0


def test_discard_needs_a_session(client):
    _seed()
    from fastapi.testclient import TestClient
    anon = TestClient(main_mod.app)
    assert anon.post("/api/price-monitor/products/1/discard").status_code == 401
    assert anon.delete("/api/price-monitor/products/1/discard").status_code == 401
    assert anon.post("/api/price-monitor/products/1/reverify").status_code == 401
    assert not descartes.is_discarded("1")


async def test_discard_with_an_open_bandeja_item_leaves_it_untouched_and_the_gate_skips_it():
    with Session(engine) as s:
        s.add(MarketPriceSnapshot(run_id=5, product_id="9", color="verde", ml_status="ok", product_enabled=False))
        item = PriceReviewItem(product_id="9", state=pr.POR_ACTIVAR, open_key="9")
        s.add(item)
        s.commit()
        s.refresh(item)
    _discard("9")
    from types import SimpleNamespace
    row = SimpleNamespace(vendure_product_id="9", gate_status=None, id=1)
    assert await price_gate._one(row, 5, pr.ReviewParams(), [], utcnow(), None) == "descartado"
    with Session(engine) as s:
        got = s.get(PriceReviewItem, item.id)
        assert got.state == pr.POR_ACTIVAR            # la ficha sigue abierta: decide una persona


@pytest.mark.xfail(strict=True, reason="QA PR #73: price_recalc._reactivate reserva el cupo antes de que act frene por "
                   "descartado, y la ficha queda en «corrigiendo»: cada aviso vuelve a gastar un cupo")
async def test_recalc_reactivation_of_a_discarded_product_does_not_spend_the_daily_slot():
    """`act` frena la reactivación de un descartado; el cupo del día no debería gastarse en eso."""
    from types import SimpleNamespace

    from app.pricing import price_recalc

    with Session(engine) as s:
        item = PriceReviewItem(product_id="9", state=pr.CORRIGIENDO, open_key="9")
        s.add(item)
        s.commit()
        s.refresh(item)
    _discard("9")
    runtime.set_value("pm_mode", 2)
    day = daily_budget.today_art()
    used0 = daily_budget.used_today(price_recalc.REACTIVATIONS_KEY, None, day)
    ctx = SimpleNamespace(max_reactivations=5, day=day)
    for _ in range(3):                      # cada aviso de Vendure lo reintenta: la ficha sigue en «corrigiendo»
        await price_recalc._reactivate(ctx, price_recalc._Attempt(int(item.id), pr.CORRIGIENDO))
    with Session(engine) as s:
        assert s.get(PriceReviewItem, item.id).state == pr.CORRIGIENDO
    assert daily_budget.used_today(price_recalc.REACTIVATIONS_KEY, None, day) == used0


# ─── Reverificar ───────────────────────────────────────────────────────────


def _admin_async_client():
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=main_mod.app), base_url="http://testserver")
    c.cookies.set(auth.COOKIE_NAME, auth.issue_session_token("admin"))
    return c


async def test_concurrent_reverify_clicks_pay_one_search(client, apify, monkeypatch):
    _one_snapshot()
    fake = FakeApify().install(monkeypatch)
    _fake_measure(monkeypatch)
    async with _admin_async_client() as c:
        rs = await asyncio.gather(*[c.post("/api/price-monitor/products/50/reverify") for _ in range(5)])
        codes = sorted(r.status_code for r in rs)
        assert codes.count(202) == 1 and all(x in (409, 429) for x in codes if x != 202), codes
        for _ in range(200):
            if (await c.get("/api/price-monitor/reverify")).json()["items"]["50"]["status"] != "running":
                break
            await asyncio.sleep(0.01)
    assert fake.starts == 1 and daily_budget.used_today(ams.COUNTER_KEY) == 1


def test_reverify_route_statuses(client, apify, monkeypatch):
    _one_snapshot()
    monkeypatch.setattr(reverify, "_reverify", lambda pid, actor: asyncio.sleep(0, result={"color": "verde"}))
    assert client.post("/api/price-monitor/products/999/reverify").status_code == 404     # nunca medido
    _discard("50")
    r = client.post("/api/price-monitor/products/50/reverify")
    assert r.status_code == 409 and "descartado" in r.json()["detail"].lower()
    descartes.undo("50", None)
    runtime.set_value("apify_meli_search_enabled", 0)
    assert client.post("/api/price-monitor/products/50/reverify").status_code == 409
    runtime.set_value("apify_meli_search_enabled", 1)
    with Session(engine) as s:
        s.add(PriceMonitorRun(status="running"))
        s.commit()
    r = client.post("/api/price-monitor/products/50/reverify")
    assert r.status_code == 409 and "corrida" in r.json()["detail"]
    assert reverify.states() == {}                  # nada arrancó


async def test_reverify_while_the_monitor_lock_is_held(apify):
    _one_snapshot()
    async with price_monitor.price_monitor_lock:
        assert reverify.blocker("50")[0] == 409


def test_reverify_a_disabled_product_is_allowed(apify):
    _one_snapshot()
    with Session(engine) as s:
        row = s.exec(select(MarketPriceSnapshot)).one()
        row.product_enabled = False
        s.add(row)
        s.commit()
    assert reverify.blocker("50") is None


async def test_failed_search_keeps_the_previous_fresh_result(apify, monkeypatch):
    _one_snapshot()
    with Session(engine) as s:
        s.add(MlWebResult(product_id="50", query="termo", fetched_at=utcnow().replace(microsecond=0),
                          status="ok", candidates="[]", n_candidates=0, origin="apify"))
        s.commit()
    before = set(oficina_ml.load_fresh())
    FakeApify(behavior="fail").install(monkeypatch)
    measured = _fake_measure(monkeypatch)
    with Session(engine) as s:
        snap_before = s.exec(select(MarketPriceSnapshot)).one().model_dump()
    await reverify.start("50", "admin")
    assert reverify.states()["50"]["status"] == "error" and measured == []
    with Session(engine) as s:
        assert s.exec(select(MarketPriceSnapshot)).one().model_dump() == snap_before
    assert set(oficina_ml.load_fresh()) == before


@pytest.mark.xfail(strict=True, reason="QA PR #73: reverify._measure no vuelve a mirar si arrancó la corrida: pisa el "
                   "snapshot de la corrida en curso y recuenta una corrida sin terminar")
async def test_a_run_that_starts_during_the_search_is_not_overwritten(apify, monkeypatch):
    """Si la corrida de la noche arranca mientras Apify busca, Reverificar no debería pisar su snapshot en curso."""
    _one_snapshot()
    fake = FakeApify().install(monkeypatch)
    real = ams.search_one

    async def _search_then_run_starts(*a, **kw):
        out = await real(*a, **kw)
        with Session(engine) as s:
            run = PriceMonitorRun(id=1000, status="running")
            s.add(run)
            s.commit()
            s.refresh(run)
            s.add(MarketPriceSnapshot(run_id=run.id, product_id="50", ml_status="no_data", product_name="Termo"))
            s.commit()
        return out

    monkeypatch.setattr(ams, "search_one", _search_then_run_starts)
    with Session(engine) as s:
        original = s.exec(select(MarketPriceSnapshot.id)).one()
    targets: list[int] = []

    async def _measure(pid):
        with Session(engine) as s:
            targets.append(reverify.latest_snapshot(s, pid).id)
        return {"id": 0, "color": "verde", "ml_status": "ok"}

    monkeypatch.setattr(reverify, "_measure", _measure)
    await reverify.start("50", "admin")
    assert fake.starts == 1
    st = reverify.states()["50"]
    assert st["status"] == "error" or targets == [original], (st, targets, original)
