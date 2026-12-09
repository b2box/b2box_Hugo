"""Endpoints del semáforo de precios (dashboard, sesión por cookie).

POST /api/price-monitor/run                    → dispara una corrida a mano
GET  /api/price-monitor/runs                   → últimas corridas
GET  /api/price-monitor/snapshots              → tabla paginada (run_id, color, q, enabled,
                                                  match, origin, source, igual_in, discarded)
GET  /api/price-monitor/products/{id}/history  → tendencia de un producto
GET  /api/price-monitor/summary                → tarjeta de Salud
POST /api/price-monitor/snapshots/{id}/not-same → "No es el mismo" / "No tiene nada que ver": saca
                                                  una publicación (con motivo), recalcula el
                                                  snapshot, la excluye y le enseña al juez
POST /api/price-monitor/snapshots/{id}/same     → "Es el mismo": promueve un similar o diferente
                                                  a idéntico (recalcula el color real)
DELETE /api/price-monitor/products/{id}/not-same/{ml_id} → vuelve a considerarla (también
                                                  /products/{id}/feedback/{ml_id}: sirve para las dos marcas)
POST /api/price-monitor/products/{id}/discard   → «Descartar» (motivo opcional): fuera del semáforo, de la cola de ML
                                                  y de toda activación automática (DELETE = «Volver a medir»)
POST /api/price-monitor/products/{id}/reverify  → (admin) «Reverificar»: UNA búsqueda de ML con Apify ya y el color
                                                  de ese producto recalculado (GET /reverify = cómo va)
POST /api/price-monitor/gate/apply-now          → (admin) el portón ya, con la última corrida: activa los verdes
                                                  firmes y apaga los rojos firmes publicados (sin esperar la racha)
GET  /api/price-monitor/measures                → revisión de medidas (producto / caja / master) con IA
GET  /api/price-monitor/measures/summary        → cuántos ok / dudoso / mal / sin medidas
POST /api/price-monitor/measures/run            → (admin) revisa ya los deshabilitados que faltan

Viven bajo /api/ → el middleware de auth exige sesión del dashboard.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, not_, or_
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, func, select

from app import auth, runtime
from app.clock import utcnow
from app.db.models import MarketPriceSnapshot, PriceMonitorRun, SemaforoDescarte
from app.db.session import get_session
from app.pricing import descartes, market_match, match_feedback, price_monitor, price_review, reverify, store_match
from app.pricing.market_ml import ml_budget_status
from app.pricing.market_ml_web import clean_line
from app.pricing.semaforo import COLORS, NO_MEDIBLE, SIN_DATO

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/price-monitor", tags=["price-monitor"])

PAGE_SIZE_DEFAULT = 25
PAGE_SIZE_MAX = 200
# Topes de los parámetros numéricos: un entero enorme no puede llegar a la DB
# (OFFSET / id fuera de rango → 500 en Postgres). 10.000 páginas de 200 cubren
# de sobra cualquier corrida.
PAGE_MAX = 10_000
DB_INT_MAX = 2**31 - 1
PRODUCT_ID_MAX_LEN = 64
STATUSES = ("ok", "no_data", "failed", "skipped")
# enabled=: qué productos de Vendure se ven. match=: qué hay de parecido en ML.
# origin=: de dónde salió el precio.
ENABLED_FILTERS = ("enabled", "disabled", "all")
# Qué devolvió ML: igual (tiene idéntico) | similar (tiene similares) | solo_similar |
# diferente (tiene diferentes) | solo_diferente | ninguno (sin resultados) |
# para_confirmar (sin dato con un similar que vale la pena que mire una persona).
MATCH_FILTERS = ("igual", "similar", "solo_similar", "diferente", "solo_diferente", "ninguno", "para_confirmar")
# "Para confirmar": nombre casi igual con foto que no llegó al umbral, o un similar
# que el juez no llegó a mirar. Medido el 02-nov: ~110 de los 383 sin dato con similares.
# shortcut: los scores son el máximo del snapshot (también de los diferentes; una corrección los
# recalcula sin lo que sacó una persona); mirar por publicación si un diferente lo deja en la lista.
TO_CONFIRM_NAME_MIN = 0.8
TO_CONFIRM_IMAGE_MIN = 0.5
ORIGINS = ("api", "web", "oficina")
# color=: los cuatro del semáforo y "no_medible" (sin_dato que no se puede medir: sin precio en
# Vendure, sin foto, sin nombre). "sin_dato" deja afuera a los no medibles.
# verificado: ya pasó por el semáforo con dato (verde, amarillo o rojo); lo que falta es sin dato / no medible.
VERIFICADO = "verificado"
COLOR_FILTERS = (*COLORS, NO_MEDIBLE, VERIFICADO)
# Color estimado por similares: uno concreto o cualquiera.
ESTIMATED_FILTERS = ("verde", "amarillo", "rojo", "any")
# review=: lo que decidió la bandeja de Pao para los rojos: firme | dudoso | dudoso:<motivo>.
_REVIEW_RE = re.compile(r"^(firme|dudoso(:[a-z_]{1,24})?)$")

# El event loop solo guarda referencias débiles a las tasks: sin esto, una
# corrida de horas disparada a mano podría ser recolectada a mitad de camino.
_background: set[asyncio.Task] = set()


def _manual_run_blocker(session: Session) -> tuple[int, str, int | None] | None:
    """Por qué no se puede disparar a mano ahora, o None si se puede.
    (status HTTP, mensaje, segundos para reintentar)."""
    if price_monitor.price_monitor_lock.locked():
        return 409, "Ya hay una corrida del semáforo en curso.", None
    budget = ml_budget_status()
    if int(runtime.get("pm_ml_api_enabled")) and budget["remaining"] <= 0:
        return 429, (f"Sin cupo de Mercado Libre hoy ({budget['used']} de {budget['budget']} "
                     "requests). Se renueva a las 00:00 UTC."), None
    cooldown_min = int(runtime.get("pm_manual_cooldown_min") or 0)
    last_start = session.exec(
        select(PriceMonitorRun.started_at)
        .order_by(PriceMonitorRun.started_at.desc())  # type: ignore[union-attr]
        .limit(1)
    ).first()
    if cooldown_min > 0 and last_start is not None:
        wait_s = int(cooldown_min * 60 - (utcnow() - last_start).total_seconds())
        if wait_s > 0:
            return 429, (f"La última corrida arrancó hace menos de {cooldown_min} min. "
                         f"Probá de nuevo en {max(1, round(wait_s / 60))} min."), wait_s
    return None


@router.post("/run", status_code=202)
async def run_now(session: Session = Depends(get_session)) -> dict[str, Any]:
    """Dispara una corrida en background (no toca Vendure, en ningún modo).
    409 si ya hay una en curso; 429 si no hay cupo de ML o si la última
    arrancó hace menos de `pm_manual_cooldown_min`."""
    from app.scheduler import jobs  # import tardío: jobs arrastra todo el scheduler

    blocker = _manual_run_blocker(session)
    if blocker is not None:
        status, detail, retry_after = blocker
        headers = {"Retry-After": str(retry_after)} if retry_after else None
        raise HTTPException(status, detail, headers=headers)
    task = asyncio.create_task(jobs.price_monitor(trigger="manual"))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return {"status": "scheduled", "mode": price_review.mode_label(int(runtime.get("pm_mode") or 0))}


@router.get("/summary")
async def summary() -> dict[str, Any]:
    return price_monitor.summary()


@router.get("/coverage")
async def coverage_summary() -> dict[str, Any]:
    """Cobertura del semáforo sobre el catálogo ACTIVO: cuántos activos, cuántos medidos (medición vigente), cuántos
    verdes / amarillos / rojos / sin dato / no medibles, rojos firmes y los que faltan medir. Solo lectura. Los activos salen
    del caché del catálogo de Vendure (el mismo de /verify), solo los de las secciones que mide el semáforo
    (pricing/secciones.py); si no se puede leer, de la última medición."""
    from app.pricing import coverage, secciones
    from app.vendure import catalog as vendure_catalog

    try:
        products = await vendure_catalog.get_catalog()
        allowed = await secciones.allowed_product_ids()
        active: set[str] | None = {p.id for p in products if p.enabled and (allowed is None or p.id in allowed)}
    except Exception:  # noqa: BLE001
        active = None
    return await asyncio.to_thread(coverage.summary, active)


@router.get("/runs")
async def list_runs(
    limit: int = Query(20, ge=1, le=200),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    rows = session.exec(
        select(PriceMonitorRun)
        .order_by(PriceMonitorRun.started_at.desc())  # type: ignore[union-attr]
        .limit(limit)
    ).all()
    return {"items": [price_monitor.run_to_dict(r) for r in rows]}


def _latest_run_id(session: Session) -> int | None:
    """La última corrida con snapshots: terminada si la hay, si no la que está
    corriendo (para ver cómo va)."""
    finished = session.exec(
        select(PriceMonitorRun.id)
        .where(PriceMonitorRun.status != price_monitor.RUN_RUNNING)
        .order_by(PriceMonitorRun.started_at.desc())  # type: ignore[union-attr]
        .limit(1)
    ).first()
    if finished is not None:
        return int(finished)
    any_run = session.exec(
        select(PriceMonitorRun.id)
        .order_by(PriceMonitorRun.started_at.desc())  # type: ignore[union-attr]
        .limit(1)
    ).first()
    return int(any_run) if any_run is not None else None


def _has_igual() -> Any:
    """Tiene al menos una publicación idéntica (con precio o sin precio que cuente)."""
    # match_state puede ser NULL (filas viejas): sin el is_not, NOT(NULL) dejaría
    # esas filas fuera de "no tiene idéntico".
    return or_(MarketPriceSnapshot.ml_status == "ok",
               and_(MarketPriceSnapshot.match_state.is_not(None),  # type: ignore[union-attr]
                    MarketPriceSnapshot.match_state == "igual_sin_precio"))


def _match_condition(match: str) -> list[Any]:
    """Condiciones SQL de cada estado de `match`."""
    no_igual = not_(_has_igual())
    if match == "igual":
        return [_has_igual()]
    if match == "similar":
        return [MarketPriceSnapshot.similar_count > 0]
    if match == "solo_similar":
        return [no_igual, MarketPriceSnapshot.similar_count > 0]
    if match == "diferente":
        return [MarketPriceSnapshot.other_count > 0]
    if match == "solo_diferente":
        return [no_igual, MarketPriceSnapshot.similar_count == 0, MarketPriceSnapshot.other_count > 0]
    if match == "para_confirmar":
        return [no_igual, MarketPriceSnapshot.similar_count > 0, MarketPriceSnapshot.color == SIN_DATO, MarketPriceSnapshot.unmeasurable.is_(None),  # type: ignore[union-attr]
                or_(and_(MarketPriceSnapshot.name_score_max >= TO_CONFIRM_NAME_MIN,  # type: ignore[operator]
                         MarketPriceSnapshot.image_score_max >= TO_CONFIRM_IMAGE_MIN),  # type: ignore[operator]
                    # similar_listings es JSON en texto: el valor entre comillas no choca con un título.
                    MarketPriceSnapshot.similar_listings.like(f'%"{market_match.SOURCE_UNCONFIRMED}"%'))]  # type: ignore[union-attr]
    # ninguno: ML no devolvió nada (no es lo mismo que fallar: eso es failed/skipped)
    return [MarketPriceSnapshot.ml_status == "no_data", no_igual,
            MarketPriceSnapshot.similar_count == 0, MarketPriceSnapshot.other_count == 0]


def _no_competition() -> Any:
    """SQL de `price_monitor.no_competition`: buscado en ML, sin idéntico ni parecido → verde «sin competencia»."""
    m = MarketPriceSnapshot
    return and_(m.color == SIN_DATO, m.ml_status == "no_data", m.unmeasurable.is_(None),  # type: ignore[union-attr]
                m.web_state == "ok", func.coalesce(m.similar_count, 0) == 0,
                m.estimated_color.is_(None),  # type: ignore[union-attr]
                m.match_state.in_((price_monitor.STATE_DIFFERENT, price_monitor.STATE_NONE)))  # type: ignore[union-attr]


def _shown_color() -> Any:
    """El color que se MUESTRA y se cuenta en los chips (pedido del usuario, dic-2026: que lo buscado no quede gris):
    el real; sin real, el estimado por los parecidos; sin parecidos, verde «sin competencia»; idéntico sin precio en ML,
    verde. El guardado no cambia."""
    m = MarketPriceSnapshot
    return case(
        (m.color != SIN_DATO, m.color),
        (m.unmeasurable.is_not(None), SIN_DATO),  # type: ignore[union-attr]
        (and_(m.ml_status != "ok", m.estimated_color.is_not(None)), m.estimated_color),  # type: ignore[union-attr]
        (_no_competition(), "verde"),
        # Idéntico en ML pero la publicación no muestra precio: también verde (pedido del usuario, 04-dic-2026).
        (and_(m.ml_status != "ok", m.match_state == price_monitor.STATE_IGUAL_NO_PRICE), "verde"),  # type: ignore[union-attr]
        else_=SIN_DATO,
    )


def _color_condition(color: str) -> list[Any]:
    """Condiciones SQL del filtro `color` (ver COLOR_FILTERS)."""
    if color == NO_MEDIBLE:
        return [MarketPriceSnapshot.color == SIN_DATO,
                MarketPriceSnapshot.unmeasurable.is_not(None)]  # type: ignore[union-attr]
    if color == SIN_DATO:
        return [_shown_color() == SIN_DATO,
                MarketPriceSnapshot.unmeasurable.is_(None)]  # type: ignore[union-attr]
    if color == VERIFICADO:
        return [MarketPriceSnapshot.color.in_(("verde", "amarillo", "rojo"))]  # type: ignore[attr-defined]
    return [_shown_color() == color]


def _scope_conditions(enabled: str, match: str | None, origin: str | None,
                      estimated: str | None = None, review: str | None = None, discarded: bool = False) -> list[Any]:
    """Condiciones SQL de enabled / match / origin / estimated / review / descartados (sin `discarded`, los descartados
    APAGADOS no se ven ni cuentan en ningún chip; con `discarded`, solo ellos). Un descartado publicado se ve como
    cualquier otro (con su marca): el semáforo lo sigue midiendo."""
    hidden = and_(MarketPriceSnapshot.product_id.in_(descartes.subquery()),  # type: ignore[union-attr]
                  MarketPriceSnapshot.product_enabled.is_(False))  # type: ignore[union-attr]
    conds: list[Any] = [hidden if discarded else not_(hidden)]
    # La marca que se ve: la del recálculo de día si lo hubo (la de la noche queda para la racha).
    flag = case((MarketPriceSnapshot.recalc_at.is_not(None), MarketPriceSnapshot.recalc_flag),  # type: ignore[union-attr]
                else_=MarketPriceSnapshot.review_flag)
    if review == "firme":
        conds.append(flag == "firme")
    elif review == "dudoso":
        conds.append(flag.like("dudoso:%"))
    elif review:
        conds.append(flag == review)
    if enabled == "enabled":
        conds.append(MarketPriceSnapshot.product_enabled.is_(True))  # type: ignore[union-attr]
    elif enabled == "disabled":
        conds.append(MarketPriceSnapshot.product_enabled.is_(False))  # type: ignore[union-attr]
    if match:
        conds.extend(_match_condition(match))
    if origin:
        conds.append(MarketPriceSnapshot.match_origin == origin)
    if estimated:
        conds.append(MarketPriceSnapshot.ml_status != "ok")
        conds.append(MarketPriceSnapshot.estimated_color.is_not(None) if estimated == "any"  # type: ignore[union-attr]
                     else MarketPriceSnapshot.estimated_color == estimated)
    return conds


_SYNC_TASKS: set[asyncio.Task] = set()


@router.get("/luis-intake")
async def list_luis_intake(
    uploaded: bool = Query(False),
    limit: int = Query(200, ge=1, le=500),
) -> dict[str, Any]:
    """Pestaña «Subidos a Vendure»: lo que mandó Luis, lo que trajo Google Lens de ML y, si ya se subió, el color."""
    from app.pricing import luis_intake
    # En segundo plano: une con Vendure lo que Paco ya subió (y crea filas de envíos viejos); se ve en el próximo refresco.
    task = asyncio.create_task(luis_intake.sync())
    _SYNC_TASKS.add(task)
    task.add_done_callback(_SYNC_TASKS.discard)
    rows = await asyncio.to_thread(luis_intake.list_rows, limit, uploaded)
    return {"items": rows}


@router.get("/snapshots")
async def list_snapshots(
    run_id: int | None = Query(None, ge=1, le=DB_INT_MAX),
    color: str | None = Query(None, max_length=16),
    status: str | None = Query(None, max_length=16),
    q: str | None = Query(None, max_length=120),
    enabled: str = Query("all", max_length=16),
    match: str | None = Query(None, max_length=16),
    origin: str | None = Query(None, max_length=8),
    estimated: str | None = Query(None, max_length=8),
    review: str | None = Query(None, max_length=40),
    source: str | None = Query(None, max_length=16),
    igual_in: str | None = Query(None, max_length=160),
    discarded: bool = Query(False),
    page: int = Query(0, ge=0, le=PAGE_MAX),
    page_size: int = Query(PAGE_SIZE_DEFAULT, ge=1, le=PAGE_SIZE_MAX),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Tabla del semáforo. Sin `run_id` muestra la última corrida.

    `color`: verde | amarillo | rojo | sin_dato (evaluados sin un idéntico con precio) |
    no_medible (no se pueden medir: sin precio en Vendure, sin foto, sin nombre, otra moneda).

    `enabled`: enabled | disabled | all (productos de Vendure). `match`: igual
    (tiene idéntico) | similar (tiene similares) | solo_similar | diferente (tiene
    diferentes) | solo_diferente | ninguno (ML no devolvió nada). `origin`: api |
    web | oficina. `estimated`: verde | amarillo | rojo | any, el color ESTIMADO por similares
    (los productos sin idéntico; no es el color real).

    Por fuente (Mercado Libre y las tiendas): `source` = "ml" o el id de una tienda (productos
    con algo de esa fuente); `igual_in` = lista separada por comas de esas mismas claves (productos
    con un idéntico en alguna de ellas)."""
    if color and color not in COLOR_FILTERS:
        raise HTTPException(400, f"color inválido: {color}")
    if status and status not in STATUSES:
        raise HTTPException(400, f"status inválido: {status}")
    if enabled not in ENABLED_FILTERS:
        raise HTTPException(400, f"enabled inválido: {enabled}")
    if match and match not in MATCH_FILTERS:
        raise HTTPException(400, f"match inválido: {match}")
    if origin and origin not in ORIGINS:
        raise HTTPException(400, f"origin inválido: {origin}")
    if estimated and estimated not in ESTIMATED_FILTERS:
        raise HTTPException(400, f"estimated inválido: {estimated}")
    if review and not _REVIEW_RE.match(review):
        raise HTTPException(400, f"review inválido: {review}")
    source_key = store_match.parse_source(source) if source else None
    if source and source_key is None:
        raise HTTPException(400, f"source inválido: {source}")
    igual_keys = [store_match.parse_source(x) for x in (igual_in or "").split(",") if x.strip()][:10]
    if any(k is None for k in igual_keys):
        raise HTTPException(400, f"igual_in inválido: {igual_in}")
    if run_id is None:
        run_id = _latest_run_id(session)
    if run_id is None:
        return {"run_id": None, "items": [], "total": 0, "page": page, "page_size": page_size,
                "has_more": False, "colors": {}, "estimated_colors": {}, "states": {}, "para_confirmar": 0,
                "descartados": 0,
                "sources": store_match.sources_meta(session)}

    base = select(MarketPriceSnapshot).where(MarketPriceSnapshot.run_id == run_id)
    count_stmt = select(func.count(MarketPriceSnapshot.id)).where(  # type: ignore[arg-type]
        MarketPriceSnapshot.run_id == run_id
    )
    # Filtros que también acotan los contadores por color (los chips de arriba).
    scope = _scope_conditions(enabled, match, origin, estimated, review, discarded)
    scope += store_match.filter_conditions(source_key, [k for k in igual_keys if k])
    for cond in scope:
        base = base.where(cond)
        count_stmt = count_stmt.where(cond)
    if color:
        for cond in _color_condition(color):
            base = base.where(cond)
            count_stmt = count_stmt.where(cond)
    if status:
        base = base.where(MarketPriceSnapshot.ml_status == status)
        count_stmt = count_stmt.where(MarketPriceSnapshot.ml_status == status)
    if q and q.strip():
        term = q.strip()
        like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        cond = (
            MarketPriceSnapshot.product_name.ilike(like, escape="\\")  # type: ignore[union-attr]
            | MarketPriceSnapshot.product_code.ilike(like, escape="\\")  # type: ignore[union-attr]
            | (MarketPriceSnapshot.product_id == term)
        )
        base = base.where(cond)
        count_stmt = count_stmt.where(cond)

    total = int(session.exec(count_stmt).one() or 0)
    # Los que tienen dato primero, peor margen arriba: es lo que hay que mirar.
    rows = session.exec(
        base.order_by(
            MarketPriceSnapshot.est_margin_pct.is_(None),  # type: ignore[union-attr]
            MarketPriceSnapshot.est_margin_pct.asc(),  # type: ignore[union-attr]
            # Después de los de color real, los de color estimado (peor margen primero).
            MarketPriceSnapshot.estimated_margin_pct.is_(None),  # type: ignore[union-attr]
            MarketPriceSnapshot.estimated_margin_pct.asc(),  # type: ignore[union-attr]
            MarketPriceSnapshot.product_name.asc(),  # type: ignore[union-attr]
        )
        .offset(page * page_size)
        .limit(page_size)
    ).all()
    shown = _shown_color()
    colors = dict(session.exec(
        select(shown, func.count(MarketPriceSnapshot.id))  # type: ignore[arg-type]
        .where(MarketPriceSnapshot.run_id == run_id, *scope)
        .group_by(shown)
    ).all())
    # "No medible" sale de "Sin dato": son sin_dato en la base, pero no hay nada que medir.
    no_medible = int(session.exec(
        select(func.count(MarketPriceSnapshot.id))  # type: ignore[arg-type]
        .where(MarketPriceSnapshot.run_id == run_id, *scope, *_color_condition(NO_MEDIBLE))
    ).one() or 0)
    colors[SIN_DATO] = int(colors.get(SIN_DATO, 0)) - no_medible
    colors[NO_MEDIBLE] = no_medible
    # Chips aparte del color real: el estimado (solo productos sin idéntico) y
    # cuántos productos hay en cada estado, con los filtros de producto y origen.
    base_scope = _scope_conditions(enabled, None, origin, None, review, discarded)
    estimated_counts = dict(session.exec(
        select(MarketPriceSnapshot.estimated_color, func.count(MarketPriceSnapshot.id))  # type: ignore[arg-type]
        .where(MarketPriceSnapshot.run_id == run_id, MarketPriceSnapshot.ml_status != "ok",
               MarketPriceSnapshot.estimated_color.is_not(None), *scope)  # type: ignore[union-attr]
        .group_by(MarketPriceSnapshot.estimated_color)
    ).all())
    states = {
        name: int(session.exec(
            select(func.count(MarketPriceSnapshot.id))  # type: ignore[arg-type]
            .where(MarketPriceSnapshot.run_id == run_id, *base_scope, *_match_condition(name))
        ).one() or 0)
        for name in ("igual", "solo_similar", "solo_diferente", "ninguno")
    }
    items = store_match.decorate_items(session, run_id, [price_monitor.snapshot_to_dict(r) for r in rows])
    if items:      # la marca de descartado va en todas las filas (también la del descartado publicado)
        marks = {d.product_id: descartes.as_dict(d) for d in session.exec(select(SemaforoDescarte).where(
            SemaforoDescarte.product_id.in_([i["product"]["id"] for i in items]))).all()}  # type: ignore[attr-defined]
        for item in items:
            item["discarded"] = marks.get(item["product"]["id"])
    return {
        "run_id": run_id,
        "items": items,
        "sources": store_match.sources_meta(session),
        "stores_affect_color": store_match.affect_color_enabled(),
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_more": (page + 1) * page_size < total,
        "colors": {c: int(colors.get(c, 0)) for c in (*COLORS, NO_MEDIBLE)},
        "estimated_colors": {c: int(estimated_counts.get(c, 0)) for c in ("verde", "amarillo", "rojo")},
        "states": states,
        "para_confirmar": int(session.exec(
            select(func.count(MarketPriceSnapshot.id))  # type: ignore[arg-type]
            .where(MarketPriceSnapshot.run_id == run_id, *base_scope, *_match_condition("para_confirmar"))
        ).one() or 0),
        # El chip «Descartados»: cuántos de esta corrida sacó una persona (con los filtros de producto y origen).
        "descartados": int(session.exec(
            select(func.count(MarketPriceSnapshot.id))  # type: ignore[arg-type]
            .where(MarketPriceSnapshot.run_id == run_id, *_scope_conditions(enabled, None, origin, None, review, True))
        ).one() or 0),
    }


@router.get("/products/{product_id}/history")
async def product_history(
    product_id: str = Path(..., min_length=1, max_length=PRODUCT_ID_MAX_LEN),
    limit: int = Query(60, ge=1, le=365),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    rows = session.exec(
        select(MarketPriceSnapshot)
        .where(MarketPriceSnapshot.product_id == product_id)
        .order_by(MarketPriceSnapshot.captured_at.desc())  # type: ignore[union-attr]
        .limit(limit)
    ).all()
    return {"product_id": product_id, "items": [price_monitor.snapshot_to_dict(r) for r in rows]}


# Las correcciones escriben con la cookie de sesión: solo desde el dashboard (CSRF, ver auth._reject_cross_site).
_CROSS_SITE = "Solo se puede hacer desde el dashboard de Hugo."


class NotSameBody(BaseModel):
    ml_id: str = Field(min_length=3, max_length=24)
    # Solo "No es el mismo" / "No tiene nada que ver": una clave de match_feedback.MOTIVES y
    # una nota de una línea. Opcionales para los clientes de antes; la pantalla siempre los manda.
    motive: str | None = Field(default=None, max_length=40)
    note: str | None = Field(default=None, max_length=1000)


def _motive(body: NotSameBody) -> tuple[str | None, str | None]:
    """El motivo y la nota, saneados (una línea, sin controles ni invisibles). 400 si la clave no
    existe, si la nota es larga, si falta con "Otro" o si viene sin motivo (no se usaría)."""
    # Sin recortar: el largo se valida acá, ya saneada.
    note = clean_line(body.note, len(body.note)) if body.note else None
    if note and len(note) > match_feedback.NOTE_MAX:
        raise HTTPException(400, f"la nota puede tener hasta {match_feedback.NOTE_MAX} caracteres")
    if body.motive is None:
        if note:
            raise HTTPException(400, "la nota va con un motivo")
        return None, None
    if body.motive not in match_feedback.MOTIVES:
        raise HTTPException(400, "motivo inválido")
    if body.motive == match_feedback.MOTIVE_OTHER and not note:
        raise HTTPException(400, "con «Otro» hay que contar el motivo en la nota")
    return body.motive, note or None


def _commit_correction(session: Session, snap: MarketPriceSnapshot, snapshot_id: int, added: bool,
                       actor: str | None = None) -> dict[str, Any]:
    """Guarda en UNA transacción la corrección, el snapshot recalculado, los
    contadores de la corrida y, si el producto deja de ser rojo, el cierre de su ficha en la
    bandeja de Pao. Si otra pestaña guardó la misma corrección en este instante
    (IntegrityError), responde "ya estaba" con lo que quedó."""
    store_match.reapply_color(session, snap)       # con las tiendas contando, el color las incluye
    review = price_review.after_correction(session, snap, actor)    # re-marca el snapshot y cierra la ficha si ya no es rojo
    session.add(snap)
    price_monitor.recount_run(session, snap.run_id)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        session.expire_all()
        fresh = session.get(MarketPriceSnapshot, snapshot_id)
        return {"snapshot": price_monitor.snapshot_to_dict(fresh), "already": True}  # type: ignore[arg-type]
    session.refresh(snap)
    out: dict[str, Any] = {"snapshot": price_monitor.snapshot_to_dict(snap), "already": not added}
    if review is not None:
        out["review"] = review
    return out


@router.post("/snapshots/{snapshot_id}/not-same")
async def not_the_same(
    body: NotSameBody,
    request: Request,
    snapshot_id: int = Path(..., ge=1, le=DB_INT_MAX),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """"No es el mismo" (idéntica) / "No tiene nada que ver" (similar): una persona dice
    que esta publicación de ML no es el producto, y por qué (`motive`, `note`). Pasa a la
    lista de diferentes del snapshot con ese motivo (nada se descarta; con "Es el mismo"
    se puede dar vuelta); si era idéntica se recalculan el color real y los contadores, si
    era similar el color estimado. Queda como diferente para ese producto en las próximas
    corridas, el juez la recibe como ejemplo de lo que no es (si tiene motivo) y se guarda
    como etiqueta (label 0) para calibrar, con quién la marcó. No toca Vendure ni el
    precio nuestro.

    La corrección, el snapshot y los contadores se guardan en UNA transacción: o
    quedan los tres o ninguno. Apretarlo dos veces (o desde dos pestañas a la vez)
    no duplica nada."""
    auth._reject_cross_site(request, _CROSS_SITE)
    if not match_feedback.valid_ml_id(body.ml_id):
        raise HTTPException(400, "ml_id inválido")
    motive, note = _motive(body)
    snap = session.get(MarketPriceSnapshot, snapshot_id)
    if snap is None:
        raise HTTPException(404, "snapshot no encontrado")
    removed = price_monitor.drop_listing(snap, body.ml_id, motive=match_feedback.MOTIVES.get(motive or ""),
                                         note=note)
    if removed is None:
        already = body.ml_id in match_feedback.load_excluded().get(snap.product_id, frozenset())
        if not already:
            raise HTTPException(404, "esa publicación no está en este snapshot")
        return {"snapshot": price_monitor.snapshot_to_dict(snap), "already": True}
    actor = auth.session_username(request.cookies.get(auth.COOKIE_NAME))
    added = match_feedback.add_feedback(
        product_id=snap.product_id, ml_id=body.ml_id, entry=removed, snapshot_id=snapshot_id,
        product_name=snap.product_name, actor=actor, label=match_feedback.LABEL_NOT_SAME,
        motive=motive, note=note, session=session,
    )
    return _commit_correction(session, snap, snapshot_id, added, actor)


@router.post("/snapshots/{snapshot_id}/same")
async def same_product(
    body: NotSameBody,
    request: Request,
    snapshot_id: int = Path(..., ge=1, le=DB_INT_MAX),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """"Es el mismo": una persona dice que esta publicación SIMILAR o DIFERENTE es
    el producto. Pasa a idéntica para ese producto: se recalculan mediana, mínimo,
    ganancia y color real contando su precio (si lo tiene), el color estimado
    desaparece, y la próxima corrida la respeta como IGUAL (label 1 en
    market_match_feedback, con quién la marcó). Misma transacción única y misma
    idempotencia que "No es el mismo"; "Deshacer" borra la marca (DELETE)."""
    auth._reject_cross_site(request, _CROSS_SITE)
    if not match_feedback.valid_ml_id(body.ml_id):
        raise HTTPException(400, "ml_id inválido")
    snap = session.get(MarketPriceSnapshot, snapshot_id)
    if snap is None:
        raise HTTPException(404, "snapshot no encontrado")
    category = price_monitor.listing_category(snap, body.ml_id)
    if category is None:
        raise HTTPException(404, "esa publicación no está en este snapshot")
    if category == "igual":
        return {"snapshot": price_monitor.snapshot_to_dict(snap), "already": True}
    promoted = price_monitor.promote_listing(snap, body.ml_id)
    actor = auth.session_username(request.cookies.get(auth.COOKIE_NAME))
    added = match_feedback.add_feedback(
        product_id=snap.product_id, ml_id=body.ml_id, entry=promoted, snapshot_id=snapshot_id,
        product_name=snap.product_name, actor=actor, label=match_feedback.LABEL_SAME, session=session,
    )
    return _commit_correction(session, snap, snapshot_id, added, actor)


@router.delete("/products/{product_id}/feedback/{ml_id}")
@router.delete("/products/{product_id}/not-same/{ml_id}")
async def undo_feedback(
    request: Request,
    product_id: str = Path(..., min_length=1, max_length=PRODUCT_ID_MAX_LEN),
    ml_id: str = Path(..., min_length=3, max_length=24),
) -> dict[str, Any]:
    """Deshacer la última marca ("No es el mismo" o "Es el mismo") de esa
    publicación para ese producto. Si la persona había cambiado de opinión vuelve a
    la marca anterior (`{"removed": false, "restored": 0|1}`); si no, borra la marca
    (`{"removed": true}`) y la próxima corrida vuelve a juzgarla sola. El snapshot de
    hoy no se reconstruye."""
    auth._reject_cross_site(request, _CROSS_SITE)
    if not match_feedback.valid_ml_id(ml_id):
        raise HTTPException(400, "ml_id inválido")
    actor = auth.session_username(request.cookies.get(auth.COOKIE_NAME))
    result = match_feedback.undo_feedback(product_id, ml_id, actor)
    if result is None:
        raise HTTPException(404, "esa publicación no estaba marcada")
    return result


# ─── Descartar / Reverificar un producto ──────────────────────────


class DiscardBody(BaseModel):
    reason: str | None = Field(default=None, max_length=descartes.REASON_MAX * 2)


def _known_product(session: Session, product_id: str) -> None:
    """404 si el semáforo nunca midió ese producto (no se descarta un id inventado)."""
    if session.exec(select(MarketPriceSnapshot.id).where(MarketPriceSnapshot.product_id == product_id)
                    .limit(1)).first() is None:
        raise HTTPException(404, "el semáforo nunca midió ese producto")


def _decider_or_admin(request: Request) -> str:
    """Descartar saca al producto de la protección del semáforo: lo decide quien decide en la bandeja, o un admin."""
    auth._reject_cross_site(request, _CROSS_SITE)
    return auth.admin_username(request) or auth.require_decider(request)


@router.post("/products/{product_id}/discard")
async def discard_product(
    request: Request,
    body: DiscardBody | None = None,
    product_id: str = Path(..., min_length=1, max_length=PRODUCT_ID_MAX_LEN),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """«Descartar»: saca el producto del semáforo (no se mide, no se busca en ML, Hugo nunca lo activa solo; ver
    pricing/descartes.py). Quienes deciden en la bandeja (PRICE_REVIEW_DECIDERS) o un administrador. Idempotente."""
    actor = _decider_or_admin(request)
    _known_product(session, product_id)
    raw = body.reason if body else None
    reason = clean_line(raw, len(raw)) if raw else None
    if reason and len(reason) > descartes.REASON_MAX:
        raise HTTPException(400, f"el motivo puede tener hasta {descartes.REASON_MAX} caracteres")
    mark, added = await asyncio.to_thread(descartes.discard, product_id, actor, reason or None)
    return {"product_id": product_id, "discarded": mark, "already": not added}


@router.delete("/products/{product_id}/discard")
async def undiscard_product(
    request: Request,
    product_id: str = Path(..., min_length=1, max_length=PRODUCT_ID_MAX_LEN),
) -> dict[str, Any]:
    """«Volver a medir»: deshace «Descartar». La próxima corrida lo vuelve a medir y a buscar como antes."""
    actor = _decider_or_admin(request)
    if not await asyncio.to_thread(descartes.undo, product_id, actor):
        raise HTTPException(404, "ese producto no estaba descartado")
    return {"product_id": product_id, "removed": True}


@router.post("/products/{product_id}/reverify", status_code=202)
async def reverify_product(
    request: Request,
    product_id: str = Path(..., min_length=1, max_length=PRODUCT_ID_MAX_LEN),
) -> dict[str, Any]:
    """«Reverificar»: UNA búsqueda de ML con Apify para este producto ya, y su color recalculado (ver pricing/reverify.py).
    Gasta del cupo diario de Apify: solo un administrador, como «Buscar ahora». 409/429 con el motivo si no se puede."""
    user = auth.require_admin(request)
    found = await asyncio.to_thread(reverify.blocker, product_id)
    # Lo que bloquea se vuelve a mirar sin await en el medio: dos clics no lanzan dos búsquedas.
    blocked = found or reverify.blocker_now(product_id)
    if blocked is not None:
        raise HTTPException(blocked[0], blocked[1])
    task = reverify.start(product_id, user)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return {"status": "scheduled", "product_id": product_id}


@router.get("/reverify")
async def reverify_status(request: Request) -> dict[str, Any]:
    """Las reverificaciones en curso y las de las últimas horas, por producto. Quién la pidió, solo a un admin."""
    return {"items": reverify.states(with_actor=auth.admin_username(request) is not None)}


# ─── Portón ya («Aplicar ahora») ──────────────────────────────────


def _last_finished_run(session: Session) -> PriceMonitorRun | None:
    return session.exec(
        select(PriceMonitorRun)
        .where(PriceMonitorRun.status.in_((price_monitor.RUN_OK, price_monitor.RUN_DEGRADED)))  # type: ignore[attr-defined]
        .order_by(PriceMonitorRun.id.desc())  # type: ignore[union-attr]
        .limit(1)
    ).first()


@router.post("/gate/apply-now", status_code=202)
async def gate_apply_now(request: Request, session: Session = Depends(get_session)) -> dict[str, Any]:
    """Corre el portón de precio YA sobre la última corrida terminada: activa los verdes firmes apagados (lo de Paco y,
    con `pm_gate_catalog_greens`, todo el catálogo; con la guarda de medidas) y apaga los rojos firmes publicados AUNQUE no
    tengan la racha de 2 noches. Mismo protocolo, mismos topes diarios y Deshacer que la noche. Solo un administrador y
    con `pm_mode = 2`."""
    from app.pricing import price_gate

    user = auth.require_admin(request)
    if not price_gate.enabled():
        raise HTTPException(409, "El portón solo corre en modo automático: poné «Modo de la bandeja» = 2.")
    if price_gate.gate_lock.locked():
        raise HTTPException(409, "El portón ya está corriendo.")
    run = _last_finished_run(session)
    if run is None or run.id is None:
        raise HTTPException(409, "Todavía no hay una corrida del semáforo terminada.")
    run_id = int(run.id)
    task = asyncio.create_task(_apply_now(run_id, user))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return {"status": "scheduled", "run_id": run_id,
            "activations_daily_max": int(runtime.get("pm_gate_activations_daily_max") or 0),
            "inactivations_daily_max": int(runtime.get("pm_gate_inactivations_daily_max") or 0)}


async def _apply_now(run_id: int, user: str) -> None:
    from app.pricing import price_gate

    counts = await price_gate.process_run(run_id, immediate_reds=True)
    log.info("portón «Aplicar ahora» (%s) sobre #%s: %s", user, run_id, counts)
    _last_apply.clear()
    _last_apply.update({"run_id": run_id, "by": user, "at": utcnow().isoformat(), "counts": counts})


# Resultado de la última «Aplicar ahora» de este proceso (para mostrarlo en el dashboard).
_last_apply: dict[str, Any] = {}


@router.get("/gate/apply-now")
async def gate_apply_now_status() -> dict[str, Any]:
    from app.pricing import price_gate

    return {"running": price_gate.gate_lock.locked(), "last": _last_apply or None}


@router.post("/apify-search/run", status_code=202)
async def apify_search_run_now(request: Request) -> dict[str, Any]:
    """Corre YA la búsqueda de ML con Apify de la noche (la cola de la oficina). Mismos topes diarios y mismo cupo que la
    noche: si hoy ya se gastó el cupo, sale sin gastar. Solo un administrador."""
    from app.pricing import apify_ml_search
    from app.scheduler import jobs  # import tardío: jobs arrastra todo el scheduler

    user = auth.require_admin(request)
    if apify_ml_search._job_lock.locked():
        raise HTTPException(409, "La búsqueda de Apify ya está corriendo.")
    task = asyncio.create_task(_apify_now(jobs, user))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return {"status": "scheduled", "daily_max": int(runtime.get("apify_meli_search_daily_max") or 0)}


async def _apify_now(jobs: Any, user: str) -> None:
    report = await jobs.apify_ml_search(trigger="manual")
    log.info("búsqueda Apify «a mano» (%s): %s", user, report.get("status"))
    _last_apify.clear()
    _last_apify.update({"by": user, "at": utcnow().isoformat(), "report": report})


# Resultado de la última búsqueda a mano de este proceso (para verla sin entrar a los logs).
_last_apify: dict[str, Any] = {}


@router.get("/apify-search/run")
async def apify_search_run_status() -> dict[str, Any]:
    from app.pricing import apify_ml_search

    return {"running": apify_ml_search._job_lock.locked(), "last": _last_apify or None}


@router.get("/gate/auto-actions")
async def gate_auto_actions(request: Request, days: int = Query(7, ge=1, le=365),
                            limit: int = Query(500, ge=1, le=2000)) -> dict[str, Any]:
    """«¿Qué prendió y qué apagó Hugo solo?»: las escrituras automáticas en Vendure (portón de precio y reactivación del
    recálculo) de los últimos `days` días, la más nueva primero: producto, cuándo, cómo quedó, por qué regla, con qué
    corrida del semáforo y si una persona lo deshizo después. Más el estado de la lista de lo que no vendemos y lo que
    anotó el piloto automático. Solo un administrador. Solo lee."""
    from app import prohibidos
    from app.pricing import auto_actions

    auth.require_admin(request)
    out = await asyncio.to_thread(auto_actions.list_auto_actions, days, limit=limit)
    out["modo"] = {"pm_mode": int(runtime.get("pm_mode") or 0), "pm_autopilot": int(runtime.get("pm_autopilot") or 0),
                   "prohibidos_gate": int(runtime.get("prohibidos_gate") or 0)}
    out["lista_prohibidos"] = prohibidos.estado(await prohibidos.lista())
    return out


@router.get("/fast-ready")
async def fast_ready_report(request: Request, days: int = Query(7, ge=1, le=90),
                            limit: int = Query(200, ge=1, le=2000)) -> dict[str, Any]:
    """La vía rápida (pricing/fast_ready.py): los productos recién subidos que Hugo midió en el momento, cuáles quedaron
    «listos para publicar», en cuánto tiempo desde el aviso de la subida (objetivo: menos de 5 minutos) y cuánto se gastó.
    Solo un administrador. Solo lee."""
    from app.pricing import fast_ready

    auth.require_admin(request)
    return await asyncio.to_thread(fast_ready.report, days, limit=limit)


# ─── Medidas con IA ───────────────────────────────────────────────

MEASURE_VERDICTS = ("ok", "dudoso", "mal", "sin_medidas", "error")


@router.get("/measures/summary")
async def measures_summary() -> dict[str, Any]:
    from app.pricing import measures_check

    out = await asyncio.to_thread(measures_check.summary)
    out["running"] = measures_check._running.locked()
    return out


@router.get("/measures")
async def measures_list(
    verdict: str | None = Query(None, max_length=12),
    enabled: str = Query("disabled", max_length=8),
    q: str | None = Query(None, max_length=120),
    page: int = Query(1, ge=1, le=PAGE_MAX),
    page_size: int = Query(PAGE_SIZE_DEFAULT, ge=1, le=PAGE_SIZE_MAX),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """La revisión de medidas por producto, lo peor primero (mal, dudoso, sin medidas, error, ok)."""
    from app.db.models import MeasuresCheck
    from app.pricing import measures_check

    if verdict is not None and verdict not in MEASURE_VERDICTS:
        raise HTTPException(400, f"verdict debe ser uno de {', '.join(MEASURE_VERDICTS)}")
    if enabled not in ENABLED_FILTERS:
        raise HTTPException(400, f"enabled debe ser uno de {', '.join(ENABLED_FILTERS)}")
    conds: list[Any] = []
    if verdict:
        conds.append(MeasuresCheck.verdict == verdict)
    if enabled == "disabled":
        conds.append(MeasuresCheck.product_enabled == False)  # noqa: E712
    elif enabled == "enabled":
        conds.append(MeasuresCheck.product_enabled == True)  # noqa: E712
    if q and q.strip():
        like = f"%{q.strip()}%"
        conds.append(or_(MeasuresCheck.product_name.ilike(like), MeasuresCheck.product_code.ilike(like),  # type: ignore[union-attr]
                         MeasuresCheck.product_id == q.strip()))
    order = case({"mal": 0, "dudoso": 1, "sin_medidas": 2, "error": 3}, value=MeasuresCheck.verdict, else_=4)
    total = session.exec(select(func.count()).select_from(MeasuresCheck).where(*conds)).one()
    rows = session.exec(select(MeasuresCheck).where(*conds)
                        .order_by(order, MeasuresCheck.checked_at.desc())  # type: ignore[union-attr]
                        .offset((page - 1) * page_size).limit(page_size)).all()
    return {"total": int(total), "page": page, "page_size": page_size,
            "items": [measures_check.as_dict(r) for r in rows]}


@router.post("/measures/run", status_code=202)
async def measures_run(request: Request) -> dict[str, Any]:
    """Revisa ya los productos deshabilitados que faltan o cambiaron (hasta el tope del día). Solo un administrador."""
    from app.pricing import measures_check

    auth.require_admin(request)
    if measures_check._running.locked():
        raise HTTPException(409, "La revisión de medidas ya está corriendo.")
    task = asyncio.create_task(measures_check.run_disabled())
    _background.add(task)
    task.add_done_callback(_background.discard)
    return {"status": "scheduled"}
