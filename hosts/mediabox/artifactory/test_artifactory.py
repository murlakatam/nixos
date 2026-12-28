"""python3 test_artifactory.py: upload, fetch, replace, wrong key, bad id, too large, full, over a real unix socket. The nix build runs it."""
import http.client
import json
import os
import re
import socket
import tempfile
import threading

d = tempfile.mkdtemp()
os.environ.update(STATE_DIRECTORY=f"{d}/data", ARTIFACTORY_SOCKET=f"{d}/s", ARTIFACTORY_URL="http://box:1")
os.mkdir(f"{d}/data")
import artifactory  # noqa: E402

srv = artifactory.Server(artifactory.SOCKET, artifactory.Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()


def req(method, path, body=None, ctype="text/html", key=None):
    c = http.client.HTTPConnection("box")
    c.sock = socket.socket(socket.AF_UNIX)
    c.sock.connect(artifactory.SOCKET)
    headers = {"Content-Type": ctype} if body is not None else {}
    c.request(method, path, body, headers | ({"Authorization": f"Bearer {key}"} if key is not None else {}))
    r = c.getresponse()
    assert r.headers["Content-Security-Policy"] == artifactory.CSP, (method, path)
    assert r.headers["Connection-Allowlist"] == "()", (method, path)
    assert r.headers["X-Content-Type-Options"] == "nosniff", (method, path)
    return r.status, r.headers["Content-Type"], r.read()


page = "<h1>Прывітанне</h1><script>1</script>".encode()
status, ctype, reply = req("POST", "/", page)
assert (status, ctype) == (201, "application/json")
url, key = json.loads(reply).values()
path = re.fullmatch(r"http://box:1(/[0-9a-f-]{36})", url).group(1)
assert req("GET", path) == (200, "text/html; charset=utf-8", page)
assert req("HEAD", path)[::2] == (200, b"")
other = json.loads(req("POST", "/", page)[2])
assert other["url"] != url and other["edit_key"] != key

# Replacing needs this page's key; the key itself is on disk nowhere.
new = b"<h1>v2</h1>"
old = "00000000-0000-4000-8000-000000000001"  # published before there were keys
with open(f"{d}/data/{old}", "wb") as f:
    f.write(page)
for bad in (None, "", "x", "\xff", key[:-1], other["edit_key"], artifactory.digest(key)):
    assert req("PUT", path, new, key=bad)[0] == 403, bad
    assert req("PUT", f"/{old}", new, key=bad)[0] == 403, bad
assert req("PUT", f"/{old}", new, key=key)[0] == 403
assert req("GET", path)[2] == req("GET", f"/{old}")[2] == page
for f in os.scandir(f"{d}/data"):
    with open(f, "rb") as fh:
        assert key.encode() not in fh.read(), f.name
status, _, reply = req("PUT", path, new, key=key)
assert (status, json.loads(reply)) == (200, {"url": url})
assert req("GET", path) == (200, "text/html; charset=utf-8", new)
assert req("GET", other["url"].removeprefix("http://box:1"))[2] == page
assert req("PUT", path, page, key=key)[0] == 200  # the key keeps working

open(f"{d}/secret", "w").close()
open(f"{d}/data/upload.tmp", "w").close()
for bad in ("/", "/x", "/upload.tmp", path + ".key", "/../secret", "/..%2fsecret", path + "/", path + "?a", path + "%0a", path.upper(),
            path + "/../../secret", "/00000000-0000-4000-8000-000000000000"):
    assert req("GET", bad)[0] == 404, bad

files = set(os.listdir(f"{d}/data")) - {"upload.tmp"}
assert req("POST", "/", b"x" * (artifactory.MAX_BODY + 1))[0] == 413
assert req("POST", "/", b"")[0] == 400
assert req("POST", "/", page, "text/plain")[0] == 415
assert req("POST", path, page)[0] == 404
assert req("PUT", "/", page, key=key)[0] == 403
assert req("PUT", path + ".key", page, key=key)[0] == 403
assert req("PUT", path, b"x" * (artifactory.MAX_BODY + 1), key=key)[0] == 413
assert req("PUT", path, b"", key=key)[0] == 400
assert req("PUT", path, page, "text/plain", key=key)[0] == 415
artifactory.MAX_TOTAL = artifactory.used()
assert req("POST", "/", page)[0] == 507
assert req("PUT", path, b"x" * 4097, key=key)[0] == 507
assert req("PUT", path, page, key=key)[0] == 200  # full, but it takes no more room than the old one
assert req("GET", path)[2] == page
assert set(os.listdir(f"{d}/data")) == files  # none of the refused ones left a file
artifactory.MAX_TOTAL += artifactory.MAX_BODY + 4096  # the page and its key
assert req("POST", "/", b"x" * artifactory.MAX_BODY)[0] == 201  # exactly at the limit
print("ok")
