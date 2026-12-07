"""Herramientas de edición: marca de agua, números, encabezado y pie, Bates, recorte, tamaño y aplanado."""

from __future__ import annotations

import functools
import os
import re
from pathlib import Path

from PySide6.QtCore import QDate, QLocale, QPoint, QPointF, QRectF, QSize, Qt, QT_TRANSLATE_NOOP, Signal
from PySide6.QtGui import QColor, QImageReader, QPainter, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QGridLayout,
    QHBoxLayout,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

import pymupdf

from ...core.document import needs_password, open_pdf
from ...core.errors import BlackPdfError, WrongPasswordError
from ...core.geometry import MM, Margins, auto_crop_page, crop_page, resize_document
from ...core.numbering import (
    BATES_MAX_DIGITS,
    FORMAT_PRESETS,
    BatesOptions,
    HeaderFooterOptions,
    PageNumberOptions,
    bates_code,
    header_footer_plan,
    numbering_plan,
    preview_bates,
    preview_header_footer,
    preview_page_numbers,
)
from ...core.ranges import parse_page_selection
from ...core.text import FONT_CHOICES
from ...core.watermark import WatermarkOptions, apply_watermark
from .. import icons, theme
from ..interaction import PRESET_COLORS
from ..settings import settings
from ..widgets import (
    AutoStack,
    ColorButton,
    FileListWidget,
    PageRangeEdit,
    PathPicker,
    SegmentedControl,
    clearable,
    image_filter,
    label,
    pdf_filter,
)
from .base import OutputPicker, PagePreview, ToolDialog, ValidationError, field_block, field_row, preview_page
from .common import ask_password
from .organize import _SingleSourceDialog


def _rgb(value: str) -> tuple[float, float, float]:
    color = QColor(value)
    return color.redF(), color.greenF(), color.blueF()


class PositionPicker(QWidget):
    """Mini página con los puntos de anclaje seleccionables."""

    changed = Signal(str)

    def __init__(self, positions: list[list[str]], value: str, parent=None):
        super().__init__(parent)
        self.positions = positions
        self._value = value
        self.setFixedSize(96, 120)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def value(self) -> str:
        return self._value

    def set_value(self, value: str) -> None:
        self._value = value
        self.update()
        self.changed.emit(value)

    def _spots(self):
        rows = len(self.positions)
        page = QRectF(8, 6, self.width() - 16, self.height() - 12)
        result = []
        for r, row in enumerate(self.positions):
            cols = len(row)
            for c, key in enumerate(row):
                if not key:
                    continue
                x = page.left() + 14 + c * (page.width() - 28) / max(cols - 1, 1)
                if rows == 1:
                    y = page.center().y()
                else:
                    y = page.top() + 14 + r * (page.height() - 28) / max(rows - 1, 1)
                result.append((key, QPointF(x, y)))
        return page, result

    def mousePressEvent(self, event) -> None:
        _, spots = self._spots()
        pos = event.position()
        best = min(spots, key=lambda s: (s[1] - pos).manhattanLength(), default=None)
        if best is not None and (best[1] - pos).manhattanLength() < 28:
            self.set_value(best[0])

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        p = theme.current()
        page, spots = self._spots()
        painter.setPen(QPen(p.qcolor("border_strong"), 1))
        painter.setBrush(p.qcolor("surface_alt"))
        painter.drawRoundedRect(page, 4, 4)
        for key, point in spots:
            selected = key == self._value
            painter.setPen(QPen(p.qcolor("accent") if selected else p.qcolor("text_faint"), 1.5))
            painter.setBrush(p.qcolor("accent") if selected else Qt.BrushStyle.NoBrush)
            painter.drawEllipse(point, 6 if selected else 5, 6 if selected else 5)


class _PreviewDialog(_SingleSourceDialog):
    """Formulario a la izquierda y vista previa de la primera página a la derecha."""

    def begin_columns(self) -> None:
        self._main_form = self.form
        holder = QWidget()
        columns = QHBoxLayout(holder)
        columns.setContentsMargins(0, 0, 0, 0)
        columns.setSpacing(24)
        left = QVBoxLayout()
        left.setSpacing(16)
        columns.addLayout(left, 1)
        right = QVBoxLayout()
        right.setSpacing(6)
        self.preview = PagePreview(self.render_preview, self, 260)
        right.addWidget(self.preview)
        self.preview_label = label(self.preview_caption(), "caption")
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        right.addWidget(self.preview_label)
        right.addStretch(1)
        columns.addLayout(right)
        self._main_form.addWidget(holder)
        self.form = left

    def preview_caption(self) -> str:
        return self.tr("Vista previa de la primera página")

    def end_columns(self) -> None:
        self.form.addStretch(1)
        self.form = self._main_form

    def on_source_changed(self):
        if hasattr(self, "ranges"):
            self.ranges.set_page_count(self.source.page_count)
        self.update_preview()

    def update_preview(self, *_):
        if hasattr(self, "preview"):
            self.preview.schedule()

    def render_preview(self):
        doc = preview_page(self.source.preview_document())
        if doc is None:
            return None
        try:
            self.apply_to_preview(doc)
        except Exception:
            pass
        page = doc[0]
        scale = self.preview.render_scale(page.rect)
        return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)

    def apply_to_preview(self, doc: pymupdf.Document) -> None:
        pass

    def sizeHint(self):
        return QSize(860, 720)


class WatermarkForm(QWidget):
    """Ajustes de la marca de agua: los usan el diálogo y el panel de vista previa en directo."""

    changed = Signal()

    def __init__(self, pages: str = "", parent=None):
        super().__init__(parent)
        form = QVBoxLayout(self)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(16)
        self.kind = SegmentedControl([("text", self.tr("Texto")), ("image", self.tr("Imagen"))])
        form.addWidget(field_block(self.tr("Tipo"), self.kind))
        self.kind_stack = AutoStack()
        # Texto
        text_box = QWidget()
        text_layout = QVBoxLayout(text_box)
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setSpacing(12)
        self.text = QPlainTextEdit(self.tr("CONFIDENCIAL"))
        self.text.setFixedHeight(64)
        text_layout.addWidget(field_block(self.tr("Texto"), self.text))
        self.font_box = QComboBox()
        for key, name in FONT_CHOICES.items():
            self.font_box.addItem(name, key)
        self.font_box.setCurrentIndex(1)
        self.size_box = QSpinBox()
        self.size_box.setRange(6, 300)
        self.size_box.setValue(56)
        self.size_box.setSuffix(" pt")
        self.color = ColorButton("#E5484D", PRESET_COLORS)
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(12)
        row_layout.addWidget(field_block(self.tr("Fuente"), self.font_box), 2)
        row_layout.addWidget(field_block(self.tr("Tamaño"), self.size_box), 1)
        row_layout.addWidget(field_block(self.tr("Color"), self.color), 0)
        text_layout.addWidget(row)
        # Imagen
        image_box = QWidget()
        image_layout = QVBoxLayout(image_box)
        image_layout.setContentsMargins(0, 0, 0, 0)
        image_layout.setSpacing(12)
        self.image = PathPicker("open", image_filter())
        image_layout.addWidget(field_block(self.tr("Imagen"), self.image))
        self.scale = QSlider(Qt.Orientation.Horizontal)
        self.scale.setRange(5, 100)
        self.scale.setValue(50)
        image_layout.addWidget(field_block(self.tr("Ancho respecto a la página"), self.scale))
        self.kind_stack.addWidget(text_box)
        self.kind_stack.addWidget(image_box)
        form.addWidget(self.kind_stack)
        self.kind.changed.connect(lambda key: self.kind_stack.setCurrentIndex(0 if key == "text" else 1))

        self.opacity = QSlider(Qt.Orientation.Horizontal)
        self.opacity.setRange(5, 100)
        self.opacity.setValue(30)
        self.rotation = QSpinBox()
        self.rotation.setRange(-180, 180)
        self.rotation.setValue(45)
        self.rotation.setSuffix("°")
        form.addWidget(field_row(field_block(self.tr("Opacidad"), self.opacity),
                                 field_block(self.tr("Giro"), self.rotation)))

        position_row = QWidget()
        position_layout = QHBoxLayout(position_row)
        position_layout.setContentsMargins(0, 0, 0, 0)
        position_layout.setSpacing(16)
        self.position = PositionPicker(
            [["top-left", "top", "top-right"], ["left", "center", "right"], ["bottom-left", "bottom", "bottom-right"]],
            "center",
        )
        position_layout.addWidget(self.position)
        options = QVBoxLayout()
        self.tile = QCheckBox(self.tr("Repetir en mosaico"))
        self.behind = QCheckBox(self.tr("Colocar detrás del contenido"))
        options.addWidget(self.tile)
        options.addWidget(self.behind)
        options.addStretch(1)
        position_layout.addLayout(options, 1)
        form.addWidget(field_block(self.tr("Posición"), position_row))
        self.ranges = PageRangeEdit(allow_empty=True)
        self.ranges.setText(pages)
        form.addWidget(field_block(self.tr("Páginas"), self.ranges, self.tr("Déjalo vacío para todas.")))

        for signal in (self.kind.changed, self.text.textChanged, self.font_box.currentIndexChanged,
                       self.size_box.valueChanged, self.color.colorChanged, self.image.changed,
                       self.scale.valueChanged, self.opacity.valueChanged, self.rotation.valueChanged,
                       self.position.changed, self.tile.toggled, self.behind.toggled, self.ranges.textChanged):
            signal.connect(lambda *_: self.changed.emit())

    def set_page_count(self, count: int) -> None:
        self.ranges.set_page_count(count)

    def options(self) -> WatermarkOptions:
        is_text = self.kind.value() == "text"
        return WatermarkOptions(
            text=self.text.toPlainText().strip() if is_text else "",
            image_path=self.image.path() if not is_text else "",
            font=self.font_box.currentData(),
            font_size=float(self.size_box.value()),
            color=_rgb(self.color.color()),
            opacity=self.opacity.value() / 100,
            rotation=float(self.rotation.value()),
            position="tile" if self.tile.isChecked() else self.position.value(),
            image_scale=self.scale.value() / 100,
            behind=self.behind.isChecked(),
            pages=self.ranges.text(),
        )

    def problem(self) -> str:
        """Lo que falta para poder aplicarla, o "" si está todo."""
        if not self.ranges.is_valid():
            return self.tr("Revisa las páginas: por ejemplo 1-3, 5.")
        if self.kind.value() == "text":
            return "" if self.text.toPlainText().strip() else self.tr("Escribe el texto de la marca de agua.")
        if not self.image.path():
            return self.tr("Elige una imagen.")
        if not _image_readable(self.image.path()):
            return self.tr("No se puede abrir esa imagen. Prueba con un PNG o un JPG.")
        return ""

    def is_ready(self) -> bool:
        return not self.problem()


def _image_readable(path: str) -> bool:
    """Si la marca de agua puede usar la imagen: la lee Qt o, si no (PSD, JXR...), MuPDF, como el núcleo."""
    try:
        stat = os.stat(path)
    except OSError:
        return False
    return _readable_cached(path, stat.st_mtime_ns, stat.st_size)


@functools.lru_cache(maxsize=16)
def _readable_cached(path: str, _mtime: int, _size: int) -> bool:
    if QImageReader(path).canRead():
        return True
    try:
        return pymupdf.Pixmap(path).width > 0
    except Exception:
        return False


class WatermarkDialog(_PreviewDialog):
    icon_name = "stamp"
    output_suffix = QT_TRANSLATE_NOOP("OutputSuffix", "marca_agua")

    def title(self):
        return self.tr("Marca de agua")

    def description(self):
        return self.tr("Estampa un texto o una imagen en las páginas, con la opacidad y el giro que quieras.")

    def action_text(self):
        return self.tr("Añadir marca de agua")

    def build(self):
        self.add_source()
        self.begin_columns()
        self.fields = WatermarkForm(self.preset.get("pages", ""))
        self.ranges = self.fields.ranges
        self.form.addWidget(self.fields)
        self.end_columns()
        self.add_output()
        self.fields.changed.connect(self.update_preview)
        self.fields.changed.connect(self.refresh)
        self.finish_build()
        self.update_preview()

    def options(self) -> WatermarkOptions:
        return self.fields.options()

    def is_ready(self):
        return self.source.is_ready() and self.fields.is_ready()

    def apply_to_preview(self, doc):
        options = self.options()
        options.pages = ""
        if options.text or options.image_path:
            apply_watermark(doc, options)

    def job(self):
        source = self.require_source()
        output = self.require_output(self.output, [self.source.original_path()])
        return "blackpdf.core.watermark:add_watermark", (source, output, self.options()), self.common_kwargs()


class PageNumbersForm(QWidget):
    """Ajustes de los números de página: los usan el diálogo y el panel de vista previa en directo."""

    changed = Signal()

    def __init__(self, pages: str = "", parent=None):
        super().__init__(parent)
        form = QVBoxLayout(self)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(16)
        position_row = QWidget()
        position_layout = QHBoxLayout(position_row)
        position_layout.setContentsMargins(0, 0, 0, 0)
        position_layout.setSpacing(16)
        self.position = PositionPicker(
            [["top-left", "top-center", "top-right"], ["", "", ""], ["bottom-left", "bottom-center", "bottom-right"]],
            "bottom-center",
        )
        position_layout.addWidget(self.position)
        format_box = QVBoxLayout()
        format_box.setSpacing(8)
        self.format = QComboBox()
        for key, name in (("number", "1"), ("number-total", "1/10"), ("page", self.tr("Página 1")),
                          ("page-of", self.tr("Página 1 de 10")), ("custom", self.tr("Personalizado"))):
            self.format.addItem(name, key)
        format_box.addWidget(self.format)
        self.custom = QLineEdit(self.tr("Pág. {n}"))
        self.custom.setPlaceholderText("{n} / {total}")
        self.custom.setToolTip(self.tr("Usa {n} para el número y {total} para el total."))
        self.custom.setVisible(False)
        format_box.addWidget(self.custom)
        format_box.addStretch(1)
        position_layout.addLayout(format_box, 1)
        form.addWidget(field_block(self.tr("Posición y formato"), position_row))
        self.format.currentIndexChanged.connect(lambda _: self.custom.setVisible(self.format.currentData() == "custom"))

        self.start = QSpinBox()
        self.start.setRange(0, 9999)
        self.start.setValue(1)
        self.size_box = QSpinBox()
        self.size_box.setRange(6, 72)
        self.size_box.setValue(11)
        self.size_box.setSuffix(" pt")
        self.margin = QSpinBox()
        self.margin.setRange(0, 100)
        self.margin.setValue(10)
        self.margin.setSuffix(" mm")
        form.addWidget(field_row(field_block(self.tr("Empezar en"), self.start),
                                 field_block(self.tr("Tamaño"), self.size_box),
                                 field_block(self.tr("Margen"), self.margin)))
        self.font_box = QComboBox()
        for key, name in FONT_CHOICES.items():
            self.font_box.addItem(name, key)
        self.color = ColorButton("#3F3F46", PRESET_COLORS)
        form.addWidget(field_row(field_block(self.tr("Fuente"), self.font_box), field_block(self.tr("Color"), self.color)))
        self.ranges = PageRangeEdit(allow_empty=True)
        self.ranges.setText(pages)
        form.addWidget(field_block(self.tr("Páginas"), self.ranges, self.tr("Déjalo vacío para numerar todas.")))
        self.skip_first = QCheckBox(self.tr("No numerar la primera página (portada)"))
        form.addWidget(self.skip_first)
        for signal in (self.position.changed, self.format.currentIndexChanged, self.custom.textChanged,
                       self.start.valueChanged, self.size_box.valueChanged, self.margin.valueChanged,
                       self.font_box.currentIndexChanged, self.color.colorChanged, self.ranges.textChanged,
                       self.skip_first.toggled):
            signal.connect(lambda *_: self.changed.emit())

    def set_page_count(self, count: int) -> None:
        self.ranges.set_page_count(count)

    def template(self) -> str:
        key = self.format.currentData()
        if key == "custom":
            return self.custom.text()
        if key == "page":
            return self.tr("Página {n}")
        if key == "page-of":
            return self.tr("Página {n} de {total}")
        return FORMAT_PRESETS[key]

    def options(self) -> PageNumberOptions:
        return PageNumberOptions(
            position=self.position.value(),
            template=self.template(),
            start=self.start.value(),
            font=self.font_box.currentData(),
            font_size=float(self.size_box.value()),
            color=_rgb(self.color.color()),
            margin=self.margin.value() * MM,
            pages=self.ranges.text(),
            skip_first=self.skip_first.isChecked(),
        )

    def problem(self) -> str:
        """Lo que impide numerar, o "" si está todo."""
        if not self.ranges.is_valid():
            return self.tr("Revisa las páginas: por ejemplo 1-3, 5.")
        try:
            self.options().validate()
        except Exception:
            return self.tr("El formato personalizado debe incluir {n}, y las llaves solo para {n} y {total}.")
        return ""

    def is_ready(self) -> bool:
        return not self.problem()


class PageNumbersDialog(_PreviewDialog):
    icon_name = "hash"
    output_suffix = QT_TRANSLATE_NOOP("OutputSuffix", "numerado")

    def title(self):
        return self.tr("Números de página")

    def description(self):
        return self.tr("Numera las páginas con el formato y la posición que prefieras.")

    def action_text(self):
        return self.tr("Numerar páginas")

    def build(self):
        self.add_source()
        self.begin_columns()
        self.fields = PageNumbersForm(self.preset.get("pages", ""))
        self.ranges = self.fields.ranges
        self.form.addWidget(self.fields)
        self.end_columns()
        self.add_output()
        self.fields.changed.connect(self.update_preview)
        self.fields.changed.connect(self.refresh)
        self.finish_build()
        self.update_preview()

    def options(self) -> PageNumberOptions:
        return self.fields.options()

    def is_ready(self):
        return self.source.is_ready() and self.fields.is_ready()

    def preview_target(self) -> tuple[int, pymupdf.Document | None]:
        """La primera página que se numera, con el número que le toca (como el panel en directo)."""
        source = self.source.preview_document()
        if source is None:
            return 0, None
        options = self.options()
        try:
            plan = numbering_plan(parse_page_selection(options.pages, source.page_count, allow_empty_all=True),
                                  options)
            index = min(plan, default=0)
            return index, preview_page_numbers(source, index, options, plan) or preview_page(source, index)
        except Exception:  # páginas o formato a medio escribir: la página tal cual
            return 0, preview_page(source, 0)

    def render_preview(self):
        index, doc = self.preview_target()
        if doc is None:
            return None
        self.preview_label.setText(self.preview_caption() if index == 0
                                   else self.tr("Vista previa de la página {0}").format(index + 1))
        page = doc[0]
        scale = self.preview.render_scale(page.rect)
        return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)

    def job(self):
        source = self.require_source()
        problem = self.fields.problem()
        if problem:
            raise ValidationError(problem)
        output = self.require_output(self.output, [self.source.original_path()])
        return "blackpdf.core.numbering:add_page_numbers", (source, output, self.options()), self.common_kwargs()


class CropDialog(_PreviewDialog):
    icon_name = "crop"
    output_suffix = QT_TRANSLATE_NOOP("OutputSuffix", "recortado")

    def title(self):
        return self.tr("Recortar márgenes")

    def description(self):
        return self.tr("Elimina los márgenes en blanco automáticamente o indica cuánto recortar de cada lado.")

    def action_text(self):
        return self.tr("Recortar")

    def build(self):
        self.add_source()
        self.begin_columns()
        self.mode = SegmentedControl([("auto", self.tr("Automático")), ("manual", self.tr("Manual"))])
        self.add_field(self.tr("Modo"), self.mode)
        self.mode_stack = AutoStack()
        auto_box = QWidget()
        auto_layout = QVBoxLayout(auto_box)
        auto_layout.setContentsMargins(0, 0, 0, 0)
        self.padding = QDoubleSpinBox()
        self.padding.setRange(0, 50)
        self.padding.setValue(4)
        self.padding.setSuffix(" mm")
        auto_layout.addWidget(self.field_block(self.tr("Margen a conservar alrededor del contenido"), self.padding))
        manual_box = QWidget()
        grid = QGridLayout(manual_box)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(12)
        self.margins = {}
        for index, (key, name) in enumerate((("top", self.tr("Superior")), ("bottom", self.tr("Inferior")),
                                             ("left", self.tr("Izquierdo")), ("right", self.tr("Derecho")))):
            spin = QDoubleSpinBox()
            spin.setRange(0, 500)
            spin.setValue(10)
            spin.setSuffix(" mm")
            spin.valueChanged.connect(self.update_preview)
            spin.valueChanged.connect(lambda _: self.refresh())
            self.margins[key] = spin
            grid.addWidget(self.field_block(name, spin), index // 2, index % 2)
        self.mode_stack.addWidget(auto_box)
        self.mode_stack.addWidget(manual_box)
        self.form.addWidget(self.mode_stack)
        self.mode.changed.connect(lambda key: (self.mode_stack.setCurrentIndex(0 if key == "auto" else 1), self.update_preview(),
                                               self.refresh()))
        self.ranges = PageRangeEdit(allow_empty=True)
        self.ranges.setText(self.preset.get("pages", ""))
        self.ranges.textChanged.connect(lambda _: self.refresh())
        self.add_field(self.tr("Páginas"), self.ranges, self.tr("Déjalo vacío para todas."))
        self.end_columns()
        self.add_output()
        self.padding.valueChanged.connect(self.update_preview)
        self.finish_build()
        self.update_preview()

    def _margins(self) -> Margins:
        return Margins(
            top=self.margins["top"].value() * MM,
            right=self.margins["right"].value() * MM,
            bottom=self.margins["bottom"].value() * MM,
            left=self.margins["left"].value() * MM,
        )

    def _no_margins(self) -> bool:
        return self.mode.value() == "manual" and self._margins().is_zero()

    def refresh(self):
        super().refresh()
        if hasattr(self, "margins") and self._task is None:
            hint = self.tr("Indica cuánto recortar: al menos un margen mayor que 0.")
            if self._no_margins():
                self.set_status(hint)
            elif self.status.text() == hint:
                self.set_status("")

    def is_ready(self):
        if not self.source.is_ready() or not self.ranges.is_valid():
            return False
        return not self._no_margins()

    def apply_to_preview(self, doc):
        if self.mode.value() == "auto":
            auto_crop_page(doc[0], self.padding.value() * MM)
        else:
            crop_page(doc[0], self._margins())

    def job(self):
        source = self.require_source()
        output = self.require_output(self.output, [self.source.original_path()])
        auto = self.mode.value() == "auto"
        return "blackpdf.core.geometry:crop_pdf", (source, output, None if auto else self._margins()), {
            "auto": auto,
            "padding": self.padding.value() * MM,
            "pages": self.ranges.text(),
            **self.common_kwargs(),
        }


class ResizeDialog(_PreviewDialog):
    icon_name = "scaling"
    output_suffix = QT_TRANSLATE_NOOP("OutputSuffix", "redimensionado")

    def title(self):
        return self.tr("Cambiar tamaño de página")

    def description(self):
        return self.tr("Ajusta todas las páginas a A4, Carta u otro tamaño, escalando el contenido sin deformarlo.")

    def action_text(self):
        return self.tr("Cambiar tamaño")

    def build(self):
        self.add_source()
        self.begin_columns()
        self.paper = QComboBox()
        for key, name in (("A4", "A4 (210 x 297 mm)"), ("letter", self.tr("Carta (216 x 279 mm)")),
                          ("A3", "A3 (297 x 420 mm)"), ("A5", "A5 (148 x 210 mm)"), ("legal", "Legal (216 x 356 mm)")):
            self.paper.addItem(name, key)
        self.add_field(self.tr("Tamaño de papel"), self.paper)
        self.orientation = SegmentedControl(
            [("auto", self.tr("Según la página")), ("portrait", self.tr("Vertical")), ("landscape", self.tr("Horizontal"))]
        )
        self.add_field(self.tr("Orientación"), self.orientation)
        self.form.addWidget(label(self.tr(
            "Las anotaciones se incorporan al contenido de la página para conservarlas."), "caption", wrap=True))
        self.end_columns()
        self.add_output()
        self.paper.currentIndexChanged.connect(self.update_preview)
        self.orientation.changed.connect(self.update_preview)
        self.finish_build()
        self.update_preview()

    def render_preview(self):
        doc = preview_page(self.source.preview_document())
        if doc is None:
            return None
        resized = resize_document(doc, self.paper.currentData(), self.orientation.value())
        page = resized[0]
        scale = self.preview.render_scale(page.rect)
        return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)

    def job(self):
        source = self.require_source()
        output = self.require_output(self.output, [self.source.original_path()])
        return "blackpdf.core.geometry:resize_pdf", (source, output, self.paper.currentData(), self.orientation.value()), \
            self.common_kwargs()


class FlattenDialog(_SingleSourceDialog):
    icon_name = "layers"
    output_suffix = QT_TRANSLATE_NOOP("OutputSuffix", "aplanado")

    def title(self):
        return self.tr("Aplanar PDF")

    def description(self):
        return self.tr(
            "Convierte anotaciones y campos de formulario en contenido fijo: se ven igual en cualquier "
            "programa y ya no se pueden modificar."
        )

    def action_text(self):
        return self.tr("Aplanar")

    def build(self):
        self.add_source()
        self.annotations = QCheckBox(self.tr("Anotaciones (dibujos, resaltados, notas, firmas)"))
        self.annotations.setChecked(True)
        self.forms = QCheckBox(self.tr("Campos de formulario"))
        self.forms.setChecked(True)
        self.form.addWidget(self.annotations)
        self.form.addWidget(self.forms)
        self.annotations.toggled.connect(lambda _: self.refresh())
        self.forms.toggled.connect(lambda _: self.refresh())
        self.add_output()
        self.finish_build()

    def is_ready(self):
        return self.source.is_ready() and (self.annotations.isChecked() or self.forms.isChecked())

    def job(self):
        source = self.require_source()
        output = self.require_output(self.output, [self.source.original_path()])
        return "blackpdf.core.forms:flatten_pdf", (source, output), {
            "annotations": self.annotations.isChecked(),
            "forms": self.forms.isChecked(),
            **self.common_kwargs(),
        }


# ======================================================================
# Encabezado y pie de página
# ======================================================================
def _date_patterns() -> list[str]:
    """Formatos de fecha del idioma: el corto con el año entero, el largo sin el día de la semana, e ISO."""
    locale = QLocale()
    short = locale.dateFormat(QLocale.FormatType.ShortFormat)
    short = re.sub(r"(?<!y)y{1,2}(?!y)", "yyyy", short)
    short = re.sub(r"(?<!d)d(?!d)", "dd", short)
    short = re.sub(r"(?<!M)M(?!M)", "MM", short)
    long = re.sub(r"\s*,?\s*dddd\s*,?\s*", " ", locale.dateFormat(QLocale.FormatType.LongFormat)).strip()
    patterns: list[str] = []
    for pattern in (short, long, "yyyy-MM-dd"):
        if pattern and pattern not in patterns:
            patterns.append(pattern)
    return patterns


def _font_row(titles: tuple[str, str, str], font: str, size: int, color: str,
              sizes: tuple[int, int] = (6, 72)) -> tuple[QWidget, QComboBox, QSpinBox, ColorButton]:
    """Fila «Fuente / Tamaño / Color» de los formularios que escriben texto en la página."""
    font_box = QComboBox()
    for key, name in FONT_CHOICES.items():
        font_box.addItem(name, key)
    font_box.setCurrentIndex(max(0, font_box.findData(font)))
    size_box = QSpinBox()
    size_box.setRange(*sizes)
    size_box.setValue(size)
    size_box.setSuffix(" pt")
    color_button = ColorButton(color, PRESET_COLORS)
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(12)
    layout.addWidget(field_block(titles[0], font_box), 2)
    layout.addWidget(field_block(titles[1], size_box), 1)
    layout.addWidget(field_block(titles[2], color_button), 0)
    return row, font_box, size_box, color_button


def _millimetres(value: float, maximum: int = 100) -> QSpinBox:
    box = QSpinBox()
    box.setRange(0, maximum)
    box.setValue(round(value))
    box.setSuffix(" mm")
    return box


class HeaderFooterForm(QWidget):
    """Ajustes del encabezado y el pie: un texto en cada una de las seis posiciones que se quiera.

    Los textos llevan variables entre llaves que se ven en el idioma de la interfaz ({fecha}, {archivo});
    :meth:`options` las pasa a las de core ({date}, {file}). {n} y {total} son iguales en todos.
    """

    changed = Signal()

    def __init__(self, preset: dict | None = None, parent=None):
        super().__init__(parent)
        preset = preset or {}
        self.page_count = 0
        self._file_name = ""
        form = QVBoxLayout(self)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(16)

        texts = preset.get("texts") or {"top-left": "{file}", "top-right": "{date}",
                                        "bottom-center": self.tr("Página {n} de {total}")}
        self.texts: dict[str, QLineEdit] = {}
        columns = (("left", self.tr("Izquierda")), ("center", self.tr("Centro")), ("right", self.tr("Derecha")))
        for row, title in (("top", self.tr("Encabezado (arriba)")), ("bottom", self.tr("Pie de página (abajo)"))):
            box = QWidget()
            grid = QGridLayout(box)
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setHorizontalSpacing(12)
            grid.setVerticalSpacing(8)
            grid.setColumnStretch(1, 1)
            for line, (column, name) in enumerate(columns):
                key = f"{row}-{column}"
                edit = QLineEdit(self._to_display(texts.get(key, "")))
                clearable(edit)
                add = edit.addAction(icons.icon("plus"), QLineEdit.ActionPosition.TrailingPosition)
                add.setToolTip(self.tr("Añadir el número de página, la fecha o el nombre del archivo"))
                add.triggered.connect(lambda _=False, e=edit: self._show_variables(e))
                self.texts[key] = edit
                grid.addWidget(label(name, "muted"), line, 0)
                grid.addWidget(edit, line, 1)
            form.addWidget(field_block(title, box))
        form.addWidget(label(self.tr("Con + añades el número de página, el total, la fecha de hoy o el nombre del "
                                     "archivo."), "caption", wrap=True))

        self.date_format = QComboBox()
        today = QDate.currentDate()
        for pattern in _date_patterns():
            self.date_format.addItem(QLocale().toString(today, pattern), pattern)
        self.date_block = field_block(self.tr("Formato de la fecha"), self.date_format)
        form.addWidget(self.date_block)

        row, self.font_box, self.size_box, self.color = _font_row(
            (self.tr("Fuente"), self.tr("Tamaño"), self.tr("Color")), preset.get("font", "helv"),
            preset.get("size", 10), preset.get("color", "#3F3F46"))
        form.addWidget(row)
        self.margin_y = _millimetres(preset.get("margin", 10))
        self.margin_x = _millimetres(preset.get("margin", 15))
        form.addWidget(field_row(field_block(self.tr("Margen arriba y abajo"), self.margin_y),
                                 field_block(self.tr("Margen a los lados"), self.margin_x)))

        self.ranges = PageRangeEdit(allow_empty=True)
        self.ranges.setText(preset.get("pages", ""))
        self.parity = SegmentedControl([("all", self.tr("Todas")), ("odd", self.tr("Impares")), ("even", self.tr("Pares"))])
        pages = QWidget()
        pages_layout = QVBoxLayout(pages)
        pages_layout.setContentsMargins(0, 0, 0, 0)
        pages_layout.setSpacing(8)
        pages_layout.addWidget(self.ranges)
        pages_layout.addWidget(self.parity)
        form.addWidget(field_block(self.tr("Páginas"), pages, self.tr("Déjalo vacío para todas.")))
        self.start = QSpinBox()
        self.start.setRange(0, 99999)
        self.start.setValue(preset.get("start", 1))
        form.addWidget(field_row(field_block(self.tr("Primer número de página"), self.start), QWidget()))

        for edit in self.texts.values():
            edit.textChanged.connect(self._texts_changed)
        for signal in (self.date_format.currentIndexChanged, self.font_box.currentIndexChanged,
                       self.size_box.valueChanged, self.color.colorChanged, self.margin_x.valueChanged,
                       self.margin_y.valueChanged, self.ranges.textChanged, self.parity.changed,
                       self.start.valueChanged):
            signal.connect(lambda *_: self.changed.emit())
        self._texts_changed()

    # ---------- variables ----------
    def _names(self) -> dict[str, str]:
        """Cómo se escribe cada variable de core en este idioma (sin llaves)."""
        return {"date": self.tr("fecha"), "file": self.tr("archivo")}

    def _to_display(self, text: str) -> str:
        for key, name in self._names().items():
            text = text.replace("{%s}" % key, "{%s}" % name)
        return text

    def _to_core(self, text: str) -> str:
        for key, name in self._names().items():
            text = text.replace("{%s}" % name, "{%s}" % key)
        return text

    def _show_variables(self, edit: QLineEdit) -> None:
        names = self._names()
        menu = QMenu(self)
        for text, value, sample in (
            (self.tr("Número de página"), "{n}", "1"),
            (self.tr("Total de páginas"), "{total}", str(self.page_count) if self.page_count else ""),
            (self.tr("Página 1 de 10"), self.tr("Página {n} de {total}"), ""),
            (self.tr("Fecha de hoy"), "{%s}" % names["date"], self._date_text()),
            (self.tr("Nombre del archivo"), "{%s}" % names["file"], self._file_name),
        ):
            # Lo que saldrá, a la derecha como un atajo: así se entiende qué es cada variable («&&»: un «&» del
            # nombre del archivo no es un acelerador).
            action = menu.addAction(f"{text}\t{sample.replace('&', '&&')}" if sample else text)
            action.triggered.connect(lambda _=False, v=value: self._insert(edit, v))
        menu.exec(edit.mapToGlobal(QPoint(edit.width() - menu.sizeHint().width(), edit.height() + 4)))

    @staticmethod
    def _insert(edit: QLineEdit, value: str) -> None:
        text, cursor = edit.text(), edit.cursorPosition()
        if cursor > 0 and not text[cursor - 1].isspace():
            value = " " + value
        if cursor < len(text) and not text[cursor].isspace():
            value += " "
        edit.insert(value)
        edit.setFocus()

    def _uses_date(self) -> bool:
        tokens = ("{date}", "{%s}" % self._names()["date"])
        return any(token in edit.text() for edit in self.texts.values() for token in tokens)

    def _texts_changed(self, *_) -> None:
        self.date_block.setVisible(self._uses_date())
        self.changed.emit()

    def _date_text(self) -> str:
        return QLocale().toString(QDate.currentDate(), self.date_format.currentData())

    # ---------- estado ----------
    def set_page_count(self, count: int) -> None:
        self.page_count = count
        self.ranges.set_page_count(count)

    def set_file_name(self, name: str) -> None:
        self._file_name = name

    def options(self) -> HeaderFooterOptions:
        return HeaderFooterOptions(
            texts={key: self._to_core(edit.text()) for key, edit in self.texts.items() if edit.text().strip()},
            start=self.start.value(),
            font=self.font_box.currentData(),
            font_size=float(self.size_box.value()),
            color=_rgb(self.color.color()),
            margin_x=self.margin_x.value() * MM,
            margin_y=self.margin_y.value() * MM,
            pages=self.ranges.text(),
            parity=self.parity.value(),
            date=self._date_text() if self._uses_date() else "",
            file_name=self._file_name,
        )

    def problem(self) -> str:
        """Lo que impide ponerlo, o "" si está todo."""
        if not any(edit.text().strip() for edit in self.texts.values()):
            return self.tr("Escribe algún texto arriba o abajo.")
        if not self.ranges.is_valid():
            return self.tr("Revisa las páginas: por ejemplo 1-3, 5.")
        if self.page_count and self.parity.value() != "all":
            try:
                targets = parse_page_selection(self.ranges.text(), self.page_count, allow_empty_all=True)
            except BlackPdfError:
                return self.tr("Revisa las páginas: por ejemplo 1-3, 5.")
            if not header_footer_plan(targets, self.options()):
                return (self.tr("Ninguna de esas páginas es impar.") if self.parity.value() == "odd"
                        else self.tr("Ninguna de esas páginas es par."))
        return ""

    def is_ready(self) -> bool:
        return not self.problem()


class HeaderFooterDialog(PageNumbersDialog):
    """El mismo formulario que el panel en directo, para un archivo que no está abierto."""

    icon_name = "file-type"
    output_suffix = QT_TRANSLATE_NOOP("OutputSuffix", "encabezado")

    def title(self):
        return self.tr("Encabezado y pie de página")

    def description(self):
        return self.tr("Pon texto arriba y abajo de las páginas: el número, la fecha, el nombre del archivo o lo "
                       "que quieras.")

    def action_text(self):
        return self.tr("Añadir encabezado y pie")

    def build(self):
        self.add_source()
        self.begin_columns()
        self.fields = HeaderFooterForm(self.preset)
        self.ranges = self.fields.ranges
        self.form.addWidget(self.fields)
        self.end_columns()
        self.add_output()
        self.fields.changed.connect(self.update_preview)
        self.fields.changed.connect(self.refresh)
        self.finish_build()
        self.update_preview()

    def on_source_changed(self):
        self.fields.set_page_count(self.source.page_count)
        self.fields.set_file_name(self.source.stem())
        self.update_preview()

    def options(self) -> HeaderFooterOptions:
        return self.fields.options()

    def preview_target(self) -> tuple[int, pymupdf.Document | None]:
        """La primera página que lleva encabezado o pie, ya con ellos."""
        source = self.source.preview_document()
        if source is None:
            return 0, None
        options = self.options()
        try:
            plan = header_footer_plan(parse_page_selection(options.pages, source.page_count, allow_empty_all=True),
                                      options)
            index = min(plan, default=0)
            return index, preview_header_footer(source, index, options, plan) or preview_page(source, index)
        except Exception:  # páginas a medio escribir o sin texto: la página tal cual
            return 0, preview_page(source, 0)

    def job(self):
        source = self.require_source()
        problem = self.fields.problem()
        if problem:
            raise ValidationError(problem)
        output = self.require_output(self.output, [self.source.original_path()])
        return "blackpdf.core.numbering:add_header_footer", (source, output, self.options()), self.common_kwargs()


# ======================================================================
# Numeración Bates
# ======================================================================
class BatesForm(QWidget):
    """Ajustes de la numeración Bates: los usan el diálogo de varios archivos y el panel en directo."""

    changed = Signal()

    def __init__(self, preset: dict | None = None, parent=None):
        super().__init__(parent)
        options = (preset or {}).get("bates") or BatesOptions()
        self.page_count = 0
        form = QVBoxLayout(self)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(16)

        self.prefix = QLineEdit(options.prefix)
        self.prefix.setPlaceholderText(self.tr("Opcional"))
        self.digits = QSpinBox()
        self.digits.setRange(1, BATES_MAX_DIGITS)
        self.digits.setValue(options.digits)
        self.digits.setToolTip(self.tr("Con 6 cifras, el 1 se escribe 000001."))
        self.suffix = QLineEdit(options.suffix)
        self.suffix.setPlaceholderText(self.tr("Opcional"))
        code = QWidget()
        code_layout = QHBoxLayout(code)
        code_layout.setContentsMargins(0, 0, 0, 0)
        code_layout.setSpacing(12)
        code_layout.addWidget(field_block(self.tr("Prefijo"), self.prefix), 3)
        code_layout.addWidget(field_block(self.tr("Cifras"), self.digits), 2)
        code_layout.addWidget(field_block(self.tr("Sufijo"), self.suffix), 3)
        for edit in (self.prefix, self.suffix):  # a la altura de «Cifras», en la misma fila
            edit.setFixedHeight(self.digits.sizeHint().height())
        form.addWidget(code)
        self.start = QSpinBox()
        self.start.setRange(0, 999_999_999)
        self.start.setValue(options.start)
        self.summary = label("", "caption", wrap=True)
        start = QWidget()
        start_layout = QVBoxLayout(start)
        start_layout.setContentsMargins(0, 0, 0, 0)
        start_layout.setSpacing(8)
        start_layout.addWidget(field_row(field_block(self.tr("Primer número"), self.start), QWidget()))
        start_layout.addWidget(self.summary)
        form.addWidget(start)

        position_row = QWidget()
        position_layout = QHBoxLayout(position_row)
        position_layout.setContentsMargins(0, 0, 0, 0)
        position_layout.setSpacing(16)
        self.position = PositionPicker(
            [["top-left", "top-center", "top-right"], ["", "", ""], ["bottom-left", "bottom-center", "bottom-right"]],
            options.position,
        )
        position_layout.addWidget(self.position)
        side = QVBoxLayout()
        side.setSpacing(8)
        self.margin = _millimetres(options.margin / MM)
        side.addWidget(field_block(self.tr("Margen"), self.margin))
        side.addStretch(1)
        position_layout.addLayout(side, 1)
        form.addWidget(field_block(self.tr("Posición"), position_row))
        row, self.font_box, self.size_box, self.color = _font_row(
            (self.tr("Fuente"), self.tr("Tamaño"), self.tr("Color")), options.font, int(options.font_size),
            QColor.fromRgbF(*options.color).name())
        form.addWidget(row)

        for signal in (self.prefix.textChanged, self.digits.valueChanged, self.suffix.textChanged,
                       self.start.valueChanged, self.position.changed, self.margin.valueChanged,
                       self.font_box.currentIndexChanged, self.size_box.valueChanged, self.color.colorChanged):
            signal.connect(lambda *_: (self._update_summary(), self.changed.emit()))
        self._update_summary()

    def set_page_count(self, count: int) -> None:
        """Páginas que se van a numerar (0 si no se sabe): el resumen dice del primer al último código."""
        self.page_count = count
        self._update_summary()

    def _update_summary(self) -> None:
        options = self.options()
        first = bates_code(options, options.start)
        if self.page_count > 1:
            text = self.tr("Del {0} al {1}").format(first, bates_code(options, options.start + self.page_count - 1))
        else:
            text = self.tr("Primer código: {0}").format(first)
        self.summary.setText(text)

    def options(self) -> BatesOptions:
        return BatesOptions(
            prefix=self.prefix.text(),
            digits=self.digits.value(),
            suffix=self.suffix.text(),
            start=self.start.value(),
            position=self.position.value(),
            font=self.font_box.currentData(),
            font_size=float(self.size_box.value()),
            color=_rgb(self.color.color()),
            margin=self.margin.value() * MM,
        )

    def problem(self) -> str:
        return ""

    def is_ready(self) -> bool:
        return not self.problem()


class BatesDialog(ToolDialog):
    """Numeración Bates de varios archivos seguidos: cada uno se guarda aparte, con la numeración continuada."""

    icon_name = "file-stack"
    output_mode = "folder"
    output_suffix = QT_TRANSLATE_NOOP("OutputSuffix", "bates")

    def title(self):
        return self.tr("Numeración Bates")

    def description(self):
        return self.tr("Pon un código único en cada página (por ejemplo, EXP-000001) que sigue de un archivo al "
                       "siguiente. Cada archivo se guarda aparte y los originales no cambian.")

    def action_text(self):
        return self.tr("Numerar archivos")

    def build(self):
        self._passwords: dict[str, str] = {}
        self._counts: dict[str, tuple[int | None, bool]] = {}
        self._preview_path = ""
        self._preview_doc: pymupdf.Document | None = None
        self._last: tuple[str, int] | None = None

        self.files = FileListWidget((".pdf",), pdf_filter(), self)
        self.files.list.setMinimumHeight(120)
        self.add_field(self.tr("Archivos, en el orden en que se numeran"), self.files)
        self.note = label("", "caption", wrap=True)
        self.note.setVisible(False)
        self.form.addWidget(self.note)

        holder = QWidget()
        columns = QHBoxLayout(holder)
        columns.setContentsMargins(0, 0, 0, 0)
        columns.setSpacing(24)
        self.fields = BatesForm(self.preset)
        columns.addWidget(self.fields, 1)
        right = QVBoxLayout()
        right.setSpacing(8)
        self.preview = PagePreview(self._render_preview, self, 240)
        right.addWidget(self.preview)
        caption = label(self.tr("Primera página del primer archivo"), "caption")
        caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        right.addWidget(caption)
        right.addStretch(1)
        columns.addLayout(right)
        self.form.addWidget(holder)

        self.output = OutputPicker("folder", "", self)
        self.add_field(self.tr("Carpeta de destino"), self.output,
                       self.tr("Cada archivo se guarda como uno nuevo, con «_bates» al final del nombre."))

        self.files.changed.connect(self._files_changed)
        self.fields.changed.connect(self._options_changed)
        context = self.context
        files = list(self.preset.get("files", []))
        if not files and context is not None and context.path:
            files = [context.path]
        if context is not None and context.modified and context.path in files:
            self.note.setText(self.tr("«{0}» tiene cambios sin guardar: se numera tal como está guardado.").format(
                Path(context.path).name))
            self.note.setVisible(True)
        if files:
            self.files.add_files(files)

    # ---------- páginas de cada archivo ----------
    def _info(self, path: str) -> tuple[int | None, bool]:
        """(páginas, o None si no se sabe; si pide contraseña). Se mira una vez por archivo: abrirlo lo lee entero."""
        if path not in self._counts:
            count, protected = None, False
            try:
                protected = needs_password(path)
                password = self._passwords.get(path)
                if password is not None or not protected:
                    with open_pdf(path, password) as doc:
                        count = doc.page_count
            except BlackPdfError:
                count = None
            self._counts[path] = (count, protected)
        return self._counts[path]

    def _count(self, path: str) -> int | None:
        return self._info(path)[0]

    def _update_ranges(self) -> None:
        """Cada archivo de la lista con sus páginas y los códigos que le tocan; el resumen, con todos."""
        options = self.fields.options()
        protected = self.tr("(protegido)")
        number = options.start
        known = True
        total = 0
        for row in range(self.files.list.count()):
            item = self.files.list.item(row)
            path = item.data(Qt.ItemDataRole.UserRole)
            count, is_protected = self._info(path)
            name = Path(path).name
            if count is None:
                known = False
                item.setText(f"{name}    {protected}" if is_protected else name)
                continue
            pages = self.tr("1 pág.") if count == 1 else self.tr("{0} págs.").format(count)
            if known:
                codes = bates_code(options, number) if count == 1 else "{0} – {1}".format(
                    bates_code(options, number), bates_code(options, number + count - 1))
                item.setText(f"{name}    {pages}  ·  {codes}")
            else:
                item.setText(f"{name}    {pages}")
            number += count
            total += count
        self.fields.set_page_count(total if known else 0)

    def _files_changed(self) -> None:
        files = self.files.files()
        if files:
            self.output.suggest(str(Path(files[0]).parent))
        self._update_ranges()
        self.preview.schedule()
        self.refresh()

    def _options_changed(self) -> None:
        self._update_ranges()
        self.preview.schedule()
        self.refresh()

    def _render_preview(self):
        files = self.files.files()
        if not files:
            return None
        if files[0] != self._preview_path:
            self._preview_path = files[0]
            self._close_preview()
            try:
                self._preview_doc = open_pdf(files[0], self._passwords.get(files[0]))
            except BlackPdfError:
                pass
        if self._preview_doc is None:
            return None
        page = preview_bates(self._preview_doc, 0, self.fields.options())[0]
        scale = self.preview.render_scale(page.rect)
        return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)

    def _close_preview(self) -> None:
        if self._preview_doc is not None:
            self._preview_doc.close()
            self._preview_doc = None

    def done(self, result: int) -> None:
        self._close_preview()
        super().done(result)

    # ---------- ejecución ----------
    def is_ready(self):
        return bool(self.files.files()) and self.fields.is_ready()

    def _ask(self, path: str) -> str | None:
        retry = False
        while True:
            password = ask_password(self, path, retry)
            if password is None:
                return None
            try:
                open_pdf(path, password).close()
            except WrongPasswordError:
                retry = True
                continue
            self._passwords[path] = password
            self._counts.pop(path, None)
            self._preview_path = ""  # si era el primero, ya se puede ver
            return password

    def job(self):
        files = self.files.files()
        if not files:
            raise ValidationError(self.tr("Añade al menos un archivo."))
        folder = self.require_folder(self.output, files)
        passwords = {}
        for index, path in enumerate(files):
            if needs_password(path):
                password = self._passwords.get(path) or self._ask(path)
                if password is None:
                    raise ValidationError(self.tr("Falta la contraseña de «{0}».").format(Path(path).name))
                passwords[index] = password
        self._update_ranges()
        # Antes de empezar, que se puedan abrir todos: si no, quedarían numerados solo los de delante.
        unreadable = next((path for path in files if self._count(path) is None), None)
        if unreadable is not None:
            raise ValidationError(self.tr("No se puede abrir «{0}». Quítalo de la lista o prueba con otro.").format(
                Path(unreadable).name))
        options = self.fields.options()
        following = options.start + sum(self._count(path) for path in files)
        self._last = (bates_code(options, following - 1), following)
        settings().last_directory = folder
        return "blackpdf.core.numbering:add_bates_numbers", (files, folder, options), {"passwords": passwords}

    def describe_result(self, result):
        title, detail, paths = super().describe_result(result)
        if self._last is not None:
            last, following = self._last
            detail += "\n" + self.tr("El último código es {0}. Para seguir con otros archivos, empieza en {1}.").format(
                last, following)
        return title, detail, paths
