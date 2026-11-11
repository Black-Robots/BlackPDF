"""Formularios PDF (AcroForm): leer, rellenar y aplanar campos.

La interfaz trabaja en coordenadas *visibles* (las de `page.rect`, con el giro de la página); `/Rect` va en espacio
PDF: la conversión se hace aquí.

Trampas de PyMuPDF que se esquivan (ver la skill pymupdf):
- `page.widgets()` busca cada widget recorriendo la lista entera (con 200 campos, ~40 ms): aquí se leen a bajo nivel.
- `Widget.update()` reescribe /DA con una de las cuatro fuentes estándar (cambia la letra de los formularios de
  Acrobat) y no sabe vaciar un campo de texto: los valores se cambian a bajo nivel con `pdf_set_field_value`.
- Los botones de radio no son exclusivos si cada uno es un campo suelto con el mismo nombre (los de PyMuPDF), y
  `on_state()` devuelve los nombres sin decodificar («Verde#20azulado»): aquí un grupo es «mismo nombre» y los
  estados se leen con MuPDF.
- La apariencia nueva de un campo de texto no llega a `tobytes()` hasta que alguien la regenera: `_refresh` lo hace
  al momento. La de casillas y radios no se regenera (se perdería la de Acrobat): basta con cambiar /AS.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

import pymupdf
from pymupdf import mupdf

from .comments import put_notes, take_notes
from .annotations import to_pdf_matrix
from .document import PdfSource, open_pdf, save_pdf
from .errors import InvalidOptionError
from .progress import ProgressCallback, report

FIELD_KINDS = {
    pymupdf.PDF_WIDGET_TYPE_TEXT: "text",
    pymupdf.PDF_WIDGET_TYPE_CHECKBOX: "checkbox",
    pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON: "radio",
    pymupdf.PDF_WIDGET_TYPE_COMBOBOX: "combobox",
    pymupdf.PDF_WIDGET_TYPE_LISTBOX: "listbox",
    pymupdf.PDF_WIDGET_TYPE_SIGNATURE: "signature",
    pymupdf.PDF_WIDGET_TYPE_BUTTON: "button",
}
EDITABLE_KINDS = ("text", "checkbox", "radio", "combobox", "listbox")
BUTTON_KINDS = ("checkbox", "radio")
TEXT_KINDS = ("text", "combobox", "listbox")

# Banderas de campo (/Ff), PDF 1.7, tablas 221, 226, 228 y 230.
FF_READ_ONLY = 1
FF_REQUIRED = 1 << 1
FF_MULTILINE = 1 << 12
FF_PASSWORD = 1 << 13
FF_NO_TOGGLE_OFF = 1 << 14
FF_EDIT = 1 << 18
FF_COMB = 1 << 24
FF_UNISON = 1 << 25

_HIDDEN = 2 | 32
"""Banderas de anotación (/F) de un widget que no se ve: Hidden y NoView."""


@dataclass(frozen=True)
class FieldKey:
    page: int
    xref: int


@dataclass
class FormField:
    key: FieldKey
    name: str
    label: str
    kind: str
    value: str | bool
    """Texto (en un desplegable o una lista, la opción tal como se ve); casilla: marcada o no. Radio: en
    `page_fields`, si está marcada esta opción; en `list_fields` (un elemento por grupo), la opción marcada."""
    options: list[str] = field(default_factory=list)
    read_only: bool = False
    multiline: bool = False
    max_length: int = 0
    on_state: str = ""
    """Casillas y radios: el valor de exportación de esta opción (su estado «encendido»)."""
    keys: list[FieldKey] = field(default_factory=list)
    """Todos los widgets del campo (el primero es `key`): uno con widgets en varias páginas sale una vez."""
    rect: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    """Del widget, en coordenadas visibles de su página."""
    required: bool = False
    tooltip: str = ""
    """La descripción del campo (/TU), si la tiene."""
    font: str = ""
    """Letra del campo: el nombre de la fuente (/BaseFont si se conoce; si no, el de /DA, «Helv»...)."""
    font_size: float = 0.0
    """Tamaño de letra del campo; 0 es automático."""
    text_color: tuple[float, float, float] = (0.0, 0.0, 0.0)
    fill_color: tuple[float, float, float] | None = None
    """Fondo del campo (/MK /BG), si lo tiene."""
    align: int = 0
    """0 izquierda, 1 centro, 2 derecha (/Q)."""
    flags: int = 0
    turn: int = 0
    """Giro (en grados, sentido horario) del texto del campo en la página tal como se ve."""
    order: int = 0
    """Posición entre los widgets de la página en el orden en que se dibujan (el último queda encima)."""

    @property
    def editable(self) -> bool:
        """Se puede rellenar: un tipo con valor y sin la marca de solo lectura."""
        return self.kind in EDITABLE_KINDS and not self.read_only

    @property
    def page(self) -> int:
        return self.key.page

    @property
    def password(self) -> bool:
        return self.kind == "text" and bool(self.flags & FF_PASSWORD)

    @property
    def free_choice(self) -> bool:
        """Un desplegable en el que también se puede escribir otro valor."""
        return self.kind == "combobox" and bool(self.flags & FF_EDIT)


# ======================================================================
# Bajo nivel
# ======================================================================
def _pdf(doc: pymupdf.Document):
    return pymupdf._as_pdf_document(doc)


def _obj(doc: pymupdf.Document, xref: int):
    return mupdf.pdf_load_object(_pdf(doc), xref)


def _num(obj) -> int:
    return mupdf.pdf_to_num(obj) if mupdf.pdf_is_indirect(obj) else 0


def _name(obj) -> str:
    return mupdf.pdf_to_name(obj) if mupdf.pdf_is_name(obj) else ""


def _text(obj) -> str:
    if mupdf.pdf_is_string(obj):
        return mupdf.pdf_to_text_string(obj)
    return _name(obj)


def _inherited(obj, key: str):
    """Valor de `key` en el widget o en el primer antecesor que lo tenga; None si ninguno."""
    node = obj
    for _ in range(32):
        if not mupdf.pdf_is_dict(node):
            return None
        value = mupdf.pdf_dict_gets(node, key)
        if mupdf.pdf_is_string(value) or mupdf.pdf_is_name(value) or mupdf.pdf_is_array(value) \
                or mupdf.pdf_is_number(value) or mupdf.pdf_is_dict(value):
            return value
        node = mupdf.pdf_dict_gets(node, "Parent")
    return None


def _holder(obj):
    """El objeto del campo que guarda /V: el propio widget o el primer antecesor con nombre (/T)."""
    node = obj
    for _ in range(32):
        if mupdf.pdf_is_string(mupdf.pdf_dict_gets(node, "T")):
            return node
        parent = mupdf.pdf_dict_gets(node, "Parent")
        if not mupdf.pdf_is_dict(parent):
            break
        node = parent
    return obj


def _kind(obj) -> str:
    try:
        return FIELD_KINDS.get(mupdf.pdf_field_type(obj), "")
    except Exception:
        return ""


def _int(obj, default: int = 0) -> int:
    return mupdf.pdf_to_int(obj) if obj is not None and mupdf.pdf_is_number(obj) else default


def _flags(obj) -> int:
    return _int(_inherited(obj, "Ff"))


def _on_state(obj) -> str:
    """Nombre del estado «encendido» de una casilla o radio (decodificado, sin los #20 de PyMuPDF)."""
    try:
        name = _name(mupdf.pdf_button_field_on_state(obj))
    except Exception:
        name = ""
    return name if name and name != "Off" else "Yes"


def _appearance_state(obj) -> str:
    return _name(mupdf.pdf_dict_gets(obj, "AS"))


def _is_on(obj) -> bool:
    state = _appearance_state(obj)
    if state:
        return state != "Off"
    value = _inherited(obj, "V")
    return value is not None and _text(value) == _on_state(obj)


def _choice_pairs(obj) -> list[tuple[str, str]]:
    """(valor de exportación, texto que se ve) de cada opción de un desplegable o una lista."""
    options = _inherited(obj, "Opt")
    pairs: list[tuple[str, str]] = []
    if options is None or not mupdf.pdf_is_array(options):
        return pairs
    for index in range(mupdf.pdf_array_len(options)):
        item = mupdf.pdf_array_get(options, index)
        if mupdf.pdf_is_array(item) and mupdf.pdf_array_len(item) >= 2:
            pairs.append((_text(mupdf.pdf_array_get(item, 0)), _text(mupdf.pdf_array_get(item, 1))))
        elif mupdf.pdf_is_array(item) and mupdf.pdf_array_len(item) == 1:
            text = _text(mupdf.pdf_array_get(item, 0))
            pairs.append((text, text))
        else:
            text = _text(item)
            pairs.append((text, text))
    return pairs


def _field_value(obj) -> str:
    value = _inherited(obj, "V")
    if value is not None and mupdf.pdf_is_array(value):
        # Una lista con varias opciones elegidas: aquí cuenta la primera.
        return _text(mupdf.pdf_array_get(value, 0)) if mupdf.pdf_array_len(value) else ""
    try:
        return mupdf.pdf_field_value(obj) or ""
    except Exception:
        return _text(value) if value is not None else ""


def _same_text(a: str, b: str) -> bool:
    # El editor de varias líneas cambia los saltos «\r» del PDF por «\n»: eso no es un cambio.
    def norm(text: str) -> str:
        return text.replace("\r\n", "\n").replace("\r", "\n")

    return norm(a) == norm(b)


def _page_annot_xrefs(doc: pymupdf.Document, page_number: int) -> list[int]:
    page_obj = mupdf.pdf_lookup_page_obj(_pdf(doc), page_number)
    annots = mupdf.pdf_dict_gets(page_obj, "Annots")
    if not mupdf.pdf_is_array(annots):
        return []
    return [_num(mupdf.pdf_array_get(annots, i)) for i in range(mupdf.pdf_array_len(annots))]


def _has_widgets(doc: pymupdf.Document, page_number: int) -> bool:
    """Si la página tiene algún widget (mirando solo su lista /Annots: no hace falta cargarla)."""
    page_obj = mupdf.pdf_lookup_page_obj(_pdf(doc), page_number)
    annots = mupdf.pdf_dict_gets(page_obj, "Annots")
    if not mupdf.pdf_is_array(annots):
        return False
    return any(_name(mupdf.pdf_dict_gets(mupdf.pdf_array_get(annots, i), "Subtype")) == "Widget"
               for i in range(mupdf.pdf_array_len(annots)))


def _widget_obj(doc: pymupdf.Document, key: FieldKey):
    """El widget de `key`, comprobando que de verdad está en esa página."""
    if not doc.is_pdf or key.page < 0 or key.page >= doc.page_count:
        raise InvalidOptionError(f"página {key.page}", option="page")
    if key.xref not in _page_annot_xrefs(doc, key.page):
        raise InvalidOptionError(f"campo {key.xref}", option="field")
    obj = _obj(doc, key.xref)
    if _name(mupdf.pdf_dict_gets(obj, "Subtype")) != "Widget":
        raise InvalidOptionError(f"campo {key.xref}", option="field")
    return obj


def _form(doc: pymupdf.Document):
    root = mupdf.pdf_dict_gets(mupdf.pdf_trailer(_pdf(doc)), "Root")
    form = mupdf.pdf_dict_gets(root, "AcroForm")
    return form if mupdf.pdf_is_dict(form) else None


def _widgets_by_name(doc: pymupdf.Document) -> dict[str, list[int]]:
    """Nombre completo de cada campo -> xref de sus widgets, recorriendo el árbol de /AcroForm (sin cargar páginas)."""
    result: dict[str, list[int]] = {}
    form = _form(doc) if doc.is_pdf else None
    fields = mupdf.pdf_dict_gets(form, "Fields") if form is not None else None
    if fields is None or not mupdf.pdf_is_array(fields):
        return result
    seen: set[int] = set()

    def walk(node, depth: int) -> None:
        if depth > 32 or not mupdf.pdf_is_dict(node):
            return
        number = _num(node)
        if number:
            if number in seen:
                return
            seen.add(number)
        kids = mupdf.pdf_dict_gets(node, "Kids")
        if mupdf.pdf_is_array(kids) and mupdf.pdf_array_len(kids):
            for index in range(mupdf.pdf_array_len(kids)):
                walk(mupdf.pdf_array_get(kids, index), depth + 1)
        elif number and _name(mupdf.pdf_dict_gets(node, "Subtype")) == "Widget":
            try:
                name = mupdf.pdf_load_field_name(node)
            except mupdf.FzErrorBase:
                return  # un campo dañado (un /Parent en ciclo, por ejemplo): se deja fuera
            result.setdefault(name, []).append(number)

    for index in range(mupdf.pdf_array_len(fields)):
        walk(mupdf.pdf_array_get(fields, index), 0)
    return result


def _group(doc: pymupdf.Document, xref: int, kinds: Sequence[str]) -> list[int]:
    """Los widgets del mismo campo (el mismo nombre) y de la misma familia de tipos, empezando por `xref`."""
    try:
        name = mupdf.pdf_load_field_name(_obj(doc, xref))
    except mupdf.FzErrorBase:
        name = ""
    others = _widgets_by_name(doc).get(name, []) if name else []
    return [xref] + [x for x in others if x != xref and _kind(_obj(doc, x)) in kinds]


def _family(kind: str) -> tuple[str, ...]:
    """Tipos que cuentan como el mismo campo si comparten nombre."""
    return BUTTON_KINDS if kind in BUTTON_KINDS else TEXT_KINDS if kind in TEXT_KINDS else (kind,)


def _pages_of(doc: pymupdf.Document, xrefs: Iterable[int]) -> dict[int, int]:
    """Página de cada widget (por la lista /Annots de cada página: no hace falta cargarlas)."""
    wanted = set(xrefs)
    found: dict[int, int] = {}
    for number in range(doc.page_count):
        for xref in _page_annot_xrefs(doc, number):
            if xref in wanted and xref not in found:
                found[xref] = number
        if len(found) == len(wanted):
            break
    return found


def _refresh(doc: pymupdf.Document, pages: Mapping[int, int]) -> None:
    """Regenera ya la apariencia de los widgets {xref: página}: si no, `tobytes()` guardaría la vieja."""
    by_page: dict[int, set[int]] = {}
    for xref, number in pages.items():
        by_page.setdefault(number, set()).add(xref)
    for number, xrefs in by_page.items():
        page = doc[number]
        widget = mupdf.pdf_first_widget(mupdf.pdf_page_from_fz_page(page.this))
        while widget.m_internal:
            if mupdf.pdf_to_num(mupdf.pdf_annot_obj(widget)) in xrefs:
                mupdf.pdf_dirty_annot(widget)
                mupdf.pdf_update_annot(widget)
            widget = mupdf.pdf_next_widget(widget)


# ======================================================================
# Leer
# ======================================================================
def has_fields(doc: pymupdf.Document) -> bool:
    """Si el documento tiene un formulario (algún campo en /AcroForm)."""
    try:
        return bool(doc.is_pdf and doc.is_form_pdf)
    except Exception:
        return False


def has_fillable_fields(doc: pymupdf.Document) -> bool:
    """Si hay algún campo que se pueda rellenar (y se vea): firmas, botones y campos ocultos no cuentan."""
    if not has_fields(doc):
        return False
    for xrefs in _widgets_by_name(doc).values():
        for xref in xrefs:
            obj = _obj(doc, xref)
            if (_kind(obj) in EDITABLE_KINDS and not _flags(obj) & FF_READ_ONLY
                    and not _int(mupdf.pdf_dict_gets(obj, "F")) & _HIDDEN):
                return True
    return False


def _rgb(values: Sequence[float]) -> tuple[float, float, float]:
    if len(values) == 1:
        return (values[0],) * 3
    if len(values) == 3:
        return values[0], values[1], values[2]
    if len(values) == 4:
        c, m, y, k = values
        return (1 - c) * (1 - k), (1 - m) * (1 - k), (1 - y) * (1 - k)
    return 0.0, 0.0, 0.0


def _parse_da(text: str) -> tuple[str, float, tuple[float, float, float]]:
    """(fuente, tamaño, color) de una cadena de apariencia («/Helv 0 Tf 0 g»)."""
    font, size, color = "", 0.0, (0.0, 0.0, 0.0)
    numbers: list[float] = []
    name = ""
    for token in text.split():
        if token.startswith("/"):
            name = token[1:]
            numbers = []
            continue
        try:
            numbers.append(float(token))
            continue
        except ValueError:
            pass
        if token == "Tf" and numbers:
            font, size = name, max(0.0, numbers[-1])
        elif token in ("g", "rg", "k") and numbers:
            count = {"g": 1, "rg": 3, "k": 4}[token]
            if len(numbers) >= count:
                color = _rgb([min(max(v, 0.0), 1.0) for v in numbers[-count:]])
        numbers = []
    return font, size, color


def _base_font(doc: pymupdf.Document, name: str) -> str:
    """/BaseFont de la fuente `name` de los recursos del formulario («Helv» -> «Helvetica»)."""
    form = _form(doc)
    if not name or form is None:
        return name
    font = mupdf.pdf_dict_getl(form, mupdf.pdf_new_name("DR"), mupdf.pdf_new_name("Font"), mupdf.pdf_new_name(name))
    base = _name(mupdf.pdf_dict_gets(font, "BaseFont")) if mupdf.pdf_is_dict(font) else ""
    return base or name


def _color_array(obj) -> tuple[float, float, float] | None:
    if not mupdf.pdf_is_array(obj) or not mupdf.pdf_array_len(obj):
        return None
    return _rgb([mupdf.pdf_to_real(mupdf.pdf_array_get(obj, i)) for i in range(mupdf.pdf_array_len(obj))])


def _field_info(doc: pymupdf.Document, page: pymupdf.Page, obj, to_visible: pymupdf.Matrix, form_da: str,
                fonts: dict[str, str], order: int) -> FormField | None:
    kind = _kind(obj)
    xref = _num(obj)
    if not kind or not xref or _int(mupdf.pdf_dict_gets(obj, "F")) & _HIDDEN:
        return None
    box = mupdf.pdf_dict_gets(obj, "Rect")
    if not mupdf.pdf_is_array(box):
        return None
    raw = mupdf.pdf_to_rect(box)
    rect = (pymupdf.Rect(raw.x0, raw.y0, raw.x1, raw.y1) * to_visible).normalize()
    if rect.is_empty:
        return None
    flags = _flags(obj)
    key = FieldKey(page.number, xref)
    pairs = _choice_pairs(obj) if kind in ("combobox", "listbox") else []
    if kind in BUTTON_KINDS:
        on_state = _on_state(obj)
        value: str | bool = _is_on(obj)
    else:
        on_state = ""
        value = _field_value(obj)
        value = next((shown for export, shown in pairs if export == value), value)
    da = _inherited(obj, "DA")
    font, size, color = _parse_da(_text(da) if da is not None else form_da)
    if font not in fonts:
        fonts[font] = _base_font(doc, font)
    characteristics = mupdf.pdf_dict_gets(obj, "MK")
    mk_turn = _int(mupdf.pdf_dict_gets(characteristics, "R")) if mupdf.pdf_is_dict(characteristics) else 0
    fill = _color_array(mupdf.pdf_dict_gets(characteristics, "BG")) if mupdf.pdf_is_dict(characteristics) else None
    name = mupdf.pdf_load_field_name(obj)
    tooltip = _inherited(obj, "TU")
    tooltip_text = _text(tooltip) if tooltip is not None else ""
    return FormField(
        key=key,
        name=name,
        label=tooltip_text or name,
        kind=kind,
        value=value,
        options=[shown for _, shown in pairs],
        read_only=bool(flags & FF_READ_ONLY),
        multiline=kind == "text" and bool(flags & FF_MULTILINE),
        max_length=_int(_inherited(obj, "MaxLen")) if kind == "text" else 0,
        on_state=on_state,
        keys=[key],
        rect=(rect.x0, rect.y0, rect.x1, rect.y1),
        required=bool(flags & FF_REQUIRED),
        tooltip=tooltip_text,
        font=fonts[font],
        font_size=size,
        text_color=color,
        fill_color=fill,
        align=_int(_inherited(obj, "Q")),
        flags=flags,
        turn=(page.rotation - mk_turn) % 360,
        order=order,
    )


def _rows(items: list[FormField], axis: int) -> list[FormField]:
    """En filas (axis 1: de arriba abajo y cada fila de izquierda a derecha) o en columnas (axis 0)."""
    other = 1 - axis
    groups: list[list] = []
    for item in sorted(items, key=lambda f: (f.rect[axis] + f.rect[axis + 2]) / 2):
        center = (item.rect[axis] + item.rect[axis + 2]) / 2
        size = item.rect[axis + 2] - item.rect[axis]
        if groups and abs(center - groups[-1][0]) <= max(4.0, min(size, groups[-1][1]) / 2):
            groups[-1][2].append(item)
        else:
            groups.append([center, size, [item]])
    return [item for _, _, group in groups for item in sorted(group, key=lambda f: f.rect[other])]


def page_fields(doc: pymupdf.Document, page_number: int) -> list[FormField]:
    """Los widgets visibles de la página (uno por elemento, con su rectángulo visible), en orden de tabulación.

    El orden es el de /Tabs: por columnas (/C), el de la lista de anotaciones (/S, /A, /W) o, si no dice nada, el de
    lectura: por filas, de arriba abajo y de izquierda a derecha."""
    if not doc.is_pdf or not 0 <= page_number < doc.page_count or not _has_widgets(doc, page_number):
        return []
    page = doc[page_number]
    form = _form(doc)
    da = mupdf.pdf_dict_gets(form, "DA") if form is not None else None
    form_da = _text(da) if da is not None and mupdf.pdf_is_string(da) else ""
    to_visible = ~to_pdf_matrix(page)
    fonts: dict[str, str] = {}
    items: list[FormField] = []
    widget = mupdf.pdf_first_widget(mupdf.pdf_page_from_fz_page(page.this))
    order = 0
    while widget.m_internal:
        try:
            info = _field_info(doc, page, mupdf.pdf_annot_obj(widget), to_visible, form_da, fonts, order)
        except mupdf.FzErrorBase:
            info = None  # un campo dañado (un /Parent en ciclo, por ejemplo): los demás sí se pueden rellenar
        if info is not None:
            items.append(info)
        order += 1
        widget = mupdf.pdf_next_widget(widget)
    tabs = doc.xref_get_key(page.xref, "Tabs")[1]
    if tabs == "/C":
        return _rows(items, 0)
    if tabs in ("/S", "/A", "/W"):
        return items
    return _rows(items, 1)


def list_fields(doc: pymupdf.Document) -> list[FormField]:
    """Campos de formulario en orden de página (cada campo una vez, aunque tenga varios widgets).

    Los botones de radio de un grupo salen juntos: `keys` tiene un widget por opción y `options`, el nombre de cada
    una en el mismo orden (con un número detrás si se repite); `value` es el de la marcada (o «»)."""
    fields: list[FormField] = []
    seen: dict[tuple, FormField] = {}
    for number in range(doc.page_count if doc.is_pdf else 0):
        for info in page_fields(doc, number):
            if info.kind == "radio":
                group = (info.name, "radio") if info.name else None
            else:
                group = (info.name, info.kind, info.on_state) if info.name else None
            label = info.on_state
            if group is not None and group in seen:
                entry = seen[group]
                entry.keys.append(info.key)
                if info.kind == "radio":
                    if label in entry.options:
                        label = f"{label} ({len(entry.options) + 1})"
                    entry.options.append(label)
                    if info.value and not entry.value:
                        entry.value = label
                continue
            if info.kind == "radio":
                info = replace(info, value=label if info.value else "", options=[label], on_state="")
            fields.append(info)
            if group is not None:
                seen[group] = info
    return fields


def pick_field(fields: Sequence[FormField], point: tuple[float, float]) -> FormField | None:
    """El campo de `fields` (los de una página) bajo un punto visible: el de encima si se solapan."""
    x, y = point
    found = None
    for info in fields:
        x0, y0, x1, y1 = info.rect
        if x0 <= x <= x1 and y0 <= y <= y1 and (found is None or info.order > found.order):
            found = info
    return found


def field_at(doc: pymupdf.Document, page_number: int, point: tuple[float, float]) -> FormField | None:
    """El campo bajo un punto visible de la página (el de encima si se solapan)."""
    return pick_field(page_fields(doc, page_number), point)


def field_pages(doc: pymupdf.Document, key: FieldKey) -> list[int]:
    """Páginas con algún widget del mismo campo que `key` (las que cambian al rellenarlo)."""
    group = _group(doc, key.xref, _family(_kind(_widget_obj(doc, key))))
    return sorted(set(_pages_of(doc, group).values()) | {key.page})


def next_field(doc: pymupdf.Document, key: FieldKey | None, backwards: bool = False, *, page: int = 0,
               fields_of: Callable[[int], Sequence[FormField]] | None = None) -> FormField | None:
    """El campo que se puede rellenar que va después (o antes) de `key` en el orden de tabulación.

    Sigue en las páginas siguientes (o anteriores) y, al llegar al final, vuelve a empezar. Sin `key`, el primero (o
    el último) desde la página `page`. `fields_of(página)` da los campos de una página en orden de tabulación (por
    defecto, `page_fields`; la interfaz pasa los que ya tiene leídos)."""
    count = doc.page_count if doc.is_pdf else 0
    if not count:
        return None

    def editable(number: int) -> list[FormField]:
        if fields_of is None and not _has_widgets(doc, number):
            return []
        return [f for f in (fields_of or (lambda n: page_fields(doc, n)))(number) if f.editable]

    start = key.page if key is not None else min(max(page, 0), count - 1)
    current = editable(start)
    position = next((i for i, f in enumerate(current) if key is not None and f.key == key), None)
    if position is None:
        if current:
            return current[-1] if backwards else current[0]
    else:
        position += -1 if backwards else 1
        if 0 <= position < len(current):
            return current[position]
    for offset in range(1, count + 1):
        found = editable((start - offset if backwards else start + offset) % count)
        if found:
            return found[-1] if backwards else found[0]
    return None


# ======================================================================
# Rellenar
# ======================================================================
def _set_button(doc: pymupdf.Document, xref: int, obj, kind: str, value) -> list[int]:
    group = _group(doc, xref, BUTTON_KINDS)
    objects = {x: _obj(doc, x) for x in group}
    states = {x: _on_state(o) for x, o in objects.items()}
    # Las casillas con el mismo nombre y el mismo valor se marcan a la vez; las de otro valor, no (son excluyentes).
    unison = kind == "checkbox" or bool(_flags(obj) & FF_UNISON)
    chosen = xref
    if isinstance(value, str):
        if value in ("", "Off"):
            on = set()
        else:
            matches = [x for x in group if states[x] == value]
            if not matches:
                raise InvalidOptionError(f"opción {value}", option="value")
            chosen = xref if xref in matches else matches[0]
            on = set(matches) if unison else {chosen}
    elif value:
        on = {chosen} | ({x for x in group if states[x] == states[chosen]} if unison else set())
    else:
        off = {chosen} | ({x for x in group if states[x] == states[chosen]} if unison else set())
        on = {x for x in group if x not in off and _is_on(objects[x])}
        if kind == "radio":
            on = set(list(on)[:1])
    changed: list[int] = []
    holders: dict[object, list] = {}
    for x, o in objects.items():
        state = states[x] if x in on else "Off"
        if _appearance_state(o) != state:
            mupdf.pdf_dict_puts(o, "AS", mupdf.pdf_new_name(state))
            changed.append(x)
        holder = _holder(o)
        entry = holders.setdefault(_num(holder) or ("w", x), [holder, "Off"])
        if x in on and (entry[1] == "Off" or x == chosen):
            entry[1] = states[x]
    for holder, state in holders.values():
        current = mupdf.pdf_dict_gets(holder, "V")
        if _text(current) != state or not mupdf.pdf_is_name(current):
            mupdf.pdf_dict_puts(holder, "V", mupdf.pdf_new_name(state))
            if not changed:
                changed.append(xref)
    return changed


def _set_text(doc: pymupdf.Document, xref: int, obj, kind: str, value) -> list[int]:
    text = "" if value is None else str(value)
    if kind in ("combobox", "listbox"):
        text = next((export for export, shown in _choice_pairs(obj) if shown == text), text)
    group = _group(doc, xref, TEXT_KINDS)
    holders: dict[object, object] = {}
    for x in group:
        o = _obj(doc, x)
        holders.setdefault(_num(_holder(o)) or ("w", x), o)
    changed = False
    for o in holders.values():
        if _same_text(_field_value(o), text):
            continue
        mupdf.pdf_set_field_value(_pdf(doc), o, text, 1)
        if kind in ("combobox", "listbox"):
            mupdf.pdf_dict_dels(_holder(o), "I")  # índices elegidos de una lista: mandan sobre /V
        changed = True
    return group if changed else []


def set_field_value(doc: pymupdf.Document, key: FieldKey, value: str | bool) -> set[int]:
    """Cambia el valor del campo al que pertenece el widget `key` (todos sus widgets, en cualquier página).

    Texto, desplegable y lista: el texto (en los dos últimos, la opción tal como se ve). Casilla: True o False.
    Radio: True marca esta opción y desmarca las demás del grupo; también vale el valor de una opción («» las
    desmarca todas). Devuelve las páginas que han cambiado (vacío si ya tenía ese valor)."""
    obj = _widget_obj(doc, key)
    kind = _kind(obj)
    if kind in BUTTON_KINDS:
        changed = _set_button(doc, key.xref, obj, kind, value)
    elif kind in TEXT_KINDS:
        changed = _set_text(doc, key.xref, obj, kind, value)
    else:
        return set()
    if not changed:
        return set()
    pages = _pages_of(doc, changed)
    if kind in TEXT_KINDS:
        _refresh(doc, pages)
    return set(pages.values())


def fill_fields(doc: pymupdf.Document, values: Mapping[FieldKey, str | bool]) -> int:
    """Asigna valores a los campos indicados. Devuelve cuántos cambiaron."""
    changed = 0
    for key, value in values.items():
        if set_field_value(doc, key, value):
            changed += 1
    return changed


def fill_form_pdf(
    source: PdfSource,
    output: str | os.PathLike,
    values: Mapping[FieldKey, str | bool],
    *,
    flatten: bool = False,
    password: str | None = None,
    progress: ProgressCallback | None = None,
) -> Path:
    doc = open_pdf(source, password)
    try:
        report(progress, 0, 2)
        fill_fields(doc, values)
        if flatten:
            flatten_document(doc)
        report(progress, 1, 2)
        path = save_pdf(doc, output, garbage=3)
        report(progress, 2, 2)
        return path
    finally:
        doc.close()


# ======================================================================
# Aplanar
# ======================================================================
def flatten_document(doc: pymupdf.Document, *, annotations: bool = True, forms: bool = True) -> None:
    """Convierte anotaciones y campos en contenido fijo de la página."""
    if not annotations and not forms:
        raise InvalidOptionError("nada que aplanar", option="flatten")
    # Las notas son comentarios privados: no se queman en la página, siguen siendo notas.
    notes = take_notes(doc) if annotations else []
    doc.bake(annots=annotations, widgets=forms)
    put_notes(doc, notes)


def flatten_pdf(
    source: PdfSource,
    output: str | os.PathLike,
    *,
    annotations: bool = True,
    forms: bool = True,
    password: str | None = None,
    progress: ProgressCallback | None = None,
) -> Path:
    doc = open_pdf(source, password)
    try:
        report(progress, 0, 2)
        flatten_document(doc, annotations=annotations, forms=forms)
        report(progress, 1, 2)
        path = save_pdf(doc, output, garbage=4)
        report(progress, 2, 2)
        return path
    finally:
        doc.close()
