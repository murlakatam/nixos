// node test-guard.mjs : dummy values only.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const dir = fs.mkdtempSync(path.join(os.tmpdir(), "guard-"));
const deny = ["*secrets.toml", "*.env", "*.env.*", "*.ssh/id_*"];
const source = fs.readFileSync(new URL("./guard.js", import.meta.url), "utf8");
fs.writeFileSync(path.join(dir, "guard.mjs"), `const DENY = ${JSON.stringify(deny)};\n${source}`);
const { default: plugin, redact } = await import(path.join(dir, "guard.mjs"));

fs.writeFileSync(path.join(dir, ".env"), 'export API_TOKEN="dummy-value-1234"\nDEBUG=true\n');
fs.symlinkSync(path.join(dir, ".env"), path.join(dir, "innocent.txt"));
const hooks = {};
await plugin.setup({ location: { directory: dir }, tool: { hook: async (name, fn) => (hooks[name] = fn) } });

const before = (tool, input) => hooks["execute.before"]({ tool, input });
for (const [tool, input] of [
  ["read", { path: ".env" }],
  ["read", { path: "innocent.txt" }],
  ["read", { path: "~/.ssh/id_dummy" }],
  ["edit", { path: "sub/secrets.toml" }],
  ["write", { path: ".env.local" }],
  ["grep", { pattern: "x", path: ".env" }],
  ["patch", { patchText: "*** Begin Patch\n*** Update File: .env\n*** End Patch" }],
])
  await assert.rejects(before(tool, input), /Blocked/, `${tool} ${JSON.stringify(input)}`);
await before("read", { path: "src/main.ts" });
await before("shell", { command: "ls" });

const after = async (tool, result) => {
  const event = { tool, status: "completed", result };
  await hooks["execute.after"](event);
  return event.result;
};
const hit = (file) => ({ entry: { path: file, type: "file" }, line: 1, text: "x" });
assert.match((await after("grep", { output: [hit(".env")], content: "dummy" })).content, /Blocked/);
assert.match((await after("grep", { content: "dummy" })).content, /Blocked/);
assert.equal((await after("grep", { output: [hit("a.ts")], content: "fine" })).content, "fine");

const shell = await after("shell", {
  output: { text: "v=dummy-value-1234 true" },
  content: [{ type: "text", text: "<ApiKey>0123456789abcdef0123</ApiKey> /x?apikey=0123456789abcdef0123" }],
});
assert.equal(shell.output.text, "v=[REDACTED] true");
assert.equal(shell.content[0].text, "<ApiKey>[REDACTED]</ApiKey> /x?apikey=[REDACTED]");
assert.equal(redact("-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----", []), "[REDACTED]");
assert.equal(redact("git log --oneline 0123456789abcdef", []), "git log --oneline 0123456789abcdef");

fs.rmSync(dir, { recursive: true });
console.log("ok");
