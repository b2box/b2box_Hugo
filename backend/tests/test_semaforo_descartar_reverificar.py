"""Semáforo: «Descartar» / «Volver a medir», «Reverificar» y el arreglo de los verdes acumulados que el juez volvió a
juzgar y dejaron de ser iguales (se quedaban afuera de la cola para siempre)."""

from __future__ import annotations

import asyncio
import os
from datetime import timedelta
from types import SimpleNamespace

os.environ.setdefault("VENDURE_API_URL", "https://example.invalid/admin-api")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

from app import auth, runtime  # noqa: E402
from app import main as main_mod  # noqa: E402
from app.clock import utcnow  # noqa: E402
from app.db.models import (  # noqa: E402
    AuditLog,
    MarketPriceSnapshot,
    MlWebClaim,
    MlWebResult,
    PriceMonitorRun,
    PriceReviewItem,
    SemaforoDescarte,
    Setting,
)
from app.db.session import engine, init_db  # noqa: E402
from app.pricing import apify_ml_search as ams  # noqa: E402
from app.pricing import (  # noqa: E402
    daily_budget,
    descartes,
    ml_lens,
    oficina_ml,
    price_gate,
    price_monitor,
    reverify,
)
from app.pricing import price_review as pr  # noqa: E402
from app.pricing import price_review_actions as actions  # noqa: E402
from tests.test_ml_lens import PHOTO as LENS_PHOTO  # noqa: E402
from tests.test_apify_ml_search import ACTOR, TOKEN, FakeApify, _item  # noqa: E402
from tests.test_oficina_semaforo import _clean_results, _wire  # noqa: E402,F401
from tests.test_price_monitor import FakeVendure, _product, _set, world  # noqa: E402,F401
from tests.test_price_monitor_routes import _seed, _use_settings  # noqa: E402
from tests.test_semaforo_web import PHOTO, _score, webw  # noqa: E402,F401
from tests.test_verdes_acumulados import _all_snaps, _green_then_old, _latest, _lost_green, _three_sellers  # noqa: E402


@pytest.fixture(autouse=True)
def _clean():
    init_db()
    with Session(engine) as s:
        for model in (SemaforoDescarte, MlWebClaim, PriceReviewItem):
            for row in s.exec(select(model)).all():
                s.delete(row)
        for row in s.exec(select(AuditLog).where(AuditLog.source.in_(("semaforo", "apify")))).all():  # type: ignore[union-attr]
            s.delete(row)
        s.commit()
    reverify.reset_for_tests()
    yield
    reverify.reset_for_tests()
    # Lo que dejan estos tests (filas y `settings`) no puede quedarle a los de otros módulos.
    with Session(engine) as s:
        for model in (SemaforoDescarte, MlWebClaim, MlWebResult, MarketPriceSnapshot, PriceMonitorRun, PriceReviewItem):
            for row in s.exec(select(model)).all():
                s.delete(row)
        for key in ("pm_mode", "pm_gate_catalog_greens", "apify_meli_search_min_days", "pm_keep_greens"):
            row = s.get(Setting, key)
            if row is not None:
                s.delete(row)
        s.commit()
    runtime.invalidate()


def _discard(pid: str) -> None:
    descartes.discard(pid, "pao@b2box", "dado de baja")


# ─── verdes acumulados re-juzgados (bug del 02-dic) ────────────────────────


async def _rejudged(webw) -> None:
    """Verde con dato viejo que el juez vuelve a mirar y ya no ve igual: queda sin dato con publicaciones."""
    await _green_then_old(webw)
    for ref in ("MLA901", "MLA902", "MLA903"):
        _score(webw, ref, 0.05)
    await price_monitor.run_price_monitor()
    last = _latest()
    assert last.color == "sin_dato" and last.ml_status == "no_data" and last.web_state == "ok"


async def test_a_rejudged_green_is_no_longer_kept_and_goes_back_to_the_queue(webw):
    await _rejudged(webw)
    with Session(engine) as s:
        assert oficina_ml.kept_greens(s) == set()
    assert [i["product_id"] for i in oficina_ml.build_queue(10)] == ["3"]
    # Su resultado viejo vuelve a vencer por TTL: no se le sigue juzgando lo mismo cada noche.
    assert "3" not in oficina_ml.load_fresh()


async def test_a_rejudged_green_is_not_rescued_again(webw):
    await _rejudged(webw)
    with Session(engine) as s:
        for row in s.exec(select(MlWebResult)).all():
            s.delete(row)
        s.commit()
    assert oficina_ml.restore_greens() == 0


async def test_a_new_identical_after_the_rejudge_makes_it_kept_again(webw):
    await _rejudged(webw)
    for ref in ("MLA901", "MLA902", "MLA903"):
        _score(webw, ref, 0.95)
    _three_sellers(webw)                                   # una búsqueda nueva que vuelve a traer los iguales
    await price_monitor.run_price_monitor()
    assert _latest().color == "verde"
    with Session(engine) as s:
        assert oficina_ml.kept_greens(s) == {"3"}
    assert oficina_ml.build_queue(10) == []


async def test_a_lost_green_without_a_rejudge_is_still_rescued(webw):
    await _lost_green(webw)                                # sin dato porque se purgó el resultado: no es un re-juicio
    assert oficina_ml.restore_greens() == 1


# ─── Descartar ─────────────────────────────────────────────────────────────


@pytest.fixture
def client(monkeypatch) -> TestClient:
    with Session(engine) as s:
        for model in (MarketPriceSnapshot, PriceMonitorRun):
            for row in s.exec(select(model)).all():
                s.delete(row)
        s.commit()
    _use_settings(monkeypatch)
    c = TestClient(main_mod.app)
    c.cookies.set(auth.COOKIE_NAME, auth.issue_session_token("admin"))
    return c


def test_discard_hides_the_product_from_the_table_and_every_count(client):
    _seed()                                   # 30 productos: 10 verdes, 5 amarillos, 3 rojos, 12 sin dato
    before = client.get("/api/price-monitor/snapshots").json()
    assert before["total"] == 30 and before["descartados"] == 0

    r = client.post("/api/price-monitor/products/1/discard", json={"reason": "  dado de baja\n en Vendure "})
    assert r.status_code == 200 and r.json()["already"] is False
    assert r.json()["discarded"]["reason"] == "dado de baja en Vendure" and r.json()["discarded"]["by"] == "admin"
    assert client.post("/api/price-monitor/products/1/discard").json()["already"] is True     # doble clic
    client.post("/api/price-monitor/products/20/discard")                                      # un sin dato

    after = client.get("/api/price-monitor/snapshots").json()
    assert after["total"] == 28 and after["descartados"] == 2
    assert after["colors"]["verde"] == 9 and after["colors"]["sin_dato"] == 11
    assert all(i["product"]["id"] not in ("1", "20") for i in after["items"])
    assert client.get("/api/price-monitor/snapshots", params={"color": "verificado"}).json()["total"] == 17
    assert client.get("/api/price-monitor/snapshots", params={"q": "Producto 1"}).json()["total"] == 10

    only = client.get("/api/price-monitor/snapshots", params={"discarded": "true"}).json()
    assert only["total"] == 2 and {i["product"]["id"] for i in only["items"]} == {"1", "20"}
    assert next(i for i in only["items"] if i["product"]["id"] == "1")["discarded"]["reason"] == "dado de baja en Vendure"

    assert client.delete("/api/price-monitor/products/1/discard").status_code == 200
    assert client.delete("/api/price-monitor/products/1/discard").status_code == 404
    back = client.get("/api/price-monitor/snapshots").json()
    assert back["total"] == 29 and back["descartados"] == 1
    with Session(engine) as s:
        actions_ = [a.action for a in s.exec(select(AuditLog).where(AuditLog.product_id == "1")
                                             .order_by(AuditLog.id)).all()]
    assert actions_ == ["semaforo_descartado", "semaforo_descarte_deshecho"]


def test_discard_validates_and_rejects_cross_site(client):
    _seed()
    assert client.post("/api/price-monitor/products/999/discard").status_code == 404
    assert client.post("/api/price-monitor/products/1/discard", json={"reason": "x" * 250}).status_code == 400
    r = client.post("/api/price-monitor/products/1/discard", headers={"sec-fetch-site": "cross-site"})
    assert r.status_code == 403
    assert not descartes.is_discarded("1")


async def test_a_discarded_product_is_not_measured_until_it_is_undone(world):
    _discard("1")
    await price_monitor.run_price_monitor()
    first = max(s.run_id for s in _all_snaps())
    assert "1" not in {s.product_id for s in _all_snaps() if s.run_id == first}
    descartes.undo("1", "pao@b2box")
    await price_monitor.run_price_monitor()
    last = max(s.run_id for s in _all_snaps())
    assert "1" in {s.product_id for s in _all_snaps() if s.run_id == last}


def _no_data_snaps(*pids: str) -> None:
    with Session(engine) as s:
        for pid in pids:
            s.add(MarketPriceSnapshot(run_id=1, product_id=pid, ml_status="no_data", match_state="diferente",
                                      product_name=f"Termo acero {pid}", product_enabled=False,
                                      product_image_url=LENS_PHOTO.format(pid)))
        s.commit()


def test_a_discarded_product_is_not_queued_nor_lensed(_clean_results):
    with Session(engine) as s:
        for row in s.exec(select(MarketPriceSnapshot)).all():
            s.delete(row)
        s.commit()
    _no_data_snaps("71", "72")
    _discard("71")
    assert [i["product_id"] for i in oficina_ml.build_queue(10)] == ["72"]
    with Session(engine) as s:          # ya buscado por texto: candidato a Lens
        for pid in ("71", "72"):
            s.add(MlWebResult(product_id=pid, query="termo", fetched_at=utcnow().replace(microsecond=0),
                              status="empty", candidates="[]", n_candidates=0))
        s.commit()
    assert [pid for pid, *_ in ml_lens.eligible(10)] == ["72"]
    descartes.undo("71", None)
    assert "71" in [i["product_id"] for i in oficina_ml.build_queue(10, now=utcnow() + timedelta(days=30))]


async def test_a_discarded_green_is_not_rescued_nor_kept(webw):
    await _lost_green(webw)
    _discard("3")
    with Session(engine) as s:
        assert oficina_ml.kept_greens(s) == set()
    assert oficina_ml.restore_greens() == 0
    descartes.undo("3", None)
    assert oficina_ml.restore_greens() == 1


async def test_the_gate_skips_a_discarded_product(monkeypatch):
    _discard("9")
    row = SimpleNamespace(vendure_product_id="9", gate_status=None)
    assert await price_gate._one(row, 1, pr.ReviewParams(), [], utcnow(), None) == "descartado"

    seen: list[str] = []

    async def _catalog_green(snap, *a, **kw):
        seen.append(snap.product_id)
        return "activado"

    monkeypatch.setattr(price_gate, "_catalog_green", _catalog_green)
    monkeypatch.setattr(price_gate, "_published_reds", lambda run_id: [])
    monkeypatch.setattr(price_gate, "_candidates", lambda now: [])
    with Session(engine) as s:
        for row_ in s.exec(select(MarketPriceSnapshot)).all():
            s.delete(row_)
        for pid in ("9", "10"):
            s.add(MarketPriceSnapshot(run_id=77, product_id=pid, color="verde", ml_status="ok", product_enabled=False))
        s.commit()
    runtime.set_value("pm_gate_catalog_greens", 1)
    await price_gate._process_run(77, now=utcnow(), client=None, immediate_reds=False)
    assert seen == ["10"]


@pytest.mark.parametrize("action", [actions.ACTIVAR_AUTO, actions.REACTIVAR_AUTO])
async def test_no_automatic_activation_of_a_discarded_product(action):
    state = pr.POR_ACTIVAR if action == actions.ACTIVAR_AUTO else pr.CORRIGIENDO
    with Session(engine) as s:
        item = PriceReviewItem(product_id="9", state=state, open_key="9")
        s.add(item)
        s.commit()
        s.refresh(item)
    _discard("9")
    runtime.set_value("pm_mode", 2)
    with pytest.raises(actions.ActionError) as exc:
        await actions.act(int(item.id), action, pr.ACTOR_AUTO, expected_state=state,
                          client=SimpleNamespace())               # cualquier llamada a Vendure revienta
    assert exc.value.code == "descartado"
    with Session(engine) as s:
        assert s.get(PriceReviewItem, item.id).state == state


# ─── Reverificar ───────────────────────────────────────────────────────────


@pytest.fixture
def apify(monkeypatch):
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "apify_token", TOKEN, raising=False)
    monkeypatch.setattr(settings, "apify_meli_search_actor", ACTOR, raising=False)
    monkeypatch.setattr(settings, "apify_meli_search_build", "", raising=False)
    monkeypatch.setattr(settings, "apify_meli_search_timeout_s", 30, raising=False)
    monkeypatch.setattr(ams, "_POLL_INTERVAL_S", 0.0)
    with Session(engine) as s:
        row = s.get(Setting, ams.COUNTER_KEY)
        if row is not None:
            s.delete(row)
        s.commit()
    runtime.invalidate()
    runtime.set_value("apify_meli_search_enabled", 1)
    runtime.set_value("apify_meli_search_daily_max", 5)
    yield settings
    with Session(engine) as s:
        for key in (ams.COUNTER_KEY, "apify_meli_search_enabled", "apify_meli_search_daily_max"):
            row = s.get(Setting, key)
            if row is not None:
                s.delete(row)
        s.commit()
    runtime.invalidate()


def _one_snapshot(pid: str = "50") -> None:
    with Session(engine) as s:
        for row in s.exec(select(MarketPriceSnapshot)).all():
            s.delete(row)
        s.commit()
        s.add(MarketPriceSnapshot(run_id=1, product_id=pid, ml_status="no_data", product_name="Termo acero inoxidable"))
        s.commit()


def _fake_measure(monkeypatch) -> list[str]:
    measured: list[str] = []

    async def _measure(pid):
        measured.append(pid)
        return {"id": 1, "color": "verde", "ml_status": "ok", "match_state": "igual"}

    monkeypatch.setattr(reverify, "_measure", _measure)
    return measured


async def test_reverify_pays_one_search_stores_it_and_measures_only_that_product(apify, monkeypatch):
    _one_snapshot()
    fake = FakeApify().install(monkeypatch)
    measured = _fake_measure(monkeypatch)
    # Un verde acumulado y con búsqueda reciente: la noche no lo buscaría (min_days, kept green); reverificar sí.
    runtime.set_value("apify_meli_search_min_days", 15)
    assert reverify.blocker("50") is None
    await reverify.start("50", "admin")
    state = reverify.states()["50"]
    assert state["status"] == "ok", state
    assert state["color"] == "verde" and state["results"] == 8
    assert fake.starts == 1 and fake.queries[1] == ["Termo acero inoxidable"]
    assert daily_budget.used_today(ams.COUNTER_KEY) == 1
    assert measured == ["50"]
    with Session(engine) as s:
        [row] = s.exec(select(MlWebResult).where(MlWebResult.product_id == "50")).all()
        assert row.origin == "apify" and row.status == "ok"
        assert s.exec(select(AuditLog).where(AuditLog.action == "apify_ml_search_run")).first() is not None
        assert s.exec(select(MlWebClaim)).all() == []           # la reserva de la cola se suelta
    # Enfriamiento: otro clic en los próximos 10 min no paga otra búsqueda.
    assert reverify.blocker("50")[0] == 429


async def test_reverify_double_click_and_inflight(apify, monkeypatch):
    _one_snapshot()
    FakeApify().install(monkeypatch)
    gate = asyncio.Event()

    async def _slow(pid, actor):
        await gate.wait()
        return {"color": "verde"}

    monkeypatch.setattr(reverify, "_reverify", _slow)
    task = reverify.start("50", "admin")
    assert reverify.blocker_now("50") == (409, "Ya se está verificando.")
    assert reverify.states()["50"]["status"] == "running"
    gate.set()
    await task
    assert reverify.states()["50"]["status"] == "ok"


@pytest.mark.parametrize("permission", ["FULL_PERMISSIONS", None])
async def test_reverify_does_not_run_an_actor_without_limited_permissions(apify, monkeypatch, permission):
    _one_snapshot()
    fake = FakeApify(permission=permission).install(monkeypatch)
    measured = _fake_measure(monkeypatch)
    await reverify.start("50", "admin")
    state = reverify.states()["50"]
    assert state["status"] == "error" and "permisos" in state["reason"]
    assert fake.starts == 0 and daily_budget.used_today(ams.COUNTER_KEY) == 0 and measured == []


async def test_reverify_failed_search_does_not_touch_the_snapshot(apify, monkeypatch):
    _one_snapshot()
    FakeApify(behavior="fail").install(monkeypatch)
    measured = _fake_measure(monkeypatch)
    await reverify.start("50", "admin")
    state = reverify.states()["50"]
    assert state["status"] == "error" and "falló" in state["reason"]
    assert measured == [] and daily_budget.used_today(ams.COUNTER_KEY) == 1


def test_reverify_blockers(apify, monkeypatch):
    _one_snapshot()
    assert reverify.blocker("404")[0] == 404
    _discard("50")
    assert reverify.blocker("50") == (409, "Está descartado: primero «Volver a medir».")
    descartes.undo("50", None)
    daily_budget.reserve_up_to(ams.COUNTER_KEY, 5, 5)
    code, text = reverify.blocker("50")
    assert code == 429 and "Sin cupo de Apify hoy (5 de 5" in text
    runtime.set_value("apify_meli_search_enabled", 0)
    assert reverify.blocker("50")[0] == 409


async def test_reverify_without_quota_left_at_reserve_time_says_so(apify, monkeypatch):
    _one_snapshot()
    fake = FakeApify().install(monkeypatch)
    _fake_measure(monkeypatch)
    assert reverify.blocker("50") is None
    daily_budget.reserve_up_to(ams.COUNTER_KEY, 5, 5)        # otra corrida gastó el cupo entre el clic y la reserva
    await reverify.start("50", "admin")
    state = reverify.states()["50"]
    assert state["status"] == "error" and "Sin cupo" in state["reason"] and fake.starts == 0


def test_reverify_route_is_admin_only_and_blocks_the_second_click(client, apify, monkeypatch):
    _one_snapshot()
    monkeypatch.setattr(reverify, "_reverify", lambda pid, actor: asyncio.sleep(0, result={"color": "verde"}))
    other = TestClient(main_mod.app)
    other.cookies.set(auth.COOKIE_NAME, auth.issue_session_token("pao"))
    assert other.post("/api/price-monitor/products/50/reverify").status_code == 403
    assert client.post("/api/price-monitor/products/50/reverify").status_code == 202
    second = client.post("/api/price-monitor/products/50/reverify")
    assert second.status_code in (409, 429)
    assert "50" in client.get("/api/price-monitor/reverify").json()["items"]


async def test_reverify_end_to_end_recolors_only_that_product(webw, apify, monkeypatch):
    """La búsqueda nueva trae los iguales: el snapshot de ESE producto pasa a verde en su corrida; el otro, intacto."""
    from app.dedup import catalog_index

    FakeVendure.products = [_product("3", "Producto raro"), _product("1", "Organizador cocina")]
    await price_monitor.run_price_monitor()
    before = {s.product_id: s for s in _all_snaps()}
    assert before["3"].color == "sin_dato" and before["1"].color == "verde"

    def _items(query, n):
        return [_item(query, k, n, itemId=ref, title="Producto Raro", sellerName=seller, price=250.0 + k,
                      thumbnail=PHOTO.format(f"{ref[3:]}-MLA1_012025"),
                      listingUrl=f"https://articulo.mercadolibre.com.ar/MLA-{ref[3:]}-x",
                      url=f"https://articulo.mercadolibre.com.ar/MLA-{ref[3:]}-x")
                for k, (ref, seller) in enumerate((("MLA901", "Uno"), ("MLA902", "Dos"), ("MLA903", "Tres")))]

    FakeApify(items_for=_items).install(monkeypatch)
    for ref in ("MLA901", "MLA902", "MLA903"):
        _score(webw, ref, 0.95)

    class _Vendure:
        def __init__(self, *a, **kw):
            pass

        async def get_product_priced(self, pid):
            return next(p for p in FakeVendure.products if p.id == pid)

    async def _ready():
        return None

    monkeypatch.setattr("app.vendure.client.VendureClient", _Vendure)
    monkeypatch.setattr(catalog_index, "ensure_index", _ready)

    await reverify.start("3", "admin")
    state = reverify.states()["3"]
    assert state["status"] == "ok", state
    after = {s.product_id: s for s in _all_snaps()}
    assert len(after) == len(before)                               # en el lugar: ninguna fila nueva
    three = after["3"]
    assert three.id == before["3"].id and three.run_id == before["3"].run_id
    assert three.color == "verde" and three.ml_status == "ok" and three.match_origin == "oficina"
    assert three.ml_listing_count == 3 and state["color"] == "verde"
    assert after["1"].captured_at == before["1"].captured_at and after["1"].color == "verde"
    with Session(engine) as s:
        run = s.get(PriceMonitorRun, three.run_id)
    assert run.n_verde == 2
