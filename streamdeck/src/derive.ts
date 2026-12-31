import { HARNESSES, type CollectorSnapshot, type EventRecord, type Harness, type Metric, type RosterRecord } from "./model.js";

export const supported = (name: unknown): name is "codex" | "claude" => typeof name === "string" && HARNESSES.includes(name.toLowerCase() as "codex" | "claude");
export function filterEvents(snapshot: CollectorSnapshot | null, harness: Harness = "all"): EventRecord[] {
  const rows = snapshot?.live?.events ?? [];
  return rows.filter(row => supported(row.harness) && (harness === "all" || row.harness?.toLowerCase() === harness));
}
export function filterRoster(snapshot: CollectorSnapshot | null, harness: Harness = "all"): RosterRecord[] {
  const rows = snapshot?.live?.roster ?? [];
  return rows.filter(row => supported(row.harness) && (harness === "all" || row.harness?.toLowerCase() === harness));
}
function number(value: unknown): number { return typeof value === "number" && Number.isFinite(value) ? Math.max(0, value) : 0; }
export function metricValue(snapshot: CollectorSnapshot | null, harness: Harness, metric: Metric, nowSeconds = Date.now() / 1000): number | null {
  if (!snapshot?.live?.last_poll) return null;
  if (metric === "latest") return latestEvent(snapshot, harness)?.when ?? null;
  const field = metric === "responses" ? "turns_60s" : "output_60s";
  const roster = new Map(filterRoster(snapshot).map(row => [row.harness!.toLowerCase(), row]));
  const names = harness === "all" ? HARNESSES : [harness];
  let total = 0;
  for (const name of names) {
    const value = roster.get(name)?.[field];
    if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return null;
    total += value;
  }
  return total;
}
export function trend(snapshot: CollectorSnapshot | null, harness: Harness): number[] {
  const series = snapshot?.live?.series ?? {};
  const names = harness === "all" ? HARNESSES : [harness];
  const arrays = names.map(name => Array.isArray(series[name]) ? series[name] : []);
  return Array.from({length: 20}, (_, index) => arrays.reduce((sum, a) => sum + number(a.at(index - 20)), 0));
}
export function latestEvent(snapshot: CollectorSnapshot | null, harness: Harness): EventRecord | null {
  const events = filterEvents(snapshot, harness);
  const rosterEvents = filterRoster(snapshot, harness)
    .filter(row => typeof row.last_at === "number" && Number.isFinite(row.last_at))
    .map(row => ({harness: row.harness, model: row.model ?? undefined, when: row.last_at!}));
  return [...events, ...rosterEvents].sort((a, b) => number(b.when || ("seen_at" in b ? b.seen_at : undefined)) - number(a.when || ("seen_at" in a ? a.seen_at : undefined)))[0] ?? null;
}
export function ageText(epoch: number | undefined, nowSeconds = Date.now() / 1000): string {
  if (!epoch || !Number.isFinite(epoch)) return "--";
  const seconds = Math.max(0, Math.floor(nowSeconds - epoch));
  return seconds < 60 ? `${seconds}s` : seconds < 3600 ? `${Math.floor(seconds / 60)}m` : `${Math.floor(seconds / 3600)}h`;
}
