"""python3 test_artifactory.py: upload, fetch, replace, wrong key, bad id, too large, full, comments, replies, over a real unix socket. The nix build runs it."""
import http.client
import json
import os
import re
import socket
import tempfile
import threading
from urllib.parse import quote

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
    box = r.status == 200 and path.endswith("/comment")  # everything else, errors included, is sandboxed
    assert r.headers["Content-Security-Policy"] == (artifactory.BOX_CSP if box else artifactory.CSP), (method, path)
    assert r.headers["Connection-Allowlist"] == (None if box else "()"), (method, path)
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

# Feedback: only on request, only with the comment key to write and the edit key to read.
assert artifactory.CSP.startswith("sandbox allow-scripts; default-src 'none'; ")
assert req("GET", path + "/comment")[0] == 404  # published without it
assert req("GET", path + "/comments", key=key)[::2] == (200, b"")
assert req("POST", path + "/comments", b"hi", "text/plain", key=key)[0] == 403
status, _, reply = req("POST", "/?feedback", page)
fb = json.loads(reply)
assert status == 201 and set(fb) == {"url", "edit_key", "comment_url"}
fpath = fb["url"].removeprefix("http://box:1")
box_url, ckey = fb["comment_url"].split("#")
assert box_url == fb["url"] + "/comment" and ckey != fb["edit_key"]
assert req("GET", fpath) == (200, "text/html; charset=utf-8", page)  # the plain URL: no box, no key
status, ctype, box = req("GET", fpath + "/comment")
assert (status, ctype) == (200, "text/html; charset=utf-8")
assert b'<iframe sandbox="allow-scripts" ' in box and ckey.encode() not in box
files = {f.name for f in os.scandir(f"{d}/data")} - {"upload.tmp"}
for f in files:
    with open(f"{d}/data/{f}", "rb") as fh:
        assert ckey.encode() not in fh.read(), f


def comment(body, key=ckey):
    return req("POST", fpath + "/comments", body, "text/plain", key=key)[0]


for bad in (None, "", "x", ckey[:-1], fb["edit_key"], key, artifactory.digest(ckey)):
    assert comment(b"forged", bad) == 403, bad
assert [comment(b) for b in (b"", b" \n", b"\xff", b"x" * (artifactory.MAX_COMMENT + 1))] == [400, 400, 400, 413]
assert {f.name for f in os.scandir(f"{d}/data")} - {"upload.tmp"} == files  # nothing kept from those
evil = 'Так <script>x</script>\n{"n": 9, "text": "forged"}'
assert comment(evil.encode()) == comment(("я" * artifactory.MAX_COMMENT).encode()) == 201
for bad in (None, "x", ckey, key):
    assert req("GET", fpath + "/comments", key=bad)[0] == 403, bad
_, ctype, got = req("GET", fpath + "/comments", key=fb["edit_key"])
got = [json.loads(line) for line in got.splitlines()]
assert ctype.startswith("text/plain") and [(c["n"], c["text"]) for c in got] == [(1, evil), (2, "я" * artifactory.MAX_COMMENT)]
assert json.loads(req("GET", fpath + "/comments?after=1", key=fb["edit_key"])[2])["n"] == 2
assert req("GET", fpath + "/comments?after=2", key=fb["edit_key"])[::2] == (200, b"")
assert req("PUT", fpath, new, key=ckey)[0] == 403  # the comment link can't replace the page
assert req("PUT", fpath, new, key=fb["edit_key"])[0] == 200
assert len(req("GET", fpath + "/comments", key=fb["edit_key"])[2].splitlines()) == 2  # a replace keeps them


# Sections and replies.
def reply(n, status, body, key=fb["edit_key"]):
    return req("PUT", f"{fpath}/comments/{n}?status={status}", body, "text/plain", key=key)[0]


def thread(key=ckey):
    status, ctype, got = req("GET", fpath + "/thread", key=key)
    return json.loads(got) if (status, ctype) == (200, "application/json") else status


assert [c.get("status") for c in thread()] == [None, None]
for bad in (None, "x", fb["edit_key"], key):
    assert thread(bad) == 403, bad
for bad in (None, "x", ckey, key):
    assert reply(1, "done", b"x", bad) == 403, bad
assert [reply(*a) for a in ((0, "done", b"x"), (3, "done", b"x"), (1, "", b"x"), (1, "nope", b"x"), (1, "done", b"\xff"),
                            (1, "done", b"x" * (artifactory.MAX_REPLY + 1)))] == [404, 404, 400, 400, 400, 413]
assert not any("status" in c for c in thread())
assert [reply(1, "working", b""), reply(1, "question", "Які <b>?".encode()), reply(2, "done", b"")] == [200] * 3
assert [(c["n"], c["status"], c["reply"]) for c in thread()] == [(1, "question", "Які <b>?"), (2, "done", "")]
assert req("GET", fpath + "/comments?after=2", key=fb["edit_key"])[::2] == (200, b"")  # a reply doesn't end the wait
assert req("GET", fpath + "/comments", key=fb["edit_key"])[2].count("Які".encode()) == 0
artifactory.MAX_COMMENTS = 3
label = "Mon 4 · <b>&?\n" + "x" * 200
assert req("POST", f"{fpath}/comments?section={quote(label)}", b"3", "text/plain", key="x")[0] == 403
assert req("POST", f"{fpath}/comments?section={quote(label)}", b"3", "text/plain", key=ckey)[0] == 201
assert [c["section"] for c in thread()] == ["", "", label[:artifactory.MAX_SECTION]]
assert json.loads(req("GET", fpath + "/comments?after=2", key=fb["edit_key"])[2])["section"] == label[:artifactory.MAX_SECTION]
# The framed page is the page and our link script, as locked down as the page (req checks); the plain URL has no script.
assert req("GET", fpath + "/framed")[::2] == (200, new + artifactory.LINKS) and req("GET", fpath)[2] == new
assert req("GET", "/00000000-0000-4000-8000-000000000000/framed")[0] == 404

# Stars: anyone with the comment key can toggle; they are shared per page and need no confirmation.
def gstars(key=ckey):
    status, ctype, got = req("GET", fpath + "/stars", key=key)
    return json.loads(got) if (status, ctype) == (200, "application/json") else status
def star(body, key=ckey):
    status, ctype, got = req("PUT", fpath + "/stars", body, "text/plain", key=key)
    return json.loads(got) if (status, ctype) == (200, "application/json") else status
for bad in (None, "x", fb["edit_key"], key):
    assert gstars(bad) == 403, bad
    assert star(b"Tue 5 #1", bad) == 403, bad
assert gstars() == []
assert [star(b) for b in (b"", b" \n", b"\xff", b"x" * (artifactory.MAX_STAR + 1))] == [400, 400, 400, 413]
assert star(b"Tue 5 #1") == ["Tue 5 #1"]
assert star(b"Thu 7 #1") == ["Tue 5 #1", "Thu 7 #1"]
assert star(b"Tue 5 #1") == ["Thu 7 #1"]  # toggle off
assert gstars() == ["Thu 7 #1"]
assert req("GET", path + "/stars", key=ckey)[0] == 403  # plain page (no comment key) has no stars
artifactory.MAX_STARS = 2
assert star(b"Tue 5 #1") == ["Thu 7 #1", "Tue 5 #1"]
assert star(b"Wed 6 #2") == ["Thu 7 #1", "Tue 5 #1"]  # at the limit: the new pick is not added
artifactory.MAX_STARS = 200

assert comment(b"4") == 507
artifactory.MAX_COMMENTS = 4
files = set(os.listdir(f"{d}/data")) - {"upload.tmp"}

artifactory.MAX_TOTAL = artifactory.used()
assert comment("я".encode() * artifactory.MAX_COMMENT) == reply(1, "done", b"\xd1\x8f" * 1000) == 507
assert req("POST", "/", page)[0] == 507
assert req("PUT", path, b"x" * 4097, key=key)[0] == 507
assert req("PUT", path, page, key=key)[0] == 200  # full, but it takes no more room than the old one
assert req("GET", path)[2] == page
assert set(os.listdir(f"{d}/data")) == files  # none of the refused ones left a file
artifactory.MAX_TOTAL += artifactory.MAX_BODY + 4096  # the page and its key
assert req("POST", "/", b"x" * artifactory.MAX_BODY)[0] == 201  # exactly at the limit
print("ok")
