"""Herramientas con vista previa en directo sobre el documento abierto.

En lugar de un diálogo con una miniatura, los ajustes van en un panel a la derecha del visor y las
páginas se ven ya con el cambio mientras se ajusta (números de página, marca de agua). «Aplicar» lo hace
en el documento abierto, con deshacer; nada se guarda en el archivo hasta «Guardar».
"""

from __future__ import annotations

from collections.abc import Callable

import pymupdf
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..core.numbering import apply_page_numbers, numbering_plan, preview_page_numbers
from ..core.ranges import parse_page_selection
from ..core.watermark import apply_watermark, preview_watermark
from .dialogs.base import IconTile
from .dialogs.edit import PageNumbersForm, WatermarkForm
from .document import PdfDocument
from .widgets import Button, IconButton, label

Builder = Callable[[int], pymupdf.Document | None]

PANEL_WIDTH = 380


class LiveTool(QObject):
    """Una herramienta del panel: su formulario, cómo se ve cada página y cómo se aplica."""

    icon_name = ""

    def __init__(self, form: QWidget, parent: QObject | None = None):
        super().__init__(parent)
        self.form = form

    def title(self) -> str:
        raise NotImplementedError

    def description(self) -> str:
        return ""

    def action_text(self) -> str:
        return self.tr("Aplicar")

    def builder(self, document: PdfDocument) -> Builder:
        """Para la vista previa: la página i con el cambio, en un documento aparte (None si no cambia)."""
        raise NotImplementedError

    def apply(self, document: PdfDocument) -> None:
        raise NotImplementedError


class PageNumbersTool(LiveTool):
    icon_name = "hash"

    def __init__(self, pages: str = "", parent: QObject | None = None):
        super().__init__(PageNumbersForm(pages), parent)

    def title(self) -> str:
        return self.tr("Números de página")

    def description(self) -> str:
        return self.tr("Así quedarán las páginas. Ajusta y, cuando te guste, aplica.")

    def action_text(self) -> str:
        return self.tr("Numerar páginas")

    def _plan(self, document: PdfDocument):
        options = self.form.options()
        targets = parse_page_selection(options.pages, document.page_count, allow_empty_all=True)
        return options, targets, numbering_plan(targets, options)

    def builder(self, document: PdfDocument) -> Builder:
        options, _, plan = self._plan(document)
        return lambda index: preview_page_numbers(document.doc, index, options, plan)

    def apply(self, document: PdfDocument) -> None:
        options, targets, _ = self._plan(document)
        document.edit(self.tr("Números de página"), lambda doc: apply_page_numbers(doc, options, targets), targets)


class WatermarkTool(LiveTool):
    icon_name = "stamp"

    def __init__(self, pages: str = "", parent: QObject | None = None):
        super().__init__(WatermarkForm(pages), parent)

    def title(self) -> str:
        return self.tr("Marca de agua")

    def description(self) -> str:
        return self.tr("Así quedarán las páginas. Ajusta y, cuando te guste, aplica.")

    def action_text(self) -> str:
        return self.tr("Añadir marca de agua")

    def _targets(self, document: PdfDocument):
        options = self.form.options()
        return options, parse_page_selection(options.pages, document.page_count, allow_empty_all=True)

    def builder(self, document: PdfDocument) -> Builder:
        options, targets = self._targets(document)
        chosen = set(targets)
        return lambda index: preview_watermark(document.doc, index, options, chosen)

    def apply(self, document: PdfDocument) -> None:
        options, targets = self._targets(document)
        document.edit(self.tr("Marca de agua"), lambda doc: apply_watermark(doc, options, targets), targets)


LIVE_TOOLS: dict[str, type[LiveTool]] = {
    "page_numbers": PageNumbersTool,
    "watermark": WatermarkTool,
}


class LiveToolPanel(QFrame):
    """El panel de la derecha: título, ajustes y «Cancelar» / «Aplicar»."""

    applyRequested = Signal()
    cancelRequested = Signal()

    def __init__(self, tool: LiveTool, parent: QWidget | None = None):
        super().__init__(parent)
        self.tool = tool
        self.setObjectName("CommentsSidebar")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 12, 12)
        layout.setSpacing(12)

        header = QHBoxLayout()
        header.setSpacing(10)
        header.addWidget(IconTile(tool.icon_name, 32))
        title = QLabel(tool.title(), self)
        title.setStyleSheet("font-weight: 600; font-size: 15px;")
        header.addWidget(title, 1)
        close = IconButton("x", self.tr("Cancelar (Esc)"), self, size=26, icon_size=14)
        close.clicked.connect(self.cancelRequested)
        header.addWidget(close)
        layout.addLayout(header)
        if tool.description():
            layout.addWidget(label(tool.description(), "caption", wrap=True))

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        holder = QWidget()
        holder_layout = QVBoxLayout(holder)
        holder_layout.setContentsMargins(0, 4, 4, 4)
        holder_layout.addWidget(tool.form)
        holder_layout.addStretch(1)
        scroll.setWidget(holder)
        # Sin barra horizontal: el panel mide al menos lo que pide el formulario, para no recortarlo.
        scroll.setMinimumWidth(holder.minimumSizeHint().width() + scroll.verticalScrollBar().sizeHint().width())
        layout.addWidget(scroll, 1)

        self.status = label("", "error", wrap=True)
        self.status.setVisible(False)
        layout.addWidget(self.status)
        footer = QHBoxLayout()
        footer.setSpacing(8)
        footer.addStretch(1)
        self.cancel_button = Button(self.tr("Cancelar"))
        self.cancel_button.clicked.connect(self.cancelRequested)
        self.apply_button = Button(tool.action_text(), "primary")
        self.apply_button.setDefault(True)
        self.apply_button.clicked.connect(self.applyRequested)
        footer.addWidget(self.cancel_button)
        footer.addWidget(self.apply_button)
        layout.addLayout(footer)
        tool.form.changed.connect(self.refresh)
        self.refresh()

    def refresh(self) -> None:
        problem = self.tool.form.problem()
        self.status.setText(problem)
        self.status.setVisible(bool(problem))
        self.apply_button.setEnabled(not problem)
