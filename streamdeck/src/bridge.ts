import { readFile } from "node:fs/promises";
import { existsSync } from "node:fs";
import { spawn, type ChildProcess } from "node:child_process";
import { join, resolve } from "node:path";
import { randomUUID } from "node:crypto";
import { type CollectorSnapshot } from "./model.js";

type Runtime = { schema_version: number; pid: number; port: number; token: string; source_dir: string };
type Launch = (file: string, args: string[], cwd: string) => ChildProcess;
const errorCode = (error: unknown): string | undefined => (error as {code?: string})?.code ?? (error as {cause?: {code?: string}})?.cause?.code;
function processAlive(pid: number): boolean { try { process.kill(pid, 0); return true; } catch (error) { return errorCode(error) === "EPERM"; } }
/** The collector's command line, or null until `uv sync` has created the environment. */
export function collectorCommand(projectDir: string, exists: (path: string) => boolean = existsSync): { file: string; args: string[] } | null {
  // A detached child has no console, so any console program it starts (uv's python.exe) opens a new,
  // visible one; windowsHide cannot stop that, as Windows ignores CREATE_NO_WINDOW with DETACHED_PROCESS.
  // pythonw.exe never opens a console, and the collector is stdlib-only.
  const pythonw = join(projectDir, ".venv", "Scripts", "pythonw.exe");
  return exists(pythonw) ? { file: pythonw, args: ["-m", "bonfire.collector"] } : null;
}
/** True only when no collector can be serving; otherwise a new one would just lose the lock. */
export function collectorGone(error: unknown, pid: number | undefined, alive: (pid: number) => boolean = processAlive): boolean {
  const code = errorCode(error);
  if (code === "ENOENT" || code === "ECONNREFUSED") return true;  // no runtime.json, or one left by a dead collector
  return pid !== undefined && !alive(pid);
}
function describe(error: unknown): string {
  const code = errorCode(error);
  if (code === "ENOENT") return "Collector not running";
  if (code === "ECONNREFUSED") return "Collector stopped";
  return error instanceof Error ? error.message : "Collector unavailable";
}
export class CollectorBridge {
  snapshot: CollectorSnapshot | null = null;
  status = "Connecting";
  connected = false;
  private runtime: Runtime | null = null;
  private timer: NodeJS.Timeout | null = null;
  private active = false;
  private generation = 0;
  private inFlight: Promise<void> | null = null;
  private lastHeartbeat = 0;
  private lastSpawn = 0;
  private spawnDelay = 10000;
  private launched: ChildProcess | null = null;
  private failures = 0;
  private refreshInFlight: Promise<void> | null = null;
  private lastRefresh = 0;
  private lastSource = "";
  private readonly clientId = `streamdeck-${randomUUID()}`;
  onChange: () => void = () => {};
  launch: Launch = (file, args, cwd) => spawn(file, args, { cwd, detached: true, windowsHide: true, stdio: "ignore", shell: false });
  /**
   * The Bonfire checkout. BONFIRE_PROJECT_DIR pins one, which also lets the plugin start a collector.
   * Without it the plugin attaches to whichever collector is already running.
   */
  get projectDir(): string { return process.env.BONFIRE_PROJECT_DIR || this.runtime?.source_dir || this.lastSource; }
  get runtimePath(): string { return join(process.env.LOCALAPPDATA || join(process.env.USERPROFILE || "", "AppData", "Local"), "bonfire", "runtime.json"); }
  start(): void {
    if (this.active) return;
    this.active = true;
    this.generation++;
    void this.tick();
    this.timer = setInterval(() => void this.tick(), 2000);
  }
  async stop(): Promise<void> {
    if (!this.active && !this.timer) return;
    this.active = false;
    const generation = ++this.generation;
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
    if (this.inFlight) await this.inFlight;
    if (this.active || this.generation !== generation) return;
    try { await this.request("/v1/release", "POST", {client_id: this.clientId}); } catch {}
    if (this.active || this.generation !== generation) return;
    this.connected = false;
    this.lastHeartbeat = 0;
    this.onChange();
  }
  async refresh(): Promise<void> {
    if (this.refreshInFlight) return this.refreshInFlight;
    if (Date.now() - this.lastRefresh < 1500) return;
    this.refreshInFlight = this.request("/v1/refresh", "POST", {}).then(() => { this.lastRefresh = Date.now(); }).finally(() => { this.refreshInFlight = null; });
    return this.refreshInFlight;
  }
  private async discover(): Promise<Runtime> {
    const raw = JSON.parse(await readFile(this.runtimePath, "utf8")) as Runtime;
    if (raw.schema_version !== 1 || !Number.isInteger(raw.port) || raw.port < 1 || raw.port > 65535 || typeof raw.token !== "string" || raw.token.length < 16) throw new Error("Invalid collector discovery file");
    const pinned = process.env.BONFIRE_PROJECT_DIR;
    if (typeof raw.source_dir !== "string" || (pinned && resolve(raw.source_dir).toLowerCase() !== resolve(pinned).toLowerCase())) throw new Error(`Collector belongs to ${raw.source_dir}`);
    this.lastSource = raw.source_dir;
    return raw;
  }
  private async request(path: string, method = "GET", body?: object): Promise<any> {
    if (!this.runtime) this.runtime = await this.discover();
    const response = await fetch(`http://127.0.0.1:${this.runtime.port}${path}`, {
      method, headers: { Authorization: `Bearer ${this.runtime.token}`, ...(body ? {"Content-Type": "application/json"} : {}) },
      body: body ? JSON.stringify(body) : undefined, signal: AbortSignal.timeout(1400)
    });
    if (!response.ok) throw new Error(`Collector HTTP ${response.status}`);
    return response.json();
  }
  private spawnCollector(): void {
    const now = Date.now();
    // A collector this bridge started is still alive (starting up, or busy): another would lose the lock.
    if (this.launched || now - this.lastSpawn < this.spawnDelay) return;
    if (!this.projectDir) { this.status = "Start bonfire, or set BONFIRE_PROJECT_DIR to its checkout"; this.onChange(); return; }
    const command = collectorCommand(this.projectDir);
    if (!command) { this.status = `Bonfire environment missing: run uv sync in ${this.projectDir}`; this.onChange(); return; }
    this.lastSpawn = now;
    this.spawnDelay = Math.min(this.spawnDelay * 2, 300000);
    const child = this.launch(command.file, command.args, this.projectDir);
    this.launched = child;
    child.on("error", error => { this.launched = null; this.status = `Unable to start collector: ${error.message}`; this.onChange(); });
    child.on("exit", code => {
      this.launched = null;
      if (code && !this.connected) { this.status = `Collector exited with code ${code}; see collector.log`; this.onChange(); }
    });
    child.unref();
  }
  private tick(): Promise<void> {
    if (!this.active) return Promise.resolve();
    if (this.inFlight) return this.inFlight;
    const generation = this.generation;
    const operation = this.performTick(generation);
    this.inFlight = operation.finally(() => { this.inFlight = null; });
    return this.inFlight;
  }
  private current(generation: number): boolean { return this.active && this.generation === generation; }
  private async performTick(generation: number): Promise<void> {
    try {
      if (this.failures) this.runtime = await this.discover();
      if (!this.current(generation)) return;
      const snapshot = await this.request("/v1/activity") as CollectorSnapshot;
      if (!this.current(generation)) return;
      if (snapshot.schema_version !== 1) throw new Error("Collector API version mismatch");
      this.snapshot = snapshot;
      this.connected = true;
      this.status = snapshot.live?.error ? `Activity: ${snapshot.live.error}` : "Connected";
      this.failures = 0;
      this.spawnDelay = 10000;
      if (Date.now() - this.lastHeartbeat >= 15000) {
        await this.request("/v1/heartbeat", "POST", {client_id: this.clientId});
        if (!this.current(generation)) return;
        this.lastHeartbeat = Date.now();
      }
      this.onChange();
    } catch (error) {
      if (!this.current(generation)) return;
      const pid = this.runtime?.pid;
      this.failures++;
      this.runtime = null;
      this.connected = false;
      this.lastHeartbeat = 0;
      this.status = describe(error);
      this.onChange();
      // Timeouts, auth errors and another checkout's collector all mean one is running.
      if (this.failures >= 2 && collectorGone(error, pid)) this.spawnCollector();
    }
  }
}
