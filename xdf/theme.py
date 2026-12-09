from PySide6.QtCore import QPointF, QRectF, Qt
from pathlib import Path
import sys
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPalette, QPen, QPixmap
from PySide6.QtWidgets import QPushButton

# Keep the signature vermilion for emphasis; use cool neutrals around it.
from .brand import ACCENT
ACCENT_HOVER = '#d63e50'
ACCENT_TEXT = '#9f3548'
ACCENT_SOFT = '#faf1f3'
ACCENT_SELECTED = '#f7e3e6'
SURFACE = '#f8fafc'
WORKSPACE = '#e9edf3'
# Loading placeholders: a cool grey with a lighter sweep (see skeleton.py).
SKELETON_BASE = '#e3e7ed'
SKELETON_HIGHLIGHT = '#f1f4f8'
SIDEBAR = '#f1f5f9'


def apply_theme(app):
    """Keep the entire application light, including Qt's unstyled controls."""
    app.styleHints().setColorScheme(Qt.ColorScheme.Light)
    app.setStyle('Fusion')
    palette = QPalette()
    colors = {
        'Window': SURFACE, 'WindowText': '#303238', 'Base': '#ffffff',
        'AlternateBase': '#f4f4f5', 'Text': '#303238', 'Button': '#ffffff',
        'ButtonText': '#303238', 'BrightText': '#ffffff', 'Light': '#ffffff',
        'Midlight': '#eeeeef', 'Mid': '#c7c8cb', 'Dark': '#8b8d92',
        'Shadow': '#62656b', 'Highlight': ACCENT_SELECTED, 'HighlightedText': '#303238',
        'Link': ACCENT_TEXT, 'LinkVisited': ACCENT_TEXT, 'ToolTipBase': '#ffffff',
        'ToolTipText': '#303238', 'PlaceholderText': '#797d84', 'Accent': ACCENT,
    }
    for role, color in colors.items():
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(color))
    for role in ('WindowText', 'Text', 'ButtonText'):
        palette.setColor(QPalette.ColorGroup.Disabled, getattr(QPalette.ColorRole, role), QColor('#96999f'))
    app.setPalette(palette)
    app.setStyleSheet(STYLE)


def button_icon(pixmap):
    """Keep the glyph's alpha coverage when Qt asks for an enabled hover icon."""
    active = QPixmap(pixmap)
    painter = QPainter(active)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(active.rect(), QColor(ACCENT))
    painter.end()
    result = QIcon(pixmap)
    result.addPixmap(active, QIcon.Mode.Active)
    return result


class IconPushButton(QPushButton):
    def initStyleOption(self, option):
        super().initStyleOption(option)
        if self.isEnabled() and not option.icon.isNull():
            # QPushButton normally requests Active on keyboard focus. Use the
            # pointer for the icon and leave the focus indicator to the style.
            mode = QIcon.Mode.Active if self.underMouse() else QIcon.Mode.Normal
            state = QIcon.State.On if self.isChecked() else QIcon.State.Off
            option.icon = QIcon(option.icon.pixmap(option.iconSize, self.devicePixelRatioF(), mode, state))


def icon(name, color='#525b6a'):
    if name == 'hwpx':
        root = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent.parent))
        folder = root / 'assets' / 'icons'
        result = QIcon(str(folder / 'pdf-to-hwpx.svg'))
        for state in QIcon.State:
            result.addFile(str(folder / 'pdf-to-hwpx-hover.svg'), mode=QIcon.Mode.Active, state=state)
        return result
    pm = QPixmap(24, 24)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(QPen(QColor(color), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    lines = {
        'open': [(3,8,9,8),(9,8,11,5),(11,5,20,5),(20,5,20,9),(3,8,3,20),(3,20,19,20),(19,20,22,10),(22,10,7,10),(7,10,3,20)],
        'save': [(5,3,18,3),(18,3,21,6),(21,6,21,21),(21,21,3,21),(3,21,3,3),(3,3,5,3),(7,3,7,9),(7,9,17,9),(17,9,17,3),(7,21,7,14),(7,14,17,14),(17,14,17,21)],
        'save_as': [(7,4,7,2),(7,2,19,2),(19,2,22,5),(22,5,22,17),(22,17,20,17),
                    (3,7,15,7),(15,7,18,10),(18,10,18,22),(18,22,3,22),(3,22,3,7),
                    (6,7,6,12),(6,12,13,12),(13,12,13,7),(6,22,6,17),(6,17,15,17),(15,17,15,22)],
        'eraser': [(3,14,13,4),(13,4,21,12),(21,12,11,22),(11,22,7,22),(7,22,3,18),(3,18,3,14),
                   (8,9,16,17),(7,22,21,22)],
        'options_arrow': [(6,6,18,18),(10,18,18,18),(18,10,18,18)],
        'magnet': [],
        'hand': [],
        'ocr': [(8,3,8,1),(8,1,19,1),(19,1,22,4),(22,4,22,17),
                (4,11,4,5),(4,5,14,5),(14,5,18,9),(18,9,18,11),(14,5,14,9),(14,9,18,9)],
        'pen': [(4,16,15,5),(15,5,19,9),(19,9,8,20),(8,20,3,21),(3,21,4,16),(4,16,8,20),(14,6,18,10),(16,4,18,2),(18,2,22,6),(22,6,20,8)],
        'capture': [(8,3,3,3),(3,3,3,8),(16,3,21,3),(21,3,21,8),(3,16,3,21),(3,21,8,21),(21,16,21,21),(21,21,16,21),(8,12,16,12),(12,8,12,16)],
        'merge': [(4,4,8,4),(8,4,12,11),(20,4,16,4),(16,4,12,11),(12,11,12,21),(8,17,12,21),(12,21,16,17)],
        'split': [(12,3,12,11),(12,11,5,18),(12,11,19,18),(5,13,5,18),(5,18,10,18),(14,18,19,18),(19,18,19,13)],
        'extract': [(3,3,12,3),(12,3,15,6),(15,6,15,10),(3,3,3,21),(3,21,12,21),
                    (12,3,12,6),(12,6,15,6),(10,15,22,15),(18,11,22,15),(22,15,18,19)],
        'object_select': [(3,3,9,3),(3,3,3,9),(15,3,21,3),(21,3,21,9),(3,15,3,21),(3,21,9,21),
                          (10,9,10,20),(10,20,13,17),(13,17,16,22),(16,22,19,20),(19,20,16,15),(16,15,21,15),(21,15,10,9)],
        'number_edit': [(15,11,13.5,22),(20,11,18.5,22),(11,15,22,15),(10.5,19,21.5,19)],
        'rotate': [(5,9,5,3),(5,9,11,9),(5,8,10,4),(10,4,17,5),(17,5,21,11),(21,11,19,18),(19,18,12,21),(12,21,6,18)],
        'trash': [(4,6,20,6),(9,6,9,3),(9,3,15,3),(15,3,15,6),(6,6,7,21),(7,21,17,21),(17,21,18,6),(10,10,10,17),(14,10,14,17)],
        'plus': [(12,5,12,19),(5,12,19,12)],
        'close': [(7,7,17,17),(17,7,7,17)],
        'minus': [(5,12,19,12)],
        'fullscreen': [(9,4,4,4),(4,4,4,9),(15,4,20,4),(20,4,20,9),(4,15,4,20),(4,20,9,20),(20,15,20,20),(20,20,15,20)],
        'fullscreen_exit': [(4,9,9,9),(9,9,9,4),(20,9,15,9),(15,9,15,4),(9,20,9,15),(9,15,4,15),(15,20,15,15),(15,15,20,15)],
        'fit_width': [(3,5,21,5),(21,5,21,19),(21,19,3,19),(3,19,3,5),(7,12,17,12),(9,10,7,12),(7,12,9,14),(15,10,17,12),(17,12,15,14)],
        'fit_page': [(7,3,17,3),(17,3,17,21),(17,21,7,21),(7,21,7,3),(12,7,12,17),(10,9,12,7),(12,7,14,9),(10,15,12,17),(12,17,14,15)],
        'undo': [(8,5,3,10),(3,10,8,15),(3,10,15,10),(15,10,20,13),(20,13,20,19)],
        'redo': [(16,5,21,10),(21,10,16,15),(21,10,9,10),(9,10,4,13),(4,13,4,19)],
        'number': [(9,3,7,21),(17,3,15,21),(4,9,21,9),(3,16,20,16)],
        'image': [(3,3,21,3),(21,3,21,21),(21,21,3,21),(3,21,3,3),(3,17,9,11),(9,11,14,16),(14,16,17,12),(17,12,21,16)],
        'text': [(4,4,20,4),(12,4,12,21),(8,21,16,21),(4,4,4,8),(20,4,20,8)],
        'text_add': [(3,4,15,4),(9,4,9,19),(6,19,12,19),(3,4,3,7),(15,4,15,7),(18,13,18,21),(14,17,22,17)],
        # A save disk with a downward arrow at its lower right: a smaller file.
        'compress': [(4,2,13,2),(13,2,16,5),(16,5,16,17),(16,17,2,17),(2,17,2,2),(2,2,4,2),
                     (5,2,5,7),(5,7,12,7),(12,7,12,2),(5,17,5,12),(5,12,13,12),(13,12,13,17),
                     (20,12,20,22),(17,19,20,22),(20,22,23,19)],
        'number_remove': [(8,2,6,15),(14,2,12,15),(3,6,17,6),(2,11,16,11),(16,16,22,22),(22,16,16,22)],
        'left': [(15,5,8,12),(8,12,15,19)],
        'right': [(9,5,16,12),(16,12,9,19)],
        'down': [(5,9,12,16),(12,16,19,9)],
        'up': [(5,15,12,8),(12,8,19,15)],
        'swap': [(8,20,8,4),(4,8,8,4),(8,4,12,8),(16,4,16,20),(12,16,16,20),(16,20,20,16)],
        'search': [(15,15,21,21)],
        'doc': [(5,3,15,3),(15,3,20,8),(20,8,20,21),(20,21,5,21),(5,21,5,3),(15,3,15,8),(15,8,20,8),(8,12,16,12),(8,16,16,16)],
        'replace': [(4,7,20,7),(16,3,20,7),(20,7,16,11),(20,17,4,17),(8,13,4,17),(4,17,8,21)],
        'single': [(6,3,18,3),(18,3,18,21),(18,21,6,21),(6,21,6,3),(9,8,15,8),(9,12,15,12)],
        'continuous': [(6,1,18,1),(18,1,18,10),(18,10,6,10),(6,10,6,1),(6,14,18,14),(18,14,18,23),(18,23,6,23),(6,23,6,14)],
        'spread': [(2,4,10,4),(10,4,10,20),(10,20,2,20),(2,20,2,4),(14,4,22,4),(22,4,22,20),(22,20,14,20),(14,20,14,4)],
        'grid': [(3,3,10,3),(10,3,10,10),(10,10,3,10),(3,10,3,3),(14,3,21,3),(21,3,21,10),(21,10,14,10),(14,10,14,3),(3,14,10,14),(10,14,10,21),(10,21,3,21),(3,21,3,14),(14,14,21,14),(21,14,21,21),(21,21,14,21),(14,21,14,14)],
        'list': [(3,6,5,6),(9,6,21,6),(3,12,5,12),(9,12,21,12),(3,18,5,18),(9,18,21,18)],
        'spread_continuous': [(2,1,10,1),(10,1,10,10),(10,10,2,10),(2,10,2,1),(14,1,22,1),(22,1,22,10),(22,10,14,10),(14,10,14,1),(2,14,10,14),(10,14,10,23),(10,23,2,23),(2,23,2,14),(14,14,22,14),(22,14,22,23),(22,23,14,23),(14,23,14,14)],
        'start_left': [(2,4,10,4),(10,4,10,20),(10,20,2,20),(2,20,2,4),(14,4,22,4),(22,4,22,20),(22,20,14,20),(14,20,14,4),(5,10,7,8),(7,8,7,16)],
        'start_right': [(2,4,10,4),(10,4,10,20),(10,20,2,20),(2,20,2,4),(14,4,22,4),(22,4,22,20),(22,20,14,20),(14,20,14,4),(17,10,19,8),(19,8,19,16)],
        'print': [(7,8,7,3),(7,3,17,3),(17,3,17,8),(4,17,3,17),(3,17,3,8),(3,8,21,8),(21,8,21,17),(21,17,19,17),(7,14,17,14),(17,14,17,21),(17,21,7,21),(7,21,7,14)],
        'compare': [(2,4,10,4),(10,4,10,20),(10,20,2,20),(2,20,2,4),(14,4,22,4),(22,4,22,20),(22,20,14,20),(14,20,14,4),(5,9,7,9),(5,13,7,13),(17,9,19,9),(17,14,19,14),(18,13,18,15)],
        'stamp': [(4,17,20,17),(20,17,21,21),(21,21,3,21),(3,21,4,17),(8,17,9,11),(9,11,8,5),(8,5,10,3),(10,3,14,3),(14,3,16,5),(16,5,15,11),(15,11,16,17)],
    }
    # The existing arrow turns counter-clockwise; mirror it for right rotation.
    # A three-column grid remains distinct from two continuous facing rows.
    lines['grid'] = [line for x in (3,10,17) for y in (3,10,17)
                     for line in ((x,y,x+4,y),(x+4,y,x+4,y+4),(x+4,y+4,x,y+4),(x,y+4,x,y))]
    lines['rotate_left'] = lines['rotate']
    lines['rotate'] = [(24-x1,y1,24-x2,y2) for x1,y1,x2,y2 in lines['rotate_left']]
    for line in lines.get(name, lines['doc']):
        p.drawLine(*line)
    if name == 'search':
        p.drawEllipse(3,3,13,13)
    if name == 'image':
        p.drawEllipse(14,6,3,3)
    if name == 'number_edit':
        font = QFont('Segoe UI')
        font.setPixelSize(8)
        font.setWeight(QFont.Weight.DemiBold)
        p.setFont(font)
        p.drawText(QRectF(1, 0, 22, 11), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, '1·2·3')
    if name == 'magnet':
        p.translate(12, 12)
        p.rotate(-30)
        p.translate(-12, -12)
        path = QPainterPath()
        path.moveTo(5, 3); path.lineTo(5, 13)
        path.cubicTo(5, 23, 19, 23, 19, 13)
        path.lineTo(19, 3); path.lineTo(15, 3); path.lineTo(15, 13)
        path.cubicTo(15, 17, 9, 17, 9, 13)
        path.lineTo(9, 3); path.closeSubpath()
        p.drawPath(path)
        p.drawLine(5, 7, 9, 7); p.drawLine(15, 7, 19, 7)
    if name == 'hand':
        # An open palm: four rounded fingers, then the thumb folding back in.
        path = QPainterPath()
        path.moveTo(6.5, 15)
        for left, top in ((6.5, 6), (9.5, 4), (12.5, 5), (15.5, 7)):
            path.arcTo(left, top, 3, 3, 180, -180)
        path.lineTo(18.5, 15)
        path.cubicTo(18.5, 19, 16, 21.5, 12.5, 21.5)
        path.lineTo(11, 21.5)
        path.cubicTo(9, 21.5, 8, 20.8, 7, 19.7)
        path.lineTo(3.4, 15.6)
        path.cubicTo(2.5, 14.5, 3.9, 12.8, 5.1, 13.8)
        path.lineTo(6.5, 15)
        p.drawPath(path)
        for x, top in ((9.5, 7.5), (12.5, 5.5), (15.5, 6.5)):
            p.drawLine(QPointF(x, top), QPointF(x, 12))
    if name == 'ocr':
        eye = QPainterPath()
        eye.moveTo(2, 17)
        eye.cubicTo(7, 10, 15, 10, 20, 17)
        eye.cubicTo(15, 24, 7, 24, 2, 17)
        p.drawPath(eye)
        p.drawEllipse(8, 14, 6, 6)
    p.end()
    return button_icon(pm)


STYLE = '''
QWidget { color: #28313e; font-family: "Segoe UI", "Malgun Gothic", "Apple SD Gothic Neo"; font-size: 10pt; }
QMainWindow, QDialog { background: #f8fafc; }
QMenuBar { background: #f8fafc; padding: 3px 9px; }
QMenuBar::item { padding: 4px 9px; border-radius: 4px; }
QMenuBar::item:selected { background: #e9edf3; }
QMenu { background: #fafafa; border: none; border-radius: 12px; padding: 7px; }
QMenu::item { padding: 9px 25px; border: none; border-radius: 8px; }
QMenu::item:selected { background: @ACCENT_SOFT@; color: #303238; }
QMenu::item:disabled { color: #a2a8b1; }
QToolBar { background: #f8fafc; border: none; spacing: 4px; padding: 9px 15px; }
QToolBar::separator { background: #dfe3e9; width: 1px; margin: 7px 10px; }
QToolButton { qproperty-autoRaise: true; border: 1px solid transparent; border-radius: 9px; padding: 6px 9px; background: transparent; }
QToolButton:pressed, QToolButton:checked { background: @ACCENT_SELECTED@; color: @ACCENT_TEXT@; }
QPushButton { background: #eeeeef; border: 1px solid transparent; border-radius: 9px; padding: 7px 15px; min-height: 18px; }
QPushButton:pressed, QPushButton:checked { background: @ACCENT_SELECTED@; }
QPushButton:default, QPushButton#primary { background: @ACCENT_HOVER@; color: white; font-weight: 600; }
QPushButton:disabled, QToolButton:disabled { color: #a1a8b4; background: transparent; }
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QTextEdit, QPlainTextEdit { background: #eeeeef; border: none; border-radius: 9px; padding: 6px 8px; selection-background-color: @ACCENT_SELECTED@; selection-color: #303238; }
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus, QTextEdit:focus, QPlainTextEdit:focus { background: #e2e2e5; border: none; }
QComboBox::drop-down { border: none; width: 23px; }
QComboBox QAbstractItemView { background: #fafafa; border: none; outline: none; selection-background-color: @ACCENT_SELECTED@; selection-color: #303238; }
QListWidget { background: transparent; border: none; outline: none; }
QListWidget::item { padding: 8px; margin: 3px 8px; border: none; border-radius: 10px; }
QListWidget::item:hover { background: #ececee; }
QListWidget::item:selected { background: @ACCENT_SELECTED@; border: none; color: #303238; }
QListWidget::item:focus { background: @ACCENT_SELECTED@; border: none; }
QScrollArea, QGraphicsView { border: none; background: #e9edf3; }
QScrollBar:vertical { background: transparent; width: 11px; margin: 2px; }
QScrollBar::handle:vertical { background: #bdc4cf; border-radius: 4px; min-height: 35px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar:horizontal { background: transparent; height: 11px; margin: 2px; }
QScrollBar::handle:horizontal { background: #bdc4cf; border-radius: 4px; min-width: 35px; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QPushButton#updateButton { background: @ACCENT_HOVER@; color: white; border: none; border-radius: 9px; padding: 2px 12px; margin-left: 8px; font-size: 9pt; font-weight: 600; min-height: 16px; }
QPushButton#updateButton:disabled { background: transparent; color: #707988; font-weight: 400; }
QLabel#muted { color: #77808e; }
QLabel#notice { background: rgba(40, 40, 44, 0.92); color: white; border-radius: 8px; padding: 7px 14px; font-size: 9pt; }
QLabel#saveState { color: #77808e; font-size: 9pt; padding: 0 6px; }
QLabel#saveState[unsaved="true"] { color: #d93025; font-weight: 600; }
QWidget#emptyWorkspace, QWidget#recentContent { background: #e9edf3; }
QLabel#emptyTitle { font-size: 13pt; font-weight: 600; color: #667180; }
QLabel#recentHeading { font-size: 19pt; font-weight: 650; color: #222c3b; }
QScrollArea#recentScroll, QScrollArea#recentScroll QWidget#qt_scrollarea_viewport { background: #e9edf3; }
QToolButton#recentView { padding: 6px 10px; border: 1px solid transparent; background: transparent; color: #28313e; }
QToolButton#recentView:focus { text-decoration: underline; }
QToolButton#recentEntry { background: transparent; border: none; padding: 0; }
QWidget#recentPreview { background: #e3e7ed; }
QLabel#recentName { font-weight: 600; }
QLabel#recentPath { font-size: 9pt; color: #5c687b; }
QLabel#title { font-size: 27pt; font-weight: 650; color: #222c3b; }
QLabel#eyebrow { color: @ACCENT_TEXT@; font-size: 9pt; font-weight: 600; }
QLabel#introBrand { color: @ACCENT@; font-size: 13pt; font-weight: 700; }
QLabel#introTitle { color: #222c3b; font-size: 20pt; font-weight: 650; }
QLabel#introSection { font-weight: 600; }
QLabel#introDescription { color: #667180; }
QFrame#introCard { background: white; border: 1px solid #e1e5ec; border-radius: 9px; }
QFrame#card { background: white; border: 1px solid #e2e6ed; border-radius: 12px; }
QFrame#sidebar { background: #f1f5f9; border: none; }
QFrame#pageSidebarRail { background: #f1f5f9; border: none; }
QToolButton#pageSidebarToggle {
    background: #e8e8ea; border: 1px solid transparent; border-radius: 10px; padding: 0;
}
QToolButton#pageSidebarToggle:pressed { background: #e0e1e4; }
QWidget#fullscreenStage { background: #e9edf3; }
QWidget#loadingSkeleton { background: #e9edf3; }
QLabel#loadingName { color: #4a5361; font-size: 11pt; font-weight: 600; background: transparent; }
QFrame#loadingStrip { background: white; border: 1px solid #e2e6ed; border-radius: 12px; }
QFrame#loadingStrip QLabel { background: transparent; }
QFrame#loadingStrip QLabel#loadingStage { font-weight: 600; }
QFrame#fullscreenPanel { background: #f8fafc; border: none; }
QGroupBox { border: 1px solid #dfe3ea; border-radius: 8px; margin-top: 14px; padding: 15px; }
QGroupBox::title { subcontrol-origin: margin; left: 13px; padding: 0 5px; }
QCheckBox { spacing: 8px; padding: 5px 0; }
QCheckBox::indicator { width: 16px; height: 16px; }
QProgressBar { border: none; background: #e4e5e7; border-radius: 4px; text-align: center; }
QProgressBar::chunk { background: @ACCENT@; border-radius: 4px; }
QSplitter::handle { background: #e0e4ea; width: 1px; }
QToolTip { background: white; color: #303238; border: 1px solid #d7d8dc; padding: 6px 9px; }
QToolBar#readerToolbar { padding: 5px 14px; background: #f8fafc; }
QToolBar#pdfTools { padding: 5px 14px; background: #f1f5f9; border: none; }
QFrame#unifiedToolbar { background: #f8fafc; border: none; }
QFrame#unifiedToolbar QToolButton { font-size: 9pt; padding: 5px 7px; }
QFrame#unifiedToolbar QToolButton:focus { border-color: transparent; }
QFrame#unifiedToolbar QToolButton:focus:!checked:!pressed { background: #e9edf3; }
QFrame#unifiedToolbar QComboBox { font-size: 9pt; padding-top: 5px; padding-bottom: 5px; }
QFrame#toolbarSeparator { color: #dfe3e9; max-width: 1px; margin: 6px; }
QFrame#toolbarDivider { color: #e6e8ec; max-width: 1px; margin: 9px 4px; }
QFrame#viewGroupSeparator { background: #dfe3e9; border: none; margin: 0; }
QDialog#compressionDialog QSpinBox:disabled, QDialog#compressionDialog QDoubleSpinBox:disabled,
QDialog#compressionDialog QLineEdit:disabled {
    color: #939ba7; background: #eceff3; border-color: #e0e4e9;
}
QDialog#compressionDialog QLabel:disabled { color: #939ba7; }
QFrame#contextToolbar { background: #f1f1f3; border: none; }
QFrame#contextToolbar QLineEdit, QFrame#contextToolbar QPlainTextEdit, QFrame#contextToolbar QComboBox,
QFrame#contextToolbar QDoubleSpinBox, QFrame#contextToolbar QPushButton {
    font-size: 9pt; padding-top: 5px; padding-bottom: 5px;
}
QFrame#contextToolbar QPushButton { padding-top: 4px; padding-bottom: 4px; }
QWidget#numberSettings, QScrollArea#numberSettingsScroll,
QScrollArea#numberSettingsScroll QWidget#qt_scrollarea_viewport {
    background: #ffffff;
}
QScrollArea#numberSettingsScroll {
    border: 1px solid #dfe3ea; border-radius: 10px;
}
QFrame#exportResult { background: #eaf4ed; border: 1px solid #cee1d4; border-radius: 7px; }
QWidget#numberSettings { border: 1px solid #dfe3ea; border-radius: 10px; }
QToolButton#numberPosition { background: #eeeeef; border: 1px solid transparent; border-radius: 9px; padding: 1px; }
QToolButton#numberPosition:checked { background: @ACCENT_SELECTED@; }
QLabel#numberExample { background: #f0f0f2; color: #454950; border-radius: 7px; padding: 12px; font-size: 12pt; }
/* Keep keyboard focus distinct from the accent used for active tools. */
QPushButton:focus, QToolButton:focus,
QToolButton#pageSidebarToggle:focus, QToolButton#numberPosition:focus { border-color: palette(shadow); }
'''

_asset_dir = (Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent.parent)) / 'assets').as_posix()
STYLE += '''
QDialog#compressionDialog QCheckBox::indicator { background: white; border: 1px solid #bfc1c6; border-radius: 4px; }
QDialog#compressionDialog QCheckBox::indicator:checked { background: @ACCENT_HOVER@; border-color: @ACCENT_HOVER@; image: url("ASSETS/check-white.svg"); }
QWidget#numberSettings QCheckBox::indicator { background: white; border: 1px solid #bfc1c6; border-radius: 4px; }
QWidget#numberSettings QCheckBox::indicator:checked { background: @ACCENT_HOVER@; border-color: @ACCENT_HOVER@; image: url("ASSETS/check-white.svg"); }
QComboBox::down-arrow { image: url("ASSETS/arrow-down.svg"); width: 12px; height: 8px; }
QComboBox::down-arrow:enabled:hover { image: url("ASSETS/arrow-down-hover.svg"); }
QSpinBox, QDoubleSpinBox { padding-right: 22px; }
QSpinBox::up-button, QDoubleSpinBox::up-button { subcontrol-origin: border; subcontrol-position: top right; width: 22px; border: none; margin: 2px; }
QSpinBox::down-button, QDoubleSpinBox::down-button { subcontrol-origin: border; subcontrol-position: bottom right; width: 22px; border: none; margin: 2px; }
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow { image: url("ASSETS/arrow-up.svg"); width: 10px; height: 6px; }
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow { image: url("ASSETS/arrow-down.svg"); width: 10px; height: 6px; }
QSpinBox::up-arrow:enabled:hover:!off, QDoubleSpinBox::up-arrow:enabled:hover:!off { image: url("ASSETS/arrow-up-hover.svg"); }
QSpinBox::down-arrow:enabled:hover:!off, QDoubleSpinBox::down-arrow:enabled:hover:!off { image: url("ASSETS/arrow-down-hover.svg"); }
QFrame#tabStrip { background: #e9edf3; border: none; }
QTabBar#documentTabs { background: transparent; border: none; }
QTabBar#documentTabs::tab {
    background: transparent; border: none; border-top-left-radius: 9px; border-top-right-radius: 9px;
    padding: 7px 8px 8px 12px; margin: 0 1px; min-height: 18px;
}
QTabBar#documentTabs::tab:selected { background: #f8fafc; font-weight: 600; }
QTabBar#documentTabs::close-button { image: url("ASSETS/close.svg"); background: transparent; padding: 2px 7px; }
QTabBar#documentTabs::close-button:enabled:hover { image: url("ASSETS/close-hover.svg"); }
QTabBar#documentTabs QToolButton { background: #e9edf3; border: none; border-radius: 6px; padding: 2px; }
QTabBar#documentTabs QToolButton:enabled:hover { color: @ACCENT@; }
QToolButton#newTabButton { border: none; border-radius: 8px; padding: 5px; margin: 2px 0 0 2px; }
'''.replace('ASSETS',_asset_dir)

for _token, _color in {
    '@ACCENT@': ACCENT, '@ACCENT_HOVER@': ACCENT_HOVER,
    '@ACCENT_TEXT@': ACCENT_TEXT, '@ACCENT_SOFT@': ACCENT_SOFT,
    '@ACCENT_SELECTED@': ACCENT_SELECTED,
}.items():
    STYLE = STYLE.replace(_token, _color)
