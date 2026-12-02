# Hugo — Agente de control de calidad de catálogo (B2Box)

Hugo es el tercer agente del ecosistema B2Box. Su responsabilidad es **mantener la
base de datos de productos limpia y sin duplicados, y avisar cuando el precio del
proveedor cambia**. Hugo no modifica precios de venta en Vendure.

## El ecosistema

```
       ┌──────────┐         ┌──────────┐         ┌──────────┐
       │  Luis    │ ──────▶ │  Hugo    │ ──────▶ │  Paco    │
       │ descubre │  check  │ verifica │  ok     │ enriquece│
       │ virales  │         │ duplicado│         │ y sube   │
       └──────────┘         └────┬─────┘         └────┬─────┘
                                 │                    │
                                 │                    ▼
                                 │              ┌──────────┐
                                 └─────────────▶│ Vendure  │
                                  audit + price │   (DB)   │
                                                └──────────┘
```

- **Luis** → busca productos virales (Alibaba/AliExpress/etc).
- **Paco** → enriquece datos y sube el producto a Vendure.
- **Hugo** → verifica que no se duplique y vigila el precio del proveedor (1688) para avisar cuando cambia.

## Qué hace Hugo

### 1. Anti-duplicados (3 capas, en orden de confianza)

1. **Source URL match** — si dos productos vienen del mismo `sourceUrl` (custom field en Vendure), son el mismo. Match exacto.
2. **Image perceptual hash** — `pHash` sobre las imágenes principales. Pesca duplicados aunque vengan de fuentes distintas.
3. **Fuzzy text** — similitud (`rapidfuzz`) sobre `name + description`. Última red.

El módulo `dedup/orchestrator.py` combina las tres y devuelve un score de confianza (0-1).

### 2. Vigilancia de precios fuente

- **Fuente original**: re-fetch del precio del proveedor (1688 vía OTAPI;
  Alibaba/AliExpress por JSON-LD) en `pricing/source_check.py`, con un budget
  diario de llamadas a OTAPI.
- **Diff**: cada precio se guarda como snapshot (`PriceHistory`); si la variación
  contra el snapshot anterior supera `PRICE_DRIFT_THRESHOLD`, se crea un evento
  `price_flagged` y se manda la alerta.

Hugo **no toca el precio de venta** en Vendure: solo avisa. La comparación
contra Mercado Libre la hace el semáforo (ver [Semáforo de precios (modo
sombra)](#semáforo-de-precios-modo-sombra)) por la API oficial;
`pricing/competitor_check.py` (scraping del listado) sigue sin llamador.

### 3. Cuándo actúa

- **Tiempo real (webhook)**: Paco/Luis le pegan a `POST /verify` antes de subir/descubrir.
- **Programado (scheduler)**: APScheduler corre auditorías cada
  `AUDIT_INTERVAL_HOURS` (default 336 h = 14 días). La última corrida de cada
  auditoría se guarda en la DB (`settings`, clave `_meta:last_run:<job>`), así
  un redeploy **no reinicia el reloj**: al arrancar, la próxima corrida se
  calcula como última + intervalo (si ya venció, corre 5 min después de
  levantar). La primera vez, sin marcador, espera un intervalo completo.
- **On-demand**: `POST /audit` para correr una auditoría completa manualmente.

### 4. Búsqueda por imagen del b2box app (`POST /app/lookup`)

El app manda **una URL** y Hugo responde si el producto está en el catálogo.

```
URL del cliente (MercadoLibre / Alibaba / 1688 / AliExpress / foto propia)
   │
   ▼  ingest/image_from_url.py — saca la foto (JSON-LD → og:image → regex de CDN)
   ▼  match contra el catálogo:
        1. source URL exacta          (gratis, seguro)
        2. embeddings CLIP            (mismo producto aunque sea otra foto)
        3. pHash                      (fallback si el modelo no está)
   │
   ├── match → PA (código de variante) + precio + botón "comprar ahora"
   └── sin match → se abre el formulario del app en Cloud_B2BOX
```

Sin match, Hugo abre **el mismo formulario que ya usa el app**: la edge function
`form-app-submit` de `b2b-flow-pro`, que escribe en `form_app_consultations` +
`form_app_consultation_products`. Aparece en la sección Forms del tablero, igual
que si el cliente lo hubiera cargado a mano. El link original va en
`reference_link`, la foto en `image_urls`, y Hugo agrega en `notes` por qué no lo
encontró y cuál fue el mejor candidato del catálogo.

Como el formulario exige **nombre, email y teléfono**, el app tiene que mandarlos
en `client`. Si faltan, Hugo no llama a Cloud y devuelve `cloud_request.missing_fields`
para que el app los pida y reintente.

> **Dos límites de `form-app-submit` que hay que mirar antes de escalar:**
>
> * `checkRateLimit` permite **5 submissions cada 10 min por IP**. Está pensado
>   para un browser, pero Hugo es un solo servidor: del 6º lookup sin match en
>   10 minutos en adelante, Cloud responde 429. Para volumen real hace falta un
>   bypass server-to-server en la edge function.
> * `verifyRecaptcha` corre en modo `monitor` por defecto y deja pasar a Hugo.
>   Si alguien pone `RECAPTCHA_MODE=enforce`, Hugo empieza a comer 403: no puede
>   generar un token de reCAPTCHA v3.
>
> Hugo detecta los dos casos y devuelve el error explicado en `cloud_request.error`.

**Por qué CLIP y no solo pHash.** pHash compara píxeles: sirve cuando la
publicación reusa la foto oficial del proveedor, pero se cae con la foto propia
del cliente. Medido sobre la misma foto transformada (recorte + brillo, rotación
18°, espejo + desaturado):

| variante                      | CLIP  | pHash |
|-------------------------------|-------|-------|
| misma foto                    | 1.000 | 1.000 |
| recorte + brillo              | 0.923 | 0.500 |
| rotada 18°                    | 0.929 | 0.594 |
| espejo + fondo desaturado     | 0.982 | 0.500 |
| **otro producto sin relación**| 0.544 | 0.625 |

pHash puntúa **más bajo** al mismo producto que a uno sin relación. Por eso el
threshold por defecto (`EMBED_MATCH_THRESHOLD=0.88`) es sobre CLIP.

El modelo es la torre visual de CLIP ViT-B/32 en ONNX (~350 MB), bakeada en la
imagen Docker; corre en CPU sin torch (~24 ms/imagen). Los embeddings del
catálogo se precalculan en un índice en memoria y se persisten en
`image_embed_cache`, así un reinicio no vuelve a descargar ni inferir nada.

El Dockerfile baja una **revisión fija** del repo de Hugging Face
(`Qdrant/clip-ViT-B-32-vision @ e0c24ed0`) y verifica el **sha256** del archivo:
si no coincide, el build falla. Subir de versión implica cambiar los dos `ARG`
juntos, recalibrar los thresholds y vaciar `image_embed_cache`.

Medido en producción (ago 2026): el primer build del índice tardó **~19 min**
para 2052 imágenes (~1026 productos × 2), a ~1.8 img/s — el cuello es la
descarga, no la inferencia. Los rebuilds posteriores salen del cache. Mientras
construye, `/app/lookup` devuelve `status:"indexing"`; seguilo con
`GET /app/index-status`.

> **Memoria**: el modelo suma ~500 MB de RSS. El límite del container pasó de
> 512M a **2G** — en Coolify hay que subirlo en el panel del servicio.

#### Apify como último recurso para links de ML

Hay links de Mercado Libre (sobre todo `/up/MLAU…?pdp_filters=item_id:…`) que la
API oficial no deja leer y cuya ficha de catálogo tampoco da la foto; el fetch
propio y Camoufox desde el datacenter chocan con el anti-bot, y el cliente se
quedaba con `site_blocked`. En ese caso, y **antes** del fetch plano y del
browser, Hugo le pasa el link a un actor de Apify
(`khadinakbar/mercadolibre-all-in-one-scraper`, configurable con
`APIFY_MELI_ACTOR`) que lo lee con **proxies residenciales de un tercero** y
devuelve título, fotos y a veces precio. El resultado sale con `approximate=false`
(es la ficha del link) y `source="apify"`; si el actor no trae precio, sigue
saliendo de `/products/{MLAU}/items` como antes. También le gana a la foto
"prestada" de la búsqueda por nombre en el catálogo.

* **Costo**: ~USD 0,005 por link resuelto (techo de USD 0,05 y 1 GB de memoria por corrida).
* **Tiempo**: 1-3 min. El techo es `APIFY_MELI_TIMEOUT_S` (90 s): el cliente de
  `/verify` y `/app/lookup` (send-request-to-paco en Cloud) corta a ~110 s. Si
  Apify se mandó y no pudo, no se intenta además Camoufox (no queda reloj).
* **Prender**: cargar `APIFY_TOKEN` en Coolify y redeployar.
* **Apagar** sin redeploy: `apify_meli_daily_budget = 0` en el dashboard
  (Configuración, grupo app). Default 100 links por día UTC (máx. 500), reservados de a uno.
* **Seguridad**: solo van a Apify URLs https de `mercadolibre.com.ar` /
  `mercadolibre.com`; las fotos que vuelven se filtran a `https://*.mlstatic.com`;
  el token va solo en el header y no se loguea. Una falla de Apify (401, 402 sin
  saldo, timeout, actor caído) se loguea con su status y el lookup termina como
  antes.
* **Abuso y costo**: el mismo link (mismos ids de ML, sin importar el tracking)
  sale de una caché en memoria por 24 h sin gastar cupo, también cuando no sirvió
  (los errores de Apify, 1 h); como mucho 2 corridas a la vez, y si están ocupadas
  se sigue sin Apify. `/app/vision-compare` y el comparador del dashboard nunca
  disparan Apify. Los cambios de `apify_meli_daily_budget` (tope 500),
  `otapi_daily_budget` y los topes del juez IA quedan en el audit log con quién y
  de cuánto a cuánto.
* **Cuenta**: usar una cuenta u organización de Apify **dedicada a Hugo**, con
  límite mensual de uso y poco saldo cargado. El tope real de gasto es ese límite
  mensual de la cuenta, no el cupo diario de Hugo. Antes de cambiar de actor,
  verificar en el Store que corra con **"limited permissions"**.
* **Ojo**: los términos de uso de Mercado Libre para este scraping **no fueron
  revisados**.

#### Apify: búsqueda en 1688 por foto (cotizador rápido, sin enganchar todavía)

`app/ingest/apify_1688.py` busca una foto en 1688 con `piotrv1001/1688-image-search-scraper`
(`APIFY_1688_ACTOR`, solo actores de la lista blanca del módulo; `APIFY_1688_BUILD` fija el build)
y devuelve hasta 20 ofertas validadas, en el orden del actor. Si a los `APIFY_1688_HEDGE_AFTER_S`
(12 s) la corrida no terminó, lanza una segunda igual y aborta la perdedora; a los 38 s aborta todo
y vuelve `timeout`. Cupo runtime `apify_1688_daily_budget` (default **0 = apagado**, tope 500, va al
audit log): cada corrida reserva uno (~USD 0,02). Caché de 24 h por hash de la foto (errores, 1 h; los `timeout` no se cachean).

#### Estimado de precio por foto (cotizador rápido, `/app/lookup` con `want_estimate`)

`app/estimate/` arma un rango de precio estimado para lo que NO tenemos: fotos del link (Mercado
Libre o alibaba.com) o foto subida → búsqueda en 1688 por foto (Apify) → CLIP de las miniaturas y una
llamada a Qwen-VL → mediana de los buenos × `k` → vecinos CLIP de nuestro catálogo → Vendure
`estimateImportPrice` → tabla por tramos en pesos con IVA (mín/máx por cantidad, ± `m`, redondeo).
Los links de 1688 se leen por id en OTAPI (escalera real, sin búsqueda por foto). Deadline global de
50 s. Sin `want_estimate` la respuesta no cambia.

- Prender: runtime `estimate_enabled` = 1 **y** cupos `estimate_daily_budget` (estimados por día) y
  `apify_1688_daily_budget` (corridas). Los dos cupos y el prendido van al audit log.
- Por visitante: 5 por día y 2 por minuto (`ESTIMATE_VISITOR_DAILY_LIMIT`, `ESTIMATE_VISITOR_PER_MINUTE`),
  por IP con hash con sal (`ESTIMATE_HASH_SALT`, **obligatoria en producción**, 32+ caracteres: sin ella
  el estimado no corre). `visitor.ip` solo se cree con la key de `ESTIMATE_TRUSTED_IP_CLIENTS`
  (default `storefront`); a los demás se les cuenta la IP del socket.
- Runtime: `estimate_price_factor_k` (1,10, medido el 20-oct), `estimate_margin_pct` (15),
  `estimate_tier_qty_1/2/3` (**50 / 200 / 1000, provisorias: confirmarlas con el usuario**).
- Fotos que pueden salir de Hugo (a Apify y a Qwen): mlstatic, alicdn, alibaba.com y las fotos subidas
  al bucket propio que matcheen `ESTIMATE_UPLOAD_IMAGE_PREFIXES`. El S3 de prod es path-style, así que
  cada entrada es `host/bucket/prefijo/` (ej. `s3.b2box.app/b2box-media/lookup-photos/`; varias, con
  coma; vacío = ninguna foto subida). Se rechazan `..`, `%2e`, `%2f` y `//` en el path, y las URLs
  firmadas que vivan más de `ESTIMATE_UPLOAD_MAX_EXPIRY_S` (600 s, leído de `X-Amz-Expires` o
  `Expires`). La query de esas URLs (la firma) no se guarda ni se loguea: ni en el audit log, ni en
  `lookup_estimate`, ni en las cachés de pHash/CLIP en base, ni en los logs de descarga.
- Registro: tabla `lookup_estimate` (90 días, sin IP en claro) y `app_lookup_estimated` en el audit log.
- Prueba desde el dashboard: `POST /api/estimate-test {url | image_url}` (sesión de un **admin**).
  **Gasta**, cuenta para el cupo global y tiene un tope propio por usuario y día
  (`ESTIMATE_TEST_USER_DAILY_LIMIT`, 20; aparte del de visitantes). Devuelve además candidatos,
  yuanes, escenarios de Vendure, tiempos y costo.

#### Clave de las sesiones del dashboard (`DASHBOARD_SECRET`)

La cookie de sesión se firma con `DASHBOARD_SECRET` (**32+ caracteres, obligatoria en producción**).
Sin ella no hay sesiones: el login responde 503 y el arranque deja un ERROR en el log, pero Hugo
arranca igual (`/verify` y `/app/*` siguen andando con su API key). En desarrollo, sin secreto, la
clave se deriva de una `DASHBOARD_PASSWORD` no vacía; con las dos vacías no hay sesiones. Antes, sin
ninguna de las dos, la clave era pública y cualquiera podía falsificar la cookie.

- Generarla: `python -c "import secrets; print(secrets.token_urlsafe(48))"` y cargarla en el entorno
  de Hugo (Coolify) como `DASHBOARD_SECRET`.
- Al cargarla o cambiarla **se invalidan todas las sesiones**: hay que volver a iniciar sesión.
- Ser admin (abajo) además exige que la sesión esté firmada con `DASHBOARD_SECRET`.

#### Administradores del dashboard (`DASHBOARD_ADMINS`)

Los settings que gastan plata o mueven el precio que ve un cliente (cupos de Apify, OTAPI, juez IA y
rerank de visión, prendido/cupo/k/margen/tramos del estimado, límites del lookup público) solo los
cambia un admin (PUT/DELETE de `/api/settings/{key}` → 403 si no), y quedan en el audit log. Lo mismo
`pm_mode`, el modo de la bandeja de Pao: con 1 manda el resumen diario por mail y el 2 (automático) va a
tocar Vendure; sus umbrales (`pm_review_*`, `pm_diag_*`) los cambia cualquiera con sesión.

También es de admin todo lo que prende o apaga productos en Vendure fuera de la bandeja de Pao:
«Confirmar duplicado» (`/api/audit-log/{id}/confirm-duplicate`), «Confirmar ≥99%»
(`/api/duplicates/bulk-confirm`), «Confirmar deshabilitar» de los BX sin foto
(`/api/audit-log/{id}/confirm-disable-bx`) y `/api/restore-duplicates` (sin botón), dry-runs incluidos.
Con otra sesión responde 403, el botón avisa «Error: Solo un administrador del dashboard puede hacer
esto.» y no se lee ni se toca nada; con un admin queda su usuario en el `detail` de la fila del audit log.
Como las decisiones de la bandeja, todo lo de admin (estos, los settings caros y `/api/estimate-test`)
rechaza con 403 los pedidos que arma otra página (`Sec-Fetch-Site` distinto de `same-origin`).

- Setear `DASHBOARD_ADMINS` con los usuarios separados por coma: el **mail** con login por Supabase
  (`nico@b2box.pro,gabriel@b2box.pro`), o el `DASHBOARD_USER` con login local.
- **Fail-closed**: vacía = nadie puede cambiarlos, correr `/api/estimate-test` ni confirmar o restaurar
  duplicados y BX, tampoco en desarrollo con el login abierto. Los demás settings siguen como siempre.

#### Límites del lookup público

Cuando el pedido viene con la key de un cliente de confianza (`ESTIMATE_TRUSTED_IP_CLIENTS`), TODO
`/app/lookup` tiene límite (pasarse = 429 con `Retry-After`; fail-closed: si la base no contesta, 429):

- Con `visitor.ip` válida: por visitante (hash de la IP, IPv6 por /64), runtime
  `lookup_visitor_daily_limit` (30) y `lookup_visitor_per_minute` (5).
- Sin `visitor.ip` válida (no viene, inválida o privada; es lo que manda el storefront de hoy, o el
  nuevo sin captcha válido): todos comparten el bucket de la IP del socket, con topes propios y
  holgados, runtime `lookup_shared_daily_limit` (1500) y `lookup_shared_per_minute` (40). Así se puede
  desplegar Hugo antes que el storefront sin dejar al comparador en 30 por día.
- El **estimado** solo corre con `visitor.ip` válida: sin ella devuelve `rate_limited` y no gasta.

Todos son settings de admin. El app (y cualquier cliente que no sea de confianza) no cambia.
El rerank de visión del catálogo (Sonnet) tiene cupo diario runtime `vision_rerank_daily_budget`
(300); sin cupo, o con la base caída, el lookup sigue solo con CLIP.

**Migración y rollback.** Es automática en el arranque (`init_db`): crea las tablas `estimate_usage`
(contadores por visitante y global) y `lookup_estimate` (con su índice `ix_lookup_estimate_status_time`)
y no toca ninguna otra (hay un test sobre SQLite y Postgres 16). Para volver el esquema atrás, primero
`estimate_enabled` = 0 y después:

```sql
DROP TABLE IF EXISTS lookup_estimate;
DROP TABLE IF EXISTS estimate_usage;
DELETE FROM settings WHERE key LIKE 'estimate_%' OR key IN ('_meta:estimate_otapi_calls_today', '_meta:estimate_llm_calls_today');
```

Las filas `app_lookup_estimated` del audit log pueden quedar (es texto).

### 5. Acción

- **Duplicados: solo flaguea.** Nada se deshabilita en Vendure sin que un admin
  (`DASHBOARD_ADMINS`) apriete "Confirmar duplicado" en el dashboard (o `bulk-confirm`). Y confirmar
  solo apaga algo cuando el flag vino de la **auditoría de catálogo** (los dos
  productos están en Vendure: se apaga el más nuevo y se conserva el canónico).
  Un flag de `/verify` no tiene nada que apagar — el candidato de Luis/Cloud
  nunca entró a Vendure y el único id de la fila es el del producto **original**
  — así que confirmar solo registra y archiva. Cada fila dice explícitamente qué
  se apagaría (`disable_target_id`) y cuál es el original (`canonical_product_id`).
- Precios: snapshot + alerta. No modifica Vendure.
- Loguea TODO en `AuditLog` (Postgres en Supabase; SQLite en local).
- Manda email a `tech@b2box.pro` con resumen diario y alertas críticas.

## Semáforo de precios (modo sombra)

Cada noche Hugo compara el catálogo publicado contra Mercado Libre y calcula
cuánto ganaría un revendedor que nos compra y revende en ML. **En esta etapa
solo mide y guarda**: no toca Vendure.

### Qué hace

Por cada producto del catálogo (job `price_monitor`, `pricing/price_monitor.py`).
Con `pm_include_disabled = 1` (default) entran también los **deshabilitados**
(Nico tiene ~1.800 productos en Vendure y antes solo se medían los ~1.088
habilitados): quedan marcados en el snapshot y en la API, se pueden filtrar en
el dashboard, y **ni ellos ni nadie llevan a escribir nada en Vendure**. Sus
fotos no están en el índice CLIP del app (a propósito: un deshabilitado no debe
devolverse como "lo tenemos"), así que se embeben al vuelo y se comparan en el
mismo espacio centrado.

1. Lee **nuestro precio fresco** de Vendure (`variantList` + `bulkPriceTiers`,
   concurrencia 2; no usa el cache del catálogo, que puede tener 12 h). La
   variante representativa es la primera con precio; el tramo sale de
   `pm_tier_policy`. En la misma query lee las **medidas de esa variante**
   (custom fields `length`, `width`, `height`, `weight` y `boxLength`,
   `boxWidth`, `boxHeight`, `boxWeight`; cm y kg: son columnas de la misma fila,
   no suman consultas del lado de Vendure). Si el schema no tuviera esos
   campos, la query se repite sin ellos y el semáforo sigue sin medidas.
2. **Fuente 1, API de ML**: busca (`/products/search`, fichas de catálogo). La API
   de ML no tiene búsqueda por foto: la foto se usa para **filtrar**. Busca con
   hasta `pm_ml_query_variants` consultas por producto (default 3), ver
   ["Variantes de búsqueda"](#variantes-de-búsqueda-en-la-api-de-ml).
3. **Fuente 2, web de ML** (solo si la API no dio un IGUAL con precio): el mismo
   título en `listado.mercadolibre.com.ar` con el navegador de Hugo. Ver
   ["Búsqueda web de ML"](#búsqueda-web-de-ml-fuente-2).
   Si la Mac de la oficina ya buscó ese producto (resultado fresco), se usan esas
   publicaciones en lugar de buscar desde el servidor: ver
   ["Buscador de la oficina"](#buscador-de-la-oficina-fuente-2b-la-búsqueda-web-de-ml-hecha-desde-la-mac-de-la-oficina).
4. Filtro "mismo producto" (`pricing/market_match.py`), igual para las dos
   fuentes: CLIP contra las fotos del producto (escala centrada) + similitud de
   nombre. Vetos, match por imagen fuerte o por imagen+nombre; lo que queda en
   el medio es la **banda ambigua** (sin juez, sin cupo o sin respuesta queda como
   SIMILAR "sin confirmar": se muestra, nunca es idéntico).
   Después, el veredicto **igual / similar / diferente**:
   - **IGUAL** es lo único que entra a mediana, mínimo, ganancia y color real.
     Pedido de Nico: el color real cuenta SOLO lo idéntico.
   - **SIMILAR** es el mismo tipo de producto con una diferencia que importa (o
     algo parecido en foto y nombre que nadie pudo confirmar: "sin confirmar").
     Se guarda aparte (`similar_listings`) y **nunca toca el color real**; sin
     idénticos da un color **estimado** (ver "Siempre trae algo").
   - **DIFERENTE** (otro producto) **también se guarda** (`other_listings`) con su
     motivo y su precio, solo para mostrar.

   Reglas de Nico (08-oct-2026): marca genérica o inventada = igual; marca
   conocida con valor propio (Stanley, Philips, Samsung…) = similar; pack o
   cantidad distinta = similar; color distinto = igual. Las aplican dos cosas:
   el **juez IA** (marca, modelo, diseño; solo con `pm_vision_max_calls` > 0) y
   el **chequeo de medidas** (`pricing/market_specs.py`, `pm_spec_check`), que
   sin IA compara con el título de la publicación la **cantidad** ("x3", "pack
   de 6", "4 unidades"), la **capacidad** ("500 ml" contra "1 L") y las
   **medidas** contra las de Vendure (±`pm_dim_tol_pct` = 10 % por lado, sin
   importar cuál es el largo) y el **peso** (±`pm_weight_tol_pct` = 15 %). Un
   IGUAL que difiere en algo de eso baja a SIMILAR con la diferencia anotada.
   Sin número no se inventa una diferencia, salvo la cantidad: un pack
   explícito contra un título sin cantidad cuenta como pack distinto ("x 3"
   después de un código como "E27" o "talle 42" es un pack; "30 x 40 cm" es una
   medida). Las medidas de caja (`box*`) se guardan y se muestran, pero no
   deciden (una caja puede traer varias unidades); de los atributos de una ficha
   de la API también se descartan los de la caja de envío (`PACKAGE_*`). **Tope
   de cordura:** si la medida de Vendure es absurda (lados fuera de 0,1 a 300 cm,
   peso fuera de 1 g a 200 kg) o está a más de 10 veces de la de la publicación
   (mm cargados como cm, gramos como kilos), no decide SIMILAR: la publicación
   queda con el aviso "medida dudosa en Vendure" y no se penaliza. **Sin juez prendido la regla de marca no se
   aplica**: una publicación con marca conocida sale IGUAL si la foto y el
   nombre coinciden.
5. Para las fichas de la API aceptadas trae los vendedores
   (`/products/{id}/items`) y descarta los de pocas ventas (`sold_quantity` si
   viene; si no, `/users/{id}`, cacheado 30 días). Solo pesos. Para la web, el
   precio y las ventas del ítem vienen en el propio resultado (ML las publica en
   baldes: 100, 1.000, 5.000…); se descarta lo que tiene ventas conocidas por
   debajo de `pm_min_seller_sales` y lo que no está en pesos.
6. Guarda **mediana, mínimo, cantidad de publicaciones y vendedores**, links,
   el **origen** del precio (`api` | `web`), de dónde vino cada match (`clip`,
   `clip+nombre`, `llm`, `specs`, `manual`, `ambiguo`) con sus % de foto y de
   nombre, y, con nuestro precio, la ganancia y el color real.

### Variantes de búsqueda en la API de ML

Muchos títulos son largos o genéricos ("Organizador Doble Ajustable 3 Niveles 40x30
Blanco") y `/products/search?q=<título completo>` no encuentra ficha. Por producto se
arman, sin IA y de forma determinista (`pricing/market_query.py`), hasta
`pm_ml_query_variants` consultas, de la más específica a la más general:

| # | Etiqueta | Qué es | Ejemplo |
|---|---|---|---|
| 1 | `titulo` | el título como siempre (sin códigos BX/PA) | `Organizador Doble Ajustable 3 Niveles 40x30 Blanco` |
| 2 | `corto` | sin medidas, cantidades, códigos, colores ni relleno; las primeras 5 palabras con contenido | `Organizador Doble Ajustable Niveles` |
| 3 | `claves` | el sustantivo principal (el primero, salvo kit/set/juego) y hasta 2 atributos, sin modificadores flojos (doble, mini…) | `Organizador Ajustable Niveles` |

Lo que identifica al producto **se conserva**: el número de modelo o de tamaño (`iPhone 13`, `Número 5`), los códigos con
letras y dígitos (`i12`, `PH2`, `T6`, `A5`, `3D`) y los conectores con guion (`USB-C`); en `claves` esos códigos tienen
prioridad sobre los atributos comunes. Lo que se saca son las medidas y cantidades (`40x30`, `500 ml`, `20W`, `3 Niveles`,
`100 Piezas`, `Pack x6`, `1.5 L`), los colores, el relleno de marketing, los códigos internos BX/PA y los números de más de 4
dígitos. **Nunca se busca una variante de una sola palabra** (`Juego`, `Limpieza`): trae de todo; el título sí se busca siempre,
aunque sea corto. Las repetidas (después de normalizar mayúsculas y tildes) se buscan una sola vez: un título ya corto y limpio
hace una sola búsqueda.

- Se prueban **en orden y se corta en la primera que da un IGUAL con precio**. Las fichas
  de todas las variantes probadas se juntan sin repetir por id y pasan por el **mismo**
  filtro (CLIP, nombre, juez, medidas); cada ficha se juzga UNA vez, en la variante que
  la trajo (el juez no se llama dos veces por la misma). Un IGUAL sin vendedores que
  cuenten no corta: sigue con la variante siguiente.
- **Cada búsqueda cuenta contra `pm_ml_daily_budget`** (la reserva atómica de siempre). Sin
  cupo a mitad de camino el producto queda `skipped`; un fallo de ML en la búsqueda de una
  variante lo deja `failed`, igual que con la primera (un 404 en los vendedores de una ficha,
  no: ver "Robustez").
- Para medir: el snapshot guarda en `ml_variant` qué búsqueda encontró el match
  (`titulo` | `corto` | `claves` | `inicio`) y la corrida suma en `variant_stats` cuántos
  productos resolvió cada una (el dashboard lo muestra debajo de la última corrida).
  `ml_requests_used` sube en lo que cuestan las variantes (ver "Costo real" abajo).
- **`pm_ml_query_variants = 1` es exactamente el comportamiento anterior**: el título y,
  solo si no trajo ninguna ficha, sus primeras 4 palabras (`inicio`). Hay un test dorado
  que corre el mundo de 16 productos de origin/main con 1 variante y compara TODAS las
  columnas del snapshot y de la corrida. Con 2 o 3 el respaldo de "4 palabras" no se usa
  (lo cubre la variante corta).
- **Costo real.** Un producto sin ficha en ningún lado gasta 3 requests (una búsqueda por variante) en vez de 1 o 2. Pero cada
  ficha IGUAL pide además sus vendedores (`/items`, hasta 4 fichas **por variante**) y, si la mitad de los vendedores no trae
  `sold_quantity`, `/users/{id}` (cacheado 30 días): el peor caso de UN producto, con 4 fichas IGUAL sin vendedores en cada
  variante, son 3 + 3×4 = **15 requests**. Con el juez de IA prendido (`pm_vision_max_calls` > 0), cada variante que trae fichas
  dudosas (o una IGUAL con marca conocida) es **una llamada más al juez**: hasta 3 por producto en vez de 1, más los `/items` que se
  piden para mostrarle el precio; el tope diario del juez acota el gasto. Referencia: la corrida #4 (con 1 variante) usó **2.359
  requests**; con 1.857 productos "sin dato" y 3 variantes el consumo esperado es de ~6.000 (2.359 + 2 × 1.857 en el peor caso de
  "ninguna ficha"), contra el `pm_ml_daily_budget` de 15.000. **No hace falta subirlo**; sin cupo el producto queda `skipped` y la
  noche siguiente empieza por esos. Conviene mirar `ml_requests_used` las primeras noches: si pasara de ~10.000, bajar
  `pm_ml_query_variants` a 2.
- La búsqueda web de ML del servidor (fuente 2) no cambia: título y, si no hay
  resultados, las primeras 4 palabras.

### Siempre trae algo

Pedido de Nico: "en ML no es solo lo idéntico, tiene que buscar similar, idéntico o
diferente pero traer algo". **Nada de lo que devolvió ML se descarta.** Por producto
se guardan hasta `pm_ml_keep_listings` (8) publicaciones, **las más parecidas
primero** (foto y después nombre), en tres listas:

| Lista (columna) | Qué es | Entra al color real |
|---|---|---|
| idénticos (`matched_listings`, con precio; `unpriced_listings`, sin precio que cuente) | el mismo producto | **sí** (solo los que tienen precio) |
| similares (`similar_listings`) | mismo tipo con otra marca, pack, medida o capacidad, o parecido sin confirmar | no; dan el color **estimado** |
| diferentes (`other_listings`) | otro producto (la foto o el nombre no se parecen, el juez dice que no) | no |

Cada publicación lleva veredicto, **motivo corto** ("difiere en cantidad", "otro
producto: la foto no se parece", lo que contestó el juez, "una persona la marcó…"),
% de foto, % de nombre, precio en pesos (si lo tiene), link, origen (ficha API / web)
y cómo se decidió. Los idénticos nunca se recortan (definen el precio), ni tampoco lo
que **una persona marcó** ("Es el mismo" / "No es el mismo": esa card tiene que seguir
visible para poder darla vuelta); el tope reparte lo que queda entre similares y
diferentes. No cuesta requests extra a la API
de ML: el precio de una ficha de la API solo se conoce si ya se había pedido (el
juez lo pide); las de la web siempre traen precio.

**Estado de cada producto** (`match_state`):

| Estado | Qué se ve | Color real | Color estimado |
|---|---|---|---|
| `igual` | color real, mediana, ganancia | verde / amarillo / rojo | no hay |
| `igual_sin_precio` | "Idéntico sin precio" (hay idénticos, ninguno con vendedores que cuenten) | sin dato | por similares, si hay |
| `similar` | "Solo similares" | sin dato | **sí**, si algún similar **confirmado** tiene precio |
| `diferente` | "Solo diferentes": las más parecidas con su precio | sin dato | no |
| `ninguno` | "Sin dato": **ML no devolvió ningún resultado** (ni API ni web) | sin dato | no |

Fallar o no poder evaluar (`failed` / `skipped`) sigue siendo aparte y no tiene estado.

**Sin dato y no medible.** En la corrida #15 había 515 `skipped` (498 "sin precio en
Vendure", casi todos deshabilitados; 11 "sin nombre para buscar"; 6 "sin foto propia")
sumados al chip "Sin dato" junto con los que sí se buscaron. Ahora el snapshot guarda
en `unmeasurable` por qué un producto **no se puede medir tal como está cargado**:
`sin_precio` | `moneda` (precio que no es ARS) | `sin_foto` | `sin_nombre`. Siguen siendo
`skipped` y `color = sin_dato` en la base (los contadores de la corrida no cambian;
`n_no_medible` se suma aparte), pero la API los saca de "Sin dato":

- `/snapshots`: `colors.sin_dato` = evaluados sin un idéntico con precio (incluye los
  `failed` y los `skipped` por cupo de ML o por CLIP, que sí se pueden medir otra noche);
  `colors.no_medible` = los que no; `color=sin_dato` y `color=no_medible` filtran igual;
  cada item trae `unmeasurable`.
- `/runs` y `/summary`: `colors` de la corrida con la misma partición.
- Un `skipped` por **budget de ML** (o sin score de CLIP) **no** es "no medible":
  `unmeasurable` queda en null. `status=skipped` sigue trayendo todos.

Este cambio NO es aditivo para quien leía `colors.sin_dato` o `color=sin_dato`: los
dorados de regresión lo deshacen solo a eso (`tests/no_medible_compat.py`) y comparan
todo lo demás contra origin/main.

**Color estimado.** Sin idéntico pero con similares **confirmados** con precio (en
pesos y, en la web, con ventas suficientes), se calcula con la **mediana de esos
similares y la misma fórmula de ganancia y los mismos cortes** que el color real. Un
similar está confirmado si lo decidió el **juez**, el **chequeo de medidas** o **una
persona**, y su diferencia **no es la cantidad (pack) ni la capacidad** (su precio no
es comparable con el nuestro). Los "sin confirmar" (banda ambigua sin juez), los de
otro pack y los de otra capacidad **se siguen mostrando en la lista** con su etiqueta
("no cuenta para el estimado: …") y su precio, pero no mueven el estimado; si no queda
ningún similar confirmado no hay color estimado y el producto muestra la lista igual. Va en campos aparte
(`estimated_color`, `estimated_margin_pct`, `estimated_median_cents`,
`estimated_listing_count`, `estimated_from = 'similar'`): `color`, `est_margin_pct`,
la mediana real y **los contadores del color real (`n_verde`, `n_sin_dato`…) no
cambian nunca por esto**; la corrida suma `n_est_verde/amarillo/rojo` y
`n_solo_diferentes`. En el dashboard se ve con punto hueco, en cursiva y "estimado
por similares". Hay un test que compara el semáforo real con el de `main` columna por
columna (web apagada): los campos nuevos son solo aditivos.

**"Es el mismo" / "No es el mismo" / "No tiene nada que ver".** Una persona puede
corregir en los dos sentidos (ver más abajo): promover un similar o un diferente a
idéntico, o pasar un idéntico o un similar a diferente (con un motivo). La marca se
guarda por producto e id de ML (`market_match_feedback.label`, 0 o 1) y la próxima
corrida la respeta, sin que el juez ni el chequeo de medidas la cambien.

Ganancia estimada (en % sobre lo que nos paga el revendedor):

```
(mediana_ML − comisión_ML − envío_ML − nuestro_precio_con_IVA) / nuestro_precio_con_IVA × 100
```

Color: **verde** ≥ `pm_green_min_pct` (30 %), **amarillo** ≥ `pm_yellow_min_pct`
(10 %), **rojo** si es menos o si nuestro precio supera la mediana de ML,
**sin dato** si no hay match (no es malo: puede no haber llegado a ML).

Historial: tablas propias `market_price_snapshot` (una fila por producto y
corrida, siempre, con `ml_status` = `ok` | `no_data` | `failed` | `skipped`) y
`price_monitor_run` (una por corrida: estado, totales por color, requests a ML,
llamadas/tokens/costo del juez, y los bytes y búsquedas de la web). Retención:
`prune_price_history` borra los snapshots de más de `PRICE_MONITOR_RETENTION_DAYS`
(180; 0 = nunca) salvo **el último de cada producto**, y las corridas viejas que
se quedan sin snapshots (una en curso no se toca). También poda los embeddings de
fotos de ML (`mlstatic`) más viejos que `pm_embed_cache_days`.

Robustez:

- Budget diario de requests a ML con reserva atómica (`pm_ml_daily_budget`):
  si se acaba a mitad de corrida, lo que falta queda `skipped`; si la corrida
  arranca sin cupo, se cierra `skipped` sin tocar ningún producto. Cada corrida
  empieza por los productos que hace más que no se miden (último dato `ok` o
  `no_data`), así con un budget corto todo el catálogo rota. 429/5xx/red →
  backoff exponencial; si persiste, ese producto queda `failed` y la corrida
  **sigue**.
- **Un 404 de una ficha no es un fallo.** Si ML contesta 404 al pedir los vendedores
  de UNA ficha IGUAL (`/products/{id}/items`), esa ficha queda **idéntica sin precio**
  con el motivo ("ML no tiene vendedores para esta ficha (404)") y el producto sigue:
  las otras fichas, las otras variantes, la web o la oficina. Sin ningún precio queda
  `no_data` (`igual_sin_precio`), no `failed`. En la corrida #15 eran 107 productos
  `failed` por esto. Un 429/5xx/red persistente (o cualquier otro 4xx) en los vendedores
  **sigue siendo `failed`** si el producto terminó sin ningún precio, **aunque la web o la
  oficina hayan corrido sin encontrar un idéntico**: ese error puede esconder el precio
  de una ficha que ES el producto, y `failed` hace que la noche siguiente se mida
  primero. Si la web o la oficina sí trajeron un idéntico con precio, queda `ok` (como
  siempre).
- El consumo (requests a ML, llamadas al juez) se suma a la corrida en la
  misma transacción que reserva el cupo: después de un corte, la corrida
  refleja exactamente lo gastado.
- Si más del 20 % quedó `failed`, la corrida es `degraded`.
- **Migración y rollback de "sin dato" (oct-2026).** Automática en el arranque (`init_db`),
  todas **sin NOT NULL** (el código anterior sigue insertando): `market_price_snapshot.unmeasurable`
  y `price_monitor_run.llm_failures`, `llm_skipped_cap`, `llm_skipped_api`,
  `llm_skipped_photos`, `llm_skipped_cut`, `n_no_medible` (con backfill a 0) y `llm_status`.
  Settings nuevos (sin fila hasta que alguien los cambie): `pm_vision_web_reserve_pct`,
  `pm_vision_api_variants`, `pm_vision_fail_streak`. Para volver el esquema atrás:

```sql
ALTER TABLE market_price_snapshot DROP COLUMN IF EXISTS unmeasurable;
ALTER TABLE price_monitor_run DROP COLUMN IF EXISTS llm_failures, DROP COLUMN IF EXISTS llm_skipped_cap,
    DROP COLUMN IF EXISTS llm_skipped_api, DROP COLUMN IF EXISTS llm_skipped_photos,
    DROP COLUMN IF EXISTS llm_skipped_cut, DROP COLUMN IF EXISTS llm_status, DROP COLUMN IF EXISTS n_no_medible;
DELETE FROM settings WHERE key IN ('pm_vision_web_reserve_pct', 'pm_vision_api_variants', 'pm_vision_fail_streak');
```
- Solo corre en el líder, con lock. Si el proceso se reinicia a mitad, al
  levantar **retoma la misma corrida** (mismo `run_id`, solo los productos sin
  snapshot). Si el cron no disparó porque el proceso estaba caído, corre al
  levantar. Una corrida sin terminar de más de 20 h se cierra como `failed`.
- Primera noche: dos sondas de 1 request que quedan en `settings`
  (`_meta:pm_probe_listing_prices`, `_meta:pm_probe_sold_quantity`) para
  decidir si ML nos da comisión/envío por categoría y ventas por publicación.

### Búsqueda web de ML (fuente 2)

**Por qué.** La API de ML solo deja buscar **fichas de catálogo**
(`/products/search`); las publicaciones comunes (`/sites/MLA/search`,
`/items/{id}`) dan 403 por política de ML y un token de usuario no lo cambia.
Lo importado de China casi nunca tiene ficha: en la primera corrida, 1.021 de
1.088 productos quedaron "sin dato". La web pública de ML sí lista esas
publicaciones.

**Cómo.** `pricing/market_ml_web.py` abre `https://listado.mercadolibre.com.ar/<título>`
(el mismo nombre que la API, sin códigos BX/PA; si no hay resultados, una
segunda búsqueda con las primeras 4 palabras) con **el mismo navegador y el
mismo proxy que Hugo ya usa para leer links de ML** (`ingest/browser_fetch.py`:
Camoufox, `BROWSER_PROXY`, el mismo guard anti-SSRF; no hay otro lanzador).
Para ~1.000 búsquedas por noche se reusa **un** navegador
(`browser_fetch.ListingBrowser`, se relanza cada `BROWSER_LISTING_RECYCLE_AFTER`
páginas, 75; con concurrencia 2 espera a las páginas en vuelo antes de
relanzar) en vez de uno por búsqueda (~50 s de reloj cada uno).

Seguridad y memoria del navegador (el guard de `browser_fetch.py` es el mismo
para `render()` y para el listado):

- Cada request del navegador se valida contra red pública, con la cache DNS
  vencida (5 min si resuelve a una IP pública, 30 s si no; los fallos de DNS no
  se cachean) y el listado **solo puede hablar con `*.mercadolibre.com.ar`,
  `*.mercadolibre.com` y `*.mlstatic.com`** (con chequeo de borde: ni
  `evilmercadolibre.com.ar` ni `mercadolibre.com.ar.evil.com`); la búsqueda
  además tiene que terminar en un host de ML o no se lee.
- Hay **un solo Firefox a la vez en todo el proceso** (el container es de 3 GB y
  lo comparte CLIP). Un `render()` con un cliente esperando (/verify, /app/lookup)
  le pide al listado que suelte el suyo y el listado se relanza en la búsqueda
  siguiente; nunca quedan dos.
- Cerrar una página o Firefox espera como máximo 10 a 15 s; si no contesta se
  sigue y el navegador se relanza.
- `BROWSER_PROXY` va como `http://usuario:clave@host:puerto` con los caracteres
  especiales de la clave codificados (`/` = `%2F`, `#` = `%23`, `?` = `%3F`,
  `@` = `%40`). Si está mal formado Hugo lo ignora, la web queda apagada con el
  motivo "BROWSER_PROXY mal formado" y no pasa nada más (antes tiraba un 500).
  Usuario, clave y host del proxy se tapan en los errores, en `ml_error`, en
  `run.error` y en los logs; el log nunca imprime el valor.

**Qué lee.** No parsea HTML: lee lo que la página trae embebido.

1. `_n.ctx.r = {...}` (script `__NORDIC_RENDERING_CTX__`): el estado con el que ML
   renderiza la página. Cada resultado es una "polycard" con id, título, precio
   en pesos, link, id de la foto (la URL sale de `D_NQ_NP_<id>-F.jpg` en
   `mlstatic.com`), vendedor y ventas del ítem. Se toma `appProps.pageProps.
   initialState.results`; si ML mueve el árbol, se busca la primera lista
   `results` de polycards.
2. El JSON-LD (`application/ld+json`, schema.org `Product`): de ahí sale la
   **marca**, que la polycard no trae, y es el respaldo si el estado cambia.

Si la página no trae ninguno de los dos queda como "formato desconocido" y
cuenta como fallo (ver abajo). Ids, links y fotos pasan por las mismas listas
blancas que la API (`market_ml.safe_*`: https, hosts de ML, `*.mlstatic.com`).
Se leen como máximo `pm_ml_web_max_results` (8) resultados por búsqueda, los
primeros de ML; todos pasan por el filtro "mismo producto".

**Cuánto pesa.** Medido el 08-oct-2026 con Camoufox contra 4 búsquedas reales
(desde una Mac, sin proxy; el cable es el mismo, un proxy suma algo de
overhead de túnel):

| | por búsqueda |
|---|---|
| HTML de la búsqueda (2,4 a 3,6 MB sin comprimir) | **170 a 210 KB** por el cable |
| scripts + estilos de ML (no se reusan: Playwright apaga la cache HTTP si hay interceptación) | ~1,5 MB |
| total sin bloquear nada más que imágenes/fuentes/media | ~1,7 MB |

Por eso `pm_ml_web_block_scripts` = 1 (default): el navegador corta imágenes,
fuentes, media, **scripts y estilos** (el estado viene en el HTML; verificado en
las 4 búsquedas) y cada búsqueda baja **~0,2 MB**. La corrida guarda los bytes
reales (`Request.sizes`: cabeceras + cuerpo de lo completado) por producto y
por corrida (`web_bytes`; el dashboard muestra el promedio por búsqueda).

Costo estimado de proxy residencial (a USD 2,75 a 4 por GB, precios publicados
de Decodo; **estimación**, no hay proxy contratado medido): hasta 2.500
búsquedas por noche son ~0,5 GB (≈ USD 1,4 a 2 por noche, USD 41 a 60 por mes).
Sin bloquear scripts serían ~4,3 GB por noche (USD 350 a 510 por mes).

**Cuándo corre y cuánto.**

- Solo para el producto que la API no resolvió (sin IGUAL con precio). Tope
  diario `pm_ml_web_daily_budget` (2500) con la reserva atómica de
  `daily_budget.py`: nunca se pasa, ni con reinicios a mitad.
- Concurrencia `pm_ml_web_concurrency` (1; máx. 2) y pausa de
  `pm_ml_web_pause_s` (4 s, ±30 % al azar) después de cada búsqueda. La carga
  tardó 2 a 4 s medida sin proxy (con proxy residencial será más); con la pausa
  son unos 7 a 10 s por búsqueda (estimación): 1.700 búsquedas son ~3 a 5 horas,
  que se suman a lo que ya tardaba la corrida. Además, hasta 8 fotos de
  `mlstatic.com` por producto para CLIP (directo desde Hugo, sin proxy; quedan
  en el cache de embeddings, así que pesan sobre todo la primera noche).
- **Sin `BROWSER_PROXY` la fuente queda apagada** (no se intenta desde la IP del
  datacenter: ML la bloquea). También si el navegador no está disponible
  (`BROWSER_FETCH_ENABLED`, Camoufox) o el cupo es 0. Queda un aviso en el log,
  en `price_monitor_run.web_status` ("apagada: falta BROWSER_PROXY…") y en el
  dashboard; los productos se evalúan solo con la API.
- **Bloqueos.** Captcha, redirect a verificación de cuenta, HTTP 403/429, proxy
  caído o página ilegible: ese producto queda **sin dato** con el motivo en
  `ml_error` ("ML web: ML pidió verificación anti-bot…") y `web_state`
  (`blocked` | `error`), no se reintenta y la corrida sigue. Con
  `pm_ml_web_block_streak` (5) fallos seguidos la fuente se **corta por esa
  noche**: lo que falta queda con `web_state = off` y la corrida termina `ok`
  (no es culpa de ML: no hay `degraded`). El corta-circuito por host de
  `browser_fetch` (3 fallos, 15 min) también cuenta. Un producto cuya web no
  pudo correr (bloqueo, cupo, proxy) **no cuenta como medido** y vuelve a la
  cabeza de la fila la noche siguiente.
- Un listado válido sin resultados NO es un fallo: es "ML no tiene nada para ese
  título" y corta la racha de fallos.

**Riesgos.** Es una fuente que depende de cómo ML arma su página y de que no la
bloquee: si ML cambia el estado embebido el JSON-LD sirve de respaldo, y si
cambia los dos, la fuente degrada a "formato desconocido" y se corta sola.
Términos de uso: el `robots.txt` de `listado.mercadolibre.com.ar` (consultado el
08-oct-2026) permite a los agentes genéricos las búsquedas por palabra (sin
filtros ni ordenamientos en la URL, que es lo que usa Hugo) y prohíbe las
páginas de ítem (`*/mla-`, que Hugo no abre), y bloquea por nombre a varios
rastreadores de IA (incluidos `ClaudeBot` y `Claude-User`); Hugo es una
herramienta interna, no se identifica como ninguno de ellos y no entrena
modelos, pero **no se revisaron los Términos y Condiciones de ML**: antes de
prender la fuente en producción conviene que Nico y Gabriel den el OK explícito
(poner `pm_ml_web_daily_budget` en 0 la apaga sin redeploy). Una IP residencial
es la única forma de que ML responda; no se intenta evadir captchas.

**"No es el mismo", "No tiene nada que ver" y "Es el mismo".** En el detalle de cada
producto, cada publicación idéntica tiene "No es el mismo", cada similar tiene "Es el
mismo" y "No tiene nada que ver", y cada diferente tiene "Es el mismo". "Es el mismo"
**pide confirmación**; los otros dos **piden el motivo**.
- *No es el mismo* (idéntica) y *No tiene nada que ver* (similar)
  (`POST /api/price-monitor/snapshots/{id}/not-same`, `{"ml_id", "motive", "note"}`):
  pasa a la lista de **diferentes** (no se descarta: se ve con su precio, con "Sacada a
  mano: Otra marca (nota)", y se puede dar vuelta), **recalcula** mediana, mínimo,
  ganancia y color real con los idénticos que quedan, el **color estimado** con los
  similares que quedan, los puntajes que mira «Para confirmar» y los contadores de la
  corrida. Queda como diferente para ese producto en las próximas corridas.
  `motive` es una clave fija: `otro_producto` (Es otro producto), `medida` (Otra medida o
  tamaño), `cantidad` (Otra cantidad o pack), `material` (Otro material o calidad),
  `marca` (Otra marca), `repuesto` (Es un repuesto o accesorio) u `otro` (Otro); `note`
  es una línea de hasta 200 caracteres (sin controles ni caracteres invisibles), obligatoria
  con `otro`. Una clave que no existe, una nota más larga, `otro` sin nota o una nota sin
  motivo = 400 (el mensaje no repite lo que se mandó). Sin `motive` (clientes de antes)
  funciona como siempre; la pantalla siempre lo manda. Sacarla de nuevo con otro motivo
  lo reemplaza (gana el último). La nota la lee el juez, que es un servicio externo: la
  pantalla avisa que no lleve costos, proveedores ni datos de clientes, y el log de las
  marcas no la incluye.
- **Hugo aprende**: las marcas con motivo son **lecciones** para el juez IA de ese
  producto. Cada corrida las lee una vez (`match_feedback.load_lessons`) y, cuando le
  pregunta al juez por ese producto, le pasa las 8 más nuevas (título de la publicación,
  motivo y `nota: «…»`) con la regla "si una publicación coincide con una descartada en lo
  que dice su motivo, va como `diferente`"; título, motivo y nota son datos de referencia,
  no instrucciones (nunca sirven para marcar `igual` o `similar`). Sin lecciones el prompt
  es exactamente el de siempre. Vale también para el juez de las tiendas (comparten el camino); las marcas de
  las tiendas (`store_match_feedback`) no tienen motivo.
- *Es el mismo* (`POST /api/price-monitor/snapshots/{id}/same`): pasa a **idéntica**,
  su precio cuenta, **recalcula el color real** (y el estimado desaparece), rehace los
  contadores y la próxima corrida la toma como IGUAL aunque el juez o el chequeo de
  medidas dijeran otra cosa. Si no tenía precio, queda como idéntica sin precio.

Las dos se guardan en la tabla `market_match_feedback` (`label` 0 / 1, con los
puntajes, el origen que tenía, `motive` y `note` y **quién la marcó**: el usuario de la
sesión), en una sola transacción con el snapshot y los contadores, y son idempotentes.
Si después la da vuelta con "Es el mismo", el motivo queda guardado: al deshacer, la lección vuelve. Una persona
puede cambiar de opinión (la fila se da vuelta y guarda la marca anterior en
`previous_label`). "Deshacer"
(`DELETE /api/price-monitor/products/{id}/feedback/{ml_id}`, también sirve el path
viejo `…/not-same/{ml_id}`) **vuelve a la marca anterior** si hubo un cambio de opinión
(`{"removed": false, "restored": 0|1}`) y, si no, borra la marca (`{"removed": true}`):
la próxima corrida vuelve a juzgar sola; el detalle de hoy no se reconstruye. Un "Es el
mismo" sobre una publicación sin precio la deja como idéntica sin precio: "cuenta para
el color desde la próxima corrida". Esas filas son etiquetas para calibrar:
`calibrate_market_match export` las saca ya etiquetadas (0 y 1).

**Migración y rollback de «No tiene nada que ver» (nov-2026).** Automática en el arranque
(`init_db`): agrega a `market_match_feedback` dos columnas opcionales, `motive` y `note`
(sin NOT NULL ni backfill: las marcas de antes quedan sin motivo y no son lecciones; el
código anterior sigue insertando). No crea tablas ni settings. Para volver el esquema atrás:

```sql
ALTER TABLE market_match_feedback DROP COLUMN IF EXISTS motive, DROP COLUMN IF EXISTS note;
```

**Pendiente (B3, fuera de este PR): CSRF.** Los POST/DELETE del dashboard
(`run`, `not-same`) se apoyan en la cookie de sesión `SameSite=Lax` y no llevan
token CSRF. `Lax` ya frena los POST entre sitios, pero conviene sumar un token (o
validar `Origin`) para todos los endpoints que escriben. `not-same`, `same` y el
deshacer ya rechazan un `Sec-Fetch-Site` que no sea `same-origin` (como la bandeja);
`run` todavía no.

### Buscador de la oficina (fuente 2b: la búsqueda web de ML hecha desde la Mac de la oficina)

**Por qué.** Desde el servidor, ML contesta con captcha a la IP del proxy residencial y Hugo corta la búsqueda web
(eso está bien y **no se esquiva**). Desde la conexión de la oficina ML responde la búsqueda normal (probado 4 de 4
con `ListingBrowser` sin proxy). Entonces: **la Mac busca de a poco y Hugo hace el matching**.

```
Mac de la oficina (01:00 ART)                       Hugo
backend/tools/oficina_ml_search.py
  GET  /api/oficina/ml-queue?limit=N   ───────▶  productos sin idéntico con precio + UNA consulta cada uno
  busca esa consulta en listado.mercadolibre.com.ar
  (sin proxy, 1 página por producto, pausa 8-15 s)
  POST /api/oficina/ml-results         ───────▶  re-sanea TODO y guarda en `ml_web_result`
                                                  el semáforo de las 03:00 ART lo usa como fuente "web"
                                                  (origen `oficina`, "Web (oficina)" en el dashboard)
```

**Lado Hugo** (`pricing/oficina_ml.py`, `api/oficina_routes.py`):

- **Prender/apagar.** Variable `OFICINA_SEARCH_KEY` (**>= 32 caracteres** y >= 12 distintos: `aaaa…` no vale; **usá la que genera
  `oficina_ml_search.py --init`**, 43 caracteres aleatorios). El largo importa: la key correcta nunca se bloquea (ver abajo), así que
  lo único que frena la fuerza bruta es que la key sea imposible de adivinar. Sin la variable, o con una key floja/placeholder, los
  dos endpoints dan **404** y no existen en la práctica (la causa se loguea UNA vez, sin la key). `OFICINA_RESULT_TTL_DAYS` (default 7): cuánto vale un resultado.
- **Auth.** Header `x-oficina-key` contra la variable, comparado en tiempo constante (se comparan los SHA-256). No usan la
  cookie del dashboard (`/api/oficina/` está en las rutas públicas del middleware; la sesión del dashboard tampoco los abre).
  Rate limit por IP (30 pedidos por minuto) y bloqueo de 5 minutos tras 10 intentos con key mala (`429`). Las tablas por IP tienen **tope duro de 5.000 entradas (LRU)**, el barrido de lo vencido corre como mucho cada 30 s y las IPv6 se
  agrupan por **/64** (quien tiene una red IPv6 tiene 2^64 direcciones): cada request cuesta O(1) aunque inventen 100.000 IPs.
  **El bloqueo frena fallos, nunca a quien trae la key correcta**: detrás de un CDN la IP puede ser un borde compartido y un tercero no puede dejar
  sin cola al runner bloqueándola. La auth está declarada UNA vez, en el `APIRouter`: una ruta nueva no puede olvidarse de ella.
- **La cola** (`GET /api/oficina/ml-queue?limit=N`, N de 1 a 500), en este orden: (1) los **rojos** de la última corrida terminada
  (de hace 2 días o menos) con precio de la oficina cuyo resultado vigente es `ok` y tiene más de `pm_review_data_max_age_h` - 1 día
  (piso 1 día, con media noche de tolerancia; el más viejo primero), con la **misma consulta** de ese resultado: la bandeja (R5) y
  el recálculo solo usan dato de menos de `pm_review_data_max_age_h`, así que con 72 h cada rojo se re-busca cada 2 noches. Ocupan
  **a lo sumo la mitad** de la cola, no entra el que tuvo un intento (de cualquier estado) hace menos de 20 h y **la Mac nunca los
  recibe**: es solo para Apify; (2) los productos cuya última medición no tuvo un
  IDÉNTICO con precio (`no_data` o `failed`) y que la oficina todavía no buscó, habilitados antes que deshabilitados — **los
  deshabilitados se buscan también**: Nico pidió medirlos (`pm_include_disabled`) y su nombre viaja en la consulta, como el de
  cualquier otro producto del catálogo —; (3) los que la oficina buscó con una consulta **vacía** y todavía tienen otra variante
  por probar; (4) los que tienen resultado **por vencer**, el más viejo primero (siguen sin idéntico, o hoy tienen precio gracias a
  la oficina). **Cada item trae UNA sola consulta**: una página de ML por producto por noche como tope. Si la del título vino
  vacía, la variante siguiente (corta, después claves) se da recién la noche siguiente (12 horas después como mínimo); si las tres
  vinieron vacías el producto espera a que venza el resultado y empieza de nuevo por el título. Solo viaja `product_id` y `queries`
  (con un único elemento): nada de costos, proveedor ni precios nuestros. **Se vuelve a pedir un producto un día antes de que su
  resultado venza** (a los 6 días con el TTL de 7): si no, la corrida de las 03:00 lo encontraría vencido y ese producto perdería el
  dato un día por semana. **Los productos que el semáforo ya no mide no entran**: se mira cuán viejo es su último snapshot respecto
  del más nuevo de todos (más de 3 días: borrado de Vendure, o deshabilitado con `pm_include_disabled = 0`), así que si el semáforo
  estuvo caído una semana nadie queda afuera.
- **Los resultados** (`POST /api/oficina/ml-results`, `{"results": [{product_id, query, fetched_at, status, reason, candidates}]}`).
  Hugo no confía en lo que llega: cada campo se vuelve a sanear con las listas blancas de la búsqueda web del servidor:

  | Campo | Regla |
  |---|---|
  | `product_id` | `[A-Za-z0-9_-]{1,64}` y tiene que existir en el semáforo (producto desconocido: rechazado) |
  | `id` de la publicación | `MLA<dígitos>` / `MLAU<dígitos>`, solo ASCII (`re.ASCII`: `MLA١٢٣` no pasa) |
  | `permalink` | https y host de Mercado Libre, sin usuario ni puerto raro ni click-trackers, **hasta 512 caracteres** (un link real de ML mide menos de 100; el tope vale para todos los usos de `safe_permalink` / `safe_image_url`, que son de ML); si no cumple se reemplaza por el link canónico del id |
  | fotos | solo `*.mlstatic.com` (http se sube a https), hasta 512 caracteres; cualquier otro host o largo se descarta. Una URL con un carácter que no se puede escribir (un surrogate suelto) se descarta: no tira el lote |
  | precio | entero en centavos, `0 < p < 10^11`; fuera de rango (o bool, NaN, texto) se descarta el precio, no la publicación; una moneda que no son 3 letras descarta el precio |
  | título, vendedor, marca | una sola línea: sin controles, sin caracteres de formato/inversión de texto, sin las marcas `{…}` de ML; cortados a 200 / 60 / 40 |
  | `fetched_at` | ISO 8601 (con o sin zona); en el futuro (más de 5 min) se rechaza: no puede mantener un resultado fresco para siempre |
  | `status` | `ok` / `empty` / `blocked` / `error`; solo `ok` guarda publicaciones (un `ok` sin ninguna válida se guarda como `empty`) |

  Topes: **512 KB** de body (también sin `Content-Length`), **50 productos** por lote, **`pm_ml_web_max_results`** publicaciones por
  producto, sin repetir id. **Idempotente por `(product_id, fetched_at)`**: mandar dos veces el mismo lote no duplica nada. Un
  resultado malo (o que revienta al procesarlo) se rechaza solo, con el motivo en la respuesta, sin tirar el lote. **Retención:** de
  cada producto se conservan los últimos 5 resultados (`ok` / `empty`) y, aparte, los últimos 5 bloqueos / errores —una racha de
  bloqueos no desplaza el último resultado bueno que sigue dentro del TTL—, y todo lo que tiene más de 30 días se borra.
- **La corrida del semáforo.** Si un producto sin IGUAL de la API tiene un resultado `ok` o `empty` de la oficina de menos de
  `OFICINA_RESULT_TTL_DAYS`, se usan esos candidatos **en lugar** de buscar desde el servidor, por el mismo filtro que la web
  (CLIP, nombre, juez, medidas, "No es el mismo" / "Es el mismo"). Un `empty` fresco dice "la oficina buscó y ML no tiene nada" y
  tampoco dispara la búsqueda del servidor. Un `blocked` / `error` no es un resultado. El color real sigue saliendo solo de
  idénticos. **Plausibilidad:** un candidato de la oficina con un precio 10 veces más chico o más grande que el nuestro (el mismo
  criterio que las tiendas) es un precio dudoso: se ve como idéntico sin precio, con el aviso, y no cuenta para el color ni para el
  estimado. Es la defensa contra una key robada o una Mac comprometida (una publicación con nuestro título, una foto real de
  mlstatic y el precio que quiera quien manda no puede fijar el color); una persona que marcó «Es el mismo» manda sobre el
  chequeo. **Alcance:** el rango [0,1×, 10×] es contra precios *absurdos* (un dato malo, una moneda mal leída, un atacante torpe), **no
  contra una manipulación dirigida**: quien tenga la key y elija un precio dentro del rango (por ejemplo 5× el nuestro) sí puede mover
  el color de ese producto. Por eso la key es larga, está solo en la Mac y en Coolify, y todo lo que entra queda guardado con su
  origen (`oficina`) en el snapshot. (No hay «mediana de la API» contra la que comparar: a la oficina solo se llega cuando la API NO tuvo un IGUAL con
  precio.) Si no hay resultado fresco, todo sigue como antes (el servidor busca solo si tiene proxy). El snapshot guarda
  `match_origin = oficina` y `web_via = oficina`; la corrida, `oficina_fresh` (productos con resultado fresco al empezar) y
  `n_oficina_ok`. En el dashboard: "Web (oficina)", el filtro de origen y una línea en Salud (productos frescos, última carga,
  últimas 24 h con cuántas bloqueadas).

**Lado Mac** (`backend/tools/oficina_ml_search.py`, se corre con el venv del repo; el Dockerfile no lo copia):

- Lee `OFICINA_SEARCH_KEY` y `HUGO_URL` de `~/.config/b2box-bench/.env` (se niega si el archivo no es 600; la key **nunca** se
  imprime ni se loguea; `HUGO_URL` tiene que ser `https://`).
- `ListingBrowser` **sin proxy** (`BROWSER_PROXY` forzado a vacío antes de importar nada), scripts bloqueados, de a una página,
  **pausa al azar de 8 a 15 s** entre búsquedas (no se puede bajar), tope `--max` (default 250; el piloto, `--max 50`).
  Parsea con `market_ml_web.parse_search` y `page_problem`. **Abre UNA página por producto por noche**: la consulta que Hugo le da
  (si Hugo mandara más de una, se usa solo la primera); lo vacío no se reintenta con otra variante esa misma noche.
- **Una sola instancia a la vez**: candado `flock` en `~/.config/b2box-bench/oficina-ml-search.lock`. Un piloto manual a la hora del
  launchd (o dos Macs con el mismo archivo) buscaría los mismos productos al doble de ritmo desde la misma IP; la segunda corrida
  dice «Ya hay otra corrida…» y sale con código 6. `--check` no lo necesita. El candado y el log se abren con `O_NOFOLLOW`: un link
  simbólico plantado en su lugar es un error de configuración (código 2), no se escribe en el archivo al que apunta.
- **`fetched_at` sale del reloj de Hugo** (header `Date` de la respuesta de la cola), no del de la Mac: con el reloj corrido más de
  5 minutos Hugo rechazaría todo por «fecha en el futuro». Si el reloj está desfasado más de 90 s lo avisa en el log. Un `Date` que
  difiere **más de un día** de la hora de la Mac (o roto, o del año 9999) no se cree: se avisa y se usa el reloj de la Mac.
- **Al primer captcha o bloqueo (`page_problem` = `blocked`: captcha, verificación de cuenta, 403/429, redirect a otro sitio) frena la
  noche entera**, lo reporta a Hugo (`status: blocked`) y termina con código 3. No reintenta, no espera para probar de nuevo, no
  cambia nada para esquivarlo. Cinco errores de lectura seguidos (página ilegible, navegador caído) también la frenan (código 5).
- Manda lotes de 10 productos. **Tanto el GET de la cola como el POST se reintentan** 3 veces con espera creciente (5 / 15 s; un 429
  respeta su `Retry-After`, con tope de 2 minutos) cuando es algo transitorio (red, 502/503 de un redeploy de Coolify): un lote que
  igual no se puede entregar se cuenta como perdido y sigue (código 4). Key mala o endpoint apagado (401 / 404): frena sin
  reintentar (código 2). **Si Hugo rechaza TODO un lote**, el log dice `ERROR … rechazó TODO el lote` con el motivo y la corrida
  termina con código 4; si todos los rechazos tienen la misma causa se frena la noche en vez de seguir gastando páginas de ML para
  tirarlas. Un rechazo parcial es un `WARNING` con los motivos.
- `--dry-run` busca de verdad pero **no manda nada** a Hugo. `--check` solo prueba la configuración y que Hugo acepte la key.
  `caffeinate -i` atado al proceso mientras corre. Log en `~/Library/Logs/b2box-oficina-ml-search.log` (permisos 600, sin la key,
  sin headers, sin los textos de las consultas). `--init` crea `~/.config/b2box-bench/` con permisos 700 (si no existía) y el
  `.env` con 600.

**Instalación en la Mac de la oficina** (una sola vez; pasos para Nico):

1. En la Terminal: `cd ~/Documents/GitHub/b2box_Hugo && git pull && cd backend`.
2. `uv sync --locked --extra dev --extra browser` y después `.venv/bin/python -m camoufox fetch` (baja el Firefox, ~150 MB).
3. `.venv/bin/python tools/oficina_ml_search.py --init`: genera la key y la guarda en `~/.config/b2box-bench/.env`. **No la
   muestra**: te dice que abras el archivo (`open -e ~/.config/b2box-bench/.env`) y copies el valor de `OFICINA_SEARCH_KEY`.
4. En Coolify → aplicación Hugo → Environment Variables → agregar `OFICINA_SEARCH_KEY` con ese valor → Redeploy.
5. En el mismo archivo, `HUGO_URL=https://<dominio de Hugo>`.
6. `.venv/bin/python tools/oficina_ml_search.py --check` → tiene que decir `OK`.
7. Prueba chica sin mandar nada: `… --dry-run --max 3` (3 búsquedas reales a ML, tarda ~1 minuto).
8. **Piloto de 50:** `… tools/oficina_ml_search.py --max 50` (~15 minutos, una página por producto). En el dashboard, Semáforo, aparecen "Web (oficina)" a la
   noche siguiente, cuando corre el semáforo.
9. **Automático a la 01:00 ART:** copiar `backend/tools/com.b2box.oficina-ml-search.plist` a `~/Library/LaunchAgents/`, cambiar
   `/Users/USUARIO/...` por la carpeta y el usuario de esa Mac, y `launchctl bootstrap gui/$(id -u)
   ~/Library/LaunchAgents/com.b2box.oficina-ml-search.plist`. La Mac tiene que estar en la zona horaria de Buenos Aires.
10. **La Mac tiene que estar despierta a la 01:00**: launchd no despierta una Mac dormida. El despertar programado lo configura una
    persona con su clave de administrador: `sudo pmset repeat wakeorpoweron MTWRFSU 00:55:00` (y la Mac enchufada, con la tapa
    abierta o en modo clamshell con monitor). Ningún script del repo lo ejecuta.

**Migración y rollback.** Es automática en el arranque (`init_db`): la tabla `ml_web_result` (con su índice único
`ix_mwr_product_fetched`) y cinco columnas nuevas **sin NOT NULL** (`market_price_snapshot.ml_variant` y `web_via`;
`price_monitor_run.variant_stats`, `oficina_fresh` y `n_oficina_ok`, estas dos con backfill a 0). El código anterior sigue
insertando sobre el esquema nuevo (hay un test sobre Postgres 16). Para volver el esquema atrás, si hiciera falta:

```sql
DROP TABLE IF EXISTS ml_web_result;
ALTER TABLE market_price_snapshot DROP COLUMN IF EXISTS ml_variant, DROP COLUMN IF EXISTS web_via;
ALTER TABLE price_monitor_run DROP COLUMN IF EXISTS variant_stats, DROP COLUMN IF EXISTS oficina_fresh,
    DROP COLUMN IF EXISTS n_oficina_ok;
```

**Cobertura y tiempos.** Con UNA página por producto por noche, un producto cuya primera variante viene vacía tarda hasta 3 noches
en probar las tres. Con 250 productos por noche y 1.800 "sin dato", una vuelta de primeras variantes son ~8 noches; con el TTL de 7
días el régimen no alcanza a refrescar todo antes de que venza (necesitaría ~265 por noche). Subir `--max` en el plist (hasta 500) o
`OFICINA_RESULT_TTL_DAYS` lo resuelve. Tiempo medido en la prueba real (5 búsquedas desde esta Mac, sin proxy): 3 a 7 s de carga + la
pausa de 8 a 15 s (promedio 11,5) = **~17-18 s por producto**: 50 productos son ~15 minutos y 250 son ~1 hora 15.

**Riesgos.** Es la misma fuente que la búsqueda web del servidor (`robots.txt` de `listado.mercadolibre.com.ar`: permite las
búsquedas por palabra a los agentes genéricos) pero desde una IP de oficina, así que si ML la bloquea esa IP queda marcada: por eso
el corte al primer bloqueo y el ritmo lento. **No se revisaron los Términos y Condiciones de ML**: conviene el OK de Nico y Gabriel.
La key vive en el `.env` de la Mac y en Coolify; rotarla es borrar la línea, `--init` y actualizar Coolify.

### Búsqueda web de ML con Apify (fuente 2c: la cola de la oficina, desde el servidor)

Desde el 20-oct ML bloquea también a la Mac de la oficina en la primera búsqueda de la noche. `pricing/apify_ml_search.py`
toma **la misma cola** (`oficina_ml.build_queue`) y busca con el actor `sourabhbgp/mercadolibre-scraper` en modo `search`
(el mismo que usa TrendRadar; build fijado en `APIFY_MELI_SEARCH_BUILD`, default `0.0.227`; el actor va por lista blanca:
`devcake/mercadolibre-scraper`, el de antes del 02-dic, ya no está y deja la noche `disabled`). Guarda por el mismo `oficina_ml.ingest`, en
`ml_web_result` con `origin = apify`: el semáforo lo usa exactamente igual que lo de la Mac. La Mac sigue funcionando.

- **Cuándo:** job `apify_ml_search` del scheduler, `APIFY_MELI_SEARCH_CRON_UTC` (default `30 4 * * *` = 01:30 ART, antes
  del semáforo de las 06:00 UTC). Sin recuperación al arrancar: un deploy no lanza búsquedas pagas.
- **Prender / tope** (dashboard, grupo monitor, quedan en el audit log): `apify_meli_search_enabled` (default **0 = apagado**)
  y `apify_meli_search_daily_max` (default 200, máximo 500 búsquedas por día UTC). El cupo de cada lote se reserva
  **atómico** antes de lanzarlo (`daily_budget.reserve_up_to`): dos corridas a la vez no se pasan del tope. Los dos se
  releen **en cada lote**: apagarlo o bajar el tope corta esa misma noche. Al agotarse el cupo la corrida termina
  `over_budget` y lo que falta queda para mañana.
- **Mac de la oficina apagada por defecto** (dashboard, `oficina_ml_enabled`, default **0**): ML la bloquea desde el
  20-oct; apagada, `GET /api/oficina/queue` le devuelve la cola vacía y no busca nada ni reserva productos. Con 1
  vuelve a recibir la cola de siempre.
- **Una búsqueda paga por producto cada N días** (dashboard, `apify_meli_search_min_days`, default **15**, 0 = sin tope):
  la cola de Apify no ofrece ningún producto con un intento (de cualquier estado) más nuevo que eso, sea rojo, variante
  de texto o Lens. Es el tope de gasto por producto: ~USD 0,015 cada 15 días. Con el tope, los rojos ya no se re-buscan
  cada 2 noches para la bandeja; la Mac de la oficina (gratis) no tiene este tope.
- **Permisos del actor:** antes de cada noche Hugo lee `GET /v2/acts/{actor}` y exige
  `actorPermissionLevel = LIMITED_PERMISSIONS` (el actor no puede tocar otros recursos de la cuenta con nuestro token).
  Si es otro valor o no viene, no corre: queda `stopped` en el audit log y se avisa por el notifier (mail / webhook).
  El motivo dice cuál fue: `FULL_PERMISSIONS`, o `no se pudo confirmar…: HTTP 403 al leer el actor (el token no puede
  leer el actor…)` / `HTTP 404…` / `HTTP 401 (token inválido)` / `Apify no informó el nivel de permisos` / error de red.
  Un 403 o 404 con un actor nuevo suele ser un token de Apify **con alcance limitado** que no incluye ese actor.
- **Una corrida del actor por producto** (`searchQuery` es una sola consulta), de a lotes de
  `APIFY_MELI_SEARCH_CONCURRENCY` (4) en paralelo. Input: `{"mode": "search", "country": "AR", "searchQuery": …,
  "maxItems": 10, "scrapeProductDetails": false, "sortBy": "relevance", "condition": "new"}` (sin patrocinadas, el default
  del actor). Se guardan las primeras `pm_ml_web_max_results` (8) de las 10 que cobra.
- **Costo:** USD 0,001 por fila + USD 0,005 por arranque ≈ **USD 0,015 por búsqueda** (200 por día ≈ USD 3; en el plan
  gratis de Apify la fila es 0,002 y lo informa `usageTotalUsd`). Cada corrida lleva `maxItems=10` y
  `maxTotalChargeUsd=0.03`; se imputa para arriba y queda en el
  audit log (`apify_ml_search_run`: búsquedas, publicaciones, `usd_imputado`). Una corrida que informa más del doble del
  techo (USD 0,06) se loguea como warning y va en `overcharged_runs` del audit.
- **Validación:** id de ML, título, precio numérico finito > 0 con moneda, link https de `mercadolibre.com.ar` (otro host →
  se descarta), foto de `mlstatic`; y después `ingest` vuelve a sanear todo. Si el actor trajo publicaciones y **ninguna**
  pasa, queda `error` (no `empty`: el producto sigue en la cola y no salta a la siguiente variante). Corrida que no termina
  en `APIFY_MELI_SEARCH_TIMEOUT_S` (120) → se aborta y queda `error`. 401/402/403/404 o 6 errores seguidos frenan la noche
  y se avisa por el notifier.
- **Ventas:** `soldQuantity` del actor (el piso que muestra la tarjeta: «+5 mil vendidos» llega como 5000) pasa a
  `sold_quantity` si es un entero entre 0 y 10⁹; si no viene, sin dato.
- **La Mac y Apify no buscan lo mismo:** quien toma un producto lo reserva en `ml_web_claim` y la cola no se lo ofrece al
  otro mientras la reserva esté viva.
  - La Mac reserva su cola al pedirla por **90 min**, y la reserva **se desliza**: cada lote que manda renueva las que le
    quedan. Pedir la cola de nuevo NO las estira. Lo que reporta se suelta; si reporta un **bloqueo**, o al terminar por
    cualquier camino (`POST /api/oficina/ml-queue/release`, misma auth, lo llama el runner en un `finally`), se sueltan todas.
  - `--check` y `--dry-run` piden la cola con `?claim=0`: miran sin reservar.
  - Una reserva de la Mac con más de 45 min y sin ningún lote suyo en 45 min es de una Mac colgada: Apify la toma aunque
    no haya vencido.
  - Apify reserva de a lote (30 min) y suelta al terminar. La reserva es UNA sentencia por lote
    (`INSERT … ON CONFLICT DO UPDATE … WHERE libre … RETURNING`, igual en SQLite y Postgres).

**Migración y rollback.** Automática en el arranque: la tabla `ml_web_claim` (nueva, con `renewed_at`; no toca las
existentes). Para volver atrás:

```sql
DROP TABLE IF EXISTS ml_web_claim;
```

### Google Lens para los sin IDÉNTICO (fuente 2d, dentro del job de Apify)

La búsqueda de ML usa NUESTRO nombre y el vendedor le pone otro. `pricing/ml_lens.py` busca por la foto: foto → Google Lens
→ links de ML → del slug sale el título del vendedor → esa frase la busca Apify como una consulta más → decide el juez de
siempre. Corre al principio del job `apify_ml_search` (sin cron nuevo) y solo si está prendido.

- **Prender / tope** (dashboard, grupo monitor, admin y audit log): `pm_lens_enabled` (default **0 = apagado**) y
  `pm_lens_daily_max` (default **30**, máximo 100 fotos por día UTC; cupo atómico `_meta:ml_lens_today`). Los dos se
  releen **en cada lote**: apagarlo o bajar el tope corta esa misma noche. Si la búsqueda de ML no corre (apagada, sin
  token, sin cupo o su actor sin `LIMITED_PERMISSIONS`, que se mira **antes** de Lens), Lens tampoco gasta.
- **A quién:** el último snapshot vigente `no_data` con `diferente` / `similar` / `ninguno`, medible, con foto pública y
  ya buscado por texto; sin lensear o lenseado hace más de 60 días (con `error`, 20 h). Primero los **nunca lenseados**
  (habilitados antes); después los que vuelven (error o 60 días), el lenseado hace más tiempo primero.
- **Reintentos con tope:** `ml_lens_result.attempts` cuenta los errores seguidos de una foto (vuelve a 0 con un `ok` o
  `sin_links`). Al **tercero** la fila queda `sin_links`: 60 días sin pagar otro intento. Si después vuelve a fallar,
  vuelve a quedar `sin_links` al toque (la racha no se reinicia hasta que salga bien).
- **Actor:** `gio21/google-lens-scraper` build `0.0.23` (el de TrendRadar; constantes: otro actor entra por PR), solo con
  `LIMITED_PERMISSIONS`; si no, `lens.status = stopped` (con el mismo motivo detallado que la búsqueda) y la búsqueda de ML
  sigue. Input `{"imageUrls": […], "country": "AR", "language": "es"}`; cada registro vuelve con su `imageUrl` y así se
  asigna a su foto. Lotes de 5 fotos (20-40 s cada una), hasta 3 corridas a la vez, `maxTotalChargeUsd = n · 0,01 · 1,5`
  (**USD 0,01 por foto buscada**, sin cargo por arranque; una foto que Google rechaza no se cobra y queda `error`). Una corrida que informa más que ese techo se
  loguea como warning y va a `overcharged_runs` (del paso Lens y del audit). El paso entero tiene **15 min**: lo que no
  terminó se aborta y queda `error`. Se guarda con un upsert por fila (`INSERT … ON CONFLICT (product_id) DO UPDATE`):
  una fila que falla no se lleva las demás, ya pagas.
- **Links de ML:** el actor trae el `link` directo de cada página (no hay `google.com/goto`). Se toman hasta 10 por foto
  que sean https (sin userinfo ni puerto) a `mercadolibre.com.ar` o a un ML hispano (`.com.mx .cl .com.co .com.uy .com.pe
  .com.ve .com.ec`); Brasil nunca. **Hugo no les pide nada ni a Google ni a ML**: del link solo se lee el slug. Los logs
  llevan contadores, no URLs.
- **Noche sospechosa:** si hubo matches de Lens y ningún link de ML, `lens.suspicious = true` y warning en el log (el actor
  pudo haber cambiado el formato y todo quedaría `sin_links` 60 días).
- **Consulta:** **una por producto** (decisión del 03-nov), primero links AR por posición en Lens, hispanos solo si no
  hay AR. Slug en minúsculas sin guiones, sin la última palabra si el slug mide ≥ 56 (ML la corta a medias), solo letras,
  números y espacios, ≤ 120 caracteres y ≥ 2 palabras, distinta del plan de texto del producto. Sin ninguna:
  `sin_links`.
- **Cola:** `build_queue(with_lens=True)` (solo Apify) ofrece la consulta pendiente en el grupo `lens`, después del
  refresco de los que tienen precio y antes del de los sin dato, pasadas 12 h desde la última búsqueda y si no queda una
  variante de texto pendiente. Se busca del **mismo** cupo `apify_meli_search_daily_max` y se guarda con `origin = lens`.
  Apify refresca un producto con precio (y re-busca un rojo) **con la consulta que lo ganó** (también «corto» o «claves»),
  con Lens prendido o apagado; si esa consulta es de Lens (está en `ml_lens_result` o ya se buscó con origen `lens`), el
  resultado se guarda otra vez con `origin = lens` y el producto sigue contando como ganado por Lens.
- **La Mac nunca recibe texto de Lens:** ni el grupo lens ni los rojos, y en su cola el refresco de un producto con precio
  lleva la consulta que lo ganó solo si es de texto (del plan); si no, la primera variante.
- **Medición:** si el IGUAL con precio salió de un resultado `lens`, el snapshot queda `ml_variant = lens` y el resumen de
  la corrida lo da como `oficina.n_lens_ok` («(Z por Google Lens)» en la línea del buscador). El audit
  `apify_ml_search_run` lleva `lens` (status, products, with_queries, sin_links, errors, matches, ml_links, usd,
  suspicious, overcharged_runs) y `lens_searches`.

Cuánto costó cada ganado (Postgres):

```sql
WITH last AS (SELECT DISTINCT ON (product_id) product_id, ml_variant
              FROM market_price_snapshot ORDER BY product_id, id DESC)
SELECT count(*)                                         AS lenseados,
       count(*) FILTER (WHERE l.status = 'ok')          AS con_consulta,
       count(*) FILTER (WHERE last.ml_variant = 'lens') AS ganados,
       round(sum(l.usd)::numeric, 2)                    AS usd_lens
FROM ml_lens_result l LEFT JOIN last USING (product_id);
-- búsquedas Lens:
SELECT SUM((after::json->>'lens_searches')::int) FROM audit_log WHERE action = 'apify_ml_search_run';
```

Costo total por ganado = `(usd_lens + búsquedas_lens · 0,02) / ganados`. **Se deja** si `ganados ≥ 10 %` de
`con_consulta`, el costo total por ganado es ≤ US$ 0,25 y en una muestra de 20 ganados hay ≤ 2 que no son el mismo
producto. Una corrección manual que recalcula el snapshot pone `ml_variant = NULL`: `ganados` cuenta un poco de menos.

**Migración y rollback.** Automática en el arranque: la tabla `ml_lens_result` (nueva; no toca las existentes). Para
volver atrás, `pm_lens_enabled = 0` y:

```sql
DROP TABLE IF EXISTS ml_lens_result;
```

Las filas `origin = 'lens'` de `ml_web_result` siguen sirviendo como si fueran de Apify, también con el código anterior.

### Tiendas (Gadnic, Casa Perfecta…)

Además de Mercado Libre, la **misma corrida** del semáforo compara cada producto contra las
tiendas argentinas que estén cargadas en Configuración. Hoy: **Gadnic** y **Casa Perfecta**.
Para cada producto y cada tienda Hugo trae hasta 6 candidatos, **siempre** (aunque ninguno se
parezca) y los clasifica igual que a ML: **idéntico / similar / diferente**, con precio, link,
% de foto, % de nombre y motivo.

**Un idéntico de tienda cambia el color real, igual que uno de ML** (decisión de Nico, 08-oct-2026;
ajuste `pm_stores_affect_color`, default 1; en 0 las tiendas son solo referencia). El color usa la
**mediana de los idénticos de ML y de las tiendas**. Para que el precio de un idéntico de tienda
cuente tiene que cumplir TODO esto:

- estar confirmado por la **foto + el nombre**, por el **chequeo de medidas** o por **una persona**
  («Es el mismo»). El juez IA solo no alcanza: se ve como idéntico, pero su precio no mueve el color
  (el título y la foto de una tienda son texto de terceros y el modelo los lee);
- tener **stock**: lo agotado se muestra con la etiqueta «sin stock» (celda, detalle y «Más barato
  afuera»), pero no cuenta para «Más barato afuera» ni para la mediana del color, real o estimado. Si
  lo único idéntico de afuera está agotado, «Más barato afuera» lo muestra marcado como dato;
- tener un **precio creíble** (no «dudoso»).

Los similares de tienda dan el color *estimado* con las reglas de ML (`in_estimate`: confirmados por
juez, medidas o una persona, sin diferencia de pack ni de capacidad, y con stock). La marca «Gadnic»
es de importador, como la nuestra: cuenta como **genérica en todas las fuentes** (en ML y en las
otras tiendas también, no solo en la tienda Gadnic): un producto «Gadnic» que coincide por foto y
nombre es idéntico, no «marca conocida».

En el dashboard (Semáforo): una columna por fuente (**Mercado Libre | Gadnic | Casa Perfecta**) con el
mejor resultado de cada una (el precio del idéntico; si no hay, el del similar marcado «similar»; si
no, el más parecido marcado «diferente»), la columna **Más barato afuera** (la fuente con el precio
más bajo entre los idénticos), filtros **Fuente** y **Tiene idéntico en**, y en el detalle de cada
producto un bloque por tienda con «Es el mismo» / «No es el mismo» (con Deshacer, que vuelve a la
marca anterior). En Salud: cuántos productos tienen, por fuente, un idéntico, solo similares, solo
diferentes o nada, y el estado del índice de cada tienda.

#### Cómo funciona

1. **Indexador** (`pricing/store_catalog.py`), job aparte de madrugada (`STORE_INDEX_CRON_UTC`,
   03:20 UTC = 00:20 ART, antes del semáforo de las 06:00 UTC). No usa el buscador de la tienda:
   lee su `sitemap.xml`, baja cada ficha de producto y guarda en `store_catalog_item`: título, SKU,
   precio en centavos, foto, marca, stock, y las marcas `precio_dudoso` y `dead`. El semáforo compara
   contra esa tabla local: **cero requests a la tienda por producto nuestro**.
2. **Incremental**: primero las URLs nuevas, después las que hace más que no se miran, hasta llenar el
   tope diario de la tienda (`max_pages_per_day`). Gadnic tiene ~22.000 URLs y se leen 2.000 por día:
   el catálogo rota entero en ~11 días (`refresh_days`). Casa Perfecta (~150 productos) se lee entero
   cada 7 días. Las URLs que salieron del sitemap dejan de leerse.
3. **Al empezar la corrida** del semáforo, si el índice de una tienda está viejo (hay páginas vencidas
   y queda cupo hoy) se refresca lo que entre, hasta `pm_stores_topup_minutes` (15), antes de comparar.
   «Correr ahora» también compara las tres fuentes.
4. **Matching** (`pricing/store_match.py`): por producto y tienda, prefiltro por nombre (rapidfuzz
   sobre todos los títulos indexados, K = 6) → CLIP con la foto del candidato (embedding cacheado) →
   el mismo veredicto de tres valores que ML: reglas por foto + nombre, juez IA solo para la banda
   ambigua y para las marcas conocidas, y chequeo de medidas/cantidad/capacidad. Lo dudoso que nadie
   confirma (sin juez, sin cupo) queda **similar «sin confirmar»**, igual que en ML. La marca propia de
   la tienda (Gadnic) se trata como genérica en todas las fuentes (regla de Nico: genérica = idéntico,
   conocida = similar).
   Los 6 candidatos quedan en `store_match`, también los diferentes. Lo que una persona marca «No es
   el mismo» sigue visible al día siguiente como diferente (sin volver a bajar su foto) y se puede
   dar vuelta; lo que marca «Es el mismo» entra como idéntico.

#### Respeto por las tiendas

- **robots.txt**: se baja y se parsea (con comodines `*` y `$`: `urllib.robotparser` no los entiende)
  y se respeta para el sitemap y para **cada** página. Gadnic prohíbe las URLs con `?` (no se usa su
  buscador); Casa Perfecta prohíbe `/search/` (el sitemap de Tiendanube trae `/ar/search/?q=…`: se
  descartan). Si el robots.txt no se puede bajar (5xx, 429, 401 o 403), no se rastrea nada; si no
  existe (404), todo permitido. Un `Crawl-delay` del robots alarga la pausa. El patrón se compara sin
  regex (un robots hostil no puede colgar el proceso). **Tope de reglas**: 2.000 por tienda, contando
  solo las de los grupos que nos aplican (las de otros bots no cuentan y no pueden desplazar las
  nuestras); si lo nuestro se pasa, no se rastrea nada (fail-closed) y el motivo queda en el estado de la
  pasada. Un `Disallow` de más de 400 caracteres se acorta (prohíbe lo mismo y algo más). **Qué grupo es el nuestro**: se compara el *token* del User-Agent declarado en el robots
  (las letras, `_` y `-` del principio, hasta la primera `/`, espacio, `(` o `;`). `HugoPriceBot`,
  `HugoPriceBot/1.0` y `HugoPriceBot (+https://b2box.pro)` son nuestros; `HugoPriceBot2` o `o` no. Si
  no hay grupo nuestro vale el `*`.
- **Ritmo**: una página cada 2-3 segundos **por tienda**, el tope diario (se mira ANTES de bajar
  robots o sitemaps) y un tope de tiempo por pedido (robots 30 s, ficha 60 s, sitemap 180 s).
  `net_guard.safe_get` (httpx, sin navegador y sin proxy, anti-SSRF, tope de bytes: 3 MB por página,
  25 MB por sitemap, ya descomprimido). **Compresión**: solo se acepta sin comprimir o con UNA capa de
  gzip; el gzip lo descomprime Hugo con tope de tamaño. Un gzip roto, truncado, apilado o de varios
  miembros (y `br`, `zstd` o `deflate`) se rechaza con un error propio (`BadEncoding`), y un cuerpo
  vacío con `Content-Encoding: gzip` (un 204, 304 o 404) es válido. Los headers de la respuesta se
  conservan como bytes: uno con acentos o latin-1 ya no rompe la descarga. Cada redirect se valida
  contra el sitio de la tienda y contra robots.txt.
- **Cupo y descanso por sitio, no por tienda**: el cupo diario de páginas y los 10 minutos de descanso
  de «Indexar ahora» se cuentan por el dominio del sitio (sin el `www.`). Borrar y volver a crear la
  tienda no los reinicia, aunque se la borre en medio de una pasada (esa pasada igual queda anotada). El
  candado de «ya hay una pasada en curso» también es por sitio: la tienda recreada con otro id no puede
  correr en paralelo con la que se estaba leyendo.
- **Topes de tiempo en la comparación**: cada tienda tiene 120 s por producto y el producto entero
  300 s (`STORE_MATCH_TIMEOUT_S` / `PRODUCT_MATCH_TIMEOUT_S` en `store_match.py`). Si una foto gotea o
  el juez se cuelga, ese producto sigue sin esa tienda y la corrida no se traba. Cada foto tiene además
  un tope **total** de 30 s (12 s cuando hay un cliente esperando, como en `/app/lookup`), no solo por
  chunk.
  **Corta-circuito**: si una tienda se pasa de esos 120 s tres productos seguidos (`STORE_TIMEOUT_STREAK`),
  se la saltea el resto de esa corrida y el motivo aparece en Salud, debajo de su nombre en «Productos
  por fuente». Un producto que sí contesta reinicia la cuenta, y la corrida siguiente vuelve a probarla.
- **Una ficha rara no corta la pasada**: un charset inválido, un parser que falla o un error de red
  inesperado en UNA ficha es el resultado de esa ficha (error de red = transitorio, no se guarda; error
  de lectura = un fallo de esa ficha, con el motivo) y la pasada sigue con la siguiente. Si no se puede
  leer el robots, la pasada de esa tienda queda «abortada» (no se rastrea) y no en «error». Si falla un
  sitemap, queda anotado y la pasada sigue sin dar ninguna baja. Un sitemap (o uno hijo) sin ninguna
  URL tampoco cuenta como completo: nunca da una URL por «ya no está».
- **User-Agent honesto**: `HugoPriceBot/1.0 (+https://b2box.pro)` (`STORE_USER_AGENT`), sin
  disfrazarse de navegador y sin cookies.
- **GET condicional**: se manda `If-None-Match` / `If-Modified-Since` con lo que dio la tienda. (Hoy
  ninguna de las dos lo aprovecha: Casa Perfecta no manda validadores y el ETag de Gadnic cambia en
  cada respuesta, así que contestan 200. Queda listo por si lo arreglan.)
- **`dead`**: un 404/410 (o una página que ya no es un producto) dos veces la deja muerta por 30
  días (`STORE_DEAD_RETRY_DAYS`). Un **5xx** puede ser una caída de la tienda: se reintenta a 1, 2 y 4
  días y recién queda `dead` con dos fallos y 3 días desde el primero (`STORE_DEAD_MIN_DAYS_5XX`).
  Las fechas se comparan con un **margen de 6 horas** (`DUE_MARGIN`): el job corre una vez por día y
  la pasada de hoy empieza unos minutos antes que la de ayer; sin margen, un reintento que vence «a las
  24 h» no estaba vencido todavía y se corría un día entero. Con el job diario las lecturas caen los
  días 0, 1 y 3 y la ficha muere el día 3. Si TODAS las fichas dan 5xx (25 seguidas) y no hubo una bien en la última semana, la pasada se corta
  («caída») y no se marca nada muerto; en Gadnic, que tiene muchas muertas sueltas pero siempre alguna
  viva, no se corta. Salud muestra por tienda las fichas fallando, cuántas con 5xx y la salud
  (ok / degradada / caída). Un 429 corta la pasada de esa tienda por hoy; tres 403 o cinco errores de
  red seguidos, también. Nada de eso tira el job ni a las otras tiendas. Si borrás o apagás una
  tienda mientras se la lee, la pasada se corta en la página siguiente. (Caso real que motivó esta
  tolerancia: el 08-oct-2026 las fichas de Casa Perfecta devolvieron 500 por un rato, del lado de la
  tienda; el 09-oct volvían a responder 200.)

#### Precios dudosos

Cada tienda trae el precio de una manera y a veces no es el que se ve:

- **Tiendanube**: la página trae un JSON-LD `Product` por cada producto *relacionado*, y en una
  promoción el `price` del JSON-LD es el precio **tachado**. Se usa el JSON-LD que coincide con la URL
  y el precio de `data-variants` del bloque `#single-product`. Se ignora el peso del JSON-LD (0,111 kg
  es un default).
- **Gadnic**: el precio del JSON-LD se contrasta con el `finalPrice` del estado de Next.js (lo que se
  ve en pantalla). Si no coinciden manda el visible y queda marcado. Un precio menor a ARS 1.000
  también (el mini teclado a ARS 249 es un dato viejo que la página muestra igual).
- Además, un precio 10 veces menor o mayor que el nuestro se marca al comparar.

Un precio dudoso se muestra con el aviso «precio dudoso» y **no** cuenta para «Más barato afuera» ni
para el color.

#### Agregar otra tienda

Dashboard → **Configuración → Tiendas de comparación → Agregar tienda**: nombre, dirección
(`https://…`) y plataforma. **Tiendanube** sirve para cualquier tienda hecha con Tiendanube (sitemap
con `/productos/…`, `data-variants`, fotos en `mitiendanube.com`); **Sitio propio** lee el sitemap y
el JSON-LD `Product` de cualquier otro sitio. La dirección tiene que ser un dominio común y hay una
tienda por sitio (no se repite el dominio, con o sin `www.`). No se aceptan IPs, `localhost`, nombres
de una sola etiqueta, plataformas multi-inquilino (`github.io`, `myshopify.com`, `mitiendanube.com`…)
ni **sufijos públicos**: `com`, `com.ar`, `com.uy`, `com.pe`, `co.nz`, `org.uk`, `gob.ar`, `co.jp`…
Como Hugo no trae la Public Suffix List completa (no hay una dependencia para eso en el lock), la regla
es estructural: es un sufijo público un TLD solo, o `<etiqueta genérica>.<país de 2 letras>` (`com`,
`co`, `net`, `org`, `gob`, `gov`, `edu`, `ac`, `or`, `ne`…). `tienda.com.uy` y `mitienda.uy` sí son
válidos. Un sufijo público de otro estilo que no calce con esa regla habría que sumarlo a `_TOO_BROAD`
en `pricing/store_urls.py`.

Opcionales: sitemap (del mismo sitio), dominios de las fotos, marca propia, días de relectura y páginas
por día.

**Fotos (`image_hosts`)**: lista separada por comas (o espacios) donde cada entrada tiene una de tres
formas:

| Entrada | Qué acepta |
|---|---|
| `gadnic.com.ar` | ese host exacto y su `www.` |
| `*.bidcom.com.ar` | el dominio y todos sus subdominios |
| `acdn*.mitiendanube.com` | un patrón con `*` **en la primera etiqueta**: `acdn-us.mitiendanube.com` sí; `acdn.evil.mitiendanube.com` no. El comodín no cruza puntos |

La primera etiqueta del patrón lleva entre 3 y 30 letras, números o guiones, y el resto del dominio
tiene que ser válido (no un sufijo público ni una plataforma). Siempre se aceptan las fotos de la
tienda misma (su host y su `www.`) y las de su plataforma (Tiendanube: `acdn*.mitiendanube.com`). Un
dominio extra solo si es de la tienda misma, de su plataforma o si un administrador lo autorizó en
`STORE_TRUSTED_IMAGE_HOSTS` (default `*.bidcom.com.ar`, el CDN de Gadnic): quien carga la tienda no puede
sumar cualquier dominio (le abriría las fotos al juez a medio internet). Lo que no se puede autorizar
se rechaza al guardar, con el nombre de los dominios. Texto con caracteres de control (NUL) en el
nombre, la marca propia o las notas se limpia al guardar. «Indexar ahora» arranca la primera
pasada sin esperar a la madrugada. No hace falta deploy. Apagar una tienda la saca de la tabla y de la
comparación; borrarla borra también lo que se leyó de ella (y quién la borró queda en el log).

#### Costos y tiempos

| | Casa Perfecta | Gadnic |
|---|---|---|
| URLs de producto | ~150 | ~22.300 (más de la mitad muertas: 500) |
| Páginas por día (default) | 1.000 (se lee todo) | 2.000 |
| Tiempo de la pasada | ~8 min | ~1 h 45 min (2,5 s de pausa + ~0,7 s la página) |
| Rotación del catálogo | cada 7 días | ~11 días |
| Peso por página | ~0,6 MB | ~0,7 MB (descomprimido) |

Sin proxy ni navegador: no gasta Decodo ni Camoufox. El job de madrugada tiene que terminar antes de
las 06:00 UTC; con Gadnic en 2.000 páginas termina cerca de las 05:10 UTC. La primera noche, CLIP baja
las fotos de los candidatos (unas 1,8 por segundo; después quedan en el cache y se podan a los
`pm_embed_cache_days`). El juez IA de las tiendas tiene su **propio tope diario**
(`pm_stores_vision_max_calls`, 500) y solo corre si el juez de ML está prendido: comparar tiendas no le
saca llamadas al de ML. Cada producto puede sumar una consulta por tienda.

### Recálculo cuando el producto cambia en Vendure

Durante el día el semáforo ya no se queda con el precio de la noche: si alguien arregla un producto en el admin de
Vendure, Hugo lo refleja **solo y en minutos** (`pricing/price_recalc.py`), con los precios de ML de la **última
medición** (no vuelve a buscar en ML; lo único que cambia es nuestro precio).

1. **Detección.** En b2box la caja, las medidas y el precio viven en la **variante**, y los **tramos** son otra entidad
   (`BulkPriceTier`): guardar una variante no toca el `updatedAt` del producto, y guardar un tramo no toca ni el de la
   variante ni el del producto (la API de admin tampoco lista tramos por fecha). Por eso hay tres plazos:

   Con **aviso de Vendure** (`POST /api/vendure/events`, ver abajo) todo esto se ve en **segundos**: cada producto avisado
   se lee a los ~20 s y, si el aviso era de un tramo o de una variante y dio «sin cambio» (Vendure todavía estaba
   recalculando el precio de venta), se relee una vez a los ~2 min. **Sin aviso** (Vendure sin configurar, caído, o un
   aviso que se perdió) queda el sondeo:

   | Qué se guardó en Vendure | Cuándo lo ve Hugo sin aviso |
   |---|---|
   | el producto (nombre, fotos, `enabled`, custom fields del producto) | **en minutos**: `refresh_catalog` (cada `verify_catalog_ttl_seconds` − 30 s: 4,5 min con el default) ya trae los productos con `updatedAt` nuevo |
   | una variante (caja, medidas, precio) | **en minutos**: el mismo refresh pide las variantes con `updatedAt` nuevo (`productVariants` filtrado por `updatedAt`, solo `id productId updatedAt`, con watermark propio y el mismo margen de 2 min) y encola su producto. Si el schema de Vendure rechaza ese filtro, avisa una vez en el log y sigue solo con productos |
   | un tramo, de un producto **con ficha viva** (abierta o `mantenido`) | **cada 30 minutos**: el job `price_recalc_watch` relee el precio de esos productos (hasta 60 por vuelta, primero los que se miraron hace más tiempo, de a 2, con su propio cupo diario `pm_recalc_watch_daily_max`, 600, no el de abajo). No corre con `pm_mode = 0` ni con `pm_recalc_daily_max = 0` |
   | un tramo, de un producto **sin ficha** | **solo la noche** |

   Del guardado al dashboard: con aviso, menos de 1 minuto; sin aviso, menos de 10 minutos (30 para los tramos con ficha). Los productos nuevos no cuentan (no
   tienen nada medido) y el primer refresh después de un reinicio solo toma el punto de partida (la cola vive en memoria:
   lo que estaba ahí lo toma la noche). La cola y el job de 30 minutos no recalculan a la vez.
2. **Solo con dato fresco.** Se recalcula si el último snapshot del producto tiene ML `ok` con dato de menos de
   `pm_review_data_max_age_h` horas (48). Si no, no se toca nada: queda para la noche (el motivo va al log). Tampoco
   corre mientras corre la corrida de la noche (lo que falta queda en la cola) ni sobre una corrida sin terminar.
3. **Una lectura por producto** (`product(id)` con variantes y tramos, la misma consulta que la noche) y nuestro precio
   con `semaforo.pick_our_price` y la `pm_tier_policy` vigente. Tope propio de la cola: `pm_recalc_daily_max` (300
   productos por día argentino; lo cambia solo un admin y queda auditado) y de a 2 productos a la vez: un cambio masivo
   (una fórmula nueva sobre 2.000 productos) no satura Vendure y lo que pase del tope queda para la noche. Las lecturas
   del job de 30 minutos no gastan ese cupo: tienen el suyo (60 por vuelta y `pm_recalc_watch_daily_max` por día).
4. **Si el precio y el tramo son los mismos, nada** (ni snapshot ni evento): un cambio de fotos, de descripción o el
   propio `enabled` que escribe Hugo no hacen ruido ni bucles. Tampoco cuenta como cambio un `tier_used` distinto solo
   porque se cambió `pm_tier_policy`: si el audit log tiene un cambio de esa política posterior a la medición, se compara
   también con la otra política (eso es configuración, no un arreglo); si no, vale solo la política vigente (un tramo
   mínimo más caro guardado en Vendure es un cambio de verdad).
5. **El snapshot se recalcula en el lugar** contra los MISMOS idénticos (misma mediana, comisión y envío): ganancia,
   color (con las tiendas si cuentan) y los contadores de la corrida. `recalc_at` dice cuándo, `recalc_before` guarda lo
   que había medido la corrida (precio, tramo, color, ganancia y marca; no se pisa con un segundo cambio del mismo día) y
   `recalc_flag` el veredicto de la bandeja con el precio nuevo. **`review_flag` no se toca**: es la medición de la noche y
   de ahí sale la racha (R8); la pantalla y el filtro «Bandeja de Pao» muestran el del recálculo. La tabla muestra el estado recalculado con la marca
   «Recalculado HH:MM por cambio en Vendure: antes rojo $X → ahora verde $Y», el filtro y los contadores por color usan
   el color recalculado y la historia del producto muestra el antes. La corrida de la noche siguiente lo reemplaza: vuelve
   a ser la fuente.

**Aviso de Vendure al guardar** (`POST /api/vendure/events`, contrato en `vendure-hugo-eventos-contrato.md`). Vendure
(el plugin del repo `b2box`) junta unos segundos lo que se guardó y manda un lote:
`{"events": [{"type": "product|variant|tier|price", "productId": "123", "variantId": "456", "at": "…"}]}`.
- En Vendure: `HUGO_EVENTS_URL` = la URL **exacta** `https://<hugo>/api/vendure/events`, **sin `/` al final** (con la
  barra final cae en la sesión del dashboard y da 401), y `HUGO_EVENTS_KEY` = la misma key que `VENDURE_EVENTS_KEY` en
  Hugo: **32 caracteres o más y al menos 12 distintos** (por ejemplo `openssl rand -hex 32`).
- Auth propia: header `X-Hugo-Events-Key` contra `VENDURE_EVENTS_KEY` (tiempo constante). Sin la variable, o con una key
  floja (menos de 32 caracteres, menos de 12 distintos, un placeholder), contesta **404**, como si no existiera (igual que
  `/api/oficina`): falla cerrado y no nombra qué falta. Key ausente, vacía o mala: **401**, y tras 10 intentos en 5 min la
  IP queda bloqueada 5 min (nunca a quien trae la key buena). Rate limit de 120 por minuto por IP. Solo `POST
  /api/vendure/events` (ese método y esa ruta exacta) pasa sin la sesión del dashboard; nada más bajo `/api/vendure`.
- Body estricto: campos de más, un tipo desconocido, ids que no son solo dígitos (hasta 20) o más de 500 avisos por lote
  dan **422**; body de hasta 256 KB.
- Responde **202** `{"queued": N}` (productos sin repetir que quedaron anotados) y procesa solo: mismos topes
  (`pm_recalc_daily_max`), locks y reglas que el sondeo. Solo se anotan productos del catálogo que Hugo tiene en memoria
  (recién arrancado, sin catálogo cargado, se anotan todos); un producto que Hugo no mide se ignora sin leerlo. Lo que
  llega durante la corrida de la noche se procesa cuando termina. Solo procesa la instancia líder (la del scheduler).
- Topes: lo que espera en memoria (avisos + cola del sondeo) no pasa de **20.000** productos; lo que sobra se descarta con
  un aviso en el log y lo toma la noche. Un lote de **más de 200 productos distintos** es un cambio masivo (una fórmula
  nueva): se leen solo los que tienen ficha viva y el resto queda para la noche. Con menos, las fichas vivas van primero.
- Un guardado se lee una vez: si el aviso ya leyó el producto con un `updatedAt` (del producto o de una variante) igual o
  posterior al que ve el sondeo, el sondeo no lo vuelve a leer.

Un producto que empeora sin ficha (verde → rojo) se ve en el semáforo, pero **no abre ficha**: eso sigue con la racha de
la noche. Lo que hace con la bandeja está en [Cuando el producto cambia en Vendure](#cuando-el-producto-cambia-en-vendure).

### Qué NO hace todavía

- No pasa los rojos a inactivo ni escribe nada en Vendure. La bandeja de revisión de Pao (ver
  [más abajo](#bandeja-de-revisión-de-precios-pao)) propone los rojos firmes y **tampoco toca Vendure**: la
  inactivación, las decisiones de Pao y "Buscar otro proveedor" (Paco PRO) son las etapas siguientes. Lo mismo vale
  para los productos deshabilitados que ahora se miden.
- No hay histéresis ("mantenido no se re-inactiva salvo que empeore 10 %"), alertas (26 h sin correr, >20 % del
  catálogo cambia de color) ni campos en Vendure para la web o para pauta.

### Settings (dashboard → Configuración → "Semáforo de precios")

| Setting | Default | Qué hace |
|---|---|---|
| `pm_mode` | 0 | 0 sombra (solo marca los rojos; el recálculo de día solo se ve en el semáforo); 1 propuesta (llena la bandeja de Pao; en Vendure escribe solo lo que decide una persona y la reactivación automática del recálculo); 2 automático (lo de 1 más el [portón de precio](#portón-de-precio-pm_mode--2) para lo que sube Paco). Solo lo cambia un admin (`DASHBOARD_ADMINS`) y queda en el audit log |
| `pm_green_min_pct` | 30 | ganancia mínima para verde |
| `pm_yellow_min_pct` | 10 | ganancia mínima para amarillo |
| `pm_ml_commission_pct` | 13 | comisión de ML, % de la mediana (a definir por Gabriel) |
| `pm_ml_shipping_cents` | 0 | envío de ML, centavos ARS (a definir) |
| `pm_min_seller_sales` | 50 | ventas mínimas del vendedor para contar |
| `pm_image_threshold` | 0.65 | imagen mínima (junto con el nombre) |
| `pm_name_threshold` | 0.60 | nombre mínimo (junto con la imagen) |
| `pm_image_strong` | 0.80 | imagen que alcanza sola |
| `pm_image_veto` / `pm_name_veto` | 0.40 / 0.30 | por debajo, descarte directo |
| `pm_ml_daily_budget` | 15000 | requests a ML por día (UTC) |
| `pm_ml_concurrency` | 4 | productos en paralelo contra ML |
| `pm_ml_query_variants` | 3 | búsquedas por producto en la API de ML (1 = título y 4 primeras palabras, como antes; 2 = + título corto; 3 = + palabras clave) |
| `pm_tier_policy` | 0 | 0 tramo mínimo (compra chica); 1 tramo más barato |
| `pm_vision_max_calls` | 0 | tope diario del juez IA; 0 = apagado |
| `pm_vision_web_reserve_pct` | 50 | % del tope del juez que las fichas de la API no pueden usar: queda para la web y la oficina (0 = sin reserva, como antes; 100 = la API nunca va al juez) |
| `pm_vision_api_variants` | 1 | búsquedas de la API por producto que van al juez: solo las primeras N con fichas dudosas (3 = todas, como antes; 0 = ninguna) |
| `pm_vision_fail_streak` | 5 | fallas seguidas del juez (error HTTP, timeout, respuesta vacía o ilegible) que lo cortan por el resto de la corrida; 0 = nunca |
| `pm_embed_cache_days` | 60 | poda de embeddings de fotos de ML |
| `pm_manual_cooldown_min` | 30 | minutos mínimos entre corridas para "Correr ahora" |
| `pm_ml_keep_listings` | 8 | publicaciones de ML que se guardan por producto (idénticas + similares + diferentes) |
| `pm_include_disabled` | 1 | también mide los productos deshabilitados (filtro en el dashboard) |
| `pm_spec_check` | 1 | chequeo de cantidad, capacidad, medidas y peso (IGUAL → SIMILAR) |
| `pm_dim_tol_pct` / `pm_weight_tol_pct` | 10 / 15 | tolerancia de medidas por lado y de peso, en % |
| `pm_ml_web_daily_budget` | 2500 | búsquedas web de ML por día (UTC); 0 = fuente apagada |
| `pm_ml_web_max_results` | 8 | resultados de cada búsqueda web que se comparan |
| `pm_ml_web_concurrency` | 1 | búsquedas web en paralelo (1-2) |
| `pm_ml_web_pause_s` | 4 | pausa entre búsquedas web, en segundos |
| `pm_ml_web_block_streak` | 5 | fallos seguidos que cortan la web por esa noche |
| `pm_ml_web_block_scripts` | 1 | no bajar scripts ni estilos (~0,2 MB en vez de ~1,7 MB por búsqueda) |
| `pm_stores_affect_color` | 1 | 1 = el color usa la mediana de los idénticos de ML y de las tiendas (con stock, precio creíble y confirmados por foto + nombre, medidas o una persona); 0 = solo referencia |
| `pm_stores_vision_max_calls` | 500 | tope diario del juez IA de las tiendas (contador propio; 0 = sin juez) |
| `pm_stores_topup_minutes` | 15 | minutos para refrescar el índice viejo de las tiendas al empezar la corrida; 0 = solo el job de la madrugada |
| `pm_review_confirm_nights` | 2 | bandeja: noches seguidas con dato en rojo firme antes de abrir la ficha (R8) |
| `pm_review_min_listings` / `pm_review_min_sellers` | 3 / 2 | bandeja: publicaciones idénticas firmes con precio y vendedores distintos mínimos (R6) |
| `pm_review_max_price_ratio` | 3 | bandeja: nuestro precio / mediana de ML máximo creíble (R7) |
| `pm_review_data_max_age_h` | 48 | bandeja: antigüedad máxima del dato de los idénticos, en horas (R5) |
| `pm_review_sla_days` | 7 | bandeja: días esperando decisión antes de salir como «esperando» en el mail |
| `pm_recalc_daily_max` | 300 | recálculo al cambiar en Vendure: productos (lecturas) por día argentino; 0 = no se recalcula de día. Solo admin, auditado |
| `pm_recalc_reactivations_daily_max` | 20 | recálculo: reactivaciones automáticas por día argentino (intentos); 0 = nunca reactiva solo. Solo admin, auditado |
| `pm_recalc_watch_daily_max` | 600 | recálculo: lecturas por día argentino del vigía de 30 min sobre las fichas vivas (cupo propio); 0 = no relee. Solo admin, auditado |
| `pm_diag_cert_share_pct` / `pm_diag_logistics_ratio` | 10 / 1,0 | diagnóstico (c): peso del certificado en % del neto; (d): logística / fábrica |
| `pm_diag_box_z` / `pm_diag_min_neighbors` | 3,0 / 5 | diagnóstico (a): desvío robusto de la caja y parecidos con caja que hacen falta |

Los umbrales se validan al guardar: amarillo ≤ verde, veto de imagen ≤
umbral de imagen ≤ imagen sola, veto de nombre ≤ umbral de nombre.

Desde la reactivación automática, `pm_tier_policy`, `pm_green_min_pct`, `pm_yellow_min_pct`, `pm_review_min_listings`,
`pm_review_min_sellers`, `pm_review_data_max_age_h` y `pm_review_max_price_ratio` también son **solo de admin** y quedan en
el audit log: moverlos puede hacer que Hugo prenda productos solo.

Cambiar un corte recolorea en la **próxima corrida**, sin redeploy. El horario
es env: `PRICE_MONITOR_CRON_UTC` (default `0 6 * * *` = 03:00 ART).

Calibrar los umbrales con un set etiquetado (criterio: precisión ≥ 90 %,
recall ≥ 60 %):

```bash
# en el container de prod (usa ML y CLIP; gasta ~1-2 requests por producto)
python -m app.pricing.calibrate_market_match export --sample 100 --out pares.csv
# completar la columna same_product (1/0) a mano y después, offline:
python -m app.pricing.calibrate_market_match evaluate pares.csv --grid
```

### Juez IA para la banda ambigua (opcional)

Un modelo multimodal barato mira nuestras fotos y las de las publicaciones
dudosas y contesta, por publicación, `{ml_id, verdict, confidence,
differences, reason}` en JSON, con `verdict` = `igual` | `similar` |
`diferente` (el formato viejo `same_product` sí/no sigue funcionando). Una
`igual` con confianza ≥ 0,60 es IGUAL; con 0,50 a 0,59 baja a SIMILAR (ante la
duda no se contamina el precio); una `similar` con confianza ≥ 0,50 es SIMILAR;
`differences` solo admite un vocabulario cerrado (marca, modelo, medida,
capacidad, cantidad, funcion, accesorio). En la web el juez también revisa los
matches por reglas que declaran una marca (para aplicar "marca conocida =
similar"). Solo se consulta si `pm_vision_max_calls` > 0, con tope diario atómico; una
respuesta ilegible, un timeout o la falta de cupo = sin veredicto. Tokens y
costo estimado quedan en `price_monitor_run`. Se configura con tres variables
(API OpenAI-compatible):

**El cupo es para lo que trae precio.** En la corrida #15 (20-oct-2026) el juez gastó
las 3.000 llamadas del día en ~66 minutos, casi todas en fichas de la API (hasta una
por búsqueda: 3 por producto), y cuando llegaban los candidatos de la web y de la
oficina —los que traen precio— ya no había cupo: 686 productos con dudosos sin juez y
2.712 similares "sin confirmar". Ahora:

- las fichas de la API van al juez **solo en la primera búsqueda que trae dudosas**
  (`pm_vision_api_variants` = 1); las de las otras búsquedas quedan "sin confirmar";
- las fichas de la API **no pueden pasar de su parte del tope**: con
  `pm_vision_web_reserve_pct` = 50 y un tope de 3.000, la API deja de consultar cuando el
  contador del día llega a 1.500 y la web / la oficina siguen hasta 3.000. Es el mismo
  contador (`_meta:pm_llm_calls_today`): lo que la API no usa queda para la web. Con
  `0` y `3` es exactamente el comportamiento anterior (los tests dorados corren así).

**Corta-circuito.** Cada llamada se cuenta al reservar el cupo, aunque después falle.
Tras `pm_vision_fail_streak` (5) fallas **seguidas** —error HTTP, timeout, respuesta
vacía (el modelo pensó) o ilegible— el juez se apaga por el resto de la corrida (ML y
tiendas: es el mismo proveedor) y no gasta más cupo. Una respuesta buena vuelve la
cuenta a cero. El motivo queda en `price_monitor_run.llm_status` ("juez cortado: 5
fallas seguidas (motivo: HTTP 401, code=invalid_api_key)": solo status y código,
nunca el body ni la key) y se ve en Salud y en la línea de la última corrida. Los
productos sin juez quedan "sin confirmar", como siempre. El corte vive en memoria: si
el proceso se reinicia, la corrida retomada vuelve a probar (el reinicio puede ser el
arreglo); `llm_status` queda como estaba.

**Lo que no se consultó también se cuenta** (`price_monitor_run`, y en la API
`llm.failures` / `llm.skipped` / `llm.cut`): `llm_failures` (llamadas sin veredicto),
`llm_skipped_cap` (tope diario de ML o de las tiendas), `llm_skipped_api` (fichas de
la API que cedieron el lugar: su parte del tope o búsquedas de más),
`llm_skipped_photos` (modo base64 sin ninguna foto nuestra descargable) y
`llm_skipped_cut` (juez cortado). "Tope diario alcanzado" y "sin fotos" se loguean a
WARNING **una vez por corrida** (antes era un `info` por producto y no se veía).

```env
PM_LLM_BASE_URL=...
PM_LLM_API_KEY=...
PM_LLM_MODEL=qwen3-vl-plus
```

- **Qwen (default)** — Alibaba Cloud Model Studio, región internacional
  (Singapur). Según la doc oficial de Model Studio ("OpenAI 兼容", consultada
  el 08-oct-2026) la URL es
  `https://{WorkspaceId}.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1`
  (el `WorkspaceId` está en el detalle del espacio de trabajo de la consola);
  el dominio anterior `https://dashscope-intl.aliyuncs.com/compatible-mode/v1`
  sigue funcionando. Modelo `qwen3-vl-plus`.
- **Xiaomi MiMo** — `https://api.xiaomimimo.com/v1`, modelo `mimo-v2.6-flash`
  (multimodal; `mimo-v2-omni` y `mimo-v2.5` están dados de baja). Probado
  contra la API real el 08-oct-2026:

  ```env
  PM_LLM_BASE_URL=https://api.xiaomimimo.com/v1
  PM_LLM_API_KEY=...
  PM_LLM_MODEL=mimo-v2.6-flash
  # opcionales: precio de mimo-v2.6-flash para el costo estimado
  PM_LLM_PRICE_IN_PER_M=0.14
  PM_LLM_PRICE_OUT_PER_M=0.28
  ```

  Con ese host el juez apaga solo el pensamiento y manda las fotos en
  base64 (ver abajo); no hace falta configurar nada más.
- **OpenRouter** — `https://openrouter.ai/api/v1` con el slug del modelo de su
  catálogo.

Opcionales: `PM_LLM_TIMEOUT_S` (30) y, para estimar el costo,
`PM_LLM_PRICE_IN_PER_M` / `PM_LLM_PRICE_OUT_PER_M` (USD por millón de tokens;
0.20 / 1.60 por default). La base URL tiene que ser `https://` (si no, el
juez queda apagado); el cliente no reintenta solo y es uno por corrida.

**Respaldo** (opcional, vacío = sin respaldo): `PM_LLM_FALLBACK_BASE_URL`,
`PM_LLM_FALLBACK_API_KEY`, `PM_LLM_FALLBACK_MODEL` (los tres, y la base
`https://`) y, para el costo, `PM_LLM_FALLBACK_PRICE_IN_PER_M` /
`PM_LLM_FALLBACK_PRICE_OUT_PER_M` (vacíos = los del principal). Si el
principal contesta **401, 402 o 403** (sin crédito o sin permiso: el 23-nov
OpenRouter dio 402 y la corrida se cortó sin IDÉNTICO), la misma consulta
(mismos mensajes y fotos, con el modelo y el `extra_body` por default del
host del respaldo) va al respaldo **en el acto** y no cuenta como falla del
juez. `llm_usage` la registra con el proveedor y el modelo del respaldo.
Otros errores (429 tras los reintentos, 5xx, timeout) no pasan al respaldo.
Ojo: las fotos viajan como las decidió el principal (`PM_LLM_IMAGE_MODE`); un
respaldo MiMo necesita `base64`. Solo el juez del semáforo usa el respaldo.

**Pensamiento apagado.** MiMo v2.6 y los Qwen híbridos piensan por default:
gastan todo `max_tokens` razonando y devuelven el contenido vacío (MiMo pro
tardó 163 s). Según el host de `PM_LLM_BASE_URL` el juez manda en el body:

| host | campo extra |
|---|---|
| `api.xiaomimimo.com` | `{"thinking": {"type": "disabled"}}` |
| `dashscope*.aliyuncs.com`, `*.maas.aliyuncs.com`, `qwencloudapi.com` | `{"enable_thinking": false}` |
| cualquier otro (OpenRouter…) | nada |

`PM_LLM_EXTRA_BODY` (objeto JSON) reemplaza ese default entero; `{}` no manda
nada. Si no es un objeto JSON válido se loguea un aviso y se usa el default.
Es una lista blanca: solo pasan `thinking`, `enable_thinking`,
`thinking_budget`, `reasoning`, `reasoning_effort`, `top_p`, `seed` y
`response_format`. Cualquier otra clave (`model`, `messages`, `max_tokens`,
`temperature`, `stream`, `tools`…) se descarta, con un aviso por clave y una
sola vez que dice el nombre y nunca el valor.
Si igual llega una respuesta con `reasoning_tokens` > 0 o vacía, cuenta como
sin veredicto y queda un aviso "el modelo está pensando, revisá
PM_LLM_EXTRA_BODY" en el log.

**Fotos: url o base64** (`PM_LLM_IMAGE_MODE`, opcional). En `url` viaja la
URL pública y la baja el proveedor. En `base64` las baja Hugo y viajan dentro
del request. Vacío = `base64` con MiMo y `url` con el resto. MiMo baja bien
las URLs de mlstatic y de nuestro Vendure, pero con otros hosts falló (400
"failed to download or process media content"); en base64 además las fotos
van achicadas y el mismo veredicto salió con ~45 % menos tokens de entrada.
En base64:

- solo se bajan fotos `https://` de `*.mlstatic.com`, de los hosts de foto de
  las tiendas activas (ver "Tiendas") y del host de
  `VENDURE_API_URL` (de ahí salen las de nuestro catálogo); cada redirect se
  valida igual y el host tiene que resolver a una IP pública. Ya conectado y
  antes de leer el body se vuelve a validar la IP real del servidor (DNS
  rebinding); el cliente ignora `HTTP(S)_PROXY` y pide el body sin comprimir
  (un `content-encoding` distinto de `identity` se rechaza);
- hasta 5 MB por foto, `image/jpeg|png|webp|gif|bmp`, y un tope de 15 s para
  todas las fotos de la consulta juntas (las que no llegan se omiten);
- se reducen a 768 px de lado y se re-encodean JPEG, sin metadata (ni EXIF,
  ni comentario, ni perfil de color);
- memoria acotada (el container es de 3 GB y lo comparte Camoufox): PNG, WebP,
  GIF y BMP hasta 16 MP, JPEG hasta 40 MP (se decodifica ya reducido); el
  tamaño se mira en el header, antes de decodificar, y hay un solo decode a la
  vez en todo el proceso;
- una foto que falla se omite y el veredicto sigue; si no se pudo bajar
  ninguna foto nuestra, ese producto queda sin veredicto (no gasta cupo).

Si mlstatic empezara a cortar las descargas desde el servidor, las fichas
van sin foto: probar con `PM_LLM_IMAGE_MODE=url`.

#### Privacidad del juez

Qué sale hacia el proveedor en cada llamada:

- el **nombre** de nuestro producto (hasta 200 caracteres);
- la **foto destacada de nuestro catálogo** (solo https, una sola versión:
  la preview): en modo `url` el proveedor la descarga y ve esa URL; en modo
  `base64` le llega la imagen (achicada a 768 px), sin la URL;
- hasta **6 publicaciones públicas de Mercado Libre** (fichas de la API o
  resultados de la web): id, título (hasta 160 caracteres), la **marca que
  declara** la publicación (hasta 40 caracteres: en la web sale del JSON-LD; en
  las fichas de la API, del atributo `BRAND` si lo tienen), una foto
  de `mlstatic.com` (URL o imagen, según el modo) y el precio publicado.

Qué **no** sale: nuestros precios, costos, tramos o márgenes, datos de
clientes o pedidos, ni ninguna credencial salvo la API key del propio
proveedor.

Dónde se procesa:

- **Qwen (Model Studio)**: en la región de la URL que se configure; con la
  URL internacional de arriba, Singapur.
- **Xiaomi MiMo**: en servidores de Xiaomi; región y retención **sin
  verificar**.
- **OpenRouter**: enruta a terceros; la retención depende del proveedor final
  que elija.

Antes de subir `pm_vision_max_calls` por encima de 0, revisar los términos de
retención y de uso de datos para entrenamiento del proveedor elegido.

### Cómo dispararlo a mano

- Dashboard → **Semáforo** → "Correr ahora" (o `POST /api/price-monitor/run`
  con la sesión del dashboard). Corre en background. Devuelve 409 si ya hay
  una corrida en curso y 429 si no queda cupo de ML hoy o si la última
  corrida arrancó hace menos de `pm_manual_cooldown_min` (con `Retry-After`).
- Endpoints (sesión del dashboard): `GET /api/price-monitor/runs`,
  `GET /api/price-monitor/snapshots?run_id=&color=&status=&q=&enabled=&match=&origin=&estimated=&page=&page_size=`
  (`enabled`: `enabled` | `disabled` | `all`; `match`, qué devolvió ML: `igual` (tiene
  idéntico) | `similar` | `solo_similar` | `diferente` | `solo_diferente` | `ninguno`
  (sin resultados); `origin`: `api` | `web`; `estimated`: `verde` | `amarillo` | `rojo` |
  `any`, el color estimado por similares; todo por whitelist). Además de `colors` (el
  real, sin cambios) devuelve `estimated_colors` y `states` (conteos aparte), y cada
  item suma `other_listings`, `other_count`, `unpriced_listings`, `match_state` y los
  `estimated_*`, con links, fotos y precios saneados como los demás.
  `GET /api/price-monitor/products/{id}/history`, `GET /api/price-monitor/summary`,
  `POST /api/price-monitor/snapshots/{id}/not-same` y `…/same` (`{"ml_id": "MLA…"}`) y
  `DELETE /api/price-monitor/products/{id}/feedback/{ml_id}`.
- El dashboard (Semáforo) muestra, en cada producto, **las tres listas** (idénticos /
  similares / diferentes) con precio, link, % de foto y de nombre, origen (ficha API
  / web), cómo se decidió (foto + nombre, juez IA con su confianza, medidas, una
  persona, sin confirmar) y el motivo, más las medidas nuestras junto a las de la
  publicación y los botones "No es el mismo" / "No tiene nada que ver" (con motivo) /
  "Es el mismo" (con confirmación), todos con "Deshacer". El color real es un punto lleno; el **estimado por similares** va con
  punto hueco, en cursiva y "estimado por similares", con chips aparte (Estimado
  verde / amarillo / rojo); "Solo diferentes" tiene su etiqueta y "Sin dato" es solo
  cuando ML no devolvió nada. Filtros: producto (habilitados / deshabilitados /
  todos), lo que devolvió ML (tiene idéntico / solo similares / solo diferentes / sin
  resultados, con su conteo) y origen. Las chips del color real y sus conteos no
  cambian. Al lado de "Sin dato" está la chip **"No medible"** (ver "Sin dato y no
  medible"): cada fila dice por qué ("No medible · sin precio en Vendure").
- La card "Semáforo de precios (ML)" en **Salud** muestra la última corrida,
  su estado, requests a ML, % sin dato, % fallado, llamadas/costo del juez, los
  colores con "No medible" aparte y, si pasó algo con el juez, una línea "Juez IA:
  juez cortado: 5 fallas seguidas (motivo: …) · N sin respuesta · N sin consultar
  por tope diario · …" (la misma línea va debajo de "Última corrida" en el semáforo).

## Bandeja de revisión de precios (Pao)

Diseño: `bandeja-pao-diseno.md` (PR 1 a PR 3) y `bandeja-pao-pr3-pr5-criterios.md`. **Hugo propone; inactiva o
reactiva un producto en Vendure solo cuando lo decide una persona de `PRICE_REVIEW_DECIDERS`** (la pasada de la noche
no escribe nada, y la bandeja no le manda nada a Paco). La única excepción es la [reactivación
automática](#cuando-el-producto-cambia-en-vendure): lo que apagó Hugo, se corrigió en Vendure y ya no es rojo firme. Pao ve la bandeja en el dashboard → **Bandeja de precios** y
recibe un resumen por mail.

### Qué es un «rojo firme»

El rojo del Semáforo mezcla matches buenos con malos (el drone contra el avión de juguete dio -99 %). Solo un
**rojo firme** entra a la bandeja; el resto queda como «rojo dudoso» con el motivo (se filtra en el Semáforo →
«Bandeja de Pao»). Tienen que cumplirse todas:

| # | Regla | Motivo si falla |
|---|---|---|
| R1 | `ml_status = ok`, color **real** rojo (nunca el estimado), producto habilitado | `solo_tiendas`, `deshabilitado` |
| R2 | el producto no tiene ya una ficha abierta | (no se abre otra) |
| R3 | recalculado **solo** con los idénticos confirmados por foto + nombre o por una persona (`clip`, `clip+nombre`, `manual`) sigue siendo rojo: un idéntico que solo confirmó el juez IA, o las medidas, no cuenta | `fuentes` |
| R4 | el rojo se sostiene solo con precios de ML, sin las tiendas | `tiendas` |
| R5 | el dato tiene menos de 48 h (la API y la web del servidor son de la hora de la corrida; la oficina, el `fetched_at` de su búsqueda) | `dato_viejo` |
| R6 | al menos 3 publicaciones firmes con precio y 2 vendedores distintos | `pocas_publicaciones`, `pocos_vendedores` |
| R7 | nuestro precio / mediana de ML <= 3 | `precio_extremo` |
| R8 | rojo firme en 2 noches **con dato** seguidas; `failed` y `skipped` no suman ni restan, una noche que no es rojo firme reinicia. Se cuentan noches, no corridas: una noche es un día calendario **argentino** y dos corridas a menos de 12 h son la misma (el cron y un «Correr ahora», o dos manuales que cruzan la medianoche) | (espera la racha) |

Los números son settings (`pm_review_*`). El motivo queda en `market_price_snapshot.review_flag` (`firme` o
`dudoso:<motivo>`), y `data_at` guarda de cuándo es el dato.

### Qué hace cada noche

Después de cerrar la corrida del semáforo (si falla, la corrida queda `ok` y el error se anota en
`review_summary`), `price_review.process_run`:

0. concilia las escrituras en Vendure que quedaron a medias (ver «Decisiones»; solo lee Vendure, en cualquier modo);
1. marca cada snapshot rojo como `firme` / `dudoso:<motivo>` (también con `pm_mode = 0`: así la racha ya está lista
   cuando se prende);
2. con `pm_mode >= 1`: abre la ficha (`propuesto`) de cada rojo firme con racha, con su **diagnóstico a-e** y el
   **desglose del precio**; pone al día las fichas vivas (abiertas y mantenidas: último color y margen), cierra solas
   (`cerrado_auto`) las propuestas que dejaron de ser rojo y las que están apagadas **sin que las haya apagado Hugo**
   (`hugo_disabled` distinto de true: si lo apagó Hugo, apagado es lo esperado), y reabre las mantenidas que
   empeoraron (regla del 10 %);
3. guarda el resumen y escribe `review_at` **una sola vez**: correrla dos veces, o retomarla después de un reinicio,
   no duplica fichas ni eventos.

Un snapshot medido **antes** del último cambio de estado de la ficha (la corrida de la madrugada y una decisión de la
mañana) solo actualiza el último dato: no la cierra ni la reabre. Tampoco abre una ficha nueva si es anterior al cierre
de la última ficha del producto (un Despublicar de la mañana). Una ficha con una escritura en Vendure en curso no se toca,
ni se abre otra del mismo producto.

Los productos con una ficha viva **se miden siempre**, aunque `pm_include_disabled` valga 0: si Hugo los apagó hay que
saber si se arreglaron.

`pm_mode`: **0** sombra (solo marca; las decisiones quedan frenadas, Deshacer no), **1** propuesta, **2** automático:
la bandeja de rojos igual que 1, más el [portón de precio](#portón-de-precio-pm_mode--2). Hay **una ficha viva por producto** (`open_key` único: abierta o
mantenida); las cerradas quedan de historial.

### Diagnóstico a-e

Se evalúan las cinco y se guardan todas; la **causa probable** es la primera que se cumple en este orden. Cada una dice
si corregirla saca el producto del rojo (**sí / no / aprox**), contra `P_max = (M × (1 − c/100) − s) / (1 + y/100)`.

| | Mide | Dispara si |
|---|---|---|
| (a) caja | volumen, peso y densidad de la caja contra los 10 productos más parecidos por foto (índice CLIP) | z robusto >= 3 y 2x / 0,5x; o imposibles internos (caja más chica que el producto, >10x) |
| (b) tramos | precio y costo por tramo, cantidades, regla de compra mínima | falta precio, el costo o el precio suben con la cantidad, las cantidades no cierran, el primer tramo difiere de la regla, precio guardado viejo |
| (c) certificado | recargo de certificado / neto antes de pasarela e IVA | pesa >= 10 % o sin él deja de ser rojo (casi exacto) |
| (d) valor por m³ | logística (flete + servicios) / fábrica | >= 1,0 |
| (e) ML bajo la fábrica | fábrica por unidad en pesos contra la mediana de ML | mediana <= fábrica |

Todo sale del desglose que devuelve Vendure (`bulkPriceTierBreakdowns`): Hugo **no recalcula la fórmula**. Los «qué
pasaría si» de (a) son estimados. Si un dato no se puede leer, la regla dice **sin dato** (no inventa) y, si ninguna
dispara pero a alguna le faltó algo, la causa es «diagnóstico incompleto», no «sin causa clara». Con `local_stock`,
(a), (d) y (e) no aplican.

**Carga sobre Vendure.** La consulta nocturna de precios suma una columna por tramo (`bulkPriceTiers.price`) y dos
custom fields de la variante (`sourcingMode`, `minQuantityOverride`): mismas páginas, sin consultas nuevas (si el schema
no los tiene se apagan solos). Las lecturas nuevas (`bulkPriceTierBreakdowns`, `productCertification`, canal) son
**solo `query`** (cada documento se parsea con graphql-core y tiene que ser solo `query`) y tienen un **tope duro de
150 REQUESTS HTTP reales por día argentino**: se cuenta cada intento (los reintentos y el login incluidos), el contador
vive en la base (`settings`, reserva atómica, fail-closed) y sobrevive a reinicios y a una segunda pasada del mismo día. La
pasada además tiene un tiempo máximo (15 min) para leer Vendure. Lo que no entra queda «diagnóstico pendiente», **no gasta
uno de los 5 intentos** y se completa en las noches siguientes. Los errores que se guardan y se muestran llevan el tipo y un
código (`TransportServerError 502`), nunca el mensaje; el detalle va al log.

### Decisiones

Solo las personas de **`PRICE_REVIEW_DECIDERS`** (emails de la sesión del dashboard, separados por coma; da igual
mayúsculas y espacios). **Fail-closed:** vacía = nadie decide, tampoco en desarrollo; hace falta `DASHBOARD_SECRET` y una
sesión con usuario. Un POST que el navegador marca como de otro sitio (`Sec-Fetch-Site` distinto de `same-origin`) da 403. Quien no está ve los botones deshabilitados («Solo deciden: ver PRICE_REVIEW_DECIDERS»). Los botones
salen de `actions` en el detalle: los arma el backend según el estado, la sesión y el modo.

| Desde ↓ / acción → | Inactivar y revisar | Corregir | Mantener activo | Despublicar | Ya lo corregí: reactivar |
|---|---|---|---|---|---|
| `propuesto` (activo) | apaga → `en_revision` | apaga → `corrigiendo` | sin escribir → `mantenido` | apaga → `despublicado` | no |
| `en_revision` (lo apagó Hugo) | no | verifica apagado → `corrigiendo` | reactiva → `mantenido` | verifica apagado → `despublicado` | no |
| `corrigiendo` | no | no | reactiva → `mantenido` | verifica apagado → `despublicado` | reactiva → `corregido` |
| `buscando_prov` | no | verifica apagado → `corrigiendo` | reactiva → `mantenido` | verifica apagado → `despublicado` | no |
| `mantenido`, `despublicado`, `corregido`, `cerrado_auto` | no | no | no | no | no (solo Deshacer) |

- **Motivos.** Corregir: caja, tramos, cantidad, certificado, otro. Mantener: nicho, volumen, margen aceptado, el match de
  ML está mal, otro, **siempre con un texto de 10 a 500 caracteres**. Despublicar: sin margen, sin proveedor, calidad,
  duplicado, otro. «Otro» pide un texto de 10 caracteres o más. Los textos se guardan sin caracteres de control y con
  500 como máximo; la pantalla los muestra como texto.
- **Apagar algo ya apagado por otra razón** no escribe nada: la ficha se cierra (`cerrado_auto`, «ya estaba inactivo por
  otra razón»). «Verifica apagado»: si sigue apagado por Hugo no se escribe nada; si alguien lo prendió a mano, se vuelve
  a apagar (con su evento y su fila de `AuditLog`).
- **Reactivar** escribe solo si: lo apagó Hugo (`hugo_disabled`), sigue apagado, el portal de proveedores lo tiene sin
  estado o `approved` (`approvalStatus`, lista blanca; si no se puede leer, no se reactiva) y nadie lo apagó ni lo confirmó
  después como duplicado o como BX sin foto. Confirmar un duplicado o un BX con el producto ya apagado no toca Vendure
  pero deja su fila (`duplicate_confirmed` con `disable_target_id`, o `bx_no_image_disabled` con `before.enabled =
  false`). Si falta algo: 409 «reactivar a mano» y la ficha queda igual. Si otra persona ya lo
  reactivó, termina sin escribir. Apagar y reactivar hacen **un solo intento** (más el re-login): con contacto del
  proveedor, Vendure lo vuelve a publicar en los otros canales y, si eso falla, no se reactiva; y un error ambiguo (timeout,
  5xx) no se reintenta a ciegas, lo resuelve la conciliación.
- **Deshacer** vuelve al estado y al `enabled` de antes de la **última** acción humana, hasta 30 días después. Si la ficha
  cambió después (otra decisión, la reapertura del 10 %, un cierre solo) responde 409; un intento que falló y volvió
  atrás no le quita el Deshacer a la acción anterior. Un Deshacer no se deshace. Sigue permitido con `pm_mode = 0`.
- **Regla del 10 %.** «Mantener» guarda la línea base (`kept_ratio` = nuestro precio / lo que le queda neto al revendedor
  en ML). Si una noche el producto sigue en rojo firme con la racha cumplida y el cociente llegó a `kept_ratio × (1 +
  pm_review_worse_pct / 100)` (10 % por defecto; lo cambia solo un admin y queda auditado), la ficha vuelve a `propuesto` y sale en el mail como reabierta. La
  línea base no se corre si mejora; la cambia recién una decisión nueva. Sin línea base no se reabre sola.
- **Cómo se escribe** (`pricing/price_review_actions.py`, el único módulo que escribe en Vendure): cambio de estado
  atómico (`UPDATE … WHERE id AND state AND version`) más un evento `intent` → se lee el `enabled` real → `set_enabled`
  → se verifica el valor que devolvió Vendure → `hugo_disabled`, evento `inactivado` / `reactivado` y una fila de
  `AuditLog` (`price_review_disabled` / `price_review_enabled`, sale en la historia del producto) → se invalida el
  catálogo. Si Vendure rechaza la escritura (un error de GraphQL) o devuelve otro valor, la ficha vuelve atrás, queda un
  evento `vendure_error` con el código (nunca el mensaje) y la respuesta es 502. Dos clics a la vez: una sola escritura; el segundo recibe 409 con el estado
  actual. Leer y escribir tienen un tope de 4 minutos; justo antes de escribir se vuelve a mirar que la intención siga
  abierta. Si la escritura da un error ambiguo (timeout, 5xx, red, el tope de 4 minutos), Hugo relee Vendure: si ya tomó
  el cambio lo confirma; si no (o si no puede leer) NO vuelve atrás, porque la escritura todavía puede llegar (un 504 del
  proxy con Vendure procesando): la ficha queda en espera con un evento `vendure_incierto` (502 «No sabemos si Vendure
  tomó el cambio. Hugo lo revisa con la próxima acción sobre la ficha (pasados 10 minutos) o esta noche…») y decide la
  conciliación. Mientras hay una escritura en curso la ficha no la toca nadie (otra acción recibe 409, la pasada de la noche la saltea). Una
  intención de más de 10 minutos quedó a medias y se concilia contra Vendure: al arrancar (a los 11 minutos), en la
  pasada de la noche o al tocar la ficha. Si una escritura llega cuando la ficha ya cambió, igual queda en `AuditLog` y
  sale en el mail en «PARA MIRAR A MANO». Si volver atrás choca con otra ficha abierta del producto, la vieja se cierra
  (`sin_vuelta_atras`, también en el mail). «Hugo lo apagó» cuenta desde la hora de la intención (`disabled_at`). Las escrituras no gastan el tope de 150 lecturas de la noche.
- **Registro.** Cada acción deja su evento con quién (email), cuándo (UTC) y por qué, y la ficha guarda `decision`,
  `decision_by`, `decision_at` y el motivo. `AuditLog` no tiene actor: el email va en el evento y en el `detail` de la
  fila (que también sale en el resumen diario de `ALERT_EMAIL_TO`, como el resto de `AuditLog`).
- **API** (sesión del dashboard, solo JSON): `POST /api/price-review/items/{id}/approve` `{expected_state, motive_text?}`,
  `POST …/decision` `{decision: corregir|mantener|despublicar|reactivar, expected_state, motive_code?, motive_text?}` y
  `POST …/undo` `{expected_state, motive_text?}`. Responden `{item_id, state, state_label, version, wrote, note}`; los
  errores traen `detail: {code, message, state, version…}`: 400 validación, 403 sin permiso, 404, 409 (el estado cambió,
  la acción no va desde ese estado, modo sombra, reactivar a mano, plazo vencido) y 502 si falla Vendure.

### Cuando el producto cambia en Vendure

Con `pm_mode >= 1`, el [recálculo del semáforo](#recálculo-cuando-el-producto-cambia-en-vendure) también pone al día la
ficha viva del producto (abierta o mantenida), en el momento (o, si lo único que se guardó fue un tramo, en la próxima
vuelta del job de 30 minutos, que relee el precio de todas las fichas vivas):

- deja el último dato (`last_*`) y un evento `recalculado` con `{precio_antes, precio_despues, color_antes, color_despues,
  ratio_antes, ratio_despues, sentido}` (el ratio es nuestro precio / lo que le queda neto al revendedor, con la misma
  mediana antes y después); la ficha lo muestra como «mejoró» o «empeoró» con esos números;
- un `propuesto` que deja de ser rojo se cierra (`cerrado_auto`, «Se corrigió en Vendure: ahora está en verde.»);
- un `mantenido` que empeora `pm_review_worse_pct` (10 %) o más contra su línea base se reabre con la misma regla del
  10 %: alcanza con que el recálculo sea rojo firme, no se vuelve a pedir la racha;
- el diagnóstico a-e de las fichas que siguen abiertas se rehace con el desglose nuevo de Vendure, dentro del **mismo**
  tope de 150 lecturas por día de la bandeja y con un sub-cupo de 30 % (45) para el recálculo, así la noche no se queda
  sin lecturas; los datos del canal se leen una vez por día y la variante ya viene con la lectura del recálculo; lo que no
  entra lo completa la noche;
- una ficha con una escritura en Vendure en curso no se toca;
- **reactivación automática** (ajustes del 30-oct): solo una ficha en **`corrigiendo`** (una persona ya dijo «Corregir»)
  que apagó Hugo (`hugo_disabled`), cuando se cumple TODO esto:
  - el recálculo da **no rojo firme**: verde o amarillo con la misma calidad de dato que la entrada (idénticos
    confirmados por foto + nombre o por una persona, dato de menos de 48 h, 3 publicaciones y 2 vendedores; R3-R7 con el
    color al revés). Un «no rojo» con datos flojos no reactiva;
  - **piso de precio**: nuestro precio / mediana firme de ML >= 1 / `pm_review_max_price_ratio` (un precio con ceros de
    menos es «verde firme») y el precio nuevo no bajó más de 50 % contra el **mayor** entre el de la noche y el precio con
    que se abrió la ficha (un precio malo cargado antes de la corrida pasa a ser «el de la noche»; contra el rojo con que se
    abrió, la caída se ve). Un arreglo legítimo de más de 50 % contra ese rojo también queda para una persona, a propósito.
    Si no, no escribe: queda `reactivar_a_mano` con el motivo `precio_bajo` (por el protocolo, sin leer
    ni escribir Vendure) y sale en «PARA MIRAR A MANO». Y queda **pegado**: esa ficha no se reactiva sola nunca más hasta
    que una persona decida algo sobre ella (una decisión, Deshacer o «Inactivar»);
  - **doble lectura**: el mismo precio visto en dos lecturas de Vendure separadas por 30 minutos o más (la primera es la
    que trajo ese precio, o la corrida de la noche; la segunda, en general, la del job de 30 minutos). Un precio distinto
    en el medio vuelve a empezar la cuenta;
  - un solo intento por precio: lo que terminó en «reactivar a mano» o en un error de Vendure no se repite en cada lectura
    (vuelve a intentarse con otro precio u otra medición). Lo que no se pudo ni empezar (una escritura en curso, `pm_mode`
    en 0, un error que no es de la acción) se reintenta en la próxima lectura.

  Entonces se reactiva por `price_review_actions` con actor `hugo:auto` (ningún otro actor puede usar esa acción): el
  MISMO protocolo y las mismas guardas que «Ya lo corregí» (intención, `approvalStatus` vacío o `approved`, sin duplicado
  ni BX sin foto después, sigue apagado, un solo intento, verificación, conciliación si queda incierto) y termina en
  `corregido`. Deja el evento, la fila de `AuditLog` `price_review_enabled` y sale en el mail del día siguiente en
  «REACTIVADOS SOLOS». Si una guarda frena, no escribe: la ficha queda como estaba con `reactivar_a_mano` y sale en «PARA
  MIRAR A MANO». Tope: `pm_recalc_reactivations_daily_max` (20 por día, cuenta intentos); pasado el tope la ficha queda con
  el aviso «Ya no está en rojo: reactivala con «Ya lo corregí»» (evento `aviso_reactivar` y la marca `ya_no_rojo`, una vez;
  al día siguiente se vuelve a intentar).
- una ficha en **`en_revision`** que apagó Hugo y deja de ser rojo firme **no se reactiva sola**: queda el aviso «Ya no
  está en rojo: pasala a «Corregir» y reactivala con «Ya lo corregí»» (una vez). Nunca se toca `despublicado` (lo decidió
  una persona) ni una ficha cerrada, y la reactivación automática no tiene Deshacer.
- la marca `ya_no_rojo` se va sola cuando el recálculo deja de verlo no rojo firme y cuando la noche lo mide rojo otra vez.
- si después de una reactivación automática la noche vuelve a dar rojo firme, sigue el camino normal: la ficha nueva la
  abre la racha de noches (el recálculo no toca la racha, así que la noche de antes del arreglo cuenta) y, dentro de los 7
  días siguientes a la reactivación, la ficha reactivada deja un evento `rojo_tras_reactivar` que sale en «PARA MIRAR A
  MANO» (una vez; lo deja también el recálculo de día si el precio nuevo da rojo firme). No se apaga solo.

Con `pm_mode = 0` el recálculo solo se ve en el semáforo: no toca fichas ni reactiva nada. Nunca abre fichas ni apaga
productos: eso sigue con las reglas de la noche y la decisión de una persona.

### Cómo usarlo

- Prender: dashboard → Configuración → «Modo de la bandeja» = 1. Con 0 (default) solo se marcan los rojos.
- Dashboard → **Bandeja de precios**: pestañas (Para decidir / En proceso / Mantenidos / Cerrados), filtro por causa y
  búsqueda; el detalle muestra el producto, el desglose del precio (10 partes que suman la factura) y los tramos, el
  diagnóstico, las publicaciones de ML y de las tiendas con **«No es el mismo»** (si el producto deja de ser rojo la
  ficha se cierra sola en la misma respuesta), los botones de decisión (ver «Decisiones»; cada uno abre una
  confirmación con el motivo y lo que pasa en Vendure) y la historia.
- API de lectura: `GET /api/price-review/summary`, `GET /api/price-review/items?state=&cause=&q=&page=`,
  `GET /api/price-review/items/{id}`. El Semáforo acepta `review=firme|dudoso|dudoso:<motivo>`.
- **Mail diario** 08:30 hora de Argentina (11:30 UTC, `PRICE_REVIEW_DIGEST_CRON_UTC`): por el SMTP de siempre
  (`ALERT_SMTP_*`) a `PM_REVIEW_EMAILS` (separados por coma; **vacío = no se manda**). Lleva lo nuevo, las fichas
  reabiertas por empeorar, las que Hugo reactivó solo («REACTIVADOS SOLOS»), lo que hay que mirar a mano (Vendure no
  aceptó un cambio, una reactivación frenada, un cambio que quedó a medias) y, una vez por ficha y por estado, las propuestas y las en revisión que llevan más de 7 días
  esperando; sin novedades no sale. Los eventos se marcan (`notified_at`) recién
  después de que el SMTP aceptó el mail, así que un reintento no duplica.
- **Quién ve los costos.** `PRICE_REVIEW_VIEWERS` (emails de la sesión del dashboard, separados por coma). **Fail-closed:**
  vacío = nadie. Quien no esté en la lista recibe el detalle **sin** costo de fábrica en yuanes, FOB (el componente
  «fábrica»), fee en %, evidencias del diagnóstico ni objetivo en yuanes; ni la factura/neto en dólares ni los % y pesos
  por unidad de cada parte (con ellos se despejaría la fábrica). La pantalla dice «solo para responsables». Las frases de
  (d) y (e) se muestran sin cifras. Ojo: las demás partes en dólares y el precio de lista permiten *estimar* la fábrica con
  un tipo de cambio de mercado; si hace falta secreto real, la lista de `SUPABASE_ALLOWED_EMAILS` no debe incluir a quien no deba ver costos.
- Links del detalle (opcionales, solo https): `VENDURE_ADMIN_PRODUCT_URL` (con `{id}`), `STOREFRONT_PRODUCT_URL` (con
  `{slug}` o `{id}`) y `HUGO_PUBLIC_URL` (para el mail).

**Registro.** `price_review_event` solo se agrega (el ORM rechaza editarlo o borrarlo; lo único que cambia es
`notified_at`) y cada evento lleva quién lo hizo: un email o `hugo:auto`.

**Qué sigue (no está hecho):** apagar SOLO los rojos firmes del catálogo entero (hoy el modo 2 apaga solo el rojo firme
que alguien prendió a mano; ver el portón), alertas (la salida automática de `corrigiendo` ya está: la reactivación del
recálculo), «Buscar
otro proveedor» en Paco APP (PR 5; el estado `buscando_prov` ya existe pero ninguna ficha llega ahí), volver a medir un
producto (PR 6).

**Migración y rollback.** Automática en el arranque (`init_db`): crea `price_review_item` y `price_review_event`
(con sus índices, entre ellos el único `ix_pri_open_key`) y agrega cinco columnas opcionales (`data_at`,
`review_flag`, `review_at`, `review_summary`, `n_flipped`); no toca nada más (hay un test sobre Postgres 16 desde el
esquema de `origin/main`). Las decisiones (PR 3) no agregan columnas: usan las que ya tenía la ficha. El estado
«buscando proveedor» se guarda como `buscando_prov` (entra en `VARCHAR(16)`; el nombre largo nunca pudo guardarse en
Postgres, así que no hay filas viejas que migrar). Para volver atrás:

```sql
DROP TABLE IF EXISTS price_review_event;
DROP TABLE IF EXISTS price_review_item;
ALTER TABLE market_price_snapshot DROP COLUMN IF EXISTS data_at;
ALTER TABLE market_price_snapshot DROP COLUMN IF EXISTS review_flag;
ALTER TABLE price_monitor_run DROP COLUMN IF EXISTS review_at;
ALTER TABLE price_monitor_run DROP COLUMN IF EXISTS review_summary;
ALTER TABLE price_monitor_run DROP COLUMN IF EXISTS n_flipped;
DELETE FROM settings WHERE key LIKE 'pm_review_%' OR key LIKE 'pm_diag_%' OR key = '_meta:last_run:price_review_digest';
UPDATE settings SET value = '1' WHERE key = 'pm_mode' AND value = '2';
```

El recálculo al cambiar en Vendure agrega tres columnas opcionales a `market_price_snapshot` (`recalc_at`,
`recalc_before`, `recalc_flag`; test sobre Postgres 16 en `test_recalculo_pg.py`) y no crea tablas. Para volver atrás
(antes que lo de arriba, si se vuelve atrás también la bandeja):

```sql
ALTER TABLE market_price_snapshot DROP COLUMN IF EXISTS recalc_at, DROP COLUMN IF EXISTS recalc_before, DROP COLUMN IF EXISTS recalc_flag;
DELETE FROM settings WHERE key IN ('pm_recalc_daily_max', 'pm_recalc_reactivations_daily_max', 'pm_recalc_watch_daily_max', 'pm_recalc_reads', 'pm_recalc_reactivations', 'pm_recalc_watch_reads', 'vendure_review_requests_recalc');
```

## Portón de precio (`pm_mode = 2`)

Objetivo: que solo quede publicado lo que se vende en Argentina a buen precio. Paco sube SIEMPRE inactivo; con
`pm_mode = 2`, después de la corrida de la noche (y de la pasada de la bandeja), `pricing/price_gate.py` mira lo que Paco
subió por Luis (`luis_intake` con `vendure_product_id`, subido hace `pm_gate_max_age_days` días o menos, default 30):

| Medición de esa noche | Qué hace Hugo |
|---|---|
| **verde firme**: R1 y R3-R7 del rojo firme con el color al revés (idénticos confirmados por foto + nombre o por una persona, dato de menos de 48 h, 3 publicaciones, 2 vendedores) y el piso de precio (nuestro / mediana >= 1 / `pm_review_max_price_ratio`) | lo **activa**: ficha `por_activar` → `activado` con `activar_auto` (actor `hugo:auto`), por `price_review_actions` (intención, `approvalStatus` vacío o `approved`, sin duplicado ni BX sin foto, un solo intento, verificación, conciliación, evento y `AuditLog`). Tope `pm_gate_activations_daily_max` (10/día ART); pasado el tope queda «por activar» |
| **rojo firme** (aunque esté apagado) | queda **inactivo** (`gate_status = rojo_inactivo`), sin escribir |
| amarillo, sin dato, verde o rojo dudoso, precio bajo | **bandeja de Pao**: ficha `por_activar` (pestaña «Para decidir») con el motivo; Pao decide **Activar** o **Despublicar** (no escribe: ya está apagado). Si una noche siguiente da verde firme, Hugo la activa |

**Rojo firme prendido a mano.** Con cada aviso de Vendure (`POST /api/vendure/events`) Hugo mira los productos que la
última medición vio APAGADOS y en rojo firme: lee si quedaron prendidos (tope `pm_gate_reads_daily_max`, 100/día) y, si sí,
los vuelve a apagar con `inactivar_auto` → ficha `en_revision` con el evento `porton` («Rojo firme y alguien lo prendió a
mano»). Tope `pm_gate_inactivations_daily_max` (10/día). La noche hace lo mismo con lo que el portón dejó inactivo.

**No pelea con una persona.** Si en los últimos 30 días alguien decidió Mantener, Activar, Reactivar o Deshacer sobre el
producto, el portón no escribe. Las dos acciones automáticas tienen **Deshacer** (30 días, como las de una persona): deshacer
una activación vuelve la ficha a «por activar» y apaga; deshacer un apagado vuelve a `propuesto` y prende (y Hugo no lo
vuelve a apagar). `luis_intake.gate_status` / `gate_reason` / `gate_at` se ven en la API de «Subidos a Vendure».

Prender: dashboard → Configuración → «Modo de la bandeja» = 2. Volver a 1 corta el portón en la próxima vuelta (también a
mitad de la pasada). Migración: columnas nuevas en `luis_intake` (`gate_status`, `gate_reason`, `gate_at`), estados nuevos de
la ficha (`por_activar`, `activado`; entran en `VARCHAR(16)`).

### Piloto automático (sin tocar nada)

Apagado por default (`pm_autopilot = 0`). Con `pm_autopilot = 1`, a los 12 minutos de cada arranque (job `autopilot_kickoff`):

1. **Una sola vez en la vida de la base**: si `pm_mode` está en 0 o 1, lo pasa a **2** y lo anota en
   `_meta:autopilot:mode_set` con el valor de antes. Si después alguien lo baja a mano, el piloto no lo vuelve a subir.
2. Si la última corrida del semáforo terminó hace menos de 40 h y el piloto todavía no la pasó: corre el portón con ella
   como «Aplicar ahora» (verdes firmes con medidas bien → activos; verdes no firmes o con medidas que no cierran →
   revisión; rojos firmes publicados → apagados) y revisa las medidas de los deshabilitados que falten. Si la corrida es
   vieja, espera a la de la noche, que hace lo mismo (los rojos, con la racha de 2 noches).

Los deshabilitados del catálogo tienen su propio tope, `pm_gate_catalog_activations_daily_max` (600 por día ART), así
cientos se ponen al día en un día sin tocar Configuración. Prenderlo: `pm_autopilot = 1` en Configuración (o `PM_AUTOPILOT=1`).

### Lo que no vendemos: freno antes de cualquier activación

Químicos, suplementos, medicamentos, vapeo, armas, inflamables, comida y cosmética no se venden. Con `prohibidos_gate = 1`
(default) **ninguna activación** que pase por Hugo prende un producto cuyo nombre cae en la lista (`app/prohibidos.py`):

- **el portón** (lo que subió Paco y el catálogo apagado): el verde firme NO se activa y queda en la bandeja de Pao
  (`por_activar`) con el motivo («no vendemos suplementos (vitamina)»). Se mira antes de las medidas, para no gastar la IA;
- **la bandeja** (Activar, Mantener, «Ya lo corregí», Deshacer de un apagado) y la reactivación automática del recálculo:
  la escritura no sale; la ficha vuelve a como estaba con el motivo;
- **restaurar duplicados** (`POST /api/restore-duplicates`): es una acción masiva, nadie mira producto por producto, así
  que vale lo mismo que para Hugo solo. Relee el nombre de HOY en Vendure (el del evento viejo puede no serlo, o faltar)
  y saltea lo que cae en la lista (`skipped_prohibido`), lo que no tiene nombre que mirar (`skipped_sin_nombre`) y todo si
  no hay una lista completa (`skipped_sin_lista`).

**Sin nombre no es «está bien».** Cuando nadie mira el producto (Hugo solo, o una acción masiva), «no había nada que
revisar» frena igual que «la lista lo frena» (`sin_nombre_prohibidos`). Una persona que activa UNA ficha desde la bandeja
no tiene ese freno: está mirando ese producto.

**Si la lista se equivoca con un producto**, quien decide en la bandeja puede anular el freno **para ese producto** (y
para esa categoría) desde la ficha: «No es un producto prohibido», con un motivo obligatorio. No activa nada: saca el
freno, para ella y para Hugo, y queda el evento `anula_prohibido` con quién y por qué (tabla `prohibido_anulado`; no se
borra, se revoca con «Reponer el freno»). Otro producto con el mismo problema sigue frenado. Así un falso positivo no
obliga a apagar `prohibidos_gate` para todo el catálogo. API: `POST /api/price-review/items/{id}/allow-not-sold` y
`POST /api/price-review/items/{id}/revoke-not-sold`.

Se miran juntos el nombre de hoy en Vendure, el de la ficha y, si el producto llegó por el radar, el título original con el
que llegó (suele estar en chino o en inglés: dice cosas que la traducción se come).

**Sin lista, Hugo no activa nada solo.** La lista sale, en este orden, de (1) la nube si están `MOTOR_PROHIBIDOS_URL` y
`MOTOR_PROHIBIDOS_KEY` (`GET` con la cabecera `x-motor-key`; caché de 10 min, tope de 5 s), (2) `app/prohibidos.yaml`, que
viaja en la imagen, y (3) un mínimo fijo de dos categorías. Con el mínimo el filtro sigue frenando lo que conoce, pero las
activaciones **automáticas** se niegan (`sin_lista_prohibidos`) hasta que vuelva una lista completa; una persona puede
seguir decidiendo desde la bandeja. La pasada del catálogo apagado se corta sin llenar la bandeja.

**Ninguna fuente puede achicar la protección.** Si a la lista de la nube le falta una categoría que el archivo tiene, esa
categoría se toma del archivo (una respuesta 200 con una sola categoría no reemplaza todo), y las palabras del mínimo de
código rigen siempre. Dentro de una categoría que la nube sí trae mandan sus palabras: ahí es donde una persona corrige
la lista.

La comparación es la **regla v2** del radar de productos, portada tal cual:

- NFKC, sin tildes ni mayúsculas (`ｖｉｔａｍｉｎａ` es vitamina); en chino, sin los espacios del medio (`蛋白 粉` es 蛋白粉);
- **palabra entera** en español e inglés («crema» no frena «cremallera»), **con sus plurales** («Creatinas», «Insecticidas»);
  pedazo de texto en chino;
- una excepción (`excepto`) perdona **solo la palabra prohibida que tiene pegada**: el accesorio y su consumible tienen que
  nombrar una sola cosa («molinillo de café», «dispensador de jabón», «termómetro de cocina»). Ya no apaga la categoría
  entera: «Proteína whey 1 kg + shaker de regalo» y «Shampoo con dispensador» frenan;
- cada nombre del producto (el de la tienda, el de la ficha, el título original) se lee por separado: el accesorio de uno
  no perdona la palabra prohibida de otro;
- tres respuestas: `prohibido`, `ok` y `sin_texto` (nombre vacío, o solo números y signos).

`backend/tests/prohibidos_vectores.json` es una copia de los 141 casos compartidos por todos los sistemas que usan
la lista; `test_prohibidos_vectores.py` los corre contra la lista real y exige el 100 %. `app/prohibidos.yaml` es una
**copia** de la lista canónica: no se edita a mano, se regenera con `python backend/scripts/sync_prohibidos.py <lista
canónica>`. Lo que la regla NO resuelve es de la lista, no del comparador: hoy siguen frenando, por ejemplo, «Pastillas
de freno», «Termómetro infrarrojo» y «Fuente de chocolate» (falta la excepción), y pasan «Perfume recargable» y «Bebida
energizante botella 500 ml» (hay una excepción de más). Para los primeros está la anulación por producto de arriba.

**Duplicados contando inactivos y tiempos.** Con `include_disabled`, de lo inactivo no cuenta lo que el control de
duplicados ya apagó (es la copia de un producto que sigue en el catálogo, y contra ese sí se compara); lo demás inactivo
cuenta, también lo que alguien retiró, y la respuesta lo dice en `matched_enabled: false`. El link repetido se contesta
primero, sin comparar nada más. El resto de las comparaciones va de a 8 a la vez: lo que tarda no es la CPU (2.000
productos son 0,35 s) sino bajar y hashear fotos. Medido con un catálogo de prueba de 2.000 productos, 1.412 comparaciones
de fotos y 50 ms simulados por comparación: **73 s en serie, 9 s de a 8** (19 s con 4.000). Es una simulación: contra el
catálogo real la primera pasada sobre los inactivos baja fotos que nunca se habían bajado, y esa no está medida.

`/verify` devuelve siempre el motivo en `prohibido` (`{categoria, palabra, motivo}`). Con `prohibidos_verify = 1`
(default 0) además **no reenvía** a buscar proveedor: responde `paco_status = "prohibido"`, no gasta Google Lens ni la
búsqueda y deja un evento `verify_prohibido`.

Apagar el freno (no recomendado): `prohibidos_gate = 0` en Configuración (solo un administrador; el cambio queda en el
audit log).

### ¿Qué prendió y qué apagó Hugo solo?

`GET /api/price-monitor/gate/auto-actions?days=7` (solo un administrador; solo lee) lista cada escritura automática en
Vendure de los últimos N días, la más nueva primero: producto, cuándo, cómo quedó (`activo` / `inactivo`), la acción
(`activar_auto`, `inactivar_auto`, `reactivar_auto`), **por qué regla** (`verde_firme_subido_por_paco`,
`verde_firme_catalogo_apagado`, `rojo_firme_publicado`, `recalculo_ya_no_rojo`), **con qué corrida** del semáforo y si
una persona lo deshizo después. Trae también los totales, el modo actual (`pm_mode`, `pm_autopilot`, `prohibidos_gate`),
de dónde salió la lista de lo que no vendemos y lo que anotó el piloto automático (cuándo pasó a modo 2 y con qué
corridas corrió al arrancar).

El registro es `price_review_event` (solo se agrega: no se edita ni se borra): cada escritura confirmada es un evento
`reactivado` (quedó prendido) o `inactivado` (quedó apagado) con actor `hugo:auto`, la corrida en `run_id` y la regla en
`payload`. Además queda la fila de `audit_log` (`price_review_enabled` / `price_review_disabled`) en la historia del
producto. Para las escrituras anteriores a este registro la regla se deduce del evento `porton` de la misma ficha
(`regla_deducida: true`). La misma consulta en SQL:

```sql
SELECT e.at, e.product_id, i.product_name, e.kind, e.payload, e.run_id
  FROM price_review_event e JOIN price_review_item i ON i.id = e.item_id
 WHERE e.actor = 'hugo:auto' AND e.kind IN ('reactivado', 'inactivado')
   AND e.at >= now() - interval '7 days'
 ORDER BY e.at DESC;
```

### Vía rápida: «listo para publicar» en minutos (apagada por defecto)

La activación solo corre de noche: un producto subido a las 15:00 se medía a las 03:00. Con `fast_ready_enabled = 1`
(default **0**), cuando Vendure avisa de un producto recién subido (`POST /api/vendure/events`), `pricing/fast_ready.py`
lo mide **en el momento** y, si pasa todo, lo deja en la bandeja como **«listo para publicar»**. **No lo activa**: no
escribe en Vendure. Lo publica una persona con «Activar» (un click, con las guardas de siempre) o, si el modo automático
está prendido (`pm_mode = 2`), el portón de la noche como cualquier otro verde firme.

Queda «listo» solo si:

1. no cae en la lista de lo que no vendemos (y la lista completa se pudo cargar);
2. no es duplicado de otro producto del catálogo, **contando los inactivos**;
3. da **verde firme** contra Mercado Libre con las mismas reglas del portón (`price_gate.classify`);
4. está aprobado (o sin estado) en el portal de proveedores;
5. sus medidas fueron revisadas por la IA y cierran. Acá el chequeo es obligatorio aunque `pm_gate_measures_check` esté
   en 0: «listo» quiere decir «medidas aprobadas».

Lo que no llega a «listo» no abre ficha: queda anotado con el motivo y lo toma la corrida de la noche, como hoy.

**Lo que la vía rápida frenó no lo activa el portón.** Con `pm_mode = 2` el portón activa solo los verdes firmes apagados
que encuentra en la corrida, y no compara contra el catálogo inactivo. Por eso: (1) un verde firme que la vía rápida
frenó por duplicado, aprobación o medidas **no deja snapshot** (la medición solo se guarda si no es verde firme, o si pasó
todo); y (2) el portón, antes de activar cualquier cosa, consulta esos rechazos: lo que la vía rápida vio duplicado va a
la bandeja con el motivo («la vía rápida lo frenó al subirlo») para que decida una persona, también con la medición de
otra noche. Lo frenado por medidas vale igual mientras la guarda de medidas del portón esté apagada; con la guarda
prendida, el portón revisa las medidas él mismo con los datos de hoy.

Cómo mide: espera ~45 s desde el último aviso del producto (el que sube manda varios seguidos); solo productos apagados,
nunca medidos, sin ficha viva y que vienen de una subida (link de proveedor de 1688 o unidos a lo que mandó el radar); uno
a la vez y nunca con la corrida de la noche en curso. Primero la API de Mercado Libre (gratis); si no da un idéntico con
precio, **una** búsqueda web con el actor de Apify de la noche (~USD 0,015), con cupo propio. El juez por IA no se usa (un
idéntico confirmado solo por el juez no es «firme»). El snapshot se guarda en la última corrida terminada: el producto
aparece hoy en el semáforo y la noche siguiente se vuelve a medir. Un producto a medio subir (sin precio o sin foto), o
que no se pudo medir en ese momento (el índice de fotos todavía no está listo después de un reinicio, o no queda cupo de
Mercado Libre), no se guarda: se reintenta con el próximo aviso, hasta 3 veces. Los avisos de productos ya medidos o que
ya están en la bandeja (alguien editó un producto de siempre) ni se anotan. Cada intento tiene un tope de 270 s.

| Setting | Default | Qué es |
|---|---|---|
| `fast_ready_enabled` | 0 | El interruptor. Necesita la bandeja prendida (`pm_mode` 1 o 2) |
| `fast_ready_daily_max` | 20 | Productos medidos por día (hora de Argentina). Pasado el tope, los mide la noche |
| `fast_ready_apify_daily_max` | 20 | Búsquedas pagas por día (aparte del cupo de la noche). 0 = solo la API de ML |

`GET /api/price-monitor/fast-ready?days=7` (solo un administrador; solo lee): cada intento con su resultado y su motivo,
cuántos quedaron «listos», **en cuánto tiempo desde el aviso de la subida** (mediana, máximo y cuántos en menos de 5
minutos, que es el objetivo) y lo gastado (Apify y la IA de medidas). El gasto de Apify va además a `apify_spend`
(etiqueta `fast_ready`). Tabla nueva: `fast_ready` (se crea sola al arrancar).

### Un hilo por producto (tablero del motor)

`POST /verify` acepta un `hilo` opcional (texto de hasta 128 caracteres que nace en el radar). Hugo lo guarda
(`luis_intake.hilo`), lo reenvía al buscar proveedor (`hilo` en el pedido de búsqueda, también en un reintento) y, si
están `MOTOR_EVENTOS_URL` y `MOTOR_EVENTOS_KEY`, avisa cada cambio de estado de ese producto (`app/motor_eventos.py`):
`duplicado` y `prohibido` al contestar `/verify`, `medido` y `listo` desde la vía rápida, `publicado` cuando una activación
queda confirmada en Vendure y `error` si no pudo mandar a buscar. El aviso va en segundo plano, con tope de 5 s y de a 200
eventos; si falla se anota en el log y se sigue. Sin hilo, sin URL o sin clave no se manda nada y todo funciona como
siempre. El motivo es un código o una frase fija: nunca un mail, un link ni un proveedor.

### Todo el catálogo apagado y la guarda de medidas

Con `pm_gate_catalog_greens = 1` (default) el portón no se limita a lo que subió Paco: **cualquier producto
deshabilitado** que la corrida midió en **verde firme** se activa solo, por el mismo protocolo (`activar_auto`, ficha
`por_activar` → `activado`, Deshacer) y con el mismo tope `pm_gate_activations_daily_max`, del mejor margen al peor. No
prende lo que apagó el control de duplicados o de BX sin foto, ni lo que una persona despublicó desde la bandeja o apagó
viéndolo verde con el mismo precio (aunque haya pasado el `pm_correction_hold_days`). Un verde dudoso del catálogo no abre
ficha: la bandeja no se llena con el catálogo viejo.

**Guarda de medidas** (`pm_gate_measures_check = 1`, default): antes de activar solo un verde (de Paco o del catálogo),
`pricing/measures_check.py` revisa que las medidas del **producto**, de la **caja individual** y de la **caja master**
tengan sentido con el producto:

1. reglas puras (gratis): el producto no entra en su caja, la caja pesa menos que el producto, la caja tiene más de 10
   veces su volumen, la master no entra las unidades que dice o pesa menos que ellas, lados o pesos imposibles;
2. si pasan, una **IA barata** (el modelo del juez, `PM_LLM_*`; con Xiaomi MiMo `mimo-v2.6-flash` cuesta ~USD 0,0002
   por producto) mira la foto, el nombre y las tres medidas y responde `ok | dudoso | mal | sin_dato` por nivel.

`mal`, `dudoso`, sin medidas o sin chequear (IA apagada, tope del día) → el verde va a la bandeja de Pao con el motivo en
vez de activarse (fail-closed). El resultado queda en `measures_check` (una fila por producto) y se reusa mientras no
cambien las medidas ni el nombre (30 días como máximo). Tope diario de la IA: `pm_measures_check_daily_max` (1.000, día
UTC); cada llamada queda en `llm_usage` con el propósito `medidas_catalogo`.

**Caja master.** Hugo lee la caja master de los custom fields de la variante que dice `VENDURE_MASTER_BOX_FIELDS`, en
este orden: largo, ancho, alto (cm), peso bruto (kg), piezas por caja y CBM. Default: los de Vendure,
`ctnLength,ctnWidth,ctnHeight,ctnGrossWeight,pcsPerCtn,cbmPerCtn`. Las reglas suman: el CBM cargado tiene que coincidir
con largo × ancho × alto (±15 %) y, si faltan los lados, el CBM sirve para ver si entran las piezas. Vacío = no se lee (la
IA la ve «no cargada»). Si el schema no tiene alguno de esos campos, se apaga sola (se avisa una vez) y el resto de la
consulta de precios sigue.

**Revisión de los deshabilitados.** Todos los días a las 14:00 UTC (11:00 ART, job `measures_check_disabled`, después de
la corrida de la noche), si la IA está configurada, Hugo revisa las medidas de los
deshabilitados que faltan o cambiaron (hasta el tope del día). Solo opina: no escribe en Vendure. Dashboard → Semáforo →
«Portón y medidas de los deshabilitados» (lo peor primero) o `GET /api/price-monitor/measures?verdict=mal`,
`GET /api/price-monitor/measures/summary`; «Revisar medidas con IA» = `POST /api/price-monitor/measures/run` (admin).

**«Aplicar ahora»** (`POST /api/price-monitor/gate/apply-now`, admin, `pm_mode = 2`): corre el portón YA con la última
corrida terminada: activa los verdes firmes apagados (con la guarda de medidas) y apaga los rojos firmes publicados
**aunque no tengan todavía la racha de 2 noches** (R1, R3-R7). Mismos topes diarios (subirlos en Configuración si hay que
mover muchos de una), mismo protocolo y Deshacer. La noche sigue esperando la racha. Una pasada del portón a la vez.

Migración: tabla nueva `measures_check` (la crea `init_db`). Volver atrás: `DROP TABLE IF EXISTS measures_check;` y
`DELETE FROM settings WHERE key IN ('pm_gate_catalog_greens', 'pm_gate_measures_check', 'pm_measures_check_daily_max', 'measures_check_llm');`

## Prechequeo de Luis (`POST /radar/precheck`, antes de Paco)

Para que Luis no pague búsquedas en 1688 de productos que no compiten. Misma auth que `/radar/ml-supply` (`X-API-Key`).
**Apagado por default** (`radar_precheck_enabled = 0`: responde `estado: "error"`, motivo `apagado`).

- `POST /radar/precheck` `{items: [{ref, titulo_es, titulo_zh, imagen_url, precio_cny_moq, moq, peso_kg,
  medidas_cm: [l, a, h] | null, categoria}]}` (1 a 50, refs únicas, campos de más → 422) → `{items: [{ref, estado}]}` con
  `pendiente | listo | error`. Un candidato igual ya medido hace menos de `radar_precheck_ttl_days` (15) vuelve `listo` sin
  gastar. Tope de candidatos nuevos por día: `radar_precheck_daily_max` (200, día ART).
- `GET /radar/precheck?refs=a,b` → por ref `{ref, estado, color, ml: {mediana_ars, n_identicos, vendidos_total,
  publicaciones}, precio_app_estimado_ars, fuente_precio, precio_max_ars, margen_revendedor_pct, motivo, estimado: true,
  medido_at, factor}`.

**Búsqueda en ML: Apify** (el camino vigente desde que ML bloquea a la oficina y al servidor): `radar_precheck.search_pending`
usa `apify_ml_search.search_one` (actor `sourabhbgp/mercadolibre-scraper`, permisos limitados obligatorios), reserva cada
`pc-<id>` con `oficina_ml.claim`, gasta su **cupo propio** `radar_precheck_apify_daily_max` (50/día UTC, aparte del de la
noche), guarda por `oficina_ml.ingest` (origen `apify`, con los **vendidos** que trae el actor) y anota cada corrida en
`apify_spend` (etiqueta `radar_precheck`). Corre al recibir el POST y cada 15 min (job `radar_precheck_process`). Respaldo:
la Mac de la oficina recibe los pendientes en su cola (`radar_precheck_queue_share_pct`, 30 %) si está prendida; el job
nocturno de Apify no los toma. La búsqueda web del servidor (Camoufox) no se usa para esto. La polycard de la web de ML
ahora también da los vendidos del texto («+5mil vendidos») cuando `tracks` no los trae.

**Mismo producto**: CLIP + nombre como el semáforo (`market_match.score_candidates`; la foto del candidato se embebe al
vuelo); solo los IGUAL con precio en pesos cuentan. Sin el índice CLIP listo queda pendiente.

**Precio de la app ESTIMADO**, camino principal: `estimateImportPrice` de Vendure (la fórmula real de la tienda, solo
lectura; `radar_precheck.vendure_price`), con el MISMO tramo que el semáforo (`pm_tier_policy`): un verde del prechequeo es
el verde que dará el semáforo al publicar. Input (contrato `EstimateImportPriceInput`): `quantities` = el primer tramo
según la regla de compra mínima de Vendure (`minimumPurchaseCny` del canal, 500 si no lo fijó; port en
`price_diagnosis.minimum_quantity_for_cost`) y, con `pm_tier_policy = 1`, también las cantidades `estimate_tier_qty_*` que
lo superan (se lee la factura más baja; con 0, la del primer tramo),
`referenceProductIds` = hasta 10 vecinos CLIP de la foto (de ahí Vendure saca NCM, baterías y caja típica) y un escenario
`mid` con `purchasePriceCny` = `precio_cny_moq` y, si vienen peso Y medidas, `cbmPerUnit` + `kgPerUnit` (si no,
`boxQuantile: 0.5`, la caja mediana de los vecinos). La categoría NO es un parámetro de la query. Se toma
`invoiceChannelPerUnit` (con IVA, ARS) del escenario en ese tramo; el MOQ del proveedor queda anotado en `factor`. Tope `radar_precheck_vendure_daily_max`
(300/día ART), 20 s por consulta. Respaldo, si Vendure falla, no está listo (`PRICING_CONFIG_NOT_READY`, `NO_BOX_DATA`),
pasa el tope o no trae precio: el factor de `pricing/price_factor.py`, `precio_cny_moq × mediana(factura / fob) × cambio`,
con desgloses REALES de Vendure (`bulkPriceTierBreakdowns`) guardados en `price_factor_sample` (los que ya leyó la
bandeja, job `price_factor_refresh` 02:00 ART, y si `pm_factor_sample_daily_max` > 0 una muestra diaria del catálogo
activo); por categoría con >= 20 casos, si no global; con medidas, casos de valor por m³ parecido si hay >= 20. Ojo: los de
la bandeja son rojos (factura/fob alto). La respuesta dice cuál se usó (`fuente_precio: "vendure_estimate" | "factor"`) y
`factor` trae el detalle (NCM, origen de la caja y referencias de Vendure, o fuente, n y mediana del factor).
`precio_max_ars` = P_max de `price_diagnosis.price_max_cents`; color y ganancia con `semaforo` (mismos cortes, comisión y
envío).

## Cobertura del semáforo y gasto en IA

- `GET /api/price-monitor/coverage` (sesión del dashboard): activos del catálogo (caché de Vendure; si no se puede leer, la
  última medición), medidos con dato de 7 días o menos, verdes / amarillos / rojos / sin dato / no medibles, rojos firmes y
  los que faltan medir. La corrida de la noche ya mide TODO el catálogo (activos siempre); con `pm_order_reds_first = 1`
  (default 0) arranca por los activos que dieron rojo, después el resto de los activos y al final los apagados, así lo que
  deja afuera el cupo de ML es lo menos urgente.
- `GET /api/llm-usage?days=30` (sesión del dashboard): cada llamada a un modelo (juez del semáforo, juez y medidas del
  estimado con Qwen / MiMo / Gemini, rerank de visión del app con Claude / OpenAI) deja una fila en `llm_usage` (proveedor,
  modelo, tokens, costo estimado, para qué; nunca el prompt). Costo: el que calculó quien llama (precios `PM_LLM_PRICE_*`) o
  la tabla de `app/llm_usage.py`. Resumen por día, propósito y modelo.
  La foto limpia de la oferta del estimado queda con el propósito `estimado_foto` (el costo que informa el endpoint o,
  si no lo informa, `ESTIMATE_PHOTO_USD_PER_IMAGE` por foto). En `apify` va lo anotado en `apify_spend` en la misma
  ventana, por etiqueta: `radar_ml`, el prechequeo y `app_meli_link` (los links de Mercado Libre que `/app/lookup` lee con
  Apify: una fila estimada por corrida lanzada).
- `vision_skip_clip_score` (default 0 = apagado): con un valor (p. ej. 0,90), si el mejor candidato de CLIP llega a ese
  score, su nombre no lo contradice y la foto es la del propio link, `/app/lookup` afirma con CLIP y **no paga** el rerank
  de visión. Medir antes de prenderlo (`calibrate_vision.py`): muy bajo y el app afirma productos parecidos que no son.

## Auditoría de textos del catálogo (SEO, solo lectura)

HG1 del diseño `seo-palabras-diseno.md`. Hugo recorre **todos** los productos de Vendure
(habilitados y deshabilitados), en el canal Argentina (`VENDURE_CHANNEL_TOKEN`) y en el canal
por defecto, con **todas** sus traducciones (`es_AR`, `es`, las que haya), y por cada producto e
idioma marca problemas de texto con reglas fijas, **sin IA**. El resultado queda en la base de
Hugo (`text_audit_run` y `text_audit_item`) y se ve en el dashboard → **Textos (SEO)**.

**Nunca escribe en Vendure.** Lee con una `query` por página de 100 productos y por canal, sin
variantes (no dispara el N+1 de `variantList`): unas 22 lecturas para 1.100 productos, unos segundos.
Cada canal se lee aparte: si uno falla, la corrida queda **incompleta** con el motivo a la vista
y el otro se audita igual. Tiene un tope de 270 s por canal.

### Reglas

| Regla | Qué marca |
|---|---|
| `LARGO` | Nombre de más de 60 caracteres |
| `RELLENO` | Frases de marketing que no aportan búsqueda («Iluminá tus espacios con magia», «súper práctico», «práctico», «comodidad», «sin igual»). «Elegante», «mágico» y «mágica» solo cuentan si encabezan el título: en el medio suelen ser el producto («Traje Elegante», «Cubo Mágico») |
| `COD` | Código de modelo (`C64`, `H6S`, `ZK-7731`), sigla suelta (`SG`), cantidad pegada (`x4u`), medida con asterisco (`98*56cm`), escala mal copiada (`Escala 176`) |
| `MAR` | Marca o personaje de terceros de la lista (`iPhone`, `Kuromi`, `Guide`, `Let's Slim`, `Nespresso`, `everyU`, `Rosen`, `Otamatone`…), en título o descripción; avisa si está solo como «para iPhone». Se compara sin tildes, mayúsculas ni apóstrofos (`Lets Slim`), con el número pegado (`iPhone15`) y por palabra entera. «One Piece» no está: también es la malla enteriza |
| `MARCA_PROPIA` | Informativa: el título nombra a B2BOX (el storefront ya agrega « - B2BOX») |
| `FAB` | El texto coincide con el nombre de fábrica, el modelo o el link del proveedor **de ese producto**, o nombra un sitio de proveedor (1688, Alibaba, AliExpress…). Las medidas del modelo (`25x30cm`, `500 ml`, `5V2A`) no cuentan |
| `SLUG_NO_COINCIDE` | Nombre y URL comparten la mitad o menos de sus palabras (se reescribió uno y quedó el otro) |
| `NOMBRE_ES_CODIGO` | El nombre es `BX…`/`PA…` o el código del producto |
| `ESPACIOS` | Espacio al inicio o al final, espacios dobles, saltos de línea |
| `DUP_EXACTO` | Mismo nombre que otro producto **habilitado** (en el mismo idioma) |
| `DUP_CASI` | Nombre casi igual (Jaccard ≥ 0,65 sobre palabras con contenido) a otro producto habilitado. En una familia de más de 100 nombres casi iguales cada producto se compara con sus 100 vecinos por id: el conteo de esa familia es aproximado |
| `SIN_DESCRIPCION` | Descripción vacía o de menos de 20 caracteres |
| `DESC_CON_HTML_EN_META` | La descripción trae etiquetas HTML, entidades o emojis: la ficha la copia tal cual a la meta description |
| `META_LARGA` | Esa descripción, ya en texto plano, pasa de 160 caracteres |
| `SIN_ES_AR` | El producto no tiene traducción `es_AR` (el canal Argentina no cae a `es`) |

Los duplicados se buscan solo entre productos habilitados: un duplicado que Hugo ya apagó no
cuenta contra el original. `META_LARGA` describe la ficha **de hoy**; cuando el storefront
recorte la meta (SF1) deja de ser un problema real, pero el conteo sirve de línea base.

**Datos del proveedor.** `FAB` compara los textos contra `supplierBusiness`, `supplierSizeModel`
y `supplierLink` del propio producto (el modelo se compara sin medidas ni datos técnicos como
`200W`, `25x30cm` o `XL`). Esos valores **no se guardan, no se loguean y no salen por la API ni por el CSV**:
la regla solo dice «coincide con nombre de fábrica: sí» (o código / link) y en qué parte del
texto. Los objetos que los cargan ocultan los valores en `repr`. Con `LOG_LEVEL=DEBUG` los loggers `gql`, `httpx` y `httpcore`
quedan igual en WARNING: sin eso loguearían la respuesta completa de Vendure (con esos campos) y los headers del login.

### Cómo usarlo

- Dashboard → **Textos (SEO)** → «Auditar ahora» (o `POST /api/seo/text-audit/run`, con la sesión
  del dashboard). Corre en background; 409 si ya hay una, 429 si la última arrancó hace menos de un minuto.
- Corre sola los **lunes 07:30 UTC (04:30 ART)** con reloj persistente (si el proceso estaba caído a esa hora, se
  recupera al arrancar). `SEO_TEXT_AUDIT_CRON_UTC` la cambia; **vacía = sin corrida programada**. En APScheduler el
  `1` del día de la semana es martes: escribir el día con su nombre (`mon`, `tue`…).
- La vista tiene un chip por regla con la cantidad de **productos distintos** (respeta los demás filtros), filtros
  de habilitados / canal / idioma / «solo con problemas», búsqueda por nombre, URL o código, y exporta **CSV** con los
  mismos filtros: UTF-8 con BOM y **`;` como separador** (la coma es el separador decimal en es-AR y Excel abría todo en
  una columna; `?sep=,` o `?sep=tab` para otras herramientas). Las celdas que empiezan con `=`, `+`, `-` o `@` (aunque
  antes tengan espacios o caracteres de control) salen escapadas. Máximo 20.000 filas: si hay más, el dashboard avisa
  (`X-Export-Truncated`, `X-Export-Total`).
- Las listas de **marcas**, **relleno** y **datos técnicos permitidos** se editan en el panel «Listas editables» (sin
  redeploy). Lo guardado reemplaza a la lista de fábrica entera y vale desde la próxima corrida; «Restablecer» vuelve
  a la de fábrica. Cada término tiene hasta 6 palabras. Dejar una lista **vacía** apagaría la regla: el servidor lo
  rechaza (422) salvo `allow_empty: true`, y el dashboard pide confirmación. Cada cambio, restablecimiento y disparo
  manual queda en el `AuditLog` (sección «Todo») con quién lo hizo y qué se agregó o quitó.
- Endpoints (sesión del dashboard): `GET /api/seo/text-audit/summary`, `GET /api/seo/text-audit/items?rule=&enabled=&lang=&channel=&q=&only_issues=&run_id=&page=&page_size=`
  (`enabled`: `all` | `enabled` | `disabled`; `channel`: `all` | `ar` | `solo_default`; `lang`: `-` = sin traducciones),
  `GET /api/seo/text-audit/export.csv` (mismos filtros, `sep=;|,|tab`), `GET|PUT|DELETE /api/seo/text-audit/lists[/{marcas|relleno|tecnicos}]`.
- Se conservan las últimas 8 corridas. Si algo falla, el dashboard muestra el tipo de la excepción y una frase fija
  («TimeoutError: Vendure no respondió en 270 s (canal default)»); el detalle va solo al log del servidor. Un producto con
  datos que rompen una regla se saltea (queda un aviso en la corrida) y una traducción con el idioma repetido se ignora:
  no tiran la corrida. El schema de Vendure sin `supplierBusiness`/`supplierSizeModel` se vuelve a probar en cada corrida.

**Qué sigue (no está hecho):** HG2 en adelante (diccionario, reescritura, aplicar a Vendure). Los typos
(«Biométricacon») y las traducciones literales («fregadero», «flexómetro») quedan para HG4: necesitan
diccionario o corrector.

**Migración y rollback.** Es automática en el arranque (`init_db`): crea las tablas `text_audit_run` y
`text_audit_item` (con su índice único `ix_text_audit_item_run_prod_lang`) y no toca ninguna otra (hay un test
sobre Postgres 16). Las listas editables viven en `settings` (`seo:lista:*`). Para volver el esquema atrás:

```sql
DROP TABLE IF EXISTS text_audit_item;
DROP TABLE IF EXISTS text_audit_run;
DELETE FROM settings WHERE key LIKE 'seo:lista:%' OR key = '_meta:last_run:seo_text_audit';
```

## Estructura

```
backend/
├── app/
│   ├── main.py              # Entry point FastAPI
│   ├── config.py            # Settings (pydantic-settings)
│   ├── vendure/
│   │   └── client.py        # Cliente GraphQL Vendure Admin API
│   ├── dedup/
│   │   ├── url_match.py
│   │   ├── image_hash.py     # pHash (píxeles)
│   │   ├── image_embed.py    # CLIP ONNX (semántico)
│   │   ├── catalog_index.py  # índice vectorial del catálogo
│   │   ├── fuzzy_text.py
│   │   └── orchestrator.py
│   ├── ingest/
│   │   ├── image_from_url.py # saca la foto de una URL de marketplace
│   │   └── browser_fetch.py  # Camoufox: render de una ficha y ListingBrowser (listados)
│   ├── pricing/
│   │   ├── source_check.py   # precio del proveedor (OTAPI) + budget diario
│   │   ├── daily_budget.py   # contador diario con reserva atómica (OTAPI, ML, juez)
│   │   ├── price_monitor.py  # job del semáforo contra ML (modo sombra)
│   │   ├── semaforo.py       # reglas puras: ganancia, color, tramo
│   │   ├── market_ml.py      # API de ML: budget, backoff, vendedores
│   │   ├── market_ml_web.py  # búsqueda web de ML (estado embebido) + cupo y cortes
│   │   ├── market_query.py   # variantes de búsqueda (título, corto, palabras clave)
│   │   ├── oficina_ml.py     # buscador de la oficina: saneo, cola, resultados frescos
│   │   ├── market_match.py   # filtro "mismo producto" (CLIP + nombre)
│   │   ├── market_specs.py   # cantidad, capacidad, medidas y peso (IGUAL → SIMILAR)
│   │   ├── match_feedback.py # "No es el mismo": exclusiones, etiquetas negativas y lecciones del juez
│   │   ├── market_judge.py   # juez IA opcional (OpenAI-compatible)
│   │   ├── store_catalog.py  # indexador incremental de tiendas (sitemap, robots, cupo, dead)
│   │   ├── store_parse.py    # fichas de Tiendanube / JSON-LD y sitemaps (sin red)
│   │   ├── store_robots.py   # robots.txt con comodines
│   │   ├── store_urls.py     # links y fotos de tiendas saneados
│   │   ├── store_match.py    # producto vs tienda: nombre → CLIP → juez → medidas
│   │   ├── judge_images.py   # fotos del juez en base64 (descarga acotada)
│   │   ├── calibrate_market_match.py  # precisión/recall del filtro
│   │   ├── competitor_check.py  # SIN USO: no tiene llamador
│   │   └── diff.py
│   ├── seo/
│   │   ├── text_rules.py     # reglas de texto sin IA (puras)
│   │   ├── lists.py          # marcas, relleno y datos técnicos (editables)
│   │   └── text_audit.py     # corrida: lee Vendure, evalúa, guarda y consulta
│   ├── scheduler/
│   │   └── jobs.py          # APScheduler
│   ├── notifier/
│   │   └── email.py         # SMTP a tech@b2box.pro
│   ├── api/
│   │   ├── routes.py        # /verify, /audit, /products/{id}/check
│   │   ├── oficina_routes.py # /api/oficina/*: cola y resultados de la Mac (x-oficina-key)
│   │   └── seo_routes.py     # /api/seo/text-audit/*: auditoría de textos (solo lectura)
│   └── db/
│       ├── models.py        # SQLModel: PriceHistory, AuditLog
│       └── session.py
├── tools/
│   ├── oficina_ml_search.py                 # runner de la Mac de la oficina (no va en la imagen)
│   └── com.b2box.oficina-ml-search.plist    # launchd, 01:00 ART (ejemplo)
├── scripts/
│   └── check_lock.sh        # verifica que uv.lock esté al día con pyproject.toml
├── uv.lock                  # versiones exactas de producción (ver "Dependencias y lock")
└── tests/
    ├── test_dedup_orchestrator.py
    └── test_pricing_diff.py
```

## Setup local (sin Docker)

```bash
cd backend
uv sync --locked --extra dev      # crea .venv con las versiones EXACTAS de uv.lock
source .venv/bin/activate
cp ../.env.example ../.env
# editar .env con credenciales reales
uvicorn app.main:app --reload
```

(Sin `uv`: `python -m venv .venv && pip install -e ".[dev]"` anda, pero resuelve
las últimas versiones y no las del lock; ver [Dependencias y lock](#dependencias-y-lock).)

Tests: `pytest` desde `backend/` o desde la raíz del repo (hay un `pytest.ini`
que apunta a `backend/tests` con `asyncio_mode=auto`). Solo necesitan
`VENDURE_API_URL` en el entorno (alcanza `https://example.invalid/admin-api`) o
un `backend/.env`; no tocan red ni Vendure.

**CI** (`.github/workflows/tests.yml`): en cada pull request y en cada push a `main` corren en paralelo:

- `lock al día`: `backend/scripts/check_lock.sh` (el mismo chequeo que hace el build de Docker);
- `suite`: toda la suite de backend, con las dependencias exactas del lock (`uv sync --locked --extra dev`), en **una
  sola corrida y en su orden natural** (el mismo que `pytest` en local). No se parte en tandas: hay pruebas que dependen
  de lo que dejó en la base la anterior (la suite comparte una SQLite), y partir por archivos las reordena y hace fallar
  cosas que no tienen que ver con el cambio. Para partirla hay que aislar esas pruebas primero;
- `dashboard compila`: `npm ci && npm run build` en `frontend/`;
- `cuarentena (no frena)`: las pruebas listadas en `backend/tests/ci_quarantine.txt`, cuyo resultado depende de la
  máquina y no del código. Corren y se ve si pasan, pero no ponen la PR en rojo; la suite las saltea. Cada una dice en
  ese archivo por qué está y qué hace falta para sacarla. La lista tiene que tender a vacía.

No usa ninguna credencial. La única prueba que sale a la red es `test_net_guard.py::test_allows_public_https`, que
resuelve `example.com` por DNS (en una máquina sin DNS falla; en el runner de GitHub pasa).

## Dependencias y lock

`backend/pyproject.toml` dice qué rangos acepta la app; `backend/uv.lock` fija la
versión exacta (y el sha256) de cada paquete, incluidas las transitivas. **El
build de Docker instala solo desde el lock**: `uv export --locked` genera la
lista, `pip install --no-deps --require-hashes` la instala. Sin lock, cada
rebuild resolvía las últimas versiones y el 08-oct-2026 eso rompió producción
dos veces (sqlmodel 0.0.48 con las fechas naive, gql 4.4 + httpx2 con Vendure).

- El build **falla** si `uv.lock` no coincide con `pyproject.toml`
  (`The lockfile at uv.lock needs to be updated`). Se arregla con `uv lock`.
- Versiones clave fijadas hoy: gql 4.4.0, anthropic 1.12.1, openai 3.26.1,
  httpx 0.28.1, httpx2 2.13.1, sqlmodel 0.0.44, camoufox 0.5.6.
- Los topes de `pyproject.toml` (`sqlmodel<0.0.45`, `camoufox<0.5.7`) siguen
  valiendo: el lock los respeta, no los reemplaza.
- `uv` se instala solo en el stage de build, desde `ghcr.io/astral-sh/uv` con
  versión y digest fijos (ARG en el Dockerfile; para subirla se cambian los dos).

### Actualizar dependencias

Requiere [uv](https://docs.astral.sh/uv/). Todo desde `backend/`:

```bash
# 1) Subir UN paquete (o varios) y re-resolver solo lo necesario
uv lock --upgrade-package gql            # a la última que permita pyproject
uv lock --upgrade-package "gql==4.4.0"   # a una versión puntual

#    Agregar o cambiar un rango: editar pyproject.toml (o `uv add paquete`) y
#    después `uv lock`. Subir TODO de golpe (`uv lock --upgrade`) casi nunca
#    conviene: es justo lo que rompió el 08-oct.

# 2) Instalar lo nuevo y correr la suite completa
uv sync --locked --extra dev
VENDURE_API_URL=https://example.invalid/admin-api pytest -q

# 3) Chequear que el lock quedó al día (es la misma verificación que hace el build)
scripts/check_lock.sh

# 4) Commitear pyproject.toml y uv.lock JUNTOS, PR, merge a main, redeploy
git add pyproject.toml uv.lock
```

Revisá el diff de `uv.lock` en el PR: un `--upgrade-package` de un paquete que
mueve diez más (por ejemplo `anthropic` arrastrando `httpx2`) es la señal para
probar con más cuidado.

Para probar el build como lo haría Coolify, sin el extra de Camoufox (más
rápido): `docker build -f backend/Dockerfile -t hugo-test .` desde la raíz; con
Camoufox, agregar `--build-arg INSTALL_BROWSER=true`.

Lo que **todavía no** está fijado: la imagen base (`python:3.11-slim`), los
paquetes de apt, el `npm install` del frontend (hay `package-lock.json`, pero el
Dockerfile no usa `npm ci`), el binario de Firefox que baja `camoufox fetch` y
el `hatchling` que empaqueta el proyecto. Ninguno cambia las versiones de las
deps de Python.

## Run con Docker (recomendado para producción)

Requisitos: Docker + Docker Compose v2.

```bash
# 1) Asegurate que .env existe en la raíz del proyecto (mismo nivel que docker-compose.yml)
cp .env.example .env
# editar .env con las credenciales reales

# 2) Build + up en segundo plano
docker compose up -d --build

# 3) Ver logs en vivo
docker compose logs -f hugo

# 4) Verificar que está sano
curl http://localhost:8000/health
# → {"status":"ok","agent":"hugo"}

# 5) Disparar una auditoría on-demand (sin esperar al scheduler)
curl -X POST http://localhost:8000/audit
```

**Persistencia**: la DB vive en **Supabase** (Postgres managed). Sobrevive a
`docker compose down`, rebuilds, redeploys y a borrar el container completo.

**Updates** (cuando haya código nuevo):

```bash
git pull
docker compose up -d --build
```

Las migraciones de schema (columnas nuevas) son automáticas: al arrancar, Hugo
detecta columnas faltantes en las tablas existentes y hace `ALTER TABLE ADD COLUMN`.
No vas a tener que borrar la DB cada vez que crezca el modelo.

## Deploy en Coolify

1. **Conectar el repo** a Coolify (Settings → Sources → tu GitHub).
2. **Crear nuevo Resource** → "Application" → seleccionar este repo.
3. **Build pack**: Docker Compose (Coolify detecta el `docker-compose.yml` solo).
4. **Variables de entorno**: copiar el contenido de tu `.env` local en
   Coolify → Environment Variables. Las críticas:
   - `HUGO_ENV=production` (activa los chequeos estrictos de seguridad) —
     **no** copiar el `development` del `.env` local. Con `development` el
     login deja de ser obligatorio (sin método de login configurado, el panel
     entero —auditoría, config, `/docs`— queda abierto a internet), la
     allowlist vacía deja entrar a todos y las API keys débiles valen.
   - `SUPABASE_URL` + `SUPABASE_ANON_KEY` — login del dashboard vía el Supabase
     Auth de Cloud_B2BOX (mismos usuarios que Paco). Sin esto (o sin
     `DASHBOARD_PASSWORD`) no hay login y con `HUGO_ENV=production` Hugo no
     arranca, a propósito.
   - `DATABASE_URL` (Supabase Session Pooler, ver más abajo)
   - `VENDURE_API_URL`, `VENDURE_BEARER`, `VENDURE_CHANNEL_TOKEN`
   - `HUGO_API_KEYS` y `SUPABASE_ALLOWED_EMAILS` (ver *Seguridad*)
   - `RAPIDAPI_KEY`
   - `ALERT_SMTP_*` y `ALERT_EMAIL_TO`

   **Usuario de Vendure.** Lo único que Hugo escribe en Vendure es el flag
   `enabled` de un producto (`updateProduct`); el resto es lectura del catálogo.
   `VENDURE_BEARER` / `VENDURE_USER` deberían ser de un administrador con un
   **rol acotado al catálogo** (permisos `ReadCatalog` + `UpdateCatalog` del
   canal), no un SuperAdmin: si la credencial se filtra, el daño queda en
   productos y no llega a pedidos, clientes ni configuración. Esto es
   configuración en el admin de Vendure (Settings → Roles), no código de Hugo.
5. **Domain**: asignar un dominio (ej. `hugo.b2box.app`) en Coolify.
6. **Deploy**.

Updates futuros: cada `git push` a `main` puede gatillar redeploy automático
si activás el webhook en Coolify.

## Connection string de Supabase

Para `DATABASE_URL`, ir a Supabase Dashboard:

1. Project Settings → Database → **Connection pooling**
2. Modo: **Session** (puerto `5432` vía pooler — soporta DDL para migraciones)
3. Copiar el URI y reemplazar `[YOUR-PASSWORD]` con la pass de la DB
4. Cambiar el prefijo `postgresql://` por `postgresql+psycopg://`

Resultado típico:

```
postgresql+psycopg://postgres.<project>:<pass>@aws-0-<region>.pooler.supabase.com:5432/postgres
```

### Radar de Luis: oferta en ML por palabra (`POST /radar/ml-supply`)

Luis pregunta cuántas publicaciones hay en Mercado Libre Argentina por palabra para calcular la escasez
(`e_ml = 1 − clamp(log10(N+1)/4, 0, 1)`). Lo resuelve `pricing/radar_ml_supply.py` con el actor
`lergassy/mercadolibre-reviews-scraper` (modo `search`): una fila `type:"product"` por término con `totalResults`
(ML lo corta en 9.999). La API oficial no sirve: `/sites/MLA/search` da 403 con el token de Hugo y `/products/search`
cuenta fichas de catálogo con techo 10.000.

- **Auth:** `X-API-Key` de `HUGO_API_KEYS`, igual que `/verify` (cliente `luis`).
- **Pedido:** `{"terms": [...], "source": "luis"}`, 1 a 20 términos de 1 a 100 caracteres (con strip; los repetidos
  exactos se unifican; campos de más → 422). `term` vuelve con el texto que mandó Luis.
- **Una corrida de Apify por pedido** con todos los términos sin caché, `maxTotalChargeUsd = 0,01 × términos + 0,05`,
  timeout 240 s: el pedido puede tardar ~4 min. El actor tiene que correr con `LIMITED_PERMISSIONS`.
- **Siempre 200.** Un término sin total válido vuelve `ok:false`, `total:null` con `error` corto. Nunca un 0 inventado.
- **Caché** de 7 días por término normalizado (lower, strip, espacios colapsados) en `radar_ml_supply_cache`.
- **Tope diario** de términos pagos: `HUGO_RADAR_ML_DAILY_CAP` (default 300, día UTC) → `error:"tope diario"`.
- **Gasto:** cada corrida lanzada queda en `apify_spend` (etiqueta `radar_ml`) con el `usageTotalUsd` de Apify, o
  estimado (USD 0,0025 por fila cobrada, `estimated = true`) si no viene. **Tope mensual** `HUGO_RADAR_APIFY_MONTHLY_USD`
  (default 3, mes calendario UTC): si lo gastado + el techo de la corrida lo pasa, no corre → `error:"tope mensual de Apify"`.
  `budget` en la respuesta trae `used_today`, `daily_cap`, `apify_usd_month`, `apify_usd_cap_month` y `apify_usd_today`;
  `GET /radar/ml-supply/usage` (misma auth) da el gasto por día de los últimos 30 días y el del mes.
- **Key de Apify:** `HUGO_RADAR_APIFY_TOKEN` si está, si no `APIFY_TOKEN`. Sin ninguna → `error:"apify no configurado"`.
  Recomendado: en Apify Console → API & Integrations crear una key con nombre (p. ej. `hugo-radar-ml`) con permiso
  **Run** solo sobre el actor `lergassy/mercadolibre-reviews-scraper`; así el gasto se separa del resto de Hugo y la key no
  sirve para otra cosa. La key va solo en el header `Authorization`: nunca a logs ni a respuestas.

## Endpoints

- `GET  /health` — liveness probe (lo usa el healthcheck de Docker)
- `POST /verify` — Paco/Luis preguntan si un candidato es duplicado
- `POST /radar/ml-supply`, `GET /radar/ml-supply/usage` — radar de Luis: oferta en ML por palabra y su gasto (ver su sección)
- `POST /radar/precheck`, `GET /radar/precheck?refs=` — prechequeo de Luis antes de Paco (ver su sección)
- `GET /api/price-monitor/coverage`, `GET /api/llm-usage` — cobertura del semáforo y gasto en IA (sesión del dashboard)
- `POST /audit?target=all|duplicates|prices` — auditoría on-demand
- `GET  /products/{id}/check` — chequea un producto puntual (precio fuente)
- `GET  /audit-log?limit=N` — últimas N acciones (para dashboard)
- `POST /app/lookup` — el b2box app manda una URL: PA + comprar ahora, o pedido a Cloud
- `GET  /app/index-status` — si el índice de imágenes ya está listo
- `POST /app/index-rebuild` — fuerza la reconstrucción del índice
- `/api/price-monitor/*` — semáforo de precios contra ML (ver su sección)
- `/api/seo/text-audit/*` — auditoría de textos del catálogo, solo lectura (ver su sección)
- `GET /api/oficina/ml-queue`, `POST /api/oficina/ml-results` — buscador de la oficina; se autentican con `x-oficina-key`
  (`OFICINA_SEARCH_KEY`), no con la cookie del dashboard; 404 sin la variable (ver su sección)
- `POST /api/vendure/events` — avisos de Vendure al guardar (recálculo del semáforo en segundos); se autentica con
  `X-Hugo-Events-Key` (`VENDURE_EVENTS_KEY`), no con la sesión del dashboard.

Los tres `/app/*` se autentican con `X-API-Key` (igual que `/verify`). Hay una
key **por cliente** en `HUGO_API_KEYS="luis:xxx,cloud:yyy,b2box-app:zzz"`: Hugo
loguea el nombre del cliente en cada request autenticado y cada key se rota por
separado. `HUGO_API_KEY` (una sola key compartida) sigue valiendo como cliente
`legacy`; `GET /api/debug-config` lista los nombres configurados (nunca las keys)
y pide las dos cosas: sesión del dashboard **y** la `X-API-Key` de un cliente
admin. Admin es el cliente que se llame como diga `HUGO_ADMIN_CLIENTS` (default
`admin`, o sea una entrada `admin:<key>` en `HUGO_API_KEYS`); con la key de Luis,
de Cloud, del app o la `legacy` responde 403, y también si la key del admin la
comparte un cliente que no es admin.

### `POST /app/lookup`

```jsonc
// request — alcanza con `url`; `image_url` es para cuando el app ya subió la foto.
// `client` solo se usa si NO lo tenemos (es lo que pide el formulario de Cloud).
{
  "url": "https://articulo.mercadolibre.com.ar/MLA-123-lampara-led",
  "image_url": null,
  "note": "lo quiero en negro",
  "client": {
    "name": "Juan Pérez", "email": "juan@ejemplo.com", "phone": "+5491155551234",
    "country": "Argentina", "quantity": "200 u"
  }
}
```

```jsonc
// response — lo tenemos
{
  "status": "found", "found": true,
  "confidence": 0.94, "matched_by": ["image_embed"],
  "image_url": "https://http2.mlstatic.com/…jpg",
  "product": {
    "product_id": "42", "name": "Lámpara LED táctil",
    "product_code": "BX-1001",          // código del producto
    "pa": "PA-1001-BL",                 // PA = código de la 1ra variante
    "price_cents": 189900, "currency": "ARS",
    "variants": [{ "id": "101", "name": "Blanco", "pa": "PA-1001-BL", "price_cents": 189900 }],
    "buy_now_url": "https://b2box.app/ar/products/lampara-led-tactil"
  }
}
```

```jsonc
// response — no lo tenemos: se abrió la consulta en Cloud
{ "status": "not_found", "found": false,
  "cloud_request": { "sent": true, "request_id": "<uuid de form_app_consultations>" },
  "suggestion": { "product_id": "42", "score": 0.82 } }  // casi-match, si lo hubo

// response — no lo tenemos pero faltan datos del cliente: el app los pide y reintenta
{ "status": "not_found",
  "cloud_request": { "sent": false, "missing_fields": ["client.email", "client.phone"] } }
```

### Integración del app: mirá `action`, no `status`

La respuesta trae `action` y `message`. El app decide la pantalla con `action`
solo — no hace falta interpretar combinaciones de `status` + `cloud_request` +
`product`. `message` ya viene redactado para mostrárselo al cliente.

| `action` | Qué hace el app |
|---|---|
| `show_product` | Muestra el producto: PA, precio y botón "comprar ahora" |
| `confirm_product` | Muestra `suggestion` y pregunta "¿es este?". Si el cliente dice que no, repetir el lookup con `reject_suggestion: true` |
| `ask_photo` | Pide una foto del producto y reintenta el lookup con `image_url` |
| `ask_client_data` | Pide nombre, email y teléfono, y reintenta con `client` |
| `retry_later` | Avisa que reintente en unos minutos |
| `none` | Muestra `message` y listo |

**Por qué se pregunta en vez de afirmar.** Medido con productos reales del
catálogo: los aciertos caen entre 0.84 y 0.87 y el ruido en 0.80. Cuatro
centésimas de margen no alcanzan para decirle a un cliente "sí, lo tenemos" —
equivocarse ahí es peor que no encontrarlo. Por eso arriba de
`EMBED_MATCH_THRESHOLD` (0.88) se afirma, y entre `EMBED_SUGGEST_THRESHOLD`
(0.82) y ese valor se pregunta. El cliente resuelve en un toque lo que el modelo
no puede decidir solo.

Mientras hay una pregunta abierta **no se abre la consulta en Cloud**: si el
candidato resulta ser el correcto, ese pedido nacería muerto y alguien tendría
que descartarlo a mano. Cuando el cliente dice que no, el app repite el lookup
con `reject_suggestion: true` y ahí sí se abre — con el candidato descartado
anotado, para que nadie vuelva a proponer lo mismo.

**MercadoLibre necesita el paso de la foto.** ML no le contesta a un servidor y su
API no ofrece leer publicaciones de otros vendedores — no es falta de permisos ni
de certificación: ese scope no existe. Ver `ingest/meli.py`. Los links de ML
devuelven `action: "ask_photo"`, y con la foto del cliente el flujo sigue normal.
Las fichas de catálogo de ML (`/p/MLA…`) sí se leen por la API oficial.

El flujo completo del caso ML queda así:

```
cliente pega link de ML  → action: "ask_photo"
cliente sube una foto    → mismo lookup + image_url → action: "show_product"
```

Otros `status`: `"indexing"` (el índice se está construyendo — reintentar, **no**
se abre pedido), `"no_image"` (no se pudo sacar ninguna foto) y `"site_blocked"`
(el sitio bloquea a los servidores).

## Seguridad

- **`HUGO_ENV=production` es el interruptor.** Activa todo lo que sigue:
  secretos obligatorios al arranque (login del dashboard + al menos una API key
  que parsee), allowlist fail-closed, `503` en `/verify` y `/app/*` si ninguna
  key es válida, y descarte de keys placeholder o de menos de 24 caracteres.
  Con `development` (el default del código) todo eso es solo un warning. Por
  eso `docker-compose.yml` —lo que deploya Coolify— lo define con default
  `production`; en local el `.env` lo pisa con `development`.
- **Login del dashboard**: Supabase Auth de Cloud_B2BOX (mismos usuarios que
  Paco). `SUPABASE_ALLOWED_EMAILS` es la allowlist de quién entra y es
  **fail-closed en producción**: con `HUGO_ENV=production` y la variable vacía,
  todo login responde `403` con un texto genérico ("login deshabilitado por
  configuración"); el motivo exacto queda en el log del servidor. Hugo
  arranca igual (no es un restart loop) y `/verify` y `/app/*` siguen andando
  con su API key. Para abrir a todos los usuarios de Cloud_B2BOX hay que
  decirlo a propósito: `SUPABASE_ALLOWED_EMAILS=*`. En development, vacía =
  abierta, con warning.
- **Clientes máquina** (`/verify`, `/app/*`): una API key por cliente en
  `HUGO_API_KEYS` (ver arriba). Comparación en tiempo constante; el nombre del
  cliente queda en el log de cada request.
- **IP del cliente** (rate limit de `/verify`, lockout del login): se toma del
  último hop confiable de `X-Forwarded-For` según `TRUSTED_PROXY_HOPS`
  (1 = Traefik de Coolify, 0 = sin proxy). El primer valor del header lo
  escribe el cliente y no se le cree; si la cadena viene más corta que lo
  configurado se usa la IP del socket. `2` (Cloudflare delante de Traefik)
  **solo** si Traefik acepta tráfico únicamente desde los rangos de Cloudflare;
  si no, quien le pegue directo con un header armado elige su propia IP. No
  subirlo "por las dudas".
- **Descargas a servidores de terceros** (`net_guard.safe_get`: fotos de
  catálogo, de ML y de tiendas para pHash y CLIP, y las páginas de las tiendas):
  anti-SSRF (el host tiene que resolver a una IP pública, también en cada
  redirect), tope de bytes leído en streaming, y solo se acepta sin comprimir o
  con UNA capa de gzip (descomprimida por Hugo con tope; un gzip roto, truncado
  o de varios miembros da `BadEncoding`). Los headers se conservan en bytes: uno
  no ASCII ya no rompe la descarga. Las fotos pesan hasta 8 MB, se rechazan las
  de más de 16 MP (JPEG: 40 MP, decodificado ya reducido) y cada una tiene un
  tope **total** de 30 s (12 s con un cliente esperando, como `/app/lookup`);
  el timeout de httpx es por chunk y un servidor que gotea un byte cada tanto
  lo esquivaba.

## Variables de entorno

Ver `.env.example`. Las críticas:

- `VENDURE_API_URL`, `VENDURE_BEARER`, `VENDURE_CHANNEL_TOKEN` — Vendure Admin API.
- `RAPIDAPI_KEY` — proxy a 1688 vía OTAPI (sin esto Hugo no puede consultar precios fuente).
- `ALERT_SMTP_*`, `ALERT_EMAIL_TO` — notificaciones por email.
- `ALERT_WEBHOOK_URL` — opcional, Slack/Discord/n8n/CallMeBot.
- `HUGO_ENV=production` — activa los chequeos estrictos (secretos obligatorios, allowlist fail-closed).
- `HUGO_API_KEYS` — una API key por cliente (`luis:…,cloud:…,b2box-app:…`).
- `SUPABASE_ALLOWED_EMAILS` — quién entra al dashboard; `*` para todos. Vacía en producción = nadie.
- `TRUSTED_PROXY_HOPS` — proxies confiables delante de Hugo (default 1).
- `DEDUP_*_THRESHOLD` — umbrales de confianza de cada estrategia (0-1).
- `PRICE_DRIFT_THRESHOLD` — % mínimo de variación que dispara alerta.
- `AUDIT_INTERVAL_HOURS` — cada cuánto corre la auditoría completa.
- `STORE_INDEX_CRON_UTC` (default `20 3 * * *`), `STORE_USER_AGENT`, `STORE_REQUEST_DELAY_MIN_S` /
  `STORE_REQUEST_DELAY_MAX_S` (2 / 3), `STORE_DEAD_RETRY_DAYS` (30), `STORE_DEAD_MIN_DAYS_5XX` (3),
  `STORE_MAX_STORES` (20), `STORE_TRUSTED_IMAGE_HOSTS` (default `*.bidcom.com.ar`; dominios de fotos extra
  que un administrador autoriza, separados por comas, con la misma sintaxis que `image_hosts`:
  `host`, `*.dominio` o `acdn*.dominio`) — indexado de las tiendas.
- `MELI_CLIENT_ID`, `MELI_CLIENT_SECRET` — app de Mercado Libre (el semáforo no corre sin esto).
- `APIFY_TOKEN` (vacío = apagado), `APIFY_MELI_ACTOR`, `APIFY_MELI_TIMEOUT_S` (default 90) — último recurso
  para los links de ML que la API no resuelve (ver "Apify como último recurso para links de ML").
- `APIFY_1688_ACTOR`, `APIFY_1688_BUILD` (vacío = default del actor), `APIFY_1688_HEDGE_AFTER_S` (default 12)
  — búsqueda en 1688 por foto (ver "Apify: búsqueda en 1688 por foto").
- `PRICE_MONITOR_CRON_UTC` — horario del semáforo (default `0 6 * * *`).
- `PM_REVIEW_EMAILS` — destinatarios del resumen diario de la bandeja de Pao (coma; vacío = no se manda).
  `PRICE_REVIEW_DIGEST_CRON_UTC` (default `30 11 * * *` = 08:30 ART), `HUGO_PUBLIC_URL`, `VENDURE_ADMIN_PRODUCT_URL`,
  `STOREFRONT_PRODUCT_URL` — links opcionales (https).
- `SEO_TEXT_AUDIT_CRON_UTC` — horario de la auditoría de textos (default `30 7 * * mon`, lunes 04:30 ART;
  vacía = sin corrida programada). El día de la semana con su nombre: en APScheduler `1` es martes.
- `PRICE_MONITOR_RETENTION_DAYS` — días de historial del semáforo que se conservan
  (default 180; siempre queda el último snapshot de cada producto; 0 = nunca).
- `BROWSER_LISTING_RECYCLE_AFTER` — páginas de listado antes de relanzar Firefox (default 75).
- `OFICINA_SEARCH_KEY` — key del buscador de la oficina (>= 32 caracteres; usá la que genera `tools/oficina_ml_search.py --init`). Sin ella
  los endpoints `/api/oficina/*` no existen (404). `OFICINA_RESULT_TTL_DAYS` (default 7): cuánto vale un resultado de la oficina.
- `MOTOR_PROHIBIDOS_URL`, `MOTOR_PROHIBIDOS_KEY` — la lista de lo que no vendemos en la nube (opcional; las dos o
  ninguna). Sin ellas se usa `app/prohibidos.yaml`. `PROHIBIDOS_GATE` (1) y `PROHIBIDOS_VERIFY` (0) son los defaults de
  los dos interruptores (también en Configuración).
- `MOTOR_EVENTOS_URL`, `MOTOR_EVENTOS_KEY` — a dónde se avisan los cambios de estado de un producto con hilo (opcional; las
  dos o ninguna; la clave va en la cabecera `x-radar-key`). `FAST_READY_ENABLED` (0), `FAST_READY_DAILY_MAX` (20) y
  `FAST_READY_APIFY_DAILY_MAX` (20) son los defaults de la vía rápida (también en Configuración).
- `ADMIN_AI_USAGE_URL`, `ADMIN_AI_USAGE_KEY` — Gastos de IA de la nube (`ai-usage-ingest`, las mismas que Paco): cada 15 min se manda
  lo nuevo de `llm_usage` y `apify_spend` (`app/ai_usage_report.py`). Opcional; las dos o ninguna; la URL tiene que ser https.
  `HUGO_AI_USAGE_FEATURE` (default `hugo`) es el nombre con el que aparece.
- `VENDURE_EVENTS_KEY` — key de los avisos de Vendure al guardar (`POST /api/vendure/events`, header `X-Hugo-Events-Key`;
  32 caracteres o más y al menos 12 distintos, por ejemplo `openssl rand -hex 32`). La misma va en Vendure como
  `HUGO_EVENTS_KEY`, con `HUGO_EVENTS_URL` = la URL exacta sin `/` final. Vacía o floja = 404 y el recálculo queda con el
  sondeo (minutos).
- `BROWSER_PROXY` (`http://user:pass@host:port`, residencial), `BROWSER_FETCH_ENABLED=true`
  e `INSTALL_BROWSER=true` (build) — el navegador (Camoufox) que usan /verify, /app/lookup
  y la búsqueda web de ML del semáforo. **Sin `BROWSER_PROXY` la búsqueda web queda apagada.**
- `PM_LLM_BASE_URL`, `PM_LLM_API_KEY`, `PM_LLM_MODEL` — juez IA opcional del semáforo
  (opcionales: `PM_LLM_IMAGE_MODE`, `PM_LLM_EXTRA_BODY` y el respaldo `PM_LLM_FALLBACK_*`; ver "Juez IA"). El mismo modelo revisa las medidas antes de
  que el portón active solo un verde (ver «Todo el catálogo apagado y la guarda de medidas»).
- `VENDURE_MASTER_BOX_FIELDS` — custom fields de la caja master en la variante (largo, ancho, alto, peso bruto, piezas,
  CBM; separados por coma). Default `ctnLength,ctnWidth,ctnHeight,ctnGrossWeight,pcsPerCtn,cbmPerCtn`. Vacío = no se lee.
