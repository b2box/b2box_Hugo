"""QA de «Solo Mascotas y Hogar» (pricing/secciones.py): rojos y snapshots frescos fuera de las secciones, Lens de punta a
punta, Vendure caído, el interruptor en 0 sin llamadas a Vendure, permiso de admin, el caché (slugs, TTL, concurrencia),
la cobertura, conjunto vacío y los bordes del paginado."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app import auth, runtime, security
from app import main as main_mod
from app.clock import utcnow
from app.config import Settings
from app.db.models import AuditLog, MarketPriceSnapshot, MlWebResult, PriceMonitorRun
from app.db.session import engine
from app.pricing import apify_ml_search as ams
from app.pricing import oficina_ml, price_monitor, secciones
from app.vendure.client import VendureClient
from tests.test_apify_ml_search import FakeApify, _snaps, env  # noqa: F401
from tests.test_ml_lens import PHOTO, World, _eligible, lens  # noqa: F401
from tests.test_oficina_api import H, _snap, api  # noqa: F401
from tests.test_price_monitor import world  # noqa: F401
from tests.test_price_monitor import _snaps as _pm_snaps
from tests.test_secciones import _collections, sections_clean  # noqa: F401


# ─── 1. Fuera de las secciones: ni rojo reciente ni snapshot fresco entran a la cola paga ──────


def _red(pid: str = "200") -> int:
    with Session(engine) as s:
        run = PriceMonitorRun(status="ok", finished_at=utcnow())
        s.add(run)
        s.commit()
        s.add(MarketPriceSnapshot(run_id=run.id, product_id=pid, ml_status="ok", product_name="Termo acero",
                                  product_enabled=True, match_origin="oficina", color="rojo"))
        s.add(MlWebResult(product_id=pid, query="termo de la vez pasada", candidates="[]", n_candidates=0,
                          status="ok", fetched_at=(utcnow() - timedelta(hours=50)).replace(microsecond=0)))
        s.commit()
        return int(run.id)


def test_c1_un_rojo_reciente_fuera_de_las_secciones_no_entra_a_la_cola(env):  # noqa: F811
    runtime.set_value("apify_meli_search_min_days", 0)
    pids = _snaps(2)
    run_id = _red("200")
    try:
        assert "200" in [i["product_id"] for i in oficina_ml.build_queue(10, allowed=None)]          # sin filtro, el rojo va primero
        got = [i["product_id"] for i in oficina_ml.build_queue(10, allowed=set(pids))]
        assert "200" not in got and set(got) == set(pids)
    finally:
        with Session(engine) as s:
            s.delete(s.get(PriceMonitorRun, run_id))
            s.commit()


async def test_c1_apify_de_punta_a_punta_no_busca_el_rojo_de_afuera(env, monkeypatch):  # noqa: F811
    runtime.set_value("apify_meli_search_min_days", 0)
    pids = _snaps(2)
    run_id = _red("200")
    _collections(monkeypatch, {pids[0]})
    fake = FakeApify().install(monkeypatch)
    try:
        report = await ams.run_search()
    finally:
        with Session(engine) as s:
            s.delete(s.get(PriceMonitorRun, run_id))
            s.commit()
    assert report.status == "ok", report.reason
    assert fake.starts == 1 and all("termo" not in q for qs in fake.queries.values() for q in qs)


async def test_c1_lens_de_punta_a_punta_solo_manda_fotos_de_las_secciones(lens, monkeypatch):  # noqa: F811
    runtime.set_value("apify_meli_search_min_days", 0)
    pids = _eligible(3)
    _collections(monkeypatch, {pids[1]})
    world = World().install(monkeypatch)
    await ams.run_search()
    [(_, body)] = world.lens_starts
    assert body["imageUrls"] == [PHOTO.format(pids[1])]


# ─── 2. Con ficha viva fuera de las secciones: se mide, pero no entra a la cola de Apify ───────


def test_c2_la_ficha_viva_fuera_de_las_secciones_no_entra_a_la_cola_paga(env):  # noqa: F811
    """Comportamiento actual (a decidir): el semáforo lo mide (test_secciones), pero build_queue lo saca."""
    pids = _snaps(2)
    assert [i["product_id"] for i in oficina_ml.build_queue(10, allowed={pids[0]})] == [pids[0]]


# ─── 3. Vendure caído: cero gasto ───────────────────────────────────


async def test_c3_vendure_caido_no_gasta_lens(lens, monkeypatch):  # noqa: F811
    _eligible(3)
    _collections(monkeypatch, RuntimeError("caído"))
    world = World().install(monkeypatch)
    report = await ams.run_search()
    assert report.status == "stopped" and world.lens_starts == [] and world.starts == 0


# ─── 4. Interruptor en 0: igual que antes, sin preguntarle a Vendure ────────────────────────────


async def test_c4_en_0_apify_busca_todo_y_no_llama_a_vendure(env, monkeypatch):  # noqa: F811
    pids = _snaps(3)
    calls = _collections(monkeypatch, {pids[0]})
    runtime.set_value("pm_only_sections", 0)
    fake = FakeApify().install(monkeypatch)
    report = await ams.run_search()
    assert report.status == "ok" and fake.starts == 3 and calls == []


def test_c4_en_0_la_mac_recibe_todo_y_no_llama_a_vendure(api, monkeypatch):  # noqa: F811
    _snap("1")
    _snap("2", name="Lampara LED escritorio")
    calls = _collections(monkeypatch, {"2"})
    runtime.set_value("pm_only_sections", 0)
    resp = api.get("/api/oficina/ml-queue?claim=0", headers=H)
    assert sorted(i["product_id"] for i in resp.json()["items"]) == ["1", "2"] and calls == []


# ─── 5. El interruptor es de admin y queda en el audit log ──────────────────────────────────────


def _client(monkeypatch, user: str) -> TestClient:
    s = Settings(vendure_api_url="https://example.invalid/admin-api", dashboard_password="",
                 supabase_url="", supabase_anon_key="", dashboard_admins="Nico@b2box.pro",
                 dashboard_secret="k" * 40)
    for mod in (auth, security, main_mod):
        monkeypatch.setattr(mod, "get_settings", lambda s=s: s)
    monkeypatch.setattr(auth, "session_username", lambda token: user)
    return TestClient(main_mod.app)


def _audit() -> list[AuditLog]:
    with Session(engine) as s:
        return list(s.exec(select(AuditLog).where(AuditLog.action == "setting_changed",
                                                  AuditLog.detail.contains("pm_only_sections"))).all())  # type: ignore[attr-defined]


def test_c5_un_no_admin_no_puede_apagar_el_filtro(monkeypatch):
    runtime.set_value("pm_only_sections", 1)
    before = len(_audit())
    c = _client(monkeypatch, "otro@b2box.pro")
    assert c.put("/api/settings/pm_only_sections", json={"value": 0}).status_code == 403
    assert c.delete("/api/settings/pm_only_sections").status_code == 403
    assert int(runtime.get("pm_only_sections")) == 1 and len(_audit()) == before


def test_c5_el_admin_lo_cambia_y_queda_auditado(monkeypatch):
    runtime.set_value("pm_only_sections", 1)
    before = len(_audit())
    c = _client(monkeypatch, "nico@b2box.pro")
    assert c.put("/api/settings/pm_only_sections", json={"value": 0}).status_code == 200
    rows = _audit()
    assert len(rows) == before + 1 and rows[-1].detail == "nico@b2box.pro cambió pm_only_sections: 1 → 0"
    assert c.put("/api/settings/pm_only_sections", json={"value": 2}).status_code == 400       # fuera de 0..1


# ─── 6. Caché ───────────────────────────────────────────────────────


async def test_c6_cambiar_los_slugs_invalida_el_cache(monkeypatch):
    calls = _collections(monkeypatch, {"1"})
    slugs = SimpleNamespace(pm_only_collections="mascotas,hogar")
    monkeypatch.setattr(secciones, "get_settings", lambda: slugs)
    await secciones.allowed_product_ids()
    slugs.pm_only_collections = "mascotas"
    await secciones.allowed_product_ids()
    assert calls == [["mascotas", "hogar"], ["mascotas"]]


async def test_c6_vence_a_los_30_minutos(monkeypatch):
    calls = _collections(monkeypatch, {"1"})
    clock = [1000.0]
    monkeypatch.setattr(secciones.time, "monotonic", lambda: clock[0])
    await secciones.allowed_product_ids()
    clock[0] += secciones.CACHE_TTL_S - 1
    await secciones.allowed_product_ids()
    clock[0] += 2
    await secciones.allowed_product_ids()
    assert len(calls) == 2


async def test_c6_quien_modifica_lo_devuelto_no_ensucia_el_cache(monkeypatch):
    _collections(monkeypatch, {"1"})
    (await secciones.allowed_product_ids()).add("intruso")
    assert await secciones.allowed_product_ids() == {"1"}


async def test_c6_dos_llamadas_a_la_vez_hacen_una_sola_lectura(monkeypatch):
    calls = _collections(monkeypatch, {"1", "2"})
    a, b = await asyncio.gather(secciones.allowed_product_ids(), secciones.allowed_product_ids())
    assert a == b == {"1", "2"} and len(calls) == 1


async def test_c6_la_falla_se_recuerda_un_minuto_para_los_que_llegan_a_la_vez(monkeypatch):
    runtime.set_value("pm_only_sections", 1)
    n = [0]

    async def flaky(self, slugs):  # noqa: ARG001
        n[0] += 1
        mine = n[0]
        await asyncio.sleep(0)
        if mine == 1:
            raise RuntimeError("caído")
        return {"1"}

    monkeypatch.setattr(VendureClient, "product_ids_in_collections", flaky)
    clock = [1000.0]
    monkeypatch.setattr(secciones.time, "monotonic", lambda: clock[0])
    out = await asyncio.gather(secciones.allowed_product_ids(), secciones.allowed_product_ids(), return_exceptions=True)
    assert all(isinstance(o, RuntimeError) for o in out) and n[0] == 1      # el segundo no le volvió a pegar
    clock[0] += secciones.FAILURE_TTL_S
    assert await secciones.allowed_product_ids() == {"1"} and n[0] == 2


# ─── 7. Cobertura ───────────────────────────────────────────────────


def _coverage(monkeypatch):
    from app.vendure import catalog as vendure_catalog
    from tests import review_decide as kit
    from tests import review_world as w

    kit.setup(monkeypatch, mode=0)
    run = w.make_run()
    w.add_snap(run, "c1", color="verde", captured_at=utcnow())
    w.add_snap(run, "c9", color="rojo", captured_at=utcnow())

    async def catalog():
        return [SimpleNamespace(id=i, enabled=i != "c3") for i in ("c1", "c2", "c3", "c4", "c9")]
    monkeypatch.setattr(vendure_catalog, "get_catalog", catalog)
    return kit


def test_c7_la_cobertura_cuenta_solo_las_secciones(monkeypatch):
    kit = _coverage(monkeypatch)
    _collections(monkeypatch, {"c1", "c2", "c3"})
    out = kit.client().get("/api/price-monitor/coverage").json()
    assert out["fuente_activos"] == "vendure" and out["activos"] == 2 and out["sin_medir_ids"] == ["c2"]
    assert out["rojos"] == 0                                    # el rojo c9 es de afuera


def test_c7_sin_secciones_la_cobertura_cae_a_los_snapshots(monkeypatch):
    kit = _coverage(monkeypatch)
    _collections(monkeypatch, RuntimeError("caído"))
    out = kit.client().get("/api/price-monitor/coverage").json()
    assert out["fuente_activos"] == "snapshots"


def test_c7_en_0_la_cobertura_es_todo_el_catalogo_activo(monkeypatch):
    kit = _coverage(monkeypatch)
    calls = _collections(monkeypatch, {"c1"})
    runtime.set_value("pm_only_sections", 0)
    out = kit.client().get("/api/price-monitor/coverage").json()
    assert out["activos"] == 4 and calls == []


# ─── 8. Slug desconocido y conjunto vacío ──────────────────────────


async def test_c8_slug_desconocido_frena_apify(env, monkeypatch):  # noqa: F811
    _snaps(2)
    runtime.set_value("pm_only_sections", 1)

    async def fake(self, query, variables, what, **kw):  # noqa: ARG001
        return {"collection": None} if variables["slug"] == "hogar" else {
            "collection": {"productVariants": {"totalItems": 1, "items": [{"productId": "100"}]}}}

    monkeypatch.setattr(VendureClient, "_execute_with_retry", fake)
    fake_apify = FakeApify().install(monkeypatch)
    report = await ams.run_search()
    assert report.status == "stopped" and "ValueError" in report.reason and fake_apify.starts == 0


async def test_c8_conjunto_vacio_es_error_no_mide_ni_busca_y_no_queda_en_cache(world, monkeypatch):  # noqa: F811
    """Colecciones que existen pero sin productos => la corrida falla a la vista (no un «ok» que no midió nada) y el
    vacío no se guarda: la próxima vez se vuelve a leer."""
    calls = _collections(monkeypatch, set())
    monkeypatch.setattr(price_monitor, "_live_review_products", lambda: set())
    result = await price_monitor.run_price_monitor()
    assert _pm_snaps() == {} and world.ml.calls == []
    assert result["status"] == "failed" and "no tienen productos" in result["error"]
    with pytest.raises(ValueError):
        await secciones.allowed_product_ids()
    assert len(calls) == 2


# ─── 9. Bordes del paginado ─────────────────────────────────────────


@pytest.mark.parametrize(("total", "pages"), [(0, 1), (100, 1), (101, 2), (200, 2), (201, 3)])
async def test_c9_paginado_en_los_bordes(monkeypatch, total, pages):
    asked: list[int] = []

    async def fake(self, query, variables, what, **kw):  # noqa: ARG001
        skip, take = variables["skip"], variables["take"]
        asked.append(skip)
        items = [{"productId": str(i)} for i in range(skip, min(skip + take, total))]
        return {"collection": {"productVariants": {"totalItems": total, "items": items}}}

    monkeypatch.setattr(VendureClient, "_execute_with_retry", fake)
    got = await VendureClient().product_ids_in_collections(["mascotas"])
    assert got == {str(i) for i in range(total)} and len(asked) == pages


async def test_c9_sin_total_items_no_se_corta_en_la_primera_pagina(monkeypatch):
    """Si Vendure no manda totalItems se sigue hasta la página vacía: no se pierden productos."""
    async def fake(self, query, variables, what, **kw):  # noqa: ARG001
        skip = variables["skip"]
        items = [{"productId": str(i)} for i in range(skip, min(skip + 100, 150))]
        return {"collection": {"productVariants": {"items": items}}}

    monkeypatch.setattr(VendureClient, "_execute_with_retry", fake)
    assert len(await VendureClient().product_ids_in_collections(["mascotas"])) == 150
