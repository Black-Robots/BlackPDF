"""Números de página."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import pymupdf

from .document import PdfSource, open_pdf, page_copy, save_pdf
from .errors import InvalidOptionError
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
        if self.position not in POSITIONS:
            raise InvalidOptionError("posición", option="position")
        if self.font_size <= 0 or self.font_size > 200:
            raise InvalidOptionError("tamaño de fuente", option="font_size")
        if self.margin < 0:
            raise InvalidOptionError("margen", option="margin")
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
    font, fontname, fontfile = font_info
    size = options.font_size
    vertical, horizontal = options.position.split("-")
    width = font.text_length(text, fontsize=size)
    rect = page.rect
    if horizontal == "left":
        x = rect.x0 + options.margin
    elif horizontal == "right":
        x = rect.x1 - options.margin - width
    else:
        x = rect.x0 + (rect.width - width) / 2
    if vertical == "top":
        y = rect.y0 + options.margin + size * 0.8
    else:
        y = rect.y1 - options.margin
    point = pymupdf.Point(x, y) * page.derotation_matrix
    page.insert_text(
        point,
        text,
        fontsize=size,
        fontname=fontname,
        fontfile=fontfile,
        color=options.color,
        rotate=page.rotation,
    )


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
