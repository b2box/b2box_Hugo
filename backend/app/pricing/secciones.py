"""Solo Mascotas y Hogar: qué productos mira el semáforo y la cola de búsquedas de ML (Apify, Lens, la Mac).

Con `pm_only_sections = 1` son los de las colecciones de Vendure de `PM_ONLY_COLLECTIONS` (con sus hijas); con 0 o sin
slugs, todo el catálogo (None = sin filtro). Si Vendure no responde, `allowed_product_ids` LANZA: quien la llama no mide ni
busca nada (caer a «todo el catálogo» gastaría la plata que el filtro ahorra)."""

from __future__ import annotations

import time

from app import runtime
from app.config import get_settings
from app.vendure.client import VendureClient

CACHE_TTL_S = 30 * 60

# (cuándo, slugs, ids): el job de Apify, el semáforo y la Mac comparten la lectura.
_cache: tuple[float, tuple[str, ...], frozenset[str]] | None = None


def _slugs() -> tuple[str, ...]:
    return tuple(s.strip() for s in get_settings().pm_only_collections.split(",") if s.strip())


async def allowed_product_ids() -> set[str] | None:
    """Los ids de producto que se miden, o None si no hay filtro. Lanza si no se pudieron leer de Vendure."""
    global _cache
    slugs = _slugs()
    if not int(runtime.get("pm_only_sections") or 0) or not slugs:
        return None
    now = time.monotonic()
    if _cache is not None and _cache[1] == slugs and now - _cache[0] < CACHE_TTL_S:
        return set(_cache[2])
    ids = await VendureClient().product_ids_in_collections(list(slugs))
    _cache = (now, slugs, frozenset(ids))
    return set(ids)


def clear_cache() -> None:
    global _cache
    _cache = None
