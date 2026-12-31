import test from "node:test";
import assert from "node:assert/strict";
import { readFile, mkdtemp, mkdir, writeFile, rm } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import vm from "node:vm";
import { unzipSync, strFromU8 } from "fflate";
import { cycleHarness, cycleMetric } from "../build/model.mjs";
import { filterEvents, filterRoster, metricValue, latestEvent } from "../build/derive.mjs";
import { faceFor, keySvg, dialFeedback, shortCount } from "../build/render.mjs";
import { CollectorBridge, collectorCommand, collectorGone } from "../build/bridge.mjs";
import { EventEmitter } from "node:events";

const now = Math.floor(Date.now()/1000);
const snapshot = {schema_version:1,live:{last_poll:now,events:[
  {harness:"codex",when:now-4,output:45,model:"gpt-6"},
  {harness:"claude",when:now-5,output:30,model:"claude-opus"},
  {harness:"other",when:now-2,output:99999,model:"elsewhere"}
],roster:[{harness:"codex",model:"gpt-6",last_at:now-4,output_60s:45,turns_60s:1},{harness:"claude",model:"claude-opus",last_at:now-5,output_60s:30,turns_60s:1},{harness:"other",model:"elsewhere",last_at:now-2,output_60s:99999,turns_60s:99999}],series:{codex:[1,2,3],claude:[2,3,4],other:[100,200,300]}},health:{status:"ok",pid:123}};

test("plugin excludes every unrelated harness from combined values, roster, latest, and screen", () => {
  assert.equal(metricValue(snapshot,"all","output",now),75);
  assert.equal(metricValue(snapshot,"all","responses",now),2);
  assert.equal(filterEvents(snapshot).length,2);
  assert.equal(filterRoster(snapshot).length,2);
  assert.notEqual(latestEvent(snapshot,"all")?.harness,"other");
  const face=faceFor(snapshot,{card:"observed"},true,now);
  assert.equal(face.value,"2");
  assert.match(face.footer,/CODEX.*CLAUDE/);
  assert.doesNotMatch(keySvg(face),/other|elsewhere|99999/i);
  assert.doesNotMatch(JSON.stringify(dialFeedback(snapshot,"all","output",true)),/other|elsewhere|99999/i);
});

test("rate tiles use authoritative roster counters beyond the bounded event feed", () => {
  const many={...snapshot,live:{...snapshot.live,events:Array.from({length:400},(_,i)=>({id:String(i),harness:"codex",when:now-1,output:1})),roster:[
    {harness:"codex",last_at:now-1,model:"gpt-6",output_60s:753,turns_60s:501},
    {harness:"claude",last_at:now-2,model:"claude-opus",output_60s:17,turns_60s:2},
    {harness:"other",last_at:now,output_60s:900000,turns_60s:900000}
  ]}};
  assert.equal(metricValue(many,"all","output",now),770);
  assert.equal(metricValue(many,"all","responses",now),503);
  assert.equal(faceFor(many,{card:"harness-output",harness:"claude"},true,now).value,"17");
  assert.equal(faceFor(many,{card:"harness-responses",harness:"codex"},true,now).value,"501");
  assert.equal(metricValue({...many,live:{...many.live,roster:[]}},"all","output",now),null);
});

test("quiet harness age and model survive event-buffer eviction", () => {
  const quiet={...snapshot,live:{...snapshot.live,events:[{harness:"codex",when:now-30,model:"gpt-6"}],roster:[
    {harness:"codex",last_at:now-30,model:"gpt-6",output_60s:0,turns_60s:0},
    {harness:"claude",last_at:now-8,model:"claude-opus",output_60s:0,turns_60s:0}
  ]}};
  assert.equal(latestEvent(quiet,"all")?.harness,"claude");
  assert.equal(faceFor(quiet,{card:"harness-model",harness:"claude"},true,now).value,"claude-opus");
  assert.match(faceFor(quiet,{card:"harness-model",harness:"claude"},true,now).footer,/8s/);
});

test("unavailable and stale are visibly distinct from zero", () => {
  const zero=faceFor({...snapshot,live:{...snapshot.live,events:[],roster:[{harness:"codex",output_60s:0,turns_60s:0},{harness:"claude",output_60s:0,turns_60s:0}]}}, {card:"output"}, true, now);
  const offline=faceFor(null,{card:"output"},false,now);
  const stale=faceFor({...snapshot,live:{...snapshot.live,last_poll:now-30}},{card:"output"},true,now);
  const loading=faceFor({live:{events:[],roster:[]}}, {card:"output"}, true, now);
  assert.equal(zero.value,"0"); assert.equal(offline.value,"--"); assert.equal(loading.value,"--"); assert.match(loading.footer,/Loading/); assert.match(stale.footer,/STALE/);
});

test("health tile exposes aggregate degradation and stale activity", () => {
  const degraded={...snapshot,aggregate:{error:"aggregate failed"},health:{status:"degraded",pid:123,sources:{aggregate:{status:"error"}}}};
  assert.equal(faceFor(degraded,{card:"health"},true,now).value,"DEGRADED");
  const stale={...degraded,live:{...degraded.live,last_poll:now-30}};
  assert.equal(faceFor(stale,{card:"health"},true,now).value,"STALE");
  assert.match(dialFeedback(stale,"all","output",true).note,/STALE/);
  assert.equal(faceFor(null,{card:"health"},false,now).value,"OFFLINE");
});

test("dial movement handles grouped ticks, reverse rotation, and reset defaults", () => {
  assert.equal(cycleHarness("all",1),"codex");
  assert.equal(cycleHarness("all",-1),"claude");
  assert.equal(cycleHarness("codex",2),"all");
  assert.equal(cycleMetric("output",2),"latest");
  assert.equal(cycleMetric("latest",-2),"output");
  assert.equal(cycleHarness("all",0),"all");
  assert.equal(cycleMetric("output",0),"output");
});

test("inspector writes settings and reads persisted settings with only Codex and Claude choices", async () => {
  const html=await readFile(new URL("../static/inspector.html",import.meta.url),"utf8");
  const harnessBlock=html.match(/<select id="harness">(.*?)<\/select>/s)?.[1] ?? "";
  assert.deepEqual([...harnessBlock.matchAll(/value="([^"]+)"/g)].map(x=>x[1]),["all","codex","claude"]);
  const elements=new Map(); const element=id=>{if(!elements.has(id))elements.set(id,{value:"",hidden:false,textContent:"",listeners:{},addEventListener(event,callback){this.listeners[event]=callback;}});return elements.get(id);};
  class FakeSocket {static OPEN=1;readyState=1;handlers={};sent=[];constructor(){globalThis.__socket=this;}addEventListener(event,callback){this.handlers[event]=callback;}send(value){this.sent.push(JSON.parse(value));}}
  const context={document:{getElementById:element},WebSocket:FakeSocket,window:{}};
  vm.runInNewContext(await readFile(new URL("../static/inspector.js",import.meta.url),"utf8"),context);
  context.window.connectElgatoStreamDeckSocket(1234,"instance-id","registerPropertyInspector","{}",JSON.stringify({action:"com.josephdemarest.bonfire.card",payload:{settings:{card:"output",harness:"codex"}}}));
  const socket=globalThis.__socket; socket.handlers.open();
  element("label").value="MY LABEL"; element("label").listeners.change();
  const saved=socket.sent.findLast(x=>x.event==="setSettings");
  assert.equal(saved.context,"instance-id"); assert.equal(saved.payload.harness,"codex"); assert.equal(saved.payload.label,"MY LABEL");
  socket.handlers.message({data:JSON.stringify({event:"didReceiveSettings",payload:{settings:{harness:"claude",label:"SAVED"}}})});
  assert.equal(element("harness").value,"claude"); assert.equal(element("label").value,"SAVED");
  element("card").value="responses"; element("metric").value="output"; element("card").listeners.input({target:{id:"card"}});
  assert.equal(socket.sent.findLast(x=>x.event==="setSettings").payload.metric,"responses");
  element("metric").value="latest"; element("metric").listeners.input({target:{id:"metric"}});
  assert.equal(socket.sent.findLast(x=>x.event==="setSettings").payload.card,"latest");
  const displayBlock=html.match(/<select id="displayMode">(.*?)<\/select>/s)?.[1] ?? "";
  assert.match(displayBlock,/value="trend">Number \+ trend</); assert.match(displayBlock,/value="number">Number</);
  delete globalThis.__socket;
});

test("counts round into the next unit and long titles are clipped visibly", () => {
  assert.equal(shortCount(9999),"9999"); assert.equal(shortCount(999949),"999.9k"); assert.equal(shortCount(999990),"1.0m");
  const svg=keySvg(faceFor(snapshot,{card:"harness-model",harness:"all"},true,now));
  assert.match(svg,/CODEX \+ CLAUDE MOD…/);
});

test("profile has 12 Codex/Claude-only keys in a three-column four-row grid and two dial roles", async () => {
  const buffer=await readFile(new URL("../com.josephdemarest.bonfire.sdPlugin/profiles/Bonfire Galleon.streamDeckProfile",import.meta.url));
  const zip=unzipSync(buffer);
  const pkg=JSON.parse(strFromU8(zip["package.json"]));
  assert.deepEqual(pkg.RequiredPlugins,["com.josephdemarest.bonfire"]);
  const page=JSON.parse(strFromU8(zip[Object.keys(zip).find(k=>k.endsWith("/Profiles/15833ea8-dad4-4d85-a9af-f89032907320/manifest.json"))]));
  const keys=page.Controllers.find(c=>c.Type==="Keypad").Actions;
  assert.equal(Object.keys(keys).length,12);
  assert.deepEqual([...new Set(Object.keys(keys).map(k=>Number(k.split(",")[0])))],[0,1,2]);
  assert.deepEqual([...new Set(Object.keys(keys).map(k=>Number(k.split(",")[1])))],[0,1,2,3]);
  assert.deepEqual(Object.values(page.Controllers.find(c=>c.Type==="Encoder").Actions).map(a=>a.Settings.role),["harness","metric"]);
  assert.deepEqual([...new Set(Object.values(keys).map(k=>k.Settings.harness))].sort(),["all","claude","codex"]);
  assert.equal(buffer.includes(Buffer.from("other")),false);
});

test("one bridge connects, heartbeats, refreshes, releases and reconnects", async () => {
  const temp=await mkdtemp(join(tmpdir(),"bonfire-plugin-test-")); const old=process.env.LOCALAPPDATA;
  process.env.LOCALAPPDATA=temp; await mkdir(join(temp,"bonfire"));
  let heartbeat=0, refresh=0, release=0;
  const paths=[];
  const server=createServer((req,res)=>{ paths.push(req.url); if(req.headers.authorization!=="Bearer 1234567890abcdef") {res.writeHead(401).end();return;} if(req.url==="/v1/heartbeat") heartbeat++; if(req.url==="/v1/refresh") refresh++; if(req.url==="/v1/release") release++; res.setHeader("Content-Type","application/json");res.end(JSON.stringify(req.url==="/v1/activity"?snapshot:{ok:true})); });
  await new Promise(resolve=>server.listen(0,"127.0.0.1",resolve));
  const runtime=join(temp,"bonfire","runtime.json");
  await writeFile(runtime,JSON.stringify({schema_version:1,pid:123,port:server.address().port,token:"1234567890abcdef",source_dir:"C:\\src\\bonfire"}));
  const bridge=new CollectorBridge(); const seen=new Promise(resolve=>{bridge.onChange=()=>{if(bridge.snapshot)resolve();};}); bridge.start();
  try {await Promise.race([seen,new Promise((_,reject)=>setTimeout(()=>reject(new Error("connect timeout")),1500))]); assert.equal(bridge.status,"Connected"); assert.equal(heartbeat,1); assert.ok(paths.includes("/v1/activity")); assert.ok(!paths.includes("/v1/snapshot")); await Promise.all(Array.from({length:12},()=>bridge.refresh()));assert.equal(refresh,1);
    await bridge.stop(); assert.equal(release,1);
    server.closeAllConnections(); await new Promise(resolve=>server.close(resolve)); bridge["runtime"]=null;
    const server2=createServer((req,res)=>{res.setHeader("Content-Type","application/json");res.end(JSON.stringify(req.url==="/v1/activity"?snapshot:{ok:true}));}); await new Promise(resolve=>server2.listen(0,"127.0.0.1",resolve)); await writeFile(runtime,JSON.stringify({schema_version:1,pid:456,port:server2.address().port,token:"1234567890abcdef",source_dir:"C:\\src\\bonfire"}));
    bridge.start(); await new Promise(resolve=>setTimeout(resolve,2200)); assert.equal(bridge.status,"Connected"); await bridge.stop(); await new Promise(resolve=>server2.close(resolve));
  } finally {await bridge.stop(); if(old===undefined) delete process.env.LOCALAPPDATA; else process.env.LOCALAPPDATA=old; await rm(temp,{recursive:true,force:true});}
});

test("shutdown waits for an in-flight activity request and never heartbeats after release", async () => {
  const temp=await mkdtemp(join(tmpdir(),"bonfire-plugin-stop-")); const old=process.env.LOCALAPPDATA;
  process.env.LOCALAPPDATA=temp; await mkdir(join(temp,"bonfire"));
  const order=[]; let requestStarted;
  const started=new Promise(resolve=>requestStarted=resolve);
  const server=createServer((req,res)=>{
    if(req.url==="/v1/activity") {order.push("activity-request");requestStarted();setTimeout(()=>{order.push("activity-response");res.setHeader("Content-Type","application/json");res.end(JSON.stringify(snapshot));},180);}
    else {order.push(req.url);res.setHeader("Content-Type","application/json");res.end("{}");}
  });
  await new Promise(resolve=>server.listen(0,"127.0.0.1",resolve));
  await writeFile(join(temp,"bonfire","runtime.json"),JSON.stringify({schema_version:1,pid:1,port:server.address().port,token:"1234567890abcdef",source_dir:"C:\\src\\bonfire"}));
  const bridge=new CollectorBridge(); bridge.start();
  try {
    await started;
    await bridge.stop();
    assert.deepEqual(order,["activity-request","activity-response","/v1/release"]);
    assert.equal(bridge.connected,false);
    await new Promise(resolve=>setTimeout(resolve,2200));
    assert.deepEqual(order,["activity-request","activity-response","/v1/release"]);
  } finally {await bridge.stop(); server.closeAllConnections();await new Promise(resolve=>server.close(resolve));if(old===undefined)delete process.env.LOCALAPPDATA;else process.env.LOCALAPPDATA=old;await rm(temp,{recursive:true,force:true});}
});

test("shutdown releases after a heartbeat already in flight", async () => {
  const temp=await mkdtemp(join(tmpdir(),"bonfire-plugin-heartbeat-")); const old=process.env.LOCALAPPDATA;
  process.env.LOCALAPPDATA=temp; await mkdir(join(temp,"bonfire"));
  const order=[]; let heartbeatStarted;
  const started=new Promise(resolve=>heartbeatStarted=resolve);
  const server=createServer((req,res)=>{
    if(req.url==="/v1/heartbeat") {order.push("heartbeat-request");heartbeatStarted();setTimeout(()=>{order.push("heartbeat-response");res.setHeader("Content-Type","application/json");res.end("{}");},160);}
    else {order.push(req.url);res.setHeader("Content-Type","application/json");res.end(JSON.stringify(req.url==="/v1/activity"?snapshot:{}));}
  });
  await new Promise(resolve=>server.listen(0,"127.0.0.1",resolve));
  await writeFile(join(temp,"bonfire","runtime.json"),JSON.stringify({schema_version:1,pid:1,port:server.address().port,token:"1234567890abcdef",source_dir:"C:\\src\\bonfire"}));
  const bridge=new CollectorBridge();bridge.start();
  try {await started;await bridge.stop();assert.deepEqual(order,["/v1/activity","heartbeat-request","heartbeat-response","/v1/release"]);}
  finally {await bridge.stop();server.closeAllConnections();await new Promise(resolve=>server.close(resolve));if(old===undefined)delete process.env.LOCALAPPDATA;else process.env.LOCALAPPDATA=old;await rm(temp,{recursive:true,force:true});}
});

test("collector launches through the venv's pythonw.exe so Windows never opens a console", () => {
  const command=collectorCommand("C:\\src\\bonfire",path=>path==="C:\\src\\bonfire\\.venv\\Scripts\\pythonw.exe");
  assert.deepEqual(command,{file:"C:\\src\\bonfire\\.venv\\Scripts\\pythonw.exe",args:["-m","bonfire.collector"]});
  assert.equal(collectorCommand("C:\\src\\bonfire",()=>false),null);
});

test("only a missing or dead collector justifies a respawn", () => {
  const alive=()=>true, dead=()=>false;
  assert.equal(collectorGone(Object.assign(new Error("no file"),{code:"ENOENT"}),undefined,alive),true);
  assert.equal(collectorGone(new TypeError("fetch failed",{cause:{code:"ECONNREFUSED"}}),123,alive),true);
  assert.equal(collectorGone(new Error("Collector HTTP 401"),123,dead),true);
  assert.equal(collectorGone(new Error("Collector HTTP 401"),123,alive),false);
  assert.equal(collectorGone(new DOMException("timed out","TimeoutError"),123,alive),false);
  assert.equal(collectorGone(new Error("Collector belongs to C:\\other"),undefined,alive),false);
});

async function spawnScenario(runtime, withVenv=true, pinned=true) {
  const temp=await mkdtemp(join(tmpdir(),"bonfire-plugin-spawn-")); const oldLocal=process.env.LOCALAPPDATA, oldProject=process.env.BONFIRE_PROJECT_DIR;
  const project=join(temp,"project"); await mkdir(join(temp,"bonfire"),{recursive:true}); await mkdir(join(project,".venv","Scripts"),{recursive:true});
  if (withVenv) await writeFile(join(project,".venv","Scripts","pythonw.exe"),"");
  process.env.LOCALAPPDATA=temp; if (pinned) process.env.BONFIRE_PROJECT_DIR=project; else delete process.env.BONFIRE_PROJECT_DIR;
  if (runtime) await writeFile(join(temp,"bonfire","runtime.json"),JSON.stringify({...runtime,source_dir:runtime.source_dir??project}));
  const launches=[]; const bridge=new CollectorBridge();
  bridge.launch=(file,args,cwd)=>{const child=Object.assign(new EventEmitter(),{unref(){}});launches.push({file,args,cwd,child});return child;};
  bridge.start(); await new Promise(resolve=>setTimeout(resolve,4300)); await bridge.stop();
  if(oldLocal===undefined)delete process.env.LOCALAPPDATA;else process.env.LOCALAPPDATA=oldLocal;
  if(oldProject===undefined)delete process.env.BONFIRE_PROJECT_DIR;else process.env.BONFIRE_PROJECT_DIR=oldProject;
  await rm(temp,{recursive:true,force:true});
  return {launches,status:bridge.status,project};
}

test("an absent collector is launched once through pythonw.exe", async () => {
  const {launches,project}=await spawnScenario(null);
  assert.equal(launches.length,1);
  assert.equal(launches[0].file,join(project,".venv","Scripts","pythonw.exe"));
  assert.deepEqual(launches[0].args,["-m","bonfire.collector"]);
});

test("a collector that answers but refuses the bridge is never respawned", async () => {
  const server=createServer((req,res)=>res.writeHead(401).end()); await new Promise(resolve=>server.listen(0,"127.0.0.1",resolve));
  try {
    const {launches,status}=await spawnScenario({schema_version:1,pid:process.pid,port:server.address().port,token:"1234567890abcdef"});
    assert.equal(launches.length,0); assert.equal(status,"Collector HTTP 401");
  } finally {server.closeAllConnections();await new Promise(resolve=>server.close(resolve));}
});

test("another checkout's collector is reported, not fought", async () => {
  const {launches,status}=await spawnScenario({schema_version:1,pid:process.pid,port:1,token:"1234567890abcdef",source_dir:"C:\\elsewhere"});
  assert.equal(launches.length,0); assert.match(status,/belongs to C:\\elsewhere/);
});

test("without a pinned checkout the plugin asks for one instead of guessing a path", async () => {
  const {launches,status}=await spawnScenario(null,true,false);
  assert.equal(launches.length,0); assert.match(status,/set BONFIRE_PROJECT_DIR/);
});

test("a missing environment is reported instead of launching uv", async () => {
  const {launches,status}=await spawnScenario(null,false);
  assert.equal(launches.length,0); assert.match(status,/environment missing.*uv sync/);
});
