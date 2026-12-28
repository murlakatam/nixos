"""ai-ask: answer one AI request on stdin/stdout (one systemd socket connection, see ai-ask.nix).

Request: {"prompt": "...", "system": "..." (optional), "schema": {JSON schema} (optional)}, then EOF.
Reply: {"text": "..."}, or {"json": ...} when a schema was given, or {"error": "..."}.
Prompts may hold untrusted text, so the model gets no tools; callers must treat a reply as untrusted too.
stderr is the journal: sizes, cost and error kinds only, never prompts, replies or the token.
"""
import json
import os
import subprocess
import sys
import tempfile

MAX_REQUEST = 1_000_000  # bytes


def ask(system, prompt, schema):
    """The backend, -> (text or parsed JSON, cost in $). Another provider replaces this function only."""
    with open(os.path.join(os.environ["CREDENTIALS_DIRECTORY"], "token")) as f:
        env = {**os.environ, "CLAUDE_CODE_OAUTH_TOKEN": f.read().strip()}
    cmd = [
        os.environ["AI_ASK_CLAUDE"], "-p", "--model", os.environ["AI_ASK_MODEL"], "--tools", "", "--strict-mcp-config",
        "--setting-sources", "", "--disable-slash-commands", "--no-session-persistence", "--output-format", "json",
    ]
    if schema:
        cmd += ["--json-schema", json.dumps(schema)]
    with tempfile.NamedTemporaryFile("w", encoding="utf-8") as f:  # a file, as other users can read command lines
        if system:
            f.write(system)
            f.flush()
            cmd += ["--system-prompt-file", f.name]
        r = subprocess.run(cmd, input=prompt, capture_output=True, encoding="utf-8", env=env, timeout=600)
    try:
        out = json.loads(r.stdout)
    except ValueError:
        raise RuntimeError(f"claude exit {r.returncode}, no JSON on stdout ({len(r.stderr)} bytes on stderr)") from None
    if out.get("is_error"):
        raise RuntimeError(f"claude: {out.get('subtype')} / {out.get('api_error_status')}")
    return out["structured_output" if schema else "result"], out.get("total_cost_usd") or 0.0


def main():
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
        if len(raw) > MAX_REQUEST:
            raise RuntimeError("request too large")
        req = json.loads(raw)
        schema = req.get("schema")
        answer, cost = ask(req.get("system"), req["prompt"], schema)
        reply = json.dumps({"json" if schema else "text": answer}).encode()
        note = f"ok, {len(raw)} bytes in, {len(reply)} out, ${cost:.3f}"
    except Exception as e:  # the caller always gets an answer; only our own messages are safe to repeat
        note = str(e) if type(e) is RuntimeError else type(e).__name__
        reply = json.dumps({"error": note}).encode()
    print(f"ai-ask: {note}", file=sys.stderr)
    sys.stdout.buffer.write(reply)


if __name__ == "__main__":
    main()
