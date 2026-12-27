// opencode ignores Claude's hooks, so this runs the ones it lacks. `config` is prepended by default.nix.
import { spawn } from "node:child_process";
import path from "node:path";

// Runs a Claude hook command with its JSON on stdin. A broken hook must not break the session.
function run(command, payload) {
  return new Promise((resolve) => {
    const child = spawn("bash", ["-c", command], { stdio: ["pipe", "pipe", "ignore"], timeout: 10000 });
    let out = "";
    child.stdout.on("data", (d) => (out += d));
    child.on("error", () => resolve({}));
    child.on("close", () => {
      try {
        resolve(JSON.parse(out));
      } catch {
        resolve({});
      }
    });
    child.stdin.on("error", () => {});
    child.stdin.end(JSON.stringify(payload));
  });
}

// The Claude Agent provider copies the system prompt into `options` before user plugins run,
// so a part pushed to `system` alone never reaches Claude models.
function inject(event, texts) {
  for (const text of texts) {
    if (typeof event.options?.claudeCodeInstructions === "string")
      event.options.claudeCodeInstructions += "\n\n" + text;
  }
}

const quote = (s) => "'" + s.replaceAll("'", "'\\''") + "'";

export default {
  id: "claude-hooks",

  async setup(ctx) {
    const cwd = ctx.location.directory;
    const started = new Map();

    const sessionStart = (sessionID) => {
      if (!started.has(sessionID))
        started.set(
          sessionID,
          Promise.all(
            config.sessionStart.map((c) =>
              run(c, { session_id: sessionID, hook_event_name: "SessionStart", source: "startup", cwd }),
            ),
          ).then((all) => all.map((o) => o.hookSpecificOutput?.additionalContext).filter(Boolean)),
        );
      return started.get(sessionID);
    };

    const addContext = async (event) => {
      const texts = await sessionStart(event.sessionID);
      for (const text of texts) event.system.push({ type: "text", text });
      inject(event, texts);
    };
    await ctx.session.hook("context", addContext);
    await ctx.session.hook("compaction", addContext);

    await ctx.tool.hook("execute.before", async (event) => {
      if (event.tool !== "shell") return;
      for (const c of config.preBash) {
        const out = await run(c, { session_id: event.sessionID, tool_name: "Bash", tool_input: event.input, cwd });
        const hook = out.hookSpecificOutput;
        if (hook?.permissionDecision !== "deny") continue;
        // Replace the command: the agent sees the reason as the failed call's output.
        event.input = {
          ...event.input,
          command: `printf '%s\\n' ${quote("Blocked: " + hook.permissionDecisionReason)} >&2; exit 2`,
        };
        return;
      }
    });

    await ctx.tool.hook("execute.after", async (event) => {
      if (event.status !== "completed" || (event.tool !== "write" && event.tool !== "edit")) return;
      const file_path = path.resolve(cwd, event.input.path);
      for (const c of config.postWrite) {
        const out = await run(c, {
          session_id: event.sessionID,
          tool_name: event.tool === "write" ? "Write" : "Edit",
          tool_input: { file_path },
          cwd,
        });
        const text = out.reason ?? out.hookSpecificOutput?.additionalContext;
        if (!text) continue;
        const { content } = event.result;
        const parts = typeof content === "string" ? [{ type: "text", text: content }] : (content ?? []);
        event.result = { ...event.result, content: [...parts, { type: "text", text }] };
      }
    });

    // ponytail ships its own opencode 2 plugin; it only needs the same Claude provider fix.
    const hook = (name, callback) =>
      ctx.session.hook(name, async (event) => {
        const before = event.system.length;
        await callback(event);
        inject(event, event.system.slice(before).map((part) => part.text));
      });
    await ponytail.setup({ ...ctx, session: { ...ctx.session, hook } });
  },
};
