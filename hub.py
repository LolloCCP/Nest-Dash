"""Google Nest Hub screen for dashboard.py: serves hub.html and the live data to the Hub, and keeps the page cast to it.

Anything else playing on the Hub (YouTube, music) is left alone; the page comes back as soon as it stops or pauses.
The launcher shows every shortcut in the apps folder: add or delete files there to change it.
Claude requests are shown but have no buttons here, for safety. A macro can still press keys in a prompt that is in front.
"""
import asyncio, ctypes, fractions, json, os, re, socket, struct, subprocess, tempfile, threading, time, zlib
from urllib.parse import unquote
from ctypes import wintypes
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import av, mss, numpy, psutil, pychromecast, soundcard
from aiortc import (rtcrtpsender, MediaStreamTrack, RTCConfiguration, RTCPeerConnection, RTCRtpSender, RTCSessionDescription,
                    VideoStreamTrack)
from aiortc.mediastreams import MediaStreamError
from aiortc.codecs import h264
from PIL import Image, ImageDraw
from pychromecast.controllers.dashcast import DashCastController
from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as MediaManager
from winrt.windows.networking.connectivity import NetworkInformation
from winrt.windows.networking.networkoperators import (NetworkOperatorTetheringManager, TetheringOperationalState,
                                                      TetheringOperationStatus)
from winrt.windows.storage.streams import Buffer, InputStreamOptions
from winrt.windows.ui.notifications.management import UserNotificationListener

import phone, temps

HUB_PORT = 8766
CHIMES = {"low": 0.3, "medium": 0.5, "high": 0.8}  # volume of the notification sound
CHIME_TIME = 2  # seconds the Hub stays at that volume
CHECK_EVERY = 20  # seconds between checks that the page is still up
DASHCAST = "84912283"
IDLE_APPS = (None, "E8C28D3C", DASHCAST)  # nothing, the clock / photos, our own page
HERE = os.path.dirname(os.path.abspath(__file__))
HTML, APPS = os.path.join(HERE, "hub.html"), os.path.join(HERE, "apps")
SETTINGS = os.path.join(HERE, "hub_settings.json")  # written by the settings page, which also knows the defaults

SCREEN_FPS = 60
# Windows output whose sound goes to the Hub: one with nothing plugged in, found by the start of its name. "Nest Hub" is for after renaming it
SPEAKERS = ("Nest Hub", "Realtek Digital Output")
LOUDER = 2  # gain on that sound, as the Hub at full volume is still quiet. tanh rounds off the peaks that would clip
# Fixed: aiortc restarts the encoder, with a visible hitch, whenever the bitrate changes. The Hub's Wi-Fi carried about 16 Mbit/s
h264.MIN_BITRATE = h264.DEFAULT_BITRATE = h264.MAX_BITRATE = 4_000_000
h264.MAX_FRAME_RATE = SCREEN_FPS
rtcrtpsender.RTP_HISTORY_SIZE = 1024  # packets kept for resending: the default 128 is 0.2 s, and a loss past that freezes the picture for seconds

d = None  # the running dashboard module, set by start()
loop = asyncio.new_event_loop()  # all the media / notification calls for the Hub run here
streams = asyncio.new_event_loop()  # live picture and sound: the calls above block for up to 80 ms, which the Hub would have to buffer
last_seen = 0.0  # when the page last asked for data
away_until = 0.0
viewer = None  # the connection showing the second screen
listener = None  # the connection playing the PC's sound
monitor_lock = threading.Lock()
wake = threading.Event()  # makes keep_cast check now
cover = b""  # picture of the current track
icons = {}  # app name: PNG, b"" if it has none
programs = {}  # app name: program it starts, without .exe
icons_lock = threading.Lock()
settings_lock = threading.Lock()
chime_lock = threading.Lock()
macro_lock = threading.Lock()  # held for one run of a macro, so two never mix their keys
repeating = None  # the macro that repeats now: its steps, mode, and when the Hub last said it is still pressed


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


# Arrows and the keys around them, Win, media keys: without this flag Windows takes some for number pad keys
EXTENDED = {*range(33, 41), 44, 45, 46, 91, *range(173, 180)}


BUTTONS = {1: (2, 4, 0), 2: (8, 16, 0), 4: (32, 64, 0), 5: (128, 256, 1), 6: (128, 256, 2)}  # Windows code: down, up, which side button
# Our own codes, past those of Windows. Flags, wheel, x, y: scroll up, down, move left, right, up, down
MOTIONS = {256: (2048, 120, 0, 0), 257: (2048, -120, 0, 0), 258: (1, 0, -50, 0), 259: (1, 0, 50, 0), 260: (1, 0, 0, -50), 261: (1, 0, 0, 50)}


def send_input(data):
    """A 64-bit INPUT structure. Windows silently drops it if an admin program is in front."""
    if not ctypes.windll.user32.SendInput(1, data, 40):
        raise OSError("Windows refused the key press")  # PC locked


def send_key(code, scan, flags):
    send_input(struct.pack("<I4xHHII4xQ8x", 1, code, scan, flags, 0, 0))


def send_mouse(flags, data, x=0, y=0):
    send_input(struct.pack("<I4xlliII4xQ", 0, x, y, data, flags, 0, 0))


def press_key(code, up=0):
    if code in BUTTONS:
        return send_mouse(BUTTONS[code][bool(up)], BUTTONS[code][2])
    if code in MOTIONS:
        return None if up else send_mouse(*MOTIONS[code])
    send_key(code, ctypes.windll.user32.MapVirtualKeyW(code, 0), (code in EXTENDED) | up)


def valid_step(kind, value):
    if kind == "keys":
        return isinstance(value, list) and 0 < len(value) <= 5 and all(type(k) is int and (8 <= k <= 254 or k in BUTTONS or k in MOTIONS) for k in value)
    if kind == "text":
        return isinstance(value, str) and len(value) <= 500
    return kind == "wait" and type(value) is int and 0 <= value <= 10000


def run_macro(steps, going=lambda: True):
    """Steps as made by hub.html: ["keys", [key and mouse codes]], ["text", what to type] or ["wait", milliseconds]."""
    for kind, value in steps:
        if not going():
            return
        if kind == "wait":
            end = time.monotonic() + value / 1000
            while going() and (left := end - time.monotonic()) > 0:
                time.sleep(min(left, 0.05))
        elif kind == "text":
            units = value.encode("utf-16-le", "surrogatepass")
            for unit in struct.unpack(f"<{len(units) // 2}H", units):
                if not going():
                    return
                send_key(0, unit, 4)  # 4: a character instead of a key
                send_key(0, unit, 6)
                time.sleep(0.005)
        else:
            down = []
            try:
                for code in value:
                    press_key(code)
                    down.append(code)
                time.sleep(0.05)  # games miss shorter presses
            finally:
                for code in reversed(down):
                    press_key(code, 2)
        time.sleep(0.03)


def repeat_macro(steps, mode):
    """Repeat until stop_macro, another repeating macro, or no word from the Hub: a lost "stop" must not leave it running."""
    global repeating
    mine = repeating = {"steps": steps, "mode": mode, "beat": time.time()}

    def going():
        return repeating is mine and time.time() - (mine["beat"] if mode == "hold" else last_seen) < (2 if mode == "hold" else 6)

    def run():
        try:
            while going():
                with macro_lock:
                    run_macro(steps, going)
                time.sleep(0.01)  # lets a macro that runs once in between
        except OSError as e:
            print(time.strftime("%H:%M:%S"), "macro:", repr(e))
        stop_macro(mine)

    threading.Thread(target=run, daemon=True).start()


def stop_macro(only=None):
    global repeating
    if only is None or repeating is only:
        repeating = None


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


def screen():
    """The monitor the Hub stands in for: the smallest one (a virtual 1024x600), on a tie one that is not the main one."""
    with mss.MSS() as capture:
        m = min(capture.monitors[1:], key=lambda m: (m["width"] * m["height"], m["is_primary"]))
        try:
            shot = capture.grab(m)
        except mss.ScreenShotError:  # PC locked or asking for administrator rights
            return av.VideoFrame.from_image(Image.new("RGB", (1024, 600)))
    picture = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    picture.paste(picture.crop((1, 0, 2, picture.height)), (0, 0))  # borderless games are often 1 pixel too wide and spill onto the next monitor
    mouse = wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(mouse))  # Windows leaves the pointer out of captures
    x, y = mouse.x - m["left"], mouse.y - m["top"]
    ImageDraw.Draw(picture).polygon([(x, y), (x, y + 20), (x + 5, y + 15), (x + 14, y + 14)], "white", "black")
    picture.thumbnail((1024, 600), Image.Resampling.BILINEAR)  # the Hub's own resolution
    return av.VideoFrame.from_image(picture).reformat(picture.width // 2 * 2, picture.height // 2 * 2, "yuv420p")  # H.264 needs even sizes


class DisplayDevice(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("name", wintypes.WCHAR * 32), ("text", wintypes.WCHAR * 128), ("flags", wintypes.DWORD),
                ("id", wintypes.WCHAR * 128), ("key", wintypes.WCHAR * 128)]


def virtual_monitor():
    """The virtual monitor, None if its driver is not installed."""
    device, i = DisplayDevice(size=ctypes.sizeof(DisplayDevice)), 0
    while ctypes.windll.user32.EnumDisplayDevicesW(None, i, ctypes.byref(device), 0):
        if device.text == "Virtual Display Driver":
            return device
        i += 1


def sync_monitor():
    """Attach the virtual monitor to the desktop while the second screen is open, detach it otherwise. Real monitors are never touched."""
    with monitor_lock:
        device = virtual_monitor()
        if device is None or bool(device.flags & 1) == bool(viewer):  # 1: attached
            return
        off = ctypes.create_string_buffer(220)  # a DEVMODE with position, width and height set to 0: detach
        struct.pack_into("<HHI", off, 68, 220, 0, 0x20 | 0x80000 | 0x100000)
        # Not saved, so attaching with None brings back the size and place chosen in the Windows settings
        error = ctypes.windll.user32.ChangeDisplaySettingsExW(device.name, None if viewer else off, None, 0, None)
        if error:
            print(time.strftime("%H:%M:%S"), "virtual monitor:", error)


class MonitorInfo(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("area", wintypes.RECT), ("work", wintypes.RECT), ("flags", wintypes.DWORD), ("name", wintypes.WCHAR * 32)]


def fullscreen_app():
    """Whether a window covers a whole real monitor: a full-screen game, a video. A maximized window does not count."""
    user32, found, virtual = ctypes.windll.user32, [], virtual_monitor()

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def check(hwnd, _):
        overlay = user32.GetWindowLongW(hwnd, -20) & (0x20 | 0x80 | 0x8000000)  # click-through, tool window, never active
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd) or user32.IsZoomed(hwnd) or overlay:
            return True
        hidden, kind, r = wintypes.DWORD(), ctypes.create_unicode_buffer(64), wintypes.RECT()
        ctypes.windll.dwmapi.DwmGetWindowAttribute(wintypes.HWND(hwnd), 14, ctypes.byref(hidden), 4)  # suspended apps stay "visible"
        user32.GetClassNameW(hwnd, kind, 64)
        user32.GetWindowRect(hwnd, ctypes.byref(r))
        info = MonitorInfo(size=ctypes.sizeof(MonitorInfo))
        user32.GetMonitorInfoW(wintypes.HANDLE(user32.MonitorFromWindow(hwnd, 2)), ctypes.byref(info))
        a = info.area
        if (not hidden.value and kind.value not in ("Progman", "WorkerW") and not (virtual and info.name == virtual.name)
                and r.left <= a.left and r.top <= a.top and r.right >= a.right and r.bottom >= a.bottom):
            found.append(hwnd)
        return True

    user32.EnumWindows(check, 0)
    return bool(found)


async def release_monitor():
    """Some games fall out of full screen, into a window larger than the screen, when a monitor disappears: wait until nothing is full screen."""
    while viewer is None and await asyncio.to_thread(fullscreen_app):
        await asyncio.sleep(2)
    await asyncio.to_thread(sync_monitor)


class ScreenTrack(VideoStreamTrack):
    coming = None

    def grab(self, due):
        time.sleep(max(0, due - time.perf_counter()))  # here, because asyncio.sleep is only accurate to 16 ms on Windows
        started = time.perf_counter()
        frame = screen()
        frame.pts, frame.time_base = int(started * 90000), h264.VIDEO_TIME_BASE
        return frame, started

    async def recv(self):
        frame, started = await (self.coming or asyncio.to_thread(self.grab, 0))
        self.coming = asyncio.ensure_future(asyncio.to_thread(self.grab, started + 1 / SCREEN_FPS))  # the next one, while this one is encoded
        return frame


class SoundTrack(MediaStreamTrack):
    """Everything Windows plays on the output called SPEAKERS, in packets of 10 ms. Encoded here, because aiortc only does 20 ms, tuned for calls."""
    kind = "audio"

    def __init__(self, speaker):
        super().__init__()
        self.blocks, self.sent = asyncio.Queue(), 0
        self.opus = av.CodecContext.create("libopus", "w")
        self.opus.format, self.opus.layout, self.opus.sample_rate, self.opus.bit_rate = "s16", "stereo", 48000, 128000
        self.opus.options = {"application": "lowdelay", "frame_duration": "10"}
        threading.Thread(target=self.record, args=(speaker, asyncio.get_running_loop()), daemon=True).start()

    def record(self, speaker, loop):
        try:
            with speaker.recorder(48000, channels=2, blocksize=480) as recorder:
                while self.readyState == "live":
                    loop.call_soon_threadsafe(self.blocks.put_nowait, (numpy.tanh(recorder.record(480) * LOUDER) * 32767).astype("int16"))
        except RuntimeError as e:  # output unplugged or turned off
            print(time.strftime("%H:%M:%S"), "speaker:", e)
        loop.call_soon_threadsafe(self.blocks.put_nowait, None)

    async def recv(self):
        while self.blocks.qsize() > 4:  # fell behind: skip ahead instead of staying late
            self.blocks.get_nowait()
        block = await self.blocks.get()
        if block is None:
            self.stop()
            raise MediaStreamError
        frame = av.AudioFrame.from_ndarray(block.reshape(1, -1), "s16", "stereo")
        frame.sample_rate, frame.pts, frame.time_base = 48000, self.sent, fractions.Fraction(1, 48000)
        packet = self.opus.encode(frame)[0]  # one block is exactly one packet
        packet.pts, packet.time_base = self.sent, frame.time_base
        self.sent += 480
        return packet


async def open_peer(track, offer, codecs):
    """A connection that will send the track to the page that made this WebRTC offer."""
    peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))  # local network only
    peer.addTrack(track)
    peer.getTransceivers()[0].setCodecPreferences([c for c in RTCRtpSender.getCapabilities(track.kind).codecs if c.mimeType in codecs])
    # The browser hides its address behind a .local name, which the hotspot does not resolve
    await peer.setRemoteDescription(RTCSessionDescription(re.sub(r"[\w-]+\.local", d.HUB_IP, offer), "offer"))
    return peer


async def answer(peer):
    await peer.setLocalDescription(await peer.createAnswer())
    return peer.localDescription.sdp


async def share_screen(offer):
    """Send the second screen as H.264: whole pictures are too big for the Hub's Wi-Fi."""
    global viewer
    peer = await open_peer(ScreenTrack(), offer, ("video/H264", "video/rtx"))

    @peer.on("connectionstatechange")
    async def changed():
        global viewer
        if peer.connectionState in ("failed", "closed"):
            await peer.close()
            if viewer is peer:
                viewer = None
                await asyncio.sleep(3)  # a page that reconnects keeps the monitor, and the windows on it
                await release_monitor()

    old, viewer = viewer, peer
    if old:
        await old.close()
    await asyncio.to_thread(sync_monitor)
    return await answer(peer)


async def share_sound(offer):
    """Send what Windows plays on the Hub's output. Raises ValueError if this PC has no such output."""
    global listener
    speaker = next((m for name in SPEAKERS for m in soundcard.all_microphones(include_loopback=True) if m.isloopback and m.name.startswith(name)), None)
    if speaker is None:
        raise ValueError("no output called " + " or ".join(SPEAKERS))
    track = SoundTrack(speaker)
    try:
        peer = await open_peer(track, offer, ("audio/opus",))
    except ValueError:
        track.stop()
        raise
    track.on("ended", lambda: asyncio.ensure_future(peer.close()))  # the page then tries again

    @peer.on("connectionstatechange")
    async def changed():
        if peer.connectionState in ("failed", "closed"):
            track.stop()
            await peer.close()

    old, listener = listener, peer
    if old:
        await old.close()
    return await answer(peer)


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
            "apps": list(apps()), "version": os.path.getmtime(HTML), "settings": read_settings(), "macro": (r := repeating) and r["steps"], "stats": d.stats,
            "temps": {"cpu": temps.cpu(), "gpu": temps.gpu(), "ssd": temps.ssd()}, "net": d.net, "server": d.server,
            "host": d.SERVER_HOST, "ports": d.SERVICES, "latency": d.latency,
            "weather": weather}


async def press(button):
    media = await d.read_media(await MediaManager.request_async())
    if media:
        await d.media_button(media, button)


async def dismiss(notification):
    if notification >= phone.FIRST_ID:
        phone.dismiss(notification)
    else:
        UserNotificationListener.current.remove_notification(notification)


def chime(level):
    """Raise the Hub's volume to at least this for a notification sound, and put it back. Returns [volume before, volume now, level], None if one is ringing.

    The Hub has a volume for alarms, but only tells and uses it with a Google login."""
    if not chime_lock.acquire(blocking=False):
        return None
    cast = None
    try:
        cast = connect()
        cast.wait(4)
        before = cast.status.volume_level
        now = max(before, level)
        if now > before:
            cast.set_volume(now)
    except BaseException:
        if cast:
            cast.disconnect(0)
        chime_lock.release()
        raise

    def restore():
        try:
            time.sleep(CHIME_TIME)
            if now > before:
                cast.set_volume(before)
            cast.disconnect(5)
        except (OSError, pychromecast.error.PyChromecastError) as e:
            print(time.strftime("%H:%M:%S"), "volume not put back:", repr(e))
        finally:
            chime_lock.release()

    threading.Thread(target=restore, daemon=True).start()
    return [before, now, level]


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

    def run(self, coro, on=loop):
        return asyncio.run_coroutine_threadsafe(coro, on).result(5)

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
            body = self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 50001))
            if len(body) > 50000:
                return self.send_error(413)
            try:
                save_settings(body)
            except ValueError:
                return self.send_error(400)
        elif action == "macro" and arg == "stop":
            stop_macro()
        elif action == "macro" and arg == "beat":
            if r := repeating:
                r["beat"] = time.time()
        elif action == "macro" and arg in ("", "toggle", "hold"):
            try:
                steps = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 50000)))
                if not isinstance(steps, list) or not all(valid_step(*step) for step in steps):
                    raise ValueError("not a macro")
            except (TypeError, ValueError):
                return self.send_error(400)
            if arg:
                if arg == "toggle" and (r := repeating) and r["steps"] == steps:
                    stop_macro()
                else:
                    repeat_macro(steps, arg)
                return self.reply()
            if not macro_lock.acquire(timeout=3):  # another one is running
                return self.send_error(409)
            try:
                run_macro(steps)
            except OSError as e:
                print(time.strftime("%H:%M:%S"), "macro:", repr(e))
                return self.send_error(503)
            finally:
                macro_lock.release()
        elif action in ("screen", "sound"):
            offer = self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 50000)).decode(errors="replace")
            try:
                return self.reply(self.run((share_screen if action == "screen" else share_sound)(offer), streams).encode(), "application/sdp")
            except ValueError:  # not an offer, or no such output
                return self.send_error(400)
        elif action == "chime" and arg in CHIMES:
            try:
                return self.reply(json.dumps(chime(CHIMES[arg])).encode())
            except (OSError, pychromecast.error.PyChromecastError) as e:
                print(time.strftime("%H:%M:%S"), "chime:", repr(e))
                return self.send_error(503)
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
        cast.wait(10)
        if cast.app_id not in IDLE_APPS:
            cast.media_controller.block_until_active(5)
            if cast.media_controller.status.player_state in ("PLAYING", "BUFFERING"):
                return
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
    asyncio.run_coroutine_threadsafe(release_monitor(), streams)  # Windows attaches it at every start
    server = ThreadingHTTPServer(("", HUB_PORT), Page)  # every address: the hotspot may come up after us
    for target in (loop.run_forever, streams.run_forever, server.serve_forever, keep_cast):
        threading.Thread(target=target, daemon=True).start()
