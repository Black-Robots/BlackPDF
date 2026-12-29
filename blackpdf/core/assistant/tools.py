"""Lo que un asistente de IA puede hacer con el documento abierto: leerlo, verlo, escribir y dibujar encima.

Cada herramienta es una función pura sobre un `pymupdf.Document`, con la descripción y el esquema JSON que
lee el modelo (en inglés, que es como mejor los entienden). Las coordenadas son las visibles de la página,
en puntos y con el origen arriba a la izquierda; las páginas se numeran desde 1, como las ve el usuario.

Ninguna herramienta toca el disco ni la red, ni ejecuta código que venga del modelo: el asistente solo
alcanza el documento abierto, y todo lo que cambia se puede deshacer desde el visor.

Comprueban lo que piden antes de tocar nada: un `ToolError` corriente significa que el documento sigue
igual. Si el fallo llega después, desde PyMuPDF, el error lleva `touched` y hay que restaurar el documento.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Callable

import pymupdf

from .. import annotations, comments, content_edit, forms, navigation, outline, pages
from ..errors import BlackPdfError

COLORS = {
    "red": (0.84, 0.10, 0.13),
    "green": (0.09, 0.53, 0.24),
    "blue": (0.10, 0.36, 0.86),
    "black": (0.0, 0.0, 0.0),
    "orange": (0.93, 0.47, 0.08),
    "yellow": (1.0, 0.85, 0.10),
    "purple": (0.50, 0.22, 0.72),
    "gray": (0.42, 0.42, 0.45),
}
IMAGE_LONG_SIDE = 1568
"""Píxeles del lado largo de la imagen de una página: más no aporta nada a los modelos y gasta más."""
MAX_TEXT = 20000
"""Caracteres de texto de una página que se devuelven de una vez."""
MAX_MATCHES = 60
MAX_ITEMS = 2000
"""Elementos de una lista que manda el modelo (páginas, trazos, puntos de un trazo)."""
MAX_WRITTEN = 4000
"""Caracteres de un texto que el modelo escribe en la página o en un comentario."""
MAX_POINTS = 6000
"""Puntos de un dibujo a mano alzada, entre todos sus trazos."""
MAX_NUMBER = 1e7
"""Ninguna coordenada ni número de página pasa de aquí (una página mide como mucho 14 400 puntos)."""


class ToolError(Exception):
    """Lo que ha pedido el modelo no se puede hacer; el mensaje (en inglés) vuelve al modelo para que rectifique.

    `touched` dice si el fallo llegó cuando la herramienta ya podía haber cambiado algo (un error de PyMuPDF a
    mitad): entonces quien la ejecuta debe restaurar el documento. Sin él, el documento sigue como estaba."""

    def __init__(self, message: str, touched: bool = False):
        super().__init__(message)
        self.touched = touched


@dataclass
class ToolResult:
    text: str
    image: bytes | None = None
    """Imagen JPEG para el modelo (la página con la cuadrícula de coordenadas)."""
    pages: set[int] | None = field(default_factory=set)
    """Páginas (base 0) que han cambiado; None si ha cambiado el documento entero (páginas quitadas o movidas)."""
    page: int | None = None
    """Página (base 0) sobre la que ha actuado, para contarlo en la interfaz."""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict
    run: Callable[[pymupdf.Document, dict], ToolResult]
    changes: bool = False
    """Si modifica el documento (entonces se aplica como un paso que se puede deshacer)."""
    whole: bool = False
    """Si lo que cambia no es el contenido de unas páginas sino el documento (su orden, su índice)."""
    rewrite: bool = False
    """Si quita contenido que no debe seguir dentro del archivo al guardar (el texto que se reescribe)."""


# ---------- validación de lo que manda el modelo ----------
_TYPES = {"string": str, "boolean": bool, "array": list, "object": dict}


def validate(schema: dict, value, path: str = "input") -> list[str]:
    """Errores de `value` frente al esquema (el subconjunto de JSON Schema que usan estas herramientas).

    Con las entradas en streaming el servicio ya no las valida, y un JSON cortado puede llegar como un objeto a
    medias: se comprueba aquí antes de ejecutar nada.
    """
    kind = schema.get("type")
    if kind in ("integer", "number"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return [f"{path} must be a number" if kind == "number" else f"{path} must be an integer"]
        # Sin `math.isfinite`, que no admite enteros de cientos de cifras: un NaN no es menor que nada.
        if not abs(value) < MAX_NUMBER:
            return [f"{path} is out of range"]
        if kind == "integer" and not (isinstance(value, int) or value.is_integer()):
            return [f"{path} must be an integer"]
    elif kind in _TYPES and not isinstance(value, _TYPES[kind]):
        return [f"{path} must be of type {kind}"]
    errors: list[str] = []
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path} must be one of {schema['enum']}")
    if kind == "object":
        properties = schema.get("properties", {})
        for name in schema.get("required", []):
            if name not in value:
                errors.append(f"{path}.{name} is required")
        for name, item in value.items():
            if name not in properties:
                errors.append(f"{path}.{name} is not a known parameter")
            else:
                errors.extend(validate(properties[name], item, f"{path}.{name}"))
    elif kind == "array":
        if len(value) < schema.get("minItems", 0):
            errors.append(f"{path} needs at least {schema['minItems']} items")
        if len(value) > MAX_ITEMS:
            return errors + [f"{path} has too many items (the limit is {MAX_ITEMS})"]
        for index, item in enumerate(value):
            errors.extend(validate(schema.get("items", {}), item, f"{path}[{index}]"))
            if len(errors) > 20:
                break
    return errors


# ---------- utilidades ----------
def _page(doc: pymupdf.Document, number) -> pymupdf.Page:
    number = int(number)
    if not 1 <= number <= doc.page_count:
        raise ToolError(f"page {number} does not exist: the document has {doc.page_count} pages (numbered from 1)")
    return doc[number - 1]


def _color(value, default: str = "red") -> tuple[float, float, float]:
    text = str(value or default).strip().lower()
    if text in COLORS:
        return COLORS[text]
    if text.startswith("#") and len(text) == 7:
        try:
            return tuple(int(text[i:i + 2], 16) / 255 for i in (1, 3, 5))
        except ValueError:
            pass
    raise ToolError(f"unknown color {value!r}: use one of {sorted(COLORS)} or #RRGGBB")


def _text(value, what: str = "text") -> str:
    """Texto que manda el modelo, listo para escribirse: sin caracteres que un PDF no admite y con un tope."""
    text = "".join(ch for ch in str(value) if ch == "\n" or ch == "\t" or (ch >= " " and not "\ud800" <= ch <= "\udfff"))
    if not text.strip():
        raise ToolError(f"{what} is empty")
    if len(text) > MAX_WRITTEN:
        raise ToolError(f"{what} is too long ({len(text)} characters; the limit is {MAX_WRITTEN}). Split it up.")
    return text


def _inside(page: pymupdf.Page, x: float, y: float) -> pymupdf.Point:
    rect = page.rect
    if not (-1 <= x <= rect.width + 1 and -1 <= y <= rect.height + 1):
        raise ToolError(f"point ({x:g}, {y:g}) is outside the page, which is {rect.width:g} x {rect.height:g} points")
    return pymupdf.Point(min(max(x, 0), rect.width), min(max(y, 0), rect.height))


def _box(page: pymupdf.Page, args: dict) -> pymupdf.Rect:
    a = _inside(page, args["x0"], args["y0"])
    b = _inside(page, args["x1"], args["y1"])
    rect = pymupdf.Rect(a, b).normalize()
    if rect.width < 1 or rect.height < 1:
        raise ToolError("the area is too small: x0,y0 and x1,y1 must be opposite corners")
    return rect


def _rounded(rect) -> list[int]:
    return [round(v) for v in rect]


def _done(text: str, page: pymupdf.Page) -> ToolResult:
    return ToolResult(text, pages={page.number}, page=page.number)


# ---------- leer ----------
def _document_info(doc: pymupdf.Document, _args: dict) -> ToolResult:
    sizes: dict[str, list[int]] = {}
    for index in range(min(doc.page_count, 400)):
        rect = doc[index].rect
        sizes.setdefault(f"{rect.width:g} x {rect.height:g}", []).append(index + 1)
    sample = range(min(doc.page_count, 5))
    info = {
        "pages": doc.page_count,
        "title": (doc.metadata or {}).get("title") or "",
        "page_sizes_in_points": {size: (numbers if len(numbers) <= 8 else f"{len(numbers)} pages")
                                 for size, numbers in sizes.items()},
        "has_text_layer": any(doc[i].get_text("text").strip() for i in sample),
        "looks_scanned": navigation.looks_scanned(doc),
        "bookmarks": [{"title": title, "page": page, "level": level}
                      for level, title, page in doc.get_toc(simple=True)[:80]],
        "form_fields": len(forms.list_fields(doc)) if doc.is_pdf else 0,
    }
    return ToolResult(json.dumps(info, ensure_ascii=False))


def _read_page(doc: pymupdf.Document, args: dict) -> ToolResult:
    page = _page(doc, args["page"])
    result = _page_text(page, bool(args.get("with_positions")))
    result.page = page.number
    return result


def _page_text(page: pymupdf.Page, with_positions: bool) -> ToolResult:
    if not with_positions:
        text = navigation.page_text(page).strip()
        if not text:
            return ToolResult("This page has no text layer (it may be a scan or handwriting). Use view_page to see it.")
        return ToolResult(text[:MAX_TEXT] + ("\n[text truncated]" if len(text) > MAX_TEXT else ""))
    matrix = page.rotation_matrix
    lines = []
    for block in page.get_text("dict").get("blocks", []):
        for line in block.get("lines", []):
            content = "".join(span.get("text", "") for span in line.get("spans", [])).strip()
            if content:
                lines.append((pymupdf.Rect(line["bbox"]) * matrix, content))
    if not lines:
        return ToolResult("This page has no text layer (it may be a scan or handwriting). Use view_page to see it.")
    lines.sort(key=lambda item: (round(item[0].y0), item[0].x0))
    out = [f"Page size: {page.rect.width:g} x {page.rect.height:g} points. Each line: [x0, y0, x1, y1] text"]
    size = 0
    for rect, content in lines:
        entry = f"{_rounded(rect)} {content}"
        size += len(entry)
        if size > MAX_TEXT:
            out.append("[text truncated]")
            break
        out.append(entry)
    return ToolResult("\n".join(out))


def _grid_step(span: float) -> int:
    """Separación de la cuadrícula para que se vean entre 5 y 10 líneas en ese tramo."""
    for step in (5, 10, 20, 25, 50, 100, 200, 250, 500, 1000):
        if span / step <= 10:
            return step
    return 2000


def view_area(page: pymupdf.Page, clip: pymupdf.Rect | None) -> pymupdf.Rect:
    """La zona visible que se va a enseñar: la pedida recortada a la página, o la página entera."""
    if clip is None:
        return pymupdf.Rect(page.rect)
    area = pymupdf.Rect(clip).normalize() & page.rect
    if area.is_empty or area.width < 4 or area.height < 4:
        raise ToolError(f"that area is too small or outside the page, which is {page.rect.width:g} x "
                        f"{page.rect.height:g} points; give two opposite corners at least 4 points apart")
    return area


def page_image(page: pymupdf.Page, clip: pymupdf.Rect | None = None, grid: bool = True) -> tuple[bytes, float]:
    """Imagen JPEG de la página (o de una zona visible) y su escala en píxeles por punto.

    Con `grid`, lleva encima una cuadrícula fina rotulada con las coordenadas en puntos: es lo que permite a un
    modelo decir dónde poner una marca. La cuadrícula solo va en la imagen, nunca en el documento.
    """
    area = view_area(page, clip)
    scale = min(IMAGE_LONG_SIDE / max(area.width, area.height), 6.0)
    # El `clip` de get_pixmap va en coordenadas visibles (las de `page.rect`), también en páginas giradas.
    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=area, alpha=False)
    if not grid:
        return pix.tobytes("jpeg", jpg_quality=82), scale
    canvas = pymupdf.open()
    try:
        sheet = canvas.new_page(width=pix.width, height=pix.height)
        sheet.insert_image(sheet.rect, pixmap=pix)
        step = _grid_step(max(area.width, area.height))
        ink = (0.05, 0.35, 0.95)
        shape = sheet.new_shape()
        labels: list[tuple[pymupdf.Point, str]] = []
        first_x = math.ceil(area.x0 / step) * step
        for value in range(int(first_x), int(area.x1) + 1, step):
            x = (value - area.x0) * scale
            shape.draw_line((x, 0), (x, pix.height))
            labels.append((pymupdf.Point(x + 3, 13), str(value)))
        first_y = math.ceil(area.y0 / step) * step
        for value in range(int(first_y), int(area.y1) + 1, step):
            y = (value - area.y0) * scale
            shape.draw_line((0, y), (pix.width, y))
            labels.append((pymupdf.Point(3, y - 3 if y > 30 else y + 14), str(value)))
        shape.finish(color=ink, width=0.8, stroke_opacity=0.35)
        # Líneas intermedias, más tenues y sin rótulo, para afinar entre dos números.
        half = step / 2
        value = math.ceil(area.x0 / half) * half
        while value <= area.x1:
            if value % step:
                shape.draw_line(((value - area.x0) * scale, 0), ((value - area.x0) * scale, pix.height))
            value += half
        value = math.ceil(area.y0 / half) * half
        while value <= area.y1:
            if value % step:
                shape.draw_line((0, (value - area.y0) * scale), (pix.width, (value - area.y0) * scale))
            value += half
        shape.finish(color=ink, width=0.5, stroke_opacity=0.16)
        shape.commit()
        for point, label in labels:
            width = pymupdf.get_text_length(label, "helv", 13) + 4
            sheet.draw_rect(pymupdf.Rect(point.x - 2, point.y - 11, point.x + width - 2, point.y + 3),
                            color=None, fill=(1, 1, 1), fill_opacity=0.75)
            sheet.insert_text(point, label, fontsize=13, fontname="helv", color=ink)
        return sheet.get_pixmap(alpha=False).tobytes("jpeg", jpg_quality=82), scale
    finally:
        canvas.close()


def _view_page(doc: pymupdf.Document, args: dict) -> ToolResult:
    page = _page(doc, args["page"])
    clip = None
    if all(key in args for key in ("x0", "y0", "x1", "y1")):
        clip = pymupdf.Rect(args["x0"], args["y0"], args["x1"], args["y1"])
    shown = view_area(page, clip)
    image, _scale = page_image(page, shown)
    text = (f"Page {page.number + 1}: {page.rect.width:g} x {page.rect.height:g} points. "
            f"The image shows x from {shown.x0:g} to {shown.x1:g} and y from {shown.y0:g} to {shown.y1:g}. "
            "The blue grid and its numbers are page coordinates in points (they are not part of the document): "
            "read positions from them and pass those numbers to the drawing tools.")
    return ToolResult(text, image=image, page=page.number)


def _find_text(doc: pymupdf.Document, args: dict) -> ToolResult:
    query = str(args["query"]).strip()
    if not query:
        raise ToolError("query is empty")
    numbers = [int(args["page"])] if args.get("page") else range(1, doc.page_count + 1)
    found = []
    total = 0
    for number in numbers:
        page = _page(doc, number)
        for rect in navigation.search_page(page, query):
            total += 1
            if len(found) < MAX_MATCHES:
                found.append({"page": number, "rect": _rounded(rect)})
    return ToolResult(json.dumps({"matches": total, "first": found}, ensure_ascii=False))


def _list_annotations(doc: pymupdf.Document, args: dict) -> ToolResult:
    page = _page(doc, args["page"])
    items = [{"id": info.xref, "kind": info.kind, "rect": _rounded(info.rect), "text": info.content[:300]}
             for info in annotations.list_annotations(page)]
    return ToolResult(json.dumps(items, ensure_ascii=False), page=page.number)


def _list_form_fields(doc: pymupdf.Document, _args: dict) -> ToolResult:
    fields = []
    for item in forms.list_fields(doc) if doc.is_pdf else []:
        entry = {"name": item.name, "kind": item.kind, "value": item.value, "page": item.key.page + 1}
        if item.label and item.label != item.name:
            entry["label"] = item.label
        if item.options:
            entry["options"] = item.options[:60]
        if item.read_only:
            entry["read_only"] = True
        fields.append(entry)
    return ToolResult(json.dumps(fields[:300], ensure_ascii=False))


# ---------- escribir y dibujar ----------
def _write_text(doc: pymupdf.Document, args: dict) -> ToolResult:
    page = _page(doc, args["page"])
    anchor = _inside(page, args["x"], args["y"])
    size = min(max(float(args.get("size", 11)), 4), 96)
    text = _text(args["text"])
    width = args.get("width")
    rect = annotations.text_box_rect(page, anchor, text, size, width=float(width) if width else None)
    annotations.add_text_box(page, rect, text, font_size=size, color=_color(args.get("color")),
                             auto_width=not width)
    return _done(f"Text written on page {page.number + 1} in the box {_rounded(rect)}.", page)


def _stroke(page: pymupdf.Page, strokes, args: dict, default_width: float = 1.6) -> None:
    annotations.add_ink(page, strokes, color=_color(args.get("color")),
                        width=min(max(float(args.get("width", default_width)), 0.3), 12))


def _draw_check(doc: pymupdf.Document, args: dict) -> ToolResult:
    page = _page(doc, args["page"])
    center = _inside(page, args["x"], args["y"])
    s = min(max(float(args.get("size", 16)), 6), 120)
    # Un tic de profesor: trazo corto hacia abajo y largo hacia arriba.
    points = [(center.x - 0.45 * s, center.y + 0.02 * s), (center.x - 0.14 * s, center.y + 0.38 * s),
              (center.x + 0.5 * s, center.y - 0.45 * s)]
    _stroke(page, [points], args, max(1.2, s / 9))
    return _done(f"Check mark drawn on page {page.number + 1}.", page)


def _draw_cross(doc: pymupdf.Document, args: dict) -> ToolResult:
    page = _page(doc, args["page"])
    center = _inside(page, args["x"], args["y"])
    h = min(max(float(args.get("size", 14)), 6), 120) / 2
    strokes = [[(center.x - h, center.y - h), (center.x + h, center.y + h)],
               [(center.x + h, center.y - h), (center.x - h, center.y + h)]]
    _stroke(page, strokes, args, max(1.2, h / 4.5))
    return _done(f"Cross drawn on page {page.number + 1}.", page)


def _draw_line(doc: pymupdf.Document, args: dict) -> ToolResult:
    page = _page(doc, args["page"])
    start, end = _inside(page, args["x0"], args["y0"]), _inside(page, args["x1"], args["y1"])
    if abs(start - end) < 1:
        raise ToolError("the line is too short")
    annotations.add_shape(page, "arrow" if args.get("arrow") else "line", start, end, color=_color(args.get("color")),
                          width=min(max(float(args.get("width", 1.5)), 0.3), 12))
    return _done(f"Line drawn on page {page.number + 1}.", page)


def _draw_shape(kind: str):
    def run(doc: pymupdf.Document, args: dict) -> ToolResult:
        page = _page(doc, args["page"])
        rect = _box(page, args)
        annotations.add_shape(page, kind, rect.tl, rect.br, color=_color(args.get("color")),
                              width=min(max(float(args.get("width", 1.5)), 0.3), 12))
        return _done(f"{'Ellipse' if kind == 'ellipse' else 'Rectangle'} drawn on page {page.number + 1}.", page)

    return run


def _draw_freehand(doc: pymupdf.Document, args: dict) -> ToolResult:
    page = _page(doc, args["page"])
    if sum(len(stroke) for stroke in args["strokes"]) > MAX_POINTS:
        raise ToolError(f"too many points (the limit is {MAX_POINTS} in total): simplify the drawing")
    strokes = []
    for stroke in args["strokes"]:
        points = [tuple(_inside(page, float(p[0]), float(p[1]))) for p in stroke if len(p) >= 2]
        if points:
            strokes.append(points)
    if not strokes:
        raise ToolError("strokes is empty: each stroke is a list of [x, y] points")
    _stroke(page, strokes, args)
    return _done(f"Freehand drawing added on page {page.number + 1}.", page)


def _mark_text(doc: pymupdf.Document, args: dict) -> ToolResult:
    page = _page(doc, args["page"])
    query = str(args["text"]).strip()
    hits = navigation.search_page(page, query) if query else []
    if not hits:
        raise ToolError(f"the text {query!r} was not found on page {page.number + 1}; "
                        "copy it exactly from read_page, or use mark_area with coordinates")
    which = args.get("occurrence")
    if which:
        if not 1 <= int(which) <= len(hits):
            raise ToolError(f"occurrence {which} does not exist: the text appears {len(hits)} times on this page")
        hits = [hits[int(which) - 1]]
    style = args.get("style", "highlight")
    color = _color(args.get("color"), "yellow" if style == "highlight" else "red")
    annotations.add_text_markup(page, style, hits, color)
    return _done(f"{len(hits)} occurrence(s) marked on page {page.number + 1}.", page)


def _mark_area(doc: pymupdf.Document, args: dict) -> ToolResult:
    page = _page(doc, args["page"])
    style = args.get("style", "highlight")
    color = _color(args.get("color"), "yellow" if style == "highlight" else "red")
    annotations.add_text_markup(page, style, [_box(page, args)], color)
    return _done(f"Area marked on page {page.number + 1}.", page)


REASONS = {
    "rotated": "it is rotated or vertical text", "hidden": "it is an invisible text layer (OCR over a scan)",
    "type3": "its font is drawn letter by letter (Type 3)", "font": "its font could not be identified",
    "layer": "it belongs to an optional layer", "overprint": "it is printed twice to look bold",
    "stroke": "it is outlined text", "encoding": "the PDF does not say which letters its glyphs are",
}


def _edit_text(doc: pymupdf.Document, args: dict) -> ToolResult:
    page = _page(doc, args["page"])
    find = _text(args["find"], "find").strip()
    # Un salto de línea en lo nuevo es un espacio: quitarlo sin más pegaba dos palabras («abril\nde» → «abrilde»).
    replacement = "".join(ch for ch in re.sub(r"\s*[\r\n]+\s*", " ", str(args["replace"])[:MAX_WRITTEN])
                          if ch >= " " and not "\ud800" <= ch <= "\udfff")
    # read_page parte las líneas con saltos y el texto que se edita las une con espacios: lo copiado de allí
    # tal cual no aparecía aquí. Se busca con los espacios flexibles y se sustituye lo que haya de verdad.
    pattern = re.compile(r"\s+".join(re.escape(word) for word in find.split()))
    found = []
    for item in content_edit.text_items(page):
        text, attrs = content_edit.editing_text(page, item)
        matches = pattern.findall(text)
        if matches:
            found.append((item, text, attrs, matches))
    if not found:
        raise ToolError(f"the text {find!r} is not in this page's own content in one piece (it may be an annotation, a "
                        "scan, or split between two paragraphs); copy a shorter phrase exactly from read_page")
    if len(found) > 1 or len(found[0][3]) > 1:
        times = sum(len(matches) for _item, _text, _attrs, matches in found)
        raise ToolError(f"the text {find!r} appears {times} times on this page; include a few more words around it "
                        "so that it is unique")
    item, text, attrs, _matches = found[0]
    if not item.editable:
        raise ToolError(f"that text cannot be rewritten: {REASONS.get(item.reason, item.reason or 'unsupported')}")
    changed = pattern.sub(lambda _match: replacement, text, count=1)
    layout = content_edit.replace_text(page, item, changed, content_edit.spread_attrs(text, attrs, changed))
    note = " A similar font was used because the original one lacks some of the new characters." if layout.substituted else ""
    return _done(f"Text rewritten on page {page.number + 1}.{note}", page)


def _add_comment(doc: pymupdf.Document, args: dict) -> ToolResult:
    page = _page(doc, args["page"])
    text = _text(args["text"]).strip()
    point = None
    if "x" in args and "y" in args:
        point = tuple(_inside(page, args["x"], args["y"]))
    comments.add_page_comment(page, text, annotations.default_author(), point,
                              icon="Note" if point else "Comment")
    return _done(f"Private comment added on page {page.number + 1}.", page)


def _delete_annotation(doc: pymupdf.Document, args: dict) -> ToolResult:
    page = _page(doc, args["page"])
    if not annotations.delete_annotation(page, int(args["id"])):
        raise ToolError(f"there is no annotation with id {args['id']} on page {page.number + 1}; see list_annotations")
    return _done(f"Annotation deleted on page {page.number + 1}.", page)


# ---------- páginas, marcadores y formularios ----------
def _numbers(doc: pymupdf.Document, values) -> list[int]:
    indices = sorted({_page(doc, value).number for value in values})
    if not indices:
        raise ToolError("pages is empty")
    return indices


def _rotate_pages(doc: pymupdf.Document, args: dict) -> ToolResult:
    indices = _numbers(doc, args["pages"])
    pages.rotate_pages(doc, indices, int(args["degrees"]))
    return ToolResult(f"{len(indices)} page(s) rotated {args['degrees']} degrees clockwise.", pages=None)


def _delete_pages(doc: pymupdf.Document, args: dict) -> ToolResult:
    indices = _numbers(doc, args["pages"])
    if len(indices) >= doc.page_count:
        raise ToolError("a document must keep at least one page")
    pages.delete_pages(doc, indices)
    return ToolResult(f"{len(indices)} page(s) deleted. The document now has {doc.page_count} pages; "
                      "the pages after them have new numbers.", pages=None)


def _move_pages(doc: pymupdf.Document, args: dict) -> ToolResult:
    indices = _numbers(doc, args["pages"])
    before = int(args["before"])
    if not 1 <= before <= doc.page_count + 1:
        raise ToolError(f"before must be between 1 and {doc.page_count + 1} (that last value means the end)")
    placed = pages.move_pages(doc, indices, before - 1)
    return ToolResult(f"Pages moved; they are now pages {placed[0] + 1} to {placed[-1] + 1}.", pages=None)


def _insert_blank_page(doc: pymupdf.Document, args: dict) -> ToolResult:
    after = int(args["after"])
    if not 0 <= after <= doc.page_count:
        raise ToolError(f"after must be between 0 (the beginning) and {doc.page_count}")
    index = pages.insert_blank_page(doc, after)
    return ToolResult(f"Blank page inserted as page {index + 1}.", pages=None)


def _add_bookmark(doc: pymupdf.Document, args: dict) -> ToolResult:
    page = _page(doc, args["page"])
    outline.add(doc, _text(args["title"], "title"), page.number, float(args["y"]) if "y" in args else None)
    return ToolResult(f"Bookmark added for page {page.number + 1}.", page=page.number)


def _fill_form_field(doc: pymupdf.Document, args: dict) -> ToolResult:
    name = str(args["name"])
    matches = [item for item in forms.list_fields(doc) if name in (item.name, item.label)] if doc.is_pdf else []
    if not matches:
        raise ToolError(f"there is no form field named {name!r}; see list_form_fields")
    target = matches[0]
    if target.read_only:
        raise ToolError(f"the field {name!r} is read-only")
    value: str | bool = "".join(ch for ch in str(args["value"])[:MAX_WRITTEN] if ch >= " " or ch in "\n\t")
    if target.kind == "checkbox":
        value = value.strip().lower() in ("true", "yes", "on", "1", "x", "sí", "si")
    changed = forms.set_field_value(doc, target.key, value)
    return ToolResult(f"Field {name!r} filled.", pages=set(changed), page=target.key.page)


# ---------- catálogo ----------
def _schema(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


_PAGE = {"type": "integer", "description": "Page number, starting at 1."}
_COLOR = {"type": "string", "description": "red (default), green, blue, black, orange, yellow, purple, gray or #RRGGBB."}
_WIDTH = {"type": "number", "description": "Stroke width in points (default 1.5)."}
_X = {"type": "number", "description": "Horizontal position in points from the left edge of the page."}
_Y = {"type": "number", "description": "Vertical position in points from the top edge of the page."}
_CORNERS = {"x0": _X, "y0": _Y, "x1": _X, "y1": _Y}
_STYLE = {"type": "string", "enum": ["highlight", "underline", "strikeout", "squiggly"],
          "description": "highlight (default), underline, strikeout or squiggly."}

TOOLS: tuple[Tool, ...] = (
    Tool("get_document_info",
         "Overview of the open document: page count, page sizes in points, whether it has a text layer or looks "
         "scanned, its bookmarks and how many form fields it has. A good first call.",
         _schema({}), _document_info),
    Tool("read_page",
         "Text of one page. With with_positions=true each line comes with its box [x0, y0, x1, y1] in points, which "
         "you need to place marks next to printed text. Pages without a text layer (scans, handwriting) return a "
         "note instead: use view_page for those.",
         _schema({"page": _PAGE, "with_positions": {"type": "boolean"}}, ("page",)), _read_page),
    Tool("view_page",
         "Look at a page as an image, with a faint blue grid labelled in page coordinates (points). Use it for "
         "scans, handwriting, figures, layout, and to check where your own marks landed. Give x0, y0, x1, y1 to zoom "
         "into one area when small handwriting or precise placement matters.",
         _schema({"page": _PAGE, **_CORNERS}, ("page",)), _view_page),
    Tool("find_text",
         "Find a word or phrase (case-insensitive) in the whole document or in one page. Returns the number of "
         "matches and the page and box of the first ones.",
         _schema({"query": {"type": "string"}, "page": _PAGE}, ("query",)), _find_text),
    Tool("list_annotations",
         "Annotations already on a page (drawings, text boxes, highlights, comments) with their id, kind, box and text.",
         _schema({"page": _PAGE}, ("page",)), _list_annotations),
    Tool("list_form_fields",
         "Fillable form fields of the document: name, kind, current value, options and page.",
         _schema({}), _list_form_fields),
    Tool("write_text",
         "Write text on a page, like writing on paper with a pen: x, y is the top-left corner of the text. It is "
         "added as a text box the user can move or edit. Put it in blank space (margins, gaps between lines) so it "
         "does not cover what is already there. size is the font size in points (default 11). Give width to wrap "
         "long text to that many points; without it the text stays on one line per line break.",
         _schema({"page": _PAGE, "x": _X, "y": _Y, "text": {"type": "string"}, "size": {"type": "number"},
                  "color": _COLOR, "width": {"type": "number"}}, ("page", "x", "y", "text")), _write_text, True),
    Tool("edit_text",
         "Rewrite text that is part of the page itself (not an annotation): replaces the phrase `find` with "
         "`replace` inside its paragraph, with the same font, and the paragraph re-wraps. For fixing a typo or "
         "changing a date, a name or a figure in the document. `find` must be copied exactly from read_page and "
         "be unique on the page (add neighbouring words if it is not); an empty `replace` deletes the phrase. "
         "Scans, rotated text and a few unusual fonts cannot be rewritten: you will be told.",
         _schema({"page": _PAGE, "find": {"type": "string"}, "replace": {"type": "string"}}, ("page", "find", "replace")),
         _edit_text, True, False, True),
    Tool("draw_check",
         "Draw a hand-style check mark (tick) centred at x, y: the mark a teacher puts next to a correct answer. "
         "size is its width in points (default 16).",
         _schema({"page": _PAGE, "x": _X, "y": _Y, "size": {"type": "number"}, "color": _COLOR}, ("page", "x", "y")),
         _draw_check, True),
    Tool("draw_cross",
         "Draw an X centred at x, y: the mark a teacher puts next to a wrong answer. size in points (default 14).",
         _schema({"page": _PAGE, "x": _X, "y": _Y, "size": {"type": "number"}, "color": _COLOR}, ("page", "x", "y")),
         _draw_cross, True),
    Tool("draw_line",
         "Draw a straight line from x0, y0 to x1, y1: to underline or strike through handwriting or scanned text, "
         "or with arrow=true an arrow pointing at x1, y1.",
         _schema({"page": _PAGE, **_CORNERS, "arrow": {"type": "boolean"}, "color": _COLOR, "width": _WIDTH},
                 ("page", "x0", "y0", "x1", "y1")), _draw_line, True),
    Tool("draw_ellipse",
         "Draw an ellipse inside the box x0, y0 - x1, y1: to circle a mistake or a result.",
         _schema({"page": _PAGE, **_CORNERS, "color": _COLOR, "width": _WIDTH}, ("page", "x0", "y0", "x1", "y1")),
         _draw_shape("ellipse"), True),
    Tool("draw_rectangle",
         "Draw a rectangle with corners x0, y0 and x1, y1: to frame a part of the page.",
         _schema({"page": _PAGE, **_CORNERS, "color": _COLOR, "width": _WIDTH}, ("page", "x0", "y0", "x1", "y1")),
         _draw_shape("rect"), True),
    Tool("draw_freehand",
         "Draw freehand strokes. strokes is a list of strokes; each stroke is a list of [x, y] points joined in "
         "order. For brackets, wavy underlines, curved arrows or any shape the other tools do not cover.",
         _schema({"page": _PAGE,
                  "strokes": {"type": "array", "minItems": 1,
                              "items": {"type": "array", "minItems": 1,
                                        "items": {"type": "array", "minItems": 2, "items": {"type": "number"}}}},
                  "color": _COLOR, "width": _WIDTH}, ("page", "strokes")), _draw_freehand, True),
    Tool("mark_text",
         "Highlight, underline, strike out or squiggle a phrase of the page's own text (it must be in the text "
         "layer; copy it exactly). Marks every occurrence on the page unless occurrence (1 = first) is given.",
         _schema({"page": _PAGE, "text": {"type": "string"}, "style": _STYLE, "color": _COLOR,
                  "occurrence": {"type": "integer"}}, ("page", "text")), _mark_text, True),
    Tool("mark_area",
         "Highlight, underline, strike out or squiggle a rectangular area given by coordinates: for scans and "
         "handwriting, where there is no text layer to search.",
         _schema({"page": _PAGE, **_CORNERS, "style": _STYLE, "color": _COLOR}, ("page", "x0", "y0", "x1", "y1")),
         _mark_area, True),
    Tool("add_comment",
         "Add a private comment for the user: a note that shows as a small icon and is never printed or exported. "
         "With x, y it sits at that spot; without them it is a comment about the whole page. Use write_text, not "
         "this, for anything that must be visible on the page itself.",
         _schema({"page": _PAGE, "text": {"type": "string"}, "x": _X, "y": _Y}, ("page", "text")), _add_comment, True),
    Tool("delete_annotation",
         "Delete one annotation by its id (from list_annotations), for example a mark you misplaced.",
         _schema({"page": _PAGE, "id": {"type": "integer"}}, ("page", "id")), _delete_annotation, True),
    Tool("rotate_pages",
         "Rotate pages clockwise by 90, 180 or 270 degrees.",
         _schema({"pages": {"type": "array", "minItems": 1, "items": _PAGE},
                  "degrees": {"type": "integer", "enum": [90, 180, 270]}}, ("pages", "degrees")), _rotate_pages, True, True),
    Tool("delete_pages",
         "Delete pages from the document. Later pages are renumbered.",
         _schema({"pages": {"type": "array", "minItems": 1, "items": _PAGE}}, ("pages",)), _delete_pages, True, True),
    Tool("move_pages",
         "Move pages so they end up just before the page currently numbered `before` (use the page count plus 1 "
         "to move them to the end). They keep their relative order.",
         _schema({"pages": {"type": "array", "minItems": 1, "items": _PAGE}, "before": {"type": "integer"}},
                 ("pages", "before")), _move_pages, True, True),
    Tool("insert_blank_page",
         "Insert a blank page after the given page (0 inserts it at the beginning).",
         _schema({"after": {"type": "integer"}}, ("after",)), _insert_blank_page, True, True),
    Tool("add_bookmark",
         "Add a bookmark to the document's outline pointing at a page (and optionally a height y within it).",
         _schema({"title": {"type": "string"}, "page": _PAGE, "y": _Y}, ("title", "page")), _add_bookmark, True, True),
    Tool("fill_form_field",
         "Fill one form field by name. value is always a string: the text for text fields, the option text for "
         "lists, dropdowns and radio groups, and \"true\" or \"false\" for checkboxes.",
         _schema({"name": {"type": "string"}, "value": {"type": "string"}}, ("name", "value")),
         _fill_form_field, True),
)
BY_NAME = {tool.name: tool for tool in TOOLS}


def run_tool(doc: pymupdf.Document, name: str, arguments) -> ToolResult:
    """Ejecuta una herramienta con lo que ha mandado el modelo. Lanza ToolError con un mensaje para el modelo."""
    tool = BY_NAME.get(name)
    if tool is None:
        raise ToolError(f"unknown tool {name!r}")
    errors = validate(tool.schema, arguments)
    if errors:
        raise ToolError("invalid input: " + "; ".join(errors[:6]))
    try:
        return tool.run(doc, arguments)
    except ToolError:
        raise
    except BlackPdfError as exc:
        raise ToolError(f"could not do it: {exc.detail or type(exc).__name__}", touched=tool.changes) from exc
    except Exception as exc:  # PyMuPDF lanza de todo; nada de esto debe llegar al usuario como una traza
        raise ToolError(f"could not do it: {str(exc)[:300]}", touched=tool.changes) from exc
