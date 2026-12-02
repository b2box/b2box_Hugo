"""Modelos SQLModel para Hugo. Tabla local con SQLite por defecto.

Dos tablas core:
  - PriceHistory: cada vez que vemos un precio (en Vendure, en fuente o en
    competidor), lo logueamos. Sirve para análisis y para detectar tendencias.
  - AuditLog: cada acción que toma Hugo (auto-update, disable duplicado,
    flag para revisión, etc.). Sirve para trazabilidad y reportes diarios.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from sqlalchemy import BigInteger, Column, Index, event, inspect as sa_inspect
from sqlmodel import Field, SQLModel

from app.clock import utcnow

PriceSource = Literal["vendure", "source", "competitor"]
ActionType = Literal[
    "price_updated",
    "duplicate_disabled",
    "duplicate_flagged",
    # Confirmado por el usuario sin tocar Vendure (el candidato nunca entró al catálogo)
    "duplicate_confirmed",
    "price_flagged",
    "no_change",
    "error",
    # /app/lookup (b2box app manda una URL)
    "app_lookup_match",
    "app_lookup_request_sent",
    "app_lookup_request_failed",
    "app_lookup_no_image",
    # /app/lookup con want_estimate: rango de precio estimado (app/estimate/)
    "app_lookup_estimated",
    # Cambio de un setting runtime que gasta plata (cupo de Apify, OTAPI, juez IA)
    "setting_changed",
    # Bandeja de revisión de precios: una persona de PRICE_REVIEW_DECIDERS inactivó o reactivó el producto
    "price_review_disabled",
    "price_review_enabled",
]


class PriceHistory(SQLModel, table=True):
    __tablename__ = "price_history"
    # Índice compuesto: la query de snapshot-anterior y el budget-guard filtran
    # por (product_id, source, captured_at). Acelera ambos y baja costo Supabase.
    __table_args__ = (
        Index("ix_price_history_prod_source_time", "product_id", "source", "captured_at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    product_id: str = Field(index=True)
    variant_id: str | None = Field(default=None, index=True)
    source: str = Field(index=True, description="vendure | source | competitor name")
    price_cents: int
    currency: str = Field(default="USD", max_length=8)
    captured_at: datetime = Field(default_factory=utcnow, index=True)
    extra: str | None = Field(default=None, description="JSON con info adicional")


class ImageHashCache(SQLModel, table=True):
    """pHash perceptual de una imagen, cacheado por URL.

    Antes el cache de hashes vivía SOLO en memoria (LRU) → al reiniciar el
    container se perdía y la próxima auditoría de duplicados re-descargaba TODAS
    las imágenes (lento + costo de red). Persistiéndolo, el hash sobrevive
    reinicios y se reusa entre corridas.
    """
    __tablename__ = "image_hash_cache"

    url: str = Field(primary_key=True, max_length=1024)
    phash: str = Field(description="pHash en hex (imagehash.ImageHash → str)")
    updated_at: datetime = Field(default_factory=utcnow)


class ImageEmbedCache(SQLModel, table=True):
    """Embedding CLIP de una imagen, cacheado por URL.

    Mismo rol que ImageHashCache pero para el vector semántico (512 floats).
    Embeder el catálogo entero es caro (descarga + inferencia en CPU): sin este
    cache, cada reinicio del container re-indexaría los ~1500 productos.

    El vector se guarda en base64 de float32 little-endian, ya L2-normalizado,
    así el score coseno es un producto punto directo.
    """
    __tablename__ = "image_embed_cache"

    url: str = Field(primary_key=True, max_length=1024)
    model: str = Field(default="clip-vit-b32", max_length=64)
    dim: int = Field(default=512)
    vector_b64: str = Field(description="float32 LE normalizado, en base64")
    updated_at: datetime = Field(default_factory=utcnow)


class Setting(SQLModel, table=True):
    """Settings runtime editables desde el dashboard.

    Si una key no existe acá, se usa el default del .env (ver app/runtime.py).
    """
    __tablename__ = "settings"

    key: str = Field(primary_key=True)
    value: str  # se guarda siempre como string; el módulo runtime parsea según tipo
    updated_at: datetime = Field(default_factory=utcnow)


class AuditLog(SQLModel, table=True):
    __tablename__ = "audit_log"
    # Índices compuestos para las queries del dashboard (que corren cada 15s):
    #  - listado/counts por sección: filtran dismissed + action|source y ordenan
    #    por created_at desc. Estos índices evitan full-scans en Supabase.
    __table_args__ = (
        Index("ix_audit_dismissed_action_time", "dismissed", "action", "created_at"),
        Index("ix_audit_dismissed_source_time", "dismissed", "source", "created_at"),
        Index("ix_audit_product_created", "product_id", "created_at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    action: str = Field(index=True, description=str(ActionType))
    # De dónde viene el evento — sirve para los tabs del dashboard
    # Valores: "luis" | "audit" | "orders" | "manual"
    source: str | None = Field(default=None, index=True)
    product_id: str = Field(index=True)
    related_product_id: str | None = Field(default=None)
    detail: str = Field(default="", description="Descripción humana de qué pasó")
    before: str | None = Field(default=None, description="JSON del estado previo")
    after: str | None = Field(default=None, description="JSON del estado nuevo")
    confidence: float | None = Field(default=None)
    created_at: datetime = Field(default_factory=utcnow, index=True)
    notified: bool = Field(default=False, description="Si ya se incluyó en algún email")

    # Datos denormalizados del producto (snapshot al momento del evento, para
    # que el dashboard pueda mostrar miniatura/nombre/código sin repreguntar a Vendure)
    product_name: str | None = Field(default=None)
    product_code: str | None = Field(default=None)        # b2boxProductCode (BX)
    product_image_url: str | None = Field(default=None)
    product_source_url: str | None = Field(default=None)  # link al proveedor
    related_product_name: str | None = Field(default=None)
    related_product_code: str | None = Field(default=None)
    # Acciones manuales del usuario sobre el evento
    dismissed: bool = Field(default=False, index=True, description="Descartado por el usuario")
    dismissed_at: datetime | None = Field(default=None)
    # Comentario libre del usuario (ej: "el link no anda", motivo real del flag).
    note: str | None = Field(default=None)

    # ── Semántica explícita de "Confirmar duplicado" ───────────────
    # Un `duplicate_flagged` nace en dos lugares con significados distintos:
    #   · /verify: el candidato (Luis/Cloud) NO está en Vendure. `product_id` es
    #     el producto que YA existe y matcheó. Confirmar NO apaga nada: solo se
    #     registra y se archiva.
    #   · auditoría de catálogo: los dos están en Vendure. `product_id` es el más
    #     nuevo (drop) y `related_product_id` el canónico (keep).
    # Antes el confirm hacía disable_product(product_id) sin distinguir, y en el
    # primer caso apagaba al ORIGINAL. Por eso ahora el id a apagar y el original
    # viajan explícitos en la fila:
    #   disable_target_id=None + canonical_product_id seteado → "no toca Vendure".
    #   Ambos None → fila anterior a estos campos (ver app/dedup/confirm_target.py).
    disable_target_id: str | None = Field(
        default=None,
        description="Producto que 'Confirmar duplicado' deshabilita en Vendure. None = ninguno",
    )
    canonical_product_id: str | None = Field(
        default=None,
        description="Producto original que se conserva. Nunca se deshabilita",
    )
    # JSON con el contexto del /verify original (source, callback_ctx, text_specs,
    # use_browser). retry-paco lo usa para reenviar al MISMO Paco (APP o PRO) con
    # el mismo callback; sin esto un reintento de un pedido PRO caía en Paco APP.
    verify_ctx: str | None = Field(default=None, description="JSON del contexto del /verify")


# ─── Semáforo de precios contra Mercado Libre ──────────────────────
# Tablas PROPIAS a propósito: `price_history` se poda a los 120 días
# (prune_price_history) y acá queremos la tendencia completa. El job de poda
# solo mira PriceHistory; estas no las toca.


class PriceMonitorRun(SQLModel, table=True):
    """Una corrida nocturna del monitor. Es también el cursor de reanudación:
    mientras `status == "running"` el job retoma esta misma corrida y procesa
    solo los productos que todavía no tienen snapshot con este `run_id`."""
    __tablename__ = "price_monitor_run"

    id: int | None = Field(default=None, primary_key=True)
    started_at: datetime = Field(default_factory=utcnow, index=True)
    finished_at: datetime | None = Field(default=None)
    # running | ok | degraded (>20 % failed) | failed (reventó antes de terminar)
    status: str = Field(default="running", index=True)
    # pm_mode al arrancar: 0 sombra, 1 propuesta (llena la bandeja, no toca Vendure), 2 automático (todavía
    # no implementado: se comporta como 1).
    mode: int = Field(default=0)
    # cron | manual | resume
    trigger: str = Field(default="cron")
    total_products: int = Field(default=0)
    processed: int = Field(default=0)
    n_ok: int = Field(default=0)
    n_no_data: int = Field(default=0)
    n_failed: int = Field(default=0)
    n_skipped: int = Field(default=0)
    n_verde: int = Field(default=0)
    n_amarillo: int = Field(default=0)
    n_rojo: int = Field(default=0)
    n_sin_dato: int = Field(default=0)
    ml_requests_used: int = Field(default=0)
    # Juez LLM de la banda ambigua (apagado por default: pm_vision_max_calls=0).
    llm_calls: int = Field(default=0)
    llm_input_tokens: int = Field(default=0)
    llm_output_tokens: int = Field(default=0)
    llm_cost_usd: float = Field(default=0.0)
    # Llamadas al juez que se pagaron (o se intentaron) y no dieron veredicto: error HTTP,
    # timeout, respuesta vacía o ilegible.
    llm_failures: int = Field(default=0)
    # Consultas al juez que NO se hicieron, por qué: tope diario, la parte del tope que no es de
    # la API (pm_vision_web_reserve_pct) o búsquedas de la API de más (pm_vision_api_variants),
    # ninguna foto nuestra descargable (modo base64) y juez cortado por fallas seguidas.
    llm_skipped_cap: int = Field(default=0)
    llm_skipped_api: int = Field(default=0)
    llm_skipped_photos: int = Field(default=0)
    llm_skipped_cut: int = Field(default=0)
    # Por qué se cortó el juez en esta corrida ("juez cortado: 5 fallas seguidas (motivo: HTTP
    # 401, code=…)"). None = no se cortó.
    llm_status: str | None = Field(default=None)
    # Cuántas veces un reinicio del proceso retomó esta corrida.
    resumed_count: int = Field(default=0)
    error: str | None = Field(default=None)
    # Fuente "ML web" (búsqueda en listado.mercadolibre.com.ar). `web_status`:
    # "ok", o por qué no corrió / se cortó ("apagada: falta BROWSER_PROXY…",
    # "cortada por esta noche: 5 fallos seguidos…"). Los bytes son lo que bajó
    # el navegador por el proxy (piso del consumo real: Request.sizes).
    web_status: str | None = Field(default=None)
    web_searches: int = Field(default=0)
    # 64 bits: una noche sin bloquear scripts son ~3,4 GB y un INTEGER de
    # Postgres aguanta 2,1 GB (el UPDATE reventaba con NumericValueOutOfRange).
    web_bytes: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, default=0))
    web_blocked: int = Field(default=0)
    # Productos cuyo precio salió de la web (no de una ficha de la API).
    n_web_ok: int = Field(default=0)
    # Productos con al menos una publicación SIMILAR guardada aparte.
    n_con_similares: int = Field(default=0)
    # Color ESTIMADO (por similares) de los productos sin IGUAL, aparte del real, y
    # productos donde ML solo devolvió DIFERENTES.
    n_est_verde: int = Field(default=0)
    n_est_amarillo: int = Field(default=0)
    n_est_rojo: int = Field(default=0)
    n_solo_diferentes: int = Field(default=0)
    # JSON {"ml": {igual, similar, diferente, nada}, "store:3": {...}}: cuántos
    # productos tienen, por fuente, un idéntico, solo similares, solo diferentes o
    # nada (ver pricing/store_match.source_stats).
    source_stats: str | None = Field(default=None)
    # JSON {"titulo": n, "corto": n, "claves": n}: cuántos productos resolvió con un IGUAL
    # con precio cada búsqueda de la API de ML (para medir si las variantes sirven).
    variant_stats: str | None = Field(default=None)
    # Búsquedas web de la Mac de la oficina (ver pricing/oficina_ml.py): productos con un
    # resultado fresco al empezar la corrida y productos que quedaron con precio por eso.
    oficina_fresh: int = Field(default=0)
    n_oficina_ok: int = Field(default=0)
    # Productos sin dato que NO SE PUEDEN MEDIR (ver MarketPriceSnapshot.unmeasurable). Están
    # incluidos en `n_sin_dato` (el color guardado); la API los muestra aparte.
    n_no_medible: int = Field(default=0)
    # Pasada de la bandeja de revisión (pricing/price_review.py) sobre esta corrida. `review_at` se
    # escribe UNA sola vez, al terminar la pasada: es lo que la hace idempotente (también si el proceso
    # se reinicia y retoma la corrida). `review_summary`: JSON con los conteos por motivo.
    review_at: datetime | None = Field(default=None)
    review_summary: str | None = Field(default=None)
    # Productos de la corrida cuyo color cambió respecto de la corrida anterior (cualquier cambio,
    # también hacia o desde "sin dato").
    n_flipped: int = Field(default=0)


class MarketPriceSnapshot(SQLModel, table=True):
    """Lo que vimos en ML para UN producto en UNA corrida. Una fila por
    producto habilitado y corrida, siempre — aunque no haya dato (`ml_status`
    dice por qué). Es el historial para ver tendencias."""
    __tablename__ = "market_price_snapshot"
    # Tres índices compuestos cubren todas las consultas (historial por
    # producto, tabla por corrida y color, cursor de reanudación); índices
    # sueltos por columna solo encarecerían los ~1.500 inserts por noche.
    __table_args__ = (
        Index("ix_mps_product_time", "product_id", "captured_at"),
        Index("ix_mps_run_color", "run_id", "color"),
        # El cursor de reanudación se apoya en esto: un producto no puede tener
        # dos snapshots en la misma corrida.
        Index("ix_mps_run_product", "run_id", "product_id", unique=True),
    )

    id: int | None = Field(default=None, primary_key=True)
    run_id: int
    product_id: str = Field(max_length=64)
    variant_id: str | None = Field(default=None, max_length=64)
    captured_at: datetime = Field(default_factory=utcnow)
    # ok       → hubo matches y precio
    # no_data  → ML no tiene (o no reconocimos) el producto: NO es malo
    # failed   → ML falló (429, 5xx, red): el dato viejo sigue valiendo
    # skipped  → no se pudo evaluar (sin precio propio, sin foto, sin budget)
    ml_status: str = Field(default="no_data", max_length=16)
    ml_error: str | None = Field(default=None)
    ml_median_cents: int | None = Field(default=None)
    ml_min_cents: int | None = Field(default=None)
    ml_listing_count: int = Field(default=0)
    ml_seller_count: int = Field(default=0)
    ml_currency: str | None = Field(default=None, max_length=8)
    # JSON: [{ml_id, permalink, title, listings, min_cents, median_cents, source}]
    matched_listings: str | None = Field(default=None)
    # Cómo se decidió que es el mismo producto: clip | clip+nombre | llm
    match_source: str | None = Field(default=None)
    # Confianza del juez LLM cuando el match vino por ahí (0-1).
    match_confidence: float | None = Field(default=None)
    image_score_max: float | None = Field(default=None)
    name_score_max: float | None = Field(default=None)
    candidates_count: int = Field(default=0)
    # Cuántos candidatos cayeron en la banda ambigua (los que iría a mirar el juez).
    ambiguous_count: int = Field(default=0)
    our_price_cents: int | None = Field(default=None)
    # "tier:min_qty=12" | "priceWithTax" | "priceWithTax(fallback)"
    tier_used: str | None = Field(default=None)
    commission_pct: float | None = Field(default=None)
    shipping_cents: int | None = Field(default=None)
    est_margin_pct: float | None = Field(default=None)
    # verde | amarillo | rojo | sin_dato
    color: str = Field(default="sin_dato", max_length=16)
    prev_color: str | None = Field(default=None)
    # Denormalizado para que el dashboard no repregunte a Vendure.
    product_name: str | None = Field(default=None)
    product_code: str | None = Field(default=None)
    product_image_url: str | None = Field(default=None)
    product_slug: str | None = Field(default=None)
    # ¿El producto estaba habilitado en Vendure al medirlo? Los deshabilitados se
    # miden solo para mostrar (pm_include_disabled) y nunca llevan a escribir.
    product_enabled: bool = Field(default=True)
    # De dónde salió el precio del snapshot: api (ficha de catálogo) | web.
    match_origin: str | None = Field(default=None, max_length=8)
    # Publicaciones SIMILARES (no cuentan para mediana/mínimo/ganancia/color):
    # misma estructura que matched_listings + `differences`.
    similar_count: int = Field(default=0)
    similar_listings: str | None = Field(default=None)
    # Búsquedas web de este producto y bytes que bajaron por el proxy.
    web_searches: int = Field(default=0)
    web_bytes: int = Field(default=0)
    # Cómo le fue a la fuente web con este producto: ok | empty | blocked |
    # error | budget | off. None = no se usó.
    web_state: str | None = Field(default=None, max_length=8)
    # JSON: medidas nuestras de Vendure (length/width/height/weight y box*).
    our_specs: str | None = Field(default=None)
    # Publicaciones DIFERENTES (otro producto): se guardan igual, solo para
    # mostrar (nunca entran a ningún cálculo). Misma estructura que similar_listings.
    other_listings: str | None = Field(default=None)
    other_count: int = Field(default=0)
    # Publicaciones IGUAL a las que no se les pudo sacar un precio que cuente
    # (sin vendedores, pocas ventas, tope de fichas): se muestran con los idénticos
    # pero no suman a la mediana. Aparte de `matched_listings`, que son solo las
    # IGUAL con precio (el color real sale de ahí).
    unpriced_listings: str | None = Field(default=None)
    # Qué devolvió ML para este producto, en una palabra: igual | igual_sin_precio |
    # similar (solo similares) | diferente (solo diferentes) | ninguno (ML no
    # devolvió nada). None = falló o no se evaluó (o fila vieja).
    match_state: str | None = Field(default=None, max_length=16)
    # Color ESTIMADO por la mediana de los SIMILARES (misma fórmula de ganancia).
    # Solo cuando no hay IGUAL; `color` (el real) NO cambia nunca por esto.
    estimated_color: str | None = Field(default=None, max_length=16)
    estimated_margin_pct: float | None = Field(default=None)
    estimated_median_cents: int | None = Field(default=None)
    estimated_listing_count: int = Field(default=0)
    estimated_from: str | None = Field(default=None, max_length=8)   # 'similar'
    # De qué precios sale el color: ml | ml+tiendas | tiendas. Solo cambia de "ml"
    # con `pm_stores_affect_color` prendido (ver pricing/store_match.apply_color).
    price_basis: str = Field(default="ml", max_length=12)
    # Qué búsqueda de la API de ML encontró el IGUAL con precio: titulo | corto | claves |
    # inicio (ver pricing/market_query.py). None = no salió de la API.
    ml_variant: str | None = Field(default=None, max_length=12)
    # "oficina" si `web_state` lo dejó la búsqueda de la Mac de la oficina (no el servidor).
    web_via: str | None = Field(default=None, max_length=8)
    # Por qué el producto NO SE PUEDE MEDIR (skipped por cómo está cargado, no por ML ni por el
    # cupo): sin_precio | moneda | sin_foto | sin_nombre. None = medible (o fila vieja). El color
    # sigue siendo sin_dato; el dashboard lo cuenta aparte ("No medible").
    unmeasurable: str | None = Field(default=None, max_length=16)
    # De cuándo es el dato de los idénticos: la hora de la corrida (API y web del servidor) o el `fetched_at` de
    # la búsqueda de la oficina (puede tener días). Lo usa la bandeja para exigir un dato fresco.
    data_at: datetime | None = Field(default=None)
    # Resultado de la pasada de la bandeja para los rojos: `firme` o `dudoso:<motivo>`. None = no es rojo
    # (o la pasada no corrió).
    review_flag: str | None = Field(default=None, max_length=40)
    # Recálculo durante el día porque el producto cambió en Vendure (pricing/price_recalc.py): nuestro precio nuevo contra
    # los MISMOS idénticos de esta fila, que se actualiza en el lugar. `recalc_at` = la hora del último recálculo;
    # `recalc_before` = JSON con lo que había medido la corrida (precio, tramo, color, ganancia, marca de la bandeja), que
    # se guarda en el primer recálculo y no se pisa. None = la fila es tal cual la dejó la corrida.
    recalc_at: datetime | None = Field(default=None)
    recalc_before: str | None = Field(default=None)
    # El veredicto de la bandeja (`firme` / `dudoso:<motivo>`) con el precio recalculado. Va aparte de `review_flag`, que
    # sigue siendo la medición de la noche: de ahí sale la racha (R8), y un recálculo de día no la mueve.
    recalc_flag: str | None = Field(default=None, max_length=40)


class MarketMatchFeedback(SQLModel, table=True):
    """"No es el mismo" / "No tiene nada que ver": una persona dijo que esta publicación de
    ML NO es el producto (y por qué). Excluye ese id de ML para ese producto en las próximas
    corridas, le enseña al juez y queda como etiqueta negativa para calibrar el filtro."""
    __tablename__ = "market_match_feedback"
    __table_args__ = (
        Index("ix_mmf_product_ml", "product_id", "ml_id", unique=True),
    )

    id: int | None = Field(default=None, primary_key=True)
    product_id: str = Field(max_length=64)
    ml_id: str = Field(max_length=64)
    created_at: datetime = Field(default_factory=utcnow)
    # Lo que Hugo había dicho de esa publicación y por qué (para calibrar).
    category: str | None = Field(default=None, max_length=12)     # igual | similar
    origin: str | None = Field(default=None, max_length=8)        # api | web
    source: str | None = Field(default=None, max_length=16)       # clip | clip+nombre | llm | specs
    image_score: float | None = Field(default=None)
    name_score: float | None = Field(default=None)
    confidence: float | None = Field(default=None)
    title: str | None = Field(default=None)
    permalink: str | None = Field(default=None)
    snapshot_id: int | None = Field(default=None)
    product_name: str | None = Field(default=None)
    # Quién lo marcó (el usuario de la sesión del dashboard, un email con Supabase).
    actor: str | None = Field(default=None, max_length=120)
    # 0 = "No es el mismo" (se excluye); 1 = "Es el mismo" (se promueve a IGUAL
    # para ese producto en las próximas corridas). Una fila por (producto, id).
    label: int = Field(default=0)
    # La marca anterior cuando una persona cambió de opinión (0 → 1 o 1 → 0): "Deshacer"
    # vuelve a ella en vez de borrar la fila. None = nunca cambió.
    previous_label: int | None = Field(default=None)
    # Por qué la sacó (label 0): una clave de match_feedback.MOTIVES y una nota opcional.
    # Son las "lecciones" que recibe el juez para ese producto. None = marca sin motivo.
    motive: str | None = Field(default=None, max_length=24)
    note: str | None = Field(default=None)


class MlSellerCache(SQLModel, table=True):
    """Ventas concretadas de un vendedor de ML (`/users/{id}`), cacheadas 30
    días. Los mismos vendedores aparecen en cientos de fichas: sin cache serían
    miles de requests por noche para el mismo dato."""
    __tablename__ = "ml_seller_cache"

    seller_id: str = Field(primary_key=True, max_length=32)
    completed_sales: int | None = Field(default=None)
    fetched_at: datetime = Field(default_factory=utcnow)


class RadarMlSupplyCache(SQLModel, table=True):
    """Cuántas publicaciones tiene ML para una palabra (radar de Luis, ver
    pricing/radar_ml_supply.py). Solo se guardan los totales que ML informó: un
    error no se cachea. Vale 7 días: la oferta cambia lento y cada consulta paga."""
    __tablename__ = "radar_ml_supply_cache"

    term_key: str = Field(primary_key=True, max_length=100)
    total: int
    fetched_at: datetime = Field(default_factory=utcnow)


class ApifySpend(SQLModel, table=True):
    """Lo que costó una corrida de Apify, por proyecto (`label`, p. ej. "radar_ml"). Es lo que informa Apify
    (`usageTotalUsd`); si no lo informa, una estimación marcada `estimated`. De acá salen el tope mensual en USD
    y el reporte de gasto (GET /radar/ml-supply/usage)."""
    __tablename__ = "apify_spend"
    __table_args__ = (Index("ix_apify_spend_label_created", "label", "created_at"),)

    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=utcnow)
    label: str = Field(max_length=40)
    run_id: str = Field(default="", max_length=40)
    terms: int = 0
    usd: float = 0.0
    estimated: bool = False


class MlWebResult(SQLModel, table=True):
    """Una búsqueda web de ML hecha por la Mac de la oficina para un producto (ver
    pricing/oficina_ml.py). Hugo guarda lo que la Mac manda YA saneado; el semáforo lo
    usa como fuente "web" mientras sea fresco. Idempotente por (product_id, fetched_at)."""
    __tablename__ = "ml_web_result"
    __table_args__ = (
        Index("ix_mwr_product_fetched", "product_id", "fetched_at", unique=True),
    )

    id: int | None = Field(default=None, primary_key=True)
    product_id: str = Field(max_length=64)
    query: str = Field(max_length=200)
    # Cuándo buscó la Mac (UTC, sin zona, a los segundos) y cuándo lo recibió Hugo.
    fetched_at: datetime
    received_at: datetime = Field(default_factory=utcnow)
    # Quién buscó: "oficina" (la Mac), "apify" (pricing/apify_ml_search.py) o "lens" (Apify, con una
    # consulta sacada de Google Lens: pricing/ml_lens.py). El semáforo usa todos igual; "lens" además
    # marca el snapshot con ml_variant="lens" para medir si Lens sirve.
    origin: str = Field(default="oficina", max_length=8)
    # JSON: lista de publicaciones (id, name, image_urls, permalink, price_cents…), ya saneadas.
    candidates: str = Field(default="[]")
    n_candidates: int = Field(default=0)
    # ok | empty | blocked | error
    status: str = Field(max_length=8)
    reason: str | None = Field(default=None, max_length=300)


class MlWebClaim(SQLModel, table=True):
    """Quién está buscando un producto de la cola de búsqueda web de ML (ver
    pricing/oficina_ml.py: claim/release). La Mac de la oficina y el job de Apify
    toman productos de la MISMA cola: el que lo reserva primero lo busca y el
    otro lo saltea hasta que la reserva vence o se libera. Una fila por producto."""
    __tablename__ = "ml_web_claim"

    product_id: str = Field(primary_key=True, max_length=64)
    # "oficina" o "apify-<hex>" (cada corrida de Apify tiene el suyo).
    claimed_by: str = Field(max_length=24)
    claimed_at: datetime = Field(default_factory=utcnow)
    # Última señal de vida de quien reservó (la Mac: su último lote). Con claimed_at, decide si la reserva
    # de una Mac está colgada (oficina_ml.OFICINA_STALE_AFTER).
    renewed_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime = Field(index=True)


class SemaforoDescarte(SQLModel, table=True):
    """Producto que una persona sacó del semáforo con «Descartar» (ver pricing/descartes.py): no se mide, no se busca en
    ML, no se rescata y Hugo nunca lo activa solo. «Volver a medir» borra la fila. Una fila por producto."""
    __tablename__ = "semaforo_descarte"

    product_id: str = Field(primary_key=True, max_length=64)
    discarded_by: str | None = Field(default=None, max_length=120)
    discarded_at: datetime = Field(default_factory=utcnow)
    reason: str | None = Field(default=None, max_length=200)


class MlLensResult(SQLModel, table=True):
    """Lo que dejó Google Lens para un producto sin IDÉNTICO (ver pricing/ml_lens.py): la consulta
    sacada del título que usa el vendedor en ML, que después busca Apify como una más. Una fila por
    producto (se pisa al volver a lensear); no guarda los links ni los goto, solo contadores."""
    __tablename__ = "ml_lens_result"

    product_id: str = Field(primary_key=True, max_length=64)
    ran_at: datetime = Field(default_factory=utcnow)
    # ok (hay consulta) | sin_links | error (se reintenta a las 20 h). 12 y no 8: "sin_links" mide 9.
    status: str = Field(max_length=12)
    # JSON: [{"q": "...", "host": "mercadolibre.com.ar", "ml_id": "MLA…", "pos": 19}]
    queries: str = Field(default="[]")
    n_matches: int = Field(default=0)
    # Links de ML resueltos y aceptados (AR o país hispano).
    n_ml_links: int = Field(default=0)
    # USD imputados a esta foto (lo de la corrida repartido entre sus fotos).
    usd: float = Field(default=0.0)
    # Errores seguidos (se vuelve a 0 con un ok / sin_links). Al tercero queda sin_links: 60 días sin reintentar.
    attempts: int = Field(default=0)


# ─── Tiendas argentinas como fuentes de comparación (Casa Perfecta, Gadnic…) ───
# Ver app/pricing/store_catalog.py (indexador) y store_match.py (matching). Las
# tiendas son una fila en `market_store`: agregar otra Tiendanube es cargarla
# desde el dashboard, sin deploy.


class MarketStore(SQLModel, table=True):
    """Una tienda que se usa como fuente de comparación (solo referencia: no cambia
    el color del semáforo salvo que `pm_stores_affect_color` esté prendido)."""
    __tablename__ = "market_store"

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(max_length=60, unique=True, index=True)
    base_url: str = Field(max_length=200)
    # tiendanube | jsonld_sitemap
    platform: str = Field(max_length=20)
    enabled: bool = Field(default=True)
    # Un producto indexado se vuelve a leer pasados estos días.
    refresh_days: int = Field(default=7)
    # Páginas de producto que Hugo lee por día (UTC) de esta tienda.
    max_pages_per_day: int = Field(default=1000)
    # Vacío = /sitemap.xml (con índice, se siguen los que dicen "product").
    sitemap_url: str | None = Field(default=None, max_length=300)
    # CSV de dominios de los que se aceptan fotos (la tienda y su CDN).
    image_hosts: str | None = Field(default=None, max_length=300)
    # Marca propia de la tienda: se trata como genérica (Nico: marca genérica = igual).
    house_brand: str | None = Field(default=None, max_length=60)
    notes: str | None = Field(default=None, max_length=500)
    created_at: datetime = Field(default_factory=utcnow)
    # Última pasada del indexador y cómo le fue (para la card de Salud).
    last_indexed_at: datetime | None = Field(default=None)
    last_index_status: str | None = Field(default=None, max_length=300)
    # ok | degradada (la mitad o más de las fichas dio 5xx en la última pasada) | caida (todas, sin
    # un solo éxito reciente: la pasada se cortó). Lo muestra Salud.
    health: str | None = Field(default=None, max_length=12)


class StoreCatalogItem(SQLModel, table=True):
    """Un producto de una tienda, tal como lo leyó el indexador."""
    __tablename__ = "store_catalog_item"
    __table_args__ = (
        Index("ix_sci_store_url", "store_id", "url", unique=True),
        Index("ix_sci_store_rotation", "store_id", "dead", "last_checked_at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    store_id: int
    url: str = Field(max_length=500)
    sku: str | None = Field(default=None, max_length=80)
    title: str | None = Field(default=None, max_length=300)
    price_cents: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    # El precio no coincide con otro bloque de la página o es absurdo: se muestra
    # con aviso y no cuenta para "más barato afuera" ni para el color.
    price_doubtful: bool = Field(default=False)
    price_note: str | None = Field(default=None, max_length=200)
    image_url: str | None = Field(default=None, max_length=500)
    brand: str | None = Field(default=None, max_length=80)
    stock: int | None = Field(default=None)
    # Para el GET condicional (If-None-Match / If-Modified-Since).
    etag: str | None = Field(default=None, max_length=200)
    last_modified: str | None = Field(default=None, max_length=100)
    first_seen_at: datetime = Field(default_factory=utcnow)
    # Última vez que se leyó bien la página.
    last_seen_at: datetime | None = Field(default=None)
    # Último intento (bien o mal): es la clave de la rotación.
    last_checked_at: datetime | None = Field(default=None)
    # Dio 404/500 (o dejó de ser un producto) dos veces: no se reintenta por 30 días.
    dead: bool = Field(default=False)
    dead_since: datetime | None = Field(default=None)
    fails: int = Field(default=0)
    # Cuándo empezó la racha de fallos actual: un 5xx solo la deja `dead` pasados unos días
    # (una tienda caída no puede marcarlo todo como muerto de golpe).
    first_fail_at: datetime | None = Field(default=None)
    fail_reason: str | None = Field(default=None, max_length=100)
    # False = ya no figura en el sitemap: no se lee ni se compara.
    in_sitemap: bool = Field(default=True)


class StoreMatch(SQLModel, table=True):
    """Lo que se encontró en UNA tienda para UN producto nuestro en UNA corrida:
    hasta 6 candidatos, cada uno IGUAL / SIMILAR / DIFERENTE (siempre se trae
    algo). Es referencia: no toca el color del semáforo salvo con
    `pm_stores_affect_color`. Los textos, links y fotos se guardan ya saneados."""
    __tablename__ = "store_match"
    __table_args__ = (
        Index("ix_sm_run_product", "run_id", "product_id"),
        Index("ix_sm_run_product_item", "run_id", "product_id", "store_id", "item_id", unique=True),
        Index("ix_sm_store_item", "store_id", "item_id"),
    )

    id: int | None = Field(default=None, primary_key=True)
    run_id: int
    product_id: str = Field(max_length=64)
    store_id: int
    item_id: int
    captured_at: datetime = Field(default_factory=utcnow)
    # 1 = el mejor candidato de esa tienda para este producto.
    rank: int = Field(default=1)
    # igual | similar | diferente
    category: str = Field(max_length=12)
    # La categoría que dijo el algoritmo, para deshacer una corrección humana.
    auto_category: str = Field(max_length=12)
    # clip | clip+nombre | llm | specs | veto | none | humano
    source: str | None = Field(default=None, max_length=16)
    title: str = Field(default="", max_length=300)
    url: str = Field(default="", max_length=500)
    image_url: str | None = Field(default=None, max_length=500)
    brand: str | None = Field(default=None, max_length=80)
    price_cents: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    price_doubtful: bool = Field(default=False)
    price_note: str | None = Field(default=None, max_length=200)
    stock: int | None = Field(default=None)
    image_score: float | None = Field(default=None)
    name_score: float | None = Field(default=None)
    confidence: float | None = Field(default=None)
    # JSON: lista cerrada de "qué cambia" (marca, medida, cantidad…).
    differences: str | None = Field(default=None)
    reason: str | None = Field(default=None, max_length=300)
    notes: str | None = Field(default=None, max_length=300)
    # es | no_es: corrección de una persona (ver StoreMatchFeedback).
    human_label: str | None = Field(default=None, max_length=8)


class StoreMatchFeedback(SQLModel, table=True):
    """"No es el mismo" / "Es el mismo" sobre un candidato de una tienda. Vale para
    ese producto en las próximas corridas: lo marcado "no es" no se vuelve a
    proponer como igual y lo marcado "es" entra como igual."""
    __tablename__ = "store_match_feedback"
    __table_args__ = (
        Index("ix_smf_product_store_item", "product_id", "store_id", "item_id", unique=True),
    )

    id: int | None = Field(default=None, primary_key=True)
    product_id: str = Field(max_length=64)
    store_id: int
    item_id: int
    label: str = Field(max_length=8)                 # es | no_es
    # Si la persona cambió de opinión, la marca anterior: «Deshacer» vuelve a ella (como en ML).
    previous_label: str | None = Field(default=None, max_length=8)
    created_at: datetime = Field(default_factory=utcnow)
    actor: str | None = Field(default=None, max_length=120)
    # Lo que Hugo había dicho (para calibrar).
    auto_category: str | None = Field(default=None, max_length=12)
    image_score: float | None = Field(default=None)
    name_score: float | None = Field(default=None)
    title: str | None = Field(default=None, max_length=300)
    product_name: str | None = Field(default=None, max_length=200)


class TextAuditRun(SQLModel, table=True):
    """Una corrida de la auditoría de textos del catálogo (HG1). Solo lee Vendure;
    el resultado producto por producto está en `TextAuditItem`."""
    __tablename__ = "text_audit_run"

    id: int | None = Field(default=None, primary_key=True)
    started_at: datetime = Field(default_factory=utcnow, index=True)
    finished_at: datetime | None = Field(default=None)
    # running | ok | degraded (un canal no se pudo leer) | failed
    status: str = Field(default="running", index=True, max_length=16)
    # cron | manual
    trigger: str = Field(default="cron", max_length=16)
    # Productos distintos leídos (los dos canales juntos) y filas producto x idioma.
    products_total: int = Field(default=0)
    products_enabled: int = Field(default=0)
    rows_total: int = Field(default=0)
    products_with_issues: int = Field(default=0)
    # "ar,default": canales leídos bien; los que fallaron, con el motivo.
    channels_ok: str | None = Field(default=None)
    channels_failed: str | None = Field(default=None)
    duration_s: float | None = Field(default=None)
    # JSON {regla: cantidad de productos distintos con esa regla}
    counts: str | None = Field(default=None)
    notes: str | None = Field(default=None)
    error: str | None = Field(default=None)


class TextAuditItem(SQLModel, table=True):
    """Un producto en un idioma, con lo que la auditoría le encontró. Una fila por
    (corrida, producto, idioma). No guarda la descripción ni los datos del proveedor."""
    __tablename__ = "text_audit_item"
    __table_args__ = (
        Index("ix_text_audit_item_run_prod_lang", "run_id", "product_id", "language_code", unique=True),
        Index("ix_text_audit_item_run_issues", "run_id", "n_issues"),
    )

    id: int | None = Field(default=None, primary_key=True)
    run_id: int
    product_id: str = Field(max_length=64)
    # "" si el producto no trae ninguna traducción.
    language_code: str = Field(default="", max_length=16)
    name: str = Field(default="")
    slug: str = Field(default="")
    enabled: bool = Field(default=True)
    product_code: str | None = Field(default=None, max_length=64)
    # ¿Está asignado al canal Argentina / al canal por defecto? None = ese canal no se pudo leer.
    in_ar: bool | None = Field(default=None)
    in_default: bool | None = Field(default=None)
    name_len: int = Field(default=0)
    desc_chars: int = Field(default=0)
    n_issues: int = Field(default=0)
    # ",LARGO,MAR," (con comas a los lados: se filtra con LIKE '%,MAR,%').
    issues: str = Field(default="")
    # JSON {regla: detalle}. Sin valores del proveedor.
    details: str | None = Field(default=None)


# ─── Cotizador rápido por foto (app/estimate/) ─────────────────────


class EstimateUsage(SQLModel, table=True):
    """Contadores diarios del estimado: por visitante (hash de IP) y global.

    Tabla propia y no `settings`: hay una fila por visitante y día, y `runtime`
    lee `settings` entera cada 30 s. El incremento es un UPDATE condicional
    (`count < limit`), atómico en SQLite y Postgres. Se poda a los 2 días.
    """
    __tablename__ = "estimate_usage"

    scope: str = Field(primary_key=True, max_length=96)   # "global" | "ip:<hash>"
    day: str = Field(max_length=10)                        # YYYY-MM-DD (Argentina)
    count: int = Field(default=0)
    updated_at: datetime = Field(default_factory=utcnow)


class LookupEstimate(SQLModel, table=True):
    """Una fila por consulta de /app/lookup que pidió estimado (diseño 3.4).

    Sirve para el backtest, para recalibrar k y m y para el tablero de gasto.
    Sin datos personales: la IP va solo como hash con sal y no hay mail. Los
    detalles internos (candidatos de 1688, yuanes, escenarios de Vendure) viven
    acá y NUNCA en la respuesta al navegador. Retención: 90 días.
    """
    __tablename__ = "lookup_estimate"
    __table_args__ = (
        Index("ix_lookup_estimate_status_time", "estimate_status", "created_at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=utcnow, index=True)
    # "e_…" que viaja en la respuesta (vacío si no hubo rango).
    estimate_id: str | None = Field(default=None, max_length=40, index=True)
    source: str = Field(default="", max_length=40)
    # link | photo | link_1688 | dashboard
    input_kind: str = Field(default="link", max_length=16)
    marketplace: str = Field(default="other", max_length=24)
    image_sha256: str | None = Field(default=None, max_length=64)
    ip_hash: str | None = Field(default=None, max_length=32)
    # ok | skipped_found | no_candidates | low_confidence | over_budget |
    # rate_limited | timeout | error | disabled
    estimate_status: str = Field(default="error", max_length=20)
    # Motivo corto para diagnóstico (nunca el statusDetail crudo de Vendure).
    reason: str | None = Field(default=None, max_length=200)
    # Qué deadline cortó (global | apify | qwen | vendure | otapi), si alguno.
    deadline_hit: str | None = Field(default=None, max_length=20)
    total_ms: int = Field(default=0)
    # JSON {paso: ms}
    timings: str | None = Field(default=None)
    # Apify
    apify_launched: bool = Field(default=False)
    apify_status: str | None = Field(default=None, max_length=20)
    apify_run_ids: str | None = Field(default=None)      # JSON list
    apify_results: int = Field(default=0)
    apify_usd: float = Field(default=0.0)
    # El lookup terminó encontrando el producto en el catálogo (Apify perdido).
    ended_found: bool = Field(default=False)
    # JSON de candidatos: offerId, precio, CLIP, score_visual, banderas, si entró.
    candidates: str | None = Field(default=None)
    qwen_used: bool = Field(default=False)
    price_factor_k: float | None = Field(default=None)
    margin_pct: float | None = Field(default=None)
    # Caja / NCM según Vendure
    box_source: str | None = Field(default=None, max_length=24)
    box_sample_size: int | None = Field(default=None)
    tax_classification_code: str | None = Field(default=None, max_length=24)
    tax_classification_share: float | None = Field(default=None)
    profile_version: int | None = Field(default=None)
    # JSON: escenarios enviados y devueltos por Vendure
    vendure_scenarios: str | None = Field(default=None)
    # JSON: tramos mostrados [{quantity, low_cents, high_cents}]
    tiers: str | None = Field(default=None)
    currency: str | None = Field(default=None, max_length=8)
    cost_usd: float = Field(default=0.0)


# ─── Bandeja de revisión de precios (Pao) ──────────────────────────
# Ver app/pricing/price_review.py. Una ficha por revisión de un producto (una sola abierta por producto) y
# un registro de eventos que solo se agrega. La pasada de la noche NO escribe en Vendure: inactiva o reactiva
# solo una persona de PRICE_REVIEW_DECIDERS, desde app/pricing/price_review_actions.py (hugo_disabled, decision_*,
# kept_*). Las columnas paco_* existen para «Buscar otro proveedor» (etapa siguiente) y quedan en NULL.
# Los estados entran en VARCHAR(16): «buscando_prov», no «buscando_proveedor» (18), que Postgres rechaza.

REVIEW_STATES = (
    "propuesto", "en_revision", "corrigiendo", "buscando_prov",          # abiertos
    "mantenido",                                                          # se vigila
    "despublicado", "corregido", "cerrado_auto",                          # cerrados
)


class PriceReviewItem(SQLModel, table=True):
    __tablename__ = "price_review_item"
    __table_args__ = (
        # `open_key` = product_id mientras la ficha está abierta y NULL al cerrarla: así hay UNA sola abierta
        # por producto, igual en SQLite y Postgres, sin índices parciales (los NULL no chocan entre sí).
        Index("ix_pri_open_key", "open_key", unique=True),
        Index("ix_pri_state_since", "state", "state_since"),
        Index("ix_pri_product_opened", "product_id", "opened_at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    product_id: str = Field(max_length=64)
    # Denormalizados, como en el snapshot.
    product_name: str | None = Field(default=None, max_length=200)
    product_code: str | None = Field(default=None, max_length=64)
    product_slug: str | None = Field(default=None, max_length=200)
    image_url: str | None = Field(default=None, max_length=500)
    open_key: str | None = Field(default=None, max_length=64)
    state: str = Field(default="propuesto", max_length=16)
    state_since: datetime = Field(default_factory=utcnow)
    opened_at: datetime = Field(default_factory=utcnow)
    closed_at: datetime | None = Field(default=None)
    mode_at_open: int = Field(default=1)
    opened_run_id: int | None = Field(default=None)
    opened_snapshot_id: int | None = Field(default=None)
    last_run_id: int | None = Field(default=None)
    last_snapshot_id: int | None = Field(default=None)
    last_color: str | None = Field(default=None, max_length=16)
    last_margin_pct: float | None = Field(default=None)
    streak_nights: int = Field(default=0)
    # Las cifras firmes con las que se abrió.
    our_price_cents: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    ml_median_cents: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    firm_listing_count: int | None = Field(default=None)
    firm_seller_count: int | None = Field(default=None)
    price_ratio: float | None = Field(default=None)        # nuestro precio / mediana de ML
    reff_ratio: float | None = Field(default=None)         # nuestro precio / lo que le queda neto al revendedor
    flags: str | None = Field(default=None)                # JSON: lista de códigos (oficina, en_cola…)
    probable_cause: str | None = Field(default=None, max_length=8)    # a..e | ninguna
    fixable: str | None = Field(default=None, max_length=8)           # si | no | aprox
    # completo | pendiente (no se pudo leer el desglose: se reintenta) | parcial (se dejó de reintentar)
    diag_status: str | None = Field(default=None, max_length=12)
    diag: str | None = Field(default=None)                 # JSON, hasta 8 KB: números y códigos
    breakdown: str | None = Field(default=None)            # JSON, hasta 8 KB
    # ── Decisiones y escritura de `enabled` (price_review_actions.py) ──
    hugo_disabled: bool | None = Field(default=None)
    enabled_before: bool | None = Field(default=None)
    disabled_at: datetime | None = Field(default=None)
    reactivated_at: datetime | None = Field(default=None)
    vendure_error: str | None = Field(default=None, max_length=300)
    decision: str | None = Field(default=None, max_length=16)
    decision_by: str | None = Field(default=None, max_length=120)
    decision_at: datetime | None = Field(default=None)
    decision_motive_code: str | None = Field(default=None, max_length=24)
    decision_motive_text: str | None = Field(default=None, max_length=500)
    kept_ratio: float | None = Field(default=None)
    kept_median_cents: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    kept_our_price_cents: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    # «Buscar otro proveedor» (etapa siguiente, sin uso todavía).
    paco_sid: str | None = Field(default=None, max_length=64)
    paco_sent_at: datetime | None = Field(default=None)
    paco_status: str | None = Field(default=None, max_length=16)
    paco_checked_at: datetime | None = Field(default=None)
    reopen_count: int = Field(default=0)
    # Para cambiar de estado de forma atómica (UPDATE … WHERE state = :esperado AND version = :v).
    version: int = Field(default=1)


class PriceReviewEvent(SQLModel, table=True):
    """Registro de lo que pasó con una ficha. SOLO SE AGREGA: nunca se edita ni se borra (la única columna
    que cambia es `notified_at`, cuando el evento ya salió en un mail). `actor` es el email de quien lo hizo
    o `hugo:auto` si lo hizo el sistema."""
    __tablename__ = "price_review_event"
    __table_args__ = (
        Index("ix_pre_item_at", "item_id", "at"),
        Index("ix_pre_notified", "notified_at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    item_id: int
    product_id: str = Field(max_length=64)
    at: datetime = Field(default_factory=utcnow)
    actor: str = Field(max_length=120)
    kind: str = Field(max_length=24)
    from_state: str | None = Field(default=None, max_length=16)
    to_state: str | None = Field(default=None, max_length=16)
    motive_code: str | None = Field(default=None, max_length=24)
    motive_text: str | None = Field(default=None, max_length=500)
    enabled_before: bool | None = Field(default=None)
    enabled_after: bool | None = Field(default=None)
    run_id: int | None = Field(default=None)
    snapshot_id: int | None = Field(default=None)
    payload: str | None = Field(default=None)               # JSON, hasta 2 KB
    notified_at: datetime | None = Field(default=None)


class EventLogIsAppendOnly(RuntimeError):
    """Se intentó editar o borrar un evento de la bandeja."""


@event.listens_for(PriceReviewEvent, "before_update")
def _events_are_not_edited(_mapper, _connection, target) -> None:  # noqa: ANN001
    changed = {a.key for a in sa_inspect(target).attrs if a.history.has_changes()}
    if changed - {"notified_at"}:
        raise EventLogIsAppendOnly(f"price_review_event es de solo agregar: no se edita ({sorted(changed)})")


@event.listens_for(PriceReviewEvent, "before_delete")
def _events_are_not_deleted(_mapper, _connection, target) -> None:  # noqa: ANN001
    raise EventLogIsAppendOnly("price_review_event es de solo agregar: no se borra")


class LuisIntake(SQLModel, table=True):
    """Un producto que mandó Luis y no estaba en el catálogo (ver pricing/luis_intake.py): lo que trajo Google Lens de
    Mercado Libre al recibirlo y, cuando Paco lo sube a Vendure, nuestro precio contra esa mediana con su color.
    Una fila por producto de Luis: `offer_id` es el offer id si el link es de 1688, o "u" + hash del link si es de otra
    tienda (KYD, TikTok, Amazon)."""
    __tablename__ = "luis_intake"

    id: int | None = Field(default=None, primary_key=True)
    offer_id: str = Field(max_length=32, unique=True, index=True)
    source_url: str = Field(default="", max_length=2048)
    name: str = Field(default="", max_length=300)
    image_url: str = Field(default="", max_length=2048)
    created_at: datetime = Field(default_factory=utcnow)
    # pendiente | ok | sin_ml | error | apagado
    lens_status: str = Field(default="pendiente", max_length=12)
    lens_ran_at: datetime | None = None
    lens_usd: float = Field(default=0.0)
    # Versión del paso de Lens que llenó la fila (luis_intake.LENS_VERSION); None = la primera, sin precio de ML.
    lens_version: int | None = None
    # Foto que se pasó por Lens. Si sin_ml con la de 1688 y después llega la de Vendure, se relensea con esa.
    lens_image: str | None = Field(default=None, max_length=2048)
    # JSON: [{"title", "price_cents", "url"}] — solo ML Argentina con precio en ARS.
    ml_matches: str = Field(default="[]")
    ml_median_cents: int | None = None
    # esperando_subida | comparado | sin_precio
    status: str = Field(default="esperando_subida", max_length=20, index=True)
    vendure_product_id: str | None = Field(default=None, max_length=64, index=True)
    vendure_name: str | None = Field(default=None, max_length=300)
    vendure_image_url: str | None = Field(default=None, max_length=2048)
    uploaded_at: datetime | None = None
    compared_at: datetime | None = None
    # Búsqueda de Paco que Hugo lanzó para esta fila: Paco sube a Vendure el proveedor de 1688 que ÉL eligió (otro link
    # que el de Luis, o uno de 1688 para algo que vino de KYD), así que la unión con Vendure sale de esa búsqueda.
    paco_search_id: str | None = Field(default=None, max_length=64, index=True)
    paco_checked_at: datetime | None = None
    our_price_cents: int | None = None
    margin_pct: float | None = None
    color: str | None = Field(default=None, max_length=16)
    # Portón de precio (pricing/price_gate.py, pm_mode = 2): qué hizo Hugo con lo que subió Paco. activado | bandeja |
    # rojo_inactivo | None (todavía no pasó). `gate_reason` dice por qué; `gate_at` cuándo.
    gate_status: str | None = Field(default=None, max_length=16)
    gate_reason: str | None = Field(default=None, max_length=300)
    gate_at: datetime | None = None
    # El hilo del producto en el tablero del motor (app/motor_eventos.py): llega en `/verify` y viaja con el producto.
    hilo: str | None = Field(default=None, max_length=128)


class FastReady(SQLModel, table=True):
    """Un intento de la vía rápida (pricing/fast_ready.py): un producto recién subido, medido en el momento. Una fila por
    producto: qué resultó (`listo` = quedó en la bandeja para publicar con un click), por qué, con qué números y en cuánto
    tiempo desde el primer aviso de la subida. Solo números y códigos."""
    __tablename__ = "fast_ready"
    __table_args__ = (Index("ix_fast_ready_seen", "first_seen_at"),)

    id: int | None = Field(default=None, primary_key=True)
    product_id: str = Field(max_length=64, unique=True, index=True)
    product_name: str | None = Field(default=None, max_length=200)
    product_code: str | None = Field(default=None, max_length=64)
    first_seen_at: datetime = Field(default_factory=utcnow)
    attempts: int = Field(default=0)
    # pendiente | listo | no_listo | omitido | error
    status: str = Field(default="pendiente", max_length=12)
    reason: str | None = Field(default=None, max_length=40)
    reason_text: str | None = Field(default=None, max_length=300)
    measured_at: datetime | None = None
    finished_at: datetime | None = None
    seconds_to_finish: float | None = None
    color: str | None = Field(default=None, max_length=16)
    margin_pct: float | None = None
    our_price_cents: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    ml_median_cents: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    listing_count: int | None = None
    seller_count: int | None = None
    match_origin: str | None = Field(default=None, max_length=16)
    snapshot_id: int | None = None
    run_id: int | None = None
    item_id: int | None = None
    apify_usd: float = Field(default=0.0)
    measures_usd: float = Field(default=0.0)
    hilo: str | None = Field(default=None, max_length=128)


class ProhibidoAnulado(SQLModel, table=True):
    """Una persona dijo, para UN producto y UNA categoría, que el freno de lo que no vendemos se equivoca (un falso
    positivo de la lista). Mientras la fila no esté revocada, ese producto no se frena por esa categoría. Queda quién,
    cuándo y por qué; no se borra: se revoca (pricing/price_review_actions.py, `allow_not_sold`)."""
    __tablename__ = "prohibido_anulado"
    __table_args__ = (Index("ix_prohibido_anulado_product", "product_id", "categoria"),)

    id: int | None = Field(default=None, primary_key=True)
    product_id: str = Field(max_length=64)
    categoria: str = Field(max_length=80)
    palabra: str = Field(default="", max_length=120)
    product_name: str | None = Field(default=None, max_length=200)
    actor: str = Field(max_length=120)
    at: datetime = Field(default_factory=utcnow)
    note: str = Field(default="", max_length=500)
    revoked_at: datetime | None = None
    revoked_by: str | None = Field(default=None, max_length=120)


class LlmUsage(SQLModel, table=True):
    """Una llamada a un modelo de lenguaje o de visión (Claude, Gemini, Qwen, MiMo, OpenAI): modelo, tokens, costo estimado
    y para qué se usó (app/llm_usage.py). Solo números y códigos: nunca el prompt ni la respuesta."""
    __tablename__ = "llm_usage"
    __table_args__ = (Index("ix_llm_usage_at", "at"),)

    id: int | None = Field(default=None, primary_key=True)
    at: datetime = Field(default_factory=utcnow)
    provider: str = Field(default="", max_length=24)
    model: str = Field(default="", max_length=80)
    purpose: str = Field(default="", max_length=40)
    input_tokens: int = Field(default=0)
    output_tokens: int = Field(default=0)
    cost_usd: float = Field(default=0.0)
    # True si el costo salió de la tabla de precios (o de un setting), no de la factura del proveedor.
    cost_estimated: bool = Field(default=True)
    ok: bool = Field(default=True)


class RadarPrecheck(SQLModel, table=True):
    """Prechequeo de Luis ANTES de pagar la búsqueda de Paco (pricing/radar_precheck.py): el candidato, la búsqueda en ML
    por la cola de la oficina / Apify (id `pc-<id>` en `ml_web_result`) y el veredicto ESTIMADO del semáforo."""
    __tablename__ = "radar_precheck"

    id: int | None = Field(default=None, primary_key=True)
    ref: str = Field(max_length=64, unique=True, index=True)
    client: str | None = Field(default=None, max_length=40)
    titulo_es: str = Field(default="", max_length=300)
    titulo_zh: str = Field(default="", max_length=300)
    imagen_url: str = Field(default="", max_length=2048)
    precio_cny_moq: float = Field(default=0.0)
    moq: int = Field(default=1)
    peso_kg: float | None = None
    medidas_cm: str | None = Field(default=None, max_length=60)   # JSON [l, a, h]
    categoria: str | None = Field(default=None, max_length=80)
    query: str = Field(default="", max_length=200)
    created_at: datetime = Field(default_factory=utcnow)
    requested_at: datetime = Field(default_factory=utcnow)
    # pendiente | listo | error
    estado: str = Field(default="pendiente", max_length=12, index=True)
    color: str | None = Field(default=None, max_length=16)
    ml_median_cents: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    n_identicos: int = Field(default=0)
    vendidos_total: int | None = None
    publicaciones: int = Field(default=0)
    precio_app_cents: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    # De dónde salió `precio_app_cents`: vendure_estimate (estimateImportPrice, la fórmula de la tienda) | factor (respaldo).
    fuente_precio: str | None = Field(default=None, max_length=20)
    precio_max_cents: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    margen_pct: float | None = None
    motivo: str | None = Field(default=None, max_length=300)
    # JSON: cómo se calculó el precio de la app (fuente_precio y, según el caso, lo que devolvió Vendure o el factor).
    factor: str | None = Field(default=None)
    # JSON: los idénticos (título, precio, vendidos, link) para mostrar.
    matches: str | None = Field(default=None)
    medido_at: datetime | None = None
    attempts: int = Field(default=0)


class PriceFactorSample(SQLModel, table=True):
    """Un desglose real de Vendure (`bulkPriceTierBreakdowns`) reducido a lo que necesita el prechequeo para estimar el precio
    de la app sin otra fórmula: fábrica en yuanes por unidad, factura en pesos por unidad, factura/fob y valor por m³."""
    __tablename__ = "price_factor_sample"
    __table_args__ = (Index("ix_pfs_product_tier", "product_id", "tier_id", unique=True),)

    id: int | None = Field(default=None, primary_key=True)
    product_id: str = Field(max_length=64)
    tier_id: str = Field(default="", max_length=64)
    category: str | None = Field(default=None, max_length=80)
    cny_unit: float = Field(default=0.0)
    factura_unit_cents: int = Field(default=0, sa_column=Column(BigInteger, nullable=False))
    fob_usd: float = Field(default=0.0)
    factura_usd: float = Field(default=0.0)
    total_cbm: float | None = None
    cny_to_usd: float | None = None
    usd_to_channel: float | None = None
    source: str = Field(default="bandeja", max_length=16)
    captured_at: datetime = Field(default_factory=utcnow)


class SemaforoCorreccion(SQLModel, table=True):
    """Una persona hizo lo contrario de lo que decía el semáforo: prendió un producto que Hugo veía rojo, o apagó uno que
    veía verde (en Vendure o desde la bandeja). Hugo no lo revierte: lo anota acá con los datos del cálculo de ese momento y
    deja el producto fuera de las acciones automáticas por `pm_correction_hold_days` días (salvo que cambie su precio).
    El aprendizaje semanal (pricing/semaforo_aprende.py) lee esta tabla para proponer cortes por segmento."""
    __tablename__ = "semaforo_correcciones"
    __table_args__ = (
        Index("ix_sc_product_at", "product_id", "at"),
        Index("ix_sc_at", "at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    product_id: str = Field(max_length=64)
    product_name: str | None = Field(default=None, max_length=200)
    at: datetime = Field(default_factory=utcnow)
    # Quién: el email de la persona (bandeja) o «vendure» si se vio el cambio en Vendure sin saber quién fue.
    actor: str = Field(default="vendure", max_length=120)
    # De dónde salió: vendure (prendido/apagado a mano en Vendure) | bandeja (Mantener, Activar, Despublicar, Deshacer).
    origin: str = Field(default="vendure", max_length=12)
    # Lo que decía Hugo (verde | rojo), si era firme, y lo que hizo la persona (activar | inactivar | mantener).
    hugo_color: str = Field(max_length=16)
    hugo_firm: bool = Field(default=True)
    human_decision: str = Field(max_length=16)
    # Los datos del cálculo en ese momento.
    snapshot_id: int | None = Field(default=None)
    run_id: int | None = Field(default=None)
    our_price_cents: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    ml_median_cents: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    firm_listings: int | None = Field(default=None)       # n idénticos firmes
    firm_sellers: int | None = Field(default=None)
    margin_pct: float | None = Field(default=None)
    price_ratio: float | None = Field(default=None)       # nuestro precio / mediana de ML
    tier_used: str | None = Field(default=None, max_length=40)
    category: str | None = Field(default=None, max_length=80)
    # Por qué (opcional, lo completa una persona): precio_ok | match_malo | estrategia | otro. Con match_malo, las
    # publicaciones que no eran el mismo producto van a `market_match_feedback` (`bad_ml_ids`, JSON).
    motive: str | None = Field(default=None, max_length=24)
    note: str | None = Field(default=None, max_length=500)
    bad_ml_ids: str | None = Field(default=None)
    # Hasta cuándo Hugo no actúa solo sobre el producto (si su precio sigue siendo `our_price_cents`).
    hold_until: datetime | None = Field(default=None)


class SemaforoAjuste(SQLModel, table=True):
    """Un ajuste del semáforo por segmento que salió de las correcciones humanas. SOLO afecta las acciones automáticas
    (pm_mode = 2): un caso que cae en el segmento y no pasa el corte ajustado va a la bandeja de Pao en vez de que Hugo lo
    active o lo apague. La tabla es el historial: no se borra; cada fila dice qué cambió, por qué y con cuántas
    correcciones, quién lo aprobó y si se deshizo."""
    __tablename__ = "semaforo_ajustes"
    __table_args__ = (Index("ix_sa_status", "status", "segment"),)

    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=utcnow)
    segment: str = Field(max_length=80)                    # pocos_identicos | margen_borde | precio:alto | categoria:X …
    direction: str = Field(max_length=8)                   # rojo (apagar solo) | verde (activar solo)
    param: str = Field(max_length=24)                      # yellow_min | green_min | min_listings | max_price_ratio
    old_value: float
    new_value: float
    n_corrections: int = Field(default=0)
    n_direction: int = Field(default=0)                    # correcciones en ese sentido (para la proporción)
    reason: str = Field(default="", max_length=500)
    evidence: str | None = Field(default=None)             # JSON: ids de las correcciones
    # propuesto | aplicado | rechazado | deshecho | reemplazado
    status: str = Field(default="propuesto", max_length=12)
    replaces_id: int | None = Field(default=None)          # el ajuste aplicado del mismo segmento que reemplazó
    decided_by: str | None = Field(default=None, max_length=120)
    decided_at: datetime | None = Field(default=None)
    undone_by: str | None = Field(default=None, max_length=120)
    undone_at: datetime | None = Field(default=None)


class MeasuresCheck(SQLModel, table=True):
    """¿Las medidas del producto, de la caja individual y de la caja master tienen sentido con el producto?
    (pricing/measures_check.py). Una fila por producto: la última revisión. Primero reglas puras (la caja más chica que el
    producto, la master que no entra las unidades…) y, si pasan, una IA barata (el modelo del juez: MiMo) con la foto, el
    nombre y las medidas. Se vuelve a mirar cuando cambian las medidas o el nombre (`specs_hash`)."""
    __tablename__ = "measures_check"

    id: int | None = Field(default=None, primary_key=True)
    product_id: str = Field(max_length=64, unique=True, index=True)
    product_name: str | None = Field(default=None)
    product_code: str | None = Field(default=None)
    product_image_url: str | None = Field(default=None)
    product_enabled: bool | None = Field(default=None)
    checked_at: datetime = Field(default_factory=utcnow)
    specs_hash: str = Field(default="", max_length=64)
    specs: str | None = Field(default=None)                # JSON: las medidas que se revisaron
    # ok | dudoso | mal | sin_medidas | error
    verdict: str = Field(default="error", max_length=12)
    # producto / caja / master: ok | dudoso | mal | sin_dato
    product_verdict: str | None = Field(default=None, max_length=12)
    box_verdict: str | None = Field(default=None, max_length=12)
    master_verdict: str | None = Field(default=None, max_length=12)
    source: str = Field(default="reglas", max_length=12)   # reglas | ia
    problems: str | None = Field(default=None)             # JSON: lista de problemas en texto
    motive: str | None = Field(default=None, max_length=500)
    expected: str | None = Field(default=None)             # JSON: lo que la IA estima que debería ser
    model: str | None = Field(default=None, max_length=80)
    cost_usd: float = Field(default=0.0)
