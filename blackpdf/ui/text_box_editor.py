"""Escribir un cuadro de texto sobre la página tal como va a quedar en el PDF.

El campo ocupa exactamente el cuadro que saldrá (lo calcula `core.annotations.text_box_place` a cada letra, igual
que al guardarlo): mismo sitio, mismo tamaño, mismo margen interior, la misma letra al zoom del visor (la Helvetica
con que escribe MuPDF), el mismo interlineado, el fondo y el recuadro. Alrededor, una línea discontinua dice que se
está escribiendo. Al reescribir uno ya puesto, se tapa el de verdad con la página sin él.

Intro hace un salto de línea; se termina con ✓, Ctrl+Intro o haciendo clic fuera; Esc o ✕ cancelan.
"""

from __future__ import annotations

import time
from collections.abc import Callable

import pymupdf
from PySide6.QtCore import QEvent, QMimeData, QPointF, QRectF, QSizeF, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QFontMetricsF,
    QImage,
    QKeyEvent,
    QKeySequence,
    QPainter,
    QPen,
    QTextBlockFormat,
    QTextCursor,
    QTextOption,
    QTransform,
)
from PySide6.QtWidgets import QApplication, QHBoxLayout, QTextEdit, QWidget

from ..core import annotations as core_annots
from . import icons, theme
from .render import night_color
from .viewer import PdfViewer, to_rect
from .widgets import SHADOW_SIDE, SHADOW_TOP, FloatingPanel, IconButton

OUTLINE_PX = 3
"""Hueco alrededor del cuadro para la línea discontinua que dice que se está escribiendo."""
KEEP_EDITING = "keepsTextEditing"
"""Propiedad de los paneles (la barra de dibujar y su franja de opciones) que se tocan sin dejar de escribir."""
TAB = "    "

_family: str | None = None


def text_font_family() -> str:
    """La familia de la Helvetica de MuPDF cargada en Qt ("" si el sistema no la admite: se usa una con sus medidas)."""
    global _family
    if _family is None:
        font_id = QFontDatabase.addApplicationFontFromData(core_annots.text_font_data())
        families = QFontDatabase.applicationFontFamilies(font_id) if font_id >= 0 else []
        _family = families[0] if families else ""
    return _family


def text_font(pixels: float) -> QFont:
    """La letra de los cuadros de texto a `pixels` píxeles de tamaño.

    Qt redondea el tamaño a píxeles enteros (18,67 px se dibujan como 19): el espaciado porcentual devuelve a cada
    letra el avance que le toca, y así las líneas miden lo mismo que en el PDF a cualquier zoom.
    """
    whole = max(1, round(pixels))
    font = QFont()
    font.setFamilies([f for f in (text_font_family(), "Nimbus Sans", "Helvetica", "Arial", "Liberation Sans") if f])
    font.setPixelSize(whole)
    font.setKerning(False)
    font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100.0 * pixels / whole)
    return font


def keeps_editing(widget: QWidget | None) -> bool:
    """El foco ha ido a algo que se toca sin terminar de escribir (las opciones del texto)."""
    while widget is not None:
        if widget.property(KEEP_EDITING):
            return True
        widget = widget.parentWidget()
    return False


def _qcolor(value) -> QColor | None:
    if value is None or value == "":
        return None
    if isinstance(value, QColor):
        return QColor(value)
    if isinstance(value, str):
        return QColor(value)
    return QColor.fromRgbF(*[float(v) for v in value[:3]])


TYPING_SECONDS = 1.0
"""Lo tecleado sin pausas más largas que esto se deshace de una vez."""
MAX_UNDO = 200


class TextBoxActions(FloatingPanel):
    """Terminar (✓) o cancelar (✕), pegado a la esquina del cuadro que se escribe: pequeño, como las barras
    flotantes."""

    def __init__(self, parent: QWidget):
        super().__init__(parent, inner=(3, 3, 3, 3), radius=10.0, shadow=0.5)
        self.setProperty(KEEP_EDITING, True)
        layout = QHBoxLayout(self)
        self.apply_margins(layout)
        layout.setSpacing(2)
        self.done = IconButton("check", self.tr("Terminar de escribir (Ctrl+Intro)"), self, size=26, icon_size=16,
                               role=icons.ROLE_ON_ACCENT)
        self.done.setProperty("variant", "accent")
        self.cancel = IconButton("x", self.tr("Cancelar (Esc)"), self, size=26, icon_size=16, role=icons.ROLE_MUTED)
        for button in (self.done, self.cancel):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # pulsarlos no saca el foco del campo
            layout.addWidget(button)

    def place_beside(self, box: QRectF) -> None:
        """A la derecha del cuadro (`box`, en la ventana del visor), arriba; sin sitio, debajo y a la derecha.
        Siempre dentro de la ventana: si no, no se podría pulsar."""
        parent = self.parentWidget()
        if parent is None:
            return
        self.adjustSize()
        panel = self.panel_rect()
        gap = OUTLINE_PX + 4
        x, y = box.right() + gap, box.top() - 3
        if x + panel.width() > parent.width() - 4:
            x, y = box.right() - panel.width(), box.bottom() + gap
        x = max(4.0, min(x, parent.width() - panel.width() - 4))
        y = max(4.0, min(y, parent.height() - panel.height() - 4))
        self.move(round(x - SHADOW_SIDE), round(y - SHADOW_TOP))
        self.raise_()


class TextBoxEditor(QTextEdit):
    """El campo para escribir un cuadro de texto, encima de la página, con el aspecto que tendrá."""

    committed = Signal()
    cancelled = Signal()

    def __init__(self, viewer: PdfViewer, page: int, anchor: QPointF, *, turn: int = 0, width: float | None = None,
                 font_size: float = 12.0, color=None, fill=None, border=None, opacity: float = 1.0, text: str = "",
                 cover: tuple[QRectF, Callable[[QRectF], QImage | None]] | None = None):
        super().__init__(viewer.viewport())
        self.viewer = viewer
        self.page = page
        self.anchor = QPointF(anchor)
        """Lo alto a la izquierda del texto (punto visible de la página): no se mueve mientras se escribe."""
        self.turn = int(turn) % 360
        self.fixed_width = width
        """Ancho fijo (pt, en el sentido del texto) o None: ancho automático."""
        self.box = QRectF()
        """El cuadro que va a quedar (coordenadas visibles de la página)."""
        self.text_layout: core_annots.TextLayout | None = None
        self._cover_area, self._cover_render = cover if cover is not None else (None, None)
        self._cover: tuple[QRectF, QImage] | None = None
        """El cuadro de antes tapado con la página sin él (al reescribir uno ya puesto), al zoom de ahora."""
        self._scale = 0.0
        self._night: bool | None = None
        self._colors: dict[str, QColor | None] = {}
        self._box_px = QRectF()
        self._busy = False
        self._font = QFont()
        self._line_px = 0.0
        self.font_size = float(font_size)
        self.color = _qcolor(color) or QColor("#000000")
        self.fill = _qcolor(fill)
        self.border = _qcolor(border)
        self.opacity = max(0.05, min(1.0, float(opacity)))
        self.setFrameShape(QTextEdit.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setAcceptRichText(False)
        self.setTabChangesFocus(False)
        self.viewport().setAutoFillBackground(False)
        document = self.document()
        document.setDocumentMargin(0)
        document.setUseDesignMetrics(True)
        option = QTextOption(document.defaultTextOption())
        # Como MuPDF: cada párrafo a la izquierda, también en hebreo o en árabe.
        option.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignAbsolute)
        option.setWrapMode(QTextOption.WrapMode.WordWrap)  # MuPDF tampoco parte las palabras
        document.setDefaultTextOption(option)
        self.placeholder = self.tr("Escribe aquí")
        self.setPlainText(core_annots.clean_text(text))
        # Deshacer propio, solo del texto: el de Qt apuntaba también cada ajuste del margen (dos Ctrl+Z por paso) y
        # se perdía al cambiar el zoom. Lo tecleado seguido se deshace de una vez, como en cualquier editor.
        document.setUndoRedoEnabled(False)
        self._undo: list[tuple[str, int]] = [(self.toPlainText(), len(self.toPlainText()))]
        self._redo: list[tuple[str, int]] = []
        self._typed_at = 0.0
        self._restoring = False
        self.textChanged.connect(self._remember)
        self.action_bar = TextBoxActions(viewer.viewport())
        self.confirm = self.action_bar.done
        self.confirm.clicked.connect(self.committed)
        self.action_bar.cancel.clicked.connect(self.cancelled)
        self.action_bar.hide()
        self.textChanged.connect(self.relayout)
        self.restyle()

    # ---------- aspecto ----------
    def set_style(self, *, font_size=None, color=None, fill=..., border=...) -> None:
        """Cambia la letra o los colores mientras se escribe (desde la franja de opciones)."""
        if font_size is not None:
            self.font_size = float(font_size)
        if color is not None:
            self.color = _qcolor(color) or self.color
        if fill is not ...:
            self.fill = _qcolor(fill)
        if border is not ...:
            self.border = _qcolor(border)
        self.restyle()

    def _shown(self, color: QColor | None) -> QColor | None:
        """El color como se ve en el visor: en modo noche, invertido como la página."""
        if color is None:
            return None
        shown = night_color(color) if self.viewer.night_mode else QColor(color)
        shown.setAlphaF(self.opacity)
        return shown

    def follow_viewport(self) -> None:
        """Al desplazar o cambiar el zoom: se recoloca; la letra y lo que tapa, solo si ha cambiado el zoom."""
        if abs(self.viewer.scale - self._scale) > 1e-9:
            self.restyle()
        else:
            self.relayout()

    def _paint_colors(self) -> dict[str, QColor | None]:
        if self._night != self.viewer.night_mode:
            self._night = self.viewer.night_mode
            self._colors = {"text": self._shown(self.color), "fill": self._shown(self.fill),
                            "border": self._shown(self.border)}
        return self._colors

    def restyle(self) -> None:
        """La letra al zoom de ahora, los colores y el sitio."""
        scale = self._scale = self.viewer.scale
        pixels = self.font_size * scale
        self._font = text_font(pixels)
        self._night = None
        text = self._paint_colors()["text"]
        if self._cover_render is not None:
            image = self._cover_render(self._cover_area)
            self._cover = (self._cover_area, image) if image is not None else None
        p = theme.current()
        self._busy = True
        try:
            # La hoja de estilo de la aplicación (`*`) manda sobre setFont(): la letra va también en la del campo.
            self.setStyleSheet(
                "QTextEdit { background: transparent; border: none; padding: 0px; color: rgba(%d, %d, %d, %d);"
                " font-family: \"%s\"; font-size: %dpx; selection-background-color: %s; selection-color: %s; }"
                % (text.red(), text.green(), text.blue(), text.alpha(), self._font.family(), self._font.pixelSize(),
                   p.accent, p.accent_text))
            self.setFont(self._font)
            self.document().setDefaultFont(self._font)
        finally:
            self._busy = False
        self.relayout()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange and not self._busy:
            # Un cambio de tema vuelve a poner la letra de la aplicación: la del cuadro otra vez.
            self.document().setDefaultFont(self._font)

    # ---------- sitio y tamaño ----------
    def text(self) -> str:
        return core_annots.clean_text(self.toPlainText())

    def _line_heights(self, height: float) -> None:
        """El interlineado de MuPDF en todos los párrafos (los nuevos lo heredan al pulsar Intro)."""
        fixed = QTextBlockFormat.LineHeightTypes.FixedHeight.value
        stale = abs(self._line_px - height) > 1e-3
        block = self.document().firstBlock()
        while not stale and block.isValid():
            fmt = block.blockFormat()
            stale = fmt.lineHeightType() != fixed or abs(fmt.lineHeight() - height) > 1e-3
            block = block.next()
        if not stale:
            return
        self._line_px = height
        fmt = QTextBlockFormat()
        fmt.setLineHeight(height, fixed)
        cursor = QTextCursor(self.document())
        cursor.select(QTextCursor.SelectionType.Document)
        cursor.mergeBlockFormat(fmt)  # no es algo que se escriba: no va a la lista de deshacer (que es solo del texto)

    def _first_baseline(self) -> float:
        """Dónde pone Qt la primera línea base bajo lo alto del texto (con el interlineado fijo, a 4/5 de él)."""
        block = self.document().firstBlock()
        layout = block.layout()
        if layout is not None and layout.lineCount():
            line = layout.lineAt(0)
            return line.y() + line.ascent()
        return self._line_px * 0.8

    def relayout(self) -> None:
        """Vuelve a calcular el cuadro (a cada letra, al hacer zoom...) y pone el campo encima, al píxel."""
        if self._busy:
            return
        model = self.viewer.model
        if self.page < 0 or self.page >= model.page_count:
            return
        self._busy = True
        try:
            self._relayout()
        finally:
            self._busy = False

    def _relayout(self) -> None:
        viewer = self.viewer
        size = viewer.model.page_size(self.page)
        bounds = pymupdf.Rect(0, 0, size.width(), size.height())
        rect, layout = core_annots.text_box_place(bounds, (self.anchor.x(), self.anchor.y()), self.text(),
                                                  self.font_size, self.turn, self.fixed_width)
        self.box, self.text_layout = to_rect(rect), layout
        scale = viewer.scale
        if (self.turn - viewer.view_rotation) % 360 == 0:
            box = viewer.page_rect_to_viewport(self.page, self.box)
        else:
            # El texto va girado en pantalla: no se puede escribir girado, así que se escribe derecho donde empieza.
            start = core_annots.text_anchor(rect, self.turn)
            corner = viewer.page_to_viewport(self.page, QPointF(start.x, start.y))
            box = QRectF(corner, QSizeF(layout.width * scale, layout.height * scale))
        outer = box.adjusted(-OUTLINE_PX, -OUTLINE_PX, OUTLINE_PX, OUTLINE_PX)
        if self._cover_area is not None:
            outer = outer.united(viewer.page_rect_to_viewport(self.page, self._cover_area))
        pad = core_annots.TEXT_PADDING_X * scale
        if not self.toPlainText():
            wide = QFontMetricsF(self._font).horizontalAdvance(self.placeholder)
            outer.setRight(max(outer.right(), box.left() + pad + wide + OUTLINE_PX))
        geometry = outer.toAlignedRect()
        origin = QPointF(geometry.topLeft())
        self._box_px = box.translated(-origin)
        self._line_heights(layout.line_height * scale)
        self.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth if layout.wrapped else QTextEdit.LineWrapMode.NoWrap)
        root = self.document().rootFrame()
        fmt = root.frameFormat()
        left = self._box_px.left() + pad
        right = geometry.width() - (self._box_px.right() - pad)
        top = self._box_px.top() + layout.baseline * scale - self._first_baseline()
        if (abs(fmt.leftMargin() - left) > 1e-3 or abs(fmt.rightMargin() - right) > 1e-3
                or abs(fmt.topMargin() - top) > 1e-3 or fmt.bottomMargin()):
            fmt.setLeftMargin(left)
            fmt.setRightMargin(right)
            fmt.setTopMargin(top)
            fmt.setBottomMargin(0)
            root.setFrameFormat(fmt)
        if self.geometry() != geometry:
            self.setGeometry(geometry)
        # Todo cabe: que no quede desplazado lo ya escrito.
        self.verticalScrollBar().setValue(0)
        self.horizontalScrollBar().setValue(0)
        self.raise_()
        self._place_confirm()
        self.viewport().update()

    # ---------- dibujo ----------
    def paintEvent(self, event) -> None:
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        origin = QPointF(self.geometry().topLeft())
        if self._cover is not None:
            # El cuadro de antes, tapado con la página sin él.
            painter.save()
            painter.setTransform(self.viewer.page_transform(self.page) * QTransform.fromTranslate(-origin.x(),
                                                                                                    -origin.y()))
            painter.drawImage(self._cover[0], self._cover[1])
            painter.restore()
        box = self._box_px
        scale = self.viewer.scale
        colors = self._paint_colors()
        fill = colors["fill"]
        if fill is not None:
            painter.fillRect(box, fill)
        border = colors["border"]
        if border is not None:
            width = core_annots.BORDER_WIDTH * scale
            painter.setPen(QPen(border, width))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(box.adjusted(width / 2, width / 2, -width / 2, -width / 2))
        outline = QPen(theme.color("accent"), 1.0, Qt.PenStyle.DashLine)
        outline.setCosmetic(True)
        painter.setPen(outline)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(box.adjusted(-1.5, -1.5, 1.5, 1.5))
        if not self.toPlainText():
            fmt = self.document().rootFrame().frameFormat()
            hint = QColor(colors["text"])
            hint.setAlphaF(hint.alphaF() * 0.45)
            painter.setPen(hint)
            painter.setFont(self._font)
            painter.drawText(QPointF(fmt.leftMargin(), fmt.topMargin() + self._first_baseline()), self.placeholder)
        painter.end()
        super().paintEvent(event)

    # ---------- terminar o cancelar ----------
    def _place_confirm(self) -> None:
        box = self._box_px.translated(QPointF(self.geometry().topLeft()))
        if not self.toPlainText():
            # Vacío: a continuación de «Escribe aquí», que se sale del cuadro.
            pad = core_annots.TEXT_PADDING_X * self.viewer.scale
            hint = box.left() + pad + QFontMetricsF(self._font).horizontalAdvance(self.placeholder)
            box.setRight(max(box.right(), hint))
        self.action_bar.place_beside(box)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.action_bar.show()
        self._place_confirm()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self.action_bar.hide()

    def dispose(self) -> None:
        """Lo quita (con sus botones de terminar y cancelar) sin avisar de nada más."""
        self.blockSignals(True)
        self.action_bar.done.blockSignals(True)
        self.action_bar.cancel.blockSignals(True)
        self.hide()
        self.action_bar.deleteLater()
        self.deleteLater()

    # ---------- teclado y foco ----------
    def event(self, event) -> bool:
        if event.type() == QEvent.Type.ShortcutOverride and event.key() == Qt.Key.Key_Escape:
            event.accept()
            return True
        return super().event(event)

    # ---------- deshacer, solo del texto ----------
    def _remember(self) -> None:
        if self._restoring:
            return
        text = self.toPlainText()
        if text == self._undo[-1][0]:
            return
        now = time.monotonic()
        state = (text, self.textCursor().position())
        if now - self._typed_at < TYPING_SECONDS and len(self._undo) > 1:
            self._undo[-1] = state  # lo tecleado seguido, un solo paso
        else:
            self._undo.append(state)
            del self._undo[:-MAX_UNDO]
        self._typed_at = now
        self._redo.clear()

    def _step(self, back: bool) -> None:
        source, target = (self._undo, self._redo) if back else (self._redo, self._undo)
        if back and len(source) < 2 or not back and not source:
            return
        target.append(source.pop())
        text, position = self._undo[-1]
        self._restoring = True
        try:
            self.setPlainText(text)
            self._line_px = 0.0  # setPlainText pierde el interlineado: se vuelve a poner
            self.relayout()
            cursor = self.textCursor()
            cursor.setPosition(min(position, len(text)))
            self.setTextCursor(cursor)
        finally:
            self._restoring = False
        self._typed_at = 0.0

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        if event.matches(QKeySequence.StandardKey.Undo):
            self._step(back=True)
            return
        if event.matches(QKeySequence.StandardKey.Redo):
            self._step(back=False)
            return
        if key == Qt.Key.Key_Escape:
            self.cancelled.emit()
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.committed.emit()
            return
        if key == Qt.Key.Key_Tab and not event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier:
            self.insertPlainText(TAB)  # MuPDF no dibuja tabuladores: espacios, como quedará
            return
        if key == Qt.Key.Key_Backtab:
            return
        super().keyPressEvent(event)

    def insertFromMimeData(self, source: QMimeData) -> None:
        if source.hasText():
            self.insertPlainText(core_annots.clean_text(source.text()))

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        if event.reason() in (Qt.FocusReason.PopupFocusReason, Qt.FocusReason.ActiveWindowFocusReason):
            return  # un desplegable o otra ventana: al volver se sigue escribiendo
        if keeps_editing(QApplication.focusWidget()):
            return
        self.committed.emit()
