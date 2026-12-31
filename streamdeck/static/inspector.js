/* Stream Deck property inspector WebSocket protocol. The collector token stays in the plugin process. */
let socket, context, settings = {}, actionInfo = {};
const fields = ["card","harness","metric","label","color","displayMode","role"];
function send(event, payload) { if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify({event,context,...(payload === undefined ? {} : {payload})})); }
function draw() {
  const isDial = actionInfo.action?.endsWith(".dial");
  document.getElementById("key-settings").hidden = isDial;
  document.getElementById("dial-settings").hidden = !isDial;
  for (const key of fields) if (settings[key] !== undefined) document.getElementById(key).value = settings[key];
}
const rateCards = ["output","responses","latest"];
function update(event) {
  for (const key of fields) settings[key] = document.getElementById(key).value;
  // Card and metric name the same three readings on these keys, and the metric wins when rendering.
  // Keep them agreeing so neither control looks dead.
  const changed = event?.target?.id;
  if (changed === "card" && rateCards.includes(settings.card)) settings.metric = settings.card;
  if (changed === "metric" && rateCards.includes(settings.card)) settings.card = settings.metric;
  draw(); send("setSettings", settings);
}
for (const key of fields) document.getElementById(key).addEventListener(key === "label" ? "change" : "input", update);
document.getElementById("check").addEventListener("click", () => send("sendToPlugin", {type:"diagnostics"}));
function connectElgatoStreamDeckSocket(port, uuid, registerEvent, info, actionInfoRaw) {
  context = uuid; actionInfo = JSON.parse(actionInfoRaw); settings = actionInfo.payload?.settings || {};
  draw(); socket = new WebSocket(`ws://127.0.0.1:${port}`);
  socket.addEventListener("open", () => { socket.send(JSON.stringify({event:registerEvent,uuid})); send("getSettings"); send("sendToPlugin", {type:"diagnostics"}); });
  socket.addEventListener("message", ev => { const msg = JSON.parse(ev.data); if (msg.event === "didReceiveSettings") { settings = msg.payload?.settings || {}; draw(); } else if (msg.event === "sendToPropertyInspector" && msg.payload?.type === "diagnostics") { const d=msg.payload; document.getElementById("diag").textContent = `${d.status} · PID ${d.pid ?? "--"} · last poll ${d.lastPoll ? new Date(d.lastPoll*1000).toLocaleTimeString() : "--"}`; } });
  socket.addEventListener("close", () => document.getElementById("diag").textContent = "Stream Deck connection closed");
}
window.connectElgatoStreamDeckSocket = connectElgatoStreamDeckSocket;
