import test from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdtemp, mkdir, writeFile, readFile, rm } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { WebSocketServer } from "ws";
import { unzipSync, strFromU8 } from "fflate";

const bundledNode = join(process.env.APPDATA || "", "Elgato", "StreamDeck", "NodeJS", "24.13.1", "node.exe");
const pluginDir = resolve(import.meta.dirname, "..", "com.josephdemarest.bonfire.sdPlugin");
const uuid = "com.josephdemarest.bonfire";
const token = "test-token-1234567890abcdef";

test("built plugin boots on bundled Node 24, renders all Galleon controls, and keeps polling after they hide", {skip: !existsSync(bundledNode)}, async () => {
  assert.equal(existsSync(join(pluginDir,"bin","plugin.js")),false,"old ESM entry must be removed");
  const manifest=JSON.parse(await readFile(join(pluginDir,"manifest.json"),"utf8"));
  assert.equal(manifest.CodePath,"bin/plugin.cjs");
  const temp = await mkdtemp(join(tmpdir(), "bonfire-sdk-boot-"));
  const local = join(temp, "local"); const project = join(temp, "project");
  await mkdir(join(local, "bonfire"), {recursive:true}); await mkdir(project);
  const paths = [];
  const collector = createServer((req, res) => {
    paths.push(req.url);
    assert.equal(req.headers.authorization, `Bearer ${token}`);
    res.setHeader("Content-Type", "application/json");
    const now = Date.now()/1000;
    const payload = req.url === "/v1/activity" ? {
      schema_version:1,generated_at:now,aggregate:{loading:false},
      live:{last_poll:now,error:null,events:[],roster:[
        {harness:"codex",model:"gpt-6",last_at:now-3,output_60s:42,turns_60s:2},
        {harness:"claude",model:"opus",last_at:now-8,output_60s:12,turns_60s:1}
      ],series:{codex:[],claude:[]}},health:{status:"ok",pid:4321,sources:{}}
    } : {ok:true};
    res.end(JSON.stringify(payload));
  });
  await new Promise(resolve => collector.listen(0,"127.0.0.1",resolve));
  await writeFile(join(local,"bonfire","runtime.json"),JSON.stringify({schema_version:1,pid:4321,port:collector.address().port,token,source_dir:project}));

  const socketServer = new WebSocketServer({host:"127.0.0.1",port:0});
  await new Promise(resolve => socketServer.once("listening",resolve));
  const profile = unzipSync(await readFile(join(pluginDir,"profiles","Bonfire Galleon.streamDeckProfile")));
  const page = JSON.parse(strFromU8(profile[Object.keys(profile).find(name => name.endsWith("/Profiles/15833ea8-dad4-4d85-a9af-f89032907320/manifest.json"))]));
  const visible = page.Controllers.flatMap(controller => Object.entries(controller.Actions).map(([coord, entry]) => {
    const [column,row] = coord.split(",").map(Number);
    return {event:"willAppear",action:entry.UUID,context:`${controller.Type}-${coord}`,device:"galleon-fixture",payload:{controller:controller.Type,coordinates:{column,row},isInMultiAction:false,settings:entry.Settings,state:0}};
  }));
  assert.equal(visible.filter(item=>item.payload.controller==="Keypad").length,12);
  assert.equal(visible.filter(item=>item.payload.controller==="Encoder").length,2);
  const expected = new Set(visible.map(item=>item.context));
  const rendered = new Map();
  const device = "galleon-fixture";
  let registerResolve, renderResolve;
  const registered = new Promise(resolve => registerResolve = resolve);
  const painted = new Promise(resolve => renderResolve = resolve);
  let socket;
  socketServer.on("connection", ws => {
    socket = ws;
    ws.on("message", raw => {
      const msg = JSON.parse(String(raw));
      if (msg.event === "registerPlugin") registerResolve(msg);
      if ((msg.event === "setImage" || msg.event === "setFeedback") && expected.has(msg.context)) {
        rendered.set(msg.context,msg);
        if (rendered.size === expected.size) renderResolve(rendered);
      }
    });
  });
  const info = {
    application:{font:"Segoe UI",language:"en",platform:"windows",platformVersion:"11",version:"7.5.1.22901"},
    colors:{buttonMouseOverBackgroundColor:"#202020",buttonPressedBackgroundColor:"#202020",buttonPressedBorderColor:"#ffffff",buttonPressedTextColor:"#ffffff",highlightColor:"#67d9ec"},
    devicePixelRatio:1,devices:[{id:device,name:"Galleon 100 SD",size:{columns:3,rows:4},type:12}],
    plugin:{uuid,version:"0.1.0.0"}
  };
  const child = spawn(bundledNode,["bin/plugin.cjs","-port",String(socketServer.address().port),"-pluginUUID",uuid,"-registerEvent","registerPlugin","-info",JSON.stringify(info)],{
    cwd:pluginDir,env:{...process.env,LOCALAPPDATA:local,BONFIRE_PROJECT_DIR:project},windowsHide:true,stdio:["ignore","pipe","pipe"]
  });
  let output="";
  child.stdout.on("data",data=>output+=String(data)); child.stderr.on("data",data=>output+=String(data));
  const exited = new Promise((_,reject)=>child.once("exit",code=>reject(new Error(`plugin exited ${code}: ${output}`))));
  let timeoutHandle;
  const timeout = new Promise((_,reject)=>{timeoutHandle=setTimeout(()=>reject(new Error(`SDK registration/render timeout: ${output}`)),4500);});
  try {
    const registration = await Promise.race([registered,exited,timeout]);
    assert.deepEqual(registration,{event:"registerPlugin",uuid});
    for (const item of visible) socket.send(JSON.stringify(item));
    await Promise.race([painted,exited,timeout]);
    for (const item of visible) {
      const message=rendered.get(item.context);
      if (item.payload.controller === "Keypad") {assert.equal(message.event,"setImage");assert.match(message.payload.image,/^data:image\/svg\+xml,/);}
      else {assert.equal(message.event,"setFeedback");assert.equal(typeof message.payload.title,"string");assert.equal(typeof message.payload.value,"string");assert.equal(typeof message.payload.trend,"string");}
    }
    assert.ok(paths.includes("/v1/activity"));
    for (let i=0;i<50 && !paths.includes("/v1/heartbeat");i++) await new Promise(resolve=>setTimeout(resolve,20));
    assert.ok(paths.includes("/v1/heartbeat"));
    for (const item of visible) socket.send(JSON.stringify({...item,event:"willDisappear"}));
    const before=paths.filter(path=>path==="/v1/activity").length;
    await new Promise(resolve=>setTimeout(resolve,2200));
    assert.ok(paths.filter(path=>path==="/v1/activity").length>before,"collector polling must continue while profile is hidden");
    assert.ok(!paths.includes("/v1/release"),"hiding controls must retain the collector lease");
  } finally {
    clearTimeout(timeoutHandle);
    child.kill();
    socket?.close();
    await new Promise(resolve=>socketServer.close(resolve));
    collector.closeAllConnections();
    await new Promise(resolve=>collector.close(resolve));
    await rm(temp,{recursive:true,force:true});
  }
});
