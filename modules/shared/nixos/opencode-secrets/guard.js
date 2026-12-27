// Vetoes file tools on secret paths and redacts secrets from tool results.
// `DENY` (path globs) is prepended by opencode-policy.nix.
// shortcut: redaction only knows these shapes and plain values (encoded output passes),
// and failed calls aren't redacted; the bubblewrap sandbox is the real boundary.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

// Same matching as opencode's policies: `*` crosses `/`.
const denied = DENY.map(
  (p) => new RegExp("^" + p.replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*") + "$", "s"),
);

export function isSecret(file, cwd) {
  const full = path.resolve(cwd, file.startsWith("~/") ? os.homedir() + file.slice(1) : file);
  let real = full;
  try {
    real = fs.realpathSync(full); // a symlink must not rename a secret
  } catch {}
  return [full, real].some((f) => denied.some((re) => re.test(f)));
}

function paths(tool, input) {
  if (tool === "patch")
    return [...String(input?.patchText).matchAll(/^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$/gm)].map(
      (m) => m[1].trim(),
    );
  if (!["read", "edit", "write", "grep", "glob"].includes(tool)) return [];
  return typeof input?.path === "string" ? [input.path] : [];
}

const PATTERNS = [
  /-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)/g,
  /AGE-SECRET-KEY-1[0-9A-Z]{50,}/g,
  /\bsk-ant-[A-Za-z0-9_-]{20,}/g,
  /\bgh[opsu]_[A-Za-z0-9]{36,}|\bgithub_pat_[A-Za-z0-9_]{60,}/g,
  /\bAKIA[0-9A-Z]{16}\b/g,
  /\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}/g,
  /\b\d{8,10}:[A-Za-z0-9_-]{35}\b/g, // Telegram bot token
  /(?<=<ApiKey>)[A-Za-z0-9]{16,}(?=<\/ApiKey>)/g,
  /(?<=[?&]api_?key=)[A-Za-z0-9._-]{16,}/gi,
  /(?<=\bAuthorization:\s*(?:Bearer|Basic)\s+)[A-Za-z0-9._~+/=-]{16,}/gi,
];

const SECRET_NAME = /token|secret|passw|api_?key|credential|private_?key/i;

// Values of secret-looking variables: the service's own environment and the project's .env files.
function knownValues(cwd) {
  const pairs = Object.entries(process.env);
  try {
    for (const name of fs.readdirSync(cwd)) {
      if (!/^\.env(\..+)?$/.test(name) || name.endsWith(".example")) continue;
      for (const line of fs.readFileSync(path.join(cwd, name), "utf8").split("\n")) {
        const m = line.match(/^\s*(?:export\s+)?(\w+)\s*=\s*(.*?)\s*$/);
        if (m) pairs.push([m[1], m[2].replace(/^(["'])(.*)\1$/, "$2")]);
      }
    }
  } catch {}
  return pairs
    .filter(([name, value]) => SECRET_NAME.test(name) && value.length >= 8 && !value.startsWith("/"))
    .map(([, value]) => value);
}

export function redact(value, known) {
  if (typeof value === "string") {
    if (value.startsWith("data:")) return value;
    let text = value;
    for (const secret of known) text = text.replaceAll(secret, "[REDACTED]");
    for (const re of PATTERNS) text = text.replace(re, "[REDACTED]");
    return text;
  }
  if (Array.isArray(value)) return value.map((v) => redact(v, known));
  if (value === null || typeof value !== "object" || ArrayBuffer.isView(value)) return value;
  return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, redact(v, known)]));
}

export default {
  id: "secrets-guard",

  async setup(ctx) {
    const cwd = ctx.location.directory;

    await ctx.tool.hook("execute.before", async (event) => {
      for (const file of paths(event.tool, event.input))
        if (isSecret(file, cwd)) throw new Error(`Blocked: ${file} is a secret file`);
    });

    await ctx.tool.hook("execute.after", async (event) => {
      if (event.status !== "completed") return;
      // grep is permissioned on its regex, so secret files only show up in the matches.
      // Anything but a list of clean matches is withheld.
      const { output } = event.result;
      if (event.tool === "grep" && !(Array.isArray(output) && !output.some((m) => isSecret(m.entry.path, cwd)))) {
        event.result = {
          output: [],
          content: "Blocked: the search matched a secret file. Narrow it with `path` or `include`.",
          metadata: { matches: 0, truncated: false },
        };
        return;
      }
      event.result = redact(event.result, knownValues(cwd));
    });
  },
};
