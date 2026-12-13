"""Video mode in the snip screen, a real short recording to MP4, and video thumbnails that drag out the file."""
import os
import sys
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QPoint, QRect, QRectF, Qt  # noqa: E402
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPixmap  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from graftsnip import thumbs  # noqa: E402
from graftsnip.settings import Settings  # noqa: E402


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


def _overlay(session, windows):
    from graftsnip.capture import CaptureOverlay
    sc = QGuiApplication.primaryScreen()
    geo = sc.geometry()
    pm = QPixmap(geo.width(), geo.height())
    pm.fill(QColor("#556677"))
    ov = CaptureOverlay(session, sc, pm, windows, show_toolbar=True)
    ov.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    ov.resize(geo.size())
    ov.show()
    session.overlays.append(ov)
    QApplication.processEvents()
    return ov


def test_record_mode_drag_gives_the_area_to_record(app, tmp_path):
    from graftsnip.capture import CaptureSession
    session = CaptureSession(Settings(tmp_path / "s.json"), [], mode="record")
    got, snips = [], []
    session.record_area.connect(lambda r, _s: got.append(QRect(r)))
    session.captured.connect(lambda *a: snips.append(a))
    ov = _overlay(session, [])
    QTest.mousePress(ov, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(100, 120))
    for i in range(1, 9):
        QTest.mouseMove(ov, QPoint(100, 120) + QPoint(320, 200) * (i / 8))
    QTest.mouseRelease(ov, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(420, 320))
    assert snips == []
    assert len(got) == 1 and abs(got[0].width() - 320) <= 1 and abs(got[0].height() - 200) <= 1


def test_record_mode_click_on_window_records_that_window(app, tmp_path):
    from graftsnip.capture import CaptureSession
    session = CaptureSession(Settings(tmp_path / "s.json"), [], mode="record")
    got = []
    session.record_area.connect(lambda r, _s: got.append(QRect(r)))
    ov = _overlay(session, [("Dialog", QRectF(50, 60, 300, 200))])
    QTest.mouseClick(ov, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(120, 150))
    assert got == [QRect(50, 60, 300, 200)]


def test_v_key_switches_to_record_mode(app, tmp_path):
    from graftsnip.capture import CaptureSession
    session = CaptureSession(Settings(tmp_path / "s.json"), [])
    ov = _overlay(session, [])
    QTest.keyClick(ov, Qt.Key.Key_V)
    assert session.mode == "record"
    session.cancel()


def test_short_recording_makes_a_playable_mp4(app, tmp_path):
    import av
    from graftsnip.recorder import Recorder
    sc = QGuiApplication.primaryScreen()
    path = tmp_path / "clip.mp4"
    rec = Recorder(sc, QRect(0, 0, 301, 181), path, limit_s=1)  # odd size: must be evened for H.264
    done = []
    rec.finished.connect(lambda p, poster, secs: done.append((p, poster, secs)))
    rec.failed.connect(lambda m: done.append(("failed", m)))
    rec.start()
    deadline = time.monotonic() + 8
    while not done and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)
    assert done and done[0][0] == path, done
    _p, poster, secs = done[0]
    assert 0.9 <= secs <= 1.5
    assert not poster.isNull()
    with av.open(str(path)) as f:
        st = f.streams.video[0]
        frames = sum(1 for _ in f.decode(st))
        assert (st.codec_context.width, st.codec_context.height) == (round(301 * rec.ratio) // 2 * 2, round(181 * rec.ratio) // 2 * 2)
    assert frames >= 10, frames


def test_cancelled_recording_leaves_no_file(app, tmp_path):
    from graftsnip.recorder import Recorder
    path = tmp_path / "gone.mp4"
    rec = Recorder(QGuiApplication.primaryScreen(), QRect(0, 0, 200, 120), path, limit_s=30)
    ended = []
    rec.cancelled.connect(lambda: ended.append(True))
    rec.start()
    t = time.monotonic()
    while time.monotonic() - t < 0.4:
        QApplication.processEvents()
    rec.cancel()
    t = time.monotonic()
    while not ended and time.monotonic() - t < 5:
        QApplication.processEvents()
    assert ended and not path.exists()


def test_video_thumbnail_drags_the_mp4_file(app, tmp_path, monkeypatch):
    monkeypatch.setattr(thumbs, "drag_dir", lambda: tmp_path)

    def prepare(self):
        self.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)

    monkeypatch.setattr(thumbs.SnipThumb, "prepare", prepare)
    settings = Settings(tmp_path / "s.json")
    dock = thumbs.ThumbDock(SimpleNamespace(settings=settings))
    clip = tmp_path / "Recording 2026-12-13 at 13.00.00.mp4"
    clip.write_bytes(b"\x00" * 64)
    poster = QImage(640, 360, QImage.Format.Format_RGB32)
    poster.fill(QColor("#224466"))
    t = dock.add_video(clip, poster, 1.0, 12.4)
    mime = t.mime_data()
    assert [u.toLocalFile() for u in mime.urls()] == [str(clip).replace("\\", "/")]
    assert not mime.hasImage()  # a video drop must deliver the file, not a still picture
    t.after_drop(Qt.DropAction.CopyAction)
    assert t not in dock.thumbs and clip.exists()  # thumbnail gone, the saved video stays
    dock.close_all()
