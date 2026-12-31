import { ageText, filterRoster, latestEvent, metricValue, trend } from "./derive.js";
import { normalizeSettings, type CardSettings, type CollectorSnapshot, type Harness, type Metric } from "./model.js";

export type Face = { title: string; value: string; footer: string; accent: string; bars: number[]; stale: boolean; mode: "number" | "trend" | "compact" };
// 999,950 and up would round to "1000.0k", so they read as millions.
export function shortCount(n: number | null): string { if (n === null) return "--"; return n >= 999950 ? `${(n / 1000000).toFixed(1)}m` : n >= 10000 ? `${(n / 1000).toFixed(1)}k` : String(Math.round(n)); }
function name(harness: Harness): string { return harness === "all" ? "Codex + Claude" : harness === "codex" ? "Codex" : "Claude"; }
export function faceFor(snapshot: CollectorSnapshot | null, raw: CardSettings, connected: boolean, nowSeconds = Date.now() / 1000): Face {
  const s = normalizeSettings(raw);
  const harness = s.harness;
  const latest = latestEvent(snapshot, harness);
  const roster = filterRoster(snapshot, harness);
  const activityError = snapshot?.live?.error;
  const stale = !connected || !snapshot?.live?.last_poll || nowSeconds - snapshot.live.last_poll > 10 || !!activityError;
  const sampleTime = stale && snapshot?.live?.last_poll ? snapshot.live.last_poll : nowSeconds;
  let title = "OUTPUT / MIN"; let value = shortCount(metricValue(snapshot, harness, "output", sampleTime)); let footer = name(harness);
  switch (s.card) {
    case "responses": title = "RESPONSES / MIN"; value = shortCount(metricValue(snapshot, harness, "responses", sampleTime)); break;
    case "observed": { const observed = roster.filter(row => row.last_at && nowSeconds - row.last_at < 300); title = "OBSERVED"; value = String(observed.length); footer = observed.length ? observed.map(row => row.harness?.toUpperCase()).join(" + ") : "No recent responses"; break; }
    case "harness-output": title = `${name(harness).toUpperCase()} OUTPUT`; value = shortCount(metricValue(snapshot, harness, "output", sampleTime)); footer = "tokens / min"; break;
    case "harness-model": title = `${name(harness).toUpperCase()} MODEL`; value = (roster[0]?.model || latest?.model || "--").replace(/^.*\//, "").slice(0, 13); footer = latest ? `last response ${ageText(latest.when || latest.seen_at, nowSeconds)} ago` : "No recorded response"; break;
    case "harness-responses": title = `${name(harness).toUpperCase()} RESPONSES`; value = shortCount(metricValue(snapshot, harness, "responses", sampleTime)); footer = "recorded / min"; break;
    case "latest": title = "LAST RESPONSE"; value = latest ? ageText(latest.when || latest.seen_at, nowSeconds) : "--"; footer = latest?.harness ? latest.harness.toUpperCase() : "No response recorded"; break;
    case "open": title = "BONFIRE"; value = "OPEN"; footer = "Terminal mission control"; break;
    case "refresh": title = "TOTALS"; value = "REFRESH"; footer = "Press to update"; break;
    case "health": {
      const sourceError = Object.entries(snapshot?.health?.sources ?? {}).find(([, source]) => source.status === "error")?.[0];
      const liveStale = !!activityError || !!snapshot?.live?.last_poll && nowSeconds - snapshot.live.last_poll > 10;
      const degraded = snapshot?.health?.status === "degraded" || !!snapshot?.aggregate?.error || !!sourceError;
      title = "COLLECTOR";
      value = !connected ? "OFFLINE" : liveStale ? "STALE" : degraded ? "DEGRADED" : !snapshot?.live?.last_poll || snapshot?.health?.status === "loading" ? "LOADING" : "LIVE";
      footer = value === "LIVE" ? `PID ${snapshot?.health?.pid ?? "--"}` : value === "DEGRADED" ? `${sourceError ?? "Aggregate"} source error` : value === "STALE" ? "Activity not current" : value === "LOADING" ? "Starting sources" : "Waiting for collector";
      break;
    }
  }
  if (["output", "responses", "latest"].includes(s.card)) {
    if (s.metric === "responses") { title = "RESPONSES / MIN"; value = shortCount(metricValue(snapshot, harness, "responses", sampleTime)); }
    else if (s.metric === "latest") { title = "LAST RESPONSE"; value = latest ? ageText(latest.when || latest.seen_at, nowSeconds) : "--"; }
  }
  if (s.label) title = s.label.toUpperCase();
  if (!snapshot?.live?.last_poll && !["open", "refresh", "health"].includes(s.card)) { value = "--"; footer = connected ? "Loading activity" : "Collector offline"; }
  else if (stale && !["open", "refresh", "health"].includes(s.card)) footer = `STALE · ${footer}`;
  return { title, value, footer, accent: s.color, bars: s.displayMode === "trend" ? trend(snapshot, harness) : [], stale: stale || s.card === "health" && value !== "LIVE", mode: s.displayMode };
}
const escapeXml = (s: string): string => s.replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&apos;"})[c] ?? c);
const clip = (s: string, width: number): string => s.length > width ? `${s.slice(0, width - 1)}…` : s;
export function keySvg(face: Face): string {
  const bars = face.bars.slice(-18); const max = Math.max(1, ...bars);
  const chart = bars.map((v, i) => `<rect x="${10 + i * 7}" y="${112 - Math.max(2, v / max * 20)}" width="4" height="${Math.max(2, v / max * 20)}" rx="2" fill="${face.accent}" opacity="${0.4 + (i / Math.max(1, bars.length)) * 0.55}"/>`).join("");
  const size = face.value.length > 10 ? 19 : face.value.length > 6 ? 26 : face.mode === "number" ? 44 : face.mode === "compact" ? 31 : 37;
  const baseline = face.mode === "number" ? 91 : face.mode === "compact" ? 77 : 83;
  return `<svg xmlns="http://www.w3.org/2000/svg" width="144" height="144" viewBox="0 0 144 144"><rect width="144" height="144" rx="22" fill="#081727"/><rect x="2" y="2" width="140" height="140" rx="20" fill="none" stroke="#244154" stroke-width="2"/><path d="M16 36h112" stroke="#244154"/><circle cx="16" cy="19" r="3" fill="${face.stale ? "#e5a66e" : face.accent}"/><text x="25" y="23" fill="#b7d1df" font-family="Segoe UI,Arial" font-size="11" font-weight="700">${escapeXml(clip(face.title, 19))}</text><text x="12" y="${baseline}" fill="#effbff" font-family="Segoe UI,Arial" font-size="${size}" font-weight="700">${escapeXml(face.value)}</text>${chart}<text x="12" y="132" fill="#88a9b9" font-family="Segoe UI,Arial" font-size="10">${escapeXml(clip(face.footer, 23))}</text></svg>`;
}
export function keyData(face: Face): string { return `data:image/svg+xml,${encodeURIComponent(keySvg(face))}`; }
export function dialFeedback(snapshot: CollectorSnapshot | null, harness: Harness, metric: Metric, connected: boolean) {
  const value = metric === "latest" ? ageText(latestEvent(snapshot, harness)?.when || latestEvent(snapshot, harness)?.seen_at) : shortCount(metricValue(snapshot, harness, metric));
  const bars = trend(snapshot, harness); const levels = "▁▂▃▄▅▆▇█"; const max = Math.max(1, ...bars);
  const stale = !connected || !snapshot?.live?.last_poll || Date.now() / 1000 - snapshot.live.last_poll > 10 || !!snapshot.live.error;
  const note = !snapshot ? "Collector offline" : !snapshot.live?.last_poll ? "Waiting for activity" : `${stale ? "STALE" : "Observed"} · ${ageText(snapshot.live.last_poll)} old`;
  return { title: `${name(harness)} · ${metric === "output" ? "OUTPUT" : metric === "responses" ? "RESPONSES" : "LATEST"}`, value: snapshot ? value : "--", note, trend: bars.slice(-15).map(n => levels[Math.min(7, Math.floor(n / max * 7))]).join("") };
}
