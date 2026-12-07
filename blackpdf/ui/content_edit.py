"""Editar el texto y las imágenes del propio PDF sobre la página, como «Editar PDF» de Acrobat.

Con la herramienta activa, cada texto y cada imagen de la página lleva un marco fino. Un clic en un texto lo
abre para escribir ahí mismo, tal como va a quedar; arrastrándolo se mueve. Un clic en una imagen la elige: se
arrastra para moverla y se tira de sus asas para cambiarle el tamaño (las esquinas guardan la proporción; con
Mayús, no). Encima de lo elegido, una barra pequeña: color, tamaño, negrita y cursiva para el texto; cambiar,
girar y guardar para la imagen; y borrar. Supr borra, las flechas desplazan e Intro abre el texto.

El texto NO se escribe en un campo de Qt: Qt no sabe pintar las fuentes incrustadas en un PDF (subconjuntos sin
tabla de caracteres, y con el nombre de las del sistema). Lo compone `core.content_edit` y lo pinta MuPDF sobre
una copia de la página (`TextPreview`): lo que se ve al escribir es, píxel a píxel, lo que se guardará. Aquí solo
se llevan el cursor, la selección y el teclado.

Todo en coordenadas visibles de la página; cada cambio pasa por `PdfDocument.edit` (se deshace con Ctrl+Z).
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

import pymupdf
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QImage, QInputMethodEvent, QKeyEvent, QKeySequence, QMouseEvent, QPainter, QPen, QTransform
from PySide6.QtWidgets import QApplication, QFileDialog, QHBoxLayout, QWidget

from ..core import content_edit as core_text
from ..core import content_images as core_images
from ..core.errors import BlackPdfError
from . import icons, theme
from .annotation_bar import OPTIONS_SPACE
from .errors import log, user_message
from .interaction import DRAG_THRESHOLD, PRESET_COLORS, ViewerTool
from .render import PageRenderer, night_pixmap
from .settings import settings
from .text_box_editor import KEEP_EDITING, TextBoxActions, keeps_editing
from .viewer import to_rect
from .widgets import ColorButton, FloatingPanel, IconButton, Toast, place_popup, separator

HANDLE_PX = 8.0
"""Lado de las asas en pantalla."""
NUDGE, NUDGE_BIG = 1.0, 10.0
"""Puntos que se desplaza con las flechas (y con Mayús)."""
PAD = 4.0
"""Margen, en puntos, de lo que se pinta alrededor del texto que se escribe."""
MAX_PX = 4096
"""Lado máximo de una imagen pintada aquí (con mucho zoom no hace falta más nitidez)."""
TYPING_SECONDS = 1.0
"""Lo tecleado sin pausas más largas que esto se deshace de una vez."""
MAX_UNDO = 200
TAB = "    "
IMAGE_FILTER = "*.png *.jpg *.jpeg *.bmp *.gif *.tif *.tiff"


def _hex(color) -> str:
    return QColor.fromRgbF(*[min(max(float(v), 0.0), 1.0) for v in color[:3]]).name()


def _rgb(value: str) -> tuple[float, float, float]:
    color = QColor(value)
    return color.redF(), color.greenF(), color.blueF()


def _image(pixmap: pymupdf.Pixmap, night: bool) -> QImage:
    if night:
        night_pixmap(pixmap)  # como las páginas en modo noche
    return QImage(pixmap.samples, pixmap.width, pixmap.height, pixmap.stride, QImage.Format.Format_RGB888).copy()


def _tr(text: str) -> str:
    return QCoreApplication.translate("ContentEdit", text)


def reason_text(reason: str) -> str:
    """Por qué no se puede tocar un texto o una imagen, dicho al usuario."""
    return {
        "rotated": _tr("Este texto está girado: por ahora solo se edita el texto que se lee en horizontal."),
        "hidden": _tr("Este texto es invisible (el de un documento escaneado): lo que se ve es una imagen."),
        "type3": _tr("Este texto usa una fuente dibujada a mano por el programa que hizo el PDF y no se puede reescribir."),
        "font": _tr("No se ha podido leer la fuente de este texto, así que no se puede reescribir."),
        "layer": _tr("Este texto está en una capa del documento y no se puede editar sin sacarlo de ella."),
        "overprint": _tr("Este texto está pintado dos veces para hacerlo más grueso y no se puede reescribir igual."),
        "stroke": _tr("Este texto está dibujado solo con su contorno y no se puede reescribir igual."),
        "encoding": _tr("El PDF no dice qué letras son estas: se puede mover y borrar, pero no reescribir."),
        "form": _tr("Esta imagen forma parte de un grupo del documento y no se puede tocar por separado."),
        "inline": _tr("Esta imagen está escrita dentro de la propia página y no se puede tocar por separado."),
    }.get(reason, _tr("Esto no se puede editar."))


# ======================================================================
# Escribir el texto en la página
# ======================================================================
class ContentTextEditor(QWidget):
    """El texto que se está cambiando, pintado como va a quedar, con su cursor y su selección."""

    committed = Signal()
    cancelled = Signal()
    changed = Signal()

    def __init__(self, viewer, page: int, item: core_text.TextItem, preview: core_text.TextPreview):
        super().__init__(viewer.viewport())
        self.viewer = viewer
        self.page = page
        self.item = item
        self.preview = preview
        self.text = preview.text
        self.attrs = list(preview.attrs)
        self.styles = preview.styles
        self._original = (self.text, tuple(self.attrs), self.styles)
        self.caret = len(self.text)
        self.anchor = self.caret
        self.layout: core_text.Layout = preview.layout()
        self._undo: list[tuple[str, tuple[int, ...], int]] = [(self.text, tuple(self.attrs), self.caret)]
        self._redo: list[tuple[str, tuple[int, ...], int]] = []
        self._typed_at = 0.0
        self._wanted_x: float | None = None
        """Columna que se quiere conservar al subir y bajar de línea."""
        self._clip = QRectF()
        self._picture: QImage | None = None
        self._picture_box = (0, 0, 0.0)
        """Dónde va la imagen: su esquina en píxeles desde el origen de la página, y el zoom con que está hecha."""
        self._exact = False
        """La imagen está hecha al mismo zoom que las teselas del visor: se pinta píxel sobre píxel."""
        self._scale = 0.0
        self._night: bool | None = None
        self._caret_on = True
        self._selecting = False
        self._preedit = ""
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.IBeamCursor)
        self.action_bar = TextBoxActions(viewer.viewport())
        self.action_bar.done.clicked.connect(self.committed)
        self.action_bar.cancel.clicked.connect(self.cancelled)
        self.action_bar.hide()
        self._blink = QTimer(self)
        self._blink.setInterval(530)
        self._blink.timeout.connect(self._toggle_caret)
        self.relayout()

    # ---------- estado ----------
    @property
    def modified(self) -> bool:
        return (self.text, tuple(self.attrs), self.styles) != self._original

    def selection(self) -> tuple[int, int]:
        return min(self.caret, self.anchor), max(self.caret, self.anchor)

    def selected_text(self) -> str:
        start, end = self.selection()
        return self.text[start:end]

    def set_styles(self, styles) -> None:
        """Otro tamaño, color o estilo mientras se escribe: se ve al momento."""
        self.styles = tuple(styles)
        self.relayout()
        self.changed.emit()

    # ---------- componer y pintar ----------
    def relayout(self) -> None:
        """Vuelve a componer el texto, a pintarlo como va a quedar y a poner el campo encima de su sitio."""
        try:
            self.layout = self.preview.layout(self.text, tuple(self.attrs), self.styles)
        except BlackPdfError:
            pass  # se queda como estaba; al terminar se avisará
        self._render()

    def follow_viewport(self) -> None:
        """Al desplazar o cambiar el zoom."""
        if abs(self.viewer.scale - self._scale) > 1e-9 or self._night != self.viewer.night_mode:
            self._render()
        else:
            self._place()

    def _render(self) -> None:
        viewer = self.viewer
        size = viewer.model.page_size(self.page)
        area = to_rect(self.layout.rect).united(to_rect(self.item.rect)).adjusted(-PAD, -PAD, PAD, PAD)
        self._clip = area.intersected(QRectF(0, 0, size.width(), size.height()))
        self._scale = viewer.scale
        self._night = viewer.night_mode
        # Al mismo zoom que las teselas de la página y desde su mismo origen: los píxeles coinciden con los del
        # visor, y al abrir el campo el texto no se mueve ni se emborrona.
        zoom = PageRenderer.scale_key(viewer.scale * viewer.viewport().devicePixelRatioF()) / 1000.0
        limit = MAX_PX / max(self._clip.width(), self._clip.height(), 1.0)
        self._exact = zoom <= limit
        zoom = min(zoom, limit)
        clip = pymupdf.Rect(self._clip.left(), self._clip.top(), self._clip.right(), self._clip.bottom())
        try:
            pixmap = self.preview.pixmap(self.layout, clip, zoom)
            self._picture_box = (pixmap.x, pixmap.y, zoom)
            self._picture = _image(pixmap, viewer.night_mode)
        except (BlackPdfError, RuntimeError, ValueError):
            self._picture = None
        self._place()
        self.update()

    def _place(self) -> None:
        viewer = self.viewer
        geometry = viewer.page_rect_to_viewport(self.page, self._clip).toAlignedRect()
        if self.geometry() != geometry:
            self.setGeometry(geometry)
        self.raise_()
        self.action_bar.place_beside(viewer.page_rect_to_viewport(self.page, to_rect(self.layout.rect)))

    def _to_page(self) -> QTransform:
        """De puntos de la página a píxeles del campo."""
        origin = self.geometry().topLeft()
        return self.viewer.page_transform(self.page) * QTransform.fromTranslate(-origin.x(), -origin.y())

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if self._picture is not None:
            left, top, zoom = self._picture_box
            picture = self._picture
            if self._exact and self.viewer.view_rotation == 0:
                # Como las teselas del visor: desde el origen de la página, ajustado a píxeles del dispositivo.
                dpr = self.viewer.viewport().devicePixelRatioF()
                page = self.viewer.page_rect(self.page)
                origin = self.geometry().topLeft()
                x = round(page.x() * dpr) / dpr + left / dpr - origin.x()
                y = round(page.y() * dpr) / dpr + top / dpr - origin.y()
                painter.drawImage(QRectF(x, y, picture.width() / dpr, picture.height() / dpr), picture)
            else:
                painter.setTransform(self._to_page())
                painter.drawImage(QRectF(left / zoom, top / zoom, picture.width() / zoom, picture.height() / zoom),
                                  picture)
        painter.setTransform(self._to_page())
        accent = theme.color("accent")
        scale = max(self.viewer.scale, 0.05)
        start, end = self.selection()
        if start != end:
            fill = QColor(accent)
            fill.setAlphaF(0.28)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            for line in self.layout.lines:
                a, b = max(start, line.start), min(end, line.end)
                if a > b or (a == b and not (start <= line.end < end)):
                    continue
                left = line.stops[a - line.start]
                right = line.stops[b - line.start]
                if end > line.end:  # la selección sigue en la línea de abajo: hasta el final y un poco más
                    right = max(right, line.stops[-1]) + 0.25 * (line.bottom - line.top)
                painter.drawRect(QRectF(QPointF(left, line.top), QPointF(right, line.bottom)))
        outline = QPen(accent, 1.0, Qt.PenStyle.DashLine)
        outline.setCosmetic(True)
        painter.setPen(outline)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        margin = 1.5 / scale
        painter.drawRect(to_rect(self.layout.rect).adjusted(-margin, -margin, margin, margin))
        if self._caret_on and self.hasFocus() and start == end:
            x, top, bottom = self.layout.caret(self.caret)
            caret = QPen(accent, 1.5)
            caret.setCosmetic(True)
            painter.setPen(caret)
            painter.drawLine(QPointF(x, top), QPointF(x, bottom))
        painter.end()

    def _toggle_caret(self) -> None:
        self._caret_on = not self._caret_on
        self.update()

    def _show_caret(self) -> None:
        self._caret_on = True
        self._blink.start()
        self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.action_bar.show()
        self._place()
        self._blink.start()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self.action_bar.hide()
        self._blink.stop()

    def dispose(self) -> None:
        """Lo quita (con sus botones de terminar y cancelar) sin avisar de nada más."""
        self.blockSignals(True)
        self.action_bar.done.blockSignals(True)
        self.action_bar.cancel.blockSignals(True)
        self._blink.stop()
        self.hide()
        self.action_bar.deleteLater()
        self.deleteLater()
        self.preview.close()

    # ---------- cambiar el texto ----------
    def _remember(self, typing: bool = False) -> None:
        state = (self.text, tuple(self.attrs), self.caret)
        if state[:2] == self._undo[-1][:2]:
            return
        now = time.monotonic()
        if typing and now - self._typed_at < TYPING_SECONDS and len(self._undo) > 1:
            self._undo[-1] = state  # lo tecleado seguido, un solo paso
        else:
            self._undo.append(state)
            del self._undo[:-MAX_UNDO]
        self._typed_at = now if typing else 0.0
        self._redo.clear()

    def _step(self, back: bool) -> None:
        source, target = (self._undo, self._redo) if back else (self._redo, self._undo)
        if back and len(source) < 2 or not back and not source:
            return
        target.append(source.pop())
        self.text, attrs, self.caret = self._undo[-1]
        self.attrs = list(attrs)
        self.anchor = self.caret
        self._typed_at = 0.0
        self._after_change()

    def _after_change(self) -> None:
        self._wanted_x = None
        self.relayout()
        self._show_caret()
        self.changed.emit()

    def replace_selection(self, new: str, typing: bool = False) -> None:
        """Pone `new` en lugar de lo elegido (o donde está el cursor)."""
        new = "".join(char for char in new.replace("\r\n", "\n").replace("\r", "\n").replace("\t", TAB)
                      if char == "\n" or (char.isprintable() or char == " "))
        start, end = self.selection()
        if not new and start == end:
            return
        if start > 0:
            style = self.attrs[start - 1]
        elif self.attrs:
            style = self.attrs[min(end, len(self.attrs) - 1)]
        else:
            style = 0
        self.text = self.text[:start] + new + self.text[end:]
        self.attrs[start:end] = [style] * len(new)
        self.caret = self.anchor = start + len(new)
        self._remember(typing)
        self._after_change()

    def select_all(self) -> None:
        self.anchor, self.caret = 0, len(self.text)
        self._show_caret()

    def _word_bounds(self, position: int) -> tuple[int, int]:
        start = end = min(max(position, 0), len(self.text))
        while start > 0 and not self.text[start - 1].isspace():
            start -= 1
        while end < len(self.text) and not self.text[end].isspace():
            end += 1
        return start, end

    def _word_step(self, forward: bool) -> int:
        position = self.caret
        if forward:
            while position < len(self.text) and self.text[position].isspace():
                position += 1
            while position < len(self.text) and not self.text[position].isspace():
                position += 1
        else:
            while position > 0 and self.text[position - 1].isspace():
                position -= 1
            while position > 0 and not self.text[position - 1].isspace():
                position -= 1
        return position

    def _move(self, position: int, select: bool, keep_x: bool = False) -> None:
        self.caret = min(max(position, 0), len(self.text))
        if not select:
            self.anchor = self.caret
        if not keep_x:
            self._wanted_x = None
        self._typed_at = 0.0
        self._show_caret()

    def _vertical(self, step: int, select: bool) -> None:
        layout = self.layout
        number = layout.line_at(self.caret)
        if self._wanted_x is None:
            self._wanted_x = layout.caret(self.caret)[0]
        target = number + step
        if target < 0:
            self._move(0, select)
        elif target >= len(layout.lines):
            self._move(len(self.text), select)
        else:
            line = layout.lines[target]
            self._move(layout.position_at(self._wanted_x, (line.top + line.bottom) / 2), select, keep_x=True)

    # ---------- teclado ----------
    def event(self, event) -> bool:
        if event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            self.keyPressEvent(event)  # Qt usaría el tabulador para pasar a otro control (y eso cerraría el campo)
            return True
        if event.type() == QEvent.Type.ShortcutOverride:
            # Lo que se teclea es para el texto, no para los atajos de la ventana (una «V» no cambia de herramienta).
            key, modifiers = event.key(), event.modifiers()
            plain = not modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
            if (plain and (event.text() or key in (
                    Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End,
                    Qt.Key.Key_Delete, Qt.Key.Key_Backspace, Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Tab))) \
                    or key == Qt.Key.Key_Escape or any(event.matches(k) for k in (
                        QKeySequence.StandardKey.Undo, QKeySequence.StandardKey.Redo, QKeySequence.StandardKey.Copy,
                        QKeySequence.StandardKey.Cut, QKeySequence.StandardKey.Paste, QKeySequence.StandardKey.SelectAll)) \
                    or key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Home, Qt.Key.Key_End, Qt.Key.Key_Delete,
                               Qt.Key.Key_Backspace, Qt.Key.Key_Return, Qt.Key.Key_Enter):
                event.accept()
                return True
        return super().event(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key, modifiers = event.key(), event.modifiers()
        control = bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        shift = bool(modifiers & Qt.KeyboardModifier.ShiftModifier)
        if event.matches(QKeySequence.StandardKey.Undo):
            self._step(back=True)
        elif event.matches(QKeySequence.StandardKey.Redo):
            self._step(back=False)
        elif event.matches(QKeySequence.StandardKey.SelectAll):
            self.select_all()
        elif event.matches(QKeySequence.StandardKey.Copy):
            self.copy()
        elif event.matches(QKeySequence.StandardKey.Cut):
            if self.copy():
                self.replace_selection("")
        elif event.matches(QKeySequence.StandardKey.Paste):
            self.replace_selection(QApplication.clipboard().text())
        elif key == Qt.Key.Key_Escape:
            self.cancelled.emit()
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if control:
                self.committed.emit()
            else:
                self.replace_selection("\n")
        elif key == Qt.Key.Key_Left:
            start, _end = self.selection()
            collapse = not shift and not control and self.caret != self.anchor
            self._move(start if collapse else self._word_step(False) if control else self.caret - 1, shift)
        elif key == Qt.Key.Key_Right:
            _start, end = self.selection()
            collapse = not shift and not control and self.caret != self.anchor
            self._move(end if collapse else self._word_step(True) if control else self.caret + 1, shift)
        elif key == Qt.Key.Key_Up:
            self._vertical(-1, shift)
        elif key == Qt.Key.Key_Down:
            self._vertical(1, shift)
        elif key == Qt.Key.Key_Home:
            self._move(0 if control else self.layout.lines[self.layout.line_at(self.caret)].start, shift)
        elif key == Qt.Key.Key_End:
            self._move(len(self.text) if control else self.layout.lines[self.layout.line_at(self.caret)].end, shift)
        elif key in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete):
            if self.caret == self.anchor:
                back = key == Qt.Key.Key_Backspace
                self.anchor = (self._word_step(not back) if control else self.caret + (-1 if back else 1))
                self.anchor = min(max(self.anchor, 0), len(self.text))
            self.replace_selection("", typing=True)
        elif key == Qt.Key.Key_Tab and not control:
            self.replace_selection(TAB, typing=True)
        elif key == Qt.Key.Key_Backtab:
            pass
        else:
            text = event.text()
            alt_gr = control and bool(modifiers & Qt.KeyboardModifier.AltModifier)
            if text and text.isprintable() and (not control or alt_gr):
                self.replace_selection(text, typing=True)
            else:
                super().keyPressEvent(event)

    def copy(self) -> bool:
        text = self.selected_text()
        if text:
            QApplication.clipboard().setText(text)
        return bool(text)

    def inputMethodEvent(self, event: QInputMethodEvent) -> None:
        # Lo que llega ya compuesto (una tilde con tecla muerta, un método de entrada).
        if event.commitString():
            self.replace_selection(event.commitString(), typing=True)
        event.accept()

    def inputMethodQuery(self, query):
        if query == Qt.InputMethodQuery.ImEnabled:
            return True
        if query == Qt.InputMethodQuery.ImCursorRectangle:
            x, top, bottom = self.layout.caret(self.caret)
            return self._to_page().mapRect(QRectF(x, top, 1, bottom - top)).toAlignedRect()
        if query == Qt.InputMethodQuery.ImSurroundingText:
            return self.text
        if query == Qt.InputMethodQuery.ImCursorPosition:
            return self.caret
        return super().inputMethodQuery(query)

    # ---------- ratón ----------
    def position_at(self, pos: QPointF) -> int:
        """El hueco entre letras bajo `pos` (del campo)."""
        inverse, _ok = self._to_page().inverted()
        point = inverse.map(QPointF(pos))
        return self.layout.position_at(point.x(), point.y())

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self._selecting = True
        self._move(self.position_at(event.position()), bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier))

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._selecting:
            self._move(self.position_at(event.position()), True)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._selecting = False

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        self.anchor, self.caret = self._word_bounds(self.position_at(event.position()))
        self._selecting = False
        self._show_caret()

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        self.update()
        if event.reason() in (Qt.FocusReason.PopupFocusReason, Qt.FocusReason.ActiveWindowFocusReason):
            return  # un desplegable u otra ventana: al volver se sigue escribiendo
        if keeps_editing(QApplication.focusWidget()):
            return
        self.committed.emit()

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        self._show_caret()


# ======================================================================
# La barra sobre lo elegido
# ======================================================================
class ContentStyleBar(FloatingPanel):
    """Barra pequeña sobre el texto o la imagen elegidos."""

    def __init__(self, tool: "ContentEditTool", parent: QWidget):
        super().__init__(parent, inner=(4, 3, 4, 3), radius=10.0)
        self.tool = tool
        self.setObjectName("ContentStyleBar")
        self.setProperty(KEEP_EDITING, True)  # se cambia el estilo sin dejar de escribir
        self.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
        layout = QHBoxLayout(self)
        self.apply_margins(layout)
        layout.setSpacing(2)
        self.color = ColorButton("#000000", PRESET_COLORS, self, kind="text")
        self.color.setToolTip(self.tr("Color del texto"))
        self.color.colorChanged.connect(lambda value: tool.restyle(color=_rgb(value)))
        self.color.avoid = tool.selection_on_screen
        self.size_button = IconButton("type", self.tr("Tamaño del texto"), self)
        self.size_button.clicked.connect(self._open_size)
        self.bold = IconButton("bold", self.tr("Negrita"), self, checkable=True)
        self.bold.clicked.connect(lambda checked: tool.restyle(bold=bool(checked)))
        self.italic = IconButton("italic", self.tr("Cursiva"), self, checkable=True)
        self.italic.clicked.connect(lambda checked: tool.restyle(italic=bool(checked)))
        self.text_separator = separator(vertical=True)
        self.edit_button = IconButton("text-cursor-input", self.tr("Cambiar el texto (Intro)"), self)
        self.edit_button.clicked.connect(lambda: tool.edit_text())
        self.replace_button = IconButton("image-plus", self.tr("Cambiar por otra imagen..."), self)
        self.replace_button.clicked.connect(lambda: tool.replace_image())
        self.rotate_button = IconButton("rotate-cw", self.tr("Girar 90°"), self)
        self.rotate_button.clicked.connect(lambda: tool.rotate_image())
        self.save_button = IconButton("image-down", self.tr("Guardar imagen como..."), self)
        self.save_button.clicked.connect(lambda: tool.save_image())
        self.delete_button = IconButton("trash-2", self.tr("Borrar (Supr)"), self, role=icons.ROLE_DANGER)
        self.delete_button.clicked.connect(lambda: tool.delete())
        self._text_widgets = (self.color, self.size_button, self.bold, self.italic, self.text_separator,
                              self.edit_button)
        self._image_widgets = (self.replace_button, self.rotate_button, self.save_button)
        for widget in (*self._text_widgets, *self._image_widgets, self.delete_button):
            widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # pulsarlos no saca el foco del texto que se escribe
            layout.addWidget(widget)
        self._size = 12.0
        self._popup = None

    def show_text(self, style: core_text.TextStyle, styles, editing: bool, editable: bool) -> None:
        for widget in self._text_widgets:
            widget.setVisible(editable)
        for widget in self._image_widgets:
            widget.hide()
        self.edit_button.setVisible(editable and not editing)
        self.color.set_color(_hex(style.color))
        self.bold.setChecked(all(s.bold for s in styles))
        self.italic.setChecked(all(s.italic for s in styles))
        self._size = style.size
        self.size_button.setToolTip(self.tr("Tamaño del texto: {0} pt").format(f"{style.size:g}"))
        self.adjustSize()

    def show_image(self) -> None:
        for widget in self._text_widgets:
            widget.hide()
        for widget in self._image_widgets:
            widget.show()
        self.adjustSize()

    def _open_size(self) -> None:
        from .annotation_bar import WidthPopup

        popup = WidthPopup(round(self._size * 2) / 2, 4, 96, 0.5, "pt", self.tr("Tamaño del texto"), self)
        popup.setProperty(KEEP_EDITING, True)
        popup.changed.connect(lambda value: self.tool.restyle(size=value))
        self._popup = popup
        popup.destroyed.connect(lambda: setattr(self, "_popup", None))
        place_popup(popup, self.size_button, self.tool.selection_on_screen())
        popup.show()


# ======================================================================
# La herramienta
# ======================================================================
@dataclass
class _Drag:
    mode: str
    """«move» o un asa («tl», «t», «br»...)."""
    press: QPointF
    start: QPointF
    current: QPointF
    moved: bool = False
    shift: bool = False
    ghost: QImage | None = None


class ContentEditTool(ViewerTool):
    """Elige, mueve y cambia los textos y las imágenes del contenido de la página."""

    name = "content"

    def __init__(self, viewer):
        super().__init__(viewer)
        self.page = -1
        self.item: core_text.TextItem | core_images.ImageItem | None = None
        self._items: dict[int, tuple[list, list]] = {}
        self._hover: tuple[int, object] | None = None
        self._drag: _Drag | None = None
        self._editor: ContentTextEditor | None = None
        self._bar: ContentStyleBar | None = None
        self._told: set[str] = set()
        self._nudge_timer = QTimer(self)
        self._nudge_timer.setSingleShot(True)
        self._nudge_timer.setInterval(600)
        self._nudges = 0
        viewer.model.changed.connect(self._model_changed)
        viewer.model.aboutToReplace.connect(self._forget)

    # ---------- qué hay ----------
    @property
    def text_editor(self) -> ContentTextEditor | None:
        """El campo abierto. No se llama «editor»: así llama la pestaña al que edita anotaciones con la flecha."""
        return self._editor

    @property
    def bar(self) -> ContentStyleBar | None:
        return self._bar

    @property
    def busy(self) -> bool:
        """Hay algo elegido o a medias: Esc lo suelta antes de dejar la herramienta."""
        return self.item is not None or self._editor is not None or self._drag is not None

    @property
    def is_text(self) -> bool:
        return isinstance(self.item, core_text.TextItem)

    def items(self, page: int) -> tuple[list, list]:
        """(textos, imágenes) de la página."""
        found = self._items.get(page)
        if found is None:
            texts: list = []
            images: list = []
            if 0 <= page < self.model.page_count:
                pdf_page = self.model.doc[page]
                try:
                    texts = core_text.text_items(pdf_page)
                except Exception:  # una página dañada: sin textos que editar
                    texts = []
                try:
                    images = core_images.image_items(pdf_page)
                except Exception:
                    images = []
            found = self._items[page] = (texts, images)
        return found

    def _forget(self) -> None:
        self._items.clear()
        self._hover = None

    def item_at(self, pos: QPointF) -> tuple[int, object] | None:
        """(página, texto o imagen) bajo `pos` (de la ventana del visor). El texto va por delante de la imagen."""
        hit = self.viewer.hit_test(pos)
        if hit is None:
            return None
        texts, images = self.items(hit.page)
        point = (hit.point.x(), hit.point.y())
        tolerance = 2.0 / max(self.viewer.scale, 0.05)
        found = core_text.text_item_at(texts, point, tolerance) or core_images.image_item_at(images, point, tolerance)
        return (hit.page, found) if found is not None else None

    @staticmethod
    def _usable(item) -> bool:
        return item.movable if isinstance(item, core_text.TextItem) else item.editable

    # ---------- elegir ----------
    def select(self, page: int, item) -> None:
        self.page, self.item = page, item
        self.viewer.clear_selection()
        self._show_bar()
        self.update()

    def clear(self) -> None:
        self._drag = None
        if self.item is None:
            return
        self.page, self.item = -1, None
        self._hide_bar()
        self.update()

    def activate(self) -> None:
        self.viewer.clear_selection()
        if not settings().hint_seen("content"):
            Toast.show_message(self.viewer.window(), self.tr(
                "Haz clic en un texto para cambiarlo o arrástralo para moverlo. Las imágenes se mueven y se estiran "
                "por sus asas."), duration=7000)

    def deactivate(self) -> None:
        self._close_editor(commit=True, force=True)
        self.clear()
        self._hover = None
        self.viewer.viewport().setToolTip("")
        self.update()

    def cancel(self) -> None:
        """Esc: deja de escribir sin guardar; si no, suelta lo que se arrastra; si no, lo elegido."""
        if self._editor is not None:
            self._close_editor(commit=False)
        elif self._drag is not None:
            self._drag = None
            self._show_bar()
            self.update()
        else:
            self.clear()

    def finish_editing(self) -> None:
        self._close_editor(commit=True)

    def _model_changed(self, pages) -> None:
        if pages is None:
            self._items.clear()
        else:
            for page in pages:
                self._items.pop(page, None)
        self._hover = None
        if self._editor is not None and (pages is None or self._editor.page in pages):
            self._close_editor(commit=False)  # la página ha cambiado por debajo: lo escrito ya no casa
        if self.item is not None:
            if self.page >= self.model.page_count:
                self.clear()
            else:
                self._select_near(self.page, self.is_text, self.item.rect, same_as=self.item)
        self.update()

    def _select_near(self, page: int, is_text: bool, rect: pymupdf.Rect, same_as=None) -> None:
        """Deja elegido lo que ahora ocupa (más o menos) `rect`; si ahí no hay nada (al deshacer un movimiento),
        lo que sea igual que `same_as`."""
        if not 0 <= page < self.model.page_count:
            self.clear()
            return
        candidates = self.items(page)[0 if is_text else 1]
        best, distance = None, float("inf")
        for candidate in candidates:
            # Empieza en el mismo sitio (al deshacer puede haber cambiado de ancho o de alto); entre varios,
            # el que más se parezca.
            if max(abs(candidate.rect.x0 - rect.x0), abs(candidate.rect.y0 - rect.y0)) > 6.0:
                continue
            delta = abs(candidate.rect.x1 - rect.x1) + abs(candidate.rect.y1 - rect.y1)
            if delta < distance and self._usable(candidate):
                best, distance = candidate, delta
        if best is None and same_as is not None:
            if is_text:
                twins = [c for c in candidates if c.text == same_as.text and self._usable(c)]
            else:
                twins = [c for c in candidates if (c.index, c.name) == (same_as.index, same_as.name) and c.editable]
            if twins:
                best = min(twins, key=lambda c: abs(c.rect.x0 - rect.x0) + abs(c.rect.y0 - rect.y0))
        if best is None:
            self.clear()
        else:
            self.select(page, best)

    # ---------- geometría ----------
    def _page_point(self, pos: QPointF) -> QPointF:
        return self.viewer.page_transform(self.page).inverted()[0].map(QPointF(pos))

    def _bounds(self) -> QRectF:
        size = self.model.page_size(self.page)
        return QRectF(0, 0, size.width(), size.height())

    def _frame(self) -> QRectF:
        """El recuadro de lo elegido o, mientras se arrastra, el que va a quedar."""
        rect = to_rect(self.item.rect)
        drag = self._drag
        if drag is None or not drag.moved:
            return rect
        bounds = self._bounds()
        if drag.mode == "move":
            dx, dy = drag.current.x() - drag.start.x(), drag.current.y() - drag.start.y()
            if drag.shift:
                dx, dy = (dx, 0.0) if abs(dx) >= abs(dy) else (0.0, dy)
            if rect.width() <= bounds.width():
                dx = min(max(dx, bounds.left() - rect.left()), bounds.right() - rect.right())
            if rect.height() <= bounds.height():
                dy = min(max(dy, bounds.top() - rect.top()), bounds.bottom() - rect.bottom())
            return rect.translated(dx, dy)
        point = QPointF(min(max(drag.current.x(), bounds.left()), bounds.right()),
                        min(max(drag.current.y(), bounds.top()), bounds.bottom()))
        return self._resized(rect, drag.mode, point, keep_ratio=len(drag.mode) == 2 and not drag.shift)

    def _resized(self, rect: QRectF, mode: str, point: QPointF, keep_ratio: bool) -> QRectF:
        least = core_images.MIN_SIDE
        left, top, right, bottom = rect.left(), rect.top(), rect.right(), rect.bottom()
        if keep_ratio:
            # Desde la esquina contraria; manda lo que más haya crecido.
            anchor_x = right if "l" in mode else left
            anchor_y = bottom if "t" in mode else top
            factor = max(abs(point.x() - anchor_x) / max(rect.width(), 1e-6),
                         abs(point.y() - anchor_y) / max(rect.height(), 1e-6))
            factor = max(factor, least / max(min(rect.width(), rect.height()), 1e-6))
            bounds = self._bounds()
            room_x = (anchor_x - bounds.left()) if "l" in mode else (bounds.right() - anchor_x)
            room_y = (anchor_y - bounds.top()) if "t" in mode else (bounds.bottom() - anchor_y)
            factor = min(factor, room_x / max(rect.width(), 1e-6), room_y / max(rect.height(), 1e-6))
            width, height = rect.width() * factor, rect.height() * factor
            return QRectF(anchor_x - width if "l" in mode else anchor_x, anchor_y - height if "t" in mode else anchor_y,
                          width, height)
        if "l" in mode:
            left = min(point.x(), right - least)
        if "r" in mode:
            right = max(point.x(), left + least)
        if "t" in mode:
            top = min(point.y(), bottom - least)
        if "b" in mode:
            bottom = max(point.y(), top + least)
        return QRectF(QPointF(left, top), QPointF(right, bottom))

    def _handles(self, frame: QRectF) -> list[tuple[str, QPointF]]:
        if self.item is None or self.is_text or not self.item.editable:
            return []
        c = frame.center()
        return [("tl", frame.topLeft()), ("tr", frame.topRight()), ("br", frame.bottomRight()),
                ("bl", frame.bottomLeft()), ("t", QPointF(c.x(), frame.top())), ("r", QPointF(frame.right(), c.y())),
                ("b", QPointF(c.x(), frame.bottom())), ("l", QPointF(frame.left(), c.y()))]

    def _handle_at(self, pos: QPointF) -> str | None:
        if self.item is None:
            return None
        for name, point in self._handles(self._frame()):
            if (self.viewer.page_to_viewport(self.page, point) - pos).manhattanLength() <= HANDLE_PX * 1.3:
                return name
        return None

    def _handle_cursor(self, name: str) -> QCursor:
        frame = self._frame()
        point = dict(self._handles(frame))[name]
        center = self.viewer.page_to_viewport(self.page, frame.center())
        tip = self.viewer.page_to_viewport(self.page, point)
        angle = math.degrees(math.atan2(tip.y() - center.y(), tip.x() - center.x())) % 180
        if angle < 22.5 or angle >= 157.5:
            return QCursor(Qt.CursorShape.SizeHorCursor)
        if angle < 67.5:
            return QCursor(Qt.CursorShape.SizeFDiagCursor)
        if angle < 112.5:
            return QCursor(Qt.CursorShape.SizeVerCursor)
        return QCursor(Qt.CursorShape.SizeBDiagCursor)

    def selection_on_screen(self) -> QRect | None:
        """Dónde se ve lo elegido, en coordenadas de pantalla (lo que no deben tapar los desplegables)."""
        if self.item is None or self.page < 0:
            return None
        frame = self.viewer.page_rect_to_viewport(self.page, self._shown_rect()).toAlignedRect()
        return QRect(self.viewer.viewport().mapToGlobal(frame.topLeft()), frame.size()).adjusted(-4, -4, 4, 4)

    def _shown_rect(self) -> QRectF:
        if self._editor is not None:
            return to_rect(self._editor.layout.rect)
        return to_rect(self.item.rect)

    # ---------- ratón ----------
    def cursor(self) -> QCursor:
        return QCursor(Qt.CursorShape.ArrowCursor)

    def hover(self, event: QMouseEvent) -> None:
        pos = event.position()
        viewport = self.viewer.viewport()
        handle = self._handle_at(pos)
        if handle is not None:
            viewport.setCursor(self._handle_cursor(handle))
            self._set_hover(None)
            return
        found = self.item_at(pos)
        self._set_hover(found)
        if found is None:
            viewport.setCursor(self.cursor())
            viewport.setToolTip("")
            return
        item = found[1]
        if isinstance(item, core_text.TextItem):
            shape = (Qt.CursorShape.IBeamCursor if item.editable else Qt.CursorShape.SizeAllCursor if item.movable
                     else Qt.CursorShape.ForbiddenCursor)
        else:
            shape = Qt.CursorShape.SizeAllCursor if item.editable else Qt.CursorShape.ForbiddenCursor
        viewport.setCursor(shape)
        viewport.setToolTip("" if self._usable(item) else reason_text(item.reason))

    def _set_hover(self, found) -> None:
        if found != self._hover:
            self._hover = found
            self.update()

    def press(self, event: QMouseEvent) -> None:
        if self._editor is not None:
            self._close_editor(commit=True)  # un clic fuera termina de escribir
            return
        pos = event.position()
        handle = self._handle_at(pos)
        if handle is not None:
            self._start(handle, pos)
            return
        found = self.item_at(pos)
        if found is None:
            self.clear()
            return
        page, item = found
        if not self._usable(item):
            self.clear()
            self._warn(reason_text(item.reason))
            return
        if (page, item) != (self.page, self.item):
            self.select(page, item)
        self._start("move", pos)

    def _start(self, mode: str, pos: QPointF) -> None:
        point = self._page_point(pos)
        self._drag = _Drag(mode, QPointF(pos), point, point)

    def move(self, event: QMouseEvent) -> None:
        drag = self._drag
        if drag is None or self.item is None:
            return
        if not drag.moved:
            if (event.position() - drag.press).manhattanLength() < DRAG_THRESHOLD:
                return
            drag.moved = True
            drag.ghost = self._render_ghost()
            self._hide_bar()
        drag.current = self._page_point(event.position())
        drag.shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        self.update()

    def release(self, event: QMouseEvent) -> None:
        drag, self._drag = self._drag, None
        if drag is None or self.item is None:
            return
        if drag.moved:
            drag.current = self._page_point(event.position())
            self._drag = drag
            frame = self._frame()
            self._drag = None
            self._finish(drag, frame)
        elif drag.mode == "move" and self.is_text:
            if self.item.editable:
                self.edit_text(event.position())  # un clic en un texto: a escribir, con el cursor donde se pulsó
            else:
                self._tell(reason_text(self.item.reason))
        if self.item is not None:
            self._show_bar()
        self.update()

    def double_click(self, event: QMouseEvent) -> None:
        found = self.item_at(event.position())
        if found is not None and isinstance(found[1], core_text.TextItem) and found[1].editable:
            self.select(*found)
            self.edit_text(event.position())

    def _render_ghost(self) -> QImage | None:
        """Lo elegido tal como se ve, para verlo moverse mientras se arrastra."""
        rect = self.item.rect
        zoom = self.viewer.scale * self.viewer.viewport().devicePixelRatioF()
        zoom = min(zoom, MAX_PX / max(rect.width, rect.height, 1.0))
        try:
            pixmap = self.model.doc[self.page].get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=rect, alpha=False)
        except (RuntimeError, ValueError):
            return None
        return _image(pixmap, self.viewer.night_mode)

    def _finish(self, drag: _Drag, frame: QRectF) -> None:
        page, item = self.page, self.item
        old = item.rect
        if all(abs(a - b) < 0.01 for a, b in zip((frame.left(), frame.top(), frame.right(), frame.bottom()), old)):
            return
        target = pymupdf.Rect(frame.left(), frame.top(), frame.right(), frame.bottom())
        if self.is_text:
            dx, dy = frame.left() - old.x0, frame.top() - old.y0
            self._edit(page, self.tr("Mover texto"), lambda doc: core_text.move_text(doc[page], item, dx, dy),
                       text=True)
        elif drag.mode == "move":
            dx, dy = frame.left() - old.x0, frame.top() - old.y0
            self._edit(page, self.tr("Mover imagen"), lambda doc: core_images.move_image(doc[page], item, dx, dy),
                       text=False)
        else:
            self._edit(page, self.tr("Cambiar el tamaño de la imagen"),
                       lambda doc: core_images.resize_image(doc[page], item, target), text=False)

    # ---------- dibujo ----------
    def paint_page(self, painter: QPainter, page: int) -> None:
        accent = theme.color("accent")
        scale = max(self.viewer.scale, 0.05)
        margin = 1.5 / scale
        texts, images = self.items(page)
        editing = self._editor.item if self._editor is not None and self._editor.page == page else None
        faint = QColor(accent)
        faint.setAlphaF(0.38)
        muted = QColor(theme.color("text_muted"))
        muted.setAlphaF(0.55)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for item in (*images, *texts):
            if item is editing or (page == self.page and item is self.item):
                continue
            hovered = self._hover is not None and self._hover[0] == page and self._hover[1] is item
            usable = self._usable(item)
            pen = QPen(accent if hovered and usable else faint if usable else muted, 1.25 if hovered else 1.0,
                       Qt.PenStyle.SolidLine if usable else Qt.PenStyle.DotLine)
            pen.setCosmetic(True)
            painter.setPen(pen)
            painter.drawRect(to_rect(item.rect).adjusted(-margin, -margin, margin, margin))
        if self.item is None or page != self.page or self._editor is not None:
            return
        frame = self._frame()
        drag = self._drag if self._drag is not None and self._drag.moved else None
        if drag is not None and drag.ghost is not None:
            painter.save()
            painter.setOpacity(0.8)
            painter.drawImage(frame, drag.ghost)
            painter.restore()
        pen = QPen(accent, 1.25)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(frame.adjusted(-margin, -margin, margin, margin))
        size = HANDLE_PX / scale
        painter.setBrush(QColor("#FFFFFF"))
        for _name, point in self._handles(frame):
            painter.drawRoundedRect(QRectF(point.x() - size / 2, point.y() - size / 2, size, size), size * 0.2, size * 0.2)

    # ---------- teclado ----------
    def wants_key(self, event: QKeyEvent) -> bool:
        if self.item is None or self._editor is not None:
            return False
        key = event.key()
        if key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace, Qt.Key.Key_Escape):
            return True
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down):
            return not event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            return self.is_text and self.item.editable
        return False

    def key_press(self, event: QKeyEvent) -> bool:
        if not self.wants_key(event):
            return False
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.cancel()
        elif key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.delete()
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.edit_text()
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
    def _edit(self, page: int, label: str, operation, *, text: bool = False, merge=None):
        """Aplica un cambio al contenido de la página, con deshacer, y deja elegido lo que ha quedado (la operación
        devuelve su recuadro, o cómo ha quedado el texto). Lo quitado no debe seguir en una revisión anterior del
        archivo: se guarda entero."""
        try:
            result = self.model.edit(label, operation, pages=[page], rewrite=True, merge=merge)
        except BlackPdfError as error:
            self._warn(user_message(error)[1])
            return None
        except Exception:  # MuPDF con una página dañada: el documento ya ha vuelto a como estaba
            log.error("No se ha podido cambiar el contenido de la página", exc_info=True)
            self._warn(self.tr("No se ha podido cambiar el contenido de la página."))
            return None
        if isinstance(result, core_text.Layout):
            self._after_text(page, result)
        elif isinstance(result, pymupdf.Rect):
            self._select_near(page, text, result)
        return result

    def _tell(self, text: str) -> None:
        """Un aviso que no hace falta repetir cada vez."""
        if text not in self._told:
            self._told.add(text)
            Toast.show_message(self.viewer.window(), text, duration=6000)

    def nudge(self, dx: float, dy: float) -> None:
        if self.item is None:
            return
        page, item = self.page, self.item
        bounds = self._bounds()
        dx = min(max(dx, bounds.left() - item.rect.x0), bounds.right() - item.rect.x1)
        dy = min(max(dy, bounds.top() - item.rect.y0), bounds.bottom() - item.rect.y1)
        if abs(dx) < 1e-6 and abs(dy) < 1e-6:
            return
        if not self._nudge_timer.isActive():
            self._nudges += 1  # las pulsaciones seguidas se deshacen de una vez
        self._nudge_timer.start()
        merge = ("content-nudge", page, self._nudges)
        if self.is_text:
            self._edit(page, self.tr("Mover texto"), lambda doc: core_text.move_text(doc[page], item, dx, dy),
                       text=True, merge=merge)
        else:
            self._edit(page, self.tr("Mover imagen"), lambda doc: core_images.move_image(doc[page], item, dx, dy),
                       text=False, merge=merge)

    def delete(self) -> None:
        """Borra lo elegido (también lo que se está escribiendo)."""
        if self.item is None:
            return
        self._close_editor(commit=False)
        page, item = self.page, self.item
        is_text = self.is_text
        self.clear()
        if is_text:
            self._edit(page, self.tr("Borrar texto"), lambda doc: core_text.delete_text(doc[page], item))
        else:
            self._edit(page, self.tr("Borrar imagen"), lambda doc: core_images.delete_image(doc[page], item))

    def restyle(self, **changes) -> None:
        """Otro tamaño, color, negrita o cursiva para el texto elegido (o el que se está escribiendo)."""
        if self.item is None or not self.is_text or not self.item.editable:
            return
        if self._editor is not None:
            editor = self._editor
            editor.set_styles(core_text.restyled(editor.preview.item, editor.styles, **changes))
            self._show_bar()
            return
        page, item = self.page, self.item
        self._edit(page, self.tr("Cambiar el estilo del texto"),
                   lambda doc: core_text.restyle_text(doc[page], item, **changes),
                   merge=("content-style", page, tuple(sorted(changes))))

    def _after_text(self, page: int, layout) -> None:
        """Tras escribir: deja elegido lo escrito y avisa si ha hecho falta otra fuente."""
        if layout.lines:
            self._select_near(page, True, layout.rect)
        else:
            self.clear()
        if layout.missing:
            self._warn(self.tr("No hay ninguna fuente con estos caracteres, que no se han escrito: {0}").format(
                " ".join(layout.missing)))
        elif layout.substituted:
            self._tell(self.tr("La fuente «{0}» de este PDF no trae todas las letras que has escrito: ese texto "
                               "se ha puesto con una parecida.").format(layout.substituted[0]))

    # ---------- escribir ----------
    def edit_text(self, pos: QPointF | None = None) -> None:
        """Abre el texto elegido para escribir en él (con el cursor en `pos`, de la ventana, o al final)."""
        if self.item is None or not self.is_text or self._editor is not None:
            return
        if not self.item.editable:
            self._tell(reason_text(self.item.reason))
            return
        page, item = self.page, self.item
        try:
            preview = core_text.TextPreview(self.model.doc[page], item)
        except BlackPdfError as error:
            self._warn(user_message(error)[1])
            return
        except Exception:
            log.error("No se ha podido abrir el texto para editarlo", exc_info=True)
            self._warn(self.tr("No se ha podido abrir este texto para editarlo."))
            return
        editor = ContentTextEditor(self.viewer, page, item, preview)
        editor.committed.connect(lambda: self._close_editor(commit=True))
        editor.cancelled.connect(lambda: self._close_editor(commit=False))
        editor.changed.connect(self._editor_changed)
        self._editor = editor
        editor.show()
        editor.setFocus(Qt.FocusReason.MouseFocusReason if pos is not None else Qt.FocusReason.OtherFocusReason)
        if pos is not None:
            caret = editor.position_at(QPointF(pos) - QPointF(editor.geometry().topLeft()))
            editor.caret = editor.anchor = caret
        else:
            editor.select_all()
        self._show_bar()
        self.update()

    def _editor_changed(self) -> None:
        self._show_bar()

    _committing = False

    def _close_editor(self, commit: bool, force: bool = False) -> None:
        """Cierra el campo, guardando lo escrito con `commit`. Si no se puede guardar, el campo sigue abierto con lo
        escrito (salvo con `force`): el aviso ya lo ha dado `_edit`."""
        editor = self._editor
        if editor is None or self._committing:
            return
        page, item = editor.page, editor.item
        text, attrs, styles = editor.text, tuple(editor.attrs), editor.styles
        if commit and editor.modified and 0 <= page < self.model.page_count:
            label = self.tr("Editar texto") if text.strip() else self.tr("Borrar texto")
            self._committing = True  # mientras, que el cambio del documento no cierre el campo por su cuenta
            try:
                done = self._edit(page, label, lambda doc: core_text.replace_text(doc[page], item, text, attrs, styles))
            finally:
                self._committing = False
            if done is None and not force:
                return
        self._editor = None
        editor.dispose()
        self.viewer.setFocus()
        self.update()
        if self.item is not None:
            self._show_bar()

    # ---------- imágenes ----------
    def rotate_image(self) -> None:
        if self.item is None or self.is_text:
            return
        page, item = self.page, self.item
        self._edit(page, self.tr("Girar imagen"), lambda doc: core_images.rotate_image(doc[page], item),
                   text=False)

    def replace_image(self, path: str | None = None) -> None:
        if self.item is None or self.is_text:
            return
        if path is None:
            path, _filter = QFileDialog.getOpenFileName(
                self.viewer.window(), self.tr("Cambiar por otra imagen"), "",
                self.tr("Imágenes ({0})").format(IMAGE_FILTER))
        if not path:
            return
        page, item = self.page, self.item
        self._edit(page, self.tr("Cambiar imagen"), lambda doc: core_images.replace_image(doc[page], item, path),
                   text=False)

    def save_image(self, path: str | None = None) -> None:
        if self.item is None or self.is_text:
            return
        page, item = self.page, self.item
        try:
            extension = core_images.image_extension(self.model.doc[page], item)
            if path is None:
                name = self.tr("imagen") + "." + extension
                path, _filter = QFileDialog.getSaveFileName(
                    self.viewer.window(), self.tr("Guardar imagen como"), name,
                    self.tr("Imagen PNG (*.png);;Imagen JPEG (*.jpg)") if extension == "png"
                    else self.tr("Imagen JPEG (*.jpg);;Imagen PNG (*.png)"))
            if not path:
                return
            if "." not in path.replace("\\", "/").rsplit("/", 1)[-1]:
                path += "." + extension
            core_images.extract_image(self.model.doc[page], item, path)
        except BlackPdfError as error:
            self._warn(user_message(error)[1])
            return
        Toast.show_message(self.viewer.window(), self.tr("Imagen guardada"))

    # ---------- la barra ----------
    def _show_bar(self) -> None:
        if self.item is None or not self._usable(self.item):
            self._hide_bar()
            return
        if self._bar is None:
            self._bar = ContentStyleBar(self, self.viewer.viewport())
        if self.is_text:
            editor = self._editor
            styles = editor.styles if editor is not None else self.item.styles
            main = max(range(len(self.item.styles)), key=lambda number: sum(
                line.attrs.count(number) for line in self.item.lines))
            self._bar.show_text(styles[main] if main < len(styles) else styles[0], styles, editor is not None,
                                self.item.editable)
        else:
            self._bar.show_image()
        self._bar_wanted = True
        self.viewport_changed()

    _bar_wanted = False

    def _hide_bar(self) -> None:
        self._bar_wanted = False
        if self._bar is not None:
            self._bar.hide()

    def viewport_changed(self) -> None:
        """Al desplazar o cambiar el zoom: el campo y la barra siguen a lo elegido."""
        if self._editor is not None:
            if self._editor.page >= self.model.page_count:
                self._close_editor(commit=False)
            else:
                self._editor.follow_viewport()
        bar = self._bar
        if bar is None or not self._bar_wanted or self.item is None:
            return
        frame = self.viewer.page_rect_to_viewport(self.page, self._shown_rect())
        area = QRectF(self.viewer.viewport().rect())
        if not frame.intersects(area):
            bar.hide()  # lo elegido no se ve: la barra tampoco
            return
        bar.adjustSize()
        inset = self.viewer.top_inset
        if inset >= OPTIONS_SPACE:
            # En la franja de opciones, bajo la barra de herramientas (como el color o el grosor de las demás):
            # encima del texto taparía la línea de arriba.
            panel = bar.panel_rect()
            x = (area.width() - bar.width()) / 2
            y = inset - OPTIONS_SPACE + (OPTIONS_SPACE - panel.height()) / 2 - panel.top() - 4
        else:
            x = min(max(frame.center().x() - bar.width() / 2, 4), area.width() - bar.width() - 4)
            y = frame.top() - bar.height() + 2
            if y < inset + 4:
                y = min(frame.bottom() - 2, area.height() - bar.height())
        bar.move(QPoint(int(x), int(max(y, 0))))
        bar.show()
        bar.raise_()
