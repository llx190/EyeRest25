# -*- coding: utf-8 -*-
"""EyeRest25 - 电脑护眼提醒（Windows）
每工作 25 分钟，强制弹出全屏置顶休息窗，倒计时 25 秒后自动关闭并回到原工作页面。
"""
from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
import tkinter as tk
from tkinter import messagebox, ttk

import pystray
from PIL import Image, ImageDraw

try:
    import winsound
except ImportError:  # 非 Windows 环境下仍可运行界面
    winsound = None

APP_NAME = "EyeRest25"
VERSION = "1.4.2"
CONFIG_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), APP_NAME)
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
MUTEX_NAME = r"Local\EyeRest25_SingleInstance"

DEFAULT_CONFIG = {
    "work_seconds": 1500,      # 25 分钟工作
    "rest_seconds": 20,        # 20 秒休息弹窗
    "look_far_seconds": 18,    # 前 18 秒远眺，剩 2 秒缓冲
    "autostart": False,
    "sound": True,
    "show_panel": False,       # 默认不显示桌面面板，只在托盘显示
    "opacity": 0.94,
    "pos_x": None,
    "pos_y": None,
}


# ----------------------------------------------------------------------------
# Windows API
# ----------------------------------------------------------------------------
IS_WINDOWS = sys.platform == "win32"
user32 = ctypes.WinDLL("user32", use_last_error=True) if IS_WINDOWS else None
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True) if IS_WINDOWS else None
if IS_WINDOWS:
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


def virtual_screen() -> tuple[int, int, int, int]:
    """返回虚拟桌面（所有显示器）的 x, y, 宽, 高。"""
    if not IS_WINDOWS:
        return 0, 0, 1920, 1080
    return (
        user32.GetSystemMetrics(76),   # SM_XVIRTUALSCREEN
        user32.GetSystemMetrics(77),   # SM_YVIRTUALSCREEN
        user32.GetSystemMetrics(78),   # SM_CXVIRTUALSCREEN
        user32.GetSystemMetrics(79),   # SM_CYVIRTUALSCREEN
    )


def foreground_hwnd():
    """当前前台窗口句柄；若属于本程序则返回 None。"""
    if not IS_WINDOWS:
        return None
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if pid.value == os.getpid():
        return None
    return hwnd


def restore_window(hwnd) -> None:
    """把之前的工作窗口置前；仅在被最小化时才还原，不改动原本的大小/最大化状态。"""
    if not IS_WINDOWS or not hwnd:
        return
    try:
        if user32.IsWindow(hwnd):
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)      # SW_RESTORE：只对最小化窗口生效
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def beep() -> None:
    if winsound:
        try:
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass


# ----------------------------------------------------------------------------
# 配置 / 自启动 / 单实例
# ----------------------------------------------------------------------------
def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            cfg.update(json.load(fh))
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg: dict) -> None:
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False, indent=2)
    except OSError:
        pass


def autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return '"%s"' % sys.executable
    return '"%s" "%s"' % (sys.executable, os.path.abspath(__file__))


def is_autostart() -> bool:
    if not IS_WINDOWS:
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, APP_NAME)
            return bool(value)
    except OSError:
        return False


def set_autostart(enabled: bool) -> None:
    if not IS_WINDOWS:
        return
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, autostart_command())
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
    except OSError:
        pass


def acquire_lock():
    """单实例锁：Windows 命名互斥体，重复启动直接退出。"""
    if not IS_WINDOWS:
        return object()
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return None
    return handle


def make_icon() -> Image.Image:
    img = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((16, 62, 240, 194), outline=(52, 199, 123, 255), width=18)
    d.ellipse((92, 74, 164, 182), fill=(52, 199, 123, 255))
    d.ellipse((116, 102, 140, 154), fill=(11, 18, 32, 255))
    d.ellipse((124, 110, 132, 126), fill=(255, 255, 255, 255))
    return img


# ----------------------------------------------------------------------------
# 强制休息遮罩
# ----------------------------------------------------------------------------
class BreakOverlay:
    """全屏置顶、无边框、无法直接关闭的休息提醒窗。"""

    def __init__(self, app: "EyeRestApp", seconds: int, look_far: int):
        self.app = app
        self.total = max(1, seconds)
        self.look_far = max(0, min(look_far, self.total))
        self.remaining = self.total

        self.win = tk.Toplevel(app.root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg="#0b1220")
        x, y, w, h = virtual_screen()
        self.win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        self.win.protocol("WM_DELETE_WINDOW", lambda: None)
        self.win.bind("<Escape>", lambda event: "break")
        self.win.bind("<Key>", lambda event: "break")

        outer = tk.Frame(self.win, bg="#0b1220")
        outer.pack(expand=True, fill="both")
        card = tk.Frame(outer, bg="#111c30", padx=48, pady=40)
        card.place(relx=0.5, rely=0.5, anchor="center")

        tk.Label(card, text="眼睛该休息了", font=("Microsoft YaHei UI", 30, "bold"),
                 fg="#e8f0ff", bg="#111c30").pack(pady=(0, 10))
        self.tip = tk.Label(card, text="请看向 6 米以外的地方，放松眼睛",
                            font=("Microsoft YaHei UI", 17), fg="#8fb3d9", bg="#111c30")
        self.tip.pack(pady=(0, 22))

        self.number = tk.Label(card, text=str(self.total), font=("Segoe UI", 110, "bold"),
                               fg="#34d399", bg="#111c30")
        self.number.pack()

        self.bar_bg = tk.Canvas(card, width=520, height=10, bg="#1f2c44",
                                highlightthickness=0, bd=0)
        self.bar_bg.pack(pady=(18, 16))
        self.bar = self.bar_bg.create_rectangle(0, 0, 520, 10, fill="#34d399", outline="")

        tk.Label(card, text="倒计时结束后此窗口自动关闭，回到你的工作页面",
                 font=("Microsoft YaHei UI", 13), fg="#6b87a8", bg="#111c30").pack()

        # 保证遮罩处于最顶层
        self.win.after(80, self._focus)
        self._tick(first=True)

    def _focus(self) -> None:
        try:
            self.win.focus_force()
            self.win.attributes("-topmost", False)
            self.win.attributes("-topmost", True)
        except tk.TclError:
            pass

    def _tick(self, first: bool = False) -> None:
        if not first:
            self.remaining -= 1
        if self.remaining <= 0:
            self._finish()
            return

        self.number.configure(text=str(self.remaining))
        ratio = self.remaining / self.total
        self.bar_bg.coords(self.bar, 0, 0, int(520 * ratio), 10)

        if self.remaining > self.total - self.look_far:
            self.tip.configure(text="请看向 6 米以外的地方，放松眼睛")
            color = "#34d399"
        else:
            self.tip.configure(text="很好，准备继续工作…")
            color = "#60a5fa"
        self.number.configure(fg=color)
        self.bar_bg.itemconfigure(self.bar, fill=color)

        self.app.on_break_tick(self.remaining)
        self.win.after(1000, self._tick)

    def _finish(self) -> None:
        try:
            self.win.destroy()
        except tk.TclError:
            pass
        self.app.on_break_finished()


# ----------------------------------------------------------------------------
# 设置窗口
# ----------------------------------------------------------------------------
class SettingsWindow:
    def __init__(self, app: "EyeRestApp"):
        self.app = app
        self.win = tk.Toplevel(app.root)
        self.win.title("%s 设置" % APP_NAME)
        self.win.resizable(False, False)
        self.win.attributes("-topmost", True)
        self.win.configure(bg="#f5f7fb")

        frame = ttk.Frame(self.win, padding=18)
        frame.grid(sticky="nsew")
        cfg = app.config

        ttk.Label(frame, text="工作时长（分钟）").grid(row=0, column=0, sticky="w", pady=6)
        self.work = ttk.Spinbox(frame, from_=1, to=180, width=10)
        self.work.set(str(cfg["work_seconds"] // 60))
        self.work.grid(row=0, column=1, sticky="e", pady=6)

        ttk.Label(frame, text="休息弹窗（秒）").grid(row=1, column=0, sticky="w", pady=6)
        self.rest = ttk.Spinbox(frame, from_=5, to=300, width=10)
        self.rest.set(str(cfg["rest_seconds"]))
        self.rest.grid(row=1, column=1, sticky="e", pady=6)

        ttk.Label(frame, text="其中远眺（秒）").grid(row=2, column=0, sticky="w", pady=6)
        self.look = ttk.Spinbox(frame, from_=1, to=300, width=10)
        self.look.set(str(cfg["look_far_seconds"]))
        self.look.grid(row=2, column=1, sticky="e", pady=6)

        self.auto_var = tk.BooleanVar(value=is_autostart())
        ttk.Checkbutton(frame, text="开机自动启动", variable=self.auto_var).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(10, 2))
        self.sound_var = tk.BooleanVar(value=cfg["sound"])
        ttk.Checkbutton(frame, text="结束时播放提示音", variable=self.sound_var).grid(
            row=4, column=0, columnspan=2, sticky="w", pady=2)

        self.panel_var = tk.BooleanVar(value=cfg.get("show_panel", False))
        ttk.Checkbutton(frame, text="在桌面显示小面板（关闭则只在托盘显示）",
                        variable=self.panel_var).grid(
            row=5, column=0, columnspan=2, sticky="w", pady=2)

        ttk.Label(frame, text="提示：移动 exe 后请重新勾选一次开机自启。\n倒计时可在任务栏托盘图标上悬停查看。",
                  foreground="#6b7280").grid(row=6, column=0, columnspan=2, sticky="w", pady=(10, 0))

        btns = ttk.Frame(frame)
        btns.grid(row=7, column=0, columnspan=2, sticky="e", pady=(16, 0))
        ttk.Button(btns, text="取消", command=self.win.destroy).pack(side="right", padx=(8, 0))
        ttk.Button(btns, text="保存", command=self._save).pack(side="right")

        self.win.transient(app.root)
        self.win.grab_set()
        self.win.update_idletasks()
        x, y, w, h = virtual_screen()
        self.win.geometry("+%d+%d" % (x + (w - self.win.winfo_width()) // 2,
                                      y + (h - self.win.winfo_height()) // 2))

    def _save(self) -> None:
        try:
            work = max(1, min(180, int(float(self.work.get())))) * 60
            rest = max(5, min(300, int(float(self.rest.get()))))
            look = max(1, min(rest, int(float(self.look.get()))))
        except ValueError:
            messagebox.showerror(APP_NAME, "请输入有效的数字", parent=self.win)
            return
        self.app.config.update({
            "work_seconds": work,
            "rest_seconds": rest,
            "look_far_seconds": look,
            "sound": self.sound_var.get(),
            "autostart": self.auto_var.get(),
            "show_panel": self.panel_var.get(),
        })
        save_config(self.app.config)
        set_autostart(self.auto_var.get())
        self.app.apply_config(reset=True)
        if self.panel_var.get():
            self.app.root.deiconify()
            self.app.root.attributes("-topmost", True)
        else:
            self.app.root.withdraw()
        self.win.destroy()


# ----------------------------------------------------------------------------
# 主程序
# ----------------------------------------------------------------------------
class EyeRestApp:
    def __init__(self, demo: bool = False):
        self.demo = demo
        self.config = load_config()
        if demo:
            self.config.update({"work_seconds": 8, "rest_seconds": 8, "look_far_seconds": 5})

        self.state = "working"      # working / breaking / paused
        self.remaining = self.config["work_seconds"]
        self.last_work_hwnd = None
        self.overlay = None
        self.icon = None
        self._drag_origin = None
        self._settings = None

        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", float(self.config.get("opacity", 0.94)))
        self.root.configure(bg="#111c30")
        self.root.resizable(False, False)
        self._build_panel()
        self._place_panel()

        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self._setup_tray()
        if not self.config.get("show_panel", False):
            self.root.withdraw()
        self._tick()

    # ---------- UI ----------
    def _build_panel(self) -> None:
        main = tk.Frame(self.root, bg="#111c30", padx=14, pady=10)
        main.pack(fill="both", expand=True)

        title_bar = tk.Frame(main, bg="#111c30")
        title_bar.pack(fill="x")
        tk.Label(title_bar, text=APP_NAME, font=("Segoe UI", 10, "bold"),
                 fg="#8fb3d9", bg="#111c30").pack(side="left")
        self.min_btn = tk.Label(title_bar, text="─", font=("Segoe UI", 14, "bold"),
                                fg="#8fb3d9", bg="#111c30", cursor="hand2")
        self.min_btn.pack(side="right", padx=(0, 8))
        self.min_btn.bind("<Button-1>", lambda event: self.minimize_to_tray())
        self.status_dot = tk.Label(title_bar, text="●", font=("Segoe UI", 9),
                                   fg="#34d399", bg="#111c30")
        self.status_dot.pack(side="right")
        title_bar.bind("<ButtonPress-1>", self._drag_start)
        title_bar.bind("<B1-Motion>", self._drag_move)

        self.countdown = tk.Label(main, text="25:00", font=("Segoe UI", 32, "bold"),
                                  fg="#e8f0ff", bg="#111c30")
        self.countdown.pack(pady=(6, 2))
        self.caption = tk.Label(main, text="距离下次休息", font=("Microsoft YaHei UI", 9),
                                fg="#8fb3d9", bg="#111c30")
        self.caption.pack()

        self.canvas = tk.Canvas(main, width=216, height=6, bg="#1f2c44",
                                highlightthickness=0, bd=0)
        self.canvas.pack(pady=(8, 6))
        self.bar = self.canvas.create_rectangle(0, 0, 216, 6, fill="#34d399", outline="")

        btns = tk.Frame(main, bg="#111c30")
        btns.pack(fill="x")
        for text, cmd in (("重开", self.restart), ("休息", self.start_break),
                          ("暂停", self.toggle_pause), ("设置", self.open_settings)):
            tk.Button(btns, text=text, command=cmd, relief="flat", bd=0, padx=6, pady=2,
                      bg="#1f2c44", fg="#cfe0f5", activebackground="#2a3c5c",
                      activeforeground="#ffffff", font=("Microsoft YaHei UI", 9)).pack(
                          side="left", fill="x", expand=True, padx=2)

        self.root.bind("<Button-3>", self._popup_menu)

    def _place_panel(self) -> None:
        x, y, w, h = virtual_screen()
        px = self.config.get("pos_x")
        py = self.config.get("pos_y")
        if px is None or py is None:
            px, py = x + w - 245, y + 120
        px = max(x, min(px, x + w - 225))
        py = max(y, min(py, y + h - 160))
        self.root.geometry("+%d+%d" % (px, py))

    def _drag_start(self, event) -> None:
        self._drag_origin = (event.x_root - self.root.winfo_x(),
                             event.y_root - self.root.winfo_y())

    def _drag_move(self, event) -> None:
        if not self._drag_origin:
            return
        self.root.geometry("+%d+%d" % (event.x_root - self._drag_origin[0],
                                       event.y_root - self._drag_origin[1]))

    def _popup_menu(self, event) -> None:
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="重新开始计时", command=self.restart)
        menu.add_command(label="立即休息", command=self.start_break)
        menu.add_command(label="继续工作" if self.state == "paused" else "暂停计时",
                         command=self.toggle_pause)
        menu.add_checkbutton(label="开机自启", command=self.toggle_autostart,
                             variable=tk.BooleanVar(value=is_autostart()))
        menu.add_command(label="设置…", command=self.open_settings)
        menu.add_separator()
        menu.add_command(label="退出", command=self.quit)
        menu.tk_popup(event.x_root, event.y_root)

    def _refresh_ui(self) -> None:
        total = (self.config["rest_seconds"] if self.state == "breaking"
                 else self.config["work_seconds"])
        ratio = max(0.0, min(1.0, self.remaining / max(1, total)))
        self.canvas.coords(self.bar, 0, 0, int(216 * ratio), 6)

        mm, ss = divmod(max(0, self.remaining), 60)
        self.countdown.configure(text="%02d:%02d" % (mm, ss))

        if self.state == "breaking":
            self.caption.configure(text="远眺放松中")
            self.status_dot.configure(fg="#60a5fa")
            self.countdown.configure(fg="#60a5fa")
            self.canvas.itemconfigure(self.bar, fill="#60a5fa")
        elif self.state == "paused":
            self.caption.configure(text="计时已暂停")
            self.status_dot.configure(fg="#f59e0b")
            self.countdown.configure(fg="#f59e0b")
            self.canvas.itemconfigure(self.bar, fill="#f59e0b")
        else:
            self.caption.configure(text="距离下次休息")
            self.status_dot.configure(fg="#34d399")
            self.countdown.configure(fg="#e8f0ff")
            self.canvas.itemconfigure(self.bar, fill="#34d399")

        self._update_tray_title(mm, ss)

    def _update_tray_title(self, mm: int, ss: int) -> None:
        """托盘图标悬浮文字显示倒计时，面板隐藏时也能看到状态。"""
        if self.state == "breaking":
            text = "休息中 %02d:%02d · 远眺放松" % (mm, ss)
        elif self.state == "paused":
            text = "已暂停 %02d:%02d" % (mm, ss)
        else:
            text = "距离休息 %02d:%02d" % (mm, ss)
        try:
            if self.icon is not None:
                self.icon.title = "%s  %s" % (APP_NAME, text)
        except Exception:
            pass
        if self.demo:
            print("[demo] tray_title=%s" % text, flush=True)

    # ---------- 计时 ----------
    def _log(self, event: str) -> None:
        if self.demo:
            print("[demo] %s state=%s remaining=%s saved_hwnd=%s" %
                  (event, self.state, self.remaining, self.last_work_hwnd), flush=True)

    def _tick(self) -> None:
        hwnd = foreground_hwnd()
        if hwnd:
            self.last_work_hwnd = hwnd

        if self.state == "working":
            self.remaining -= 1
            if self.remaining <= 0:
                # 触发休息后不能 return，否则下面的 after 不再调度，
                # 休息结束后主计时循环就永久停了（倒计时卡死）。
                self.start_break()
            self._refresh_ui()

        self._log("tick")
        self.root.after(1000, self._tick)

    def on_break_tick(self, remaining: int) -> None:
        self.remaining = remaining
        self._refresh_ui()

    def on_break_finished(self) -> None:
        self.overlay = None
        self.state = "working"
        self.remaining = self.config["work_seconds"]
        self.root.attributes("-topmost", True)
        # 休息结束后显示面板，开始下一轮工作倒计时
        self.root.deiconify()
        restore_window(self.last_work_hwnd)
        self._refresh_ui()
        self._log("rest_finished")
        if self.demo:
            print("[demo] foreground_after_restore=%s" % foreground_hwnd(), flush=True)
        if self.config.get("sound"):
            beep()

    def start_break(self) -> None:
        if self.state == "breaking":
            return
        self.state = "breaking"
        self._log("rest_started")
        self.root.attributes("-topmost", False)
        self.overlay = BreakOverlay(
            self, self.config["rest_seconds"], self.config["look_far_seconds"])
        self._refresh_ui()
        if self.config.get("sound"):
            beep()

    def toggle_pause(self) -> None:
        if self.state == "breaking":
            return
        self.state = "paused" if self.state == "working" else "working"
        self._refresh_ui()

    def restart(self) -> None:
        """重新开始一轮工作倒计时；若正在休息则先关闭弹窗回到工作。"""
        if self.overlay is not None:
            try:
                self.overlay.win.destroy()
            except tk.TclError:
                pass
            self.overlay = None
            restore_window(self.last_work_hwnd)
        self.state = "working"
        self.remaining = self.config["work_seconds"]
        self.root.attributes("-topmost", True)
        self._refresh_ui()
        self._log("restart")

    def toggle_autostart(self) -> None:
        enabled = not is_autostart()
        set_autostart(enabled)
        self.config["autostart"] = enabled
        save_config(self.config)

    def apply_config(self, reset: bool = False) -> None:
        if reset:
            self.state = "working"
            self.remaining = self.config["work_seconds"]
        self._refresh_ui()

    def open_settings(self) -> None:
        if self._settings is not None:
            try:
                self._settings.win.lift()
                return
            except tk.TclError:
                pass
        self._settings = SettingsWindow(self)
        self._settings.win.protocol("WM_DELETE_WINDOW", self._close_settings)

    def _close_settings(self) -> None:
        if self._settings:
            try:
                self._settings.win.destroy()
            except tk.TclError:
                pass
            self._settings = None

    # ---------- 托盘 ----------
    def _setup_tray(self) -> None:
        menu = pystray.Menu(
            pystray.MenuItem(lambda item: "隐藏桌面面板" if self._panel_visible() else "显示桌面面板",
                             lambda icon, item: self._tray(self.toggle_panel)),
            pystray.MenuItem("重新开始计时",
                             lambda icon, item: self._tray(self.restart)),
            pystray.MenuItem("立即休息",
                             lambda icon, item: self._tray(self.start_break)),
            pystray.MenuItem(lambda item: "继续工作" if self.state == "paused" else "暂停计时",
                             lambda icon, item: self._tray(self.toggle_pause)),
            pystray.MenuItem("开机自启",
                             lambda icon, item: self._tray(self.toggle_autostart),
                             checked=lambda item: is_autostart()),
            pystray.MenuItem("设置…", lambda icon, item: self._tray(self.open_settings)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", lambda icon, item: self._tray(self.quit)),
        )
        self.icon = pystray.Icon(APP_NAME, make_icon(), APP_NAME, menu)
        threading.Thread(target=self.icon.run, daemon=True).start()

    def _tray(self, fn) -> None:
        self.root.after(0, fn)

    def minimize_to_tray(self) -> None:
        """把面板收进托盘，只留托盘图标。"""
        self.root.withdraw()
        self.config["show_panel"] = False
        save_config(self.config)

    def _panel_visible(self) -> bool:
        try:
            return self.root.state() != "withdrawn"
        except tk.TclError:
            return False

    def toggle_panel(self) -> None:
        if self._panel_visible():
            self.root.withdraw()
            self.config["show_panel"] = False
        else:
            self.root.deiconify()
            self.root.attributes("-topmost", True)
            self.config["show_panel"] = True
        save_config(self.config)

    def quit(self) -> None:
        try:
            self.config["pos_x"] = self.root.winfo_x()
            self.config["pos_y"] = self.root.winfo_y()
            save_config(self.config)
        except tk.TclError:
            pass
        if self.icon:
            try:
                self.icon.stop()
            except Exception:
                pass
        self.root.quit()
        self.root.destroy()


def main() -> None:
    demo = "--demo" in sys.argv
    show_panel = "--show-panel" in sys.argv
    lock = acquire_lock()
    if lock is None:
        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo(APP_NAME, "%s 已经在运行了。" % APP_NAME)
        root.destroy()
        return
    app = EyeRestApp(demo=demo)
    if show_panel:
        app.root.deiconify()
    app.root.mainloop()


if __name__ == "__main__":
    main()
