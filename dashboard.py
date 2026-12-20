"""Nest-Dash: a live dashboard for your PC on a Google Nest Hub. This file reads the data, hub.py serves and casts the page.

Run: python dashboard.py, after copying config.example.json to config.json and filling it in.
Claude Code hooks (claude_hook.py, optional) reach this over http://127.0.0.1:8765.
"""
import asyncio, base64, json, os, socket, subprocess, sys, threading, time
import urllib.parse, urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

from winrt.windows.ui.notifications import NotificationKinds, KnownNotificationBindings
from winrt.windows.ui.notifications.management import UserNotificationListener, UserNotificationListenerAccessStatus

import hub, phone

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config.json")
with open(CONFIG if os.path.exists(CONFIG) else os.path.join(HERE, "config.example.json"), encoding="utf-8") as f:
    config = json.load(f)
HUB_IP = config["hub_ip"]  # only this address may open the page
HUB_MAC = config.get("hub_mac", "").lower().replace(":", "-")  # if set, hub.py follows the Hub to a new address
HOTSPOT = config.get("hotspot", False)  # the Hub is on this PC's mobile hotspot: hub.py keeps it on
CITY = config.get("city")
SERVER_HOST = config.get("server_host", "")
SERVICES = [tuple(s) for s in config.get("services", [])]  # (name, TCP port) on SERVER_HOST

HOOK_PORT = 8765
SERVER_EVERY = 10  # seconds between checks, only while the page is on screen
FAILS_TO_DOWN = 2  # one lost packet is not an outage
WEATHER_EVERY = 15 * 60  # seconds between forecast refreshes
PING_HOST = ("1.1.1.1", 443)  # TCP connect time stands in for ping (no admin rights or ping.exe parsing)
WMO = ((0, "Clear"), (1, "Mostly clear"), (2, "Partly cloudy"), (3, "Overcast"), (48, "Fog"), (57, "Drizzle"),
       (67, "Rain"), (77, "Snow"), (82, "Showers"), (86, "Snow showers"), (99, "Thunderstorm"))  # weather code upper bounds
# shortcut: browser media counts as video (Brave reports videos as Music), add apps here if needed
VIDEO_APPS = ("brave", "chrome", "msedge", "firefox", "opera")
SEEK = 10  # seconds per prev/next press on a video

lock = threading.RLock()
claude = {"status": "No activity yet", "project": "", "prompt": "", "start": None, "end": None, "tools": 0, "log": []}
stats = None  # (cpu %, gpu %, vram used, vram total, ram used, ram total, net in/s, net out/s), bytes
net = {"ip": "", "ping": None}  # ping in ms, None = offline
weather = None  # (place, temp, WMO code, [(date, min, max, rain %) for 7 days from today])
forecast = None  # Open-Meteo's whole reply, hourly part cut to the next 24 hours
server = None  # ([(service, state)], [])
latency = {}  # service -> ms

STATS_PS = r"""
$vt = (Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}\0*' -EA 0 |
       % { $_.'HardwareInformation.qwMemorySize' } | measure -Maximum).Maximum
$rt = (Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory
$parent = Get-Process -Id PARENT_PID
while (-not $parent.HasExited) {  # writes to a closed pipe don't fail in .NET, so watch the dashboard itself
  $s = (Get-Counter '\Processor(_Total)\% Processor Time', '\Memory\Available Bytes',
        '\GPU Engine(*engtype_3D)\Utilization Percentage', '\GPU Adapter Memory(*)\Dedicated Usage',
        '\Network Interface(*)\Bytes Received/sec', '\Network Interface(*)\Bytes Sent/sec' -EA 0).CounterSamples
  # busiest adapter, not the sum: a virtual switch would count the same traffic twice
  $rx = ($s | ? Path -like '*bytes received/sec' | measure CookedValue -Maximum).Maximum
  $tx = ($s | ? Path -like '*bytes sent/sec' | measure CookedValue -Maximum).Maximum
  $mem = $s | ? Path -like '*dedicated usage' | sort CookedValue | select -Last 1
  $luid = ($mem.InstanceName -split '_phys')[0]
  $gpu = ($s | ? { $_.Path -like '*engtype_3d*' -and $_.InstanceName -like "*$luid*" } | measure CookedValue -Sum).Sum
  $cpu = ($s | ? Path -like '*processor time').CookedValue
  $avail = ($s | ? Path -like '*available bytes').CookedValue
  [Console]::Out.WriteLine("$([int]$cpu) $([int]$gpu) $([long]$mem.CookedValue) $([long]$vt) $([long]($rt - $avail)) $([long]$rt) $([long]$rx) $([long]$tx)")
  [Console]::Out.Flush()
}
"""


def read_stats():
    """Windows performance counters via one long-lived PowerShell: no extra packages, works for AMD and NVIDIA."""
    global stats
    ps = subprocess.Popen(["powershell", "-NoProfile", "-EncodedCommand", base64.b64encode(STATS_PS.replace("PARENT_PID", str(os.getpid())).encode("utf-16-le"))],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
    for line in ps.stdout:
        try:
            stats = tuple(map(int, line.split()))
        except ValueError:
            pass


def read_net():
    while True:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:  # sends nothing: just picks the outgoing adapter
                s.connect(PING_HOST)
                net["ip"] = s.getsockname()[0]
            t = time.perf_counter()
            socket.create_connection(PING_HOST, 2).close()
            net["ping"] = (time.perf_counter() - t) * 1000
        except OSError:
            net["ping"] = None
        time.sleep(5)


def read_weather():
    global weather, forecast
    get = lambda url: json.load(urllib.request.urlopen(url, timeout=10))
    place = None
    while True:
        try:
            if not place:
                place = get("https://geocoding-api.open-meteo.com/v1/search?count=1&name=" + urllib.parse.quote(CITY))["results"][0]
            w = get(f"https://api.open-meteo.com/v1/forecast?latitude={place['latitude']}&longitude={place['longitude']}"
                    "&current=temperature_2m,weather_code,apparent_temperature,relative_humidity_2m,wind_speed_10m&timezone=auto&forecast_days=7"
                    "&hourly=temperature_2m,precipitation_probability,weather_code"
                    "&daily=temperature_2m_min,temperature_2m_max,precipitation_probability_max,weather_code,sunrise,sunset")
            d = w["daily"]
            weather = (place["name"], w["current"]["temperature_2m"], w["current"]["weather_code"],
                       list(zip(d["time"], d["temperature_2m_min"], d["temperature_2m_max"], d["precipitation_probability_max"])))
            hour = w["hourly"]["time"].index(w["current"]["time"][:13] + ":00")
            w["hourly"] = {k: v[hour:hour + 24] for k, v in w["hourly"].items()}
            forecast = w
        except (OSError, KeyError, IndexError, ValueError) as e:  # offline or unknown city: keep the last forecast
            print(time.strftime("%H:%M:%S"), "weather:", repr(e))
        time.sleep(WEATHER_EVERY)


def check_services(seen):
    """One round of checks; `seen` carries the fails and down times between rounds."""
    global server
    rows = []
    for name, port in SERVICES:
        state, t = "UP", time.perf_counter()
        try:
            socket.create_connection((SERVER_HOST, port), 1).close()
            latency[name] = (time.perf_counter() - t) * 1000
            seen[name] = 0
        except OSError:
            seen[name] = seen.get(name, 0) + 1
            if seen[name] == FAILS_TO_DOWN:
                seen[name, "down"] = time.time()
            state = f"DOWN {int(time.time() - seen[name, 'down']) // 60}m" if seen[name] >= FAILS_TO_DOWN else "..."
        rows.append((name, state))
    server = rows or [("No services set", "")], []


def read_services():
    seen = {}
    while True:
        if hub.showing():
            check_services(seen)
            time.sleep(SERVER_EVERY)
        else:
            time.sleep(1)


def describe(inp):
    inp = inp or {}
    return inp.get("command") or inp.get("file_path") or inp.get("url") or inp.get("pattern") or json.dumps(inp)


class Hooks(BaseHTTPRequestHandler):
    """Claude Code events, from this PC only."""

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        ev, now = data.get("hook_event_name"), time.time()
        with lock:
            claude["project"] = os.path.basename(data.get("cwd", ""))
            if ev == "UserPromptSubmit":
                claude.update(prompt=data.get("prompt", ""), start=now, end=None, tools=0, status="Thinking...")
            elif ev == "PreToolUse":
                claude["tools"] += 1
                claude["status"] = f"{data.get('tool_name')}: {describe(data.get('tool_input'))}"
                claude["log"] = [(now, claude["status"][:200]), *claude["log"]][:30]
            elif ev == "Notification":
                claude["status"] = data.get("message") or claude["status"]
            elif ev == "Stop":
                claude.update(status="", end=now)  # "" = the page shows how long ago it finished
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


class HookServer(ThreadingHTTPServer):
    allow_reuse_address = False  # on Windows reuse would let a second copy of the dashboard start


async def read_media(manager):
    try:
        s = manager.get_current_session()
        if not s:
            return None
        p = await s.try_get_media_properties_async()
        status = {4: "Playing", 5: "Paused"}.get(int(s.get_playback_info().playback_status), "Stopped")
        tl = s.get_timeline_properties()
        pos, end = tl.position.total_seconds(), tl.end_time.total_seconds()
        if status == "Playing":  # players only report the position now and then
            pos += (datetime.now(timezone.utc) - tl.last_updated_time).total_seconds()
        return s, p.title, p.artist, status, min(max(pos, 0), end), end
    except OSError:  # player closed mid-read
        return None


async def read_notifications(listener):
    out = []
    try:
        for n in await listener.get_notifications_async(NotificationKinds.TOAST):
            if n.app_info.app_user_model_id == "kdeconnect.daemon":  # gone within a moment: phone.py has them
                continue
            b = n.notification.visual.get_binding(KnownNotificationBindings.toast_generic)
            texts = [t.text for t in b.get_text_elements()] if b else []
            out.append((n.id, n.app_info.display_info.display_name, texts,
                        "yourphone" in n.app_info.app_user_model_id.lower(), n.creation_time.timestamp()))  # Phone Link's package, any UI language
    except OSError:
        pass
    return sorted(out[::-1] + phone.read(), key=lambda n: n[4], reverse=True)  # newest first


def is_video(s):
    return any(a in s.source_app_user_model_id.lower() for a in VIDEO_APPS)


async def media_button(media, b):
    """b: 1 previous, 2 play / pause, 3 next; on a video 1 and 3 seek. Returns media with the new position."""
    s, pos, end = media[0], media[4], media[5]
    if b != 2 and is_video(s):
        pos = min(max(pos + (SEEK if b == 3 else -SEEK), 0), end)
        await s.try_change_playback_position_async(int(pos * 10**7))
        return (*media[:4], pos, end)
    await (s.try_skip_previous_async, s.try_toggle_play_pause_async, s.try_skip_next_async)[b - 1]()
    return media


async def ask_notification_access():
    if await UserNotificationListener.current.request_access_async() != UserNotificationListenerAccessStatus.ALLOWED:
        print("Notifications are off: allow them in Windows Settings > Privacy & security > Notifications")


if __name__ == "__main__":
    if sys.executable.lower().endswith("pythonw.exe"):  # no window: log to a file instead
        sys.stdout = sys.stderr = open(os.path.join(HERE, "dashboard.log"), "a", buffering=1, encoding="utf-8")
    if not os.path.exists(CONFIG):
        sys.exit("Copy config.example.json to config.json and fill it in first.")
    try:
        hooks = HookServer(("127.0.0.1", HOOK_PORT), Hooks)
    except OSError:
        sys.exit(f"Port {HOOK_PORT} is taken: the dashboard is probably running already.")
    asyncio.run(ask_notification_access())
    for target in (read_stats, read_net, read_services, *([read_weather] if CITY else [])):
        threading.Thread(target=target, daemon=True).start()
    hub.start(sys.modules[__name__])
    print("Dashboard running. Ctrl+C to stop.")
    try:
        hooks.serve_forever()
    except KeyboardInterrupt:
        pass
