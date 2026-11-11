"""Editar las anotaciones ya puestas con la herramienta de selección, como en Acrobat.

Un clic en una anotación la elige: se ve su marco con asas y, encima, una barra con su color,
relleno, grosor, opacidad, comentario, duplicar y borrar. Se arrastra para moverla (con Ctrl se
mueve una copia; con Mayús, solo en horizontal o en vertical), se tira de las asas para cambiarle
el tamaño y las flechas la desplazan (con Mayús, de 10 en 10 puntos). Supr la borra; Ctrl+C,
Ctrl+X y Ctrl+V la copian, cortan y pegan, también en otra página o en otro documento. Doble clic
en un cuadro de texto deja reescribirlo. Un clic en una nota (un comentario) despliega lo que dice
junto a ella, y otro lo recoge; con doble clic se abre en el panel de comentarios. Los dibujos no
llevan comentarios.

Todo va en coordenadas visibles de la página (las de `core.annotation_edit`); el visor ya pinta
con la vista girada si hace falta.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import pymupdf
from PySide6.QtCore import QMimeData, QObject, QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QImage, QKeyEvent, QKeySequence, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import QApplication, QHBoxLayout, QWidget

from ..core import annotation_edit as core_edit
from ..core import annotations as core_annots
from ..core import comments as core_comments
from ..core.errors import BlackPdfError
from . import icons, theme
from .errors import user_message
from .measure import format_measure
from .render import night_pixmap
from .viewer import to_rect
from .widgets import ColorButton, FloatingPanel, IconButton, Toast, place_popup, separator

MIME = "application/x-blackpdf-annotation"
"""Formato propio del portapapeles: la anotación copiada, lista para pegar en cualquier documento."""
HANDLE_PX = 8.0
"""Lado de las asas en pantalla."""
HIT_PX = 4.0
"""Margen alrededor de un trazo para elegirlo."""
NUDGE, NUDGE_BIG = 1.0, 10.0
"""Puntos que se desplaza con las flechas (y con Mayús)."""
GHOST_MAX_PX = 4096
"""Lado máximo de la imagen que se arrastra (con mucho zoom, la anotación entera no hace falta tan nítida)."""
DRAG_THRESHOLD = 3


def _rgb(value: str) -> tuple[float, float, float]:
    color = QColor(value)
    return color.redF(), color.greenF(), color.blueF()


def _hex(color) -> str:
    return QColor.fromRgbF(*color).name() if color else ""


def _relabel(kind: str, value: float, unit: str) -> str:
    """La cifra de una medida tras cambiarle la forma, escrita como al medir."""
    return format_measure(value, unit, area=kind == "area")


@dataclass
class _Drag:
    mode: str
    """«move», «start» o «end» (extremos de una línea) o un asa del marco («tl», «t», «br»...)."""
    press: QPointF
    """Donde se pulsó, en la ventana."""
    start: QPointF
    """Donde se pulsó, en la página."""
    current: QPointF
    copy: bool = False
    shift: bool = False
    moved: bool = False
    image: QImage | None = None
    scratch: tuple | None = None
    """Al cambiar el ancho de un cuadro de texto: una copia aparte (documento, xref) para verlo con el texto
    colocado de nuevo, como va a quedar."""
    cover: tuple[QRectF, QImage] | None = None
    """La página sin la anotación, para tapar la de verdad mientras se arrastra."""
    preview: QRectF | None = None
    """El marco con que está hecha `image`."""


class AnnotationEditor(QObject):
    """La anotación elegida en el visor y lo que se le hace. La usa `SelectTool`."""

    selectionChanged = Signal()
    commentRequested = Signal(int)
    """xref de la nota (el comentario) que hay que enseñar en el panel de comentarios."""

    def __init__(self, tool):
        super().__init__(tool)
        self.tool = tool
        self.viewer = tool.viewer
        self.page = -1
        self.info: core_edit.Editable | None = None
        self._targets: dict[int, list[core_edit.Target]] = {}
        self._drag: _Drag | None = None
        self._hover: tuple[int, int] | None = None
        self._bar: AnnotationStyleBar | None = None
        self._text_editor = None
        self._nudge_timer = QTimer(self)
        self._nudge_timer.setSingleShot(True)
        self._nudge_timer.setInterval(600)
        self._nudges = 0
        """Tandas de pulsaciones de flecha: las de una misma tanda se deshacen de una vez."""
        self._bar_wanted = False
        self._bubble = None
        """Lo que dice la nota, desplegado junto a ella (comments.NoteBubble)."""
        self._bubble_key: tuple[int, int] | None = None
        self._bubble_rect = QRectF()
        model = self.viewer.model
        model.changed.connect(self._model_changed)
        model.aboutToReplace.connect(self._targets.clear)

    @property
    def model(self):
        return self.viewer.model

    @property
    def key(self) -> tuple[int, int] | None:
        return (self.page, self.info.xref) if self.info is not None else None

    # ---------- qué hay bajo el ratón ----------
    def targets(self, page: int) -> list[core_edit.Target]:
        found = self._targets.get(page)
        if found is None:
            found = self._targets[page] = core_edit.targets(self.model.doc[page])
        return found

    def _tolerance(self) -> float:
        return HIT_PX / max(self.viewer.scale, 0.05)

    def annotation_at(self, pos: QPointF) -> tuple[int, int] | None:
        """(página, xref) de la anotación bajo ``pos`` (en la ventana del visor)."""
        hit = self.viewer.hit_test(pos)
        if hit is None:
            return None
        xref = core_edit.pick(self.targets(hit.page), (hit.point.x(), hit.point.y()), self._tolerance())
        return (hit.page, xref) if xref is not None else None

    def _page_point(self, pos: QPointF) -> QPointF:
        return self.viewer.page_transform(self.page).inverted()[0].map(pos)

    def _page_bounds(self) -> QRectF:
        size = self.model.page_size(self.page)
        return QRectF(0, 0, size.width(), size.height())

    # ---------- elegir ----------
    def select(self, page: int, xref: int) -> None:
        if page < 0 or page >= self.model.page_count:
            return
        info = core_edit.describe(self.model.doc[page], xref)
        if info is None:
            self.clear()
            return
        changed = (page, xref) != self.key
        if changed:
            self.close_bubble()
        self.page, self.info = page, info
        self.viewer.clear_selection()
        self._show_bar()
        if changed:
            self.selectionChanged.emit()
        self.tool.update()

    def clear(self) -> None:
        self._close_text_editor(commit=True)
        self.close_bubble()
        self._drag = None
        if self.info is None:
            return
        self.page, self.info = -1, None
        self._hide_bar()
        self.selectionChanged.emit()
        self.tool.update()

    def _model_changed(self, pages) -> None:
        if pages is None:
            self._targets.clear()
        else:
            for page in pages:
                self._targets.pop(page, None)
        self._hover = None
        if self.info is None:
            return
        if self.page >= self.model.page_count:
            self.clear()
            return
        # Tras moverla, deshacer o girar la página: la misma anotación, con su forma de ahora.
        info = core_edit.describe(self.model.doc[self.page], self.info.xref)
        if info is None:
            self.clear()
            return
        self.info = info
        if self._drag is None:
            self._show_bar()
        if self._bubble_key is not None:
            self._open_bubble(*self._bubble_key)  # editada en el panel o movida: lo desplegado, al día
        self.tool.update()

    # ---------- asas ----------
    def _geometry(self) -> tuple[QRectF, tuple[QPointF, QPointF] | None]:
        """Marco y extremos tal como están o, mientras se arrastra, como van a quedar."""
        if self._drag is not None and self._drag.moved:
            return self._drag_geometry(self._drag)
        info = self.info
        ends = (QPointF(*info.ends[0]), QPointF(*info.ends[1])) if info.ends else None
        return to_rect(info.rect), ends

    def _handles(self, frame: QRectF, ends) -> list[tuple[str, QPointF]]:
        info = self.info
        if info.resize == "ends" and ends:
            return [("start", ends[0]), ("end", ends[1])]
        corners = [("tl", frame.topLeft()), ("tr", frame.topRight()), ("br", frame.bottomRight()),
                   ("bl", frame.bottomLeft())]
        if info.resize == "ratio":
            return corners
        if info.resize == "width":
            # Un cuadro de texto: el alto es el de su texto; las asas, a los lados por donde corre el texto.
            c = frame.center()
            if info.turn in (90, 270):
                return [("t", QPointF(c.x(), frame.top())), ("b", QPointF(c.x(), frame.bottom()))]
            return [("l", QPointF(frame.left(), c.y())), ("r", QPointF(frame.right(), c.y()))]
        if info.resize == "box":
            c = frame.center()
            return corners + [("t", QPointF(c.x(), frame.top())), ("r", QPointF(frame.right(), c.y())),
                              ("b", QPointF(c.x(), frame.bottom())), ("l", QPointF(frame.left(), c.y()))]
        return []

    def _handle_at(self, pos: QPointF) -> str | None:
        if self.info is None:
            return None
        frame, ends = self._geometry()
        reach = HANDLE_PX * 0.9
        for name, point in self._handles(frame, ends):
            if (self.viewer.page_to_viewport(self.page, point) - pos).manhattanLength() <= reach * 1.4:
                return name
        return None

    def _handle_cursor(self, name: str) -> QCursor:
        if name in ("start", "end"):
            return QCursor(Qt.CursorShape.CrossCursor)
        # Según hacia dónde quede el asa en pantalla: con la vista girada, «arriba» puede estar a un lado.
        frame, ends = self._geometry()
        point = dict(self._handles(frame, ends))[name]
        center = self.viewer.page_to_viewport(self.page, frame.center())
        tip = self.viewer.page_to_viewport(self.page, point)
        angle = math.degrees(math.atan2(tip.y() - center.y(), tip.x() - center.x())) % 180
        if angle < 22.5 or angle >= 157.5:
            shape = Qt.CursorShape.SizeHorCursor
        elif angle < 67.5:
            shape = Qt.CursorShape.SizeFDiagCursor
        elif angle < 112.5:
            shape = Qt.CursorShape.SizeVerCursor
        else:
            shape = Qt.CursorShape.SizeBDiagCursor
        return QCursor(shape)

    # ---------- ratón ----------
    def hover(self, event: QMouseEvent) -> bool:
        """Pone el cursor que toca; True si el ratón está sobre una anotación o un asa."""
        pos = event.position()
        viewport = self.viewer.viewport()
        handle = self._handle_at(pos)
        if handle is not None:
            viewport.setCursor(self._handle_cursor(handle))
            self._set_hover(None)
            return True
        found = self.annotation_at(pos)
        self._set_hover(found if found != self.key else None)
        if found is None:
            return False
        # Con lo que ya se sabe de cada una: leer la anotación entera a cada movimiento del ratón es lento.
        target = next((t for t in self.targets(found[0]) if t.xref == found[1]), None)
        movable = target is not None and target.movable
        viewport.setCursor(Qt.CursorShape.SizeAllCursor if movable else Qt.CursorShape.PointingHandCursor)
        viewport.setToolTip("")
        return True

    def _set_hover(self, found: tuple[int, int] | None) -> None:
        if found != self._hover:
            self._hover = found
            self.tool.update()

    def press(self, event: QMouseEvent) -> bool:
        """True si el clic es para las anotaciones (y no para seleccionar texto)."""
        self._close_text_editor(commit=True)
        pos = event.position()
        handle = self._handle_at(pos)
        if handle is not None:
            self._start(handle, pos)
            return True
        found = self.annotation_at(pos)
        if found is None:
            self.clear()
            return False
        if found != self.key:
            self.select(*found)
        if self.info is None:
            return False
        if not self.info.movable:
            if self.is_note():
                self._start("click", pos)  # el comentario de una página no se mueve, pero un clic lo despliega
                return True
            # Un resaltado se elige con un clic, pero arrastrando desde él se sigue seleccionando texto.
            return False
        copy = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier) and self.info.copyable
        self._start("move", pos, copy)
        return True

    def _start(self, mode: str, pos: QPointF, copy: bool = False) -> None:
        point = self._page_point(pos)
        self._drag = _Drag(mode, QPointF(pos), point, point, copy)

    def move(self, event: QMouseEvent) -> bool:
        drag = self._drag
        if drag is None:
            return False
        if drag.mode == "click":
            return True  # algo que no se arrastra
        if not drag.moved:
            if (event.position() - drag.press).manhattanLength() < DRAG_THRESHOLD:
                return True
            drag.moved = True
            if self._text_width_drag(drag):
                self._start_text_preview(drag)
            elif drag.mode not in ("start", "end"):
                drag.image = self._render_ghost()
            self._hide_bar()
            self.close_bubble()  # se mueve la nota: lo desplegado no se queda atrás
        drag.current = self._page_point(event.position())
        drag.shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        if drag.scratch is not None:
            self._update_text_preview(drag)
        self.tool.update()
        return True

    def _text_width_drag(self, drag: _Drag) -> bool:
        return self.info is not None and self.info.resize == "width" and drag.mode in ("l", "r", "t", "b")

    def _start_text_preview(self, drag: _Drag) -> None:
        """Al tirar de un asa de un cuadro de texto: el cuadro de verdad se tapa y se ve la copia, con su texto
        colocado de nuevo a cada paso."""
        area = to_rect(self.info.rect).adjusted(-1, -1, 1, 1)
        image = self._cover(area)
        drag.cover = (area, image) if image is not None else None
        try:
            drag.scratch = core_edit.scratch_copy(self.model.doc[self.page], self.info.xref)
        except (BlackPdfError, RuntimeError, ValueError):
            drag.scratch = None

    def _update_text_preview(self, drag: _Drag) -> None:
        frame, _ = self._drag_geometry(drag)
        if drag.preview is not None and drag.preview == frame:
            return
        doc, xref = drag.scratch
        page = doc[0]
        target = pymupdf.Rect(frame.left(), frame.top(), frame.right(), frame.bottom())
        try:
            core_edit.resize(page, xref, target)
            annot = next(a for a in page.annots() if a.xref == xref)
            zoom = self.viewer.scale * self.viewer.viewport().devicePixelRatioF()
            pix = annot.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=True)
        except (BlackPdfError, RuntimeError, ValueError, StopIteration):
            return
        if self.viewer.night_mode:
            night_pixmap(pix)  # como las páginas en modo noche
        drag.image = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGBA8888_Premultiplied).copy()
        drag.preview = frame

    @staticmethod
    def _end_preview(drag: _Drag | None) -> None:
        if drag is not None and drag.scratch is not None:
            drag.scratch[0].close()
            drag.scratch = None

    def release(self, event: QMouseEvent) -> bool:
        drag, self._drag = self._drag, None
        if drag is None:
            return False
        self._end_preview(drag)
        if drag.moved and self.info is not None:
            drag.current = self._page_point(event.position())
            self._finish(drag)
        elif self.is_note():
            self.toggle_bubble()  # un clic en una nota despliega lo que dice; otro lo recoge
        if self.info is not None:
            self._show_bar()
        self.tool.update()
        return True

    def is_note(self) -> bool:
        """La elegida es una nota, es decir, un comentario."""
        return self.info is not None and self.info.kind == "Text"

    def double_click(self, event: QMouseEvent) -> bool:
        found = self.annotation_at(event.position())
        if found is None:
            return False
        if found != self.key:
            self.select(*found)
        if self.info is None:
            return False
        if self.info.kind == "FreeText" and self.info.styles:
            self.edit_text()
            return True
        if self.is_note():
            self.close_bubble()
            self.commentRequested.emit(self.info.xref)  # doble clic: en el panel de comentarios
            return True
        return False  # sobre un resaltado, el doble clic sigue eligiendo la palabra

    # ---------- lo que dice una nota, desplegado ----------
    def toggle_bubble(self) -> None:
        if self.key is None:
            return
        if self._bubble_key == self.key and self._bubble is not None and self._bubble.isVisible():
            self.close_bubble()
        else:
            self._open_bubble(*self.key)

    def _open_bubble(self, page: int, xref: int) -> None:
        from .comments import NoteBubble, find_comment

        if not 0 <= page < self.model.page_count:
            self.close_bubble()
            return
        comment = find_comment(core_comments.page_comments(self.model.doc[page]), xref)
        if comment is None:
            self.close_bubble()
            return
        if self._bubble is None:
            self._bubble = NoteBubble(self.viewer.viewport())
            self._bubble.closed.connect(self.close_bubble)
            self._bubble.panelRequested.connect(self._bubble_to_panel)
        self._bubble.set_comment(comment)
        self._bubble_key = (page, xref)
        self._bubble_rect = to_rect(comment.rect)
        self._place_bubble()

    def close_bubble(self) -> None:
        self._bubble_key = None
        if self._bubble is not None:
            self._bubble.hide()

    def _bubble_to_panel(self) -> None:
        key = self._bubble_key
        self.close_bubble()
        if key is not None:
            self.commentRequested.emit(key[1])

    def _place_bubble(self) -> None:
        """Junto al icono de la nota (a su derecha o, sin sitio, a su izquierda), dentro de la ventana."""
        bubble, key = self._bubble, self._bubble_key
        if bubble is None or key is None:
            return
        icon = self.viewer.page_rect_to_viewport(key[0], self._bubble_rect)
        area = QRectF(self.viewer.viewport().rect())
        if not icon.intersects(area):
            bubble.hide()  # la nota no se ve: lo desplegado tampoco
            return
        bubble.adjustSize()
        panel = bubble.panel_rect()
        top = self.viewer.top_inset + 4 - panel.top()
        right = icon.right() + 8 - panel.left()
        left = icon.left() - 8 - panel.right()
        if right + panel.right() <= area.width() - 4:
            x, y = right, icon.top() - panel.top()
        elif left + panel.left() >= 4:
            x, y = left, icon.top() - panel.top()
        else:
            # Ni a un lado ni al otro (ventana estrecha): debajo de la nota, sin taparla.
            x = min(max(4 - panel.left(), icon.center().x() - panel.center().x()), area.width() - panel.right() - 4)
            y = icon.bottom() + 6 - panel.top()
        y = min(max(y, top), area.height() - panel.bottom() - 4)
        bubble.move(int(x), int(max(y, top)))
        bubble.show()
        bubble.raise_()

    def cancel(self) -> bool:
        """Esc: suelta lo que se arrastra o, si no, la anotación elegida."""
        if self._drag is not None:
            self._end_preview(self._drag)
            self._drag = None
            self._show_bar()
            self.tool.update()
            return True
        if self.info is not None:
            self.clear()
            return True
        return False

    # ---------- arrastrar ----------
    def _drag_geometry(self, drag: _Drag) -> tuple[QRectF, tuple[QPointF, QPointF] | None]:
        info = self.info
        rect = to_rect(info.rect)
        ends = (QPointF(*info.ends[0]), QPointF(*info.ends[1])) if info.ends else None
        bounds = self._page_bounds()
        point = QPointF(min(max(drag.current.x(), bounds.left()), bounds.right()),
                        min(max(drag.current.y(), bounds.top()), bounds.bottom()))
        if drag.mode == "move":
            dx, dy = drag.current.x() - drag.start.x(), drag.current.y() - drag.start.y()
            if drag.shift:
                dx, dy = (dx, 0.0) if abs(dx) >= abs(dy) else (0.0, dy)
            # Que no se salga de la página (si ya era más grande que ella, no se mueve en ese sentido).
            dx = min(max(dx, bounds.left() - rect.left()), bounds.right() - rect.right()) if rect.width() <= bounds.width() else 0.0
            dy = min(max(dy, bounds.top() - rect.top()), bounds.bottom() - rect.bottom()) if rect.height() <= bounds.height() else 0.0
            shift = QPointF(dx, dy)
            return rect.translated(shift), (ends[0] + shift, ends[1] + shift) if ends else None
        if drag.mode in ("start", "end") and ends:
            fixed = ends[1] if drag.mode == "start" else ends[0]
            if drag.shift:
                # De 45 en 45 grados, como al dibujarla.
                vx, vy = point.x() - fixed.x(), point.y() - fixed.y()
                length = math.hypot(vx, vy)
                angle = round(math.atan2(vy, vx) / (math.pi / 4)) * (math.pi / 4)
                point = QPointF(fixed.x() + length * math.cos(angle), fixed.y() + length * math.sin(angle))
            new = (point, fixed) if drag.mode == "start" else (fixed, point)
            return QRectF(new[0], new[1]).normalized(), new
        frame = self._resized(rect, drag.mode, point, info.resize == "ratio" or (drag.shift and len(drag.mode) == 2))
        if info.resize == "width":
            # El alto lo pone el texto, colocado de nuevo en el ancho nuevo: el marco es el que va a quedar.
            target = pymupdf.Rect(frame.left(), frame.top(), frame.right(), frame.bottom())
            try:
                frame = to_rect(core_edit.text_box_resized(self.model.doc[self.page], info.xref, target))
            except BlackPdfError:
                pass
        return frame, None

    def _resized(self, rect: QRectF, mode: str, point: QPointF, keep_ratio: bool) -> QRectF:
        least = core_edit.MIN_SIZE
        left, top, right, bottom = rect.left(), rect.top(), rect.right(), rect.bottom()
        if keep_ratio and len(mode) == 2:
            # Desde la esquina contraria, lo que más haya crecido manda.
            anchor_x = right if "l" in mode else left
            anchor_y = bottom if "t" in mode else top
            sign_x = -1 if "l" in mode else 1
            sign_y = -1 if "t" in mode else 1
            factor = max(abs(point.x() - anchor_x) / max(rect.width(), 1e-6),
                         abs(point.y() - anchor_y) / max(rect.height(), 1e-6))
            factor = max(factor, least / max(min(rect.width(), rect.height()), 1e-6))
            bounds = self._page_bounds()
            room_x = (anchor_x - bounds.left()) if sign_x < 0 else (bounds.right() - anchor_x)
            room_y = (anchor_y - bounds.top()) if sign_y < 0 else (bounds.bottom() - anchor_y)
            factor = min(factor, room_x / max(rect.width(), 1e-6), room_y / max(rect.height(), 1e-6))
            width, height = rect.width() * factor, rect.height() * factor
            x0 = anchor_x - width if sign_x < 0 else anchor_x
            y0 = anchor_y - height if sign_y < 0 else anchor_y
            return QRectF(x0, y0, width, height)
        if "l" in mode:
            left = min(point.x(), right - least)
        if "r" in mode:
            right = max(point.x(), left + least)
        if "t" in mode:
            top = min(point.y(), bottom - least)
        if "b" in mode:
            bottom = max(point.y(), top + least)
        return QRectF(QPointF(left, top), QPointF(right, bottom))

    def _finish(self, drag: _Drag) -> None:
        frame, ends = self._drag_geometry(drag)
        info, page, xref = self.info, self.page, self.info.xref
        if drag.mode == "move":
            dx, dy = frame.left() - info.rect.x0, frame.top() - info.rect.y0
            if abs(dx) < 0.01 and abs(dy) < 0.01:
                return
            if drag.copy:
                new = self._edit(self.tr("Duplicar anotación"),
                                 lambda doc: core_edit.duplicate(doc[page], xref, (dx, dy)))
                if new:
                    self.select(page, new)
            else:
                self._edit(self.tr("Mover anotación"), lambda doc: core_edit.move(doc[page], xref, dx, dy))
        elif drag.mode in ("start", "end"):
            a, b = (pymupdf.Point(p.x(), p.y()) for p in ends)
            self._edit(self.tr("Cambiar la línea"), lambda doc: core_edit.set_line_ends(doc[page], xref, a, b, _relabel))
        else:
            target = pymupdf.Rect(frame.left(), frame.top(), frame.right(), frame.bottom())
            if all(abs(u - v) < 0.01 for u, v in zip(target, info.rect)):
                return
            self._edit(self.tr("Cambiar el tamaño"), lambda doc: core_edit.resize(doc[page], xref, target, _relabel))

    def _render_ghost(self) -> QImage | None:
        """La anotación sola, para verla moverse mientras se arrastra (la de verdad no cambia hasta soltar)."""
        page = self.model.doc[self.page]
        annot = core_annots.find_annot(page, self.info.xref)
        if annot is None:
            return None
        zoom = self.viewer.scale * self.viewer.viewport().devicePixelRatioF()
        largest = max(self.info.rect.width, self.info.rect.height, 1.0)
        zoom = min(zoom, GHOST_MAX_PX / largest)
        try:
            pix = annot.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=True)
        except Exception:
            return None
        if self.viewer.night_mode:
            night_pixmap(pix)  # como las páginas en modo noche
        return QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGBA8888_Premultiplied).copy()

    # ---------- dibujo ----------
    def paint(self, painter: QPainter, page: int) -> None:
        accent = theme.color("accent")
        scale = max(self.viewer.scale, 0.05)
        if self._hover is not None and self._hover[0] == page:
            target = next((t for t in self.targets(page) if t.xref == self._hover[1]), None)
            if target is not None:
                pen = QPen(accent, 1.0, Qt.PenStyle.DashLine)
                pen.setCosmetic(True)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(to_rect(target.rect).adjusted(-1.5 / scale, -1.5 / scale, 1.5 / scale, 1.5 / scale))
        if self.info is None or page != self.page or self._text_editor is not None:
            return  # mientras se reescribe un cuadro de texto, sin marco ni asas: se ve el campo
        info = self.info
        frame, ends = self._geometry()
        drag = self._drag if self._drag is not None and self._drag.moved else None
        if drag is not None:
            if drag.cover is not None:
                painter.drawImage(drag.cover[0], drag.cover[1])
            if drag.image is not None and drag.scratch is not None and drag.preview is not None:
                painter.drawImage(drag.preview, drag.image)  # como va a quedar, sin transparencia
            elif drag.image is not None:
                painter.save()
                painter.setOpacity(0.8)
                painter.drawImage(frame, drag.image)
                painter.restore()
            elif ends is not None:
                color = QColor.fromRgbF(*(info.color or (0, 0, 0)))
                pen = QPen(color, info.width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                painter.setOpacity(0.8)
                painter.drawLine(ends[0], ends[1])
                painter.setOpacity(1.0)
        pen = QPen(accent, 1.25)
        pen.setCosmetic(True)
        if info.resize == "ends" and ends is not None:
            pen.setStyle(Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawLine(ends[0], ends[1])
        else:
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            margin = 1.5 / scale
            painter.drawRect(frame.adjusted(-margin, -margin, margin, margin))
        size = HANDLE_PX / scale
        handle_pen = QPen(accent, 1.25)
        handle_pen.setCosmetic(True)
        painter.setPen(handle_pen)
        painter.setBrush(QColor("#FFFFFF"))
        for name, point in self._handles(frame, ends):
            box = QRectF(point.x() - size / 2, point.y() - size / 2, size, size)
            if name in ("start", "end"):
                painter.drawEllipse(box)
            else:
                painter.drawRoundedRect(box, size * 0.2, size * 0.2)

    # ---------- teclado ----------
    def wants_key(self, event: QKeyEvent) -> bool:
        """Teclas que, con una anotación elegida, son para ella y no para la ventana (Supr, flechas, Ctrl+C...)."""
        if event.matches(QKeySequence.StandardKey.Paste):
            return _clipboard_has_annotation()
        if self.info is None or self._text_editor is not None:
            return False
        key = event.key()
        if key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace, Qt.Key.Key_Escape):
            return self.info.deletable or key == Qt.Key.Key_Escape
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down):
            return self.info.movable and not event.modifiers() & (
                Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            return self.is_note() or (self.info.kind == "FreeText" and bool(self.info.styles))
        if event.matches(QKeySequence.StandardKey.Copy) or event.matches(QKeySequence.StandardKey.Cut):
            return self.info.copyable
        return False

    def key_press(self, event: QKeyEvent) -> bool:
        if not self.wants_key(event):
            return False
        key = event.key()
        if event.matches(QKeySequence.StandardKey.Paste):
            self.paste()
        elif key == Qt.Key.Key_Escape:
            self.cancel()
        elif key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.delete()
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.is_note():
                self.commentRequested.emit(self.info.xref)
            else:
                self.edit_text()
        elif event.matches(QKeySequence.StandardKey.Copy):
            self.copy()
        elif event.matches(QKeySequence.StandardKey.Cut):
            self.cut()
        else:
            step = NUDGE_BIG if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else NUDGE
            dx, dy = {Qt.Key.Key_Left: (-1, 0), Qt.Key.Key_Right: (1, 0), Qt.Key.Key_Up: (0, -1),
                      Qt.Key.Key_Down: (0, 1)}[key]
            # Hacia donde apunta la flecha en la pantalla, aunque la vista esté girada.
            to_page = self.viewer.page_transform(self.page).inverted()[0]
            direction = to_page.map(QPointF(dx, dy)) - to_page.map(QPointF(0, 0))
            length = math.hypot(direction.x(), direction.y()) or 1.0
            self.nudge(round(direction.x() / length) * step, round(direction.y() / length) * step)
        return True

    # ---------- acciones ----------
    def _edit(self, label: str, operation, merge=None):
        return self._edit_page(self.page, label, operation, merge)

    def nudge(self, dx: float, dy: float) -> None:
        info, page = self.info, self.page
        bounds = self._page_bounds()
        dx = min(max(dx, bounds.left() - info.rect.x0), bounds.right() - info.rect.x1)
        dy = min(max(dy, bounds.top() - info.rect.y0), bounds.bottom() - info.rect.y1)
        if abs(dx) < 1e-6 and abs(dy) < 1e-6:
            return
        # Las pulsaciones seguidas se deshacen de una vez; tras una pausa, empieza otra tanda.
        if not self._nudge_timer.isActive():
            self._nudges += 1
        self._nudge_timer.start()
        xref = info.xref
        self._edit(self.tr("Mover anotación"), lambda doc: core_edit.move(doc[page], xref, dx, dy),
                   merge=("nudge", page, xref, self._nudges))

    def restyle(self, **changes) -> None:
        if self.info is None:
            return
        page, xref = self.page, self.info.xref
        # Los pasos de un mismo deslizador (o del mismo color) se deshacen de una vez.
        merge = ("style", page, xref, tuple(sorted(changes)))
        self._edit(self.tr("Cambiar el estilo"), lambda doc: core_edit.restyle(doc[page], xref, **changes), merge=merge)

    def delete(self) -> None:
        if self.info is None or not self.info.deletable:
            return
        page, xref = self.page, self.info.xref
        self.clear()
        self._edit_page(page, self.tr("Borrar anotación"), lambda doc: core_comments.delete_comment(doc[page], xref))

    def _edit_page(self, page: int, label: str, operation, merge=None):
        try:
            return self.model.edit(label, operation, pages=[page], merge=merge)
        except BlackPdfError as error:
            Toast.show_message(self.viewer.window(), user_message(error)[1], kind="warning")
        except (RuntimeError, ValueError):
            # MuPDF con una anotación dañada: el documento ya ha vuelto a como estaba.
            Toast.show_message(self.viewer.window(), self.tr("No se ha podido cambiar la anotación."), kind="warning")
        return None

    def duplicate(self) -> None:
        if self.info is None or not self.info.copyable:
            return
        page, xref = self.page, self.info.xref
        new = self._edit(self.tr("Duplicar anotación"), lambda doc: core_edit.duplicate(doc[page], xref))
        if new:
            self.select(page, new)

    def copy(self) -> bool:
        if self.info is None or not self.info.copyable:
            return False
        try:
            data = core_edit.copy_annotation(self.model.doc[self.page], self.info.xref)
        except BlackPdfError:
            return False
        mime = QMimeData()
        mime.setData(MIME, data)
        QApplication.clipboard().setMimeData(mime)
        return True

    def cut(self) -> None:
        if self.copy():
            self.delete()

    def paste(self) -> None:
        # Donde está el ratón si está sobre una página; si no, en medio de lo que se ve.
        viewport = self.viewer.viewport()
        hit = self.viewer.hit_test(QPointF(viewport.mapFromGlobal(QCursor.pos())))
        if hit is None:
            hit = self.viewer.hit_test(QPointF(viewport.rect().center()))
        self._paste(hit)

    def paste_at(self, page: int, pos: QPointF) -> None:
        """Pega en ``pos`` (de la ventana del visor), como al elegir «Pegar aquí» en el menú."""
        hit = self.viewer.hit_test(pos)
        self._paste(hit if hit is not None and hit.page == page else None)

    def _paste(self, hit) -> None:
        mime = QApplication.clipboard().mimeData()
        if mime is None or not mime.hasFormat(MIME):
            return
        data = bytes(mime.data(MIME))
        page = hit.page if hit is not None else self.viewer.current_page
        at = (hit.point.x(), hit.point.y()) if hit is not None else None
        try:
            new = self.model.edit(self.tr("Pegar anotación"),
                                  lambda doc: core_edit.paste_annotation(doc[page], data, at=at), pages=[page])
        except BlackPdfError as error:
            Toast.show_message(self.viewer.window(), user_message(error)[1], kind="warning")
            return
        except (RuntimeError, ValueError):
            Toast.show_message(self.viewer.window(), self.tr("Lo copiado no se puede pegar aquí."), kind="warning")
            return
        if new:
            self.select(page, new)

    # ---------- texto de un cuadro de texto ----------
    def _cover(self, rect: QRectF) -> QImage | None:
        """La página en `rect` sin la anotación elegida, al zoom de ahora: tapa la de verdad mientras se cambia."""
        zoom = self.viewer.scale * self.viewer.viewport().devicePixelRatioF()
        clip = pymupdf.Rect(rect.left(), rect.top(), rect.right(), rect.bottom())
        try:
            pix = core_edit.render_without(self.model.doc[self.page], self.info.xref, clip, zoom)
        except (RuntimeError, ValueError):
            return None
        if self.viewer.night_mode:
            night_pixmap(pix)  # como las páginas en modo noche
        return QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888).copy()

    def edit_text(self) -> None:
        """Reescribir el cuadro de texto elegido en la página, tal como va a quedar."""
        info = self.info
        if info is None or info.kind != "FreeText" or not info.styles:
            return
        from ..core import annotations as core_annots
        from .text_box_editor import TextBoxEditor

        self._close_text_editor(commit=True)
        start = core_annots.text_anchor(info.rect, info.turn)
        frame = (info.rect * pymupdf.Matrix(info.turn)).normalize()
        area = to_rect(info.rect).adjusted(-1, -1, 1, 1)
        editor = TextBoxEditor(self.viewer, self.page, QPointF(start.x, start.y), turn=info.turn,
                               width=None if info.auto_width else frame.width, font_size=info.font_size or 12,
                               color=info.color, fill=info.fill, border=info.border, opacity=info.opacity,
                               text=info.text, cover=(area, self._cover))
        editor.committed.connect(lambda: self._close_text_editor(commit=True))
        editor.cancelled.connect(lambda: self._close_text_editor(commit=False))
        self._text_editor = (editor, self.page, info.xref)
        self._hide_bar()
        editor.relayout()
        editor.show()
        editor.setFocus(Qt.FocusReason.OtherFocusReason)
        editor.selectAll()
        self.tool.update()

    def finish_editing(self) -> None:
        """Termina de reescribir un cuadro de texto (antes de guardar, por ejemplo)."""
        self._close_text_editor(commit=True)

    def _close_text_editor(self, commit: bool) -> None:
        if self._text_editor is None:
            return
        editor, page, xref = self._text_editor
        self._text_editor = None
        text = editor.text().rstrip()
        editor.dispose()
        self.viewer.setFocus()
        self.tool.update()
        if commit and self.info is not None and xref == self.info.xref:
            before = core_annots.clean_text(self.info.text).rstrip()
            if not text.strip():
                if before.strip():
                    self.delete()  # vaciarlo es quitarlo (se puede deshacer)
                    return
            elif text != before:  # abrirlo y soltarlo sin cambiar nada no cuenta como cambio
                self._edit_page(page, self.tr("Cambiar el texto"),
                                lambda doc: core_edit.set_text(doc[page], xref, text))
        if self.info is not None:
            self._show_bar()

    # ---------- barra de estilo ----------
    @property
    def bar(self) -> AnnotationStyleBar | None:
        return self._bar

    def _show_bar(self) -> None:
        if self.info is None or self._text_editor is not None:
            return
        if self.is_note():
            # Una nota solo se mueve o se abre: su texto y su color se cambian en el panel de comentarios.
            self._hide_bar()
            return
        if self._bar is None:
            self._bar = AnnotationStyleBar(self, self.viewer.viewport())
        self._bar.set_info(self.info)
        self._bar_wanted = True
        self.viewport_changed()

    def _hide_bar(self) -> None:
        self._bar_wanted = False
        if self._bar is not None:
            self._bar.hide()

    def annotation_on_screen(self) -> QRect | None:
        """Dónde se ve la anotación elegida, en coordenadas de pantalla (lo que no deben tapar los desplegables)."""
        if self.info is None or self.page < 0:
            return None
        frame = self.viewer.page_rect_to_viewport(self.page, to_rect(self.info.rect)).toAlignedRect()
        return QRect(self.viewer.viewport().mapToGlobal(frame.topLeft()), frame.size()).adjusted(-4, -4, 4, 4)

    def viewport_changed(self) -> None:
        """Al desplazar o cambiar el zoom: la barra (y el editor de texto) siguen a la anotación."""
        if self._text_editor is not None:
            self._text_editor[0].follow_viewport()
        self._place_bubble()
        bar = self._bar
        if bar is None or not self._bar_wanted or self.info is None:
            return
        frame = self.viewer.page_rect_to_viewport(self.page, to_rect(self.info.rect))
        area = QRectF(self.viewer.viewport().rect())
        if not frame.intersects(area):
            bar.hide()  # la anotación no se ve: la barra tampoco
            return
        bar.adjustSize()
        # Encima de la anotación, centrada; si no cabe (o la tapa la barra de herramientas), debajo.
        x = min(max(frame.center().x() - bar.width() / 2, 4), area.width() - bar.width() - 4)
        y = frame.top() - bar.height() + 4
        if y < self.viewer.top_inset + 4:
            y = min(frame.bottom() - 4, area.height() - bar.height())
        bar.move(QPoint(int(x), int(max(y, 0))))
        bar.show()
        bar.raise_()
        bar.follow_popup()


def _clipboard_has_annotation() -> bool:
    mime = QApplication.clipboard().mimeData()
    return mime is not None and mime.hasFormat(MIME)


class AnnotationStyleBar(FloatingPanel):
    """Barra pequeña sobre la anotación elegida: color, relleno, grosor, opacidad y acciones."""

    def __init__(self, editor: AnnotationEditor, parent: QWidget):
        super().__init__(parent, inner=(4, 3, 4, 3), radius=10.0)
        from .interaction import PRESET_COLORS

        self.editor = editor
        self.setObjectName("AnnotationStyleBar")
        self.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
        layout = QHBoxLayout(self)
        self.apply_margins(layout)
        layout.setSpacing(2)
        self.color = ColorButton("#000000", PRESET_COLORS, self)
        self.color.setToolTip(self.tr("Color"))
        self.color.colorChanged.connect(lambda value: self.editor.restyle(color=_rgb(value)))
        self.fill = ColorButton("", PRESET_COLORS, self, allow_none=True, kind="fill")
        self.fill.setToolTip(self.tr("Relleno"))
        self.fill.colorChanged.connect(lambda value: self.editor.restyle(fill=_rgb(value) if value else None))
        self.border = ColorButton("", PRESET_COLORS, self, allow_none=True, kind="border")
        self.border.setToolTip(self.tr("Recuadro"))
        self.border.colorChanged.connect(lambda value: self.editor.restyle(border=_rgb(value) if value else None))
        self.width_button = IconButton("pen-line", self.tr("Grosor del trazo"), self)
        self.width_button.clicked.connect(self._open_width)
        self.opacity_button = IconButton("blend", self.tr("Opacidad"), self)
        self.opacity_button.clicked.connect(self._open_opacity)
        self.size_button = IconButton("type", self.tr("Tamaño del texto"), self)
        self.size_button.clicked.connect(self._open_font_size)
        self.style_separator = separator(vertical=True)
        self.text_button = IconButton("text-cursor-input", self.tr("Cambiar el texto (Intro)"), self)
        self.text_button.clicked.connect(editor.edit_text)
        self.duplicate_button = IconButton("copy", self.tr("Duplicar (o arrastrar con Ctrl)"), self)
        self.duplicate_button.clicked.connect(editor.duplicate)
        self.delete_button = IconButton("trash-2", self.tr("Borrar (Supr)"), self, role=icons.ROLE_DANGER)
        self.delete_button.clicked.connect(editor.delete)
        for widget in (self.color, self.fill, self.border, self.width_button, self.opacity_button, self.size_button,
                       self.style_separator, self.text_button, self.duplicate_button,
                       self.delete_button):
            layout.addWidget(widget)
        for button in (self.color, self.fill, self.border):
            button.avoid = editor.annotation_on_screen  # sus colores, sin tapar la anotación
        self._info: core_edit.Editable | None = None
        self._open_popup = None

    def set_info(self, info: core_edit.Editable) -> None:
        self._info = info
        styles = info.styles
        self.color.setVisible("color" in styles)
        if "color" in styles:
            self.color.set_color(_hex(info.color) or "#000000")
            self.color.setToolTip(self.tr("Color del texto") if info.kind == "FreeText" else self.tr("Color"))
            self.color.set_kind("text" if info.kind == "FreeText" else "dot")
        self.fill.setVisible("fill" in styles)
        if "fill" in styles:
            self.fill.set_color(_hex(info.fill))
            self.fill.setToolTip(self.tr("Fondo") if info.kind == "FreeText" else self.tr("Relleno"))
        self.border.setVisible("border" in styles)
        if "border" in styles:
            self.border.set_color(_hex(info.border))
        self.width_button.setVisible("width" in styles)
        self.opacity_button.setVisible("opacity" in styles)
        self.size_button.setVisible("font_size" in styles)
        self.style_separator.setVisible(bool(styles))
        self.text_button.setVisible(info.kind == "FreeText" and bool(styles))
        self.duplicate_button.setVisible(info.copyable)
        self.delete_button.setVisible(info.deletable)
        self.adjustSize()

    def _popup(self, button: QWidget, value: float, minimum: float, maximum: float, step: float, suffix: str,
               title: str, apply) -> None:
        from .annotation_bar import WidthPopup

        popup = WidthPopup(value, minimum, maximum, step, suffix, title, self)
        popup.changed.connect(apply)  # a cada paso del deslizador: el cambio se ve mientras se mueve
        self._open_popup = (popup, button)
        popup.destroyed.connect(lambda: setattr(self, "_open_popup", None))
        popup.slider.sliderReleased.connect(self.follow_popup)
        place_popup(popup, button, self.editor.annotation_on_screen())
        popup.show()

    def follow_popup(self) -> None:
        """Si la anotación ha crecido hasta quedar debajo del desplegable abierto, se aparta (no mientras se arrastra
        el deslizador: se movería bajo el ratón)."""
        opened = self._open_popup
        if opened is None:
            return
        popup, button = opened
        try:
            if not popup.isVisible() or popup.slider.isSliderDown():
                return
            avoid = self.editor.annotation_on_screen()
            if avoid is not None and popup.frameGeometry().intersects(avoid):
                place_popup(popup, button, avoid)
        except RuntimeError:  # ya cerrado
            self._open_popup = None

    def _open_width(self) -> None:
        if self._info is not None:
            self._popup(self.width_button, self._info.width, 0.5, 16, 0.5, "pt", self.tr("Grosor del trazo"),
                        lambda value: self.editor.restyle(width=value))

    def _open_opacity(self) -> None:
        if self._info is not None:
            self._popup(self.opacity_button, round(self._info.opacity * 100), 10, 100, 5, "%", self.tr("Opacidad"),
                        lambda value: self.editor.restyle(opacity=value / 100))

    def _open_font_size(self) -> None:
        if self._info is not None:
            self._popup(self.size_button, self._info.font_size or 12, 6, 72, 1, "pt", self.tr("Tamaño del texto"),
                        lambda value: self.editor.restyle(font_size=value))
