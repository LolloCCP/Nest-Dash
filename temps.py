"""Temperatures. Windows tells those of the graphics card and SSD to anyone; the CPU's comes from cpu_temp.ps1, which runs as admin."""
import ctypes, struct, time, winreg
from ctypes import wintypes


class Adapter(ctypes.Structure):
    _fields_ = [("handle", ctypes.c_uint), ("luid", ctypes.c_uint * 2), ("sources", ctypes.c_uint), ("present", wintypes.BOOL)]


class Adapters(ctypes.Structure):
    _fields_ = [("count", ctypes.c_uint), ("all", Adapter * 16)]


class Query(ctypes.Structure):
    _fields_ = [("handle", ctypes.c_uint), ("kind", ctypes.c_int), ("data", ctypes.c_void_p), ("size", ctypes.c_uint)]


class Performance(ctypes.Structure):  # D3DKMT_ADAPTER_PERFDATA
    _fields_ = [("index", ctypes.c_uint32), ("clocks", ctypes.c_uint64 * 5), ("fan", ctypes.c_uint32), ("power", ctypes.c_uint32),
                ("temperature", ctypes.c_uint32), ("state", ctypes.c_ubyte)]


CPU_KEY = winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\HubCpuTemp"


def cpu():
    """°C, None if cpu_temp.ps1 is not installed or stopped."""
    try:
        with winreg.OpenKey(*CPU_KEY) as key:
            fresh = abs(time.time() - winreg.QueryValueEx(key, "Time")[0]) < 15
            return winreg.QueryValueEx(key, "Celsius")[0] if fresh else None
    except OSError:
        return None


def gpu():
    """°C of the graphics card with the most memory of its own, None if unknown."""
    gdi, adapters, best = ctypes.windll.gdi32, Adapters(), (0, None)
    if gdi.D3DKMTEnumAdapters(ctypes.byref(adapters)):
        return None
    for adapter in adapters.all[:adapters.count]:
        memory, perf = (ctypes.c_uint64 * 3)(), Performance()
        ask = lambda kind, out: gdi.D3DKMTQueryAdapterInfo(ctypes.byref(Query(adapter.handle, kind, ctypes.addressof(out), ctypes.sizeof(out))))
        if not ask(3, memory) and not ask(62, perf) and perf.temperature:
            best = max(best, (memory[0], round(perf.temperature / 10)))
        gdi.D3DKMTCloseAdapter(ctypes.byref(ctypes.c_uint(adapter.handle)))
    return best[1]


def ssd():
    """°C of the first disk, None if it does not tell."""
    kernel, out, got = ctypes.windll.kernel32, ctypes.create_string_buffer(512), wintypes.DWORD()
    kernel.CreateFileW.restype = ctypes.c_void_p
    disk = ctypes.c_void_p(kernel.CreateFileW(r"\\.\PhysicalDrive0", 0, 3, None, 3, 0, None))
    if disk.value == ctypes.c_void_p(-1).value:
        return None
    ask = struct.pack("3I", 52, 0, 0)  # StorageDeviceTemperatureProperty
    ok = kernel.DeviceIoControl(disk, 0x2D1400, ask, len(ask), out, len(out), ctypes.byref(got), None)
    kernel.CloseHandle(disk)
    count, = struct.unpack_from("H", out.raw, 12)
    return struct.unpack_from("h", out.raw, 26)[0] if ok and count else None
