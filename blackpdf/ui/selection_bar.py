"""Barrita de acciones rápidas que aparece junto al texto recién seleccionado."""

from __future__ import annotations

from PySide6.QtCore import QPoint, QPointF, Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QWidget

from .keys import shortcut_text
from .widgets import FloatingPanel, IconButton, separator

GAP = 10
"""Separación entre la barra y el punto donde se soltó el ratón."""


class SelectionBar(FloatingPanel):
    """Lo que más se hace con un texto seleccionado, a un clic: copiarlo, marcarlo, guardar el sitio o
    preguntarle al asistente por él. Se quita sola al deseleccionar, desplazar o cambiar de herramienta."""

    copyRequested = Signal()
    markupRequested = Signal(str)
    bookmarkRequested = Signal()
    askRequested = Signal()

    def __init__(self, parent: QWidget):
        super().__init__(parent, inner=(4, 3, 4, 3), radius=10.0)
        self.setObjectName("SelectionBar")
        self.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
        layout = QHBoxLayout(self)
        self.apply_margins(layout)
        layout.setSpacing(2)
        self.copy_button = self._button("copy", f"{self.tr('Copiar')} ({shortcut_text('Ctrl+C')})", self.copyRequested)
        layout.addWidget(self.copy_button)
        layout.addWidget(separator(vertical=True))
        self.markup_buttons = {}
        for kind, icon_name, tip in (("highlight", "highlighter", self.tr("Resaltar")),
                                     ("underline", "underline", self.tr("Subrayar")),
                                     ("strikeout", "strikethrough", self.tr("Tachar"))):
            button = IconButton(icon_name, tip, self, size=30, icon_size=16)
            button.clicked.connect(lambda _=False, k=kind: self.markupRequested.emit(k))
            self.markup_buttons[kind] = button
            layout.addWidget(button)
        layout.addWidget(separator(vertical=True))
        self.bookmark_button = self._button(
            "bookmark-plus", f"{self.tr('Añadir marcador')} ({shortcut_text('Ctrl+B')})", self.bookmarkRequested)
        layout.addWidget(self.bookmark_button)
        self.ask_button = self._button("sparkles", self.tr("Preguntar al asistente por esto"), self.askRequested)
        layout.addWidget(self.ask_button)
        self.hide()

    def _button(self, icon_name: str, tip: str, signal) -> IconButton:
        button = IconButton(icon_name, tip, self, size=30, icon_size=16)
        button.clicked.connect(signal)
        return button

    def show_near(self, point: QPointF, top_inset: int = 0) -> None:
        """La enseña sobre `point` (donde se soltó el ratón, en coordenadas del padre), sin salirse de él ni
        meterse bajo lo que ocupa la parte de arriba (`top_inset`: la barra de dibujo)."""
        self.adjustSize()
        area = self.parentWidget().rect()
        x = int(point.x() - self.width() / 2)
        y = int(point.y() - self.height() - GAP)
        if y < top_inset:
            y = int(point.y() + GAP + 8)  # sin sitio encima: debajo del cursor
        x = max(0, min(x, area.width() - self.width()))
        y = max(0, min(y, area.height() - self.height()))
        self.move(QPoint(x, y))
        self.show()
        self.raise_()
