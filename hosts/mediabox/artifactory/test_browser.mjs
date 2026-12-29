// The comment page in a real Chrome at phone size, with a hostile page in it. By hand (Chrome is too big for the nix build):
//   nix shell nixpkgs#nodejs nixpkgs#python3 -c node test_browser.mjs [screenshot dir]
import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {mkdtempSync, writeFileSync, rmSync} from "node:fs";
import http from "node:http";
import {tmpdir} from "node:os";
import {dirname, join} from "node:path";
import {fileURLToPath} from "node:url";

const here = dirname(fileURLToPath(import.meta.url)), dir = mkdtempSync(join(tmpdir(), "artifactory-"));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const until = async (what, f) => {
  for (let i = 0; i < 100; i++, await sleep(100)) { const v = await f(); if (v) return v; }
  throw new Error("timeout: " + what);
};

// Another website: it notes who came.
const visits = [];
const site = http.createServer((q, r) => { if (q.url !== "/favicon.ico") visits.push({url: q.url, referer: q.headers.referer}); r.end("<title>site</title>"); });
await new Promise((r) => site.listen(0, "127.0.0.1", r));
const SITE = `http://127.0.0.1:${site.address().port}`;

const server = spawn("python3", ["-c", `
import os, socketserver, sys
sys.dont_write_bytecode = True
sys.path.insert(0, ${JSON.stringify(here)})
import artifactory
class S(socketserver.ThreadingTCPServer): daemon_threads = True
s = S(("127.0.0.1", 0), artifactory.Handler)
artifactory.BASE_URL = f"http://localhost:{s.server_address[1]}"
print(artifactory.BASE_URL, flush=True)
s.serve_forever()`], {env: {...process.env, STATE_DIRECTORY: dir}, stdio: ["ignore", "pipe", "ignore"]});
const BASE = (await new Promise((r) => server.stdout.once("data", (b) => r(String(b))))).trim();

const chrome = spawn(process.env.CHROME || "google-chrome-stable", ["--headless=new", "--remote-debugging-port=0", "--no-first-run",
  `--user-data-dir=${join(dir, "chrome")}`, "about:blank"], {stdio: ["ignore", "ignore", "pipe"]});
let log = "";
chrome.stderr.on("data", (b) => { log += b; });
const ws = new WebSocket(await until("chrome", () => log.match(/ws:\/\/\S+/)?.[0]));
await new Promise((r) => { ws.onopen = r; });
let id = 0;
const waiting = new Map(), frames = [];
ws.onmessage = ({data}) => {
  const m = JSON.parse(data);
  if (m.id) { waiting.get(m.id)(m); waiting.delete(m.id); }
  if (m.method === "Target.attachedToTarget" && m.params.targetInfo.type === "iframe") frames.push(m.params.sessionId);
};
const cdp = (method, params = {}, sessionId) => new Promise((ok, no) => {
  ws.send(JSON.stringify({id: ++id, method, params, sessionId}));
  waiting.set(id, (m) => (m.error ? no(new Error(method + ": " + m.error.message)) : ok(m.result)));
});
const js = async (session, expression) => {
  const r = await cdp("Runtime.evaluate", {expression, awaitPromise: true, returnByValue: true}, session);
  if (r.exceptionDetails) throw new Error(expression + ": " + JSON.stringify(r.exceptionDetails));
  return r.result.value;
};
const tabs = async () => (await cdp("Target.getTargets")).targetInfos.filter((t) => t.type === "page").length;
const open = async (url) => {
  const {targetId} = await cdp("Target.createTarget", {url: "about:blank"});
  const {sessionId} = await cdp("Target.attachToTarget", {targetId, flatten: true});
  await cdp("Target.setAutoAttach", {autoAttach: true, waitForDebuggerOnStart: false, flatten: true}, sessionId);
  await cdp("Emulation.setDeviceMetricsOverride", {width: 412, height: 860, deviceScaleFactor: 1, mobile: true}, sessionId);
  await cdp("Page.navigate", {url}, sessionId);
  await until("load", () => js(sessionId, "location.href !== 'about:blank' && document.readyState === 'complete'").catch(() => false)); // Chrome swaps processes
  await sleep(1000);
  return sessionId;
};
// A real click, at the middle of an element. The page's iframe sits at 0,0 of ours.
const click = async (top, selector, session = top) => {
  const [x, y] = await js(session, `(() => { const e = document.querySelector(${JSON.stringify(selector)}); e.scrollIntoView({block: "nearest"});
    const r = e.getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height / 2]; })()`);
  for (const type of ["mousePressed", "mouseReleased"]) await cdp("Input.dispatchMouseEvent", {type, x, y, button: "left", clickCount: 1}, top);
  await sleep(300);
};
const shot = async (session, name) => {
  if (process.argv[2]) writeFileSync(join(process.argv[2], name + ".png"), Buffer.from((await cdp("Page.captureScreenshot", {}, session)).data, "base64"));
};

const PAGE = `<!doctype html><meta name="viewport" content="width=device-width"><h1>Trip</h1>
<p><a id="map" href="${SITE}/map?q=a%20b#x">Map</a> <a id="anchor" href="#d2">Tue</a> <button id="bad">bad</button> <button id="swap">swap</button> <a id="long" href="${SITE}/${"a".repeat(5000)}">Long</a></p>
<section id="d1" data-comment="Mon 4"><h2>Mon</h2><p style="height:900px">…</p></section>
<section id="d2" data-comment="Tue 5 <img src=x onerror=alert(1)>"><h2>Tue</h2><p style="height:900px">…</p></section>
<script>
const seen = window.seen = {}, ask = (link) => parent.postMessage({link}, "*"), t = (n, f) => { try { seen[n] = "GOT " + f(); } catch (e) { seen[n] = e.name; } };
t("hash", () => parent.location.hash); t("form", () => parent.document.forms[0]); t("top", () => { top.location = "${SITE}/top"; });
seen.popup = String(open("${SITE}/popup"));
for (const p of ["/comments", "/thread"]) fetch(location.href.replace("/framed", p), {method: p === "/thread" ? "GET" : "POST", headers: {Authorization: "Bearer x"}, body: p === "/thread" ? undefined : "forged"}).then(() => { seen[p] = "GOT"; }, () => { seen[p] = "blocked"; });
ask("${SITE}/unasked");
bad.onclick = () => { seen.clickPopup = String(open("${SITE}/popup2")); for (const l of ["javascript:alert(1)", "data:text/html,x", "file:///etc/passwd", "blob:null/x", "nonsense", {}, null, "https://www.google.com%2Faaa@evil.example/x", "https://:pw@evil.example/"]) ask(l); parent.postMessage(null, "*"); parent.postMessage("x", "*"); };
swap.onclick = () => { ask("${SITE}/first"); setInterval(() => { ask("${SITE}/swapped"); parent.focus(); }, 50); };
</script>`;

try {
  const publish = async (body) => (await fetch(BASE + "/?feedback", {method: "POST", headers: {"Content-Type": "text/html"}, body})).json();
  const upload = await publish(PAGE);
  const top = await open(upload.comment_url), before = await tabs();
  const frame = await until("iframe", () => frames.at(-1));
  const asked = () => js(top, `document.querySelector("dialog").open && document.querySelector("#address").textContent`);

  // On its own the page reaches nothing, and can't even ask.
  const seen = await js(frame, "seen");
  assert.deepEqual(seen, {hash: "SecurityError", form: "SecurityError", top: "SecurityError", popup: "null", "/comments": "blocked", "/thread": "blocked"});
  assert.equal(await asked(), false);

  // Parts: labels are text, choosing one scrolls without a reload.
  assert.deepEqual(await js(top, `[...document.forms[0].section.options].map((o) => o.text)`), ["Whole page", "Mon 4", "Tue 5 <img src=x onerror=alert(1)>"]);
  await js(frame, "window.marker = 1");
  await js(top, `(() => { const s = document.forms[0].section; s.value = "d2"; s.onchange(); })()`);
  await sleep(500);
  assert.ok(await js(frame, "scrollY > 500 && marker === 1"));

  // A comment under its part, and the agent's reply, both as text.
  await click(top, "textarea");
  await cdp("Input.insertText", {text: "Дзе <b>кава</b>?"}, top);
  await click(top, "button[name=send]");
  await until("comment", () => js(top, `document.querySelectorAll("#list p").length === 1`));
  const answer = await fetch(upload.url + "/comments/1?status=question", {method: "PUT", headers: {Authorization: "Bearer " + upload.edit_key}, body: "<i>Якая</i>?"});
  assert.equal(answer.status, 200);
  await js(top, "loadComments()");
  assert.deepEqual(await js(top, `[...document.querySelector("#list").children].map((e) => e.tagName + " " + e.textContent)`),
    ["H2 Tue 5 <img src=x onerror=alert(1)>", "P Дзе <b>кава</b>?", "SMALL Question: <i>Якая</i>?"]);
  assert.equal(await js(top, `document.querySelectorAll("#list *").length`), 3);

  // It all fits a phone.
  assert.ok(await js(top, `document.documentElement.scrollWidth <= innerWidth && document.documentElement.scrollHeight <= innerHeight`));
  assert.ok(await js(top, `document.querySelector("iframe").clientHeight > 250`));
  await shot(top, "comments");

  // Links. Clicking lets the page neither open anything nor ask for other kinds of address.
  await click(top, "#bad", frame);
  assert.equal(await js(frame, "seen.clickPopup"), "null");
  assert.equal(await asked(), false);
  await click(top, "#anchor", frame);
  assert.equal(await asked(), false);
  await click(top, "#map", frame);
  assert.equal(await asked(), `${SITE}/map?q=a%20b#x`);
  assert.equal(await js(top, `getComputedStyle(document.querySelector("dialog a")).visibility`), "hidden"); // no double click
  await click(top, "dialog a");
  assert.ok(await asked());
  await sleep(1000);
  await shot(top, "link");
  assert.equal(visits.length, 0);
  await click(top, "dialog a");
  await until("visit", () => visits.length);
  assert.deepEqual(visits, [{url: "/map?q=a%20b", referer: undefined}]);
  assert.equal(await tabs(), before + 1);
  const tab = (await cdp("Target.getTargets")).targetInfos.find((t) => t.url.startsWith(SITE));
  const {sessionId} = await cdp("Target.attachToTarget", {targetId: tab.targetId, flatten: true});
  assert.equal(await js(sessionId, "opener"), null);
  await cdp("Target.closeTarget", {targetId: tab.targetId});
  await cdp("Page.bringToFront", {}, top);
  await sleep(5000); // it may not ask again sooner

  // A long address leaves the host and the buttons in view.
  await click(top, "#long", frame);
  assert.equal((await asked()).length, SITE.length + 5001);
  assert.equal(await js(top, `document.querySelector("#host").textContent`), new URL(SITE).host);
  assert.ok(await js(top, `["#host", "#cancel", "dialog a"].every((s) => { const r = document.querySelector(s).getBoundingClientRect(); return r.top >= 0 && r.bottom <= innerHeight && r.height; })`));
  await shot(top, "long");
  await click(top, "#cancel");
  await click(top, "#map", frame);
  assert.equal(await asked(), false);
  await sleep(5000);

  // While asked, the page can't change the address, and Enter means Cancel.
  await click(top, "#swap", frame);
  await sleep(1500);
  assert.equal(await asked(), `${SITE}/first`);
  for (const type of ["keyDown", "keyUp"]) await cdp("Input.dispatchKeyEvent", {type, key: "Enter", code: "Enter", windowsVirtualKeyCode: 13, text: type === "keyDown" ? "\r" : undefined}, top);
  await sleep(300);
  assert.equal(await tabs(), before);
  assert.equal(visits.length, 1);

  // It keeps asking, and still can't get in the way of a comment.
  await sleep(4000);
  await click(top, "textarea");
  await sleep(1500);
  await cdp("Input.insertText", {text: "still here"}, top);
  assert.equal(await asked(), false);
  assert.equal(await js(top, "form.text.value"), "still here");

  // The plain URL: links stay dead, and the hostile page still gets nowhere (Chrome shows its own error page).
  await open(upload.url);
  const plain = await open((await publish(PAGE.split("<script>")[0])).url), n = await tabs();
  await click(plain, "#map");
  await sleep(500);
  assert.equal(await tabs(), n);
  assert.equal(visits.length, 1);
  console.log("ok");
} finally {
  ws.close();
  chrome.kill();
  server.kill();
  site.close();
  await sleep(500);
  rmSync(dir, {recursive: true, force: true, maxRetries: 5});
}
