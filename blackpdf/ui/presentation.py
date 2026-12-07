"""Presentación: una página cada vez, a pantalla completa, para proyectar o leer sin distracciones."""

from __future__ import annotations

from collections import OrderedDict

import pymupdf
from PySide6.QtCore import (
    QCoreApplication,
    QEasingCurve,
    QPointF,
    QRectF,
    Qt,
    QTimer,
    QUrl,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import QDesktopServices, QFont, QImage, QKeyEvent, QMouseEvent, QPainter, QScreen, QWheelEvent
from PySide6.QtWidgets import QMessageBox, QWidget

from ..core import navigation
from . import theme
from .document import PdfDocument

CACHE_SIZE = 4
CURSOR_IDLE_MS = 2000
COUNTER_MS = 1600


class PresentationWindow(QWidget):
    """Avanza con →, ↓, Av Pág, espacio, Intro, la rueda o un clic; retrocede con ←, ↑, Re Pág o el botón derecho.

    Inicio y Fin van a la primera y a la última; Esc o F5 salen. Los enlaces internos se siguen con un clic.
    """

    finished = Signal(int)
    """Al salir: la página en la que se estaba, para seguir ahí en el visor."""

    def __init__(self, document: PdfDocument, start: int = 0, rotation: int = 0, screen: QScreen | None = None):
        super().__init__(None, Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setWindowTitle(self.tr("Presentación"))
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.document = document
        self.rotation = rotation % 360
        self.page = max(0, min(start, document.page_count - 1))
        self._cache: OrderedDict[tuple[int, int, int], QImage] = OrderedDict()
        self._previous: QImage | None = None
        self._links: dict[int, list[navigation.PageLink]] = {}
        self._wheel = 0
        # Si el archivo cambia mientras se presenta (se recarga del disco, se edita): lo de ahora, no lo de antes.
        document.changed.connect(self._document_changed)
        self._fade = QVariantAnimation(self)
        self._fade.setDuration(theme.ANIMATION_MS)
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._fade.valueChanged.connect(lambda _: self.update())
        self._fade.finished.connect(self._fade_done)
        self._idle = QTimer(self)
        self._idle.setSingleShot(True)
        self._idle.setInterval(CURSOR_IDLE_MS)
        self._idle.timeout.connect(lambda: self.setCursor(Qt.CursorShape.BlankCursor))
        self._counter = QTimer(self)
        self._counter.setSingleShot(True)
        self._counter.setInterval(COUNTER_MS)
        self._counter.timeout.connect(self.update)
        self._preload = QTimer(self)
        self._preload.setSingleShot(True)
        self._preload.setInterval(0)
        self._preload.timeout.connect(self._render_neighbours)
        if screen is not None:
            self.setScreen(screen)
            self.setGeometry(screen.geometry())

    def start(self) -> None:
        self.showFullScreen()
        self.raise_()
        self.activateWindow()
        self.setFocus()
        self._counter.start()
        self._idle.start()
        self._preload.start()

    # ---------- páginas ----------
    def _document_changed(self, _pages) -> None:
        self._cache.clear()
        self._links.clear()
        self._previous = None
        self.page = max(0, min(self.page, self.document.page_count - 1))
        self.update()

    def go_to(self, index: int) -> None:
        index = max(0, min(index, self.document.page_count - 1))
        if index == self.page:
            return
        self._previous = self._image(self.page)
        self.page = index
        self._fade.stop()
        self._fade.start()
        self._counter.start()
        self._preload.start()

    def next(self) -> None:
        self.go_to(self.page + 1)

    def previous(self) -> None:
        self.go_to(self.page - 1)

    def _target(self) -> tuple[int, int]:
        dpr = self.devicePixelRatioF()
        return int(self.width() * dpr), int(self.height() * dpr)

    def _image(self, index: int) -> QImage | None:
        width, height = self._target()
        if width <= 0 or height <= 0 or not 0 <= index < self.document.page_count:
            return None
        key = (index, width, height)
        image = self._cache.get(key)
        if image is not None:
            self._cache.move_to_end(key)
            return image
        page = self.document.doc[index]
        rect = page.rect * pymupdf.Matrix(self.rotation)
        zoom = min(width / max(rect.width, 1.0), height / max(rect.height, 1.0))
        pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom).prerotate(self.rotation), alpha=False, annots=True)
        image = QImage(pix.samples_mv, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888).copy()
        image.setDevicePixelRatio(self.devicePixelRatioF())
        self._cache[key] = image
        while len(self._cache) > CACHE_SIZE:
            self._cache.popitem(last=False)
        return image

    def _render_neighbours(self) -> None:
        # La siguiente se prepara mientras se mira esta: al avanzar aparece sin esperar.
        for index in (self.page + 1, self.page - 1):
            self._image(index)

    def _fade_done(self) -> None:
        self._previous = None
        self.update()

    def _placed(self, image: QImage) -> QRectF:
        size = image.deviceIndependentSize()
        return QRectF((self.width() - size.width()) / 2, (self.height() - size.height()) / 2,
                      size.width(), size.height())

    # ---------- pintar ----------
    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        palette = theme.DARK
        painter.fillRect(self.rect(), palette.qcolor("viewer"))
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        current = self._image(self.page)
        fading = self._previous is not None and self._fade.state() == QVariantAnimation.State.Running
        progress = float(self._fade.currentValue() or 0.0) if fading else 1.0
        if fading:
            painter.drawImage(self._placed(self._previous), self._previous)
        if current is not None:
            painter.setOpacity(progress)
            painter.drawImage(self._placed(current), current)
            painter.setOpacity(1.0)
        if self._counter.isActive():
            self._paint_counter(painter, palette)

    def _paint_counter(self, painter: QPainter, palette) -> None:
        text = self.tr("{0} de {1}").format(self.page + 1, self.document.page_count)
        font = QFont(self.font())
        font.setPixelSize(14)
        font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)
        width = painter.fontMetrics().horizontalAdvance(text) + 32
        pill = QRectF(self.width() - width - 24, self.height() - 36 - 24, width, 36)
        background = palette.qcolor("surface")
        background.setAlphaF(0.86)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(background)
        painter.drawRoundedRect(pill, 8, 8)
        painter.setPen(palette.qcolor("text"))
        painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, text)

    # ---------- entrada ----------
    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        if key in (Qt.Key.Key_Right, Qt.Key.Key_Down, Qt.Key.Key_PageDown, Qt.Key.Key_Space, Qt.Key.Key_Return,
                   Qt.Key.Key_Enter, Qt.Key.Key_N):
            if key == Qt.Key.Key_Space and event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self.previous()
            else:
                self.next()
        elif key in (Qt.Key.Key_Left, Qt.Key.Key_Up, Qt.Key.Key_PageUp, Qt.Key.Key_Backspace, Qt.Key.Key_P):
            self.previous()
        elif key == Qt.Key.Key_Home:
            self.go_to(0)
        elif key == Qt.Key.Key_End:
            self.go_to(self.document.page_count - 1)
        elif key in (Qt.Key.Key_Escape, Qt.Key.Key_F5, Qt.Key.Key_Q):
            self.close()
        else:
            super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self.previous()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return
        link = self._link_at(event.position())
        if link is None:
            self.next()
        elif link.page >= 0:
            self.go_to(link.page)
        elif QUrl(link.uri).scheme().lower() in ("http", "https", "mailto"):
            # Como en el visor: nada sale al navegador sin preguntar (un enlace puede cubrir la diapositiva entera,
            # y aquí un clic es «siguiente»). Los textos son los del visor.
            answer = QMessageBox.question(
                self, QCoreApplication.translate("PdfViewer", "Abrir enlace"),
                QCoreApplication.translate("PdfViewer", "¿Abrir este enlace en el navegador?\n\n{0}").format(link.uri))
            if answer == QMessageBox.StandardButton.Yes:
                QDesktopServices.openUrl(QUrl(link.uri))

    def _link_at(self, pos: QPointF) -> navigation.PageLink | None:
        image = self._image(self.page)
        if image is None:
            return None
        placed = self._placed(image)
        if not placed.contains(pos):
            return None
        page = self.document.doc[self.page]
        shown = page.rect * pymupdf.Matrix(self.rotation)
        scale = placed.width() / max(shown.width, 1.0)
        # Del punto de la pantalla al de la página sin el giro de la vista.
        point = pymupdf.Point((pos.x() - placed.left()) / scale, (pos.y() - placed.top()) / scale)
        unrotate = ~(pymupdf.Matrix(self.rotation) * pymupdf.Matrix(1, 0, 0, 1, -shown.x0, -shown.y0))
        point = point * unrotate
        if self.page not in self._links:
            self._links[self.page] = navigation.page_links(page)
        for link in self._links[self.page]:
            if link.rect.contains(point):
                return link
        return None

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        link = self._link_at(event.position())
        self.setCursor(Qt.CursorShape.PointingHandCursor if link is not None else Qt.CursorShape.ArrowCursor)
        self._idle.start()

    def wheelEvent(self, event: QWheelEvent) -> None:
        # Un «clic» de rueda (120) o el equivalente de un panel táctil pasa una página.
        self._wheel += event.angleDelta().y()
        if self._wheel <= -120:
            self._wheel = 0
            self.next()
        elif self._wheel >= 120:
            self._wheel = 0
            self.previous()
        event.accept()

    def resizeEvent(self, event) -> None:
        self._cache.clear()
        super().resizeEvent(event)

    def closeEvent(self, event) -> None:
        self.finished.emit(self.page)
        super().closeEvent(event)
