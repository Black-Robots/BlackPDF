"""Panel de comentarios: lista por página, edición, respuestas y navegación.

Los comentarios son notas privadas (no se imprimen ni se exportan). Se crean desde aquí: un
comentario de la página entera o una nota en el sitio que se elija con un clic, con su texto y
su color escritos en el panel.
"""

from __future__ import annotations

from PySide6.QtCore import QCoreApplication, QEvent, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..core import annotation_edit as core_edit
from ..core import comments as core_comments
from ..core.errors import BlackPdfError
from . import icons, theme
from .document import PdfDocument
from .errors import show_error
from .settings import settings
from .widgets import Button, ColorButton, ColorPopup, FloatingPanel, IconButton, SectionLabel, label

KIND_ICONS = {
    "Text": "message-square",
    "FreeText": "type",
    "Highlight": "highlighter",
    "Underline": "underline",
    "StrikeOut": "strikethrough",
    "Squiggly": "underline",
    "Ink": "pencil",
    "Square": "square",
    "Circle": "circle",
    "Line": "move-up-right",
    "PolyLine": "pen-tool",
    "Polygon": "pen-tool",
    "Stamp": "stamp",
    "FileAttachment": "file-input",
}


def _tr(text: str) -> str:
    return QCoreApplication.translate("Comments", text)


def kind_label(kind: str) -> str:
    return {
        "Text": _tr("Comentario"),
        "FreeText": _tr("Cuadro de texto"),
        "Highlight": _tr("Resaltado"),
        "Underline": _tr("Subrayado"),
        "StrikeOut": _tr("Tachado"),
        "Squiggly": _tr("Ondulado"),
        "Ink": _tr("Dibujo"),
        "Square": _tr("Rectángulo"),
        "Circle": _tr("Elipse"),
        "Line": _tr("Línea"),
        "Stamp": _tr("Sello"),
    }.get(kind, kind)


class ColorDot(QLabel):
    clicked = Signal()

    def __init__(self, icon_name: str, color: QColor | None, parent=None, clickable: bool = False):
        super().__init__(parent)
        self.icon_name = icon_name
        self.color = color
        self.clickable = clickable
        self.setFixedSize(28, 28)
        if clickable:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setToolTip(QCoreApplication.translate("Comments", "Cambiar el color"))

    def mouseReleaseEvent(self, event) -> None:
        if self.clickable and event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        tint = QColor(self.color) if self.color is not None else theme.color("accent")
        fill = QColor(tint)
        fill.setAlphaF(0.18)
        if theme.color("surface").lightness() > 128 and tint.lightness() > 110:
            # Tema claro: un amarillo sobre fondo crema no se ve; el dibujo va en una versión oscura del color.
            tint = tint.darker(190)
            fill.setAlphaF(0.3)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(fill)
        painter.drawRoundedRect(QRectF(self.rect()), 8, 8)
        glyph = icons.pixmap(self.icon_name, 16, color=tint, dpr=self.devicePixelRatioF())
        painter.drawPixmap(6, 6, glyph)


class Composer(QWidget):
    """Campo para escribir un comentario o una respuesta."""

    submitted = Signal(str)
    cancelled = Signal()

    def __init__(self, placeholder: str, action: str, initial: str = "", parent=None, color: str | None = None,
                 title: str = ""):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(6)
        self._title = label(title, "caption", wrap=True) if title else None
        if self._title is not None:
            layout.addWidget(self._title)
        self.edit = QPlainTextEdit(initial)
        self.edit.setPlaceholderText(placeholder)
        self.edit.setFixedHeight(72)
        layout.addWidget(self.edit)
        row = QHBoxLayout()
        self.color_button: ColorButton | None = None
        if color is not None:
            # Una nota lleva su color (el del icono en la página).
            from .interaction import PRESET_COLORS

            self.color_button = ColorButton(color, PRESET_COLORS, self)
            self.color_button.setToolTip(self.tr("Color de la nota"))
            row.addWidget(self.color_button)
        row.addStretch(1)
        cancel = Button(self.tr("Cancelar"), "ghost")
        cancel.clicked.connect(self.cancelled)
        send = Button(action, "primary")
        send.clicked.connect(self._submit)
        row.addWidget(cancel)
        row.addWidget(send)
        layout.addLayout(row)

    def _submit(self) -> None:
        text = self.edit.toPlainText().strip()
        if text:
            self.submitted.emit(text)

    def event(self, event) -> bool:
        # Esc es para este campo (cancelar), no para el atajo de la ventana.
        if event.type() == QEvent.Type.ShortcutOverride and event.key() == Qt.Key.Key_Escape:
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self._submit()
            return
        if event.key() == Qt.Key.Key_Escape:
            self.cancelled.emit()
            return
        super().keyPressEvent(event)

    def set_title(self, text: str) -> None:
        if self._title is not None:
            self._title.setText(text)

    def focus(self) -> None:
        self.edit.setFocus()
        cursor = self.edit.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        self.edit.setTextCursor(cursor)


class CommentCard(QFrame):
    activated = Signal(object)
    editRequested = Signal(object, str)
    replyRequested = Signal(object, str)
    deleteRequested = Signal(object)
    colorRequested = Signal(object, str)

    def __init__(self, comment: core_comments.Comment, reply: bool = False, parent=None):
        super().__init__(parent)
        self.comment = comment
        self.setProperty("role", "panel" if not reply else "")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10 if not reply else 0, 10 if not reply else 6, 8, 10 if not reply else 2)
        layout.setSpacing(6)

        header = QHBoxLayout()
        header.setSpacing(8)
        color = QColor.fromRgbF(*comment.color) if comment.color else None
        dot = ColorDot(KIND_ICONS.get(comment.kind, "sticky-note"), color, clickable=not reply)
        dot.clicked.connect(lambda: self._pick_color(dot))
        header.addWidget(dot)
        names = QVBoxLayout()
        names.setSpacing(0)
        author = label(comment.author or self.tr("Sin autor"), "", wrap=True)
        author.setTextFormat(Qt.TextFormat.PlainText)
        author.setStyleSheet("font-weight: 600;")
        names.addWidget(author)
        meta = kind_label(comment.kind)
        if comment.modified:
            meta += "  ·  " + comment.modified
        names.addWidget(label(meta, "caption", wrap=True))
        header.addLayout(names, 1)
        more = QToolButton(self)
        more.setIcon(icons.icon("ellipsis"))
        more.setIconSize(QSize(16, 16))
        more.setAutoRaise(True)
        more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(more)
        menu.addAction(icons.icon("pencil-line"), self.tr("Editar"), self._start_edit)
        menu.addAction(icons.icon("reply"), self.tr("Responder"), self._start_reply)
        menu.addSeparator()
        menu.addAction(icons.icon("trash-2", icons.ROLE_DANGER), self.tr("Eliminar"), lambda: self.deleteRequested.emit(comment))
        more.setMenu(menu)
        header.addWidget(more, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(header)

        if comment.content:
            body = label(comment.content, "body", wrap=True)
            body.setTextFormat(Qt.TextFormat.PlainText)  # lo que escribió alguien, tal cual (sin interpretar HTML)
            body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            body.setCursor(Qt.CursorShape.IBeamCursor)
            layout.addWidget(body)

        self.replies_box = QVBoxLayout()
        self.replies_box.setContentsMargins(18, 2, 0, 0)
        self.replies_box.setSpacing(6)
        for child in comment.replies:
            card = CommentCard(child, reply=True, parent=self)
            card.activated.connect(self.activated)
            card.editRequested.connect(self.editRequested)
            card.replyRequested.connect(self.replyRequested)
            card.deleteRequested.connect(self.deleteRequested)
            self.replies_box.addWidget(card)
        layout.addLayout(self.replies_box)
        self.composer_slot = QVBoxLayout()
        layout.addLayout(self.composer_slot)
        self._composer: Composer | None = None

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.activated.emit(self.comment)
        super().mouseReleaseEvent(event)

    def _open_composer(self, placeholder: str, action: str, initial: str, handler, mode: str = "") -> None:
        self._close_composer()
        self._composer_mode = mode
        composer = Composer(placeholder, action, initial, self)
        composer.submitted.connect(handler)
        composer.cancelled.connect(self._close_composer)
        self.composer_slot.addWidget(composer)
        self._composer = composer
        QTimer.singleShot(0, composer.focus)

    def _close_composer(self) -> None:
        if self._composer is not None:
            self._composer.hide()
            self._composer.deleteLater()
            self._composer = None

    def _pick_color(self, dot: ColorDot) -> None:
        from .interaction import PRESET_COLORS

        current = dot.color.name() if dot.color is not None else "#FFC53D"
        popup = ColorPopup(current, PRESET_COLORS, self)
        popup.picked.connect(lambda value: value and self.colorRequested.emit(self.comment, value))
        popup.show_below(dot)

    def _start_edit(self) -> None:
        self._open_composer(self.tr("Escribe el comentario"), self.tr("Guardar"), self.comment.content,
                            lambda text: self.editRequested.emit(self.comment, text), "edit")

    def _start_reply(self) -> None:
        self._open_composer(self.tr("Escribe una respuesta"), self.tr("Responder"), "",
                            lambda text: self.replyRequested.emit(self.comment, text), "reply")

    def composer_state(self) -> tuple[str, str] | None:
        """El campo abierto en esta tarjeta («edit» o «reply») y lo que lleva escrito."""
        if self._composer is None or not getattr(self, "_composer_mode", ""):
            return None
        return self._composer_mode, self._composer.edit.toPlainText()

    def restore_composer(self, mode: str, text: str) -> None:
        (self._start_edit if mode == "edit" else self._start_reply)()
        self._composer.edit.setPlainText(text)

    def start_edit(self) -> None:
        self._start_edit()


def find_comment(comments: list[core_comments.Comment], xref: int) -> core_comments.Comment | None:
    """El comentario `xref`, buscándolo también entre las respuestas."""
    for comment in comments:
        if comment.xref == xref:
            return comment
        found = find_comment(comment.replies, xref)
        if found is not None:
            return found
    return None


class NoteBubble(FloatingPanel):
    """Lo que dice una nota, desplegado junto a su icono en la página (un clic lo abre y otro lo cierra)."""

    closed = Signal()
    panelRequested = Signal()

    WIDTH = 280

    def __init__(self, parent: QWidget):
        super().__init__(parent, inner=(12, 8, 8, 10), radius=10.0)
        self.setObjectName("NoteBubble")
        self.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
        layout = QVBoxLayout(self)
        self.apply_margins(layout)
        layout.setSpacing(6)
        header = QHBoxLayout()
        header.setSpacing(8)
        self.dot = ColorDot("sticky-note", None, self)
        header.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignTop)
        names = QVBoxLayout()
        names.setSpacing(0)
        self.author = label("", "", wrap=True)
        self.author.setTextFormat(Qt.TextFormat.PlainText)
        self.author.setStyleSheet("font-weight: 600;")
        names.addWidget(self.author)
        self.meta = label("", "caption", wrap=True)
        names.addWidget(self.meta)
        header.addLayout(names, 1)
        close = IconButton("x", self.tr("Ocultar"), self, size=26, icon_size=14)
        close.clicked.connect(self.closed)
        header.addWidget(close, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(header)
        self.body = label("", "body", wrap=True)
        self.body.setTextFormat(Qt.TextFormat.PlainText)
        self.body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.body)
        self.replies = label("", "caption", wrap=True)
        layout.addWidget(self.replies)
        more = Button(self.tr("Abrir en el panel"), "link")
        more.setToolTip(self.tr("También con doble clic en la nota"))
        more.clicked.connect(self.panelRequested)
        layout.addWidget(more, 0, Qt.AlignmentFlag.AlignLeft)
        self.setFixedWidth(self.WIDTH)
        self.hide()

    def set_comment(self, comment: core_comments.Comment) -> None:
        self.dot.color = QColor.fromRgbF(*comment.color) if comment.color else None
        self.dot.update()
        self.author.setText(comment.author or self.tr("Sin autor"))
        self.meta.setText(comment.modified)
        self.meta.setVisible(bool(comment.modified))
        self.body.setText(comment.content)
        self.body.setVisible(bool(comment.content))
        count = CommentsPanel._count_replies(comment)
        self.replies.setText(self.tr("{0} respuestas").format(count) if count > 1
                             else self.tr("1 respuesta") if count == 1 else "")
        self.replies.setVisible(count > 0)
        self.adjustSize()


class CommentsPanel(QWidget):
    """Lista de comentarios del documento agrupados por página."""

    commentActivated = Signal(int, QRectF)
    countChanged = Signal(int)
    notePlacementRequested = Signal()
    """«Añadir nota»: hay que elegir en la página dónde va."""
    noteColorChanged = Signal(str)
    """El color que se está eligiendo para la nota (para la marca en la página)."""
    noteFinished = Signal()
    """La nota se ha creado o se ha cancelado: se deja de elegir sitio."""

    def __init__(self, document: PdfDocument, current_page, parent=None):
        super().__init__(parent)
        self.document = document
        self.current_page = current_page
        self._dirty = True
        self._pending_edit: int | None = None
        self._pending_reveal: int | None = None
        self._cards: dict[int, CommentCard] = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.add_button = Button(self.tr("Comentar esta página"), "", "message-square-plus")
        self.add_button.clicked.connect(self.start_page_comment)
        buttons.addWidget(self.add_button, 1)
        self.note_button = Button(self.tr("Añadir nota"), "", "sticky-note")
        self.note_button.setToolTip(self.tr("Haz clic en la página donde quieras la nota (N)"))
        self.note_button.clicked.connect(self.notePlacementRequested)
        buttons.addWidget(self.note_button, 1)
        layout.addLayout(buttons)
        self._note_place: tuple[int, QPointF] | None = None
        self._composer_page = 0
        self._signature = None
        """Lo que se ve en la lista: si al cambiar el documento sigue igual, no se rehace."""
        self.composer_slot = QVBoxLayout()
        layout.addLayout(self.composer_slot)
        self._composer: Composer | None = None

        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body = QWidget()
        self.list_layout = QVBoxLayout(self.body)
        self.list_layout.setContentsMargins(0, 0, 4, 0)
        self.list_layout.setSpacing(8)
        self.scroll.setWidget(self.body)
        layout.addWidget(self.scroll, 1)

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(120)
        self._refresh_timer.timeout.connect(self._refresh_if_shown)
        document.changed.connect(self._on_changed)
        # Método (no lambda): Qt lo desconecta solo cuando se destruye el panel.
        theme.manager().changed.connect(self._on_theme_changed)

    # ---------- actualización ----------
    def _on_theme_changed(self) -> None:
        self._signature = None  # mismos comentarios, otros colores: se rehace igual
        self._mark_dirty()

    def _shown(self) -> bool:
        """Visible y con anchura: plegado en el divisor no hace falta reconstruir la lista."""
        return self.isVisible() and self.width() > 0

    def _on_changed(self, pages) -> None:
        if pages is None and self._composer is not None:
            # Páginas borradas, deshacer...: el campo se cierra solo si su página ya no existe.
            page = self._note_place[0] if self._note_place is not None else self._composer_page
            if page >= self.document.page_count:
                self._close_composer()
        self._mark_dirty()

    def _mark_dirty(self) -> None:
        self._dirty = True
        if self._shown():
            self._refresh_timer.start()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._dirty and self._shown():
            # Un momento después, no ya: al abrirse la pestaña el panel aún no tiene su ancho (cerrado es 0), y
            # hacer aquí la lista retrasaba la primera página (más de 3 s con cientos de comentarios) para nada.
            self._refresh_timer.start()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._dirty and self._shown():
            self._refresh_timer.start()

    def _refresh_if_shown(self) -> None:
        if self._dirty and self._shown():
            self.refresh()

    def refresh(self) -> None:
        self._refresh_timer.stop()
        self._dirty = False
        try:
            comments = core_comments.list_comments(self.document.doc)
        except Exception:
            comments = []
        signature = self._signature_of(comments)
        if signature == self._signature and self._pending_edit is None and self._pending_reveal is None:
            # Se ha dibujado o movido otra cosa: la lista es la misma (con cientos de comentarios, rehacerla tarda).
            return
        self._signature = signature
        # Lo que se está escribiendo en una tarjeta (responder, editar) sigue ahí después.
        writing = {card.comment.xref: state for card in self.body.findChildren(CommentCard)
                   if (state := card.composer_state()) is not None}
        while self.list_layout.count():
            item = self.list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        self._cards = {}
        total = sum(1 + self._count_replies(c) for c in comments)
        self.countChanged.emit(total)
        if not comments:
            empty = QWidget()
            empty_layout = QVBoxLayout(empty)
            empty_layout.setContentsMargins(8, 32, 8, 8)
            glyph = QLabel()
            glyph.setPixmap(icons.pixmap("messages-square", 32, icons.ROLE_MUTED, self.devicePixelRatioF()))
            glyph.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty_layout.addWidget(glyph)
            text = label(self.tr("Aún no hay comentarios. Añade una nota en la página o comenta esta página. "
                                 "Los comentarios no se imprimen ni se exportan."), "muted", wrap=True)
            text.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty_layout.addWidget(text)
            self.list_layout.addWidget(empty)
            self.list_layout.addStretch(1)
            return
        current_page = -1
        target_card: CommentCard | None = None
        for comment in comments:
            if comment.page != current_page:
                current_page = comment.page
                self.list_layout.addWidget(SectionLabel(self.tr("Página {0}").format(current_page + 1)))
            card = CommentCard(comment)
            self._cards[comment.xref] = card
            card.activated.connect(lambda c: self.commentActivated.emit(c.page, QRectF(c.rect.x0, c.rect.y0, c.rect.width, c.rect.height)))
            card.editRequested.connect(self._edit)
            card.replyRequested.connect(self._reply)
            card.deleteRequested.connect(self._delete)
            card.colorRequested.connect(self._recolor)
            self.list_layout.addWidget(card)
            if self._pending_edit is not None and comment.xref == self._pending_edit:
                target_card = card
        self.list_layout.addStretch(1)
        for card in self.body.findChildren(CommentCard):
            if card.comment.xref in writing:
                card.restore_composer(*writing[card.comment.xref])
        if target_card is not None:
            self._pending_edit = None
            QTimer.singleShot(0, lambda: (self.scroll.ensureWidgetVisible(target_card), target_card.start_edit()))
        elif self._pending_reveal is not None:
            xref, self._pending_reveal = self._pending_reveal, None
            QTimer.singleShot(0, lambda: self.reveal_comment(xref))

    @staticmethod
    def _signature_of(comments) -> tuple:
        def one(comment) -> tuple:
            rect = tuple(round(v, 1) for v in comment.rect)
            return (comment.page, comment.xref, comment.content, comment.author, comment.modified, comment.color,
                    rect, tuple(one(reply) for reply in comment.replies))

        return tuple(one(comment) for comment in comments)

    @staticmethod
    def _count_replies(comment) -> int:
        return sum(1 + CommentsPanel._count_replies(r) for r in comment.replies)

    def reveal_comment_later(self, xref: int) -> None:
        """Enseña el comentario `xref` (lo trae a la vista y lo marca) en cuanto esté en la lista."""
        if not self._dirty and self._shown() and xref in self._cards:
            self.reveal_comment(xref)
            return
        self._pending_reveal = xref
        self._dirty = True
        if self._shown():
            self.refresh()

    def reveal_comment(self, xref: int) -> None:
        card = self._cards.get(xref)
        for other in self._cards.values():
            if other.property("current") and other is not card:
                other.setProperty("current", False)
                other.style().polish(other)
        if card is None:
            return
        card.setProperty("current", True)
        card.style().polish(card)
        self.scroll.ensureWidgetVisible(card, 0, 24)

    def current_comment(self) -> int | None:
        """xref del comentario marcado en la lista (el que se ha abierto desde la página)."""
        return next((xref for xref, card in self._cards.items() if card.property("current")), None)

    def edit_comment_later(self, xref: int) -> None:
        """Abre el editor del comentario `xref` en cuanto aparezca en la lista."""
        self._pending_edit = xref
        self._dirty = True
        if self._shown():
            self.refresh()

    # ---------- acciones ----------
    def _apply(self, label_text: str, page: int, operation) -> object:
        try:
            return self.document.edit(label_text, lambda doc: operation(doc[page]), pages=[page])
        except BlackPdfError as exc:
            show_error(self, exc)
        return None

    def _edit(self, comment, text: str) -> None:
        self._apply(self.tr("Editar comentario"), comment.page,
                    lambda page: core_comments.set_comment(page, comment.xref, text, settings().author_name))

    def _reply(self, comment, text: str) -> None:
        self._apply(self.tr("Responder comentario"), comment.page,
                    lambda page: core_comments.add_reply(page, comment.xref, text, settings().author_name))

    def _recolor(self, comment, value: str) -> None:
        color = QColor(value)
        rgb = (color.redF(), color.greenF(), color.blueF())
        self._apply(self.tr("Color de la nota"), comment.page,
                    lambda page: core_edit.restyle(page, comment.xref, color=rgb))

    def _delete(self, comment) -> None:
        self._apply(self.tr("Eliminar comentario"), comment.page,
                    lambda page: core_comments.delete_comment(page, comment.xref))

    def start_note(self, page: int, point: QPointF) -> None:
        """Escribir la nota que va en `point` (o cambiarla de sitio, si ya se estaba escribiendo una)."""
        from .interaction import load_style

        title = self.tr("Nota en la página {0}").format(page + 1)
        if self._composer is not None and self._composer.color_button is not None:
            self._note_place = (page, QPointF(point))
            self._composer.set_title(title)
            self._composer.focus()
            return
        self._close_composer()
        self._note_place = (page, QPointF(point))
        composer = Composer(self.tr("Escribe la nota"), self.tr("Añadir nota"), "", self,
                            color=load_style("note").color, title=title)
        composer.submitted.connect(self._add_note)
        composer.cancelled.connect(self._close_composer)
        composer.color_button.colorChanged.connect(self.noteColorChanged)
        self.composer_slot.addWidget(composer)
        self._composer = composer
        QTimer.singleShot(0, composer.focus)

    def _add_note(self, text: str) -> None:
        from .interaction import load_style, save_style

        if self._note_place is None or self._composer is None or self._composer.color_button is None:
            return
        page, point = self._note_place
        style = load_style("note")
        style.color = self._composer.color_button.color()
        save_style("note", style)  # la próxima nota, del mismo color
        self._close_composer()
        rgb = style.rgb()
        xref = self._apply(self.tr("Añadir nota"), page, lambda pg: core_comments.add_page_comment(
            pg, text, settings().author_name, (point.x(), point.y()), rgb, icon="Note"))
        if xref:
            self.reveal_comment_later(xref)

    def start_page_comment(self) -> None:
        page = self.current_page()
        if self._composer is not None and self._composer.color_button is None:
            self._composer.focus()
            return
        self._close_composer()
        composer = Composer(self.tr("Comentario para la página {0}").format(page + 1), self.tr("Comentar"), "", self)
        composer.submitted.connect(lambda text: self._add_page_comment(page, text))
        composer.cancelled.connect(self._close_composer)
        self.composer_slot.addWidget(composer)
        self._composer = composer
        self._composer_page = page
        QTimer.singleShot(0, composer.focus)

    def writing_note(self) -> bool:
        """Se está escribiendo una nota nueva (con su sitio ya elegido o por elegir)."""
        return self._note_place is not None

    def cancel_note(self) -> None:
        if self._note_place is not None:
            self._close_composer()

    def _close_composer(self) -> None:
        note = self._note_place is not None
        self._note_place = None
        if self._composer is not None:
            self._composer.hide()
            self._composer.deleteLater()
            self._composer = None
        if note:
            self.noteFinished.emit()

    def _add_page_comment(self, page: int, text: str) -> None:
        self._close_composer()
        self._apply(self.tr("Comentar página"), page,
                    lambda pg: core_comments.add_page_comment(pg, text, settings().author_name))
