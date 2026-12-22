"""Look of the CRX viewer: dark theme, transport icons, timeline and section helpers."""

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPalette, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QAbstractSpinBox, QComboBox, QFrame, QScrollArea, QSlider,
)

ACCENT = "#e8873a"
TEXT = "#d6d9de"

STYLE = """
QMainWindow, QMenuBar, QStatusBar { background: #1b1d20; }
QMenuBar { padding: 2px 6px; border-bottom: 1px solid #101113; }
QMenuBar::item { padding: 5px 10px; background: transparent; border-radius: 3px; }
QMenuBar::item:selected { background: #33373d; }
QMenu { background: #26292e; border: 1px solid #101113; padding: 4px; }
QMenu::item { padding: 5px 28px 5px 24px; border-radius: 3px; }
QMenu::item:selected { background: #3b4048; }
QMenu::item:disabled { color: #6b7078; }
QMenu::separator { height: 1px; background: #3a3e45; margin: 4px 8px; }
QStatusBar { color: #9aa0a8; border-top: 1px solid #101113; }
QSplitter::handle { background: #101113; }
QScrollArea { border: none; background: transparent; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 0; }
QScrollBar::handle:vertical { background: #4a4f57; border-radius: 4px; min-height: 30px; margin: 1px; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; width: 0; }

QTabWidget::pane { border: none; }
QTabWidget#pages > QTabBar { background: #1b1d20; }
QTabWidget#pages > QTabBar::tab {
    background: #1b1d20; color: #9aa0a8; padding: 9px 4px; min-width: 88px;
    border-bottom: 2px solid transparent; font-weight: 600;
}
QTabWidget#pages > QTabBar::tab:selected { color: #ffffff; border-bottom: 2px solid #e8873a; }
QTabWidget#pages > QTabBar::tab:hover:!selected { color: #d6d9de; }
QTabWidget#tools > QTabBar::tab {
    background: #2b2e33; color: #aeb4bc; padding: 5px 11px; margin: 6px 2px 6px 0; border-radius: 4px;
}
QTabWidget#tools > QTabBar::tab:selected { background: #474d56; color: #ffffff; }

QGroupBox {
    background: #26292e; border: 1px solid #1a1c1f; border-radius: 5px;
    margin-top: 0; padding: 30px 8px 8px 8px; font-weight: 600;
}
QGroupBox::title {
    subcontrol-origin: border; subcontrol-position: top left; padding: 8px 10px; color: #ffffff;
    background: transparent;
}

QPushButton {
    background: #3a3e45; color: #e4e6ea; border: 1px solid #1a1c1f; border-radius: 4px; padding: 5px 12px;
}
QPushButton:hover { background: #474c55; }
QPushButton:pressed { background: #2f3338; }
QPushButton:disabled { color: #6b7078; background: #2b2e33; }
QPushButton#primary { background: #e8873a; color: #17181a; font-weight: 700; padding: 10px; }
QPushButton#primary:hover { background: #f59a50; }
QPushButton#primary:disabled { background: #6e5038; color: #26292e; }
QPushButton#transport { background: transparent; border: none; padding: 5px; }
QPushButton#transport:hover { background: #33373d; }

QSlider#value::groove:horizontal { height: 3px; background: #4a4f57; border-radius: 1px; }
QSlider#value::handle:horizontal {
    background: #cfd3d9; width: 12px; height: 12px; margin: -5px 0; border-radius: 6px;
}
QSlider#value::handle:horizontal:hover { background: #ffffff; }
QSlider#value::handle:horizontal:disabled { background: #5a5f67; }
QProgressBar { background: #1b1d20; border: 1px solid #101113; border-radius: 4px; text-align: center; }
QProgressBar::chunk { background: #e8873a; border-radius: 3px; }
QLabel#hint { color: #9aa0a8; font-weight: normal; }
QLabel#clipName { color: #ffffff; font-weight: 600; }
QLabel#timecode { color: #ffffff; font-family: Consolas; font-size: 16px; }
QLabel#duration { color: #9aa0a8; font-family: Consolas; font-size: 13px; }
QToolTip { background: #33373d; color: #ffffff; border: 1px solid #101113; padding: 4px; }
"""


def apply_theme(app):
    app.setStyle("Fusion")
    palette = QPalette()
    for role, colour in (
        (QPalette.ColorRole.Window, "#212327"), (QPalette.ColorRole.WindowText, TEXT),
        (QPalette.ColorRole.Base, "#17181b"), (QPalette.ColorRole.AlternateBase, "#26292e"),
        (QPalette.ColorRole.Text, TEXT), (QPalette.ColorRole.Button, "#33373d"),
        (QPalette.ColorRole.ButtonText, TEXT), (QPalette.ColorRole.BrightText, "#ffffff"),
        (QPalette.ColorRole.Highlight, ACCENT), (QPalette.ColorRole.HighlightedText, "#17181a"),
        (QPalette.ColorRole.ToolTipBase, "#33373d"), (QPalette.ColorRole.ToolTipText, "#ffffff"),
        (QPalette.ColorRole.PlaceholderText, "#7d838b"), (QPalette.ColorRole.Link, ACCENT),
    ):
        palette.setColor(role, QColor(colour))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text,
                 QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor("#6b7078"))
    app.setPalette(palette)
    app.setStyleSheet(STYLE)


def transport_icon(name):
    """Drawn icons: the media characters turn into colour emoji with some fonts."""
    pixmap = QPixmap(48, 48)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#e4e6ea"))

    def triangle(left, right):
        painter.drawPolygon(QPolygonF([QPointF(left, 8), QPointF(left, 40), QPointF(right, 24)]))

    def bar(left, width=5):
        painter.drawRect(QRectF(left, 8, width, 32))

    if name == "play":
        triangle(12, 40)
    elif name == "pause":
        bar(12, 8)
        bar(28, 8)
    elif name == "previous":
        triangle(34, 12)
    elif name == "next":
        triangle(14, 36)
    elif name == "first":
        bar(8)
        triangle(40, 16)
    elif name == "last":
        triangle(8, 32)
        bar(35)
    painter.end()
    return QIcon(pixmap)


def timecode(index, fps):
    """HH:MM:SS:FF of a frame number."""
    rate = max(1, round(fps))
    seconds, frames = divmod(int(index), rate)
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}:{frames:02d}"


class Timeline(QSlider):
    """Frame slider drawn as the ruler of an editing program; a click goes to that frame."""

    MARGIN = 10

    def __init__(self, parent=None):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.fps = 25.0
        self.cached = []            # [(first, last)] runs of frames ready in memory
        self.setFixedHeight(46)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def set_fps(self, fps):
        self.fps = fps or 25.0
        self.update()

    def set_cached(self, frames):
        runs = []
        for frame in sorted(frames):
            if runs and frame == runs[-1][1] + 1:
                runs[-1][1] = frame
            else:
                runs.append([frame, frame])
        self.cached = runs
        self.update()

    def _x(self, frame):
        span = max(1, self.maximum() - self.minimum())
        return self.MARGIN + (frame - self.minimum()) / span * (self.width() - 2 * self.MARGIN)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        width, height = self.width(), self.height()
        painter.fillRect(self.rect(), QColor("#17181b"))
        track = QRectF(self.MARGIN, 22, width - 2 * self.MARGIN, height - 28)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#2f4a5c" if self.maximum() else "#26292e"))
        painter.drawRoundedRect(track, 3, 3)
        if self.maximum() <= 0:
            return
        seconds = self.maximum() / self.fps
        step = next((s for s in (1, 2, 5, 10, 15, 30, 60, 120, 300, 600)
                     if track.width() * s / max(seconds, 0.01) >= 64), 1800)
        font = QFont(painter.font())
        font.setPixelSize(10)
        painter.setFont(font)
        for second in range(0, int(seconds) + 1, step):
            x = self._x(second * self.fps)
            painter.setPen(QPen(QColor("#5a6069"), 1))
            painter.drawLine(QPointF(x, 14), QPointF(x, 21))
            if x + 34 < width:
                painter.setPen(QColor("#9aa0a8"))
                painter.drawText(QPointF(x + 4, 14), f"{second // 60:02d}:{second % 60:02d}")
        x = self._x(self.sliderPosition())
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#3f6782"))
        painter.drawRoundedRect(QRectF(track.left(), track.top(), x - track.left(), track.height()), 3, 3)
        painter.setBrush(QColor("#5fae6b"))
        for first, last in self.cached:
            left = self._x(first)
            painter.drawRect(QRectF(left, height - 4, max(1.0, self._x(last) - left), 3))
        painter.setPen(QPen(QColor(ACCENT), 2))
        painter.drawLine(QPointF(x, 8), QPointF(x, height - 2))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(ACCENT))
        painter.drawPolygon(QPolygonF([
            QPointF(x - 6, 2), QPointF(x + 6, 2), QPointF(x + 6, 8), QPointF(x, 14), QPointF(x - 6, 8),
        ]))

    def _go_to(self, x):
        usable = max(1, self.width() - 2 * self.MARGIN)
        share = min(1.0, max(0.0, (x - self.MARGIN) / usable))
        self.setValue(round(self.minimum() + share * (self.maximum() - self.minimum())))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._go_to(event.position().x())
            event.accept()

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton:
            self._go_to(event.position().x())

    def mouseReleaseEvent(self, event):
        event.accept()


class WheelGuard(QObject):
    """Scrolling a page must not change the setting that passes under the pointer."""

    def protect(self, root):
        for kind in (QAbstractSpinBox, QComboBox, QSlider):
            for widget in root.findChildren(kind):
                widget.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
                widget.installEventFilter(self)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Wheel and not watched.hasFocus():
            event.ignore()      # goes on to the scroll area
            return True
        return super().eventFilter(watched, event)


def scrolled(widget):
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    area.setWidget(widget)
    return area
