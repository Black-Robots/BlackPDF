"""Etiquetas de página: «i, ii, iii», «A-101, A-102»... en lugar de 1, 2, 3.

Cada regla empieza en una página y define estilo, prefijo y primer número. Es como
numeran los libros (prólogo en romanos) y los juegos de planos (hojas A-101...).
"""

from __future__ import annotations

from dataclasses import dataclass

import pymupdf

from .errors import InvalidOptionError

STYLES = ("D", "r", "R", "a", "A", "")
"""Decimal, romanos en minúscula y mayúscula, letras en minúscula y mayúscula, solo prefijo."""


@dataclass
class LabelRule:
    start: int
    """Índice de la primera página (desde 0)."""
    style: str = "D"
    prefix: str = ""
    first: int = 1


def _roman(number: int) -> str:
    result = []
    for value, letters in ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
                           (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
        while number >= value:
            result.append(letters)
            number -= value
    return "".join(result)


def _letters(number: int) -> str:
    # Como en el PDF: a..z, luego aa..zz, aaa...
    return chr(ord("a") + (number - 1) % 26) * ((number - 1) // 26 + 1)


MAX_PREFIX = 256
"""Letras del prefijo que se leen: se repite en la etiqueta de cada página (uno de 100 000 letras en un PDF de
20 000 páginas serían 2 GB)."""
MAX_ROMAN = 399_999
MAX_LETTERS = 26 * 64
"""Por encima, el número tal cual: «/St 2000000000» en romanos son dos millones de emes por página, y en letras,
la misma letra 76 millones de veces."""


def format_number(style: str, number: int) -> str:
    if style == "D" or (style in ("r", "R") and number > MAX_ROMAN) or (style in ("a", "A") and number > MAX_LETTERS):
        return str(number)
    if style == "r":
        return _roman(number)
    if style == "R":
        return _roman(number).upper()
    if style == "a":
        return _letters(number)
    if style == "A":
        return _letters(number).upper()
    return ""


def read_rules(doc: pymupdf.Document) -> list[LabelRule]:
    # Se recorre el árbol a mano: get_page_labels de PyMuPDF no decodifica el prefijo (tildes, UTF-16,
    # paréntesis) y solo baja un nivel de /Kids.
    from pymupdf import mupdf

    pdf = pymupdf._as_pdf_document(doc)
    tree = mupdf.pdf_dict_gets(mupdf.pdf_dict_gets(mupdf.pdf_trailer(pdf), "Root"), "PageLabels")
    rules: list[LabelRule] = []
    seen: set[int] = set()

    def walk(node, depth: int) -> None:
        if depth > 32 or not mupdf.pdf_is_dict(node):
            return
        number = mupdf.pdf_to_num(node)
        if number:
            if number in seen:
                return  # un /Kids que repite un nodo: sin esto, dos hijos en ciclo eran 2^32 visitas
            seen.add(number)
        nums = mupdf.pdf_dict_gets(node, "Nums")
        for i in range(0, mupdf.pdf_array_len(nums) - 1, 2):
            rule = mupdf.pdf_array_get(nums, i + 1)
            if not mupdf.pdf_is_dict(rule):
                continue
            first = mupdf.pdf_dict_gets(rule, "St")
            rules.append(LabelRule(mupdf.pdf_to_int(mupdf.pdf_array_get(nums, i)),
                                   mupdf.pdf_to_name(mupdf.pdf_dict_gets(rule, "S")),
                                   mupdf.pdf_to_text_string(mupdf.pdf_dict_gets(rule, "P"))[:MAX_PREFIX],
                                   mupdf.pdf_to_int(first) if mupdf.pdf_is_int(first) else 1))
        kids = mupdf.pdf_dict_gets(node, "Kids")
        for i in range(mupdf.pdf_array_len(kids)):
            walk(mupdf.pdf_array_get(kids, i), depth + 1)

    walk(tree, 0)
    return sorted(rules, key=lambda rule: rule.start)


def labels_from_rules(rules: list[LabelRule], page_count: int) -> list[str]:
    """Etiqueta de cada página; las anteriores a la primera regla llevan su número."""
    result = [str(i + 1) for i in range(page_count)]
    ordered = sorted(rules, key=lambda rule: rule.start)
    for position, rule in enumerate(ordered):
        end = ordered[position + 1].start if position + 1 < len(ordered) else page_count
        for index in range(max(0, rule.start), min(end, page_count)):
            result[index] = rule.prefix + format_number(rule.style, rule.first + index - rule.start)
    return result


def page_labels(doc: pymupdf.Document) -> list[str] | None:
    """Etiquetas del documento, o None si no tiene (entonces se usan los números de siempre)."""
    rules = read_rules(doc)
    return labels_from_rules(rules, doc.page_count) if rules else None


def validate(rules: list[LabelRule], page_count: int) -> list[LabelRule]:
    starts = set()
    for rule in rules:
        if not 0 <= rule.start < max(page_count, 1) or rule.start in starts:
            raise InvalidOptionError(f"regla en la página {rule.start + 1}", option="start")
        if rule.style not in STYLES or rule.first < 1:
            raise InvalidOptionError(f"estilo {rule.style!r}", option="style")
        starts.add(rule.start)
    return sorted(rules, key=lambda rule: rule.start)


def set_rules(doc: pymupdf.Document, rules: list[LabelRule]) -> None:
    """Sustituye las etiquetas del documento (sin reglas, se quitan)."""
    rules = validate(rules, doc.page_count)
    if not rules:
        doc.set_page_labels([])
        return
    # set_page_labels de PyMuPDF escribe el prefijo sin escapar ni codificar: «(» rompe el diccionario.
    nums = "".join(f"{r.start}<<{'/S/' + r.style if r.style else ''}"
                   f"{'/P' + _pdf_text(r.prefix) if r.prefix else ''}{f'/St {r.first}' if r.first > 1 else ''}>>"
                   for r in rules)
    doc.xref_set_key(doc.pdf_catalog(), "PageLabels", f"<</Nums[{nums}]>>")


def _pdf_text(text: str) -> str:
    """Cadena PDF que todos los lectores entienden igual: ASCII escapado o, si no, UTF-16."""
    if all(32 <= ord(char) < 127 for char in text):
        return pymupdf.get_pdf_str(text)
    return "<feff" + text.encode("utf-16-be").hex() + ">"


def find_page(labels: list[str] | None, text: str, page_count: int) -> int | None:
    """Página que corresponde a lo escrito: primero la etiqueta exacta y, si no, el número de página."""
    text = text.strip()
    if not text:
        return None
    if labels:
        lowered = text.casefold()
        for index, value in enumerate(labels):
            if value.casefold() == lowered:
                return index
    if text.isdecimal() and 1 <= int(text) <= page_count:
        return int(text) - 1
    return None
