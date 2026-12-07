"""Reconocer texto (OCR) en documentos escaneados."""

from __future__ import annotations

from PySide6.QtCore import QT_TRANSLATE_NOOP, QCoreApplication
from PySide6.QtWidgets import QCheckBox, QComboBox

from ...core.ocr import available_languages
from .. import i18n
from ..widgets import PageRangeEdit, label
from .base import ValidationError
from .organize import _SingleSourceDialog

# Nombres de los idiomas de Tesseract (ISO 639-2) en el idioma de la interfaz.
OCR_NAMES = {
    "spa": QT_TRANSLATE_NOOP("OcrDialog", "Español"),
    "eng": QT_TRANSLATE_NOOP("OcrDialog", "Inglés"),
    "por": QT_TRANSLATE_NOOP("OcrDialog", "Portugués"),
    "fra": QT_TRANSLATE_NOOP("OcrDialog", "Francés"),
    "deu": QT_TRANSLATE_NOOP("OcrDialog", "Alemán"),
    "ita": QT_TRANSLATE_NOOP("OcrDialog", "Italiano"),
    "cat": QT_TRANSLATE_NOOP("OcrDialog", "Catalán"),
    "glg": QT_TRANSLATE_NOOP("OcrDialog", "Gallego"),
    "eus": QT_TRANSLATE_NOOP("OcrDialog", "Euskera"),
    "nld": QT_TRANSLATE_NOOP("OcrDialog", "Neerlandés"),
}
# Idioma de la interfaz -> idioma de OCR que se propone primero.
UI_TO_OCR = {"es": "spa", "en": "eng", "pt": "por", "fr": "fra"}


def language_name(code: str) -> str:
    return QCoreApplication.translate("OcrDialog", OCR_NAMES[code]) if code in OCR_NAMES else code


def language_combo() -> QComboBox:
    """Idiomas de reconocimiento instalados: el de la interfaz primero, y con el inglés para textos mezclados."""
    languages = available_languages()
    combo = QComboBox()
    first = UI_TO_OCR.get(i18n.current(), "eng")
    for code in sorted(languages, key=lambda c: (c != first, c != "eng", language_name(c))):
        combo.addItem(language_name(code), [code])
    if first != "eng" and first in languages and "eng" in languages:
        # Documentos mezclados (p. ej. español con términos en inglés).
        combo.insertItem(1, QCoreApplication.translate("OcrDialog", "{0} + {1}").format(
            language_name(first), language_name("eng")), [first, "eng"])
    combo.setCurrentIndex(0)
    return combo


class OcrDialog(_SingleSourceDialog):
    icon_name = "scan-text"
    output_suffix = QT_TRANSLATE_NOOP("OutputSuffix", "ocr")

    def title(self):
        return self.tr("Reconocer texto (OCR)")

    def description(self):
        return self.tr(
            "Convierte las páginas escaneadas en texto que se puede buscar, seleccionar y copiar. "
            "Todo se procesa en tu equipo."
        )

    def action_text(self):
        return self.tr("Reconocer texto")

    def build(self):
        self.add_source()
        self.language = language_combo()
        self.quality = QComboBox()
        self.quality.addItem(self.tr("Rápida (200 ppp)"), 200)
        self.quality.addItem(self.tr("Precisa (300 ppp)"), 300)
        self.quality.setCurrentIndex(1)
        self.add_row(self.field_block(self.tr("Idioma del documento"), self.language),
                     self.field_block(self.tr("Calidad"), self.quality))
        self.skip = QCheckBox(self.tr("Omitir las páginas que ya tienen texto"))
        self.skip.setChecked(True)
        self.form.addWidget(self.skip)
        self.ranges = PageRangeEdit(allow_empty=True)
        self.ranges.textChanged.connect(lambda _: self.refresh())
        self.add_field(self.tr("Páginas"), self.ranges, self.tr("Déjalo vacío para todas."))
        self.form.addWidget(label(self.tr(
            "Las páginas reconocidas se guardan como imagen con el texto encima, igual que hace un escáner con OCR."),
            "caption", wrap=True))
        self.add_output()
        self.finish_build()

    def on_source_changed(self):
        self.ranges.set_page_count(self.source.page_count)

    def is_ready(self):
        return self.source.is_ready() and self.ranges.is_valid() and self.language.count() > 0

    def job(self):
        source = self.require_source()
        if self.language.count() == 0:
            raise ValidationError(self.tr("No hay idiomas de reconocimiento instalados."))
        output = self.require_output(self.output, [self.source.original_path()])
        return "blackpdf.core.ocr:ocr_pdf", (source, output), {
            "languages": self.language.currentData(),
            "dpi": int(self.quality.currentData()),
            "pages": self.ranges.text(),
            "skip_text_pages": self.skip.isChecked(),
            **self.common_kwargs(),
        }
