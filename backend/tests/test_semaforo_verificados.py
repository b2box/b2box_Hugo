"""Filtro «Verificados» del semáforo: los que ya pasaron con dato (verde, amarillo o rojo)."""

from __future__ import annotations

import pytest

from tests import review_decide as kit
from tests import review_world as w


@pytest.fixture
def world(monkeypatch):
    kit.setup(monkeypatch, mode=1)
    yield
    w.reset_db()


def test_verificado_trae_verde_amarillo_y_rojo_y_no_sin_dato(world):
    run = w.make_run()
    w.add_snap(run, "v1", color="verde")
    w.add_snap(run, "a1", color="amarillo")
    w.add_snap(run, "r1", color="rojo")
    w.add_snap(run, "s1", color="sin_dato", ml_status="no_data", prices=())
    r = kit.client().get(f"/api/price-monitor/snapshots?run_id={run}&color=verificado&page_size=50")
    assert r.status_code == 200, r.text
    assert sorted(i["product"]["id"] for i in r.json()["items"]) == ["a1", "r1", "v1"]
    assert r.json()["total"] == 3


def test_un_color_desconocido_sigue_rechazado(world):
    assert kit.client().get("/api/price-monitor/snapshots?color=cualquiera").status_code == 400
