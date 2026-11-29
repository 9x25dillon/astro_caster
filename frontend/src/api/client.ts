// api/client.ts — thin typed wrapper over the FastAPI backend.
// @astra/core (chart/tarot/forecast engines + astronomy-engine, ~200 kB) is
// only needed for the offline fallbacks, so it's dynamically imported — Vite
// splits it into its own chunk loaded on first offline use, not on app boot.
// Types are erased, so `import type` here adds no runtime dependency.
import type {
  ChartRequest as CoreChartRequest,
  ChartResponse as CoreChartResponse,
} from "@astra/core";

let _corePromise: Promise<typeof import("@astra/core")> | null = null;
function core(): Promise<typeof import("@astra/core")> {
  // initSwisseph brings up the WASM Swiss engine for the extended bodies
  // (Node/Chiron/Lilith). It never throws — on failure charts simply carry
  // the astronomy-engine set. Assets are same-origin and SW-precached.
  return (_corePromise ??= import("@astra/core").then(async (m) => {
    await m.initSwisseph();
    return m;
  }));
}
import { premiumAvailable, consumePremium } from "../lib/freeAllowance";
import type {
  BirthInput,
  ChartResponse,
  Lens,
  Selection,
  TransitResponse,
} from "../types";

// Versioned API base. The backend also serves bare /api/* so an app shell
// cached before a backend upgrade keeps working (skew tolerance).
//
// RELATIVE ON THE WEB, ABSOLUTE IN THE APK. Capacitor serves the bundle from
// its own `https://localhost` origin, so a relative `/api/v1` inside the
// Android app resolves to a server that does not exist — every call fails and
// the on-device fallback answers. That is invisible in the good case (charts
// still appear, correctly, computed locally) and fatal in the paid one: the
// written readings, the narrated voice and the daily transit are all
// backend-work, so an imported entitlement bought exactly nothing. The app's
// own home screen says "the unlock is for the written work", which the APK
// could not deliver.
//
// Set at build time (see APK_A0_FINDINGS.md):
//   VITE_READER_MODE=1 VITE_API_BASE=https://app.astra-arcana.com/api/v1 npm run build
//
// This does NOT weaken the offline claim. The landing page's promise is that
// the app never fetches CODE from us — fetching data over an API is a
// different thing, the deterministic engine still runs on-device, and the
// three-tier fallback in generate() means a dead network degrades exactly as
// it always has. Unset (the web build) keeps the relative path, so the
// website is byte-for-byte unaffected.
export const API_BASE: string =
  ((import.meta.env?.VITE_API_BASE ?? "") as string).replace(/\/+$/, "") || "/api/v1";
const BASE = API_BASE;

// Session ID — random per browser session, resets on tab close, never persisted.
const _sessionId = crypto.randomUUID();

/** Fire-and-forget UI event. Silently drops on network failure. */
export function trackEvent(name: string, props?: Record<string, unknown>): void {
  fetch(`${BASE}/telemetry/event`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, props: props ?? null, session_id: _sessionId }),
  }).catch(() => undefined);
}

/** API error carrying the HTTP status so callers can branch on it (e.g. 402 →
 *  support flow) without string-parsing. Message format is unchanged from the
 *  previous plain Error, so existing `String(e)` displays are unaffected. */
export class ApiError extends Error {
  constructor(public status: number, public detail: string) {
    super(`${status}: ${detail}`);
    this.name = "ApiError";
  }
}

/** FastAPI refuses with `{"detail": "..."}`, and the body arrives as text. The
 *  sentence inside it is written FOR THE READER — several of them name the
 *  next thing to do — so a caller that shows the raw body shows a reader a
 *  JSON envelope wrapped around their own instructions. Unwrap it once, here,
 *  rather than at every call site that got it right. Anything that isn't that
 *  shape (an nginx page, a proxy timeout) passes through untouched. */
function unwrapDetail(body: string): string {
  try {
    const parsed = JSON.parse(body);
    const d = parsed?.detail;
    if (typeof d === "string" && d) return d;
  } catch {
    /* not JSON — an edge or proxy answered instead of the app */
  }
  return body;
}

async function post<T>(path: string, body: unknown): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const raw = await res.text().catch(() => res.statusText);
    throw new ApiError(res.status, unwrapDetail(raw));
  }
  return res.json() as Promise<T>;
}

export function generateChart(birth: BirthInput): Promise<ChartResponse> {
  return post<ChartResponse>("/generate-chart", birth);
}

/**
 * On-device chart cast via @astra/core (MOBILE_ROADMAP §3/H1). Used as the
 * last-resort fallback when the backend is unreachable and there's no cached
 * chart for this birth data. Full backend body set — Sun–Pluto plus Node /
 * Chiron / Lilith via the bundled WASM Swiss engine.
 */
export async function localChart(birth: BirthInput): Promise<ChartResponse> {
  // @astra/core mirrors models.py; BirthInput is a structural superset of
  // ChartRequest (the extra `label` is ignored by the engine).
  const { calculateChart } = await core();
  return calculateChart(birth as unknown as CoreChartRequest) as unknown as ChartResponse;
}

export function fetchTransits(
  natal: BirthInput,
  transitIso: string
): Promise<TransitResponse> {
  return post<TransitResponse>("/transits", {
    natal,
    transit_iso: transitIso,
  });
}

export interface AIResult {
  interpretation: string;
  source: "llm" | "offline";
  model: string;
  provider?: "kgirl" | "ollama" | "openai" | "offline";
  note?: string;
  /** Why a reading came from the deterministic engine rather than a model.
   *  "chosen" is a feature; the other three are the product falling short, and
   *  the reader is entitled to know which one they got. */
  offline_reason?: "chosen" | "capped" | "degraded" | "unconfigured";
  /** Set when this reading came from the replay store rather than a fresh
   *  generation — an ISO timestamp of when it was first written. The reader is
   *  told: an answer that silently never changes is indistinguishable from a
   *  broken one. */
  replayed_at?: string;
  focal_house?: number;
  // kgirl topological-consensus metadata (present only for the kgirl provider).
  coherence?: number;
  energy?: number;
  decision?: string;
  model_names?: string[];
  rag_hits?: string[];
}

export function aiAsk(
  query: string,
  chart: ChartResponse,
  lens: Lens,
  selection: Selection | null,
  depth: "quick" | "deep" = "quick",
  entitlement?: string | null,
  preferOffline = false
): Promise<AIResult> {
  // FREE-1 — claim today's premium allowance if any is left. The server honours
  // this for the FREE TIER ONLY and only to pick a better writer at a short
  // length; it can never unlock a paid feature or raise a paid tier's budget.
  // Spent on SUCCESS only (below), so a failed or offline reading costs nothing.
  const claimed = premiumAvailable();
  return post<AIResult>("/ai-ask", {
    query,
    chart,
    lens,
    depth,
    entitlement: entitlement ?? null,
    selected_type: selection?.type ?? null,
    selected_id: selection?.id ?? null,
    free_premium: claimed,
    prefer_offline: preferOffline,
  }).then((r) => {
    // Only a real provider call spends the allowance. The offline compiler is
    // free to run, so a reading that fell back to it must not cost a turn.
    if (claimed && !entitlement && r.source === "llm") consumePremium();
    return r;
  });
}

export function aiSuggestions(chart: ChartResponse, lens: Lens): Promise<AIResult> {
  return post<AIResult>("/suggestions", { query: "", chart, lens });
}

export interface StreamHandlers {
  onMeta?: (m: { provider: string; model: string }) => void;
  onChunk?: (text: string) => void;
  onDone?: (meta: Partial<AIResult>) => void;
  onError?: (msg: string) => void;
}

function parseSSE(block: string): { event: string; data: unknown } | null {
  let event = "message";
  let dataStr = "";
  for (const line of block.split("\n")) {
    if (line.startsWith("event:")) event = line.slice(6).trim();
    else if (line.startsWith("data:")) dataStr += line.slice(5).trim();
  }
  if (!dataStr) return null;
  try {
    return { event, data: JSON.parse(dataStr) };
  } catch {
    return { event, data: dataStr };
  }
}

/** Stream Astra's reflection token-by-token via Server-Sent Events. */
export async function aiAskStream(
  query: string,
  chart: ChartResponse,
  lens: Lens,
  selection: Selection | null,
  depth: "quick" | "deep",
  handlers: StreamHandlers,
  entitlement?: string | null,
  signal?: AbortSignal,
  preferOffline = false
): Promise<void> {
  const res = await fetch(`${BASE}/ai-ask-stream`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      query,
      chart,
      lens,
      depth,
      entitlement: entitlement ?? null,
      prefer_offline: preferOffline,
      selected_type: selection?.type ?? null,
      selected_id: selection?.id ?? null,
    }),
    signal,
  });
  if (!res.ok || !res.body) {
    throw new Error(`stream ${res.status}: ${await res.text().catch(() => res.statusText)}`);
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let idx: number;
    while ((idx = buf.indexOf("\n\n")) !== -1) {
      const block = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      const ev = parseSSE(block);
      if (!ev) continue;
      if (ev.event === "meta") handlers.onMeta?.(ev.data as { provider: string; model: string });
      else if (ev.event === "chunk") handlers.onChunk?.(ev.data as string);
      else if (ev.event === "done") handlers.onDone?.(ev.data as Partial<AIResult>);
      else if (ev.event === "error") handlers.onError?.(String(ev.data));
    }
  }
}

// --- Health + premium TTS ---------------------------------------------------

export interface Health {
  status: string;
  ephemeris: string;
  // Public health carries coarse AI availability only; model names and the
  // key fingerprint are operator-only (/api/admin/ai-status).
  ai: { mode: string; configured: boolean };
  tts: { available: boolean; default_voice_id: string | null; model: string | null };
}

export function getHealth(): Promise<Health> {
  return fetch(`${BASE}/health`).then((r) => r.json());
}

export interface ElevenVoice {
  voice_id: string;
  name: string;
  category: string;
}

export function getTtsVoices(): Promise<{ available: boolean; voices: ElevenVoice[] }> {
  return fetch(`${BASE}/tts/voices`).then((r) => r.json());
}

/** Synthesize speech via ElevenLabs; returns an MP3 blob. Throws if unavailable. */
export async function ttsSynthesize(
  text: string,
  voiceId?: string | null,
  entitlement?: string | null
): Promise<Blob> {
  const res = await fetch(`${BASE}/tts`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text, voice_id: voiceId ?? null, entitlement: entitlement ?? null }),
  });
  if (!res.ok) {
    const detail = await res.text().catch(() => res.statusText);
    throw new Error(`tts ${res.status}: ${detail}`);
  }
  return res.blob();
}

// --- Open-paywall entitlements ----------------------------------------------

export interface Entitlement {
  token: string;
  tier: string;
  verified: boolean;
  exp: number;
}

export interface EntitlementStatus {
  supporter: boolean;
  tier: string;
  verified: boolean;
  exp: number | null;
  premium_features: string[];
}

// The card-vs-crypto classifier lives in lib/paymentRef.ts (it is routing
// logic, not an API call) and is re-exported here so every caller reaches it
// the same way.
export { STRIPE_REF_RE, looksLikeStripeReference } from "../lib/paymentRef";

/** Re-issue a paid TIER from its Stripe reference. Mints nothing new: the
 *  server re-proves the payment at Stripe, checks the ledger has not revoked
 *  it, and hands back proof of what was already bought. The tier sibling of
 *  `restoreReportClaim`.
 *
 *  402 the payment never completed or is no longer live · 404 unknown here, or
 *  real but with no tier on record · 409 refunded/cancelled, or a deluxe
 *  report payment (restored from its Oracle session instead) · 503 no card
 *  rail on this observatory. */
export function restoreEntitlement(
  reference: string,
): Promise<{ granted: boolean; tier: string; note: string; entitlement: Entitlement }> {
  return post("/entitlement/restore", { reference });
}

/** Swap a still-valid key for a fresh one with a new expiry (same tier, same
 *  payment). The server supersedes the old key, so the caller MUST store the
 *  returned token — after this call the one it sent stops verifying. For a
 *  subscription the server re-checks Stripe first: a cancelled plan is not
 *  renewed (402). 401 = the presented key is already invalid; nothing changes. */
export function renewEntitlement(
  token: string,
): Promise<{ granted: boolean; tier: string; entitlement: Entitlement }> {
  return post("/entitlement/renew", { entitlement: token });
}

export function checkEntitlement(token: string): Promise<EntitlementStatus> {
  // Token travels in a header — a ?token= query string would land in access
  // logs and proxy caches.
  return fetch(`${BASE}/entitlement`, {
    headers: { "X-AAE-Token": token },
  }).then((r) => r.json());
}

// ── Forecast ──────────────────────────────────────────────────────────────────

export interface ForecastEvent {
  date: string;         // ISO date "YYYY-MM-DD"
  jd: number;
  type: "station" | "transit_natal" | "transit_transit";
  planet: string;
  glyph: string;
  aspect: string | null;
  target: string | null;
  target_glyph: string | null;
  orb: number;
  significance: "high" | "medium" | "low";
  direction: "retrograde" | "direct" | null;
  summary: string;
  meaning: string;
  color: string;
  harmony: "harmonious" | "challenging" | "neutral" | null;
}

export interface ForecastResponse {
  events: ForecastEvent[];
  start: string;
  days: number;
  natal_count: number;
}

export function fetchForecast(
  natal: BirthInput,
  days = 90,
  minSig: "high" | "medium" | "low" = "medium",
): Promise<ForecastResponse> {
  return post<ForecastResponse>("/forecast", {
    natal,
    days,
    include_natal: true,
    include_transit_transit: true,
    min_sig: minSig,
  });
}

// Display maps for the on-device forecast (the backend carries these server-side;
// offline we add them to the structural events @astra/core produces).
const FC_GLYPHS: Record<string, string> = {
  Sun: "☉", Moon: "☽", Mercury: "☿", Venus: "♀", Mars: "♂", Jupiter: "♃",
  Saturn: "♄", Uranus: "♅", Neptune: "♆", Pluto: "♇", Chiron: "⚷",
  "North Node": "☊", Ascendant: "Asc", Midheaven: "MC",
};
const FC_ASPECT_COLOR: Record<string, string> = {
  Conjunction: "#c9a84c", Opposition: "#b03a2e", Square: "#b03a2e",
  Trine: "#2e86c1", Sextile: "#48a999",
};

// Mirrors main.py's _NATAL_EXCLUDE complement (no South Node / Lilith / PoF).
const FC_NATAL_TARGETS = ["Sun", "Moon", "Mercury", "Venus", "Mars", "Jupiter",
  "Saturn", "Uranus", "Neptune", "Pluto", "North Node", "Chiron",
  "Ascendant", "Midheaven"];

/** Natal longitudes for the transit scanner, in the TROPICAL frame the scanner
 *  runs in (backend _tropical_natal_map): a sidereal chart's longitudes are
 *  shifted by the tropical-Sun − chart-Sun difference at the chart's JD, or
 *  every aspect would sit an ayanamsha (~24°) off. */
function tropicalNatalMap(
  m: Awaited<ReturnType<typeof core>>,
  chart: CoreChartResponse,
): Record<string, number> {
  let shift = 0;
  if (chart.meta.zodiac === "sidereal") {
    const sun = chart.planets.find((p) => p.id === "Sun");
    const jdS = chart.meta.julian_day;
    if (sun && jdS) {
      const trop = m.eclipticLonSpeed(parseFloat(jdS), "Sun");
      if (trop) shift = m.norm360(trop.lon - sun.longitude);
    }
  }
  const natalMap: Record<string, number> = {};
  for (const p of chart.planets) {
    if (FC_NATAL_TARGETS.includes(p.id)) natalMap[p.id] = m.norm360(p.longitude + shift);
  }
  return natalMap;
}

/**
 * On-device transit forecast via @astra/core (MOBILE_ROADMAP §3/H1). Computes
 * the natal chart locally, then scans transits in the browser — the same events
 * the backend gives (full mover list incl. Chiron and the true Node). Used
 * as the fallback when the backend is unreachable.
 */
export async function localForecast(
  natal: BirthInput,
  days = 90,
  minSig: "high" | "medium" | "low" = "medium",
): Promise<ForecastResponse> {
  const m = await core();
  const { generateForecast } = m;
  const chart = m.calculateChart(natal as unknown as CoreChartRequest);
  const natalMap = tropicalNatalMap(m, chart);

  const start = localToday();
  const coreEvents = generateForecast(natalMap, start, days, minSig);
  const events: ForecastEvent[] = coreEvents.map((e) => {
    const color = e.type === "station"
      ? (e.direction === "retrograde" ? "#b87333" : "#c9a84c")
      : FC_ASPECT_COLOR[e.aspect ?? ""] ?? "#9a8f78";
    const meaning = e.type === "station"
      ? `${e.planet} turns ${e.direction} — a review phase for what it governs.`
      : e.summary + (e.harmony === "harmonious"
          ? " A supportive current." : e.harmony === "challenging"
          ? " Tension asking for adaptation." : " A significant meeting of currents.");
    return {
      date: e.date, jd: 0, type: e.type, planet: e.planet,
      glyph: FC_GLYPHS[e.planet] ?? e.planet,
      aspect: e.aspect, target: e.target,
      target_glyph: e.target ? (FC_GLYPHS[e.target] ?? e.target) : null,
      orb: e.orb, significance: e.significance as ForecastEvent["significance"],
      direction: e.direction as ForecastEvent["direction"],
      summary: e.summary, meaning,
      color, harmony: e.harmony as ForecastEvent["harmony"],
    };
  });
  return { events, start, days, natal_count: Object.keys(natalMap).length };
}

// ── Astra Arcana — natal tarot (symbolic mirror, never prediction) ──────────────

export type SpreadType =
  | "daily" | "three_card" | "elemental_balance" | "planetary_seven"
  | "twelve_house" | "relationship" | "transit_pressure"
  | "shadow_integration" | "creative_expression"
  | "celtic_cross" | "horseshoe" | "tree_of_life";

export interface TarotCard {
  id: string;
  name: string;
  arcana: "major" | "minor";
  number: number | null;
  suit: "wands" | "cups" | "swords" | "pentacles" | null;
  keywords: string[];
  element: string | null;
  astrology: string[];
  upright: string | null;
  reversed_meaning: string | null;
}

export interface ArcanaCardLink {
  body: string;
  sign: string | null;
  house: number | null;
  card: TarotCard;
  note: string;
}

export interface NatalArcanaSignature {
  links: ArcanaCardLink[];
  dominant_element: string;
  dominant_modality: string;
  suit_bias: Record<string, number>;
  major_weights: Record<string, number>;
  themes: string[];
  shadows: string[];
  disclaimer: string;
}

export type SourceSystem = "golden_dawn" | "rws" | "thoth" | "jungian";

export const SOURCE_LABELS: Record<SourceSystem, string> = {
  golden_dawn: "Golden Dawn / Hermetic",
  rws: "Rider-Waite-Smith",
  thoth: "Thoth (Crowley-Harris)",
  jungian: "Psychological / Jungian",
};

export interface WeightSource {
  label: string;
  weight: number;
}

export interface DrawnCard {
  position: string;
  card: TarotCard;
  reversed: boolean;
  natal_link: string | null;
  meaning: string;
  activity: string | null;
  journal_prompt: string | null;
  weight_sources: WeightSource[];
}

export interface TarotReadingResponse {
  spread: SpreadType;
  source: SourceSystem;
  question: string;
  seed: string;
  signature: NatalArcanaSignature;
  cards: DrawnCard[];
  interpretation: string;
  ai_source: "llm" | "offline" | null;
  lessons: Record<string, string>[];
  activities: Record<string, string>[];
  disclaimer: string;
}

export interface ArcanaDay {
  date: string;
  transit_summary: string;
  natal_link: string | null;
  card: TarotCard;
  reversed: boolean;
  lesson: string;
  shadow: string;
  best_expression: string;
  alignment_action: string;
  journal_prompt: string;
}

export interface ArcanaForecastResponse {
  start: string;
  days: number;
  cards: ArcanaDay[];
  disclaimer: string;
}

export function fetchNatalArcana(chart: ChartResponse): Promise<NatalArcanaSignature> {
  return post<NatalArcanaSignature>("/natal-arcana", chart);
}

/** On-device natal-arcana signature via @astra/core (links/themes/shadows match
 *  the backend exactly). Fallback when /api/natal-arcana is unreachable. */
export async function localNatalArcana(chart: ChartResponse): Promise<NatalArcanaSignature> {
  const { buildLocalSignature } = await core();
  return buildLocalSignature(
    chart as unknown as CoreChartResponse,
  ) as unknown as NatalArcanaSignature;
}

// Local calendar date "YYYY-MM-DD" in the browser's own timezone.
export function localToday(): string {
  const d = new Date();
  const m = `${d.getMonth() + 1}`.padStart(2, "0");
  const day = `${d.getDate()}`.padStart(2, "0");
  return `${d.getFullYear()}-${m}-${day}`;
}

function browserTz(): string | undefined {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || undefined;
  } catch {
    return undefined;
  }
}

export function fetchTarotReading(
  chart: ChartResponse,
  spread: SpreadType,
  question: string,
  opts: {
    includeAi?: boolean;
    entitlement?: string | null;
    source?: SourceSystem;
    date?: string;
  } = {},
): Promise<TarotReadingResponse> {
  return post<TarotReadingResponse>("/tarot-reading", {
    chart,
    spread,
    // The querent's local day is the unit of meaning: default a daily draw to the
    // browser's local date so it doesn't depend on the server clock (Phase 1.4).
    date: opts.date ?? (spread === "daily" ? localToday() : null),
    source: opts.source ?? "golden_dawn",
    question,
    include_activities: true,
    include_lessons: true,
    include_ai: opts.includeAi ?? false,
    entitlement: opts.entitlement ?? null,
  });
}

/**
 * On-device tarot reading via @astra/core (MOBILE_ROADMAP §3/H1). The seed and
 * dealt cards reproduce the backend's OFFLINE reading exactly for the same
 * chart; AI enrichment and lesson/activity generators are backend-only, so
 * those fields come back empty. Used as the fallback when the backend is down.
 */
export async function localTarotReading(
  chart: ChartResponse,
  spread: SpreadType,
  question: string,
  opts: { source?: SourceSystem; date?: string; seed?: string | null } = {},
): Promise<TarotReadingResponse> {
  const { buildLocalReading } = await core();
  const r = buildLocalReading(chart as unknown as CoreChartResponse, spread, question, {
    date: opts.date ?? (spread === "daily" ? localToday() : null),
    source: opts.source ?? "golden_dawn",
    // Reproducing a stored session, not casting a new one — see buildLocalReading.
    seed: opts.seed ?? null,
  });
  return r as unknown as TarotReadingResponse;
}

export interface LearningStep {
  order: number;
  stage: string;
  card: TarotCard;
  focus: string;
  practice: string;
  journal: string;
}

export interface LearningPathResponse {
  source: SourceSystem;
  anchor: string;
  growth_edge: string;
  lineage: string;
  steps: LearningStep[];
  disclaimer: string;
}

export function fetchLearningPath(
  chart: ChartResponse,
  opts: { source?: SourceSystem; steps?: number; entitlement?: string | null } = {},
): Promise<LearningPathResponse> {
  return post<LearningPathResponse>("/learning-path", {
    chart,
    source: opts.source ?? "golden_dawn",
    steps: opts.steps ?? 5,
    entitlement: opts.entitlement ?? null,
  });
}

// ── Oracle Report — paid Fable 5 enriched synthesis (oracle tier only) ────────

export interface OracleReportResponse {
  spread: SpreadType;
  source: SourceSystem;
  question: string;
  seed: string;
  lineage: string;
  report: string;
  ai_source: "llm" | "offline";
  model: string | null;
  disclaimer: string;
}

/** The paid enriched reading. The backend answers 402 for anything below
 *  oracle tier — catch it and route the user to the support flow. */
export function fetchOracleReport(
  chart: ChartResponse,
  question: string,
  opts: {
    spread?: SpreadType;
    source?: SourceSystem;
    date?: string;
    entitlement?: string | null;
  } = {},
): Promise<OracleReportResponse> {
  return post<OracleReportResponse>("/oracle-report", oracleReportBody(chart, question, opts));
}

function oracleReportBody(
  chart: ChartResponse,
  question: string,
  opts: { spread?: SpreadType; source?: SourceSystem; date?: string; entitlement?: string | null },
) {
  return {
    chart,
    spread: opts.spread ?? "three_card",
    source: opts.source ?? "golden_dawn",
    question,
    date: opts.date ?? ((opts.spread ?? "three_card") === "daily" ? localToday() : null),
    entitlement: opts.entitlement ?? null,
  };
}

/** Handlers for a streamed long-form report. `onDone` carries the
 *  AUTHORITATIVE result and must be rendered over anything accumulated from
 *  `onChunk` — when the AI layer declines part-way, `done` carries the
 *  deterministic edition as a replacement, not an append. */
export interface ReportStreamHandlers<T> {
  onChunk?: (text: string) => void;
  onDone?: (result: T) => void;
  onError?: (message: string) => void;
}

/**
 * POST a long generation to an SSE route and read it to its `done` frame.
 *
 * Why streaming at all: Cloudflare answers the browser with a 524 if an origin
 * has not finished a buffered response within 100 seconds, and the Oracle
 * Report and the deluxe edition both run longer than that. The server then
 * finishes, bills the model call, and throws the result away — the customer
 * paid and received nothing. Bytes in flight reset Cloudflare's timer.
 *
 * Every 4xx surfaces as an ApiError (402 tier / 402 claim / 409 session /
 * 429), because a deliberate refusal retried on the buffered route only fails
 * again more slowly. A stream that cannot be opened at all — a network error,
 * a 5xx, an old cached service worker, a proxy that strips event streams —
 * falls back to the buffered route, so a reader is never worse off than before.
 */
async function streamReport<T>(
  path: string,
  body: unknown,
  handlers: ReportStreamHandlers<T>,
  fallback: () => Promise<T>,
  label: string,
  signal?: AbortSignal,
): Promise<void> {
  let res: Response;
  try {
    res = await fetch(`${BASE}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal,
    });
  } catch (e) {
    if (signal?.aborted) throw e;
    handlers.onDone?.(await fallback());
    return;
  }
  if (res.status >= 400 && res.status < 500) {
    const raw = await res.text().catch(() => res.statusText);
    throw new ApiError(res.status, unwrapDetail(raw));
  }
  const type = res.headers.get("content-type") ?? "";
  if (!res.ok || !res.body || !type.includes("text/event-stream")) {
    handlers.onDone?.(await fallback());
    return;
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  let finished = false;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let idx: number;
    while ((idx = buf.indexOf("\n\n")) !== -1) {
      const block = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      const ev = parseSSE(block);
      if (!ev) continue;
      if (ev.event === "chunk") handlers.onChunk?.(ev.data as string);
      else if (ev.event === "done") {
        finished = true;
        handlers.onDone?.(ev.data as T);
      } else if (ev.event === "error") handlers.onError?.(String(ev.data));
    }
  }
  // No `done` frame means no report, however much text arrived — say so
  // rather than leave a half-written page looking finished.
  if (!finished) handlers.onError?.(`the ${label} was cut off before it finished — try again`);
}

/** The Oracle Report, streamed (see `streamReport`). Same gating as
 *  `fetchOracleReport`: 402 below oracle tier arrives as an ApiError. */
export function fetchOracleReportStream(
  chart: ChartResponse,
  question: string,
  opts: {
    spread?: SpreadType;
    source?: SourceSystem;
    date?: string;
    entitlement?: string | null;
    signal?: AbortSignal;
  },
  handlers: ReportStreamHandlers<OracleReportResponse>,
): Promise<void> {
  return streamReport(
    "/oracle-report-stream", oracleReportBody(chart, question, opts), handlers,
    () => fetchOracleReport(chart, question, opts), "Oracle Report", opts.signal);
}

// ── The Course — Fable-designed personal curriculum (oracle tier only) ────────

export interface CourseResponse {
  course_id: string;
  source: SourceSystem;
  lineage: string;
  anchor: string;
  growth_edge: string;
  focus: string;
  lessons: number;
  course: string;
  ai_source: "llm" | "offline";
  model: string | null;
  disclaimer: string;
}

/**
 * The Course, streamed.
 *
 * A course takes ~125 seconds to compose, and Cloudflare answers the browser
 * with a **524** if an origin has not produced a complete response within 100.
 * Production logged `POST /api/v1/course 200 125534ms` — composed, billed, and
 * then discarded, with an error page for the reader. Bytes in flight reset that
 * timer, so streaming is the fix; watching it write is the bonus.
 *
 * `onChunk` receives the curriculum as it is written. `onDone` carries the
 * AUTHORITATIVE CourseResponse and its `course` field must be rendered over
 * anything accumulated from chunks — when the AI layer declines mid-way the
 * server sends the deterministic edition in `done`, replacing the partial text
 * rather than appending to it.
 *
 * Falls back to the non-streamed POST /course when the stream cannot be opened
 * at all (an old cached service worker, a proxy that strips text/event-stream),
 * so a reader is never worse off than before this existed.
 */
export async function fetchCourseStream(
  chart: ChartResponse,
  opts: {
    source?: SourceSystem;
    lessons?: number;
    focus?: string;
    entitlement?: string | null;
    signal?: AbortSignal;
  } = {},
  handlers: {
    onChunk?: (text: string) => void;
    onDone?: (course: CourseResponse) => void;
    onError?: (message: string) => void;
  } = {},
): Promise<void> {
  const body = JSON.stringify({
    chart,
    source: opts.source ?? "golden_dawn",
    lessons: opts.lessons ?? 7,
    focus: opts.focus ?? "a foundation in reading my own chart",
    entitlement: opts.entitlement ?? null,
  });

  let res: Response;
  try {
    res = await fetch(`${BASE}/course-stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body,
      signal: opts.signal,
    });
  } catch (e) {
    if (opts.signal?.aborted) throw e;
    handlers.onDone?.(await fetchCourse(chart, opts));
    return;
  }

  // A 402 (or any deliberate refusal) must surface as itself, not be retried
  // against the buffered route where it would simply fail again more slowly.
  if (res.status === 402 || res.status === 429) {
    throw new ApiError(res.status, await res.text().catch(() => res.statusText));
  }
  if (!res.ok || !res.body) {
    handlers.onDone?.(await fetchCourse(chart, opts));
    return;
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  let finished = false;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let idx: number;
    while ((idx = buf.indexOf("\n\n")) !== -1) {
      const block = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      const ev = parseSSE(block);
      if (!ev) continue;
      if (ev.event === "chunk") handlers.onChunk?.(ev.data as string);
      else if (ev.event === "done") {
        finished = true;
        handlers.onDone?.(ev.data as CourseResponse);
      } else if (ev.event === "error") handlers.onError?.(String(ev.data));
    }
  }
  // A stream that ends without its `done` frame delivered no course, however
  // much text arrived — say so rather than leaving a half-written page looking
  // finished.
  if (!finished) {
    handlers.onError?.("the course was cut off before it finished — try again");
  }
}

/** The premium curriculum, written by Fable 5 over the deterministic learning
 *  path. 402 below oracle tier — catch it and route to the support flow. */
export function fetchCourse(
  chart: ChartResponse,
  opts: {
    source?: SourceSystem;
    lessons?: number;
    focus?: string;
    entitlement?: string | null;
  } = {},
): Promise<CourseResponse> {
  return post<CourseResponse>("/course", {
    chart,
    source: opts.source ?? "golden_dawn",
    lessons: opts.lessons ?? 7,
    focus: opts.focus ?? "a foundation in reading my own chart",
    entitlement: opts.entitlement ?? null,
  });
}

// ── Personal Report — deluxe compiled edition (optional post-Oracle product) ──

export interface PersonalReportResponse {
  seed: string;
  short_seed: string;   // display digest — the raw seed's tail is the question
  oracle_date: string;
  spread: SpreadType;
  source: SourceSystem;
  lineage: string;
  report_markdown: string;
  ai_source: "llm" | "offline";
  model: string | null;
  disclaimer: string;
}

/** A deluxe-edition report claim: a token bound to ONE Oracle session seed,
 *  minted after a card purchase (or re-issued from the receipt ledger). */
export interface ReportPurchaseResponse {
  granted: boolean;
  product: string;
  note: string;
  report_token: {
    token: string;
    seed: string;
    verified: boolean;
    exp: number;
  };
}

/** Recover a deluxe claim that was already PAID FOR but whose browser copy is
 *  gone — cleared site data, a new browser, a different device. The claim
 *  token is stateless and lives in localStorage; the purchase lives on the
 *  server's receipt ledger, so this asks the ledger to re-issue the proof.
 *  404 means no verified purchase is on record for this exact session. */
export function restoreReportClaim(
  seed: string,
  opts: { entitlement?: string | null } = {},
): Promise<ReportPurchaseResponse & { purchased_at?: number }> {
  return post<ReportPurchaseResponse & { purchased_at?: number }>(
    "/personal-report/claim/restore",
    { seed, entitlement: opts.entitlement ?? null },
  );
}

export interface Pricing {
  card_available: boolean;
  crypto_available: boolean;
  mode: "payment" | "subscription";
  currency: string;
  tiers: { tier: string; usd: number }[];
  report_usd: number;
}

/** Live prices + which rails are open. The pricing surface renders from this
 *  and NEVER hardcodes an amount — env is the source of truth, and an instance
 *  with no Stripe key reports `card_available:false` so the UI shows no Buy
 *  button that would 503. `crypto_available` is always false now (rail removed
 *  2026-11-05); the field stays for bundles cached before that. */
export function getPricing(): Promise<Pricing> {
  return fetch(`${BASE}/pricing`).then((r) => r.json());
}

/** Open a Stripe Checkout session for a tier. Returns the hosted URL to send
 *  the browser to; Stripe redirects back to `?checkout=<session_id>`, which
 *  `completeCheckoutReturn` in the store exchanges for the entitlement.
 *  503 when card payments are unconfigured. */
export function createCheckout(
  tier: "supporter" | "oracle",
): Promise<{ url: string; session_id: string }> {
  return post("/checkout", { tier });
}

/** Redirect-return read for the tier rail: mints (or re-issues) the entitlement
 *  as soon as Stripe reports the session paid, so the unlock does not wait on
 *  the webhook. `{granted:false, status}` means payment hasn't settled yet —
 *  poll briefly rather than declaring failure. */
export function retrieveCheckout(sessionId: string): Promise<{
  granted: boolean;
  status?: string;
  tier?: string;
  entitlement?: Entitlement;
}> {
  return fetch(`${BASE}/checkout/${encodeURIComponent(sessionId)}`).then(async (r) => {
    if (!r.ok) throw new ApiError(r.status, await r.text().catch(() => r.statusText));
    return r.json();
  });
}

/** Phase 4.3 — the deluxe edition on the Stripe rail. Returns the hosted
 *  checkout URL to redirect to; only the seed's HASH reaches Stripe. 402 below
 *  oracle tier, 503 when card payments are unconfigured. On the redirect back
 *  (`?report_checkout=<session_id>`) call `claimReportCheckout` with the same
 *  seed to mint the claim. */
export function reportCheckout(
  seed: string,
  opts: { entitlement?: string | null } = {},
): Promise<{ url: string; session_id: string }> {
  return post("/personal-report/checkout", {
    seed,
    entitlement: opts.entitlement ?? null,
  });
}

/** Phase 4.3 — after the Stripe redirect returns, exchange the paid session id
 *  (with the Oracle seed that proves which session it unlocks) for a report
 *  claim token bound to that seed. 409 if the session paid for a different
 *  seed; 402 if not yet paid. */
export function claimReportCheckout(
  sessionId: string,
  seed: string,
  opts: { entitlement?: string | null } = {},
): Promise<ReportPurchaseResponse> {
  return post<ReportPurchaseResponse>("/personal-report/checkout/claim", {
    session_id: sessionId,
    seed,
    entitlement: opts.entitlement ?? null,
  });
}

/** Customer self-service — open the Stripe Customer Portal for the subscription
 *  behind this entitlement (cancel, stop auto-renew, update card, invoices).
 *  Returns the hosted URL to redirect to. 409 when no card subscription is
 *  linked (e.g. a one-time purchase); 401 without a valid entitlement. */
export function openBillingPortal(
  entitlement: string,
  returnUrl?: string,
): Promise<{ url: string }> {
  return post<{ url: string }>("/billing/portal", {
    entitlement,
    return_url: returnUrl ?? null,
  });
}

/** Compile the deluxe edition from a GENUINE prior Oracle session. The server
 *  re-derives the session seed and answers 409 on a mismatch (e.g. the chart
 *  changed since the Oracle ran) and 402 below oracle tier OR without a valid
 *  `reportToken` purchase claim for this session (detail names "purchase" so
 *  callers can branch). `date` must be the exact local date sent on the
 *  triggering Oracle call (null for non-daily). */
export function fetchPersonalReport(
  chart: ChartResponse,
  oracle: OracleReportResponse,
  opts: {
    date?: string | null;
    generatedAt?: string;
    displayName?: string;
    sigilNotes?: string;
    predictiveSummary?: string;
    reflectionSummary?: string;   // Astra's Detail-panel reading
    soulProfile?: string;         // Soul Profile module text
    lifePath?: string;            // Life Path numerology text
    entitlement?: string | null;
    reportToken?: string | null;
  } = {},
): Promise<PersonalReportResponse> {
  return post<PersonalReportResponse>("/personal-report", personalReportBody(chart, oracle, opts));
}

type PersonalReportOpts = Parameters<typeof fetchPersonalReport>[2];

/** The deluxe edition, streamed (see `streamReport`). This is the $5.50
 *  product and the longest generation the observatory makes — buffered, it
 *  reached the customer as a Cloudflare 524. Same gates as
 *  `fetchPersonalReport`: 402 tier, 402 naming "purchase" without a claim,
 *  409 for a session that no longer matches the chart — all ApiErrors. */
export function fetchPersonalReportStream(
  chart: ChartResponse,
  oracle: OracleReportResponse,
  opts: PersonalReportOpts & { signal?: AbortSignal },
  handlers: ReportStreamHandlers<PersonalReportResponse>,
): Promise<void> {
  return streamReport(
    "/personal-report-stream", personalReportBody(chart, oracle, opts), handlers,
    () => fetchPersonalReport(chart, oracle, opts), "deluxe edition", opts?.signal);
}

function personalReportBody(
  chart: ChartResponse,
  oracle: OracleReportResponse,
  opts: PersonalReportOpts = {},
) {
  return {
    chart,
    oracle: {
      seed: oracle.seed,
      spread: oracle.spread,
      source: oracle.source,
      question: oracle.question,
      date: opts.date ?? null,
      report: oracle.report,
      generated_at: opts.generatedAt ?? localToday(),
      ai_source: oracle.ai_source,
      model: oracle.model,
    },
    display_name: opts.displayName ?? null,
    sigil_notes: opts.sigilNotes ?? null,
    predictive_summary: opts.predictiveSummary ?? null,
    reflection_summary: opts.reflectionSummary ?? null,
    soul_profile: opts.soulProfile ?? null,
    life_path: opts.lifePath ?? null,
    entitlement: opts.entitlement ?? null,
    report_token: opts.reportToken ?? null,
  };
}

// ── Deck-Art Prompt Studio (Phase 4) — image PROMPTS only, generated offline ──

export interface DeckArtPrompt {
  card: TarotCard;
  title: string;
  prompt: string;
  negative_prompt: string;
  motifs: string[];
  palette: string;
  natal_context: string | null;
}

export interface DeckArtResponse {
  source: SourceSystem;
  lineage: string;
  prompts: DeckArtPrompt[];
  disclaimer: string;
}

/** Deterministic deck-art prompts: one card, or the whole soul deck when
 *  cardId is omitted. Stable per (chart, card, source). */
export function fetchDeckArt(
  chart: ChartResponse,
  opts: { cardId?: string; source?: SourceSystem; entitlement?: string | null } = {},
): Promise<DeckArtResponse> {
  return post<DeckArtResponse>("/deck-art", {
    chart,
    card_id: opts.cardId ?? null,
    source: opts.source ?? "golden_dawn",
    entitlement: opts.entitlement ?? null,
  });
}

/** One card as a picker needs it — the id that travels, and enough to group
 *  and label it. */
export interface DeckEntry {
  id: string;
  name: string;
  arcana: "major" | "minor";
  suit: string | null;
}

/** The whole 78-card deck in canonical order (22 trumps, then the suits), read
 *  from @astra/core so the Studio offers exactly the deck the engines deal.
 *
 *  Deliberately NOT via core() — that awaits initSwisseph, and a list of card
 *  names needs no ephemeris. Same module, same chunk, no WASM boot. Callers
 *  fall back to a narrower list if this rejects; a picker is not worth an
 *  error surface. */
export async function deckCatalog(): Promise<DeckEntry[]> {
  const m = await import("@astra/core");
  return m.FULL_DECK_IDS.flatMap((id) => {
    const c = m.cardById(id);
    return c ? [{ id: c.id, name: c.name, arcana: c.arcana, suit: c.suit }] : [];
  });
}

// ── Deck-art plates (P3) — the Studio's briefs painted via OpenAI images ─────

export interface PlateResponse {
  card_id: string;
  title: string;
  prompt: string;
  image_b64: string; // PNG — render as data:image/png;base64,…
  model: string;
  size: string;
  quality: string;
  ai_source: "openai";
  disclaimer: string;
}

/** Render ONE plate (real money per call). 402 below oracle tier; 503 when
 *  the server has no AAE_OPENAI_API_KEY — prompts stay free either way. */
export function renderPlate(
  chart: ChartResponse,
  cardId: string,
  opts: { source?: SourceSystem; entitlement?: string | null } = {},
): Promise<PlateResponse> {
  return post<PlateResponse>("/deck-art-image", {
    chart,
    card_id: cardId,
    source: opts.source ?? "golden_dawn",
    entitlement: opts.entitlement ?? null,
  });
}

/** Download the arcana forecast as an .ics calendar file (Phase 3.2). */
export async function downloadArcanaCalendar(
  chart: ChartResponse,
  opts: {
    days?: number;
    source?: SourceSystem;
    kind?: "ritual" | "journal";
    entitlement?: string | null;
  } = {},
): Promise<void> {
  const res = await fetch(`${BASE}/arcana-calendar`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      chart,
      days: opts.days ?? 7,
      min_sig: "medium",
      source: opts.source ?? "golden_dawn",
      kind: opts.kind ?? "ritual",
      timezone: browserTz() ?? null,
      entitlement: opts.entitlement ?? null,
    }),
  });
  if (!res.ok) {
    const detail = await res.text().catch(() => res.statusText);
    throw new Error(`${res.status}: ${detail}`);
  }
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `astra-arcana-${localToday()}.ics`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

export function fetchArcanaForecast(
  chart: ChartResponse,
  days = 7,
  entitlement?: string | null,
  opts: { source?: SourceSystem; timezone?: string; startDate?: string } = {},
): Promise<ArcanaForecastResponse> {
  return post<ArcanaForecastResponse>("/arcana-forecast", {
    chart,
    days,
    min_sig: "medium",
    // Resolve "today" in the querent's own timezone (Phase 1.4).
    timezone: opts.timezone ?? browserTz() ?? null,
    start_date: opts.startDate ?? null,
    source: opts.source ?? "golden_dawn",
    entitlement: entitlement ?? null,
  });
}

/** On-device daily transit-card overlay via @astra/core — the same trump per
 *  day the backend's /api/arcana-forecast deals for this chart and window
 *  (parity-locked by parity/arcana-forecast.json). Fallback when the backend
 *  is unreachable. */
export async function localArcanaForecast(
  natal: BirthInput,
  days = 7,
): Promise<ArcanaForecastResponse> {
  const m = await core();
  const chart = m.calculateChart(natal as unknown as CoreChartRequest);
  const start = localToday();
  const events = m.generateForecast(tropicalNatalMap(m, chart), start, days, "medium");
  const signature = m.buildNatalArcanaSignature(chart);
  const cards = m.dailyArcanaFromEvents(events, start, days, signature);
  return {
    start,
    days,
    cards: cards as unknown as ArcanaDay[],
    disclaimer: m.DISCLAIMER,
  };
}

// ── Relationship astrology (synastry / composite / Davison / tarot) ─────────────

export interface SynPlanet { id: string; longitude: number; sign: string; degree: number; house: number; }
export interface HouseOverlay { planet_id: string; longitude: number; host_house: number; host_owner: string; }
export interface HouseEmphasis { host_owner: string; house: number; count: number; planets: string[]; }
export interface RulerLink { host_owner: string; house: number; cusp_sign: string; ruler: string; lands_in_other_house: number; }
export interface SynAspect { p1: string; p2: string; type: string; orb: number; harmony: string; }

export interface SynastryResponse {
  inter_aspects: SynAspect[];
  grid: { b_in_a: HouseOverlay[]; a_in_b: HouseOverlay[]; emphasis: HouseEmphasis[]; rulers: RulerLink[]; };
  disclaimer: string;
}
export interface CompositeChart {
  planets: SynPlanet[]; houses: { index: number; longitude: number; sign: string; degree: number }[];
  angles: { ascendant: number; midheaven: number } | null;
  aspects: SynAspect[]; patterns: { type: string; planets: string[] }[];
  elements: Record<string, number>; modalities: Record<string, number>;
  disclaimer: string; meta: Record<string, string>;
}
export interface DavisonChart {
  planets: SynPlanet[]; houses: unknown[]; aspects: SynAspect[];
  elements: Record<string, number>; modalities: Record<string, number>;
  disclaimer: string; meta: Record<string, string>;
}
export interface SynastryTarotResponse {
  spread: { shared_themes: string[]; complementary_shadows: string[]; bond_card: string };
  disclaimer: string;
}

type HouseMethod = "midpoint" | "derived";

export function fetchSynastry(a: BirthInput, b: BirthInput): Promise<SynastryResponse> {
  return post<SynastryResponse>("/synastry", { person_a: a, person_b: b });
}
export function fetchComposite(a: BirthInput, b: BirthInput, houseMethod: HouseMethod = "midpoint"): Promise<CompositeChart> {
  return post<CompositeChart>("/composite", { person_a: a, person_b: b, house_method: houseMethod });
}
export function fetchDavison(a: BirthInput, b: BirthInput): Promise<DavisonChart> {
  return post<DavisonChart>("/davison", { person_a: a, person_b: b });
}
export function fetchSynastryTarot(a: BirthInput, b: BirthInput): Promise<SynastryTarotResponse> {
  return post<SynastryTarotResponse>("/synastry-tarot", { person_a: a, person_b: b });
}

// ── Predictive (progressions / solar return / eclipses) ─────────────────────────

export interface ProgressedChart {
  age_years: number; progressed_iso: string; planets: SynPlanet[];
  aspects_to_natal: SynAspect[]; disclaimer: string; meta: Record<string, string>;
}
export interface SolarReturnChart {
  year: number; return_iso: string; planets: SynPlanet[];
  houses: { index: number; sign: string; degree: number }[];
  elements: Record<string, number>; modalities: Record<string, number>; disclaimer: string;
}
export interface EclipseContact { natal_body: string; aspect: string; orb: number; }
export interface EclipseEvent {
  date: string; kind: string; nature: string; longitude: number; sign: string; degree: number;
  activations: EclipseContact[];
}
export interface EclipseTimeline { start: string; eclipses: EclipseEvent[]; disclaimer: string; }

export function fetchProgressed(natal: BirthInput, targetIso: string): Promise<ProgressedChart> {
  return post<ProgressedChart>("/progressed-chart", { natal, target_iso: targetIso });
}
export function fetchSolarReturn(natal: BirthInput, year: number): Promise<SolarReturnChart> {
  return post<SolarReturnChart>("/solar-return", { natal, year });
}
export function fetchEclipses(natal: BirthInput, startIso: string, count = 8): Promise<EclipseTimeline> {
  return post<EclipseTimeline>("/eclipse-timeline", { natal, start_iso: startIso, count });
}

// ── Advanced (harmonics / midpoint trees / fixed stars) ─────────────────────────

export interface HarmonicPosition { id: string; glyph: string; longitude: number; sign: string; sign_glyph: string; degree: number; minute: number; }
export interface HarmonicChart { harmonic: number; positions: HarmonicPosition[]; aspects: { p1: string; p2: string; type: string; orb: number }[]; disclaimer: string; }
export interface MidpointContact { body: string; angle: number; aspect: string; orb: number; }
export interface MidpointEntry { pair: string; midpoint: number; sign: string; degree: number; contacts: MidpointContact[]; }
export interface MidpointTree { orb: number; entries: MidpointEntry[]; disclaimer: string; }
export interface FixedStarHit { star: string; star_longitude: number; sign: string; degree: number; nature: string; natal_body: string; orb: number; }
export interface FixedStarResponse { orb: number; hits: FixedStarHit[]; disclaimer: string; }

export function fetchHarmonic(natal: BirthInput, harmonic: number): Promise<HarmonicChart> {
  return post<HarmonicChart>("/harmonic-chart", { natal, harmonic });
}
export function fetchMidpointTree(natal: BirthInput, orb = 1.0): Promise<MidpointTree> {
  return post<MidpointTree>("/midpoint-tree", { natal, orb });
}
export function fetchFixedStars(natal: BirthInput, orb = 1.5): Promise<FixedStarResponse> {
  return post<FixedStarResponse>("/fixed-stars", { natal, orb });
}

// ── On-device fallbacks (@astra/core §3.4) ──────────────────────────────────────
// Full backend body set (Sun–Pluto, Node/Chiron/Lilith via WASM Swiss, Asc, MC,
// Part of Fortune). Eclipses work offline too via astronomy-engine's own
// eclipse search (localEclipses).

/** True when an error is a lost-connection failure (vs. an HTTP status). */
export function isOfflineError(msg: string): boolean {
  return !navigator.onLine || /failed to fetch|networkerror|load failed/i.test(msg);
}

const PRED_DISCLAIMER =
  "Progressions, returns, and eclipses are symbolic timing mirrors for reflection, not deterministic predictions of fixed events.";
const ADV_DISCLAIMER =
  "Harmonics, midpoints, and fixed-star contacts are symbolic lenses for reflection, not deterministic predictions.";

export async function localSynastry(a: BirthInput, b: BirthInput): Promise<SynastryResponse> {
  const c = await core();
  const r = c.computeSynastry(a, b);
  return { inter_aspects: r.inter_aspects, grid: r.grid, disclaimer: c.DISCLAIMER } as SynastryResponse;
}
export async function localComposite(a: BirthInput, b: BirthInput, houseMethod: HouseMethod = "midpoint"): Promise<CompositeChart> {
  const c = await core();
  const chartA = c.calculateChart(a);
  const chartB = c.calculateChart(b);
  const geoLat = c.geographicMidpoint(a.lat, a.lng, b.lat, b.lng).lat;
  const comp = c.compositeMidpoints(chartA, chartB, houseMethod, geoLat);
  return { ...comp, disclaimer: c.DISCLAIMER } as unknown as CompositeChart;
}
export async function localDavison(a: BirthInput, b: BirthInput): Promise<DavisonChart> {
  const c = await core();
  const dav = c.davisonChart(a, b);
  return { ...dav, disclaimer: c.DISCLAIMER } as unknown as DavisonChart;
}
export async function localSynastryTarot(a: BirthInput, b: BirthInput): Promise<SynastryTarotResponse> {
  const c = await core();
  const chartA = c.calculateChart(a);
  const chartB = c.calculateChart(b);
  return { spread: c.synastryTarot(chartA, chartB).spread, disclaimer: c.DISCLAIMER };
}

export async function localProgressed(natal: BirthInput, targetIso: string): Promise<ProgressedChart> {
  const c = await core();
  const p = c.progressedChart(natal, targetIso);
  return { ...p, disclaimer: PRED_DISCLAIMER } as unknown as ProgressedChart;
}
export async function localSolarReturn(natal: BirthInput, year: number): Promise<SolarReturnChart> {
  const c = await core();
  const sr = c.solarReturn(natal, year);
  return { ...sr, disclaimer: PRED_DISCLAIMER } as unknown as SolarReturnChart;
}
export async function localEclipses(natal: BirthInput, startIso: string, count = 8): Promise<EclipseTimeline> {
  const c = await core();
  return c.eclipseTimeline(natal, startIso, count) as unknown as EclipseTimeline;
}

export async function localHarmonic(natal: BirthInput, harmonic: number): Promise<HarmonicChart> {
  const c = await core();
  const h = c.harmonicChart(natal, harmonic);
  return { ...h, disclaimer: ADV_DISCLAIMER };
}
export async function localMidpointTree(natal: BirthInput, orb = 1.0): Promise<MidpointTree> {
  const c = await core();
  return { orb, entries: c.midpointTree(natal, orb), disclaimer: ADV_DISCLAIMER } as unknown as MidpointTree;
}
export async function localFixedStars(natal: BirthInput, orb = 1.5): Promise<FixedStarResponse> {
  const c = await core();
  return { orb, hits: c.fixedStarHits(natal, orb), disclaimer: ADV_DISCLAIMER };
}

// ── Torus geometry (chapter V) — the pair-trajectory sampler ────────────────
// Entirely on-device: there is no backend endpoint for this, because the
// deterministic engine is already in the browser. Longitudes come from the
// same eclipticLonSpeed primitive the forecast scanner uses, in the chart's
// own zodiac frame, so the torus and the wheel never disagree about where a
// planet is.

export interface PairTrajectory {
  /** Ephemeris samples for lib/torus.findAspectEvents & the drawn curve.
   *  lonC/lonD are present only when a third and fourth body were asked for —
   *  the two extra circles of the T⁴ surface (lib/torus4). They carry no
   *  aspect machinery: the pair is still the pair, and the second couple is
   *  there to give the hyper-torus two angles that are genuinely free of it. */
  samples: { jd: number; lonA: number; lonB: number; lonC?: number; lonD?: number }[];
  /** The natal pair — one fixed point on the torus (null if either body is
   *  outside the natal chart's set, e.g. Chiron under Moshier). */
  natal: { lonA: number; lonB: number; lonC?: number; lonD?: number } | null;
}

/** Bodies the sampler can move through time (the WASM Swiss set — derived
 *  points like the South Node mirror the North and add no curve of their own). */
export const TORUS_BODIES = [
  "Sun", "Moon", "Mercury", "Venus", "Mars", "Jupiter", "Saturn",
  "Uranus", "Neptune", "Pluto", "North Node", "Chiron", "Lilith",
] as const;

/** The engine's aspect table (angles + canonical colors), without booting the
 *  WASM ephemeris — a table of constants has no business awaiting it. */
export async function localAspectDefs() {
  const m = await import("@astra/core");
  return m.ASPECT_DEFS;
}

/**
 * Sample (λ_A(t), λ_B(t)) across `days` from `start`. The sampling rate is
 * chosen from the fastest body so the per-step relative motion stays far
 * below the 180° the crossing detector needs: the Moon (~13.2°/day) gets 8
 * samples/day; Mercury/Venus/Sun (≤ ~2°/day) get 2; the rest 1.
 */
export async function localPairTrajectory(
  natal: BirthInput,
  bodyA: string,
  bodyB: string,
  start: Date,
  days: number,
  // The second couple of the hyper-torus. Optional and null-by-default: with
  // neither of them the surface's extra radii go to zero and it is the donut
  // again, so asking for them is the only thing that costs anything.
  bodyC: string | null = null,
  bodyD: string | null = null
): Promise<PairTrajectory> {
  const c = await core();
  const fast = (b: string) =>
    b === "Moon" ? 8 : b === "Mercury" || b === "Venus" || b === "Sun" ? 2 : 1;
  // The sampling rate has to answer to the FASTEST body drawn, not the fastest
  // of the first pair: a Moon in the C slot under a Saturn–Pluto pair would
  // otherwise be sampled once a day and wind 13 times between samples.
  const perDay = Math.max(
    ...[bodyA, bodyB, bodyC, bodyD].filter((b): b is string => !!b).map(fast)
  );
  const ut =
    start.getUTCHours() + start.getUTCMinutes() / 60 + start.getUTCSeconds() / 3600;
  const jd0 = c.julianDay(
    start.getUTCFullYear(), start.getUTCMonth() + 1, start.getUTCDate(), ut
  );
  const n = Math.round(days * perDay);
  const samples: PairTrajectory["samples"] = [];
  for (let i = 0; i <= n; i++) {
    const jd = jd0 + i / perDay;
    const a = c.eclipticLonSpeed(jd, bodyA, natal);
    const b = c.eclipticLonSpeed(jd, bodyB, natal);
    if (!a || !b) continue; // WASM unavailable for an extended body — skip
    // A missing third or fourth body drops that coordinate rather than the
    // sample: the pair is the dish and the second couple is the garnish, so a
    // Chiron the ephemeris cannot move must not delete the Sun–Moon curve.
    const cc = bodyC ? c.eclipticLonSpeed(jd, bodyC, natal) : null;
    const dd = bodyD ? c.eclipticLonSpeed(jd, bodyD, natal) : null;
    samples.push({
      jd, lonA: a.lon, lonB: b.lon,
      ...(cc ? { lonC: cc.lon } : {}),
      ...(dd ? { lonD: dd.lon } : {}),
    });
  }
  if (samples.length < 2) {
    throw new Error(
      `The ephemeris could not move ${bodyA}/${bodyB} through time on this device.`
    );
  }
  let natalPair: PairTrajectory["natal"] = null;
  try {
    const chart = c.calculateChart(natal);
    const lonOf = (id: string | null) =>
      id ? chart.planets.find((p) => p.id === id)?.longitude : undefined;
    const pa = lonOf(bodyA);
    const pb = lonOf(bodyB);
    if (pa !== undefined && pb !== undefined) {
      const pc = lonOf(bodyC);
      const pd = lonOf(bodyD);
      natalPair = {
        lonA: pa, lonB: pb,
        ...(pc !== undefined ? { lonC: pc } : {}),
        ...(pd !== undefined ? { lonD: pd } : {}),
      };
    }
  } catch {
    // the natal marker is a garnish; the trajectory is the dish
  }
  return { samples, natal: natalPair };
}

// --------------------------------------------------------------------------- //
// Replay sync (opt-in) — the cross-device half of the replay guardrail.
// --------------------------------------------------------------------------- //
//
// The default guardrail is entirely local (lib/replay.ts + the IndexedDB store);
// these calls run only for a reader who has explicitly turned sync on. The token
// travels in X-AAE-Token, never a query string — a ?token= lands in access logs
// and proxy caches (issue #54 §3.4), and these endpoints guard stored questions.

export interface SyncedReading {
  text: string;
  model: string | null;
  created: number;
}

export async function replaySyncFetch(
  key: string,
  entitlement: string
): Promise<SyncedReading | null> {
  try {
    const res = await fetch(`${BASE}/replay/${encodeURIComponent(key)}`, {
      headers: { "X-AAE-Token": entitlement },
    });
    if (!res.ok) return null; // 404 = not stored, 401 = no longer entitled
    return (await res.json()) as SyncedReading;
  } catch {
    return null; // sync is a convenience; never fail an ask over it
  }
}

export async function replaySyncPut(
  key: string,
  text: string,
  model: string | null,
  entitlement: string
): Promise<boolean> {
  try {
    const res = await fetch(`${BASE}/replay`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-AAE-Token": entitlement },
      // `consent: true` is required by the endpoint's schema. It is sent from
      // exactly one place — this function, which runs only when the reader has
      // turned sync on — so the flag and the consent cannot drift apart.
      body: JSON.stringify({ key, text, model, consent: true }),
    });
    return res.ok;
  } catch {
    return false;
  }
}

/** Delete every reading the server holds for this reader. */
export async function replaySyncForget(entitlement: string): Promise<number> {
  const res = await fetch(`${BASE}/replay`, {
    method: "DELETE",
    headers: { "X-AAE-Token": entitlement },
  });
  if (!res.ok) throw new Error(`forget failed (${res.status})`);
  return ((await res.json()) as { forgotten: number }).forgotten;
}

// ─── Edition O — one-time PDF products ──────────────────────────────────────

export interface Product {
  sku: "celtic_cross" | "natal_tarot" | "grimoire";
  name: string;
  blurb: string;
  includes: string[];
  price_cents: number;
  ships: boolean;
  /** The spread a fixed product is drawn with; null when the buyer chooses. */
  spread: string | null;
  /** Spreads the buyer may choose from (empty for a fixed product). */
  spreads: string[];
}

export interface ProductsInfo {
  /** Everything in the observatory is free; the paywalls are gone. */
  open_access: boolean;
  card_available: boolean;
  currency: string;
  products: Product[];
}

export function getProducts(): Promise<ProductsInfo> {
  return fetch(`${BASE}/products`).then(async (r) => {
    if (!r.ok) throw new ApiError(r.status, r.statusText);
    return r.json();
  });
}

/** Record the order and get Stripe's hosted page to send the buyer to. The
 *  birth data stays on our server; Stripe only sees the product and price. */
export function createOrder(body: {
  sku: string;
  spread: string | null;
  name: string;
  question: string;
  birth: BirthInput;
  consent: boolean;
}): Promise<{ url: string; order_id: string }> {
  return post("/orders", body);
}

export function orderStatus(orderId: string): Promise<{ sku: string; status: string }> {
  return post("/orders/status", { order_id: orderId });
}

/** The buyer's PDF for the token in their emailed link. POSTed so the token
 *  never appears in a URL any server logs. 404 = expired or not valid. */
export async function downloadOrder(token: string): Promise<Blob> {
  const res = await fetch(`${BASE}/orders/download`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token }),
  });
  if (!res.ok) {
    const raw = await res.text().catch(() => res.statusText);
    throw new ApiError(res.status, unwrapDetail(raw));
  }
  return res.blob();
}
