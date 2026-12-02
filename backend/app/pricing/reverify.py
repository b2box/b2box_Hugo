"""«Reverificar» del semáforo: buscar YA en Mercado Libre UN producto con el actor de Apify de la noche y volver a
calcular su color, sin esperar a la corrida.

Qué hace (en segundo plano, ~1-2 min):

  1. las mismas guardas que la búsqueda de la noche (apify_ml_search): prendida, token, actor de la lista blanca, build
     válido y actor con permisos LIMITADOS; reserva el producto en la cola (`oficina_ml.claim`, así la noche o la Mac no
     lo buscan a la vez) y UNA búsqueda del cupo diario `apify_meli_search_daily_max`, atómica. Saltea a propósito
     `apify_meli_search_min_days` y la exclusión de los verdes acumulados: lo pidió una persona;
  2. guarda el resultado como cualquier búsqueda de Apify (`oficina_ml.ingest`, origen `apify`) y deja la fila de
     siempre en el audit log;
  3. mide ESE producto con el camino de ML de la corrida (`price_monitor._evaluate_ml`, con el juez, las exclusiones y
     las lecciones) contra el resultado nuevo y reescribe EN EL LUGAR su último snapshot (la fila que se ve en la
     tabla): color, publicaciones, ganancia; después las tiendas de esa corrida (`store_match.reapply_color`), la marca de
     la bandeja (`review_flag`) y los contadores de la corrida. No toca Vendure ni las fichas de la bandeja.

Un clic por producto a la vez y no más de uno cada `COOLDOWN`. Nunca con la corrida del semáforo en curso.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import datetime, timedelta
from typing import Any

from sqlmodel import Session, select

from app import runtime
from app.clock import utcnow
from app.config import get_settings
from app.db.models import MarketPriceSnapshot, MlWebResult
from app.db.session import engine
from app.pricing import apify_ml_search as ams
from app.pricing import daily_budget, descartes, market_query, match_feedback, oficina_ml, price_monitor, store_match
from app.pricing import price_review as pr

log = logging.getLogger(__name__)

COOLDOWN = timedelta(minutes=10)
# Reverificaciones a la vez (de todos los productos): cada una es una corrida de Apify y una medición con el juez.
MAX_INFLIGHT = 2
# Cupo propio de los clics (día UTC, como el de la noche); runtime `pm_reverify_daily_max`.
COUNTER_KEY = "reverify_daily"
# Cuánto se recuerda el resultado de una reverificación para mostrarlo en la tabla.
KEEP_STATE = timedelta(hours=2)
# Columnas del snapshot que la reverificación NO pisa: la fila sigue siendo de su corrida, y el color anterior es el de
# la corrida anterior.
_KEEP_COLUMNS = frozenset({"id", "run_id", "prev_color"})

# shortcut: estado en memoria (un solo proceso de uvicorn); si se reinicia, se pierde el enfriamiento y el último
# resultado. Pasarlo a la base si el backend corre con varios workers.
_inflight: set[str] = set()
_state: dict[str, dict[str, Any]] = {}


class ReverifyError(Exception):
    """Por qué no se pudo reverificar (el texto va tal cual a la pantalla)."""


def latest_snapshot(s: Session, product_id: str) -> MarketPriceSnapshot | None:
    return s.exec(select(MarketPriceSnapshot).where(MarketPriceSnapshot.product_id == product_id)
                  .order_by(MarketPriceSnapshot.id.desc()).limit(1)).first()  # type: ignore[union-attr]


def blocker_now(product_id: str, now: datetime | None = None) -> tuple[int, str] | None:
    """Lo que se mira en memoria, sin base: ya en curso o en el enfriamiento."""
    now = now or utcnow()
    if product_id in _inflight:
        return 409, "Ya se está verificando."
    if len(_inflight) >= MAX_INFLIGHT:
        return 429, "Hay reverificaciones en curso: probá en un par de minutos."
    started = (_state.get(product_id) or {}).get("started")
    if started is not None and now - started < COOLDOWN:
        wait = max(1, round((COOLDOWN - (now - started)).total_seconds() / 60))
        return 429, f"Se verificó hace menos de {int(COOLDOWN.total_seconds() // 60)} min. Probá en {wait} min."
    return None


def blocker(product_id: str, now: datetime | None = None) -> tuple[int, str] | None:
    """Por qué no se puede reverificar ahora (status HTTP, mensaje), o None. No gasta nada."""
    found = blocker_now(product_id, now)
    if found is not None:
        return found
    reason = ams.disabled_reason()
    if reason:
        return 409, f"La búsqueda con Apify no puede correr: {reason}."
    if price_monitor.price_monitor_lock.locked() or price_monitor.has_unfinished_run():
        return 409, "Hay una corrida del semáforo en curso: probá cuando termine."
    if descartes.is_discarded(product_id):
        return 409, "Está descartado: primero «Volver a medir»."
    with Session(engine) as s:
        if latest_snapshot(s, product_id) is None:
            return 404, "El semáforo nunca midió este producto."
    own, own_used = daily_max(), daily_budget.used_today(COUNTER_KEY)
    if own_used >= own:
        return 429, f"Se llegó al tope de «Reverificar» de hoy ({own_used} de {own}). Se renueva a las 00:00 UTC."
    budget = ams.daily_max()
    used = daily_budget.used_today(ams.COUNTER_KEY)
    if used >= budget:
        return 429, f"Sin cupo de Apify hoy ({used} de {budget} búsquedas). Se renueva a las 00:00 UTC."
    return None


def daily_max() -> int:
    return max(0, int(runtime.get("pm_reverify_daily_max") or 0))


def start(product_id: str, actor: str) -> asyncio.Task:
    """Marca el producto como en curso y lanza la reverificación. Llamar justo después de `blocker_now`, sin un await en
    el medio: así dos clics no pagan dos búsquedas."""
    _inflight.add(product_id)
    _state[product_id] = {"status": "running", "started": utcnow(), "by": actor}
    return asyncio.create_task(_run(product_id, actor))


def states(now: datetime | None = None, *, with_actor: bool = True) -> dict[str, dict[str, Any]]:
    """Lo que la tabla muestra: las reverificaciones en curso y las de las últimas horas. Quién la pidió, solo con
    `with_actor` (a un administrador)."""
    now = now or utcnow()
    for pid in [p for p, st in _state.items() if now - st["started"] > KEEP_STATE and p not in _inflight]:
        _state.pop(pid, None)
    return {pid: {**{k: v for k, v in st.items() if with_actor or k != "by"}, "started": st["started"].isoformat() + "Z"}
            for pid, st in _state.items()}


async def _run(product_id: str, actor: str) -> None:
    st = _state[product_id]
    try:
        st.update(status="ok", **await _reverify(product_id, actor))
    except ReverifyError as exc:
        st.update(status="error", reason=str(exc))
    except Exception as exc:  # noqa: BLE001
        log.warning("reverificar %s: se cortó (%s)", product_id, type(exc).__name__)
        st.update(status="error", reason=f"error inesperado ({type(exc).__name__})")
    finally:
        _inflight.discard(product_id)
    log.info("reverificar %s (%s): %s %s", product_id, actor, st["status"], st.get("reason") or st.get("color") or "")


def _query(product_id: str) -> str:
    """La consulta de la noche: la que le ganó el precio si hoy tiene precio de la web; si no, la primera variante."""
    variants = market_query.clamp_variants(runtime.get("pm_ml_query_variants"))
    with Session(engine) as s:
        snap = latest_snapshot(s, product_id)
        last_ok = s.exec(select(MlWebResult.query).where(MlWebResult.product_id == product_id,
                                                          MlWebResult.status == oficina_ml.ST_OK)
                         .order_by(MlWebResult.fetched_at.desc()).limit(1)).first()  # type: ignore[union-attr]
    if snap is None:
        return ""
    if snap.ml_status == price_monitor.OK and snap.match_origin == oficina_ml.ORIGIN_OFICINA and last_ok:
        return last_ok
    plan = market_query.query_variants(snap.product_name or "", variants)
    return plan[0] if plan else ""


async def _search(product_id: str, actor: str) -> ams.SearchOutcome:
    """UNA búsqueda paga, con las guardas y el cupo de la noche. Guarda el resultado y la fila del audit log."""
    query = await asyncio.to_thread(_query, product_id)
    if not query:
        raise ReverifyError("El producto no tiene nombre para buscar.")
    s = get_settings()
    actor_id, build = ams._actor(), ams._build() or ""
    headers = {"Authorization": f"Bearer {s.apify_token.strip()}", "Accept": "application/json"}
    claimer = f"reverif-{secrets.token_hex(3)}"
    http = ams._new_client(ams._POLL_WAIT_S + 15.0)
    try:
        refusal = ams.permission_refusal(await ams._actor_permission(http, actor_id, headers))
        if refusal:
            raise ReverifyError(f"No se buscó: {refusal}.")
        if not await asyncio.to_thread(oficina_ml.claim, [product_id], claimer, ams._CLAIM_LEASE,
                                       take_stale_oficina=True):
            raise ReverifyError("Lo está buscando la búsqueda de la noche: probá en un rato.")
        if await asyncio.to_thread(daily_budget.reserve_up_to, COUNTER_KEY, daily_max(), 1) < 1:
            raise ReverifyError("Se llegó al tope de «Reverificar» de hoy. Se renueva a las 00:00 UTC.")
        # shortcut: si después no alcanza el cupo de la noche, el del botón ya reservado no se devuelve (daily_budget
        # no tiene devolución); a lo sumo se pierde un clic del tope propio.
        if await asyncio.to_thread(daily_budget.reserve_up_to, ams.COUNTER_KEY, ams.daily_max(), 1) < 1:
            raise ReverifyError("Sin cupo de Apify hoy. Se renueva a las 00:00 UTC.")
        report = ams.RunReport()
        try:
            out = await ams.search_one(http, product_id, query, actor=actor_id, build=build, headers=headers,
                                       timeout_s=int(s.apify_meli_search_timeout_s), limit=oficina_ml._max_candidates())
            await asyncio.to_thread(ams._store, [out], report)
            report.status, report.reason = ("ok" if out.status != "error" else "error"), f"producto {product_id}"
        except Exception as exc:
            # El cupo ya se reservó: la búsqueda queda en el audit log aunque algo reviente después (gasto para arriba).
            report.status, report.reason = "error", f"producto {product_id}: error {type(exc).__name__}"
            report.searches = max(report.searches, 1)
            report.usd_imputado = max(report.usd_imputado, ams._WORST_USD_PER_RUN)
            raise
        finally:
            await asyncio.to_thread(ams._audit, report, f"reverificar, {actor}")
        return out
    finally:
        await asyncio.to_thread(oficina_ml.release, claimer)
        await http.aclose()


async def _reverify(product_id: str, actor: str) -> dict[str, Any]:
    out = await _search(product_id, actor)
    if out.status == "error":
        raise ReverifyError(f"La búsqueda en Mercado Libre falló: {out.reason}.")
    # La búsqueda tarda 1-2 min: si mientras tanto arrancó la corrida, no se pisa su snapshot (ya usa lo buscado).
    if await asyncio.to_thread(_run_in_progress):
        raise ReverifyError(_RUN_STARTED)
    snap = await _measure(product_id)
    return {"color": snap["color"], "ml_status": snap["ml_status"], "match_state": snap.get("match_state"),
            "results": len(out.candidates), "snapshot_id": snap["id"]}


_RUN_STARTED = ("La búsqueda quedó guardada, pero arrancó la corrida del semáforo: el color nuevo lo pone esa corrida.")


def _run_in_progress() -> bool:
    return price_monitor.price_monitor_lock.locked() or price_monitor.has_unfinished_run()


async def _measure(product_id: str) -> dict[str, Any]:
    """El camino de ML de la corrida para ESTE producto contra lo recién buscado, guardado en su último snapshot."""
    from app.dedup import catalog_index
    from app.vendure.client import VendureClient

    product = await VendureClient().get_product_priced(product_id)
    if product is None:
        raise ReverifyError("El producto ya no existe en Vendure.")
    with Session(engine) as s:
        target = latest_snapshot(s, product_id)
    if target is None or target.id is None:
        raise ReverifyError("El semáforo nunca midió este producto.")
    fresh = (await asyncio.to_thread(oficina_ml.load_fresh)).get(product_id)
    excluded = await asyncio.to_thread(match_feedback.load_excluded)
    promoted = await asyncio.to_thread(match_feedback.load_promoted)
    lessons = await asyncio.to_thread(match_feedback.load_lessons)
    await catalog_index.ensure_index()
    budget = await asyncio.to_thread(price_monitor.ml_budget_status)
    async with price_monitor.MlMarket(budget=int(budget["budget"])) as ml:
        ctx = price_monitor._context(int(target.run_id), ml, None, excluded, promoted)
        ctx.oficina = {product_id: fresh} if fresh is not None else {}
        ctx.lessons = lessons
        try:
            snap = await price_monitor._evaluate_ml(ctx, product)
        finally:
            await price_monitor._close_judge_client(ctx)
    if snap.ml_status == price_monitor.SKIPPED:
        raise ReverifyError("La búsqueda quedó guardada, pero ahora no se pudo comparar (el índice de fotos no está "
                            "listo): la usa la corrida de la noche.")
    return await asyncio.to_thread(_save, int(target.id), snap)


def _save(snapshot_id: int, new: MarketPriceSnapshot) -> dict[str, Any]:
    """Reescribe el snapshot en el lugar, con las tiendas de su corrida, la marca de la bandeja y los contadores, en UNA
    transacción."""
    if _run_in_progress():                       # pudo arrancar mientras se medía (el juez tarda)
        raise ReverifyError(_RUN_STARTED)
    with Session(engine) as s:
        row = s.get(MarketPriceSnapshot, snapshot_id)
        if row is None:
            raise ReverifyError("El snapshot cambió mientras se verificaba: probá de nuevo.")
        for name in MarketPriceSnapshot.model_fields:
            if name not in _KEEP_COLUMNS:
                setattr(row, name, getattr(new, name))
        store_match.reapply_color(s, row)
        row.review_flag = pr.evaluate_firm(row, pr.ReviewParams.from_runtime()).flag
        s.add(row)
        price_monitor.recount_run(s, row.run_id)
        s.commit()
        s.refresh(row)
        return price_monitor.snapshot_to_dict(row)


def reset_for_tests() -> None:
    _inflight.clear()
    _state.clear()
