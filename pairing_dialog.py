from __future__ import annotations

import ctypes
import queue
import threading
import tkinter as tk
from tkinter import ttk
from typing import Callable

from PIL import Image, ImageTk

from xiaomi_qr import QrLoginCancelled, SERVERS, XiaomiDevice, fetch_devices_via_qr

BG_COLOR = "#202020"
CARD_BG = "#2A2A2A"
TEXT_PRIMARY = "#F5F5F5"
TEXT_SECONDARY = "#B8B8B8"
TEXT_ACCENT = "#4CC2FF"
TEXT_WARN = "#E0A458"
TEXT_OK = "#6CCB5F"
BORDER_COLOR = "#3A3A3A"
BTN_BG = "#333333"
BTN_ACTIVE = "#404040"
FONT_FAMILY = "Microsoft YaHei UI"


def _apply_dark_titlebar(hwnd: int) -> None:
    try:
        dwm = ctypes.windll.dwmapi
        dark = ctypes.c_int(1)
        dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark), ctypes.sizeof(dark))
        corner = ctypes.c_int(2)
        dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner), ctypes.sizeof(corner))
    except Exception:
        pass


class PairingDialog:
    """极简 Windows 11 深色扫码配对与设备选择弹窗（无账号信息落盘）。"""

    def __init__(
        self,
        master: tk.Misc,
        scale: float,
        test_connection: Callable[[XiaomiDevice], tuple[bool, str]],
        default_country: str = "cn",
    ) -> None:
        self._scale = scale
        self._test_connection = test_connection
        self._selected_device: XiaomiDevice | None = None
        self._all_devices: list[XiaomiDevice] = []
        self._visible_devices: list[XiaomiDevice] = []

        self._queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._cancel_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._qr_photo: ImageTk.PhotoImage | None = None
        self._closed = False
        self._testing = False

        self._win = tk.Toplevel(master)
        self._win.title("绑定小米屏幕挂灯")
        self._win.configure(bg=BG_COLOR)
        self._win.resizable(False, False)
        self._win.attributes("-topmost", True)
        self._win.protocol("WM_DELETE_WINDOW", self._on_cancel)

        self._w = int(round(460 * scale))
        self._h = int(round(470 * scale))
        sw = self._win.winfo_screenwidth()
        sh = self._win.winfo_screenheight()
        x = (sw - self._w) // 2
        y = (sh - self._h) // 2
        self._win.geometry(f"{self._w}x{self._h}+{x}+{y}")

        self._country_labels = [label for _code, label in SERVERS]
        self._label_to_code = {label: code for code, label in SERVERS}
        initial_label = next((label for code, label in SERVERS if code == default_country), SERVERS[0][1])
        self._country_var = tk.StringVar(value=initial_label)
        self._show_all_var = tk.BooleanVar(value=False)

        self._setup_styles()
        self._build_ui()
        self._win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(self._win.winfo_id()) or self._win.winfo_id()
        _apply_dark_titlebar(hwnd)

        self._start_qr_flow()
        self._win.after(80, self._drain_queue)

    def _setup_styles(self) -> None:
        style = ttk.Style(self._win)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "Dark.TCombobox",
            fieldbackground=CARD_BG,
            background=BTN_BG,
            foreground=TEXT_PRIMARY,
            bordercolor=BORDER_COLOR,
            arrowcolor=TEXT_SECONDARY,
        )
        style.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", CARD_BG)],
            foreground=[("readonly", TEXT_PRIMARY)],
        )

    def _build_ui(self) -> None:
        s = self._scale
        pad = int(round(20 * s))
        root = tk.Frame(self._win, bg=BG_COLOR)
        root.pack(fill="both", expand=True, padx=pad, pady=int(round(16 * s)))

        # 顶部：标题 + 区域选择
        top = tk.Frame(root, bg=BG_COLOR)
        top.pack(fill="x", pady=(0, int(round(10 * s))))

        tk.Label(
            top,
            text="扫码绑定小米挂灯",
            font=(FONT_FAMILY, 11, "bold"),
            fg=TEXT_PRIMARY,
            bg=BG_COLOR,
        ).pack(side="left")

        region_wrap = tk.Frame(top, bg=BG_COLOR)
        region_wrap.pack(side="right")
        tk.Label(
            region_wrap,
            text="区域",
            font=(FONT_FAMILY, 8),
            fg=TEXT_SECONDARY,
            bg=BG_COLOR,
        ).pack(side="left", padx=(0, int(round(6 * s))))

        self._region_box = ttk.Combobox(
            region_wrap,
            textvariable=self._country_var,
            values=self._country_labels,
            state="readonly",
            width=14,
            style="Dark.TCombobox",
            font=(FONT_FAMILY, 8),
        )
        self._region_box.pack(side="left")
        self._region_box.bind("<<ComboboxSelected>>", lambda _e: self._restart_qr_flow())

        # 状态提示文字
        self._status_lbl = tk.Label(
            root,
            text="正在准备二维码...",
            font=(FONT_FAMILY, 8),
            fg=TEXT_SECONDARY,
            bg=BG_COLOR,
            wraplength=int(round(410 * s)),
            justify="center",
        )
        self._status_lbl.pack(fill="x", pady=(0, int(round(10 * s))))

        # 主体容器：在扫码视图与设备选择视图间切换
        self._qr_frame = tk.Frame(root, bg=BG_COLOR)
        self._qr_frame.pack(fill="both", expand=True)

        qr_box = tk.Frame(self._qr_frame, bg="#FFFFFF", padx=int(round(10 * s)), pady=int(round(10 * s)))
        qr_box.pack(pady=int(round(6 * s)))
        self._qr_size = int(round(240 * s))
        self._qr_label = tk.Label(
            qr_box,
            text="加载中...",
            width=int(round(240 * s / 9)),
            height=int(round(240 * s / 18)),
            bg="#FFFFFF",
            fg="#333333",
            font=(FONT_FAMILY, 9),
        )
        self._qr_label.pack()

        tk.Label(
            self._qr_frame,
            text="请打开手机「米家 App」→ 右上角「+」→ 扫一扫",
            font=(FONT_FAMILY, 8),
            fg=TEXT_SECONDARY,
            bg=BG_COLOR,
        ).pack(pady=(int(round(10 * s)), 0))

        tk.Label(
            self._qr_frame,
            text="提示：二维码过期会自动刷新，取消后不会保存任何登录凭证",
            font=(FONT_FAMILY, 7),
            fg="#8A8A8A",
            bg=BG_COLOR,
        ).pack(pady=(int(round(4 * s)), 0))

        # 设备选择视图（扫码成功后显示）
        self._dev_frame = tk.Frame(root, bg=BG_COLOR)

        filter_row = tk.Frame(self._dev_frame, bg=BG_COLOR)
        filter_row.pack(fill="x", pady=(0, int(round(6 * s))))

        tk.Label(
            filter_row,
            text="请选择要控制的挂灯 / 灯具：",
            font=(FONT_FAMILY, 9),
            fg=TEXT_PRIMARY,
            bg=BG_COLOR,
        ).pack(side="left")

        tk.Checkbutton(
            filter_row,
            text="显示全部设备",
            variable=self._show_all_var,
            command=self._refresh_device_list,
            bg=BG_COLOR,
            fg=TEXT_SECONDARY,
            selectcolor=CARD_BG,
            activebackground=BG_COLOR,
            activeforeground=TEXT_PRIMARY,
            font=(FONT_FAMILY, 8),
            bd=0,
            highlightthickness=0,
        ).pack(side="right")

        list_wrap = tk.Frame(self._dev_frame, bg=BORDER_COLOR, padx=1, pady=1)
        list_wrap.pack(fill="both", expand=True)

        scroll = tk.Scrollbar(list_wrap, orient="vertical")
        self._listbox = tk.Listbox(
            list_wrap,
            bg=CARD_BG,
            fg=TEXT_PRIMARY,
            selectbackground="#1F4E66",
            selectforeground="#FFFFFF",
            activestyle="none",
            borderwidth=0,
            highlightthickness=0,
            font=(FONT_FAMILY, 9),
            yscrollcommand=scroll.set,
        )
        scroll.config(command=self._listbox.yview)
        self._listbox.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self._listbox.bind("<Double-Button-1>", lambda _e: self._on_bind_selected())

        # 底部操作按钮行
        footer = tk.Frame(root, bg=BG_COLOR)
        footer.pack(fill="x", pady=(int(round(12 * s)), 0))

        self._refresh_btn = tk.Button(
            footer,
            text="刷新二维码",
            command=self._restart_qr_flow,
            bg=BTN_BG,
            fg=TEXT_PRIMARY,
            activebackground=BTN_ACTIVE,
            activeforeground=TEXT_PRIMARY,
            relief="flat",
            font=(FONT_FAMILY, 8),
            padx=int(round(12 * s)),
            pady=int(round(5 * s)),
            cursor="hand2",
        )
        self._refresh_btn.pack(side="left")

        self._cancel_btn = tk.Button(
            footer,
            text="取消",
            command=self._on_cancel,
            bg=BTN_BG,
            fg=TEXT_SECONDARY,
            activebackground=BTN_ACTIVE,
            activeforeground=TEXT_PRIMARY,
            relief="flat",
            font=(FONT_FAMILY, 8),
            padx=int(round(14 * s)),
            pady=int(round(5 * s)),
            cursor="hand2",
        )
        self._cancel_btn.pack(side="right")

        self._bind_btn = tk.Button(
            footer,
            text="绑定并测试连接",
            command=self._on_bind_selected,
            bg=TEXT_ACCENT,
            fg="#111111",
            activebackground="#76D1FF",
            activeforeground="#111111",
            relief="flat",
            font=(FONT_FAMILY, 8, "bold"),
            padx=int(round(14 * s)),
            pady=int(round(5 * s)),
            cursor="hand2",
        )

    def _current_country(self) -> str:
        return self._label_to_code.get(self._country_var.get(), "cn")

    def _stop_worker(self) -> None:
        self._cancel_event.set()
        self._cancel_event = threading.Event()

    def _start_qr_flow(self) -> None:
        cancel = self._cancel_event
        country = self._current_country()
        self._qr_frame.pack(fill="both", expand=True)
        self._dev_frame.pack_forget()
        self._bind_btn.pack_forget()
        self._refresh_btn.config(text="刷新二维码", state="normal")
        self._status_lbl.config(fg=TEXT_SECONDARY, text="正在生成登录二维码...")

        def _worker() -> None:
            try:
                devices = fetch_devices_via_qr(
                    country=country,
                    cancel_event=cancel,
                    on_qr_ready=lambda img: self._queue.put(("qr", img)) if not cancel.is_set() else None,
                    on_status=lambda msg: self._queue.put(("status", msg)) if not cancel.is_set() else None,
                )
                if not cancel.is_set():
                    self._queue.put(("devices", devices))
            except QrLoginCancelled:
                return
            except Exception as exc:
                if not cancel.is_set():
                    self._queue.put(("error", f"扫码登录失败：{exc}"))

        self._worker_thread = threading.Thread(target=_worker, name="qr-login", daemon=True)
        self._worker_thread.start()

    def _restart_qr_flow(self) -> None:
        if self._testing:
            return
        self._stop_worker()
        self._all_devices = []
        self._start_qr_flow()

    def _refresh_device_list(self) -> None:
        show_all = self._show_all_var.get()
        if show_all:
            items = list(self._all_devices)
        else:
            items = [d for d in self._all_devices if d.is_likely_light]
            if not items and self._all_devices:
                # 没筛选出灯具时自动提示用户切换全部
                self._status_lbl.config(
                    fg=TEXT_WARN,
                    text="未按名称自动匹配到灯具，请勾选右上角「显示全部设备」手动选择。",
                )
        self._visible_devices = items
        self._listbox.delete(0, "end")
        for d in items:
            state = "在线" if d.is_online else "离线"
            ip_text = d.ip or "无IP"
            self._listbox.insert("end", f"  {d.name}   [{state}]   {ip_text}   ({d.model})")
        if items:
            self._listbox.selection_set(0)

    def _on_bind_selected(self) -> None:
        if self._testing:
            return
        sel = self._listbox.curselection()
        if not sel:
            self._status_lbl.config(fg=TEXT_WARN, text="请先在列表中选择一个设备")
            return
        dev = self._visible_devices[sel[0]]
        if not dev.ip:
            self._status_lbl.config(fg=TEXT_WARN, text="该设备没有局域网 IP，无法本地控制，请确认设备已连入 Wi-Fi")
            return

        self._testing = True
        self._bind_btn.config(state="disabled", text="正在测试连接...")
        self._refresh_btn.config(state="disabled")
        self._status_lbl.config(fg=TEXT_SECONDARY, text=f"正在测试局域网连接：{dev.name} ({dev.ip}) ...")

        def _test_worker() -> None:
            ok, msg = self._test_connection(dev)
            self._queue.put(("test_result", (dev, ok, msg)))

        threading.Thread(target=_test_worker, name="bind-test", daemon=True).start()

    def _drain_queue(self) -> None:
        if self._closed:
            return
        while True:
            try:
                kind, payload = self._queue.get_nowait()
            except queue.Empty:
                break

            if kind == "qr" and isinstance(payload, Image.Image):
                resized = payload.resize((self._qr_size, self._qr_size), Image.Resampling.NEAREST)
                self._qr_photo = ImageTk.PhotoImage(resized)
                self._qr_label.config(image=self._qr_photo, text="", width=self._qr_size, height=self._qr_size)
            elif kind == "status":
                self._status_lbl.config(fg=TEXT_SECONDARY, text=str(payload))
            elif kind == "devices":
                self._all_devices = list(payload) if isinstance(payload, list) else []
                self._qr_frame.pack_forget()
                self._dev_frame.pack(fill="both", expand=True)
                self._refresh_btn.config(text="重新扫码", state="normal")
                self._bind_btn.pack(side="right", padx=(0, int(round(8 * self._scale))))
                self._bind_btn.config(state="normal", text="绑定并测试连接")
                if not self._all_devices:
                    self._status_lbl.config(fg=TEXT_WARN, text="未在该区域找到包含局域网 Token 的设备，请切换顶部「区域」后重试。")
                else:
                    self._status_lbl.config(fg=TEXT_OK, text=f"登录成功，共读取到 {len(self._all_devices)} 个设备，请选择目标挂灯。")
                self._refresh_device_list()
            elif kind == "error":
                self._status_lbl.config(fg=TEXT_WARN, text=str(payload))
                self._refresh_btn.config(state="normal")
            elif kind == "test_result":
                dev, ok, msg = payload  # type: ignore[misc]
                self._testing = False
                self._bind_btn.config(state="normal", text="绑定并测试连接")
                self._refresh_btn.config(state="normal")
                if ok:
                    self._selected_device = dev
                    self._status_lbl.config(fg=TEXT_OK, text=f"绑定成功：{dev.name}（{msg}）")
                    self._win.after(450, self._close)
                    return
                self._status_lbl.config(
                    fg=TEXT_WARN,
                    text=f"局域网连接失败（{msg}）。请确认电脑与挂灯在同一局域网，且代理软件已为 192.168.0.0/16 配置 DIRECT 直连。",
                )

        if not self._closed:
            self._win.after(80, self._drain_queue)

    def _on_cancel(self) -> None:
        self._cancel_event.set()
        self._close()

    def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cancel_event.set()
        try:
            self._win.destroy()
        except Exception:
            pass

    def show_modal(self) -> XiaomiDevice | None:
        self._win.grab_set()
        self._win.lift()
        self._win.focus_force()
        self._win.wait_window()
        return self._selected_device


def show_tray_hint_dialog(master: tk.Misc, scale: float, device_name: str) -> None:
    """首次绑定成功后的极简深色提示弹窗，引导用户在任务栏托盘扩展（^）中找到图标。"""
    win = tk.Toplevel(master)
    win.title("绑定成功")
    win.configure(bg=BG_COLOR)
    win.resizable(False, False)
    win.attributes("-topmost", True)

    w = int(round(380 * scale))
    h = int(round(196 * scale))
    sw = win.winfo_screenwidth()
    sh = win.winfo_screenheight()
    win.geometry(f"{w}x{h}+{(sw - w) // 2}+{(sh - h) // 2}")

    pad = int(round(20 * scale))
    body = tk.Frame(win, bg=BG_COLOR)
    body.pack(fill="both", expand=True, padx=pad, pady=int(round(18 * scale)))

    tk.Label(
        body,
        text=f"已成功绑定：{device_name}",
        font=(FONT_FAMILY, 10, "bold"),
        fg=TEXT_OK,
        bg=BG_COLOR,
        anchor="w",
    ).pack(fill="x", pady=(0, int(round(8 * scale))))

    tk.Label(
        body,
        text=(
            "点击「知道了」后，程序将在系统托盘后台运行。\n"
            "请点击任务栏右下角「^」展开隐藏图标区域找到挂灯图标\n"
            "（建议将其拖出固定到任务栏，方便左键控制和滚轮调亮度）。"
        ),
        font=(FONT_FAMILY, 8),
        fg=TEXT_SECONDARY,
        bg=BG_COLOR,
        justify="left",
        anchor="w",
        wraplength=int(round(340 * scale)),
    ).pack(fill="x", pady=(0, int(round(10 * scale))))

    tk.Label(
        body,
        text="快捷键：Ctrl + Alt + L 一键开/关灯",
        font=(FONT_FAMILY, 7),
        fg="#8A8A8A",
        bg=BG_COLOR,
        anchor="w",
    ).pack(fill="x")

    btn = tk.Button(
        body,
        text="知道了",
        command=win.destroy,
        bg=TEXT_ACCENT,
        fg="#111111",
        activebackground="#76D1FF",
        activeforeground="#111111",
        relief="flat",
        font=(FONT_FAMILY, 8, "bold"),
        padx=int(round(18 * scale)),
        pady=int(round(5 * scale)),
        cursor="hand2",
    )
    btn.pack(side="right", pady=(int(round(10 * scale)), 0))

    win.bind("<Return>", lambda _e: win.destroy())
    win.bind("<Escape>", lambda _e: win.destroy())
    win.update_idletasks()
    hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
    _apply_dark_titlebar(hwnd)

    win.grab_set()
    win.lift()
    win.focus_force()
    win.wait_window()
