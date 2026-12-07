"""Vista previa del sitio al que lleva un enlace interno, al dejar el ratón encima."""

from __future__ import annotations

from PySide6.QtCore import QPoint, QRectF, Qt
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from .widgets import FloatingPanel

GAP = 8
"""Separación entre el enlace y la vista previa."""
MIN_HEIGHT = 70
"""Alto mínimo de la imagen cuando hay que recortarla por falta de sitio."""


class LinkPreview(FloatingPanel):
    """Un trozo de la página de destino, para ver la cita, la figura o el apartado sin dejar de leer."""

    def __init__(self, parent: QWidget):
        super().__init__(parent, inner=(6, 6, 6, 6), radius=10.0)
        self.setObjectName("LinkPreview")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)  # no estorba al clic sobre el enlace
        layout = QVBoxLayout(self)
        self.apply_margins(layout)
        layout.setSpacing(4)
        self.image = QLabel(self)
        layout.addWidget(self.image)
        self.caption = QLabel(self)
        self.caption.setProperty("role", "caption")
        layout.addWidget(self.caption)
        self.hide()

    def show_for(self, image: QImage, caption: str, link: QRectF, top_inset: int = 0) -> None:
        """La enseña bajo el enlace (`link`, en coordenadas del padre) o encima, donde haya más sitio, y nunca
        sobre él: si no cabe entera, se recorta por abajo (lo que importa del destino está arriba)."""
        self.image.setPixmap(QPixmap.fromImage(image))
        self.caption.setText(caption)
        self.adjustSize()
        area = self.parentWidget().rect()
        below = area.height() - link.bottom() - GAP
        above = link.top() - GAP - top_inset
        under = below >= self.height() or below >= above
        room = int(below if under else above)
        if self.height() > room:
            ratio = image.devicePixelRatio()
            keep = max(MIN_HEIGHT, room - (self.height() - int(image.height() / ratio)))
            self.image.setPixmap(QPixmap.fromImage(image.copy(0, 0, image.width(), int(keep * ratio))))
            self.adjustSize()
        x = int(link.center().x() - self.width() / 2)
        y = int(link.bottom() + GAP) if under else int(link.top() - GAP - self.height())
        x = max(0, min(x, area.width() - self.width()))
        self.move(QPoint(x, max(top_inset, y) if not under else y))
        self.show()
        self.raise_()
