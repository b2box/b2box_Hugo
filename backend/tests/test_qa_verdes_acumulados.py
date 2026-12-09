"""QA de los verdes acumulados (PR #68): casos límite que no cubre tests/test_verdes_acumulados.py."""

from __future__ import annotations

import os
from datetime import datetime, timedelta

os.environ.setdefault("VENDURE_API_URL", "https://example.invalid/admin-api")

import pytest  # noqa: E402
from sqlalchemy import delete  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

from app.clock import utcnow  # noqa: E402
from app.db.models import LuisIntake, MarketPriceSnapshot, MlLensResult, MlWebResult, PriceMonitorRun  # noqa: E402
from app.db.session import engine  # noqa: E402
from app.pricing import daily_budget, oficina_ml, price_gate, price_monitor  # noqa: E402
from app.pricing import price_review as pr  # noqa: E402
from tests import review_decide as kit  # noqa: E402
from tests import review_world as w  # noqa: E402
from tests.test_oficina_semaforo import _clean_results  # noqa: E402,F401
from tests.test_price_monitor import FakeVendure, _product, _set, world  # noqa: E402,F401
from tests.test_semaforo_web import webw  # noqa: E402,F401
from tests.test_verdes_acumulados import OLD, _age_results, _green_then_old, _latest, _lost_green, _results  # noqa: E402


def _rows() -> list[MlWebResult]:
    with Session(engine) as s:
        return list(s.exec(select(MlWebResult)).all())


def _edit_green_snap(**fields) -> None:
    with Session(engine) as s:
        snap = s.exec(select(MarketPriceSnapshot).where(MarketPriceSnapshot.color == "verde")).first()
        for k, v in fields.items():
            setattr(snap, k, v)
        s.add(snap)
        s.commit()


# ─── 1. cola: ningún grupo, tampoco Lens ni la cola de la Mac ───


async def test_a_kept_green_is_not_queued_with_lens_or_for_the_office(webw):
    await _green_then_old(webw)
    with Session(engine) as s:
        s.add(MlLensResult(product_id="3", ran_at=utcnow() - timedelta(days=50), status="ok",
                           queries='["producto raro lens"]'))
        s.commit()
    assert oficina_ml.build_queue(10, with_lens=True, allowed=None) == []
    assert oficina_ml.build_queue(10, claimer=oficina_ml.CLAIM_OFICINA, allowed=None) == []


# ─── 3. rescate: fecha original vieja, sin red ni reserva de Apify ───


async def test_a_restored_green_keeps_an_old_original_date_and_the_gate_sends_it_to_the_tray(webw, monkeypatch):
    await _lost_green(webw)
    old = (utcnow() - timedelta(days=12)).replace(microsecond=0)
    _edit_green_snap(data_at=old)
    reserved: list = []
    monkeypatch.setattr(daily_budget, "reserve", lambda *a, **k: reserved.append(a))
    assert oficina_ml.restore_greens() == 1
    assert oficina_ml.restore_greens() == 0
    [row] = _rows()
    assert (row.origin, row.status, row.fetched_at) == ("rescate", "ok", old)
    assert reserved == []
    webw.web.calls.clear()
    await price_monitor.run_price_monitor()
    last = _latest()
    assert last.color == "verde" and last.data_at == old and webw.web.calls == []
    gate = price_gate.classify(last, pr.ReviewParams(), utcnow())
    assert (gate.action, gate.reason) == (price_gate.BANDEJA, "verde_dudoso:dato_viejo")


# ─── 5. una falla del rescate no tira la corrida ───


async def test_a_restore_failure_does_not_abort_the_run(webw, monkeypatch):
    await _lost_green(webw)

    def boom(**_):
        raise RuntimeError("db caída")

    monkeypatch.setattr(oficina_ml, "restore_greens", boom)
    result = await price_monitor.run_price_monitor()
    with Session(engine) as s:
        run = s.exec(select(PriceMonitorRun).order_by(PriceMonitorRun.id.desc())).first()  # type: ignore[union-attr]
    assert run.status in ("ok", "degraded"), (run.status, result)
    assert _latest().color == "sin_dato"


# ─── 6. bordes ───


@pytest.mark.parametrize("matched", ["[]", None, "no es json", '{"a": 1}', '[{"ml_id": "MLA1", "prices_cents": []}]'])
async def test_a_green_snapshot_without_usable_listings_is_not_restored(webw, matched):
    await _lost_green(webw)
    _edit_green_snap(matched_listings=matched)
    assert oficina_ml.restore_greens() == 0
    assert _results() == 0


async def test_a_green_before_keep_greens_since_is_not_kept_nor_restored(webw):
    await _lost_green(webw)
    with Session(engine) as s:
        for snap in s.exec(select(MarketPriceSnapshot)).all():
            snap.captured_at = oficina_ml.KEEP_GREENS_SINCE - timedelta(days=1)
            s.add(snap)
        s.commit()
        assert oficina_ml.kept_greens(s) == set()
    assert oficina_ml.restore_greens() == 0


async def test_restore_survives_a_fetched_at_collision_with_another_row(webw):
    """Índice único (product_id, fetched_at): una fila no-ok con la misma fecha que el dato rescatado. Sin la guarda,
    el IntegrityError hacía rollback de TODO el lote cada noche (visto contra bedd912)."""
    await _lost_green(webw)
    with Session(engine) as s:
        snap = s.exec(select(MarketPriceSnapshot).where(MarketPriceSnapshot.color == "verde")).first()
        s.add(MlWebResult(product_id="3", query="x", fetched_at=snap.data_at.replace(microsecond=0),
                          status="blocked", candidates="[]", n_candidates=0))
        s.commit()
    assert oficina_ml.restore_greens() == 0
    assert [r.status for r in _rows()] == ["blocked"]


async def test_a_kept_green_deleted_from_vendure_is_not_queued(webw):
    await _green_then_old(webw)
    FakeVendure.products = []
    await price_monitor.run_price_monitor()
    assert oficina_ml.build_queue(10, allowed=None) == []


async def test_a_kept_green_with_a_newer_empty_keeps_its_ok_result(webw):
    from tests.test_oficina_semaforo import _store
    await _green_then_old(webw)
    _store("3", [], status="empty", ago=timedelta(hours=1))
    fresh = oficina_ml.load_fresh()
    assert fresh["3"].status == "ok"


# ─── 4. portón de punta a punta: un verde acumulado apagado del catálogo no se activa ───


@pytest.fixture
def gate(monkeypatch):
    f = kit.setup(monkeypatch, mode=2)
    w.set_setting("pm_gate_catalog_greens", 1)
    w.set_setting("pm_gate_measures_check", 0)
    with Session(engine) as s:
        s.execute(delete(LuisIntake))
        s.commit()
    yield f
    w.reset_db()


async def test_the_catalog_pass_never_activates_a_kept_green_with_old_data(gate):
    run = w.make_run()
    w.add_snap(run, "k1", color="verde", prices=(1_900_000, 1_950_000, 2_000_000), enabled=False, origin="oficina",
               name="Organizador de cocina", data_at=w.NOW - OLD)
    gate.enabled["k1"] = False
    gate.names["k1"] = "Organizador de cocina"
    counts = await price_gate.process_run(run, now=w.NOW)
    assert counts == {"catalogo_verde_dato_viejo": 1}, counts
    assert w.items() == [], "un verde acumulado viejo no abre ficha en la bandeja"
    assert gate.enabled == {"k1": False}
    assert gate.writes() == []


async def test_control_the_same_catalog_green_with_fresh_data_is_activated(gate):
    run = w.make_run()
    w.add_snap(run, "k1", color="verde", prices=(1_900_000, 1_950_000, 2_000_000), enabled=False, origin="oficina",
               name="Organizador de cocina", data_at=w.NOW - timedelta(hours=3))
    gate.enabled["k1"] = False
    gate.names["k1"] = "Organizador de cocina"
    assert await price_gate.process_run(run, now=w.NOW) == {"catalogo_activado": 1}


# ─── cola: un rojo de la última corrida terminada manda sobre un verde de una corrida que no terminó (bedd912) ───


@pytest.fixture
def clean_world():
    w.reset_db()
    with Session(engine) as s:
        s.execute(delete(MlWebResult))
        s.commit()
    yield
    w.reset_db()
    with Session(engine) as s:
        s.execute(delete(MlWebResult))
        s.commit()


def _red_then_unfinished_green(unfinished: str) -> None:
    now = utcnow()
    done = w.make_run("ok", started=now - timedelta(days=1))
    w.add_snap(done, "r1", color="rojo", origin="oficina", captured_at=now - timedelta(days=1), data_at=now - OLD)
    if unfinished:
        later = w.make_run(unfinished, started=now - timedelta(hours=2))
        w.add_snap(later, "r1", color="verde", prices=(1_900_000, 1_950_000, 2_000_000), origin="oficina",
                   captured_at=now - timedelta(hours=2), data_at=now - OLD)
    with Session(engine) as s:
        s.add(MlWebResult(product_id="r1", query="producto r1", fetched_at=(now - timedelta(days=3)).replace(microsecond=0),
                          status="ok", candidates="[]", n_candidates=0))
        s.commit()


@pytest.mark.parametrize("unfinished", ["failed", "running"])
def test_a_red_of_the_last_finished_run_beats_a_green_of_an_unfinished_one(clean_world, unfinished):
    _red_then_unfinished_green(unfinished)
    with Session(engine) as s:
        assert oficina_ml.kept_greens(s) == {"r1"}           # el verde de la corrida sin terminar cuenta como acumulado
    assert [i["product_id"] for i in oficina_ml.build_queue(10, allowed=None)] == ["r1"]


def test_a_green_older_than_the_window_is_not_kept(clean_world):
    """Ventana de KEEP_GREENS_WINDOW (60 días): un producto que dejó de medirse (borrado de Vendure) deja de estar
    protegido y sus filas se vuelven a purgar."""
    now = utcnow()
    for pid, ago in (("in", timedelta(days=10)),
                     ("out", oficina_ml.KEEP_GREENS_WINDOW + timedelta(days=1))):
        run = w.make_run("ok", started=now - ago)
        w.add_snap(run, pid, color="verde", prices=(1_900_000, 1_950_000, 2_000_000), origin="oficina",
                   captured_at=now - ago, data_at=now - ago)
    with Session(engine) as s:
        assert oficina_ml.kept_greens(s) == {"in"}
