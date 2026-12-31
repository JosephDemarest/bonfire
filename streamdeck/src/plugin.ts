import streamDeck, { action, SingletonAction, type KeyDownEvent, type DialRotateEvent, type DialDownEvent, type WillAppearEvent, type WillDisappearEvent, type DidReceiveSettingsEvent, type SendToPluginEvent } from "@elgato/streamdeck";
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { join } from "node:path";
import { CollectorBridge } from "./bridge.js";
import { dialFeedback, faceFor, keyData } from "./render.js";
import { cycleHarness, cycleMetric, normalizeSettings, type CardSettings, type Harness, type Metric } from "./model.js";

const bridge = new CollectorBridge();
const keys = new Map<string, { action: any; settings: CardSettings; last: string }>();
const dials = new Map<string, { action: any; role: "harness" | "metric"; last: string }>();
let selectedHarness: Harness = "all"; let selectedMetric: Metric = "output";
let lastTerminalOpen = 0;
let painting = false; let paintAgain = false;
async function paint(): Promise<void> {
  if (painting) { paintAgain = true; return; }
  painting = true;
  try {
    do {
      paintAgain = false;
      for (const entry of keys.values()) {
        const image = keyData(faceFor(bridge.snapshot, entry.settings, bridge.connected));
        if (image !== entry.last) { entry.last = image; await entry.action.setImage(image); }
      }
      for (const entry of dials.values()) {
        const value = dialFeedback(bridge.snapshot, selectedHarness, selectedMetric, bridge.connected);
        const feedback = entry.role === "harness" ? { ...value, title: `HARNESS  ${selectedHarness.toUpperCase()}` } : { ...value, title: `METRIC  ${selectedMetric.toUpperCase()}` };
        const next = JSON.stringify(feedback);
        if (next !== entry.last) { entry.last = next; await entry.action.setFeedback(feedback); }
      }
    } while (paintAgain);
  } catch (error) { streamDeck.logger.error(`Bonfire display update failed: ${String(error)}`); }
  finally { painting = false; }
}
bridge.onChange = () => void paint();
function openTerminal(harness?: Harness): void {
  if (Date.now() - lastTerminalOpen < 650) return;
  lastTerminalOpen = Date.now();
  const bonfire = join(bridge.projectDir, ".venv", "Scripts", "bonfire.exe");
  if (!bridge.projectDir || !existsSync(bonfire)) { streamDeck.logger.error(`Bonfire terminal not found: ${bonfire}`); return; }
  const args = ["--view", harness && harness !== "all" ? "ticker" : "overview"];
  if (harness && harness !== "all") args.push("--harness", harness);
  const wt = join(process.env.LOCALAPPDATA || "", "Microsoft", "WindowsApps", "wt.exe");
  const child = existsSync(wt)
    ? spawn(wt, ["new-tab", bonfire, ...args], { cwd: bridge.projectDir, detached: true, windowsHide: false, stdio: "ignore", shell: false })
    : spawn(bonfire, args, { cwd: bridge.projectDir, detached: true, windowsHide: false, stdio: "ignore", shell: false });
  child.on("error", error => streamDeck.logger.error(`Bonfire terminal launch failed: ${error.message}`));
  child.unref();
}
@action({ UUID: "com.josephdemarest.bonfire.card" })
class BonfireCard extends SingletonAction<CardSettings> {
  override onWillAppear(ev: WillAppearEvent<CardSettings>): void { if (!ev.action.isKey()) return; keys.set(ev.action.id, { action: ev.action, settings: ev.payload.settings, last: "" }); void paint(); }
  override onWillDisappear(ev: WillDisappearEvent<CardSettings>): void { keys.delete(ev.action.id); }
  override onDidReceiveSettings(ev: DidReceiveSettingsEvent<CardSettings>): void { const entry = keys.get(ev.action.id); if (entry) { entry.settings = ev.payload.settings; entry.last = ""; void paint(); } }
  override async onKeyDown(ev: KeyDownEvent<CardSettings>): Promise<void> {
    const settings = normalizeSettings(ev.payload.settings); const card = settings.card;
    try {
      if (card === "refresh") await bridge.refresh();
      else if (card === "health") bridge.start();
      else if (card === "open") openTerminal();
      else if (settings.harness !== "all") openTerminal(settings.harness);
      else return;
    } catch (error) { streamDeck.logger.error(`Bonfire key action failed: ${String(error)}`); await ev.action.showAlert(); }
  }
  override async onSendToPlugin(ev: SendToPluginEvent<{type?: string}, CardSettings>): Promise<void> {
    if (ev.payload?.type === "diagnostics") {
      await streamDeck.ui.sendToPropertyInspector({ type: "diagnostics", status: bridge.status, lastPoll: bridge.snapshot?.live?.last_poll ?? null, pid: bridge.snapshot?.health?.pid ?? null });
    }
  }
}
type DialSettings = { [key: string]: string | undefined; role?: "harness" | "metric" };
@action({ UUID: "com.josephdemarest.bonfire.dial" })
class BonfireDial extends SingletonAction<DialSettings> {
  override onWillAppear(ev: WillAppearEvent<DialSettings>): void { if (!ev.action.isDial()) return; dials.set(ev.action.id, { action: ev.action, role: ev.payload.settings.role === "metric" ? "metric" : "harness", last: "" }); void paint(); }
  override onWillDisappear(ev: WillDisappearEvent<DialSettings>): void { dials.delete(ev.action.id); }
  override onDidReceiveSettings(ev: DidReceiveSettingsEvent<DialSettings>): void { const entry = dials.get(ev.action.id); if (entry) { entry.role = ev.payload.settings.role === "metric" ? "metric" : "harness"; entry.last = ""; void paint(); } }
  override async onDialRotate(ev: DialRotateEvent<DialSettings>): Promise<void> {
    const entry = dials.get(ev.action.id); if (!entry) return;
    const ticks = ev.payload.ticks; if (!ticks) return;
    if (entry.role === "harness") selectedHarness = cycleHarness(selectedHarness, ticks);
    else selectedMetric = cycleMetric(selectedMetric, ticks);
    await paint();
  }
  override async onDialDown(ev: DialDownEvent<DialSettings>): Promise<void> { const entry = dials.get(ev.action.id); if (!entry) return; if (entry.role === "harness") selectedHarness = "all"; else selectedMetric = "output"; await paint(); }
}
streamDeck.actions.registerAction(new BonfireCard());
streamDeck.actions.registerAction(new BonfireDial());
bridge.start();
void streamDeck.connect();
process.on("SIGINT", () => { void bridge.stop().finally(() => process.exit(0)); });
process.on("SIGTERM", () => { void bridge.stop().finally(() => process.exit(0)); });
