"""Configuración global de Hugo. Lee de .env vía pydantic-settings.

Usa los nombres de variables del ecosistema B2Box (compartidas con Paco/Luis).
"""

from functools import lru_cache

from pydantic import EmailStr, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class EnvSettings(BaseSettings):
    """Solo HUGO_ENV, leído exactamente igual que en Settings.

    main.py lo usa al importarse para decidir si publica /docs, antes de que
    Settings pueda construirse (exige VENDURE_API_URL). Al compartir fuentes
    (entorno + .env, sin distinguir mayúsculas) y validador, /docs y los
    chequeos de producción nunca pueden discrepar.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",  # ignora vars de otros agentes (img-paco, R2, supabase, etc.)
    )

    # ── Entorno ────────────────────────────────────────────────
    # "production" hace que el arranque FALLE si faltan credenciales
    # (login del dashboard / API keys). En "development" solo warnea.
    #
    # El default es "production" a propósito: un deploy que se olvide de setear
    # HUGO_ENV tiene que caer, no quedar abierto a internet. Para correr local
    # hay que pedir development explícitamente (está en .env.example).
    hugo_env: str = Field(default="production", description="development | production")

    @field_validator("hugo_env", mode="after")
    @classmethod
    def _normalize_env(cls, v: str) -> str:
        """Todo lo que no sea exactamente "development" es production.

        Fail-closed ante typos: el panel quedó abierto a internet porque el valor
        en el server era "production." (con punto) y el chequeo era
        `!= "production"` → se saltaba el guardarraíl entero sin avisar. Con un
        allowlist en vez de un denylist, un typo endurece la config en vez de
        aflojarla. Un "prod", "Production " o "" ahora caen en production.
        """
        return "development" if v.strip().lower() == "development" else "production"


class Settings(EnvSettings):
    # ── Vendure Admin API ──────────────────────────────────────
    vendure_api_url: str = Field(..., description="https://admin.b2-box.com/admin-api")
    # Bearer opcional: si está vacío, Hugo se loguea con user/pass al primer call.
    # El cliente también renueva automáticamente cuando el bearer expira.
    vendure_bearer: str = Field(default="", description="Bearer (opcional, se obtiene con login)")
    vendure_channel_token: str | None = Field(
        default=None,
        description="Header vendure-token: define el canal (e.g. 'ar')",
    )
    # Necesarios para el auto-login (renovación automática del bearer)
    vendure_user: str | None = None
    vendure_pass: str | None = None
    vendure_source_url_field: str = Field(
        default="supplierLink",
        description="Custom field en Vendure con el link del proveedor (Alibaba/AliExpress)",
    )

    # ── RapidAPI (proxy a 1688/Taobao/AliExpress vía OTAPI) ────
    rapidapi_key: str = Field(default="", description="X-RapidAPI-Key compartida")
    otapi_1688_host: str = Field(default="otapi-1688.p.rapidapi.com")

    # ── Auth: API keys de los clientes de /verify y /app/* ──────
    # Una key POR CLIENTE, formato "nombre:key,nombre:key". El nombre se loguea
    # en cada request autenticado, así se sabe quién pegó qué y se puede rotar
    # la key de uno sin tocar a los demás. Ej: "luis:xxx,cloud:yyy,b2box-app:zzz".
    hugo_api_keys: str = Field(default="", description='Keys por cliente: "luis:xxx,cloud:yyy"')
    # Legacy: una sola key compartida. Sigue valiendo (cliente "legacy") para no
    # romper a quien ya la tenga; conviene migrar a HUGO_API_KEYS.
    hugo_api_key: str = Field(default="", description="Key única compartida (legacy)")
    # Clientes de HUGO_API_KEYS (coma-separados) que pueden entrar a las rutas de
    # diagnóstico (/api/debug-config). La key de Luis o del app sirve para
    # /verify y /app/*, no para leer el mapa de config del servidor. Sin un
    # cliente con este nombre y key válida, la ruta responde 403.
    hugo_admin_clients: str = Field(default="admin", description='Clientes admin, ej. "admin"')

    # ── Proxy de confianza (Traefik de Coolify) ────────────────
    # Cuántos proxies confiables hay delante de Hugo. Con N, la IP real del
    # cliente es la N-ésima desde la DERECHA de X-Forwarded-For: cada proxy
    # agrega la IP de quien le habló, así que las últimas N entradas las
    # escribieron proxies nuestros y el resto lo puede inventar el cliente.
    # 1 = Traefik/Coolify directo (default). 2 = Cloudflare → Traefik.
    # 0 = sin proxy: se ignoran los headers y vale la IP del socket.
    trusted_proxy_hops: int = Field(default=1, description="Proxies confiables delante de Hugo")

    # ── Auth: login del dashboard vía Supabase (mismo pool que Paco) ──
    # Si supabase_url + supabase_anon_key están seteados, el login del dashboard
    # valida email+contraseña contra el Supabase Auth de Cloud_B2BOX (mismos
    # usuarios que Paco). Es el método PREFERIDO; el user/pass local de abajo
    # queda solo como fallback de desarrollo.
    supabase_url: str = Field(default="", description="https://<ref>.supabase.co (Cloud_B2BOX)")
    supabase_anon_key: str = Field(default="", description="anon/publishable key de Cloud_B2BOX")
    # Allowlist de emails con acceso a Hugo (coma-separada). FAIL-CLOSED en
    # producción: vacía → todo login por Supabase se rechaza con 403 y mensaje
    # claro (la app arranca igual; los clientes por API key no se ven afectados).
    # "*" explícito = cualquier usuario válido de Cloud_B2BOX (como Paco).
    # En development, vacía = abierta, con warning.
    supabase_allowed_emails: str = Field(default="", description='emails permitidos, coma-separados, o "*"')

    # ── Auth: login local (FALLBACK de desarrollo) ─────────────
    # Usuario/contraseña que protegen el dashboard y sus endpoints /api/*.
    # Solo se usa si Supabase NO está configurado. Si ambos están vacíos, el
    # login queda DESHABILITADO (modo dev). En producción, usá Supabase.
    dashboard_user: str = Field(default="admin", description="Usuario del login del dashboard")
    dashboard_password: str = Field(default="", description="Si vacío, el dashboard queda abierto (no recomendado)")
    # Secreto para firmar la cookie de sesión. Si vacío, se deriva de la
    # password (estable entre reinicios/workers mientras la password no cambie).
    dashboard_secret: str = Field(default="", description="Secreto para firmar la cookie de sesión")
    # Duración de la sesión en horas.
    dashboard_session_hours: int = 12
    # Administradores del dashboard: quiénes pueden cambiar los settings que
    # gastan plata y correr pruebas pagas. Mails de Supabase (o el usuario de
    # DASHBOARD_USER con login local), separados por coma. FAIL-CLOSED: vacía =
    # nadie puede (ni en desarrollo).
    dashboard_admins: str = Field(default="", description="Admins del dashboard, coma-separados")

    # ── Integración con Paco (cuando NO es duplicado, le reenviamos) ──
    # Luis / b2box-app  → Paco APP  (paco_url, /api/search/start, JSON).
    # Admin / b2box-pro → Paco PRO  (paco_pro_url, /api/tech/start, form + callback_ctx).
    paco_url: str = Field(default="https://paco-app.b2box.app")
    paco_api_key: str = ""  # X-API-Key: gate PACO_INGEST_API_KEY del endpoint (image_url).
    # Auth máquina-a-máquina del middleware de Paco APP (PACO_SUPABASE_AUTH on):
    # se manda como `Authorization: Bearer <token>`. Es el PACO_ADMIN_TOKEN de Paco APP.
    paco_admin_token: str = ""
    paco_submit_path: str = "/api/search/start"
    paco_status_path: str = "/api/searches"  # se completa con /{id}
    paco_cf_client_id: str = ""
    paco_cf_client_secret: str = ""
    # Paco PRO = b2box_sourcing. Misma URL que usa el edge fn (PACO_PRO_URL).
    # OBLIGATORIO para el flujo PRO — vacío → submit_pro FALLA (ya no cae a Paco APP).
    paco_pro_url: str = Field(default="", description="URL de Paco PRO (b2box_sourcing)")
    paco_pro_submit_path: str = "/api/tech/start"
    # X-API-Key de b2box_sourcing (su PACO_API_KEY). b2box_sourcing NO usa Bearer:
    # el bypass máquina es por X-API-Key. Es un secreto DISTINTO al de Paco APP.
    paco_pro_api_key: str = ""

    # ── Cloud_B2BOX (formulario de "producto no encontrado") ───
    # Cuando el app manda una URL y el producto NO está en el catálogo, Hugo abre
    # el MISMO formulario del app que ya vive en Cloud_B2BOX (b2b-flow-pro): la
    # edge function form-app-submit → form_app_consultations.
    # Mismo proyecto Supabase que el login del dashboard: usa supabase_url y
    # supabase_anon_key de arriba, no tiene URL ni key propias.
    cloud_request_path: str = Field(
        default="/functions/v1/form-app-submit",
        description="Edge function que recibe el formulario del app",
    )
    cloud_api_key: str = Field(
        default="", description="X-API-Key, si Cloud agrega un bypass server-to-server"
    )
    cloud_bearer: str = Field(default="", description="Authorization: Bearer (pisa a la anon key)")
    cloud_timeout_seconds: float = 30.0

    # ── MercadoLibre (API oficial) ─────────────────────────────
    # ML no le contesta a un servidor: pedirle la ficha desde la IP de Hugo
    # devuelve su página anti-bot. La vía legítima es su API con OAuth. Se
    # registra una app en developers.mercadolibre.com y se usan estas dos
    # credenciales (grant client_credentials: no requiere que ningún usuario
    # autorice nada, solo leemos publicaciones públicas).
    # Vacías → Hugo cae al scraping, que para ML falla y devuelve site_blocked.
    meli_client_id: str = Field(default="", description="Client ID de la app de ML")
    meli_client_secret: str = Field(default="", description="Client Secret de la app de ML")

    # ── Apify (último recurso para links de ML) ────────────────
    # Cuando ni la API ni la ficha de catálogo de la ruta resuelven un link de
    # ML, un actor de Apify lo lee con proxies residenciales de ellos. Ver
    # app/ingest/apify_meli.py. Token vacío = apagado. El cupo diario es runtime
    # (`apify_meli_daily_budget`, 0 = apagado sin tocar el token).
    apify_token: str = Field(default="", description="Token de la API de Apify (vacío = apagado)")
    apify_meli_actor: str = Field(
        default="khadinakbar/mercadolibre-all-in-one-scraper",
        description="Actor del Store que lee la ficha de ML (usuario/nombre)",
    )
    # El cliente de /verify y /app/lookup (send-request-to-paco en Cloud) corta a
    # ~110 s. Con 90 entra justo, contando la API de ML que corre antes: subirlo
    # más hace que Apify conteste cuando ya no hay nadie esperando.
    apify_meli_timeout_s: int = Field(
        default=90, ge=10, le=280, description="Techo de la corrida del actor, en segundos"
    )
    apify_meli_daily_budget: int = 100

    # ── Apify: búsqueda en 1688 por foto (cotizador rápido) ────
    # Ver app/ingest/apify_1688.py. Mismo APIFY_TOKEN. El actor tiene que estar
    # en la lista blanca del módulo (cambiar de actor cambia el formato de
    # salida: eso es un PR, no un env). Build vacío = el default del actor.
    apify_1688_actor: str = Field(
        default="piotrv1001/1688-image-search-scraper",
        description="Actor de búsqueda por foto en 1688 (usuario/nombre, en lista blanca)",
    )
    apify_1688_build: str = Field(default="", description="Build o tag fijado del actor (vacío = default)")
    # Medido el 20-oct-2026: p50 28 s, p90 52 s y 1 de cada 6 corridas colgada.
    # A los N segundos sin resultado se lanza una segunda corrida igual. Con el
    # deadline de 38 s de search_by_image: 12/38 ≈ 70 % con resultado, simulado
    # con 15 tiempos medidos (QA, 20-oct-2026).
    apify_1688_hedge_after_s: float = Field(
        default=12.0, ge=5.0, le=60.0, description="Segundos sin resultado antes de la corrida de cobertura"
    )
    # 0 = apagado. Se prende de a poco desde el dashboard (runtime).
    apify_1688_daily_budget: int = 0
    # Búsquedas por foto a la vez. Cada una lanza hasta 2 corridas (cobertura) y
    # el plan de Apify corre 32 a la vez: 14 deja lugar al job de ML.
    apify_1688_max_concurrent: int = Field(
        default=14, ge=1, le=16, description="Búsquedas de 1688 por foto en paralelo"
    )

    # ── Cotizador rápido por foto (estimado en /app/lookup) ────
    # Ver app/estimate/. Apagado por defecto: se prende desde el dashboard
    # (runtime `estimate_enabled`) y además necesita cupo de Apify 1688.
    estimate_enabled: int = 0
    # Estimados por día (hora de Argentina) para todos los visitantes juntos.
    estimate_daily_budget: int = 50
    # Por visitante (IP real, hash con sal): por día y ráfaga por minuto.
    estimate_visitor_daily_limit: int = 5
    estimate_visitor_per_minute: int = 2
    # Factor sobre el precio del actor de Apify (medido el 20-oct: k ≈ 1,10,
    # `cotizador-rapido-foto-medicion.md`) y margen ± en % del rango.
    estimate_price_factor_k: float = 1.10
    estimate_margin_pct: float = 20.0
    # Cantidades de la tabla por tramos. PROVISORIAS: confirmarlas con el
    # usuario antes de prender (decisión del 20-oct: "tabla por tramos").
    estimate_tier_qty_1: int = 50
    estimate_tier_qty_2: int = 200
    estimate_tier_qty_3: int = 1000
    # Deadline global del estimado, contado desde que entra el request.
    # 120 s: el chat espera con "dame un minuto"; con 50 Apify lento cortaba (28-oct)
    # y con 80 la segunda vuelta de búsqueda no entraba (30-oct). El storefront espera 170.
    estimate_deadline_s: float = 120.0
    # Tope de la búsqueda de Apify en 1688 dentro de ese deadline. Medido: p50
    # 28 s, p90 52 s; con 38 s ~1 de cada 4 estimados volvía `timeout`.
    estimate_apify_deadline_s: float = 60.0
    # Clientes (nombre en HUGO_API_KEYS) a los que se les cree `visitor.ip`.
    # A cualquier otro se le cuenta la IP del socket.
    estimate_trusted_ip_clients: str = "storefront"
    # Sal del hash de la IP del visitante. En producción es obligatoria (32+
    # caracteres): sin ella el estimado no corre (fail-closed).
    estimate_hash_salt: str = ""
    # Lecturas de OTAPI por día para links de 1688 (dentro del cupo de OTAPI).
    estimate_otapi_daily_budget: int = 60
    estimate_valid_hours: int = 24
    # techo/piso por encima de esto no se muestra rango (diseño 2.5).
    estimate_max_range_ratio: float = 2.0
    # Las reglas que descartan un estimado, editables desde Configuración (30-oct:
    # con las de antes salían 2 de 5 genéricos; se prefiere un rango a no dar nada).
    # Con 1 sola oferta buena alcanza si el juez le dio al menos esto (0 = pedir 2).
    estimate_single_good_min_score: int = 85
    # Techo/piso de los precios de las ofertas buenas.
    estimate_max_dispersion: float = 2.5
    # 1 = con más dispersión se sacan los precios de las puntas hasta entrar.
    estimate_trim_dispersed: int = 1
    # 1 = si sacar las carnadas deja menos de 2 precios, se usan los de las ofertas buenas.
    estimate_bait_fallback: int = 1
    # 1 = un rango más ancho que `estimate_max_range_ratio` se angosta al centro.
    estimate_clamp_wide_range: int = 1
    # La misma foto (mismos bytes) dentro de estas horas devuelve el mismo estimado
    # sin volver a buscar: 1688 y el juez no dan siempre lo mismo (30-oct). 0 = siempre busca.
    estimate_reuse_hours: int = 24
    # Banda ± alrededor de la mediana de los precios buenos (%). La mediana se mueve
    # poco entre búsquedas; las puntas, mucho. 0 = de la oferta más barata a la más cara.
    estimate_median_band_pct: float = 10.0
    # 1 = el estimado trae la foto de la oferta de 1688 limpia (sin texto ni marcas) para la card.
    estimate_offer_photo: int = 1
    # Modelo de imagen (por el endpoint del juez, OpenRouter) que limpia esa foto.
    estimate_photo_model: str = "google/gemini-2.5-flash-image"
    # Costo que se ANOTA por foto limpia en `llm_usage` cuando el endpoint no informa el costo de la llamada (USD, precio
    # de lista del modelo de imagen). Solo sirve para el registro: no cambia qué se llama.
    estimate_photo_usd_per_image: float = 0.039
    estimate_retention_days: int = 90
    # Fotos subidas que pueden ir a Apify/Qwen: entradas "host/bucket/prefijo/"
    # separadas por coma (S3 path-style: el bucket va en el path). Vacío =
    # ninguna. Ej: "s3.b2box.app/b2box-media/lookup-photos/". Ver upload_urls.py.
    estimate_upload_image_prefixes: str = ""
    # Una URL firmada del bucket propio que vive más que esto no se acepta.
    estimate_upload_max_expiry_s: int = 600
    # Pruebas del estimado desde el dashboard: por usuario y por día.
    estimate_test_user_daily_limit: int = 20

    # ── Límites del lookup público (comparador del storefront) ─
    # Solo con un cliente de confianza que manda `visitor.ip`: todo /app/lookup
    # por visitante (runtime). Pasarse = 429.
    lookup_visitor_daily_limit: int = 30
    lookup_visitor_per_minute: int = 5
    # Cliente de confianza SIN visitor.ip válida (el storefront de hoy, o sin
    # captcha): todos comparten el bucket del socket, con estos topes propios.
    lookup_shared_daily_limit: int = 1500
    lookup_shared_per_minute: int = 40
    # Llamadas por día al rerank de visión del catálogo (Sonnet), runtime.
    vision_rerank_daily_budget: int = 300
    # Saltear el rerank de visión cuando CLIP ya está muy seguro (runtime). 0 = nunca se saltea (como siempre). Con un
    # valor (p. ej. 0.90): si el mejor candidato por imagen llega a ese score, su nombre no lo contradice y la foto es la
    # del link (no una prestada), /app/lookup afirma con CLIP y no paga la llamada al modelo de visión.
    vision_skip_clip_score: float = 0.0
    # ── Apify: búsqueda web de ML para el semáforo ─────────────
    # Ver app/pricing/apify_ml_search.py. Reemplaza a la Mac de la oficina (ML la
    # bloquea desde el 20-oct): toma la misma cola y guarda por el mismo camino.
    # Actor y build fijados (cambiar de actor cambia el formato de salida: PR, no env).
    # Prendido y tope diario son runtime (`apify_meli_search_enabled`,
    # `apify_meli_search_daily_max`); el cron es solo env.
    apify_meli_search_actor: str = Field(
        default="sourabhbgp/mercadolibre-scraper",
        description="Actor de búsqueda en ML (usuario/nombre, en lista blanca)",
    )
    apify_meli_search_build: str = Field(
        default="0.0.227", description="Build fijado del actor (vacío = el default del actor)")
    apify_meli_search_timeout_s: int = Field(
        default=120, ge=30, le=600, description="Techo de cada corrida (una búsqueda); al vencer se aborta")
    # Corridas en paralelo = productos por lote. Una corrida por producto: el actor
    # recibe una sola consulta por corrida.
    apify_meli_search_concurrency: int = Field(default=4, ge=1, le=10)
    apify_meli_search_cron_utc: str = Field(
        default="30 4 * * *",
        description=(
            "Cron (UTC) de la búsqueda con Apify. 04:30 UTC = 01:30 ART: después de que arranca la Mac "
            "(01:00 ART) y antes del semáforo (06:00 UTC). Vacío = sin corrida programada"
        ),
    )
    apify_meli_search_enabled: int = 0
    apify_meli_search_daily_max: int = 200
    # «Reverificar» del semáforo: búsquedas a mano por día (UTC). Cupo propio ADEMÁS del de la noche. Runtime.
    pm_reverify_daily_max: int = 50
    # Días mínimos entre dos búsquedas con Apify del mismo producto (cualquier estado y grupo de la cola:
    # rojos, variantes, Lens). Runtime. 0 = sin tope (el comportamiento de antes).
    apify_meli_search_min_days: int = 15
    # Lo que manda Luis (pricing/luis_intake.py): Google Lens al recibirlo, para compararlo al subirlo a Vendure.
    # USD 0,01 por foto buscada. Prendido y tope diario son runtime.
    luis_lens_enabled: int = 1
    luis_lens_daily_max: int = 150
    # Google Lens en el semáforo (app/pricing/ml_lens.py): runtime, admin y auditados.
    pm_lens_enabled: int = 0
    pm_lens_daily_max: int = 30

    # ── Radar de Luis: cuánta oferta hay en ML por palabra ─────
    # Ver app/pricing/radar_ml_supply.py (POST /radar/ml-supply). Mismo APIFY_TOKEN.
    # Términos PAGOS por día UTC (los de caché no cuentan); pasado el tope vuelven "tope diario".
    hugo_radar_ml_daily_cap: int = Field(default=300, ge=0, le=5000)
    # Key de Apify propia del radar, para separar su gasto en Apify Console (vacía = usa APIFY_TOKEN).
    hugo_radar_apify_token: str = Field(default="", description="Token de Apify solo para el radar (vacío = APIFY_TOKEN)")
    # Tope de gasto del radar en Apify por mes calendario UTC, en USD (lo registrado en apify_spend).
    hugo_radar_apify_monthly_usd: float = Field(default=3.0, ge=0, le=1000)

    # ── Storefront (botón "comprar ahora") ─────────────────────
    storefront_url: str = Field(default="", description="https://b2box.app (base de la tienda)")
    storefront_product_path: str = Field(
        # Verificado contra la tienda: /ar/products/<slug> responde 200,
        # /ar/product/<slug> y /product/<slug> dan 404. El /ar es el prefijo de
        # país/canal (mismo canal que vendure_channel_token).
        default="/ar/products/{slug}",
        description="Template del link al producto. Placeholders: {slug} {id} {code}",
    )

    # ── Matching por embeddings (CLIP) para /app/lookup ────────
    # pHash solo pesca imágenes casi idénticas. Para la foto de un cliente
    # (otro ángulo/fondo) hace falta similitud semántica → CLIP ViT-B-32.
    embed_enabled: bool = Field(default=True, description="Usar CLIP en /app/lookup")
    embed_model_path: str = Field(
        default="/opt/models/clip-vit-b32-vision.onnx",
        description="Path local al modelo ONNX (se bakea en la imagen Docker)",
    )
    # Revisión fijada (misma que backend/Dockerfile, stage `model`); el build
    # además verifica el sha256. Cambiarla implica recalibrar los thresholds.
    embed_model_url: str = Field(
        default=(
            "https://huggingface.co/Qdrant/clip-ViT-B-32-vision/resolve/"
            "e0c24ed0fa57fa3e4f97f30de74c51d944036ace/model.onnx"
        ),
        description="De dónde se baja el modelo en el build (no se usa en runtime)",
    )
    # Restarle a cada vector la media del índice antes de comparar. Sin esto todas
    # las fotos de producto comparten una dirección común (fondo blanco, objeto
    # centrado) y el coseno arranca alto entre cosas que no tienen nada que ver:
    # tomando el MÁXIMO contra ~1500 fichas, el argmax siempre supera el umbral y
    # /app/lookup propone cualquier producto. Ver catalog_index.py para los números.
    # Apagarlo vuelve a la escala vieja (y exige subir los thresholds de abajo).
    embed_center_index: bool = True
    # Cosine sobre vectores centrados y normalizados (ver embed_center_index).
    # Calibrado contra el catálogo real (1006 productos del canal 'ar', 173 queries
    # con foto held-out). El catálogo es casi todo la misma categoría (organizadores,
    # estantes, cocina), así que los impostores puntúan alto y el margen es angosto:
    #
    #   umbral 0.72 → 1%  de falsos positivos, recupera 18.5%
    #   umbral 0.65 → 5%  de falsos positivos, recupera 27.2%
    #   umbral 0.62 → 10% de falsos positivos, recupera 32.9%
    #
    # Con los valores viejos (0.88/0.82 sin centrar) el umbral de sugerencia daba
    # 50% de falsos positivos: de ahí que el app propusiera cualquier producto.
    # Recalibrar con `python -m app.dedup.calibrate_embed`.
    embed_match_threshold: float = 0.72
    # Por debajo del threshold pero por encima de esto, el match viaja igual en el
    # formulario a Cloud como "mejor candidato" (no se muestra como encontrado).
    # Sugerir es barato (el cliente puede rechazarlo), así que acepta 5% de ruido.
    embed_suggest_threshold: float = 0.65
    # Segunda señal: similitud de NOMBRE (título de origen vs nombre del catálogo).
    # La imagen sola confunde productos genéricos; el nombre desempata.
    #   >= confirm  → el nombre coincide: confirma el candidato y rescata una foto
    #                 floja (evita el falso negativo del producto que sí tenemos).
    #   <  reject   → el nombre no tiene nada que ver: veta el match de imagen
    #                 (evita el falso positivo de mostrar algo totalmente distinto).
    embed_name_confirm_threshold: float = 0.72
    embed_name_reject_threshold: float = 0.30
    # Piso de imagen para el candidato que el nombre confirma. Nuestras fichas con
    # lámina de marketing puntúan bajo contra la foto blanca del marketplace aunque
    # sean el mismo producto: acá la foto es sanity check, no el filtro. Medido en
    # escala centrada, el impostor mediano da ~0.49, así que este piso solo descarta
    # lo que ni siquiera llega al ruido.
    embed_name_rescue_image_floor: float = 0.40
    # Cuántas imágenes por producto se indexan (la featured primero).
    embed_images_per_product: int = 2
    embed_cache_max: int = 5000
    # TTL del índice vectorial del catálogo (segundos).
    embed_index_ttl_seconds: int = 900
    # Threads de ONNX Runtime. 1 = el límite de CPU del container.
    embed_onnx_threads: int = 1

    # ── Rerank por visión (Claude) para /app/lookup ────────────
    # CLIP arma la lista corta; un modelo con visión decide cuál es. Medido: el
    # producto correcto sale top-1 en CLIP solo el 52.6% de las veces, pero está
    # en el top-20 el 80.3%. Ver app/dedup/vision_rerank.py.
    vision_enabled: bool = Field(default=True, description="Rerank con visión en /app/lookup")
    # Quién decide en producción: "anthropic" u "openai". Los dos están
    # implementados para poder medir cuál anda mejor contra ESTE catálogo en vez
    # de discutirlo — ver /app/vision-compare y app/dedup/calibrate_vision.py.
    vision_provider: str = "anthropic"
    anthropic_api_key: str = Field(default="", description="API key de Anthropic (sk-ant-…)")
    openai_api_key: str = Field(default="", description="API key de OpenAI (sk-…)")
    vision_model: str = "claude-opus-5"
    # Confirmá el id exacto del modelo al que tenés acceso antes de usarlo.
    vision_model_openai: str = "gpt-5"
    # low | medium | high | xhigh | max. Alto = mejor criterio, más latencia.
    vision_effort: str = "high"
    # Cuántos candidatos entran en la lámina. 12 en grilla 4x3 cubre el grueso del
    # top-20 de CLIP sin que cada foto quede tan chica que no se distingan detalles.
    vision_topk: int = 12
    # Fotos del link que se le muestran al modelo. Más de 3 casi no agrega señal
    # y cada una cuesta ~1600 tokens.
    vision_max_query_images: int = 3
    # Lado de cada celda de la lámina, en píxeles. 4x3 celdas de 640 = 2560x1920,
    # justo debajo del máximo de 2576 px de lado largo que acepta el modelo.
    vision_cell_px: int = 640
    # Confianza mínima del modelo para afirmar "lo tenemos". Por debajo, sugerir.
    vision_affirm_confidence: float = 0.75
    # Idem, pero cuando la foto es prestada (ML bloqueó la publicación y el
    # producto se resolvió por nombre). Se le exige más al modelo porque las
    # fotos que comparó no son las que mandó el cliente.
    vision_affirm_confidence_approximate: float = 0.90
    vision_timeout_seconds: float = 120.0

    # ── Render con browser real (Camoufox) ─────────────────────
    # Cuando el fetch plano choca contra la página anti-bot (ML, Alibaba) o
    # contra una galería armada por JS (1688, AliExpress), levantamos la ficha
    # en un Firefox con fingerprint real y leemos las fotos del DOM.
    # Off por defecto: pide el binario de Camoufox en la imagen (~150 MB) y un
    # render cuesta ~5-10 s contra los ~300 ms del httpx.
    browser_fetch_enabled: bool = Field(
        default=False,
        description="Reintentar con Camoufox cuando el fetch plano no saca fotos",
    )
    browser_fetch_timeout_ms: int = Field(
        default=30000, description="Timeout del render, en ms"
    )
    # 10 fotos: la galería de una ficha entra entera y el match se queda con el
    # mejor score entre todas, en vez de depender de cuál era la principal.
    browser_fetch_max_images: int = Field(
        default=10, description="Máximo de fotos que se leen del DOM renderizado"
    )
    # Proxy de salida para el browser. ML tira su interstitial de "tráfico
    # sospechoso" a las IPs de datacenter (Coolify), así que camoufox desde el
    # server saca 0 fotos aunque la misma URL lea perfecto desde una IP
    # residencial. Un proxy residencial/móvil hace que el render salga con una
    # IP que ML no marca. Vacío = sin proxy (salida directa del container).
    # Formato: "http://user:pass@host:port" o "socks5://host:port".
    browser_proxy: str = Field(
        default="",
        description="Proxy de salida para Camoufox (residencial, para saltear el anti-bot por IP)",
    )
    # Techo de reloj para TODO el render. browser_fetch_timeout_ms solo cubre el
    # page.goto: el launch con geoip por proxy, el scroll, el networkidle y el
    # teardown quedaban afuera, y entre todos llevaron un render a 53 s con el
    # cliente esperando. Pasado esto se abandona y se sigue con lo que haya.
    browser_fetch_deadline_ms: int = Field(
        default=20000, description="Techo de reloj del render completo, en ms"
    )
    # Cuántos renders seguidos con 0 fotos hacen falta para dejar de intentar con
    # un host, y cuánto dura ese descanso.
    browser_fetch_zero_streak: int = Field(
        default=3, description="Renders seguidos con 0 fotos antes de saltear el host"
    )
    browser_fetch_cooldown_seconds: int = Field(
        default=900, description="Cuánto se saltea un host que viene dando 0 fotos"
    )
    # Cada cuántas páginas de listado (búsquedas del semáforo) se relanza Firefox
    # para no acumular memoria: el container es de 3 GB y lo comparte CLIP.
    browser_listing_recycle_after: int = Field(
        default=75, ge=1, description="Páginas de listado antes de relanzar el browser"
    )

    # ── Buscador de la oficina (búsqueda web de ML desde la Mac de la oficina) ──
    # Ver app/pricing/oficina_ml.py y backend/tools/oficina_ml_search.py. La Mac busca en
    # ML con la conexión de la oficina y le manda a Hugo lo que encontró; Hugo hace el
    # matching. Sin OFICINA_SEARCH_KEY los endpoints /api/oficina/* no existen (404).
    oficina_search_key: str = Field(
        default="", description="Key del header x-oficina-key (>= 32 caracteres, la de --init). Vacía = apagado")
    # Un resultado de la oficina vale este tiempo; pasado esto el semáforo lo ignora y la
    # cola lo vuelve a pedir.
    oficina_result_ttl_days: int = Field(default=7, ge=1, le=90)
    # Verdes acumulados (pricing/oficina_ml.py `kept_greens`): 1 = el resultado que dio VERDE no vence ni se vuelve a
    # buscar mientras siga verde. Runtime.
    pm_keep_greens: int = Field(default=1, ge=0, le=1)
    # La Mac de la oficina busca en ML solo con esto en 1. Desde el 20-oct ML la bloquea en la primera
    # búsqueda de la noche: apagada, Hugo le da la cola vacía y no toca ML. Runtime.
    oficina_ml_enabled: int = 0

    # ── DB local ───────────────────────────────────────────────
    database_url: str = Field(default="sqlite:///./hugo.db")

    # ── Dedup thresholds (0-1) ─────────────────────────────────
    dedup_url_threshold: float = 1.0
    dedup_image_threshold: float = 0.92
    dedup_text_threshold: float = 0.88
    # Gate de costo: solo descargamos+hasheamos imágenes (network $) para comparar
    # un par cuando su similitud de texto ya supera este umbral. Corta el O(N²) de
    # descargas de imagen entre productos claramente no relacionados. 0.0 = sin gate.
    dedup_image_text_gate: float = 0.35
    # Tope de la cache in-process de pHash (evita OOM en procesos long-running).
    dedup_image_cache_max: int = 5000

    # ── Cache del catálogo para /verify ────────────────────────
    # Segundos que Hugo cachea el catálogo Vendure entre llamadas de /verify,
    # para no re-descargar todo el catálogo (y sus imágenes) en cada 👍 de Luis.
    verify_catalog_ttl_seconds: int = 300
    # Cada cuánto bajar TODO el catálogo (full refresh). Entre medio, el cache
    # se mantiene con refrescos incrementales por `updatedAt`, que son ~1000x
    # más baratos para el PG de Vendure. Ver app/vendure/catalog.py.
    catalog_full_refresh_seconds: int = 43200

    # ── Pricing ────────────────────────────────────────────────
    price_drift_threshold: float = 0.05
    price_drift_max_auto: float = 0.30

    # ── Scheduler ──────────────────────────────────────────────
    # Default 336h = 14 días. Las auditorías hacen poco "cambio real" día a día
    # y la de precios consume RapidAPI/OTAPI ($) — convenientemente bajo.
    audit_interval_hours: int = 336

    # Retención de snapshots de precio: se borran los PriceHistory más viejos
    # que esto (días). Evita que la tabla crezca sin techo en Supabase. 0 = nunca.
    price_history_retention_days: int = 120
    # Retención de las tablas del semáforo (`market_price_snapshot` y las corridas
    # sin snapshots que les queden): snapshots de más de estos días, salvo el
    # último de cada producto. ~1.800 filas por noche con el JSON de las
    # publicaciones: sin poda crecería sin techo. 0 = nunca.
    price_monitor_retention_days: int = 180

    # ── Budget diario de calls a OTAPI (RapidAPI) ──────────────
    # Cap defensivo: si llegamos a este número de snapshots 1688_otapi
    # en el día (UTC), los siguientes fetch devuelven None (skip).
    otapi_daily_budget: int = 300

    # ── Semáforo de precios contra Mercado Libre (modo sombra) ──
    # Ver app/pricing/price_monitor.py. Todos los `pm_*` son editables desde el
    # dashboard (grupo "monitor" de runtime.SETTINGS_SCHEMA); acá van los
    # defaults. El cron es solo env: cambiarlo pide redeploy.
    price_monitor_cron_utc: str = Field(
        default="0 6 * * *", description="Cron (UTC) del job price_monitor. 06:00 UTC = 03:00 ART",
    )
    # Bandeja de revisión de Pao (pricing/price_review.py). 0 = sombra (mide y guarda; solo marca los rojos en
    # los snapshots; las decisiones quedan frenadas, Deshacer no). 1 = propuesta: llena la bandeja con los rojos
    # firmes y manda el resumen diario a Pao; Hugo inactiva o reactiva SOLO lo que decide una persona de
    # PRICE_REVIEW_DECIDERS, salvo la reactivación automática del recálculo (lo que apagó Hugo, se corrigió en Vendure y
    # ya no es rojo firme). 2 = automático: lo de 1 más el PORTÓN DE PRECIO (pricing/price_gate.py) para lo que sube Paco
    # (inactivo): verde firme → Hugo lo activa; rojo firme → queda inactivo; amarillo / sin dato → bandeja de Pao; y los
    # rojos firmes PUBLICADOS se apagan solos. Si una persona prende un rojo o apaga un verde, Hugo no lo revierte: lo
    # anota como corrección (pricing/semaforo_correcciones.py). Todo con topes diarios y Deshacer.
    pm_mode: int = 0
    # Portón de precio (solo con pm_mode = 2). Topes por día (hora de Argentina) de escrituras y de lecturas a Vendure.
    pm_gate_activations_daily_max: int = 10
    pm_gate_inactivations_daily_max: int = 10
    pm_gate_reads_daily_max: int = 100
    # Solo lo que Paco subió hace estos días o menos (lo viejo lo decide una persona).
    pm_gate_max_age_days: int = 30
    # Portón sobre TODO el catálogo apagado (no solo lo que subió Paco por Luis): un producto deshabilitado que da verde
    # firme contra ML se activa solo (mismo protocolo, mismo tope de activaciones). 0 = solo lo de Luis.
    pm_gate_catalog_greens: int = 1
    # Tope propio (por día ART) de activaciones del catálogo apagado: aparte del de lo que sube Paco, para poder poner al
    # día cientos de deshabilitados en un día sin tocar Configuración.
    pm_gate_catalog_activations_daily_max: int = 600
    # «No está en ML» cuenta como verde (pricing/price_gate.py `not_on_ml`): 1 = un producto apagado que ML BUSCÓ y no
    # tiene con precio se activa solo si sus medidas están bien (exige pm_gate_measures_check = 1). 0 = va a la bandeja.
    pm_gate_sin_dato: int = 0
    # Tope diario (hora ART) de activaciones por «no está en ML», aparte del de los verdes.
    pm_gate_sin_dato_daily_max: int = 20
    # Puesta en marcha automática (scheduler/jobs.py `autopilot_kickoff`): 1 = al arrancar, Hugo pasa SOLO a modo
    # automático una vez (pm_mode = 2) y corre el portón con la última corrida fresca (verdes firmes con medidas bien →
    # se activan; rojos firmes publicados → se apagan). 0 = no hace nada al arrancar.
    # Default 0: nada se activa solo hasta cumplir los números del plan (punto 6). Prenderlo es una decisión explícita.
    pm_autopilot: int = 0
    # Vía rápida (pricing/fast_ready.py): 1 = cuando Vendure avisa de un producto recién subido, Hugo lo mide en el
    # momento y, si da verde firme con medidas revisadas, sin duplicado y fuera de la lista de lo que no vendemos, lo deja
    # en la bandeja como «listo para publicar» (no lo activa). 0 = apagada: se mide en la corrida de la noche.
    fast_ready_enabled: int = 0
    # Productos que la vía rápida mide por día (hora de Argentina).
    fast_ready_daily_max: int = 20
    # Búsquedas web de Mercado Libre pagas (Apify) por día para la vía rápida. 0 = solo la API de ML (gratis).
    fast_ready_apify_daily_max: int = 20
    # Tablero del motor (app/motor_eventos.py): a dónde se avisa cada cambio de estado de un producto con hilo. Las dos o
    # ninguna. Solo entorno.
    motor_eventos_url: str = ""
    motor_eventos_key: str = ""
    # Gastos de IA en la nube (app/ai_usage_report.py): la edge function `ai-usage-ingest` y su clave, las mismas que usa
    # Paco. Las dos o ninguna; la URL tiene que ser https. Solo entorno.
    admin_ai_usage_url: str = ""
    admin_ai_usage_key: str = ""
    # Con qué nombre aparece Hugo en Gastos de IA.
    hugo_ai_usage_feature: str = "hugo"
    # Lo que no vendemos (app/prohibidos.py): químicos, suplementos, medicamentos, vapeo, armas, inflamables, comida y
    # cosmética. 1 = ninguna activación (el portón, el recálculo, una persona desde la bandeja, la restauración de
    # duplicados) prende un producto cuyo nombre cae en la lista: queda en la bandeja con el motivo. Y si no se pudo
    # cargar una lista completa (ni la de la nube ni el archivo), Hugo no activa nada solo. 0 = no se mira la lista.
    prohibidos_gate: int = 1
    # 1 = `/verify` tampoco reenvía a buscar proveedor un producto de la lista (responde `paco_status = "prohibido"`).
    # 0 = `/verify` solo informa el motivo en `prohibido` y reenvía como siempre.
    prohibidos_verify: int = 0
    # La lista en la nube (opcional). Sin las dos, se usa el archivo que viaja con el código. Solo entorno.
    motor_prohibidos_url: str = ""
    motor_prohibidos_key: str = ""
    # Antes de activar solo, una IA barata (el modelo del juez, PM_LLM_*: MiMo) mira si las medidas del producto, de la
    # caja individual y de la caja master tienen sentido con el producto (pricing/measures_check.py). 1 = obligatorio:
    # medidas que no cierran, o sin chequear, van a la bandeja en vez de activarse. 0 = no se chequea.
    pm_gate_measures_check: int = 1
    # Tope diario (UTC) de llamadas a la IA del chequeo de medidas.
    pm_measures_check_daily_max: int = 1000
    # Custom fields de la CAJA MASTER en la variante de Vendure, separados por coma y en este orden: largo, ancho, alto
    # (cm), peso bruto (kg), piezas por caja y, opcional, CBM por caja. Vacío = Hugo no la lee (la IA la ve como «no
    # cargada»). Si el schema no tiene alguno, se apaga sola y se avisa una vez.
    vendure_master_box_fields: str = "ctnLength,ctnWidth,ctnHeight,ctnGrossWeight,pcsPerCtn,cbmPerCtn"
    # La persona manda (pricing/semaforo_correcciones.py): si alguien prende un rojo o apaga un verde, Hugo no lo revierte y
    # deja el producto fuera de las acciones automáticas estos días (salvo que cambie su precio).
    pm_correction_hold_days: int = 60
    # Aprendizaje semanal con las correcciones (pricing/semaforo_aprende.py). 0 = apagado; 1 = propone ajustes por segmento y
    # los muestra en la bandeja para que alguien los apruebe; 2 = los aplica solo (con historial y Deshacer).
    pm_learn_mode: int = 1
    # Correcciones mínimas en un segmento (y en la ventana) para proponer un ajuste.
    pm_learn_min_corrections: int = 5
    # Cuánto puede mover un ajuste el corte de ganancia (puntos porcentuales) respecto del corte general.
    pm_learn_max_shift_pts: float = 5.0
    # Días de correcciones que mira el aprendizaje.
    pm_learn_window_days: int = 90
    # Cuándo corre el aprendizaje (crontab, UTC). Default: lunes 12:00 UTC (09:00 ART).
    semaforo_learn_cron_utc: str = "0 12 * * 1"
    # Semáforo de la noche: 1 = primero los activos que la última vez dieron rojo, después los demás activos y al final los
    # apagados (dentro de cada grupo, el que se midió hace más tiempo). 0 = como siempre (el más viejo primero).
    pm_order_reds_first: int = 0
    # Prechequeo de Luis (POST /radar/precheck, pricing/radar_precheck.py). 0 = apagado (responde error «apagado»).
    radar_precheck_enabled: int = 0
    # Candidatos nuevos por día (hora de Argentina) que entran a la cola de búsqueda en ML.
    radar_precheck_daily_max: int = 200
    # Búsquedas de Apify por día (UTC) para los prechequeos: cupo PROPIO, aparte de `apify_meli_search_daily_max`.
    radar_precheck_apify_daily_max: int = 50
    # Respaldo: parte de la cola de la Mac de la oficina (en %) que pueden ocupar los prechequeos.
    radar_precheck_queue_share_pct: int = 30
    # Cuántos días vale un prechequeo ya medido (después se vuelve a buscar si Luis lo pide de nuevo).
    radar_precheck_ttl_days: int = 15
    # Consultas por día (hora de Argentina) a `estimateImportPrice` de Vendure para el precio estimado del prechequeo.
    # Pasado el tope (o si Vendure falla) se usa el factor de respaldo.
    radar_precheck_vendure_daily_max: int = 300
    # Lecturas por día de desgloses de Vendure de productos ACTIVOS para el factor del prechequeo (pricing/price_factor.py).
    # 0 = apagado: el factor sale solo de los desgloses que ya leyó la bandeja (rojos: sesgado hacia arriba).
    pm_factor_sample_daily_max: int = 0
    # Cortes del semáforo, en % de ganancia estimada del revendedor.
    pm_green_min_pct: float = 30.0
    pm_yellow_min_pct: float = 10.0
    # Costos de vender en ML que se le restan a la mediana. VALORES A FIJAR POR
    # GABRIEL: 13 % es la comisión Clásica típica de MLA; el envío depende de la
    # categoría y del peso, por eso arranca en 0 y se mide con la sonda de
    # /sites/MLA/listing_prices.
    pm_ml_commission_pct: float = 13.0
    pm_ml_shipping_cents: int = 0
    # Vendedores con menos ventas concretadas que esto no cuentan para el precio.
    pm_min_seller_sales: int = 50
    # Filtro "mismo producto". Escala de imagen = la CENTRADA del índice CLIP del
    # catálogo (misma que embed_*_threshold): el par correcto da ~0.72 y el
    # impostor mediano ~0.38-0.49. Nombre = token_set_ratio de rapidfuzz.
    #   image_threshold + name_threshold → match "clip+nombre"
    #   image_strong (y nombre no vetado) → match "clip" solo
    #   image_veto / name_veto           → descartado sin más
    #   entre medio                      → banda ambigua: juez LLM si está prendido
    pm_image_threshold: float = 0.65
    pm_name_threshold: float = 0.60
    pm_image_strong: float = 0.80
    pm_image_veto: float = 0.40
    pm_name_veto: float = 0.30
    # Requests a la API de ML por día (UTC) y cuántos productos se consultan a la
    # vez. 1.500 productos ≈ 13.500 requests en régimen.
    pm_ml_daily_budget: int = 15000
    pm_ml_concurrency: int = 4
    # 1 = cada producto se busca primero en la API de ML; 0 = no se la toca y el semáforo usa solo lo
    # que trajeron Apify y la oficina (para cuando ML bloquea la API).
    pm_ml_api_enabled: int = 1
    # Búsquedas por producto en la API de ML (fichas de catálogo): 1 = el título (y, si
    # no trajo nada, sus 4 primeras palabras), como siempre; 2-3 = también el título
    # corto y las palabras clave (ver app/pricing/market_query.py). Se corta en la
    # primera que da un IGUAL con precio; cada búsqueda cuenta contra el budget.
    pm_ml_query_variants: int = 3
    # Contra qué tramo comparamos: 0 = tramo mínimo (el más caro por unidad, el
    # que paga quien compra lo justo); 1 = tramo más barato (= priceWithTax).
    pm_tier_policy: int = 0
    # Tope diario de llamadas al juez LLM para la banda ambigua. 0 = apagado.
    pm_vision_max_calls: int = 0
    # Parte del tope diario del juez (en %) que las fichas de la API de ML NO pueden usar: queda
    # para los candidatos de la web y de la oficina, que son los que traen precio. 0 = sin reserva
    # (como antes: la API se lo podía comer todo); 100 = las fichas de la API nunca van al juez.
    pm_vision_web_reserve_pct: int = 50
    # Cuántas búsquedas de la API (variantes, ver pm_ml_query_variants) se juzgan por producto: solo
    # las primeras N que traen fichas dudosas. 1 = solo la primera; 3 = todas (como antes).
    pm_vision_api_variants: int = 1
    # Fallas SEGUIDAS del juez (error HTTP, timeout, respuesta vacía o ilegible) que lo apagan por
    # el resto de la corrida: no se gasta más cupo pagando llamadas que no contestan. 0 = nunca.
    pm_vision_fail_streak: int = 5
    # Poda del cache L2 de embeddings para fotos de ML (mlstatic) más viejas que
    # esto. Las fotos del catálogo propio no se tocan.
    pm_embed_cache_days: int = 60
    # Minutos mínimos entre el arranque de una corrida y un disparo manual
    # desde el dashboard: un botón apretado varias veces no quema el budget.
    pm_manual_cooldown_min: int = 30
    # Productos DESHABILITADOS de Vendure: 1 = también se miden (marcados como
    # tales en el snapshot y la API); 0 = solo los habilitados. En ningún caso
    # el job escribe en Vendure: sigue siendo sombra.
    pm_include_disabled: int = 1
    # Secciones: 1 = el semáforo y la cola de búsquedas de ML (Apify, Lens, la Mac) solo miran los productos de las
    # colecciones de Vendure de PM_ONLY_COLLECTIONS (slugs separados por coma; incluye las hijas). 0 = todo el catálogo.
    pm_only_sections: int = 1
    pm_only_collections: str = "mascotas,hogar"
    # Chequeo de medidas/cantidad/capacidad: una publicación que coincide en foto
    # y nombre pero difiere acá pasa de IGUAL a SIMILAR (no cuenta para el precio).
    pm_spec_check: int = 1
    pm_dim_tol_pct: float = 10.0
    pm_weight_tol_pct: float = 15.0
    # Fuente "ML web" (búsqueda en listado.mercadolibre.com.ar con Camoufox +
    # BROWSER_PROXY) para los productos sin ficha de catálogo IGUAL en la API.
    # Ver app/pricing/market_ml_web.py. 0 = apagada.
    pm_ml_web_daily_budget: int = 2500
    pm_ml_web_max_results: int = 8
    pm_ml_web_concurrency: int = 1
    pm_ml_web_pause_s: float = 4.0
    # Fallos seguidos (bloqueo, captcha, proxy caído) que cortan la fuente web
    # por esa noche.
    pm_ml_web_block_streak: int = 5
    # Cuántas publicaciones de ML se guardan por producto (idénticas + similares +
    # diferentes, las más parecidas primero): siempre se trae algo para mostrar.
    pm_ml_keep_listings: int = 8
    # 1 = el navegador no baja scripts ni estilos de ML (la búsqueda se lee del
    # HTML): ~0,2 MB por búsqueda en vez de ~1,7 MB. Si ML empezara a bloquear
    # por eso, ponerlo en 0 desde el dashboard.
    pm_ml_web_block_scripts: int = 1

    # ── Tiendas como fuentes de comparación (Casa Perfecta, Gadnic…) ──
    # Ver app/pricing/store_catalog.py. El catálogo de cada tienda se indexa en un
    # job aparte, de madrugada y ANTES del semáforo; la corrida solo lo lee. Las
    # tiendas se cargan en la tabla `market_store` (dashboard → Configuración).
    store_index_cron_utc: str = Field(
        default="20 3 * * *",
        description="Cron (UTC) del indexador de tiendas. 03:20 UTC = 00:20 ART, antes del semáforo",
    )

    # ── Auditoría de textos del catálogo (SEO, HG1) ─────────────────
    # Ver app/seo/text_audit.py. Solo LEE Vendure (una query por página de 100
    # productos, sin variantes) y guarda el resultado en la base de Hugo. Vacío =
    # sin corrida programada (sigue el botón del dashboard).
    seo_text_audit_cron_utc: str = Field(
        default="30 7 * * mon",
        description=(
            "Cron (UTC) de la auditoría de textos. Lunes 07:30 UTC = 04:30 ART. Vacío = apagada. "
            "Ojo: APScheduler cuenta los días de la semana desde el lunes (0), no desde el domingo: "
            "escribir el día con su nombre (mon, tue…)."
        ),
    )
    # Identificación honesta de Hugo ante las tiendas (sin disfrazarse de navegador).
    store_user_agent: str = Field(
        default="HugoPriceBot/1.0 (+https://b2box.pro)",
        description="User-Agent con que Hugo pide páginas de las tiendas",
    )
    # Pausa entre dos páginas de la MISMA tienda (al azar entre los dos valores).
    store_request_delay_min_s: float = 2.0
    store_request_delay_max_s: float = 3.0
    # Una página que dio 404/500 dos veces no se vuelve a pedir por estos días.
    store_dead_retry_days: int = 30
    # Días que tienen que pasar desde el primer fallo para dar por muerta una ficha que da 5xx.
    store_dead_min_days_5xx: int = 3
    # Dominios de fotos EXTRA que se pueden poner al cargar una tienda desde el dashboard (además de los
    # de la tienda misma y de su plataforma). Los pone un administrador, no quien carga la tienda.
    store_trusted_image_hosts: str = "*.bidcom.com.ar"
    # Tope de tiendas cargadas: cada una es un rastreador más.
    store_max_stores: int = 20
    # 1 = la mediana de los idénticos de ML Y de las tiendas manda el color (decisión de Nico, 08-oct-2026:
    # un idéntico de Gadnic o Casa Perfecta cambia el color real, igual que en ML). Un idéntico de tienda solo
    # cuenta si lo confirman la foto + el nombre, el chequeo de medidas o una persona (no el juez IA solo), con
    # precio creíble y con stock. 0 = las tiendas solo se muestran como referencia.
    pm_stores_affect_color: int = 1
    # Si al empezar la corrida el índice de una tienda está viejo, se refresca
    # hasta este tiempo antes de comparar. 0 = no se refresca ahí (solo el job).
    pm_stores_topup_minutes: int = 15
    # Tope diario PROPIO de llamadas al juez IA para las tiendas (separado de pm_vision_max_calls, el de ML).
    # Solo corre si el juez de ML está prendido; 0 = las tiendas se comparan sin juez.
    pm_stores_vision_max_calls: int = 500

    # ── Bandeja de revisión: qué es un «rojo firme» (todos editables desde el dashboard) ──
    # R8: noches seguidas con dato en rojo firme antes de abrir la ficha.
    pm_review_confirm_nights: int = 2
    # R6: publicaciones idénticas firmes con precio y vendedores distintos mínimos.
    pm_review_min_listings: int = 3
    pm_review_min_sellers: int = 2
    # R7: nuestro precio / mediana de ML máximo creíble (más es casi siempre un match equivocado).
    pm_review_max_price_ratio: float = 3.0
    # R5: el dato de los idénticos tiene que tener menos de estas horas.
    pm_review_data_max_age_h: int = 48
    # Días que una ficha puede esperar decisión antes de salir en el mail como «esperando».
    pm_review_sla_days: int = 7
    # Regla del 10 %: una ficha «mantenido» se reabre si el cociente nuestro precio / neto de ML empeora este %.
    pm_review_worse_pct: float = 10.0
    # Recálculo al cambiar un producto en Vendure (pricing/price_recalc.py): lecturas de Vendure por día (ART, un producto
    # = una lectura) y reactivaciones automáticas por día de lo que apagó Hugo y ya no es rojo firme.
    pm_recalc_daily_max: int = 300
    pm_recalc_reactivations_daily_max: int = 20
    # Lecturas por día (ART) del vigía de 30 min sobre las fichas vivas: contador propio, aparte del de la cola.
    pm_recalc_watch_daily_max: int = 600
    # Key del header X-Hugo-Events-Key de POST /api/vendure/events (Vendure avisa al guardar un producto, una variante o un
    # tramo). >= 32 caracteres; vacía o floja = el endpoint contesta 503 (falla cerrado) y queda el sondeo.
    vendure_events_key: str = Field(default="", description="Key del header X-Hugo-Events-Key. Vacía = avisos apagados")
    # Umbrales del diagnóstico a-e.
    pm_diag_cert_share_pct: float = 10.0
    pm_diag_logistics_ratio: float = 1.0
    pm_diag_box_z: float = 3.0
    pm_diag_min_neighbors: int = 5
    # Destinatarios del resumen diario de las 08:30 (hora de Argentina), separados por coma. Vacío = no se manda.
    pm_review_emails: str = ""
    # Cron (UTC) del resumen diario. 11:30 UTC = 08:30 ART.
    price_review_digest_cron_utc: str = Field(
        default="30 11 * * *", description="Cron (UTC) del resumen diario de la bandeja de revisión",
    )
    # Quiénes ven el COSTO DE FÁBRICA y el fee en la bandeja (emails de la sesión del dashboard, separados por coma).
    # Fail-closed: vacío = nadie los ve; el resto de las sesiones ve el detalle sin cny_*, FOB, fee ni evidencias.
    price_review_viewers: str = ""
    # Quiénes DECIDEN en la bandeja (inactivar, corregir, mantener, despublicar, reactivar, deshacer): emails de la
    # sesión del dashboard, separados por coma. Fail-closed: vacío = nadie, ni en desarrollo.
    price_review_deciders: str = ""
    # Para los links del detalle y del mail (plantillas con {id} / {slug}). Vacío = sin link.
    hugo_public_url: str = ""
    vendure_admin_product_url: str = ""
    storefront_product_url: str = ""

    # ── Juez LLM para la banda ambigua (API OpenAI-compatible) ──
    # Sin base_url o api_key el juez está apagado aunque pm_vision_max_calls > 0.
    # Proveedor por defecto: Qwen (Alibaba Model Studio, modelo qwen3-vl-plus).
    # Alternativas con el mismo contrato: Xiaomi MiMo (mimo-v2.6-flash) y
    # OpenRouter. La URL no se hardcodea a un proveedor: ver README.
    pm_llm_base_url: str = Field(default="", description="Base URL OpenAI-compatible del juez")
    pm_llm_api_key: str = Field(default="", description="API key del juez")
    pm_llm_model: str = "qwen3-vl-plus"
    # Gemini para las medidas del estimado (lo mismo que usa Paco en M1).
    gemini_api_key: str = Field(default="", description="API key de Gemini (medidas del estimado)")
    estimate_gemini_model: str = "gemini-2.5-flash"
    pm_llm_timeout_s: float = 30.0
    # Precio por millón de tokens (USD) para estimar el costo por corrida.
    # Defaults = Qwen3-VL-Plus internacional; MiMo v2.6 Flash es 0.14 / 0.28.
    pm_llm_price_in_per_m: float = 0.20
    pm_llm_price_out_per_m: float = 1.60
    # Respaldo del juez del semáforo: si el principal contesta 401/402/403 (sin crédito o sin permiso), la MISMA
    # consulta va a este proveedor en el acto, sin sumar a las fallas que cortan la corrida. Vacío = sin respaldo.
    # Precios en 0 = los del principal (solo para estimar el costo; float y no None: una variable vacía no tumba el arranque).
    pm_llm_fallback_base_url: str = Field(default="", description="Base URL OpenAI-compatible del juez de respaldo")
    pm_llm_fallback_api_key: str = Field(default="", description="API key del juez de respaldo")
    pm_llm_fallback_model: str = ""
    pm_llm_fallback_price_in_per_m: float = Field(default=0.0, ge=0)
    pm_llm_fallback_price_out_per_m: float = Field(default=0.0, ge=0)
    # Campos extra (objeto JSON) que se suman al body de cada llamada. Vacío =
    # el default según el host de PM_LLM_BASE_URL (MiMo y Qwen: pensamiento
    # apagado); "{}" = no mandar nada. Ver market_judge.extra_body.
    pm_llm_extra_body: str = ""
    # Cómo viajan las fotos al juez: "url" (las baja el proveedor) o "base64"
    # (las baja Hugo, ver pricing/judge_images.py). Vacío = base64 con MiMo
    # (no baja URLs remotas), url con el resto.
    pm_llm_image_mode: str = ""

    # ── Alertas: email (SMTP) ──────────────────────────────────
    alert_smtp_host: str = "smtp.gmail.com"
    alert_smtp_port: int = 587
    alert_smtp_user: str = ""
    alert_smtp_pass: str = ""
    alert_email_to: EmailStr | str = "tech@b2box.pro"
    alert_email_from: str = ""  # default: usa alert_smtp_user

    # ── Alertas: webhook genérico ──────────────────────────────
    alert_webhook_url: str = ""
    alert_webhook_method: str = "POST"
    alert_webhook_template: str = ""  # vacío → JSON {"text": "subject\nbody"}

    # ── Logging ────────────────────────────────────────────────
    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
