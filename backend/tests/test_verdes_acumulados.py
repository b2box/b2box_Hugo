"""Verdes acumulados (`pm_keep_greens`): el resultado de Apify / la oficina que dio VERDE no vence por TTL, no se purga
y el producto no vuelve a la cola. El color se recalcula cada noche; si deja de ser verde, vuelven las reglas de siempre.
El portón no activa con ese dato viejo (R5 de la bandeja)."""

from __future__ import annotations

import os
from datetime import timedelta

os.environ.setdefault("VENDURE_API_URL", "https://example.invalid/admin-api")

from sqlmodel import Session, select  # noqa: E402

from app.clock import utcnow  # noqa: E402
from app.db.models import MlWebResult  # noqa: E402
from app.db.session import engine  # noqa: E402
from app.pricing import oficina_ml, price_gate, price_monitor  # noqa: E402
from app.pricing import price_review as pr  # noqa: E402
from tests.test_oficina_semaforo import _clean_results, _store, _wire  # noqa: E402,F401
from tests.test_price_monitor import FakeVendure, _product, _set, _snaps, world  # noqa: E402,F401
from tests.test_semaforo_web import _score, webw  # noqa: E402,F401

OLD = timedelta(days=40)            # más que el TTL (7 en los tests) y que la retención (30)


def _three_sellers(webw) -> None:
    _store("3", [_wire("MLA901", "Producto Raro", 250.0), _wire("MLA902", "Producto Raro", 260.0, seller="Dos"),
                 _wire("MLA903", "Producto Raro", 270.0, seller="Tres")])
    for ref in ("MLA901", "MLA902", "MLA903"):
        _score(webw, ref, 0.95)


def _age_results(ago: timedelta) -> None:
    with Session(engine) as s:
        for row in s.exec(select(MlWebResult)).all():
            row.fetched_at = (utcnow() - ago).replace(microsecond=0)
            s.add(row)
        s.commit()


def _results() -> int:
    with Session(engine) as s:
        return len(s.exec(select(MlWebResult)).all())


def _purge() -> None:
    with Session(engine) as s:
        oficina_ml._prune(s, set(), utcnow())


async def _green_then_old(webw) -> None:
    _three_sellers(webw)
    await price_monitor.run_price_monitor()
    assert _snaps()["3"].color == "verde" and _snaps()["3"].match_origin == "oficina"
    _age_results(OLD)


async def test_a_green_keeps_its_old_result_and_stays_green(webw):
    await _green_then_old(webw)
    await price_monitor.run_price_monitor()
    [last] = [s for s in _all_snaps() if s.run_id == max(x.run_id for x in _all_snaps())]
    assert last.color == "verde" and last.match_origin == "oficina" and webw.web.calls == []
    assert set(oficina_ml.load_fresh()) == {"3"}


async def test_the_gate_does_not_activate_on_an_old_green(webw):
    await _green_then_old(webw)
    await price_monitor.run_price_monitor()
    snap = _latest()
    params = pr.ReviewParams()
    old = price_gate.classify(snap, params, utcnow())
    assert (old.action, old.reason) == (price_gate.BANDEJA, "verde_dudoso:dato_viejo")


async def test_a_green_result_is_not_purged(webw):
    await _green_then_old(webw)
    _purge()
    assert _results() == 1


async def test_a_green_is_never_queued(webw):
    await _green_then_old(webw)
    assert oficina_ml.build_queue(10, allowed=None) == []


async def test_a_green_that_turns_red_goes_back_to_the_normal_rules(webw):
    await _green_then_old(webw)
    FakeVendure.products = [_product("3", "Producto raro", price=40_000)]       # subimos el precio: deja de ser verde
    await price_monitor.run_price_monitor()
    assert _latest().color == "rojo"
    assert "3" not in oficina_ml.load_fresh()
    assert [i["product_id"] for i in oficina_ml.build_queue(10, allowed=None)] == ["3"]
    _purge()
    assert _results() == 0


async def test_with_the_setting_off_greens_expire_as_before(webw):
    await _green_then_old(webw)
    _set("pm_keep_greens", 0)
    assert oficina_ml.load_fresh() == {}
    assert [i["product_id"] for i in oficina_ml.build_queue(10, allowed=None)] == ["3"]
    _purge()
    assert _results() == 0


def _all_snaps():
    from app.db.models import MarketPriceSnapshot
    with Session(engine) as s:
        return list(s.exec(select(MarketPriceSnapshot)))


def _latest():
    return max(_all_snaps(), key=lambda s: s.id)


# ─── rescate de los verdes que ya se perdieron (resultado purgado, snapshots en sin_dato) ───


async def _lost_green(webw) -> None:
    """Verde el día 1; después se purgó su resultado y una corrida lo dejó en sin dato (lo que pasó desde el 14-nov)."""
    _three_sellers(webw)
    await price_monitor.run_price_monitor()
    assert _latest().color == "verde"
    with Session(engine) as s:
        for row in s.exec(select(MlWebResult)).all():
            s.delete(row)
        s.commit()
    _set("pm_keep_greens", 0)
    await price_monitor.run_price_monitor()
    assert _latest().color == "sin_dato"
    _set("pm_keep_greens", 1)


async def test_a_lost_green_is_restored_from_its_last_green_snapshot(webw):
    await _lost_green(webw)
    green_at = min(_all_snaps(), key=lambda s: s.id).data_at
    webw.web.calls.clear()
    await price_monitor.run_price_monitor()
    last = _latest()
    assert last.color == "verde" and last.match_origin == "oficina" and last.ml_listing_count == 3
    assert last.data_at == green_at.replace(microsecond=0), "el dato conserva su fecha: no es una búsqueda nueva"
    assert webw.web.calls == []
    assert oficina_ml.build_queue(10, allowed=None) == []
    assert oficina_ml.restore_greens() == 0, "idempotente"
    assert _results() == 1
    gate = price_gate.classify(last, pr.ReviewParams(), utcnow() + timedelta(days=3))
    assert (gate.action, gate.reason) == (price_gate.BANDEJA, "verde_dudoso:dato_viejo")


async def test_a_lost_green_whose_price_is_now_high_is_restored_as_red(webw):
    await _lost_green(webw)
    FakeVendure.products = [_product("3", "Producto raro", price=40_000)]
    await price_monitor.run_price_monitor()
    assert _latest().color == "rojo"
    with Session(engine) as s:
        assert oficina_ml.kept_greens(s) == set()
    _age_results(OLD)                                   # el dato rescatado es viejo: vuelve a la cola de siempre
    assert [i["product_id"] for i in oficina_ml.build_queue(10, allowed=None)] == ["3"]


async def test_with_the_setting_off_nothing_is_restored(webw):
    await _lost_green(webw)
    _set("pm_keep_greens", 0)
    assert oficina_ml.restore_greens() == 0
    await price_monitor.run_price_monitor()
    assert _latest().color == "sin_dato"


async def test_a_collision_on_the_unique_index_does_not_sink_the_other_restores(webw):
    """Una fila empty del mismo producto y el mismo segundo que el dato a rescatar: se saltea, no tira el lote."""
    await _lost_green(webw)
    green = min(_all_snaps(), key=lambda s: s.id)
    seen = green.data_at.replace(microsecond=0)
    with Session(engine) as s:
        s.add(MlWebResult(product_id=green.product_id, query="x", fetched_at=seen, received_at=seen,
                          origin="apify", status="empty", candidates="[]", n_candidates=0))
        s.commit()
    assert oficina_ml.restore_greens() == 0
