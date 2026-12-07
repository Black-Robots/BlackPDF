"""Anotaciones PDF estándar: lápiz, marcado de texto, formas, polígonos, sellos, texto, notas y firma.

Todas las funciones reciben coordenadas *visibles* (las de `page.rect`, tal
como se ve la página ya girada) y las convierten al espacio sin rotar que
usa PDF. Así la interfaz no tiene que saber nada de la rotación.
"""

from __future__ import annotations

import functools
import html
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass

import pymupdf
from pymupdf import mupdf

from .errors import InvalidOptionError
from .metadata import pdf_date

Color = tuple[float, float, float]
PointLike = pymupdf.Point | tuple[float, float]

MARKUP_KINDS = ("highlight", "underline", "strikeout", "squiggly")
SHAPE_KINDS = ("rect", "ellipse", "line", "arrow")
AUTHOR = "BlackPDF"


def _to_page(page: pymupdf.Page, point: PointLike) -> pymupdf.Point:
    return pymupdf.Point(point) * page.derotation_matrix


def _rect_to_page(page: pymupdf.Page, rect: pymupdf.Rect) -> pymupdf.Rect:
    return pymupdf.Rect(rect).normalize() * page.derotation_matrix


def to_visual_rect(page: pymupdf.Page, rect: pymupdf.Rect) -> pymupdf.Rect:
    """Rectángulo sin rotar (PDF) -> coordenadas visibles."""
    return pymupdf.Rect(rect) * page.rotation_matrix


def to_pdf_matrix(page: pymupdf.Page) -> pymupdf.Matrix:
    """Coordenadas visibles -> espacio de usuario PDF (origen abajo a la izquierda); `~` para volver.

    No sirve `~page.transformation_matrix`: en páginas giradas no incluye el desplazamiento de la CropBox.
    """
    media, crop = page.mediabox, page.cropbox
    return page.derotation_matrix * pymupdf.Matrix(1, 0, 0, -1, crop.x0, media.y1 - crop.y0)


_author = AUTHOR


def set_default_author(name: str) -> None:
    """Nombre que se guarda como autor de las anotaciones nuevas."""
    global _author
    _author = name.strip() or AUTHOR


def default_author() -> str:
    return _author


def _finish(annot: pymupdf.Annot, opacity: float = 1.0) -> pymupdf.Annot:
    if opacity < 1.0:
        annot.set_opacity(max(0.05, opacity))
    now = pdf_date()  # get_pdf_now() pone el desfase de verano también en invierno
    annot.set_info(title=_author, creationDate=now, modDate=now)
    annot.update()
    return annot


def add_ink(
    page: pymupdf.Page,
    strokes: Sequence[Sequence[PointLike]],
    color: Color = (0.0, 0.0, 0.0),
    width: float = 2.0,
    opacity: float = 1.0,
) -> pymupdf.Annot:
    """Trazo a mano alzada. Cada trazo es una lista de puntos."""
    paths = []
    for stroke in strokes:
        points = [_to_page(page, p) for p in stroke]
        if len(points) == 1:
            points.append(points[0] + (0.01, 0.01))
        if points:
            paths.append([(p.x, p.y) for p in points])
    if not paths:
        raise InvalidOptionError("trazo vacío", option="strokes")
    annot = page.add_ink_annot(paths)
    annot.set_colors(stroke=color)
    annot.set_border(width=max(0.25, width))
    return _finish(annot, opacity)


def add_text_markup(
    page: pymupdf.Page,
    kind: str,
    rects: Sequence[pymupdf.Rect],
    color: Color,
    opacity: float = 1.0,
) -> pymupdf.Annot:
    """Resaltado, subrayado, tachado u ondulado sobre los rectángulos dados.

    Los rectángulos suelen ser las líneas de texto seleccionadas; si la
    página no tiene texto (un escaneo) sirve el rectángulo arrastrado.
    """
    if kind not in MARKUP_KINDS:
        raise InvalidOptionError(kind, option="kind")
    quads = [_rect_to_page(page, r).quad for r in rects if not pymupdf.Rect(r).is_empty]
    if not quads:
        raise InvalidOptionError("sin texto seleccionado", option="rects")
    method = {
        "highlight": page.add_highlight_annot,
        "underline": page.add_underline_annot,
        "strikeout": page.add_strikeout_annot,
        "squiggly": page.add_squiggly_annot,
    }[kind]
    annot = method(quads=quads)
    annot.set_colors(stroke=color)
    return _finish(annot, opacity)


def add_shape(
    page: pymupdf.Page,
    kind: str,
    start: PointLike,
    end: PointLike,
    color: Color = (0.898, 0.282, 0.302),
    width: float = 2.0,
    fill: Color | None = None,
    opacity: float = 1.0,
) -> pymupdf.Annot:
    if kind not in SHAPE_KINDS:
        raise InvalidOptionError(kind, option="kind")
    a, b = _to_page(page, start), _to_page(page, end)
    if kind in ("rect", "ellipse"):
        rect = pymupdf.Rect(a, b).normalize()
        if rect.width < 1 or rect.height < 1:
            raise InvalidOptionError("forma demasiado pequeña", option="size")
        annot = page.add_rect_annot(rect) if kind == "rect" else page.add_circle_annot(rect)
        annot.set_colors(stroke=color, fill=fill)
    else:
        if abs(a - b) < 1:
            raise InvalidOptionError("línea demasiado corta", option="size")
        annot = page.add_line_annot(a, b)
        if kind == "arrow":
            annot.set_line_ends(pymupdf.PDF_ANNOT_LE_NONE, pymupdf.PDF_ANNOT_LE_CLOSED_ARROW)
            annot.set_colors(stroke=color, fill=color)
        else:
            annot.set_colors(stroke=color)
    annot.set_border(width=max(0.25, width))
    return _finish(annot, opacity)


# ---------- cuadros de texto ----------
TEXT_PADDING_X = 6.0
"""Margen interior (pt) entre el texto y los lados del cuadro: el mismo en todos, sea cual sea la letra."""
TEXT_PADDING_Y = 4.0
"""Margen interior (pt) arriba y abajo, desde lo más alto de las letras (una mayúscula con tilde) y lo más bajo
(una «g»): así ninguna toca el borde y el texto queda centrado."""
TEXT_LINE_HEIGHT = 1.2
"""Interlineado con que escribe MuPDF, en tamaños de letra."""
TEXT_ASCENT = 0.95
"""Lo que sube sobre la línea base una mayúscula con tilde (Á, Å), en tamaños de letra."""
TEXT_DESCENT = 0.22
"""Lo que baja una «g» o una «p», en tamaños de letra."""
TEXT_MIN_WIDTH = 1.0
"""Ancho mínimo del texto, en tamaños de letra: el de un cuadro con una sola letra (o vacío, mientras se escribe)."""
TEXT_BASELINE = 0.8
"""Dónde pone MuPDF la primera línea base bajo lo alto de su marco (0,9 con hebreo, árabe, tailandés o emojis)."""
AUTO_WIDTH_KEY = "BPDFAutoWidth"
"""Cuadro de ancho automático (puesto con un clic): su ancho sigue al texto. Sin la clave, el ancho es fijo y el
texto salta de línea (puesto arrastrando, con el ancho cambiado con las asas o de otro programa)."""
_PROBE_WIDTH = 10000.0
_PROBE_PAGE = 14400.0
"""Página de las medidas, más ancha que el cuadro: lo que no cabe en ella no se lee."""
_SLACK = 0.1
"""Holgura (pt) del ancho del texto: con el ancho justo, MuPDF a veces salta de línea por redondeo."""
_PROBE_FLAGS = pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_PRESERVE_LIGATURES
"""Sin recortar nada: una palabra más larga que el cuadro también cuenta entera."""


@dataclass(frozen=True)
class TextLayout:
    """Cómo queda un texto en su cuadro, en puntos y en el sentido del texto (derecho)."""

    width: float
    """Ancho del cuadro, con su margen."""
    height: float
    lines: int
    """Líneas que se ven, también las que salen al saltar de línea solo."""
    baseline: float
    """De lo alto del cuadro a la primera línea base."""
    line_height: float
    mupdf_baseline: float
    """Dónde pone MuPDF la primera línea base bajo lo alto de su marco."""
    wrapped: bool
    """El texto salta de línea solo (ancho fijo, o más largo que la página)."""


def text_box_text(annot: pymupdf.Annot) -> str:
    """Lo que pone un cuadro de texto: su /Contents o, si no lo tiene (texto enriquecido de otros programas), el
    texto de su /RC sin las etiquetas."""
    content = (annot.info or {}).get("content") or ""
    if content.strip():
        return content
    kind, rich = annot.parent.parent.xref_get_key(annot.xref, "RC")
    if kind not in ("string", "unicode") or not rich:
        return content
    text = re.sub(r"(?i)<br\s*/?>|</p\s*>|</div\s*>", "\n", rich)
    text = html.unescape(re.sub(r"<[^>]*>", "", text))
    return "\n".join(line.strip() for line in text.strip().splitlines())


def clean_text(text: str) -> str:
    """El texto como se guarda: saltos de línea «\\n» y, en vez de tabuladores (MuPDF no los dibuja), espacios."""
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")


@functools.lru_cache(maxsize=4096)
def _probe(paragraph: str, font_size: float, width: float) -> tuple[tuple[float, ...], float]:
    """Cómo escribe MuPDF un párrafo con ese ancho: lo que mide cada línea que sale (sin los espacios del final) y
    dónde queda la primera línea base bajo lo alto del marco.

    Se le pregunta a MuPDF porque es él quien elige las fuentes (cirílico, griego, chino, árabe, emojis...) y quien
    decide dónde salta de línea: con las medidas de Helvetica, el texto en otros alfabetos se cortaba.
    """
    if not paragraph.strip():
        return (), font_size * TEXT_BASELINE
    height = min(14000.0, (len(paragraph) + 2) * font_size * TEXT_LINE_HEIGHT)
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=max(_PROBE_PAGE, width + 20), height=height + 20)
        annot = page.add_freetext_annot(pymupdf.Rect(10, 10, 10 + width, 10 + height), paragraph,
                                        fontsize=font_size, fontname="helv", border_width=0)
        annot.update()
        # De la página y no de la anotación: la de la anotación se recorta a su cuadro.
        raw = page.get_textpage(flags=_PROBE_FLAGS).extractRAWDICT()
    finally:
        doc.close()
    rows: dict[float, list[dict]] = {}
    for block in raw.get("blocks", []):
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                for char in span.get("chars", []):
                    rows.setdefault(round(char["origin"][1], 1), []).append(char)
    if not rows:
        return (), font_size * TEXT_BASELINE
    widths = []
    for key in sorted(rows):
        inked = [c for c in rows[key] if not c["c"].isspace()] or rows[key]
        widths.append(max(0.0, max(c["bbox"][2] for c in inked) - 10))
    return tuple(widths), min(rows) - 10


def text_box_layout(text: str, font_size: float, width: float | None = None,
                    max_width: float | None = None) -> TextLayout:
    """Cómo queda `text` en un cuadro de texto con su margen.

    Sin `width`, de ancho automático: el de la línea más larga (hasta `max_width`, si se da: a partir de ahí salta de
    línea). Con `width`, de ese ancho y el texto salta de línea. Una palabra que no cabe ensancha el cuadro (MuPDF no
    la parte: se cortaría). El alto, el de las líneas que salen.
    """
    size = float(font_size)
    paragraphs = clean_text(text).split("\n")
    least = 2 * TEXT_PADDING_X + TEXT_MIN_WIDTH * size
    probes = []
    wrapped = width is not None
    if width is None:
        probes = [_probe(p, size, _PROBE_WIDTH) for p in paragraphs]
        natural = max((w for widths, _ in probes for w in widths), default=0.0) + 2 * TEXT_PADDING_X + _SLACK
        if max_width is not None and natural > max_width + 0.01:
            width = max_width
            wrapped = True
        else:
            box_width = round(max(least, natural) + 0.005, 2)
    if width is not None:
        box_width = max(least, round(float(width), 2))
        probes = [_probe(p, size, box_width - 2 * TEXT_PADDING_X) for p in paragraphs]
        widest = max((w for widths, _ in probes for w in widths), default=0.0) + 2 * TEXT_PADDING_X
        if widest > box_width + 0.01:
            widest += _SLACK
            box_width = round(widest + 0.005, 2)
            probes = [_probe(p, size, box_width - 2 * TEXT_PADDING_X) for p in paragraphs]
    lines = sum(max(1, len(widths)) for widths, _ in probes)
    line_height = TEXT_LINE_HEIGHT * size
    height = 2 * TEXT_PADDING_Y + (TEXT_ASCENT + TEXT_DESCENT) * size + (lines - 1) * line_height
    return TextLayout(box_width, height, lines, TEXT_PADDING_Y + TEXT_ASCENT * size, line_height,
                      max(baseline for _, baseline in probes), wrapped)


def text_box_size(text: str, font_size: float, width: float | None = None) -> tuple[float, float]:
    """Ancho y alto de un cuadro de texto, en el sentido del texto (ver `text_box_layout`)."""
    layout = text_box_layout(text, font_size, width)
    return layout.width, layout.height


def text_box_place(page: pymupdf.Page | pymupdf.Rect, anchor: PointLike, text: str, font_size: float,
                   turn: int = 0, width: float | None = None) -> tuple[pymupdf.Rect, TextLayout]:
    """El cuadro (visible) para `text` y cómo queda el texto en él (ver `text_box_rect`). `page` puede ser la página
    o lo que se ve de ella (`page.rect`)."""
    to_text = pymupdf.Matrix(int(turn) % 360)  # de lo visible al sentido del texto, que se lee derecho
    visible = page.rect if isinstance(page, pymupdf.Page) else pymupdf.Rect(page)
    bounds = (visible * to_text).normalize()
    corner = pymupdf.Point(anchor) * to_text
    if width is None:
        layout = text_box_layout(text, font_size, max_width=bounds.width)
    else:
        layout = text_box_layout(text, font_size, width=min(float(width), bounds.width))
    x0 = min(max(bounds.x0, corner.x), max(bounds.x0, bounds.x1 - layout.width))
    y0 = min(max(bounds.y0, corner.y), max(bounds.y0, bounds.y1 - layout.height))
    return (pymupdf.Rect(x0, y0, x0 + layout.width, y0 + layout.height) * ~to_text).normalize(), layout


def text_box_rect(page: pymupdf.Page | pymupdf.Rect, anchor: PointLike, text: str, font_size: float, turn: int = 0,
                  width: float | None = None) -> pymupdf.Rect:
    """El cuadro (visible) para `text`, con lo alto a la izquierda del texto en `anchor`, siempre dentro de la página.

    `turn`: lo girado que va el texto respecto a la página (el giro de la vista con que se escribió). Sin `width`, de
    ancho automático: si llega al borde se corre hacia dentro y, si no cabe en la página, salta de línea.
    """
    return text_box_place(page, anchor, text, font_size, turn, width)[0]


def text_anchor(rect: pymupdf.Rect, turn: int) -> pymupdf.Point:
    """Lo alto a la izquierda del texto de un cuadro (visible) con el texto girado `turn`."""
    to_text = pymupdf.Matrix(int(turn) % 360)
    return (pymupdf.Rect(rect) * to_text).normalize().tl * ~to_text


def text_font_data() -> bytes:
    """El archivo de la Helvetica con que escribe MuPDF los cuadros de texto (Nimbus Sans): la interfaz la usa para
    escribir con las mismas medidas."""
    return bytes(pymupdf.Font("helv").buffer)


def text_box_turn(page: pymupdf.Page, annot: pymupdf.Annot) -> int:
    """Lo girado que va el texto de un cuadro respecto a lo que se ve de la página (0, 90, 180 o 270)."""
    try:
        rotate = int(float(annot.parent.parent.xref_get_key(annot.xref, "Rotate")[1]))
    except ValueError:
        rotate = 0
    return (rotate - page.rotation) % 360 // 90 * 90


def text_box_anchor(page: pymupdf.Page, annot: pymupdf.Annot) -> pymupdf.Point:
    """Lo alto a la izquierda del texto (visible): lo que no se mueve al reescribirlo o cambiarle el ancho."""
    return text_anchor(to_visual_rect(page, annot.rect), text_box_turn(page, annot))


def text_box_frame(page: pymupdf.Page, annot: pymupdf.Annot) -> pymupdf.Rect:
    """El cuadro en el sentido del texto (su ancho es el de las líneas)."""
    return (to_visual_rect(page, annot.rect) * pymupdf.Matrix(text_box_turn(page, annot))).normalize()


def is_auto_width(annot: pymupdf.Annot) -> bool:
    return annot.parent.parent.xref_get_key(annot.xref, AUTO_WIDTH_KEY)[1] == "true"


def text_box_style(doc: pymupdf.Document, xref: int) -> tuple[Color, float]:
    """Color y tamaño del texto de un cuadro de texto (/DA)."""
    da = doc.xref_get_key(xref, "DA")[1]
    size = re.search(r"([\d.]+)\s+Tf", da)
    rgb = re.search(r"([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+rg", da)
    cmyk = re.search(r"([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+k(?:\s|$)", da)
    gray = re.search(r"([\d.]+)\s+g(?:\s|$)", da)
    if rgb:
        color = tuple(float(v) for v in rgb.groups())
    elif cmyk:
        # CMYK (de otros programas), pasado a RGB: si no, se leía negro y al reescribirlo se volvía negro.
        c, m, y, k = (float(v) for v in cmyk.groups())
        color = ((1 - c) * (1 - k), (1 - m) * (1 - k), (1 - y) * (1 - k))
    elif gray:
        color = (float(gray.group(1)),) * 3
    else:
        color = (0.0, 0.0, 0.0)
    return color, (float(size.group(1)) if size else 0.0) or 12.0


def add_text_box(
    page: pymupdf.Page,
    rect: pymupdf.Rect,
    text: str,
    font_size: float = 12.0,
    color: Color = (0.0, 0.0, 0.0),
    fill: Color | None = None,
    border: Color | None = None,
    turn: int = 0,
    auto_width: bool = True,
) -> pymupdf.Annot:
    """Cuadro de texto en `rect` (coordenadas visibles; el de `text_box_rect`). `turn`: el giro de la vista del visor
    (90, 180, 270, en sentido horario); el texto se gira lo contrario para leerse derecho tal como se escribió en
    pantalla. `auto_width`: su ancho sigue al texto al reescribirlo; si no, es fijo y el texto salta de línea."""
    text = clean_text(text).rstrip()
    if not text.strip():
        raise InvalidOptionError("texto vacío", option="text")
    annot = page.add_freetext_annot(
        _rect_to_page(page, rect),
        text,
        fontsize=font_size,
        fontname="helv",
        text_color=color,
        fill_color=fill,
        border_width=0,
        rotate=(page.rotation + int(turn)) % 360,
    )
    # PyMuPDF le pone una línea de llamada (/CL) aunque no la tenga: otros visores podrían dibujarla.
    mupdf.pdf_dict_dels(mupdf.pdf_annot_obj(annot.this), "CL")
    if auto_width:
        page.parent.xref_set_key(annot.xref, AUTO_WIDTH_KEY, "true")
    set_text_box_border(annot, border)
    _finish(annot)
    draw_text_box(annot)
    return annot


BORDER_KEY = "BPDFBorder"
"""Color propio del recuadro de un cuadro de texto: MuPDF lo dibuja siempre del color del texto."""
BORDER_WIDTH = 1.0


def set_text_box_border(annot: pymupdf.Annot, color: Color | None) -> None:
    """Recuadro de ese color, o ninguno con None. Hay que redibujar después (`update` y `draw_text_box`)."""
    doc = annot.parent.parent
    if color is None:
        mupdf.pdf_dict_dels(mupdf.pdf_annot_obj(annot.this), BORDER_KEY)
        annot.set_border(width=0)
        return
    doc.xref_set_key(annot.xref, BORDER_KEY, "[" + " ".join(f"{float(c):.4g}" for c in color[:3]) + "]")
    annot.set_border(width=BORDER_WIDTH)


def text_box_border(annot: pymupdf.Annot) -> Color | None:
    """Color del recuadro de un cuadro de texto, o None si no tiene."""
    if float((annot.border or {}).get("width") or 0) <= 0:
        return None
    doc = annot.parent.parent
    kind, value = doc.xref_get_key(annot.xref, BORDER_KEY)
    if kind == "array":
        values = [float(v) for v in value.strip("[]").split()]
        if len(values) >= 3:
            return values[0], values[1], values[2]
    return text_box_style(doc, annot.xref)[0]  # de otro programa: MuPDF lo dibuja del color del texto


def _color_op(values: Sequence[float], stroke: bool) -> str:
    numbers = " ".join(f"{float(v):.4g}" for v in values)
    op = {1: "g", 3: "rg", 4: "k"}[len(values)]
    return f"{numbers} {op.upper() if stroke else op}"


def _fix_border_color(annot: pymupdf.Annot) -> None:
    """El recuadro que dibuja MuPDF, con su color y no con el del texto (cuadros con llamada o texto enriquecido)."""
    doc = annot.parent.parent
    kind, value = doc.xref_get_key(annot.xref, BORDER_KEY)
    if kind != "array" or float((annot.border or {}).get("width") or 0) <= 0:
        return
    ap_kind, ap = doc.xref_get_key(annot.xref, "AP/N")
    if ap_kind != "xref":
        return
    ap_xref = int(ap.split()[0])
    rgb = " ".join(f"{float(v):.4g}" for v in value.strip("[]").split()[:3]).encode()
    stream = doc.xref_stream(ap_xref)
    fixed = re.sub(rb"(?m)^[\d.]+ [\d.]+ [\d.]+ RG$", lambda _m: rgb + b" RG", stream, count=1)
    if fixed != stream:
        doc.update_stream(ap_xref, fixed)


PAGE_COMMENT_KEY = "BPDFPageComment"
"""Marca propia del comentario de una página: va siempre en su esquina superior derecha y no se mueve."""


def mark_page_comment(annot: pymupdf.Annot) -> None:
    annot.parent.parent.xref_set_key(annot.xref, PAGE_COMMENT_KEY, "true")


def is_page_comment(annot: pymupdf.Annot) -> bool:
    return annot.parent.parent.xref_get_key(annot.xref, PAGE_COMMENT_KEY) == ("bool", "true")


def _numbers(doc: pymupdf.Document, xref: int, key: str) -> list[float] | None:
    kind, value = doc.xref_get_key(xref, key)
    if kind != "array":
        return None
    try:
        return [float(v) for v in value.strip("[]").split()]
    except ValueError:
        return None


def _pdf_rect_text(rect: pymupdf.Rect) -> str:
    return "[" + " ".join(f"{v:.4f}".rstrip("0").rstrip(".") for v in rect) + "]"


def draw_text_box(annot: pymupdf.Annot) -> None:
    """Dibuja un cuadro de texto con su margen interior, su fondo y su recuadro (con su color). Tras cada cambio.

    MuPDF escribe el texto pegado al borde (a dos veces el grosor del recuadro; sin recuadro, a 0) y pinta el recuadro
    del color del texto. Así que se le deja escribir el texto en el cuadro menos el margen, sin fondo ni recuadro, y
    luego se dibujan el fondo y el recuadro en el cuadro entero. La apariencia queda en el PDF: se ve igual en otros
    visores. Con /Rect y /BBox iguales al cuadro, ninguno la estira.
    """
    if annot.type[0] != pymupdf.PDF_ANNOT_FREE_TEXT:
        return
    page = annot.parent
    doc = page.parent
    xref = annot.xref
    obj = mupdf.pdf_annot_obj(annot.this)
    intent = doc.xref_get_key(xref, "IT")[1]
    cloudy = doc.xref_get_key(xref, "BE/S")[1] == "/C"
    if intent == "/FreeTextCallout" or cloudy or doc.xref_get_key(xref, "RC")[0] != "null":
        # Con llamada, nube o texto enriquecido, como lo dibuja MuPDF.
        annot.update()
        _fix_border_color(annot)
        return
    _, size = text_box_style(doc, xref)
    turn = text_box_turn(page, annot)
    to_text = pymupdf.Matrix(turn)
    box = to_visual_rect(page, annot.rect).normalize()
    frame = (box * to_text).normalize()
    text = (annot.info or {}).get("content") or ""
    pad_x = min(TEXT_PADDING_X, max(0.0, (frame.width - 1) / 2))
    layout = text_box_layout(text, size, width=max(frame.width, 2 * pad_x + 1))
    top = min(layout.baseline - layout.mupdf_baseline, max(0.0, frame.height - 1))
    inner = pymupdf.Rect(frame.x0 + pad_x, frame.y0 + top, frame.x1 - pad_x, frame.y1)
    to_pdf = to_pdf_matrix(page)
    outer_pdf = (box * to_pdf).normalize()
    inner_pdf = (inner * ~to_text * to_pdf).normalize()
    # MuPDF escribe el texto en el cuadro interior, sin fondo ni recuadro; luego todo vuelve a como estaba.
    saved = {key: doc.xref_get_key(xref, key) for key in ("BS", "C")}
    doc.xref_set_key(xref, "BS", "<</W 0>>")
    mupdf.pdf_dict_dels(obj, "C")
    doc.xref_set_key(xref, "Rect", _pdf_rect_text(inner_pdf))
    try:
        annot.update()
    finally:
        for key, (kind, value) in saved.items():
            if kind == "null":
                mupdf.pdf_dict_dels(obj, key)
            else:
                doc.xref_set_key(xref, key, value)
        doc.xref_set_key(xref, "Rect", _pdf_rect_text(outer_pdf))
    ap_kind, ap = doc.xref_get_key(xref, "AP/N")
    if ap_kind != "xref":
        return
    ap_xref = int(ap.split()[0])
    stream = doc.xref_stream(ap_xref) or b""
    cut = stream.find(b"W\nn\n")
    written = stream[cut + 4:] if cut >= 0 else stream
    # MuPDF recorta su texto al marco (con hebreo, árabe... a uno propio): el recorte es el del cuadro.
    written = re.sub(rb"(?m)^[-\d. ]+ re\nW n\n", b"", written)
    x, y, w, h = outer_pdf.x0, outer_pdf.y0, outer_pdf.width, outer_pdf.height
    ops = ["/H gs"] if stream.startswith(b"/H gs") else []
    fill = _numbers(doc, xref, "C")
    if fill and len(fill) in (1, 3, 4):
        ops += [_color_op(fill, stroke=False), f"{x:.3f} {y:.3f} {w:.3f} {h:.3f} re", "f"]
    width = float((annot.border or {}).get("width") or 0)
    border = text_box_border(annot) if width > 0 else None
    clip = 0.0
    if border is not None:
        width = min(width, w / 2, h / 2)
        dashes = (annot.border or {}).get("dashes") or []
        ops += [_color_op(border, stroke=True), f"{width:.3f} w"]
        if dashes:
            ops.append("[" + " ".join(f"{float(d):.3g}" for d in dashes) + "] 0 d")
        ops += [f"{x + width / 2:.3f} {y + width / 2:.3f} {w - width:.3f} {h - width:.3f} re", "S"]
        if dashes:
            ops.append("[] 0 d")
        clip = width
    ops += [f"{x + clip:.3f} {y + clip:.3f} {max(w - 2 * clip, 0):.3f} {max(h - 2 * clip, 0):.3f} re", "W", "n"]
    doc.update_stream(ap_xref, ("\n".join(ops) + "\n").encode() + written)
    doc.xref_set_key(ap_xref, "BBox", _pdf_rect_text(outer_pdf))
    doc.xref_set_key(ap_xref, "Matrix", "[1 0 0 1 0 0]")


def make_private(annot: pymupdf.Annot) -> None:
    """Sin la marca de imprimir: un comentario se guarda en el PDF, pero no sale en papel (tampoco en Acrobat)."""
    annot.set_flags(int(annot.flags or 0) & ~pymupdf.PDF_ANNOT_IS_PRINT)


def add_note(
    page: pymupdf.Page,
    point: PointLike,
    text: str,
    color: Color = (1.0, 0.78, 0.2),
) -> pymupdf.Annot:
    """Nota: un comentario privado en ese punto de la página (se ve su icono, no se imprime)."""
    annot = page.add_text_annot(_to_page(page, point), text, icon="Note")
    annot.set_colors(stroke=color)
    make_private(annot)
    return _finish(annot)


Stroke = Sequence[tuple[float, float]]


def normalize_strokes(strokes: Sequence[Stroke]) -> list[list[tuple[float, float]]]:
    """Lleva los trazos de una firma a la caja unidad [0, 1] conservando la proporción."""
    points = [p for stroke in strokes for p in stroke]
    if not points:
        raise InvalidOptionError("firma vacía", option="strokes")
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    x0, y0 = min(xs), min(ys)
    span = max(max(xs) - x0, max(ys) - y0, 1e-6)
    return [[((x - x0) / span, (y - y0) / span) for x, y in stroke] for stroke in strokes if stroke]


def strokes_aspect(strokes: Sequence[Stroke]) -> float:
    """Ancho/alto de unos trazos normalizados."""
    points = [p for stroke in strokes for p in stroke]
    if not points:
        return 1.0
    width = max(p[0] for p in points) - min(p[0] for p in points)
    height = max(p[1] for p in points) - min(p[1] for p in points)
    return max(width, 1e-3) / max(height, 1e-3)


def add_signature(
    page: pymupdf.Page,
    rect: pymupdf.Rect,
    strokes: Sequence[Stroke],
    color: Color = (0.05, 0.1, 0.35),
    width: float = 1.6,
) -> pymupdf.Annot:
    """Estampa una firma (trazos normalizados) ajustada dentro de `rect`."""
    unit = normalize_strokes(strokes)
    xs = [p[0] for s in unit for p in s]
    ys = [p[1] for s in unit for p in s]
    w_unit = max(max(xs), 1e-3)
    h_unit = max(max(ys), 1e-3)
    rect = pymupdf.Rect(rect).normalize()
    scale = min(rect.width / w_unit, rect.height / h_unit)
    off_x = rect.x0 + (rect.width - w_unit * scale) / 2
    off_y = rect.y0 + (rect.height - h_unit * scale) / 2
    placed = [[(off_x + x * scale, off_y + y * scale) for x, y in s] for s in unit]
    return add_ink(page, placed, color=color, width=width)


def add_polygon(
    page: pymupdf.Page,
    points: Sequence[PointLike],
    color: Color = (0.898, 0.282, 0.302),
    width: float = 2.0,
    fill: Color | None = None,
    opacity: float = 1.0,
) -> pymupdf.Annot:
    """Polígono cerrado con los vértices dados (al menos tres)."""
    vertices = [_to_page(page, p) for p in points]
    # Los vértices repetidos (doble clic al terminar) sobran.
    unique = [v for i, v in enumerate(vertices) if i == 0 or abs(v - vertices[i - 1]) >= 0.5]
    if len(unique) > 2 and abs(unique[0] - unique[-1]) < 0.5:
        unique.pop()
    area = sum(a.x * b.y - b.x * a.y for a, b in zip(unique, unique[1:] + unique[:1])) / 2
    if len(unique) < 3 or abs(area) < 1:
        raise InvalidOptionError("hacen falta tres puntos que no estén en línea", option="points")
    annot = page.add_polygon_annot([(v.x, v.y) for v in unique])
    annot.set_colors(stroke=color, fill=fill)
    annot.set_border(width=max(0.25, width))
    return _finish(annot, opacity)


# ---------- sellos ----------
STAMP_FONT_SIZE = 20.0
"""Tamaño del texto principal de un sello a su tamaño natural."""

def pdf_string(text: str) -> bytes:
    """Cadena PDF en WinAnsi (las fuentes estándar): lo que no se puede escribir sale como «?»."""
    raw = text.encode("cp1252", "replace")
    out = bytearray(b"(")
    for byte in raw:
        if byte in b"()\\":
            out += b"\\" + bytes([byte])
        elif 32 <= byte < 127:
            out.append(byte)
        else:
            out += b"\\%03o" % byte
    return bytes(out + b")")


def round_rect_path(x0: float, y0: float, x1: float, y1: float, radius: float) -> str:
    r = max(0.0, min(radius, (x1 - x0) / 2, (y1 - y0) / 2))
    k = r * 0.5523
    return (f"{x0 + r:.2f} {y0:.2f} m {x1 - r:.2f} {y0:.2f} l "
            f"{x1 - r + k:.2f} {y0:.2f} {x1:.2f} {y0 + r - k:.2f} {x1:.2f} {y0 + r:.2f} c "
            f"{x1:.2f} {y1 - r:.2f} l {x1:.2f} {y1 - r + k:.2f} {x1 - r + k:.2f} {y1:.2f} {x1 - r:.2f} {y1:.2f} c "
            f"{x0 + r:.2f} {y1:.2f} l {x0 + r - k:.2f} {y1:.2f} {x0:.2f} {y1 - r + k:.2f} {x0:.2f} {y1 - r:.2f} c "
            f"{x0:.2f} {y0 + r:.2f} l {x0:.2f} {y0 + r - k:.2f} {x0 + r - k:.2f} {y0:.2f} {x0 + r:.2f} {y0:.2f} c h")


def text_width(text: str, fontname: str, size: float) -> float:
    # Letra a letra: con la cadena entera, PyMuPDF mide mal las letras con tilde.
    return sum(pymupdf.get_text_length(char, fontname=fontname, fontsize=size) for char in text)


def _stamp_layout(text: str, subtitle: str) -> dict:
    fs = STAMP_FONT_SIZE
    spacing = fs * 0.06
    main = text_width(text, "hebo", fs) + spacing * max(len(text) - 1, 0)
    small = fs * 0.42
    sub = text_width(subtitle, "helv", small) if subtitle else 0.0
    width = max(main, sub) + 2 * fs * 0.85
    height = fs * (2.75 if subtitle else 2.0)
    return {"fs": fs, "spacing": spacing, "main": main, "small": small, "sub": sub, "width": width, "height": height}


def stamp_size(text: str, subtitle: str = "") -> tuple[float, float]:
    """Tamaño natural (en puntos) de un sello."""
    layout = _stamp_layout(text.strip().upper(), subtitle.strip())
    return layout["width"], layout["height"]


def _stamp_appearance(text: str, subtitle: str, color: Color) -> tuple[bytes, float, float]:
    layout = _stamp_layout(text, subtitle)
    fs, width, height = layout["fs"], layout["width"], layout["height"]
    line = fs * 0.11
    rgb = " ".join(f"{c:.3f}" for c in color)
    inner = line * 2.3
    ops = [
        "q", f"{rgb} RG", f"{rgb} rg", f"{line:.2f} w",
        round_rect_path(line / 2, line / 2, width - line / 2, height - line / 2, fs * 0.38), "S",
        f"{line * 0.32:.2f} w",
        round_rect_path(inner, inner, width - inner, height - inner, fs * 0.26), "S",
    ]
    baseline = fs * 1.37 if subtitle else fs * 0.64
    stream = ("\n".join(ops) + "\n").encode()
    stream += (f"BT /F1 {fs:.2f} Tf {layout['spacing']:.2f} Tc {(width - layout['main']) / 2:.2f} {baseline:.2f} Td "
               ).encode() + pdf_string(text) + b" Tj ET\n"
    if subtitle:
        stream += (f"BT /F2 {layout['small']:.2f} Tf 0 Tc {(width - layout['sub']) / 2:.2f} {fs * 0.72:.2f} Td "
                   ).encode() + pdf_string(subtitle) + b" Tj ET\n"
    return stream + b"Q\n", width, height


def font_object(doc: pymupdf.Document, base_font: str) -> int:
    xref = doc.get_new_xref()
    doc.update_object(xref, f"<</Type/Font/Subtype/Type1/BaseFont/{base_font}/Encoding/WinAnsiEncoding>>")
    return xref


def add_stamp(
    page: pymupdf.Page,
    rect: pymupdf.Rect,
    text: str,
    color: Color = (0.094, 0.475, 0.306),
    subtitle: str = "",
    kind: str = "",
) -> pymupdf.Annot:
    """Sello de goma («APROBADO», «BORRADOR»...) con fecha o nombre opcional debajo.

    Se dibuja con su propia apariencia (así sale en el idioma de quien lo pone) y se
    ajusta, sin deformarse, centrado en ``rect`` (coordenadas visibles). ``kind`` es
    el tipo de sello («approved», «draft»...) y queda en el nombre de la anotación.
    """
    text = " ".join(text.split()).upper()
    subtitle = " ".join(subtitle.split())
    if not text:
        raise InvalidOptionError("sello sin texto", option="text")
    stream, width, height = _stamp_appearance(text, subtitle, color)
    area = pymupdf.Rect(rect).normalize()
    if area.width < 1 or area.height < 1:
        raise InvalidOptionError("sello demasiado pequeño", option="size")
    scale = min(area.width / width, area.height / height)
    w, h = width * scale, height * scale
    cx, cy = (area.x0 + area.x1) / 2, (area.y0 + area.y1) / 2
    visual = pymupdf.Rect(cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
    annot = page.add_stamp_annot(_rect_to_page(page, visual), stamp=0)
    doc = page.parent
    # Con un nombre propio MuPDF nunca redibuja el sello con los suyos (en inglés); con
    # «Approved», «Draft»... lo haría al cambiar el comentario o el color.
    doc.xref_set_key(annot.xref, "Name", "/BlackPDF." + (re.sub(r"[^A-Za-z0-9]", "", kind) or "Custom"))
    annot.set_rect(_rect_to_page(page, visual))  # MuPDF lo había ajustado a la proporción de su sello
    annot.set_colors(stroke=color)
    annot.set_info(content=text + (f"\n{subtitle}" if subtitle else ""))
    _finish(annot)
    # Después de update(): si no, MuPDF vuelve a dibujar su sello en inglés encima.
    annot._setAP(stream)
    ap = int(doc.xref_get_key(annot.xref, "AP/N")[1].split()[0])
    # La caja del dibujo va en el sentido en que se ve la página: la matriz la endereza.
    doc.xref_set_key(ap, "BBox", f"[0 0 {width:.2f} {height:.2f}]")
    angle = math.radians(page.rotation)
    cos, sin = round(math.cos(angle), 6), round(math.sin(angle), 6)
    doc.xref_set_key(ap, "Matrix", f"[{cos} {sin} {-sin} {cos} 0 0]")
    doc.xref_set_key(ap, "Resources", f"<</Font<</F1 {font_object(doc, 'Helvetica-Bold')} 0 R"
                                      f"/F2 {font_object(doc, 'Helvetica')} 0 R>>>>")
    return annot


@dataclass(frozen=True)
class AnnotationInfo:
    xref: int
    kind: str
    rect: pymupdf.Rect
    """Rectángulo visible."""
    content: str


def page_annots(page: pymupdf.Page):
    """Las anotaciones de la página, en orden (sin ventanas emergentes, enlaces ni campos), como `page.annots()`.

    `page.annots()` vuelve a recorrer la lista entera a cada paso: con cientos de anotaciones se notaba (unos
    60 ms con 300, frente a unos 7 así).
    """
    annot = page.first_annot
    while annot is not None:
        if annot.type[0] != pymupdf.PDF_ANNOT_POPUP:
            yield annot
        annot = annot.next


def find_annot(page: pymupdf.Page, xref: int) -> pymupdf.Annot | None:
    """La anotación `xref` de la página, sin recorrerlas todas (None si no está)."""
    if not any(x == xref for x, _kind, _id in page.annot_xrefs()):
        return None
    try:
        return page.load_annot(xref)
    except Exception:
        return None


def list_annotations(page: pymupdf.Page) -> list[AnnotationInfo]:
    result = []
    for annot in page_annots(page):
        result.append(
            AnnotationInfo(
                xref=annot.xref,
                kind=annot.type[1],
                rect=to_visual_rect(page, annot.rect),
                content=annot.info.get("content", "") if annot.info else "",
            )
        )
    return result


def _segment_distance(p: pymupdf.Point, a: pymupdf.Point, b: pymupdf.Point) -> float:
    dx, dy = b.x - a.x, b.y - a.y
    length = dx * dx + dy * dy
    if length == 0:
        return math.hypot(p.x - a.x, p.y - a.y)
    t = max(0.0, min(1.0, ((p.x - a.x) * dx + (p.y - a.y) * dy) / length))
    return math.hypot(p.x - (a.x + t * dx), p.y - (a.y + t * dy))


def _hits(annot: pymupdf.Annot, point: pymupdf.Point, tolerance: float) -> bool:
    rect = annot.rect + (-tolerance, -tolerance, tolerance, tolerance)
    if point not in rect:
        return False
    kind = annot.type[0]
    if kind in (pymupdf.PDF_ANNOT_INK, pymupdf.PDF_ANNOT_LINE, pymupdf.PDF_ANNOT_POLY_LINE):
        vertices = annot.vertices or []
        if vertices and isinstance(vertices[0], (list, tuple)) and vertices[0] and isinstance(vertices[0][0], (list, tuple)):
            strokes = vertices
        else:
            strokes = [vertices]
        reach = tolerance + (annot.border.get("width", 1) or 1)
        for stroke in strokes:
            pts = [pymupdf.Point(v) for v in stroke]
            if len(pts) == 1 and abs(pts[0] - point) <= reach:
                return True
            for a, b in zip(pts, pts[1:]):
                if _segment_distance(point, a, b) <= reach:
                    return True
        return False
    return True


def annotation_at(page: pymupdf.Page, point: PointLike, tolerance: float = 4.0) -> int | None:
    """xref de la anotación bajo `point` (visible), la más pequeña si hay varias."""
    target = _to_page(page, point)
    best: tuple[float, int] | None = None
    for annot in page_annots(page):
        if _hits(annot, target, tolerance):
            area = max(annot.rect.width * annot.rect.height, 1.0)
            if best is None or area < best[0]:
                best = (area, annot.xref)
    return best[1] if best else None


def remove_annot(page: pymupdf.Page, annot: pymupdf.Annot) -> None:
    """`page.delete_annot` que también borra una anotación que dice responderse a sí misma (/IRT a ella):
    PyMuPDF borra primero las respuestas y, al ser ella su propia respuesta, luego ya no la encuentra."""
    if annot.irt_xref == annot.xref:
        from pymupdf import mupdf

        mupdf.pdf_dict_dels(mupdf.pdf_load_object(pymupdf._as_pdf_document(page.parent), annot.xref), "IRT")
    page.delete_annot(annot)


def delete_annotation(page: pymupdf.Page, xref: int) -> bool:
    annot = find_annot(page, xref)
    if annot is None:
        return False
    remove_annot(page, annot)
    return True


def set_note_text(page: pymupdf.Page, xref: int, text: str) -> bool:
    annot = find_annot(page, xref)
    if annot is None:
        return False
    annot.set_info(content=text)
    annot.update()
    return True


def redact_areas(
    page: pymupdf.Page,
    rects: Sequence[pymupdf.Rect],
    fill: Color = (0.0, 0.0, 0.0),
) -> int:
    """Censura definitiva: elimina texto, imágenes y dibujos bajo cada zona.

    No es una anotación: el contenido desaparece del archivo y en su lugar
    queda un recuadro del color indicado. Devuelve cuántas zonas se aplicaron.
    """
    areas = [pymupdf.Rect(r).normalize() for r in rects]
    areas = [r for r in areas if r.width >= 1 and r.height >= 1]
    if not areas:
        raise InvalidOptionError("zona vacía", option="rects")
    def mark() -> None:
        for area in areas:
            page.add_redact_annot(_rect_to_page(page, area), fill=fill, cross_out=False)

    mark()
    try:
        page.apply_redactions(
            images=pymupdf.PDF_REDACT_IMAGE_PIXELS,
            graphics=pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED,
            text=pymupdf.PDF_REDACT_TEXT_REMOVE,
        )
    except Exception:
        # Borrar solo los píxeles tapados exige leer la imagen; si no se puede (dañada, demasiado grande), se
        # quita entera la que toque la zona: mejor censurar de más que dejarlo sin censurar.
        if not any(True for _ in page.annots(types=[pymupdf.PDF_ANNOT_REDACT])):
            mark()
        page.apply_redactions(
            images=pymupdf.PDF_REDACT_IMAGE_REMOVE,
            graphics=pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED,
            text=pymupdf.PDF_REDACT_TEXT_REMOVE,
        )
    return len(areas)


def _redact_annotation_text(page: pymupdf.Page, pattern: re.Pattern) -> int:
    """Tapa el texto censurado en lo escrito en las anotaciones (notas, respuestas, comentarios)."""
    from pymupdf import mupdf

    doc = page.parent
    found = 0
    for annot in page.annots() or []:
        info = annot.info or {}
        changed = 0
        for key, name in (("Contents", "content"), ("Subj", "subject")):
            text, count = pattern.subn(lambda match: "█" * len(match.group()), info.get(name) or "")
            if count:
                # A bajo nivel: set_info + update() redibujaría las medidas y los sellos sin su apariencia.
                doc.xref_set_key(annot.xref, key, pymupdf.get_pdf_str(text))
                changed += count
        kind, rich = doc.xref_get_key(annot.xref, "RC")
        if kind == "xref":
            rich = (doc.xref_stream(int(rich.split()[0])) or b"").decode("utf-8", "replace")
        if kind != "null" and (changed or pattern.search(rich)):
            mupdf.pdf_dict_dels(mupdf.pdf_annot_obj(annot.this), "RC")  # copia con formato del comentario
        found += changed
    return found


def redact_text(doc: pymupdf.Document, query: str, fill: Color = (0.0, 0.0, 0.0)) -> int:
    """Censura todas las apariciones de `query` en el documento, también en notas y comentarios. Devuelve cuántas."""
    query = query.strip()
    if not query:
        raise InvalidOptionError("texto vacío", option="query")
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    total = 0
    for page in doc:
        hits = page.search_for(query)
        if hits:
            redact_areas(page, [pymupdf.Rect(h) * page.rotation_matrix for h in hits], fill)
            total += len(hits)
        total += _redact_annotation_text(page, pattern)
    return total
