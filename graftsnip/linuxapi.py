"""Linux counterparts of the helpers in winapi.py.

X11 (including XWayland apps under "Ubuntu on Xorg") supports everything: a global shortcut, the
window list for click-to-snip, and screen recording. Wayland sessions block those by design, so
there the app grabs the screen through the xdg-desktop-portal Screenshot service, has no global
shortcut (bind a desktop shortcut to the AppImage instead) and cannot record video.

winapi.py imports the public names below on Linux, so the rest of the app never checks the platform.
"""
from __future__ import annotations

import logging
import os
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path

log = logging.getLogger("graftsnip.linuxapi")
IS_LINUX = sys.platform.startswith("linux")

SHIFT, LOCK, CONTROL, ALT, NUMLOCK, SUPER = 0x1, 0x2, 0x4, 0x8, 0x10, 0x40

# Qt portable key names that X11 spells differently.
_KEYSYMS = {
    "PRINT": "Print", "PRINTSCREEN": "Print", "SYSREQ": "Print", "PAUSE": "Pause", "INS": "Insert",
    "INSERT": "Insert", "DEL": "Delete", "DELETE": "Delete", "HOME": "Home", "END": "End",
    "PGUP": "Prior", "PGDOWN": "Next", "SPACE": "space", "SCROLLLOCK": "Scroll_Lock", "TAB": "Tab",
    "`": "grave", "-": "minus", "=": "equal", "[": "bracketleft", "]": "bracketright", ";": "semicolon",
    "'": "apostrophe", ",": "comma", ".": "period", "/": "slash", "\\": "backslash",
    "UP": "Up", "DOWN": "Down", "LEFT": "Left", "RIGHT": "Right",
}


def is_wayland() -> bool:
    kind = os.environ.get("XDG_SESSION_TYPE", "").lower()
    return kind == "wayland" or (not kind and bool(os.environ.get("WAYLAND_DISPLAY")))


WAYLAND_HOTKEY_MESSAGE = ("Wayland doesn't allow global shortcuts. Add a keyboard shortcut in your system settings "
                          "that runs the GraftSnip AppImage, or choose \u201cUbuntu on Xorg\u201d at the login screen.")
WAYLAND_RECORD_MESSAGE = "Video recording needs an X11 session; choose \u201cUbuntu on Xorg\u201d at the login screen."


def hotkey_blocked_reason() -> str:
    return WAYLAND_HOTKEY_MESSAGE if is_wayland() else ""


def recording_blocked_reason() -> str:
    return WAYLAND_RECORD_MESSAGE if is_wayland() else ""


def _open_display():
    from Xlib import display
    return display.Display()


def parse_hotkey(seq: str):
    """'Ctrl+Shift+S' -> (modifier mask, keysym name). None when unsupported."""
    if not seq:
        return None
    parts = seq.replace(" ", "").split("+")
    if seq.endswith("++"):
        parts = parts[:-2] + ["="]
    mods, key = 0, None
    for part in parts:
        u = part.upper()
        if not u:
            continue
        if u in ("CTRL", "CONTROL"):
            mods |= CONTROL
        elif u == "ALT":
            mods |= ALT
        elif u == "SHIFT":
            mods |= SHIFT
        elif u in ("META", "WIN", "WINDOWS", "SUPER"):
            mods |= SUPER
        else:
            key = u
    if key is None:
        return None
    if len(key) == 1 and key.isalnum():
        name = key.lower()
    elif key.startswith("F") and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        name = "F" + key[1:]
    elif key in _KEYSYMS:
        name = _KEYSYMS[key]
    else:
        return None
    if mods == 0 and name not in ("Print", "Pause", "Scroll_Lock") and not name.startswith("F"):
        return None  # a bare letter as a global hotkey would hijack normal typing
    return mods, name


class HotkeyListener:
    """Grabs one global key combination on the X11 root window from a private thread."""

    def __init__(self, callback):
        self._callback = callback
        self._thread: threading.Thread | None = None
        self._wake: tuple[int, int] | None = None
        self._ready = threading.Event()
        self.ok = False
        self.error = ""

    def start(self, seq: str) -> bool:
        self.stop()
        blocked = hotkey_blocked_reason()
        if blocked:
            self.ok, self.error = False, blocked
            return False
        parsed = parse_hotkey(seq)
        if parsed is None:
            self.ok, self.error = False, f"'{seq}' can't be used as a global hotkey"
            return False
        self._ready.clear()
        self._wake = os.pipe()
        self._thread = threading.Thread(target=self._run, args=parsed, name="GraftSnipHotkey", daemon=True)
        self._thread.start()
        self._ready.wait(3.0)
        return self.ok

    def _run(self, mods: int, keysym_name: str) -> None:
        from Xlib import X, XK, error
        try:
            d = _open_display()
        except Exception as exc:
            self.ok, self.error = False, f"Could not reach the X server ({exc})"
            self._ready.set()
            return
        try:
            code = d.keysym_to_keycode(XK.string_to_keysym(keysym_name))
            root = d.screen().root
            if not code:
                self.ok, self.error = False, "That key isn't on this keyboard"
                self._ready.set()
                return
            failed = []
            handler = lambda err, req: failed.append(err)  # noqa: E731
            for extra in (0, LOCK, NUMLOCK, LOCK | NUMLOCK):  # Caps Lock / Num Lock must not break it
                root.grab_key(code, mods | extra, True, X.GrabModeAsync, X.GrabModeAsync, onerror=handler)
            d.sync()
            if failed:
                self.ok, self.error = False, "That shortcut is already used by another app"
                self._ready.set()
                return
            self.ok, self.error = True, ""
            self._ready.set()
            while True:
                while d.pending_events():
                    ev = d.next_event()
                    if ev.type == X.KeyPress and ev.detail == code:
                        log.info("hotkey received")
                        try:
                            self._callback()
                        except Exception:  # never let a slot error kill the hotkey thread
                            log.exception("hotkey callback failed")
                ready, _, _ = select.select([d.fileno(), self._wake[0]], [], [])
                if self._wake[0] in ready:
                    break
        except error.XError:
            log.exception("hotkey thread failed")
        finally:
            try:
                d.close()
            except Exception:
                pass

    def stop(self) -> None:
        if self._thread and self._thread.is_alive() and self._wake:
            os.write(self._wake[1], b"x")
            self._thread.join(1.5)
        if self._wake:
            for fd in self._wake:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._thread, self._wake, self.ok = None, None, False


def _prop(win, d, name, kind=0):
    atom = d.intern_atom(name)
    got = win.get_full_property(atom, kind)
    return got.value if got is not None else None


def list_windows() -> list[tuple[int, str, tuple[int, int, int, int]]]:
    """Visible top-level windows, top of the stack first, as pixel rects (X11 only)."""
    if is_wayland() and not os.environ.get("DISPLAY"):
        return []
    out: list[tuple[int, str, tuple[int, int, int, int]]] = []
    try:
        d = _open_display()
    except Exception:
        return out
    try:
        root = d.screen().root
        ids = _prop(root, d, "_NET_CLIENT_LIST_STACKING") or []
        cur = _prop(root, d, "_NET_CURRENT_DESKTOP")
        hidden = d.intern_atom("_NET_WM_STATE_HIDDEN")
        skip_types = {d.intern_atom(f"_NET_WM_WINDOW_TYPE_{t}") for t in ("DESKTOP", "DOCK", "SPLASH", "MENU",
                                                                          "DROPDOWN_MENU", "POPUP_MENU", "TOOLTIP",
                                                                          "NOTIFICATION", "COMBO", "DND")}
        me = os.getpid()
        for wid in reversed(list(ids)):
            try:
                win = d.create_resource_object("window", wid)
                pid = _prop(win, d, "_NET_WM_PID")
                if pid is not None and len(pid) and pid[0] == me:
                    continue
                state = _prop(win, d, "_NET_WM_STATE") or []
                if hidden in list(state):
                    continue
                kinds = _prop(win, d, "_NET_WM_WINDOW_TYPE") or []
                if skip_types.intersection(kinds):
                    continue
                desk = _prop(win, d, "_NET_WM_DESKTOP")
                if cur is not None and desk is not None and len(cur) and len(desk) \
                        and desk[0] not in (cur[0], 0xFFFFFFFF):
                    continue
                geo = win.get_geometry()
                pos = root.translate_coords(win, 0, 0)  # the window's origin on the screen
                x, y, w, h = -pos.x, -pos.y, geo.width, geo.height
                ext = _prop(win, d, "_NET_FRAME_EXTENTS")
                if ext is not None and len(ext) == 4:
                    left, right, top, bottom = (int(v) for v in ext)
                    x, y, w, h = x - left, y - top, w + left + right, h + top + bottom
                title = win.get_full_property(d.intern_atom("_NET_WM_NAME"), 0)
                text = title.value.decode("utf-8", "replace") if title is not None else (win.get_wm_name() or "")
                if isinstance(text, bytes):
                    text = text.decode("latin-1", "replace")
                if w >= 8 and h >= 8 and text:
                    out.append((int(wid), text, (x, y, x + w, y + h)))
            except Exception:
                continue
    finally:
        d.close()
    return out


_pointer_display = None


def left_button_down() -> bool:
    """True while the left mouse button is held, wherever the pointer is (X11)."""
    global _pointer_display
    try:
        if _pointer_display is None:
            _pointer_display = _open_display()
        return bool(_pointer_display.screen().root.query_pointer().mask & 0x100)  # Button1Mask
    except Exception:
        return False


# ------------------------------------------------------------------ start with the desktop
def _autostart_file(name: str) -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "autostart" / f"{name.lower()}.desktop"


def get_autostart(name: str) -> bool:
    return _autostart_file(name).exists()


def set_autostart(name: str, command: str | None) -> bool:
    """Add (command given) or remove (None) a per-user autostart entry."""
    path = _autostart_file(name)
    try:
        if command:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("[Desktop Entry]\nType=Application\n"
                            f"Name={name}\nExec={command}\nIcon={name.lower()}\n"
                            "X-GNOME-Autostart-enabled=true\n", encoding="utf-8")
        else:
            path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def show_in_folder(path: Path) -> None:
    env = dict(os.environ)  # a PyInstaller build points LD_LIBRARY_PATH at its own libraries: undo that for other programs
    if "LD_LIBRARY_PATH_ORIG" in env:
        env["LD_LIBRARY_PATH"] = env.pop("LD_LIBRARY_PATH_ORIG")
    elif getattr(sys, "frozen", False):
        env.pop("LD_LIBRARY_PATH", None)
    subprocess.Popen(["xdg-open", str(Path(path).parent)], env=env)


# ------------------------------------------------------------------ Wayland screen capture
def portal_screenshot():
    """Whole-desktop screenshot through xdg-desktop-portal. Returns a QImage, or a null one on failure."""
    from PySide6.QtCore import QEventLoop, QObject, QTimer, Slot
    from PySide6.QtDBus import QDBusConnection, QDBusMessage
    from PySide6.QtGui import QImage

    bus = QDBusConnection.sessionBus()
    if not bus.isConnected():
        return QImage()
    token = "graftsnip" + uuid.uuid4().hex[:12]
    sender = bus.baseService().lstrip(":").replace(".", "_")
    request = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
    loop = QEventLoop()
    result: dict = {}

    class Catcher(QObject):
        @Slot(int, "QVariantMap")
        def response(self, code, results):
            result["code"], result["results"] = code, results
            loop.quit()

    catcher = Catcher()
    bus.connect("org.freedesktop.portal.Desktop", request, "org.freedesktop.portal.Request", "Response",
                catcher, "response(uint,QVariantMap)")
    msg = QDBusMessage.createMethodCall("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
                                        "org.freedesktop.portal.Screenshot", "Screenshot")
    msg.setArguments(["", {"handle_token": token, "interactive": False}])
    reply = bus.call(msg, timeout=5000)
    if reply.type() == QDBusMessage.MessageType.ErrorMessage:
        log.warning("portal screenshot refused: %s", reply.errorMessage())
        return QImage()
    QTimer.singleShot(20000, loop.quit)
    loop.exec()
    uri = (result.get("results") or {}).get("uri", "") if result.get("code") == 0 else ""
    if not uri:
        return QImage()
    path = uri[7:] if uri.startswith("file://") else uri
    from urllib.parse import unquote
    img = QImage(unquote(path))
    try:
        os.unlink(unquote(path))
    except OSError:
        pass
    return img


def cli_screenshot():
    """Fallback for desktops without the portal: whichever screenshot tool is installed."""
    from PySide6.QtGui import QImage
    out = Path(tempfile.mkdtemp(prefix="graftsnip-shot-")) / "shot.png"
    for cmd in (["gnome-screenshot", "-f", str(out)], ["grim", str(out)],
                ["spectacle", "-b", "-n", "-f", "-o", str(out)]):
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, timeout=15, check=False, capture_output=True)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if out.exists():
                img = QImage(str(out))
                shutil.rmtree(out.parent, ignore_errors=True)
                return img
    shutil.rmtree(out.parent, ignore_errors=True)
    return QImage()


def grab_screens() -> list:
    """[(QScreen, QPixmap)] for every screen: a direct grab on X11, the portal screenshot on Wayland."""
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QGuiApplication, QImage, QPixmap

    screens = QGuiApplication.screens()
    if not is_wayland():
        return [(sc, sc.grabWindow(0)) for sc in screens]
    try:
        img = portal_screenshot()
    except Exception:
        log.exception("portal screenshot failed")
        img = QImage()
    if img.isNull():
        img = cli_screenshot()
    if img.isNull():
        log.warning("no Wayland screenshot method worked")
        return [(sc, sc.grabWindow(0)) for sc in screens]
    virtual = screens[0].virtualGeometry()
    kx, ky = img.width() / max(1, virtual.width()), img.height() / max(1, virtual.height())
    out = []
    for sc in screens:
        g = sc.geometry()
        crop = img.copy(QRect(round((g.x() - virtual.x()) * kx), round((g.y() - virtual.y()) * ky),
                              round(g.width() * kx), round(g.height() * ky)))
        out.append((sc, QPixmap.fromImage(crop)))
    return out
