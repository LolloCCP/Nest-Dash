"""Google Nest Hub screen for dashboard.py: serves hub.html and the live data to the Hub, and keeps the page cast to it.

Anything else playing on the Hub (YouTube, music) is left alone; the page comes back when the Hub is idle again,
or when the other app has stayed paused as long as the "away" setting.
The launcher shows every shortcut in the apps folder: add or delete files there to change it.
Claude requests are shown but cannot be answered here, for safety.
"""
import asyncio, ctypes, json, os, socket, subprocess, tempfile, threading, time, zlib
from urllib.parse import unquote
from ctypes import wintypes
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import psutil, pychromecast
from pychromecast.controllers.dashcast import DashCastController
from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as MediaManager
from winrt.windows.networking.connectivity import NetworkInformation
from winrt.windows.networking.networkoperators import (NetworkOperatorTetheringManager, TetheringOperationalState,
                                                      TetheringOperationStatus)
from winrt.windows.storage.streams import Buffer, InputStreamOptions
from winrt.windows.ui.notifications.management import UserNotificationListener

HUB_PORT = 8766
CHECK_EVERY = 20  # seconds between checks that the page is still up
DASHCAST = "84912283"
IDLE_APPS = (None, "E8C28D3C", DASHCAST)  # nothing, the clock / photos, our own page
HERE = os.path.dirname(os.path.abspath(__file__))
HTML, APPS = os.path.join(HERE, "hub.html"), os.path.join(HERE, "apps")
SETTINGS = os.path.join(HERE, "hub_settings.json")  # written by the settings page, which also knows the defaults

d = None  # the running dashboard module, set by start()
loop = asyncio.new_event_loop()  # all the media / notification calls for the Hub run here
last_seen = 0.0  # when the page last asked for data
away_until = 0.0
paused_since = 0.0  # since when another app on the Hub has been paused
wake = threading.Event()  # makes keep_cast check now
cover = b""  # picture of the current track
icons = {}  # app name: PNG, b"" if it has none
programs = {}  # app name: program it starts, without .exe
icons_lock = threading.Lock()
settings_lock = threading.Lock()


def read_settings():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            saved = json.load(f)
        return saved if isinstance(saved, dict) else {}
    except (OSError, ValueError):  # none yet
        return {}


def save_settings(body):
    if not isinstance(json.loads(body), dict):
        raise ValueError("settings must be an object")
    with settings_lock:
        with open(SETTINGS + ".tmp", "wb") as f:
            f.write(body)
        os.replace(SETTINGS + ".tmp", SETTINGS)  # a crash halfway keeps the old ones


def away_minutes():
    minutes = read_settings().get("away")
    return minutes if isinstance(minutes, int) and 1 <= minutes <= 240 else 10


def showing():
    return time.time() - last_seen < 15


def apps():
    """Name and path of each launcher entry. Only these can be started from the Hub."""
    if not os.path.isdir(APPS):
        return {}
    return {os.path.splitext(f)[0]: os.path.join(APPS, f) for f in sorted(os.listdir(APPS), key=str.lower) if f != "desktop.ini"}


def app_windows(program):
    """Taskbar windows of a program. By prefix, because Steam's window belongs to steamwebhelper.exe."""
    user32, found = ctypes.windll.user32, []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def check(hwnd, _):
        tool_window = user32.GetWindowLongW(hwnd, -20) & 0x80
        if user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd) and not user32.GetWindow(hwnd, 4) and not tool_window:
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            try:
                if psutil.Process(pid.value).name().lower().startswith(program):
                    found.append(hwnd)
            except psutil.Error:  # closed meanwhile
                pass
        return True

    user32.EnumWindows(check, 0)
    return found


def toggle_app(name, path):
    """Like a taskbar button: minimize an open app, bring back a minimized one, start a closed one."""
    icon(name)  # fills programs
    user32 = ctypes.windll.user32
    windows = app_windows(programs[name]) if programs.get(name) else []
    visible = [w for w in windows if not user32.IsIconic(w)]
    if not windows:
        os.startfile(path)
    for w in visible or windows:
        user32.ShowWindowAsync(w, 6 if visible else 9)  # minimize, restore
        if not visible:
            user32.SetForegroundWindow(w)


def pc_details():
    """For the PC page, asked for only while it is open: listing every process is not free."""
    use = {}
    for p in psutil.process_iter(["name", "cpu_percent", "memory_info"]):
        if p.pid and p.info["memory_info"]:
            cpu, ram = use.get(p.info["name"], (0, 0))
            use[p.info["name"]] = cpu + (p.info["cpu_percent"] or 0) / psutil.cpu_count(), ram + p.info["memory_info"].rss
    disks = []
    for part in psutil.disk_partitions():
        try:
            usage = psutil.disk_usage(part.mountpoint)
            disks.append((part.mountpoint[:2], usage.used, usage.total))
        except OSError:  # empty card reader
            pass
    top = sorted(use.items(), key=lambda x: (round(x[1][0]), x[1][1]), reverse=True)[:7]
    return {"top": [(name.removesuffix(".exe"), *u) for name, u in top], "disks": disks, "uptime": time.time() - psutil.boot_time()}


def sky(code):
    return next((text for top, text in d.WMO if code <= top), "?")


async def read_stream(stream):
    return bytes(await stream.read_async(Buffer(stream.size), stream.size, InputStreamOptions.NONE))


async def read_album(media):
    """Album title and cover picture."""
    try:
        p = await media[0].try_get_media_properties_async()
        return p.album_title, await read_stream(await p.thumbnail.open_read_async()) if p.thumbnail else b""
    except OSError:  # player closed or changed track mid-read
        return "", b""


def icon(name):
    with icons_lock:  # the page asks for all of them at once: the first request loads every icon
        if name not in icons:
            with tempfile.TemporaryDirectory() as out:
                subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", os.path.join(HERE, "icons.ps1"), APPS, out],
                               timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
                for app in apps():
                    png = os.path.join(out, app + ".png")
                    icons[app] = open(png, "rb").read() if os.path.exists(png) else b""
                    txt = os.path.join(out, app + ".txt")
                    programs[app] = open(txt, encoding="utf-8").read().lower() if os.path.exists(txt) else None
        return icons.get(name)


async def snapshot():
    global cover
    media = await d.read_media(await MediaManager.request_async())
    album, cover = await read_album(media) if media else ("", b"")
    notifs = await d.read_notifications(UserNotificationListener.current)
    with d.lock:
        c, now = dict(d.claude), time.time()
        waiting = None
    w = d.forecast
    weather = w and {"now": w["current"], "text": sky(w["current"]["weather_code"]), "place": d.weather[0],
                     "days": [(*day, sky(code)) for day, code in zip(d.weather[3], w["daily"]["weather_code"])],
                     "sun": (w["daily"]["sunrise"][0][-5:], w["daily"]["sunset"][0][-5:]),
                     "hours": [(t[-5:], temp, rain, sky(code)) for t, temp, rain, code in zip(*(w["hourly"][k] for k in (
                         "time", "temperature_2m", "precipitation_probability", "weather_code")))]}
    return {"media": media and {"title": media[1], "artist": media[2], "status": media[3], "pos": media[4], "end": media[5],
                                "video": d.is_video(media[0]), "album": album, "app": media[0].source_app_user_model_id,
                                "cover": cover and zlib.crc32(cover) or None},
            "notifs": [{"id": i, "app": app, "texts": texts, "time": t} for i, app, texts, _, t in notifs],
            "claude": {"project": c["project"], "prompt": c["prompt"], "status": c["status"], "tools": c["tools"], "log": c["log"], "waiting": waiting,
                       "took": c["start"] and (c["end"] or now) - c["start"], "ago": c["end"] and now - c["end"]},
            "apps": list(apps()), "version": os.path.getmtime(HTML), "settings": read_settings(), "stats": d.stats, "net": d.net, "server": d.server,
            "host": d.SERVER_HOST, "ports": d.SERVICES, "latency": d.latency,
            "weather": weather}


async def press(button):
    media = await d.read_media(await MediaManager.request_async())
    if media:
        await d.media_button(media, button)


async def dismiss(notification):
    UserNotificationListener.current.remove_notification(notification)


class Page(BaseHTTPRequestHandler):
    def reply(self, body=b"", kind="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        if self.client_address[0] != d.HUB_IP:  # notifications are private
            self.send_error(403)
            return False
        return True

    def run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, loop).result(5)

    def do_GET(self):
        global last_seen
        if not self.allowed():
            return
        if self.path == "/":
            with open(HTML, "rb") as f:
                self.reply(f.read(), "text/html; charset=utf-8")
        elif self.path == "/state":
            last_seen = time.time()
            self.reply(json.dumps(self.run(snapshot())).encode())
        elif self.path == "/pc":
            self.reply(json.dumps(pc_details()).encode())
        elif self.path.startswith("/cover/") and cover:
            self.reply(cover, "image/*")
        elif self.path.startswith("/icon/") and unquote(self.path[6:]) in apps() and (png := icon(unquote(self.path[6:]))):
            self.reply(png, "image/png")
        else:
            self.send_error(404)

    def do_POST(self):
        if not self.allowed():
            return
        action, _, arg = self.path[1:].partition("/")
        if action == "press" and arg in ("1", "2", "3"):
            self.run(press(int(arg)))
        elif action == "dismiss" and arg.isdecimal():
            self.run(dismiss(int(arg)))
        elif action == "launch" and (path := apps().get(unquote(arg))):
            toggle_app(unquote(arg), path)
        elif action == "settings":
            body = self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 10001))
            if len(body) > 10000:
                return self.send_error(413)
            try:
                save_settings(body)
            except ValueError:
                return self.send_error(400)
        elif action == "leave":
            threading.Thread(target=leave, daemon=True).start()
        else:
            return self.send_error(404)
        self.reply()

    def log_message(self, *args):
        pass


def find_hub():
    """Windows' hotspot can give the Hub a new address after a restart: look it up by MAC, else keep the last one."""
    arp = subprocess.run(["arp", "-a"], capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW).stdout
    for line in arp.splitlines():
        if d.HUB_MAC and d.HUB_MAC in line.lower():
            d.HUB_IP = line.split()[0]


async def hotspot_on():
    """Turn the PC's mobile hotspot on (Windows turns it off by itself when nobody uses it)."""
    profile = NetworkInformation.get_internet_connection_profile()
    if profile is None:  # no internet yet: nothing to share
        return
    hotspot = NetworkOperatorTetheringManager.create_from_connection_profile(profile)
    if hotspot.tethering_operational_state == TetheringOperationalState.OFF:
        result = await hotspot.start_tethering_async()
        print(time.strftime("%H:%M:%S"), "hotspot on:", result.status == TetheringOperationStatus.SUCCESS)


def connect():
    find_hub()
    return pychromecast.get_chromecast_from_host((d.HUB_IP, 8009, None, None, None), tries=1, timeout=5)


def leave():
    """Give the screen back to Google, until the time from the settings is over or somebody changes the volume on the idle Hub."""
    global away_until, last_seen
    away_until = time.time() + away_minutes() * 60
    cast = connect()
    try:
        cast.wait(10)
        cast.quit_app()
        time.sleep(1)
        last_seen = 0.0
        volume = cast.status.volume_level
        while time.time() < away_until:
            if cast.status.volume_level != volume:
                if cast.app_id in IDLE_APPS:
                    break
                volume = cast.status.volume_level  # turning the music up is not a call for the dashboard
            time.sleep(0.5)
    finally:
        cast.disconnect(5)
        away_until = 0.0
        wake.set()


def cast_page():
    cast = connect()
    try:
        global paused_since
        cast.wait(10)
        if cast.app_id not in IDLE_APPS:
            cast.media_controller.block_until_active(5)
            if cast.media_controller.status.player_state in ("PLAYING", "BUFFERING"):
                paused_since = 0.0
                return
            paused_since = paused_since or time.time()
            if time.time() - paused_since < away_minutes() * 60:  # paused: wait a while, it may be resumed
                return
        paused_since = 0.0
        if cast.app_id == DASHCAST:  # it stops listening once a page is loaded
            cast.quit_app()
            time.sleep(2)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:  # sends nothing: finds our address on the Hub's network
            s.connect((d.HUB_IP, 8009))
            url = f"http://{s.getsockname()[0]}:{HUB_PORT}/"
        dash = DashCastController()
        cast.register_handler(dash)
        dash.load_url(url, force=True)
        for _ in range(20):  # disconnecting too early would cancel the load
            if showing():
                return
            time.sleep(1)
        raise TimeoutError(f"the Hub did not open {url} (firewall?)")
    finally:
        cast.disconnect(5)


def keep_cast():
    told, wait = None, 5  # wait first, so a page left open by the previous run can reconnect (it asks every second)
    while True:
        wake.wait(wait)
        wake.clear()
        wait = CHECK_EVERY
        if showing() or time.time() < away_until:
            told = None
            continue
        try:
            if d.HOTSPOT:
                asyncio.run_coroutine_threadsafe(hotspot_on(), loop).result(30)
        except OSError as e:  # winrt errors are OSErrors; the Hub may still be reachable
            print(time.strftime("%H:%M:%S"), "hotspot:", repr(e))
        try:
            cast_page()
        except (OSError, pychromecast.error.PyChromecastError) as e:  # Hub off or unreachable: log it once, keep trying
            if repr(e) != told:
                told = repr(e)
                print(time.strftime("%H:%M:%S"), "hub:", told)


def start(dashboard):
    global d
    d = dashboard
    server = ThreadingHTTPServer(("", HUB_PORT), Page)  # every address: the hotspot may come up after us
    for target in (loop.run_forever, server.serve_forever, keep_cast):
        threading.Thread(target=target, daemon=True).start()
