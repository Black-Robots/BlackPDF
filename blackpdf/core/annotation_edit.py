"""Editar anotaciones ya puestas: elegir la que hay bajo un punto, moverla, cambiarle el tamaño o el estilo,
reescribir un cuadro de texto y copiarla o duplicarla.

Como el resto de core, todo se recibe y se devuelve en coordenadas *visibles* (`page.rect`). Por dentro se
trabaja en el espacio PDF (`annotations.to_pdf_matrix`), así que sirve en páginas giradas y con la CropBox
desplazada. Mover no redibuja la anotación: el visor encaja su apariencia en el /Rect nuevo, y así se conserva
tal cual la de otros programas. Al cambiar la forma o el estilo, MuPDF la vuelve a dibujar (las medidas se
redibujan con `measure.redraw` y los sellos conservan la suya).
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import pymupdf
from pymupdf import mupdf

from . import annotations, measure
from .errors import InvalidOptionError
from .metadata import pdf_date

Color = tuple[float, float, float]
PointLike = pymupdf.Point | tuple[float, float]
Relabel = Callable[[str, float, str], str]
"""(tipo de medida, valor, unidad) -> texto de la cifra, como lo escribe la interfaz («4,25 m»)."""

MARKUP = ("Highlight", "Underline", "Squiggly", "StrikeOut")
"""Van con el texto: no se mueven ni cambian de tamaño."""
ICONS = ("Text", "FileAttachment", "Caret", "Sound")
"""Iconos de tamaño fijo: se mueven, pero no cambian de tamaño."""
EDITABLE = MARKUP + ICONS + ("FreeText", "Line", "Square", "Circle", "Polygon", "PolyLine", "Ink", "Stamp")
STYLES = ("color", "fill", "border", "width", "opacity", "font_size")
MIN_SIZE = 2.0
"""Lado mínimo (en puntos) de lo que se redimensiona."""
COPY_KEY = "BPDFCopy"
"""Clave propia de la anotación copiada: la matriz visible -> PDF y el giro de la página de origen."""

_HIDDEN = pymupdf.PDF_ANNOT_IS_HIDDEN | pymupdf.PDF_ANNOT_IS_NO_VIEW
_LOCKED = pymupdf.PDF_ANNOT_IS_LOCKED | pymupdf.PDF_ANNOT_IS_READ_ONLY
_DROP_ON_COPY = ("P", "Popup", "IRT", "Parent", "NM", "StructParent", "OC", COPY_KEY)
_KEEP = object()


# ======================================================================
# Lectura y escritura a bajo nivel
# ======================================================================
def _find(page: pymupdf.Page, xref: int) -> pymupdf.Annot:
    annot = annotations.find_annot(page, xref)
    if annot is None:
        raise InvalidOptionError(f"anotación {xref} no encontrada", option="xref")
    return annot


def _array(annot: pymupdf.Annot, key: str):
    value = mupdf.pdf_dict_gets(mupdf.pdf_annot_obj(annot.this), key)
    return value if value.m_internal and mupdf.pdf_is_array(value) else None


def _reals(array) -> list[float]:
    return [mupdf.pdf_to_real(mupdf.pdf_array_get(array, i)) for i in range(mupdf.pdf_array_len(array))]


def _points(values: Sequence[float]) -> list[pymupdf.Point]:
    return [pymupdf.Point(values[i], values[i + 1]) for i in range(0, len(values) - 1, 2)]


def _number(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".") or "0"


def _pdf_array(points: Sequence[pymupdf.Point]) -> str:
    return "[" + " ".join(f"{_number(p.x)} {_number(p.y)}" for p in points) + "]"


def _pdf_rect(rect: pymupdf.Rect) -> str:
    return "[" + " ".join(_number(v) for v in (rect.x0, rect.y0, rect.x1, rect.y1)) + "]"


def _raw_rect(annot: pymupdf.Annot) -> pymupdf.Rect:
    """/Rect tal cual, en espacio PDF."""
    array = _array(annot, "Rect")
    return pymupdf.Rect(_reals(array)).normalize() if array is not None else pymupdf.Rect()


def _strokes(annot: pymupdf.Annot) -> list[list[pymupdf.Point]]:
    """Geometría en espacio PDF: trazos de la tinta, extremos de la línea o vértices."""
    ink = _array(annot, "InkList")
    if ink is not None:
        return [_points(_reals(mupdf.pdf_array_get(ink, i))) for i in range(mupdf.pdf_array_len(ink))]
    for key in ("L", "Vertices"):
        array = _array(annot, key)
        if array is not None:
            return [_points(_reals(array))]
    return []


def _visible(page: pymupdf.Page) -> pymupdf.Matrix:
    """Espacio PDF -> coordenadas visibles."""
    return ~annotations.to_pdf_matrix(page)


def _in_pdf(page: pymupdf.Page, matrix: pymupdf.Matrix) -> pymupdf.Matrix:
    """Una transformación en coordenadas visibles, expresada en el espacio PDF de la página."""
    to_pdf = annotations.to_pdf_matrix(page)
    return ~to_pdf * matrix * to_pdf


def _flags(annot: pymupdf.Annot) -> int:
    try:
        return int(annot.flags or 0)
    except Exception:
        return 0


def _stamp_name(doc: pymupdf.Document, xref: int) -> str:
    return doc.xref_get_key(xref, "Name")[1].lstrip("/")


def _own_stamp(doc: pymupdf.Document, xref: int) -> bool:
    """Sello de BlackPDF: su apariencia es nuestra y se puede volver a colorear."""
    return _stamp_name(doc, xref).startswith("BlackPDF.")


def _da(doc: pymupdf.Document, xref: int) -> tuple[Color, float]:
    """Color y tamaño del texto de un cuadro de texto (/DA)."""
    return annotations.text_box_style(doc, xref)


def _touch(doc: pymupdf.Document, xref: int) -> None:
    """Fecha de modificación, a bajo nivel para no marcar la apariencia como sucia."""
    doc.xref_set_key(xref, "M", pymupdf.get_pdf_str(pdf_date()))


def _redraw(page: pymupdf.Page, annot: pymupdf.Annot) -> None:
    """Vuelve a dibujar la apariencia tras cambiar la forma: la de MuPDF, la de la medida o, en un sello, la suya."""
    if measure.is_measurement(annot):
        measure.redraw(page, annot)
    elif annot.type[1] == "FreeText":
        annotations.draw_text_box(annot)
    elif annot.type[1] not in ("Stamp", *ICONS):
        annot.update()


# ======================================================================
# Elegir con el ratón
# ======================================================================
@dataclass(frozen=True)
class Target:
    """Lo que hace falta para saber si un punto cae sobre una anotación (coordenadas visibles)."""

    xref: int
    rect: pymupdf.Rect
    paths: tuple[tuple[pymupdf.Point, ...], ...] = ()
    """Trazos que cuentan (los de un polígono, cerrados)."""
    quads: tuple[pymupdf.Rect, ...] = ()
    """Rectángulos de un resaltado, subrayado o tachado."""
    solid: bool = False
    """Cuenta todo el interior (relleno, texto, sello, icono)."""
    polygon: tuple[pymupdf.Point, ...] = ()
    """Interior de un polígono relleno."""
    reach: float = 0.0
    """Medio grosor del trazo."""
    movable: bool = True
    """Se puede arrastrar (el marcado de texto y las bloqueadas, no): para el cursor, sin leer más."""


def _ellipse(rect: pymupdf.Rect, steps: int = 48) -> tuple[pymupdf.Point, ...]:
    cx, cy = (rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2
    rx, ry = rect.width / 2, rect.height / 2
    return tuple(pymupdf.Point(cx + rx * math.cos(2 * math.pi * i / steps), cy + ry * math.sin(2 * math.pi * i / steps))
                 for i in range(steps + 1))


def _target(page: pymupdf.Page, annot: pymupdf.Annot) -> Target | None:
    kind = annot.type[1]
    if kind not in EDITABLE or _flags(annot) & _HIDDEN:
        return None
    if annot.irt_xref:
        return None  # una respuesta va en el sitio de su comentario: se elige el comentario, no ella
    rect = annotations.to_visual_rect(page, annot.rect).normalize()
    if kind in MARKUP:
        vertices = annot.vertices or []
        quads = tuple(pymupdf.Quad([pymupdf.Point(v) * page.rotation_matrix for v in vertices[i:i + 4]]).rect
                      for i in range(0, len(vertices) - 3, 4))
        return Target(annot.xref, rect, quads=quads or (rect,), movable=False)
    # El comentario de una página va siempre en su esquina: no se mueve (se elige para leerlo).
    movable = not _flags(annot) & _LOCKED and not annotations.is_page_comment(annot)
    if kind in ("FreeText", "Stamp") or kind in ICONS:
        return Target(annot.xref, rect, solid=True, movable=movable)
    width = float((annot.border or {}).get("width") or 1.0)
    width = max(width, 1.0)
    filled = bool((annot.colors or {}).get("fill"))
    if measure.measurement_kind(annot) == "area":
        filled = True
    to_visible = _visible(page)
    if kind in ("Square", "Circle"):
        inner = rect + (width / 2, width / 2, -width / 2, -width / 2)
        if inner.is_empty:
            return Target(annot.xref, rect, solid=True, movable=movable)
        outline = _ellipse(inner) if kind == "Circle" else (inner.tl, inner.tr, inner.br, inner.bl, inner.tl)
        return Target(annot.xref, rect, paths=(outline,), solid=filled and kind == "Square",
                      polygon=outline if filled and kind == "Circle" else (), reach=width / 2, movable=movable)
    strokes = [tuple(p * to_visible for p in stroke) for stroke in _strokes(annot)]
    if kind == "Polygon":
        closed = [s + s[:1] for s in strokes if s]
        return Target(annot.xref, rect, paths=tuple(closed), polygon=strokes[0] if filled and strokes else (),
                      reach=width / 2, movable=movable)
    return Target(annot.xref, rect, paths=tuple(s for s in strokes if s), reach=width / 2, movable=movable)


def targets(page: pymupdf.Page) -> list[Target]:
    """Anotaciones que se pueden elegir en la página, en el orden en que se dibujan."""
    result = []
    for annot in annotations.page_annots(page):
        target = _target(page, annot)
        if target is not None:
            result.append(target)
    return result


def _segment_distance(p: pymupdf.Point, a: pymupdf.Point, b: pymupdf.Point) -> float:
    dx, dy = b.x - a.x, b.y - a.y
    length = dx * dx + dy * dy
    if length == 0:
        return math.hypot(p.x - a.x, p.y - a.y)
    t = max(0.0, min(1.0, ((p.x - a.x) * dx + (p.y - a.y) * dy) / length))
    return math.hypot(p.x - (a.x + t * dx), p.y - (a.y + t * dy))


def _inside_polygon(p: pymupdf.Point, polygon: Sequence[pymupdf.Point]) -> bool:
    inside = False
    for a, b in zip(polygon, list(polygon[1:]) + list(polygon[:1])):
        if (a.y > p.y) != (b.y > p.y) and p.x < (b.x - a.x) * (p.y - a.y) / ((b.y - a.y) or 1e-12) + a.x:
            inside = not inside
    return inside


def hits(target: Target, point: PointLike, tolerance: float = 4.0) -> bool:
    p = pymupdf.Point(point)
    if p not in target.rect + (-tolerance, -tolerance, tolerance, tolerance):
        return False
    if target.quads:
        return any(p in q + (-tolerance, -tolerance, tolerance, tolerance) for q in target.quads)
    if target.solid:
        return True
    if target.polygon and _inside_polygon(p, target.polygon):
        return True
    reach = tolerance + target.reach
    for path in target.paths:
        if len(path) == 1 and abs(path[0] - p) <= reach:
            return True
        if any(_segment_distance(p, a, b) <= reach for a, b in zip(path, path[1:])):
            return True
    return False


def pick(items: Sequence[Target], point: PointLike, tolerance: float = 4.0) -> int | None:
    """xref de la anotación bajo `point`: la más pequeña si hay varias y, a igual tamaño, la de encima."""
    best: tuple[float, int] | None = None
    for target in items:
        if hits(target, point, tolerance):
            area = max(target.rect.width * target.rect.height, 1.0)
            if best is None or area <= best[0]:
                best = (area, target.xref)
    return best[1] if best else None


# ======================================================================
# Qué se puede hacer con cada una
# ======================================================================
@dataclass(frozen=True)
class Editable:
    xref: int
    kind: str
    """Subtipo PDF: "Square", "Line", "FreeText"..."""
    rect: pymupdf.Rect
    """Marco visible (el /Rect, con el grosor y las puntas de flecha)."""
    ends: tuple[pymupdf.Point, pymupdf.Point] | None
    """Extremos visibles de una línea."""
    movable: bool
    resize: str
    """"box" (marco libre), "ratio" (sin deformar), "ends" (extremos de una línea) o "" (no cambia de tamaño)."""
    styles: tuple[str, ...]
    """Lo que se puede cambiar de su estilo (de STYLES)."""
    color: Color | None
    fill: Color | None
    width: float
    opacity: float
    font_size: float
    measurement: str
    """"distance", "perimeter", "area" o "" si no es una medida."""
    arrow: bool
    """Línea con punta al final (para dibujarla mientras se arrastra)."""
    copyable: bool
    deletable: bool
    text: str
    """Contenido: el texto de un cuadro de texto o el comentario."""
    border: Color | None = None
    """Color del recuadro de un cuadro de texto (None: sin recuadro)."""
    turn: int = 0
    """Lo girado que va el texto de un cuadro de texto respecto a la página."""
    auto_width: bool = False
    """Cuadro de texto de ancho automático (si no, el ancho es fijo y el texto salta de línea)."""


def _rgb(values) -> Color | None:
    if not values or len(values) not in (1, 3):
        return None
    return (float(values[0]),) * 3 if len(values) == 1 else tuple(float(v) for v in values)


def describe(page: pymupdf.Page, xref: int) -> Editable | None:
    """Lo que hay que saber para editar la anotación `xref` (None si no es de las que se editan)."""
    annot = annotations.find_annot(page, xref)
    if annot is None or annot.type[1] not in EDITABLE:
        return None
    doc = page.parent
    kind = annot.type[1]
    locked = bool(_flags(annot) & _LOCKED)
    page_comment = annotations.is_page_comment(annot)
    measured = measure.measurement_kind(annot)
    colors = annot.colors or {}
    color, fill = _rgb(colors.get("stroke")), _rgb(colors.get("fill"))
    font_size = 0.0
    border = None
    turn = 0
    auto_width = False
    if kind == "FreeText":
        fill = color  # en un cuadro de texto /C es el fondo
        color, font_size = _da(doc, xref)
        border = annotations.text_box_border(annot)
        turn = annotations.text_box_turn(page, annot)
        auto_width = annotations.is_auto_width(annot)
    width = float((annot.border or {}).get("width") or 0.0)
    opacity = annot.opacity if annot.opacity is not None and annot.opacity >= 0 else 1.0
    if kind in ("Square", "Circle"):
        styles = ("color", "fill", "width", "opacity")
    elif kind == "Polygon" and not measured:
        styles = ("color", "fill", "width", "opacity")
    elif kind in ("Line", "PolyLine", "Polygon", "Ink"):
        styles = ("color", "width") if measured else ("color", "width", "opacity")
    elif kind == "FreeText":
        styles = ("color", "fill", "border", "opacity", "font_size")
    elif kind == "Stamp":
        styles = ("color",) if _own_stamp(doc, xref) else ()
    else:  # marcado de texto e iconos
        styles = ("color", "opacity")
    ends = None
    arrow = False
    if kind == "Line":
        strokes = _strokes(annot)
        if strokes and len(strokes[0]) >= 2:
            to_visible = _visible(page)
            ends = (strokes[0][0] * to_visible, strokes[0][1] * to_visible)
        line_ends = annot.line_ends or (0, 0)
        arrow = line_ends[1] in (pymupdf.PDF_ANNOT_LE_CLOSED_ARROW, pymupdf.PDF_ANNOT_LE_OPEN_ARROW)
    if kind in MARKUP or locked:
        resize = ""
    elif kind in ICONS:
        resize = ""
    elif kind == "Line":
        resize = "ends" if ends else ""
    elif kind == "Stamp":
        resize = "ratio"
    elif kind == "FreeText" and _plain_text_box(doc, xref):
        resize = "width"  # el alto es el del texto: con las asas se cambia el ancho y el texto salta de línea
    else:
        resize = "box"
    info = annot.info or {}
    return Editable(
        xref=xref,
        kind=kind,
        rect=annotations.to_visual_rect(page, annot.rect).normalize(),
        ends=ends,
        movable=kind not in MARKUP and not locked and not page_comment,
        resize=resize,
        styles=() if locked else styles,
        color=color,
        fill=fill,
        width=width if width > 0 else 1.0,
        opacity=max(0.0, min(1.0, opacity)),
        font_size=font_size,
        measurement=measured,
        arrow=arrow,
        copyable=kind not in MARKUP and not page_comment,
        deletable=not locked,
        text=annotations.text_box_text(annot) if kind == "FreeText" else info.get("content") or "",
        border=border,
        turn=turn,
        auto_width=auto_width,
    )


def _plain_text_box(doc: pymupdf.Document, xref: int) -> bool:
    """Cuadro de texto sin llamada ni texto enriquecido: BlackPDF lo dibuja y ajusta a su texto."""
    return doc.xref_get_key(xref, "IT")[1] != "/FreeTextCallout" and doc.xref_get_key(xref, "RC")[0] == "null"


# ======================================================================
# Mover y cambiar de tamaño
# ======================================================================
def _transform(page: pymupdf.Page, annot: pymupdf.Annot, matrix: pymupdf.Matrix, rect: bool = True) -> None:
    """Aplica `matrix` (en espacio PDF) a la geometría de la anotación y, si `rect`, a su /Rect."""
    doc, xref = page.parent, annot.xref
    for key in ("L", "Vertices", "CL"):
        array = _array(annot, key)
        if array is not None:
            doc.xref_set_key(xref, key, _pdf_array([p * matrix for p in _points(_reals(array))]))
    ink = _array(annot, "InkList")
    if ink is not None:
        strokes = [_pdf_array([p * matrix for p in _points(_reals(mupdf.pdf_array_get(ink, i)))])
                   for i in range(mupdf.pdf_array_len(ink))]
        doc.xref_set_key(xref, "InkList", "[" + " ".join(strokes) + "]")
    if rect:
        doc.xref_set_key(xref, "Rect", _pdf_rect((_raw_rect(annot) * matrix).normalize()))


def _move_popup(doc: pymupdf.Document, annot: pymupdf.Annot, matrix: pymupdf.Matrix) -> None:
    popup = annot.popup_xref
    if not popup:
        return
    kind, value = doc.xref_get_key(popup, "Rect")
    if kind == "array":
        rect = pymupdf.Rect([float(v) for v in value.strip("[]").split()])
        doc.xref_set_key(popup, "Rect", _pdf_rect((rect * matrix).normalize()))


def move(page: pymupdf.Page, xref: int, dx: float, dy: float) -> None:
    """Desplaza la anotación (dx, dy) puntos tal como se ve la página. No la redibuja: conserva su apariencia."""
    annot = _find(page, xref)
    if annot.type[1] in MARKUP:
        raise InvalidOptionError("el marcado de texto va con el texto", option="kind")
    if annotations.is_page_comment(annot):
        raise InvalidOptionError("el comentario de la página va en su esquina", option="kind")
    shift(page, annot, dx, dy)


def shift(page: pymupdf.Page, annot: pymupdf.Annot, dx: float, dy: float) -> None:
    """Desplaza la anotación (y sus respuestas) sin más comprobaciones: para `move` y para recolocar."""
    matrix = _in_pdf(page, pymupdf.Matrix(1, 0, 0, 1, dx, dy))
    _transform(page, annot, matrix)
    _move_popup(page.parent, annot, matrix)
    _touch(page.parent, annot.xref)
    # Las respuestas de una nota van en su mismo sitio (y no se pueden elegir): se mueven con ella.
    for reply in _replies(page, annot.xref):
        _transform(page, reply, matrix)
        _move_popup(page.parent, reply, matrix)


def _replies(page: pymupdf.Page, xref: int) -> list[pymupdf.Annot]:
    """Las respuestas a la anotación `xref`, y las respuestas a esas, en cualquier nivel."""
    links = [(annot.xref, annot.irt_xref) for annot in annotations.page_annots(page) if annot.irt_xref]
    found: list[int] = []
    parents = {xref}
    while True:
        more = [child for child, parent in links if parent in parents and child not in found and child != xref]
        if not more:
            break
        found += more
        parents = set(more)
    return [annot for annot in (annotations.find_annot(page, child) for child in found) if annot is not None]


def _box_matrix(source: pymupdf.Rect, target: pymupdf.Rect) -> pymupdf.Matrix:
    """Lleva `source` a `target` sin girar; un lado sin anchura (una línea recta) solo se desplaza."""
    sx = target.width / source.width if source.width > 1e-6 else 1.0
    sy = target.height / source.height if source.height > 1e-6 else 1.0
    cx = (target.x0 + target.x1) / 2 - (source.x0 + source.x1) / 2 * sx
    cy = (target.y0 + target.y1) / 2 - (source.y0 + source.y1) / 2 * sy
    return pymupdf.Matrix(sx, 0, 0, sy, cx, cy)


def _relabel(page: pymupdf.Page, annot: pymupdf.Annot, relabel: Relabel | None) -> None:
    """Vuelve a calcular la cifra de una medida con su escala, tras cambiarle la forma."""
    kind = measure.measurement_kind(annot)
    scale = measure.measurement_scale(annot)
    if not kind or scale is None:
        return
    to_visible = _visible(page)
    strokes = _strokes(annot)
    points = [(p.x, p.y) for p in (q * to_visible for q in (strokes[0] if strokes else []))]
    value = measure.measure(kind, points, scale)
    if relabel is None:
        def relabel(kind, value, unit):
            return f"{value:.2f} {unit}{'²' if kind == 'area' else ''}"
    measure.set_label(annot, relabel(kind, value, scale.unit))


def resize(page: pymupdf.Page, xref: int, frame: pymupdf.Rect, relabel: Relabel | None = None) -> None:
    """Lleva la anotación al marco visible `frame` (el que se ve con el grosor: el de `describe(...).rect`).

    Los trazos conservan su grosor; un sello se estira lo que diga el marco (la interfaz conserva su proporción).
    `relabel` escribe la cifra nueva de una medida.
    """
    annot = _find(page, xref)
    kind = annot.type[1]
    frame = pymupdf.Rect(frame).normalize()
    if kind in MARKUP or kind in ICONS or kind == "Line":
        raise InvalidOptionError(f"{kind} no cambia de tamaño así", option="kind")
    if frame.width < MIN_SIZE or frame.height < MIN_SIZE:
        raise InvalidOptionError("demasiado pequeña", option="size")
    if kind == "FreeText" and _plain_text_box(page.parent, xref):
        _resize_text_box(page, annot, frame)
        _touch(page.parent, xref)
        return
    old = annotations.to_visual_rect(page, annot.rect).normalize()
    strokes = _strokes(annot)
    if kind in ("Ink", "Polygon", "PolyLine") and strokes:
        # Se escala lo dibujado; el margen del grosor alrededor sigue igual.
        to_visible = _visible(page)
        points = [p * to_visible for stroke in strokes for p in stroke]
        content = pymupdf.Rect(min(p.x for p in points), min(p.y for p in points),
                               max(p.x for p in points), max(p.y for p in points))
        target = pymupdf.Rect(frame.x0 + content.x0 - old.x0, frame.y0 + content.y0 - old.y0,
                              frame.x1 - (old.x1 - content.x1), frame.y1 - (old.y1 - content.y1))
        if target.width < 0.5 or target.height < 0.5:
            center = (target.tl + target.br) / 2
            target = pymupdf.Rect(center, center) + (-0.5, -0.5, 0.5, 0.5) if target.is_empty else target
        matrix = _box_matrix(content, target.normalize())
    else:
        matrix = _box_matrix(old, frame)
    _transform(page, annot, _in_pdf(page, matrix))
    if measure.is_measurement(annot):
        _relabel(page, annot, relabel)
    _redraw(page, annot)
    _touch(page.parent, xref)


def text_box_resized(page: pymupdf.Page, xref: int, frame: pymupdf.Rect) -> pymupdf.Rect:
    """El cuadro (visible) que queda al llevar un cuadro de texto al marco `frame`: con su ancho en el sentido del
    texto y el alto que necesita el texto. Para verlo mientras se arrastra un asa."""
    annot = _find(page, xref)
    return _text_box_target(page, annot, frame)


def _text_box_target(page: pymupdf.Page, annot: pymupdf.Annot, frame: pymupdf.Rect) -> pymupdf.Rect:
    turn = annotations.text_box_turn(page, annot)
    to_text = pymupdf.Matrix(turn)
    wanted = (pymupdf.Rect(frame).normalize() * to_text).normalize()
    anchor = wanted.tl * ~to_text  # lo alto a la izquierda del texto
    _, size = _da(page.parent, annot.xref)
    text = annotations.text_box_text(annot)
    least = 2 * annotations.TEXT_PADDING_X + annotations.TEXT_MIN_WIDTH * size
    return annotations.text_box_rect(page, anchor, text, size, turn, width=max(wanted.width, least))


def _resize_text_box(page: pymupdf.Page, annot: pymupdf.Annot, frame: pymupdf.Rect) -> None:
    """Un cuadro de texto con las asas: el ancho pasa a ser fijo y el alto, el del texto (nunca se corta)."""
    target = _text_box_target(page, annot, frame)
    mupdf.pdf_dict_dels(mupdf.pdf_annot_obj(annot.this), annotations.AUTO_WIDTH_KEY)
    page.parent.xref_set_key(annot.xref, "Rect", _pdf_rect(target * annotations.to_pdf_matrix(page)))
    annotations.draw_text_box(annot)


def set_line_ends(page: pymupdf.Page, xref: int, start: PointLike, end: PointLike,
                  relabel: Relabel | None = None) -> None:
    """Nuevos extremos (visibles) de una línea, flecha o medida de distancia."""
    annot = _find(page, xref)
    if annot.type[1] != "Line":
        raise InvalidOptionError(annot.type[1], option="kind")
    a, b = pymupdf.Point(start), pymupdf.Point(end)
    if abs(b - a) < 1:
        raise InvalidOptionError("línea demasiado corta", option="size")
    to_pdf = annotations.to_pdf_matrix(page)
    page.parent.xref_set_key(xref, "L", _pdf_array([a * to_pdf, b * to_pdf]))
    if measure.is_measurement(annot):
        _relabel(page, annot, relabel)
    _redraw(page, annot)
    _touch(page.parent, xref)


# ======================================================================
# Estilo
# ======================================================================
def _recolor_stamp(doc: pymupdf.Document, annot: pymupdf.Annot, color: Color) -> None:
    """Cambia el color de un sello de BlackPDF en su propia apariencia (MuPDF dibujaría el suyo, en inglés)."""
    kind, value = doc.xref_get_key(annot.xref, "AP/N")
    if kind != "xref":
        return
    ap = int(value.split()[0])
    rgb = " ".join(f"{c:.3f}" for c in color).encode()
    stream = re.sub(rb"(?m)^[\d.]+ [\d.]+ [\d.]+ (RG|rg)$", lambda m: rgb + b" " + m.group(1), doc.xref_stream(ap))
    doc.update_stream(ap, stream)
    doc.xref_set_key(annot.xref, "C", "[" + " ".join(_number(c) for c in color) + "]")


def restyle(page: pymupdf.Page, xref: int, *, color=_KEEP, fill=_KEEP, width=_KEEP, opacity=_KEEP,
            font_size=_KEEP, border=_KEEP) -> None:
    """Cambia el estilo de una anotación. Solo lo indicado; `fill=None` quita el relleno y `border=None`, el recuadro
    de un cuadro de texto.

    `color` es el del trazo, el del texto en un cuadro de texto o el de la tinta de un sello de BlackPDF.
    """
    annot = _find(page, xref)
    info = describe(page, xref)
    changes = {name: value for name, value in (("color", color), ("fill", fill), ("width", width),
                                                ("opacity", opacity), ("font_size", font_size), ("border", border))
               if value is not _KEEP}
    if info is None or not changes:
        return
    unsupported = [name for name in changes if name not in info.styles]
    if unsupported:
        raise InvalidOptionError(f"{info.kind}: {', '.join(unsupported)}", option="style")
    doc = page.parent
    if width is not _KEEP and not 0.1 <= float(width) <= 100:
        raise InvalidOptionError(str(width), option="width")
    if opacity is not _KEEP and not 0.0 < float(opacity) <= 1.0:
        raise InvalidOptionError(str(opacity), option="opacity")
    if font_size is not _KEEP and not 1 <= float(font_size) <= 500:
        raise InvalidOptionError(str(font_size), option="font_size")
    if info.kind == "Stamp":
        _recolor_stamp(doc, annot, tuple(color))
    elif info.kind == "FreeText":
        if opacity is not _KEEP:
            annot.set_opacity(max(0.05, float(opacity)))
        if fill is None:
            mupdf.pdf_dict_dels(mupdf.pdf_annot_obj(annot.this), "C")
        if border is not _KEEP:
            annotations.set_text_box_border(annot, tuple(border) if border is not None else None)
        annot.update(text_color=tuple(color) if color is not _KEEP else None,
                     fill_color=tuple(fill) if fill not in (_KEEP, None) else None,
                     fontsize=float(font_size) if font_size is not _KEEP else 0)
        if font_size is not _KEEP and _plain_text_box(doc, xref):
            # El cuadro se ajusta a la letra nueva: con ancho automático, del todo; con ancho fijo, en alto.
            fit_text_box(page, annot, info.text)
        annotations.draw_text_box(annot)
    else:
        if color is not _KEEP:
            annot.set_colors(stroke=tuple(color))
            if info.kind == "Line" and info.arrow and (annot.colors or {}).get("fill"):
                annot.set_colors(fill=tuple(color))  # la punta de la flecha va rellena del mismo color
        if fill is not _KEEP:
            annot.set_colors(fill=tuple(fill) if fill is not None else [])
        if width is not _KEEP:
            annot.set_border(width=float(width))
        if opacity is not _KEEP:
            annot.set_opacity(max(0.05, float(opacity)) if float(opacity) < 1 else 1.0)
        if info.measurement:
            measure.redraw(page, annot)
        else:
            annot.update()
    _touch(doc, xref)


# ======================================================================
# Texto de los cuadros de texto
# ======================================================================
def fit_text_box(page: pymupdf.Page, annot: pymupdf.Annot, text: str) -> None:
    """Ajusta el cuadro de texto a `text` con su tamaño de letra, sin mover dónde empieza el texto (lo alto a su
    izquierda, también si va girado). Con ancho automático, el ancho es el de la línea más larga; si no, se queda
    el ancho y el texto salta de línea. El alto, siempre el del texto. No lo redibuja (`draw_text_box`)."""
    doc = page.parent
    _, size = _da(doc, annot.xref)
    turn = annotations.text_box_turn(page, annot)
    width = None if annotations.is_auto_width(annot) else annotations.text_box_frame(page, annot).width
    target = annotations.text_box_rect(page, annotations.text_box_anchor(page, annot), text, size, turn, width)
    doc.xref_set_key(annot.xref, "Rect", _pdf_rect(target * annotations.to_pdf_matrix(page)))


def set_text(page: pymupdf.Page, xref: int, text: str) -> None:
    """Cambia lo que pone un cuadro de texto y ajusta el cuadro a lo escrito."""
    annot = _find(page, xref)
    if annot.type[1] != "FreeText":
        raise InvalidOptionError(annot.type[1], option="kind")
    text = annotations.clean_text(text).rstrip()
    if not text.strip():
        raise InvalidOptionError("texto vacío", option="text")
    if _plain_text_box(page.parent, xref):
        fit_text_box(page, annot, text)
    # El texto enriquecido de otro programa ya no es lo que pone: manda /Contents.
    mupdf.pdf_dict_dels(mupdf.pdf_annot_obj(annot.this), "RC")
    annot.set_info(content=text, modDate=pdf_date())
    annotations.draw_text_box(annot)


# ======================================================================
# Copiar, pegar y duplicar
# ======================================================================
def _matrix_text(matrix: pymupdf.Matrix) -> str:
    return "[" + " ".join(_number(v) for v in (matrix.a, matrix.b, matrix.c, matrix.d, matrix.e, matrix.f)) + "]"


def copy_annotation(page: pymupdf.Page, xref: int) -> bytes:
    """La anotación (con su apariencia, su escala de medida...) en un PDF aparte, para pegarla luego en
    cualquier página de cualquier documento. No copia sus respuestas ni su ventana emergente."""
    annot = _find(page, xref)
    if annot.type[1] in MARKUP:
        raise InvalidOptionError("el marcado de texto va con el texto", option="kind")
    source = mupdf.pdf_copy_dict(mupdf.pdf_annot_obj(annot.this))
    for key in _DROP_ON_COPY:
        mupdf.pdf_dict_dels(source, key)
    holder = pymupdf.open()
    holder.new_page(width=page.rect.width, height=page.rect.height)
    pdf = pymupdf._as_pdf_document(holder)
    copied = mupdf.pdf_add_object(pdf, mupdf.pdf_graft_object(pdf, source))
    page_obj = mupdf.pdf_lookup_page_obj(pdf, 0)
    mupdf.pdf_dict_put(copied, mupdf.PDF_ENUM_NAME_P, page_obj)
    annots = mupdf.pdf_new_array(pdf, 1)
    mupdf.pdf_array_push(annots, copied)
    mupdf.pdf_dict_put(page_obj, mupdf.PDF_ENUM_NAME_Annots, annots)
    # De dónde viene: sin esto no se sabría dónde se veía ni cómo de girada estaba su página.
    origin = f"[{_matrix_text(annotations.to_pdf_matrix(page))} {page.rotation}]"
    holder.xref_set_key(mupdf.pdf_to_num(copied), COPY_KEY, origin)
    data = holder.tobytes()
    # Los objetos de bajo nivel, antes que su documento: soltarlos después tocaría memoria ya liberada.
    del annots, page_obj, copied, pdf, source
    holder.close()
    return data


def _copied(data: bytes) -> tuple[pymupdf.Document, int, pymupdf.Matrix, int]:
    holder = pymupdf.open("pdf", data)
    annots = holder.xref_get_key(holder[0].xref, "Annots")[1]
    found = re.search(r"(\d+) 0 R", annots)
    if not found:
        raise InvalidOptionError("no hay ninguna anotación copiada", option="data")
    xref = int(found.group(1))
    kind, origin = holder.xref_get_key(xref, COPY_KEY)
    values = [float(v) for v in origin.replace("[", " ").replace("]", " ").split()] if kind == "array" else []
    if len(values) != 7:
        raise InvalidOptionError("copia sin origen", option="data")
    return holder, xref, pymupdf.Matrix(*values[:6]), int(values[6]) % 360


def paste_annotation(page: pymupdf.Page, data: bytes, at: PointLike | None = None,
                     offset: tuple[float, float] = (0.0, 0.0)) -> int:
    """Pega en `page` una anotación copiada con `copy_annotation`. Devuelve su xref nueva.

    Con `at`, centrada en ese punto visible; sin él, donde estaba más `offset`. Siempre dentro de la página.
    """
    holder, source_xref, source_to_pdf, source_rotation = _copied(data)
    pdf_src = pymupdf._as_pdf_document(holder)
    source = mupdf.pdf_copy_dict(mupdf.pdf_load_object(pdf_src, source_xref))
    for key in _DROP_ON_COPY:
        mupdf.pdf_dict_dels(source, key)
    raw = mupdf.pdf_to_rect(mupdf.pdf_dict_gets(source, "Rect"))
    raw = pymupdf.Rect(raw.x0, raw.y0, raw.x1, raw.y1)
    frame = (raw * ~source_to_pdf).normalize()
    if at is not None:
        center = pymupdf.Point(at)
        target = pymupdf.Rect(center.x - frame.width / 2, center.y - frame.height / 2,
                              center.x + frame.width / 2, center.y + frame.height / 2)
    else:
        target = frame + (offset[0], offset[1], offset[0], offset[1])
    box = page.rect
    dx = min(max(box.x0, target.x0), max(box.x0, box.x1 - target.width)) - frame.x0
    dy = min(max(box.y0, target.y0), max(box.y0, box.y1 - target.height)) - frame.y0
    doc = page.parent
    pdf = pymupdf._as_pdf_document(doc)
    added = mupdf.pdf_add_object(pdf, mupdf.pdf_graft_object(pdf, source))
    xref = mupdf.pdf_to_num(added)
    # Lo que era del documento de la copia se suelta ya: después se cierra y no debe quedar nada suyo vivo.
    del source, pdf_src
    page_obj = mupdf.pdf_lookup_page_obj(pdf, page.number)
    mupdf.pdf_dict_put(added, mupdf.PDF_ENUM_NAME_P, page_obj)
    annots = mupdf.pdf_dict_get(page_obj, mupdf.PDF_ENUM_NAME_Annots)
    if not annots.m_internal or not mupdf.pdf_is_array(annots):
        annots = mupdf.pdf_new_array(pdf, 1)
        mupdf.pdf_dict_put(page_obj, mupdf.PDF_ENUM_NAME_Annots, annots)
    mupdf.pdf_array_push(annots, added)
    now = pymupdf.get_pdf_str(pdf_date())
    doc.xref_set_key(xref, "CreationDate", now)
    doc.xref_set_key(xref, "M", now)
    # Que la página (y quien la tenga abierta, como el visor) vea la anotación nueva, sin recargarla:
    # `reload_page` dejaría inservibles las otras referencias a ella.
    mupdf.pdf_sync_open_pages(pdf)
    annot = _find(page, xref)
    # Del espacio PDF de la página de origen al de esta, pasando por lo que se ve.
    matrix = ~source_to_pdf * pymupdf.Matrix(1, 0, 0, 1, dx, dy) * annotations.to_pdf_matrix(page)
    _transform(page, annot, matrix)
    turn = (page.rotation - source_rotation) % 360
    if turn:
        # Otra página con otro giro: que se siga viendo derecha.
        kind = annot.type[1]
        if kind == "FreeText":
            try:
                rotate = int(doc.xref_get_key(xref, "Rotate")[1])
            except ValueError:
                rotate = 0
            doc.xref_set_key(xref, "Rotate", str((rotate + turn) % 360))
        if kind == "Stamp":
            # Su apariencia es suya: se gira con la matriz del dibujo, como al ponerlo.
            ap_kind, ap = doc.xref_get_key(xref, "AP/N")
            if ap_kind == "xref":
                ap_xref = int(ap.split()[0])
                found, value = doc.xref_get_key(ap_xref, "Matrix")
                current = (pymupdf.Matrix(*[float(v) for v in value.strip("[]").split()]) if found == "array"
                           else pymupdf.Matrix(1, 0, 0, 1, 0, 0))
                linear = pymupdf.Matrix(matrix.a, matrix.b, matrix.c, matrix.d, 0, 0)
                doc.xref_set_key(ap_xref, "Matrix", _matrix_text(current * linear))
        elif kind in ICONS:
            annot.update()
        else:
            _redraw(page, annot)
    holder.close()
    return xref


def scratch_copy(page: pymupdf.Page, xref: int) -> tuple[pymupdf.Document, int]:
    """La anotación sola, en el mismo sitio, en un documento aparte con una página como esta (mismo tamaño y giro):
    para ver cómo queda un cambio mientras se arrastra, sin tocar el documento. Devuelve el documento y su xref."""
    data = copy_annotation(page, xref)
    doc = pymupdf.open()
    crop = page.cropbox
    scratch = doc.new_page(width=crop.width, height=crop.height)
    scratch.set_rotation(page.rotation)
    return doc, paste_annotation(scratch, data)


def render_without(page: pymupdf.Page, xref: int, clip: pymupdf.Rect, zoom: float) -> pymupdf.Pixmap:
    """Lo que se ve de la página en `clip` (visible) sin la anotación `xref`: para tapar la de verdad mientras se
    reescribe o se arrastra. La marca de oculta se pone y se quita a bajo nivel: el documento no cambia."""
    doc = page.parent
    annot = _find(page, xref)
    kind, value = doc.xref_get_key(xref, "F")
    flags = int(value) if kind == "int" else 0
    doc.xref_set_key(xref, "F", str(flags | pymupdf.PDF_ANNOT_IS_HIDDEN))
    try:
        return page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False)
    finally:
        if kind == "int":
            doc.xref_set_key(xref, "F", value)
        else:
            mupdf.pdf_dict_dels(mupdf.pdf_annot_obj(annot.this), "F")  # a «null» no se borraría


def duplicate(page: pymupdf.Page, xref: int, offset: tuple[float, float] = (12.0, 12.0)) -> int:
    """Copia de la anotación en la misma página, desplazada `offset`. Devuelve su xref."""
    return paste_annotation(page, copy_annotation(page, xref), offset=offset)
