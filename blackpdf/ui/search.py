"""Búsqueda de texto incremental con resaltado en el visor."""

from __future__ import annotations

import time

import pymupdf
from PySide6.QtCore import QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMenu, QVBoxLayout, QWidget

from ..core.navigation import looks_scanned, search_page, search_snippet
from . import icons
from .document import PdfDocument
from .viewer import PdfViewer
from .widgets import SHADOW_BOTTOM, SHADOW_SIDE, SHADOW_TOP, Button, FloatingPanel, IconButton

ROW = 44
"""Alto de la fila de búsqueda; la lista de resultados y el aviso de OCR crecen por debajo."""
MAX_SNIPPETS = 400
"""Resultados con su trozo de texto en la lista; los demás, solo con su página."""


class SearchController(QObject):
    """Recorre las páginas por tramos para no bloquear la interfaz."""

    progressChanged = Signal(int, bool)
    """(número de resultados, búsqueda terminada)."""
    currentChanged = Signal(int, int)

    def __init__(self, document: PdfDocument, viewer: PdfViewer, parent=None):
        super().__init__(parent)
        self.document = document
        self.viewer = viewer
        self.query = ""
        self.match_case = False
        self.whole_word = False
        self.hits: list[tuple[int, int]] = []
        self.rects: dict[int, list[pymupdf.Rect]] = {}
        self.current = -1
        self._next_page = 0
        self._order: list[int] = []
        self._restore: tuple[int, int] | None = None
        self._snippet_page = None
        """(página, la página de PyMuPDF, su texto) del último fragmento: los resultados de una página lo comparten."""
        """Resultado que había antes de que cambiara el documento: se conserva sin mover el visor."""
        self._timer = QTimer(self)
        self._timer.setInterval(0)
        self._timer.timeout.connect(self._step)
        document.changed.connect(self._on_changed)

    def start(self, query: str, keep: tuple[int, int] | None = None) -> None:
        self._timer.stop()
        self.query = query.strip()
        self.hits = []
        self.rects = {}
        self.current = -1
        self._restore = keep
        self.viewer.clear_search()
        if len(self.query) < 1:
            self.progressChanged.emit(0, True)
            return
        count = self.document.page_count
        first = keep[0] if keep is not None and keep[0] < count else self.viewer.current_page
        self._order = list(range(first, count)) + list(range(0, first))
        self._next_page = 0
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()
        self._restore = None
        self.query = ""
        self.hits = []
        self.rects = {}
        self.current = -1
        self.viewer.clear_search()

    def _step(self) -> None:
        deadline = time.perf_counter() + 0.012
        found_any = False
        while self._next_page < len(self._order) and time.perf_counter() < deadline:
            page = self._order[self._next_page]
            self._next_page += 1
            try:
                rects = search_page(self.document.doc[page], self.query, self.match_case, self.whole_word)
            except Exception:
                rects = []
            if rects:
                self.rects[page] = rects
                self.viewer.add_search_hits(page, rects)
                self.hits.extend((page, i) for i in range(len(rects)))
                found_any = True
        done = self._next_page >= len(self._order)
        if found_any or done:
            current_hit = self.hits[self.current] if 0 <= self.current < len(self.hits) else None
            self.hits.sort()
            if current_hit is not None:
                self.current = self.hits.index(current_hit)
            elif self.hits and self._restore is not None:
                restore, self._restore = self._restore, None
                found = self.hits.index(restore) if restore in self.hits else self._first_from(restore[0])
                self._select(found, scroll=False)
            elif self.hits:
                self._select(self._first_from(self.viewer.current_page))
            self.progressChanged.emit(len(self.hits), done)
        if done:
            self._timer.stop()

    def _first_from(self, page: int) -> int:
        for position, (hit_page, _) in enumerate(self.hits):
            if hit_page >= page:
                return position
        return 0

    def select(self, position: int) -> None:
        self._select(position)

    def snippet(self, position: int) -> str:
        page, index = self.hits[position]
        try:
            if self._snippet_page is None or self._snippet_page[0] != page:
                pdf_page = self.document.doc[page]
                self._snippet_page = (page, pdf_page, pdf_page.get_text("words"))
            _, pdf_page, words = self._snippet_page
            return search_snippet(pdf_page, self.rects[page][index], words=words)
        except Exception:
            return ""

    def _select(self, position: int, scroll: bool = True) -> None:
        if not self.hits:
            return
        self.current = position % len(self.hits)
        page, index = self.hits[self.current]
        self.viewer.set_current_hit(page, index, scroll)
        self.currentChanged.emit(self.current, len(self.hits))

    def next(self) -> None:
        if self.hits:
            self._select(self.current + 1)

    def previous(self) -> None:
        if self.hits:
            self._select(self.current - 1)

    def _on_changed(self, pages) -> None:
        self._snippet_page = None  # el texto de la página puede haber cambiado
        if self.query:
            # Se busca de nuevo (el texto puede haber cambiado), pero sin saltar a otro resultado.
            keep = self.hits[self.current] if 0 <= self.current < len(self.hits) else self._restore
            QTimer.singleShot(0, lambda: self.start(self.query, keep))


class SearchBar(FloatingPanel):
    """Barra flotante de búsqueda (Ctrl+F)."""

    closed = Signal()
    redactRequested = Signal(str)
    ocrRequested = Signal()
    resized = Signal()

    def __init__(self, controller: SearchController, parent=None):
        super().__init__(parent, inner=(10, 6, 6, 6))
        self.controller = controller
        outer = QVBoxLayout(self)
        self.apply_margins(outer)
        outer.setSpacing(6)
        layout = QHBoxLayout()
        layout.setSpacing(4)
        outer.addLayout(layout)
        glyph = QLabel()
        glyph.setPixmap(icons.pixmap("search", 16, icons.ROLE_MUTED, self.devicePixelRatioF()))
        layout.addWidget(glyph)
        self.edit = QLineEdit(self)
        self.edit.setProperty("variant", "bare")
        self.edit.setPlaceholderText(self.tr("Buscar en el documento"))
        self.edit.setMinimumWidth(220)
        self.edit.installEventFilter(self)
        layout.addWidget(self.edit, 1)
        self.count = QLabel("")
        self.count.setProperty("role", "caption")
        # Que quepa la frase más larga: si no, «Sin resultados» se corta y queda «resultados».
        metrics = self.count.fontMetrics()
        widest = max(metrics.horizontalAdvance(text) for text in (
            self.tr("Sin resultados"), self.tr("Buscando..."), self.tr("{0} de {1}").format(9999, 9999)))
        self.count.setMinimumWidth(widest + 8)
        self.count.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.count)
        self.prev_button = IconButton("chevron-up", self.tr("Anterior (Mayús+Intro)"), size=28, icon_size=16)
        self.next_button = IconButton("chevron-down", self.tr("Siguiente (Intro)"), size=28, icon_size=16)
        self.close_button = IconButton("x", self.tr("Cerrar (Esc)"), size=28, icon_size=16)
        self.redact_button = IconButton("eye-off", self.tr("Censurar todas las apariciones"), size=28, icon_size=16)
        self.redact_button.clicked.connect(lambda: self.redactRequested.emit(self.controller.query))
        self.redact_button.setEnabled(False)
        # Opciones: mayúsculas y palabras completas.
        self.options_button = IconButton("sliders-horizontal", self.tr("Opciones de búsqueda"), size=28, icon_size=16,
                                         checkable=True)
        self.options_menu = QMenu(self)
        self.case_action = self.options_menu.addAction(self.tr("Distinguir mayúsculas y minúsculas"))
        self.word_action = self.options_menu.addAction(self.tr("Solo palabras completas"))
        for action in (self.case_action, self.word_action):
            action.setCheckable(True)
            action.toggled.connect(self._options_changed)
        self.options_button.clicked.connect(self._show_options)
        self.list_button = IconButton("list", self.tr("Ver todos los resultados"), size=28, icon_size=16, checkable=True)
        self.list_button.toggled.connect(self._toggle_list)
        for button in (self.options_button, self.list_button, self.prev_button, self.next_button, self.redact_button,
                       self.close_button):
            layout.addWidget(button)
        # Debajo: la lista de resultados y, en un escaneo sin texto, la sugerencia de reconocer el texto.
        self.ocr_hint = QWidget(self)
        hint = QHBoxLayout(self.ocr_hint)
        hint.setContentsMargins(4, 0, 0, 0)
        hint.setSpacing(8)
        hint_text = QLabel(self.tr("Parece un documento escaneado: aún no tiene texto en el que buscar."))
        hint_text.setProperty("role", "caption")
        hint_text.setWordWrap(True)
        hint.addWidget(hint_text, 1)
        ocr = Button(self.tr("Reconocer texto"), "ghost", "scan-text", self.ocr_hint)
        ocr.clicked.connect(self.ocrRequested)
        hint.addWidget(ocr)
        self.ocr_hint.hide()
        outer.addWidget(self.ocr_hint)
        self.results = QListWidget(self)
        self.results.setObjectName("SearchResults")
        self.results.setFrameShape(QListWidget.Shape.NoFrame)
        self.results.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.results.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.results.itemClicked.connect(lambda item: controller.select(self.results.row(item)))
        self.results.hide()
        outer.addWidget(self.results)
        self.prev_button.clicked.connect(controller.previous)
        self.next_button.clicked.connect(controller.next)
        self.close_button.clicked.connect(self.close_bar)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(220)
        self._debounce.timeout.connect(lambda: controller.start(self.edit.text()))
        self.edit.textChanged.connect(lambda _: self._debounce.start())
        controller.progressChanged.connect(self._on_progress)
        controller.currentChanged.connect(self._on_current)
        self._fit_height()

    def _fit_height(self) -> None:
        height = ROW
        if not self.ocr_hint.isHidden():
            height += self.ocr_hint.sizeHint().height() + 6
        if not self.results.isHidden():
            rows = max(1, min(self.results.count(), 8))
            height += rows * max(self.results.sizeHintForRow(0), 24) + 12
        self.setFixedHeight(height + SHADOW_TOP + SHADOW_BOTTOM)
        self.resized.emit()

    def _show_options(self) -> None:
        self.options_menu.exec(self.options_button.mapToGlobal(self.options_button.rect().bottomLeft()))
        self.options_button.setChecked(self.case_action.isChecked() or self.word_action.isChecked())

    def _options_changed(self) -> None:
        self.controller.match_case = self.case_action.isChecked()
        self.controller.whole_word = self.word_action.isChecked()
        self.options_button.setChecked(self.controller.match_case or self.controller.whole_word)
        if self.edit.text().strip():
            self.controller.start(self.edit.text())

    def _toggle_list(self, shown: bool) -> None:
        self.results.setVisible(shown)
        if shown:
            self._fill_results()
        self._fit_height()

    def _fill_results(self) -> None:
        self.results.clear()
        labels = self.controller.document
        for position, (page, _index) in enumerate(self.controller.hits):
            text = self.tr("Pág. {0}").format(labels.page_label(page))
            if position < MAX_SNIPPETS:
                text += "   " + self.controller.snippet(position)
            item = QListWidgetItem(text)
            item.setToolTip(text)
            self.results.addItem(item)
        if 0 <= self.controller.current < self.results.count():
            self.results.setCurrentRow(self.controller.current)

    def open_bar(self, text: str = "") -> None:
        self.show()
        self.raise_()
        if text:
            self.edit.setText(text)
        self.edit.setFocus()
        self.edit.selectAll()

    def close_bar(self) -> None:
        self._debounce.stop()
        self.controller.stop()
        self.hide()
        self.closed.emit()

    def _on_progress(self, count: int, done: bool) -> None:
        self.redact_button.setEnabled(done and count > 0)
        scanned = done and count == 0 and bool(self.controller.query) and looks_scanned(self.controller.document.doc)
        if scanned != (not self.ocr_hint.isHidden()):
            self.ocr_hint.setVisible(scanned)
            self._fit_height()
        if done and not self.results.isHidden():
            self._fill_results()
            self._fit_height()
        if not self.controller.query:
            self.count.setText("")
        elif count == 0:
            self.count.setText(self.tr("Sin resultados") if done else self.tr("Buscando..."))
        else:
            self._on_current(self.controller.current, count)

    def _on_current(self, current: int, total: int) -> None:
        self.count.setText(self.tr("{0} de {1}").format(current + 1, total))
        if not self.results.isHidden() and 0 <= current < self.results.count():
            self.results.setCurrentRow(current)

    def eventFilter(self, watched, event) -> bool:
        if watched is self.edit and isinstance(event, QKeyEvent) and event.type() == QKeyEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                self.close_bar()
                return True
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if self._debounce.isActive():
                    self._debounce.stop()
                    self.controller.start(self.edit.text())
                elif event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    self.controller.previous()
                else:
                    self.controller.next()
                return True
        return super().eventFilter(watched, event)

    def sizeHint(self) -> QSize:
        return QSize(480 + 2 * SHADOW_SIDE, self.height())
