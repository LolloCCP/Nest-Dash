"""Notifications of phones paired with KDE Connect, read over its D-Bus with the library it ships: its own pop-ups vanish from Windows at once."""
import ctypes, html, os, re, threading, time, zlib

import psutil

BIN = os.path.expandvars(r"%LOCALAPPDATA%\Programs\KDE Connect\bin")
FIRST_ID = 1 << 40  # above every Windows notification id
PLUGIN = "org.kde.kdeconnect.device.notifications"

lock = threading.Lock()  # the LCD's loop and the Hub's both ask
lib = bus = None
retry_at = 0.0
where = {}  # our id: D-Bus path
times = {}  # our id: when it was first seen


class Error(ctypes.Structure):
    _fields_ = [("name", ctypes.c_char_p), ("message", ctypes.c_char_p), ("bits", ctypes.c_uint), ("pad", ctypes.c_void_p)]


class Iter(ctypes.Structure):
    _fields_ = [("opaque", ctypes.c_void_p * 16)]


def load():
    os.add_dll_directory(BIN)
    dll, p, s, i = ctypes.CDLL(os.path.join(BIN, "dbus-1-3.dll")), ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int
    for name, result, *args in (
            ("dbus_error_init", None, p), ("dbus_error_free", None, p), ("dbus_bus_get_private", p, i, p), ("dbus_connection_set_exit_on_disconnect", None, p, i),
            ("dbus_connection_close", None, p), ("dbus_connection_unref", None, p), ("dbus_message_unref", None, p),
            ("dbus_message_new_method_call", p, s, s, s, s), ("dbus_connection_send_with_reply_and_block", p, p, p, i, p),
            ("dbus_message_iter_init", i, p, p), ("dbus_message_iter_init_append", None, p, p), ("dbus_message_iter_append_basic", i, p, i, p),
            ("dbus_message_iter_get_arg_type", i, p), ("dbus_message_iter_get_basic", None, p, p), ("dbus_message_iter_recurse", None, p, p),
            ("dbus_message_iter_next", i, p)):
        getattr(dll, name).restype, getattr(dll, name).argtypes = result, args
    return dll


def value(it):
    kind = chr(lib.dbus_message_iter_get_arg_type(ctypes.byref(it)))
    if kind in "sogbiu":
        v = ctypes.c_char_p() if kind in "sog" else ctypes.c_int()
        lib.dbus_message_iter_get_basic(ctypes.byref(it), ctypes.byref(v))
        return v.value.decode(errors="replace") if kind in "sog" else v.value
    if kind not in "vaer":
        return None
    inner = Iter()
    lib.dbus_message_iter_recurse(ctypes.byref(it), ctypes.byref(inner))
    found = values(inner)
    return found[0] if kind == "v" else found


def values(it):
    found = []
    while lib.dbus_message_iter_get_arg_type(ctypes.byref(it)):
        found.append(value(it))
        lib.dbus_message_iter_next(ctypes.byref(it))
    return found


def call(path, interface, method, *texts):
    """What a method of KDE Connect returns. Raises OSError."""
    message, it, error = lib.dbus_message_new_method_call(b"org.kde.kdeconnect", path.encode(), interface.encode(), method.encode()), Iter(), Error()
    lib.dbus_message_iter_init_append(message, ctypes.byref(it))
    for text in texts:
        lib.dbus_message_iter_append_basic(ctypes.byref(it), ord("s"), ctypes.byref(ctypes.c_char_p(text.encode())))
    lib.dbus_error_init(ctypes.byref(error))
    reply = lib.dbus_connection_send_with_reply_and_block(bus, message, 500, ctypes.byref(error))
    lib.dbus_message_unref(message)
    if not reply:
        why = (error.message or b"no answer").decode(errors="replace")
        lib.dbus_error_free(ctypes.byref(error))
        raise OSError(why)
    it = Iter()
    found = values(it) if lib.dbus_message_iter_init(reply, ctypes.byref(it)) else []
    lib.dbus_message_unref(reply)
    return found[0] if found else None


def connect():
    """Whether KDE Connect can be asked. Looks for it every 10 s: connecting while it is closed would start a message bus of its own."""
    global lib, bus, retry_at
    if bus:
        return True
    if time.time() < retry_at:
        return False
    retry_at = time.time() + 10
    if not any(p.info["name"] == "kdeconnectd.exe" for p in psutil.process_iter(["name"])):
        return False
    lib = lib or load()
    error = Error()
    lib.dbus_error_init(ctypes.byref(error))
    bus = lib.dbus_bus_get_private(0, ctypes.byref(error))
    lib.dbus_error_free(ctypes.byref(error))
    if bus:
        lib.dbus_connection_set_exit_on_disconnect(bus, 0)  # else closing KDE Connect would end this program
    return bool(bus)


def item(path, n):
    """One notification as dashboard.read_notifications() returns it. The id changes with the text: a new message in a chat is a new notification."""
    title, text = n["title"], n["text"]
    if n["isConversation"]:  # only these come as HTML
        text = html.unescape(re.sub("<[^>]*>", "", text.replace("<br/>", "\n")))
    number = FIRST_ID + zlib.crc32(f"{n['internalId']}\n{title}\n{text}".encode())
    where[number] = path
    return number, n["appName"], [t for t in (title, text) if t] or [n["ticker"]], True, times.setdefault(number, time.time())


def read():
    """The phone's notifications that can be swiped away; the others are music players, downloads and the like."""
    global bus
    with lock:
        found = []
        try:
            if not connect():
                return []
            devices = call("/modules/kdeconnect", "org.kde.kdeconnect.daemon", "devices")
        except OSError:  # closed, or not the expected version
            if bus:
                lib.dbus_connection_close(bus)
                lib.dbus_connection_unref(bus)
                bus = None
            return []
        for device in devices or []:
            folder = f"/modules/kdeconnect/devices/{device}/notifications"
            try:
                for n in call(folder, PLUGIN, "activeNotifications") or []:
                    fields = dict(call(f"{folder}/{n}", "org.freedesktop.DBus.Properties", "GetAll", PLUGIN + ".notification"))
                    if fields["dismissable"]:
                        found.append(item(f"{folder}/{n}", fields))
            except (OSError, KeyError, TypeError):  # phone away, or the notification was just removed
                pass
        return found


def dismiss(number):
    """Also removes it from the phone."""
    with lock:
        if bus and number in where:
            try:
                call(where[number], PLUGIN + ".notification", "dismiss")
            except OSError:  # already gone
                pass
