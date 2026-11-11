"""Impresión con el diálogo del sistema.

Cada página se dibuja en vectorial (texto y líneas nítidos a la resolución de la impresora y
trabajos de impresión más ligeros): `core.printing` traduce la página a órdenes de dibujo y aquí
se pintan con QPainter. Lo que no se puede dibujar así va como imagen solo en su zona, o la página
entera como imagen si hace falta (ver `core/printing.py`).
"""

from __future__ import annotations

import math

from PySide6.QtCore import QCoreApplication, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPageLayout, QPainter, QPainterPath, QPen, QTransform
from PySide6.QtPrintSupport import QPrintDialog, QPrinter
from PySide6.QtWidgets import QApplication, QMessageBox, QProgressDialog, QWidget

from ..core import comments as core_comments
from ..core import printing as core_printing
from .document import PdfDocument


def _tr(text: str) -> str:
    return QCoreApplication.translate("Printing", text)


MAX_PRINT_DPI = 300
"""Páginas que van enteras como imagen."""
PATCH_DPI = 600
"""Zonas sueltas que van como imagen (un resaltado, una sombra...): pequeñas, así que más finas."""


def print_document(parent: QWidget, document: PdfDocument, current_page: int = 0) -> bool:
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setDocName(document.display_name)
    printer.setFromTo(1, document.page_count)
    first = document.page_size(0)
    printer.setPageOrientation(
        QPageLayout.Orientation.Landscape if first.width() > first.height() else QPageLayout.Orientation.Portrait
    )
    dialog = QPrintDialog(printer, parent)
    dialog.setWindowTitle(_tr("Imprimir"))
    dialog.setOption(QPrintDialog.PrintDialogOption.PrintPageRange, True)
    dialog.setOption(QPrintDialog.PrintDialogOption.PrintCurrentPage, True)
    dialog.setMinMax(1, document.page_count)
    if dialog.exec() != QPrintDialog.DialogCode.Accepted:
        return False

    if printer.printRange() == QPrinter.PrintRange.PageRange:
        pages = list(range(printer.fromPage() - 1, printer.toPage()))
    elif printer.printRange() == QPrinter.PrintRange.CurrentPage:
        pages = [current_page]
    else:
        pages = list(range(document.page_count))
    pages = [p for p in pages if 0 <= p < document.page_count]
    if not pages:
        return False

    painter = QPainter()
    if not painter.begin(printer):
        QMessageBox.warning(parent, _tr("Imprimir"), _tr(
            "No se ha podido empezar a imprimir. Comprueba que la impresora está encendida y disponible, "
            "o, si imprimes a un archivo, que la carpeta existe."))
        return False
    progress = QProgressDialog(_tr("Preparando la impresión..."), _tr("Cancelar"), 0, len(pages), parent)
    progress.setWindowModality(Qt.WindowModality.WindowModal)
    progress.setMinimumDuration(400)
    try:
        for position, index in enumerate(pages):
            if progress.wasCanceled():
                printer.abort()
                return False
            progress.setValue(position)
            QApplication.processEvents()
            if position:
                printer.newPage()
            print_page(painter, document.doc[index], printer.resolution())
        progress.setValue(len(pages))
    finally:
        painter.end()
        progress.close()
        progress.deleteLater()
    return True


def print_page(painter: QPainter, page, resolution: int) -> None:
    """Dibuja la página centrada y lo más grande posible en el área imprimible.

    Una página apaisada en una hoja vertical (o al revés) se gira para aprovechar la hoja, con la
    parte de arriba hacia la izquierda, como el «Auto vertical/horizontal» de otros lectores.
    """
    area = QRectF(painter.viewport())
    width, height = page.rect.width, page.rect.height
    turn = (width > height) != (area.width() > area.height())
    shown_w, shown_h = (height, width) if turn else (width, height)
    scale = min(area.width() / shown_w, area.height() / shown_h)
    # Lo que va como imagen se mide en el papel: un plano A0 en un A4 no necesita 300 ppp de A0.
    fit = scale * 72 / max(1, resolution)
    plan = core_printing.plan_page(page)
    if plan.drawing is None:
        _print_image(painter, page, area, turn, min(MAX_PRINT_DPI, resolution) * fit)
        return
    painter.save()
    painter.translate(area.center())
    if turn:
        painter.rotate(-90)
    painter.scale(scale, scale)
    painter.translate(-width / 2, -height / 2)
    painter.setClipRect(QRectF(0, 0, width, height))
    painter.save()
    painter.scale(1 / core_printing.SVG_SCALE, 1 / core_printing.SVG_SCALE)
    DrawingPainter(painter, plan.drawing).run()
    painter.restore()
    dpi = min(PATCH_DPI, resolution) * fit
    zoom = dpi / 72
    for rect in plan.patches:
        pix = core_printing.render_area(page, dpi, rect)
        image = QImage(pix.samples_mv, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888)
        painter.drawImage(QRectF(pix.x / zoom, pix.y / zoom, pix.width / zoom, pix.height / zoom), image)
        del image, pix
    painter.restore()


def _print_image(painter: QPainter, page, area: QRectF, turn: bool, dpi: float) -> None:
    pix = core_printing.render_area(page, dpi)
    image = QImage(pix.samples_mv, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888)
    if turn:
        image = image.transformed(QTransform().rotate(-90))
    scale = min(area.width() / image.width(), area.height() / image.height())
    w, h = image.width() * scale, image.height() * scale
    painter.drawImage(QRectF(area.left() + (area.width() - w) / 2, area.top() + (area.height() - h) / 2, w, h), image)


_CAPS = {"butt": Qt.PenCapStyle.FlatCap, "round": Qt.PenCapStyle.RoundCap, "square": Qt.PenCapStyle.SquareCap}
_JOINS = {"miter": Qt.PenJoinStyle.SvgMiterJoin, "round": Qt.PenJoinStyle.RoundJoin, "bevel": Qt.PenJoinStyle.BevelJoin}
"""SvgMiterJoin pasa a bisel al superar el límite, como PDF; MiterJoin dibujaría la punta entera."""
_CACHED_PIXELS = 60_000_000
HAIRLINE_DPI = 300
"""Una línea de grosor 0 del PDF sale de 1/300 de pulgada: a 1200 ppp, un píxel apenas se vería."""


class DrawingPainter:
    """Pinta un `core.printing.Drawing` con QPainter (en la impresora, en vectorial)."""

    def __init__(self, painter: QPainter, drawing: core_printing.Drawing):
        self.painter = painter
        self.drawing = drawing
        self._paths: dict[str, QPainterPath] = {}
        self._clips: dict[str, QPainterPath] = {}
        self._images: dict[object, QImage] = {}
        self._cached = 0
        self._hairline = max(1.0, painter.device().logicalDpiX() / HAIRLINE_DPI)
        """Grosor en píxeles del dispositivo de las líneas de grosor 0."""

    def run(self) -> None:
        handlers = {"save": self.painter.save, "restore": self.painter.restore, "transform": self._transform,
                    "opacity": self._opacity, "clip": self._clip, "fill": self._fill, "stroke": self._stroke,
                    "image": self._image, "stencil": self._stencil, "masked": self._masked}
        for op in self.drawing.ops:
            handlers[op[0]](*op[1:])

    # --- recursos ----------------------------------------------------
    def _path(self, key: str) -> QPainterPath:
        path = self._paths.get(key)
        if path is None:
            path = QPainterPath()
            for segment in self.drawing.paths[key]:
                kind = segment[0]
                if kind == "M":
                    path.moveTo(segment[1], segment[2])
                elif kind == "L":
                    path.lineTo(segment[1], segment[2])
                elif kind == "C":
                    path.cubicTo(*segment[1:])
                else:
                    path.closeSubpath()
            self._paths[key] = path
        return path

    def _decoded(self, key: object, make) -> QImage:
        image = self._images.get(key)
        if image is None:
            image = make()
            pixels = image.width() * image.height()
            if self._cached + pixels > _CACHED_PIXELS:
                self._images.clear()
                self._cached = 0
            self._images[key] = image
            self._cached += pixels
        return image

    def _picture(self, key: str) -> QImage:
        return self._decoded(key, lambda: QImage.fromData(self.drawing.images[key]))

    # --- órdenes -----------------------------------------------------
    def _transform(self, matrix) -> None:
        self.painter.setTransform(QTransform(*matrix), True)

    def _opacity(self, alpha: float) -> None:
        self.painter.setOpacity(self.painter.opacity() * alpha)

    def _clip(self, key: str) -> None:
        path = self._clips.get(key)
        if path is None:
            parts = []
            for part_key, matrix, evenodd in self.drawing.clips[key]:
                part = QPainterPath(self._path(part_key))
                part.setFillRule(Qt.FillRule.OddEvenFill if evenodd else Qt.FillRule.WindingFill)
                parts.append(QTransform(*matrix).map(part) if matrix else part)
            # El recorte es la unión de sus partes (las letras de un texto que recorta). Sumarlas sin
            # más fallaría donde se pisan contornos de sentido contrario; unirlas de dos en dos, en
            # árbol, es exacto y rápido (unas décimas con cientos de letras).
            while len(parts) > 1:
                parts = [parts[i].united(parts[i + 1]) if i + 1 < len(parts) else parts[i]
                         for i in range(0, len(parts), 2)]
            path = parts[0] if parts else QPainterPath()
            self._clips[key] = path
        self.painter.setClipPath(path, Qt.ClipOperation.IntersectClip)

    def _with(self, matrix, draw) -> None:
        if matrix is None:
            draw()
            return
        self.painter.save()
        self.painter.setTransform(QTransform(*matrix), True)
        draw()
        self.painter.restore()

    def _fill(self, key: str, matrix, rgb, alpha: float, evenodd: bool) -> None:
        path = self._path(key)
        path.setFillRule(Qt.FillRule.OddEvenFill if evenodd else Qt.FillRule.WindingFill)
        color = QColor(*rgb)
        color.setAlphaF(alpha)
        self._with(matrix, lambda: self.painter.fillPath(path, color))

    def _stroke(self, key: str, matrix, rgb, alpha: float, pen: core_printing.Pen) -> None:
        color = QColor(*rgb)
        color.setAlphaF(alpha)
        qpen = QPen(color)
        if pen.width > 0:
            qpen.setWidthF(pen.width)
        else:  # la línea más fina: cosmética, con un grosor fijo en el papel
            qpen.setWidthF(self._hairline)
            qpen.setCosmetic(True)
        qpen.setCapStyle(_CAPS.get(pen.cap, Qt.PenCapStyle.FlatCap))
        qpen.setJoinStyle(_JOINS.get(pen.join, Qt.PenJoinStyle.SvgMiterJoin))
        qpen.setMiterLimit(pen.miter)
        if pen.dashes:
            if pen.width > 0:
                unit = pen.width
            else:  # los trazos de una línea cosmética se miden en su grosor en píxeles del dispositivo
                transform = self.painter.combinedTransform()
                if matrix:
                    transform = QTransform(*matrix) * transform
                unit = self._hairline / (math.sqrt(abs(transform.determinant())) or 1)
            dashes = [max(d / unit, 0.001) for d in pen.dashes]
            qpen.setDashPattern(dashes * 2 if len(dashes) % 2 else dashes)
            qpen.setDashOffset(pen.offset / unit)
        path = self._path(key)
        self._with(matrix, lambda: self.painter.strokePath(path, qpen))

    def _image(self, key: str, matrix, box) -> None:
        image = self._picture(key)
        self._with(matrix, lambda: self.painter.drawImage(QRectF(*box), image))

    def _stencil(self, key: str, matrix, box, rgb, alpha: float) -> None:
        def make() -> QImage:
            mask = self._picture(key).convertToFormat(QImage.Format.Format_Grayscale8)
            painted = QImage(mask.size(), QImage.Format.Format_ARGB32)
            painted.fill(QColor(*rgb))
            painted.setAlphaChannel(mask)
            return painted

        image = self._decoded((key, rgb), make)
        self.painter.save()
        if matrix:
            self.painter.setTransform(QTransform(*matrix), True)
        self.painter.setOpacity(self.painter.opacity() * alpha)
        self.painter.drawImage(QRectF(*box), image)
        self.painter.restore()

    def _masked(self, key: str, mask_key: str, matrix, box) -> None:
        def make() -> QImage:
            image = self._picture(key).convertToFormat(QImage.Format.Format_ARGB32)
            mask = self._picture(mask_key).convertToFormat(QImage.Format.Format_Grayscale8)  # luminancia = alfa
            if mask.size() != image.size():
                mask = mask.scaled(image.size(), Qt.AspectRatioMode.IgnoreAspectRatio,
                                   Qt.TransformationMode.SmoothTransformation)
            image.setAlphaChannel(mask)
            return image

        image = self._decoded((key, mask_key), make)
        self._with(matrix, lambda: self.painter.drawImage(QRectF(*box), image))


def page_image(document: PdfDocument, index: int, dpi: int = 150) -> QImage:
    page = document.doc[index]
    with core_comments.hidden_comments(page):
        pix = page.get_pixmap(dpi=dpi, alpha=False, annots=True)
    return QImage(pix.samples_mv, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888).copy()
