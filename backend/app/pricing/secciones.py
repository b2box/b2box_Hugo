"""Solo Mascotas y Hogar: qué productos mira el semáforo y la cola de búsquedas de ML (Apify, Lens, la Mac).

Con `pm_only_sections = 1` son los de las colecciones de Vendure de `PM_ONLY_COLLECTIONS` (con sus hijas); con 0, todo el
catálogo (None = sin filtro). Prendido NUNCA cae a «todo el catálogo» (gastaría la plata que el filtro ahorra):
`allowed_product_ids` LANZA si no hay slugs, si Vendure no responde o si las colecciones vienen sin productos, y quien
la llama no mide ni busca nada."""

from __future__ import annotations

import asyncio
import time

from app import runtime
from app.config import get_settings
from app.vendure.client import VendureClient

CACHE_TTL_S = 30 * 60
# Una falla de Vendure se recuerda un rato: la Mac y el dashboard no le pegan en cada pedido mientras está caído.
FAILURE_TTL_S = 60

# (cuándo, slugs, ids o la falla): el job de Apify, el semáforo y la Mac comparten la lectura.
_cache: tuple[float, tuple[str, ...], frozenset[str] | Exception] | None = None
_lock: asyncio.Lock | None = None
_lock_loop: asyncio.AbstractEventLoop | None = None


def _slugs() -> tuple[str, ...]:
    return tuple(s.strip() for s in get_settings().pm_only_collections.split(",") if s.strip())


def _get_lock() -> asyncio.Lock:
    """Un lock por event loop (uno en prod; los tests abren uno por test)."""
    global _lock, _lock_loop
    loop = asyncio.get_running_loop()
    if _lock is None or _lock_loop is not loop:
        _lock, _lock_loop = asyncio.Lock(), loop
    return _lock


def _cached(slugs: tuple[str, ...]) -> set[str] | None:
    """Lo vigente del caché para estos slugs (re-lanza la falla recordada), o None si hay que leer."""
    if _cache is None or _cache[1] != slugs:
        return None
    at, _, value = _cache
    ttl = FAILURE_TTL_S if isinstance(value, Exception) else CACHE_TTL_S
    if time.monotonic() - at >= ttl:
        return None
    if isinstance(value, Exception):
        raise value
    return set(value)


async def allowed_product_ids() -> set[str] | None:
    """Los ids de producto que se miden, o None si el filtro está apagado. Lanza si no se pueden saber."""
    global _cache
    if not int(runtime.get("pm_only_sections") or 0):
        return None
    slugs = _slugs()
    if not slugs:
        raise ValueError("pm_only_sections = 1 pero PM_ONLY_COLLECTIONS no tiene ningún slug")
    hit = _cached(slugs)
    if hit is not None:
        return hit
    async with _get_lock():          # los que llegan a la vez esperan la misma lectura
        hit = _cached(slugs)
        if hit is not None:
            return hit
        try:
            ids = await VendureClient().product_ids_in_collections(list(slugs))
        except Exception as exc:
            _cache = (time.monotonic(), slugs, exc)
            raise
        if not ids:                  # no se guarda: puede ser un momento a mitad de una reorganización
            raise ValueError(f"las colecciones {', '.join(slugs)} no tienen productos en Vendure")
        _cache = (time.monotonic(), slugs, frozenset(ids))
        return set(ids)


def clear_cache() -> None:
    global _cache
    _cache = None
