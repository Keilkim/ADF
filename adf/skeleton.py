"""Skeleton screens shown while a PDF opens.

Stage 1 is LoadingSkeleton: thumbnail and page placeholders in the shape of
the workspace, shown at once, with a progress strip that fades in only when
opening takes longer than reveal_delay_ms. Stage 2 (pages whose pixmap is not
rendered yet) paints the same placeholders with paint_skeleton.

One ShimmerClock drives every sweep. It runs only while something subscribes
and Windows allows animation; otherwise the placeholders stay still.
"""
import time
import weakref

from PySide6.QtCore import QCoreApplication, QEasingCurve, QObject, QPropertyAnimation, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QLinearGradient, QPainter
from PySide6.QtWidgets import (QAbstractScrollArea, QFrame, QGraphicsOpacityEffect, QHBoxLayout, QLabel,
                               QProgressBar, QPushButton, QVBoxLayout, QWidget)
from shiboken6 import isValid

from . import fullscreen
from .progress_widgets import Spinner
from .theme import SIDEBAR, SKELETON_BASE, SKELETON_HIGHLIGHT, WORKSPACE

PERIOD_MS = 1200
FRAME_MS = 33
A4_RATIO = 842/595


class ShimmerClock(QObject):
    """App-wide phase for the skeleton sweep; repaints subscribers per frame.

    A QAbstractScrollArea subscriber has its viewport repainted, so a view
    can subscribe itself rather than a viewport wrapper nobody keeps.
    """
    _instance = None

    @classmethod
    def instance(cls):
        if cls._instance is None or not isValid(cls._instance):
            cls._instance = cls(QCoreApplication.instance())
        return cls._instance

    def __init__(self, parent=None):
        super().__init__(parent)
        self.subscribers = weakref.WeakSet()
        self.started = time.monotonic()
        self.timer = QTimer(self)
        self.timer.setInterval(FRAME_MS)
        self.timer.timeout.connect(self.tick)

    def subscribe(self, widget):
        self.subscribers.add(widget)
        self._sync()

    def unsubscribe(self, widget):
        self.subscribers.discard(widget)
        self._sync()

    def _alive(self):
        alive = []
        for widget in list(self.subscribers):
            if isValid(widget):
                alive.append(widget)
            else:
                self.subscribers.discard(widget)
        return alive

    def _sync(self):
        if self._alive() and fullscreen.motion_enabled():
            if not self.timer.isActive():
                self.started = time.monotonic()
                self.timer.start()
        else:
            self.timer.stop()

    def phase(self) -> float:
        """0 to 1 through one sweep; 0 (no visible highlight) while stopped."""
        if not self.timer.isActive():
            return 0.0
        elapsed = (time.monotonic()-self.started)*1000
        return (elapsed % PERIOD_MS)/PERIOD_MS

    def tick(self):
        alive = self._alive()
        if not alive:
            self.timer.stop()
            return
        for widget in alive:
            target = widget.viewport() if isinstance(widget, QAbstractScrollArea) else widget
            target.update()


def paint_skeleton(painter, rect, phase, span_x0=0.0, span_w=None, radius=0.0):
    """Fill `rect` with the placeholder grey and the sweep at `phase`.

    The sweep crosses the horizontal span [span_x0, span_x0+span_w] in the
    painter's coordinates, so neighbouring placeholders share one sweep. By
    default the span is the rectangle itself. Phase 0 shows no highlight.
    """
    rect = QRectF(rect)
    if rect.isEmpty():
        return
    if span_w is None:
        span_x0, span_w = rect.left(), rect.width()
    painter.save()
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(SKELETON_BASE))
    if radius:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.drawRoundedRect(rect, radius, radius)
    else:
        painter.drawRect(rect)
    band = max(48.0, min(320.0, span_w*.35))
    center = span_x0-band/2+phase*(span_w+band)
    left, right = center-band/2, center+band/2
    if phase > 0 and right > rect.left() and left < rect.right():
        gradient = QLinearGradient(left, 0, right, 0)
        clear = QColor(SKELETON_HIGHLIGHT)
        clear.setAlpha(0)
        gradient.setColorAt(0, clear)
        gradient.setColorAt(.5, QColor(SKELETON_HIGHLIGHT))
        gradient.setColorAt(1, clear)
        painter.setBrush(gradient)
        sweep = rect.intersected(QRectF(left, rect.top(), band, rect.height()))
        if radius:
            painter.setClipRect(sweep)
            painter.drawRoundedRect(rect, radius, radius)
        else:
            painter.drawRect(sweep)
    painter.restore()


class LoadingSkeleton(QWidget):
    """The workspace's shape while a PDF opens, with an inline progress strip.

    It matches TaskProgressDialog where callers use it: stage, detail, bar,
    count, cancel_button, canceled, update_progress(), reject() and
    cancelRequested.
    """
    cancelRequested = Signal()
    progressed = Signal(dict)

    THUMBNAILS = 6
    RAIL_WIDTH = 168

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('loadingSkeleton')
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAccessibleName('문서를 불러오는 중')
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.canceled = False
        self.reveal_delay_ms = 300
        self.page_ratio = A4_RATIO
        self.revealed = False
        self.fade = None

        self.name = QLabel('', self)
        self.name.setObjectName('loadingName')
        self.name.setTextFormat(Qt.TextFormat.PlainText)

        self.strip = QFrame(self)
        self.strip.setObjectName('loadingStrip')
        outer = QVBoxLayout(self.strip)
        outer.setContentsMargins(18, 14, 18, 14)
        outer.setSpacing(8)
        row = QHBoxLayout()
        row.setSpacing(10)
        self.spinner = Spinner()
        row.addWidget(self.spinner)
        self.stage = QLabel('문서를 여는 중입니다')
        self.stage.setObjectName('loadingStage')
        self.stage.setWordWrap(True)
        row.addWidget(self.stage, 1)
        self.cancel_button = QPushButton('취소')
        self.cancel_button.clicked.connect(self.reject)
        row.addWidget(self.cancel_button, 0, Qt.AlignmentFlag.AlignVCenter)
        outer.addLayout(row)
        self.detail = QLabel('')
        self.detail.setObjectName('muted')
        self.detail.setWordWrap(True)
        outer.addWidget(self.detail)
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        outer.addWidget(self.bar)
        self.count = QLabel('처리량을 확인하는 중입니다')
        self.count.setObjectName('muted')
        outer.addWidget(self.count)
        self.strip.hide()

        self.reveal_timer = QTimer(self)
        self.reveal_timer.setSingleShot(True)
        self.reveal_timer.timeout.connect(self.reveal)

    # Progress API shared with TaskProgressDialog.
    def update_progress(self, data):
        if self.canceled:
            return
        self.stage.setText(str(data.get('stage', '처리 중')))
        self.detail.setText(str(data.get('detail', '')))
        done, total = data.get('completed'), data.get('total')
        if isinstance(done, (int, float)) and isinstance(total, (int, float)) and total > 0:
            percent = min(100, max(0, int(done*100/total)))
            self.bar.setRange(0, 100)
            self.bar.setValue(percent)
            self.count.setText(f'변환한 페이지 {done:,} / {total:,} · {percent}%'
                               if data.get('unit') == 'ocr_pages' else f'현재 단계 {percent}% · {done:,} / {total:,}')
        else:
            self.bar.setRange(0, 0)
            self.count.setText('처리 중 · 이 단계는 진행률을 계산할 수 없습니다')
        self.progressed.emit(dict(data))

    def reject(self):
        if self.canceled:
            return
        self.canceled = True
        self.stage.setText('문서 열기를 취소하고 있습니다')
        self.detail.setText('읽고 있던 파일을 닫습니다. 열려 있던 문서는 그대로 남습니다.')
        self.cancel_button.setEnabled(False)
        self.cancelRequested.emit()

    def reset(self, name=''):
        """Prepare for another load: progress cleared, strip hidden again."""
        self.canceled = False
        self.cancel_button.setEnabled(True)
        self.stage.setText('문서를 여는 중입니다')
        self.detail.setText('')
        self.bar.setRange(0, 0)
        self.count.setText('처리량을 확인하는 중입니다')
        self.set_name(name)
        self.revealed = False
        self._stop_fade()
        self.strip.hide()
        self.reveal_timer.stop()
        if self.isVisible():
            self._arm_reveal()

    def set_name(self, name):
        self.name.setText(str(name))
        self.name.setToolTip(str(name))
        self._place()

    def set_page_ratio(self, ratio):
        """Height / width of the first page, when the caller knows it."""
        try:
            ratio = float(ratio)
        except (TypeError, ValueError):
            return
        if ratio > 0:
            self.page_ratio = min(5.0, max(.2, ratio))
            self._place()
            self.update()

    # Reveal the strip only for slow loads; placeholders show at once.
    def _arm_reveal(self):
        if self.revealed:
            return
        if self.reveal_delay_ms <= 0:
            self.reveal()
        else:
            self.reveal_timer.start(self.reveal_delay_ms)

    def reveal(self):
        if self.revealed:
            return
        self.revealed = True
        self._place()
        self.strip.show()
        self.strip.raise_()
        if fullscreen.motion_enabled():
            effect = QGraphicsOpacityEffect(self.strip)
            effect.setOpacity(0)
            self.strip.setGraphicsEffect(effect)
            self.fade = QPropertyAnimation(effect, b'opacity', self)
            self.fade.setDuration(180)
            self.fade.setStartValue(0.0)
            self.fade.setEndValue(1.0)
            self.fade.setEasingCurve(QEasingCurve.Type.OutCubic)
            self.fade.finished.connect(self._stop_fade)
            self.fade.start()

    def _stop_fade(self):
        if self.fade is not None:
            self.fade.stop()
            self.fade.deleteLater()
            self.fade = None
        # Drop the effect so the finished strip renders without an offscreen pass.
        self.strip.setGraphicsEffect(None)

    def showEvent(self, event):
        super().showEvent(event)
        self._place()
        ShimmerClock.instance().subscribe(self)
        self._arm_reveal()

    def hideEvent(self, event):
        ShimmerClock.instance().unsubscribe(self)
        self.reveal_timer.stop()
        super().hideEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.reject()
            event.accept()
            return
        super().keyPressEvent(event)

    # Geometry shared by painting and child placement.
    def _rail_width(self):
        return self.RAIL_WIDTH if self.width() >= 640 else 0

    def _page_rects(self):
        rail = self._rail_width()
        area = self.width()-rail
        width = max(120.0, min(760.0, area-96.0))
        height = width*self.page_ratio
        x = rail+(area-width)/2
        y = 64.0
        rects = []
        for _ in range(3):
            rects.append(QRectF(x, y, width, height))
            y += height+22
            if len(rects) >= 2 and y > self.height():
                break
        return rects

    def _thumbnail_rects(self):
        rail = self._rail_width()
        if not rail:
            return []
        width = 104.0
        height = min(160.0, width*self.page_ratio)
        x = (rail-width)/2
        return [QRectF(x, 18+i*(height+26), width, height) for i in range(self.THUMBNAILS)]

    def _place(self):
        rail = self._rail_width()
        area = self.width()-rail
        first = self._page_rects()[0]
        self.name.setGeometry(int(first.left()), 22, int(max(80, first.width())), 26)
        width = int(min(520, max(240, area-48)))
        self.strip.setFixedWidth(width)
        self.strip.adjustSize()
        x = rail+(area-width)//2
        y = int(min(first.top()+48, max(64, self.height()-self.strip.height()-24)))
        self.strip.move(x, y)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(WORKSPACE))
        rail = self._rail_width()
        if rail:
            painter.fillRect(QRectF(0, 0, rail, self.height()), QColor(SIDEBAR))
        phase = ShimmerClock.instance().phase()
        span = float(self.width())
        for rect in self._thumbnail_rects():
            paint_skeleton(painter, rect, phase, 0.0, span, radius=4)
        shadow = QColor(32, 40, 52, 22)
        for rect in self._page_rects():
            painter.fillRect(rect.translated(0, 2), shadow)
            paint_skeleton(painter, rect, phase, 0.0, span)
        painter.end()
