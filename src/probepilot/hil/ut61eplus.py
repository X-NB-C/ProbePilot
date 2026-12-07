"""Zero-dependency Windows USB-HID driver for UNI-T UT61E+ (VID 0x1A86 / PID 0xE429)."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import platform
import queue
import threading
import time

from probepilot.hil.models import DmmReading

UT61E_VID = 0x1A86
UT61E_PID = 0xE429
REPORT_SIZE = 65

_CMD_ENABLE = bytes([0x00, 0x06, 0xAB, 0xCD, 0x03, 0x5E, 0x01, 0xD9]) + bytes(REPORT_SIZE - 8)

_MODE_TABLE: dict[int, tuple[str, str, dict[int, tuple[str, str]]]] = {
    0x00: ("ACV", "V", {0x30: ("2.2V", "V"), 0x31: ("22V", "V"), 0x32: ("220V", "V"), 0x33: ("1000V", "V")}),
    0x01: ("ACV", "V", {0x30: ("2.2V", "V"), 0x31: ("22V", "V"), 0x32: ("220V", "V"), 0x33: ("1000V", "V")}),
    0x02: ("DCV", "V", {0x30: ("2.2V", "V"), 0x31: ("22V", "V"), 0x32: ("220V", "V"), 0x33: ("1000V", "V")}),
    0x03: ("DCmV", "mV", {0x30: ("220mV", "mV")}),
    0x04: ("DCA", "A", {0x30: ("220uA", "uA"), 0x31: ("2200uA", "uA"), 0x32: ("22mA", "mA"), 0x33: ("220mA", "mA"), 0x34: ("10A", "A")}),
    0x05: ("ACmV", "mV", {0x30: ("220mV", "mV")}),
    0x06: ("OHM", "Ω", {0x30: ("220Ω", "Ω"), 0x31: ("2.2kΩ", "kΩ"), 0x32: ("22kΩ", "kΩ"), 0x33: ("220kΩ", "kΩ"), 0x34: ("2.2MΩ", "MΩ"), 0x35: ("22MΩ", "MΩ"), 0x36: ("220MΩ", "MΩ")}),
    0x07: ("CONT", "Ω", {0x30: ("220Ω", "Ω")}),
    0x08: ("OHM", "Ω", {0x30: ("220Ω", "Ω"), 0x31: ("2.2kΩ", "kΩ"), 0x32: ("22kΩ", "kΩ"), 0x33: ("220kΩ", "kΩ"), 0x34: ("2.2MΩ", "MΩ"), 0x35: ("22MΩ", "MΩ"), 0x36: ("220MΩ", "MΩ")}),
    0x09: ("DIODE", "V", {0x30: ("3V", "V")}),
    0x0A: ("CAP", "F", {0x30: ("22nF", "nF"), 0x31: ("220nF", "nF"), 0x32: ("2.2uF", "uF"), 0x33: ("22uF", "uF"), 0x34: ("220uF", "uF"), 0x35: ("2.2mF", "mF"), 0x36: ("22mF", "mF"), 0x37: ("220mF", "mF")}),
    0x0C: ("CAP", "F", {0x30: ("22nF", "nF"), 0x31: ("220nF", "nF"), 0x32: ("2.2uF", "uF"), 0x33: ("22uF", "uF"), 0x34: ("220uF", "uF"), 0x35: ("2.2mF", "mF"), 0x36: ("22mF", "mF"), 0x37: ("220mF", "mF")}),
    0x0E: ("FREQ", "Hz", {0x30: ("220Hz", "Hz"), 0x31: ("2.2kHz", "kHz"), 0x32: ("22kHz", "kHz"), 0x33: ("220kHz", "kHz"), 0x34: ("2.2MHz", "MHz"), 0x35: ("22MHz", "MHz"), 0x36: ("220MHz", "MHz")}),
    0x0F: ("TEMP", "°C", {0x30: ("°C", "°C")}),
    0x10: ("DCuA", "uA", {0x30: ("220uA", "uA"), 0x31: ("2200uA", "uA")}),
    0x12: ("DCmA", "mA", {0x30: ("22mA", "mA"), 0x31: ("220mA", "mA")}),
    0x14: ("DCA", "A", {0x30: ("10A", "A")}),
}


def decode_ut61e_packet(raw: bytes) -> DmmReading | None:
    """Decode a 65-byte WCH-bridged UT61E+ HID input report into a `DmmReading`."""
    if len(raw) < 21:
        return None
    idx = raw.find(b"\xab\xcd")
    if idx < 0 or idx + 19 > len(raw):
        return None

    if raw[idx + 2] != 0x10:
        return None

    func_code = raw[idx + 3]
    range_code = raw[idx + 4]
    disp_str = raw[idx + 5 : idx + 12].decode("ascii", errors="ignore").strip()

    mode_name, default_unit, range_map = _MODE_TABLE.get(func_code, (f"MODE_0x{func_code:02X}", "", {}))
    range_label, unit = range_map.get(range_code, (f"R_0x{range_code:02X}", default_unit))

    overload = "OL" in disp_str.upper()
    num_val: float | None = None
    if not overload:
        try:
            num_val = float(disp_str.replace(" ", ""))
        except ValueError:
            num_val = None

    return DmmReading(
        instrument="UNI-T UT61E+",
        mode=mode_name,
        value=num_val,
        unit=unit,
        display_raw=disp_str,
        range_label=range_label,
        overload=overload,
        source="live",
        raw_hex=raw[:21].hex(" "),
    )


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD),
        ("Data2", wt.WORD),
        ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("InterfaceClassGuid", _GUID),
        ("Flags", wt.DWORD),
        ("Reserved", ctypes.c_void_p),
    ]


def find_ut61e_hid_paths(vid: int = UT61E_VID, pid: int = UT61E_PID) -> list[str]:
    """Enumerate connected Windows HID interface paths matching UT61E+ VID/PID."""
    if platform.system() != "Windows":
        return []

    hid_dll = ctypes.WinDLL("hid")
    setupapi = ctypes.WinDLL("setupapi")

    hid_guid = _GUID()
    hid_dll.HidD_GetHidGuid(ctypes.byref(hid_guid))

    setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    setupapi.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(_GUID), wt.LPCWSTR, wt.HWND, wt.DWORD]
    h_dev_info = setupapi.SetupDiGetClassDevsW(ctypes.byref(hid_guid), None, None, 0x02 | 0x10)
    if not h_dev_info or h_dev_info == ctypes.c_void_p(-1).value:
        return []

    setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_GUID), wt.DWORD, ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA)
    ]
    setupapi.SetupDiEnumDeviceInterfaces.restype = wt.BOOL
    setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA), ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p
    ]
    setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wt.BOOL
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]

    needle = f"vid_{vid:04x}&pid_{pid:04x}"
    paths: list[str] = []
    idx = 0
    try:
        while True:
            if_data = _SP_DEVICE_INTERFACE_DATA()
            if_data.cbSize = ctypes.sizeof(_SP_DEVICE_INTERFACE_DATA)
            if not setupapi.SetupDiEnumDeviceInterfaces(h_dev_info, None, ctypes.byref(hid_guid), idx, ctypes.byref(if_data)):
                break
            idx += 1

            req_size = wt.DWORD(0)
            setupapi.SetupDiGetDeviceInterfaceDetailW(h_dev_info, ctypes.byref(if_data), None, 0, ctypes.byref(req_size), None)
            if req_size.value <= 4:
                continue
            buf = ctypes.create_string_buffer(req_size.value)
            cb_detail = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
            ctypes.memmove(buf, ctypes.byref(wt.DWORD(cb_detail)), 4)
            if setupapi.SetupDiGetDeviceInterfaceDetailW(h_dev_info, ctypes.byref(if_data), buf, req_size.value, None, None):
                dev_path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
                if needle in dev_path.lower():
                    paths.append(dev_path)
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(h_dev_info)
    return paths


class Ut61ePlusDevice:
    """Dual-handle Windows HID session for non-blocking UT61E+ readings."""

    def __init__(self, device_path: str | None = None) -> None:
        self.device_path = device_path
        self._h_read: int | None = None
        self._h_write: int | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._queue: queue.Queue[DmmReading] = queue.Queue(maxsize=32)
        self._latest: DmmReading | None = None
        self._lock = threading.Lock()
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True) if platform.system() == "Windows" else None

    def open(self) -> bool:
        if self._kernel32 is None:
            return False
        if self._h_read is not None and self._h_write is not None:
            return True

        paths = [self.device_path] if self.device_path else find_ut61e_hid_paths()
        if not paths:
            return False

        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
        self._kernel32.CreateFileW.restype = ctypes.c_void_p
        self._kernel32.CreateFileW.argtypes = [
            wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.c_void_p
        ]

        for candidate in paths:
            hr = self._kernel32.CreateFileW(candidate, 0x80000000, 0x03, None, 3, 0, None)
            if not hr or hr == INVALID_HANDLE_VALUE:
                continue
            hw = self._kernel32.CreateFileW(candidate, 0x40000000, 0x03, None, 3, 0, None)
            if not hw or hw == INVALID_HANDLE_VALUE:
                self._kernel32.CloseHandle(ctypes.c_void_p(hr))
                continue

            self.device_path = candidate
            self._h_read = hr
            self._h_write = hw
            self._stop.clear()
            self._thread = threading.Thread(target=self._read_loop, name="ut61e-reader", daemon=True)
            self._thread.start()
            return True
        return False

    def _read_loop(self) -> None:
        assert self._kernel32 is not None
        self._kernel32.ReadFile.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p
        ]
        self._kernel32.ReadFile.restype = wt.BOOL
        buf = ctypes.create_string_buffer(REPORT_SIZE)
        n_read = wt.DWORD(0)

        while not self._stop.is_set() and self._h_read is not None:
            ok = self._kernel32.ReadFile(ctypes.c_void_p(self._h_read), buf, REPORT_SIZE, ctypes.byref(n_read), None)
            if not ok or n_read.value == 0:
                time.sleep(0.05)
                continue
            reading = decode_ut61e_packet(buf.raw[: n_read.value])
            if reading is not None:
                with self._lock:
                    self._latest = reading
                try:
                    self._queue.put_nowait(reading)
                except queue.Full:
                    try:
                        self._queue.get_nowait()
                        self._queue.put_nowait(reading)
                    except queue.Empty:
                        pass

    def poll_once(self, timeout_sec: float = 2.0) -> DmmReading | None:
        if not self.open():
            return None
        assert self._kernel32 is not None and self._h_write is not None

        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

        self._kernel32.WriteFile.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p
        ]
        self._kernel32.WriteFile.restype = wt.BOOL
        written = wt.DWORD(0)
        ok = self._kernel32.WriteFile(ctypes.c_void_p(self._h_write), _CMD_ENABLE, len(_CMD_ENABLE), ctypes.byref(written), None)
        if not ok:
            return None

        try:
            return self._queue.get(timeout=timeout_sec)
        except queue.Empty:
            with self._lock:
                return self._latest

    def close(self) -> None:
        self._stop.set()
        if self._kernel32 is not None:
            self._kernel32.CancelIoEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            self._kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            if self._h_read is not None:
                try:
                    self._kernel32.CancelIoEx(ctypes.c_void_p(self._h_read), None)
                except Exception:
                    pass
                self._kernel32.CloseHandle(ctypes.c_void_p(self._h_read))
                self._h_read = None
            if self._h_write is not None:
                self._kernel32.CloseHandle(ctypes.c_void_p(self._h_write))
                self._h_write = None
