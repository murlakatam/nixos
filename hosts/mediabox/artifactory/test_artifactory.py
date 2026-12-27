"""python3 test_artifactory.py: upload, fetch, bad id, too large, full, over a real unix socket. The nix build runs it."""
import http.client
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


def req(method, path, body=None, ctype="text/html"):
    c = http.client.HTTPConnection("box")
    c.sock = socket.socket(socket.AF_UNIX)
    c.sock.connect(artifactory.SOCKET)
    c.request(method, path, body, {"Content-Type": ctype} if body is not None else {})
    r = c.getresponse()
    assert r.headers["Content-Security-Policy"] == artifactory.CSP, (method, path)
    assert r.headers["Connection-Allowlist"] == "()", (method, path)
    assert r.headers["X-Content-Type-Options"] == "nosniff", (method, path)
    return r.status, r.headers["Content-Type"], r.read()


page = "<h1>Прывітанне</h1><script>1</script>".encode()
status, _, url = req("POST", "/", page)
assert status == 201
path = re.fullmatch(rb"http://box:1(/[0-9a-f-]{36})\n", url).group(1).decode()
assert req("GET", path) == (200, "text/html; charset=utf-8", page)
assert req("HEAD", path)[::2] == (200, b"")
assert req("POST", "/", page)[2] != url

open(f"{d}/secret", "w").close()
open(f"{d}/data/upload.tmp", "w").close()
for bad in ("/", "/x", "/upload.tmp", "/../secret", "/..%2fsecret", path + "/", path + "?a", path + "%0a", path.upper(),
            path + "/../../secret", "/00000000-0000-4000-8000-000000000000"):
    assert req("GET", bad)[0] == 404, bad

n = len(os.listdir(f"{d}/data"))
assert req("POST", "/", b"x" * (artifactory.MAX_BODY + 1))[0] == 413
assert req("POST", "/", b"")[0] == 400
assert req("POST", "/", page, "text/plain")[0] == 415
assert req("POST", path, page)[0] == 404
artifactory.MAX_TOTAL = artifactory.used()
assert req("POST", "/", page)[0] == 507
assert len(os.listdir(f"{d}/data")) == n  # none of the refused ones left a file
artifactory.MAX_TOTAL += artifactory.MAX_BODY
assert req("POST", "/", b"x" * artifactory.MAX_BODY)[0] == 201  # exactly at the limit
print("ok")
