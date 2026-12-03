// Tipos de las respuestas de la API de Hugo. Reflejan lo que arma
// `_humanize()` y los endpoints en backend/app/api/routes.py.

export type Tone = "warning" | "danger" | "info" | "muted";

export interface ProductRef {
  id: string | null;
  name: string | null;
  code: string | null;
  image_url?: string | null;
  source_url?: string | null;
}

export interface PriceSnapshot {
  price_cents: number | null;
  currency?: string | null;
}

// Qué hace "Confirmar duplicado" con este evento. Un flag de /verify no tiene
// nada que apagar (el candidato nunca entró a Vendure); uno de la auditoría de
// catálogo apaga el producto más nuevo y conserva el canónico.
export interface DuplicateSemantics {
  disable_target_id: string | null;
  canonical_product_id: string | null;
  vendure_action: "disable" | "none";
}

export interface AuditEvent {
  id: number;
  action: string;
  source: string | null;
  title: string;
  icon: string;
  tone: Tone;
  dismissed: boolean;
  // Consulta dedup_only: Hugo no mandó a Paco (lo hace quien consultó); sin "Reintentar".
  dedup_only?: boolean;
  product: ProductRef;
  related_product: ProductRef | null;
  detail: string | null;
  note: string | null;
  before: PriceSnapshot | null;
  after: PriceSnapshot | null;
  confidence: number | null;
  created_at: string | null;
  duplicate?: DuplicateSemantics | null;
}

export interface AuditLogResponse {
  items: AuditEvent[];
  total: number;
  skip: number;
  limit: number;
  has_more: boolean;
}

export interface SectionInfo {
  label: string;
  count: number | null;
}

export type SectionsResponse = Record<string, SectionInfo>;

export interface StatusResponse {
  agent: string;
  status: string;
  now: string;
  metrics: {
    products_tracked: number;
    snapshots_total: number;
    alerts_last_24h: number;
    duplicates_last_7d: number;
    audit_in_progress: { prices?: boolean; duplicates?: boolean };
  };
  last_audit: string | null;
  recent_events: AuditEvent[];
}

export interface Setting {
  key: string;
  group: string;
  label: string;
  description: string;
  type: "float" | "int" | string;
  value: number;
  default: number;
  min: number;
  max: number;
  step: number;
  modified: boolean;
}

export interface HistoryEvent extends AuditEvent {}

export interface HistoryResponse {
  product_id: string;
  current_state_in_vendure: {
    exists_in_vendure: boolean | null;
    enabled: boolean | null;
    error?: string;
  };
  total_events: number;
  events: HistoryEvent[];
}

export interface HealthMetrics {
  otapi_budget: { used: number; budget: number; remaining: number };
  price_monitor?: PriceMonitorSummary;
  paco: { passed: number; failed: number; success_rate: number | null };
  duplicates: { pending_flagged: number; disabled_total: number };
  quality_pending: number;
  errors_pending: number;
  image_hash_cache: { in_memory: number; persisted: number };
  last_price_snapshot: string | null;
  last_dedup_marker: string | null;
}

export interface BulkConfirmResult {
  would_disable?: number;
  would_confirm_only?: number;
  preview_ids?: string[];
  disabled?: number;
  confirmed_only?: number;
  skipped_already_disabled?: number;
  failed?: number;
}

export type AuditTarget =
  | "prices"
  | "duplicates"
  | "quality"
  | "pa_variants"
  | "bx_no_image"
  | "all";

// ─── Comparador de proveedores de visión ───────────────────────────
// CLIP arma la lista corta y cada proveedor decide sobre la MISMA lámina de
// candidatos. `answered:false` es "el proveedor no pudo responder", que es
// distinto de `found:false` ("miró y dijo que ninguno es").

export interface VisionVerdict {
  answered: boolean;
  found: boolean;
  product_id?: string | null;
  product_name?: string | null;
  product_code?: string | null;
  image_url?: string | null;
  confidence?: number;
  reason?: string;
  model?: string;
  elapsed_ms?: number;
}

export interface VisionCandidate {
  id: string;
  name: string;
  product_code: string | null;
  clip_score: number;
  image_url: string | null;
}

export interface VisionCompare {
  status: string;
  title?: string;
  marketplace?: string;
  canonical_url?: string;
  // El link estaba bloqueado y el producto se resolvió por nombre: la foto
  // puede ser la de otro producto parecido, no la que mandó el cliente.
  approximate?: boolean;
  all_images?: string[];
  query_images?: string[];
  vision_images?: string[];
  candidates?: VisionCandidate[];
  verdicts?: Record<string, VisionVerdict>;
  index?: Record<string, unknown>;
}

// ─── Semáforo de precios contra Mercado Libre (modo sombra) ────────
// Reflejan price_monitor.run_to_dict / snapshot_to_dict / summary.

export type SemaforoColor = "verde" | "amarillo" | "rojo" | "sin_dato";
// Chips y filtro `color=` de la tabla: los cuatro del semáforo y "No medible" (en la base son
// sin_dato, pero no se pueden medir: sin precio en Vendure, sin foto, sin nombre, otra moneda).
export type ColorFilter = SemaforoColor | "no_medible";
export type Unmeasurable = "sin_precio" | "moneda" | "sin_foto" | "sin_nombre";
export type MlStatus = "ok" | "no_data" | "failed" | "skipped";

export interface PriceMonitorRun {
  id: number;
  started_at: string | null;
  finished_at: string | null;
  status: "running" | "ok" | "degraded" | "failed" | "skipped";
  mode: number;
  trigger: string;
  total_products: number;
  processed: number;
  counts: Record<MlStatus, number>;
  // "sin_dato" sin los no medibles, que vienen aparte (corridas viejas: sin no_medible).
  colors: Record<SemaforoColor, number> & { no_medible?: number };
  pct_no_data: number | null;
  pct_failed: number | null;
  ml_requests_used: number;
  llm: {
    calls: number;
    input_tokens: number;
    output_tokens: number;
    cost_usd: number;
    // Llamadas sin veredicto (error, vacía, ilegible), consultas que no se hicieron y por qué
    // (tope diario, parte del tope de la API, fotos, juez cortado) y el motivo del corte.
    // Corridas viejas: sin campo.
    failures?: number;
    skipped?: { cap: number; api: number; photos: number; cut: number };
    cut?: string | null;
  };
  resumed_count: number;
  error: string | null;
  // Fuente "ML web" (búsqueda en listado.mercadolibre.com.ar). Corridas viejas: sin campo.
  web?: {
    status: string | null;
    searches: number;
    bytes: number;
    blocked: number;
    n_ok: number;
    bytes_per_search: number | null;
  };
  n_con_similares?: number;
  // Búsquedas web de la Mac de la oficina: productos con resultado fresco al empezar la corrida y
  // los que terminaron con precio por eso (n_lens_ok: de esos, los que ganó una consulta de Google Lens).
  // Corridas viejas: sin campo.
  oficina?: { fresh: number; n_ok: number; n_lens_ok?: number };
  // Productos que resolvió con un IGUAL con precio cada búsqueda de la API de ML
  // (titulo | corto | claves | inicio). Corridas viejas: sin campo o vacío.
  variants?: Record<string, number>;
  // Color ESTIMADO por similares (aparte del real) y productos con solo diferentes.
  estimated?: { verde: number; amarillo: number; rojo: number };
  solo_diferentes?: number;
  // Por fuente (Mercado Libre y cada tienda): productos con idéntico / similar / solo diferentes / nada.
  sources?: Record<string, SourceStats>;
}

// De dónde salió una publicación y cómo se decidió que es (o se parece a) lo nuestro.
export type MatchOrigin = "api" | "web" | "oficina";
export type MatchCategory = "igual" | "similar" | "diferente";
// Qué devolvió ML para un producto: idéntico (con o sin precio que cuente), solo
// similares, solo diferentes, o nada ("sin dato" de verdad).
export type MatchState = "igual" | "igual_sin_precio" | "similar" | "diferente" | "ninguno";
export type WebState = "ok" | "empty" | "blocked" | "error" | "budget" | "off";

export interface ListingSpecs {
  quantity?: number;
  capacity_ml?: number[];
  dims_cm?: number[][];
  weight_kg?: number[];
}

// Una publicación de ML: IGUAL (cuenta para el color) o SIMILAR (solo se muestra).
// Los campos nuevos faltan en las corridas anteriores.
export interface MatchedListing {
  ml_id: string;
  title: string;
  permalink: string;
  listings: number;
  min_cents: number;
  median_cents: number;
  source: string | null;
  image_score: number | null;
  name_score: number | null;
  confidence: number | null;
  origin?: MatchOrigin;
  category?: MatchCategory;
  reason?: string;
  differences?: string[];
  // Avisos que no cambian el veredicto (p. ej. "medida dudosa en Vendure").
  notes?: string[];
  // Similares: ¿cuenta para el color estimado? Solo los confirmados (juez, medidas o una
  // persona) sin diferencia de cantidad ni de capacidad y con precio en pesos.
  in_estimate?: boolean;
  brand?: string | null;
  image_url?: string | null;
  seller?: string | null;
  sold_quantity?: number | null;
  price_cents?: number | null;
  specs?: ListingSpecs;
}

// Medidas nuestras de Vendure (cm y kg).
export interface OurSpecs {
  length?: number;
  width?: number;
  height?: number;
  weight?: number;
  box_length?: number;
  box_width?: number;
  box_height?: number;
  box_weight?: number;
}

export interface PriceMonitorSnapshot {
  id: number;
  // Solo con el filtro «Descartados»: quién lo descartó, cuándo y por qué.
  discarded?: { by: string | null; at: string; reason: string | null } | null;
  run_id: number;
  product: {
    id: string;
    name: string | null;
    code: string | null;
    image_url: string | null;
    slug: string | null;
    enabled?: boolean;
  };
  variant_id: string | null;
  captured_at: string | null;
  ml_status: MlStatus;
  ml_error: string | null;
  ml_median_cents: number | null;
  ml_min_cents: number | null;
  ml_listing_count: number;
  ml_seller_count: number;
  ml_currency: string | null;
  matched_listings: MatchedListing[];
  // Idénticos sin un precio que cuente (se muestran con los idénticos, no suman a la mediana).
  unpriced_listings?: MatchedListing[];
  similar_count?: number;
  similar_listings?: MatchedListing[];
  // Publicaciones DIFERENTES: se guardan y se muestran con su precio, no cuentan para nada.
  other_count?: number;
  other_listings?: MatchedListing[];
  match_state?: MatchState | null;
  // Color ESTIMADO por la mediana de los similares (solo si no hay idéntico). No es el color real.
  estimated_color?: SemaforoColor | null;
  // Buscado en ML y nadie lo vende igual ni parecido: se muestra y se cuenta como verde.
  sin_competencia?: boolean;
  estimated_margin_pct?: number | null;
  estimated_median_cents?: number | null;
  estimated_listing_count?: number;
  estimated_from?: "similar" | null;
  match_origin?: MatchOrigin | null;
  // Qué búsqueda de la API de ML encontró el idéntico (titulo | corto | claves | inicio).
  ml_variant?: string | null;
  web_state?: WebState | null;
  // "oficina" si el estado de la web lo dejó la búsqueda de la Mac de la oficina (no el servidor).
  web_via?: "oficina" | null;
  web_searches?: number;
  web_bytes?: number;
  our_specs?: OurSpecs | null;
  match_source: string | null;
  match_confidence: number | null;
  image_score_max: number | null;
  name_score_max: number | null;
  candidates_count: number;
  ambiguous_count: number;
  our_price_cents: number | null;
  tier_used: string | null;
  commission_pct: number | null;
  shipping_cents: number | null;
  est_margin_pct: number | null;
  color: SemaforoColor;
  prev_color: SemaforoColor | null;
  // Por qué no se puede medir (null = medible; filas viejas: sin campo).
  unmeasurable?: Unmeasurable | null;
  // Tiendas (Gadnic, Casa Perfecta…): la mejor coincidencia por fuente, el detalle por
  // tienda y el precio idéntico más bajo de afuera. Faltan en servidores viejos.
  cells?: Record<string, SourceCell>;
  stores?: Record<string, { label: string; matches: StoreMatchRow[] }>;
  cheapest_outside?: CheapestOutside | null;
  // De qué precios sale el color: ml | ml+tiendas | tiendas.
  price_basis?: "ml" | "ml+tiendas" | "tiendas";
  // De cuándo es el dato de los idénticos y lo que decidió la bandeja de Pao: "firme" | "dudoso:<motivo>" | null.
  data_at?: string | null;
  review_flag?: string | null;
  // Recalculado durante el día porque el producto cambió en Vendure (mismos idénticos, nuestro precio nuevo): cuándo y lo
  // que había medido la corrida. null = la fila es tal cual la dejó la corrida (faltan en servidores viejos).
  recalc?: {
    at: string;
    before: {
      our_price_cents: number | null;
      tier_used: string | null;
      color: SemaforoColor;
      est_margin_pct: number | null;
      review_flag: string | null;
    } | null;
  } | null;
}

export interface PriceMonitorSnapshotsResponse {
  run_id: number | null;
  items: PriceMonitorSnapshot[];
  total: number;
  page: number;
  page_size: number;
  has_more: boolean;
  colors: Partial<Record<ColorFilter, number>>;
  // Aparte del color real: productos con color estimado y cuántos hay en cada estado.
  estimated_colors?: Partial<Record<"verde" | "amarillo" | "rojo", number>>;
  states?: Partial<Record<"igual" | "solo_similar" | "solo_diferente" | "ninguno", number>>;
  // Sin dato con un similar que conviene que mire una persona («Es el mismo»).
  para_confirmar?: number;
  // Productos que una persona sacó del semáforo («Descartar»): no cuentan en ningún otro chip.
  descartados?: number;
  // Las columnas de fuente de la tabla: Mercado Libre y las tiendas activas.
  sources?: SourceMeta[];
  // ¿Las tiendas cuentan para el color? (ajuste «Tiendas cuentan para el color»)
  stores_affect_color?: boolean;
}

export interface PriceMonitorSummary {
  last_run: PriceMonitorRun | null;
  running: boolean;
  mode: number;
  ml_budget: { used: number; budget: number; remaining: number };
  judge_enabled: boolean;
  cron_utc: string;
  include_disabled?: boolean;
  // Cupo del día de la búsqueda web y, si hoy no corre, por qué (p. ej. falta BROWSER_PROXY).
  web?: { used: number; budget: number; remaining: number; off_reason: string | null };
  // Índice de cada tienda (cuánto hay leído, cuánto muerto, cupo de hoy) y si las tiendas cuentan para el color.
  stores?: StoreIndexStatus[];
  stores_affect_color?: boolean;
  // Buscador de la oficina: ¿está prendido (OFICINA_SEARCH_KEY)?, cuántos productos tienen resultado
  // fresco y cómo le fue a la Mac en el último día.
  oficina?: OficinaStatus;
}

export interface OficinaStatus {
  enabled: boolean;
  ttl_days: number;
  fresh_products: number;
  last_received_at: string | null;
  last_24h: { ok: number; empty: number; blocked: number; error: number };
}

// ─── Tiendas como fuentes de comparación ───────────────────────────

export type StoreCategory = "igual" | "similar" | "diferente";

export interface SourceMeta {
  key: string; // "ml" | "store:<id>"
  label: string;
}

// El mejor resultado de una fuente para un producto: el idéntico; si no hay, el similar;
// si no, el más parecido (diferente).
export interface SourceCell {
  key: string;
  label: string;
  category: StoreCategory | null;
  counts: Record<StoreCategory, number>;
  price_cents?: number | null;
  price_doubtful?: boolean;
  price_note?: string | null;
  title?: string | null;
  url?: string | null;
  image_url?: string | null;
  match_id?: number;
  human_label?: "es" | "no_es" | null;
  // 0 = agotado (se muestra con «sin stock» y no cuenta para el color ni para «más barato afuera»).
  stock?: number | null;
}

export interface CheapestOutside {
  key: string;
  label: string;
  price_cents: number;
  title: string | null;
  url: string | null;
  // Lo único idéntico que hay afuera está agotado: se muestra como dato, no como «más barato».
  out_of_stock?: boolean;
}

export interface StoreMatchRow {
  id: number;
  store_id: number;
  store: string;
  rank: number;
  category: StoreCategory;
  auto_category: StoreCategory;
  source: string | null;
  title: string;
  url: string | null;
  image_url: string | null;
  brand: string | null;
  price_cents: number | null;
  price_doubtful: boolean;
  price_note: string | null;
  stock: number | null;
  image_score: number | null;
  name_score: number | null;
  confidence: number | null;
  differences: string[];
  reason: string | null;
  notes: string | null;
  human_label: "es" | "no_es" | null;
  // ¿Este similar entra al color ESTIMADO (cuando las tiendas cuentan)? Confirmado, sin diferencia de
  // cantidad ni capacidad y con precio creíble: el mismo criterio que en Mercado Libre.
  in_estimate?: boolean;
}

export interface SourceStats {
  label: string;
  total: number;
  igual: number;
  similar: number;
  diferente: number;
  nada: number;
  // Si la corrida dejó de comparar con esta tienda a mitad de camino (timeouts seguidos), el motivo.
  skipped?: string;
}

export interface StoreIndexStatus {
  id: number;
  name: string;
  enabled: boolean;
  urls: number;
  indexed: number;
  dead: number;
  never_read: number;
  doubtful_price: number;
  // Fichas que vienen fallando (todavía no se dan por muertas) y cuántas dieron 5xx: una tienda caída aparece acá.
  failing?: number;
  errors_5xx?: number;
  // ok | degradada (la mitad o más dio 5xx) | caida (todas, ninguna bien: se corta la pasada)
  health?: StoreHealth | null;
  pages_today: number;
  max_pages_per_day: number;
  last_indexed_at: string | null;
  last_index_status: string | null;
}

export type StorePlatform = "tiendanube" | "jsonld_sitemap";
export type StoreHealth = "ok" | "degradada" | "caida";

export interface MarketStore {
  id: number;
  name: string;
  base_url: string;
  platform: StorePlatform;
  enabled: boolean;
  refresh_days: number;
  max_pages_per_day: number;
  sitemap_url: string | null;
  image_hosts: string | null;
  house_brand: string | null;
  notes: string | null;
  last_indexed_at: string | null;
  last_index_status: string | null;
  health?: StoreHealth | null;
  index?: StoreIndexStatus | null;
}

export type MarketStoreInput = Partial<
  Pick<
    MarketStore,
    "name" | "base_url" | "platform" | "enabled" | "refresh_days" | "max_pages_per_day" | "sitemap_url" | "image_hosts" | "house_brand" | "notes"
  >
>;

// ─── Auditoría de textos del catálogo (SEO) ────────────────────────
// Solo lectura sobre Vendure. Los datos de proveedor nunca llegan acá: la regla
// FAB solo informa que hubo coincidencia.

export interface SeoRule {
  id: string;
  label: string;
  group: string;
  help: string;
}

export interface SeoIssue {
  rule: string;
  detail: string;
}

export interface SeoItem {
  product_id: string;
  product_code: string | null;
  language: string;
  name: string;
  slug: string;
  enabled: boolean;
  in_ar: boolean | null;
  in_default: boolean | null;
  name_len: number;
  desc_chars: number;
  n_issues: number;
  issues: SeoIssue[];
}

export interface SeoRun {
  id: number;
  started_at: string | null;
  finished_at: string | null;
  status: "running" | "ok" | "degraded" | "failed";
  trigger: string;
  products_total: number;
  products_enabled: number;
  rows_total: number;
  products_with_issues: number;
  channels_ok: string[];
  channels_failed: Record<string, string>;
  duration_s: number | null;
  counts: Record<string, number>;
  notes: string | null;
  error: string | null;
}

export interface SeoSummary {
  run: SeoRun | null;
  running: boolean;
  rules: SeoRule[];
  limits: { title_max: number; meta_max: number };
  cron_utc: string | null;
}

export interface SeoItemsResponse {
  run_id: number | null;
  page: number;
  page_size: number;
  total: number;
  items: SeoItem[];
  counts: Record<string, number>;
  facet_products: number;
  languages: string[];
}

export type SeoListName = "marcas" | "relleno" | "tecnicos";

export interface SeoList {
  items: string[];
  modified: boolean;
}

export interface SeoListsResponse {
  lists: Record<SeoListName, SeoList>;
  max_items: number;
  max_item_len: number;
}


// ─── Bandeja de revisión de precios (Pao) ──────────────────────────
// Hugo propone; inactiva o reactiva en Vendure solo lo que decide una persona de PRICE_REVIEW_DECIDERS.

export type ReviewState =
  | "propuesto"
  | "en_revision"
  | "corrigiendo"
  | "buscando_prov"
  | "mantenido"
  | "despublicado"
  | "corregido"
  | "cerrado_auto"
  | "por_activar"
  | "activado";

export type ReviewTab = "para_decidir" | "en_proceso" | "mantenidos" | "cerrados";
export type ReviewCause = "a" | "b" | "c" | "d" | "e" | "ninguna" | "sin_dato";
export type ReviewFix = "si" | "no" | "aprox";

export interface PriceReviewSummary {
  mode: number;
  mode_label: string;
  mode_effective: number;
  read_only: boolean;
  counts: Partial<Record<ReviewState, number>>;
  groups: Record<ReviewTab, number>;
  pending: number;
  oldest_pending_days: number | null;
  last_pass: {
    run_id: number;
    at: string | null;
    run_started_at: string | null;
    new: number;
    firm: number;
    doubtful: number;
    doubtful_by_reason: Record<string, number>;
    closed: number;
    flips: number;
    vendure_reads: number;
    read_cap_reached: boolean;
    note: string | null;
  } | null;
  last_pass_error: string | null;
  params: {
    confirm_nights: number;
    data_max_age_h: number;
    min_listings: number;
    min_sellers: number;
    max_price_ratio: number;
  };
}

export interface PriceReviewItemRow {
  id: number;
  product: { id: string; name: string | null; code: string | null; slug: string | null; image_url: string | null };
  state: ReviewState;
  state_label: string;
  state_since: string | null;
  opened_at: string | null;
  closed_at: string | null;
  waiting_days: number | null;
  mode_at_open: number;
  streak_nights: number;
  last_color: SemaforoColor | null;
  last_margin_pct: number | null;
  our_price_cents: number | null;
  ml_median_cents: number | null;
  firm_listing_count: number | null;
  firm_seller_count: number | null;
  price_ratio: number | null;
  reff_ratio: number | null;
  flags: string[];
  probable_cause: ReviewCause | null;
  cause_label: string | null;
  cause_summary: string | null;
  fixable: ReviewFix | null;
  diag_status: "completo" | "pendiente" | "parcial" | null;
  links: { vendure_admin: string | null; storefront: string | null };
}

export interface PriceReviewItemsResponse {
  items: PriceReviewItemRow[];
  total: number;
  page: number;
  page_size: number;
  has_more: boolean;
  causes: Partial<Record<ReviewCause, number>>;
}

export interface DiagRule {
  code: "a" | "b" | "c" | "d" | "e";
  title: string;
  status: "dispara" | "no" | "sin_dato" | "no_aplica";
  summary: string;
  subcodes: string[];
  fixes: ReviewFix | null;
  p_si_cents: number | null;
  estimated: boolean;
  action: string;
}

export interface ReviewDiagnosis {
  rules: DiagRule[];
  probable_cause: ReviewCause;
  fixable: ReviewFix;
  fix_not_enough: boolean;
  p_max_cents: number;
  p_cents: number;
  gap: number | null;
  missing: string[];
  suggestion: string;
  errors?: string[];
  attempts?: number;
}

export interface BreakdownComponent {
  key: string;
  label: string;
  usd: number;
  // Faltan para quien no es responsable de costos (con ellos se despejaría la fábrica).
  pct?: number | null;
  ars_unit?: number | null;
  detail: { code: string; usd: number }[];
}

export interface ReviewBreakdown {
  tier_id: string;
  min_quantity: number | null;
  max_quantity: number | null;
  quantity: number;
  usd_available: boolean;
  chargeable: number;
  total_cbm: number;
  factura_unit_cents: number;
  neto_unit_cents: number;
  currency: string;
  components: BreakdownComponent[];
  // Solo para los responsables de costos (PRICE_REVIEW_VIEWERS): el costo de fábrica en yuanes, el cambio, el total
  // en dólares y el fee. Para el resto el servidor no los manda y `restricted` vale true.
  restricted?: boolean;
  cny_unit?: number;
  cny_to_usd?: number;
  usd_to_channel?: number;
  factura_usd?: number;
  neto_usd?: number;
  fee_pct?: number | null;
}

export interface ReviewTierLine {
  min_quantity: number | null;
  max_quantity: number | null;
  cny_unit?: number; // falta = solo para responsables de costos
  neto_cents: number;
  price_cents: number;
  margin_pct: number | null;
}

export interface ReviewEvent {
  id: number;
  at: string | null;
  actor: string;
  kind: string;
  from_state: string | null;
  to_state: string | null;
  motive_code: string | null;
  motive_text: string | null;
  run_id: number | null;
  snapshot_id: number | null;
  payload: Record<string, unknown> | null;
}

export type ReviewActionCode =
  | "inactivar"
  | "corregir"
  | "mantener"
  | "despublicar"
  | "reactivar"
  | "activar"
  | "deshacer";

// Un botón de la ficha. Lo arma el backend según el estado, la sesión y el modo: la pantalla no decide qué se puede.
export interface ReviewAction {
  code: ReviewActionCode;
  label: string;
  enabled: boolean;
  reason: string | null;
  vendure: "apagar" | "reactivar" | null; // qué pasa en Vendure si se confirma
  motives: { code: string; label: string }[];
  text: "siempre" | "otro" | "opcional"; // cuándo el texto es obligatorio (10 a 500 caracteres)
  to_state: ReviewState | null;
  to_state_label: string | null;
  deadline?: string; // solo Deshacer: hasta cuándo se puede
  undoes?: string;
}

export interface ReviewActionResult {
  item_id: number;
  state: ReviewState;
  state_label: string;
  version: number;
  wrote: boolean;
  note: "ya_inactivo" | "ya_activo" | "ya_apagado" | null;
}

export interface PriceReviewDetail extends PriceReviewItemRow {
  diagnosis: ReviewDiagnosis | null;
  breakdown: ReviewBreakdown | null;
  tiers: ReviewTierLine[];
  snapshot: PriceMonitorSnapshot | null;
  data: { at: string | null; origin: MatchOrigin | null; via: "oficina" | null; run_id: number; captured_at: string | null } | null;
  doubtful_today: string | null;
  events: ReviewEvent[];
  decision: { code: string; by: string | null; at: string | null; motive_code: string | null; motive_text: string | null } | null;
  hugo_disabled: boolean | null;
  actions: ReviewAction[];
  decisions_enabled: boolean;
  // false: el costo de fábrica y el fee no vienen (solo los ve quien está en PRICE_REVIEW_VIEWERS).
  costs_visible: boolean;
  // Lo que dice hoy la lista de lo que no vendemos de este producto (null = no lo frena y no hay nada anulado).
  // `blocked`: la lista lo frena y nadie lo anuló. `allowed`: lo que una persona anuló para ESTE producto.
  not_sold?: {
    blocked: boolean;
    categoria: string | null;
    palabra: string | null;
    motivo: string | null;
    allowed: { categoria: string; by: string; at: string; note: string }[];
  } | null;
}
