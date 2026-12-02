"""«Descartar» del semáforo: una persona saca un producto (en general uno que dio de baja en Vendure) y Hugo deja de
ocuparse de él.

Un producto descartado (tabla `semaforo_descarte`) que está APAGADO en Vendure:

  * no sale en la tabla ni en los contadores del semáforo (salvo con el filtro «Descartados»);
  * no se mide en la corrida de la noche ni en la manual (`price_monitor._evaluate_catalog`);
  * no entra en la cola de búsquedas de ML (Apify, Lens, la Mac: `oficina_ml.build_queue`, `ml_lens.eligible`) ni lo
    rescata `oficina_ml.restore_greens`.

Si alguien lo vuelve a PUBLICAR, se mide y se busca como cualquier otro (la protección del rojo sigue andando) y se ve en
la tabla con la marca «descartado pero publicado». Siempre, prendido o no: Hugo NUNCA lo activa solo (el portón lo saltea,
`price_review_actions.act` frena toda activación automática) y la restauración masiva de duplicados no lo prende.

Lo deciden quienes deciden en la bandeja (o un admin). «Volver a medir» borra la fila y todo vuelve a ser como antes.
Cada cambio deja una fila en el audit log con quién."""

from __future__ import annotations

import json
import logging

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.clock import utcnow
from app.db.models import AuditLog, MarketPriceSnapshot, SemaforoDescarte
from app.db.session import engine

log = logging.getLogger(__name__)

REASON_MAX = 200


def ids(s: Session | None = None) -> set[str]:
    """Los productos descartados."""
    if s is None:
        with Session(engine) as own:
            return ids(own)
    return set(s.exec(select(SemaforoDescarte.product_id)).all())


def is_discarded(product_id: str) -> bool:
    with Session(engine) as s:
        return s.get(SemaforoDescarte, product_id) is not None


def subquery():
    """Para filtrar en SQL: `MarketPriceSnapshot.product_id.in_(descartes.subquery())`."""
    return select(SemaforoDescarte.product_id)


def as_dict(row: SemaforoDescarte) -> dict:
    return {"by": row.discarded_by, "at": row.discarded_at.isoformat() + "Z", "reason": row.reason}


def _audit(s: Session, product_id: str, action: str, detail: str, before: dict | None, after: dict | None) -> None:
    last = s.exec(select(MarketPriceSnapshot).where(MarketPriceSnapshot.product_id == product_id)
                  .order_by(MarketPriceSnapshot.id.desc()).limit(1)).first()  # type: ignore[union-attr]
    s.add(AuditLog(action=action, source="semaforo", product_id=product_id, detail=detail[:500],
                   before=json.dumps(before) if before else None, after=json.dumps(after) if after else None,
                   product_name=last.product_name if last else None, product_code=last.product_code if last else None,
                   product_image_url=last.product_image_url if last else None, notified=True))


def discard(product_id: str, actor: str | None, reason: str | None) -> tuple[dict, bool]:
    """Descarta el producto. Devuelve (el descarte, si es nuevo). Idempotente: dos clicks dejan uno solo."""
    with Session(engine) as s:
        row = s.get(SemaforoDescarte, product_id)
        if row is not None:
            return as_dict(row), False
        row = SemaforoDescarte(product_id=product_id, discarded_by=actor, discarded_at=utcnow(), reason=reason)
        s.add(row)
        _audit(s, product_id, "semaforo_descartado",
               f"Semáforo: {actor or 'alguien'} descartó el producto" + (f" ({reason})" if reason else ""),
               None, {"by": actor, "reason": reason})
        try:
            s.commit()
        except IntegrityError:            # otra pestaña lo descartó en este instante
            s.rollback()
            row = s.get(SemaforoDescarte, product_id)
            return (as_dict(row), False) if row else ({}, False)
        s.refresh(row)
        return as_dict(row), True


def undo(product_id: str, actor: str | None) -> bool:
    """«Volver a medir»: borra el descarte. False si no estaba descartado."""
    with Session(engine) as s:
        row = s.get(SemaforoDescarte, product_id)
        if row is None:
            return False
        before = as_dict(row)
        s.delete(row)
        _audit(s, product_id, "semaforo_descarte_deshecho",
               f"Semáforo: {actor or 'alguien'} volvió a medir el producto (descartado por {row.discarded_by or '?'})",
               before, None)
        s.commit()
        return True
