"""Settings runtime — editables desde el dashboard sin redeploy.

Lee/escribe la tabla `settings` (key-value). Si una key no existe en la DB,
devuelve el default del .env. Cache en memoria con TTL corto.

Lista canónica de claves editables: ver SETTINGS_SCHEMA abajo.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from sqlmodel import Session, select

from app.clock import utcnow
from app.config import get_settings
from app.db.models import Setting
from app.db.session import engine

log = logging.getLogger(__name__)

_TTL_SECONDS = 30.0
_cache: dict[str, Any] = {}
_cache_loaded_at: float = 0.0
_lock = threading.Lock()


@dataclass(slots=True, frozen=True)
class SettingMeta:
    key: str
    label: str
    description: str
    type: str           # "float" | "int"
    parser: Callable[[str], Any]
    default_attr: str   # nombre del campo en Settings (.env) para el default
    min: float | None = None
    max: float | None = None
    step: float | None = None
    group: str = "general"


# Esquema canónico — lista única de qué settings son runtime-editables.
SETTINGS_SCHEMA: list[SettingMeta] = [
    # Dedup
    SettingMeta(
        key="dedup_url_threshold",
        label="Threshold URL match",
        description="Score mínimo para considerar duplicado por source URL. 1.0 = match exacto requerido.",
        type="float", parser=float,
        default_attr="dedup_url_threshold",
        min=0.0, max=1.0, step=0.01, group="dedup",
    ),
    SettingMeta(
        key="dedup_image_threshold",
        label="Threshold Image hash",
        description="Score mínimo para considerar duplicado por similitud visual. Más alto = más estricto.",
        type="float", parser=float,
        default_attr="dedup_image_threshold",
        min=0.5, max=1.0, step=0.01, group="dedup",
    ),
    SettingMeta(
        key="dedup_text_threshold",
        label="Threshold Texto",
        description="Score mínimo para considerar duplicado por similitud de título+descripción.",
        type="float", parser=float,
        default_attr="dedup_text_threshold",
        min=0.5, max=1.0, step=0.01, group="dedup",
    ),
    SettingMeta(
        key="dedup_image_text_gate",
        label="Gate de imagen (ahorro de costo)",
        description=(
            "Solo se descargan/hashean imágenes para comparar un par cuando su "
            "similitud de texto supera este valor. Más alto = menos descargas = "
            "menos costo, pero puede perder duplicados con misma foto y título muy "
            "distinto. 0 = sin gate (compara imagen siempre)."
        ),
        type="float", parser=float,
        default_attr="dedup_image_text_gate",
        min=0.0, max=1.0, step=0.05, group="dedup",
    ),
    # Match por imagen del b2box app (/app/lookup)
    SettingMeta(
        key="embed_match_threshold",
        label="Threshold CLIP (match del app)",
        description=(
            "Coseno mínimo para decirle al app 'lo tenemos'. El índice está CENTRADO: "
            "la escala no es la del coseno crudo. Medido contra el catálogo real: "
            "0.72 → 1% de falsos positivos y 18.5% de recall; 0.65 → 5% y 27%; "
            "0.62 → 10% y 33%. Valores >0.80 son de la escala vieja (sin centrar) y "
            "dejan al app sin encontrar nada."
        ),
        type="float", parser=float,
        default_attr="embed_match_threshold",
        min=0.2, max=1.0, step=0.01, group="app",
    ),
    SettingMeta(
        key="embed_suggest_threshold",
        label="Threshold de sugerencia",
        description=(
            "Por debajo del threshold de match pero por encima de este valor, el producto "
            "no se muestra como encontrado pero viaja como 'mejor candidato' en el "
            "formulario que se abre en Cloud."
        ),
        type="float", parser=float,
        default_attr="embed_suggest_threshold",
        min=0.1, max=1.0, step=0.01, group="app",
    ),
    SettingMeta(
        key="embed_name_confirm_threshold",
        label="Threshold de nombre (confirma)",
        description=(
            "Similitud mínima entre el título de origen y el nombre del catálogo para "
            "que el nombre CONFIRME el candidato: gana aunque su foto no sea la de mayor "
            "score y rescata un match de imagen flojo. Sube para exigir más coincidencia "
            "de nombre; baja si productos que sí tenemos no se reconocen."
        ),
        type="float", parser=float,
        default_attr="embed_name_confirm_threshold",
        min=0.3, max=1.0, step=0.01, group="app",
    ),
    SettingMeta(
        key="embed_name_reject_threshold",
        label="Threshold de nombre (veta)",
        description=(
            "Si el nombre del mejor candidato por imagen queda por debajo de esto, se "
            "considera que no tiene nada que ver y se VETA el match: evita mostrar un "
            "producto totalmente distinto. Sube para vetar más agresivo; 0 = sin veto."
        ),
        type="float", parser=float,
        default_attr="embed_name_reject_threshold",
        min=0.0, max=1.0, step=0.01, group="app",
    ),
    SettingMeta(
        key="embed_name_rescue_image_floor",
        label="Piso de imagen para rescate por nombre",
        description=(
            "Coseno mínimo que igual se le exige a la foto de un candidato que el NOMBRE "
            "confirma. Nuestras fichas suelen tener láminas de marketing (varias unidades, "
            "fondo de color) y contra la foto blanca del marketplace puntúan bajo aunque "
            "sean el mismo producto. Escala centrada: el impostor mediano da ~0.38. Bajalo "
            "si productos que sí tenemos siguen sin aparecer."
        ),
        type="float", parser=float,
        default_attr="embed_name_rescue_image_floor",
        min=0.0, max=1.0, step=0.01, group="app",
    ),
    SettingMeta(
        key="vision_affirm_confidence",
        label="Confianza del rerank para afirmar",
        description=(
            "Cuando el modelo con visión elige un candidato, esta es la confianza "
            "mínima para decirle al app 'lo tenemos'. Por debajo el producto viaja "
            "como sugerencia y el cliente decide. Subilo si aparecen falsos positivos."
        ),
        type="float", parser=float,
        default_attr="vision_affirm_confidence",
        min=0.0, max=1.0, step=0.05, group="app",
    ),
    SettingMeta(
        key="vision_affirm_confidence_approximate",
        label="Confianza para afirmar con foto prestada",
        description=(
            "Cuando ML bloquea la publicación, Hugo resuelve el producto buscando su "
            "nombre en el catálogo del marketplace: las fotos que ve el modelo son de "
            "un homónimo, no las que mandó el cliente. Esta es la confianza mínima para "
            "afirmar 'lo tenemos' en ese caso. Se le pide más que al caso normal, pero "
            "un veredicto casi seguro del modelo que sí miró las fotos alcanza. Ojo: "
            "solo aplica al rerank de visión — el match por CLIP a secas nunca afirma "
            "con foto prestada."
        ),
        type="float", parser=float,
        default_attr="vision_affirm_confidence_approximate",
        min=0.0, max=1.0, step=0.05, group="app",
    ),
    # Pricing
    SettingMeta(
        key="price_drift_threshold",
        label="% mínimo para alertar",
        description="Variación mínima del precio fuente que dispara una alerta. Ej: 0.05 = 5%.",
        type="float", parser=float,
        default_attr="price_drift_threshold",
        min=0.0, max=1.0, step=0.01, group="pricing",
    ),
    SettingMeta(
        key="price_drift_max_auto",
        label="% crítico (revisión manual)",
        description="Variación brusca que se marca como crítica para revisión humana.",
        type="float", parser=float,
        default_attr="price_drift_max_auto",
        min=0.0, max=2.0, step=0.05, group="pricing",
    ),
    # Scheduler
    SettingMeta(
        key="audit_interval_hours",
        label="Cada cuántas horas correr la auditoría",
        description="Intervalo automático de las auditorías (duplicados, precios, calidad, PA, BX). 336h = 14 días.",
        type="int", parser=int,
        default_attr="audit_interval_hours",
        min=1, max=720, step=1, group="scheduler",
    ),
    SettingMeta(
        key="catalog_full_refresh_seconds",
        label="Full refresh del catálogo Vendure (segundos)",
        description=(
            "Cada cuánto Hugo baja TODO el catálogo de Vendure (caro para su base). "
            "Entre medio solo trae productos modificados. 43200 = 12 h."
        ),
        type="int", parser=int,
        default_attr="catalog_full_refresh_seconds",
        min=600, max=86400, step=600, group="scheduler",
    ),
    SettingMeta(
        key="otapi_daily_budget",
        label="Budget diario OTAPI (calls)",
        description="Máximo de llamadas a RapidAPI/OTAPI por día (UTC). Al llegar, los siguientes fetch se saltean.",
        type="int", parser=int,
        default_attr="otapi_daily_budget",
        min=0, max=5000, step=10, group="scheduler",
    ),
    SettingMeta(
        key="apify_meli_daily_budget",
        label="Apify: links de ML por día",
        description=(
            "Links de Mercado Libre por día (UTC) que se mandan a Apify cuando ni la API ni la "
            "ficha de catálogo dan la foto. ~USD 0,005 cada uno y 1-3 min de espera. "
            "0 = apagado. Sin APIFY_TOKEN no corre aunque haya cupo."
        ),
        type="int", parser=int,
        default_attr="apify_meli_daily_budget",
        min=0, max=500, step=10, group="app",
    ),
    SettingMeta(
        key="apify_1688_daily_budget",
        label="Apify: corridas de búsqueda en 1688 por foto por día",
        description=(
            "Corridas por día (UTC) del actor que busca la foto en 1688 (cotizador rápido). "
            "~USD 0,02 cada una; una consulta lenta puede usar 2 (corrida de cobertura). "
            "0 = apagado. Sin APIFY_TOKEN no corre aunque haya cupo."
        ),
        type="int", parser=int,
        default_attr="apify_1688_daily_budget",
        min=0, max=5000, step=10, group="app",
    ),
    # Límites del lookup público y del rerank de visión
    SettingMeta(
        key="lookup_visitor_daily_limit",
        label="Lookup: consultas por día por visitante del storefront",
        description=(
            "Tope de /app/lookup por visitante (IP real que manda el storefront, con hash) y por "
            "día. Pasarse = 429. Solo aplica a clientes de confianza que mandan visitor.ip. "
            "0 = ninguna."
        ),
        type="int", parser=int,
        default_attr="lookup_visitor_daily_limit",
        min=0, max=1000, step=5, group="app",
    ),
    SettingMeta(
        key="lookup_visitor_per_minute",
        label="Lookup: consultas por minuto por visitante del storefront",
        description="Ráfaga por visitante del storefront. Pasarse = 429. 0 = ninguna.",
        type="int", parser=int,
        default_attr="lookup_visitor_per_minute",
        min=0, max=120, step=1, group="app",
    ),
    SettingMeta(
        key="lookup_shared_daily_limit",
        label="Lookup: consultas por día del storefront sin IP de visitante",
        description=(
            "Tope diario COMPARTIDO de /app/lookup para los pedidos de un cliente de confianza "
            "que no traen visitor.ip válida (todos cuentan contra la IP del socket). Pasarse = "
            "429. 0 = ninguna."
        ),
        type="int", parser=int,
        default_attr="lookup_shared_daily_limit",
        min=0, max=100000, step=100, group="app",
    ),
    SettingMeta(
        key="lookup_shared_per_minute",
        label="Lookup: consultas por minuto del storefront sin IP de visitante",
        description="Ráfaga compartida de los pedidos sin visitor.ip válida. Pasarse = 429.",
        type="int", parser=int,
        default_attr="lookup_shared_per_minute",
        min=0, max=1000, step=5, group="app",
    ),
    SettingMeta(
        key="vision_rerank_daily_budget",
        label="Rerank de visión del catálogo: llamadas por día",
        description=(
            "Llamadas por día (UTC) al modelo de visión (Sonnet) que elige el producto del "
            "catálogo en /app/lookup. Sin cupo el lookup sigue solo con CLIP. 0 = apagado."
        ),
        type="int", parser=int,
        default_attr="vision_rerank_daily_budget",
        min=0, max=20000, step=50, group="app",
    ),
    SettingMeta(
        key="vision_skip_clip_score",
        label="Rerank de visión: saltearlo si CLIP ya está seguro",
        description=(
            "0 = el modelo de visión mira cada búsqueda con fotos (como siempre). Con un valor (p. ej. 0,90): si el mejor "
            "candidato por imagen llega a ese score, su nombre no lo contradice y la foto es la del link, /app/lookup "
            "afirma con CLIP y no paga la llamada al modelo de visión. Medir antes de prenderlo: muy bajo y el app afirma "
            "productos parecidos que no son."
        ),
        type="float", parser=float,
        default_attr="vision_skip_clip_score",
        min=0.0, max=1.0, step=0.01, group="app",
    ),
    # Cotizador rápido por foto (app/estimate/)
    SettingMeta(
        key="estimate_enabled",
        label="Estimado por foto prendido (1 / 0)",
        description=(
            "1 = /app/lookup con want_estimate busca la foto en 1688 (Apify) y devuelve un rango "
            "de precio estimado. 0 = apagado: el lookup responde como siempre. Además necesita "
            "cupo de Apify 1688 y del estimado."
        ),
        type="int", parser=int,
        default_attr="estimate_enabled",
        min=0, max=1, step=1, group="app",
    ),
    SettingMeta(
        key="estimate_daily_budget",
        label="Estimado: consultas por día (todos los visitantes)",
        description=(
            "Estimados por día (hora de Argentina) entre todos los visitantes. Cada uno puede "
            "gastar una o dos corridas de Apify (~USD 0,02 c/u) y una llamada a Qwen. 0 = ninguno."
        ),
        type="int", parser=int,
        default_attr="estimate_daily_budget",
        min=0, max=5000, step=10, group="app",
    ),
    SettingMeta(
        key="estimate_price_factor_k",
        label="Estimado: factor k sobre el precio de Apify",
        description=(
            "Multiplica el precio en yuanes que trae el actor de 1688 (primer tramo). Medido el "
            "20-oct: 1,10. No se aplica a los links de 1688, que se leen por id."
        ),
        type="float", parser=float,
        default_attr="estimate_price_factor_k",
        min=0.5, max=3.0, step=0.01, group="app",
    ),
    SettingMeta(
        key="estimate_margin_pct",
        label="Estimado: margen ± del rango (%)",
        description=(
            "Cuánto se abre el rango para cada lado sobre lo que da Vendure. Sin juez Qwen o con "
            "la caja que no sale de los vecinos se abre un poco más."
        ),
        type="float", parser=float,
        default_attr="estimate_margin_pct",
        min=0.0, max=50.0, step=1.0, group="app",
    ),
    SettingMeta(
        key="estimate_tier_qty_1",
        label="Estimado: cantidad del tramo 1",
        description="Primera cantidad de la tabla por tramos (provisoria: confirmar).",
        type="int", parser=int,
        default_attr="estimate_tier_qty_1",
        min=1, max=100000, step=10, group="app",
    ),
    SettingMeta(
        key="estimate_tier_qty_2",
        label="Estimado: cantidad del tramo 2",
        description="Segunda cantidad de la tabla por tramos (provisoria: confirmar).",
        type="int", parser=int,
        default_attr="estimate_tier_qty_2",
        min=1, max=100000, step=10, group="app",
    ),
    SettingMeta(
        key="estimate_tier_qty_3",
        label="Estimado: cantidad del tramo 3",
        description="Tercera cantidad de la tabla por tramos (provisoria: confirmar).",
        type="int", parser=int,
        default_attr="estimate_tier_qty_3",
        min=1, max=100000, step=10, group="app",
    ),
    # Reglas que descartan un estimado (30-oct: se prefiere un rango a no dar nada).
    SettingMeta(
        key="estimate_single_good_min_score",
        label="Estimado: con 1 sola oferta, puntaje mínimo del juez",
        description=(
            "Hacen falta 2 ofertas de 1688 que sean el mismo producto. Con 1 sola alcanza si "
            "el juez de IA le dio al menos este puntaje (0-100). 0 = siempre pedir 2."
        ),
        type="int", parser=int,
        default_attr="estimate_single_good_min_score",
        min=0, max=100, step=5, group="app",
    ),
    SettingMeta(
        key="estimate_max_dispersion",
        label="Estimado: dispersión máxima de precios (techo/piso)",
        description=(
            "Cuánto más caro puede ser el precio más alto de las ofertas buenas que el más "
            "bajo. Con más, no se da precio (o se recortan las puntas, ver abajo)."
        ),
        type="float", parser=float,
        default_attr="estimate_max_dispersion",
        min=1.2, max=10.0, step=0.1, group="app",
    ),
    SettingMeta(
        key="estimate_trim_dispersed",
        label="Estimado: recortar precios de las puntas (1 / 0)",
        description=(
            "1 = si los precios están más dispersos que el máximo, se sacan los de las puntas "
            "hasta entrar y se da ese rango. 0 = no se da precio."
        ),
        type="int", parser=int,
        default_attr="estimate_trim_dispersed",
        min=0, max=1, step=1, group="app",
    ),
    SettingMeta(
        key="estimate_bait_fallback",
        label="Estimado: usar los precios aunque parezcan carnada (1 / 0)",
        description=(
            "Se descartan los precios de menos de la mitad o más del doble de la mediana "
            "(ofertas gancho). 1 = si así quedan muy pocos, se usan todos los de las ofertas "
            "buenas. 0 = no se da precio."
        ),
        type="int", parser=int,
        default_attr="estimate_bait_fallback",
        min=0, max=1, step=1, group="app",
    ),
    SettingMeta(
        key="estimate_max_range_ratio",
        label="Estimado: ancho máximo del rango (techo/piso)",
        description="El rango que ve el cliente no puede ser más ancho que esto.",
        type="float", parser=float,
        default_attr="estimate_max_range_ratio",
        min=1.2, max=5.0, step=0.1, group="app",
    ),
    SettingMeta(
        key="estimate_clamp_wide_range",
        label="Estimado: angostar un rango demasiado ancho (1 / 0)",
        description=(
            "1 = un rango más ancho que el máximo se angosta alrededor de su centro y se "
            "muestra. 0 = no se da precio."
        ),
        type="int", parser=int,
        default_attr="estimate_clamp_wide_range",
        min=0, max=1, step=1, group="app",
    ),
    SettingMeta(
        key="estimate_reuse_hours",
        label="Estimado: la misma foto da el mismo precio durante (horas)",
        description=(
            "Si llega exactamente la misma foto dentro de estas horas, se devuelve el mismo "
            "estimado sin volver a buscar en 1688 (ni pagar Apify). 0 = siempre busca."
        ),
        type="int", parser=int,
        default_attr="estimate_reuse_hours",
        min=0, max=720, step=1, group="app",
    ),
    SettingMeta(
        key="estimate_offer_photo",
        label="Estimado: foto de la fábrica limpia en la card (1 / 0)",
        description=(
            "1 = junto al precio va la foto de la oferta de 1688 más parecida, limpia por "
            "IA (sin texto chino, marcas ni logos, fondo blanco). Corre mientras se calcula "
            "el precio. Cuesta una llamada al modelo de imagen por foto nueva. 0 = el chat "
            "muestra la foto que mandó el cliente."
        ),
        type="int", parser=int,
        default_attr="estimate_offer_photo",
        min=0, max=1, step=1, group="app",
    ),
    SettingMeta(
        key="estimate_median_band_pct",
        label="Estimado: banda alrededor de la mediana (%)",
        description=(
            "El rango sale de la mediana de los precios de las ofertas buenas ± este %, "
            "más el margen. La mediana cambia poco entre búsquedas. 0 = de la oferta más "
            "barata a la más cara (varía más)."
        ),
        type="float", parser=float,
        default_attr="estimate_median_band_pct",
        min=0.0, max=50.0, step=1.0, group="app",
    ),
    SettingMeta(
        key="estimate_deadline_s",
        label="Estimado: segundos máximos por foto",
        description=(
            "Tiempo total que Hugo se toma para buscar y cotizar una foto. Más tiempo = más "
            "fotos con precio. El storefront espera hasta 170 s."
        ),
        type="float", parser=float,
        default_attr="estimate_deadline_s",
        min=30.0, max=160.0, step=5.0, group="app",
    ),
    SettingMeta(
        key="estimate_apify_deadline_s",
        label="Estimado: segundos máximos de la búsqueda en 1688",
        description="Tope de la búsqueda por foto en 1688 dentro del tiempo total.",
        type="float", parser=float,
        default_attr="estimate_apify_deadline_s",
        min=15.0, max=130.0, step=5.0, group="app",
    ),
    SettingMeta(
        key="estimate_visitor_daily_limit",
        label="Estimado: consultas por día por visitante",
        description="Estimados por día por visitante (IP real, con hash). 0 = ninguno.",
        type="int", parser=int,
        default_attr="estimate_visitor_daily_limit",
        min=0, max=1000, step=1, group="app",
    ),
    SettingMeta(
        key="apify_1688_max_concurrent",
        label="Apify: búsquedas por foto en paralelo",
        description=(
            "Cuántas fotos se buscan en 1688 a la vez. Cada una usa hasta 2 corridas y el plan "
            "de Apify corre 32 a la vez (deja lugar al job de ML). Con todo ocupado, la foto "
            "espera turno."
        ),
        type="int", parser=int,
        default_attr="apify_1688_max_concurrent",
        min=1, max=16, step=1, group="app",
    ),
    SettingMeta(
        key="apify_meli_search_enabled",
        label="Apify: búsqueda web de ML para el semáforo (1 / 0)",
        description=(
            "1 = cada madrugada Hugo busca en Mercado Libre con Apify los productos de la cola de la "
            "oficina (los que el semáforo no pudo medir) y el semáforo usa esos resultados igual que los "
            "de la Mac. ~USD 0,02 por búsqueda. 0 = apagado. Sin APIFY_TOKEN no corre."
        ),
        type="int", parser=int,
        default_attr="apify_meli_search_enabled",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="apify_meli_search_daily_max",
        label="Apify: búsquedas de ML por día",
        description=(
            "Tope de búsquedas por día (UTC) de la búsqueda web de ML con Apify. Cada búsqueda es un "
            "producto y cuesta ~USD 0,02 (el actor cobra 20 publicaciones como mínimo; se guardan 8). "
            "El cupo se reserva antes de cada lote: dos corridas a la vez no se pasan del tope."
        ),
        type="int", parser=int,
        default_attr="apify_meli_search_daily_max",
        min=0, max=500, step=10, group="monitor",
    ),
    SettingMeta(
        key="pm_reverify_daily_max",
        label="Semáforo: «Reverificar» por día",
        description=(
            "Tope de búsquedas por día (UTC) del botón «Reverificar» del semáforo (una búsqueda de ML con Apify, "
            "~USD 0,02). Es un cupo propio y ADEMÁS cada una descuenta del cupo de la noche, así los clics no se "
            "comen la búsqueda nocturna. 0 = botón apagado."
        ),
        type="int", parser=int,
        default_attr="pm_reverify_daily_max",
        min=0, max=200, step=10, group="monitor",
    ),
    SettingMeta(
        key="luis_lens_enabled",
        label="Luis: Google Lens al recibir un producto (1 / 0)",
        description=(
            "1 = cada producto nuevo que manda Luis pasa por Google Lens (~USD 0,005 la foto) y se guardan sus "
            "publicaciones de Mercado Libre con precio; cuando Paco lo sube a Vendure se compara contra nuestro "
            "precio en la pestaña «Subidos a Vendure». 0 = apagado."
        ),
        type="int", parser=int,
        default_attr="luis_lens_enabled",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="luis_lens_daily_max",
        label="Luis: fotos por día en Google Lens",
        description="Tope de fotos por día (UTC) que pasan por Google Lens al recibirlas de Luis. Lo que no entra queda pendiente.",
        type="int", parser=int,
        default_attr="luis_lens_daily_max",
        min=0, max=500, step=10, group="monitor",
    ),
    SettingMeta(
        key="apify_meli_search_min_days",
        label="Apify: días entre búsquedas del mismo producto",
        description=(
            "Apify no vuelve a buscar en ML un producto que ya buscó (con cualquier resultado) hace menos "
            "de estos días: ni rojos, ni variantes, ni Lens. 15 = cada producto a lo sumo dos veces por mes "
            "(~USD 0,02 cada vez). 0 = sin tope: los rojos se re-buscan cada 2 noches y las variantes cada noche."
        ),
        type="int", parser=int,
        default_attr="apify_meli_search_min_days",
        min=0, max=60, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_lens_enabled",
        label="Google Lens en el semáforo (1 / 0)",
        description=(
            "1 = cada madrugada, antes de buscar en ML con Apify, pasa por Google Lens la foto de hasta "
            "pm_lens_daily_max productos sin idéntico, saca de los links de ML el título que usa el vendedor y lo "
            "busca como una consulta más, dentro del tope de búsquedas de ML. Unos USD 0,005 por foto. "
            "0 = apagado; lo ya ganado se conserva."
        ),
        type="int", parser=int,
        default_attr="pm_lens_enabled",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_lens_daily_max",
        label="Google Lens: fotos por día",
        description="Tope de fotos por día (UTC) que pasan por Google Lens. Cupo atómico: dos corridas no se pasan.",
        type="int", parser=int,
        default_attr="pm_lens_daily_max",
        min=0, max=100, step=10, group="monitor",
    ),
    SettingMeta(
        key="oficina_ml_enabled",
        label="Mac de la oficina: buscar en ML (1 / 0)",
        description=(
            "1 = la Mac de la oficina recibe la cola de búsquedas de ML cada noche. 0 = Hugo le da la cola "
            "vacía y la Mac no busca nada (ML la bloquea desde el 20-oct; lo busca Apify)."
        ),
        type="int", parser=int,
        default_attr="oficina_ml_enabled",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="oficina_result_ttl_days",
        label="Apify y oficina: días que vale un resultado de ML",
        description=(
            "Lo que trajeron Apify o la Mac de la oficina cuenta para el semáforo durante estos días; un día "
            "antes de vencer se vuelve a buscar. Más días = menos búsquedas por noche (más barato), pero se "
            "compara contra precios de ML más viejos. Con N productos hacen falta ~N / (días - 1) búsquedas "
            "por noche para que no se venza ninguno."
        ),
        type="int", parser=int,
        default_attr="oficina_result_ttl_days",
        min=1, max=90, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_keep_greens",
        label="Semáforo: los verdes no vencen (acumular verdes)",
        description=(
            "1 = un producto que dio verde con el precio de ML que trajeron Apify o la oficina se queda con ese "
            "precio aunque pasen los días del resultado, y no se vuelve a buscar: las búsquedas de la noche van a "
            "los que no tienen dato. El color se recalcula igual cada noche con nuestro precio; si deja de ser "
            "verde, vuelve a las reglas de siempre. El portón no activa con un dato viejo. 0 = los verdes vencen "
            "y se re-buscan como antes."
        ),
        type="int", parser=int,
        default_attr="pm_keep_greens",
        min=0, max=1, step=1, group="monitor",
    ),
    # Semáforo de precios contra Mercado Libre (app/pricing/price_monitor.py)
    SettingMeta(
        key="pm_mode",
        label="Modo de la bandeja (0 sombra / 1 propuesta / 2 automático)",
        description=(
            "0 = sombra: mide y guarda, no llena la bandeja y frena las decisiones (Deshacer sigue). 1 = propuesta: "
            "los rojos firmes entran a la bandeja de Pao y se manda el resumen diario; Hugo inactiva o reactiva en "
            "Vendure SOLO lo que decide una persona de PRICE_REVIEW_DECIDERS, salvo una cosa: reactiva solo lo que "
            "apagó él cuando se corrige en Vendure y deja de ser rojo firme (con tope diario). 2 = automático: lo de 1 "
            "más lo automático cuando la comparación con Mercado Libre es firme: los rojos firmes publicados se apagan "
            "solos y lo que sube Paco con verde firme se activa (rojo firme queda inactivo; amarillo o sin dato → "
            "bandeja de Pao), con topes diarios y Deshacer. Si una persona prende un rojo o apaga un verde, Hugo no lo "
            "revierte: lo anota como corrección y no lo toca solo por un tiempo."
        ),
        type="int", parser=int,
        default_attr="pm_mode",
        min=0, max=2, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_gate_activations_daily_max",
        label="Portón: activaciones automáticas por día",
        description=(
            "Con modo 2, cuántos productos subidos por Paco puede activar Hugo por día (hora de Argentina) por dar verde "
            "firme. Pasado el tope quedan «por activar» en la bandeja hasta el día siguiente. 0 = nunca activa solo."
        ),
        type="int", parser=int,
        default_attr="pm_gate_activations_daily_max",
        min=0, max=2000, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_gate_inactivations_daily_max",
        label="Portón: inactivaciones automáticas por día",
        description=(
            "Con modo 2, cuántos rojos firmes publicados puede apagar Hugo por día (hora de Argentina), del peor margen "
            "al mejor; el resto queda en la bandeja. 0 = nunca apaga solo."
        ),
        type="int", parser=int,
        default_attr="pm_gate_inactivations_daily_max",
        min=0, max=200, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_gate_reads_daily_max",
        label="Portón: lecturas a Vendure por día",
        description=(
            "Con modo 2, cuántas veces por día Hugo lee el estado de un producto al recibir un aviso de Vendure (para "
            "ver si una persona prendió un rojo o apagó un verde)."
        ),
        type="int", parser=int,
        default_attr="pm_gate_reads_daily_max",
        min=0, max=2000, step=10, group="monitor",
    ),
    SettingMeta(
        key="pm_gate_max_age_days",
        label="Portón: días desde que lo subió Paco",
        description="El portón solo decide sobre lo que Paco subió hace estos días o menos; lo más viejo lo decide una persona.",
        type="int", parser=int,
        default_attr="pm_gate_max_age_days",
        min=1, max=365, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_gate_catalog_greens",
        label="Portón: activar los verdes firmes de todo el catálogo apagado",
        description=(
            "Con modo 2: 1 = además de lo que subió Paco, cualquier producto DESHABILITADO que dé verde firme contra ML se "
            "activa solo (mismo tope de activaciones por día, del mejor margen al peor). No prende lo apagado por "
            "duplicado o BX sin foto, ni lo que una persona despublicó o apagó viéndolo verde. 0 = solo lo de Paco."
        ),
        type="int", parser=int,
        default_attr="pm_gate_catalog_greens",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_gate_catalog_activations_daily_max",
        label="Portón: activaciones por día del catálogo apagado",
        description=(
            "Con modo 2, cuántos productos DESHABILITADOS del catálogo (no subidos por Paco) puede activar Hugo por día "
            "(hora de Argentina) por dar verde firme con medidas bien, del mejor margen al peor. Aparte del tope de lo "
            "que sube Paco. 0 = no activa el catálogo apagado."
        ),
        type="int", parser=int,
        default_attr="pm_gate_catalog_activations_daily_max",
        min=0, max=2000, step=10, group="monitor",
    ),
    SettingMeta(
        key="pm_gate_sin_dato",
        label="Portón: si no está en ML, cuenta como verde",
        description=(
            "Con modo 2: 1 = un producto apagado que Mercado Libre BUSCÓ y no tiene con precio (no un error ni una "
            "búsqueda que no se hizo) se activa solo, como un verde, si sus medidas están bien. Si sus similares en ML "
            "dan rojo, no. Exige «chequear las medidas con IA» en 1. Mismos topes por día. 0 = va a la bandeja de Pao."
        ),
        type="int", parser=int,
        default_attr="pm_gate_sin_dato",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_gate_sin_dato_daily_max",
        label="Portón: activaciones por día de lo que no está en ML",
        description=(
            "Cuántos productos puede activar Hugo por día (hora de Argentina) porque ML no los tiene, aparte y además "
            "de los topes de los verdes. 0 = ninguno."
        ),
        type="int", parser=int,
        default_attr="pm_gate_sin_dato_daily_max",
        min=0, max=600, step=5, group="monitor",
    ),
    SettingMeta(
        key="pm_autopilot",
        label="Piloto automático al arrancar",
        description=(
            "1 = la primera vez que arranca con esto, Hugo pasa solo a modo 2 (automático) y, a los 12 minutos de cada "
            "arranque, corre el portón con la última corrida si tiene menos de 40 h: activa los verdes firmes con medidas "
            "bien y apaga los rojos firmes publicados, con los topes del día. Una vez por corrida. 0 = no hace nada al "
            "arrancar (la noche sigue igual)."
        ),
        type="int", parser=int,
        default_attr="pm_autopilot",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="fast_ready_enabled",
        label="Vía rápida: «listo para publicar» en minutos",
        description=(
            "1 = cuando Vendure avisa de un producto recién subido (apagado), Hugo lo mide contra Mercado Libre en el "
            "momento y, si da verde firme con medidas revisadas, sin duplicado y fuera de la lista de lo que no vendemos, "
            "lo deja en la bandeja como «listo para publicar». NO lo activa: lo publica una persona con un click. "
            "0 = apagada (se mide en la corrida de la noche). Necesita la bandeja prendida (modo 1 o 2)."
        ),
        type="int", parser=int,
        default_attr="fast_ready_enabled",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="fast_ready_daily_max",
        label="Vía rápida: productos por día",
        description="Tope de productos que la vía rápida mide por día (hora de Argentina). Pasado el tope, los mide la noche.",
        type="int", parser=int,
        default_attr="fast_ready_daily_max",
        min=0, max=500, step=5, group="monitor",
    ),
    SettingMeta(
        key="fast_ready_apify_daily_max",
        label="Vía rápida: búsquedas pagas por día",
        description=(
            "Búsquedas web de Mercado Libre con Apify (una por producto, cuando la API de ML no alcanza) que la vía "
            "rápida puede pagar por día. Cupo propio, aparte del de la noche. 0 = solo la API de ML."
        ),
        type="int", parser=int,
        default_attr="fast_ready_apify_daily_max",
        min=0, max=500, step=5, group="monitor",
    ),
    SettingMeta(
        key="prohibidos_gate",
        label="Lo que no vendemos: frenar antes de activar",
        description=(
            "1 = ningún producto cuyo nombre cae en la lista de lo que no vendemos (químicos, suplementos, medicamentos, "
            "vapeo, armas, inflamables, comida, cosmética) se activa desde Hugo: ni solo (portón, recálculo) ni con el "
            "botón de la bandeja. Queda en la bandeja con el motivo. Si la lista completa no se pudo cargar, Hugo no "
            "activa nada solo. 0 = no se mira la lista."
        ),
        type="int", parser=int,
        default_attr="prohibidos_gate",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="prohibidos_verify",
        label="Lo que no vendemos: no mandarlo a buscar proveedor",
        description=(
            "1 = /verify no reenvía a buscar proveedor un producto de la lista de lo que no vendemos: responde "
            "paco_status = «prohibido» con el motivo y no gasta la búsqueda. 0 = solo informa el motivo y reenvía como "
            "siempre."
        ),
        type="int", parser=int,
        default_attr="prohibidos_verify",
        min=0, max=1, step=1, group="dedup",
    ),
    SettingMeta(
        key="pm_gate_measures_check",
        label="Portón: chequear las medidas con IA antes de activar",
        description=(
            "1 = antes de activar solo un verde, una IA barata (el modelo del juez, MiMo) mira si las medidas del producto, "
            "de la caja individual y de la caja master tienen sentido con el producto. Si no cierran, faltan o no se "
            "pudieron chequear, va a la bandeja de Pao en vez de activarse. 0 = se activa sin mirar las medidas."
        ),
        type="int", parser=int,
        default_attr="pm_gate_measures_check",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_measures_check_daily_max",
        label="Chequeo de medidas: llamadas a la IA por día",
        description=(
            "Tope diario (UTC) de productos que la IA revisa (portón y tanda de deshabilitados). Con MiMo cada uno cuesta "
            "~USD 0,0002. Lo que no se pudo chequear por el tope no se activa solo ese día. 0 = no se llama a la IA."
        ),
        type="int", parser=int,
        default_attr="pm_measures_check_daily_max",
        min=0, max=5000, step=50, group="monitor",
    ),
    SettingMeta(
        key="pm_correction_hold_days",
        label="La persona manda: días sin acciones automáticas",
        description=(
            "Si alguien prende a mano un producto que Hugo ve rojo (o apaga uno verde), Hugo no lo revierte: lo anota como "
            "corrección y no lo vuelve a tocar solo durante estos días, salvo que cambie su precio."
        ),
        type="int", parser=int,
        default_attr="pm_correction_hold_days",
        min=1, max=365, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_learn_mode",
        label="Aprendizaje del semáforo (0 apagado / 1 propone / 2 aplica solo)",
        description=(
            "Una vez por semana Hugo mira las correcciones de las personas y busca si se concentran en un tipo de caso "
            "(pocos idénticos, margen apenas debajo del corte, un rango de precio, una categoría, matches dudosos). 1 = "
            "propone un corte por segmento y lo muestra en la bandeja para que alguien lo apruebe. 2 = lo aplica solo. "
            "Los ajustes solo cambian lo que Hugo hace SOLO (modo 2): lo que no pasa el corte ajustado va a la bandeja."
        ),
        type="int", parser=int,
        default_attr="pm_learn_mode",
        min=0, max=2, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_learn_min_corrections",
        label="Aprendizaje: correcciones mínimas por segmento",
        description="Cuántas correcciones en un mismo sentido y segmento hacen falta para proponer un ajuste.",
        type="int", parser=int,
        default_attr="pm_learn_min_corrections",
        min=2, max=100, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_learn_max_shift_pts",
        label="Aprendizaje: cuánto puede mover un corte (puntos)",
        description=(
            "Tope del ajuste de un corte de ganancia por segmento, en puntos porcentuales respecto del corte general "
            "(por ejemplo 5: el amarillo de 10 % puede bajar hasta 5 % y el verde de 30 % subir hasta 35 % para ese "
            "segmento). Si las correcciones piden más que eso, no se propone: el motivo es otro."
        ),
        type="float", parser=float,
        default_attr="pm_learn_max_shift_pts",
        min=0.5, max=20.0, step=0.5, group="monitor",
    ),
    SettingMeta(
        key="pm_learn_window_days",
        label="Aprendizaje: días de correcciones que mira",
        description="Solo cuentan las correcciones de estos últimos días.",
        type="int", parser=int,
        default_attr="pm_learn_window_days",
        min=7, max=365, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_order_reds_first",
        label="Semáforo: rojos primero",
        description=(
            "1 = la corrida de la noche mide primero los activos que dieron rojo, después los demás activos y al final los "
            "apagados (si se acaba el cupo de ML, lo que queda afuera es lo menos urgente). 0 = el que se midió hace más "
            "tiempo primero."
        ),
        type="int", parser=int,
        default_attr="pm_order_reds_first",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="radar_precheck_enabled",
        label="Prechequeo de Luis (antes de Paco)",
        description=(
            "1 = POST /radar/precheck encola la búsqueda en ML (cola de la oficina / Apify) y estima el semáforo antes de "
            "pagar la búsqueda de Paco. 0 = apagado: responde «error» con motivo «apagado»."
        ),
        type="int", parser=int,
        default_attr="radar_precheck_enabled",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="radar_precheck_daily_max",
        label="Prechequeo: candidatos nuevos por día",
        description="Tope de candidatos nuevos por día (hora de Argentina) que entran a la cola de búsqueda en ML.",
        type="int", parser=int,
        default_attr="radar_precheck_daily_max",
        min=0, max=2000, step=10, group="monitor",
    ),
    SettingMeta(
        key="radar_precheck_apify_daily_max",
        label="Prechequeo: búsquedas de Apify por día",
        description=(
            "Búsquedas en Mercado Libre con Apify por día (UTC) para los prechequeos de Luis (~USD 0,02 cada una). Cupo "
            "propio, aparte del de la búsqueda de la noche. Lo que no entra queda pendiente para mañana. 0 = no busca."
        ),
        type="int", parser=int,
        default_attr="radar_precheck_apify_daily_max",
        min=0, max=1000, step=10, group="monitor",
    ),
    SettingMeta(
        key="radar_precheck_queue_share_pct",
        label="Prechequeo: % de la cola de la oficina (respaldo)",
        description="Parte de cada tanda de la cola de la Mac de la oficina que pueden ocupar los prechequeos (respaldo de Apify).",
        type="int", parser=int,
        default_attr="radar_precheck_queue_share_pct",
        min=0, max=100, step=5, group="monitor",
    ),
    SettingMeta(
        key="radar_precheck_ttl_days",
        label="Prechequeo: días que vale una medición",
        description="Un prechequeo medido hace menos de estos días se devuelve tal cual; más viejo se vuelve a buscar.",
        type="int", parser=int,
        default_attr="radar_precheck_ttl_days",
        min=1, max=90, step=1, group="monitor",
    ),
    SettingMeta(
        key="radar_precheck_vendure_daily_max",
        label="Prechequeo: consultas a estimateImportPrice por día",
        description=(
            "El precio de la app estimado sale de Vendure (estimateImportPrice, la fórmula de la tienda; solo lectura). "
            "Tope por día (hora de Argentina); pasado el tope, o si Vendure falla, se usa el factor de respaldo. "
            "0 = siempre el factor."
        ),
        type="int", parser=int,
        default_attr="radar_precheck_vendure_daily_max",
        min=0, max=5000, step=50, group="monitor",
    ),
    SettingMeta(
        key="pm_factor_sample_daily_max",
        label="Prechequeo: desgloses de Vendure por día para el factor",
        description=(
            "Cuántos productos ACTIVOS por día lee Hugo (solo lectura, bulkPriceTierBreakdowns) para estimar el precio de "
            "la app de un candidato de Luis. 0 = apagado: el factor sale solo de los desgloses de la bandeja (rojos)."
        ),
        type="int", parser=int,
        default_attr="pm_factor_sample_daily_max",
        min=0, max=150, step=5, group="monitor",
    ),
    SettingMeta(
        key="pm_green_min_pct",
        label="Verde desde (% de ganancia)",
        description="Ganancia estimada mínima del revendedor para que el producto quede VERDE.",
        type="float", parser=float,
        default_attr="pm_green_min_pct",
        min=0.0, max=200.0, step=1.0, group="monitor",
    ),
    SettingMeta(
        key="pm_yellow_min_pct",
        label="Amarillo desde (% de ganancia)",
        description="Entre este valor y el verde el producto queda AMARILLO; por debajo, ROJO.",
        type="float", parser=float,
        default_attr="pm_yellow_min_pct",
        min=0.0, max=200.0, step=1.0, group="monitor",
    ),
    SettingMeta(
        key="pm_ml_commission_pct",
        label="Comisión de ML (%)",
        description=(
            "Porcentaje de la mediana de ML que se le resta como comisión de venta. "
            "Lo fija Gabriel; 13 % es la Clásica típica de MLA."
        ),
        type="float", parser=float,
        default_attr="pm_ml_commission_pct",
        min=0.0, max=40.0, step=0.5, group="monitor",
    ),
    SettingMeta(
        key="pm_ml_shipping_cents",
        label="Envío de ML (centavos ARS)",
        description=(
            "Monto fijo que se le resta a la mediana como costo de envío. 0 hasta que se "
            "mida con la sonda de /sites/MLA/listing_prices. 100000 = ARS 1.000."
        ),
        type="int", parser=int,
        default_attr="pm_ml_shipping_cents",
        min=0, max=5000000, step=10000, group="monitor",
    ),
    SettingMeta(
        key="pm_min_seller_sales",
        label="Ventas mínimas del vendedor",
        description=(
            "Publicaciones de vendedores con menos ventas concretadas que esto no cuentan "
            "para la mediana ni el mínimo. Vendedores sin dato en ML sí cuentan."
        ),
        type="int", parser=int,
        default_attr="pm_min_seller_sales",
        min=0, max=5000, step=10, group="monitor",
    ),
    SettingMeta(
        key="pm_image_threshold",
        label="Umbral de imagen (mismo producto)",
        description=(
            "Coseno CLIP mínimo (escala CENTRADA del índice, igual que el match del app) "
            "para que una ficha de ML sea el mismo producto JUNTO con el nombre. "
            "Recalibrar con app.pricing.calibrate_market_match."
        ),
        type="float", parser=float,
        default_attr="pm_image_threshold",
        min=0.2, max=1.0, step=0.01, group="monitor",
    ),
    SettingMeta(
        key="pm_name_threshold",
        label="Umbral de nombre (mismo producto)",
        description="Similitud mínima entre nuestro nombre y el título de la ficha, junto con la imagen.",
        type="float", parser=float,
        default_attr="pm_name_threshold",
        min=0.2, max=1.0, step=0.01, group="monitor",
    ),
    SettingMeta(
        key="pm_image_strong",
        label="Imagen que alcanza sola",
        description="Por encima de esto la foto decide sola (match 'clip') si el nombre no está vetado.",
        type="float", parser=float,
        default_attr="pm_image_strong",
        min=0.3, max=1.0, step=0.01, group="monitor",
    ),
    SettingMeta(
        key="pm_image_veto",
        label="Veto por imagen",
        description="Por debajo de esto la ficha se descarta sin más (ni el juez la mira).",
        type="float", parser=float,
        default_attr="pm_image_veto",
        min=0.0, max=1.0, step=0.01, group="monitor",
    ),
    SettingMeta(
        key="pm_name_veto",
        label="Veto por nombre",
        description="Por debajo de esto el título no tiene nada que ver y la ficha se descarta.",
        type="float", parser=float,
        default_attr="pm_name_veto",
        min=0.0, max=1.0, step=0.01, group="monitor",
    ),
    SettingMeta(
        key="pm_ml_daily_budget",
        label="Budget diario ML (requests)",
        description=(
            "Requests a la API de Mercado Libre por día (UTC). Si se acaba a mitad de corrida, "
            "lo que falta queda `skipped` (sin dato nuevo) y la corrida termina; la próxima "
            "empieza por los productos que hace más que no se miden, así todo rota. "
            "1.500 productos ≈ 13.500 por noche."
        ),
        type="int", parser=int,
        default_attr="pm_ml_daily_budget",
        min=0, max=60000, step=500, group="monitor",
    ),
    SettingMeta(
        key="pm_ml_concurrency",
        label="Productos en paralelo contra ML",
        description="Cuántos productos se consultan a la vez. Más = más rápido y más riesgo de 429.",
        type="int", parser=int,
        default_attr="pm_ml_concurrency",
        min=1, max=8, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_ml_api_enabled",
        label="Usar la API de Mercado Libre (1 / 0)",
        description=(
            "1 = cada producto se busca primero en la API de ML, como siempre. 0 = no se le pregunta nada a la "
            "API: el semáforo usa solo lo que trajeron Apify y la oficina, y corre aunque el budget de ML esté "
            "en 0. Para cuando ML bloquea la API."
        ),
        type="int", parser=int,
        default_attr="pm_ml_api_enabled",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_ml_query_variants",
        label="Búsquedas por producto en la API de ML",
        description=(
            "1 = como siempre: el título y, si no trajo nada, sus 4 primeras palabras. 2 = suma el título "
            "corto (sin medidas, cantidades, colores ni relleno). 3 = suma además las palabras clave "
            "(sustantivo + atributos). Se prueban en orden y se corta en la primera que da un IGUAL con "
            "precio; cada búsqueda cuenta contra el budget diario de ML."
        ),
        type="int", parser=int,
        default_attr="pm_ml_query_variants",
        min=1, max=3, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_tier_policy",
        label="Tramo propio a comparar (0 mínimo / 1 más barato)",
        description=(
            "0 = tramo mínimo (el más caro por unidad, lo que paga quien compra lo justo). "
            "1 = tramo más barato (= priceWithTax, lo que Hugo leía hasta ahora)."
        ),
        type="int", parser=int,
        default_attr="pm_tier_policy",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_vision_max_calls",
        label="Juez LLM: llamadas por día",
        description=(
            "Tope diario de consultas al juez multimodal para la banda ambigua de "
            "'¿es el mismo producto?'. 0 = apagado (sombra sin IA). Necesita "
            "PM_LLM_BASE_URL y PM_LLM_API_KEY."
        ),
        type="int", parser=int,
        default_attr="pm_vision_max_calls",
        min=0, max=3000, step=10, group="monitor",
    ),
    SettingMeta(
        key="pm_vision_web_reserve_pct",
        label="Juez LLM: % del tope reservado para web y oficina",
        description=(
            "Parte del tope diario del juez que las fichas de la API de ML no pueden usar: queda "
            "para los candidatos de la web de ML y de la oficina, que son los que traen precio. "
            "0 = sin reserva (la API se lo puede comer todo); 100 = la API nunca usa el juez."
        ),
        type="int", parser=int,
        default_attr="pm_vision_web_reserve_pct",
        min=0, max=100, step=5, group="monitor",
    ),
    SettingMeta(
        key="pm_vision_api_variants",
        label="Juez LLM: búsquedas de la API que se juzgan por producto",
        description=(
            "De las búsquedas de la API de ML de cada producto (pm_ml_query_variants), solo las "
            "primeras N que traen fichas dudosas van al juez; las demás quedan «sin confirmar». "
            "0 = las fichas de la API nunca van al juez; 3 = todas."
        ),
        type="int", parser=int,
        default_attr="pm_vision_api_variants",
        min=0, max=3, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_vision_fail_streak",
        label="Juez LLM: fallas seguidas que lo cortan",
        description=(
            "Fallas seguidas del juez (error HTTP, timeout, respuesta vacía o ilegible) que lo "
            "apagan por el resto de la corrida, sin gastar más cupo. El motivo se ve en Salud. "
            "Una respuesta buena vuelve la cuenta a cero. 0 = nunca se corta."
        ),
        type="int", parser=int,
        default_attr="pm_vision_fail_streak",
        min=0, max=100, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_manual_cooldown_min",
        label="Espera entre corridas manuales (min)",
        description=(
            "\"Correr ahora\" se rechaza si la última corrida arrancó hace menos que esto. "
            "Evita gastar el budget de ML apretando el botón varias veces."
        ),
        type="int", parser=int,
        default_attr="pm_manual_cooldown_min",
        min=0, max=1440, step=5, group="monitor",
    ),
    SettingMeta(
        key="pm_include_disabled",
        label="Medir también los productos deshabilitados (1 / 0)",
        description=(
            "1 = el semáforo también mide los productos deshabilitados en Vendure (se marcan "
            "como tales y se pueden filtrar). 0 = solo los habilitados. Nunca escribe en Vendure."
        ),
        type="int", parser=int,
        default_attr="pm_include_disabled",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_only_sections",
        label="Medir solo Mascotas y Hogar (1 / 0)",
        description=(
            "1 = el semáforo y las búsquedas de ML (Apify, Google Lens, la Mac) solo toman los productos de las "
            "colecciones de Vendure de PM_ONLY_COLLECTIONS (con sus hijas). 0 = todo el catálogo (gasta más)."
        ),
        type="int", parser=int,
        default_attr="pm_only_sections",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_spec_check",
        label="Chequeo de medidas, cantidad y capacidad (1 / 0)",
        description=(
            "1 = una publicación igual en foto y nombre pero con otra cantidad (pack), "
            "capacidad o medidas pasa de IGUAL a SIMILAR y no cuenta para el precio."
        ),
        type="int", parser=int,
        default_attr="pm_spec_check",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_dim_tol_pct",
        label="Tolerancia de medidas (± % por lado)",
        description="Si las medidas de la publicación difieren de las nuestras más que esto, es SIMILAR.",
        type="float", parser=float,
        default_attr="pm_dim_tol_pct",
        min=0.0, max=100.0, step=1.0, group="monitor",
    ),
    SettingMeta(
        key="pm_weight_tol_pct",
        label="Tolerancia de peso (± %)",
        description="Si el peso de la publicación difiere del nuestro más que esto, es SIMILAR.",
        type="float", parser=float,
        default_attr="pm_weight_tol_pct",
        min=0.0, max=100.0, step=1.0, group="monitor",
    ),
    SettingMeta(
        key="pm_ml_web_daily_budget",
        label="ML web: búsquedas por día",
        description=(
            "Búsquedas en la web de Mercado Libre por día (UTC), para los productos sin ficha "
            "IGUAL en la API. 0 = fuente apagada. Necesita BROWSER_PROXY (sin proxy no se intenta). "
            "Cada búsqueda baja cientos de KB por el proxy."
        ),
        type="int", parser=int,
        default_attr="pm_ml_web_daily_budget",
        min=0, max=20000, step=100, group="monitor",
    ),
    SettingMeta(
        key="pm_ml_web_max_results",
        label="ML web: resultados por búsqueda",
        description="Cuántas publicaciones de cada búsqueda se comparan con el producto (las primeras de ML).",
        type="int", parser=int,
        default_attr="pm_ml_web_max_results",
        min=1, max=24, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_ml_web_concurrency",
        label="ML web: búsquedas en paralelo",
        description="1-2. Más paralelismo gasta el proxy más rápido y llama la atención del anti-bot.",
        type="int", parser=int,
        default_attr="pm_ml_web_concurrency",
        min=1, max=2, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_ml_web_pause_s",
        label="ML web: pausa entre búsquedas (s)",
        description="Espera (con variación al azar) después de cada búsqueda.",
        type="float", parser=float,
        default_attr="pm_ml_web_pause_s",
        min=0.0, max=120.0, step=1.0, group="monitor",
    ),
    SettingMeta(
        key="pm_ml_web_block_streak",
        label="ML web: fallos seguidos que la cortan",
        description=(
            "Bloqueos, captchas o fallos del proxy seguidos que apagan la fuente web por esa "
            "noche. Los productos sin dato por esto muestran el motivo."
        ),
        type="int", parser=int,
        default_attr="pm_ml_web_block_streak",
        min=1, max=50, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_ml_keep_listings",
        label="Publicaciones de ML que se guardan por producto",
        description=(
            "Hasta cuántas publicaciones (idénticas, similares y diferentes, las más parecidas "
            "primero) se guardan y se muestran por producto. Solo las idénticas entran al color real."
        ),
        type="int", parser=int,
        default_attr="pm_ml_keep_listings",
        min=1, max=24, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_ml_web_block_scripts",
        label="ML web: no bajar scripts ni estilos (1 / 0)",
        description=(
            "1 = el navegador baja solo el HTML de la búsqueda (~0,2 MB por el proxy en vez de "
            "~1,7 MB): el estado con los resultados viene en el HTML. Si ML empezara a bloquear "
            "por no ver los scripts, ponerlo en 0."
        ),
        type="int", parser=int,
        default_attr="pm_ml_web_block_scripts",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_stores_affect_color",
        label="Tiendas cuentan para el color (1 / 0)",
        description=(
            "1 = el color y la ganancia usan la mediana de los idénticos de Mercado Libre Y de las "
            "tiendas, como si fueran una publicación más. Un idéntico de tienda solo cuenta si lo "
            "confirman la foto + el nombre, las medidas o una persona (no el juez IA solo), con precio "
            "creíble y con stock. 0 = Casa Perfecta, Gadnic y las demás se muestran como referencia y "
            "el color sale solo de Mercado Libre."
        ),
        type="int", parser=int,
        default_attr="pm_stores_affect_color",
        min=0, max=1, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_stores_topup_minutes",
        label="Tiendas: minutos para refrescar el índice al empezar",
        description=(
            "Si al arrancar una corrida el índice de una tienda está viejo, Hugo lo refresca hasta "
            "este tiempo (dentro del tope diario de páginas de la tienda) antes de comparar. "
            "0 = no se refresca ahí: solo lo hace el job de la madrugada."
        ),
        type="int", parser=int,
        default_attr="pm_stores_topup_minutes",
        min=0, max=180, step=5, group="monitor",
    ),
    SettingMeta(
        key="pm_stores_vision_max_calls",
        label="Tiendas: tope diario del juez IA",
        description=(
            "Llamadas por día (UTC) al juez IA para comparar con las tiendas. Es un tope PROPIO, separado "
            "del de Mercado Libre (así comparar tiendas no le saca llamadas al juez de ML). Solo corre "
            "si el juez de ML está prendido. 0 = las tiendas se comparan sin juez (lo dudoso queda "
            "«similar sin confirmar»)."
        ),
        type="int", parser=int,
        default_attr="pm_stores_vision_max_calls",
        min=0, max=20000, step=50, group="monitor",
    ),
    SettingMeta(
        key="pm_review_confirm_nights",
        label="Bandeja: noches seguidas en rojo firme",
        description=(
            "Cuántas corridas CON DATO seguidas tiene que salir el producto en rojo firme antes de abrir su ficha. "
            "Una noche en que ML falló o no se pudo evaluar no suma ni resta; una noche que no es rojo firme reinicia la cuenta."
        ),
        type="int", parser=int,
        default_attr="pm_review_confirm_nights",
        min=1, max=7, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_review_min_listings",
        label="Bandeja: publicaciones idénticas mínimas",
        description=(
            "Publicaciones idénticas con precio, confirmadas por foto + nombre o por una persona, que hacen falta "
            "para que un rojo sea firme. Una mediana de una sola publicación la mueve un vendedor."
        ),
        type="int", parser=int,
        default_attr="pm_review_min_listings",
        min=1, max=20, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_review_min_sellers",
        label="Bandeja: vendedores distintos mínimos",
        description="Vendedores distintos entre esas publicaciones idénticas para que un rojo sea firme.",
        type="int", parser=int,
        default_attr="pm_review_min_sellers",
        min=1, max=10, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_review_max_price_ratio",
        label="Bandeja: precio nuestro / precio de ML máximo",
        description=(
            "Si nuestro precio es más de N veces la mediana de ML, casi seguro el match está mal (un drone contra un "
            "avión de juguete): el rojo queda «dudoso: precio extremo» y no entra a la bandeja."
        ),
        type="float", parser=float,
        default_attr="pm_review_max_price_ratio",
        min=1.5, max=10.0, step=0.5, group="monitor",
    ),
    SettingMeta(
        key="pm_review_data_max_age_h",
        label="Bandeja: antigüedad máxima del dato (horas)",
        description=(
            "El dato de los idénticos tiene que ser más nuevo que esto. Las búsquedas de la Mac de la oficina pueden "
            "tener días; la API y la web del servidor son de la hora de la corrida. También decide cada cuánto la cola "
            "re-busca (y paga en Apify) los rojos con precio de la oficina: cuando su dato pasa esto menos 24 h (piso 24 h). "
            "Bajarlo multiplica esas búsquedas."
        ),
        type="int", parser=int,
        default_attr="pm_review_data_max_age_h",
        min=6, max=168, step=6, group="monitor",
    ),
    SettingMeta(
        key="pm_review_sla_days",
        label="Bandeja: días esperando decisión",
        description="Una ficha que lleva más de estos días sin decisión sale una vez en el mail como «esperando».",
        type="int", parser=int,
        default_attr="pm_review_sla_days",
        min=1, max=60, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_review_worse_pct",
        label="Bandeja: empeora para reabrir un «mantenido» (%)",
        description=(
            "Una ficha que se decidió mantener se reabre sola si el producto sigue en rojo firme y el cociente "
            "nuestro precio / lo que le queda neto al revendedor en ML subió este % o más desde la decisión."
        ),
        type="float", parser=float,
        default_attr="pm_review_worse_pct",
        min=1.0, max=100.0, step=1.0, group="monitor",
    ),
    SettingMeta(
        key="pm_recalc_daily_max",
        label="Recálculo al cambiar en Vendure: productos por día",
        description=(
            "Cuando un producto cambia en Vendure, Hugo lee su precio nuevo (una lectura por producto) y recalcula el "
            "semáforo con los precios de ML de la última medición. Tope de productos por día (hora de Argentina): lo que "
            "pase del tope queda para la corrida de la noche. 0 = no se recalcula durante el día."
        ),
        type="int", parser=int,
        default_attr="pm_recalc_daily_max",
        min=0, max=2000, step=50, group="monitor",
    ),
    SettingMeta(
        key="pm_recalc_reactivations_daily_max",
        label="Recálculo: reactivaciones automáticas por día",
        description=(
            "Con la bandeja en modo 1, si un producto que apagó Hugo deja de ser rojo firme después de un cambio en "
            "Vendure, Hugo lo reactiva solo (con las mismas guardas que «Ya lo corregí»). Tope por día (hora de "
            "Argentina): pasado el tope la ficha queda con el aviso para reactivarla a mano. 0 = nunca reactiva solo."
        ),
        type="int", parser=int,
        default_attr="pm_recalc_reactivations_daily_max",
        min=0, max=500, step=5, group="monitor",
    ),
    SettingMeta(
        key="pm_recalc_watch_daily_max",
        label="Recálculo: lecturas por día del vigía de fichas vivas",
        description=(
            "Cada 30 minutos Hugo relee el precio de los productos con ficha viva en la bandeja (hasta 60 por vuelta): "
            "así ve los cambios de tramos, que en Vendure no dejan rastro por fecha, y confirma lo que ya no es rojo antes "
            "de reactivarlo. Tope de esas lecturas por día (hora de Argentina), aparte del de los cambios. 0 = no relee."
        ),
        type="int", parser=int,
        default_attr="pm_recalc_watch_daily_max",
        min=0, max=3000, step=60, group="monitor",
    ),
    SettingMeta(
        key="pm_diag_cert_share_pct",
        label="Diagnóstico (c): peso del certificado (% del neto)",
        description="El recargo de certificado dispara la causa (c) cuando pesa al menos este % del precio neto (el tope del canal es 20 %).",
        type="float", parser=float,
        default_attr="pm_diag_cert_share_pct",
        min=1.0, max=50.0, step=1.0, group="monitor",
    ),
    SettingMeta(
        key="pm_diag_logistics_ratio",
        label="Diagnóstico (d): logística / fábrica",
        description="La causa (d) «valor bajo por m³» se dispara cuando la logística cuesta al menos N veces la fábrica (1 = cuesta más que la fábrica).",
        type="float", parser=float,
        default_attr="pm_diag_logistics_ratio",
        min=0.2, max=10.0, step=0.1, group="monitor",
    ),
    SettingMeta(
        key="pm_diag_box_z",
        label="Diagnóstico (a): desvío de la caja (z robusto)",
        description="La causa (a) «caja fuera de rango» se dispara cuando el volumen, el peso o la densidad de la caja se alejan de los productos parecidos al menos este z (además de 2x / 0,5x).",
        type="float", parser=float,
        default_attr="pm_diag_box_z",
        min=1.0, max=10.0, step=0.5, group="monitor",
    ),
    SettingMeta(
        key="pm_diag_min_neighbors",
        label="Diagnóstico (a): parecidos mínimos con caja",
        description="Productos parecidos por foto con la caja cargada que hacen falta para usar su caja como referencia.",
        type="int", parser=int,
        default_attr="pm_diag_min_neighbors",
        min=2, max=10, step=1, group="monitor",
    ),
    SettingMeta(
        key="pm_embed_cache_days",
        label="Días de cache de fotos de ML",
        description=(
            "Los embeddings de fotos de mlstatic más viejos que esto se podan del cache "
            "(job de las 04:30 UTC). Las fotos del catálogo propio no se tocan."
        ),
        type="int", parser=int,
        default_attr="pm_embed_cache_days",
        min=7, max=365, step=1, group="monitor",
    ),
]

_BY_KEY: dict[str, SettingMeta] = {m.key: m for m in SETTINGS_SCHEMA}

# Pares (bajo, alto) que tienen que quedar ordenados. Un setting cruzado no
# rompe el código (semaforo.color lo tolera) pero deja reglas sin sentido:
# mejor rechazarlo al guardar, con un mensaje que diga qué choca con qué.
_ORDERED_PAIRS: tuple[tuple[str, str], ...] = (
    ("pm_yellow_min_pct", "pm_green_min_pct"),
    ("pm_image_veto", "pm_image_threshold"),
    ("pm_image_threshold", "pm_image_strong"),
    ("pm_name_veto", "pm_name_threshold"),
    ("estimate_tier_qty_1", "estimate_tier_qty_2"),
    ("estimate_tier_qty_2", "estimate_tier_qty_3"),
)


def _check_order(key: str, value: Any) -> None:
    for low, high in _ORDERED_PAIRS:
        if key == low:
            other = get(high)
            if other is not None and value > other:
                raise ValueError(
                    f"«{_BY_KEY[low].label}» ({value}) no puede ser mayor que "
                    f"«{_BY_KEY[high].label}» ({other}). Bajá este o subí aquel primero."
                )
        elif key == high:
            other = get(low)
            if other is not None and value < other:
                raise ValueError(
                    f"«{_BY_KEY[high].label}» ({value}) no puede ser menor que "
                    f"«{_BY_KEY[low].label}» ({other}). Subí este o bajá aquel primero."
                )


def _refresh_cache() -> None:
    global _cache, _cache_loaded_at
    settings = get_settings()
    new: dict[str, Any] = {}
    try:
        with Session(engine) as session:
            db_rows = {r.key: r.value for r in session.exec(select(Setting))}
    except Exception as exc:  # noqa: BLE001
        log.warning("No se pudo leer tabla settings, uso defaults del .env: %s", exc)
        db_rows = {}

    for meta in SETTINGS_SCHEMA:
        if meta.key in db_rows:
            try:
                new[meta.key] = meta.parser(db_rows[meta.key])
                continue
            except (TypeError, ValueError) as exc:
                log.warning("Setting %s en DB inválido (%s), uso default", meta.key, exc)
        new[meta.key] = getattr(settings, meta.default_attr)

    _cache = new
    _cache_loaded_at = time.time()


def _ensure_fresh() -> None:
    if time.time() - _cache_loaded_at > _TTL_SECONDS:
        with _lock:
            if time.time() - _cache_loaded_at > _TTL_SECONDS:
                _refresh_cache()


def get(key: str) -> Any:
    """Devuelve el valor actual del setting (DB o default .env)."""
    _ensure_fresh()
    return _cache.get(key)


def get_all_with_meta() -> list[dict[str, Any]]:
    """Para el endpoint GET /api/settings — devuelve valor + metadata por setting."""
    _ensure_fresh()
    settings = get_settings()
    out = []
    for meta in SETTINGS_SCHEMA:
        out.append({
            "key": meta.key,
            "label": meta.label,
            "description": meta.description,
            "type": meta.type,
            "value": _cache.get(meta.key),
            "default": getattr(settings, meta.default_attr),
            "min": meta.min,
            "max": meta.max,
            "step": meta.step,
            "group": meta.group,
            "modified": _cache.get(meta.key) != getattr(settings, meta.default_attr),
        })
    return out


def set_value(key: str, value: Any) -> Any:
    """Persiste un setting nuevo en la DB. Devuelve el valor parseado.

    Lanza ValueError si la key no es runtime-editable o el valor es inválido.
    """
    meta = _BY_KEY.get(key)
    if meta is None:
        raise ValueError(f"'{key}' no es un setting runtime-editable")
    try:
        parsed = meta.parser(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"Valor inválido para {key}: {exc}") from exc
    # NaN pasa los chequeos de min/max (toda comparación con NaN da False).
    if isinstance(parsed, float) and not math.isfinite(parsed):
        raise ValueError(f"{key} tiene que ser un número finito")
    if meta.min is not None and parsed < meta.min:
        raise ValueError(f"{key} debe ser >= {meta.min}")
    if meta.max is not None and parsed > meta.max:
        raise ValueError(f"{key} debe ser <= {meta.max}")
    _check_order(key, parsed)

    with Session(engine) as session:
        existing = session.get(Setting, key)
        if existing:
            existing.value = str(parsed)
            existing.updated_at = utcnow()
            session.add(existing)
        else:
            session.add(Setting(key=key, value=str(parsed)))
        session.commit()

    invalidate()
    return parsed


def reset_to_default(key: str) -> Any:
    """Borra el override de la DB; el setting vuelve al default del .env."""
    meta = _BY_KEY.get(key)
    if meta is None:
        raise ValueError(f"'{key}' no existe")
    _check_order(key, getattr(get_settings(), meta.default_attr))
    with Session(engine) as session:
        existing = session.get(Setting, key)
        if existing:
            session.delete(existing)
            session.commit()
    invalidate()
    return get(key)


def invalidate() -> None:
    """Fuerza el próximo `get()` a releer de la DB."""
    global _cache_loaded_at
    _cache_loaded_at = 0.0
