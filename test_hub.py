"""Run: python test_hub.py"""
import asyncio, json, os, tempfile, threading, time, types, urllib.error, urllib.request, winreg

import numpy

from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

import dashboard, hub, phone, temps

hub.d = dashboard
for loop in (hub.loop, hub.streams):
    threading.Thread(target=loop.run_forever, daemon=True).start()
server = hub.ThreadingHTTPServer(("127.0.0.1", 0), hub.Page)
threading.Thread(target=server.serve_forever, daemon=True).start()


def ask(path, method="GET", body=None):
    try:
        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{server.server_port}{path}", body, method=method)) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


for path, method in (("/", "GET"), ("/state", "GET"), ("/screen", "POST"), ("/sound", "POST"), ("/press/2", "POST"), ("/launch/x", "POST")):  # we are not the Hub
    assert ask(path, method)[0] == 403
assert not hub.showing()

dashboard.HUB_IP = "127.0.0.1"
assert b"<title>" in ask("/")[1]
status, body = ask("/state")
keys = {"media", "notifs", "apps", "version", "settings", "macro", "claude", "stats", "temps", "net", "server", "host", "ports", "latency", "weather"}
assert status == 200 and set(json.loads(body)) == keys
assert hub.showing()
assert json.loads(ask("/pc")[1])["disks"]
assert ask("/screen", "POST", b"not an offer")[0] == 400


attached = []
real_sync, hub.sync_monitor = hub.sync_monitor, lambda: attached.append(bool(hub.viewer))  # leaves the real monitors alone
game = [True, False]
real_fullscreen, hub.fullscreen_app = hub.fullscreen_app, lambda: game.pop(0)


async def receive(kind, path, codec):
    """Connect like the page does and receive real frames."""
    peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    peer.addTransceiver(kind, direction="recvonly")
    await peer.setLocalDescription(await peer.createOffer())
    status, answer = await asyncio.to_thread(ask, path, "POST", peer.localDescription.sdp.encode())
    assert status == 200 and codec in answer
    await peer.setRemoteDescription(RTCSessionDescription(answer.decode(), "answer"))
    return peer, [await asyncio.wait_for(peer.getReceivers()[0].track.recv(), 10) for _ in range(5)]


async def watch():
    """Needs an unlocked PC."""
    peer, frames = await receive("video", "/screen", b"H264")
    assert frames[0].width <= 1024 and frames[0].height <= 600 and frames[-1].pts > frames[0].pts
    assert attached == [True]
    await peer.close()
    await asyncio.sleep(4)
    assert attached == [True]  # a game is full screen: the monitor stays
    await asyncio.sleep(2)
    assert attached == [True, False]

asyncio.run(watch())


class Output:
    """Stands in for a Windows output playing a tone."""
    isloopback, name, closed = True, "Nest Hub (test)", threading.Event()
    recorder = lambda self, *a, **k: self
    __enter__ = lambda self: self
    __exit__ = lambda self, *a: self.closed.set()

    def record(self, count):
        time.sleep(count / 48000)
        return numpy.repeat(numpy.sin(numpy.arange(count) / 10)[:, None], 2, axis=1).astype("float32")


async def hear():
    peer, frames = await receive("audio", "/sound", b"opus")
    assert abs(frames[-1].to_ndarray()).max() > 1000
    await peer.close()
    assert await asyncio.to_thread(Output.closed.wait, 10)  # stops recording when the page is gone

hub.soundcard.all_microphones = lambda include_loopback: [Output()]
asyncio.run(hear())
hub.soundcard.all_microphones = lambda include_loopback: []
assert ask("/sound", "POST", b"")[0] == 400  # this PC has no such output


def no_screen(self, monitor):
    raise hub.mss.ScreenShotError("locked")


def spilled(self, monitor):
    """A dark screen whose first column belongs to a white window on the next monitor."""
    return type("Shot", (), {"size": (1024, 600), "bgra": (b"\xff" * 4 + bytes(4 * 1023)) * 600})


real_grab, hub.mss.MSS.grab = hub.mss.MSS.grab, spilled
assert max(hub.screen().to_image().crop((0, 0, 1, 600)).convert("L").tobytes()[-1:]) < 10
hub.mss.MSS.grab = no_screen
assert hub.screen().width == 1024  # black instead of an error
hub.mss.MSS.grab = real_grab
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
    assert ask("/settings", "POST", b" " * 50001)[0] == 413
    assert hub.read_settings() == {"away": 30}  # bad requests change nothing

sent = []
real_send, hub.send_key = hub.send_key, lambda *a: sent.append(a)
macro = lambda steps: ask("/macro", "POST", json.dumps(steps).encode())[0]
assert macro([["keys", [17, 37]], ["wait", 1], ["text", "\u00e8"]]) == 200
assert [(code, flags) for code, _, flags in sent] == [(17, 0), (37, 1), (37, 3), (17, 2), (0, 4), (0, 6)] and sent[-1][1] == 0xe8
sent.clear()
for bad in ({}, 1, [1], [["keys", []]], [["keys", [3]]], [["keys", ["A"]]], [["wait", 10001]], [["wait", True]], [["text", "a"], ["run", "x"]]):
    assert macro(bad) == 400 and not sent
with hub.macro_lock:  # takes 3 s
    assert macro([["text", "a"]]) == 409 and not sent


def refuse_second(code, scan, flags):
    sent.append((code, flags))
    if len(sent) == 2:
        raise OSError


hub.send_key = refuse_second
assert macro([["keys", [17, 67]]]) == 503 and sent[-1] == (17, 2)  # Ctrl is not left held down
hub.send_key = lambda *a: sent.append(a)
clicks = []
real_mouse, hub.send_mouse = hub.send_mouse, lambda *a: clicks.append(a)
assert macro([["keys", [1]], ["keys", [257]]]) == 200 and clicks == [(2, 0), (4, 0), (2048, -120, 0, 0)]
assert macro([["keys", [3]]]) == macro([["keys", [262]]]) == 400


def repeat(mode, steps):
    assert ask("/macro/" + mode, "POST", json.dumps(steps).encode())[0] == 200


def still(list_):
    time.sleep(0.2)  # the step under way ends
    before = len(list_)
    time.sleep(0.3)
    return len(list_) == before


click, slow = [["keys", [1]]], [["keys", [2]], ["wait", 10000]]
ask("/state")
repeat("toggle", click)
time.sleep(0.5)
assert len(clicks) > 6 and json.loads(ask("/state")[1])["macro"] == click
sent.clear()
assert macro([["keys", [65]]]) == 200 and len(sent) == 2 and not still(clicks)  # others still work, in between
repeat("toggle", click)
assert still(clicks) and json.loads(ask("/state")[1])["macro"] is None
repeat("toggle", slow)
time.sleep(0.2)
repeat("toggle", slow)  # stops in the middle of a wait
time.sleep(0.2)
assert not hub.macro_lock.locked()
repeat("toggle", click)
hub.last_seen -= 60  # the page is gone
assert still(clicks) and hub.repeating is None
repeat("hold", click)
time.sleep(1.5)
assert ask("/macro/beat", "POST")[0] == 200
time.sleep(1)
assert not still(clicks)
time.sleep(1)
assert still(clicks) and hub.repeating is None  # no beat for 2 s
repeat("hold", click)
assert ask("/macro/stop", "POST")[0] == 200 and still(clicks)
assert ask("/macro/x", "POST")[0] == 404
hub.send_key, hub.send_mouse = real_send, real_mouse

real_run = hub.subprocess.run
dashboard.HUB_MAC = mac = "7c-d9-5c-00-00-01"
hub.subprocess.run = lambda *a, **k: type("R", (), {"stdout": f"  192.168.137.42        {mac}     static\n"})
hub.find_hub()
assert dashboard.HUB_IP == "192.168.137.42"
hub.subprocess.run = lambda *a, **k: type("R", (), {"stdout": ""})
hub.find_hub()
assert dashboard.HUB_IP == "192.168.137.42"  # Hub not seen: keep the last address
hub.subprocess.run = real_run


class Cast:
    """Stands in for the Hub."""
    def __init__(self, volume):
        self.status, self.set = types.SimpleNamespace(volume_level=volume), []
    wait = disconnect = lambda self, *a: None
    set_volume = lambda self, v: self.set.append(v)


hub.CHIME_TIME = 0.1
dashboard.HUB_IP = "127.0.0.1"
real_connect = hub.connect
for before, now, calls in ((0.2, 0.5, [0.5, 0.2]), (0.9, 0.9, [])):  # never turned down
    cast = Cast(before)
    hub.connect = lambda: cast
    assert json.loads(ask("/chime/medium", "POST")[1]) == [before, now, 0.5]
    assert json.loads(ask("/chime/medium", "POST")[1]) is None  # one is ringing
    while hub.chime_lock.locked():
        time.sleep(0.01)
    assert cast.set == calls


def unreachable():
    raise OSError
hub.connect = unreachable
assert ask("/chime/low", "POST")[0] == ask("/chime/low", "POST")[0] == 503  # the second is not blocked by the first
assert ask("/chime/x", "POST")[0] == 404
hub.connect = real_connect

note = {"internalId": "a", "appName": "Chat", "title": "Ann", "text": "<b>Bob</b><br/>1 &lt; 2", "ticker": "", "isConversation": 1}
first, again = phone.item("/x", note), phone.item("/x", note)
assert first == again and first[1:4] == ("Chat", ["Ann", "Bob\n1 < 2"], True) and first[0] >= phone.FIRST_ID
assert phone.item("/x", {**note, "text": "new"})[0] != first[0]
assert phone.item("/x", {**note, "isConversation": 0, "text": "a <b> c"})[2][1] == "a <b> c"
asked = []
phone.call, phone.bus = lambda *a: asked.append(a), phone.bus or 1
assert ask(f"/dismiss/{first[0]}", "POST")[0] == 200 and asked == [("/x", phone.PLUGIN + ".notification", "dismiss")]
temps.CPU_KEY = winreg.HKEY_CURRENT_USER, r"Software\HubCpuTempTest"
assert temps.cpu() is None  # not installed
with winreg.CreateKey(*temps.CPU_KEY) as key:
    for age, shown in ((0, 61), (60, None)):  # stopped: no old number
        winreg.SetValueEx(key, "Celsius", 0, winreg.REG_DWORD, 61)
        winreg.SetValueEx(key, "Time", 0, winreg.REG_QWORD, int(time.time()) - age)
        assert temps.cpu() == shown
winreg.DeleteKey(*temps.CPU_KEY)
print("ok")
