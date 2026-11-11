"""Rellenar formularios sobre la propia página, como en Acrobat. Lo usa `SelectTool`.

Un clic en un campo lo rellena en el sitio: en uno de texto se escribe encima, del tamaño y con la letra del
campo (Intro termina, salvo en los de varias líneas, donde hace un salto; Esc deja lo que había); una casilla se
marca o se desmarca; un botón de radio se marca y se desmarcan los demás de su grupo; en una lista o un
desplegable se elige en un menú. Tab y Mayús+Tab pasan al campo siguiente o al anterior en orden de lectura,
también de una página a otra. Con un campo elegido (tras marcar una casilla, por ejemplo), Espacio o Intro lo
cambian otra vez o abren su menú.

Los campos se ven con un tinte suave (que se puede quitar) y el cursor cambia encima. Cada cambio es un paso de
deshacer: lo que se escribe de una vez en un campo cuenta al terminar, como uno solo.

Todo va en coordenadas visibles de la página (las de `core.forms`); el visor ya pinta con la vista girada.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QFont,
    QFontMetricsF,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPen,
    QTextBlockFormat,
    QTextCursor,
    QTextOption,
)
from PySide6.QtWidgets import QLineEdit, QMenu, QTextEdit

from ..core import forms
from ..core.errors import BlackPdfError
from . import theme
from .errors import log, user_message
from .settings import settings
from .widgets import Toast

MIN_FONT_PX = 8.0
"""Letra mínima del editor en pantalla: con poco zoom, un campo pequeño se escribe con algo legible."""
AUTO_MULTILINE_PT = 12.0
"""Tamaño automático de los campos de varias líneas (el de MuPDF, que es quien dibuja el campo al terminar)."""
MULTILINE_SPACING = 1.12
"""Interlineado de MuPDF en los campos de varias líneas, en veces el tamaño de la letra."""


def _rect(field: forms.FormField) -> QRectF:
    x0, y0, x1, y1 = field.rect
    return QRectF(QPointF(x0, y0), QPointF(x1, y1))


def _plain(text) -> str:
    # El editor de varias líneas cambia los saltos «\r» del PDF por «\n»: eso no es un cambio.
    return str(text).replace("\r\n", "\n").replace("\r", "\n")


def _family(font: str) -> tuple[str, QFont.StyleHint]:
    """Una letra parecida a la del campo («Helv», «TiRo», «Cour» o la /BaseFont: «ArialMT», «TimesNewRoman»...)."""
    name = font.lower()
    if "cour" in name or "mono" in name:
        return "Courier New", QFont.StyleHint.TypeWriter
    if name.startswith("ti") or "times" in name or ("serif" in name and "sans" not in name):
        return "Times New Roman", QFont.StyleHint.Serif
    return "Helvetica", QFont.StyleHint.SansSerif


class _EditorMixin:
    """Lo común de los dos editores: Tab y Mayús+Tab, Esc y terminar al perder el foco."""

    def _key_event(self, event) -> bool:
        if event.type() == QEvent.Type.ShortcutOverride and event.key() == Qt.Key.Key_Escape:
            event.accept()  # Esc es para el campo, no para salir de la pantalla completa
            return True
        if event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab) \
                and not event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier):
            self.tabbed.emit(event.key() == Qt.Key.Key_Backtab
                             or bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier))
            return True
        return False

    def _focus_out(self, event) -> None:
        # Su propio menú (el del botón derecho) no lo termina; cualquier otra cosa sí, también cambiar de ventana.
        if event.reason() != Qt.FocusReason.PopupFocusReason:
            self.committed.emit()

    def dispose(self) -> None:
        self.blockSignals(True)
        self.hide()
        self.deleteLater()


class _LineEditor(_EditorMixin, QLineEdit):
    """Editor de una línea: Intro termina."""

    committed = Signal()
    cancelled = Signal()
    tabbed = Signal(bool)

    def value(self) -> str:
        return self.text()

    def set_value(self, text: str) -> None:
        self.setText(text)

    def place_cursor(self, pos: QPointF | None) -> None:
        if pos is None:
            self.selectAll()
        else:
            self.setCursorPosition(self.cursorPositionAt(pos.toPoint()))

    def event(self, event) -> bool:
        return self._key_event(event) or super().event(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.cancelled.emit()
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.committed.emit()
        else:
            super().keyPressEvent(event)

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        self._focus_out(event)


class _TextEditor(_EditorMixin, QTextEdit):
    """Editor de varias líneas: Intro hace un salto de línea; Ctrl+Intro termina."""

    committed = Signal()
    cancelled = Signal()
    tabbed = Signal(bool)

    def __init__(self, parent):
        super().__init__(parent)
        self.setAcceptRichText(False)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.document().setDocumentMargin(1)
        self.max_length = 0
        self.textChanged.connect(self._limit)

    def value(self) -> str:
        return self.toPlainText()

    def set_value(self, text: str) -> None:
        self.setPlainText(text)

    def place_cursor(self, pos: QPointF | None) -> None:
        if pos is None:
            self.selectAll()
        else:
            self.setTextCursor(self.cursorForPosition(self.viewport().mapFrom(self, pos.toPoint())))

    def set_line_spacing(self, ratio: float) -> None:
        """Interlineado de `ratio` veces el tamaño de la letra, como el que dibujará MuPDF (más apretado que el de
        Qt). Proporcional, para que valga con cualquier zoom; las líneas nuevas lo heredan."""
        self.ensurePolished()  # la letra viene de la hoja de estilo: hasta pulirlo, sería la de la aplicación
        size = self.font().pixelSize()
        spacing = QFontMetricsF(self.font()).height()  # lo que ocupa cada línea en un QTextEdit
        if size <= 0 or spacing <= 0:
            return
        block = QTextBlockFormat()
        block.setLineHeight(round(100 * ratio * size / spacing), QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
        cursor = QTextCursor(self.document())
        cursor.select(QTextCursor.SelectionType.Document)
        cursor.mergeBlockFormat(block)
        self.document().clearUndoRedoStacks()  # Ctrl+Z dentro del campo no debe deshacer esto

    def _limit(self) -> None:
        text = self.toPlainText()
        if self.max_length and len(text) > self.max_length:
            cursor = self.textCursor()
            position = min(cursor.position(), self.max_length)
            self.blockSignals(True)
            self.setPlainText(text[: self.max_length])
            self.blockSignals(False)
            cursor = self.textCursor()
            cursor.setPosition(position)
            self.setTextCursor(cursor)

    def event(self, event) -> bool:
        return self._key_event(event) or super().event(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.cancelled.emit()
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) \
                and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.committed.emit()
        else:
            super().keyPressEvent(event)

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        self._focus_out(event)


class FormFiller(QObject):
    """Los campos de formulario del visor y lo que se hace con ellos."""

    def __init__(self, tool):
        super().__init__(tool)
        self.tool = tool
        self.viewer = tool.viewer
        self._fields: dict[int, list[forms.FormField]] = {}
        self._fillable: bool | None = None
        self._hover: forms.FieldKey | None = None
        self._focus: forms.FieldKey | None = None
        """Campo elegido con el teclado o tras un clic (sin editor abierto): Tab sigue desde él."""
        self._pressed: forms.FormField | None = None
        self._editor = None
        self._editing: forms.FormField | None = None
        self.menu: QMenu | None = None
        model = self.viewer.model
        model.changed.connect(self._model_changed)
        model.aboutToReplace.connect(self._replaced)

    @property
    def model(self):
        return self.viewer.model

    @property
    def editor(self):
        """El editor de texto abierto sobre un campo, o None."""
        return self._editor

    @property
    def focused(self) -> forms.FormField | None:
        return self._find(self._focus)

    # ---------- campos ----------
    def has_fields(self) -> bool:
        """Si el documento tiene algún campo que se pueda rellenar."""
        if self._fillable is None:
            try:
                self._fillable = forms.has_fillable_fields(self.model.doc)
            except Exception as error:  # MuPDF lanza FzErrorBase (no RuntimeError) con un formulario dañado
                log.warning("Formulario del documento: %s", error)
                self._fillable = False
        return self._fillable

    def fields(self, page: int) -> list[forms.FormField]:
        """Los campos de la página en orden de tabulación (se leen una vez y se guardan hasta que la página cambie)."""
        found = self._fields.get(page)
        if found is None:
            found = []
            if self.has_fields() and 0 <= page < self.model.page_count:
                try:
                    found = forms.page_fields(self.model.doc, page)
                except Exception as error:  # un formulario dañado (FzErrorBase de MuPDF): la página, sin campos
                    log.warning("Campos de la página %s: %s", page, error)
            self._fields[page] = found
        return found

    def _find(self, key: forms.FieldKey | None) -> forms.FormField | None:
        if key is None:
            return None
        return next((f for f in self.fields(key.page) if f.key == key), None)

    def field_at(self, pos: QPointF) -> forms.FormField | None:
        """El campo que se puede rellenar bajo ``pos`` (en la ventana del visor)."""
        if not self.has_fields():
            return None
        hit = self.viewer.hit_test(pos)
        if hit is None:
            return None
        editable = [f for f in self.fields(hit.page) if f.editable]
        return forms.pick_field(editable, (hit.point.x(), hit.point.y())) if editable else None

    def _model_changed(self, pages) -> None:
        if pages is None:
            self._fields.clear()
            self._fillable = None
        else:
            for page in pages:
                self._fields.pop(page, None)
        self._hover = None
        if self._editing is not None:
            # Otro cambio mientras se escribe (girar la página, por ejemplo): el mismo campo, como está ahora.
            fresh = self._find(self._editing.key)
            if fresh is None:
                self._close_editor(commit=False)
                return
            self._editing = fresh
            self._place_editor()

    def _replaced(self) -> None:
        # Deshacer, rehacer o recargar: lo que se estaba escribiendo era sobre el documento de antes.
        self._close_editor(commit=False)
        self._close_menu()
        self._fields.clear()
        self._fillable = None
        self._hover = None
        self._pressed = None

    # ---------- resaltado ----------
    @property
    def highlight(self) -> bool:
        """Los campos, con un tinte (una preferencia para todas las pestañas)."""
        return settings().form_highlight

    def set_highlight(self, on: bool) -> None:
        settings().form_highlight = on
        self.tool.update()

    def leave(self) -> None:
        """El ratón ya no está sobre ningún campo (está sobre una anotación, por ejemplo)."""
        if self._hover is not None:
            self._hover = None
            self.tool.update()

    # ---------- ratón ----------
    def hover(self, event: QMouseEvent) -> bool:
        """Pone el cursor que toca; True si el ratón está sobre un campo."""
        field = self.field_at(event.position())
        key = field.key if field is not None else None
        if key != self._hover:
            self._hover = key
            self.tool.update()
        if field is None:
            return False
        viewport = self.viewer.viewport()
        viewport.setCursor(Qt.CursorShape.IBeamCursor if field.kind == "text" else Qt.CursorShape.PointingHandCursor)
        viewport.setToolTip(field.tooltip)
        return True

    def press(self, event: QMouseEvent) -> bool:
        """True si el clic es para un campo (y no para seleccionar texto)."""
        field = self.field_at(event.position())
        self._pressed = field
        if field is None:
            self._set_focus(None)
            return False
        return True

    def move(self, event: QMouseEvent) -> bool:
        return self._pressed is not None

    def release(self, event: QMouseEvent) -> bool:
        pressed, self._pressed = self._pressed, None
        if pressed is None:
            return False
        field = self.field_at(event.position())
        if field is not None and field.key == pressed.key:
            self.activate(field, event.position())
        return True

    def double_click(self, event: QMouseEvent) -> bool:
        field = self.field_at(event.position())
        if field is None:
            return False
        if field.kind in forms.BUTTON_KINDS:
            self._pressed = field  # el segundo clic de un doble clic también marca o desmarca
        return True

    # ---------- rellenar ----------
    def activate(self, field: forms.FormField, pos: QPointF | None = None) -> None:
        """Lo que hace un clic (o Espacio) en el campo."""
        if not field.editable:
            return
        self._set_focus(field.key)
        if field.kind == "text":
            self.edit(field, pos)
        elif field.kind == "checkbox":
            self._apply(field, not field.value)
        elif field.kind == "radio":
            if not field.value:
                self._apply(field, True)
            elif not field.flags & forms.FF_NO_TOGGLE_OFF:
                self._apply(field, False)  # un grupo que se puede dejar sin nada marcado
        else:
            self.choose(field)

    def _apply(self, field: forms.FormField, value) -> bool:
        key = field.key
        try:
            pages = forms.field_pages(self.model.doc, key)
            self.model.edit(self.tr("Rellenar formulario"), lambda doc: forms.set_field_value(doc, key, value),
                            pages=pages)
        except BlackPdfError as error:
            Toast.show_message(self.viewer.window(), user_message(error)[1], kind="warning")
            return False
        except Exception as error:
            # MuPDF con un campo dañado (FzErrorBase): el documento ya ha vuelto a como estaba.
            log.warning("Rellenar el campo %s: %s", field.name, error)
            Toast.show_message(self.viewer.window(), self.tr("No se ha podido rellenar este campo."), kind="warning")
            return False
        self.tool.update()
        return True

    def choose(self, field: forms.FormField) -> None:
        """El menú con las opciones de una lista o un desplegable, justo debajo del campo."""
        self._close_menu()
        menu = QMenu(self.viewer)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        group = QActionGroup(menu)
        for option in field.options:
            action = QAction(option or " ", menu)
            action.setCheckable(True)
            action.setChecked(option == field.value)
            action.triggered.connect(lambda _checked=False, text=option: self._chosen(field, text))
            group.addAction(action)
            menu.addAction(action)
        if field.free_choice:
            if field.options:
                menu.addSeparator()
            menu.addAction(self.tr("Escribir otro valor..."), lambda: self.edit(field))
        elif not field.options:
            menu.addAction(self.tr("Este campo no tiene opciones")).setEnabled(False)
        frame = self.viewer.page_rect_to_viewport(field.page, _rect(field))
        menu.setMinimumWidth(int(min(frame.width(), 480)))
        self.menu = menu
        menu.destroyed.connect(lambda: setattr(self, "menu", None) if self.menu is menu else None)
        menu.popup(self.viewer.viewport().mapToGlobal(frame.bottomLeft().toPoint()))

    def _chosen(self, field: forms.FormField, text: str) -> None:
        if text != field.value:
            self._apply(field, text)

    def _close_menu(self) -> None:
        menu, self.menu = self.menu, None
        if menu is not None:
            menu.close()

    # ---------- escribir en un campo de texto ----------
    def edit(self, field: forms.FormField, pos: QPointF | None = None) -> None:
        """Abre el editor sobre el campo; con ``pos`` (en la ventana del visor), el cursor va donde se hizo clic."""
        self._close_editor(commit=True)
        current = self._find(field.key) or field  # el valor de ahora (puede venir de un menú abierto antes)
        if not current.editable or current.kind not in ("text", "combobox"):
            return
        parent = self.viewer.viewport()
        if current.multiline:
            editor = _TextEditor(parent)
            editor.max_length = current.max_length
        else:
            editor = _LineEditor(parent)
            if current.max_length:
                editor.setMaxLength(current.max_length)
            if current.password:
                editor.setEchoMode(QLineEdit.EchoMode.Password)
        editor.set_value(_plain(current.value))
        editor.committed.connect(lambda: self._close_editor(commit=True))
        editor.cancelled.connect(lambda: self._close_editor(commit=False))
        editor.tabbed.connect(self._tab_from_editor)
        if isinstance(editor, _LineEditor):
            editor.textChanged.connect(lambda _text: self._style_editor())
        self._editor, self._editing = editor, current
        self._set_focus(current.key)
        self._place_editor()
        if isinstance(editor, _TextEditor):
            editor.set_line_spacing(MULTILINE_SPACING)
        editor.show()
        editor.setFocus(Qt.FocusReason.OtherFocusReason)
        editor.place_cursor(editor.mapFrom(parent, pos.toPoint()).toPointF() if pos is not None else None)
        self.tool.update()

    def _close_editor(self, commit: bool) -> None:
        editor, field = self._editor, self._editing
        if editor is None:
            return
        self._editor = self._editing = None
        text = editor.value()
        had_focus = editor.hasFocus()
        editor.dispose()
        if had_focus:
            self.viewer.setFocus()
        if commit and field is not None and _plain(text) != _plain(field.value):
            self._apply(field, text)
        self.tool.update()

    def commit(self) -> None:
        """Termina lo que se está escribiendo (antes de guardar, imprimir o usar una herramienta)."""
        self._close_editor(commit=True)

    def _font_px(self, field: forms.FormField, height: float, text: str) -> float:
        """Tamaño de letra del editor en píxeles: el del campo o, si es automático, el que le pondrá MuPDF."""
        scale = self.viewer.scale
        if field.multiline:
            return max(MIN_FONT_PX, (field.font_size or AUTO_MULTILINE_PT) * scale)
        # Que quepa en la línea (con su interlineado): con un tamaño mayor, el campo no enseñaría nada.
        fit = (height - 4) / 1.25
        size = field.font_size * scale if field.font_size else fit
        return max(MIN_FONT_PX, min(size, fit))

    def _style_editor(self) -> None:
        editor, field = self._editor, self._editing
        if editor is None or field is None:
            return
        px = self._font_px(field, editor.height(), editor.value())
        family, hint = _family(field.font)
        bold = "bold" in field.font.lower() or field.font.lower().endswith(("bo", "-bd"))
        font = QFont(family)
        font.setStyleHint(hint)
        font.setBold(bold)
        if not field.font_size and not field.multiline and isinstance(editor, _LineEditor):
            # Tamaño automático: como MuPDF, la letra se encoge si el texto no cabe a lo ancho.
            font.setPixelSize(max(1, round(px)))
            width = QFontMetricsF(font).horizontalAdvance(editor.value()) + 6
            if width > editor.width() > 0:
                px = max(MIN_FONT_PX, px * editor.width() / width)
        palette = theme.current()
        if self.viewer.night_mode:
            background, color = palette.night_page, palette.night_ink
        else:
            background = QColor.fromRgbF(*field.fill_color).name() if field.fill_color else palette.page
            color = QColor.fromRgbF(*field.text_color).name()
        # La letra va en la hoja de estilo: la de la aplicación («*», Inter de 13 px) manda sobre setFont().
        kind = "QTextEdit" if isinstance(editor, _TextEditor) else "QLineEdit"
        sheet = ('%s { font-family: "%s"; font-size: %dpx; font-weight: %d; background: %s; color: %s;'
                 " border: 1px solid %s; border-radius: 0px; padding: 0px 1px; selection-background-color: %s; }"
                 % (kind, family, max(1, round(px)), 700 if bold else 400, background, color,
                    palette.form_field_border, palette.selection))
        if editor.styleSheet() != sheet:
            editor.setStyleSheet(sheet)
        align = {1: Qt.AlignmentFlag.AlignHCenter, 2: Qt.AlignmentFlag.AlignRight}.get(field.align,
                                                                                         Qt.AlignmentFlag.AlignLeft)
        if isinstance(editor, _LineEditor):
            editor.setAlignment(align | Qt.AlignmentFlag.AlignVCenter)
        else:
            option = QTextOption(align)
            option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
            editor.document().setDefaultTextOption(option)

    def editor_geometry(self, field: forms.FormField) -> QRectF:
        """Dónde va el editor en la ventana del visor: sobre el campo y, si el texto del campo se ve girado, derecho
        y centrado en él, con el largo del campo en el sentido del texto."""
        frame = self.viewer.page_rect_to_viewport(field.page, _rect(field))
        turn = (field.turn + self.viewer.view_rotation) % 360
        width, height = (frame.height(), frame.width()) if turn in (90, 270) else (frame.width(), frame.height())
        if not field.multiline:
            height = max(height, MIN_FONT_PX * 1.25 + 4)
        width = max(width, 24.0)
        center = frame.center()
        return QRectF(center.x() - width / 2, center.y() - height / 2, width, height)

    def _place_editor(self) -> None:
        editor, field = self._editor, self._editing
        if editor is None or field is None:
            return
        if field.page >= self.model.page_count:
            self._close_editor(commit=False)
            return
        area = self.editor_geometry(field).toAlignedRect()
        if editor.geometry() != area:
            editor.setGeometry(area)
        self._style_editor()

    def viewport_changed(self) -> None:
        """Al desplazar, cambiar el zoom o girar la vista: el editor sigue al campo."""
        self._place_editor()

    # ---------- teclado ----------
    def _set_focus(self, key: forms.FieldKey | None) -> None:
        if key != self._focus:
            self._focus = key
            self.tool.update()

    def _tab_from_editor(self, backwards: bool) -> None:
        field = self._editing
        self._close_editor(commit=True)
        if field is not None:
            self.focus_next(field.key, backwards)

    def focus_next(self, key: forms.FieldKey | None, backwards: bool = False) -> forms.FormField | None:
        """Pasa al campo siguiente (o anterior) y, si es de texto, abre su editor."""
        try:
            found = forms.next_field(self.model.doc, key, backwards, page=self.viewer.current_page,
                                     fields_of=self.fields)
        except Exception as error:  # un formulario dañado: Tab no lleva a ningún sitio
            log.warning("Siguiente campo: %s", error)
            found = None
        if found is None:
            return None
        self._set_focus(found.key)
        self.viewer.ensure_visible(found.page, _rect(found))
        if found.kind == "text":
            self.edit(found)
        return found

    def wants_key(self, event: QKeyEvent) -> bool:
        """Teclas que son para los campos y no para la ventana: Tab; Esc con un campo elegido; y Espacio o Intro con
        una casilla, un radio, una lista o un desplegable elegidos (tras escribir en un campo de texto, Espacio
        vuelve a desplazar la página)."""
        if self._editor is not None:
            return False
        key = event.key()
        if event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier):
            return False
        if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            return self.has_fields()
        focused = self.focused
        if focused is None:
            return False
        if key == Qt.Key.Key_Escape:
            return True
        return key in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter) and focused.kind != "text"

    def key_press(self, event: QKeyEvent) -> bool:
        if not self.wants_key(event):
            return False
        key = event.key()
        if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            backwards = key == Qt.Key.Key_Backtab or bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
            self.focus_next(self._focus if self.focused is not None else None, backwards)
        elif key == Qt.Key.Key_Escape:
            self._set_focus(None)
        else:
            self.activate(self.focused)
        return True

    def cancel(self) -> bool:
        """Lo que se esté haciendo se deja (al organizar páginas, abrir una herramienta...): lo escrito en un campo
        cuenta, y el campo deja de estar elegido. Esc dentro del editor es otra cosa: descarta lo escrito."""
        if self._focus is None and self._editor is None:
            return False
        self._close_menu()
        self._close_editor(commit=True)
        self._set_focus(None)
        return True

    def clear(self) -> None:
        """Al cambiar de herramienta: termina lo escrito y suelta el campo."""
        self._close_menu()
        self._close_editor(commit=True)
        self._pressed = None
        self._hover = None
        self._set_focus(None)

    # ---------- dibujo ----------
    def paint(self, painter: QPainter, page: int) -> None:
        if not self.has_fields():
            return
        fields = [f for f in self.fields(page) if f.editable]
        if not fields:
            return
        palette = theme.current()
        editing = self._editing.key if self._editing is not None else None
        painter.save()
        if self.highlight:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(palette.qcolor("form_field"))
            for field in fields:
                if field.key != editing:
                    painter.drawRect(_rect(field))
            required = QPen(palette.qcolor("form_field_required"), 1.0)
            required.setCosmetic(True)
            painter.setPen(required)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for field in fields:
                if field.required and field.key != editing:
                    painter.drawRect(_rect(field))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for key, width in ((self._hover, 1.0), (self._focus, 2.0)):
            if key is None or key.page != page or key == editing:
                continue
            field = next((f for f in fields if f.key == key), None)
            if field is not None:
                pen = QPen(palette.qcolor("form_field_border"), width)
                pen.setCosmetic(True)
                painter.setPen(pen)
                margin = width / max(self.viewer.scale, 0.05)
                painter.drawRect(_rect(field).adjusted(-margin, -margin, margin, margin))
        painter.restore()
