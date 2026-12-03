"""QA de cierre de feat/semaforo-tiendas, criterio 1: Mercado Libre no cambia.

El DORADO sale de origin/main (77645f9), NO de b052e4f ni de esta rama: se corrió `qa2_world.py` (16 productos: API,
web, packs, ambiguos, marca conocida, rojo/verde, sin foto, deshabilitado, sin precio, 429, «No es el mismo»; con el juez
apagado, con cupo de sobra, justo y corto; otros umbrales y presupuesto corto) en un worktree de 77645f9 y se volcaron
TODAS las columnas del snapshot y de la corrida. Regenerarlo (solo desde origin/main):

    git worktree add --detach ../hugo-main-qa 77645f9
    cp backend/tests/qa2_world.py ../hugo-main-qa/backend/tests/          # y un test_qa2_write_golden.py que llame
    QA2_GOLDEN_OUT=backend/tests/golden/semaforo_origin_main_77645f9_qa2.json pytest backend/tests/test_qa2_write_golden.py

Acá se corre el mismo mundo en esta rama en tres situaciones y todo lo de ML tiene que ser idéntico, columna a columna:
  * tiendas apagadas (filas apagadas, o sin ninguna fila);
  * tiendas prendidas, `pm_stores_affect_color=1`, sin ningún idéntico de tienda que valga (índice vacío, solo diferentes,
    idénticos agotados o con precio dudoso, o un «idéntico» que solo confirma el juez);
  * el juez de ML prendido con cupo de sobra, justo y corto, con las tiendas consultando al suyo: ML no pierde llamadas.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("VENDURE_API_URL", "https://example.invalid/admin-api")

import pytest  # noqa: E402
from sqlalchemy import delete, update  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

from app import runtime  # noqa: E402
from app.clock import utcnow  # noqa: E402
from app.db.models import MarketStore, StoreCatalogItem, StoreMatch  # noqa: E402
from app.db.session import engine  # noqa: E402
from app.pricing import daily_budget, market_judge, market_match, price_monitor, store_catalog  # noqa: E402
from tests import qa2_world as qw  # noqa: E402
from tests.no_medible_compat import get_as_origin_main  # noqa: E402
from tests.store_fixtures import store_db  # noqa: E402,F401  (fixture)
from tests.test_price_monitor import FakeVendure, world  # noqa: E402,F401
from tests.test_price_monitor_routes import _env, client  # noqa: E402,F401
from tests.test_semaforo_web import webw  # noqa: E402,F401

GOLDEN = json.loads((Path(__file__).parent / "golden" / "semaforo_origin_main_77645f9_qa2.json").read_text())
# price_basis y source_stats: las tiendas (#21). ml_variant y variant_stats: las variantes de búsqueda (aditivas).
# unmeasurable y n_no_medible: «No medible» aparte de «Sin dato» (fix/semaforo-sin-dato, aditivas).
# llm_failures, llm_skipped_* y llm_status: lo que el juez no contestó o no consultó y su corte por fallas seguidas
# (fix/semaforo-sin-dato, aditivas; en este mundo el juez nunca falla, así que quedan en 0 / None).
# data_at, review_flag, review_at, review_summary y n_flipped: la bandeja de revisión (aditivos; no cambian ML).
# recalc_at, recalc_before y recalc_flag: el recálculo al cambiar en Vendure (aditivas; solo las escribe el recálculo de día).
ADDED_BY_THIS_BRANCH = {"price_basis", "source_stats", "ml_variant", "variant_stats", "web_via", "oficina_fresh",
                        "n_oficina_ok", "llm_failures", "llm_skipped_cap", "llm_skipped_api", "llm_skipped_photos",
                        "llm_skipped_cut", "llm_status",
                        "unmeasurable", "n_no_medible",
                        "data_at", "review_flag", "review_at", "review_summary", "n_flipped",
                        "recalc_at", "recalc_before", "recalc_flag"}
CP_IMG = "https://acdn-us.mitiendanube.com/stores/001/133/924/products/{}.webp"
GD_IMG = "https://static.bidcom.com.ar/publicacionesML/productos/{}.jpg"


def _store_ids() -> dict[str, int]:
    with Session(engine) as s:
        return {r.name: int(r.id) for r in s.exec(select(MarketStore)).all()}


def fill_index(*, stock: int | None = 5, price_factor: float = 1.0, doubtful: bool = False) -> None:
    """Un producto en cada tienda por cada producto nuestro, con el MISMO nombre (los más tentadores)."""
    ids = _store_ids()
    with Session(engine) as s:
        for p in FakeVendure.products:
            for store, base, img in (("Casa Perfecta", "https://www.casaperfecta.com.ar/productos", CP_IMG),
                                     ("Gadnic", "https://www.gadnic.com.ar/catalogo", GD_IMG)):
                key = f"{store[:2].lower()}-{p.id}"
                s.add(StoreCatalogItem(
                    store_id=ids[store], url=f"{base}/{key}/", title=p.name, sku=key.upper(),
                    price_cents=int((p.first_variant_price_cents or 10_000) * price_factor), price_doubtful=doubtful,
                    price_note="dudoso" if doubtful else None, image_url=img.format(key), brand=None, stock=stock,
                    last_seen_at=utcnow(), last_checked_at=utcnow()))
        s.commit()


@pytest.fixture
def run_world(webw, store_db, monkeypatch):  # noqa: F811
    store_catalog.seed_default_stores()
    runtime.set_value("pm_stores_topup_minutes", 0)
    runtime.set_value("pm_stores_affect_color", 1)
    # La prioridad del juez para web/oficina (fix/semaforo-sin-dato) en neutro: 0 % reservado y todas las búsquedas
    # de la API juzgadas es exactamente lo de origin/main, que es lo que este dorado compara. Con los defaults nuevos
    # las fichas de la API ceden cupo a propósito (ver test_semaforo_sin_dato.py).
    runtime.set_value("pm_vision_web_reserve_pct", 0)
    runtime.set_value("pm_vision_api_variants", 3)
    box = {"score": 0.20, "calls": []}

    async def clip(our, urls):
        """Solo la ficha de la tienda que lleva el id de ESTE producto se parece a su foto; las otras, no."""
        if not urls:
            return None
        pid = urls[0].rsplit("-", 1)[-1].split(".", 1)[0]
        return box["score"] if pid == our.id else 0.20

    monkeypatch.setattr(market_match, "clip_score_urls", clip)
    box["monkeypatch"] = monkeypatch
    yield webw, box
    runtime.invalidate()


async def run_variant(name: str, run_world, *, stores_judge_cap: int | None = None) -> dict:
    w, box = run_world
    needed = GOLDEN[name]["judge_calls_needed"]
    opts = qw.apply_variant(name, judge_calls_needed=needed)
    if stores_judge_cap is not None:
        runtime.set_value("pm_stores_vision_max_calls", stores_judge_cap)
    if opts.get("judge"):
        qw.install_judge(box["monkeypatch"], box["calls"])
    qw.build_world(w, feedback=bool(opts.get("feedback")))
    return w, opts


def assert_ml_equal(name: str, got: dict, *, where: str = "", stores_llm_calls: int = 0) -> None:
    """`run.llm_calls` es el total de la corrida (ML + tiendas): lo de las tiendas se resta antes de comparar."""
    want = GOLDEN[name]
    assert got["ml_calls"] == want["ml_calls"], f"{where}: requests a la API de ML"
    assert got["web_calls"] == want["web_calls"], f"{where}: búsquedas web"
    assert got["snaps"].keys() == want["snaps"].keys(), f"{where}: productos del snapshot"
    extra = {k for row in got["snaps"].values() for k in row} - {k for row in want["snaps"].values() for k in row}
    assert extra <= ADDED_BY_THIS_BRANCH, f"columnas nuevas inesperadas: {extra}"
    diffs = {(pid, col): (v, got["snaps"][pid][col])
             for pid, row in want["snaps"].items() for col, v in row.items() if got["snaps"][pid][col] != v}
    assert diffs == {}, f"{where}: el snapshot de ML cambió respecto de origin/main"
    assert {r["price_basis"] for r in got["snaps"].values()} == {"ml"}, f"{where}: price_basis no es ml"
    got_run = dict(got["run"], llm_calls=got["run"]["llm_calls"] - stores_llm_calls)
    run_diffs = {c: (v, got_run[c]) for c, v in want["run"].items() if got_run[c] != v}
    assert run_diffs == {}, f"{where}: los contadores de la corrida cambiaron"
    assert set(got["run"]) - set(want["run"]) <= ADDED_BY_THIS_BRANCH
    assert got["judge_used_ml"] == want["judge_used_ml"], f"{where}: llamadas del juez de ML"
    if "judge_calls_ml" in want:
        assert got["judge_calls_ml"] == want["judge_calls_ml"], f"{where}: a quién le preguntó el juez de ML"


def test_the_golden_is_the_one_of_origin_main_and_has_every_variant():
    assert set(GOLDEN) == set(qw.VARIANTS)
    # el mundo ejercita las cuatro situaciones de color y los dos orígenes
    base = GOLDEN["base_spec1"]["snaps"]
    assert {s["color"] for s in base.values()} == {"verde", "amarillo", "rojo", "sin_dato"}
    assert {s["match_origin"] for s in base.values()} >= {"api", "web"}
    assert GOLDEN["juez_cupo_de_sobra"]["judge_used_ml"] == 3 and GOLDEN["juez_cupo_justo"]["judge_used_ml"] == 3
    assert GOLDEN["juez_cupo_corto"]["judge_used_ml"] == 1, "el cupo corto tiene que agotarse a mitad de la corrida"


# ─── 1) tiendas apagadas ─────────────────────────────────────────────────────


@pytest.mark.parametrize("name", list(qw.VARIANTS))
@pytest.mark.parametrize("how", ["filas_apagadas", "sin_filas"])
async def test_stores_off_ml_is_column_by_column_what_origin_main_gives(run_world, name, how):
    w, opts = await run_variant(name, run_world)
    fill_index()
    box = run_world[1]
    box["score"] = 0.95                                     # si se compararan, sería lo más tentador
    with Session(engine) as s:
        if how == "filas_apagadas":
            s.execute(update(MarketStore).values(enabled=False))
        else:
            s.execute(delete(StoreCatalogItem))
            s.execute(delete(MarketStore))
        s.commit()
    await price_monitor.run_price_monitor()
    assert_ml_equal(name, qw.dump_all(w, box["calls"]), where=f"{name}/{how}")
    with Session(engine) as s:
        assert s.exec(select(StoreMatch)).all() == []
    assert daily_budget.used_today(market_judge.STORES_LLM_COUNTER_KEY) == 0


# ─── 2) prendidas y contando, sin un idéntico de tienda que valga ────────────

NOTHING_COUNTS = {
    "indice_vacio": dict(fill=False, score=0.95),
    "solo_diferentes": dict(fill=True, score=0.20),
    "identicos_agotados": dict(fill=True, score=0.95, stock=0),
    "precio_dudoso": dict(fill=True, score=0.95, doubtful=True),
    "precio_10_veces_menor": dict(fill=True, score=0.95, price_factor=0.05),
    "precio_10_veces_mayor": dict(fill=True, score=0.95, price_factor=40.0),
}


@pytest.mark.parametrize("name", ["base_spec1", "base_spec0", "include_disabled", "con_feedback", "umbrales_otros",
                                  "presupuesto_ml_corto"])
@pytest.mark.parametrize("situation", list(NOTHING_COUNTS))
async def test_stores_on_and_counting_but_without_a_valid_identical_ml_is_column_by_column_the_same(run_world, name, situation):
    cfg = dict(NOTHING_COUNTS[situation])
    w, opts = await run_variant(name, run_world)
    box = run_world[1]
    box["score"] = cfg.pop("score")
    if cfg.pop("fill"):
        fill_index(**cfg)
    await price_monitor.run_price_monitor()
    assert_ml_equal(name, qw.dump_all(w, box["calls"]), where=f"{name}/{situation}")
    with Session(engine) as s:
        n = len(s.exec(select(StoreMatch)).all())
    assert (n == 0) == (situation == "indice_vacio"), "el índice vacío no compara nada; los demás, sí"


@pytest.mark.parametrize("name", ["base_spec1", "base_spec0"])
async def test_stores_on_with_identicals_that_count_only_the_color_of_products_with_a_store_identical_moves(run_world, name):
    """El contraste del caso anterior: con idénticos que SÍ valen, las columnas de ML siguen intactas y solo cambian el
    color, la ganancia y price_basis de los productos que tienen un idéntico de tienda (los demás, ni un bit)."""
    w, opts = await run_variant(name, run_world)
    box = run_world[1]
    box["score"] = 0.95
    fill_index(price_factor=1.5)
    await price_monitor.run_price_monitor()
    got = qw.dump_all(w, box["calls"])
    want = GOLDEN[name]
    ml_cols_moved = {(pid, col) for pid, row in want["snaps"].items() for col, v in row.items()
                     if col not in ("color", "est_margin_pct", "estimated_color", "estimated_margin_pct",
                                    "estimated_median_cents", "estimated_listing_count", "estimated_from", "status")
                     and got["snaps"][pid][col] != v}
    assert ml_cols_moved == set(), f"las columnas ml_* / match_* no se tocan nunca: {sorted(ml_cols_moved)}"
    moved = {pid for pid, row in want["snaps"].items() if got["snaps"][pid]["color"] != row["color"]
             or got["snaps"][pid]["est_margin_pct"] != row["est_margin_pct"]}
    with_store_basis = {pid for pid, r in got["snaps"].items() if r["price_basis"] != "ml"}
    assert moved <= with_store_basis, "cambió el color de un producto que no usa precios de tienda"
    assert with_store_basis, "el mundo no ejercitó el color por tienda: el test no probaría nada"


# ─── 3) el juez: cupo justo, ML no pierde llamadas ───────────────────────────


COLOR_DERIVED = {"color", "est_margin_pct", "estimated_color", "estimated_margin_pct", "estimated_median_cents",
                 "estimated_listing_count", "estimated_from", "price_basis"}


@pytest.mark.parametrize("affect_color", [0, 1])
@pytest.mark.parametrize("stores_cap", [500, 1, 0])
@pytest.mark.parametrize("name", ["juez_cupo_de_sobra", "juez_cupo_justo", "juez_cupo_corto", "juez_sin_specs"])
@pytest.mark.parametrize("score", [0.50, 0.95])
async def test_the_judge_of_ml_loses_no_calls_whatever_the_stores_judge_does(run_world, name, stores_cap, score, affect_color):
    """Con `pm_stores_affect_color=0` TODO queda igual que en origin/main. Con 1, el color y el estimado pueden moverse
    (es la decisión de Nico) pero las columnas de ML (mediana, mínimo, publicaciones, listas, motivo, fuente) y las
    llamadas del juez de ML siguen siendo las de origin/main."""
    w, opts = await run_variant(name, run_world, stores_judge_cap=stores_cap)
    runtime.set_value("pm_stores_affect_color", affect_color)
    box = run_world[1]
    box["score"] = score                                    # 0.50 = banda ambigua: las tiendas le preguntan al juez
    fill_index()
    await price_monitor.run_price_monitor()
    got = qw.dump_all(w, box["calls"])
    where = f"{name}/tope tiendas {stores_cap}/foto {score}/color {affect_color}"
    store_calls = [n for n, k in box["calls"] if k == market_judge.STORES_LLM_COUNTER_KEY]
    if affect_color == 0:
        assert_ml_equal(name, got, where=where, stores_llm_calls=len(store_calls))
    else:
        want = GOLDEN[name]
        assert got["ml_calls"] == want["ml_calls"] and got["web_calls"] == want["web_calls"], where
        assert got["judge_used_ml"] == want["judge_used_ml"] and got["judge_calls_ml"] == want["judge_calls_ml"], where
        moved = {(pid, col) for pid, row in want["snaps"].items() for col, v in row.items()
                 if col not in COLOR_DERIVED and got["snaps"][pid][col] != v}
        assert moved == set(), f"{where}: columnas de ML que se movieron: {sorted(moved)[:6]}"
    used = daily_budget.used_today(market_judge.STORES_LLM_COUNTER_KEY)
    assert used == len(store_calls) <= stores_cap
    if score == 0.50 and stores_cap == 500:
        assert store_calls, "las tiendas tenían que consultar a su juez en la banda ambigua"
    if stores_cap == 0:
        assert store_calls == [] and used == 0


async def test_with_the_ml_judge_off_the_stores_do_not_use_theirs_even_with_a_cap(run_world):
    w, opts = await run_variant("base_spec1", run_world, stores_judge_cap=500)
    box = run_world[1]
    box["score"] = 0.50
    qw.install_judge(box["monkeypatch"], box["calls"])
    runtime.set_value("pm_vision_max_calls", 0)
    fill_index()
    await price_monitor.run_price_monitor()
    assert box["calls"] == [] and daily_budget.used_today(market_judge.STORES_LLM_COUNTER_KEY) == 0
    assert_ml_equal("base_spec1", qw.dump_all(w, box["calls"]))


# ─── 4) lo que el dashboard recibe de ML: la API, clave por clave ────────────

API_GOLDEN = json.loads((Path(__file__).parent / "golden" / "semaforo_origin_main_77645f9_api_qa2.json").read_text())
NEW_ITEM_KEYS = {"discarded", "cells", "stores", "cheapest_outside", "price_basis", "ml_variant", "web_via", "unmeasurable",
                 "data_at", "review_flag", "recalc", "sin_competencia"}
NEW_LIST_KEYS = {"sources", "stores_affect_color", "para_confirmar", "descartados"}
# failures / skipped / cut: dentro de `llm`, lo que el juez no contestó o no consultó (fix/semaforo-sin-dato).
NEW_RUN_KEYS = {"sources", "variants", "oficina", "failures", "skipped", "cut"}
NEW_SUMMARY_KEYS = {"stores", "stores_affect_color", "oficina"}


def _norm(value, keep_ids: bool = False):
    """Saca los ids que asigna la base (de snapshot y de corrida): dependen de lo que hubiera antes en la tabla."""
    if isinstance(value, dict):
        return {k: _norm(v, keep_ids or k == "product") for k, v in value.items()
                if keep_ids or k not in ("id", "run_id", "snapshot_id")}
    if isinstance(value, list):
        return [_norm(v, keep_ids) for v in value]
    return value


def _assert_old_keys_equal(old, new, path: str, allowed_new: set[str], deep: bool = False) -> None:
    if isinstance(old, dict):
        assert isinstance(new, dict), path
        missing = set(old) - set(new)
        assert not missing, f"{path}: la API dejó de servir {sorted(missing)}"
        for k, v in old.items():
            _assert_old_keys_equal(v, new[k], f"{path}.{k}", allowed_new if deep else set(), deep)
        extra = set(new) - set(old) - allowed_new
        assert not extra, f"{path}: claves nuevas no previstas {sorted(extra)}"
    elif isinstance(old, list):
        assert isinstance(new, list) and len(new) == len(old), f"{path}: largo {len(old)} -> {len(new)}"
        for i, (a, b) in enumerate(zip(old, new)):
            _assert_old_keys_equal(a, b, f"{path}[{i}]", allowed_new, deep)
    else:
        assert new == old, f"{path}: {old!r} -> {new!r}"


@pytest.mark.parametrize("name", ["base_spec1", "include_disabled", "con_feedback", "juez_cupo_de_sobra"])
@pytest.mark.parametrize("stores", ["apagadas", "prendidas_sin_identicos"])
async def test_the_dashboard_api_serves_every_old_key_with_the_same_value_stores_only_add_keys(run_world, client, name, stores):
    w, opts = await run_variant(name, run_world)
    box = run_world[1]
    if stores == "apagadas":
        with Session(engine) as s:
            s.execute(update(MarketStore).values(enabled=False))
            s.commit()
    else:
        fill_index()
        box["score"] = 0.20
    await price_monitor.run_price_monitor()
    want = API_GOLDEN[name]
    for path, old in want.items():
        r = client.get(path)
        assert r.status_code == old["status"] == 200, path
        # «No medible» aparte de «Sin dato» es buscado (ver tests/no_medible_compat.py): se deshace solo eso.
        new = _norm(qw._strip_times(get_as_origin_main(client, path)))
        old = {**old, "body": _norm(old["body"])}
        if path.endswith("/runs"):
            _assert_old_keys_equal(old["body"], new, path, NEW_RUN_KEYS, deep=True)
        elif path.endswith("/summary"):
            _assert_old_keys_equal(old["body"], new, path, NEW_SUMMARY_KEYS | NEW_RUN_KEYS, deep=True)
        elif "/snapshots" in path:
            # los items traen claves nuevas; el resto del cuerpo, las de la lista
            assert set(new) - set(old["body"]) <= NEW_LIST_KEYS, path
            for key, value in old["body"].items():
                if key == "items":
                    for i, (a, b) in enumerate(zip(value, new["items"])):
                        _assert_old_keys_equal(a, b, f"{path}.items[{i}]", NEW_ITEM_KEYS)
                    assert len(value) == len(new["items"]), path
                else:
                    _assert_old_keys_equal(value, new[key], f"{path}.{key}", set())
        else:
            _assert_old_keys_equal(old["body"], new, path, {"price_basis", "ml_variant", "web_via", "unmeasurable",
                                                             "data_at", "review_flag", "recalc", "sin_competencia"}, deep=True)
    if stores == "prendidas_sin_identicos":
        items = client.get("/api/price-monitor/snapshots?page_size=200").json()["items"]
        assert all(i["price_basis"] == "ml" for i in items) and any(i["stores"] for i in items)
