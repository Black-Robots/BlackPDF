"""Vista de lectura de Markdown (.md), como la vista previa de un editor de código.

El texto se muestra formateado y seguido, sin páginas, con los colores del tema. Los enlaces
funcionan (a la web, a otro título y a otros archivos) y la vista se actualiza sola cuando el
archivo cambia. «Exportar a PDF» lo maqueta en páginas A4.
"""

from __future__ import annotations

import html as html_text
import re
from pathlib import Path

from PySide6.QtCore import QFileSystemWatcher, QPoint, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QDesktopServices,
    QImage,
    QImageReader,
    QKeySequence,
    QShortcut,
    QTextCursor,
    QTextDocument,
    QTextLength,
    QTextOption,
)
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSizePolicy,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ..core.errors import BlackPdfError
from ..core.files import unique_path
from ..core.markdown import MARKDOWN_EXTENSIONS, to_html
from . import formatting, icons, tasks, theme
from .errors import show_crash, show_error
from .settings import settings
from .keys import shortcut_text
from .widgets import Button, IconButton, Toast, label, pdf_filter, separator

PADDING = 26
"""Margen a los lados del texto, en píxeles: el de la vista previa de VS Code, que usa todo el ancho."""
LIST_INDENT = 28
"""Sangría de cada nivel de lista, en píxeles."""
WHEEL_STEP = 120
"""Un clic de la rueda. Un touchpad manda muchos movimientos pequeños: se suman hasta hacer un paso de zoom."""
RELAYOUT_STEP = 40
"""Lo que tiene que cambiar el ancho para volver a ajustar las imágenes. Menos que eso es la barra de
desplazamiento, que aparece o desaparece al poner el texto: volver a ponerlo la haría parpadear sin fin."""
BASE_FONT = 14
"""Como la vista previa de VS Code: letra de 14 px y 22 px de línea."""
HEADINGS = {1: 2.0, 2: 1.5, 3: 1.25, 4: 1.0, 5: 0.875, 6: 0.85}
"""Tamaño de cada nivel de título respecto al texto (los de VS Code y GitHub)."""
ZOOM_STEPS = (0.5, 0.6, 0.7, 0.8, 0.9, 1.0, 1.1, 1.25, 1.4, 1.6, 1.8, 2.0, 2.5, 3.0)


def read_markdown(path: str) -> str:
    """El texto del archivo (UTF-8, UTF-16 o latin-1)."""
    from ..core import markdown

    return markdown._read_text(Path(path))


class _Reader(QTextBrowser):
    """El texto formateado, de lado a lado, como la vista previa de VS Code."""

    columnChanged = Signal()
    zoomRequested = Signal(int, QPoint)
    """+1 acercar, -1 alejar, 0 volver al tamaño normal; y el punto que se queda quieto (el del ratón)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setOpenLinks(False)
        self.setFrameShape(QTextBrowser.Shape.NoFrame)
        self.folder = Path.cwd()
        self._column = 0
        self._wheel = 0
        self.image_widths: dict[str, int] = {}
        """Ancho de cada imagen con el zoom actual, por su dirección (con «?zoom=» para no reusar la anterior)."""

    def image_path(self, source: str) -> Path | None:
        """El archivo de una imagen con ruta relativa al Markdown (las de internet no se cargan)."""
        url = QUrl(source)
        if url.scheme() and not url.isLocalFile():
            return None
        path = Path(url.toLocalFile() if url.isLocalFile() else QUrl.fromPercentEncoding(url.path().encode()))
        return path if path.is_absolute() else self.folder / path

    def text_width(self) -> int:
        """Lo que mide de ancho el texto: la columna menos los márgenes del documento y el sitio de la barra
        de desplazamiento (así una imagen no se sale aunque la barra aparezca después)."""
        bar = self.verticalScrollBar().sizeHint().width()
        return max(80, self.viewport().width() - 2 * int(self.document().documentMargin()) - bar - 4)

    def loadResource(self, kind: int, url: QUrl):
        if kind == QTextDocument.ResourceType.ImageResource.value:
            path = self.image_path(url.toString())
            if path is None:
                return None
            image = QImage(str(path))
            if image.isNull():
                return None
            # Escalada desde el original al ancho que tendrá con el zoom: nítida también al acercar.
            width = self.image_widths.get(url.toString())
            if width and width != image.width():
                image = image.scaledToWidth(width, Qt.TransformationMode.SmoothTransformation)
            return image
        return super().loadResource(kind, url)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.viewport().width() != self._column:
            self._column = self.viewport().width()
            self.columnChanged.emit()

    # El zoom propio de Qt solo cambia la letra por defecto, y aquí cada tamaño va en el estilo: el zoom
    # lo hace la pestaña (Ctrl+rueda, Ctrl+más, Ctrl+menos y Ctrl+0).
    def wheelEvent(self, event) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self._wheel += event.angleDelta().y()
            while abs(self._wheel) >= WHEEL_STEP:
                step = 1 if self._wheel > 0 else -1
                self._wheel -= step * WHEEL_STEP
                self.zoomRequested.emit(step, event.position().toPoint())
            event.accept()
            return
        self._wheel = 0
        super().wheelEvent(event)

    def _zoom_key(self, event) -> int | None:
        if event.matches(QKeySequence.StandardKey.ZoomIn) or (
                event.modifiers() & Qt.KeyboardModifier.ControlModifier and event.key() in (Qt.Key.Key_Plus, Qt.Key.Key_Equal)):
            return 1
        if event.matches(QKeySequence.StandardKey.ZoomOut) or (
                event.modifiers() & Qt.KeyboardModifier.ControlModifier and event.key() == Qt.Key.Key_Minus):
            return -1
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier and event.key() == Qt.Key.Key_0:
            return 0
        return None

    def event(self, event) -> bool:
        # Antes que los atajos de la ventana y que el zoom propio del cuadro de texto.
        if event.type() == event.Type.ShortcutOverride and self._zoom_key(event) is not None:
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event) -> None:
        step = self._zoom_key(event)
        if step is not None:
            self.zoomRequested.emit(step, QPoint(0, 0))
            event.accept()
            return
        super().keyPressEvent(event)


class MarkdownTab(QWidget):
    """Pestaña con un archivo Markdown para leerlo."""

    openRequested = Signal(list)

    def __init__(self, path: str, parent=None):
        super().__init__(parent)
        self.path = str(Path(path).resolve())
        self._zoom = ZOOM_STEPS.index(1.0)
        self._export_task = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # La barra, como la de los PDF: a la izquierda qué es; en el centro, el zoom; a la derecha, buscar y exportar.
        bar = QFrame(self)
        bar.setObjectName("DocToolbar")
        bar.setFixedHeight(48)
        bar_layout = QHBoxLayout(bar)
        bar_layout.setContentsMargins(theme.space(3), 0, theme.space(3), 0)
        bar_layout.setSpacing(theme.space(1))
        # Los dos lados miden lo mismo: así el zoom queda justo en el centro, tenga cada lado lo que tenga.
        left, right = QWidget(bar), QWidget(bar)
        for side in (left, right):
            side.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        left_layout, right_layout = QHBoxLayout(left), QHBoxLayout(right)
        for side_layout in (left_layout, right_layout):
            side_layout.setContentsMargins(0, 0, 0, 0)
            side_layout.setSpacing(theme.space(1))
        glyph = QLabel(left)
        glyph.setPixmap(icons.pixmap("file-text", 18, icons.ROLE_MUTED, self.devicePixelRatioF()))
        left_layout.addWidget(glyph)
        left_layout.addSpacing(theme.space(1))
        self.caption = label(self.tr("Markdown  ·  se actualiza al guardar el archivo"), "muted")
        self.caption.setMinimumWidth(0)
        left_layout.addWidget(self.caption, 1)
        bar_layout.addWidget(left, 1)
        bar_layout.addSpacing(theme.space(2))

        self.zoom_out_button = self._button("zoom-out", self.tr("Alejar"), self.zoom_out, "Ctrl+-")
        bar_layout.addWidget(self.zoom_out_button)
        self.zoom_box = QComboBox(bar)
        self.zoom_box.setEditable(True)
        self.zoom_box.setFixedWidth(112)
        self.zoom_box.setObjectName("ZoomBox")
        self.zoom_box.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        for value in ZOOM_STEPS:
            self.zoom_box.addItem(formatting.percent(value * 100), value)
        self.zoom_box.activated.connect(lambda index: self._set_zoom(index))
        self.zoom_box.lineEdit().returnPressed.connect(self._zoom_from_text)
        self.zoom_box.lineEdit().setAlignment(Qt.AlignmentFlag.AlignCenter)
        bar_layout.addWidget(self.zoom_box)
        self.zoom_in_button = self._button("zoom-in", self.tr("Acercar"), self.zoom_in, "Ctrl++")
        bar_layout.addWidget(self.zoom_in_button)
        self.fit_button = self._button("move-horizontal", self.tr("Ajustar al ancho de la ventana"), None, "Ctrl+1",
                                       checkable=True)
        self.fit_button.setChecked(settings().markdown_fit_width)
        self.fit_button.toggled.connect(self._fit_toggled)
        bar_layout.addWidget(self.fit_button)
        bar_layout.addSpacing(theme.space(2))
        bar_layout.addWidget(right, 1)

        right_layout.addStretch(1)
        self.find_edit = QLineEdit(right)
        self.find_edit.setPlaceholderText(self.tr("Buscar en el texto"))
        self.find_edit.setClearButtonEnabled(True)
        self.find_edit.setFixedWidth(theme.space(52))
        self.find_edit.returnPressed.connect(lambda: self.find_next(backwards=False))
        self.find_edit.textChanged.connect(lambda _text: self.find_next(backwards=False, restart=True))
        self.find_edit.setVisible(False)
        right_layout.addWidget(self.find_edit)
        self.find_button = self._button("search", self.tr("Buscar"), self.find, "Ctrl+F")
        right_layout.addWidget(self.find_button)
        right_layout.addSpacing(theme.space(1))
        right_layout.addWidget(separator(True))
        right_layout.addSpacing(theme.space(1))
        self.export_button = Button(self.tr("Exportar a PDF"), "ghost", "file-output", right)
        self.export_button.clicked.connect(self.save_as)
        right_layout.addWidget(self.export_button)
        layout.addWidget(bar)

        self.browser = _Reader(self)
        self.browser.document().setDocumentMargin(PADDING)
        self.browser.document().setIndentWidth(LIST_INDENT)
        self.browser.zoomRequested.connect(self._zoom_step)
        self.browser.folder = Path(self.path).parent
        self.browser.anchorClicked.connect(self._follow)
        # Con otra anchura, las imágenes grandes se vuelven a ajustar a la columna.
        self._relayout = QTimer(self)
        self._relayout.setSingleShot(True)
        self._relayout.setInterval(150)
        self._relayout.timeout.connect(self.render)
        self.browser.columnChanged.connect(self._column_changed)
        self._rendered_width = 0
        self._pending = False
        """Hay algo nuevo que poner, pero la pestaña aún no se ve (sin su tamaño, las imágenes saldrían mal)."""
        layout.addWidget(self.browser, 1)
        fit = QShortcut(QKeySequence("Ctrl+1"), self)
        fit.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        fit.activated.connect(self.fit_button.toggle)
        escape = QShortcut(QKeySequence("Escape"), self.find_edit)
        escape.activated.connect(self._close_find)

        self._watcher = QFileSystemWatcher([self.path], self)
        self._watcher.fileChanged.connect(lambda _path: self._reload_timer.start())
        self._reload_timer = QTimer(self)
        self._reload_timer.setSingleShot(True)
        self._reload_timer.setInterval(200)
        self._reload_timer.timeout.connect(self.reload)
        theme.manager().changed.connect(self.render)
        self.text = ""
        self.title = Path(self.path).name
        self._show_zoom()
        self.reload()

    # ---------- contenido ----------
    def reload(self) -> None:
        """Vuelve a leer el archivo (al abrirlo o porque ha cambiado), sin perder por dónde se iba."""
        try:
            self.text = read_markdown(self.path)
        except (OSError, BlackPdfError):
            if not self.text:
                self.text = self.tr("*No se ha podido leer el archivo.*")
        # Los editores guardan a veces escribiendo otro archivo y cambiándole el nombre: se vuelve a vigilar.
        if self.path not in self._watcher.files() and Path(self.path).exists():
            self._watcher.addPath(self.path)
        self.render()

    def _column_changed(self) -> None:
        if not self._pending and abs(self.browser.text_width() - self._rendered_width) >= RELAYOUT_STEP:
            self._relayout.start()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._pending:
            self.render()

    def _anchor(self, point: QPoint) -> tuple[int, int] | None:
        """El carácter que hay en ``point`` (coordenadas de la vista) y a qué altura está de la vista."""
        if not self.browser.document().characterCount() > 1:
            return None
        cursor = self.browser.cursorForPosition(point)
        return cursor.position(), self.browser.cursorRect(cursor).top()

    def _restore(self, anchor: tuple[int, int] | None) -> None:
        """Vuelve a poner ese carácter a la misma altura: lo que se miraba no se mueve."""
        if anchor is None:
            return
        position, top = anchor
        cursor = QTextCursor(self.browser.document())
        cursor.setPosition(min(position, self.browser.document().characterCount() - 1))
        bar = self.browser.verticalScrollBar()
        bar.setValue(bar.value() + self.browser.cursorRect(cursor).top() - top)

    def render(self, point: QPoint | None = None) -> None:
        """Pone el texto. Lo que había en ``point`` (por defecto, arriba del todo) se queda donde estaba."""
        if not self.isVisible():
            self._pending = True
            return
        self._pending = False
        anchor = self._anchor(point if point is not None else QPoint(0, 0))
        zoom = ZOOM_STEPS[self._zoom]
        self.browser.document().setDocumentMargin(round(PADDING * zoom))
        self.browser.document().setIndentWidth(round(LIST_INDENT * zoom))
        self._rendered_width = self.browser.text_width()
        body, title = to_html(self.text, local_links=True)
        self.title = title or Path(self.path).name
        p = theme.current()
        # Como una hoja: el fondo del texto, sin el marco ni el borde de foco de los campos de texto.
        self.browser.setStyleSheet(f"QTextBrowser {{ background: {p.surface}; border: none; }}")
        document = self.browser.document()
        document.setDefaultStyleSheet(self._css())
        fit = self.fit_button.isChecked()
        # Ajustado al ancho, una palabra o una dirección más larga que la ventana se parte donde haga falta.
        self.browser.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere if fit
                                     else QTextOption.WrapMode.WordWrap)
        self.browser.setHtml(self._for_qt(body))
        if fit:
            self._fit_tables()
        # Antes de volver al sitio, todo maquetado: si no, la barra aún no llega hasta él.
        document.documentLayout().documentSize()
        self._restore(anchor)

    def _fit_tables(self) -> None:
        """Las tablas más anchas que la ventana, a su ancho: el texto de sus celdas se reparte en líneas."""
        document = self.browser.document()
        layout = document.documentLayout()
        available = self.browser.viewport().width() - 2 * document.documentMargin()
        tables, block = {}, document.begin()
        while block.isValid():
            table = QTextCursor(block).currentTable()
            if table is not None:
                tables.setdefault(table.firstPosition(), table)
            block = block.next()
        for table in tables.values():
            if layout.frameBoundingRect(table).width() > available:
                fmt = table.format()
                fmt.setWidth(QTextLength(QTextLength.Type.PercentageLength, 100))
                table.setFormat(fmt)

    def _css(self) -> str:
        p = theme.current()
        size = BASE_FONT * ZOOM_STEPS[self._zoom]
        return f"""
            body {{ color: {p.text}; font-family: '{theme.FONT_FAMILY}'; font-size: {size:.0f}px; }}
            p, li {{ line-height: 157%; }}
            p {{ margin-top: 0px; margin-bottom: {size:.0f}px; }}
            a {{ color: {p.accent}; text-decoration: none; }}
            code {{ font-family: monospace; font-size: {size * 0.88:.0f}px; background-color: {p.surface_alt}; }}
            pre {{ font-family: monospace; font-size: {size * 0.85:.0f}px;
                   white-space: {"pre-wrap" if self.fit_button.isChecked() else "pre"}; }}
            th {{ font-weight: 600; background-color: {p.surface_alt}; }}
        """

    def _for_qt(self, body: str) -> str:
        """Lo que el texto enriquecido de Qt no sabe hacer solo: títulos de cualquier tamaño, anclas,
        bloques de código y citas con fondo y margen, tablas con bordes y casillas de tareas."""
        p = theme.current()

        def px(value: float) -> int:
            """Un espacio (márgenes, rellenos, la barra de las citas) con el zoom: todo crece a la vez."""
            return max(1, round(value * ZOOM_STEPS[self._zoom]))

        body = re.sub(r'<h([1-6])(?: id="([^"]*)")?>(.*?)</h\1>', self._heading, body, flags=re.DOTALL)
        self.browser.image_widths.clear()
        body = re.sub(r"<img\b[^>]*>", self._fit_image, body)
        body = re.sub(r"<pre><code[^>]*>", (
            f'<table width="100%" cellspacing="0" cellpadding="{px(12)}" style="background-color:{p.surface_alt};'
            f' margin-top:{px(4)}px; margin-bottom:{px(12)}px;"><tr><td><pre style="margin:0">'), body)
        body = body.replace("</code></pre>", "</pre></td></tr></table>")
        body = body.replace("<blockquote>", (
            f'<table cellspacing="0" cellpadding="0" style="margin-bottom:{px(12)}px;"><tr>'
            f'<td width="{px(3)}" style="background-color:{p.border_strong};"></td>'
            f'<td style="padding-left:{px(14)}px; color:{p.text_secondary};">'))
        body = body.replace("</blockquote>", "</td></tr></table>")
        body = body.replace("<table>", (
            f'<table cellspacing="0" cellpadding="{px(6)}" style="border-collapse:collapse; border-color:{p.border};'
            f' border-style:solid; border-width:1px; margin-bottom:{px(12)}px;">'))
        body = re.sub(r"<li>(<p>)?\[ \] ", lambda m: f"<li>{m.group(1) or ''}☐ ", body)
        body = re.sub(r"<li>(<p>)?\[[xX]\] ", lambda m: f"<li>{m.group(1) or ''}☑ ", body)
        if not body.strip():
            body = f"<p style='color:{p.text_muted}'>{html_text.escape(self.tr('El archivo está vacío.'))}</p>"
        # El estilo de «body» (letra y su tamaño, que sigue el zoom) solo se aplica si el HTML lo lleva.
        return f"<html><body>{body}</body></html>"

    def _heading(self, match: re.Match) -> str:
        """Un título como un párrafo con su tamaño: Qt pone a los <h1>...<h6> uno fijo, sin hacer caso al
        estilo (y así no seguirían el zoom). Bajo los dos primeros niveles, una línea fina, como en VS Code."""
        level, anchor, content = int(match.group(1)), match.group(2), match.group(3)
        size = BASE_FONT * ZOOM_STEPS[self._zoom]
        px = size * HEADINGS[level]
        target = f'<a name="{anchor}"></a>' if anchor else ""
        paragraph = (f'<p style="font-size:{px:.0f}px; font-weight:600; margin-top:{size * 1.5:.0f}px; '
                     f'margin-bottom:{4 if level <= 2 else size * 0.6:.0f}px; line-height:125%;">{target}{content}</p>')
        if level > 2:
            return paragraph
        return paragraph + (f'<table width="100%" cellspacing="0" cellpadding="0" style="margin-bottom:{size:.0f}px;">'
                            f'<tr><td height="1" style="background-color:{theme.current().border}; font-size:1px;">'
                            f'</td></tr></table>')

    def _fit_image(self, match: re.Match) -> str:
        """Cada imagen, a tamaño normal como mucho del ancho del texto (Qt no entiende anchos en porcentaje como
        «49%»), y con el zoom, más grande o más pequeña, como el texto (si no cabe, se desplaza a los lados)."""
        tag = match.group(0)
        source = re.search(r'\bsrc="([^"]*)"', tag)
        path = self.browser.image_path(html_text.unescape(source.group(1))) if source else None
        if path is None:
            return tag
        zoom = ZOOM_STEPS[self._zoom]
        available = self.browser.text_width()
        percent = re.search(r'\bwidth="(\d+(?:\.\d+)?)%"', tag)
        pixels = re.search(r'\bwidth="(\d+)"', tag)
        if percent:
            base = available * float(percent.group(1)) / 100 - 4
        else:
            natural = QImageReader(str(path)).size().width()
            base = min(int(pixels.group(1)) if pixels else natural, available) if natural > 0 else 0
        width = round(base * zoom)
        if self.fit_button.isChecked():
            # Ajustada al ancho de la ventana: con zoom crece el texto, pero nada se sale por los lados.
            width = min(width, round(available * float(percent.group(1)) / 100) - 4 if percent else available)
        if width <= 0:
            return tag
        address = f"{html_text.unescape(source.group(1))}?zoom={zoom}"
        self.browser.image_widths[address] = width
        tag = re.sub(r'\s(width|height|src)="[^"]*"', "", tag)
        return tag.replace("<img", f'<img src="{html_text.escape(address)}" width="{width}"', 1)

    # ---------- enlaces ----------
    def _follow(self, url: QUrl) -> None:
        text = url.toString()
        if text.startswith("#"):
            self.browser.scrollToAnchor(url.fragment())
            return
        if url.scheme() in ("http", "https", "mailto"):
            QDesktopServices.openUrl(url)
            return
        if url.scheme():
            return  # «javascript:», «file:»...: no se sigue nada que no sea un archivo junto a este.
        target = (Path(self.path).parent / QUrl.fromPercentEncoding(url.path().encode())).resolve()
        if not target.exists():
            Toast.show_message(self, self.tr("No se encuentra «{0}»").format(target.name), kind="warning")
            return
        if target.resolve() == Path(self.path) and url.fragment():
            self.browser.scrollToAnchor(url.fragment())
        elif target.suffix.lower() in MARKDOWN_EXTENSIONS or target.suffix.lower() == ".pdf":
            self.openRequested.emit([str(target)])
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    # ---------- acciones (las llama la ventana: Ctrl+F, zoom, guardar como) ----------
    def find(self) -> None:
        self.find_edit.setVisible(True)
        self.find_edit.setFocus()
        self.find_edit.selectAll()

    def _close_find(self) -> None:
        self.find_edit.setVisible(False)
        self.browser.setFocus()

    def find_next(self, backwards: bool = False, restart: bool = False) -> bool:
        text = self.find_edit.text()
        if not text:
            return False
        if restart:
            cursor = self.browser.textCursor()
            cursor.setPosition(cursor.selectionStart())
            self.browser.setTextCursor(cursor)
        flags = QTextDocument.FindFlag.FindBackward if backwards else QTextDocument.FindFlag(0)
        if self.browser.find(text, flags):
            return True
        # Al llegar al final, se sigue desde el principio.
        cursor = self.browser.textCursor()
        cursor.movePosition(cursor.MoveOperation.End if backwards else cursor.MoveOperation.Start)
        self.browser.setTextCursor(cursor)
        return self.browser.find(text, flags)

    def _button(self, icon: str, tip: str, slot, shortcut: str = "", checkable: bool = False) -> IconButton:
        """Un botón de la barra, como los de los PDF: con su atajo en la ayuda."""
        button = IconButton(icon, f"{tip} ({shortcut_text(shortcut)})" if shortcut else tip, self, checkable=checkable)
        if slot is not None:
            button.clicked.connect(slot)
        return button

    def _zoom_from_text(self) -> None:
        """Un porcentaje escrito a mano: el paso de zoom más cercano."""
        digits = re.sub(r"[^\d.,]", "", self.zoom_box.currentText()).replace(",", ".")
        try:
            wanted = float(digits) / 100
        except ValueError:
            self._show_zoom()
            return
        self._set_zoom(min(range(len(ZOOM_STEPS)), key=lambda index: abs(ZOOM_STEPS[index] - wanted)))
        self._show_zoom()

    def _show_zoom(self) -> None:
        self.zoom_box.blockSignals(True)
        self.zoom_box.setCurrentIndex(self._zoom)
        self.zoom_box.setEditText(formatting.percent(ZOOM_STEPS[self._zoom] * 100))
        self.zoom_box.blockSignals(False)
        self.zoom_out_button.setEnabled(self._zoom > 0)
        self.zoom_in_button.setEnabled(self._zoom < len(ZOOM_STEPS) - 1)

    def _fit_toggled(self, on: bool) -> None:
        settings().markdown_fit_width = on
        self.render()

    def zoom_in(self) -> None:
        self._set_zoom(self._zoom + 1)

    def zoom_out(self) -> None:
        self._set_zoom(self._zoom - 1)

    def zoom_reset(self) -> None:
        self._set_zoom(ZOOM_STEPS.index(1.0))

    def _zoom_step(self, step: int, point: QPoint) -> None:
        self._set_zoom(ZOOM_STEPS.index(1.0) if step == 0 else self._zoom + step, point)

    def _set_zoom(self, step: int, point: QPoint | None = None) -> None:
        """Con la rueda, se queda quieto lo que hay bajo el ratón; con el teclado, la línea de arriba."""
        step = max(0, min(len(ZOOM_STEPS) - 1, step))
        if step != self._zoom:
            self._zoom = step
            self.render(point)
        self._show_zoom()

    def save_as(self) -> None:
        """Exportar a PDF (páginas A4), en otro proceso: un archivo largo tarda un poco."""
        if self._export_task is not None:
            return
        suggested = unique_path(Path(self.path).with_suffix(".pdf"))
        output, _ = QFileDialog.getSaveFileName(self, self.tr("Exportar a PDF"), str(suggested), pdf_filter())
        if not output:
            return
        if not output.lower().endswith(".pdf"):
            output += ".pdf"
        settings().last_directory = output
        self.export_button.setEnabled(False)
        task = tasks.start("blackpdf.core.markdown:export_pdf", self.path, output)
        task.signals.succeeded.connect(self._exported)
        task.signals.failed.connect(self._export_failed)
        task.signals.crashed.connect(lambda details: show_crash(self, details))
        task.signals.finished.connect(self._export_finished)
        self._export_task = task

    def _exported(self, result) -> None:
        path = str(result)
        Toast.show_message(self, self.tr("Exportado como «{0}»").format(Path(path).name), self.tr("Abrir"),
                           lambda: self.openRequested.emit([path]), kind="success")

    def _export_failed(self, exc) -> None:
        show_error(self, exc)

    def _export_finished(self) -> None:
        self._export_task = None
        self.export_button.setEnabled(True)

    def shutdown(self) -> None:
        """La pestaña se cierra: deja de seguir el tema y el archivo (después ya no existe para pintarse)."""
        try:
            theme.manager().changed.disconnect(self.render)
        except (RuntimeError, TypeError):
            pass
        self._reload_timer.stop()
        self._relayout.stop()
        self._watcher.removePaths(self._watcher.files())

    def sizeHint(self) -> QSize:
        return QSize(1000, 760)
