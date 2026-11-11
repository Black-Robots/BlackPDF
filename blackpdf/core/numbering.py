"""Números de página, encabezado y pie de página, y numeración Bates.

Las tres herramientas estampan texto en alguna de las seis posiciones de la página (arriba o abajo, a la
izquierda, en el centro o a la derecha) con el mismo código:

- Números de página: un número, en una posición, con el formato elegido.
- Encabezado y pie: un texto en cada posición que se quiera, con variables (número, total, fecha y
  nombre del archivo), en un rango de páginas o solo en las pares o las impares.
- Bates: un código único por página (prefijo, número con ceros y sufijo) que sigue de un archivo al
  siguiente, como en los expedientes judiciales.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf

from .document import PdfSource, open_pdf, page_copy, save_pdf, source_stem
from .errors import EmptyInputError, InvalidOptionError
from .files import safe_filename, unique_path
from .progress import ProgressCallback, report
from .ranges import parse_page_selection
from .text import font_for

POSITIONS = (
    "top-left", "top-center", "top-right",
    "bottom-left", "bottom-center", "bottom-right",
)

FORMAT_PRESETS: dict[str, str] = {
    "number": "{n}",
    "number-total": "{n}/{total}",
    "page": "Página {n}",
    "page-of": "Página {n} de {total}",
}

PARITIES = ("all", "odd", "even")

BATES_MAX_DIGITS = 15


def _check_style(positions: Sequence[str], font_size: float, *margins: float) -> None:
    if any(position not in POSITIONS for position in positions):
        raise InvalidOptionError("posición", option="position")
    if font_size <= 0 or font_size > 200:
        raise InvalidOptionError("tamaño de fuente", option="font_size")
    if any(margin < 0 for margin in margins):
        raise InvalidOptionError("margen", option="margin")


def _stamp(page: pymupdf.Page, text: str, position: str, font_info, size: float,
           color: tuple[float, float, float], margin_x: float, margin_y: float) -> None:
    """Escribe ``text`` derecho (también en páginas giradas) en una de las seis posiciones de ``POSITIONS``."""
    font, fontname, fontfile = font_info
    vertical, horizontal = position.split("-")
    width = font.text_length(text, fontsize=size)
    rect = page.rect
    if horizontal == "left":
        x = rect.x0 + margin_x
    elif horizontal == "right":
        x = rect.x1 - margin_x - width
    else:
        x = rect.x0 + (rect.width - width) / 2
    if vertical == "top":
        y = rect.y0 + margin_y + size * 0.8
    else:
        y = rect.y1 - margin_y
    point = pymupdf.Point(x, y) * page.derotation_matrix
    page.insert_text(point, text, fontsize=size, fontname=fontname, fontfile=fontfile, color=color,
                     rotate=page.rotation)


# ======================================================================
# Números de página
# ======================================================================
@dataclass
class PageNumberOptions:
    position: str = "bottom-center"
    template: str = "{n}"
    """Texto con los marcadores {n} (número) y {total} (total)."""
    start: int = 1
    font: str = "helv"
    font_size: float = 11.0
    color: tuple[float, float, float] = (0.25, 0.25, 0.27)
    margin: float = 28.0
    pages: str = ""
    skip_first: bool = False

    def validate(self) -> None:
        _check_style([self.position], self.font_size, self.margin)
        if "{n}" not in self.template:
            raise InvalidOptionError("el formato debe incluir {n}", option="template")
        try:
            self.template.format(n=1, total=1)
        except (KeyError, IndexError, ValueError) as exc:
            raise InvalidOptionError(str(exc), option="template") from exc


def format_number(template: str, number: int, total: int) -> str:
    return template.format(n=number, total=total)


def numbering_plan(targets: list[int], options: PageNumberOptions) -> dict[int, tuple[int, int]]:
    """Qué número lleva cada página que se numera, y el total: ``{índice: (número, total)}``.

    La numeración avanza solo en las páginas numeradas: si se numeran las
    páginas 3-10 empezando en 1, la página 3 lleva el 1. {total} es el número
    de páginas numeradas más el desplazamiento inicial. Se numera en el orden del
    documento aunque el rango venga al revés («5-1») o desordenado («2-5,1»).
    """
    targets = sorted(set(targets))
    if options.skip_first and targets and targets[0] == 0:
        targets = targets[1:]
    total = len(targets) + options.start - 1
    return {index: (options.start + position, total) for position, index in enumerate(targets)}


def _number_font(options: PageNumberOptions, plan: dict[int, tuple[int, int]]):
    total = max((t for _, t in plan.values()), default=options.start)
    return font_for(options.font, "", format_number(options.template, total, total))


def _stamp_number(page: pymupdf.Page, text: str, options: PageNumberOptions, font_info) -> None:
    _stamp(page, text, options.position, font_info, options.font_size, options.color, options.margin, options.margin)


def apply_page_numbers(
    doc: pymupdf.Document,
    options: PageNumberOptions,
    indices: list[int] | None = None,
    progress: ProgressCallback | None = None,
) -> None:
    """Escribe el número en cada página indicada (todas si no se indican), según :func:`numbering_plan`."""
    options.validate()
    plan = numbering_plan(indices if indices is not None else list(range(doc.page_count)), options)
    font_info = _number_font(options, plan)
    for position, (index, (number, total)) in enumerate(plan.items()):
        report(progress, position, len(plan))
        _stamp_number(doc[index], format_number(options.template, number, total), options, font_info)


def preview_page_numbers(
    doc: pymupdf.Document, index: int, options: PageNumberOptions, plan: dict[int, tuple[int, int]]
) -> pymupdf.Document | None:
    """La página ``index`` con el número que le tocaría, en un documento aparte (vista previa en directo).

    None si esa página no se numera. ``plan`` es el de :func:`numbering_plan` para todo el documento.
    """
    if index not in plan:
        return None
    options.validate()
    number, total = plan[index]
    copy = page_copy(doc, index)
    _stamp_number(copy[0], format_number(options.template, number, total), options, _number_font(options, plan))
    return copy


def add_page_numbers(
    source: PdfSource,
    output: str | os.PathLike,
    options: PageNumberOptions,
    *,
    password: str | None = None,
    progress: ProgressCallback | None = None,
) -> Path:
    options.validate()
    doc = open_pdf(source, password)
    try:
        indices = parse_page_selection(options.pages, doc.page_count, allow_empty_all=True)
        apply_page_numbers(doc, options, indices, progress)
        path = save_pdf(doc, output, garbage=3)
        report(progress, 1, 1)
        return path
    finally:
        doc.close()


# ======================================================================
# Encabezado y pie de página
# ======================================================================
_VARIABLE = re.compile(r"\{(n|total|date|file)\}")


@dataclass
class HeaderFooterOptions:
    texts: dict[str, str] = field(default_factory=dict)
    """Texto de cada posición de ``POSITIONS`` que se usa. Admite las variables {n} (número de página),
    {total} (total de páginas), {date} (fecha) y {file} (nombre del archivo); unas llaves con otra cosa
    se escriben tal cual."""
    start: int = 1
    font: str = "helv"
    font_size: float = 10.0
    color: tuple[float, float, float] = (0.25, 0.25, 0.27)
    margin_x: float = 42.0
    """Distancia al borde izquierdo o derecho, en puntos."""
    margin_y: float = 28.0
    """Distancia al borde de arriba o de abajo, en puntos."""
    pages: str = ""
    parity: str = "all"
    """«all», «odd» u «even»: dentro de las páginas elegidas, todas, solo las impares o solo las pares."""
    date: str = ""
    """La fecha ya escrita en el formato que se quiera (la interfaz usa el del idioma)."""
    file_name: str = ""

    def used_texts(self) -> dict[str, str]:
        return {position: text for position, text in self.texts.items() if text.strip()}

    def validate(self) -> None:
        _check_style(list(self.texts), self.font_size, self.margin_x, self.margin_y)
        if self.parity not in PARITIES:
            raise InvalidOptionError("páginas pares o impares", option="parity")
        if self.start < 0:
            raise InvalidOptionError("primer número", option="start")
        if not self.used_texts():
            raise EmptyInputError("no hay texto que poner")


def fill_template(template: str, number: int, total: int, date: str = "", file_name: str = "") -> str:
    """El texto de una posición con sus variables ya sustituidas."""
    values = {"n": str(number), "total": str(total), "date": date, "file": file_name}
    return _VARIABLE.sub(lambda match: values[match.group(1)], template)


def header_footer_plan(targets: list[int], options: HeaderFooterOptions) -> dict[int, tuple[int, int]]:
    """Qué páginas llevan encabezado y pie y qué número de página es el suyo: ``{índice: (número, total)}``.

    La numeración cuenta las páginas elegidas en el orden del documento (con «3-10» y empezando en 1, la
    página 3 es la 1). Pares e impares solo deciden dónde se escribe, según el número de página real del
    documento: con «Impares», la página 5 sigue siendo la 3 si la numeración empezó en la 3.
    """
    targets = sorted(set(targets))
    total = len(targets) + options.start - 1
    plan = {}
    for position, index in enumerate(targets):
        if options.parity == "odd" and index % 2 == 1 or options.parity == "even" and index % 2 == 0:
            continue
        plan[index] = (options.start + position, total)
    return plan


def _header_footer_font(options: HeaderFooterOptions, plan: dict[int, tuple[int, int]]):
    total = max((t for _, t in plan.values()), default=options.start)
    sample = " ".join(fill_template(text, total, total, options.date, options.file_name)
                      for text in options.used_texts().values())
    return font_for(options.font, "", sample)


def _stamp_header_footer(page: pymupdf.Page, options: HeaderFooterOptions, number: int, total: int, font_info) -> None:
    for position, template in options.used_texts().items():
        text = fill_template(template, number, total, options.date, options.file_name)
        if text.strip():
            _stamp(page, text, position, font_info, options.font_size, options.color, options.margin_x,
                   options.margin_y)


def apply_header_footer(
    doc: pymupdf.Document,
    options: HeaderFooterOptions,
    indices: list[int] | None = None,
    progress: ProgressCallback | None = None,
) -> list[int]:
    """Pone el encabezado y el pie en las páginas indicadas (todas si no se indican), según
    :func:`header_footer_plan`. Devuelve las páginas que han cambiado."""
    options.validate()
    plan = header_footer_plan(indices if indices is not None else list(range(doc.page_count)), options)
    font_info = _header_footer_font(options, plan)
    for position, (index, (number, total)) in enumerate(plan.items()):
        report(progress, position, len(plan))
        _stamp_header_footer(doc[index], options, number, total, font_info)
    return list(plan)


def preview_header_footer(
    doc: pymupdf.Document, index: int, options: HeaderFooterOptions, plan: dict[int, tuple[int, int]]
) -> pymupdf.Document | None:
    """La página ``index`` con su encabezado y su pie, en un documento aparte (vista previa en directo).

    None si esa página no lleva. ``plan`` es el de :func:`header_footer_plan` para todo el documento.
    """
    if index not in plan:
        return None
    options.validate()
    number, total = plan[index]
    copy = page_copy(doc, index)
    _stamp_header_footer(copy[0], options, number, total, _header_footer_font(options, plan))
    return copy


def add_header_footer(
    source: PdfSource,
    output: str | os.PathLike,
    options: HeaderFooterOptions,
    *,
    password: str | None = None,
    progress: ProgressCallback | None = None,
) -> Path:
    options.validate()
    doc = open_pdf(source, password)
    try:
        if not options.file_name:
            options.file_name = source_stem(source, "")
        indices = parse_page_selection(options.pages, doc.page_count, allow_empty_all=True)
        apply_header_footer(doc, options, indices, progress)
        path = save_pdf(doc, output, garbage=3)
        report(progress, 1, 1)
        return path
    finally:
        doc.close()


# ======================================================================
# Numeración Bates
# ======================================================================
@dataclass
class BatesOptions:
    prefix: str = ""
    digits: int = 6
    """Cifras del número, con ceros a la izquierda (000001). Si el número tiene más, se escribe entero."""
    suffix: str = ""
    start: int = 1
    position: str = "bottom-right"
    font: str = "helv"
    font_size: float = 10.0
    color: tuple[float, float, float] = (0.0, 0.0, 0.0)
    margin: float = 28.0

    def validate(self) -> None:
        _check_style([self.position], self.font_size, self.margin)
        if not 1 <= self.digits <= BATES_MAX_DIGITS:
            raise InvalidOptionError("cifras", option="digits")
        if self.start < 0:
            raise InvalidOptionError("primer número", option="start")


def bates_code(options: BatesOptions, number: int) -> str:
    """El código de una página: prefijo, número con ceros a la izquierda y sufijo (``EXP-000001``)."""
    return f"{options.prefix}{number:0{options.digits}d}{options.suffix}"


def _bates_font(options: BatesOptions, last: int):
    return font_for(options.font, "", bates_code(options, last))


def _stamp_bates(page: pymupdf.Page, options: BatesOptions, number: int, font_info) -> None:
    _stamp(page, bates_code(options, number), options.position, font_info, options.font_size, options.color,
           options.margin, options.margin)


def apply_bates(
    doc: pymupdf.Document,
    options: BatesOptions,
    start: int | None = None,
    progress: ProgressCallback | None = None,
) -> int:
    """Pone un código Bates en cada página, desde ``start`` (o ``options.start``). Devuelve el número que le
    tocaría a la página siguiente, para seguir en otro documento."""
    options.validate()
    first = options.start if start is None else start
    font_info = _bates_font(options, first + doc.page_count - 1)
    for index in range(doc.page_count):
        report(progress, index, doc.page_count)
        _stamp_bates(doc[index], options, first + index, font_info)
    return first + doc.page_count


def preview_bates(doc: pymupdf.Document, index: int, options: BatesOptions, start: int | None = None) -> pymupdf.Document:
    """La página ``index`` con su código Bates, en un documento aparte (vista previa en directo)."""
    options.validate()
    first = options.start if start is None else start
    copy = page_copy(doc, index)
    _stamp_bates(copy[0], options, first + index, _bates_font(options, first + doc.page_count - 1))
    return copy


def bates_output_name(source: PdfSource, position: int, label: str = "bates") -> str:
    """Nombre del archivo numerado: el del original con «_bates» detrás."""
    stem = safe_filename(source_stem(source, f"documento_{position + 1}"))
    return f"{stem}_{label}.pdf"


def add_bates_numbers(
    sources: Sequence[PdfSource],
    folder: str | os.PathLike,
    options: BatesOptions,
    *,
    passwords: Mapping[int, str] | None = None,
    label: str = "bates",
    progress: ProgressCallback | None = None,
) -> list[Path]:
    """Numera varios PDF seguidos: la numeración sigue de uno al siguiente, en el orden dado.

    Cada uno se guarda aparte en ``folder`` como un archivo nuevo («informe_bates.pdf»); si ya existe uno
    con ese nombre se añade « (2)», así nunca se sobrescribe nada, tampoco los originales.
    """
    options.validate()
    if not sources:
        raise EmptyInputError("no hay archivos que numerar")
    passwords = passwords or {}
    folder = Path(folder)
    number = options.start
    outputs: list[Path] = []
    steps = len(sources) * 100

    for position, source in enumerate(sources):
        def step(done: int, total: int, position: int = position) -> None:
            report(progress, position * 100 + int(90 * done / max(total, 1)), steps)

        doc = open_pdf(source, passwords.get(position))
        try:
            number = apply_bates(doc, options, number, step)
            target = unique_path(folder / bates_output_name(source, position, label))
            outputs.append(save_pdf(doc, target, garbage=3))
        finally:
            doc.close()
        report(progress, (position + 1) * 100, steps)
    return outputs
