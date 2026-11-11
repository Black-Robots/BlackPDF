"""Comparar archivos: elegir las dos versiones. El resultado se abre en su propia pestaña."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QWidget

from ...core.errors import BlackPdfError
from ..compare_view import CompareSession
from ..document import PdfDocument
from ..errors import show_error
from ..widgets import Button, SegmentedControl
from .base import SourcePicker, ToolDialog, ValidationError


class CompareDialog(ToolDialog):
    icon_name = "git-compare"
    compared = Signal(object)
    """La comparación ha terminado: CompareSession, para abrirla en una pestaña."""

    def title(self) -> str:
        return self.tr("Comparar archivos")

    def description(self) -> str:
        return self.tr("Elige dos versiones de un PDF y mira qué ha cambiado: texto, imágenes y páginas.")

    def action_text(self) -> str:
        return self.tr("Comparar")

    def build(self) -> None:
        # Lo habitual: tienes abierta tu versión y te llega otra. La abierta va como anterior.
        self.old_source = SourcePicker(self.context, self)
        self.new_source = SourcePicker(None, self)
        self.old_block = self.add_field(self.tr("Versión anterior"), self.old_source)
        swap_row = QWidget(self)
        swap_layout = QHBoxLayout(swap_row)
        swap_layout.setContentsMargins(0, 0, 0, 0)
        self.swap_button = Button(self.tr("Intercambiar"), "ghost", "arrow-down-up")
        self.swap_button.setToolTip(self.tr("Cambia cuál es la versión anterior y cuál la nueva"))
        self.swap_button.clicked.connect(self.swap)
        swap_layout.addWidget(self.swap_button, 0, Qt.AlignmentFlag.AlignLeft)
        swap_layout.addStretch(1)
        self.form.addWidget(swap_row)
        self.new_block = self.add_field(self.tr("Versión nueva"), self.new_source)
        self.what = SegmentedControl([("all", self.tr("Texto, imágenes y dibujos")), ("text", self.tr("Solo el texto"))])
        self.add_field(self.tr("Qué comparar"), self.what,
                       self.tr("Solo el texto es más rápido en documentos largos con muchas imágenes."))
        for picker in (self.old_source, self.new_source):
            picker.changed.connect(self.refresh)
        self._values: tuple = ()

    def swap(self) -> None:
        old_layout, new_layout = self.old_block.layout(), self.new_block.layout()
        old_layout.removeWidget(self.old_source)
        new_layout.removeWidget(self.new_source)
        old_layout.insertWidget(1, self.new_source)
        new_layout.insertWidget(1, self.old_source)
        self.old_source, self.new_source = self.new_source, self.old_source
        self.refresh()

    def is_ready(self) -> bool:
        return self.old_source.is_ready() and self.new_source.is_ready()

    def job(self):
        if not self.is_ready():
            raise ValidationError(self.tr("Elige las dos versiones que quieres comparar."))
        self._values = (self.old_source.value(), self.new_source.value())
        return "blackpdf.core.compare:compare_documents", self._values, {
            "old_password": self.old_source.source_password(),
            "new_password": self.new_source.source_password(),
            "visual": self.what.value() == "all",
        }

    @staticmethod
    def _open(picker: SourcePicker, value) -> PdfDocument:
        """La versión comparada, abierta aparte para verla (la misma que vio la comparación)."""
        if isinstance(value, str):
            return PdfDocument.open(value, picker.source_password())
        return PdfDocument.from_bytes(value, picker.name)

    def _on_success(self, result) -> None:
        self._finish_task()
        try:
            session = CompareSession(result, self._open(self.old_source, self._values[0]),
                                     self._open(self.new_source, self._values[1]))
        except BlackPdfError as exc:
            self.set_status("")
            show_error(self, exc)
            return
        self.set_status("")
        self.compared.emit(session)
        self.accept()
