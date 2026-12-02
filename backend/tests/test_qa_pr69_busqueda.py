"""QA PR #69: casos que los tests del PR no cubrían (guardia por red, fila real sin listingUrl, respaldo del juez sin
filtrar keys, y la asignación de Lens cuando dos fotos del lote son la misma URL)."""
from __future__ import annotations

import logging

import httpx
import pytest

from app.pricing import apify_ml_search as ams
from app.pricing import market_judge, ml_lens
from tests.test_market_judge_fallback import world  # noqa: F401  (fixture)
from tests.test_market_judge_retry import _Client, _Http, _judge


# ─── Guardia: error de red y campo ausente ────────────────────────


@pytest.mark.parametrize("outcome,expected", [
    (httpx.ConnectError("boom https://api.apify.com?token=SECRET"), "error de red al leer el actor (ConnectError)"),
    ((200, b'{"data":{}}'), "Apify no informó el nivel de permisos del actor"),
    ((200, b'{"data":{"actorPermissionLevel":""}}'), "Apify no informó el nivel de permisos del actor"),
    ((200, b"not json"), "Apify no informó el nivel de permisos del actor"),
])
async def test_guardia_red_y_campo_ausente(monkeypatch, outcome, expected):
    async def fake(*a, **kw):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(ams, "_request_bounded", fake)
    level = await ams._actor_permission(None, "sourabhbgp/mercadolibre-scraper", {"Authorization": "Bearer SECRET"})
    reason = ams.permission_refusal(level)
    assert reason == f"no se pudo confirmar que el actor corra con permisos limitados: {expected}"
    assert "SECRET" not in reason


async def test_guardia_limited_pasa(monkeypatch):
    async def fake(*a, **kw):
        return 200, b'{"data":{"actorPermissionLevel":"LIMITED_PERMISSIONS"}}'

    monkeypatch.setattr(ams, "_request_bounded", fake)
    assert ams.permission_refusal(await ams._actor_permission(None, "a/b", {})) is None


# ─── Normalizador con la forma real (fixture de TrendRadar: sin listingUrl) ─


def test_fila_real_sin_listing_url_usa_url():
    row = {"mode": "search", "country": "AR", "siteId": "MLA", "productId": "MLA1679018551", "catalogProductId": None,
           "itemId": "MLA1679018551", "title": "Juego De Sábanas 4 Piezas",
           "url": "https://www.mercadolibre.com.ar/juego-de-sabanas-4-piezas/up/MLAU3036316351",
           "thumbnail": "https://http2.mlstatic.com/D_Q_NP_2X_639870-MLA108438564655_032026-E.webp",
           "price": 18629, "currency": "ARS", "soldQuantity": 50000, "position": 1, "highlight": "OFERTA DEL DÍA"}
    wire = ams.to_wire(row)
    assert wire["permalink"] == row["url"] and wire["price_cents"] == 1_862_900 and wire["sold_quantity"] == 50000
    assert wire["catalog_id"] == "" and wire["seller"] == ""


@pytest.mark.parametrize("over", [
    {"price": None}, {"price": 0}, {"price": "abc"}, {"title": ""}, {"itemId": "MLB123"},
    {"url": "https://www.mercadolivre.com.br/x/p/MLB1"}, {"url": "https://www.mercadolibre.com.ar.evil.com/x"},
    {"url": "https://u:p@www.mercadolibre.com.ar/x"}, {"url": "http://www.mercadolibre.com.ar/x"},
])
def test_fila_invalida_se_descarta(over):
    row = {"itemId": "MLA1", "title": "Algo bueno", "url": "https://www.mercadolibre.com.ar/x/p/MLA9",
           "price": 100, "currency": "ARS"} | over
    assert ams.to_wire(row) is None


@pytest.mark.parametrize("value", [True, -1, 10**10, "5000", 5000.0, None])
def test_sold_quantity_raro_queda_sin_dato(value):
    assert ams._sold_quantity(value) is None


# ─── Juez de respaldo: keys fuera de los logs, cuenta una sola vez ──


async def test_respaldo_no_loguea_keys_y_el_doble_fallo_cuenta_una_vez(world, caplog):  # noqa: F811
    fallback, made, usage = world
    fallback.outcomes = [_Http(402)]
    primary = _Client(_Http(402))
    with caplog.at_level(logging.DEBUG):
        result, outcomes = await _judge(primary)
    assert result is None and len(outcomes) == 1 and outcomes[0][0] == market_judge.OUTCOME_ERROR
    assert primary.calls == 1 and fallback.calls == 1 and made == [True] and usage == []
    text = caplog.text
    assert "k2" not in text.split() and "Bearer" not in text


# ─── Lens: dos productos del lote con la misma foto ────────────────


def test_by_image_dos_fotos_iguales_en_el_lote():
    """Si dos productos comparten la URL de la foto, los dos deberían recibir el resultado (o deduplicarse antes)."""
    url = "https://cdn.example.com/a.jpg"
    out = ml_lens._by_image([{"imageUrl": url, "visualMatches": []}], [url, url])
    assert set(out) == {0, 1}
