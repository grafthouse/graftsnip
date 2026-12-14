"""Short screen recordings: grab an area of the screen many times a second and encode it to MP4.

The frames are grabbed on the GUI thread (QScreen.grabWindow) and handed to an encoder thread
(PyAV + libx264), so the timer stays smooth. Each frame keeps its real timestamp, which keeps
playback at true speed even when a slow moment drops a frame. GraftSnip's own windows (the
recording frame and its control bar) are excluded from capture, so they never show in the video.
The mouse pointer is drawn into each frame, with a ring while the left button is held down.
"""
from __future__ import annotations

import ctypes
import logging
import queue
import threading
import time
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QImage, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QHBoxLayout, QLabel, QToolButton, QWidget

from . import icons, winapi
from .ui import ACCENT, Pill

log = logging.getLogger("graftsnip.recorder")

FPS = 20
LIMITS = (15, 30, 60, 120)   # seconds a recording may run (chosen in Settings)
RED = QColor("#FF3B30")


def encoder_available() -> bool:
    try:
        import av  # noqa: F401
        return True
    except Exception:
        return False


def _left_button_down() -> bool:
    try:
        return bool(ctypes.windll.user32.GetAsyncKeyState(0x01) & 0x8000)
    except Exception:
        return False


def _cursor_path() -> QPainterPath:
    """A standard arrow pointer, tip at (0, 0), 1 unit = 1 logical px."""
    pts = [(0, 0), (0, 17), (4.2, 13.2), (7.2, 19.6), (10, 18.4), (7, 12.2), (12.4, 12.2)]
    path = QPainterPath(QPointF(*pts[0]))
    for x, y in pts[1:]:
        path.lineTo(x, y)
    path.closeSubpath()
    return path


CURSOR = _cursor_path()


class Encoder(threading.Thread):
    """Takes (rgb bytes, ms) pairs off a queue and writes an H.264 MP4."""

    def __init__(self, path: Path, width: int, height: int):
        super().__init__(daemon=True, name="graftsnip-encoder")
        self.path, self.w, self.h = path, width, height
        self.q: queue.Queue = queue.Queue(maxsize=48)
        self.error: str | None = None
        self.frames = 0
        self.last_ms = 0

    def put(self, data: bytes, ms: int) -> bool:
        try:
            self.q.put_nowait((data, ms))
            return True
        except queue.Full:  # encoder behind: drop this frame, timestamps keep the speed right
            return False

    def finish(self) -> None:
        self.q.put((None, 0))

    def run(self) -> None:
        import av
        import numpy as np
        try:
            out = av.open(str(self.path), "w", options={"movflags": "+faststart"})
            st = out.add_stream("libx264", rate=FPS)
            cc = st.codec_context
            cc.width, cc.height, cc.pix_fmt = self.w, self.h, "yuv420p"
            cc.time_base = Fraction(1, 1000)
            cc.options = {"crf": "21", "preset": "veryfast", "tune": "stillimage"}
            last_pts = -1
            while True:
                data, ms = self.q.get()
                if data is None:
                    break
                arr = np.frombuffer(data, dtype=np.uint8).reshape(self.h, self.w, 3)
                frame = av.VideoFrame.from_ndarray(arr, format="rgb24").reformat(format="yuv420p")
                pts = max(ms, last_pts + 1)
                frame.pts, frame.time_base = pts, Fraction(1, 1000)
                last_pts = pts
                for pkt in st.encode(frame):
                    out.mux(pkt)
                self.frames += 1
                self.last_ms = pts
            for pkt in st.encode(None):
                out.mux(pkt)
            out.close()
        except Exception as e:  # reported back to the GUI thread through self.error
            log.exception("encoding failed")
            self.error = str(e) or type(e).__name__


class RecordFrame(QWidget):
    """A click-through border just outside the area being recorded."""

    M = 4

    def __init__(self, global_rect: QRect):
        super().__init__(None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.Tool | Qt.WindowType.WindowTransparentForInput
                         | Qt.WindowType.WindowDoesNotAcceptFocus | Qt.WindowType.NoDropShadowWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        m = self.M
        self.setGeometry(global_rect.adjusted(-m, -m, m, m))
        winapi.exclude_from_capture(int(self.winId()))

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(RED, 2.0, Qt.PenStyle.DashLine))
        p.setBrush(Qt.BrushStyle.NoBrush)
        r = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
        p.drawRoundedRect(r, 3, 3)
        p.end()


class RecordBar(QWidget):
    """Red dot, elapsed / limit and Stop + Cancel buttons, placed just outside the recorded area."""

    stop = Signal()
    cancel = Signal()

    def __init__(self, limit_s: int):
        super().__init__(None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.Tool | Qt.WindowType.NoDropShadowWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.limit = limit_s
        outer = QHBoxLayout(self)
        outer.setContentsMargins(14, 10, 14, 18)  # room for the pill's shadow
        pill = Pill()
        outer.addWidget(pill)
        lay = QHBoxLayout(pill)
        lay.setContentsMargins(10, 4, 5, 4)
        lay.setSpacing(4)
        self.dot = QLabel()
        self.dot.setFixedSize(12, 12)
        self._dot_on = True
        lay.addWidget(self.dot)
        self.time = QLabel()
        self.time.setMinimumWidth(92)
        f = QFont("Segoe UI")
        f.setPixelSize(13)
        f.setWeight(QFont.Weight.DemiBold)
        f.setStyleHint(QFont.StyleHint.Monospace)
        self.time.setFont(f)
        self.time.setStyleSheet("color: #f4f4f6; padding: 0px 4px;")
        lay.addWidget(self.time)
        stop = QToolButton()
        stop.setObjectName("Done")
        stop.setText("Stop")
        stop.setIcon(icons.icon("stop", 16, normal=icons.ACTIVE))
        stop.setIconSize(QSize(14, 14))
        stop.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        stop.setFixedHeight(30)
        stop.setToolTip("Stop and keep the video  (or press the snip shortcut)")
        stop.setCursor(Qt.CursorShape.PointingHandCursor)
        stop.clicked.connect(self.stop.emit)
        lay.addWidget(stop)
        close = QToolButton()
        close.setIcon(icons.icon("close"))
        close.setIconSize(QSize(16, 16))
        close.setFixedSize(30, 30)
        close.setToolTip("Cancel and throw the video away")
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.clicked.connect(self.cancel.emit)
        lay.addWidget(close)
        self.set_elapsed(0.0)
        self._blink = QTimer(self)
        self._blink.timeout.connect(self._toggle_dot)
        self._blink.start(600)
        winapi.exclude_from_capture(int(self.winId()))

    def _toggle_dot(self) -> None:
        self._dot_on = not self._dot_on
        self._paint_dot()

    def _paint_dot(self) -> None:
        c = RED.name() if self._dot_on else "rgba(255,59,48,70)"
        self.dot.setStyleSheet(f"background: {c}; border-radius: 6px;")

    def set_elapsed(self, s: float) -> None:
        def mmss(v: float) -> str:
            v = int(v)
            return f"{v // 60}:{v % 60:02d}"
        self.time.setText(f"{mmss(s)} / {mmss(self.limit)}")
        self._paint_dot()

    def place(self, area: QRect, avail: QRect) -> None:
        self.adjustSize()
        w, h = self.width(), self.height()
        x = area.center().x() - w // 2
        y = area.bottom() + 6                      # below the area if it fits
        if y + h > avail.bottom():
            y = area.top() - h - 2                 # else above it
        if y < avail.top():
            y = area.bottom() - h - 8              # full-screen area: inside, at the bottom (still hidden from the video)
        x = min(max(avail.left() + 4, x), avail.right() - w - 4)
        self.move(x, y)


class Recorder(QObject):
    """One recording session. Emits finished(path, poster, seconds) or failed(message)."""

    finished = Signal(object, QImage, float)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, screen, rect: QRect, path: Path, limit_s: int):
        """`rect` is in the screen's logical coordinates, relative to its top-left."""
        super().__init__()
        self.screen = screen
        self.rect = QRect(rect)
        self.path = Path(path)
        self.limit = max(1, int(limit_s))
        self.ratio = screen.devicePixelRatio() or 1.0
        geo = screen.geometry()
        self.origin = geo.topLeft()
        w = int(round(rect.width() * self.ratio)) // 2 * 2   # H.264 wants even sizes
        h = int(round(rect.height() * self.ratio)) // 2 * 2
        self.size = QSize(max(2, w), max(2, h))
        self.global_rect = QRect(self.origin + rect.topLeft(), rect.size())
        self.encoder: Encoder | None = None
        self.poster = QImage()
        self.t0 = 0.0
        self.dropped = 0
        self.grabbed = 0
        self.running = False
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(int(1000 / FPS))
        self._timer.timeout.connect(self._tick)
        self.frame = RecordFrame(self.global_rect)
        self.bar = RecordBar(self.limit)
        self.bar.stop.connect(self.stop)
        self.bar.cancel.connect(self.cancel)

    # ------------------------------------------------------------------ control
    def start(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.encoder = Encoder(self.path, self.size.width(), self.size.height())
        self.encoder.start()
        self.frame.show()
        self.bar.place(self.global_rect, self.screen.availableGeometry())
        self.bar.show()
        self.running = True
        self.t0 = time.monotonic()
        log.info("recording %dx%d to %s (limit %ss)", self.size.width(), self.size.height(), self.path, self.limit)
        self._tick()
        self._timer.start()

    def stop(self) -> None:
        if not self.running:
            return
        self._tick(final=True)  # the very last moment is in the video too
        self._end()
        enc = self.encoder
        enc.finish()
        self._wait_for(enc, keep=True)

    def cancel(self) -> None:
        if not self.running:
            return
        self._end()
        enc = self.encoder
        enc.finish()
        self._wait_for(enc, keep=False)

    def _end(self) -> None:
        self.running = False
        self._timer.stop()
        self.frame.hide()
        self.bar.hide()
        self.frame.deleteLater()
        self.bar.deleteLater()

    def _wait_for(self, enc: Encoder, keep: bool) -> None:
        if enc.is_alive():
            QTimer.singleShot(40, lambda: self._wait_for(enc, keep))
            return
        secs = enc.last_ms / 1000.0
        log.info("recording ended: %d frames, %.1fs, %d dropped, kept=%s", enc.frames, secs, self.dropped, keep)
        if not keep:
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass
            self.cancelled.emit()
        elif enc.error or enc.frames == 0:
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass
            self.failed.emit(enc.error or "No frames were recorded.")
        else:
            self.finished.emit(self.path, self.poster, secs)

    # ------------------------------------------------------------------ frames
    def grab(self) -> QImage:
        """The area as it looks right now, pointer included, at exactly self.size."""
        r = self.rect
        img = self.screen.grabWindow(0, r.x(), r.y(), r.width(), r.height()).toImage()
        if img.size() != self.size:
            img = img.copy(0, 0, self.size.width(), self.size.height()) \
                if img.width() >= self.size.width() and img.height() >= self.size.height() \
                else img.scaled(self.size, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
        img = img.convertToFormat(QImage.Format.Format_RGB888)
        self._draw_pointer(img)
        return img

    def _draw_pointer(self, img: QImage) -> None:
        pos = QCursor.pos() - self.global_rect.topLeft()
        if not QRect(QPoint(-24, -24), self.rect.size() + QSize(24, 24)).contains(pos):
            return
        k = self.ratio
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.translate(pos.x() * k, pos.y() * k)
        p.scale(k, k)
        if _left_button_down():
            p.setPen(QPen(QColor(ACCENT), 2.5))
            p.setBrush(QColor(0, 191, 219, 60))
            p.drawEllipse(QPointF(0, 0), 16, 16)
        p.setPen(QPen(QColor("#000000"), 1.3))
        p.setBrush(QColor("#FFFFFF"))
        p.drawPath(CURSOR)
        p.end()

    def _tick(self, final: bool = False) -> None:
        if not self.running:
            return
        elapsed = time.monotonic() - self.t0
        try:
            img = self.grab()
        except Exception:
            log.exception("grab failed")
            return
        self.grabbed += 1
        self.poster = img
        bpl = img.bytesPerLine()
        w3 = self.size.width() * 3
        raw = bytes(img.constBits())
        if bpl != w3:  # strip row padding
            raw = b"".join(raw[i * bpl:i * bpl + w3] for i in range(self.size.height()))
        if not self.encoder.put(raw, int(elapsed * 1000)):
            self.dropped += 1
        self.bar.set_elapsed(elapsed)
        if not final and elapsed >= self.limit:
            log.info("recording hit its %ss limit", self.limit)
            self.stop()
