"""Endpoints REST de Hugo.

POST /verify           ← Paco/Luis preguntan: "¿este candidato es duplicado?"
POST /radar/ml-supply  ← Luis pregunta cuántas publicaciones hay en ML por palabra
GET  /radar/ml-supply/usage ← gasto del radar en Apify (día y mes)
POST /audit            ← dispara auditoría completa on-demand
GET  /products/{id}/check  ← chequea un producto específico (precio + duplicado)
GET  /audit-log        ← últimas N acciones (para dashboard)
GET  /health           ← liveness probe
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlmodel import Session, func, select

from app import motor_eventos, runtime
from app.auth import require_admin
from app.clock import utcnow
from app.db.models import AuditLog, PriceHistory
from app.db.session import engine, get_session
from app.dedup.confirm_target import PLACEHOLDER_NEW, canonical_for, disable_target_for
from app.dedup.orchestrator import CandidateInput, find_duplicate_in
from app.integrations import paco as paco_integration
from app.estimate.otapi_item import offer_id_from_url
from app.pricing import luis_intake, radar_ml_supply
from app.pricing.source_check import fetch_source_price
from app.security import configured_api_keys, verify_admin_api_key, verify_api_key, verify_rate_limit
from app.vendure import catalog as vendure_catalog
from app.vendure.client import VendureClient

log = logging.getLogger(__name__)

router = APIRouter()


# ─── Traducción de acciones técnicas a texto humano ─────────────

_ACTION_LABELS: dict[str, dict[str, str]] = {
    "duplicate_disabled": {
        "icon": "duplicate",
        "title": "Duplicado deshabilitado en Vendure",
        "tone": "warning",
    },
    "duplicate_flagged": {
        "icon": "duplicate",
        "title": "Ya existe en el catálogo (no se reenvió a Paco)",
        "tone": "warning",
    },
    "duplicate_confirmed": {
        "icon": "check",
        "title": "Duplicado confirmado · el original sigue activo en Vendure",
        "tone": "muted",
    },
    "verify_passed_to_paco": {
        "icon": "send",
        "title": "Producto nuevo · enviado a Paco para enriquecer",
        "tone": "info",
    },
    "paco_failed": {
        "icon": "alert",
        "title": "Producto nuevo · pero Paco no respondió",
        "tone": "danger",
    },
    "verify_no_match": {
        "icon": "info",
        "title": "Producto nuevo · sin imagen para mandar a Paco",
        "tone": "muted",
    },
    "price_updated": {
        "icon": "price",
        "title": "Precio actualizado",
        "tone": "info",
    },
    "price_flagged": {
        "icon": "price",
        "title": "Cambio de precio detectado",
        "tone": "warning",
    },
    "no_change": {
        "icon": "check",
        "title": "Sin cambios",
        "tone": "muted",
    },
    "error": {
        "icon": "alert",
        "title": "Error",
        "tone": "danger",
    },
    "quality_issue_found": {
        "icon": "alert",
        "title": "Producto con problemas (revisar/eliminar)",
        "tone": "warning",
    },
    "pa_variant_flagged": {
        "icon": "alert",
        "title": "Variante con nombre 'PA…' detectada",
        "tone": "warning",
    },
    "seo_audit_requested": {
        "icon": "info",
        "title": "Auditoría de textos del catálogo disparada a mano",
        "tone": "muted",
    },
    "seo_list_changed": {
        "icon": "info",
        "title": "Lista de la auditoría de textos modificada",
        "tone": "info",
    },
    "seo_list_reset": {
        "icon": "info",
        "title": "Lista de la auditoría de textos restablecida",
        "tone": "info",
    },
    "bx_no_image_flagged": {
        "icon": "alert",
        "title": "Nombre 'BX…' sin imagen (confirmar para deshabilitar)",
        "tone": "danger",
    },
    "bx_no_image_disabled": {
        "icon": "duplicate",
        "title": "Producto 'BX…' sin imagen deshabilitado en Vendure",
        "tone": "warning",
    },
    # Bandeja de revisión de precios (pricing/price_review_actions.py)
    "price_review_disabled": {
        "icon": "price",
        "title": "Bandeja de precios · inactivado en Vendure por decisión de una persona",
        "tone": "warning",
    },
    "price_review_enabled": {
        "icon": "price",
        "title": "Bandeja de precios · reactivado en Vendure por decisión de una persona",
        "tone": "info",
    },
    # b2box app → /app/lookup
    "app_lookup_match": {
        "icon": "check",
        "title": "El app buscó un producto y lo tenemos en el catálogo",
        "tone": "info",
    },
    "app_lookup_suggested": {
        "icon": "info",
        "title": "El app buscó algo parecido · esperando que el cliente confirme",
        "tone": "info",
    },
    "app_lookup_request_sent": {
        "icon": "send",
        "title": "El app buscó algo que no tenemos · pedido abierto en Cloud",
        "tone": "warning",
    },
    "app_lookup_request_failed": {
        "icon": "alert",
        "title": "El app buscó algo que no tenemos · Cloud no aceptó el pedido",
        "tone": "danger",
    },
    "app_lookup_no_image": {
        "icon": "alert",
        "title": "El app mandó un link del que no se pudo sacar la foto",
        "tone": "danger",
    },
    "app_lookup_estimated": {
        "icon": "price",
        "title": "La web buscó algo que no tenemos · se mostró un precio estimado",
        "tone": "info",
    },
}


_DUPLICATE_ACTIONS = ("duplicate_flagged", "duplicate_disabled", "duplicate_confirmed")


def _duplicate_semantics(entry: AuditLog) -> dict[str, Any] | None:
    """Qué haría (o hizo) "Confirmar duplicado" con este evento, para que el
    dashboard no prometa "deshabilitar en Vendure" cuando no hay nada que apagar."""
    if entry.action not in _DUPLICATE_ACTIONS:
        return None
    if entry.action == "duplicate_flagged":
        target = disable_target_for(entry)
    else:
        target = (entry.disable_target_id or "").strip() or None
    return {
        "disable_target_id": target,
        "canonical_product_id": canonical_for(entry),
        "vendure_action": "disable" if target else "none",
    }


# verify_no_match nace de dos situaciones distintas; el título de _ACTION_LABELS
# ("sin imagen para mandar a Paco") solo describe la primera.
_DEDUP_ONLY_NO_MATCH_TITLE = "Consulta de duplicados · no está en el catálogo (Hugo no lo mandó a Paco)"


def _is_dedup_only_event(entry: AuditLog) -> bool:
    """¿La fila viene de un /verify con dedup_only? (el ctx lo guarda _verify_ctx_json)."""
    return entry.action == "verify_no_match" and bool(_load_verify_ctx(entry).get("dedup_only"))


def _humanize(entry: AuditLog) -> dict[str, Any]:
    meta = _ACTION_LABELS.get(entry.action, {"icon": "info", "title": entry.action, "tone": "muted"})
    dedup_only = _is_dedup_only_event(entry)
    if dedup_only:
        meta = {**meta, "title": _DEDUP_ONLY_NO_MATCH_TITLE}
    before = json.loads(entry.before) if entry.before else None
    after = json.loads(entry.after) if entry.after else None
    return {
        "id": entry.id,
        "action": entry.action,
        "source": entry.source,
        "title": meta["title"],
        "icon": meta["icon"],
        "tone": meta["tone"],
        "dismissed": entry.dismissed,
        # Consulta dedup_only: el cliente manda a Paco por su cuenta, no se reintenta desde acá.
        "dedup_only": dedup_only,
        "product": {
            "id": entry.product_id,
            "name": entry.product_name,
            "code": entry.product_code,
            "image_url": entry.product_image_url,
            "source_url": entry.product_source_url,
        },
        "related_product": (
            {
                "id": entry.related_product_id,
                "name": entry.related_product_name,
                "code": entry.related_product_code,
            }
            if entry.related_product_id
            else None
        ),
        "detail": entry.detail,
        "note": entry.note,
        "before": before,
        "after": after,
        "confidence": entry.confidence,
        "duplicate": _duplicate_semantics(entry),
        # ISO con "Z" para que el frontend lo interprete inequívocamente como UTC
        "created_at": (entry.created_at.isoformat() + "Z") if entry.created_at else None,
    }


# ─── Definición de las "secciones"/tabs del dashboard ──────────────
# Cada sección filtra el AuditLog por (source, actions). Usado por
# /api/sections y /audit-log.

SECTIONS: dict[str, dict[str, Any]] = {
    "inbox_luis": {
        "label": "Llegan de Luis",
        "source": "luis",
        "actions": None,
    },
    "inbox_orders": {
        "label": "Llegan de Orders",
        # 'orders' = botón HUGO de Forms (→ Paco APP). 'orders-pro' = Requests
        # "Enviar a Paco" / "Re-buscar" (→ Paco PRO). Ambos son "pedidos" → misma tab.
        "source": ["orders", "orders-pro"],
        "actions": None,
    },
    "duplicates": {
        "label": "Duplicados",
        "source": None,
        "actions": ["duplicate_disabled", "duplicate_flagged", "duplicate_confirmed"],
    },
    "price_changes": {
        "label": "Cambios de precio",
        "source": None,
        "actions": ["price_flagged"],
    },
    "sent_to_paco": {
        "label": "Enviados a Paco",
        "source": None,
        "actions": ["verify_passed_to_paco"],
    },
    "paco_errors": {
        "label": "Errores con Paco",
        "source": None,
        "actions": ["paco_failed"],
    },
    "quality_issues": {
        "label": "Problemas de calidad",
        "source": None,
        "actions": ["quality_issue_found"],
    },
    "quality_no_image": {
        "label": "Sin imagen",
        "source": None,
        "actions": ["quality_issue_found"],
        "detail_contains": "sin imagen",
    },
    "quality_zero_price": {
        "label": "Precio en 0",
        "source": None,
        "actions": ["quality_issue_found"],
        "detail_contains": "precio = 0",
    },
    "pa_variants": {
        "label": "Variantes PA",
        "source": None,
        "actions": ["pa_variant_flagged"],
    },
    "bx_no_image": {
        "label": "BX sin imagen",
        "source": None,
        "actions": ["bx_no_image_flagged", "bx_no_image_disabled"],
    },
    "app_matches": {
        "label": "Búsquedas del app",
        "source": None,
        "actions": ["app_lookup_match", "app_lookup_suggested"],
    },
    "app_requests": {
        "label": "Pedidos del app",
        "source": None,
        "actions": [
            "app_lookup_request_sent",
            "app_lookup_request_failed",
            "app_lookup_no_image",
            "app_lookup_estimated",
        ],
    },
    "all": {
        "label": "Todo",
        "source": None,
        "actions": None,
    },
}


def _apply_section_filter(stmt, section_key: str | None):
    """Aplica filtros source/actions de una sección a un statement select(AuditLog)."""
    if not section_key or section_key not in SECTIONS:
        return stmt
    s = SECTIONS[section_key]
    if s["source"]:
        src = s["source"]
        if isinstance(src, (list, tuple, set)):
            stmt = stmt.where(AuditLog.source.in_(list(src)))  # type: ignore[union-attr]
        else:
            stmt = stmt.where(AuditLog.source == src)
    if s["actions"]:
        stmt = stmt.where(AuditLog.action.in_(s["actions"]))  # type: ignore[attr-defined]
    if s.get("detail_contains"):
        stmt = stmt.where(AuditLog.detail.ilike(f"%{s['detail_contains']}%"))  # type: ignore[union-attr]
    return stmt


# ─── DTOs ────────────────────────────────────────────────────────


MAX_IMAGE_URLS = 5
MAX_SOURCE_LEN = 32


class VerifyRequest(BaseModel):
    name: str = ""
    description: str = ""
    source_url: str | None = None
    image_urls: list[str] = Field(default_factory=list)

    @field_validator("image_urls")
    @classmethod
    def _cap_images(cls, v: list[str]) -> list[str]:
        # Tope defensivo: sin rechazar el request (no rompemos a Luis), nos
        # quedamos con las primeras MAX_IMAGE_URLS válidas para no disparar
        # descargas masivas (costo de red / DoS).
        clean = [u for u in (v or []) if u and u.strip()]
        return clean[:MAX_IMAGE_URLS]
    # De qué sistema viene este verify. Se usa en el dashboard para tabs Y para
    # rutear a la Paco correcta: "b2box-pro"/"admin" → Paco PRO; el resto → Paco APP.
    # Valores típicos: "luis" (default), "orders", "manual", "b2box-pro".
    source: str = "luis"

    @field_validator("source", mode="before")
    @classmethod
    def _normalize_source(cls, v: Any) -> str:
        # Normalizado al entrar: el ruteo a Paco ya era case-insensitive, pero el
        # valor se guardaba tal cual → "B2BOX-PRO" iba a PRO y a la vez quedaba
        # fuera de su tab y de la idempotencia por (source_url, source). Cap
        # defensivo: `source` es texto libre de un cliente y termina indexado.
        text = str(v or "").strip().lower()[:MAX_SOURCE_LEN]
        return text or "luis"
    # Solo para el flujo PRO: lo reenviamos a Paco PRO para que escriba de vuelta
    # al quotation_item correcto (paco-ingest) cuando NO es duplicado.
    callback_ctx: dict[str, Any] | None = None
    # Specs libres del producto (nombre/desc/colores…) → text_specs de Paco PRO.
    text_specs: str | None = None
    # Solo PRO: pedirle a Paco que además busque con un BROWSER real en 1688 (botón
    # "Buscar con navegador" del admin). Caro (browser + sesión + riesgo de captcha)
    # → default False. Es la única vía al índice REAL de 1688: la API que usa Paco es
    # un revendedor que ordena por VENTAS, así que un proveedor chico no aparece nunca.
    use_browser: bool = False
    # Solo veredicto de dedup, SIN reenviar a Paco. Lo usan Paco PRO (desde su
    # propio pipeline: el caller YA ES Paco) y Luis (manda a Paco por su cuenta,
    # con un solo camino): en ambos el forward de Hugo sobra y se pagaría doble.
    dedup_only: bool = False
    # Comparar también contra los productos INACTIVOS de Vendure (lo que se subió y todavía nadie publicó). Default
    # False: como siempre, solo contra lo habilitado. Lo usa quien está por SUBIR un producto, para no subirlo dos veces.
    include_disabled: bool = False
    # El hilo del producto en el tablero del motor (app/motor_eventos.py): un texto de hasta 128 caracteres que nace en el
    # radar. Opcional: se guarda, se reenvía al buscar proveedor y con él se avisan los cambios de estado. Uno que no
    # sirve (vacío, demasiado largo) se ignora sin rechazar el pedido.
    hilo: str | None = None

    @field_validator("hilo", mode="before")
    @classmethod
    def _clean_hilo(cls, v: Any) -> str | None:
        from app import motor_eventos

        return motor_eventos.limpiar_hilo(v)


# Orígenes que van a Paco PRO (b2box_sourcing) en vez de Paco APP.
_PRO_SOURCES = {"b2box-pro", "admin", "pro", "orders-pro"}


def _is_pro_source(source: str | None) -> bool:
    s = (source or "").strip().lower()
    return s in _PRO_SOURCES


class VerifyResponse(BaseModel):
    is_duplicate: bool
    confidence: float
    matched_by: list[str]
    per_strategy_scores: dict[str, float]
    candidate_id: str | None
    # Si no era duplicado y Hugo le pasó el job a Paco, devolvemos el search_id
    paco_search_id: str | None = None
    paco_status: str | None = None
    paco_error: str | None = None
    # Si ERA duplicado, la data COMPLETA del producto del catálogo que matcheó
    # (fotos, variantes con precio, código BX, descripción). El admin la usa para
    # llenar el quotation_item sin gastar en Paco.
    matched_product: dict[str, Any] | None = None
    # Con `include_disabled`: si el producto que matcheó está habilitado en la tienda (False = es uno inactivo).
    matched_enabled: bool | None = None
    # Si el nombre cae en la lista de lo que no vendemos: `{"categoria", "palabra", "motivo"}`. Con `prohibidos_verify = 1`
    # además no se reenvía a buscar proveedor (`paco_status = "prohibido"`).
    prohibido: dict[str, str] | None = None


RADAR_MAX_TERMS = 20
RADAR_MAX_TERM_LEN = 100


class RadarMlSupplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Tope 20: una corrida del actor tarda ~1 min cada pocos términos y el pedido la espera entera.
    terms: list[str] = Field(min_length=1, max_length=RADAR_MAX_TERMS)
    source: str = Field(default="luis", max_length=MAX_SOURCE_LEN)

    @field_validator("terms", mode="after")
    @classmethod
    def _clean_terms(cls, v: list[str]) -> list[str]:
        clean = [t.strip() for t in v]
        if any(not 1 <= len(t) <= RADAR_MAX_TERM_LEN for t in clean):
            raise ValueError(f"cada término tiene que tener entre 1 y {RADAR_MAX_TERM_LEN} caracteres")
        return list(dict.fromkeys(clean))


class PrecheckItem(BaseModel):
    """Un candidato de Luis para el prechequeo (pricing/radar_precheck.py)."""
    model_config = ConfigDict(extra="forbid")

    ref: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]{1,64}$")
    titulo_es: str = Field(min_length=1, max_length=300)
    titulo_zh: str = Field(default="", max_length=300)
    imagen_url: str = Field(min_length=8, max_length=2048)
    precio_cny_moq: float = Field(gt=0, le=1_000_000)
    moq: int = Field(default=1, ge=1, le=10_000_000)
    peso_kg: float | None = Field(default=None, gt=0, le=10_000)
    medidas_cm: list[float] | None = Field(default=None, min_length=3, max_length=3)
    categoria: str | None = Field(default=None, max_length=80)

    @field_validator("medidas_cm", mode="after")
    @classmethod
    def _dims(cls, v: list[float] | None) -> list[float] | None:
        if v is not None and any(not (0 < x <= 10_000) for x in v):
            raise ValueError("cada medida tiene que estar entre 0 y 10.000 cm")
        return v


class PrecheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[PrecheckItem] = Field(min_length=1, max_length=50)


# ─── Endpoints ───────────────────────────────────────────────────


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "agent": "hugo"}


# Referencias a las tareas de fondo: sin esto el loop podría recolectarlas a mitad de camino.
_TASKS: set[asyncio.Task] = set()


def _background(coro: Any) -> None:
    task = asyncio.create_task(coro)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


def _event_source(payload: "VerifyRequest") -> str:
    """`source` tal como se guarda en AuditLog. Ya viene normalizado por el
    validador de VerifyRequest (lower, sin espacios, ≤ MAX_SOURCE_LEN, default "luis")."""
    return payload.source or "luis"


def _source_already_sent_to_paco(source_url: str | None, source: str) -> str | None:
    """¿Ya mandamos este producto (source_url) a Paco DESDE ESTE MISMO CLIENTE?

    El dedup de /verify compara contra el catálogo de Vendure. Un producto que
    todavía NO entró a Vendure (lo está enriqueciendo Paco) da "nuevo" en cada
    verify → se re-enviaba a Paco N veces. Este chequeo corta eso: si ya hay un
    `verify_passed_to_paco` NO descartado con el mismo source_url y el mismo
    `source`, no reenviamos.

    Es por (source_url, source) y no por URL sola: Luis y un pedido de Orders
    van a Pacos distintas (APP vs PRO) con callbacks distintos, así que el job
    de uno no le sirve al otro — con la URL sola, el segundo cliente se quedaba
    sin búsqueda.

    Devuelve el product_id de la fila existente (o None si no hay).
    """
    if not source_url:
        return None
    try:
        with Session(engine) as session:
            row = session.exec(
                select(AuditLog)
                .where(
                    AuditLog.product_source_url == source_url,
                    AuditLog.source == source,
                    AuditLog.action == "verify_passed_to_paco",
                    AuditLog.dismissed.is_not(True),  # type: ignore[union-attr]
                )
                .order_by(AuditLog.created_at.desc())
                .limit(1)
            ).first()
            return row.product_id if row else None
    except Exception:  # noqa: BLE001
        log.exception("Chequeo de idempotencia Paco falló")
        return None


# Topes de lo que /verify acepta y de lo que se persiste en AuditLog.verify_ctx.
# Sin tope, un callback_ctx o un text_specs enorme se guardaba entero en cada
# fila (y viajaba en cada listado del dashboard).
MAX_CALLBACK_CTX_BYTES = 4096   # un quotation_item_id y poco más; más que eso es otra cosa
MAX_TEXT_SPECS_STORED = 2000    # a Paco va completo; acá se guarda recortado
MAX_VERIFY_CTX_BYTES = 8192


def _json_bytes(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _reject_oversized_callback_ctx(payload: "VerifyRequest") -> None:
    """413 si callback_ctx supera el tope. Se corta antes de tocar Vendure/Paco."""
    if payload.callback_ctx is None:
        return
    size = _json_bytes(payload.callback_ctx)
    if size > MAX_CALLBACK_CTX_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"callback_ctx ocupa {size} bytes; el máximo es {MAX_CALLBACK_CTX_BYTES}",
        )


def _verify_ctx_json(payload: "VerifyRequest") -> str:
    """Contexto del /verify que un reintento a Paco necesita reproducir.

    Un pedido PRO sin su callback_ctx llega a Paco pero Paco no puede escribir
    de vuelta al quotation_item; y sin el `source` no se sabe a qué Paco iba.

    Acotado a MAX_VERIFY_CTX_BYTES: text_specs se guarda recortado (marcado) y,
    si aun así no entra, callback_ctx se descarta con marca en vez de guardar
    algo truncado que después no parsee.
    """
    text = payload.text_specs or ""
    ctx: dict[str, Any] = {
        "source": _event_source(payload),
        "callback_ctx": payload.callback_ctx,
        "text_specs": text[:MAX_TEXT_SPECS_STORED],
        "use_browser": bool(payload.use_browser),
    }
    if len(text) > MAX_TEXT_SPECS_STORED:
        ctx["text_specs_truncated"] = True
    if payload.hilo:
        ctx["hilo"] = payload.hilo                # un reintento a Paco lleva el mismo hilo
    if payload.dedup_only:
        # Marca de "este evento NO pasó por Hugo hacia Paco": retry-paco lo rechaza
        # (el que consultó manda a Paco por su cuenta) y el dashboard no ofrece el botón.
        ctx["dedup_only"] = True
    raw = json.dumps(ctx)
    if len(raw.encode("utf-8")) > MAX_VERIFY_CTX_BYTES:
        ctx["callback_ctx"] = None
        ctx["callback_ctx_dropped"] = True
        raw = json.dumps(ctx)
    return raw


def _load_verify_ctx(entry: AuditLog) -> dict[str, Any]:
    if not entry.verify_ctx:
        return {}
    try:
        data = json.loads(entry.verify_ctx)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _record_verify(
    payload: "VerifyRequest",
    verdict,
    *,
    action: str,
    detail: str,
    dismissed: bool = False,
) -> None:
    """Escribe la fila de AuditLog de un verify. Sync (corre en background task).

    `dismissed=True` la crea ya archivada: queda en la base (auditoría, conteos
    históricos) pero no llena la bandeja del dashboard.
    """
    try:
        valid_imgs = [u for u in (payload.image_urls or []) if u and u.strip()]
        is_dup = bool(verdict.is_duplicate and verdict.candidate_id)
        with Session(engine) as session:
            session.add(AuditLog(
                action=action,
                source=_event_source(payload),
                product_id=verdict.candidate_id or PLACEHOLDER_NEW,
                verify_ctx=_verify_ctx_json(payload),
                # El candidato NO está en Vendure (viene de Luis/Cloud): el único id
                # que tenemos es el del producto ORIGINAL que matcheó. Confirmar
                # este evento no debe apagar nada — queda explícito en la fila.
                canonical_product_id=verdict.candidate_id if is_dup else None,
                disable_target_id=None,
                after=json.dumps({
                    "per_strategy_scores": dict(verdict.per_strategy_scores),
                    "matched_by": list(verdict.matched_by),
                }) if is_dup else None,
                detail=detail[:500],
                dismissed=dismissed,
                dismissed_at=utcnow() if dismissed else None,
                confidence=verdict.confidence,
                product_name=payload.name[:200] if payload.name else None,
                product_image_url=valid_imgs[0] if valid_imgs else None,
                product_source_url=payload.source_url,
            ))
            session.commit()
    except Exception:  # noqa: BLE001
        log.exception("No se pudo registrar AuditLog del verify")


def _disabled_as_duplicate_ids() -> set[str]:
    """Ids de los productos que el control de duplicados apagó (o confirmó como la copia a apagar). Si no se puede
    leer, ninguno: se compara contra todo, que es lo conservador."""
    try:
        with Session(engine) as session:
            off = session.exec(select(AuditLog.product_id).where(AuditLog.action == "duplicate_disabled")).all()
            targets = session.exec(select(AuditLog.disable_target_id).where(
                AuditLog.action == "duplicate_confirmed", AuditLog.disable_target_id.is_not(None))).all()  # type: ignore[union-attr]
        return {str(x) for x in (*off, *targets) if x and x != PLACEHOLDER_NEW}
    except Exception:  # noqa: BLE001
        log.exception("verify: no se pudieron leer los duplicados ya apagados")
        return set()


async def _prohibido(name: str | None):
    """El veredicto de la lista de lo que no vendemos para este nombre, o None. Nunca lanza: si el filtro falla, /verify
    sigue como siempre (el freno de verdad está antes de activar)."""
    from app import prohibidos

    try:
        found = await prohibidos.lista()
        return prohibidos.revisar(name, categorias=found.categorias)
    except Exception as exc:  # noqa: BLE001
        log.warning("verify: el filtro de lo que no vendemos falló (%s)", type(exc).__name__)
        return None


@router.post("/radar/ml-supply", dependencies=[Depends(verify_api_key)])
async def radar_ml_supply_endpoint(payload: RadarMlSupplyRequest) -> dict[str, Any]:
    """Luis (radar): cuántas publicaciones tiene ML Argentina por palabra. Siempre 200: cada término dice si salió
    (`ok`) o por qué no (`error`). Puede tardar hasta ~4 min si hay términos sin caché (una corrida de Apify)."""
    return await radar_ml_supply.lookup(payload.terms)


@router.post("/radar/precheck")
async def radar_precheck_submit(payload: PrecheckRequest,
                                client: str | None = Depends(verify_api_key)) -> dict[str, Any]:
    """Luis: encola candidatos para saber si compiten en ML ANTES de pagar la búsqueda de Paco. Hasta 50 por pedido.
    Responde enseguida `{ref, estado}` (pendiente | listo | error); el veredicto se pide con GET."""
    from app.pricing import radar_precheck

    refs = [it.ref for it in payload.items]
    if len(set(refs)) != len(refs):
        raise HTTPException(status_code=422, detail="hay refs repetidas en el pedido")
    items = [it.model_dump() for it in payload.items]
    out = await asyncio.to_thread(radar_precheck.submit, items, client)
    if any(o["estado"] == radar_precheck.PENDIENTE for o in out):
        # Busca con Apify ya (cupo propio); si no termina, lo toma el job de cada 15 min.
        task = asyncio.create_task(radar_precheck.run_cycle())
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)
    return {"items": out}


@router.get("/radar/precheck", dependencies=[Depends(verify_api_key)])
async def radar_precheck_get(refs: str = Query(..., min_length=1, max_length=50 * 65)) -> dict[str, Any]:
    """El veredicto ESTIMADO de cada ref (color, ML con ventas, precio de la app estimado, P_max, margen, motivo)."""
    from app.pricing import radar_precheck

    wanted = list(dict.fromkeys(r.strip() for r in refs.split(",") if r.strip()))
    if not wanted or len(wanted) > radar_precheck.MAX_ITEMS or any(not radar_precheck.REF_RE.fullmatch(r) for r in wanted):
        raise HTTPException(status_code=422, detail="refs: de 1 a 50, separadas por coma, [A-Za-z0-9_.:-]")
    if radar_precheck.is_enabled():
        await radar_precheck.process_pending(wanted, limit=len(wanted))
    return {"items": await asyncio.to_thread(radar_precheck.lookup, wanted)}


@router.get("/api/llm-usage")
async def llm_usage_summary(days: int = Query(30, ge=1, le=365)) -> dict[str, Any]:
    """Gasto en modelos de lenguaje y de visión (Claude, Gemini, Qwen, MiMo, OpenAI): por día, por propósito y por modelo.
    En `apify` va lo anotado en `apify_spend` en la misma ventana, por etiqueta."""
    from app import llm_usage

    out = await asyncio.to_thread(llm_usage.summary, days)
    out["apify"] = await asyncio.to_thread(llm_usage.apify_spend, days)
    return out


@router.get("/radar/ml-supply/usage", dependencies=[Depends(verify_api_key)])
async def radar_ml_supply_usage() -> dict[str, Any]:
    """Gasto del radar en Apify: por día (últimos 30) y del mes calendario UTC, contra el tope mensual."""
    return await asyncio.to_thread(radar_ml_supply.usage_report)


@router.post(
    "/verify",
    response_model=VerifyResponse,
    dependencies=[Depends(verify_api_key), Depends(verify_rate_limit)],
)
async def verify(payload: VerifyRequest) -> VerifyResponse:
    """Llamado por Luis (app) o el admin (pro) cuando aprueban un producto viral.

    Hugo:
      1. Compara contra el catálogo Vendure (URL + imagen + texto).
      2. Si ES duplicado → devuelve la data completa del match (fotos, variantes,
         precio, código BX) para llenar el item sin gastar en Paco.
      3. Si NO es duplicado → lo reenvía a Paco (APP o PRO según `source`) y
         devuelve el `paco_search_id` en la MISMA respuesta.

    Ruteo Paco: `source` decide el destino (ver _PRO_SOURCES). Luis manda
    source="luis" → Paco APP. El admin manda "b2box-pro"/"admin"/"orders-pro"
    → Paco PRO.

    IMPORTANTE: el envío a Paco es SÍNCRONO a propósito — las integraciones
    (send-to-hugo, convert-pro-to-paco) leen `paco_search_id` de esta respuesta
    para guardarlo y evitar reenviar. No lo pases a background sin actualizarlas.

    Idempotencia: si el mismo source_url ya se mandó a Paco desde el mismo
    `source` y sigue vigente (no descartado), NO reenvía — devuelve
    paco_status="already_sent". Otro `source` con la misma URL sí se envía.

    dedup_only=True (el caller ya es, o ya tiene, su propio camino a Paco):
    devuelve el veredicto completo pero NUNCA reenvía a Paco ni chequea
    idempotencia. En el caso no-dup, candidate_id/scores traen el match más
    cercano (si lo hay) para mostrar "parecido al catálogo".
    """
    _reject_oversized_callback_ctx(payload)

    # Catálogo cacheado (TTL): no re-descargamos todo Vendure en cada verify.
    # Solo habilitados: un producto apagado no cuenta como "ya lo tenemos". Salvo que quien llama pida
    # `include_disabled` (está por subir uno nuevo y lo que espera activación también cuenta).
    try:
        existing = await vendure_catalog.get_catalog()
        if payload.include_disabled:
            # De lo inactivo no cuenta lo que el control de duplicados ya apagó: es la copia de un producto que sigue
            # en el catálogo (contra ese sí se compara). Lo demás inactivo cuenta, también lo que alguien retiró: la
            # respuesta dice `matched_enabled: false` y quien llama decide.
            off_as_dup = await asyncio.to_thread(_disabled_as_duplicate_ids)
            existing = [p for p in existing if p.enabled or p.id not in off_as_dup]
            # Los habilitados primero: si el mismo producto está activo e inactivo, gana el activo.
            existing = sorted(existing, key=lambda p: not p.enabled)
        else:
            existing = vendure_catalog.enabled_only(existing)
    except Exception as exc:  # noqa: BLE001
        log.warning("verify: no se pudo traer el catálogo de Vendure: %s", exc)
        raise HTTPException(502, f"No se pudo consultar Vendure: {type(exc).__name__}")

    verdict = await find_duplicate_in(
        CandidateInput(
            name=payload.name,
            description=payload.description,
            source_url=payload.source_url,
            image_urls=payload.image_urls,
        ),
        existing,
    )

    response = VerifyResponse(
        is_duplicate=verdict.is_duplicate,
        confidence=verdict.confidence,
        matched_by=list(verdict.matched_by),
        per_strategy_scores=dict(verdict.per_strategy_scores),
        candidate_id=verdict.candidate_id,
    )

    is_pro = _is_pro_source(payload.source)
    valid_imgs = [u for u in (payload.image_urls or []) if u and u.strip()]
    short_name = payload.name[:60] if payload.name else "(sin nombre)"

    # ── DUPLICADO ──────────────────────────────────────────────────
    if verdict.is_duplicate and verdict.candidate_id:
        if payload.include_disabled:
            hit = next((p for p in existing if p.id == verdict.candidate_id), None)
            response.matched_enabled = None if hit is None else bool(hit.enabled)
        try:
            response.matched_product = await VendureClient().get_product_full(
                verdict.candidate_id
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("get_product_full(%s) falló: %s", verdict.candidate_id, exc)
            cached = next((p for p in existing if p.id == verdict.candidate_id), None)
            if cached is not None:
                response.matched_product = {
                    "id": cached.id,
                    "name": cached.name,
                    "description": cached.description,
                    "source_url": cached.source_url,
                    "product_code": cached.product_code,
                    "featured_image_url": cached.featured_image_url,
                    "image_urls": cached.image_urls,
                    "first_variant_price_cents": cached.first_variant_price_cents,
                    "variant_count": cached.variant_count,
                }
        motor_eventos.avisar(motor_eventos.evento(
            payload.hilo, "duplicado", "frenado", ref=verdict.candidate_id,
            motivo=f"ya está en el catálogo ({', '.join(verdict.matched_by)})"))
        _record_verify(
            payload, verdict, action="duplicate_flagged",
            detail=(
                f"'{short_name}' ya existe en Vendure como producto "
                f"#{verdict.candidate_id}. Match por {','.join(verdict.matched_by)} "
                f"(confianza {verdict.confidence:.0%})"
            ),
        )
        return response

    # ── PRODUCTO NUEVO ─────────────────────────────────────────────
    # Lo que no vendemos: el motivo viaja siempre en la respuesta; con `prohibidos_verify = 1` además se corta acá, antes
    # de gastar Google Lens o una búsqueda de proveedor.
    banned = await _prohibido(payload.name)
    if banned is not None:
        response.prohibido = {"categoria": banned.categoria, "palabra": banned.palabra, "motivo": banned.motivo}
        if int(runtime.get("prohibidos_verify") or 0) == 1:
            if not payload.dedup_only:
                response.paco_status = "prohibido"
            motor_eventos.avisar(motor_eventos.evento(payload.hilo, "prohibido", "frenado",
                                                      motivo=f"no vendemos {banned.categoria}"))
            _record_verify(
                payload, verdict, action="verify_prohibido",
                detail=f"'{short_name}' no se mandó a buscar: {banned.motivo}",
                dismissed=payload.dedup_only,
            )
            return response

    if _event_source(payload) == "luis":
        # Pestaña «Subidos a Vendure»: Google Lens ahora, la comparación cuando Paco lo suba. Vale para la consulta
        # (dedup_only) y para el envío a Paco que Luis le pide a Hugo (Luis nunca le habla a Paco directo).
        intake_id = luis_intake.record(payload.source_url, payload.name, payload.image_urls, hilo=payload.hilo)
        if intake_id is not None:
            _background(luis_intake.lens_soon(intake_id))

    # Dedup-only: el caller pide solo el veredicto (Paco PRO desde su pipeline,
    # Luis para chequear antes de mandar a Paco por su cuenta). NO reenviamos ni
    # chequeamos idempotencia: el que llama decide qué hacer con el veredicto. El
    # response igual trae candidate_id/scores del más parecido (aunque no sea
    # dup) para mostrar "parecido al catálogo" como aviso.
    if payload.dedup_only:
        _record_verify(
            payload, verdict, action="verify_no_match",
            detail=(
                f"'{short_name}' no está en el catálogo "
                f"(dedup-only, consultado por {_event_source(payload)}; "
                f"Hugo no lo mandó a Paco)"
            ),
            # Una consulta no es algo para revisar a mano: queda archivada.
            dismissed=True,
        )
        return response

    # Idempotencia: si este source_url ya se mandó a Paco DESDE ESTE CLIENTE y
    # sigue vigente, NO reenviamos (evita duplicar el job cuando el producto aún
    # no entró a Vendure). Otro cliente con la misma URL sí genera su búsqueda.
    if _source_already_sent_to_paco(payload.source_url, _event_source(payload)) is not None:
        response.paco_status = "already_sent"
        return response

    if not valid_imgs:
        _record_verify(
            payload, verdict, action="verify_no_match",
            detail=f"'{short_name}' es nuevo, pero no llegó imagen para mandarle a Paco",
        )
        return response

    # Reenvío SÍNCRONO a Paco (APP o PRO). Devolvemos el search_id en la respuesta.
    try:
        if is_pro:
            result = await paco_integration.submit_pro(
                valid_imgs[0],
                callback_ctx=payload.callback_ctx,
                text_specs=payload.text_specs or "",
                use_browser=payload.use_browser,
                product_link=payload.source_url,
            )
        else:
            # El link solo si es de una oferta de 1688 (Paco resuelve el item por id); uno de otra tienda (KYD,
            # TikTok, Amazon) no le sirve a Paco y va solo la foto, como hacía Luis.
            result = await paco_integration.submit(
                valid_imgs[0],
                product_url=payload.source_url if offer_id_from_url(payload.source_url or "") else None,
                **({"hilo": payload.hilo} if payload.hilo else {}),
            )
        response.paco_search_id = result.search_id
        response.paco_status = result.status
        if not is_pro and _event_source(payload) == "luis":
            # Para unirlo con Vendure: Paco sube el proveedor de 1688 que él eligió, no el link de Luis.
            luis_intake.record(payload.source_url, payload.name, payload.image_urls, result.search_id,
                               hilo=payload.hilo)
        _record_verify(
            payload, verdict, action="verify_passed_to_paco",
            detail=(
                f"'{short_name}' es nuevo. Hugo lo envió a Paco "
                f"{'PRO' if is_pro else 'APP'} (search_id={result.search_id})"
            ),
        )
    except paco_integration.PacoError as exc:
        response.paco_error = str(exc)
        log.warning("Paco submit falló: %s", exc)
        motor_eventos.avisar(motor_eventos.evento(payload.hilo, "error", "error",
                                                  motivo="no se pudo mandar a buscar proveedor"))
        _record_verify(
            payload, verdict, action="paco_failed",
            detail=f"'{short_name}' es nuevo, pero Paco no respondió. Error: {str(exc)[:120]}",
        )
    except Exception as exc:  # noqa: BLE001
        response.paco_error = f"{type(exc).__name__}: {exc}"
        log.exception("Paco submit error inesperado")
        _record_verify(
            payload, verdict, action="paco_failed",
            detail=f"'{short_name}' es nuevo, pero Paco falló: {type(exc).__name__}: {exc}"[:120],
        )
    return response


@router.post("/audit")
async def audit_now(
    target: str = "all",
) -> dict[str, str]:
    """Dispara una auditoría on-demand.

    target: "all" (default) | "duplicates" | "prices" | "quality"
    """
    from app.scheduler.jobs import (
        audit_bx_no_image,
        audit_bx_no_image_lock,
        audit_catalog_quality,
        audit_dupes_lock,
        audit_duplicates,
        audit_pa_variants,
        audit_pa_variants_lock,
        audit_prices_lock,
        audit_quality_lock,
        audit_source_prices,
    )
    import asyncio

    wants_prices = target in ("prices", "all")
    wants_dupes = target in ("duplicates", "all")
    wants_quality = target in ("quality", "all")
    wants_pa = target in ("pa_variants", "all")
    wants_bx = target in ("bx_no_image", "all")

    if wants_prices and audit_prices_lock.locked():
        raise HTTPException(409, "Ya hay una auditoría de precios en curso.")
    if wants_dupes and audit_dupes_lock.locked():
        raise HTTPException(409, "Ya hay una auditoría de duplicados en curso.")
    if wants_quality and audit_quality_lock.locked():
        raise HTTPException(409, "Ya hay una auditoría de calidad en curso.")
    if wants_pa and audit_pa_variants_lock.locked():
        raise HTTPException(409, "Ya hay una auditoría de variantes PA en curso.")
    if wants_bx and audit_bx_no_image_lock.locked():
        raise HTTPException(409, "Ya hay una auditoría de BX sin imagen en curso.")

    if wants_dupes:
        asyncio.create_task(audit_duplicates())
    if wants_prices:
        asyncio.create_task(audit_source_prices())
    if wants_quality:
        asyncio.create_task(audit_catalog_quality())
    if wants_pa:
        asyncio.create_task(audit_pa_variants())
    if wants_bx:
        asyncio.create_task(audit_bx_no_image())
    return {"status": "scheduled", "target": target}


@router.get("/products/{product_id}/check")
async def check_product(product_id: str) -> dict[str, Any]:
    """Chequea un producto puntual: trae sus datos y evalúa si su precio está alineado."""
    client = VendureClient()
    prod = await client.get_product(product_id)
    if not prod:
        raise HTTPException(status_code=404, detail="Producto no existe en Vendure")

    payload: dict[str, Any] = {
        "product": {
            "id": prod.id,
            "name": prod.name,
            "source_url": prod.source_url,
            "enabled": prod.enabled,
        },
    }

    if prod.source_url:
        quote = await fetch_source_price(prod.source_url)
        if quote:
            payload["source_price"] = {
                "price_cents": quote.price_cents,
                "currency": quote.currency,
                "usd_equivalent_cents": quote.usd_price_cents,
                "fetched_from": quote.source,
            }
        else:
            payload["source_price"] = {"status": "source_unreachable"}
    else:
        payload["source_price"] = {"status": "skipped", "reason": "sin supplierLink"}

    return payload


def _apply_search(stmt, q: str):
    """Filtra por texto: nombre, código BX o ID de producto (case-insensitive)."""
    like = f"%{q.strip()}%"
    return stmt.where(
        AuditLog.product_name.ilike(like)  # type: ignore[union-attr]
        | AuditLog.product_code.ilike(like)  # type: ignore[union-attr]
        | AuditLog.product_id.ilike(like)  # type: ignore[union-attr]
    )


@router.get("/audit-log")
async def list_audit_log(
    skip: int = 0,
    limit: int = 25,
    section: str | None = None,
    action: str | None = None,
    q: str | None = None,
    include_dismissed: bool = False,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Devuelve eventos paginados.

    Params:
      skip               — offset para paginación
      limit              — page size (max 100)
      section            — filtra por tab
      action             — filtra por action puntual
      q                  — busca por nombre / código BX / ID de producto
      include_dismissed  — por defecto False, ocultar eventos descartados
    """
    limit = max(1, min(100, limit))
    base = select(AuditLog)
    count_q = select(func.count(AuditLog.id))  # type: ignore[arg-type]

    if not include_dismissed:
        # is_not(True) matchea False y NULL (filas previas a la migración)
        base = base.where(AuditLog.dismissed.is_not(True))  # type: ignore[union-attr]
        count_q = count_q.where(AuditLog.dismissed.is_not(True))  # type: ignore[union-attr]
    if section:
        base = _apply_section_filter(base, section)
        count_q = _apply_section_filter(count_q, section)
    if action:
        base = base.where(AuditLog.action == action)
        count_q = count_q.where(AuditLog.action == action)
    if q and q.strip():
        base = _apply_search(base, q)
        count_q = _apply_search(count_q, q)

    total = session.exec(count_q).one() or 0
    # Desempate por id: sin esto, filas con el mismo created_at pueden salir en
    # distinto orden entre requests → el listado se "reordena" y titila en cada
    # auto-refresh. Con (created_at desc, id desc) el orden es determinístico.
    stmt = (
        base.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())  # type: ignore[union-attr]
        .offset(skip)
        .limit(limit)
    )
    items = [_humanize(e) for e in session.exec(stmt)]
    return {
        "items": items,
        "total": total,
        "skip": skip,
        "limit": limit,
        "has_more": skip + limit < total,
    }


# ─── Settings runtime (configurables desde el dashboard) ──────────


class SettingUpdate(BaseModel):
    value: float | int | str


@router.get("/api/settings")
async def list_settings() -> list[dict[str, Any]]:
    """Devuelve todos los settings runtime con su valor actual + metadata."""
    return runtime.get_all_with_meta()


# Settings que gastan plata o cupo pago (o que mueven el precio estimado que ve
# un cliente): solo los cambia un administrador (DASHBOARD_ADMINS; vacía =
# nadie) y quién los cambió y de cuánto a cuánto queda en el audit log. Un tope de Apify subido a 500 sin que nadie sepa quién
# fue se descubre recién en la factura.
_COSTLY_SETTINGS = frozenset({
    "apify_meli_daily_budget",
    "apify_1688_daily_budget",
    "pm_only_sections",          # en 0 el semáforo y Apify vuelven a todo el catálogo
    "estimate_enabled",
    "estimate_daily_budget",
    # No gastan directo, pero mueven el precio que ve un cliente.
    "estimate_price_factor_k",
    "estimate_margin_pct",
    "estimate_tier_qty_1",
    "estimate_tier_qty_2",
    "estimate_tier_qty_3",
    "estimate_single_good_min_score",
    "estimate_max_dispersion",
    "estimate_trim_dispersed",
    "estimate_bait_fallback",
    "estimate_max_range_ratio",
    "estimate_clamp_wide_range",
    "estimate_reuse_hours",
    "estimate_median_band_pct",
    "estimate_offer_photo",
    "estimate_deadline_s",
    "estimate_apify_deadline_s",
    "estimate_visitor_daily_limit",
    "apify_1688_max_concurrent",
    "lookup_visitor_daily_limit",
    "lookup_visitor_per_minute",
    "lookup_shared_daily_limit",
    "lookup_shared_per_minute",
    "vision_rerank_daily_budget",
    # No gasta (ahorra), pero decide cuándo el app afirma «lo tenemos» sin que un modelo mire las fotos.
    "vision_skip_clip_score",
    "apify_meli_search_enabled",
    "apify_meli_search_daily_max",
    "pm_lens_enabled",
    "pm_lens_daily_max",
    # Bajarlo hace que la cola pida más búsquedas de Apify por noche (hasta el tope de arriba).
    "oficina_result_ttl_days",
    "otapi_daily_budget",
    "pm_ml_daily_budget",
    "pm_ml_web_daily_budget",
    "catalog_full_refresh_seconds",
    "audit_interval_hours",
    "pm_vision_max_calls",
    "pm_stores_vision_max_calls",
    # No gasta, pero es el interruptor de la bandeja de Pao: con 1 abre fichas, manda el resumen diario por mail,
    # habilita que una persona de PRICE_REVIEW_DECIDERS inactive o reactive productos en Vendure y que Hugo reactive solo
    # lo que apagó él cuando se corrigió en Vendure (eso ya toca Vendure sin una persona); con 0 todo eso se frena. El 2
    # (automático, todavía no implementado) sería el que apaga solo.
    "pm_mode",
    # Prenden productos en Vendure solos (todo el catálogo apagado) o sacan la guarda de medidas antes de prenderlos, y
    # el tope de la IA de medidas gasta plata.
    "pm_gate_catalog_greens",
    "pm_gate_catalog_activations_daily_max",
    "pm_autopilot",
    "pm_gate_measures_check",
    "pm_measures_check_daily_max",
    # Vía rápida: mide productos recién subidos en el momento (gasta cupo de ML y búsquedas pagas de Apify).
    "fast_ready_enabled",
    "fast_ready_daily_max",
    "fast_ready_apify_daily_max",
    # Sacan el freno de lo que no vendemos antes de activar o de mandar a buscar proveedor.
    "prohibidos_gate",
    "prohibidos_verify",
    # Cuánto tiene que empeorar una ficha mantenida para volver a la bandeja: subirlo a 100 apaga en silencio la
    # vigilancia de lo que se decidió mantener.
    "pm_review_worse_pct",
    # Deciden el color y qué es un rojo / «no rojo» firme. Con la reactivación automática ya no «solo deciden qué
    # entra»: bajar el verde, cambiar la política de tramos o aflojar la calidad del dato puede hacer que Hugo prenda
    # productos solo. Los del diagnóstico (pm_diag_*) y los días de espera del mail siguen abiertos.
    "pm_tier_policy",
    "pm_green_min_pct",
    "pm_yellow_min_pct",
    "pm_review_min_listings",
    "pm_review_min_sellers",
    # Además decide cada cuánto la cola re-busca (y paga en Apify) los rojos: bajarlo multiplica esas búsquedas.
    "pm_review_data_max_age_h",
    "pm_review_max_price_ratio",
    # Recálculo al cambiar en Vendure: lecturas a Vendure por día (el admin de Vendure las paga) de la cola y del vigía de
    # 30 min, y cuántos productos reactiva Hugo solo en Vendure por día.
    "pm_recalc_daily_max",
    "pm_recalc_watch_daily_max",
    "pm_recalc_reactivations_daily_max",
})


def _audit_costly_setting(request: Request, key: str, before: Any, after: Any) -> None:
    if key not in _COSTLY_SETTINGS or before == after:
        return
    from app.auth import COOKIE_NAME, session_username

    user = session_username(request.cookies.get(COOKIE_NAME)) or "(sin sesión)"
    try:
        with Session(engine) as session:
            session.add(AuditLog(
                action="setting_changed",
                source="manual",
                product_id="(settings)",
                detail=f"{user} cambió {key}: {before} → {after}"[:500],
                before=json.dumps({key: before}),
                after=json.dumps({key: after}),
            ))
            session.commit()
    except Exception:  # noqa: BLE001
        # El cambio ya quedó guardado: que el registro falle no lo deshace.
        log.exception("No se pudo registrar el cambio de %s en el audit log", key)


def _require_admin_for(request: Request, key: str) -> None:
    if key in _COSTLY_SETTINGS:
        from app.auth import require_admin

        require_admin(request)


@router.put("/api/settings/{key}")
async def update_setting(key: str, payload: SettingUpdate, request: Request) -> dict[str, Any]:
    """Actualiza un setting runtime. Persiste en DB y aplica en la próxima lectura."""
    _require_admin_for(request, key)
    before = runtime.get(key)
    try:
        new_value = runtime.set_value(key, payload.value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _audit_costly_setting(request, key, before, new_value)
    return {"key": key, "value": new_value, "ok": True}


@router.delete("/api/settings/{key}")
async def reset_setting(key: str, request: Request) -> dict[str, Any]:
    """Borra el override y vuelve al default del .env."""
    _require_admin_for(request, key)
    before = runtime.get(key)
    try:
        new_value = runtime.reset_to_default(key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _audit_costly_setting(request, key, before, new_value)
    return {"key": key, "value": new_value, "ok": True, "reset": True}


@router.post("/api/audit-log/dismiss-section")
async def dismiss_section(
    section: str | None = None,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Archiva (dismiss) en bloque todos los eventos NO descartados de una sección.

    Sirve para que tabs como "Enviados a Paco" o "Llegan de Orders" no se
    acumulen: una vez procesados, se archivan de una. No borra nada de Vendure
    ni de la DB, solo los saca del listado (dismissed=True).
    """
    from sqlalchemy import update as sa_update

    stmt = (
        sa_update(AuditLog)
        .where(AuditLog.dismissed.is_not(True))  # type: ignore[union-attr]
        .values(dismissed=True, dismissed_at=utcnow())
    )
    stmt = _apply_section_filter(stmt, section)
    result = session.execute(stmt)
    session.commit()
    return {"ok": True, "dismissed": int(result.rowcount or 0)}


class CommentBody(BaseModel):
    note: str = ""


@router.post("/api/audit-log/{event_id}/comment")
async def set_comment(
    event_id: int,
    payload: CommentBody,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Guarda (o borra, si viene vacío) el comentario libre de un evento."""
    entry = session.get(AuditLog, event_id)
    if not entry:
        raise HTTPException(404, "Evento no encontrado")
    text = (payload.note or "").strip()
    entry.note = text[:1000] or None
    session.add(entry)
    session.commit()
    return {"ok": True, "id": event_id, "note": entry.note}


@router.post("/api/audit-log/{event_id}/dismiss")
async def dismiss_event(
    event_id: int,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Marca un evento como descartado. No vuelve a aparecer en el listado por defecto."""
    entry = session.get(AuditLog, event_id)
    if not entry:
        raise HTTPException(404, "Evento no encontrado")
    entry.dismissed = True
    entry.dismissed_at = utcnow()
    session.add(entry)
    session.commit()
    return {"ok": True, "id": event_id}


@router.post("/api/audit-log/{event_id}/retry-paco")
async def retry_paco(
    event_id: int,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Reintenta enviar un evento a Paco (solo si tiene image_url guardada).

    Rutea igual que el /verify original: el `source` del evento decide Paco APP
    o Paco PRO (ver _PRO_SOURCES), y a PRO se le reenvía el callback_ctx /
    text_specs / use_browser guardados en `verify_ctx`. Antes todo reintento
    iba a Paco APP y sin callback: un pedido de Orders terminaba en la Paco
    equivocada y Paco no podía escribir de vuelta al quotation_item.

    Crea un nuevo AuditLog con el resultado (mismo `source`, para que caiga en
    la misma tab y cuente para la idempotencia) y descarta el original.

    409 si el evento viene de una consulta dedup_only (ver más abajo).
    """
    entry = session.get(AuditLog, event_id)
    if not entry:
        raise HTTPException(404, "Evento no encontrado")
    if not entry.product_image_url:
        raise HTTPException(400, "Este evento no tiene image_url para reintentar")

    ctx = _load_verify_ctx(entry)
    if ctx.get("dedup_only"):
        # Quien hizo la consulta (Luis, Paco PRO) ya manda —o no— a Paco por su
        # cuenta. Reintentar acá pagaría una segunda búsqueda, justo lo que
        # dedup_only evita.
        raise HTTPException(
            409,
            "Este evento es una consulta dedup_only: Hugo no manda a Paco, lo hace quien consultó. "
            "No se reintenta desde acá.",
        )
    source = entry.source or ctx.get("source") or "manual"
    is_pro = _is_pro_source(source)
    callback_ctx = ctx.get("callback_ctx") if isinstance(ctx.get("callback_ctx"), dict) else None
    destination = "PRO" if is_pro else "APP"
    if is_pro and callback_ctx is None:
        log.warning(
            "retry-paco #%s: evento PRO sin callback_ctx guardado; Paco PRO no va a "
            "poder escribir de vuelta al quotation_item", event_id,
        )

    try:
        if is_pro:
            result = await paco_integration.submit_pro(
                entry.product_image_url,
                callback_ctx=callback_ctx,
                text_specs=str(ctx.get("text_specs") or ""),
                use_browser=bool(ctx.get("use_browser")),
                product_link=entry.product_source_url,
            )
        else:
            hilo = motor_eventos.limpiar_hilo(ctx.get("hilo"))
            result = await paco_integration.submit(
                entry.product_image_url, product_url=entry.product_source_url,
                **({"hilo": hilo} if hilo else {}),
            )
        new_detail = (
            f"Reintento manual exitoso. '{(entry.product_name or '?')[:60]}' "
            f"enviado a Paco {destination} (search_id={result.search_id})"
        )
        new_after = json.dumps({"paco_search_id": result.search_id, "retry_of": event_id})
        session.add(AuditLog(
            action="verify_passed_to_paco",
            source=source,
            product_id=entry.product_id,
            detail=new_detail,
            after=new_after,
            verify_ctx=entry.verify_ctx,
            product_name=entry.product_name,
            product_code=entry.product_code,
            product_image_url=entry.product_image_url,
            product_source_url=entry.product_source_url,
        ))
        # Marcar el evento original como dismissed (ya se resolvió)
        _dismiss(entry)
        session.add(entry)
        session.commit()
        return {
            "ok": True,
            "paco": destination,
            "paco_search_id": result.search_id,
            "paco_status": result.status,
        }
    except paco_integration.PacoError as exc:
        session.add(AuditLog(
            action="paco_failed",
            source=source,
            product_id=entry.product_id,
            detail=f"Reintento manual a Paco {destination} falló: {str(exc)[:200]}",
            verify_ctx=entry.verify_ctx,
            product_name=entry.product_name,
            product_code=entry.product_code,
            product_image_url=entry.product_image_url,
            product_source_url=entry.product_source_url,
        ))
        session.commit()
        raise HTTPException(502, f"Paco {destination} rechazó el reintento: {exc}")


@router.get("/api/duplicates-stats")
async def duplicates_stats(
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Resumen agregado de los duplicados detectados:
    - cuántos hay
    - cuántos disparó cada estrategia (url / image / text)
    - score promedio por estrategia
    - distribución del score (>=0.99, 0.95-0.99, 0.90-0.95, <0.90)
    """
    rows = list(session.exec(
        select(AuditLog).where(
            AuditLog.action.in_(["duplicate_flagged", "duplicate_disabled"])  # type: ignore[attr-defined]
        )
    ))

    total = len(rows)
    by_strategy = {"url": 0, "image": 0, "text": 0}
    score_buckets = {"99-100": 0, "95-99": 0, "90-95": 0, "<90": 0}
    score_sums = {"url": 0.0, "image": 0.0, "text": 0.0}
    score_counts = {"url": 0, "image": 0, "text": 0}

    for r in rows:
        # Bucket por confidence
        c = r.confidence or 0.0
        if c >= 0.99:
            score_buckets["99-100"] += 1
        elif c >= 0.95:
            score_buckets["95-99"] += 1
        elif c >= 0.90:
            score_buckets["90-95"] += 1
        else:
            score_buckets["<90"] += 1

        # Si tiene `after` con scores detallados, los usamos
        if r.after:
            try:
                data = json.loads(r.after)
                for s in (data.get("matched_by") or []):
                    if s in by_strategy:
                        by_strategy[s] += 1
                for k, v in (data.get("per_strategy_scores") or {}).items():
                    if k in score_sums and v is not None:
                        score_sums[k] += float(v)
                        score_counts[k] += 1
                continue
            except (ValueError, TypeError):
                pass
        # Fallback: parsear el detail (eventos viejos)
        detail = (r.detail or "").lower()
        for s in by_strategy:
            if s in detail:
                by_strategy[s] += 1

    avg_score = {
        k: (score_sums[k] / score_counts[k]) if score_counts[k] else None
        for k in score_sums
    }

    return {
        "total_flagged": total,
        "by_strategy": by_strategy,
        "score_buckets": score_buckets,
        "average_score_per_strategy": avg_score,
        "hint": (
            "Si la mayoría tiene score 0.90-0.95, podés subir el threshold a 0.97 "
            "para reducir falsos positivos. Andá a Configuración."
        ),
    }


@router.post("/api/restore-duplicates")
async def restore_duplicates(
    request: Request,
    confirm: bool = False,
    safe: bool = True,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Re-habilita productos que Hugo deshabilitó (action='duplicate_disabled').

    Params:
      confirm — sin esto solo hace dry-run, no toca Vendure
      safe    — (default True) verifica antes que el producto esté ACTUALMENTE disabled.
                Si está enabled (porque vos ya lo activaste, o nunca lo deshabilitamos), lo deja.
                Si tiene before.enabled=False registrado (o sea Hugo NUNCA lo deshabilitó porque
                ya estaba off), lo respeta y NO lo toca.
    Solo un admin del dashboard (DASHBOARD_ADMINS), también para el dry-run.
    """
    user = require_admin(request)
    stmt = select(AuditLog).where(AuditLog.action == "duplicate_disabled")
    rows = list(session.exec(stmt))
    total = len(rows)

    # Construir mapa product_id → before_enabled (si está registrado)
    before_state: dict[str, bool | None] = {}
    for r in rows:
        if not r.product_id or r.product_id == PLACEHOLDER_NEW:
            continue
        before_state.setdefault(r.product_id, None)
        if r.before:
            try:
                data = json.loads(r.before)
                if "enabled" in data:
                    before_state[r.product_id] = bool(data["enabled"])
            except (ValueError, TypeError):
                pass

    unique_ids = sorted(before_state.keys())
    names = {r.product_id: r.product_name for r in rows if r.product_name}

    if not confirm:
        # Categorizar para preview
        explicit_was_enabled = [pid for pid, st in before_state.items() if st is True]
        explicit_was_disabled = [pid for pid, st in before_state.items() if st is False]
        unknown_state = [pid for pid, st in before_state.items() if st is None]
        return {
            "would_restore_max": len(unique_ids),
            "explicit_was_enabled": len(explicit_was_enabled),
            "explicit_was_disabled_skip": len(explicit_was_disabled),
            "unknown_state": len(unknown_state),
            "total_disable_events": total,
            "safe_mode": safe,
            "preview_ids": unique_ids[:20],
            "hint": (
                "Pasame ?confirm=true&safe=true para que: "
                "(1) ignore los que YO sé que vos ya tenías disabled, "
                "(2) verifique en Vendure que el producto esté actualmente disabled antes de tocarlo. "
                "Pasame ?confirm=true&safe=false para forzar todos (riesgo: reactivar productos que vos querías off)."
            ),
        }

    client = VendureClient()
    restored: list[str] = []
    skipped_was_disabled: list[str] = []
    skipped_already_enabled: list[str] = []
    skipped_prohibido: list[str] = []
    skipped_sin_nombre: list[str] = []
    skipped_sin_lista: list[str] = []
    skipped_descartado: list[str] = []
    failed: list[dict[str, str]] = []
    from app.pricing import descartes, price_review_actions

    discarded = descartes.ids()
    for pid in unique_ids:
        # 1) Si tenemos registro explícito de que estaba disabled, lo respetamos
        if before_state[pid] is False:
            skipped_was_disabled.append(pid)
            continue
        # Lo que una persona descartó del semáforo (dado de baja) no se prende en masa.
        if pid in discarded:
            skipped_descartado.append(pid)
            continue

        try:
            # 2) Modo seguro: verificar el estado actual antes de tocar
            if safe:
                current = await client.get_enabled_status(pid)
                if current is True:
                    # Ya está enabled, no hace falta hacer nada
                    skipped_already_enabled.append(pid)
                    continue
                if current is None:
                    failed.append({"product_id": pid, "error": "Producto no existe en Vendure"})
                    continue
            # 3) Lo que no vendemos no se vuelve a prender desde acá (con `prohibidos_gate`). Es una acción MASIVA: nadie
            #    mira producto por producto, así que vale lo mismo que para Hugo solo (`auto=True`): hace falta una lista
            #    completa y un nombre que mirar. El nombre es el de HOY en Vendure (el del evento viejo puede no serlo, o
            #    faltar); si no se puede leer, este producto no se restaura.
            if int(runtime.get("prohibidos_gate") or 0) == 1:
                today = await client.get_product_name(pid)
                banned = await price_review_actions.prohibido_check(pid, today, names.get(pid), auto=True)
                if banned is not None:
                    {price_review_actions.SIN_LISTA: skipped_sin_lista,
                     price_review_actions.SIN_NOMBRE: skipped_sin_nombre}.get(banned[0], skipped_prohibido).append(pid)
                    continue
            await client.enable_product(pid)
            restored.append(pid)
        except Exception as exc:  # noqa: BLE001
            failed.append({"product_id": pid, "error": f"{type(exc).__name__}: {exc}"[:200]})

    session.add(AuditLog(
        action="duplicates_restored_bulk",
        source="manual",
        product_id="(bulk)",
        detail=(
            f"Restauración masiva por {user} (safe={safe}): "
            f"{len(restored)} restaurados, "
            f"{len(skipped_was_disabled)} respetados (estaban disabled antes), "
            f"{len(skipped_already_enabled)} ya estaban enabled, "
            f"{len(skipped_prohibido)} frenados por la lista de lo que no vendemos, "
            f"{len(skipped_sin_nombre)} sin nombre que mirar, "
            f"{len(skipped_sin_lista)} sin lista completa, "
            f"{len(skipped_descartado)} descartados del semáforo, "
            f"{len(failed)} fallaron."
        ),
    ))
    session.commit()

    vendure_catalog.invalidate()  # cambió el enabled de varios productos
    return {
        "restored": len(restored),
        "skipped_was_disabled": len(skipped_was_disabled),
        "skipped_already_enabled": len(skipped_already_enabled),
        "skipped_prohibido": len(skipped_prohibido),
        "skipped_sin_nombre": len(skipped_sin_nombre),
        "skipped_sin_lista": len(skipped_sin_lista),
        "skipped_descartado": len(skipped_descartado),
        "failed": len(failed),
        "failed_details": failed[:10],
    }


def _dismiss(entry: AuditLog) -> None:
    entry.dismissed = True
    entry.dismissed_at = utcnow()


def _duplicate_disabled_row(entry: AuditLog, target: str, canonical: str | None, detail: str) -> AuditLog:
    """Fila `duplicate_disabled` para el producto `target` que se apagó en Vendure."""
    return AuditLog(
        action="duplicate_disabled",
        source="manual",
        product_id=target,
        related_product_id=canonical,
        disable_target_id=target,
        canonical_product_id=canonical,
        confidence=entry.confidence,
        detail=detail,
        before=json.dumps({"enabled": True}),
        after=json.dumps({"enabled": False}),
        product_name=entry.product_name,
        product_code=entry.product_code,
        product_image_url=entry.product_image_url,
        product_source_url=entry.product_source_url,
        related_product_name=entry.related_product_name,
        related_product_code=entry.related_product_code,
    )


def _duplicate_confirmed_row(entry: AuditLog, canonical: str | None, detail: str) -> AuditLog:
    """Fila `duplicate_confirmed`: el usuario confirmó, pero no había nada que apagar."""
    return AuditLog(
        action="duplicate_confirmed",
        source="manual",
        product_id=entry.product_id,
        related_product_id=entry.related_product_id,
        disable_target_id=None,
        canonical_product_id=canonical,
        confidence=entry.confidence,
        detail=detail,
        product_name=entry.product_name,
        product_code=entry.product_code,
        product_image_url=entry.product_image_url,
        product_source_url=entry.product_source_url,
        related_product_name=entry.related_product_name,
        related_product_code=entry.related_product_code,
    )


def _already_off_row(entry: AuditLog, target: str, canonical: str | None, how: str) -> AuditLog:
    """Fila `duplicate_confirmed` cuando el duplicado YA estaba apagado: no se tocó Vendure, pero queda dicho que `target`
    es un duplicado confirmado (`disable_target_id`), así la bandeja de precios no lo vuelve a prender. No es un
    `duplicate_disabled`: esas las cuentan las estadísticas y las restaura /api/restore-duplicates."""
    row = _duplicate_confirmed_row(entry, canonical, detail=(
        f"{how} como duplicado de #{canonical or '?'}. #{target} ya estaba deshabilitado en Vendure: no se tocó."))
    row.product_id = row.disable_target_id = target
    row.before = row.after = json.dumps({"enabled": False})
    return row


def _confirm_without_vendure(session: Session, entry: AuditLog, *, how: str) -> str | None:
    """Confirma un flag de /verify: el candidato nunca entró a Vendure, así que
    solo se registra y se archiva. Devuelve el id del original (informativo)."""
    canonical = canonical_for(entry)
    session.add(_duplicate_confirmed_row(
        entry, canonical,
        detail=(
            f"{how}: '{(entry.product_name or '?')[:60]}' era duplicado de "
            f"#{canonical or '?'}. El candidato nunca entró a Vendure; el original "
            f"sigue activo. No se tocó nada en Vendure."
        ),
    ))
    _dismiss(entry)
    session.add(entry)
    return canonical


@router.post("/api/duplicates/bulk-confirm")
async def bulk_confirm_duplicates(
    request: Request,
    min_confidence: float = Query(0.99, ge=0.9, le=1.0),
    confirm: bool = False,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Confirma en bloque los duplicados flagged con confianza >= min_confidence.

    Sin `confirm=true` es un dry-run (solo dice cuántos tocaría). Con confirm=true:
      · eventos de la auditoría de catálogo → deshabilita en Vendure el producto
        MÁS NUEVO (`disable_target_id`), guardando estado previo para revertir, y
        archiva el evento. El canónico no se toca nunca.
      · eventos de /verify (el candidato nunca entró a Vendure) → solo registra la
        confirmación y archiva. El único id que traen es el del producto ORIGINAL,
        y apagarlo era justo el bug.
    Sirve para limpiar el backlog de duplicados de alta confianza rápido.
    Solo un admin del dashboard (DASHBOARD_ADMINS), también para el dry-run.
    """
    user = require_admin(request)
    stmt = select(AuditLog).where(
        AuditLog.action == "duplicate_flagged",
        AuditLog.dismissed.is_not(True),  # type: ignore[union-attr]
        AuditLog.confidence >= min_confidence,  # type: ignore[operator]
    )
    rows = [r for r in session.exec(stmt) if r.product_id and r.product_id != PLACEHOLDER_NEW]
    to_disable: list[tuple[AuditLog, str]] = []
    confirm_only: list[AuditLog] = []
    for r in rows:
        target = disable_target_for(r)
        if target is None:
            confirm_only.append(r)
        else:
            to_disable.append((r, target))

    if not confirm:
        return {
            "would_disable": len(to_disable),
            "would_confirm_only": len(confirm_only),
            "min_confidence": min_confidence,
            "preview_ids": [t for _, t in to_disable[:20]],
            "hint": (
                "Pasá ?confirm=true&min_confidence=0.99 para confirmarlos. Solo los de la "
                "auditoría de catálogo deshabilitan algo en Vendure (el producto más nuevo); "
                "los de /verify se archivan sin tocar Vendure."
            ),
        }

    client = VendureClient()
    disabled: list[str] = []
    confirmed_only: list[str] = []
    skipped_already_disabled: list[str] = []
    failed: list[dict[str, str]] = []
    how = f"Confirmado en bloque por {user} (confianza >= {min_confidence:.0%})"

    for entry in confirm_only:
        _confirm_without_vendure(session, entry, how=how)
        confirmed_only.append(entry.product_id)

    for entry, target in to_disable:
        canonical = canonical_for(entry)
        try:
            previous = await client.get_enabled_status(target)
        except Exception as exc:  # noqa: BLE001
            failed.append({"product_id": target, "error": f"{type(exc).__name__}: {exc}"[:150]})
            continue
        if previous is None:
            failed.append({"product_id": target, "error": "No existe en Vendure"})
            continue
        if previous is False:
            session.add(_already_off_row(entry, target, canonical, how))
            _dismiss(entry)
            session.add(entry)
            skipped_already_disabled.append(target)
            continue
        try:
            await client.disable_product(target)
        except Exception as exc:  # noqa: BLE001
            failed.append({"product_id": target, "error": f"{type(exc).__name__}: {exc}"[:150]})
            continue
        session.add(_duplicate_disabled_row(
            entry, target, canonical,
            detail=(
                f"{how} como duplicado de #{canonical}. "
                f"Deshabilitado #{target} en Vendure; #{canonical} se conserva."
            ),
        ))
        _dismiss(entry)
        session.add(entry)
        disabled.append(target)

    session.commit()
    if disabled:
        vendure_catalog.invalidate()
    return {
        "disabled": len(disabled),
        "confirmed_only": len(confirmed_only),
        "skipped_already_disabled": len(skipped_already_disabled),
        "failed": len(failed),
        "failed_details": failed[:10],
    }


@router.post("/api/audit-log/{event_id}/confirm-duplicate")
async def confirm_duplicate(
    event_id: int,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Confirma un duplicado flagged.

    Qué pasa depende de dónde nació el flag (ver app/dedup/confirm_target.py):
      · auditoría de catálogo → deshabilita en Vendure el producto MÁS NUEVO
        (`disable_target_id`), nunca el canónico. Antes de tocar, lee el `enabled`
        actual y lo guarda en `before` para poder restaurarlo.
      · /verify → el candidato nunca entró a Vendure; el único id de la fila es el
        del producto ORIGINAL. Se registra la confirmación y se archiva el evento,
        sin tocar Vendure.
    Solo un admin del dashboard (DASHBOARD_ADMINS).
    """
    how = f"Confirmado manualmente por {require_admin(request)}"
    entry = session.get(AuditLog, event_id)
    if not entry:
        raise HTTPException(404, "Evento no encontrado")
    if entry.action != "duplicate_flagged":
        raise HTTPException(400, "Solo se puede confirmar eventos de tipo duplicate_flagged")
    if not entry.product_id or entry.product_id == PLACEHOLDER_NEW:
        raise HTTPException(400, "El evento no tiene product_id válido")

    target = disable_target_for(entry)
    if target is None:
        canonical = _confirm_without_vendure(session, entry, how=how)
        session.commit()
        return {
            "ok": True,
            "action": "confirmed",
            "vendure_action": "none",
            "canonical_product_id": canonical,
            "reason": "El candidato nunca entró a Vendure; el original sigue activo",
        }

    canonical = canonical_for(entry)
    client = VendureClient()
    try:
        previous_enabled = await client.get_enabled_status(target)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"No pude leer estado actual de Vendure: {exc}")

    if previous_enabled is None:
        raise HTTPException(404, "Producto no existe en Vendure")
    if previous_enabled is False:
        # Ya estaba disabled: no se toca Vendure, pero queda la confirmación (y se descarta el flag)
        session.add(_already_off_row(entry, target, canonical, how))
        _dismiss(entry)
        session.add(entry)
        session.commit()
        return {"ok": True, "action": "no-op", "reason": "Producto ya estaba disabled en Vendure"}

    try:
        await client.disable_product(target)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"No pude deshabilitar en Vendure: {exc}")

    # Nuevo evento duplicate_disabled con tracking del estado previo
    session.add(_duplicate_disabled_row(
        entry, target, canonical,
        detail=(
            f"{how} como duplicado de #{canonical}. "
            f"Deshabilitado #{target} en Vendure; #{canonical} se conserva."
        ),
    ))
    # El evento original se descarta (ya se actuó sobre él)
    _dismiss(entry)
    session.add(entry)
    session.commit()

    vendure_catalog.invalidate()  # el catálogo cacheado ya no refleja este disable
    return {
        "ok": True,
        "action": "disabled",
        "vendure_action": "disable",
        "product_id": target,
        "canonical_product_id": canonical,
    }


@router.post("/api/audit-log/{event_id}/confirm-disable-bx")
async def confirm_disable_bx(
    event_id: int,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Confirma un bx_no_image_flagged: deshabilita el producto en Vendure.

    Mismo patrón que confirm-duplicate, pero para productos con nombre 'BX…' sin imagen.
    Solo un admin del dashboard (DASHBOARD_ADMINS).
    """
    how = f"Confirmado manualmente por {require_admin(request)}"
    entry = session.get(AuditLog, event_id)
    if not entry:
        raise HTTPException(404, "Evento no encontrado")
    if entry.action != "bx_no_image_flagged":
        raise HTTPException(400, "Solo se puede confirmar eventos de tipo bx_no_image_flagged")
    if not entry.product_id or entry.product_id == "(nuevo)":
        raise HTTPException(400, "El evento no tiene product_id válido")

    client = VendureClient()
    try:
        previous_enabled = await client.get_enabled_status(entry.product_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"No pude leer estado actual de Vendure: {exc}")

    if previous_enabled is None:
        raise HTTPException(404, "Producto no existe en Vendure")
    if previous_enabled is False:
        # No se toca Vendure, pero queda la confirmación: así la bandeja de precios no lo vuelve a prender.
        session.add(AuditLog(
            action="bx_no_image_disabled", source="manual", product_id=entry.product_id,
            detail=(f"{how}: nombre '{entry.product_name}' empezaba por BX y no tenía imagen. "
                    "Ya estaba deshabilitado en Vendure: no se tocó."),
            before=json.dumps({"enabled": False}), after=json.dumps({"enabled": False}),
            product_name=entry.product_name, product_code=entry.product_code,
            product_image_url=entry.product_image_url, product_source_url=entry.product_source_url,
        ))
        entry.dismissed = True
        entry.dismissed_at = utcnow()
        session.add(entry)
        session.commit()
        return {"ok": True, "action": "no-op", "reason": "Producto ya estaba disabled en Vendure"}

    try:
        await client.disable_product(entry.product_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"No pude deshabilitar en Vendure: {exc}")

    session.add(AuditLog(
        action="bx_no_image_disabled",
        source="manual",
        product_id=entry.product_id,
        detail=(
            f"{how}: nombre '{entry.product_name}' empezaba por BX y no tenía imagen. "
            "Deshabilitado en Vendure."
        ),
        before=json.dumps({"enabled": True}),
        after=json.dumps({"enabled": False}),
        product_name=entry.product_name,
        product_code=entry.product_code,
        product_image_url=entry.product_image_url,
        product_source_url=entry.product_source_url,
    ))
    entry.dismissed = True
    entry.dismissed_at = utcnow()
    session.add(entry)
    session.commit()

    vendure_catalog.invalidate()
    return {"ok": True, "action": "disabled", "product_id": entry.product_id}


@router.get("/api/products/{product_id}/history")
async def product_history(
    product_id: str,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Timeline completo del producto: todos los eventos de Hugo en orden cronológico."""
    stmt = (
        select(AuditLog)
        .where(AuditLog.product_id == product_id)
        .order_by(AuditLog.created_at.asc())
    )
    events = [_humanize(e) for e in session.exec(stmt)]
    # Estado actual real en Vendure
    try:
        client = VendureClient()
        current_enabled = await client.get_enabled_status(product_id)
        current = {
            "exists_in_vendure": current_enabled is not None,
            "enabled": current_enabled,
        }
    except Exception as exc:  # noqa: BLE001
        current = {"exists_in_vendure": None, "enabled": None, "error": str(exc)[:200]}

    return {
        "product_id": product_id,
        "current_state_in_vendure": current,
        "total_events": len(events),
        "events": events,
    }


@router.get("/api/debug-config", dependencies=[Depends(verify_admin_api_key)])
async def debug_config() -> dict[str, Any]:
    """Diagnóstico: dice qué env vars están seteadas (sin exponer los valores).

    Útil para verificar desde fuera del container que la config está completa
    sin necesidad de entrar a Coolify ni mirar logs.

    Doble llave a propósito: el login del dashboard (cookie) MÁS la X-API-Key
    de un cliente admin (HUGO_ADMIN_CLIENTS); la de Luis o la del app no
    alcanzan. Aunque los valores van enmascarados, el mapa de qué credenciales
    existen es reconocimiento útil para un atacante, y esta ruta no puede quedar
    expuesta por una sola variable de entorno mal seteada.
    """
    from app.config import get_settings
    s = get_settings()

    def _mask(v: str | None) -> dict[str, Any]:
        # No exponemos ningún fragmento del secreto: solo si está seteado y su
        # longitud. Suficiente para diagnosticar config sin filtrar valores.
        if not v:
            return {"set": False, "length": 0}
        return {"set": True, "length": len(v)}

    def _host(url: str | None) -> str | None:
        # Solo el host: las URLs de webhook llevan el token en el path y la de
        # la DB lleva usuario y contraseña antes del @. Si la contraseña tiene
        # "/", "#" o "?" sin escapar, urlparse corta el netloc antes del @ y el
        # "hostname" que devuelve es el usuario (o un pedazo de la contraseña).
        # Si hay algún @ fuera del netloc no se sabe dónde está el host: None.
        from urllib.parse import urlparse  # noqa: PLC0415

        if not url:
            return None
        try:
            parsed = urlparse(url)
        except ValueError:
            return None
        if url.count("@") != parsed.netloc.count("@"):
            return None
        return parsed.hostname

    def _exc_type(err: str) -> str | None:
        # last_anthropic_error es "<modelo>: <TipoDeExcepción>: <mensaje>". El
        # tipo alcanza para diagnosticar (auth, rate limit, modelo inexistente);
        # el mensaje puede traer pedazos del request o de la key.
        parts = err.split(": ", 2)
        return parts[1] if len(parts) == 3 and parts[1].isidentifier() else None

    # Estado del browser (Camoufox), separando los 3 modos de falla:
    #   flag off      → BROWSER_FETCH_ENABLED no está en true (runtime)
    #   package False → no se instaló .[browser] (INSTALL_BROWSER no era true al build)
    #   binary None   → el paquete está pero falta `python -m camoufox fetch`
    # Si los tres están OK y aun así cae a foto prestada, es ML bloqueando por IP.
    from app.ingest import browser_fetch  # noqa: PLC0415
    from app.dedup.vision_rerank import (  # noqa: PLC0415
        _supports_adaptive_effort as _vision_supports_adaptive_effort,
        last_anthropic_error as _vision_last_anthropic_error,
    )

    browser_pkg = True
    browser_binary: str | None = None
    try:
        from camoufox import pkgman  # noqa: PLC0415

        try:
            browser_binary = pkgman.installed_verstr()
        except Exception:  # noqa: BLE001
            browser_binary = None
    except Exception:  # noqa: BLE001
        browser_pkg = False

    vision_err = _vision_last_anthropic_error()
    return {
        "browser": {
            "enabled_flag": s.browser_fetch_enabled,
            "package_importable": browser_pkg,
            "binary_installed": browser_binary,
            "available": browser_fetch.available(),
            # Solo si hay proxy configurado, sin exponer credenciales.
            "proxy_set": bool((s.browser_proxy or "").strip()),
        },
        # `adaptive_effort` existe solo en el código con el fix de Haiku: si este
        # bloque aparece con ese campo, el build tiene commit 6b14802. Sirve de
        # fingerprint para distinguir "restart sin rebuild" de "código nuevo vivo".
        "vision": {
            "provider": s.vision_provider,
            "model": s.vision_model,
            "effort": s.vision_effort,
            "adaptive_effort": _vision_supports_adaptive_effort(s.vision_model),
            # Último error del call a Anthropic (set=False si el último anduvo):
            # solo el tipo de excepción, nunca el texto.
            "last_anthropic_error": {**_mask(vision_err), "type": _exc_type(vision_err)},
        },
        "vendure": {
            "api_url": s.vendure_api_url,
            "bearer": _mask(s.vendure_bearer),
            "channel_token": _mask(s.vendure_channel_token),
            "user": _mask(s.vendure_user),
            "pass": _mask(s.vendure_pass),
            "source_url_field": s.vendure_source_url_field,
        },
        "rapidapi": {
            "key": _mask(s.rapidapi_key),
            "host": s.otapi_1688_host,
        },
        "hugo_auth": {
            "api_key": _mask(s.hugo_api_key),
            # Solo los NOMBRES de los clientes con key (HUGO_API_KEYS), nunca las keys.
            "clients": sorted(configured_api_keys().keys()),
        },
        "paco": {
            "url": s.paco_url,
            "api_key": _mask(s.paco_api_key),
            "submit_path": s.paco_submit_path,
            "cf_client_id": _mask(s.paco_cf_client_id),
            "cf_client_secret": _mask(s.paco_cf_client_secret),
        },
        "alerts": {
            "smtp_host": s.alert_smtp_host,
            "smtp_user": _mask(s.alert_smtp_user),
            "smtp_pass": _mask(s.alert_smtp_pass),
            "email_to": _mask(s.alert_email_to),
            "webhook_url": {**_mask(s.alert_webhook_url), "host": _host(s.alert_webhook_url)},
        },
        "database": {
            "host": _host(s.database_url),
            "is_postgres": s.database_url.startswith("postgresql"),
        },
    }


@router.get("/api/sections")
async def section_counts(
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Conteos de cada sección/tab del dashboard (excluye descartados).

    Antes: 1 COUNT por sección (13 queries por request, cada 15s). Ahora:
    2 GROUP BY (por action y por source) + 1 LIKE por cada sección con
    `detail_contains`. La mayoría de los conteos salen en memoria.
    """
    not_dismissed = AuditLog.dismissed.is_not(True)  # type: ignore[union-attr]

    # Conteos agregados en una sola pasada cada uno.
    action_counts: dict[str, int] = {
        a: c
        for a, c in session.exec(
            select(AuditLog.action, func.count(AuditLog.id)).where(not_dismissed).group_by(AuditLog.action)  # type: ignore[arg-type]
        )
    }
    source_counts: dict[str, int] = {
        (src or ""): c
        for src, c in session.exec(
            select(AuditLog.source, func.count(AuditLog.id)).where(not_dismissed).group_by(AuditLog.source)  # type: ignore[arg-type]
        )
    }
    total = sum(action_counts.values())

    out: dict[str, Any] = {}
    for key, s in SECTIONS.items():
        if s.get("detail_contains"):
            # Necesita LIKE — una query puntual (solo 2 secciones la usan).
            stmt = select(func.count(AuditLog.id)).where(not_dismissed)  # type: ignore[arg-type]
            stmt = _apply_section_filter(stmt, key)
            count = session.exec(stmt).one() or 0
        elif s["source"]:
            src = s["source"]
            if isinstance(src, (list, tuple, set)):
                count = sum(source_counts.get(x, 0) for x in src)
            else:
                count = source_counts.get(src, 0)
        elif s["actions"]:
            count = sum(action_counts.get(a, 0) for a in s["actions"])
        else:  # "all"
            count = total
        out[key] = {"label": s["label"], "count": count}
    return out


@router.get("/api/health-metrics")
async def health_metrics(
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Salud del sistema: budget OTAPI, tasa de éxito con Paco, últimas auditorías,
    tamaño del cache de imágenes. Para ver el estado de un vistazo."""
    from app.db.models import ImageHashCache, Setting
    from app.pricing import price_monitor
    from app.pricing.source_check import otapi_budget_status

    def _count(*where) -> int:
        stmt = select(func.count(AuditLog.id))  # type: ignore[arg-type]
        for w in where:
            stmt = stmt.where(w)
        return session.exec(stmt).one() or 0

    passed = _count(AuditLog.action == "verify_passed_to_paco")
    failed = _count(AuditLog.action == "paco_failed")
    total_paco = passed + failed
    paco_rate = (passed / total_paco) if total_paco else None

    last_price = session.exec(
        select(PriceHistory.captured_at).order_by(PriceHistory.captured_at.desc()).limit(1)
    ).first()
    dedup_marker = session.get(Setting, "_meta:last_dedup_updated_at")
    image_hashes_db = session.exec(select(func.count(ImageHashCache.url))).one() or 0  # type: ignore[arg-type]

    from app.dedup.image_hash import _HASH_CACHE  # tamaño del L1 en memoria

    return {
        "otapi_budget": otapi_budget_status(),
        "paco": {
            "passed": passed,
            "failed": failed,
            "success_rate": paco_rate,
        },
        "duplicates": {
            "pending_flagged": _count(
                AuditLog.action == "duplicate_flagged",
                AuditLog.dismissed.is_not(True),  # type: ignore[union-attr]
            ),
            "disabled_total": _count(AuditLog.action == "duplicate_disabled"),
        },
        "quality_pending": _count(
            AuditLog.action == "quality_issue_found",
            AuditLog.dismissed.is_not(True),  # type: ignore[union-attr]
        ),
        "errors_pending": _count(
            AuditLog.action == "error",
            AuditLog.dismissed.is_not(True),  # type: ignore[union-attr]
        ),
        "image_hash_cache": {"in_memory": len(_HASH_CACHE), "persisted": image_hashes_db},
        "last_price_snapshot": (last_price.isoformat() + "Z") if last_price else None,
        "last_dedup_marker": dedup_marker.value if dedup_marker else None,
        "price_monitor": price_monitor.summary(),
    }


@router.get("/api/status")
async def dashboard_status(
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Resumen agregado para el dashboard: conteos, último audit y eventos recientes."""
    now = utcnow()
    last_24h = now - timedelta(hours=24)
    last_7d = now - timedelta(days=7)

    # Conteos
    products_tracked = session.exec(
        select(func.count(func.distinct(PriceHistory.product_id)))  # type: ignore[arg-type]
    ).one() or 0
    snapshots_total = session.exec(select(func.count(PriceHistory.id))).one() or 0  # type: ignore[arg-type]
    alerts_24h = session.exec(
        select(func.count(AuditLog.id)).where(  # type: ignore[arg-type]
            AuditLog.action == "price_flagged",
            AuditLog.created_at >= last_24h,
        )
    ).one() or 0
    duplicates_7d = session.exec(
        select(func.count(AuditLog.id)).where(  # type: ignore[arg-type]
            AuditLog.action == "duplicate_disabled",
            AuditLog.created_at >= last_7d,
        )
    ).one() or 0
    last_audit = session.exec(
        select(PriceHistory.captured_at).order_by(PriceHistory.captured_at.desc()).limit(1)
    ).first()

    # Estado actual de los locks para que el dashboard muestre "trabajando"
    from app.scheduler.jobs import audit_dupes_lock, audit_prices_lock
    in_progress = {
        "prices": audit_prices_lock.locked(),
        "duplicates": audit_dupes_lock.locked(),
    }

    # Últimos 15 eventos para mostrar
    recent = session.exec(
        select(AuditLog).order_by(AuditLog.created_at.desc()).limit(15)
    )
    events = [_humanize(e) for e in recent]

    return {
        "agent": "Hugo",
        "status": "healthy",
        "now": now.isoformat() + "Z",
        "metrics": {
            "products_tracked": products_tracked,
            "snapshots_total": snapshots_total,
            "alerts_last_24h": alerts_24h,
            "duplicates_last_7d": duplicates_7d,
            "audit_in_progress": in_progress,
        },
        "last_audit": (last_audit.isoformat() + "Z") if last_audit else None,
        "recent_events": events,
    }


@router.post("/api/vision-compare")
async def vision_compare_dashboard(payload: dict[str, Any]) -> dict[str, Any]:
    """Comparador de proveedores de visión, para el dashboard.

    Mismo trabajo que `/app/vision-compare`, pero autenticado por la cookie de
    sesión: `/app/` está exento del middleware de auth (el app entra con
    X-API-Key), así que el dashboard no puede pegarle a esa ruta.
    """
    from app.api.app_routes import AppLookupRequest, run_vision_compare

    url = (payload.get("url") or "").strip()
    image_url = (payload.get("image_url") or "").strip()
    return await run_vision_compare(AppLookupRequest(url=url or None, image_url=image_url or None))


@router.post("/api/estimate-test")
async def estimate_test_dashboard(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    """Prueba del estimado por foto desde el dashboard (sesión de un admin).

    Corre el estimado completo sobre un link o una foto y devuelve también el
    detalle interno (candidatos, tiempos por paso, costo). GASTA (Apify, Qwen,
    OTAPI): cuenta para el cupo global del estimado y tiene además un tope por
    usuario y por día (ESTIMATE_TEST_USER_DAILY_LIMIT), aparte del de visitantes.
    """
    from app.api.app_routes import run_estimate_test
    from app.auth import require_admin
    from app.config import get_settings
    from app.estimate import identity, limits

    user = require_admin(request)
    url = payload.get("url") if isinstance(payload.get("url"), str) else ""
    image_url = payload.get("image_url") if isinstance(payload.get("image_url"), str) else ""
    url, image_url = url.strip()[:2048], image_url.strip()[:2048]
    # Validar ANTES de reservar: un pedido mal armado no gasta una prueba.
    problem = _estimate_test_input_problem(url, image_url)
    if problem:
        raise HTTPException(status_code=422, detail=problem)
    cap = int(get_settings().estimate_test_user_daily_limit)
    try:
        scope = f"dash:{identity.hash_value('user', user.strip().lower())}"
    except identity.SaltMissing:
        raise HTTPException(status_code=503, detail="Falta ESTIMATE_HASH_SALT en el servidor.")
    if not await asyncio.to_thread(limits.reserve, scope, cap):
        raise HTTPException(
            status_code=429,
            detail=f"Llegaste al tope de {cap} pruebas del estimado por hoy.",
            headers={"Retry-After": str(limits.seconds_until_midnight())},
        )

    return await run_estimate_test(url, image_url)


def _estimate_test_input_problem(url: str, image_url: str) -> str | None:
    """Qué está mal en el pedido de /api/estimate-test, o None."""
    from urllib.parse import urlsplit

    from app.estimate import images

    if not url and not image_url:
        return "Mandá `url` (publicación) o `image_url` (foto)."
    if url:
        try:
            parts = urlsplit(url)
        except ValueError:
            parts = None
        if parts is None or parts.scheme not in ("http", "https") or not parts.hostname:
            return "`url` tiene que ser un link http(s)."
    if image_url and not images.allowed_search_image(image_url):
        return ("`image_url` tiene que ser una foto https de Mercado Libre, Alibaba o del "
                "bucket propio (ESTIMATE_UPLOAD_IMAGE_PREFIXES).")
    return None
