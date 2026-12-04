"""Lo que ML ya buscó no queda gris (pedido del usuario, dic-2026): sin idéntico ni parecido → verde «sin competencia»;
con parecidos confirmados → su color estimado. El color guardado no cambia (el portón y los verdes acumulados siguen igual)."""

from __future__ import annotations

import pytest

from tests import review_decide as kit
from tests import review_world as w


@pytest.fixture
def world(monkeypatch):
    kit.setup(monkeypatch, mode=1)
    yield
    w.reset_db()


def _ids(run: int, color: str) -> list[str]:
    r = kit.client().get(f"/api/price-monitor/snapshots?run_id={run}&color={color}&page_size=50")
    assert r.status_code == 200, r.text
    return sorted(i["product"]["id"] for i in r.json()["items"])


def test_lo_buscado_sin_competencia_cuenta_verde_y_lo_parecido_su_estimado(world):
    run = w.make_run()
    w.add_snap(run, "v1", color="verde")
    nd = dict(color="sin_dato", ml_status="no_data", prices=())
    w.add_snap(run, "dif", web_state="ok", match_state="diferente", other_count=8, **nd)
    w.add_snap(run, "vacio", web_state="ok", match_state="ninguno", **nd)
    w.add_snap(run, "nunca", web_state="off", match_state="ninguno", **nd)          # no se buscó: sigue gris
    w.add_snap(run, "par", web_state="ok", match_state="similar", similar_count=2, estimated_color="amarillo", **nd)
    w.add_snap(run, "nm", web_state="ok", match_state="ninguno", unmeasurable="sin_precio", **nd)

    assert _ids(run, "verde") == ["dif", "v1", "vacio"]
    assert _ids(run, "amarillo") == ["par"]
    assert _ids(run, "sin_dato") == ["nunca"]
    assert _ids(run, "no_medible") == ["nm"]
    assert _ids(run, "verificado") == ["v1"]          # verificado = color real, no el mostrado

    body = kit.client().get(f"/api/price-monitor/snapshots?run_id={run}&page_size=50").json()
    assert body["colors"]["verde"] == 3 and body["colors"]["amarillo"] == 1
    assert body["colors"]["sin_dato"] == 1 and body["colors"]["no_medible"] == 1
    flags = {i["product"]["id"]: i["sin_competencia"] for i in body["items"]}
    assert flags == {"v1": False, "dif": True, "vacio": True, "nunca": False, "par": False, "nm": False}


def test_identico_en_ml_sin_precio_cuenta_verde(world):
    run = w.make_run()
    nd = dict(color="sin_dato", ml_status="no_data", prices=())
    w.add_snap(run, "isp", web_state="ok", match_state="igual_sin_precio", **nd)
    w.add_snap(run, "isp_nm", web_state="ok", match_state="igual_sin_precio", unmeasurable="sin_precio", **nd)
    w.add_snap(run, "nunca", web_state="off", match_state="ninguno", **nd)

    assert _ids(run, "verde") == ["isp"]
    assert _ids(run, "sin_dato") == ["nunca"]
    assert _ids(run, "no_medible") == ["isp_nm"]
    assert _ids(run, "verificado") == []
