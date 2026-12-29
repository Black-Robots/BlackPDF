"""Visor de PDF con scroll continuo, zoom y render perezoso por teselas."""

from __future__ import annotations

import math
from typing import NamedTuple

import pymupdf
from PySide6.QtCore import (
    QAbstractAnimation,
    QEasingCurve,
    QEvent,
    QPointF,
    QRectF,
    QSizeF,
    Qt,
    QTimer,
    QUrl,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QKeySequence,
    QLinearGradient,
    QMouseEvent,
    QNativeGestureEvent,
    QPainter,
    QPen,
    QTransform,
    QWheelEvent,
)
from PySide6.QtWidgets import QAbstractScrollArea, QMessageBox

from ..core import model3d, navigation, text as core_text
from . import icons, theme
from .document import PdfDocument
from .link_preview import LinkPreview
from .render import TILE, PageRenderer, TileKey, night_pixmap

PX_PER_PT = 96 / 72
GAP = 16
MARGIN = 24
LINK_PREVIEW_DELAY = 450
"""Milisegundos con el ratón quieto sobre un enlace interno antes de enseñar a dónde lleva."""
LINK_PREVIEW_SCALE = 1.1
"""Píxeles por punto de esa vista previa: el texto corriente se lee sin esfuerzo."""
DEST_MARGIN = 16
"""Aire que queda sobre el sitio al que lleva un enlace o un marcador."""
SPREAD_GAP = 8
"""Separación entre las dos páginas de un pliego (vista de dos páginas o de libro)."""
PAGE_LAYOUTS = ("single", "two", "book")
"""Una página tras otra; dos páginas por fila; o como un libro, con la portada sola a la derecha."""
MIN_ZOOM = 0.1
MAX_ZOOM = 16.0
"""1600 %: para ver de cerca un detalle de un plano, como en Acrobat."""
ZOOM_STEPS = (0.1, 0.25, 0.33, 0.5, 0.67, 0.75, 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0, 5.0, 6.4, 8.0,
              12.0, 16.0)


class PageHit(NamedTuple):
    page: int
    point: QPointF
    """Punto en coordenadas visibles de la página (puntos PDF)."""


def to_rect(rect: pymupdf.Rect) -> QRectF:
    return QRectF(rect.x0, rect.y0, rect.width, rect.height)


class PdfViewer(QAbstractScrollArea):
    zoomChanged = Signal(float)
    currentPageChanged = Signal(int)
    fitModeChanged = Signal(str)
    selectionChanged = Signal(bool)
    selectionFinished = Signal(object)
    """Se ha terminado de seleccionar texto con el ratón; lleva dónde se soltó (QPointF del área de páginas)."""
    contextMenuRequested = Signal(object, object)
    """(posición global, PageHit o None)."""
    modelRequested = Signal(object)
    """Se pidió abrir un modelo 3D (core.model3d.Embedded3D)."""
    pageLayoutChanged = Signal(str)
    viewRotationChanged = Signal(int)

    def __init__(self, model: PdfDocument, renderer: PageRenderer, parent=None):
        super().__init__(parent)
        self.model = model
        self.renderer = renderer
        self._zoom = 1.0
        self._fit = "auto"
        self._top_inset = 0
        self._night = False
        self._rects: list[QRectF] = []
        self._layout = "single"
        self._view_rotation = 0
        """Giro solo de la vista (0, 90, 180 o 270): el archivo no cambia."""
        self._rows: list[list[int]] = []
        self._row_of: list[int] = []
        self._row_top: list[float] = []
        self._row_bottom: list[float] = []
        self._content = QSizeF(0, 0)
        self._current = 0
        self._words: dict[int, list[core_text.Word]] = {}
        self._links: dict[int, list[navigation.PageLink]] = {}
        self._models: dict[int, list[tuple[model3d.Embedded3D, QRectF]]] = {}
        self._hover_model: int | None = None
        self._hover_link: navigation.PageLink | None = None
        self._hover_link_rect = QRectF()
        self._link_preview: LinkPreview | None = None
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(LINK_PREVIEW_DELAY)
        self._preview_timer.timeout.connect(self._show_link_preview)
        self._search_hits: dict[int, list[QRectF]] = {}
        self._current_hit: tuple[int, int] | None = None
        self._selection_start: tuple[int, int] | None = None
        self._selection_end: tuple[int, int] = (0, 0)
        """Selección de texto: de (página, palabra) a (página, palabra), ambas incluidas; puede cruzar páginas.
        Las palabras de cada página se piden solo al pintarla o al copiar (Ctrl+A en mil páginas no espera)."""
        self._tool = None
        self._pan_origin: QPointF | None = None
        self._pan_scroll = (0, 0)
        self._back: list[tuple[int, float]] = []
        self._forward: list[tuple[int, float]] = []
        self._flash: tuple[int, QRectF] | None = None
        self._flash_anim = QVariantAnimation(self)
        self._flash_anim.setDuration(1400)
        self._flash_anim.setStartValue(1.0)
        self._flash_anim.setEndValue(0.0)
        self._flash_anim.valueChanged.connect(lambda _: self.viewport().update())
        self._flash_anim.finished.connect(self._end_flash)

        self.setFrameShape(QAbstractScrollArea.Shape.NoFrame)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.viewport().setMouseTracking(True)
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setAttribute(Qt.WidgetAttribute.WA_AcceptTouchEvents)
        self.viewport().grabGesture(Qt.GestureType.PinchGesture)
        self.verticalScrollBar().setSingleStep(48)
        self.horizontalScrollBar().setSingleStep(48)

        self._scroll_anim = QVariantAnimation(self)
        self._scroll_anim.setDuration(170)
        self._scroll_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._scroll_anim.valueChanged.connect(lambda v: self.verticalScrollBar().setValue(int(v)))
        self._scroll_target = 0.0

        self._refit_timer = QTimer(self)
        self._refit_timer.setSingleShot(True)
        self._refit_timer.setInterval(30)
        self._refit_timer.timeout.connect(self._apply_fit)
        self._held = False
        self._fitting = False

        model.changed.connect(self._on_model_changed)
        model.layersChanged.connect(self.viewport().update)
        renderer.tileReady.connect(self._on_page_rendered)
        renderer.thumbReady.connect(self._on_page_rendered)
        theme.manager().changed.connect(self._on_theme_changed)
        self._relayout()

    # ======================================================================
    # Propiedades
    # ======================================================================
    @property
    def zoom(self) -> float:
        return self._zoom

    @property
    def fit_mode(self) -> str:
        return self._fit

    @property
    def scale(self) -> float:
        """Píxeles lógicos por punto PDF."""
        return self._zoom * PX_PER_PT

    @property
    def current_page(self) -> int:
        return self._current

    @property
    def night_mode(self) -> bool:
        return self._night

    def set_night_mode(self, enabled: bool) -> None:
        if enabled != self._night:
            self._night = enabled
            self.viewport().update()

    @property
    def top_inset(self) -> int:
        """Alto de lo que tapa la parte de arriba del visor (la barra de anotación flotante)."""
        return self._top_inset

    def set_top_inset(self, inset: int) -> None:
        """Espacio libre arriba para que la barra flotante no tape la primera página."""
        if inset != self._top_inset:
            self._top_inset = inset
            self._relayout()
            self.viewport().update()

    def set_tool(self, tool) -> None:
        self.set_hover_link(None)  # la vista previa de un enlace es de la herramienta que se deja
        if self._tool is not None:
            self._tool.deactivate()
        self._tool = tool
        if tool is not None:
            tool.activate()
            self.viewport().setCursor(tool.cursor())
        self.viewport().update()

    @property
    def tool(self):
        return self._tool

    # ======================================================================
    # Geometría
    # ======================================================================
    def _offset(self) -> QPointF:
        return QPointF(self.horizontalScrollBar().value(), self.verticalScrollBar().value())

    # ---------- modos de vista ----------
    @property
    def page_layout(self) -> str:
        return self._layout

    def set_page_layout(self, layout: str) -> None:
        """"single", "two" o "book" (ver PAGE_LAYOUTS). Se sigue en la misma página."""
        if layout not in PAGE_LAYOUTS or layout == self._layout:
            return
        self._reflow(lambda: setattr(self, "_layout", layout))
        self.pageLayoutChanged.emit(layout)

    @property
    def view_rotation(self) -> int:
        return self._view_rotation

    def rotate_view(self, degrees: int) -> None:
        """Gira la vista (no el archivo) 90 grados a la derecha (90) o a la izquierda (-90)."""
        self.set_view_rotation(self._view_rotation + degrees)

    def set_view_rotation(self, degrees: int) -> None:
        degrees = int(degrees) % 360
        if degrees % 90 or degrees == self._view_rotation:
            return
        self._reflow(lambda: setattr(self, "_view_rotation", degrees))
        self.viewRotationChanged.emit(degrees)

    def _reflow(self, change) -> None:
        page = self._current
        change()
        self.clear_selection()
        self._relayout()
        if self._fit:
            zoom = self._fit_zoom(self._fit)
            if zoom is not None:
                self._zoom = max(MIN_ZOOM, min(MAX_ZOOM, zoom))
                self._relayout()
                self.renderer.keep_latest_scale()
                self.zoomChanged.emit(self._zoom)
        self.go_to_page(page, smooth=False)
        self._center_horizontally()
        self._tool_viewport_changed()
        self.viewport().update()

    def _center_horizontally(self) -> None:
        """Ajustando a la ventana, el centro a la vista: si una página apaisada ensancha el contenido, las normales
        (y el lomo entre las dos de un pliego) quedan centradas en vez de pegadas a un lado."""
        if self._fit:
            bar = self.horizontalScrollBar()
            bar.setValue(bar.maximum() // 2)

    def shown_size(self, index: int) -> QSizeF:
        """Tamaño de la página tal como se ve (con la vista girada 90 o 270 grados, ancho y alto se cruzan)."""
        size = self.model.page_size(index)
        return size.transposed() if self._view_rotation in (90, 270) else size

    def _row_groups(self, count: int) -> list[list[int]]:
        if self._layout == "single":
            return [[index] for index in range(count)]
        first = 1 if self._layout == "book" and count else 0
        rows = [[0]] if first else []
        rows += [list(range(index, min(index + 2, count))) for index in range(first, count, 2)]
        return rows

    def _relayout(self) -> None:
        count = self.model.page_count
        sizes = [self.shown_size(index) for index in range(count)]
        s = self.scale
        spread = self._layout != "single"
        widest = max((size.width() for size in sizes), default=0) * s
        # En un pliego las dos páginas se juntan en el centro, como un libro abierto.
        needed = 2 * widest + SPREAD_GAP if spread else widest
        content_w = max(float(self.viewport().width()), needed + 2 * MARGIN)
        center = content_w / 2
        y = float(MARGIN + self._top_inset)
        rows = self._row_groups(count)
        rects = [QRectF()] * count
        row_of, row_top, row_bottom = [0] * count, [0.0] * count, [0.0] * count
        for number, row in enumerate(rows):
            height = max(sizes[index].height() for index in row) * s
            for index in row:
                w, h = sizes[index].width() * s, sizes[index].height() * s
                if not spread:
                    x = (content_w - w) / 2
                else:
                    # La segunda del pliego va a la derecha; también la portada en la vista de libro.
                    right = index == row[-1] and (len(row) == 2 or (self._layout == "book" and index == 0))
                    x = center + SPREAD_GAP / 2 if right else center - SPREAD_GAP / 2 - w
                rects[index] = QRectF(x, y + (height - h) / 2, w, h)
                row_of[index], row_top[index], row_bottom[index] = number, y, y + height
            y += height + GAP
        self._rects = rects
        self._rows, self._row_of, self._row_top, self._row_bottom = rows, row_of, row_top, row_bottom
        self._content = QSizeF(content_w, y - GAP + MARGIN if rects else 0)
        self._update_scrollbars()

    def _update_scrollbars(self) -> None:
        vw, vh = self.viewport().width(), self.viewport().height()
        vbar, hbar = self.verticalScrollBar(), self.horizontalScrollBar()
        vbar.setPageStep(vh)
        hbar.setPageStep(vw)
        vbar.setRange(0, max(0, int(math.ceil(self._content.height() - vh))))
        # Con «ajustar al ancho» el contenido mide justo el ancho: sin la tolerancia, un error de redondeo
        # (769,0000001 frente a 769) dejaba una barra horizontal de 1 px.
        hbar.setRange(0, max(0, int(math.ceil(self._content.width() - vw - 0.01))))

    def page_rect(self, index: int) -> QRectF:
        """Rectángulo de la página en coordenadas del viewport."""
        return self._rects[index].translated(-self._offset())

    def visible_pages(self) -> list[int]:
        if not self._rects:
            return []
        top = self.verticalScrollBar().value()
        bottom = top + self.viewport().height()
        # Por filas: en un pliego, las dos páginas pueden medir distinto, pero su fila es una.
        lo, hi = 0, len(self._rects)
        while lo < hi:
            mid = (lo + hi) // 2
            if self._row_bottom[mid] < top:
                lo = mid + 1
            else:
                hi = mid
        result = []
        for index in range(lo, len(self._rects)):
            if self._row_top[index] > bottom:
                break
            if self._rects[index].bottom() >= top and self._rects[index].top() <= bottom:
                result.append(index)
        return result

    def _local_transform(self, rect: QRectF, width: float, height: float, factor: float) -> QTransform:
        """De coordenadas de la página sin girar (de `width` × `height`) al rectángulo donde se ve, con el giro de la
        vista. `factor` pasa de esas unidades a píxeles: la escala para puntos, 1 para píxeles ya escalados."""
        transform = QTransform()
        transform.translate(rect.left(), rect.top())
        rotation = self._view_rotation
        if rotation == 90:
            transform.translate(height * factor, 0)
        elif rotation == 180:
            transform.translate(width * factor, height * factor)
        elif rotation == 270:
            transform.translate(0, width * factor)
        if rotation:
            transform.rotate(rotation)
        transform.scale(factor, factor)
        return transform

    def page_transform(self, index: int, rect: QRectF | None = None) -> QTransform:
        """De puntos de la página (coordenadas visibles del PDF) al viewport, o a `rect` si se da."""
        size = self.model.page_size(index)
        return self._local_transform(rect if rect is not None else self.page_rect(index), size.width(), size.height(),
                                     self.scale)

    def _content_point(self, index: int, point: QPointF) -> QPointF:
        return self.page_transform(index, self._rects[index]).map(point)

    def hit_test(self, pos: QPointF, clamp: bool = False) -> PageHit | None:
        """Página y punto (en pt) bajo una posición del viewport."""
        content = QPointF(pos) + self._offset()
        candidates = self.visible_pages() or range(len(self._rects))
        best = None
        best_distance = float("inf")
        for index in candidates:
            rect = self._rects[index]
            if rect.contains(content):
                best = index
                break
            if clamp:
                dy = max(rect.top() - content.y(), 0, content.y() - rect.bottom())
                dx = max(rect.left() - content.x(), 0, content.x() - rect.right())
                distance = dx + dy
                if distance < best_distance:
                    best, best_distance = index, distance
        if best is None:
            return None
        inverse, _ = self.page_transform(best, self._rects[best]).inverted()
        local = inverse.map(content)
        x, y = local.x(), local.y()
        if clamp:
            size = self.model.page_size(best)
            x = min(max(x, 0.0), size.width())
            y = min(max(y, 0.0), size.height())
        return PageHit(best, QPointF(x, y))

    def page_to_viewport(self, page: int, point: QPointF) -> QPointF:
        return self.page_transform(page).map(QPointF(point))

    def page_rect_to_viewport(self, page: int, rect: QRectF) -> QRectF:
        return self.page_transform(page).mapRect(QRectF(rect))

    # ======================================================================
    # Zoom y navegación
    # ======================================================================
    def set_zoom(self, zoom: float, anchor: QPointF | None = None, keep_fit: bool = False) -> None:
        zoom = max(MIN_ZOOM, min(MAX_ZOOM, zoom))
        if not keep_fit and self._fit:
            self._fit = ""
            self.fitModeChanged.emit("")
        if abs(zoom - self._zoom) < 1e-4:
            return
        if anchor is None:
            anchor = QPointF(self.viewport().width() / 2, self.viewport().height() / 3)
        hit = self.hit_test(anchor, clamp=True)
        self._zoom = zoom
        self._relayout()
        if hit is not None:
            target = self._content_point(hit.page, hit.point)
            self.horizontalScrollBar().setValue(int(round(target.x() - anchor.x())))
            self.verticalScrollBar().setValue(int(round(target.y() - anchor.y())))
        self.renderer.keep_latest_scale()
        self.zoomChanged.emit(self._zoom)
        self._update_current_page()
        self._tool_viewport_changed()
        self.viewport().update()

    def zoom_in(self) -> None:
        self.set_zoom(next((z for z in ZOOM_STEPS if z > self._zoom + 1e-3), MAX_ZOOM))

    def zoom_out(self) -> None:
        self.set_zoom(next((z for z in reversed(ZOOM_STEPS) if z < self._zoom - 1e-3), MIN_ZOOM))

    def set_fit_mode(self, mode: str) -> None:
        """"auto" (ancho, hasta el 100 %), "width", "page" o "" (zoom libre)."""
        self._fit = mode
        self.fitModeChanged.emit(mode)
        self._apply_fit()

    def _fit_zoom(self, mode: str) -> float | None:
        if not self._rects:
            return None
        current = min(self._current, self.model.page_count - 1)
        sizes = [self.shown_size(index) for index in range(self.model.page_count)]
        if not sizes:
            return None  # el documento ya se cerró (la pestaña se está cerrando)
        # El ancho de las páginas normales del documento: una sola página apaisada o un plano no dejan
        # diminutas todas las demás (esas se desplazan a los lados, como en Acrobat).
        widths = sorted(size.width() for size in sizes)
        widest = max(widths[len(widths) // 2], 1.0)  # ninguna página mide 0, pero dividir por ella pararía el visor
        avail_w = max(50, self.viewport().width() - 2 * MARGIN - (0 if self.verticalScrollBar().isVisible() else 12))
        avail_h = max(50, self.viewport().height() - 2 * MARGIN - self._top_inset)
        pages = 1
        if self._layout != "single":
            # Un pliego: dos páginas y la separación entre ellas.
            pages = 2
            avail_w = max(50, avail_w - SPREAD_GAP)
        by_width = avail_w / (pages * widest * PX_PER_PT)
        if mode == "auto":
            return min(by_width, 1.0)
        if mode == "width":
            return min(by_width, 4.0)
        if mode == "page":
            row = self._rows[self._row_of[current]] if self._rows else [current]
            width = max(sizes[index].width() for index in row) * pages
            height = max(sizes[index].height() for index in row)
            return min(avail_w / (width * PX_PER_PT), avail_h / (height * PX_PER_PT))
        return None

    def _apply_fit(self) -> None:
        zoom = self._fit_zoom(self._fit)
        if zoom is None:
            return
        page = self._current
        self._zoom_keep_page(zoom)
        if self._fit == "page":
            self.go_to_page(page, smooth=False)

    def _zoom_keep_page(self, zoom: float) -> None:
        zoom = max(MIN_ZOOM, min(MAX_ZOOM, zoom))
        if abs(zoom - self._zoom) < 1e-4:
            self._relayout()
            self._center_horizontally()
            self.viewport().update()
            return
        anchor = QPointF(self.viewport().width() / 2, 0)
        hit = self.hit_test(anchor, clamp=True)
        # Altura en pantalla de ese punto: al principio del documento es el margen de arriba (con la
        # barra de anotación encima) y se conserva, para que la página no quede tapada por la barra.
        before = 0.0
        if hit is not None:
            before = max(0.0, self._content_point(hit.page, hit.point).y() - self.verticalScrollBar().value())
        self._zoom = zoom
        self._relayout()
        if hit is not None:
            self.verticalScrollBar().setValue(int(round(self._content_point(hit.page, hit.point).y() - before)))
        self._center_horizontally()
        self.renderer.keep_latest_scale()
        self.zoomChanged.emit(self._zoom)
        self._tool_viewport_changed()
        self.viewport().update()

    def go_to_page(self, index: int, y_pt: float | None = None, smooth: bool = True) -> None:
        if not self._rects:
            return
        index = max(0, min(index, len(self._rects) - 1))
        # El principio de esa página (en un pliego, la más baja va centrada en su fila).
        target = self._rects[index].top() - MARGIN / 2 - self._top_inset
        if y_pt is not None and y_pt > 0.5:
            point = self._content_point(index, QPointF(0, y_pt))
            if self._view_rotation in (90, 270):
                # Con la vista girada de lado, la altura dentro de la página queda en horizontal.
                self.horizontalScrollBar().setValue(int(point.x() - self.viewport().width() / 2))
            else:
                # El destino queda arriba con un poco de aire: el título o la cita a la que lleva un enlace
                # se lee nada más llegar, sin buscarlo por la página.
                target = point.y() - self._top_inset - DEST_MARGIN
        self._scroll_to(target, smooth)
        self._current = index
        self.currentPageChanged.emit(index)
        if self._fit == "page":
            # Con páginas de tamaños distintos, la que se abre tiene que caber entera también.
            zoom = self._fit_zoom("page")
            if zoom is not None and abs(zoom - self._zoom) > self._zoom * 0.01:
                self._refit_timer.start()

    # ---------- historial de navegación ----------
    def _position(self) -> tuple[int, float]:
        """Página actual y desplazamiento dentro de ella (en puntos)."""
        page = self._current
        if not self._rects:
            return 0, 0.0
        offset = (self.verticalScrollBar().value() - self._row_top[page]) / self.scale
        return page, offset

    def position(self) -> tuple[int, float]:
        """(página, desplazamiento en puntos dentro de ella) de la parte superior visible."""
        if not self._rects:
            return 0, 0.0
        # Lo que se ve empieza bajo la barra de anotación (si está), no en el borde de la ventana.
        top = self.verticalScrollBar().value() + self._top_inset
        index = 0
        for row in self._rows:
            if self._row_top[row[0]] <= top + 0.5:
                index = row[0]
            else:
                break
        # En el hueco bajo una fila, la que se ve es la siguiente (con un desplazamiento negativo, el del margen).
        row = self._row_of[index]
        if top > self._row_bottom[index] and row + 1 < len(self._rows):
            index = self._rows[row + 1][0]
        return index, (top - self._row_top[index]) / self.scale

    def set_position(self, page: int, offset: float) -> None:
        """Coloca la página `page` con el desplazamiento dado, sin animación."""
        if not self._rects:
            return
        page = max(0, min(page, len(self._rects) - 1))
        self._scroll_anim.stop()
        self.verticalScrollBar().setValue(int(round(self._row_top[page] + offset * self.scale - self._top_inset)))

    def _restore(self, position: tuple[int, float]) -> None:
        page, offset = position
        if 0 <= page < len(self._rects):
            self._scroll_to(self._row_top[page] + offset * self.scale, smooth=True)
            self._current = page
            self.currentPageChanged.emit(page)

    def jump_to_page(self, index: int, y_pt: float | None = None) -> None:
        """Salto (enlace, índice, número de página) que se puede deshacer con Atrás."""
        self._back.append(self._position())
        del self._back[:-50]
        self._forward.clear()
        self.go_to_page(index, y_pt)

    def go_back(self) -> bool:
        if not self._back:
            return False
        self._forward.append(self._position())
        self._restore(self._back.pop())
        return True

    def go_forward(self) -> bool:
        if not self._forward:
            return False
        self._back.append(self._position())
        self._restore(self._forward.pop())
        return True

    def flash(self, page: int, rect_pt: QRectF) -> None:
        """Resalta un momento una zona (por ejemplo, el comentario elegido)."""
        self._flash = (page, QRectF(rect_pt))
        self._flash_anim.stop()
        self._flash_anim.start()

    def _end_flash(self) -> None:
        self._flash = None
        self.viewport().update()

    def ensure_visible(self, page: int, rect_pt: QRectF) -> None:
        rect = self.page_rect_to_viewport(page, rect_pt)
        view = QRectF(self.viewport().rect()).adjusted(24, 24, -24, -24)
        if view.contains(rect):
            return
        offset = self._offset()
        x = rect.center().x() + offset.x() - self.viewport().width() / 2
        y = rect.center().y() + offset.y() - self.viewport().height() / 2
        if rect.left() < view.left() or rect.right() > view.right():
            self.horizontalScrollBar().setValue(int(x))  # si ya se ve a lo ancho, la página no se mueve de lado
        if rect.top() < view.top() or rect.bottom() > view.bottom():
            self._scroll_to(y, smooth=True)

    def _scroll_to(self, value: float, smooth: bool) -> None:
        bar = self.verticalScrollBar()
        value = max(bar.minimum(), min(bar.maximum(), value))
        self._scroll_anim.stop()
        if not smooth:
            bar.setValue(int(value))
            return
        self._scroll_anim.setStartValue(float(bar.value()))
        self._scroll_anim.setEndValue(float(value))
        self._scroll_target = value
        self._scroll_anim.start()

    def next_page(self) -> None:
        """A la página siguiente o, viendo dos páginas, al pliego siguiente."""
        self._step_row(1)

    def previous_page(self) -> None:
        self._step_row(-1)

    def _step_row(self, step: int) -> None:
        if not self._rows:
            return
        row = max(0, min(self._row_of[min(self._current, len(self._row_of) - 1)] + step, len(self._rows) - 1))
        self.go_to_page(self._rows[row][0])

    def _update_current_page(self) -> None:
        pages = self.visible_pages()
        if not pages:
            return
        top = self.verticalScrollBar().value()
        bottom = top + self.viewport().height()
        if self.verticalScrollBar().value() >= self.verticalScrollBar().maximum() > 0:
            best = pages[-1]
        else:
            best = max(
                pages,
                key=lambda i: min(self._rects[i].bottom(), bottom) - max(self._rects[i].top(), top),
            )
        if best != self._current and not (self._current < len(self._row_of)
                                          and self._row_of[best] == self._row_of[self._current]):
            # En un pliego, la página elegida (la de la derecha, por ejemplo) se respeta.
            self._current = best
            self.currentPageChanged.emit(best)

    # ======================================================================
    # Datos auxiliares por página
    # ======================================================================
    def words(self, page: int) -> list[core_text.Word]:
        if page not in self._words:
            try:
                self._words[page] = core_text.page_words(self.model.doc[page])
            except Exception:
                self._words[page] = []
        return self._words[page]

    def links(self, page: int) -> list[navigation.PageLink]:
        if page not in self._links:
            try:
                self._links[page] = navigation.page_links(self.model.doc[page])
            except Exception:
                self._links[page] = []
        return self._links[page]

    def link_at(self, hit: PageHit | None) -> navigation.PageLink | None:
        if hit is None:
            return None
        point = pymupdf.Point(hit.point.x(), hit.point.y())
        for link in self.links(hit.page):
            if point in link.rect:
                return link
        return None

    def models(self, page: int) -> list[tuple[model3d.Embedded3D, QRectF]]:
        """Modelos 3D de la página con su rectángulo en coordenadas visuales."""
        if page not in self._models:
            items = []
            try:
                found = model3d.page_models(self.model.doc, page)
                if found:
                    matrix = self.model.doc[page].rotation_matrix
                    for item in found:
                        items.append((item, to_rect(pymupdf.Rect(item.rect) * matrix)))
            except Exception:
                items = []
            self._models[page] = items
        return self._models[page]

    def model_at(self, hit: PageHit | None) -> model3d.Embedded3D | None:
        if hit is None:
            return None
        for item, rect in self.models(hit.page):
            if rect.contains(hit.point):
                return item
        return None

    def set_hover_link(self, link: navigation.PageLink | None, rect: QRectF | None = None) -> None:
        """El enlace interno bajo el ratón (o None): si el ratón se queda un momento, se enseña a dónde lleva."""
        if link is not None and link.page < 0:
            link = None
        if link == self._hover_link:
            return
        self._hover_link = link
        self._preview_timer.stop()
        if self._link_preview is not None:
            self._link_preview.hide()
        if link is not None and rect is not None:
            self._hover_link_rect = QRectF(rect)
            self._preview_timer.start()

    def _show_link_preview(self) -> None:
        link = self._hover_link
        if link is None or not 0 <= link.page < self.model.page_count:
            return
        try:
            page = self.model.doc[link.page]
            if navigation.heavy_to_preview(page):
                return  # pintarla de una vez pararía la ventana solo por dejar el ratón quieto
            area = navigation.preview_area(page, link.top)
            ratio = self.devicePixelRatioF()
            scale = LINK_PREVIEW_SCALE * ratio
            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=area, alpha=False)
            if self._night:
                night_pixmap(pix)
        except Exception:
            return  # una página que no se puede pintar no merece un aviso por pasar el ratón
        image = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888).copy()
        image.setDevicePixelRatio(ratio)
        if self._link_preview is None:
            self._link_preview = LinkPreview(self.viewport())
        self._link_preview.show_for(image, self.tr("Página {0}").format(self.model.page_label(link.page)),
                                    self._hover_link_rect, self._top_inset)

    def set_hover_model(self, item: model3d.Embedded3D | None) -> None:
        xref = item.xref if item is not None else None
        if xref != self._hover_model:
            self._hover_model = xref
            self.viewport().update()

    def activate_at(self, pos: QPointF) -> bool:
        """Sigue el enlace o abre el modelo 3D bajo ``pos``. True si había algo."""
        hit = self.hit_test(pos)
        link = self.link_at(hit)
        if link is not None:
            self.follow_link(link)
            return True
        item = self.model_at(hit)
        if item is not None:
            self.modelRequested.emit(item)
            return True
        return False

    def follow_link(self, link: navigation.PageLink) -> None:
        if link.page >= 0:
            self.jump_to_page(link.page, link.top or None)
            return
        url = QUrl(link.uri)
        if url.scheme().lower() not in ("http", "https", "mailto"):
            return
        answer = QMessageBox.question(
            self,
            self.tr("Abrir enlace"),
            self.tr("¿Abrir este enlace en el navegador?\n\n{0}").format(link.uri),
        )
        if answer == QMessageBox.StandardButton.Yes:
            QDesktopServices.openUrl(url)

    # ======================================================================
    # Búsqueda
    # ======================================================================
    def set_search_hits(self, hits: dict[int, list[pymupdf.Rect]]) -> None:
        self._search_hits = {page: [to_rect(r) for r in rects] for page, rects in hits.items()}
        self.viewport().update()

    def add_search_hits(self, page: int, rects: list[pymupdf.Rect]) -> None:
        self._search_hits[page] = [to_rect(r) for r in rects]
        if page in self.visible_pages():
            self.viewport().update()

    def set_current_hit(self, page: int, index: int, scroll: bool = True) -> None:
        self._current_hit = (page, index)
        rects = self._search_hits.get(page, [])
        if scroll and 0 <= index < len(rects):
            self.ensure_visible(page, rects[index])
        self.viewport().update()

    def clear_search(self) -> None:
        self._search_hits = {}
        self._current_hit = None
        self.viewport().update()

    # ======================================================================
    # Selección de texto
    # ======================================================================
    def set_selection(self, page: int, words: list[core_text.Word]) -> None:
        """Selecciona palabras seguidas de una página (las de `words(page)`)."""
        if not words:
            self.clear_selection()
            return
        page_words = self.words(page)
        first = self._word_index(page_words, words[0])
        last = self._word_index(page_words, words[-1])
        self.set_selection_range((page, first), (page, last))

    @staticmethod
    def _word_index(page_words: list[core_text.Word], word: core_text.Word) -> int:
        for index, candidate in enumerate(page_words):
            if candidate is word:
                return index
        return page_words.index(word)

    def set_selection_range(self, start: tuple[int, int], end: tuple[int, int]) -> None:
        """Del primer (página, palabra) al último, en el orden que sea: arrastrando hacia arriba también vale."""
        start, end = (start, end) if start <= end else (end, start)
        had = self._selection_start is not None
        self._selection_start, self._selection_end = start, end
        if not had:
            self.selectionChanged.emit(True)
        self.viewport().update()

    def clear_selection(self) -> None:
        if self._selection_start is not None:
            self._selection_start = None
            self.selectionChanged.emit(False)
            self.viewport().update()

    def has_selection(self) -> bool:
        return self._selection_start is not None

    def selection_pages(self) -> range:
        if self._selection_start is None:
            return range(0)
        return range(self._selection_start[0], min(self._selection_end[0], self.model.page_count - 1) + 1)

    def selected_words(self, page: int) -> list[core_text.Word]:
        """Las palabras seleccionadas de esa página (vacío si no tiene)."""
        if self._selection_start is None or page not in self.selection_pages():
            return []
        words = self.words(page)
        first = self._selection_start[1] if page == self._selection_start[0] else 0
        last = self._selection_end[1] if page == self._selection_end[0] else len(words) - 1
        return words[first:last + 1]

    def selected_text(self) -> str:
        parts = [core_text.words_text(words) for page in self.selection_pages() if (words := self.selected_words(page))]
        return "\n\n".join(parts)

    def selection(self) -> tuple[int, list[core_text.Word]]:
        """La primera página con texto seleccionado y sus palabras (-1 y vacío si no hay)."""
        for page in self.selection_pages():
            words = self.selected_words(page)
            if words:
                return page, words
        return -1, []

    def select_all_text(self) -> None:
        """Todo el texto del documento (Ctrl+A), sin leer aún las palabras de cada página."""
        count = self.model.page_count
        if count:
            self.set_selection_range((0, 0), (count - 1, 1 << 30))

    def copy_selection(self) -> bool:
        text = self.selected_text()
        if text:
            QGuiApplication.clipboard().setText(text)
            return True
        return False

    def select_page_text(self, page: int | None = None) -> None:
        page = self._current if page is None else page
        self.set_selection(page, list(self.words(page)))

    # ======================================================================
    # Eventos del modelo
    # ======================================================================
    def _on_model_changed(self, pages) -> None:
        self.set_hover_link(None)  # la vista previa de un enlace enseñaría la página de antes del cambio
        if pages is None:
            self._back.clear()
            self._forward.clear()
            self._words.clear()
            self._links.clear()
            self._models.clear()
            self._search_hits.clear()
            self._current_hit = None
            self.clear_selection()
        else:
            for page in pages:
                self._words.pop(page, None)
                self._links.pop(page, None)
                self._models.pop(page, None)
            if any(page in self.selection_pages() for page in pages):
                self.clear_selection()  # las palabras pueden haberse movido (al girar la página, por ejemplo)
        self._relayout()
        if self._fit:
            self._refit_timer.start()
        if self._current >= self.model.page_count:
            self._current = max(0, self.model.page_count - 1)
        self._update_current_page()
        self.viewport().update()

    def _on_page_rendered(self, page: int) -> None:
        if page in self.visible_pages():
            self.viewport().update()

    def _on_theme_changed(self) -> None:
        if self._night:
            self.renderer.invalidate(None)
        self.viewport().update()

    def _tool_viewport_changed(self) -> None:
        if self._tool is not None:
            self._tool.viewport_changed()

    # ======================================================================
    # Eventos Qt
    # ======================================================================
    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._relayout()
        if self._fit and self._held and not self._fitting:
            # Mientras se abre o cierra un panel, el ajuste acompaña al ancho fotograma a fotograma.
            self._fitting = True
            try:
                self._apply_fit()
            finally:
                self._fitting = False
        elif self._fit:
            self._refit_timer.start()
        self._tool_viewport_changed()

    def hold_renders(self, hold: bool) -> None:
        """Para animaciones del tamaño del visor (abrir o cerrar un panel lateral).

        Mientras dura no se renderiza nada: la página se pinta escalando lo que ya había, y al soltar
        se renderiza una sola vez a la escala final. Renderizar cada escala intermedia, en el hilo de
        la interfaz, se comería el tiempo de los fotogramas y daría tirones.
        """
        if hold == self._held:
            return
        self._held = hold
        if not hold:
            if self._fit:
                self._refit_timer.stop()
                self._apply_fit()
            self.viewport().update()

    def scrollContentsBy(self, dx: int, dy: int) -> None:
        self.set_hover_link(None)
        self._update_current_page()
        self._tool_viewport_changed()
        self.viewport().update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self.viewport())
        p = theme.current()
        painter.fillRect(event.rect(), p.qcolor("viewer"))
        if not self._rects:
            return
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        dpr = self.viewport().devicePixelRatioF()
        self.renderer.set_thumbnail_dpr(dpr)
        device_scale = self.scale * dpr
        scale_key = PageRenderer.scale_key(device_scale)
        offset = self._offset()
        view = QRectF(self.viewport().rect())
        center = view.center()
        requests: list[tuple[float, TileKey]] = []
        page_color = p.qcolor("night_page") if self._night else QColor("#FFFFFF")
        shadow = p.qcolor("page_shadow")

        for index in self.visible_pages():
            rect = self._rects[index].translated(-offset)
            # Alinear a píxeles de dispositivo para que las teselas no se emborronen.
            rect = QRectF(round(rect.x() * dpr) / dpr, round(rect.y() * dpr) / dpr, rect.width(), rect.height())
            self._paint_shadow(painter, rect, shadow)
            painter.fillRect(rect, page_color)

            thumb = self.renderer.thumbnail(index, self._night)
            if thumb is None:
                self.renderer.request_thumbnail(index, self._night, priority=True)
            visible = rect.intersected(view)
            if visible.isEmpty():
                continue
            # Las teselas son de la página sin girar; con la vista girada se pintan con su giro.
            size = self.model.page_size(index)
            page_w, page_h = size.width() * self.scale, size.height() * self.scale
            to_view = self._local_transform(rect, page_w, page_h, 1.0)
            to_view = QTransform(to_view.m11(), to_view.m12(), to_view.m21(), to_view.m22(),
                                 round(to_view.dx() * dpr) / dpr, round(to_view.dy() * dpr) / dpr)
            local = to_view.inverted()[0].mapRect(visible)
            local_x0, local_y0 = max(0.0, local.left()) * dpr, max(0.0, local.top()) * dpr
            local_x1, local_y1 = local.right() * dpr, local.bottom() * dpr
            tx0, ty0 = int(local_x0 // TILE), int(local_y0 // TILE)
            tx1, ty1 = int(max(local_x1 - 1, 0) // TILE), int(max(local_y1 - 1, 0) // TILE)
            missing = False
            tiles = []
            for ty in range(ty0, ty1 + 1):
                for tx in range(tx0, tx1 + 1):
                    key = TileKey(index, scale_key, tx, ty, self._night)
                    tile = self.renderer.tile(key)
                    if tile is None:
                        missing = True
                        tile_center = to_view.map(QPointF((tx + 0.5) * TILE / dpr, (ty + 0.5) * TILE / dpr))
                        distance = abs(tile_center.y() - center.y()) + abs(tile_center.x() - center.x()) * 0.2
                        requests.append((distance, key))
                    else:
                        tiles.append(tile)
            painter.save()
            painter.setTransform(to_view)
            if missing and thumb is not None:
                painter.drawImage(QRectF(0, 0, page_w, page_h), thumb)
            if missing:
                # Lo ya renderizado a otra escala, estirado, se ve mucho mejor que la miniatura.
                old_scale, old_tiles = self.renderer.fallback_tiles(index, self._night, scale_key)
                factor = scale_key / old_scale if old_scale else 0.0
                for tile in old_tiles:
                    target = QRectF(
                        tile.rect.x() * factor / dpr,
                        tile.rect.y() * factor / dpr,
                        tile.rect.width() * factor / dpr,
                        tile.rect.height() * factor / dpr,
                    )
                    if target.intersects(local):
                        painter.drawImage(target, tile.image)
            for tile in tiles:
                target = QRectF(
                    tile.rect.x() / dpr,
                    tile.rect.y() / dpr,
                    tile.rect.width() / dpr,
                    tile.rect.height() / dpr,
                )
                painter.drawImage(target, tile.image)
            painter.restore()
            self._paint_overlays(painter, index, rect)
            self._paint_models(painter, index, rect)

        requests.sort(key=lambda item: item[0])
        if self._held:
            self.renderer.pause_tiles()
        else:
            self.renderer.request_tiles([(key, device_scale) for _, key in requests])

    def _paint_shadow(self, painter: QPainter, rect: QRectF, color: QColor) -> None:
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        base_alpha = color.alphaF()
        for spread, alpha in ((1.0, 0.45), (3.0, 0.22), (6.0, 0.10)):
            shade = QColor(color)
            shade.setAlphaF(base_alpha * alpha)
            painter.setBrush(shade)
            painter.drawRoundedRect(rect.adjusted(-spread, -spread + 1, spread, spread + 2), spread + 1, spread + 1)
        painter.restore()

    def _paint_models(self, painter: QPainter, index: int, page_rect: QRectF) -> None:
        """Marca los modelos 3D: tarjeta si no tienen imagen propia, botón si la tienen."""
        items = self.models(index)
        if not items:
            return
        p = theme.DARK if self._night else theme.LIGHT
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        dpr = self.viewport().devicePixelRatioF()
        transform = self.page_transform(index, page_rect)
        for item, rect in items:
            target = transform.mapRect(rect)
            if target.width() < 8 or target.height() < 8:
                continue
            hovered = item.xref == self._hover_model
            accent = p.qcolor("accent")
            if not item.has_appearance:
                painter.setPen(QPen(accent if hovered else p.qcolor("border_strong"), 1.2))
                gradient = QLinearGradient(target.topLeft(), target.bottomLeft())
                gradient.setColorAt(0.0, p.qcolor("surface"))
                gradient.setColorAt(1.0, p.qcolor("hover"))
                painter.setBrush(gradient)
                painter.drawRoundedRect(target.adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)
                size = int(max(16, min(48, min(target.width(), target.height()) * 0.28)))
                icon = icons.pixmap("box", size, icons.ROLE_ACCENT, dpr)
                title_font = QFont(self.font())
                title_font.setPixelSize(max(11, min(15, size // 3 + 4)))
                title_font.setWeight(QFont.Weight.DemiBold)
                caption_font = QFont(self.font())
                caption_font.setPixelSize(max(10, min(12, size // 4 + 3)))
                block = size + 8 + title_font.pixelSize() + 6 + caption_font.pixelSize()
                top = target.center().y() - block / 2
                painter.drawPixmap(QPointF(target.center().x() - size / 2, top), icon)
                painter.setPen(p.qcolor("text"))
                painter.setFont(title_font)
                title_rect = QRectF(target.left() + 6, top + size + 8, target.width() - 12, title_font.pixelSize() + 4)
                painter.drawText(title_rect, Qt.AlignmentFlag.AlignCenter,
                                 self.tr("Modelo 3D ({0})").format(item.format))
                if target.height() > block + 16:
                    painter.setPen(p.qcolor("accent") if hovered else p.qcolor("text_muted"))
                    painter.setFont(caption_font)
                    caption_rect = QRectF(target.left() + 6, title_rect.bottom() + 4, target.width() - 12,
                                          caption_font.pixelSize() + 4)
                    painter.drawText(caption_rect, Qt.AlignmentFlag.AlignCenter, self.tr("Haz clic para verlo en 3D"))
            else:
                font = QFont(self.font())
                font.setPixelSize(12)
                font.setWeight(QFont.Weight.DemiBold)
                text = self.tr("Ver en 3D")
                width = QFontMetricsF(font).horizontalAdvance(text) + 36
                pill = QRectF(target.right() - width - 8, target.top() + 8, width, 26)
                if pill.left() < target.left() + 4:
                    pill.moveLeft(target.left() + 4)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(accent if hovered else QColor(20, 20, 24, 210))
                painter.drawRoundedRect(pill, 13, 13)
                painter.drawPixmap(QPointF(pill.left() + 9, pill.top() + 5),
                                   icons.pixmap("box", 16, icons.ROLE_ON_ACCENT, dpr))
                painter.setPen(QColor(255, 255, 255))
                painter.setFont(font)
                painter.drawText(pill.adjusted(28, 0, -8, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)
                if hovered:
                    painter.setPen(QPen(accent, 1.5))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawRect(target)
        painter.restore()

    def _paint_overlays(self, painter: QPainter, index: int, rect: QRectF) -> None:
        p = theme.current()
        painter.save()
        painter.setTransform(self.page_transform(index, rect), True)
        painter.setPen(Qt.PenStyle.NoPen)
        hits = self._search_hits.get(index)
        if hits:
            hit_color = p.qcolor("search_hit")
            current_color = p.qcolor("search_current")
            for position, hit in enumerate(hits):
                is_current = self._current_hit == (index, position)
                painter.setBrush(current_color if is_current else hit_color)
                painter.drawRect(hit.adjusted(-0.5, -0.5, 0.5, 0.5))
        selected = self.selected_words(index)
        if selected:
            painter.setBrush(p.qcolor("selection"))
            for line in core_text.line_rects(selected):
                painter.drawRect(to_rect(line).adjusted(-0.5, -0.5, 0.5, 0.5))
        if self._flash is not None and self._flash[0] == index:
            strength = float(self._flash_anim.currentValue() or 0.0)
            color = p.qcolor("accent")
            color.setAlphaF(min(1.0, strength * 1.4))
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(color, 2.5 / max(self.scale, 0.1)))
            fill = p.qcolor("accent")
            fill.setAlphaF(0.18 * strength)
            painter.setBrush(fill)
            painter.drawRoundedRect(self._flash[1].adjusted(-4, -4, 4, 4), 3, 3)
            painter.setPen(Qt.PenStyle.NoPen)
        if self._tool is not None:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            self._tool.paint_page(painter, index)
        painter.restore()

    # ---------- ratón ----------
    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.set_hover_link(None)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self.set_hover_link(None)
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        if event.button() == Qt.MouseButton.BackButton:
            self.go_back()
            return
        if event.button() == Qt.MouseButton.ForwardButton:
            self.go_forward()
            return
        if event.button() == Qt.MouseButton.MiddleButton:
            self._start_pan(event.position())
            return
        if event.button() == Qt.MouseButton.RightButton:
            return
        if self._tool is not None:
            self._tool.press(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._pan_origin is not None:
            self._pan_to(event.position())
            return
        if self._tool is not None:
            if event.buttons() & Qt.MouseButton.LeftButton:
                self._tool.move(event)
                self._autoscroll(event.position())
            else:
                self._tool.hover(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.MiddleButton and self._pan_origin is not None:
            self._pan_origin = None
            self.viewport().setCursor(self._tool.cursor() if self._tool else Qt.CursorShape.ArrowCursor)
            return
        if event.button() == Qt.MouseButton.LeftButton and self._tool is not None:
            self._tool.release(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._tool is not None:
            self._tool.double_click(event)

    def contextMenuEvent(self, event) -> None:
        hit = self.hit_test(QPointF(event.pos()))
        self.contextMenuRequested.emit(event.globalPos(), hit)

    def _start_pan(self, pos: QPointF) -> None:
        self._pan_origin = QPointF(pos)
        self._pan_scroll = (self.horizontalScrollBar().value(), self.verticalScrollBar().value())
        self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)

    def _pan_to(self, pos: QPointF) -> None:
        delta = pos - self._pan_origin
        self.horizontalScrollBar().setValue(int(self._pan_scroll[0] - delta.x()))
        self.verticalScrollBar().setValue(int(self._pan_scroll[1] - delta.y()))

    def start_pan(self, pos: QPointF) -> None:
        self._start_pan(pos)

    def pan_to(self, pos: QPointF) -> None:
        if self._pan_origin is not None:
            self._pan_to(pos)

    def end_pan(self) -> None:
        self._pan_origin = None

    def _autoscroll(self, pos: QPointF) -> None:
        margin = 24
        height = self.viewport().height()
        bar = self.verticalScrollBar()
        if pos.y() < margin:
            bar.setValue(bar.value() - int((margin - pos.y()) * 0.8) - 2)
        elif pos.y() > height - margin:
            bar.setValue(bar.value() + int((pos.y() - height + margin) * 0.8) + 2)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            steps = event.angleDelta().y() / 120.0
            if steps:
                self.set_zoom(self._zoom * (1.12 ** steps), anchor=event.position())
            event.accept()
            return
        if event.pixelDelta().isNull() and event.angleDelta().y() and not (
            event.modifiers() & Qt.KeyboardModifier.ShiftModifier
        ):
            bar = self.verticalScrollBar()
            base = self._scroll_target if self._scroll_anim.state() == QVariantAnimation.State.Running else bar.value()
            step = -event.angleDelta().y() / 120.0 * 110
            target = max(bar.minimum(), min(bar.maximum(), base + step))
            self._scroll_anim.stop()
            self._scroll_anim.setStartValue(float(bar.value()))
            self._scroll_anim.setEndValue(float(target))
            self._scroll_target = target
            self._scroll_anim.start()
            event.accept()
            return
        super().wheelEvent(event)

    def event(self, event) -> bool:
        if event.type() == QEvent.Type.ShortcutOverride and self._tool is not None and self._tool.wants_key(event):
            # Con una anotación elegida, Supr, las flechas o Ctrl+C son para ella y no para los atajos de la ventana.
            event.accept()
            return True
        if event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab) \
                and self._tool is not None and self._tool.key_press(event):
            return True  # Tab pasa de un campo de formulario a otro (Qt la usaría para ir a otro control)
        if isinstance(event, QNativeGestureEvent) and event.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
            self.set_zoom(self._zoom * (1.0 + event.value()), anchor=self.viewport().mapFromGlobal(event.globalPosition().toPoint()).toPointF())
            return True
        return super().event(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self._tool is not None and self._tool.key_press(event):
            return
        key = event.key()
        bar = self.verticalScrollBar()
        # Si ya se está desplazando (Av Pág pulsado dos veces), se sigue desde donde iba a llegar.
        base = self._scroll_target if self._scroll_anim.state() == QAbstractAnimation.State.Running else bar.value()
        if key in (Qt.Key.Key_PageDown, Qt.Key.Key_Space) and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            self._scroll_to(base + bar.pageStep() * 0.9, True)
        elif key == Qt.Key.Key_PageUp or (key == Qt.Key.Key_Space and event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            self._scroll_to(base - bar.pageStep() * 0.9, True)
        elif key == Qt.Key.Key_Home:
            self.go_to_page(0)
        elif key == Qt.Key.Key_End:
            self.go_to_page(self.model.page_count - 1)
        elif key == Qt.Key.Key_Escape:
            self.clear_selection()
            if self._tool is not None:
                self._tool.cancel()
        elif event.matches(QKeySequence.StandardKey.Copy):
            self.copy_selection()
        else:
            super().keyPressEvent(event)
