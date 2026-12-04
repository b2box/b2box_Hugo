import { Fragment, useEffect, useId, useState, type ReactNode } from "react";
import { keepPreviousData, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  discardProduct,
  getPriceMonitorHistory,
  getPriceMonitorSnapshots,
  getPriceMonitorSummary,
  getReverifyStates,
  markNotTheSame,
  markTheSame,
  reverifyProduct,
  runPriceMonitor,
  undiscardProduct,
  undoFeedback,
  type EnabledFilter,
  type ReverifyState,
  type EstimatedFilter,
  type MatchFilter,
} from "../api";
import { Card } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/utils";
import { IconExternalLink, IconRefresh, IconSearch, IconTrafficLight } from "../icons";
import { fmtArs, fmtPct, fmtTime, isUnreachableImage, nfmt } from "../lib/format";
import { SECTION_META } from "../sections";
import { CheapestCell, SourceCell, SourceFilters, SourceHeads, StoresPanel } from "./SourceCells";
import { MeasuresPanel } from "./MeasuresPanel";
import type {
  ColorFilter,
  ListingSpecs,
  MatchCategory,
  MatchOrigin,
  MatchedListing,
  MatchState,
  MlStatus,
  OurSpecs,
  PriceMonitorRun,
  PriceMonitorSnapshot,
  SemaforoColor,
  SourceMeta,
  Unmeasurable,
  WebState,
} from "../types";

// Semáforo de precios contra Mercado Libre, en modo sombra: Hugo mide cada
// noche y guarda; esta vista solo lee. Nada de lo que se ve acá tocó Vendure.

const PAGE_SIZE = 25;
const COLOR_ORDER: ColorFilter[] = ["verde", "amarillo", "rojo", "sin_dato", "no_medible"];

export const COLOR_META: Record<ColorFilter, { label: string; dot: string; chip: string; ring: string }> = {
  verde: { label: "Verde", dot: "bg-success", chip: "border-success/40 text-success", ring: "border-success" },
  amarillo: { label: "Amarillo", dot: "bg-warning", chip: "border-warning/40 text-warning", ring: "border-warning" },
  rojo: { label: "Rojo", dot: "bg-destructive", chip: "border-destructive/40 text-destructive", ring: "border-destructive" },
  sin_dato: { label: "Sin dato", dot: "bg-muted-foreground", chip: "border-border text-muted-foreground", ring: "border-muted-foreground" },
  // No es un color: productos que no se pueden medir tal como están cargados en Vendure.
  no_medible: { label: "No medible", dot: "bg-muted-foreground/30", chip: "border-border text-muted-foreground/80", ring: "border-muted-foreground/30" },
};

// Por qué un producto no se puede medir (snapshot.unmeasurable).
const UNMEASURABLE_LABEL: Record<Unmeasurable, string> = {
  sin_precio: "sin precio en Vendure",
  moneda: "precio en otra moneda",
  sin_foto: "sin foto propia",
  sin_nombre: "sin nombre para buscar",
};

const STATUS_LABEL: Record<MlStatus, string> = {
  ok: "con dato",
  no_data: "no está en ML",
  failed: "ML falló",
  skipped: "no evaluado",
};

export const RUN_STATUS_LABEL: Record<PriceMonitorRun["status"], string> = {
  running: "corriendo",
  ok: "ok",
  degraded: "degradada",
  failed: "falló",
  skipped: "sin cupo de ML",
};

const MATCH_LABEL: Record<string, string> = {
  clip: "por foto",
  "clip+nombre": "foto + nombre",
  llm: "juez IA",
  specs: "medidas",
};

// De dónde salió la publicación y cómo se decidió.
const ORIGIN_LABEL: Record<MatchOrigin, string> = { api: "ficha API", web: "web", oficina: "Web (oficina)" };
// Qué búsqueda de la API de ML encontró la ficha (pm_ml_query_variants).
const VARIANT_LABEL: Record<string, string> = {
  titulo: "título",
  corto: "título corto",
  claves: "palabras clave",
  inicio: "primeras palabras",
};
const SOURCE_LABEL: Record<string, string> = {
  clip: "foto",
  "clip+nombre": "foto + nombre",
  llm: "juez IA",
  specs: "medidas",
  ambiguo: "sin confirmar",
  manual: "marcado por una persona",
};
const DIFFERENCE_LABEL: Record<string, string> = {
  marca: "marca",
  modelo: "modelo",
  medida: "medidas",
  capacidad: "capacidad",
  cantidad: "cantidad (pack)",
  funcion: "función",
  accesorio: "accesorio",
  peso: "peso",
};
// Por qué una persona saca una publicación ("No es el mismo" / "No tiene nada que ver"). Las mismas
// claves que match_feedback.MOTIVES del backend; con "Otro" la nota es obligatoria.
const DROP_MOTIVES: { code: string; label: string }[] = [
  { code: "otro_producto", label: "Es otro producto" },
  { code: "medida", label: "Otra medida o tamaño" },
  { code: "cantidad", label: "Otra cantidad o pack" },
  { code: "material", label: "Otro material o calidad" },
  { code: "marca", label: "Otra marca" },
  { code: "repuesto", label: "Es un repuesto o accesorio" },
  { code: "otro", label: "Otro" },
];
const DROP_NOTE_MAX = 200;
// Lo que dejó la búsqueda de la Mac de la oficina (solo "buscó" y "sin publicaciones" existen).
const OFICINA_STATE_LABEL: Partial<Record<WebState, string>> = {
  ok: "Web (oficina): buscó",
  empty: "Web (oficina): sin publicaciones",
};
const WEB_STATE_LABEL: Record<WebState, string> = {
  ok: "ML web: buscó",
  empty: "ML web: sin publicaciones",
  blocked: "ML web: bloqueada",
  error: "ML web: falló",
  budget: "ML web: sin cupo",
  off: "ML web: cortada esta noche",
};

const ENABLED_OPTIONS: { value: EnabledFilter; label: string }[] = [
  { value: "all", label: "Todos" },
  { value: "enabled", label: "Habilitados" },
  { value: "disabled", label: "Deshabilitados" },
];
// Qué devolvió ML para el producto. El orden es el de "más a menos parecido".
const MATCH_OPTIONS: { value: MatchFilter | null; label: string; state?: "igual" | "solo_similar" | "solo_diferente" | "ninguno" | "para_confirmar" }[] = [
  { value: null, label: "Todos" },
  { value: "igual", label: "Tiene idéntico", state: "igual" },
  { value: "solo_similar", label: "Solo similares", state: "solo_similar" },
  { value: "solo_diferente", label: "Solo diferentes", state: "solo_diferente" },
  { value: "ninguno", label: "Sin resultados", state: "ninguno" },
  { value: "para_confirmar", label: "Para confirmar", state: "para_confirmar" },
];
const ESTIMATED_COLORS: ("verde" | "amarillo" | "rojo")[] = ["verde", "amarillo", "rojo"];

// El estado de un producto en una frase corta (debajo del color).
const STATE_LABEL: Record<MatchState, string> = {
  igual: "con dato",
  igual_sin_precio: "idéntico, sin precio que cuente",
  similar: "solo similares",
  diferente: "solo diferentes",
  ninguno: "sin dato: ML no devolvió nada",
};
const ORIGIN_OPTIONS: { value: MatchOrigin | null; label: string }[] = [
  { value: null, label: "Todos" },
  { value: "api", label: "Ficha API" },
  { value: "web", label: "Web" },
  { value: "oficina", label: "Web (oficina)" },
];

const pct = (v: number | null | undefined): string => (v == null ? "—" : `${Math.round(v * 100)} %`);

function fmtBytes(n: number | null | undefined): string {
  if (n == null) return "—";
  if (n >= 1_048_576) return `${(n / 1_048_576).toLocaleString("es-AR", { maximumFractionDigits: 1 })} MB`;
  return `${Math.round(n / 1024).toLocaleString("es-AR")} KB`;
}

const fmtDims = (d: number[]): string => `${d.map((n) => nfmt(n)).join(" × ")} cm`;
const fmtKg = (n: number): string => `${n.toLocaleString("es-AR", { maximumFractionDigits: 2 })} kg`;

function ourDimsText(o: OurSpecs | null | undefined): string {
  if (!o) return "";
  const prod = [o.length, o.width, o.height].filter((n): n is number => !!n);
  const box = [o.box_length, o.box_width, o.box_height].filter((n): n is number => !!n);
  const parts: string[] = [];
  if (prod.length || o.weight) {
    parts.push(`producto ${[prod.length ? fmtDims(prod) : "", o.weight ? fmtKg(o.weight) : ""].filter(Boolean).join(" · ")}`);
  }
  if (box.length || o.box_weight) {
    parts.push(`caja ${[box.length ? fmtDims(box) : "", o.box_weight ? fmtKg(o.box_weight) : ""].filter(Boolean).join(" · ")}`);
  }
  return parts.join(" · ");
}

function listingSpecsText(sp: ListingSpecs | undefined): string {
  if (!sp) return "";
  const parts: string[] = [];
  if (sp.dims_cm?.length) parts.push(sp.dims_cm.map(fmtDims).join(" / "));
  if (sp.weight_kg?.length) parts.push(sp.weight_kg.map(fmtKg).join(" / "));
  if (sp.capacity_ml?.length) parts.push(sp.capacity_ml.map((n) => (n >= 1000 ? `${n / 1000} L` : `${n} ml`)).join(" / "));
  if (sp.quantity) parts.push(`pack x${sp.quantity}`);
  return parts.join(" · ");
}

// Las fotos de ML son de *.mlstatic.com; el backend ya lo valida, esto es lo último
// antes del <img>.
function safeMlImage(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const u = new URL(url);
    return u.protocol === "https:" && (u.hostname === "mlstatic.com" || u.hostname.endsWith(".mlstatic.com"))
      ? u.href
      : null;
  } catch {
    return null;
  }
}

export function ColorDot({ color }: { color: SemaforoColor }) {
  return (
    <span className="inline-flex items-center gap-1.5 text-xs font-medium text-foreground">
      <span className={cn("w-2.5 h-2.5 rounded-full shrink-0", COLOR_META[color].dot)} />
      {COLOR_META[color].label}
    </span>
  );
}

// "14:05" en la hora local del navegador.
const hhmm = (iso: string): string => new Date(iso).toLocaleTimeString("es-AR", { hour: "2-digit", minute: "2-digit" });

// La marca de un snapshot recalculado durante el día porque el producto cambió en Vendure: nuestro precio nuevo contra
// los mismos idénticos de la corrida. El color de cada lado dice si mejoró o empeoró.
export function RecalcMark({ s }: { s: PriceMonitorSnapshot }) {
  if (!s.recalc) return null;
  const before = s.recalc.before;
  return (
    <span
      className="block text-[11px] text-muted-foreground mt-0.5 whitespace-normal max-w-[260px]"
      title="Nuestro precio cambió en Vendure: se recalculó con los precios de ML de la última corrida (no se buscó de nuevo en ML). La corrida de la noche lo reemplaza."
    >
      Recalculado {hhmm(s.recalc.at)} por cambio en Vendure:{" "}
      {before && (
        <>
          antes <ColorDot color={before.color} /> {fmtArs(before.our_price_cents)} →{" "}
        </>
      )}
      ahora <ColorDot color={s.color} /> {fmtArs(s.our_price_cents)}
    </span>
  );
}

function MiniThumb({ url, alt }: { url: string | null; alt: string }) {
  const [failed, setFailed] = useState(false);
  if (!url || failed || isUnreachableImage(url)) {
    return <div className="w-10 h-10 rounded-md thumb-fallback shrink-0" />;
  }
  return (
    <img
      src={url}
      alt={alt}
      loading="lazy"
      onError={() => setFailed(true)}
      className="w-10 h-10 rounded-md object-cover bg-muted shrink-0"
    />
  );
}

const ML_LINK_DOMAINS = ["mercadolibre.com.ar", "mercadolibre.com"];

// Link a una ficha de ML apto para un href. El backend ya lo sanea, pero esto
// es lo último antes del navegador (y cubre filas viejas): solo https y hosts
// de Mercado Libre, parseado con el mismo URL() que va a usar el navegador.
export function safeMlHref(permalink: string | null | undefined, mlId: string): string {
  const fallback = `https://www.mercadolibre.com.ar/p/${encodeURIComponent(mlId)}`;
  if (!permalink) return fallback;
  try {
    const u = new URL(permalink);
    const host = u.hostname.toLowerCase();
    const okHost = ML_LINK_DOMAINS.some((d) => host === d || host.endsWith(`.${d}`));
    if (u.protocol !== "https:" || !okHost || u.username || u.password || (u.port && u.port !== "443")) {
      return fallback;
    }
    return u.href;
  } catch {
    return fallback;
  }
}

function marginClass(color: SemaforoColor): string {
  if (color === "verde") return "text-success";
  if (color === "amarillo") return "text-warning";
  if (color === "rojo") return "text-destructive";
  return "text-muted-foreground";
}

// Lo que decidió la bandeja de Pao para los rojos de la corrida.
type ReviewFilter = "firme" | "dudoso";
const REVIEW_OPTIONS: { value: ReviewFilter | null; label: string }[] = [
  { value: null, label: "Todos" },
  { value: "firme", label: "Rojo firme" },
  { value: "dudoso", label: "Rojo dudoso" },
];
export const REVIEW_REASON: Record<string, string> = {
  solo_tiendas: "sale solo de las tiendas",
  deshabilitado: "producto deshabilitado",
  tiendas: "sin tiendas ya no es rojo",
  recalculo: "no se sostiene al recalcular",
  fuentes: "idénticos sin confirmar por foto + nombre",
  dato_viejo: "dato viejo",
  pocas_publicaciones: "pocas publicaciones",
  pocos_vendedores: "pocos vendedores",
  precio_extremo: "precio muy distinto al de ML",
};

export default function SemaforoView({ initialReview = null }: { initialReview?: ReviewFilter | null }) {
  const qc = useQueryClient();
  const [color, setColor] = useState<ColorFilter | "verificado" | null>(null);
  const [page, setPage] = useState(0);
  const [search, setSearch] = useState("");
  const [debounced, setDebounced] = useState("");
  const [expanded, setExpanded] = useState<string | null>(null);
  const [feedback, setFeedback] = useState<{ ok: boolean; text: string } | null>(null);
  const [enabled, setEnabled] = useState<EnabledFilter>("all");
  const [match, setMatch] = useState<MatchFilter | null>(null);
  const [origin, setOrigin] = useState<MatchOrigin | null>(null);
  const [estimated, setEstimated] = useState<EstimatedFilter | null>(null);
  const [review, setReview] = useState<ReviewFilter | null>(initialReview);
  // Por fuente (Mercado Libre, Gadnic, Casa Perfecta…): "tiene algo de" y "tiene idéntico en".
  const [source, setSource] = useState<string | null>(null);
  const [igualIn, setIgualIn] = useState<string[]>([]);
  // «Descartados»: los que una persona sacó del semáforo (fuera de todo lo demás).
  const [discarded, setDiscarded] = useState(false);

  useEffect(() => {
    const t = setTimeout(() => {
      setDebounced(search);
      setPage(0);
    }, 350);
    return () => clearTimeout(t);
  }, [search]);

  const summaryQ = useQuery({
    queryKey: ["pm-summary"],
    queryFn: getPriceMonitorSummary,
    refetchInterval: 30_000,
  });
  const running = summaryQ.data?.running ?? false;

  const snapsQ = useQuery({
    queryKey: ["pm-snapshots", color, page, debounced, enabled, match, origin, estimated, review, source, igualIn, discarded],
    queryFn: () =>
      getPriceMonitorSnapshots({
        page, pageSize: PAGE_SIZE, color, q: debounced, enabled, match, origin, estimated, review, source, igualIn,
        discarded,
      }),
    placeholderData: keepPreviousData,
    // Mientras corre, la tabla de la corrida en curso va creciendo.
    refetchInterval: running ? 20_000 : false,
    // Un producto recalculado de día cambia sin que nadie toque la pantalla: al volver a la pestaña se vuelve a pedir
    // (solo esta tabla; el resto del dashboard no re-pide al volver).
    refetchOnWindowFocus: true,
  });

  // Reverificaciones: mientras alguna está en curso se pregunta cada 3 s; al terminar, la tabla se vuelve a pedir.
  const [reverifyPolling, setReverifyPolling] = useState(false);
  const reverifyQ = useQuery({
    queryKey: ["pm-reverify"],
    queryFn: getReverifyStates,
    refetchInterval: reverifyPolling ? 3_000 : false,
  });
  const reverifyStates = reverifyQ.data ?? {};
  const anyReverifying = Object.values(reverifyStates).some((st) => st.status === "running");
  useEffect(() => {
    if (reverifyPolling && !anyReverifying) {
      qc.invalidateQueries({ queryKey: ["pm-snapshots"] });
      qc.invalidateQueries({ queryKey: ["pm-summary"] });
    }
    setReverifyPolling(anyReverifying);
  }, [anyReverifying, reverifyPolling, qc]);

  const data = snapsQ.data;
  const items = data?.items ?? [];
  const total = data?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const colorCounts = data?.colors ?? {};
  const estimatedCounts = data?.estimated_colors ?? {};
  const stateCounts = { ...(data?.states ?? {}), para_confirmar: data?.para_confirmar };
  const sources: SourceMeta[] = data?.sources ?? [];
  const storeSources = sources.filter((x) => x.key !== "ml");
  // Producto, Color, Mediana, Mínimo, Publ., Nuestro, Ganancia, Mercado Libre, [tiendas], Más barato, Fecha.
  const columns = 9 + storeSources.length + (storeSources.length > 0 ? 1 : 0);
  const allCount = COLOR_ORDER.reduce((acc, c) => acc + (colorCounts[c] ?? 0), 0);
  const lastRun = summaryQ.data?.last_run ?? null;

  function pickColor(c: ColorFilter | "verificado" | null) {
    setColor(c);
    setEstimated(null);          // el color real y el estimado son filtros distintos: no se combinan
    setPage(0);
    setExpanded(null);
  }

  function pickEstimated(e: EstimatedFilter | null) {
    setEstimated(e);
    setColor(null);
    setPage(0);
    setExpanded(null);
  }

  // Cualquier filtro vuelve a la primera página y cierra el panel abierto.
  function resetView() {
    setPage(0);
    setExpanded(null);
  }

  async function handleRun() {
    try {
      const r = await runPriceMonitor();
      if (r.status === 409 || r.status === 429) {
        // 409: ya corre. 429: sin cupo de ML o la última arrancó hace poco.
        const body = (await r.json().catch(() => ({}))) as { detail?: string };
        setFeedback({ ok: false, text: body.detail || "Ahora no se puede correr." });
      } else if (!r.ok) {
        setFeedback({ ok: false, text: `No se pudo disparar (${r.status}).` });
      } else {
        setFeedback({ ok: true, text: "Corrida disparada. Tarda: se recorre todo el catálogo. No toca Vendure." });
        [3, 15].forEach((s) =>
          setTimeout(() => {
            qc.invalidateQueries({ queryKey: ["pm-summary"] });
            qc.invalidateQueries({ queryKey: ["pm-snapshots"] });
          }, s * 1000),
        );
      }
    } catch (err) {
      setFeedback({ ok: false, text: err instanceof Error ? err.message : "Error" });
    }
  }

  return (
    <section className="space-y-4">
      <div className="flex items-center justify-between flex-wrap gap-3">
        <h2 className="text-lg font-semibold text-foreground flex items-center gap-2">
          <IconTrafficLight className="w-5 h-5 text-muted-foreground" />
          Semáforo de precios
          <Badge variant="warning">{summaryQ.data?.mode ? "modo propuesta" : "modo sombra"}</Badge>
        </h2>
        <div className="flex items-center gap-2">
          <button
            onClick={() => {
              summaryQ.refetch();
              snapsQ.refetch();
            }}
            className="text-xs text-muted-foreground hover:text-foreground flex items-center gap-1 transition-colors"
          >
            <IconRefresh className="w-3.5 h-3.5" />
            Actualizar
          </button>
          <Button size="sm" onClick={handleRun} disabled={running}>
            {running ? "Corriendo…" : "Correr ahora"}
          </Button>
        </div>
      </div>

      <p className="text-sm text-muted-foreground">{SECTION_META.semaforo?.desc}</p>

      <MeasuresPanel />

      {feedback && (
        <p
          className={cn(
            "p-2 rounded-md text-xs border",
            feedback.ok
              ? "bg-success/10 border-success/40 text-success"
              : "bg-warning/10 border-warning/40 text-warning",
          )}
        >
          {feedback.text}
        </p>
      )}

      <RunLine run={lastRun} shownRunId={data?.run_id ?? null} />

      {summaryQ.data?.web?.off_reason && (
        <p className="p-2 rounded-md text-xs border bg-warning/10 border-warning/40 text-warning">
          La búsqueda en la web de Mercado Libre desde el servidor está apagada: {summaryQ.data.web.off_reason}.{" "}
          {summaryQ.data.oficina?.enabled
            ? `Los productos sin ficha de catálogo se resuelven solo con lo que busca la oficina (${nfmt(summaryQ.data.oficina.fresh_products)} con resultado fresco); el resto queda sin dato.`
            : "Los productos sin ficha de catálogo quedan sin dato."}
        </p>
      )}

      <div className="flex items-center gap-2 flex-wrap">
        <FilterChip active={color === null} onClick={() => pickColor(null)}>
          Todos <span className="num-tabular">{nfmt(allCount)}</span>
        </FilterChip>
        <FilterChip
          active={color === "verificado"}
          onClick={() => pickColor(color === "verificado" ? null : "verificado")}
          className="border-success/40 text-success"
        >
          <span title="Ya pasaron por el semáforo con dato de ML o de tiendas: verde, amarillo o rojo">✓ Verificados</span>{" "}
          <span className="num-tabular">
            {nfmt((colorCounts.verde ?? 0) + (colorCounts.amarillo ?? 0) + (colorCounts.rojo ?? 0))}
          </span>
        </FilterChip>
        {COLOR_ORDER.map((c) => (
          <FilterChip key={c} active={color === c} onClick={() => pickColor(c)} className={COLOR_META[c].chip}>
            <span className={cn("w-2 h-2 rounded-full", COLOR_META[c].dot)} />
            {COLOR_META[c].label} <span className="num-tabular">{nfmt(colorCounts[c] ?? 0)}</span>
          </FilterChip>
        ))}
        <span className="text-[11px] uppercase tracking-wide text-muted-foreground ml-1" title="Productos sin idéntico: el color sale de la mediana de los similares confirmados. No es el color real.">
          Estimado
        </span>
        {ESTIMATED_COLORS.map((c) => (
          <FilterChip
            key={c}
            active={estimated === c}
            onClick={() => pickEstimated(estimated === c ? null : c)}
            className={cn("border-dashed", COLOR_META[c].chip)}
          >
            <span className={cn("w-2 h-2 rounded-full border bg-transparent", COLOR_META[c].ring)} />
            {COLOR_META[c].label} <span className="num-tabular">{nfmt(estimatedCounts[c] ?? 0)}</span>
          </FilterChip>
        ))}
        {(data?.para_confirmar ?? 0) > 0 && (
          <FilterChip
            active={match === "para_confirmar"}
            onClick={() => {
              setMatch(match === "para_confirmar" ? null : "para_confirmar");
              setColor(null);
              setEstimated(null);
              resetView();
            }}
            className="border-dashed border-warning/40 text-warning"
          >
            Para confirmar <span className="num-tabular">{nfmt(data?.para_confirmar ?? 0)}</span>
          </FilterChip>
        )}
        {((data?.descartados ?? 0) > 0 || discarded) && (
          <FilterChip
            active={discarded}
            onClick={() => {
              setDiscarded(!discarded);
              resetView();
            }}
            className="border-dashed text-muted-foreground"
          >
            <span title="Los que alguien sacó del semáforo y están apagados: no se miden ni se buscan, y Hugo no los activa">Descartados</span>{" "}
            <span className="num-tabular">{nfmt(data?.descartados ?? 0)}</span>
          </FilterChip>
        )}
        <div className="relative ml-auto w-full sm:w-64">
          <IconSearch className="w-4 h-4 absolute left-3 top-1/2 -translate-y-1/2 text-muted-foreground" />
          <Input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Buscar por nombre o código"
            className="pl-9 h-9"
          />
        </div>
      </div>

      {match === "para_confirmar" && (
        <p className="p-2 rounded-md text-xs border bg-warning/10 border-warning/40 text-warning">
          Sin dato, pero con un similar que puede ser el mismo producto: nombre casi igual o el juez no llegó a mirarlo.
          Abrí cada uno y, si la publicación es el mismo producto, tocá «Es el mismo»: pasa a color real y queda así en
          las próximas corridas. Si no tiene nada que ver, tocá «No tiene nada que ver» y contá por qué: el juez lo
          tiene en cuenta para ese producto.
        </p>
      )}

      <div className="flex items-center gap-x-5 gap-y-2 flex-wrap">
        <FilterGroup
          label="Producto"
          value={enabled}
          options={ENABLED_OPTIONS}
          onPick={(v) => {
            setEnabled(v);
            resetView();
          }}
        />
        <FilterGroup
          label="ML devolvió"
          value={match}
          options={MATCH_OPTIONS.map((o) => ({
            value: o.value,
            label: o.state && stateCounts[o.state] != null ? `${o.label} ${nfmt(stateCounts[o.state] ?? 0)}` : o.label,
          }))}
          onPick={(v) => {
            setMatch(v);
            if (v === "para_confirmar") {
              // igual que el chip: son todos sin dato, un color elegido dejaría la tabla vacía
              setColor(null);
              setEstimated(null);
            }
            resetView();
          }}
        />
        <FilterGroup
          label="Origen"
          value={origin}
          options={ORIGIN_OPTIONS}
          onPick={(v) => {
            setOrigin(v);
            resetView();
          }}
        />
        <FilterGroup
          label="Bandeja de Pao"
          value={review}
          options={REVIEW_OPTIONS}
          onPick={(v) => {
            setReview(v);
            resetView();
          }}
        />
        <SourceFilters
          sources={sources}
          source={source}
          onSource={(v) => {
            setSource(v);
            resetView();
          }}
          igualIn={igualIn}
          onToggleIgual={(k) => {
            setIgualIn((cur) => (cur.includes(k) ? cur.filter((x) => x !== k) : [...cur, k]));
            resetView();
          }}
        />
      </div>

      {snapsQ.error ? (
        <Card className="bg-destructive/10 border-destructive/40 p-6 text-destructive text-sm">
          Error: {snapsQ.error instanceof Error ? snapsQ.error.message : "Error"}
        </Card>
      ) : snapsQ.isPending ? (
        <Card className="p-8 text-center text-muted-foreground text-sm">Cargando…</Card>
      ) : data?.run_id == null ? (
        <Card className="p-8 text-center text-muted-foreground text-sm">
          Todavía no corrió ninguna vez. Corre solo a la noche ({summaryQ.data?.cron_utc ?? "06:00 UTC"}, UTC) o
          con "Correr ahora".
        </Card>
      ) : items.length === 0 ? (
        <Card className="p-8 text-center text-muted-foreground text-sm">No hay productos con ese filtro.</Card>
      ) : (
        <Card className="overflow-x-auto shadow-sm">
          <table className="w-full text-sm">
            <thead className="text-xs text-muted-foreground uppercase tracking-wide border-b border-border">
              <tr>
                <th className="text-left font-medium px-3 py-2">Producto</th>
                <th className="text-left font-medium px-3 py-2">Color</th>
                <th className="text-right font-medium px-3 py-2">Mediana ML</th>
                <th className="text-right font-medium px-3 py-2">Mínimo ML</th>
                <th className="text-right font-medium px-3 py-2">Publ.</th>
                <th className="text-right font-medium px-3 py-2">Nuestro</th>
                <th className="text-right font-medium px-3 py-2">Ganancia</th>
                <th className="text-left font-medium px-3 py-2">Mercado Libre</th>
                <SourceHeads sources={storeSources} />
                {storeSources.length > 0 && (
                  <th
                    className="text-left font-medium px-3 py-2"
                    title="El precio más bajo entre los idénticos de Mercado Libre y las tiendas (sin precios dudosos)"
                  >
                    Más barato afuera
                  </th>
                )}
                <th className="text-left font-medium px-3 py-2">Fecha</th>
              </tr>
            </thead>
            <tbody>
              {items.map((s) => (
                <Fragment key={s.id}>
                  <SnapshotRow
                    s={s}
                    reverify={reverifyStates[s.product.id]}
                    onReverifyStarted={() => {
                      setReverifyPolling(true);
                      reverifyQ.refetch();
                    }}
                    storeSources={storeSources}
                    expanded={expanded === s.product.id}
                    onToggle={() => setExpanded(expanded === s.product.id ? null : s.product.id)}
                  />
                  {expanded === s.product.id && (
                    <tr className="bg-muted/40">
                      <td colSpan={columns} className="px-3 py-3 space-y-4">
                        <ListingsPanel s={s} />
                        <StoresPanel s={s} affectColor={data?.stores_affect_color ?? false} />
                        <ProductHistory productId={s.product.id} />
                      </td>
                    </tr>
                  )}
                </Fragment>
              ))}
            </tbody>
          </table>
        </Card>
      )}

      {total > 0 && (
        <div className="flex items-center justify-between text-xs text-muted-foreground">
          <span className="num-tabular">
            {nfmt(total)} productos · página {page + 1} de {totalPages}
          </span>
          <div className="flex gap-2">
            <Button variant="secondary" size="sm" disabled={page === 0} onClick={() => setPage(page - 1)}>
              Anterior
            </Button>
            <Button
              variant="secondary"
              size="sm"
              disabled={!data?.has_more}
              onClick={() => setPage(page + 1)}
            >
              Siguiente
            </Button>
          </div>
        </div>
      )}
    </section>
  );
}

export function FilterChip({
  active,
  onClick,
  className,
  children,
}: {
  active: boolean;
  onClick: () => void;
  className?: string;
  children: ReactNode;
}) {
  return (
    <button
      onClick={onClick}
      className={cn(
        "inline-flex items-center gap-1.5 px-2.5 h-8 rounded-full border text-xs font-medium transition-colors",
        className ?? "border-border text-foreground",
        active ? "bg-primary/10 ring-1 ring-primary/40" : "hover:bg-muted",
      )}
    >
      {children}
    </button>
  );
}

// Cómo le fue al juez IA en la corrida: si se cortó por fallas seguidas (y por qué), cuántas
// llamadas no dieron veredicto y cuántas consultas no se hicieron. Nada si no hay nada que decir.
export function JudgeLine({ llm }: { llm: PriceMonitorRun["llm"] }) {
  const sk = llm.skipped ?? { cap: 0, api: 0, photos: 0, cut: 0 };
  const parts = [
    (llm.failures ?? 0) > 0 && `${nfmt(llm.failures ?? 0)} sin respuesta`,
    sk.cap > 0 && `${nfmt(sk.cap)} sin consultar por tope diario`,
    sk.api > 0 && `${nfmt(sk.api)} fichas de la API sin consultar (prioridad web/oficina)`,
    sk.photos > 0 && `${nfmt(sk.photos)} sin foto nuestra descargable`,
    sk.cut > 0 && `${nfmt(sk.cut)} sin consultar por el corte`,
  ].filter(Boolean) as string[];
  if (!llm.cut && parts.length === 0) return null;
  return (
    <span className="block mt-0.5">
      Juez IA:{" "}
      {llm.cut && <span className="text-warning font-semibold">{llm.cut}</span>}
      {llm.cut && parts.length > 0 && " · "}
      <span className="num-tabular">{parts.join(" · ")}</span>
    </span>
  );
}

function RunLine({ run, shownRunId }: { run: PriceMonitorRun | null; shownRunId: number | null }) {
  if (!run) return null;
  const when = run.status === "running" ? `arrancó ${fmtTime(run.started_at)}` : `terminó ${fmtTime(run.finished_at)}`;
  return (
    <p className="text-xs text-muted-foreground">
      Última corrida #{run.id} · {RUN_STATUS_LABEL[run.status]} · {when} ·{" "}
      <span className="num-tabular">
        {nfmt(run.processed)}/{nfmt(run.total_products)} productos · {nfmt(run.ml_requests_used)} requests ML
      </span>
      {run.estimated && (run.estimated.verde + run.estimated.amarillo + run.estimated.rojo + (run.solo_diferentes ?? 0)) > 0 && (
        <span className="block mt-0.5">
          Sin idéntico, color estimado por similares:{" "}
          <span className="num-tabular">
            {nfmt(run.estimated.verde)} verde · {nfmt(run.estimated.amarillo)} amarillo · {nfmt(run.estimated.rojo)} rojo
          </span>
          {(run.solo_diferentes ?? 0) > 0 && (
            <span className="num-tabular"> · {nfmt(run.solo_diferentes ?? 0)} con solo diferentes</span>
          )}
        </span>
      )}
      <JudgeLine llm={run.llm} />
      {run.oficina && run.oficina.fresh > 0 && (
        <span className="block mt-0.5">
          Buscador de la oficina:{" "}
          <span className="num-tabular">
            {nfmt(run.oficina.fresh)} productos con búsqueda fresca · {nfmt(run.oficina.n_ok)} con precio
            {(run.oficina.n_lens_ok ?? 0) > 0 && ` (${nfmt(run.oficina.n_lens_ok ?? 0)} por Google Lens)`}
          </span>
        </span>
      )}
      {run.variants && Object.keys(run.variants).length > 0 && (
        <span className="block mt-0.5">
          Fichas de la API, por la búsqueda que las encontró:{" "}
          <span className="num-tabular">
            {Object.entries(run.variants)
              .map(([k, n]) => `${VARIANT_LABEL[k] ?? k} ${nfmt(n)}`)
              .join(" · ")}
          </span>
        </span>
      )}
      {run.web && (run.web.searches > 0 || run.web.status) && (
        <span className="block mt-0.5">
          ML web:{" "}
          <span className="num-tabular">
            {nfmt(run.web.searches)} búsquedas · {fmtBytes(run.web.bytes)}
            {run.web.bytes_per_search != null && ` (≈ ${fmtBytes(run.web.bytes_per_search)} c/u)`}
            {run.web.blocked > 0 && ` · ${nfmt(run.web.blocked)} bloqueos`} · {nfmt(run.web.n_ok)} con precio
          </span>
          {run.web.status && run.web.status !== "ok" && <span> · {run.web.status}</span>}
        </span>
      )}
      {shownRunId != null && shownRunId !== run.id && (
        <span> · la tabla muestra la corrida #{shownRunId} (la última terminada)</span>
      )}
    </p>
  );
}

// ¿Se muestra el color ESTIMADO (por similares) en vez del real? Solo sin idéntico.
function isEstimated(s: PriceMonitorSnapshot): boolean {
  return s.ml_status !== "ok" && !!s.estimated_color && s.estimated_from === "similar";
}

function stateOf(s: PriceMonitorSnapshot): MatchState | null {
  if (s.match_state) return s.match_state;
  if (s.ml_status === "ok") return "igual";
  if (s.ml_status === "no_data") {
    if ((s.similar_count ?? 0) > 0) return "similar";
    return (s.other_count ?? 0) > 0 ? "diferente" : "ninguno";
  }
  return null;
}

// La frase corta debajo del color: qué devolvió ML (o por qué no se pudo medir).
function statusText(s: PriceMonitorSnapshot): string {
  if (isEstimated(s)) return "estimado por similares";
  const st = stateOf(s);
  return st ? STATE_LABEL[st] : STATUS_LABEL[s.ml_status];
}

// Punto HUECO (borde, sin relleno): es el color ESTIMADO, no el real.
export function EstimatedDot({ color }: { color: SemaforoColor }) {
  return (
    <span
      className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground italic"
      title="Color estimado con la mediana de los similares confirmados. No es el color real."
    >
      <span className={cn("w-2.5 h-2.5 rounded-full shrink-0 border-2 bg-transparent", COLOR_META[color].ring)} />
      {COLOR_META[color].label} estimado
    </span>
  );
}

// La celda del color: el REAL (punto lleno) solo con idénticos; sin idénticos y con
// similares, el ESTIMADO (punto hueco); con solo diferentes, su propio estado; "Sin
// dato" únicamente cuando ML no devolvió nada (o falló).
function ColorCell({ s }: { s: PriceMonitorSnapshot }) {
  // Color real: de ML o, si las tiendas cuentan y no hay idéntico en ML, de las tiendas.
  if (s.ml_status === "ok" || s.price_basis === "tiendas") return <ColorDot color={s.color} />;
  if (isEstimated(s)) return <EstimatedDot color={s.estimated_color!} />;
  if (s.sin_competencia) {
    return (
      <span className="inline-flex items-center gap-1.5 text-xs font-medium"
        title="Se buscó en ML y nadie lo vende igual ni parecido: cuenta como verde (sin competencia)">
        <ColorDot color="verde" /> sin competencia en ML
      </span>
    );
  }
  if (!s.unmeasurable && stateOf(s) === "igual_sin_precio") {
    return (
      <span className="inline-flex items-center gap-1.5 text-xs font-medium"
        title="Está idéntico en ML pero la publicación no muestra precio: cuenta como verde">
        <ColorDot color="verde" /> en ML sin precio
      </span>
    );
  }
  if (s.unmeasurable) {
    return (
      <Badge variant="outline" title="No se puede medir tal como está cargado en Vendure: no cuenta como «Sin dato»">
        No medible · {UNMEASURABLE_LABEL[s.unmeasurable] ?? s.unmeasurable}
      </Badge>
    );
  }
  const st = stateOf(s);
  if (st === "diferente" || st === "similar" || st === "igual_sin_precio") {
    return (
      <Badge variant="outline" title="ML devolvió publicaciones, pero ninguna idéntica con precio: no hay color">
        {st === "diferente" ? "Solo diferentes" : st === "similar" ? "Solo similares" : "Idéntico sin precio"}
      </Badge>
    );
  }
  return <ColorDot color="sin_dato" />;
}

// «Ya pasó por el semáforo»: tiene color real (verde, amarillo o rojo) y la fecha del dato con que se midió.
function VerifiedMark({ s }: { s: PriceMonitorSnapshot }) {
  const real = s.ml_status === "ok" || s.price_basis === "tiendas";
  if (!real || !["verde", "amarillo", "rojo"].includes(s.color)) return null;
  const at = s.data_at ?? s.captured_at;
  const day = at ? new Date(at).toLocaleDateString("es-AR", { day: "2-digit", month: "2-digit" }) : null;
  return (
    <span className="block text-[11px] text-success mt-0.5" title="Ya pasó por el semáforo: el color sale de un dato real">
      ✓ Verificado{day ? ` · dato del ${day}` : ""}
    </span>
  );
}

function SnapshotRow({
  s,
  reverify,
  onReverifyStarted,
  storeSources,
  expanded,
  onToggle,
}: {
  s: PriceMonitorSnapshot;
  reverify: ReverifyState | undefined;
  onReverifyStarted: () => void;
  storeSources: SourceMeta[];
  expanded: boolean;
  onToggle: () => void;
}) {
  const name = s.product.name || s.product.id;
  return (
    <tr className="border-b border-border last:border-0 align-top hover:bg-muted/30">
      <td className="px-3 py-2">
        <button onClick={onToggle} className="flex items-center gap-2.5 text-left min-w-[220px]" title="Ver historial">
          <MiniThumb url={s.product.image_url} alt={name} />
          <span className="min-w-0">
            <span className="block font-medium text-foreground truncate max-w-[260px]">{name}</span>
            <span className="block text-xs text-muted-foreground">
              {s.product.code || `#${s.product.id}`} · {expanded ? "ocultar detalle" : "ver detalle"}
              {s.product.enabled === false && (
                <Badge variant="outline" className="ml-1.5 align-middle" title="Deshabilitado en Vendure: se mide solo para mostrar">
                  deshabilitado
                </Badge>
              )}
            </span>
          </span>
        </button>
        <RowActions s={s} reverify={reverify} onReverifyStarted={onReverifyStarted} />
      </td>
      <td className="px-3 py-2 whitespace-nowrap">
        <ColorCell s={s} />
        <VerifiedMark s={s} />
        <RecalcMark s={s} />
        {s.prev_color && s.prev_color !== s.color && (
          <span className="block text-[11px] text-muted-foreground mt-0.5">antes: {COLOR_META[s.prev_color].label}</span>
        )}
        <span className="block text-[11px] text-muted-foreground mt-0.5" title={s.ml_error ?? undefined}>
          {statusText(s)}
        </span>
        {s.review_flag?.startsWith("dudoso:") && (
          <span
            className="block text-[11px] text-warning mt-0.5"
            title="Es rojo, pero no entra a la bandeja de Pao: algo del dato no alcanza para apagar nada"
          >
            rojo dudoso: {REVIEW_REASON[s.review_flag.slice(7)] ?? s.review_flag.slice(7)}
          </span>
        )}
        {s.review_flag === "firme" && (
          <span className="block text-[11px] text-destructive mt-0.5" title="Rojo firme: candidato a la bandeja de Pao">
            rojo firme
          </span>
        )}
        {s.price_basis && s.price_basis !== "ml" && (
          <span
            className="block text-[11px] text-muted-foreground mt-0.5"
            title="El color usa también los idénticos de las tiendas (ajuste «Tiendas cuentan para el color»)"
          >
            {s.price_basis === "tiendas" ? "según tiendas" : "según ML + tiendas"}
          </span>
        )}
      </td>
      <td className="px-3 py-2 text-right num-tabular whitespace-nowrap">
        {isEstimated(s) ? (
          <span
            className="italic text-muted-foreground"
            title={`Estimado: mediana de ${s.estimated_listing_count} similar(es) confirmado(s). No es el precio de un idéntico.`}
          >
            ~{fmtArs(s.estimated_median_cents)}
          </span>
        ) : (
          fmtArs(s.ml_median_cents)
        )}
      </td>
      <td className="px-3 py-2 text-right num-tabular whitespace-nowrap">{fmtArs(s.ml_min_cents)}</td>
      <td className="px-3 py-2 text-right num-tabular whitespace-nowrap">
        {s.ml_status === "ok" ? (
          <>
            {s.ml_listing_count}
            <span className="block text-[11px] text-muted-foreground">{s.ml_seller_count} vend.</span>
          </>
        ) : isEstimated(s) ? (
          <span className="italic text-muted-foreground">
            {s.estimated_listing_count}
            <span className="block text-[11px]">confirmados</span>
          </span>
        ) : (
          "—"
        )}
      </td>
      <td className="px-3 py-2 text-right num-tabular whitespace-nowrap">
        {fmtArs(s.our_price_cents)}
        {s.tier_used && <span className="block text-[11px] text-muted-foreground">{s.tier_used}</span>}
      </td>
      {isEstimated(s) ? (
        <td
          className={cn("px-3 py-2 text-right num-tabular italic whitespace-nowrap opacity-80", marginClass(s.estimated_color!))}
          title="Ganancia estimada con la mediana de los similares confirmados. No es el color real."
        >
          {fmtPct(s.estimated_margin_pct)}
          <span className="block text-[11px] font-normal text-muted-foreground">estimada</span>
        </td>
      ) : (
        <td className={cn("px-3 py-2 text-right num-tabular font-semibold whitespace-nowrap", marginClass(s.color))}>
          {fmtPct(s.est_margin_pct)}
        </td>
      )}
      <td className="px-3 py-2">
        <SourceCell cell={s.cells?.ml} hideCounts />
        {s.matched_listings.length > 0 && s.match_source && (
          <span className="block text-[11px] text-muted-foreground">
            idéntico · {s.match_origin ? `${ORIGIN_LABEL[s.match_origin]} · ` : ""}
            {s.match_origin === "api" && s.ml_variant && s.ml_variant !== "titulo" && `búsqueda: ${VARIANT_LABEL[s.ml_variant] ?? s.ml_variant} · `}
            {MATCH_LABEL[s.match_source] ?? s.match_source}
            {s.match_confidence != null && ` (${Math.round(s.match_confidence * 100)}%)`}
          </span>
        )}
        <SimilarChip s={s} />
        <OtherChip s={s} />
        {s.web_state && s.web_state !== "ok" && s.ml_status !== "ok" && (
          <span className="block text-[11px] text-muted-foreground mt-0.5" title={s.ml_error ?? undefined}>
            {(s.web_via === "oficina" && OFICINA_STATE_LABEL[s.web_state]) || WEB_STATE_LABEL[s.web_state]}
          </span>
        )}
      </td>
      {storeSources.map((src) => (
        <td key={src.key} className="px-3 py-2">
          <SourceCell cell={s.cells?.[src.key]} />
        </td>
      ))}
      {storeSources.length > 0 && (
        <td className="px-3 py-2 whitespace-nowrap">
          <CheapestCell c={s.cheapest_outside} />
        </td>
      )}
      <td className="px-3 py-2 text-xs text-muted-foreground whitespace-nowrap">{fmtTime(s.captured_at)}</td>
    </tr>
  );
}

function ProductHistory({ productId }: { productId: string }) {
  const q = useQuery({
    queryKey: ["pm-history", productId],
    queryFn: () => getPriceMonitorHistory(productId),
  });
  if (q.isPending) return <p className="text-xs text-muted-foreground">Cargando historial…</p>;
  if (q.error) return <p className="text-xs text-destructive">No se pudo cargar el historial.</p>;
  const rows = q.data?.items ?? [];
  if (rows.length === 0) return <p className="text-xs text-muted-foreground">Sin historial.</p>;
  return (
    <table className="text-xs w-full max-w-2xl">
      <thead className="text-muted-foreground">
        <tr>
          <th className="text-left font-medium pr-4 py-1">Fecha</th>
          <th className="text-left font-medium pr-4 py-1">Color</th>
          <th className="text-right font-medium pr-4 py-1">Mediana ML</th>
          <th className="text-right font-medium pr-4 py-1">Nuestro</th>
          <th className="text-right font-medium py-1">Ganancia</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((h) => (
          <Fragment key={h.id}>
            <tr>
              <td className="pr-4 py-0.5 whitespace-nowrap">
                {fmtTime(h.captured_at)}
                {h.recalc && <span className="block text-[11px] text-muted-foreground">recalculado {fmtTime(h.recalc.at)}</span>}
              </td>
              <td className="pr-4 py-0.5">
                <ColorDot color={h.color} />
              </td>
              <td className="pr-4 py-0.5 text-right num-tabular">{fmtArs(h.ml_median_cents)}</td>
              <td className="pr-4 py-0.5 text-right num-tabular">{fmtArs(h.our_price_cents)}</td>
              <td className="py-0.5 text-right num-tabular">{fmtPct(h.est_margin_pct)}</td>
            </tr>
            {h.recalc?.before && (
              <tr className="text-muted-foreground">
                <td className="pr-4 py-0.5 pl-3 whitespace-nowrap">antes del cambio en Vendure</td>
                <td className="pr-4 py-0.5">
                  <ColorDot color={h.recalc.before.color} />
                </td>
                <td className="pr-4 py-0.5 text-right num-tabular">{fmtArs(h.ml_median_cents)}</td>
                <td className="pr-4 py-0.5 text-right num-tabular">{fmtArs(h.recalc.before.our_price_cents)}</td>
                <td className="py-0.5 text-right num-tabular">{fmtPct(h.recalc.before.est_margin_pct)}</td>
              </tr>
            )}
          </Fragment>
        ))}
      </tbody>
    </table>
  );
}

export function FilterGroup<T extends string | null>({
  label,
  value,
  options,
  onPick,
}: {
  label: string;
  value: T;
  options: { value: T; label: string }[];
  onPick: (v: T) => void;
}) {
  return (
    <div className="flex items-center gap-1.5 flex-wrap">
      <span className="text-[11px] uppercase tracking-wide text-muted-foreground">{label}</span>
      {options.map((o) => (
        <FilterChip key={String(o.value)} active={value === o.value} onClick={() => onPick(o.value)}>
          {o.label}
        </FilterChip>
      ))}
    </div>
  );
}

// Chip gris con borde punteado: lo similar NO usa el punto lleno de verde/amarillo/rojo
// (el color real es solo de los idénticos); su color estimado va aparte, con punto hueco.
function SimilarChip({ s }: { s: PriceMonitorSnapshot }) {
  const n = s.similar_count ?? 0;
  if (n === 0) return null;
  const ref = (s.similar_listings ?? []).map((m) => m.price_cents).filter((p): p is number => p != null);
  const lead = s.ml_status === "ok" ? "" : "Sin idéntico · ";
  return (
    <span
      className="inline-flex mt-1 px-2 py-0.5 rounded-full border border-dashed border-border text-[11px] text-muted-foreground"
      title="Publicaciones similares (otra marca conocida, pack, medidas o capacidad, o parecidas sin confirmar). Sin idéntico dan el color estimado; nunca el real."
    >
      {lead}
      {n} {n === 1 ? "similar" : "similares"}
      {ref.length > 0 && ` · ref. ${fmtArs(Math.min(...ref))}`}
    </span>
  );
}

// Solo diferentes: las publicaciones más parecidas que devolvió ML, con precio de referencia.
function OtherChip({ s }: { s: PriceMonitorSnapshot }) {
  const n = s.other_count ?? 0;
  if (n === 0) return null;
  const closest = (s.other_listings ?? []).find((m) => m.price_cents != null);
  return (
    <span
      className="inline-flex mt-1 ml-1 px-2 py-0.5 rounded-full border border-dotted border-border text-[11px] text-muted-foreground"
      title="Publicaciones que devolvió ML pero son otro producto. Se muestran con su precio como referencia y no cuentan para ningún color."
    >
      {n} {n === 1 ? "diferente" : "diferentes"}
      {closest && ` · la más parecida ${fmtArs(closest.price_cents)}`}
    </span>
  );
}

// Un similar muestra si cuenta para el color estimado y, si no, por qué.
function estimateText(m: MatchedListing): string {
  if (m.in_estimate) return "cuenta para el color estimado";
  if (m.source === "ambiguo") return "no cuenta para el estimado: sin confirmar";
  if (m.differences?.includes("cantidad")) return "no cuenta para el estimado: otro pack (su precio no es comparable)";
  if (m.differences?.includes("capacidad")) return "no cuenta para el estimado: otra capacidad";
  if (m.price_cents == null) return "no cuenta para el estimado: sin precio en pesos";
  return "no cuenta para el estimado";
}

function verdictText(m: MatchedListing, category: MatchCategory): string {
  const parts = [category === "igual" ? "Idéntico" : category === "similar" ? "Similar" : "Diferente"];
  if (m.origin) parts.push(ORIGIN_LABEL[m.origin]);
  let via = SOURCE_LABEL[m.source ?? ""] ?? m.source ?? "";
  if (m.source === "llm") via = `juez IA${m.confidence != null ? ` ${pct(m.confidence)}` : ""}`;
  else if (m.confidence != null) via += ` · confirmado por juez IA ${pct(m.confidence)}`;
  if (via) parts.push(via);
  return parts.join(" · ");
}

type Correction = "same" | "not_same";

type Pending = {
  mlId: string;
  title: string;
  kind: Correction;
  hasPrice: boolean;
  // "not_same": el motivo elegido (la etiqueta).
  motive?: string;
  undone: boolean;
  // Si "Deshacer" volvió a una marca anterior: 1 = "Es el mismo", 0 = "No es el mismo".
  restored?: 0 | 1;
};

// Qué encontramos en Mercado Libre. Siempre se muestra lo que devolvió ML, en tres
// listas: idénticos (cuentan para el color real), similares (dan el color estimado) y
// diferentes (solo referencia). Cada publicación con su % de foto y de nombre, precio,
// link, de dónde salió y el motivo. "No es el mismo" sobre un idéntico y "No tiene nada que
// ver" sobre un similar (los dos piden el motivo); "Es el mismo" sobre un similar o un
// diferente (pide confirmación). Todo se puede deshacer.
// «Reverificar» (busca ya en ML con Apify) y «Descartar» / «Volver a medir», debajo del nombre del producto.
function RowActions({
  s,
  reverify,
  onReverifyStarted,
}: {
  s: PriceMonitorSnapshot;
  reverify: ReverifyState | undefined;
  onReverifyStarted: () => void;
}) {
  const qc = useQueryClient();
  const [asking, setAsking] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const checking = reverify?.status === "running";

  async function run(action: () => Promise<void>, after?: () => void) {
    setBusy(true);
    setError(null);
    try {
      await action();
      after?.();
      await qc.invalidateQueries({ queryKey: ["pm-snapshots"] });
    } catch (err) {
      setError(err instanceof Error ? err.message : "No se pudo");
    } finally {
      setBusy(false);
    }
  }

  if (s.discarded) {
    return (
      <div className="mt-1.5 text-[11px] text-muted-foreground space-y-1">
        {s.product.enabled && (
          <Badge variant="warning" title="Lo descartaron, pero está publicado en Vendure: se sigue midiendo y Hugo no lo activa solo">
            descartado pero publicado
          </Badge>
        )}
        <span className="block">
          Descartado{s.discarded.by ? ` por ${s.discarded.by}` : ""} · {fmtTime(s.discarded.at)}
          {s.discarded.reason ? ` · ${s.discarded.reason}` : ""}
        </span>
        <Button variant="secondary" size="sm" className="h-6 px-2 text-[11px]" disabled={busy}
                onClick={() => run(() => undiscardProduct(s.product.id))}>
          Volver a medir
        </Button>
        {error && <span className="block text-destructive">{error}</span>}
      </div>
    );
  }

  return (
    <div className="mt-1.5 text-[11px] space-y-1">
      <div className="flex gap-1.5">
        <Button variant="secondary" size="sm" className="h-6 px-2 text-[11px]" disabled={busy || checking}
                title="Busca este producto en Mercado Libre ahora (una búsqueda paga de Apify) y recalcula el color"
                onClick={() => run(() => reverifyProduct(s.product.id), onReverifyStarted)}>
          {checking ? "Verificando…" : "Reverificar"}
        </Button>
        {!asking && (
          <Button variant="destructive" size="sm" className="h-6 px-2 text-[11px]" disabled={busy}
                  title="Sacarlo del semáforo: no se mide, no se busca y Hugo no lo activa"
                  onClick={() => setAsking(true)}>
            Descartar
          </Button>
        )}
      </div>
      {asking && (
        <div className="flex gap-1.5 items-center">
          <Input value={reason} maxLength={200} onChange={(e) => setReason(e.target.value)} disabled={busy}
                 aria-label="Motivo" placeholder="Motivo (opcional)" className="h-6 text-[11px] w-40" autoFocus />
          <Button variant="destructive" size="sm" className="h-6 px-2 text-[11px]" disabled={busy}
                  onClick={() => run(() => discardProduct(s.product.id, reason), () => setAsking(false))}>
            {busy ? "Guardando…" : "Confirmar"}
          </Button>
          <Button variant="ghost" size="sm" className="h-6 px-2 text-[11px]" disabled={busy}
                  onClick={() => setAsking(false)}>
            Cancelar
          </Button>
        </div>
      )}
      {reverify?.status === "ok" && (
        <span className="block text-success">
          Reverificado: {reverify.color ? COLOR_META[reverify.color as ColorFilter]?.label ?? reverify.color : "listo"}
          {reverify.results != null && ` · ${reverify.results} publicaciones`}
        </span>
      )}
      {reverify?.status === "error" && <span className="block text-warning">{reverify.reason}</span>}
      {error && <span className="block text-destructive">{error}</span>}
    </div>
  );
}

export function ListingsPanel({ s, onChanged }: { s: PriceMonitorSnapshot; onChanged?: () => void }) {
  const qc = useQueryClient();
  const [busy, setBusy] = useState<string | null>(null);
  const [asking, setAsking] = useState<{ mlId: string; kind: Correction } | null>(null);
  const [done, setDone] = useState<Pending | null>(null);
  const [error, setError] = useState<string | null>(null);
  const igual = [...s.matched_listings, ...(s.unpriced_listings ?? [])];
  const similar = s.similar_listings ?? [];
  const other = s.other_listings ?? [];

  async function refresh() {
    await Promise.all([
      qc.invalidateQueries({ queryKey: ["pm-snapshots"] }),
      qc.invalidateQueries({ queryKey: ["pm-history", s.product.id] }),
      qc.invalidateQueries({ queryKey: ["pm-summary"] }),
    ]);
    onChanged?.();
  }

  async function correct(m: MatchedListing, kind: Correction, motive = "", note = "") {
    setBusy(m.ml_id);
    setError(null);
    try {
      await (kind === "same" ? markTheSame(s.id, m.ml_id) : markNotTheSame(s.id, m.ml_id, motive, note));
      setAsking(null);
      const motiveLabel = DROP_MOTIVES.find((o) => o.code === motive)?.label;
      setDone({ mlId: m.ml_id, title: m.title || m.ml_id, kind, hasPrice: m.price_cents != null, motive: motiveLabel, undone: false });
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "No se pudo guardar");
    } finally {
      setBusy(null);
    }
  }

  async function undo() {
    if (!done) return;
    setBusy(done.mlId);
    setError(null);
    try {
      const r = await undoFeedback(s.product.id, done.mlId);
      setDone({ ...done, undone: true, restored: r.restored });
    } catch (err) {
      setError(err instanceof Error ? err.message : "No se pudo deshacer");
    } finally {
      setBusy(null);
    }
  }

  const specsLine = ourDimsText(s.our_specs);
  const webNote = s.web_state && s.web_state !== "ok" && s.ml_error ? s.ml_error : null;
  const cards = (list: MatchedListing[], category: MatchCategory) => (
    <div className="space-y-1.5">
      {list.map((m) => (
        <ListingCard
          key={m.ml_id}
          m={m}
          category={category}
          busy={busy === m.ml_id}
          asking={asking?.mlId === m.ml_id ? asking.kind : null}
          onAsk={(kind) => setAsking({ mlId: m.ml_id, kind })}
          onCancel={() => setAsking(null)}
          onConfirm={(kind, motive, note) => correct(m, kind, motive, note)}
        />
      ))}
    </div>
  );

  return (
    <div className="space-y-3">
      {specsLine && (
        <p className="text-xs text-muted-foreground">
          Nuestras medidas (Vendure): <span className="text-foreground">{specsLine}</span>
        </p>
      )}
      {webNote && <p className="text-xs text-muted-foreground">{webNote}</p>}
      {isEstimated(s) && (
        <p className="text-xs text-muted-foreground">
          No hay idénticos: el color <span className="text-foreground">{COLOR_META[s.estimated_color!].label.toLowerCase()}</span>{" "}
          es <span className="text-foreground">estimado</span> con {s.estimated_listing_count}{" "}
          {s.estimated_listing_count === 1 ? "similar confirmado" : "similares confirmados"} (mediana{" "}
          {fmtArs(s.estimated_median_cents)}): ganancia estimada{" "}
          <span className="text-foreground">{fmtPct(s.estimated_margin_pct)}</span>. No es el color real. Los similares
          sin confirmar, de otro pack o de otra capacidad se ven pero no cuentan.
        </p>
      )}
      {error && <p className="text-xs text-destructive">{error}</p>}
      {done && (
        <p className="flex items-center gap-2 flex-wrap p-2 rounded-md border border-border bg-muted/40 text-xs">
          {done.undone ? (
            <span>
              {done.restored != null
                ? `Listo: «${done.title}» volvió a la marca anterior («${done.restored === 1 ? "Es el mismo" : "No es el mismo"}»); la próxima corrida la respeta.`
                : `Listo: la próxima corrida vuelve a juzgar «${done.title}» sola.`}{" "}
              Este detalle se actualiza entonces.
            </span>
          ) : (
            <>
              <span>
                {done.kind === "same"
                  ? done.hasPrice
                    ? `«${done.title}» pasó a idéntica y cuenta para el color; la próxima corrida la respeta.`
                    : `«${done.title}» pasó a idéntica; cuenta para el color desde la próxima corrida (hoy no tiene precio).`
                  : `«${done.title}» pasó a diferentes${done.motive ? ` (${done.motive})` : ""} y no se va a usar para este producto en las próximas corridas; el juez lo tiene en cuenta para las demás.`}
              </span>
              <Button variant="secondary" size="sm" disabled={busy !== null} onClick={undo}>
                Deshacer
              </Button>
            </>
          )}
        </p>
      )}

      <div>
        <h4 className="text-xs font-semibold text-foreground mb-1.5">
          Idénticos <span className="font-normal text-muted-foreground">(cuentan para el color real)</span>
        </h4>
        {igual.length === 0 ? (
          <p className="text-xs text-muted-foreground">Ninguna publicación idéntica a lo nuestro.</p>
        ) : (
          cards(igual, "igual")
        )}
      </div>

      <div>
        <h4 className="text-xs font-semibold text-muted-foreground mb-1.5">
          Similares <span className="font-normal">(dan el color estimado; el precio es de referencia)</span>
        </h4>
        {similar.length === 0 ? (
          <p className="text-xs text-muted-foreground">Ninguna publicación similar.</p>
        ) : (
          cards(similar, "similar")
        )}
      </div>

      <div>
        <h4 className="text-xs font-semibold text-muted-foreground mb-1.5">
          Diferentes <span className="font-normal">(otro producto: solo referencia, no cuentan para nada)</span>
        </h4>
        {other.length === 0 ? (
          <p className="text-xs text-muted-foreground">ML no devolvió publicaciones de otro producto.</p>
        ) : (
          cards(other, "diferente")
        )}
      </div>

      {igual.length + similar.length + other.length === 0 && (
        <p className="text-xs text-muted-foreground">ML no devolvió ninguna publicación para este producto.</p>
      )}
    </div>
  );
}

function ListingCard({
  m,
  category,
  busy,
  asking,
  onAsk,
  onCancel,
  onConfirm,
}: {
  m: MatchedListing;
  category: MatchCategory;
  busy: boolean;
  asking: Correction | null;
  onAsk: (kind: Correction) => void;
  onCancel: () => void;
  onConfirm: (kind: Correction, motive?: string, note?: string) => void;
}) {
  const isIgual = category === "igual";
  const img = safeMlImage(m.image_url);
  const theirs = listingSpecsText(m.specs);
  // Idéntico con precio: la mediana de sus vendedores; el resto, el precio de referencia.
  const price = isIgual && m.median_cents != null ? m.median_cents : m.price_cents;
  const showReason = !isIgual || m.source === "manual";
  const sameText =
    m.price_cents != null
      ? "¿Seguro? Pasa a idéntica, cuenta para el color real y la próxima corrida la respeta."
      : "¿Seguro? Pasa a idéntica; cuenta para el color desde la próxima corrida (hoy no tiene precio).";
  return (
    <div
      className={cn(
        "rounded-md border px-2.5 py-2",
        category === "igual" && "border-border bg-background",
        category === "similar" && "border-dashed border-border bg-muted/30 text-muted-foreground",
        category === "diferente" && "border-dotted border-border bg-muted/20 text-muted-foreground",
      )}
    >
      <div className="flex items-start gap-3">
        <MiniThumb url={img} alt={m.title} />
        <div className="min-w-0 flex-1 space-y-0.5">
          <a
            href={safeMlHref(m.permalink, m.ml_id)}
            target="_blank"
            rel="noopener noreferrer"
            className="flex items-center gap-1 text-xs font-medium text-primary hover:underline"
            title={m.title}
          >
            <IconExternalLink className="w-3 h-3 shrink-0" />
            <span className="truncate">{m.title || m.ml_id}</span>
          </a>
          <p className="text-[11px]">
            <span className={cn("font-medium", isIgual && "text-foreground")}>{verdictText(m, category)}</span>
            {" · "}foto <span className="num-tabular">{pct(m.image_score)}</span> · nombre{" "}
            <span className="num-tabular">{pct(m.name_score)}</span>
          </p>
          {showReason && ((m.differences?.length ?? 0) > 0 || m.reason) ? (
            <p className="text-[11px] flex flex-wrap items-center gap-1">
              {(m.differences ?? []).map((d) => (
                <Badge key={d} variant="outline">
                  {DIFFERENCE_LABEL[d] ?? d}
                </Badge>
              ))}
              {m.reason && <span className="italic">{m.reason}</span>}
            </p>
          ) : null}
          {m.notes && m.notes.length > 0 && <p className="text-[11px] text-warning">{m.notes.join(" · ")}</p>}
          {category === "similar" && (
            <p className="text-[11px] italic">{estimateText(m)}</p>
          )}
          <p className="text-[11px]">
            {m.brand && <>marca {m.brand} · </>}
            {m.seller && <>vende {m.seller} · </>}
            {m.sold_quantity != null && <>{nfmt(m.sold_quantity)}+ vendidos · </>}
            {isIgual && m.listings > 1 && <>{m.listings} publicaciones · </>}
            {theirs && <>medidas de la publicación: {theirs}</>}
          </p>
        </div>
        <div className="text-right shrink-0 space-y-1">
          <p className="text-xs num-tabular font-semibold">{price != null ? fmtArs(price) : "sin precio"}</p>
          {asking === "same" ? (
            <div className="space-y-1 max-w-[210px]">
              <p className="text-[11px] text-foreground">{sameText}</p>
              <div className="flex justify-end gap-1.5">
                <Button variant="secondary" size="sm" disabled={busy} onClick={onCancel}>
                  Cancelar
                </Button>
                <Button size="sm" disabled={busy} onClick={() => onConfirm("same")}>
                  {busy ? "Guardando…" : "Sí, es el mismo"}
                </Button>
              </div>
            </div>
          ) : asking === null ? (
            <div className="flex flex-col items-end gap-1">
              {!isIgual && (
                <Button variant="secondary" size="sm" disabled={busy} onClick={() => onAsk("same")}>
                  Es el mismo
                </Button>
              )}
              {category !== "diferente" && (
                <Button variant="secondary" size="sm" disabled={busy} onClick={() => onAsk("not_same")}>
                  {isIgual ? "No es el mismo" : "No tiene nada que ver"}
                </Button>
              )}
            </div>
          ) : null}
        </div>
      </div>
      {asking === "not_same" && (
        <DropForm
          isIgual={isIgual}
          busy={busy}
          onCancel={onCancel}
          onDrop={(motive, note) => onConfirm("not_same", motive, note)}
        />
      )}
    </div>
  );
}

// Por qué se saca una publicación: un motivo de la lista y una nota (obligatoria con "Otro").
// Queda en su card y el juez lo recibe para ese producto en las próximas corridas.
function DropForm({
  isIgual,
  busy,
  onCancel,
  onDrop,
}: {
  isIgual: boolean;
  busy: boolean;
  onCancel: () => void;
  onDrop: (motive: string, note: string) => void;
}) {
  const group = useId();
  const [motive, setMotive] = useState("");
  const [note, setNote] = useState("");
  const needsNote = motive === "otro";
  const valid = motive !== "" && (!needsNote || note.trim() !== "");
  return (
    <div className="mt-2 pt-2 border-t border-border space-y-2 text-foreground">
      <p className="text-[11px]">
        {isIgual
          ? "¿Por qué no es el mismo? Pasa a diferentes y no se usa en las próximas corridas."
          : "¿Por qué no tiene nada que ver? Pasa a diferentes, deja de contar para el estimado y no se usa en las próximas corridas."}
      </p>
      <fieldset className="grid grid-cols-2 gap-x-3 gap-y-1 text-[11px]" disabled={busy}>
        <legend className="sr-only">Motivo</legend>
        {DROP_MOTIVES.map((o, i) => (
          <label key={o.code} className="flex items-center gap-1.5 cursor-pointer">
            <input
              type="radio"
              name={group}
              value={o.code}
              checked={motive === o.code}
              onChange={() => setMotive(o.code)}
              autoFocus={i === 0}
            />
            {o.label}
          </label>
        ))}
      </fieldset>
      <Input
        value={note}
        maxLength={DROP_NOTE_MAX}
        onChange={(e) => setNote(e.target.value)}
        disabled={busy}
        aria-label="Nota"
        aria-required={needsNote}
        aria-describedby={`${group}-aviso`}
        placeholder={needsNote ? "Contá por qué (obligatorio)" : "Nota (opcional)"}
        className="h-8 text-xs"
      />
      <p id={`${group}-aviso`} className="text-[11px] text-muted-foreground">
        La lee el juez (servicio externo): no pongas costos, proveedores ni datos de clientes.
      </p>
      <div className="flex justify-end gap-1.5">
        <Button variant="secondary" size="sm" disabled={busy} onClick={onCancel}>
          Cancelar
        </Button>
        <Button size="sm" disabled={busy || !valid} onClick={() => onDrop(motive, note)}>
          {busy ? "Guardando…" : "Sacar"}
        </Button>
      </div>
    </div>
  );
}
