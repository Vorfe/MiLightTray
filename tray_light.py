from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wintypes
import json
import logging
import math
import os
import queue
import re
import sys
import threading
import time
import winreg
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import tkinter as tk
from miio import Device
from PIL import Image, ImageDraw, ImageTk
import pystray

from pairing_dialog import PairingDialog, show_tray_hint_dialog
from xiaomi_qr import XiaomiDevice

APP_NAME = "MiLightTray"
DEFAULT_TITLE = "显示器挂灯"
MUTEX_NAME = "Local\\MiLightTray_Public_SingleInstance"
ERROR_ALREADY_EXISTS = 183

AUTOSTART_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_REG_NAME = "MiLightTray"

# MIoT 通用灯光规格（覆盖 yeelink.light.lamp22 / lamp15 等）
MIOT_LIGHT_SIID = 2
MIOT_POWER_PIID = 1      # bool
MIOT_BRIGHTNESS_PIID = 2 # uint8: 1..100 (%)
MIOT_COLORTEMP_PIID = 3  # uint32: 2700..6500 (K)

BRIGHTNESS_MIN = 1
BRIGHTNESS_MAX = 100
COLORTEMP_MIN = 2700
COLORTEMP_MAX = 6500

DEBOUNCE_MS = 140
TIMEOUT_SECONDS = 4
TURN_ON_RETRIES = 3
TURN_ON_RETRY_INTERVAL = 3.0
REFRESH_SUPPRESS_AFTER_SEND_SEC = 0.8

DEFAULT_HOTKEY = "Ctrl+Alt+L"
HOTKEY_ID = 0x51B0
WHEEL_BRIGHTNESS_STEP = 5
TRAY_RECT_TOLERANCE_PX = 4

# Win32 / DWM 常量
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWCP_ROUND = 2
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
SPI_GETWORKAREA = 0x0030
WH_MOUSE_LL = 14
WM_MOUSEWHEEL = 0x020A
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000
PM_NOREMOVE = 0x0000

# 配色（仿 Windows 11 Twinkle Tray 深色极简风）
BG_COLOR = "#202020"
BORDER_COLOR_REF = 0x003E3E3E  # BGR for #3E3E3E
TEXT_PRIMARY = "#F5F5F5"
TEXT_SECONDARY = "#C8C8C8"
TEXT_MUTED = "#9A9A9A"
TEXT_OFFLINE = "#D99B52"
ACCENT_COLOR = "#4CC2FF"
RAIL_BG = "#4A4A4A"
THUMB_OUTER = "#434343"
THUMB_BORDER = "#606060"
TOGGLE_OFF_BG = "#2D2D2D"
TOGGLE_OFF_BORDER = "#8A8A8A"
TOGGLE_OFF_KNOB = "#D4D4D4"

FONT_FAMILY = "Microsoft YaHei UI"

_LRESULT = ctypes.c_ssize_t
_HOOKPROC = ctypes.WINFUNCTYPE(_LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _NOTIFYICONIDENTIFIER(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("guidItem", _GUID),
    ]


class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


_user32 = ctypes.windll.user32
_shell32 = ctypes.windll.shell32
_kernel32 = ctypes.windll.kernel32

_user32.SetWindowsHookExW.argtypes = [ctypes.c_int, _HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
_user32.SetWindowsHookExW.restype = ctypes.c_void_p
_user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
_user32.CallNextHookEx.restype = _LRESULT
_user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
_user32.UnhookWindowsHookEx.restype = wintypes.BOOL
_user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
_user32.RegisterHotKey.restype = wintypes.BOOL
_user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.UnregisterHotKey.restype = wintypes.BOOL
_user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.PostThreadMessageW.restype = wintypes.BOOL
_user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
_user32.GetMessageW.restype = wintypes.BOOL
_user32.PeekMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
    wintypes.UINT,
]
_user32.PeekMessageW.restype = wintypes.BOOL
_shell32.Shell_NotifyIconGetRect.argtypes = [
    ctypes.POINTER(_NOTIFYICONIDENTIFIER),
    ctypes.POINTER(wintypes.RECT),
]
_shell32.Shell_NotifyIconGetRect.restype = ctypes.c_long

_SPECIAL_VKS = {
    "space": 0x20,
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "insert": 0x2D,
    "ins": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
}


@dataclass
class AppConfig:
    name: str
    ip: str
    token: str
    model: str
    hotkey: str
    auto_turn_on: bool
    use_miot: bool = True


def get_default_data_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / APP_NAME
    return Path.home() / f".{APP_NAME.lower()}"


def get_resource_path(rel_path: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / rel_path


def resolve_paths(config_override: str | None = None) -> tuple[Path, Path]:
    if config_override:
        cfg_path = Path(config_override).expanduser().resolve()
        log_path = cfg_path.parent / "run.log"
    else:
        data_dir = get_default_data_dir()
        cfg_path = data_dir / "config.json"
        log_path = data_dir / "run.log"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    return cfg_path, log_path


def setup_logger(log_path: Path) -> logging.Logger:
    logger = logging.getLogger("milight_tray")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)

    if sys.stdout is not None:
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(fmt)
        logger.addHandler(stream_handler)

    return logger


def sanitize_error(err: Exception, token: str = "") -> str:
    msg = f"{type(err).__name__}: {err}"
    if token:
        msg = msg.replace(token, "***")
    return msg


def _parse_bool(raw: object, default: bool = True) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return default
    return str(raw).strip().lower() not in ("false", "0", "no", "off")


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    try:
        tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass
        raise


def load_config(cfg_path: Path) -> AppConfig | None:
    """读取有效设备配置；若不存在或尚未绑定设备，返回 None 以触发首次扫码引导。"""
    if not cfg_path.exists():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    ip = str(data.get("ip", "")).strip()
    token = str(data.get("token", "")).strip()
    if not ip or not re.fullmatch(r"[0-9a-fA-F]{32}", token):
        return None

    name = str(data.get("name", "")).strip() or DEFAULT_TITLE
    model = str(data.get("model", "")).strip().lower()
    raw_hotkey = data.get("hotkey")
    hotkey = str(raw_hotkey).strip() if raw_hotkey is not None and str(raw_hotkey).strip() else DEFAULT_HOTKEY
    auto_turn_on = _parse_bool(data.get("auto_turn_on"), default=True)
    use_miot = _parse_bool(data.get("use_miot"), default=True)

    return AppConfig(
        name=name,
        ip=ip,
        token=token,
        model=model,
        hotkey=hotkey,
        auto_turn_on=auto_turn_on,
        use_miot=use_miot,
    )


def merge_config(cfg_path: Path, updates: dict) -> None:
    """安全合并写入 config.json（保留已有字段，原子替换）。"""
    existing: dict = {}
    if cfg_path.exists():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}

    existing.update(updates)
    _atomic_write_json(cfg_path, existing)


def shorten_title(name: str, max_chars: int = 8) -> str:
    clean = name.strip() or DEFAULT_TITLE
    return clean if len(clean) <= max_chars else clean[: max_chars - 1] + "…"


def parse_hotkey(spec: str) -> tuple[int, int] | None:
    parts = [p.strip().lower() for p in spec.split("+") if p.strip()]
    if not parts:
        return None

    mods = 0
    vk: int | None = None
    for part in parts:
        if part in ("ctrl", "control"):
            mods |= MOD_CONTROL
        elif part == "alt":
            mods |= MOD_ALT
        elif part == "shift":
            mods |= MOD_SHIFT
        elif part in ("win", "windows", "super", "meta"):
            mods |= MOD_WIN
        elif vk is None:
            if len(part) == 1 and "a" <= part <= "z":
                vk = ord(part.upper())
            elif len(part) == 1 and "0" <= part <= "9":
                vk = ord(part)
            elif part.startswith("f") and part[1:].isdigit():
                num = int(part[1:])
                if 1 <= num <= 24:
                    vk = 0x6F + num
            elif part in _SPECIAL_VKS:
                vk = _SPECIAL_VKS[part]
            else:
                return None
        else:
            return None

    if vk is None:
        return None
    if mods == 0 and not (0x70 <= vk <= 0x87):
        return None
    return mods, vk


def _autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    runner = pythonw if pythonw.exists() else exe
    return f'"{runner}" "{Path(__file__).resolve()}"'


def is_autostart_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, AUTOSTART_REG_NAME)
            return bool(str(val).strip())
    except FileNotFoundError:
        return False
    except Exception:
        return False


def set_autostart_enabled(enabled: bool) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, AUTOSTART_REG_NAME, 0, winreg.REG_SZ, _autostart_command())
        else:
            try:
                winreg.DeleteValue(key, AUTOSTART_REG_NAME)
            except FileNotFoundError:
                pass


def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def acquire_single_instance_mutex() -> int | None:
    handle = _kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        return None
    if _kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        _kernel32.CloseHandle(handle)
        return None
    return handle


def is_light_taskbar() -> bool:
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "SystemUsesLightTheme")
            return bool(val)
    except Exception:
        return False


def make_tray_icon_image(light_taskbar: bool) -> Image.Image:
    size = 128
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    color = (28, 28, 28, 245) if light_taskbar else (245, 245, 245, 245)
    soft_color = (28, 28, 28, 175) if light_taskbar else (245, 245, 245, 175)

    draw.rounded_rectangle((54, 24, 74, 42), radius=5, outline=color, width=8)
    draw.rounded_rectangle((12, 42, 116, 62), radius=10, fill=color)
    draw.line((32, 78, 22, 106), fill=soft_color, width=8)
    draw.line((64, 78, 64, 108), fill=soft_color, width=8)
    draw.line((96, 78, 106, 106), fill=soft_color, width=8)

    return img.resize((64, 64), Image.Resampling.LANCZOS)


def make_sun_icon(size: int, color: tuple[int, int, int, int]) -> Image.Image:
    s = size * 4
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    c = s / 2
    r = s * 0.19
    w = max(4, int(s * 0.08))
    d.ellipse((c - r, c - r, c + r, c + r), outline=color, width=w)
    for i in range(8):
        ang = i * math.pi / 4
        x1 = c + math.cos(ang) * s * 0.30
        y1 = c + math.sin(ang) * s * 0.30
        x2 = c + math.cos(ang) * s * 0.43
        y2 = c + math.sin(ang) * s * 0.43
        d.line((x1, y1, x2, y2), fill=color, width=w)
    return img.resize((size, size), Image.Resampling.LANCZOS)


def make_colortemp_icon(size: int, color: tuple[int, int, int, int]) -> Image.Image:
    s = size * 4
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = int(s * 0.14)
    w = max(4, int(s * 0.09))
    d.ellipse((pad, pad, s - pad, s - pad), outline=color, width=w)
    d.pieslice((pad, pad, s - pad, s - pad), start=90, end=270, fill=(255, 190, 92, 235))
    d.pieslice((pad, pad, s - pad, s - pad), start=270, end=90, fill=(176, 218, 255, 225))
    inner = int(s * 0.25)
    d.ellipse((inner, inner, s - inner, s - inner), fill=(32, 32, 32, 255))
    return img.resize((size, size), Image.Resampling.LANCZOS)


def lerp_rgb(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return (
        int(round(c1[0] + (c2[0] - c1[0]) * t)),
        int(round(c1[1] + (c2[1] - c1[1]) * t)),
        int(round(c1[2] + (c2[2] - c1[2]) * t)),
    )


def make_gradient_rail_image(width: int, height: int) -> Image.Image:
    sw, sh = width * 2, height * 2
    warm = (255, 180, 84)
    neutral = (255, 246, 228)
    cool = (168, 214, 255)

    grad = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    px = grad.load()
    for x in range(sw):
        t = x / max(1, sw - 1)
        rgb = lerp_rgb(warm, neutral, t * 2) if t <= 0.5 else lerp_rgb(neutral, cool, (t - 0.5) * 2)
        rgba = (rgb[0], rgb[1], rgb[2], 235)
        for y in range(sh):
            px[x, y] = rgba

    mask = Image.new("L", (sw, sh), 0)
    md = ImageDraw.Draw(mask)
    md.rounded_rectangle((0, 0, sw - 1, sh - 1), radius=sh // 2, fill=255)

    out = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    out.paste(grad, (0, 0), mask)
    return out.resize((width, height), Image.Resampling.LANCZOS)


def get_work_area() -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    if _user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
        return rect.left, rect.top, rect.right, rect.bottom
    return 0, 0, 1920, 1040


def get_top_hwnd(widget: tk.Tk) -> int:
    wid = widget.winfo_id()
    parent = _user32.GetParent(wid)
    return parent if parent else wid


def apply_win11_style(hwnd: int) -> None:
    try:
        ex_style = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        ex_style = (ex_style | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
        _user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style)
    except Exception:
        pass

    try:
        dwm = ctypes.windll.dwmapi
        dark = ctypes.c_int(1)
        dwm.DwmSetWindowAttribute(
            hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(dark), ctypes.sizeof(dark)
        )
        corner = ctypes.c_int(DWMWCP_ROUND)
        dwm.DwmSetWindowAttribute(
            hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(corner), ctypes.sizeof(corner)
        )
        border = ctypes.c_uint(BORDER_COLOR_REF)
        dwm.DwmSetWindowAttribute(
            hwnd, DWMWA_BORDER_COLOR, ctypes.byref(border), ctypes.sizeof(border)
        )
    except Exception:
        pass


def test_lan_device(dev: XiaomiDevice) -> tuple[bool, bool, str]:
    """测试设备局域网连通性并探测是否支持 MIoT 规格。返回 (成功, use_miot, 摘要信息)。"""
    try:
        client = Device(ip=dev.ip, token=dev.token, timeout=TIMEOUT_SECONDS)
        info = client.info()
        use_miot = True
        try:
            res = client.send(
                "get_properties",
                [{"did": "probe-2-1", "siid": MIOT_LIGHT_SIID, "piid": MIOT_POWER_PIID}],
            )
            if not (isinstance(res, list) and res and res[0].get("code") == 0):
                use_miot = False
        except Exception:
            use_miot = False
        return True, use_miot, f"{info.model or dev.model} fw={info.firmware_version}"
    except Exception as exc:
        return False, True, sanitize_error(exc, dev.token)


@dataclass
class DeviceSnapshot:
    online: bool
    power: bool | None = None
    brightness: int | None = None
    color_temp: int | None = None
    from_refresh: bool = False


class LightWorker:
    """单后台线程 + 最新值合并队列，避免任何 UI 阻塞与指令堆积。"""

    def __init__(
        self,
        ip: str,
        token: str,
        use_miot: bool,
        logger: logging.Logger,
        on_snapshot: Callable[[DeviceSnapshot], None],
        turn_on_on_start: bool = False,
    ) -> None:
        self._ip = ip
        self._token = token
        self._use_miot = use_miot
        self._logger = logger
        self._on_snapshot = on_snapshot
        self._device = Device(ip=ip, token=token, timeout=TIMEOUT_SECONDS)

        self._cond = threading.Condition()
        self._stop = False
        self._pending_turn_on = turn_on_on_start
        self._pending_refresh = not turn_on_on_start
        self._pending_power: bool | None = None
        self._pending_brightness: int | None = None
        self._pending_colortemp: int | None = None

        self._thread = threading.Thread(target=self._run, name="miio-worker", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        self._thread.join(timeout=1.5)

    def update_device(self, ip: str, token: str, use_miot: bool) -> None:
        with self._cond:
            self._ip = ip
            self._token = token
            self._use_miot = use_miot
            self._device = Device(ip=ip, token=token, timeout=TIMEOUT_SECONDS)
            self._pending_power = None
            self._pending_brightness = None
            self._pending_colortemp = None
            self._pending_turn_on = False
            self._pending_refresh = True
            self._cond.notify()

    def request_refresh(self) -> None:
        with self._cond:
            self._pending_refresh = True
            self._cond.notify()

    def set_power(self, on: bool) -> None:
        with self._cond:
            self._pending_power = bool(on)
            self._cond.notify()

    def set_brightness(self, value: int) -> None:
        clamped = max(BRIGHTNESS_MIN, min(BRIGHTNESS_MAX, int(value)))
        with self._cond:
            self._pending_brightness = clamped
            self._cond.notify()

    def set_colortemp(self, value: int) -> None:
        clamped = max(COLORTEMP_MIN, min(COLORTEMP_MAX, int(value)))
        with self._cond:
            self._pending_colortemp = clamped
            self._cond.notify()

    def _run_turn_on_with_retry(self) -> bool:
        for attempt in range(1, TURN_ON_RETRIES + 1):
            with self._cond:
                if self._stop:
                    return False
                dev = self._device
                ip = self._ip
                token = self._token
                use_miot = self._use_miot
            try:
                self._logger.info("启动自动开灯：第 %d/%d 次连接 %s ...", attempt, TURN_ON_RETRIES, ip)
                info = dev.info()
                if use_miot:
                    res = dev.send(
                        "set_properties",
                        [{"did": "set-2-1", "siid": MIOT_LIGHT_SIID, "piid": MIOT_POWER_PIID, "value": True}],
                    )
                    ok = isinstance(res, list) and res and res[0].get("code") == 0
                else:
                    res = dev.send("set_power", ["on"])
                    ok = isinstance(res, list) and res and str(res[0]).lower() == "ok"

                if ok:
                    self._logger.info(
                        "启动自动开灯成功 (model=%s fw=%s)",
                        str(info.model or "").strip().lower(),
                        info.firmware_version,
                    )
                    return True
                raise RuntimeError(f"开灯指令返回异常: {res}")
            except Exception as exc:
                self._logger.warning("启动自动开灯第 %d/%d 次失败: %s", attempt, TURN_ON_RETRIES, sanitize_error(exc, token))
                if attempt < TURN_ON_RETRIES:
                    with self._cond:
                        if self._cond.wait(timeout=TURN_ON_RETRY_INTERVAL) and self._stop:
                            return False
        self._logger.error("启动自动开灯连续 %d 次失败，已切换为离线状态", TURN_ON_RETRIES)
        return False

    def _read_state(self, from_refresh: bool = True) -> None:
        with self._cond:
            dev = self._device
            token = self._token
            use_miot = self._use_miot
        try:
            if use_miot:
                res = dev.send(
                    "get_properties",
                    [
                        {"did": "get-2-1", "siid": MIOT_LIGHT_SIID, "piid": MIOT_POWER_PIID},
                        {"did": "get-2-2", "siid": MIOT_LIGHT_SIID, "piid": MIOT_BRIGHTNESS_PIID},
                        {"did": "get-2-3", "siid": MIOT_LIGHT_SIID, "piid": MIOT_COLORTEMP_PIID},
                    ],
                )
                values: dict[int, object] = {}
                if isinstance(res, list):
                    for item in res:
                        if isinstance(item, dict) and item.get("code") == 0:
                            values[int(item.get("piid", -1))] = item.get("value")
                power = bool(values[MIOT_POWER_PIID]) if MIOT_POWER_PIID in values else None
                bri = int(values[MIOT_BRIGHTNESS_PIID]) if MIOT_BRIGHTNESS_PIID in values else None
                ct = int(values[MIOT_COLORTEMP_PIID]) if MIOT_COLORTEMP_PIID in values else None
            else:
                res = dev.send("get_prop", ["power", "bright", "ct"])
                power = (str(res[0]).lower() == "on") if isinstance(res, list) and len(res) >= 1 else None
                bri = int(res[1]) if isinstance(res, list) and len(res) >= 2 and str(res[1]).isdigit() else None
                ct = int(res[2]) if isinstance(res, list) and len(res) >= 3 and str(res[2]).isdigit() else None

            self._on_snapshot(DeviceSnapshot(online=True, power=power, brightness=bri, color_temp=ct, from_refresh=from_refresh))
        except Exception as exc:
            self._logger.warning("读取设备状态失败: %s", sanitize_error(exc, token))
            self._on_snapshot(DeviceSnapshot(online=False, from_refresh=from_refresh))

    def _send_prop(self, piid: int, value: object, label: str) -> bool:
        with self._cond:
            dev = self._device
            token = self._token
            use_miot = self._use_miot
        try:
            if use_miot:
                res = dev.send(
                    "set_properties",
                    [{"did": f"set-2-{piid}", "siid": MIOT_LIGHT_SIID, "piid": piid, "value": value}],
                )
                if isinstance(res, list) and res and res[0].get("code") == 0:
                    return True
            else:
                if piid == MIOT_POWER_PIID:
                    res = dev.send("set_power", ["on" if value else "off"])
                elif piid == MIOT_BRIGHTNESS_PIID:
                    res = dev.send("set_bright", [int(value)])
                else:
                    res = dev.send("set_ct_abx", [int(value), "smooth", 200])
                if isinstance(res, list) and res and str(res[0]).lower() == "ok":
                    return True
            self._logger.warning("设置 %s 返回异常: %s", label, res)
            return False
        except Exception as exc:
            self._logger.warning("设置 %s 失败: %s", label, sanitize_error(exc, token))
            self._on_snapshot(DeviceSnapshot(online=False))
            return False

    def _run(self) -> None:
        while True:
            with self._cond:
                while (
                    not self._stop
                    and not self._pending_turn_on
                    and not self._pending_refresh
                    and self._pending_power is None
                    and self._pending_brightness is None
                    and self._pending_colortemp is None
                ):
                    self._cond.wait()

                if self._stop:
                    return

                do_turn_on = self._pending_turn_on
                self._pending_turn_on = False

                power = self._pending_power
                self._pending_power = None

                bri = self._pending_brightness
                self._pending_brightness = None

                ct = self._pending_colortemp
                self._pending_colortemp = None

                do_refresh = self._pending_refresh
                self._pending_refresh = False

            if do_turn_on:
                ok = self._run_turn_on_with_retry()
                if ok:
                    self._read_state(from_refresh=True)
                else:
                    self._on_snapshot(DeviceSnapshot(online=False, from_refresh=True))
                continue

            if power is not None:
                if self._send_prop(MIOT_POWER_PIID, power, "power"):
                    self._on_snapshot(DeviceSnapshot(online=True, power=power))

            if bri is not None:
                if self._send_prop(MIOT_BRIGHTNESS_PIID, bri, "brightness"):
                    self._on_snapshot(DeviceSnapshot(online=True, brightness=bri))

            if ct is not None:
                if self._send_prop(MIOT_COLORTEMP_PIID, ct, "color_temp"):
                    self._on_snapshot(DeviceSnapshot(online=True, color_temp=ct))

            if do_refresh and power is None and bri is None and ct is None:
                self._read_state(from_refresh=True)


class ToggleSwitch(tk.Canvas):
    def __init__(self, master: tk.Widget, scale: float, on_toggle: Callable[[bool], None]) -> None:
        self._cw = int(round(42 * scale))
        self._ch = int(round(22 * scale))
        self._s = scale
        super().__init__(
            master,
            width=self._cw,
            height=self._ch,
            bg=BG_COLOR,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._on = False
        self._on_toggle = on_toggle
        self.bind("<Button-1>", self._handle_click)
        self._draw()

    def set_state(self, on: bool) -> None:
        self._on = bool(on)
        self._draw()

    def _handle_click(self, _event: tk.Event) -> None:
        self._on = not self._on
        self._draw()
        self._on_toggle(self._on)

    def _draw_pill(self, x1: float, y1: float, x2: float, y2: float, fill: str, outline: str, width: float) -> None:
        r = (y2 - y1) / 2
        self.create_arc(x1, y1, x1 + 2 * r, y2, start=90, extent=180, fill=fill, outline=outline, width=width, style="pieslice")
        self.create_arc(x2 - 2 * r, y1, x2, y2, start=270, extent=180, fill=fill, outline=outline, width=width, style="pieslice")
        self.create_rectangle(x1 + r, y1, x2 - r, y2, fill=fill, outline="")
        if outline:
            self.create_line(x1 + r, y1, x2 - r, y1, fill=outline, width=width)
            self.create_line(x1 + r, y2, x2 - r, y2, fill=outline, width=width)

    def _draw(self) -> None:
        self.delete("all")
        pad = max(1, int(round(1 * self._s)))
        x1, y1, x2, y2 = pad, pad, self._cw - pad, self._ch - pad
        if self._on:
            self._draw_pill(x1, y1, x2, y2, fill=ACCENT_COLOR, outline=ACCENT_COLOR, width=1)
            knob_d = (y2 - y1) - 6 * self._s
            kx2 = x2 - 3 * self._s
            kx1 = kx2 - knob_d
            ky1 = y1 + 3 * self._s
            self.create_oval(kx1, ky1, kx2, ky1 + knob_d, fill="#111111", outline="")
        else:
            self._draw_pill(x1, y1, x2, y2, fill=TOGGLE_OFF_BG, outline=TOGGLE_OFF_BORDER, width=max(1, int(round(1.2 * self._s))))
            knob_d = (y2 - y1) - 8 * self._s
            kx1 = x1 + 4 * self._s
            ky1 = y1 + 4 * self._s
            self.create_oval(kx1, ky1, kx1 + knob_d, ky1 + knob_d, fill=TOGGLE_OFF_KNOB, outline="")


class MinimalSlider(tk.Canvas):
    def __init__(
        self,
        master: tk.Widget,
        width: int,
        height: int,
        scale: float,
        min_val: int,
        max_val: int,
        initial: int,
        on_change: Callable[[int], None],
        gradient: bool = False,
        wheel_step: int = 5,
    ) -> None:
        super().__init__(
            master,
            width=width,
            height=height,
            bg=BG_COLOR,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._cw = width
        self._ch = height
        self._s = scale
        self._min = min_val
        self._max = max_val
        self._val = initial
        self._on_change = on_change
        self._gradient = gradient
        self._wheel_step = wheel_step

        self._pad_x = int(round(10 * scale))
        self._track_h = max(4, int(round(4 * scale)))
        self._thumb_r = int(round(8.5 * scale))
        self._dragging = False
        self._hover = False
        self._grad_photo: ImageTk.PhotoImage | None = None

        if self._gradient:
            track_w = max(10, self._cw - 2 * self._pad_x)
            pil_grad = make_gradient_rail_image(track_w, max(6, int(round(5 * scale))))
            self._grad_photo = ImageTk.PhotoImage(pil_grad)

        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<MouseWheel>", self._on_wheel)
        self._draw()

    @property
    def dragging(self) -> bool:
        return self._dragging

    def set_value(self, value: int) -> None:
        clamped = max(self._min, min(self._max, int(value)))
        if clamped != self._val:
            self._val = clamped
            self._draw()

    def _x_to_val(self, x: float) -> int:
        left = self._pad_x
        right = self._cw - self._pad_x
        ratio = max(0.0, min(1.0, (x - left) / max(1, right - left)))
        return int(round(self._min + ratio * (self._max - self._min)))

    def _val_to_x(self) -> float:
        left = self._pad_x
        right = self._cw - self._pad_x
        ratio = (self._val - self._min) / max(1, self._max - self._min)
        return left + ratio * (right - left)

    def _update_from_x(self, x: float) -> None:
        new_val = self._x_to_val(x)
        if new_val != self._val:
            self._val = new_val
            self._draw()
            self._on_change(new_val)

    def _on_press(self, event: tk.Event) -> None:
        self._dragging = True
        self._update_from_x(event.x)

    def _on_drag(self, event: tk.Event) -> None:
        if self._dragging:
            self._update_from_x(event.x)

    def _on_release(self, _event: tk.Event) -> None:
        self._dragging = False
        self._draw()

    def _on_enter(self, _event: tk.Event) -> None:
        self._hover = True
        self._draw()

    def _on_leave(self, _event: tk.Event) -> None:
        self._hover = False
        self._draw()

    def _on_wheel(self, event: tk.Event) -> None:
        delta = self._wheel_step if event.delta > 0 else -self._wheel_step
        new_val = max(self._min, min(self._max, self._val + delta))
        if new_val != self._val:
            self._val = new_val
            self._draw()
            self._on_change(new_val)

    def _draw_rail_segment(self, x1: float, x2: float, cy: float, h: float, color: str) -> None:
        if x2 - x1 < 1:
            return
        r = h / 2
        if x2 - x1 < h:
            self.create_oval(x1, cy - r, x2, cy + r, fill=color, outline="")
            return
        self.create_line(x1 + r, cy, x2 - r, cy, fill=color, width=h, capstyle="round")

    def _draw(self) -> None:
        self.delete("all")
        cy = self._ch / 2
        left = self._pad_x
        right = self._cw - self._pad_x
        cx = self._val_to_x()

        if self._gradient and self._grad_photo is not None:
            self.create_image(left, cy, image=self._grad_photo, anchor="w")
        else:
            self._draw_rail_segment(left, right, cy, self._track_h, RAIL_BG)
            self._draw_rail_segment(left, cx, cy, self._track_h, ACCENT_COLOR)

        r = self._thumb_r
        self.create_oval(cx - r, cy - r, cx + r, cy + r, fill=THUMB_OUTER, outline=THUMB_BORDER, width=1)
        if self._gradient:
            ratio = (self._val - self._min) / max(1, self._max - self._min)
            dot_rgb = (
                lerp_rgb((255, 180, 84), (255, 246, 228), ratio * 2)
                if ratio <= 0.5
                else lerp_rgb((255, 246, 228), (168, 214, 255), (ratio - 0.5) * 2)
            )
            dot_color = f"#{dot_rgb[0]:02x}{dot_rgb[1]:02x}{dot_rgb[2]:02x}"
        else:
            dot_color = ACCENT_COLOR

        ir = int(round((5.2 if (self._dragging or self._hover) else 4.2) * self._s))
        self.create_oval(cx - ir, cy - ir, cx + ir, cy + ir, fill=dot_color, outline="")


class Win32InputHelper:
    """单后台 Win32 消息线程：同时托管全局热键 (RegisterHotKey) 与托盘滚轮钩子 (WH_MOUSE_LL)。"""

    def __init__(
        self,
        tray_icon: pystray.Icon,
        hotkey_spec: str,
        logger: logging.Logger,
        on_hotkey: Callable[[], None],
        on_wheel: Callable[[int], None],
    ) -> None:
        self._tray = tray_icon
        self._hotkey_spec = hotkey_spec
        self._logger = logger
        self._on_hotkey = on_hotkey
        self._on_wheel = on_wheel

        self._thread_id: int | None = None
        self._ready = threading.Event()
        self._stop_requested = False
        self._hook_handle: int | None = None
        self._hotkey_registered = False
        self._mouse_proc = _HOOKPROC(self._ll_mouse_proc)
        self._thread = threading.Thread(target=self._run, name="win32-input", daemon=True)

    def start(self) -> None:
        self._thread.start()
        self._ready.wait(timeout=1.0)

    def stop(self) -> None:
        self._stop_requested = True
        tid = self._thread_id
        if tid:
            _user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
        self._thread.join(timeout=1.5)

    def _get_tray_rect(self) -> tuple[int, int, int, int] | None:
        hwnd = getattr(self._tray, "_hwnd", None)
        if not hwnd:
            return None
        # pystray 0.19.5 的 _message 误传 hID 而非 uID，实际注册 uID=0；回退 id(tray) 兼容未来版本。
        rect = wintypes.RECT()
        for uid in (0, id(self._tray) & 0xFFFFFFFF):
            ident = _NOTIFYICONIDENTIFIER()
            ident.cbSize = ctypes.sizeof(_NOTIFYICONIDENTIFIER)
            ident.hWnd = hwnd
            ident.uID = uid
            hr = _shell32.Shell_NotifyIconGetRect(ctypes.byref(ident), ctypes.byref(rect))
            if hr == 0:
                return rect.left, rect.top, rect.right, rect.bottom
        return None

    def _ll_mouse_proc(self, n_code: int, w_param: int, l_param: int) -> int:
        if n_code >= 0 and w_param == WM_MOUSEWHEEL and l_param:
            try:
                info = ctypes.cast(l_param, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                rect = self._get_tray_rect()
                if rect is not None:
                    left, top, right, bottom = rect
                    tol = TRAY_RECT_TOLERANCE_PX
                    if (left - tol <= info.pt.x <= right + tol) and (top - tol <= info.pt.y <= bottom + tol):
                        delta_raw = ctypes.c_short((info.mouseData >> 16) & 0xFFFF).value
                        if delta_raw != 0:
                            step = WHEEL_BRIGHTNESS_STEP if delta_raw > 0 else -WHEEL_BRIGHTNESS_STEP
                            self._on_wheel(step)
                            return 1
            except Exception:
                pass
        return _user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

    def _run(self) -> None:
        self._thread_id = _kernel32.GetCurrentThreadId()
        msg = wintypes.MSG()
        _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)
        self._ready.set()

        if self._stop_requested:
            return

        try:
            parsed = parse_hotkey(self._hotkey_spec)
            if parsed is None:
                self._logger.warning("全局热键配置无效，已跳过注册: %s", self._hotkey_spec)
            else:
                mods, vk = parsed
                if _user32.RegisterHotKey(None, HOTKEY_ID, mods | MOD_NOREPEAT, vk):
                    self._hotkey_registered = True
                    self._logger.info("全局热键已注册: %s", self._hotkey_spec)
                else:
                    err = _kernel32.GetLastError()
                    self._logger.warning("全局热键注册失败（可能已被占用）: %s (err=%d)", self._hotkey_spec, err)

            hook = _user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_proc, None, 0)
            if hook:
                self._hook_handle = hook
                self._logger.info("托盘滚轮调亮度钩子已就绪")
            else:
                err = _kernel32.GetLastError()
                self._logger.warning("托盘滚轮钩子安装失败 (err=%d)", err)

            while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                    self._on_hotkey()
        except Exception as exc:
            self._logger.warning("Win32 输入监听线程异常: %s", exc)
        finally:
            if self._hotkey_registered:
                _user32.UnregisterHotKey(None, HOTKEY_ID)
                self._hotkey_registered = False
                self._logger.info("全局热键已注销")
            if self._hook_handle:
                _user32.UnhookWindowsHookEx(self._hook_handle)
                self._hook_handle = None
                self._logger.info("托盘滚轮钩子已卸载")


class LightTrayApp:
    def __init__(self, root: tk.Tk, cfg_path: Path, cfg: AppConfig, logger: logging.Logger) -> None:
        self._root = root
        self._cfg_path = cfg_path
        self._cfg = cfg
        self._logger = logger
        self._ui_queue: queue.Queue[DeviceSnapshot | tuple[object, ...]] = queue.Queue()

        self._display_title = shorten_title(cfg.name)
        self._online: bool | None = None
        self._power = False
        self._brightness = 80
        self._colortemp = 4000
        self._auto_turn_on = cfg.auto_turn_on

        self._visible = False
        self._last_hide_time = 0.0
        self._shown_time = 0.0
        self._last_send_time = 0.0
        self._bri_after_id: str | None = None
        self._ct_after_id: str | None = None
        self._focus_watch_id: str | None = None
        self._pairing_open = False
        self._exiting = False
        self._current_light_taskbar = is_light_taskbar()

        self._worker = LightWorker(
            ip=cfg.ip,
            token=cfg.token,
            use_miot=cfg.use_miot,
            logger=logger,
            on_snapshot=lambda snap: self._ui_queue.put(snap),
            turn_on_on_start=self._auto_turn_on,
        )

        # 配置 Flyout 主窗口
        self._root.withdraw()
        self._root.title(self._display_title)
        self._root.configure(bg=BG_COLOR)
        self._root.overrideredirect(True)
        self._root.attributes("-topmost", True)
        self._root.attributes("-alpha", 0.94)

        self._scale = max(1.0, self._root.winfo_fpixels("1i") / 96.0)
        self._panel_w = int(round(320 * self._scale))
        self._panel_h = int(round(138 * self._scale))

        self._build_ui()
        self._root.bind("<Escape>", lambda _e: self._hide_panel())
        self._root.update_idletasks()
        self._hwnd = get_top_hwnd(self._root)
        apply_win11_style(self._hwnd)

        # 构建系统托盘菜单
        menu = pystray.Menu(
            pystray.MenuItem("显示面板", self._tray_left_click, default=True, visible=False),
            pystray.MenuItem("开/关灯", self._tray_toggle_power),
            pystray.MenuItem("重新绑定设备", self._tray_rebind),
            pystray.MenuItem(
                "随 Windows 开机自启",
                self._tray_toggle_autostart,
                checked=lambda _item: is_autostart_enabled(),
            ),
            pystray.MenuItem("退出", self._tray_quit),
        )
        self._tray = pystray.Icon(
            "milight_tray",
            icon=make_tray_icon_image(self._current_light_taskbar),
            title=self._display_title,
            menu=menu,
        )
        self._input_helper = Win32InputHelper(
            tray_icon=self._tray,
            hotkey_spec=cfg.hotkey,
            logger=logger,
            on_hotkey=lambda: self._ui_queue.put(("toggle_power",)),
            on_wheel=lambda step: self._ui_queue.put(("wheel_brightness", step)),
        )

    def _build_ui(self) -> None:
        s = self._scale
        pad_x = int(round(18 * s))
        pad_y = int(round(14 * s))

        container = tk.Frame(self._root, bg=BG_COLOR)
        container.pack(fill="both", expand=True, padx=pad_x, pady=pad_y)

        # 顶部一行：名称 + 离线状态 + 迷你开机自启开灯开关 + 主开关
        header = tk.Frame(container, bg=BG_COLOR)
        header.pack(fill="x", pady=(0, int(round(10 * s))))

        title_wrap = tk.Frame(header, bg=BG_COLOR)
        title_wrap.pack(side="left", anchor="w")

        self._title_lbl = tk.Label(
            title_wrap,
            text=self._display_title,
            font=(FONT_FAMILY, 10, "bold"),
            fg=TEXT_PRIMARY,
            bg=BG_COLOR,
        )
        self._title_lbl.pack(side="left")

        self._status_lbl = tk.Label(
            title_wrap,
            text="",
            font=(FONT_FAMILY, 8),
            fg=TEXT_OFFLINE,
            bg=BG_COLOR,
        )
        self._status_lbl.pack(side="left", padx=(int(round(6 * s)), 0))

        self._toggle = ToggleSwitch(header, scale=s, on_toggle=self._on_power_toggled)
        self._toggle.pack(side="right", anchor="center")

        auto_wrap = tk.Frame(header, bg=BG_COLOR)
        auto_wrap.pack(side="right", anchor="center", padx=(0, int(round(10 * s))))

        tk.Label(
            auto_wrap,
            text="开机自动开灯",
            font=(FONT_FAMILY, 7),
            fg=TEXT_MUTED,
            bg=BG_COLOR,
        ).pack(side="left", padx=(0, int(round(4 * s))))

        self._auto_toggle = ToggleSwitch(auto_wrap, scale=s * 0.68, on_toggle=self._on_auto_turn_on_toggled)
        self._auto_toggle.set_state(self._auto_turn_on)
        self._auto_toggle.pack(side="left", anchor="center")

        # 亮度行
        bri_row = tk.Frame(container, bg=BG_COLOR)
        bri_row.pack(fill="x", pady=(0, int(round(8 * s))))

        icon_px = max(16, int(round(18 * s)))
        self._sun_photo = ImageTk.PhotoImage(make_sun_icon(icon_px, (230, 230, 230, 235)))
        tk.Label(bri_row, image=self._sun_photo, bg=BG_COLOR).pack(side="left", padx=(0, int(round(8 * s))))

        slider_w = int(round(206 * s))
        slider_h = int(round(26 * s))
        self._bri_slider = MinimalSlider(
            bri_row,
            width=slider_w,
            height=slider_h,
            scale=s,
            min_val=BRIGHTNESS_MIN,
            max_val=BRIGHTNESS_MAX,
            initial=self._brightness,
            on_change=self._on_brightness_changed,
            gradient=False,
            wheel_step=5,
        )
        self._bri_slider.pack(side="left", fill="x", expand=True)

        self._bri_lbl = tk.Label(
            bri_row,
            text=f"{self._brightness}%",
            width=5,
            anchor="e",
            font=(FONT_FAMILY, 9),
            fg=TEXT_SECONDARY,
            bg=BG_COLOR,
        )
        self._bri_lbl.pack(side="right", padx=(int(round(6 * s)), 0))

        # 色温行
        ct_row = tk.Frame(container, bg=BG_COLOR)
        ct_row.pack(fill="x")

        self._ct_photo = ImageTk.PhotoImage(make_colortemp_icon(icon_px, (230, 230, 230, 235)))
        tk.Label(ct_row, image=self._ct_photo, bg=BG_COLOR).pack(side="left", padx=(0, int(round(8 * s))))

        self._ct_slider = MinimalSlider(
            ct_row,
            width=slider_w,
            height=slider_h,
            scale=s,
            min_val=COLORTEMP_MIN,
            max_val=COLORTEMP_MAX,
            initial=self._colortemp,
            on_change=self._on_colortemp_changed,
            gradient=True,
            wheel_step=100,
        )
        self._ct_slider.pack(side="left", fill="x", expand=True)

        self._ct_lbl = tk.Label(
            ct_row,
            text=f"{self._colortemp}K",
            width=5,
            anchor="e",
            font=(FONT_FAMILY, 9),
            fg=TEXT_SECONDARY,
            bg=BG_COLOR,
        )
        self._ct_lbl.pack(side="right", padx=(int(round(6 * s)), 0))

    def _on_auto_turn_on_toggled(self, enabled: bool) -> None:
        try:
            merge_config(self._cfg_path, {"auto_turn_on": bool(enabled)})
            self._auto_turn_on = bool(enabled)
            self._cfg.auto_turn_on = bool(enabled)
            self._logger.info("开机自动开灯已设为: %s", self._auto_turn_on)
        except Exception as exc:
            self._logger.warning("保存开机自动开灯配置失败: %s", exc)
            self._auto_toggle.set_state(self._auto_turn_on)

    def _position_bottom_right(self) -> None:
        _left, _top, right, bottom = get_work_area()
        margin = int(round(12 * self._scale))
        x = right - self._panel_w - margin
        y = bottom - self._panel_h - margin
        self._root.geometry(f"{self._panel_w}x{self._panel_h}+{x}+{y}")

    def _refresh_tray_appearance(self) -> None:
        light = is_light_taskbar()
        if light != self._current_light_taskbar:
            self._current_light_taskbar = light
            try:
                self._tray.icon = make_tray_icon_image(light)
            except Exception:
                pass

        if self._online is False:
            tip = f"{self._display_title} (离线)"
        elif self._online is True:
            if self._power:
                tip = f"{self._display_title} (已开启 · {self._brightness}%)"
            else:
                tip = f"{self._display_title} (已关闭)"
        else:
            tip = self._display_title
        try:
            self._tray.title = tip
        except Exception:
            pass

    def _show_panel(self) -> None:
        if self._exiting or self._pairing_open:
            return
        self._refresh_tray_appearance()
        self._position_bottom_right()
        self._root.deiconify()
        self._root.lift()
        self._root.attributes("-topmost", True)
        self._root.update_idletasks()
        apply_win11_style(self._hwnd)
        try:
            _user32.SetForegroundWindow(self._hwnd)
        except Exception:
            pass
        self._root.focus_force()

        self._visible = True
        self._shown_time = time.monotonic()
        self._worker.request_refresh()
        self._schedule_focus_watch()

    def _hide_panel(self) -> None:
        if not self._visible:
            return
        self._visible = False
        self._last_hide_time = time.monotonic()
        if self._focus_watch_id is not None:
            try:
                self._root.after_cancel(self._focus_watch_id)
            except Exception:
                pass
            self._focus_watch_id = None
        self._root.withdraw()

    def _schedule_focus_watch(self) -> None:
        if self._focus_watch_id is not None:
            try:
                self._root.after_cancel(self._focus_watch_id)
            except Exception:
                pass
        self._focus_watch_id = self._root.after(120, self._check_foreground)

    def _check_foreground(self) -> None:
        self._focus_watch_id = None
        if not self._visible:
            return
        if (
            time.monotonic() - self._shown_time > 0.25
            and not self._bri_slider.dragging
            and not self._ct_slider.dragging
        ):
            fg = _user32.GetForegroundWindow()
            inner_id = self._root.winfo_id()
            if fg not in (self._hwnd, inner_id):
                self._hide_panel()
                return
        self._schedule_focus_watch()

    def _toggle_panel(self) -> None:
        if self._visible:
            self._hide_panel()
        elif time.monotonic() - self._last_hide_time >= 0.25:
            self._show_panel()

    def _on_power_toggled(self, on: bool) -> None:
        self._power = on
        self._last_send_time = time.monotonic()
        self._refresh_tray_appearance()
        self._worker.set_power(on)

    def _on_brightness_changed(self, value: int) -> None:
        self._brightness = value
        self._bri_lbl.config(text=f"{value}%")
        self._last_send_time = time.monotonic()
        if self._bri_after_id is not None:
            try:
                self._root.after_cancel(self._bri_after_id)
            except Exception:
                pass
        self._bri_after_id = self._root.after(DEBOUNCE_MS, self._flush_brightness)

    def _flush_brightness(self) -> None:
        self._bri_after_id = None
        self._last_send_time = time.monotonic()
        self._refresh_tray_appearance()
        self._worker.set_brightness(self._brightness)

    def _on_colortemp_changed(self, value: int) -> None:
        self._colortemp = value
        self._ct_lbl.config(text=f"{value}K")
        self._last_send_time = time.monotonic()
        if self._ct_after_id is not None:
            try:
                self._root.after_cancel(self._ct_after_id)
            except Exception:
                pass
        self._ct_after_id = self._root.after(DEBOUNCE_MS, self._flush_colortemp)

    def _flush_colortemp(self) -> None:
        self._ct_after_id = None
        self._last_send_time = time.monotonic()
        self._worker.set_colortemp(self._colortemp)

    def _on_wheel_brightness(self, delta: int) -> None:
        new_val = max(BRIGHTNESS_MIN, min(BRIGHTNESS_MAX, self._brightness + delta))
        if new_val != self._brightness:
            self._bri_slider.set_value(new_val)
            self._on_brightness_changed(new_val)

    def _open_rebind_dialog(self) -> None:
        if self._pairing_open or self._exiting:
            return
        self._pairing_open = True
        self._hide_panel()
        last_probe: dict[str, bool] = {"use_miot": True}

        def _probe(dev: XiaomiDevice) -> tuple[bool, str]:
            ok, use_miot, msg = test_lan_device(dev)
            if ok:
                last_probe["use_miot"] = use_miot
            return ok, msg

        try:
            dlg = PairingDialog(self._root, scale=self._scale, test_connection=_probe)
            dev = dlg.show_modal()
            if dev is not None:
                use_miot = last_probe["use_miot"]
                merge_config(
                    self._cfg_path,
                    {
                        "name": dev.name,
                        "ip": dev.ip,
                        "token": dev.token,
                        "model": dev.model,
                        "use_miot": use_miot,
                    },
                )
                self._cfg.name = dev.name
                self._cfg.ip = dev.ip
                self._cfg.token = dev.token
                self._cfg.model = dev.model
                self._cfg.use_miot = use_miot
                self._display_title = shorten_title(dev.name)
                self._title_lbl.config(text=self._display_title)
                self._root.title(self._display_title)
                self._worker.update_device(dev.ip, dev.token, use_miot)
                self._logger.info("已重新绑定设备: name=%s ip=%s model=%s", dev.name, dev.ip, dev.model)
                self._refresh_tray_appearance()
        except Exception as exc:
            self._logger.warning("重新绑定设备失败: %s", exc)
        finally:
            self._pairing_open = False

    def _toggle_autostart(self) -> None:
        target = not is_autostart_enabled()
        try:
            set_autostart_enabled(target)
            self._logger.info("随 Windows 开机自启已设为: %s", target)
            try:
                self._tray.update_menu()
            except Exception:
                pass
        except Exception as exc:
            self._logger.warning("更新开机自启失败: %s", exc)

    def _apply_snapshot(self, snap: DeviceSnapshot) -> None:
        self._online = snap.online
        if not snap.online:
            self._status_lbl.config(text="离线")
            self._refresh_tray_appearance()
            return

        self._status_lbl.config(text="")
        suppress_slider_sync = snap.from_refresh and (
            self._bri_slider.dragging
            or self._ct_slider.dragging
            or (time.monotonic() - self._last_send_time < REFRESH_SUPPRESS_AFTER_SEND_SEC)
        )

        if snap.power is not None and not (
            snap.from_refresh and time.monotonic() - self._last_send_time < REFRESH_SUPPRESS_AFTER_SEND_SEC
        ):
            self._power = snap.power
            self._toggle.set_state(snap.power)

        if not suppress_slider_sync:
            if snap.brightness is not None:
                self._brightness = max(BRIGHTNESS_MIN, min(BRIGHTNESS_MAX, snap.brightness))
                self._bri_slider.set_value(self._brightness)
                self._bri_lbl.config(text=f"{self._brightness}%")
            if snap.color_temp is not None:
                self._colortemp = max(COLORTEMP_MIN, min(COLORTEMP_MAX, snap.color_temp))
                self._ct_slider.set_value(self._colortemp)
                self._ct_lbl.config(text=f"{self._colortemp}K")

        self._refresh_tray_appearance()

    def _drain_ui_queue(self) -> None:
        while True:
            try:
                item = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, tuple):
                cmd = item[0]
                if cmd == "toggle_panel":
                    self._toggle_panel()
                elif cmd == "toggle_power":
                    self._on_power_toggled(not self._power)
                    self._toggle.set_state(self._power)
                elif cmd == "wheel_brightness":
                    self._on_wheel_brightness(int(item[1]))
                elif cmd == "rebind":
                    self._open_rebind_dialog()
                elif cmd == "toggle_autostart":
                    self._toggle_autostart()
                elif cmd == "quit":
                    self._shutdown()
                    return
            else:
                self._apply_snapshot(item)

        if not self._exiting:
            self._root.after(60, self._drain_ui_queue)

    def _tray_left_click(self, _icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        self._ui_queue.put(("toggle_panel",))

    def _tray_toggle_power(self, _icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        self._ui_queue.put(("toggle_power",))

    def _tray_rebind(self, _icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        self._ui_queue.put(("rebind",))

    def _tray_toggle_autostart(self, _icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        self._ui_queue.put(("toggle_autostart",))

    def _tray_quit(self, _icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        self._ui_queue.put(("quit",))

    def _shutdown(self) -> None:
        if self._exiting:
            return
        self._exiting = True
        self._logger.info("托盘程序退出")
        self._input_helper.stop()
        self._worker.stop()
        try:
            self._tray.stop()
        except Exception:
            pass
        try:
            self._root.destroy()
        except Exception:
            pass

    def run(self) -> None:
        self._logger.info("托盘程序启动 (device=%s ip=%s)", self._cfg.name, self._cfg.ip)
        self._worker.start()
        tray_thread = threading.Thread(target=self._tray.run, name="pystray", daemon=True)
        tray_thread.start()
        self._input_helper.start()
        self._root.after(60, self._drain_ui_queue)
        self._root.mainloop()


def run_first_time_pairing(root: tk.Tk, cfg_path: Path, logger: logging.Logger) -> AppConfig | None:
    scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
    last_probe: dict[str, bool] = {"use_miot": True}

    def _probe(dev: XiaomiDevice) -> tuple[bool, str]:
        ok, use_miot, msg = test_lan_device(dev)
        if ok:
            last_probe["use_miot"] = use_miot
        return ok, msg

    dlg = PairingDialog(root, scale=scale, test_connection=_probe)
    dev = dlg.show_modal()
    if dev is None:
        logger.info("首次扫码绑定已取消，程序退出")
        return None

    use_miot = last_probe["use_miot"]
    merge_config(
        cfg_path,
        {
            "name": dev.name,
            "ip": dev.ip,
            "token": dev.token,
            "model": dev.model,
            "use_miot": use_miot,
            "auto_turn_on": True,
            "hotkey": DEFAULT_HOTKEY,
        },
    )
    logger.info("首次绑定成功: name=%s ip=%s model=%s", dev.name, dev.ip, dev.model)
    show_tray_hint_dialog(root, scale, dev.name)
    return load_config(cfg_path)


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--config", default=None)
    args, _unknown = parser.parse_known_args()

    enable_dpi_awareness()
    mutex = acquire_single_instance_mutex()
    if mutex is None:
        return 0

    cfg_path, log_path = resolve_paths(args.config)
    logger = setup_logger(log_path)

    root = tk.Tk()
    root.withdraw()
    ico_path = get_resource_path("assets/app.ico")
    if ico_path.exists():
        try:
            root.iconbitmap(default=str(ico_path))
        except Exception:
            pass

    try:
        cfg = load_config(cfg_path)
        if cfg is None:
            cfg = run_first_time_pairing(root, cfg_path, logger)
            if cfg is None:
                try:
                    root.destroy()
                except Exception:
                    pass
                return 0

        app = LightTrayApp(root=root, cfg_path=cfg_path, cfg=cfg, logger=logger)
        app.run()
    finally:
        try:
            _kernel32.CloseHandle(mutex)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
