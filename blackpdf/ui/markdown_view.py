"""Vista de lectura de Markdown (.md), como la vista previa de un editor de código.

El texto se muestra formateado y seguido, sin páginas, con los colores del tema. Los enlaces
funcionan (a la web, a otro título y a otros archivos) y la vista se actualiza sola cuando el
archivo cambia. «Exportar a PDF» lo maqueta en páginas A4.
"""

from __future__ import annotations

import html as html_text
import re
from pathlib import Path

from PySide6.QtCore import QFileSystemWatcher, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QImage, QImageReader, QKeySequence, QShortcut, QTextDocument
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ..core.errors import BlackPdfError
from ..core.files import unique_path
from ..core.markdown import MARKDOWN_EXTENSIONS, to_html
from . import icons, tasks, theme
from .errors import show_crash, show_error
from .settings import settings
from .widgets import Button, IconButton, Toast, label, pdf_filter

COLUMN = 980
"""Anchura máxima de la columna, en píxeles (la de GitHub): con líneas más largas cuesta seguir la lectura."""
RELAYOUT_STEP = 40
"""Lo que tiene que cambiar el ancho para volver a ajustar las imágenes. Menos que eso es la barra de
desplazamiento, que aparece o desaparece al poner el texto: volver a ponerlo la haría parpadear sin fin."""
BASE_FONT = 15
ZOOM_STEPS = (0.75, 0.85, 1.0, 1.15, 1.3, 1.5, 1.75, 2.0)


def read_markdown(path: str) -> str:
    """El texto del archivo (UTF-8, UTF-16 o latin-1)."""
    from ..core import markdown

    return markdown._read_text(Path(path))


class _Reader(QTextBrowser):
    """El texto formateado, en una columna centrada."""

    columnChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setOpenLinks(False)
        self.setFrameShape(QTextBrowser.Shape.NoFrame)
        self.folder = Path.cwd()
        self._column = 0

    def image_path(self, source: str) -> Path | None:
        """El archivo de una imagen con ruta relativa al Markdown (las de internet no se cargan)."""
        url = QUrl(source)
        if url.scheme() and not url.isLocalFile():
            return None
        path = Path(url.toLocalFile() if url.isLocalFile() else QUrl.fromPercentEncoding(source.encode()))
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
            width = self.text_width()
            if not image.isNull() and image.width() > width:
                image = image.scaledToWidth(width, Qt.TransformationMode.SmoothTransformation)
            return None if image.isNull() else image
        return super().loadResource(kind, url)

    def resizeEvent(self, event) -> None:
        side = max(theme.space(6), (self.width() - COLUMN) // 2)
        self.setViewportMargins(side, 0, side, 0)
        super().resizeEvent(event)
        if self.viewport().width() != self._column:
            self._column = self.viewport().width()
            self.columnChanged.emit()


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

        bar = QWidget(self)
        bar_layout = QHBoxLayout(bar)
        bar_layout.setContentsMargins(theme.space(4), theme.space(2), theme.space(3), theme.space(2))
        bar_layout.setSpacing(theme.space(2))
        glyph = QLabel(bar)
        glyph.setPixmap(icons.pixmap("file-text", 18, icons.ROLE_MUTED, self.devicePixelRatioF()))
        bar_layout.addWidget(glyph)
        self.caption = label(self.tr("Markdown  ·  se actualiza al guardar el archivo"), "muted")
        bar_layout.addWidget(self.caption, 1)
        self.find_edit = QLineEdit(bar)
        self.find_edit.setPlaceholderText(self.tr("Buscar en el texto"))
        self.find_edit.setClearButtonEnabled(True)
        self.find_edit.setFixedWidth(theme.space(60))
        self.find_edit.returnPressed.connect(lambda: self.find_next(backwards=False))
        self.find_edit.textChanged.connect(lambda _text: self.find_next(backwards=False, restart=True))
        self.find_edit.setVisible(False)
        bar_layout.addWidget(self.find_edit)
        self.find_button = IconButton("search", self.tr("Buscar (Ctrl+F)"), bar)
        self.find_button.clicked.connect(self.find)
        bar_layout.addWidget(self.find_button)
        self.export_button = Button(self.tr("Exportar a PDF"), "ghost", "file-output", bar)
        self.export_button.clicked.connect(self.save_as)
        bar_layout.addWidget(self.export_button)
        layout.addWidget(bar)

        self.browser = _Reader(self)
        self.browser.document().setDocumentMargin(theme.space(6))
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

    def render(self) -> None:
        if not self.isVisible():
            self._pending = True
            return
        self._pending = False
        self._rendered_width = self.browser.text_width()
        bar = self.browser.verticalScrollBar()
        ratio = bar.value() / bar.maximum() if bar.maximum() else 0.0
        body, title = to_html(self.text, local_links=True)
        self.title = title or Path(self.path).name
        p = theme.current()
        # Como una hoja: el fondo del texto, sin el marco ni el borde de foco de los campos de texto.
        self.browser.setStyleSheet(f"QTextBrowser {{ background: {p.surface}; border: none; }}")
        document = self.browser.document()
        document.setDefaultStyleSheet(self._css())
        self.browser.setHtml(self._for_qt(body))
        bar.setValue(round(ratio * bar.maximum()))

    def _css(self) -> str:
        p = theme.current()
        size = BASE_FONT * ZOOM_STEPS[self._zoom]
        return f"""
            body {{ color: {p.text}; font-family: '{theme.FONT_FAMILY}'; font-size: {size:.0f}px; }}
            p, li {{ line-height: 150%; }}
            h1 {{ font-size: {size * 1.9:.0f}px; font-weight: 700; margin-top: {size:.0f}px; }}
            h2 {{ font-size: {size * 1.45:.0f}px; font-weight: 700; margin-top: {size * 1.4:.0f}px; }}
            h3 {{ font-size: {size * 1.2:.0f}px; font-weight: 600; margin-top: {size * 1.2:.0f}px; }}
            h4, h5, h6 {{ font-size: {size:.0f}px; font-weight: 600; }}
            a {{ color: {p.accent}; text-decoration: none; }}
            code {{ font-family: monospace; font-size: {size * 0.88:.0f}px; background-color: {p.surface_alt}; }}
            pre {{ font-family: monospace; font-size: {size * 0.85:.0f}px; }}
            th {{ font-weight: 600; background-color: {p.surface_alt}; }}
        """

    def _for_qt(self, body: str) -> str:
        """Lo que el texto enriquecido de Qt no sabe hacer solo: anclas, bloques de código y citas con
        fondo y margen, tablas con bordes y casillas de tareas."""
        p = theme.current()
        body = re.sub(r'<h([1-6]) id="([^"]+)">', r'<h\1><a name="\2"></a>', body)
        body = re.sub(r"<img\b[^>]*>", self._fit_image, body)
        body = re.sub(r"<pre><code[^>]*>", (
            f'<table width="100%" cellspacing="0" cellpadding="12" style="background-color:{p.surface_alt};'
            f' margin-top:4px; margin-bottom:12px;"><tr><td><pre style="margin:0">'), body)
        body = body.replace("</code></pre>", "</pre></td></tr></table>")
        body = body.replace("<blockquote>", (
            f'<table cellspacing="0" cellpadding="0" style="margin-bottom:12px;"><tr>'
            f'<td width="3" style="background-color:{p.border_strong};"></td>'
            f'<td style="padding-left:14px; color:{p.text_secondary};">'))
        body = body.replace("</blockquote>", "</td></tr></table>")
        body = body.replace("<table>", (
            f'<table cellspacing="0" cellpadding="6" style="border-collapse:collapse; border-color:{p.border};'
            f' border-style:solid; border-width:1px; margin-bottom:12px;">'))
        body = re.sub(r"<li>(<p>)?\[ \] ", lambda m: f"<li>{m.group(1) or ''}☐ ", body)
        body = re.sub(r"<li>(<p>)?\[[xX]\] ", lambda m: f"<li>{m.group(1) or ''}☑ ", body)
        return body or f"<p style='color:{p.text_muted}'>{html_text.escape(self.tr('El archivo está vacío.'))}</p>"

    def _fit_image(self, match: re.Match) -> str:
        """Cada imagen, como mucho del ancho del texto (Qt no entiende anchos en porcentaje como «49%»)."""
        tag = match.group(0)
        source = re.search(r'\bsrc="([^"]*)"', tag)
        path = self.browser.image_path(html_text.unescape(source.group(1))) if source else None
        if path is None:
            return tag
        available = self.browser.text_width()
        percent = re.search(r'\bwidth="(\d+(?:\.\d+)?)%"', tag)
        pixels = re.search(r'\bwidth="(\d+)"', tag)
        if percent:
            width = int(available * float(percent.group(1)) / 100) - 4
        else:
            natural = QImageReader(str(path)).size().width()
            width = min(int(pixels.group(1)) if pixels else natural, available) if natural > 0 else 0
        tag = re.sub(r'\s(width|height)="[^"]*"', "", tag)
        return tag.replace("<img", f'<img width="{width}"', 1) if width > 0 else tag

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

    def zoom_in(self) -> None:
        self._set_zoom(self._zoom + 1)

    def zoom_out(self) -> None:
        self._set_zoom(self._zoom - 1)

    def _set_zoom(self, step: int) -> None:
        step = max(0, min(len(ZOOM_STEPS) - 1, step))
        if step != self._zoom:
            self._zoom = step
            self.render()

    def wheelEvent(self, event) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.zoom_in() if event.angleDelta().y() > 0 else self.zoom_out()
            event.accept()
            return
        super().wheelEvent(event)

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
