export type Harness = "all" | "codex" | "claude";
export type Metric = "output" | "responses" | "latest";
export type Card = "output" | "responses" | "observed" | "harness-output" | "harness-model" | "harness-responses" | "latest" | "open" | "refresh" | "health";
export type DisplayMode = "number" | "trend" | "compact";
export interface CardSettings {
  [key: string]: string | undefined;
  card?: Card;
  harness?: Harness;
  metric?: Metric;
  label?: string;
  color?: string;
  displayMode?: DisplayMode;
}
export interface EventRecord {
  id?: string; event_id?: string; when?: number; harness?: string; model?: string;
  input?: number; output?: number; thinking?: number; seen_at?: number;
}
export interface RosterRecord {
  harness?: string; model?: string | null; last_at?: number | null; output_60s?: number;
  output_300s?: number; turns_60s?: number; turns_300s?: number;
}
export interface CollectorSnapshot {
  schema_version?: number;
  live?: { events?: EventRecord[]; roster?: RosterRecord[]; series?: Record<string, number[]>; last_poll?: number; error?: string | null; coverage?: unknown };
  health?: { status?: string; pid?: number; sources?: Record<string, {status?: string; updated_at?: number | null; error?: string | null}> };
  aggregate?: { sections_at?: number | null; blocks_at?: number | null; error?: string | null; loading?: boolean };
}
export const HARNESSES = ["codex", "claude"] as const;
export const DEFAULT_COLOR = "#67d9ec";
export function cycleHarness(current: Harness, ticks: number): Harness {
  const values: Harness[] = ["all", "codex", "claude"];
  const index = ((values.indexOf(current) + Math.trunc(ticks)) % values.length + values.length) % values.length;
  return values[index];
}
export function cycleMetric(current: Metric, ticks: number): Metric {
  const values: Metric[] = ["output", "responses", "latest"];
  const index = ((values.indexOf(current) + Math.trunc(ticks)) % values.length + values.length) % values.length;
  return values[index];
}
export function normalizeSettings(raw: CardSettings): Required<CardSettings> {
  return {
    card: ["output", "responses", "observed", "harness-output", "harness-model", "harness-responses", "latest", "open", "refresh", "health"].includes(raw.card ?? "") ? raw.card! : "output",
    harness: raw.harness === "codex" || raw.harness === "claude" ? raw.harness : "all",
    metric: raw.metric === "responses" || raw.metric === "latest" ? raw.metric : "output",
    label: typeof raw.label === "string" ? raw.label.slice(0, 28) : "",
    color: typeof raw.color === "string" && /^#[0-9a-fA-F]{6}$/.test(raw.color) ? raw.color : DEFAULT_COLOR,
    displayMode: raw.displayMode === "compact" || raw.displayMode === "trend" ? raw.displayMode : "number"
  };
}
