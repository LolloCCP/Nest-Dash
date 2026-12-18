"""Run: python test_hub.py"""
import json, os, tempfile, threading, urllib.error, urllib.request

import dashboard, hub

hub.d = dashboard
threading.Thread(target=hub.loop.run_forever, daemon=True).start()
server = hub.ThreadingHTTPServer(("127.0.0.1", 0), hub.Page)
threading.Thread(target=server.serve_forever, daemon=True).start()


def ask(path, method="GET", body=None):
    try:
        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{server.server_port}{path}", body, method=method)) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


for path, method in (("/", "GET"), ("/state", "GET"), ("/press/2", "POST"), ("/launch/x", "POST")):  # we are not the Hub
    assert ask(path, method)[0] == 403
assert not hub.showing()

dashboard.HUB_IP = "127.0.0.1"
assert b"<title>" in ask("/")[1]
status, body = ask("/state")
keys = {"media", "notifs", "apps", "version", "settings", "claude", "stats", "net", "server", "host", "ports", "latency", "weather"}
assert status == 200 and set(json.loads(body)) == keys
assert hub.showing()
assert json.loads(ask("/pc")[1])["disks"]
assert ask("/press/4", "POST")[0] == ask("/dismiss/x", "POST")[0] == ask("/hub.py")[0] == 404

started = []
hub.os.startfile = started.append
with tempfile.TemporaryDirectory() as hub.APPS:
    path = os.path.join(hub.APPS, "My app.url")
    open(path, "w").close()
    assert ask("/launch/My%20app", "POST")[0] == 200
    for name in ("Other", "..%2Fapps%2FMy%20app", ""):
        assert ask("/launch/" + name, "POST")[0] == 404
assert started == [path]

with tempfile.TemporaryDirectory() as folder:
    hub.SETTINGS = os.path.join(folder, "settings.json")
    assert hub.read_settings() == {} and hub.away_minutes() == 10
    assert ask("/settings", "POST", b'{"away": 30}')[0] == 200 and hub.away_minutes() == 30
    assert ask("/settings", "POST", b"[]")[0] == ask("/settings", "POST", b"{oops")[0] == 400
    assert ask("/settings", "POST", b" " * 10001)[0] == 413
    assert hub.read_settings() == {"away": 30}  # bad requests change nothing

real_run = hub.subprocess.run
dashboard.HUB_MAC = mac = "7c-d9-5c-00-00-01"
hub.subprocess.run = lambda *a, **k: type("R", (), {"stdout": f"  192.168.137.42        {mac}     static\n"})
hub.find_hub()
assert dashboard.HUB_IP == "192.168.137.42"
hub.subprocess.run = lambda *a, **k: type("R", (), {"stdout": ""})
hub.find_hub()
assert dashboard.HUB_IP == "192.168.137.42"  # Hub not seen: keep the last address
hub.subprocess.run = real_run
print("ok")
