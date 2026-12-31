import { mkdir, writeFile, copyFile, unlink } from "node:fs/promises";
import { resolve, join } from "node:path";
import { createHash } from "node:crypto";
import { build } from "esbuild";
import { Resvg } from "@resvg/resvg-js";
import { zipSync, strToU8 } from "fflate";

const root = resolve(import.meta.dirname, "..");
const plugin = join(root, "com.josephdemarest.bonfire.sdPlugin");
const assets = join(plugin, "assets");
await mkdir(join(plugin, "bin"), { recursive: true });
await Promise.all(["plugin.js", "plugin.js.map"].map(file => unlink(join(plugin, "bin", file)).catch(error => { if (error.code !== "ENOENT") throw error; })));
await mkdir(assets, { recursive: true });
await mkdir(join(plugin, "profiles"), { recursive: true });
// The SDK bundles ws (CommonJS); a CommonJS entry keeps its built-in require calls valid in Node 24.
await build({ entryPoints: [join(root, "src", "plugin.ts")], outfile: join(plugin, "bin", "plugin.cjs"), bundle: true, platform: "node", target: "node24", format: "cjs", sourcemap: true });
await mkdir(join(root, "build"), {recursive:true});
for (const entry of ["derive", "render", "model", "bridge"]) await build({entryPoints:[join(root,"src",`${entry}.ts`)],outfile:join(root,"build",`${entry}.mjs`),bundle:true,platform:"node",target:"node22",format:"esm"});
for (const file of ["inspector.html", "inspector.js", "dial-layout.json"]) await copyFile(join(root, "static", file), join(plugin, file));

const uuid = "com.josephdemarest.bonfire";
function art(size, kind) {
  const mono = kind === "action" || kind === "category";
  const foreground = mono ? "#ffffff" : "#67d9ec";
  const background = mono ? "none" : "#081727";
  const border = mono ? "none" : "#2b5870";
  const center = size / 2; const r = size * 0.42;
  return `<svg xmlns="http://www.w3.org/2000/svg" width="${size}" height="${size}" viewBox="0 0 ${size} ${size}"><rect width="${size}" height="${size}" rx="${size * 0.16}" fill="${background}"/><circle cx="${center}" cy="${center}" r="${r}" fill="none" stroke="${border}" stroke-width="${size * 0.035}"/><path d="M${size*.16} ${size*.66}L${size*.33} ${size*.66}L${size*.42} ${size*.35}L${size*.54} ${size*.77}L${size*.64} ${size*.48}L${size*.73} ${size*.58}L${size*.85} ${size*.58}" fill="none" stroke="${foreground}" stroke-width="${size*.065}" stroke-linecap="round" stroke-linejoin="round"/><circle cx="${size*.43}" cy="${size*.35}" r="${size*.055}" fill="${mono ? foreground : "#efa873"}"/></svg>`;
}
function png(name, size, kind) { return writeFile(join(assets, `${name}.png`), new Resvg(art(size, kind), { fitTo: {mode:"width", value:size} }).render().asPng()); }
await Promise.all([
  png("plugin", 256, "plugin"), png("plugin@2x", 512, "plugin"),
  png("category", 28, "category"), png("category@2x", 56, "category"),
  png("action", 20, "action"), png("action@2x", 40, "action"),
  png("key", 72, "key"), png("key@2x", 144, "key"),
  png("encoder", 72, "key"), png("encoder@2x", 144, "key")
]);
const action = (suffix, name, controller) => ({ UUID: `${uuid}.${suffix}`, Name: name, Icon: "assets/action", Controllers: [controller], States: [{Image: "assets/key", ShowTitle: false}], UserTitleEnabled: false, ...(controller === "Encoder" ? { Encoder: { Icon: "assets/encoder", layout: "dial-layout.json", StackColor: "#123047", TriggerDescription: { Rotate: suffix === "dial" ? "Choose harness or metric" : "Rotate", Push: "Reset selection", Touch: "Show selection" } } } : {}) });
const manifest = {
  $schema: "https://schemas.elgato.com/streamdeck/plugins/manifest.json",
  UUID: uuid, Name: "Bonfire", Category: "Bonfire", Author: "Joseph Demarest",
  Version: "0.1.0.0", Description: "Recorded Codex and Claude activity on Galleon 100 SD.",
  Icon: "assets/plugin", CategoryIcon: "assets/category", CodePath: "bin/plugin.cjs",
  PropertyInspectorPath: "inspector.html", SDKVersion: 3, Software: { MinimumVersion: "7.5" },
  Nodejs: { Version: "24" }, OS: [{ Platform: "windows", MinimumVersion: "10" }],
  Actions: [action("card", "Activity card", "Keypad"), action("dial", "Activity dial", "Encoder")],
  Profiles: [{ Name: "profiles/Bonfire Galleon", DeviceType: 12, AutoInstall: true, DontAutoSwitchWhenInstalled: true, Readonly: false }]
};
await writeFile(join(plugin, "manifest.json"), JSON.stringify(manifest, null, 2));

const profileId = "347cddc8-6d06-40a7-bba4-d41c80300ad8";
const pageId = "15833ea8-dad4-4d85-a9af-f89032907320";
const pluginInfo = { Name: "Bonfire", UUID: uuid, Version: "0.1.0.0" };
function stableUuid(name) { const hash = createHash("sha256").update(`bonfire:${name}`).digest("hex").slice(0,32); return `${hash.slice(0,8)}-${hash.slice(8,12)}-4${hash.slice(13,16)}-a${hash.slice(17,20)}-${hash.slice(20,32)}`; }
function profileAction(type, name, settings) {
  return { ActionID: stableUuid(name), LinkedTitle: true, Name: name, Plugin: pluginInfo, Resources: null, Settings: settings, State: 0, States: [{}], UUID: `${uuid}.${type}` };
}
const cards = [
  ["output", "all", "Output / min"], ["responses", "all", "Responses / min"], ["observed", "all", "Observed"],
  ["harness-output", "codex", "Codex output"], ["harness-model", "codex", "Codex model"], ["harness-responses", "codex", "Codex responses"],
  ["harness-output", "claude", "Claude output"], ["harness-model", "claude", "Claude model"], ["harness-responses", "claude", "Claude responses"],
  ["open", "all", "Open Bonfire"], ["refresh", "all", "Refresh totals"], ["health", "all", "Collector health"]
];
const keypad = Object.fromEntries(cards.map(([card, harness, name], i) => [`${i % 3},${Math.floor(i / 3)}`, profileAction("card", name, {card, harness, metric: card.includes("responses") ? "responses" : "output", displayMode: "trend"})]));
const encoders = { "0,0": profileAction("dial", "Select harness", {role:"harness"}), "1,0": profileAction("dial", "Select metric", {role:"metric"}) };
const json = obj => strToU8(JSON.stringify(obj));
const zip = zipSync({
  "package.json": json({ AppVersion:"7.5.1", DeviceModel:"GRETSCH", DeviceSettings:null, FormatVersion:1, OSType:"Windows", OSVersion:"10.0", RequiredPlugins:[uuid] }),
  "Profiles/": new Uint8Array(),
  [`Profiles/${profileId}.sdProfile/`]: new Uint8Array(),
  [`Profiles/${profileId}.sdProfile/Profiles/`]: new Uint8Array(),
  [`Profiles/${profileId}.sdProfile/Profiles/${pageId}/`]: new Uint8Array(),
  [`Profiles/${profileId}.sdProfile/manifest.json`]: json({ Device:{Model:"GRETSCH",UUID:stableUuid("device")}, Name:"Bonfire · Codex + Claude", Pages:{Current:"00000000-0000-0000-0000-000000000000",Default:pageId,Pages:[]}, Version:"3.0" }),
  [`Profiles/${profileId}.sdProfile/Profiles/${pageId}/manifest.json`]: json({ Controllers:[{Type:"Keypad",Actions:keypad},{Type:"Encoder",Actions:encoders,Routers:{"0,0":"0,0","1,0":"1,0"}}], Icon:"",Name:"Bonfire" })
}, {level: 6});
await writeFile(join(plugin, "profiles", "Bonfire Galleon.streamDeckProfile"), zip);
console.log(`Built ${plugin}`);
