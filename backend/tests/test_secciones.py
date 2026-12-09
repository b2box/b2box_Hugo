"""Solo Mascotas y Hogar (pricing/secciones.py): el semáforo, la cola de ML (Apify, Lens, la Mac) y la cobertura solo
miran los productos de las colecciones de PM_ONLY_COLLECTIONS. Si Vendure no responde, no se mide ni se busca nada."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlmodel import Session

from app import runtime
from app.db.models import Setting
from app.db.session import engine, init_db
from app.pricing import apify_ml_search as ams
from app.pricing import ml_lens, oficina_ml, price_monitor, secciones
from app.vendure import client as vendure_client_mod
from app.vendure.client import VendureClient
from tests.test_apify_ml_search import FakeApify, _snaps, env  # noqa: F401
from tests.test_ml_lens import _eligible, lens  # noqa: F401
from tests.test_oficina_api import H, _snap, api  # noqa: F401
from tests.test_price_monitor import _runs, world  # noqa: F401
from tests.test_price_monitor import _snaps as _pm_snaps


@pytest.fixture(autouse=True)
def sections_clean():
    init_db()
    secciones.clear_cache()
    yield
    secciones.clear_cache()
    with Session(engine) as s:
        for key in ("pm_only_sections", "oficina_ml_enabled"):
            row = s.get(Setting, key)
            if row is not None:
                s.delete(row)
        s.commit()
    runtime.invalidate()


def _collections(monkeypatch, ids: set[str] | Exception) -> list[list[str]]:
    """Prende pm_only_sections (después de los fixtures, que vacían los settings) y simula las colecciones."""
    runtime.set_value("pm_only_sections", 1)
    calls: list[list[str]] = []

    async def fake(self, slugs):  # noqa: ARG001
        calls.append(list(slugs))
        if isinstance(ids, Exception):
            raise ids
        return set(ids)

    monkeypatch.setattr(vendure_client_mod.VendureClient, "product_ids_in_collections", fake)
    return calls


# ─── El cliente de Vendure ─────────────────────────────────────────


async def test_el_cliente_pagina_cada_coleccion_y_junta_los_ids(monkeypatch):
    pages = {"mascotas": [["1", "2"] * 50, ["3"]], "hogar": [["2", "4"]]}
    asked: list[tuple[str, int]] = []

    async def fake(self, query, variables, what, **kw):  # noqa: ARG001
        slug, skip = variables["slug"], variables["skip"]
        asked.append((slug, skip))
        items = pages[slug][skip // variables["take"]]
        total = sum(len(p) for p in pages[slug])
        return {"collection": {"productVariants": {"totalItems": total, "items": [{"productId": i} for i in items]}}}

    monkeypatch.setattr(VendureClient, "_execute_with_retry", fake)
    assert await VendureClient().product_ids_in_collections(["mascotas", "hogar"]) == {"1", "2", "3", "4"}
    assert asked == [("mascotas", 0), ("mascotas", 100), ("hogar", 0)]


async def test_una_coleccion_que_no_existe_es_error_no_vacia(monkeypatch):
    async def fake(self, query, variables, what, **kw):  # noqa: ARG001
        return {"collection": None}

    monkeypatch.setattr(VendureClient, "_execute_with_retry", fake)
    with pytest.raises(ValueError, match="mascotas"):
        await VendureClient().product_ids_in_collections(["mascotas"])


# ─── El helper ─────────────────────────────────────────────────────


async def test_en_0_no_hay_filtro_ni_se_le_pregunta_a_vendure(monkeypatch):
    calls = _collections(monkeypatch, {"1"})
    runtime.set_value("pm_only_sections", 0)
    assert await secciones.allowed_product_ids() is None
    assert calls == []


async def test_en_1_lee_las_colecciones_una_vez_y_queda_en_cache(monkeypatch):
    calls = _collections(monkeypatch, {"1", "2"})
    assert await secciones.allowed_product_ids() == {"1", "2"}
    assert await secciones.allowed_product_ids() == {"1", "2"}
    assert calls == [["mascotas", "hogar"]]


async def test_si_vendure_falla_lanza_y_la_falla_se_recuerda_un_minuto(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(secciones.time, "monotonic", lambda: clock[0])
    failed = _collections(monkeypatch, RuntimeError("caído"))
    with pytest.raises(RuntimeError):
        await secciones.allowed_product_ids()
    calls = _collections(monkeypatch, {"1"})
    clock[0] += secciones.FAILURE_TTL_S - 1
    with pytest.raises(RuntimeError):               # re-lanza la falla recordada sin volver a preguntar
        await secciones.allowed_product_ids()
    assert len(failed) == 1 and calls == []
    clock[0] += 1
    assert await secciones.allowed_product_ids() == {"1"} and len(calls) == 1


@pytest.mark.parametrize("raw", ["", " ", ",", " , ,"])
async def test_prendido_sin_slugs_es_error_nunca_todo_el_catalogo(monkeypatch, raw):
    calls = _collections(monkeypatch, {"1"})
    monkeypatch.setattr(secciones, "get_settings", lambda: SimpleNamespace(pm_only_collections=raw))
    with pytest.raises(ValueError, match="PM_ONLY_COLLECTIONS"):
        await secciones.allowed_product_ids()
    assert calls == []


async def test_colecciones_sin_productos_es_error_y_no_queda_en_cache(monkeypatch):
    calls = _collections(monkeypatch, set())
    for _ in range(2):
        with pytest.raises(ValueError, match="no tienen productos"):
            await secciones.allowed_product_ids()
    assert len(calls) == 2


async def test_el_paginado_tiene_tope(monkeypatch):
    async def endless(self, query, variables, what, **kw):  # noqa: ARG001
        return {"collection": {"productVariants": {"items": [{"productId": str(variables["skip"])}]}}}

    monkeypatch.setattr(VendureClient, "_execute_with_retry", endless)
    monkeypatch.setattr(VendureClient, "MAX_COLLECTION_PAGES", 5)
    with pytest.raises(RuntimeError, match="5 páginas"):
        await VendureClient().product_ids_in_collections(["mascotas"])


# ─── El semáforo ───────────────────────────────────────────────────


async def test_el_semaforo_mide_solo_las_secciones_y_los_de_la_bandeja(world, monkeypatch):  # noqa: F811
    _collections(monkeypatch, {"1", "3"})
    # El 6 está fuera de las secciones pero tiene ficha viva en la bandeja: se sigue midiendo.
    monkeypatch.setattr(price_monitor, "_live_review_products", lambda: {"6"})
    result = await price_monitor.run_price_monitor()
    assert result["status"] in ("ok", "degraded")
    assert set(_pm_snaps()) == {"1", "3", "6"}
    assert not any("Lampara" in c for c in world.ml.calls)       # el 2, fuera de las secciones, no se buscó


async def test_si_no_se_leen_las_secciones_el_semaforo_no_mide_nada(world, monkeypatch):  # noqa: F811
    _collections(monkeypatch, RuntimeError("connection refused"))
    result = await price_monitor.run_price_monitor()
    [run] = _runs()
    assert result["status"] == "failed" and run.status == "failed" and "Vendure" in run.error
    assert _pm_snaps() == {} and world.ml.calls == []


async def test_en_0_el_semaforo_mide_todo_el_catalogo(world, monkeypatch):  # noqa: F811
    calls = _collections(monkeypatch, {"1"})
    runtime.set_value("pm_only_sections", 0)
    await price_monitor.run_price_monitor()
    assert set(_pm_snaps()) == {"1", "2", "3", "5", "6"} and calls == []


# ─── La cola de ML ─────────────────────────────────────────────────


def test_la_cola_deja_afuera_lo_que_no_es_de_las_secciones(env):  # noqa: F811
    pids = _snaps()
    keep = set(pids[:2])
    assert {i["product_id"] for i in oficina_ml.build_queue(50, allowed=keep)} == keep
    assert {i["product_id"] for i in oficina_ml.build_queue(50, allowed=None)} == set(pids)       # sin filtro, todos


def test_lens_tampoco_elige_fuera_de_las_secciones(lens):  # noqa: F811
    pids = _eligible(3)
    assert [p for p, _, _ in ml_lens.eligible(10, allowed={pids[1]})] == [pids[1]]


async def test_apify_busca_solo_las_secciones(env, monkeypatch):  # noqa: F811
    pids = _snaps()
    _collections(monkeypatch, set(pids[:2]))
    fake = FakeApify().install(monkeypatch)
    report = await ams.run_search()
    assert report.status == "ok", report.reason
    assert fake.starts == 2 and report.searches == 2


async def test_apify_sin_secciones_no_busca_nada(env, monkeypatch):  # noqa: F811
    _snaps()
    _collections(monkeypatch, RuntimeError("caído"))
    fake = FakeApify().install(monkeypatch)
    report = await ams.run_search()
    assert report.status == "stopped" and "secciones" in report.reason
    assert fake.starts == 0


def test_la_mac_recibe_la_cola_vacia_si_no_se_leen_las_secciones(api, monkeypatch):  # noqa: F811
    _snap("1")
    _collections(monkeypatch, RuntimeError("caído"))
    resp = api.get("/api/oficina/ml-queue?claim=0", headers=H)
    assert resp.status_code == 200 and resp.json()["items"] == []


def test_con_la_mac_apagada_no_se_le_pregunta_a_vendure(api, monkeypatch):  # noqa: F811
    _snap("1")
    calls = _collections(monkeypatch, {"1"})
    runtime.set_value("oficina_ml_enabled", 0)
    resp = api.get("/api/oficina/ml-queue?claim=0", headers=H)
    assert resp.json()["items"] == [] and calls == []


def test_la_mac_recibe_solo_las_secciones(api, monkeypatch):  # noqa: F811
    _snap("1")
    _snap("2", name="Lampara LED escritorio")
    _collections(monkeypatch, {"2"})
    resp = api.get("/api/oficina/ml-queue?claim=0", headers=H)
    assert [i["product_id"] for i in resp.json()["items"]] == ["2"]
