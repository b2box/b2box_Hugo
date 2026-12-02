"""Lo que manda Luis: Google Lens al recibirlo y semáforo al subirlo a Vendure (pestaña «Subidos a Vendure»)."""

from __future__ import annotations

import json
import os

os.environ.setdefault("VENDURE_API_URL", "https://example.invalid/admin-api")

import pytest  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

from app import runtime  # noqa: E402
from app.api import routes  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db.models import AuditLog, LuisIntake, Setting  # noqa: E402
from app.db.session import engine, init_db  # noqa: E402
from app.dedup.orchestrator import DedupVerdict  # noqa: E402
from app.pricing import apify_ml_search as ams  # noqa: E402
from app.pricing import daily_budget, luis_intake, ml_lens, semaforo  # noqa: E402
from app.vendure.client import VendureProduct  # noqa: E402

SOURCE_URL = "https://detail.1688.com/offer/700100.html"
PHOTO = "https://cbu01.alicdn.com/img/ibank/foto.jpg"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    init_db()
    with Session(engine) as s:
        for model in (LuisIntake, AuditLog, Setting):
            for row in s.exec(select(model)).all():
                s.delete(row)
        s.commit()
    monkeypatch.setattr(get_settings(), "apify_token", "apify_api_TOKEN_de_prueba", raising=False)
    runtime.invalidate()
    yield
    # Sin filas de Luis: si quedaran, los tests de los avisos de Vendure leerían Vendure para compararlas.
    with Session(engine) as s:
        for model in (LuisIntake, AuditLog, Setting):
            for row in s.exec(select(model)).all():
                s.delete(row)
        s.commit()
    runtime.invalidate()


def _lens_item(*matches: dict) -> list[dict]:
    """El dataset de gio21/google-lens-scraper para una foto (el `imageUrl` lo pone el `_drive` falso)."""
    return [{"visualMatches": list(matches), "visualMatchCount": len(matches)}]


def _ml(n: int = 1) -> dict:
    """Un match de Lens con el link directo a una publicación de ML Argentina (el precio lo da la API de ML)."""
    return {"link": f"https://articulo.mercadolibre.com.ar/MLA-{n}-termo-_JM", "title": "Termo", "source": "Mercado Libre",
            "domain": "articulo.mercadolibre.com.ar"}


@pytest.fixture
def fake_lens(monkeypatch):
    from app.ingest import meli

    calls: list[list[str]] = []
    state = {"items": _lens_item(_ml(1), _ml(2), _ml(3)), "asked": [],
             "prices": {_ml(n)["link"]: cents for n, cents in ((1, 2_000_000), (2, 3_000_000), (3, 4_000_000))}}

    async def drive(step, run, urls):  # noqa: ARG001
        calls.append(list(urls))
        run.usage_usd = 0.01
        return [dict(item, imageUrl=urls[0]) for item in state["items"]]

    async def permission(http, actor, headers):  # noqa: ARG001
        return ams._REQUIRED_PERMISSION

    async def fake_fetch(url):
        state["asked"].append(url)
        cents = state["prices"].get(url)
        return [meli.MeliItem(id="MLA1", title="Termo acero 1 L", price_cents=cents, currency="ARS")] if cents else []

    monkeypatch.setattr(ml_lens, "_drive", drive)
    monkeypatch.setattr(ams, "_actor_permission", permission)
    monkeypatch.setattr(meli, "enabled", lambda: True)
    monkeypatch.setattr(meli, "fetch_from_url", fake_fetch)
    return calls, state


# ── Links de ML que trae Lens ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_solo_se_le_pide_precio_a_ml_de_links_https_de_ml_argentina(fake_lens):
    _, state = fake_lens
    out = await luis_intake.ml_prices([
        _ml(1),
        {"link": "https://articulo.mercadolibre.com.mx/MLM-1-termo-_JM"},          # otro país: no
        {"link": "https://www.google.com/goto?url=x"},                              # redirección: no se abre
        {"link": "http://articulo.mercadolibre.com.ar/MLA-2-termo-_JM"},           # http: no
        {"link": "https://u@articulo.mercadolibre.com.ar/MLA-3-termo-_JM"},        # userinfo: no
        {"link": "https://bol.com/x"},
        _ml(1),                                                                     # repetido: una vez
    ])
    assert state["asked"] == [_ml(1)["link"]]
    assert out == [{"title": "Termo acero 1 L", "price_cents": 2_000_000, "url": _ml(1)["link"]}]


# ── Al recibirlo de Luis ─────────────────────────────────────────────────────

def test_record_es_idempotente_por_oferta_y_exige_link_de_1688_y_foto():
    first = luis_intake.record(SOURCE_URL, "Termo", [PHOTO])
    again = luis_intake.record("https://detail.1688.com/offer/700100.html?spm=x", "Termo acero", [PHOTO])
    assert first is not None and first == again
    assert luis_intake.record(SOURCE_URL, "x", ["http://127.0.0.1/a.jpg"]) is None
    assert luis_intake.record("javascript:alert(1)", "x", [PHOTO]) is None


def test_un_producto_de_kyd_tambien_queda_y_guarda_la_busqueda_de_paco():
    kyd = "https://kydschoice.com/products/filtro-cpl?variant=1"
    first = luis_intake.record(kyd, "Filtro CPL", [PHOTO])
    again = luis_intake.record("https://kydschoice.com/products/filtro-cpl", "Filtro CPL", [PHOTO], "abc123")
    assert first is not None and first == again
    with Session(engine) as s:
        row = s.get(LuisIntake, first)
    assert row.offer_id.startswith("u") and row.paco_search_id == "abc123"


@pytest.mark.asyncio
async def test_lens_guarda_las_publicaciones_y_la_mediana(fake_lens):
    calls, _ = fake_lens
    intake_id = luis_intake.record(SOURCE_URL, "Termo", [PHOTO])
    assert await luis_intake.lens_one(intake_id) == luis_intake.LENS_OK
    assert calls == [[PHOTO]]
    with Session(engine) as s:
        row = s.get(LuisIntake, intake_id)
    assert row.ml_median_cents == 3_000_000 and len(json.loads(row.ml_matches)) == 3
    # Ya tiene Lens: no se paga otra vez.
    assert await luis_intake.lens_one(intake_id) == luis_intake.LENS_OK and len(calls) == 1


@pytest.mark.asyncio
async def test_lens_apagado_o_sin_cupo_no_gasta(fake_lens):
    calls, _ = fake_lens
    intake_id = luis_intake.record(SOURCE_URL, "Termo", [PHOTO])
    runtime.set_value("luis_lens_enabled", 0)
    assert await luis_intake.lens_one(intake_id) == luis_intake.LENS_OFF
    runtime.set_value("luis_lens_enabled", 1)
    runtime.set_value("luis_lens_daily_max", 0)
    with Session(engine) as s:
        s.get(LuisIntake, intake_id).lens_status = luis_intake.LENS_PENDING
        s.commit()
    assert await luis_intake.lens_one(intake_id) == luis_intake.LENS_PENDING
    assert calls == [] and daily_budget.used_today(luis_intake.COUNTER_KEY) == 0


@pytest.mark.asyncio
async def test_verify_de_luis_sin_match_deja_la_fila(monkeypatch):
    async def fake_catalog(force=False, full=False):  # noqa: ARG001
        return []

    async def fake_find(candidate, existing):  # noqa: ARG001
        return DedupVerdict(is_duplicate=False, confidence=0.0)

    started: list[int] = []

    async def fake_soon(intake_id):
        started.append(intake_id)

    monkeypatch.setattr(routes.vendure_catalog, "get_catalog", fake_catalog)
    monkeypatch.setattr(routes, "find_duplicate_in", fake_find)
    monkeypatch.setattr(routes.luis_intake, "lens_soon", fake_soon)
    req = routes.VerifyRequest(name="Termo acero", source_url=SOURCE_URL, image_urls=[PHOTO], source="luis",
                               dedup_only=True)
    await routes.verify(req)
    for task in list(routes._TASKS):
        await task
    with Session(engine) as s:
        [row] = s.exec(select(LuisIntake)).all()
    assert row.offer_id == "700100" and started == [row.id]
    # Otro cliente (Paco PRO) no deja fila.
    await routes.verify(routes.VerifyRequest(name="x", source_url="https://detail.1688.com/offer/900900.html",
                                             image_urls=[PHOTO], source="paco_pro", dedup_only=True))
    with Session(engine) as s:
        assert len(s.exec(select(LuisIntake)).all()) == 1


# ── Al subirlo a Vendure ─────────────────────────────────────────────────────

class FakeVendure:
    def __init__(self, price_cents: int | None, source_url: str = SOURCE_URL) -> None:
        self.price_cents, self.source_url = price_cents, source_url

    async def get_product_priced(self, pid: str) -> VendureProduct:
        variants = ([semaforo.PricedVariant(id="v1", name="Termo", sku="BX1", price_with_tax_cents=self.price_cents,
                                            currency="ARS")] if self.price_cents else [])
        return VendureProduct(id=pid, name="Termo acero inoxidable", slug="termo", description="", enabled=False,
                              source_url=self.source_url, image_urls=[], product_code="BX1",
                              featured_image_url="https://vendure/termo.jpg", first_variant_price_cents=None,
                              variant_count=1, priced_variants=variants)


@pytest.mark.asyncio
async def test_al_subirlo_compara_contra_lens_con_las_reglas_del_semaforo(fake_lens):
    intake_id = luis_intake.record(SOURCE_URL, "Termo", [PHOTO])
    await luis_intake.lens_one(intake_id)
    # Mediana ML 30.000: a 15.000 queda margen alto (verde); a 35.000 es más caro que ML (rojo).
    counts = await luis_intake.compare_products(["55"], client=FakeVendure(1_500_000))
    assert counts == {luis_intake.COMPARED: 1}
    [item] = luis_intake.list_rows()
    assert item["vendure_product_id"] == "55" and item["color"] == semaforo.VERDE and item["margin_pct"] > 0
    assert item["name"] == "Termo acero inoxidable" and item["image_url"] == "https://vendure/termo.jpg"
    await luis_intake.compare_products(["55"], client=FakeVendure(3_500_000))
    assert luis_intake.list_rows()[0]["color"] == semaforo.ROJO


@pytest.mark.asyncio
async def test_sin_publicaciones_de_ml_queda_sin_dato_y_otro_producto_no_se_toca(fake_lens):
    _, state = fake_lens
    state["items"] = _lens_item()
    intake_id = luis_intake.record(SOURCE_URL, "Termo", [PHOTO])
    assert await luis_intake.lens_one(intake_id) == luis_intake.LENS_EMPTY
    await luis_intake.compare_products(["55"], client=FakeVendure(1_500_000))
    assert luis_intake.list_rows()[0]["color"] == semaforo.SIN_DATO
    counts = await luis_intake.compare_products(
        ["66"], client=FakeVendure(1_500_000, source_url="https://detail.1688.com/offer/123123.html"))
    assert counts == {"no_es_de_luis": 1}


@pytest.mark.asyncio
async def test_sin_precio_en_vendure_queda_marcado(fake_lens):
    intake_id = luis_intake.record(SOURCE_URL, "Termo", [PHOTO])
    await luis_intake.lens_one(intake_id)
    assert await luis_intake.compare_products(["55"], client=FakeVendure(None)) == {luis_intake.NO_PRICE: 1}


@pytest.mark.asyncio
async def test_el_listado_filtra_los_subidos():
    luis_intake.record(SOURCE_URL, "Termo", [PHOTO])
    assert len(luis_intake.list_rows()) == 1 and luis_intake.list_rows(only_uploaded=True) == []


@pytest.mark.asyncio
async def test_cuando_luis_le_pide_a_hugo_que_mande_a_paco_tambien_deja_la_fila(monkeypatch):
    async def fake_catalog(force=False, full=False):  # noqa: ARG001
        return []

    async def fake_find(candidate, existing):  # noqa: ARG001
        return DedupVerdict(is_duplicate=False, confidence=0.0)

    class _Result:
        search_id = "paco-77"
        status = "queued"

    sent: list[str] = []

    async def fake_submit(image_url, **kw):  # noqa: ARG001
        sent.append(image_url)
        return _Result()

    started: list[int] = []

    async def fake_soon(intake_id):
        started.append(intake_id)

    monkeypatch.setattr(routes.vendure_catalog, "get_catalog", fake_catalog)
    monkeypatch.setattr(routes, "find_duplicate_in", fake_find)
    monkeypatch.setattr(routes.paco_integration, "submit", fake_submit)
    monkeypatch.setattr(routes.luis_intake, "lens_soon", fake_soon)
    resp = await routes.verify(routes.VerifyRequest(name="Termo acero", source_url=SOURCE_URL, image_urls=[PHOTO],
                                                    source="luis"))
    for task in list(routes._TASKS):
        await task
    assert resp.paco_search_id == "paco-77" and sent == [PHOTO]
    with Session(engine) as s:
        [row] = s.exec(select(LuisIntake)).all()
    assert row.offer_id == "700100" and started == [row.id]


# ── Unión por la búsqueda de Paco ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_paco_subio_otro_link_de_1688_y_se_une_por_su_busqueda(fake_lens, monkeypatch):
    """Luis mandó algo de KYD; Paco lo buscó en 1688 y lo subió con SU link: la unión sale de la ficha de Paco."""
    from app.integrations import paco as paco_integration

    calls: list[str] = []

    async def fake_status(sid, timeout=10.0):  # noqa: ARG001
        calls.append(sid)
        return {"products": [{"rank": 1, "vendure_product_id": 77}]} if sid == "s-kyd" else {"products": []}

    monkeypatch.setattr(paco_integration, "get_status", fake_status)
    intake_id = luis_intake.record("https://kydschoice.com/products/filtro", "Filtro", [PHOTO], "s-kyd")
    await luis_intake.lens_one(intake_id)
    other_1688 = "https://detail.1688.com/offer/985464993528.html"
    counts = await luis_intake.compare_products(["77"], client=FakeVendure(1_500_000, source_url=other_1688))
    assert counts == {luis_intake.COMPARED: 1} and calls == ["s-kyd"]
    [item] = luis_intake.list_rows(only_uploaded=True)
    assert item["vendure_product_id"] == "77" and item["color"] == semaforo.VERDE
    # Ya unido: el próximo aviso (cambio de precio) no vuelve a leer Paco.
    await luis_intake.compare_products(["77"], client=FakeVendure(3_500_000, source_url=other_1688))
    assert calls == ["s-kyd"] and luis_intake.list_rows()[0]["color"] == semaforo.ROJO


@pytest.mark.asyncio
async def test_la_ficha_de_paco_no_se_relee_antes_de_tiempo(monkeypatch):
    from app.integrations import paco as paco_integration

    calls: list[str] = []

    async def fake_status(sid, timeout=10.0):  # noqa: ARG001
        calls.append(sid)
        return {"products": []}

    monkeypatch.setattr(paco_integration, "get_status", fake_status)
    luis_intake.record("https://kydschoice.com/products/a", "A", [PHOTO], "s-a")
    assert await luis_intake._uploads_by_paco() == {}
    assert await luis_intake._uploads_by_paco() == {}
    assert calls == ["s-a"]


def test_backfill_crea_filas_de_lo_ya_mandado_a_paco():
    with Session(engine) as s:
        s.add(AuditLog(action="verify_passed_to_paco", source="luis", product_id="(nuevo)",
                       detail="'Filtro' es nuevo. Hugo lo envió a Paco APP (search_id=f71b3506d8a3)",
                       product_name="Filtro", product_image_url=PHOTO,
                       product_source_url="https://kydschoice.com/products/filtro"))
        s.add(AuditLog(action="verify_passed_to_paco", source="paco_pro", product_id="(nuevo)",
                       detail="x (search_id=zzz)", product_name="Otro", product_image_url=PHOTO,
                       product_source_url="https://detail.1688.com/offer/900900.html"))
        s.commit()
    need = luis_intake.backfill_from_audit()
    with Session(engine) as s:
        [row] = s.exec(select(LuisIntake)).all()
    assert row.paco_search_id == "f71b3506d8a3" and need == [row.id]


@pytest.mark.asyncio
async def test_sync_recompara_cuando_lens_termina_despues_de_la_subida(fake_lens, monkeypatch):
    from app.vendure import client as vendure_client

    monkeypatch.setattr(vendure_client, "VendureClient", lambda: FakeVendure(1_500_000))
    intake_id = luis_intake.record(SOURCE_URL, "Termo", [PHOTO])
    await luis_intake.compare_products(["55"], client=FakeVendure(1_500_000))   # subido antes de Lens
    assert luis_intake.list_rows()[0]["color"] == semaforo.SIN_DATO
    await luis_intake.lens_one(intake_id)
    assert await luis_intake.sync() == {luis_intake.COMPARED: 1}
    assert luis_intake.list_rows()[0]["color"] == semaforo.VERDE


# ── Precio de ML desde el link de Lens ───────────────────────────────────────

ML_LINK = "https://articulo.mercadolibre.com.ar/MLA-835540788-transportadora-bolso-_JM"


@pytest.fixture
def ml_api(fake_lens):
    _, state = fake_lens
    state["prices"][ML_LINK] = 5_322_760
    return state["asked"]


def _ml_without_price() -> dict:
    return {"link": ML_LINK, "title": "Transportadora Bolso", "source": "Mercado Libre"}


@pytest.mark.asyncio
async def test_lens_sin_precio_entra_al_link_de_ml_y_toma_el_precio_de_la_api(fake_lens, ml_api):
    _, state = fake_lens
    state["items"] = _lens_item(_ml_without_price(), {"link": "https://bol.com/x", "source": "Bol"})
    intake_id = luis_intake.record(SOURCE_URL, "Transportadora", [PHOTO])
    assert await luis_intake.lens_one(intake_id) == luis_intake.LENS_OK
    assert ml_api == [ML_LINK]
    [item] = luis_intake.list_rows()
    assert item["ml_median_cents"] == 5_322_760 and item["ml_matches"][0]["url"] == ML_LINK


@pytest.mark.asyncio
async def test_una_fila_que_quedo_sin_ml_con_la_version_vieja_se_relensea_una_vez(fake_lens, ml_api):
    calls, state = fake_lens
    state["items"] = _lens_item(_ml_without_price())
    intake_id = luis_intake.record(SOURCE_URL, "Transportadora", [PHOTO])
    with Session(engine) as s:
        row = s.get(LuisIntake, intake_id)
        row.lens_status, row.lens_version = luis_intake.LENS_EMPTY, None
        s.commit()
    assert luis_intake.backfill_from_audit() == [intake_id]
    assert await luis_intake.lens_one(intake_id) == luis_intake.LENS_OK
    assert await luis_intake.lens_one(intake_id) == luis_intake.LENS_OK and len(calls) == 1
    assert luis_intake.backfill_from_audit() == []


@pytest.mark.asyncio
async def test_sin_ml_con_la_foto_de_1688_se_relensea_una_vez_con_la_de_vendure(fake_lens, ml_api):
    calls, state = fake_lens
    state["items"] = _lens_item({"link": "https://bol.com/x", "source": "Bol"})
    intake_id = luis_intake.record(SOURCE_URL, "Transportadora", [PHOTO])
    assert await luis_intake.lens_one(intake_id) == luis_intake.LENS_EMPTY
    assert luis_intake.backfill_from_audit() == []                       # sin foto de Vendure: no se repite
    vendure_photo = "https://admin.b2-box.com/assets/preview/6f/x__preview.png"
    with Session(engine) as s:
        row = s.get(LuisIntake, intake_id)
        row.vendure_image_url = vendure_photo
        s.commit()
    assert luis_intake.backfill_from_audit() == [intake_id]
    state["items"] = _lens_item(_ml_without_price())
    assert await luis_intake.lens_one(intake_id) == luis_intake.LENS_OK
    assert calls == [[PHOTO], [vendure_photo]]
    assert luis_intake.backfill_from_audit() == []
