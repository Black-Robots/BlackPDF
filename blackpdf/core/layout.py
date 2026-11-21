"""Maquetación de una página tal como la leería una persona, para pasarla a Word.

Junta lo que PyMuPDF da suelto (trozos de texto con su letra, imágenes, trazos y tablas) en
franjas de arriba abajo, cada una con una o varias columnas, y en cada columna párrafos (con
su alineación, sangrías, interlineado y listas), tablas, imágenes, figuras dibujadas y
filetes, en orden de lectura. Todo en puntos y en coordenadas de la página tal como se ve.
"""

from __future__ import annotations

import bisect
import dataclasses
import math
import re
import statistics
from dataclasses import dataclass, field

import pymupdf

TEXT_FLAGS = pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_MEDIABOX_CLIP | pymupdf.TEXT_COLLECT_STYLES
"""Sin TEXT_PRESERVE_LIGATURES: «ﬁ» sale como «fi», que se puede buscar y editar."""

_UNDERLINE = 2
_STRIKEOUT = 1
_SYNTHETIC_BOLD = 8

FIGURE_DPI = 200
MAX_PAGE = 1584.0
"""Word no admite páginas de más de 22 pulgadas: las más grandes (planos) se reducen enteras."""
SCAN_COVER = 0.5
"""Una imagen que tapa al menos esta parte de la página es el escaneo, si la página no tiene texto visible."""


# ---------- modelo ----------
@dataclass
class Run:
    text: str
    font: str
    size: float
    bold: bool = False
    italic: bool = False
    color: int = 0
    underline: bool = False
    strike: bool = False
    script: str = ""
    """«super», «sub» o vacío."""
    link: str = ""
    highlight: int | None = None
    """Color de fondo del texto (subrayado de rotulador), o None."""

    def same_format(self, other: Run) -> bool:
        return (self.font, self.size, self.bold, self.italic, self.color, self.underline, self.strike,
                self.script, self.link, self.highlight) == (
            other.font, other.size, other.bold, other.italic, other.color, other.underline, other.strike,
            other.script, other.link, other.highlight)


@dataclass
class Segment:
    """Trozo de una línea; los siguientes al primero van tras un tabulador."""

    x0: float
    x1: float
    runs: list[Run]

    @property
    def text(self) -> str:
        return "".join(run.text for run in self.runs)


@dataclass
class TextLine:
    x0: float
    y0: float
    x1: float
    y1: float
    baseline: float
    size: float
    descent: float
    segments: list[Segment]

    @property
    def text(self) -> str:
        return "\t".join(segment.text for segment in self.segments)

    @property
    def runs(self) -> list[Run]:
        return [run for segment in self.segments for run in segment.runs]


@dataclass
class ListMarker:
    kind: str
    """«bullet», «decimal», «lowerLetter», «upperLetter», «lowerRoman» o «upperRoman»."""
    symbol: str
    """La viñeta, o el número tal cual («3.»)."""
    number: int = 1
    prefix: str = ""
    suffix: str = ""
    x: float = 0.0
    run: Run | None = None
    level: int = 0


@dataclass
class Rule:
    """Filete horizontal (una raya)."""

    x0: float
    x1: float
    y: float
    width: float = 0.75
    color: int = 0


@dataclass(eq=False)
class Shade:
    """Recuadro de color con párrafos dentro."""

    x0: float
    y0: float
    x1: float
    y1: float
    color: int


@dataclass
class Paragraph:
    lines: list[TextLine]
    align: str = "left"
    """«left», «center», «right» o «justify»."""
    left: float = 0.0
    """x del texto de las líneas después de la primera."""
    first: float = 0.0
    """x del texto de la primera línea."""
    right: float = 0.0
    """x del borde derecho del texto, para la sangría derecha."""
    pitch: float = 0.0
    """Distancia entre líneas base."""
    marker: ListMarker | None = None
    heading: int = 0
    rule_below: Rule | None = None
    tabs: list[tuple[str, float]] = field(default_factory=list)
    """Tabuladores («left» o «right», x absoluta)."""
    shade: Shade | None = None
    frame: bool = False
    """Encabezado o pie (número de página...): va en un marco de posición fija, fuera del flujo del texto."""

    @property
    def x0(self) -> float:
        return min(line.x0 for line in self.lines)

    @property
    def x1(self) -> float:
        return max(line.x1 for line in self.lines)

    @property
    def y0(self) -> float:
        return self.lines[0].y0

    @property
    def y1(self) -> float:
        return self.lines[-1].y1

    @property
    def size(self) -> float:
        return self.lines[0].size

    @property
    def text(self) -> str:
        return " ".join(line.text for line in self.lines)

    @property
    def line_height(self) -> float:
        """Altura de cada línea en Word (interlineado exacto)."""
        if self.pitch:
            return max(self.pitch, self.size)
        return max(self.lines[0].y1 - self.lines[0].y0, self.size * 1.15)


@dataclass
class Picture:
    x0: float
    y0: float
    x1: float
    y1: float
    data: bytes
    ext: str
    """«png» o «jpeg»."""
    behind: bool = False
    """Tiene texto encima (un fondo o un membrete): va detrás del texto, en su sitio exacto."""
    media: str = ""
    """Identificador de la imagen ya guardada en el .docx (entonces `data` queda vacío)."""


@dataclass
class Cell:
    row: int
    col: int
    rowspan: int
    colspan: int
    x0: float
    y0: float
    x1: float
    y1: float
    paragraphs: list[Paragraph | Picture] = field(default_factory=list)
    """Párrafos (y alguna imagen), de arriba abajo."""
    fill: int | None = None
    valign: str = "top"
    """«top», «center» o «bottom»."""
    top_gap: float = 0.0


@dataclass
class Table:
    x0: float
    y0: float
    x1: float
    y1: float
    cols: list[float]
    """Bordes verticales de la cuadrícula (uno más que columnas)."""
    rows: list[float]
    """Bordes horizontales de la cuadrícula (uno más que filas)."""
    cells: list[Cell]
    borders: str = "all"
    """«all» (cuadrícula), «box» (marco y rayas horizontales) u «horizontal» (solo rayas horizontales)."""
    border_color: int = 0
    border_width: float = 0.5
    padding: float = 2.0


Item = Paragraph | Picture | Table | Rule


@dataclass
class Column:
    x0: float
    x1: float
    items: list[Item] = field(default_factory=list)


@dataclass
class Band:
    """Franja horizontal de la página, con una columna o varias una al lado de otra."""

    y0: float
    y1: float
    columns: list[Column]


@dataclass
class PageLayout:
    width: float
    height: float
    bands: list[Band] = field(default_factory=list)
    left: float = 0.0
    top: float = 0.0
    right: float = 0.0
    bottom: float = 0.0
    """Caja que ocupa el contenido (los márgenes de Word salen de aquí)."""
    behind: list[Picture] = field(default_factory=list)
    """Imágenes con texto encima, que van detrás del texto en su sitio exacto."""
    scanned: bool = False
    """Página escaneada sin texto (sale como imagen)."""
    ocr: bool = False
    """El texto viene del reconocimiento (OCR) o de una capa invisible sobre un escaneo."""
    fonts: dict[str, str] = field(default_factory=dict)
    """Letra → «roman», «swiss» o «modern» (con remates, sin ellos o de ancho fijo), para su alternativa."""

    def paragraphs(self, cells: bool = True):
        for band in self.bands:
            for column in band.columns:
                for item in column.items:
                    if isinstance(item, Paragraph):
                        yield item
                    elif isinstance(item, Table) and cells:
                        for cell in item.cells:
                            yield from (p for p in cell.paragraphs if isinstance(p, Paragraph))


# ---------- letras ----------
_SUBSET = re.compile(r"^[A-Z]{6}\+")
_MEANINGLESS = re.compile(r"^(?:[A-Z]{1,2}\d+(?:_\d+)?|CIDFont.*|Font\d*|Unnamed.*|GlyphLess.*|Type3.*)$", re.I)
_STYLE_TAIL = re.compile(
    r"(?:[-,_ ]?(?:Bold|Black|Heavy|Semi[Bb]old|Demi(?:[Bb]old)?|Medium|Light|Thin|Extra[Ll]ight|Ultra[Ll]ight|Book|"
    r"Regular|Roman|Normal|Italic|Oblique|It|Ital|Cond(?:ensed)?|Narrow|PSMT|PS|MT|Regu|Medi|ReguItal|MediItal))+$")
def _key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


_ALIASES = {_key(name): family for name, family in {
    "Helvetica": "Arial", "Arial": "Arial", "Arimo": "Arial", "LiberationSans": "Arial", "NimbusSans": "Arial",
    "TeXGyreHeros": "Arial", "Times": "Times New Roman", "TimesNewRoman": "Times New Roman", "Tinos": "Times New Roman",
    "LiberationSerif": "Times New Roman", "NimbusRoman": "Times New Roman", "TeXGyreTermes": "Times New Roman",
    "Courier": "Courier New", "CourierNew": "Courier New", "Cousine": "Courier New", "LiberationMono": "Courier New",
    "NimbusMono": "Courier New", "TeXGyreCursor": "Courier New", "Carlito": "Calibri", "Caladea": "Cambria",
    "LiberationSansNarrow": "Arial Narrow", "TeXGyrePagella": "Palatino Linotype", "Palatino": "Palatino Linotype",
    "ZapfDingbats": "Wingdings", "OpenSymbol": "Symbol",
}.items()}
# Clones libres de las letras clásicas (URW, TeX Gyre): el nombre que sí tiene quien abra el .docx.
_PREFIXES = (
    ("liberationsansnarrow", "Arial Narrow"), ("nimbusrom", "Times New Roman"), ("nimbussan", "Arial"),
    ("nimbusmon", "Courier New"), ("urwpalladio", "Palatino Linotype"), ("urwgothic", "Century Gothic"),
    ("urwbookman", "Bookman Old Style"), ("centuryschl", "Century Schoolbook"),
    ("newcenturyschlbk", "Century Schoolbook"), ("texgyretermes", "Times New Roman"), ("texgyreheros", "Arial"),
    ("texgyrecursor", "Courier New"), ("texgyrepagella", "Palatino Linotype"), ("texgyrebonum", "Bookman Old Style"),
    ("texgyreschola", "Century Schoolbook"), ("liberationsans", "Arial"), ("liberationserif", "Times New Roman"),
    ("liberationmono", "Courier New"),
)
_TEX = re.compile(r"^(?:CM|LM|SF|EC|TC)[A-Z]*\d*$|^LMRoman|^LMSans|^LMMono|^CMU", re.I)
SERIF_FALLBACK = "Times New Roman"
SANS_FALLBACK = "Arial"
MONO_FALLBACK = "Courier New"


def _split_camel(name: str) -> str:
    name = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", name)
    return re.sub(r"\s+", " ", name.replace("_", " ")).strip()


def word_font(name: str, flags: int = 0) -> str:
    """Nombre de familia para Word a partir del nombre PostScript del PDF («ABCDEF+Calibri-Bold» → «Calibri»)."""
    base = _SUBSET.sub("", name or "")
    whole = re.split(r"[-,]", base, maxsplit=1)[0]
    family = _STYLE_TAIL.sub("", whole) or whole
    mono = bool(flags & 8)
    serif = bool(flags & 4)
    if not family or _MEANINGLESS.match(family) or len(re.sub(r"[^A-Za-z]", "", family)) < 3 or _TEX.match(family):
        upper = base.upper()
        if mono or upper.startswith(("CMTT", "LMMONO", "SFTT")):
            return MONO_FALLBACK
        if upper.startswith(("CMSS", "LMSANS", "SFSS")) or (not serif and not _TEX.match(family)):
            return SANS_FALLBACK
        return SERIF_FALLBACK
    # Antes de quitar las palabras de estilo, que «Roman» también es parte de «Times New Roman».
    for candidate in (whole, re.sub(r"(?:PSMT|PS|MT)$", "", whole), family):
        key = _key(candidate)
        if key in _ALIASES:
            return _ALIASES[key]
        for prefix, alias in _PREFIXES:
            if key.startswith(prefix):
                return alias
    return _split_camel(family)


def _bold_name(name: str) -> bool:
    return bool(re.search(r"Bold|Black|Heavy|Semibold|SemiBold|Demi|Medi\b|,B\b|-B\b", name or ""))


def _italic_name(name: str) -> bool:
    return bool(re.search(r"Italic|Oblique|-It\b|Ital|,I\b|-I\b", name or ""))


# ---------- viñetas y números ----------
_PRIVATE_BULLETS = {"": "•", "": "▪", "": "➢", "": "✓", "": "❖", "": "◦",
                    "": "▪", "": "➔", "": "➢", "": "–", "": "•", "": "○"}
_BULLETS = set("•●○◦▪▫■□◆◇►▸‣⁃–—*·✓✔➢➤→❖-") | set(_PRIVATE_BULLETS)
_NUMBER = re.compile(r"^(\(?)(\d{1,3}|[a-zA-Z]|[ivxlcdm]{1,6}|[IVXLCDM]{1,6})([.)])$")
_ROMAN = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}


def _roman_value(text: str) -> int | None:
    text = text.lower()
    if not text or any(ch not in _ROMAN for ch in text):
        return None
    total = 0
    for index, ch in enumerate(text):
        value = _ROMAN[ch]
        total += -value if index + 1 < len(text) and _ROMAN[text[index + 1]] > value else value
    return total if 0 < total < 40 else None


def _list_marker(label: str, previous: ListMarker | None) -> ListMarker | None:
    """Viñeta o número de lista a partir del texto que va antes del tabulador."""
    label = label.strip()
    if len(label) == 1 and (label in _BULLETS or 0xF000 <= ord(label) <= 0xF0FF):
        return ListMarker("bullet", _PRIVATE_BULLETS.get(label, "•" if 0xF000 <= ord(label) <= 0xF0FF else label))
    match = _NUMBER.match(label)
    if not match:
        return None
    prefix, body, suffix = match.groups()
    if prefix and suffix != ")":
        return None
    if body.isdigit():
        return ListMarker("decimal", label, int(body), prefix, suffix)
    letter = len(body) == 1
    expected_letter = (previous is not None and previous.kind in ("lowerLetter", "upperLetter")
                       and previous.number + 1 == ord(body.lower()) - 96)
    roman = _roman_value(body)
    if roman and (not letter or (not expected_letter and body.lower() in ("i", "v", "x") and
                                 (previous is None or previous.kind.endswith("Roman") or body.lower() == "i"))):
        return ListMarker("lowerRoman" if body.islower() else "upperRoman", label, roman, prefix, suffix)
    if letter:
        return ListMarker("lowerLetter" if body.islower() else "upperLetter", label, ord(body.lower()) - 96, prefix,
                          suffix)
    return None


# ---------- utilidades ----------
def _overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return min(a1, b1) - max(a0, b0)


def _inside(x: float, y: float, rect) -> bool:
    return rect[0] - 0.5 <= x <= rect[2] + 0.5 and rect[1] - 0.5 <= y <= rect[3] + 0.5


def _color(value) -> int:
    if value is None:
        return 0
    if isinstance(value, int):
        return value
    if len(value) == 1:
        value = (value[0],) * 3
    if len(value) == 4:  # CMYK
        c, m, y, k = value
        value = ((1 - c) * (1 - k), (1 - m) * (1 - k), (1 - y) * (1 - k))
    r, g, b = (max(0, min(255, round(v * 255))) for v in value[:3])
    return (r << 16) | (g << 8) | b


def _is_white(color: int) -> bool:
    return all(((color >> shift) & 255) > 245 for shift in (16, 8, 0))


# ---------- texto ----------
@dataclass
class _Span:
    run: Run
    x0: float
    y0: float
    x1: float
    y1: float
    baseline: float
    descent: float
    char_flags: int
    visible: bool


@dataclass
class _RawLine:
    spans: list[_Span]
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def chars(self) -> int:
        return sum(len(s.run.text.strip()) for s in self.spans)


def _text_right(span: _Span) -> float:
    """Borde derecho sin los espacios del final (MuPDF los incluye en la caja)."""
    text = span.run.text
    trailing = len(text) - len(text.rstrip())
    if not trailing:
        return span.x1
    width = (span.x1 - span.x0) / max(len(text), 1)
    return max(span.x0, span.x1 - trailing * width)


def _read_lines(textpage_dict: dict, links: list[tuple[pymupdf.Rect, str]],
                fonts: dict[str, str] | None = None, matrix: pymupdf.Matrix | None = None) -> list[_RawLine]:
    """Líneas de texto; `matrix` lleva sus coordenadas a las de la página tal como se ve."""
    lines: list[_RawLine] = []
    turn = pymupdf.Matrix(matrix.a, matrix.b, matrix.c, matrix.d, 0, 0) if matrix is not None else None
    scale = math.hypot(matrix.a, matrix.b) if matrix is not None else 1.0
    for block in textpage_dict.get("blocks", []):
        if block.get("type", 0) != 0:
            continue
        for line in block.get("lines", []):
            dx, dy = line.get("dir", (1, 0))
            if turn is not None:
                direction = pymupdf.Point(dx, dy) * turn
                dx, dy = direction.x / scale, direction.y / scale
            if abs(dy) > 0.05 or dx <= 0:
                continue  # texto girado: no cabe en un párrafo de Word
            spans = []
            for span in line.get("spans", []):
                text = span.get("text", "")
                if not text:
                    continue
                font = span.get("font", "")
                flags = span.get("flags", 0)
                char_flags = span.get("char_flags", 16)
                size = round(span.get("size", 10) * scale * 2) / 2 or 1.0
                x0, y0, x1, y1 = span["bbox"]
                origin = pymupdf.Point(span.get("origin", (x0, y1)))
                if matrix is not None:
                    x0, y0, x1, y1 = pymupdf.Rect(x0, y0, x1, y1) * matrix
                    origin = origin * matrix
                baseline = origin.y
                descent = abs(span.get("descender", -0.2)) * span.get("size", 10) * scale
                # Invisible: transparente o sin relleno ni trazo (la capa de texto de un escaneo con OCR).
                visible = span.get("alpha", 255) > 0 and ("char_flags" not in span or bool(char_flags & (16 | 32)))
                run = Run(
                    text=text.replace("­", "").replace("�", ""),
                    font=word_font(font, flags),
                    size=size,
                    bold=bool(flags & 16) or bool(char_flags & _SYNTHETIC_BOLD) or _bold_name(font),
                    italic=bool(flags & 2) or _italic_name(font),
                    color=_color(span.get("color", 0)),
                    script="super" if flags & 1 else "",
                )
                if not run.text:
                    continue
                if fonts is not None and run.font not in fonts:
                    fonts[run.font] = "modern" if flags & 8 else ("roman" if flags & 4 else "swiss")
                center = ((x0 + x1) / 2, (y0 + y1) / 2)
                for rect, uri in links:
                    if _inside(center[0], center[1], rect):
                        run.link = uri
                        break
                spans.append(_Span(run, x0, y0, x1, y1, baseline, descent, char_flags, visible))
            if spans:
                lines.append(_RawLine(spans, min(s.x0 for s in spans), min(s.y0 for s in spans),
                                      max(s.x1 for s in spans), max(s.y1 for s in spans)))
    return lines


# ---------- trazos ----------
@dataclass
class _Segment:
    x0: float
    x1: float
    y: float
    width: float
    color: int
    used: bool = False


def _drawing_parts(drawings: list[dict], page_rect: pymupdf.Rect):
    """Rayas horizontales, rayas verticales y rectángulos rellenos de los dibujos de la página."""
    horizontal: list[_Segment] = []
    vertical: list[tuple[float, float, float]] = []
    fills: list[tuple[pymupdf.Rect, int]] = []
    area = page_rect.width * page_rect.height
    for drawing in drawings:
        stroke = drawing.get("color")
        fill = drawing.get("fill")
        width = drawing.get("width") or 0.75
        items = drawing.get("items", [])
        if fill is not None and len(items) > 1 and any(item[0] != "re" for item in items):
            rect = pymupdf.Rect(drawing["rect"])
            color = _color(fill)
            if rect.width * rect.height < area * 0.9 and rect.height > 4 and not _is_white(color):
                fills.append((rect, color))
                continue  # su contorno no son filetes ni bordes de tabla
        for item in drawing.get("items", []):
            kind = item[0]
            if kind == "l":
                p, q = item[1], item[2]
                if abs(p.y - q.y) < 0.6 and abs(p.x - q.x) > 2 and stroke is not None:
                    horizontal.append(_Segment(min(p.x, q.x), max(p.x, q.x), (p.y + q.y) / 2, width, _color(stroke)))
                elif abs(p.x - q.x) < 0.6 and abs(p.y - q.y) > 2:
                    vertical.append(((p.x + q.x) / 2, min(p.y, q.y), max(p.y, q.y)))
            elif kind == "re":
                rect = pymupdf.Rect(item[1])
                if rect.height <= 2.5 and rect.width > 3 * max(rect.height, 0.3):
                    color = fill if fill is not None else stroke
                    if color is not None:
                        horizontal.append(_Segment(rect.x0, rect.x1, (rect.y0 + rect.y1) / 2, max(rect.height, width),
                                                   _color(color)))
                    continue
                if rect.width <= 2.5 and rect.height > 3 * max(rect.width, 0.3):
                    vertical.append(((rect.x0 + rect.x1) / 2, rect.y0, rect.y1))
                    continue
                if fill is not None and rect.width * rect.height < area * 0.9:
                    color = _color(fill)
                    if not _is_white(color):
                        fills.append((rect, color))
                if stroke is not None:
                    horizontal.append(_Segment(rect.x0, rect.x1, rect.y0, width, _color(stroke)))
                    horizontal.append(_Segment(rect.x0, rect.x1, rect.y1, width, _color(stroke)))
                    vertical.append((rect.x0, rect.y0, rect.y1))
                    vertical.append((rect.x1, rect.y0, rect.y1))
    return horizontal, vertical, fills


def _turn_drawings(drawings: list[dict], matrix: pymupdf.Matrix) -> list[dict]:
    """Los dibujos de una página girada, en las coordenadas de la página tal como se ve."""
    turned = []
    for drawing in drawings:
        items = []
        for item in drawing.get("items", []):
            if item[0] == "re":
                items.append(("re", pymupdf.Rect(item[1]) * matrix, *item[2:]))
            elif item[0] == "qu":
                items.append(("qu", pymupdf.Quad(item[1]) * matrix))
            else:
                items.append((item[0], *(pymupdf.Point(point) * matrix for point in item[1:])))
        turned.append({**drawing, "items": items, "rect": pymupdf.Rect(drawing["rect"]) * matrix})
    return turned


def _decorate(lines: list[_RawLine], segments: list[_Segment], fills: list[tuple[pymupdf.Rect, int]],
              tables: list[pymupdf.Rect]) -> None:
    """Subrayado, tachado y fondo de rotulador de cada trozo de texto, a partir de los trazos."""
    segments = sorted(segments, key=lambda seg: seg.y)
    heights = [seg.y for seg in segments]
    for line in lines:
        for span in line.spans:
            if not span.run.text.strip():
                continue
            size = span.run.size
            left, right = span.x0, _text_right(span)
            if right - left < 1:
                continue
            first = bisect.bisect_left(heights, span.baseline - 0.5 * size)
            last = bisect.bisect_right(heights, span.baseline + 0.35 * size)
            for segment in segments[first:last]:
                if segment.x0 > left + 2 or segment.x1 < right - 2:
                    continue
                if segment.x0 < line.x0 - size or segment.x1 > line.x1 + size:
                    continue  # más larga que el texto: borde de tabla o filete, no subrayado
                offset = segment.y - span.baseline
                if -0.5 <= offset:
                    span.run.underline = True
                    segment.used = True
                elif offset <= -0.15 * size:
                    span.run.strike = True
                    segment.used = True
            if span.char_flags & _STRIKEOUT:
                span.run.strike = True
            cx, cy = (left + right) / 2, (span.y0 + span.y1) / 2
            if any(_inside(cx, cy, table) for table in tables):
                continue  # el fondo de una celda ya sale en la tabla
            for rect, color in fills:
                if rect.height < 3 * size and rect.width < 40 * size and _inside(cx, cy, rect):
                    span.run.highlight = color
                    break


# ---------- imágenes ----------
def _render(page: pymupdf.Page, rect: pymupdf.Rect, dpi: int = FIGURE_DPI) -> bytes:
    longest = max(rect.width, rect.height, 1)
    dpi = min(dpi, int(4000 * 72 / longest))
    pix = page.get_pixmap(dpi=max(dpi, 36), clip=rect, alpha=False, annots=False)
    return pix.tobytes("png")


class _Textless:
    """Copia de la página sin texto, para dibujar una imagen girada o volteada sin lo que lleva escrito encima."""

    def __init__(self, page: pymupdf.Page):
        self.page = page
        self.doc: pymupdf.Document | None = None

    def render(self, rect: pymupdf.Rect, dpi: int) -> bytes:
        if self.doc is None:
            from .document import insert_pages

            self.doc = pymupdf.open()
            insert_pages(self.doc, self.page.parent, from_page=self.page.number, to_page=self.page.number,
                         annots=False, links=False)
            copy = self.doc[0]
            copy.add_redact_annot(copy.rect, fill=False)
            copy.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE, graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                                  text=pymupdf.PDF_REDACT_TEXT_REMOVE)
        return _render(self.doc[0], rect, dpi)

    def close(self) -> None:
        if self.doc is not None:
            self.doc.close()


def _image_data(page: pymupdf.Page, info: dict, rect: pymupdf.Rect, textless: _Textless) -> tuple[bytes, str]:
    doc = page.parent
    xref = info.get("xref", 0)
    a, b, c, d = info["transform"][:4]
    upright = abs(b) < 1e-3 and abs(c) < 1e-3 and a > 0 and d > 0
    whole = abs(rect.width - abs(a)) < 1 and abs(rect.height - abs(d)) < 1
    if xref and upright and whole:
        try:
            extracted = doc.extract_image(xref)
        except Exception:
            extracted = None
        if extracted and not extracted.get("smask") and extracted.get("ext") in ("png", "jpeg", "jpg") \
                and extracted.get("colorspace", 3) in (1, 3):
            return extracted["image"], "jpeg" if extracted["ext"] in ("jpeg", "jpg") else "png"
        try:
            pix = pymupdf.Pixmap(doc, xref)
            if pix.colorspace is not None and pix.colorspace.n > 3:
                pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
            smask = extracted.get("smask") if extracted else 0
            if smask:
                pix = pymupdf.Pixmap(pix, pymupdf.Pixmap(doc, smask))
            if not pix.alpha and extracted and extracted.get("ext") in ("jpeg", "jpg", "jpx"):
                return pix.tobytes("jpeg", jpg_quality=90), "jpeg"
            return pix.tobytes("png"), "png"
        except Exception:
            pass
    # Girada, volteada, recortada o sin objeto propio: se dibuja su zona, sin el texto de encima.
    native = info.get("width", 0) * 72 / max(rect.width, 1)
    return textless.render(rect, int(min(300, max(96, native)))), "png"


# ---------- tablas ----------
def _grid(values: list[float], tolerance: float = 2.0) -> list[float]:
    result: list[float] = []
    for value in sorted(values):
        if not result or value - result[-1] > tolerance:
            result.append(value)
    return result


def _nearest(grid: list[float], value: float) -> int:
    return min(range(len(grid)), key=lambda i: abs(grid[i] - value))


def _tables(page: pymupdf.Page, vertical: list[tuple[float, float, float]],
            horizontal: list[_Segment], fills: list[tuple[pymupdf.Rect, int]]) -> list[Table]:
    pymupdf.no_recommend_layout()
    try:
        found = page.find_tables().tables
    except Exception:
        return []
    tables = []
    for item in found:
        boxes = [pymupdf.Rect(cell) for cell in item.cells if cell is not None]
        if len(boxes) < 4:
            continue
        cols = _grid([b.x0 for b in boxes] + [b.x1 for b in boxes])
        rows = _grid([b.y0 for b in boxes] + [b.y1 for b in boxes])
        if len(cols) < 3 or len(rows) < 3:
            continue  # una sola fila o columna: un recuadro con texto, no una tabla
        cells = []
        for box in boxes:
            c0, c1 = _nearest(cols, box.x0), _nearest(cols, box.x1)
            r0, r1 = _nearest(rows, box.y0), _nearest(rows, box.y1)
            if c1 <= c0 or r1 <= r0:
                continue
            cell = Cell(r0, c0, r1 - r0, c1 - c0, box.x0, box.y0, box.x1, box.y1)
            for rect, color in fills:
                if (rect & box).get_area() >= 0.8 * box.get_area():
                    cell.fill = color
            cells.append(cell)
        bbox = pymupdf.Rect(item.bbox)
        crossing = [v[0] for v in vertical if _overlap(v[1], v[2], bbox.y0, bbox.y1) > 2 and
                    bbox.x0 - 2 <= v[0] <= bbox.x1 + 2]
        if any(bbox.x0 + 2 < x < bbox.x1 - 2 for x in crossing):
            borders = "all"
        elif crossing:
            borders = "box"
        else:
            borders = "horizontal"
        table = Table(bbox.x0, bbox.y0, bbox.x1, bbox.y1, cols, rows, cells, borders)
        edges = [s for s in horizontal if _overlap(s.x0, s.x1, bbox.x0, bbox.x1) > 2 and bbox.y0 - 2 <= s.y <= bbox.y1 + 2]
        if edges:
            table.border_color = statistics.mode(s.color for s in edges)
            table.border_width = statistics.median(s.width for s in edges)
            for segment in edges:
                segment.used = True
        tables.append(table)
    return tables


# ---------- figuras dibujadas ----------
def _figures(page: pymupdf.Page, drawings: list[dict], lines: list[_RawLine],
             tables: list[Table]) -> list[pymupdf.Rect]:
    """Zonas con dibujos (gráficos, esquemas) que se pasan a Word como imagen."""
    if not drawings or len(drawings) > 20000:
        return []
    try:
        clusters = page.cluster_drawings(drawings=drawings)
    except Exception:
        return []
    page_area = page.rect.width * page.rect.height
    figures = []
    for cluster in clusters:
        rect = pymupdf.Rect(cluster)
        if rect.width < 24 or rect.height < 24 or rect.get_area() > 0.85 * page_area:
            continue
        if any((rect & pymupdf.Rect(t.x0, t.y0, t.x1, t.y1)).get_area() > 0.3 * rect.get_area() for t in tables):
            continue
        items = [item for d in drawings if rect.contains(d["rect"]) for item in d.get("items", [])]
        shaped = sum(1 for item in items if item[0] in ("c", "qu") or (
            item[0] == "l" and abs(item[1].x - item[2].x) > 0.6 and abs(item[1].y - item[2].y) > 0.6))
        texts = [line for line in lines if rect.contains(pymupdf.Rect(line.x0, line.y0, line.x1, line.y1))]
        if texts:
            # Un recuadro con texto dentro no es un dibujo: el texto debe seguir siendo texto. Un gráfico sí
            # lleva texto (rótulos, ejes), pero corto y entre muchos trazos.
            if len(items) < 10 or any(line.chars > 40 for line in texts) or sum(ln.chars for ln in texts) > 200:
                continue
        elif len(items) < 2 or (not shaped and len(items) < 4):
            continue  # una raya o un rectángulo suelto: no es un dibujo
        figures.append(rect)
    return figures


# ---------- columnas ----------
@dataclass
class _Box:
    x0: float
    y0: float
    x1: float
    y1: float
    kind: str
    """«line», «picture», «table» o «rule»."""
    obj: object
    chars: int = 0


MIN_GUTTER = 9.0


def _gaps(boxes: list[_Box]) -> list[tuple[float, float]]:
    """Huecos libres en horizontal entre las cajas (con algo a los dos lados)."""
    spans = sorted((b.x0, b.x1) for b in boxes)
    gaps = []
    cursor = None
    for a, b in spans:
        if cursor is not None and a > cursor:
            gaps.append((cursor, a))
        cursor = b if cursor is None else max(cursor, b)
    return gaps


def _intersect(first: list[tuple[float, float]], second: list[tuple[float, float]]) -> list[tuple[float, float]]:
    result = []
    for a0, a1 in first:
        for b0, b1 in second:
            lo, hi = max(a0, b0), min(a1, b1)
            if hi - lo >= MIN_GUTTER:
                result.append((lo, hi))
    return result


def _row_gaps(boxes: list[_Box], left: float, right: float) -> list[tuple[float, float]]:
    """Como _gaps, pero los extremos (a la izquierda del primero y a la derecha del último) también cuentan."""
    spans = sorted((b.x0, b.x1) for b in boxes)
    gaps = []
    cursor = left
    for a, b in spans:
        if a > cursor:
            gaps.append((cursor, a))
        cursor = max(cursor, b)
    if right > cursor:
        gaps.append((cursor, right))
    return gaps


def _valid_columns(groups: list[list[_Box]], width: float) -> bool:
    for group in groups:
        if not group:
            return False
        side = max(b.x1 for b in group) - min(b.x0 for b in group)
        if side < max(0.18 * width, 50):
            return False
        lines = [b for b in group if b.kind == "line"]
        if len(lines) == len(group):
            if len(lines) < 3 or sum(b.chars for b in lines) / len(lines) < 12:
                return False
    return True


def _columns(boxes: list[_Box], left: float, right: float) -> list[tuple[list[list[_Box]], float, float]]:
    """Agrupa las cajas en franjas; cada franja, con sus columnas. Devuelve [(columnas, y0, y1)]."""
    if not boxes:
        return []
    ordered = sorted(boxes, key=lambda b: (b.y0, b.x0))
    rows: list[list[_Box]] = []
    bottom = None
    for box in ordered:
        if rows and box.y0 < bottom - 0.5:
            rows[-1].append(box)
            bottom = max(bottom, box.y1)
        else:
            rows.append([box])
            bottom = box.y1
    width = right - left
    bands: list[tuple[list[list[_Box]], float, float]] = []

    def add_single(group: list[_Box]) -> None:
        y0, y1 = min(b.y0 for b in group), max(b.y1 for b in group)
        if bands and len(bands[-1][0]) == 1:
            columns, b0, b1 = bands[-1]
            bands[-1] = ([columns[0] + group], b0, max(b1, y1))
        else:
            bands.append(([group], y0, y1))

    index = 0
    while index < len(rows):
        common = _row_gaps(rows[index], left, right)
        end = index + 1
        while end < len(rows):
            merged = _intersect(common, _row_gaps(rows[end], left, right))
            interior = [g for g in merged if g[0] > left + 1 and g[1] < right - 1]
            if not interior:
                break
            common = merged
            end += 1
        group = [b for row in rows[index:end] for b in row]
        gutters = [g for g in _intersect(common, _gaps(group))
                   if g[0] > min(b.x0 for b in group) and g[1] < max(b.x1 for b in group)]
        parts = None
        if gutters:
            edges = [left] + [x for g in gutters for x in g] + [right]
            parts = [[b for b in group if b.x0 >= edges[2 * k] - 0.5 and b.x1 <= edges[2 * k + 1] + 0.5]
                     for k in range(len(gutters) + 1)]
            if sum(len(p) for p in parts) != len(group) or not _valid_columns(parts, width):
                parts = None
        if parts:
            bands.append((parts, min(b.y0 for b in group), max(b.y1 for b in group)))
        else:
            add_single(group)
        index = end
    return bands


# ---------- líneas y párrafos ----------
def _visual_lines(raw: list[_RawLine]) -> list[TextLine]:
    """Une los trozos que comparten renglón (una viñeta y su texto, columnas de un formulario...)."""
    groups: list[list[_RawLine]] = []
    for line in sorted(raw, key=lambda r: ((r.y0 + r.y1) / 2, r.x0)):
        target = None
        for group in groups[-3:]:
            gy0 = min(r.y0 for r in group)
            gy1 = max(r.y1 for r in group)
            height = min(line.y1 - line.y0, gy1 - gy0)
            if _overlap(line.y0, line.y1, gy0, gy1) >= 0.5 * height and \
                    all(_overlap(line.x0, line.x1, r.x0, r.x1) < 1 for r in group):
                target = group
        if target is None:
            groups.append([line])
        else:
            target.append(line)
    result = []
    for group in groups:
        spans = sorted((s for r in group for s in r.spans), key=lambda s: s.x0)
        main = max(spans, key=lambda s: (len(s.run.text.strip()), s.run.size))
        size = main.run.size
        segments: list[Segment] = []
        previous = None
        for span in spans:
            run = Run(**{**span.run.__dict__})
            if previous is not None:
                gap = span.x0 - _text_right(previous)
                # Tras una viñeta o un número de lista basta un hueco menor para que sea un tabulador.
                label = len(segments) == 1 and len(segments[0].text.strip()) <= 6 and \
                    _list_marker(segments[0].text, None) is not None
                if gap >= (max(0.45 * size, 4) if label else max(1.2 * size, 9)):
                    segments.append(Segment(span.x0, _text_right(span), [run]))
                    previous = span
                    continue
                last = segments[-1].runs[-1]
                if gap > 0.15 * size and not last.text.endswith((" ", "\t")) and not run.text.startswith(" "):
                    last.text += " "
            if span.baseline < main.baseline - 0.15 * size and span.run.size < size - 0.4 and not run.script:
                run.script = "super"
            elif span.baseline > main.baseline + 0.12 * size and span.run.size < size - 0.4:
                run.script = "sub"
            if segments and previous is not None:
                segments[-1].runs.append(run)
                segments[-1].x1 = max(segments[-1].x1, _text_right(span))
            else:
                segments.append(Segment(span.x0, _text_right(span), [run]))
            previous = span
        for segment in segments:
            if segment.runs:
                segment.runs[0].text = segment.runs[0].text.lstrip(" ")
                segment.runs[-1].text = segment.runs[-1].text.rstrip(" ")
            segment.runs = _merge_runs([r for r in segment.runs if r.text])
        segments = [s for s in segments if s.runs]
        if not segments:
            continue
        result.append(TextLine(
            x0=segments[0].x0, y0=min(s.y0 for s in spans), x1=segments[-1].x1, y1=max(s.y1 for s in spans),
            baseline=main.baseline, size=size, descent=main.descent, segments=segments))
    return result


def _merge_runs(runs: list[Run]) -> list[Run]:
    merged: list[Run] = []
    for run in runs:
        if merged and merged[-1].same_format(run):
            merged[-1].text += run.text
        elif merged and not run.text.strip() and not run.underline and not run.strike and not run.highlight:
            merged[-1].text += run.text  # un espacio suelto toma el formato de lo anterior
        else:
            merged.append(run)
    return merged


def _first_word_width(line: TextLine) -> float:
    text = line.segments[0].text
    word = text.split(" ", 1)[0]
    width = line.segments[0].x1 - line.segments[0].x0
    return width * len(word) / max(len(text), 1)


def _starts_list(line: TextLine, previous: ListMarker | None) -> ListMarker | None:
    first = line.segments[0]
    label = first.text.strip()
    if len(line.segments) > 1 and len(label) <= 6:
        marker = _list_marker(label, previous)
        if marker is not None:
            marker.x = first.x0
            marker.run = first.runs[0]
            return marker
    # Viñeta seguida de un espacio normal, en el mismo trozo.
    if label[:1] and (label[0] in _BULLETS or 0xF000 <= ord(label[0]) <= 0xF0FF) and label[1:2] == " " \
            and label[0] not in "-*":
        marker = _list_marker(label[0], previous)
        if marker is not None:
            marker.x = first.x0
            marker.run = first.runs[0]
            return marker
    return None


def _strip_marker(line: TextLine) -> TextLine:
    """La línea sin la viñeta o el número (Word los pone solo)."""
    segments = line.segments
    if len(segments) > 1 and len(segments[0].text.strip()) <= 6:
        rest = segments[1:]
    else:
        first = segments[0]
        runs = [Run(**{**r.__dict__}) for r in first.runs]
        runs[0].text = runs[0].text.strip()[1:].lstrip()
        if not runs[0].text:
            runs = runs[1:]
        if runs:
            runs[0].text = runs[0].text.lstrip()
        width = first.x1 - first.x0
        shift = width * 2 / max(len(first.text), 1)
        rest = [Segment(first.x0 + shift, first.x1, runs)] + segments[1:]
    return TextLine(rest[0].x0, line.y0, rest[-1].x1, line.y1, line.baseline, line.size, line.descent, rest)


def _same_style(a: TextLine, b: TextLine) -> bool:
    bold_a = all(r.bold for r in a.runs if r.text.strip())
    bold_b = all(r.bold for r in b.runs if r.text.strip())
    return abs(a.size - b.size) < 0.8 and bold_a == bold_b


def _paragraphs(lines: list[TextLine], left: float, right: float) -> list[Paragraph]:
    """Agrupa las líneas de una columna en párrafos."""
    if not lines:
        return []
    long_lines = [ln for ln in lines if len(ln.text) >= 20]
    if len(long_lines) >= 4:
        text_left = statistics.quantiles([ln.x0 for ln in long_lines], n=20)[0]
        text_right = statistics.quantiles([ln.x1 for ln in long_lines], n=20)[-1]
    elif long_lines:
        text_left, text_right = min(ln.x0 for ln in long_lines), max(ln.x1 for ln in long_lines)
    else:
        text_left, text_right = left, right
    lines = [_untab(line, text_right) for line in lines]
    paragraphs: list[Paragraph] = []
    current: list[TextLine] = []
    marker: ListMarker | None = None
    last_marker: ListMarker | None = None

    def close() -> None:
        nonlocal current, marker
        if current:
            paragraphs.append(Paragraph(current, marker=marker))
        current, marker = [], None

    for line in lines:
        new_marker = _starts_list(line, last_marker)
        if current:
            previous = current[-1]
            gap = line.y0 - previous.y1
            pitch = line.baseline - previous.baseline
            tabular = len(line.segments) > 1 or len(previous.segments) > 1
            established = current[1].baseline - current[0].baseline if len(current) > 1 else None
            body_left = current[1].x0 if len(current) > 1 else previous.x0
            hyphen = previous.text.endswith("-") and line.text[:1].islower()
            # La primera palabra de la línea siguiente cabía de sobra en esta: la línea acabó a propósito.
            fits = previous.x1 + 1.3 * _first_word_width(line) + 0.6 * line.size < max(text_right, previous.x1) - 1
            new = (
                new_marker is not None
                or tabular
                or not _same_style(previous, line)
                or pitch <= 0
                or (established is not None and abs(pitch - established) > 0.25 * line.size)
                or (established is None and gap > 0.6 * line.size)
                or (fits and not hyphen)
                or (len(current) > 1 and abs(line.x0 - body_left) > 0.8 * line.size)
                or (len(current) == 1 and line.x0 > previous.x0 + 0.8 * line.size and marker is None)
            )
            if not new:
                current.append(line)
                continue
            close()
        if new_marker is not None:
            last_marker = new_marker
            marker = new_marker
            current = [_strip_marker(line)]
        else:
            if last_marker is not None and line.x0 <= last_marker.x + 1:
                last_marker = None  # un párrafo normal a la altura de las viñetas cierra la lista
            current = [line]
    close()
    for paragraph in paragraphs:
        _shape(paragraph, left, right, text_left, text_right)
    # Con dos líneas no se sabe si es texto justificado: se mira cómo están los párrafos más largos.
    longer = [p.align for p in paragraphs if len(p.lines) > 2]
    if longer.count("justify") * 2 <= len(longer):
        for paragraph in paragraphs:
            if paragraph.align == "justify" and len(paragraph.lines) == 2:
                paragraph.align = "left"
    return paragraphs


def _untab(line: TextLine, text_right: float) -> TextLine:
    """Una línea de un párrafo justificado que MuPDF partió por un espacio ancho vuelve a ser una sola."""
    segments = line.segments
    if len(segments) < 2 or len(line.text) < 30 or abs(line.x1 - text_right) > 4:
        return line
    if len(segments[0].text.strip()) <= 6 and _list_marker(segments[0].text, None) is not None:
        return line
    if any(b.x0 - a.x1 >= 3 * line.size for a, b in zip(segments, segments[1:])):
        return line
    runs: list[Run] = []
    for segment in segments:
        if runs and not runs[-1].text.endswith(" "):
            runs[-1].text += " "
        runs.extend(segment.runs)
    return TextLine(line.x0, line.y0, line.x1, line.y1, line.baseline, line.size, line.descent,
                    [Segment(line.x0, line.x1, _merge_runs(runs))])


def _shape(paragraph: Paragraph, left: float, right: float, block_left: float, block_right: float) -> None:
    """Alineación, sangrías, interlineado y tabuladores de un párrafo."""
    lines = paragraph.lines
    width = max(right - left, 1)
    paragraph.first = lines[0].x0
    paragraph.left = min(line.x0 for line in lines[1:]) if len(lines) > 1 else lines[0].x0
    paragraph.right = max(line.x1 for line in lines)
    if len(lines) > 1:
        paragraph.pitch = statistics.median(b.baseline - a.baseline for a, b in zip(lines, lines[1:]))
        body = lines[:-1]
        lefts = [line.x0 for line in lines[1:]]
        rights = [line.x1 for line in body]
        centers = [(line.x0 + line.x1) / 2 for line in lines]
        left_aligned = max(lefts) - min(lefts) < 2.5
        right_aligned = max(rights) - min(rights) < 2.5
        if left_aligned and right_aligned and paragraph.right - rights[0] < 3 and \
                (len(lines) > 2 or rights[0] > right - 0.05 * width) and lines[-1].x1 < max(rights) + 1:
            paragraph.align = "justify"
        elif max(centers) - min(centers) < 3 and max(lefts + [lines[0].x0]) - min(lefts + [lines[0].x0]) > 4:
            paragraph.align = "center"
        elif max(line.x1 for line in lines) - min(line.x1 for line in lines) < 2.5 and \
                max(line.x0 for line in lines) - min(line.x0 for line in lines) > 4:
            paragraph.align = "right"
    else:
        line = lines[0]
        center = (line.x0 + line.x1) / 2
        if len(line.segments) == 1:
            tolerance = max(3, 0.015 * width)
            # Centrada en la columna o en el bloque de texto (los títulos de un texto con sangría).
            in_column = abs(center - (left + right) / 2) < tolerance and line.x0 - left > 0.06 * width
            in_block = block_right - block_left > 0.5 * width and line.x0 - block_left > 0.06 * width and \
                abs(center - (block_left + block_right) / 2) < tolerance and line.x1 < block_right - 2
            if in_column or in_block:
                paragraph.align = "center"
            elif right - line.x1 < 3 and line.x0 - left > 0.25 * width:
                paragraph.align = "right"
    # Tabuladores: cada trozo después del primero.
    for line in lines[:1]:
        for segment in line.segments[1:]:
            if segment is line.segments[-1] and right - segment.x1 < 4 and segment.x1 - segment.x0 < 0.4 * width:
                paragraph.tabs.append(("right", segment.x1))
            else:
                paragraph.tabs.append(("left", segment.x0))


# ---------- página ----------
def _visible_ratio(lines: list[_RawLine]) -> float:
    total = sum(len(s.run.text.strip()) for line in lines for s in line.spans)
    visible = sum(len(s.run.text.strip()) for line in lines for s in line.spans if s.visible)
    return visible / total if total else 1.0


def analyze_page(page: pymupdf.Page, ocr_page: pymupdf.Page | None = None) -> PageLayout:
    """Maquetación de `page` tal como se ve (ver `prepare_page`). `ocr_page`: la página que ha hecho el OCR a partir
    de la imagen de esta, con el texto reconocido."""
    rect = page.rect
    layout = PageLayout(rect.width, rect.height)
    # El texto, los dibujos y las imágenes llegan sin el giro de la página; las tablas, los enlaces y los recortes
    # ya van como se ve.
    turn = page.rotation_matrix if page.rotation else None
    links = [(pymupdf.Rect(link["from"]), link["uri"]) for link in page.get_links()
             if link.get("kind") == pymupdf.LINK_URI and link.get("uri")]
    if ocr_page is not None:
        text = ocr_page.get_text("dict", flags=TEXT_FLAGS)
        scale = rect.width / ocr_page.rect.width if ocr_page.rect.width else 1.0
        matrix = pymupdf.Matrix(scale, scale) if abs(scale - 1) > 1e-3 else None
    else:
        text = page.get_text("dict", flags=TEXT_FLAGS)
        matrix = turn
    raw = _read_lines(text, links, layout.fonts, matrix)
    raw = [line for line in raw if any(s.run.text.strip() for s in line.spans)]
    invisible = raw and _visible_ratio(raw) < 0.2
    layout.ocr = bool(ocr_page is not None or invisible)
    if layout.ocr:
        _normalize_ocr(raw)
    try:
        drawings = page.get_drawings()
    except Exception:
        drawings = []
    if turn is not None:
        drawings = _turn_drawings(drawings, turn)
    try:
        images = page.get_image_info(xrefs=True)
    except Exception:
        images = []  # una imagen dañada o desmesurada (MuPDF se niega a leerla): la página sale sin sus imágenes
    if turn is not None:
        images = [{**info, "bbox": pymupdf.Rect(info["bbox"]) * turn,
                   "transform": tuple(pymupdf.Matrix(info["transform"]) * turn)} for info in images]
    horizontal, vertical, fills = _drawing_parts(drawings, rect)
    tables = _tables(page, vertical, horizontal, fills)
    figures = _figures(page, drawings, raw, tables)
    if layout.ocr and any(pymupdf.Rect(info["bbox"]).get_area() >= SCAN_COVER * rect.width * rect.height
                          for info in images):
        figures += _scan_regions(page, raw)
    _decorate(raw, [s for s in horizontal if not s.used], fills,
              [pymupdf.Rect(t.x0, t.y0, t.x1, t.y1) for t in tables])

    # Imágenes.
    textless = _Textless(page)
    pictures: list[Picture] = []
    page_area = rect.width * rect.height
    for info in images:
        box = pymupdf.Rect(info["bbox"]) & rect
        if box.is_empty or box.width < 4 or box.height < 4:
            continue
        if any(f.contains(box) for f in figures):
            continue
        if box.get_area() >= SCAN_COVER * page_area and (layout.ocr or not raw):
            if raw:
                continue  # el escaneo bajo el texto reconocido: basta con el texto
            layout.scanned = True
        try:
            data, ext = _image_data(page, info, box, textless)
        except Exception:
            continue
        pictures.append(Picture(box.x0, box.y0, box.x1, box.y1, data, ext))
    textless.close()
    for figure in figures:
        try:
            pictures.append(Picture(figure.x0, figure.y0, figure.x1, figure.y1, _render(page, figure), "png"))
        except Exception:
            continue

    # Texto de las tablas y de las figuras.
    table_rects = [pymupdf.Rect(t.x0, t.y0, t.x1, t.y1) for t in tables]
    flow: list[_RawLine] = []
    cell_lines: dict[int, list[_RawLine]] = {}
    for line in raw:
        cx, cy = (line.x0 + line.x1) / 2, (line.y0 + line.y1) / 2
        if any(_inside(cx, cy, f) for f in figures):
            continue
        owner = next((i for i, r in enumerate(table_rects) if _inside(cx, cy, r)), None)
        if owner is None:
            flow.append(line)
        else:
            cell_lines.setdefault(owner, []).append(line)
    # Imágenes dentro de una tabla (un logotipo en una celda) o con texto encima (un fondo).
    loose: list[Picture] = []
    cell_pictures: dict[int, list[Picture]] = {}
    for picture in pictures:
        cx, cy = (picture.x0 + picture.x1) / 2, (picture.y0 + picture.y1) / 2
        owner = next((i for i, r in enumerate(table_rects) if _inside(cx, cy, r)), None)
        if owner is not None and _contains(table_rects[owner], picture):
            cell_pictures.setdefault(owner, []).append(picture)
            continue
        if any(_inside((ln.x0 + ln.x1) / 2, (ln.y0 + ln.y1) / 2, (picture.x0, picture.y0, picture.x1, picture.y1))
               for ln in flow):
            picture.behind = True
            layout.behind.append(picture)
            continue
        loose.append(picture)
    for index, table in enumerate(tables):
        _fill_cells(table, cell_lines.get(index, []), cell_pictures.get(index, []))

    rules = [Rule(s.x0, s.x1, s.y, s.width, s.color) for s in horizontal
             if not s.used and s.x1 - s.x0 >= 36 and not any(_inside(s.x0, s.y, f) for f in figures)
             and not any(_inside((s.x0 + s.x1) / 2, s.y, r) for r in table_rects)]
    rules = _dedupe_rules(rules)

    boxes = [_Box(line.x0, line.y0, line.x1, line.y1, "line", line, line.chars) for line in flow]
    boxes += [_Box(p.x0, p.y0, p.x1, p.y1, "picture", p) for p in loose]
    boxes += [_Box(t.x0, t.y0, t.x1, t.y1, "table", t) for t in tables]
    boxes += [_Box(r.x0, r.y - r.width / 2, r.x1, r.y + r.width / 2, "rule", r) for r in rules]
    if not boxes:
        return layout
    layout.left = max(0.0, min(b.x0 for b in boxes))
    layout.right = min(rect.width, max(b.x1 for b in boxes))
    layout.top = max(0.0, min(b.y0 for b in boxes))
    layout.bottom = min(rect.height, max(b.y1 for b in boxes))
    for groups, y0, y1 in _columns(boxes, layout.left, layout.right):
        # Cada columna llega hasta cerca de la mitad del canal: si en Word la letra es algo más ancha, cabe.
        edges = [layout.left]
        for a, b in zip(groups, groups[1:]):
            end, start = max(x.x1 for x in a), min(x.x0 for x in b)
            spare = (start - end) - min(start - end, max(MIN_GUTTER, 0.4 * (start - end)))
            edges += [end + spare / 2, start - spare / 2]
        edges.append(layout.right)
        columns = []
        for k, group in enumerate(groups):
            x0, x1 = edges[2 * k], edges[2 * k + 1]
            columns.append(Column(x0, x1, _column_items(group, x0, x1)))
        layout.bands.append(Band(y0, y1, columns))
    _shade(layout, fills)
    _frames(layout)
    if max(layout.width, layout.height) > MAX_PAGE:
        _scale(layout, MAX_PAGE / max(layout.width, layout.height), set())
    return layout


_GEOMETRY = {"x0", "y0", "x1", "y1", "baseline", "size", "descent", "left", "first", "right", "pitch", "x", "y",
             "width", "height", "top", "bottom", "padding", "border_width", "top_gap"}


def _scale(item, factor: float, seen: set[int]) -> None:
    """Reduce una página entera (medidas, letras e imágenes) en la misma proporción."""
    if id(item) in seen:
        return
    seen.add(id(item))
    for spec in dataclasses.fields(item):
        value = getattr(item, spec.name)
        if spec.name in _GEOMETRY and isinstance(value, float | int) and not isinstance(value, bool):
            setattr(item, spec.name, value * factor)
        elif spec.name in ("cols", "rows") and isinstance(value, list):
            setattr(item, spec.name, [v * factor for v in value])
        elif spec.name == "tabs":
            setattr(item, spec.name, [(kind, x * factor) for kind, x in value])
        elif dataclasses.is_dataclass(value):
            _scale(value, factor, seen)
        elif isinstance(value, list):
            for element in value:
                if dataclasses.is_dataclass(element):
                    _scale(element, factor, seen)


def pictures(layout: PageLayout):
    """Todas las imágenes de la página: de fondo, en el texto y en las celdas de las tablas."""
    yield from layout.behind
    for band in layout.bands:
        for column in band.columns:
            for item in column.items:
                if isinstance(item, Picture):
                    yield item
                elif isinstance(item, Table):
                    for cell in item.cells:
                        yield from (p for p in cell.paragraphs if isinstance(p, Picture))


def _running(item: Item, size: float) -> bool:
    """Encabezado o pie posible: corto y no más grande que el texto normal (un título no lo es)."""
    return isinstance(item, Paragraph) and item.marker is None and len(item.lines) <= 2 and \
        len(item.text) <= 150 and item.size <= size + 0.5


def _frames(layout: PageLayout) -> None:
    """Encabezado y pie de página (títulos repetidos, número de página): marcos fijos, fuera del flujo.

    Así no ocupan sitio en el texto: si en Word el texto ocupa algo más, no empujan nada a otra página.
    """
    height = layout.height
    sizes = sorted(line.size for paragraph in layout.paragraphs(cells=False) for line in paragraph.lines)
    size = sizes[len(sizes) // 2] if sizes else 0.0
    first = layout.bands[0].columns
    if len(first) == 1:
        items = first[0].items
        count = 0
        while count < min(3, len(items) - 1) and _running(items[count], size) and items[count].y1 < 0.12 * height:
            count += 1
        if count and _top(items[count]) - items[count - 1].y1 >= 10:
            for item in items[:count]:
                item.frame = True
    last = layout.bands[-1].columns
    if len(last) == 1:
        items = last[0].items
        count = 0
        while count < min(3, len(items) - 1) and _running(items[-1 - count], size) and \
                items[-1 - count].y0 > 0.88 * height:
            count += 1
        # items[-count] es el primero del pie; items[-1 - count], lo último del texto.
        if count and items[-count].y0 - _bottom(items[-1 - count]) >= 10:
            for item in items[len(items) - count:]:
                item.frame = True
    body = [item for band in layout.bands for column in band.columns for item in column.items
            if not getattr(item, "frame", False)]
    if body:
        layout.top = max(0.0, min(_top(item) for item in body))
        layout.bottom = min(height, max(_bottom(item) for item in body))


def _top(item: Item) -> float:
    return item.y - item.width / 2 if isinstance(item, Rule) else item.y0


def _bottom(item: Item) -> float:
    return item.y + item.width / 2 if isinstance(item, Rule) else item.y1


def _shade(layout: PageLayout, fills: list[tuple[pymupdf.Rect, int]]) -> None:
    """Los párrafos dentro de un recuadro de color llevan ese fondo (si no, un texto blanco no se vería)."""
    shades: dict[tuple, Shade] = {}
    for paragraph in layout.paragraphs(cells=False):
        best = None
        for rect, color in fills:
            if rect.x0 - 1 <= paragraph.x0 and paragraph.x1 <= rect.x1 + 1 and rect.y0 - 1 <= paragraph.y0 and \
                    paragraph.y1 <= rect.y1 + 1 and (best is None or rect.get_area() < best[0].get_area()):
                best = (rect, color)
        if best is not None:
            rect, color = best
            key = (round(rect.x0), round(rect.y0), round(rect.x1), round(rect.y1), color)
            paragraph.shade = shades.setdefault(key, Shade(rect.x0, rect.y0, rect.x1, rect.y1, color))


def _contains(rect: pymupdf.Rect, picture: Picture) -> bool:
    return rect.x0 - 1 <= picture.x0 and picture.x1 <= rect.x1 + 1 and rect.y0 - 1 <= picture.y0 and \
        picture.y1 <= rect.y1 + 1


def _dedupe_rules(rules: list[Rule]) -> list[Rule]:
    result: list[Rule] = []
    for rule in sorted(rules, key=lambda r: (r.y, r.x0)):
        if result and abs(result[-1].y - rule.y) < 1.5 and _overlap(result[-1].x0, result[-1].x1, rule.x0, rule.x1) > 0:
            result[-1].x0 = min(result[-1].x0, rule.x0)
            result[-1].x1 = max(result[-1].x1, rule.x1)
            continue
        result.append(rule)
    return result


_OCR_BULLETS = set("eo°©«»*•·")


def _normalize_ocr(raw: list[_RawLine]) -> None:
    """Arregla lo típico del OCR: cada palabra con un tamaño algo distinto y las viñetas leídas como letras."""
    sizes = {}
    for line in raw:
        values = [s.run.size for s in line.spans if s.run.text.strip()]
        if values:
            sizes[id(line)] = statistics.median(values)
    if not sizes:
        return
    weights = sorted((sizes[id(line)], line.chars) for line in raw if id(line) in sizes)
    half, total, body = sum(w for _, w in weights) / 2, 0, weights[-1][0]
    for size, weight in weights:
        total += weight
        if total >= half:
            body = size
            break
    for line in raw:
        if id(line) not in sizes:
            continue
        size = sizes[id(line)]
        size = body if abs(size - body) < 0.35 * body else size  # el tamaño del texto normal, igual en todo
        size = round(size * 2) / 2
        text = "".join(s.run.text for s in line.spans).strip()
        for span in line.spans:
            span.run.size = size
            span.run.font = SANS_FALLBACK
            span.run.bold = span.run.italic = False
            if text in _OCR_BULLETS and line.x1 - line.x0 < size:
                span.run.text = "•" if span.run.text.strip() else span.run.text


def _scan_regions(page: pymupdf.Page, lines: list[_RawLine]) -> list[pymupdf.Rect]:
    """Zonas de un escaneo con tinta pero sin texto reconocido: fotos, gráficos y lo que el OCR no ha sabido leer.

    Se pasan a Word como imagen en su sitio, para que no se pierda nada.
    """
    cell, reach = 6, 3  # celdas de 6 puntos; se unen las que están a menos de 3 celdas
    pix = page.get_pixmap(colorspace=pymupdf.csGRAY, alpha=False, annots=False)  # un píxel por punto
    width, height, stride = pix.width, pix.height, pix.stride
    samples = pix.samples
    histogram = [0] * 256
    for value in samples[::97]:
        histogram[value] += 1
    paper = max(range(256), key=histogram.__getitem__)
    table = bytes(1 if value < paper - 40 else 0 for value in range(256))
    ink = bytearray(b"".join(samples[y * stride:y * stride + width] for y in range(height)).translate(table))
    for line in lines:  # lo que ya es texto reconocido no cuenta
        x0, x1 = max(0, int(line.x0 - 2)), min(width, int(line.x1 + 3))
        if x1 <= x0:
            continue
        for y in range(max(0, int(line.y0 - 2)), min(height, int(line.y1 + 3))):
            ink[y * width + x0:y * width + x1] = bytes(x1 - x0)
    cols, rows = (width + cell - 1) // cell, (height + cell - 1) // cell
    marked = set()
    for cy in range(rows):
        for cx in range(cols):
            x0 = cx * cell
            count = sum(ink[y * width + x0:y * width + min(width, x0 + cell)].count(1)
                        for y in range(cy * cell, min(height, (cy + 1) * cell)))
            if count >= 2:
                marked.add(cy * cols + cx)
    regions: list[pymupdf.Rect] = []
    while marked:
        stack = [marked.pop()]
        members = list(stack)
        while stack:
            cy, cx = divmod(stack.pop(), cols)
            for ny in range(max(0, cy - reach), min(rows, cy + reach + 1)):
                for nx in range(max(0, cx - reach), min(cols, cx + reach + 1)):
                    neighbour = ny * cols + nx
                    if neighbour in marked:
                        marked.remove(neighbour)
                        stack.append(neighbour)
                        members.append(neighbour)
        ys = [m // cols for m in members]
        xs = [m % cols for m in members]
        regions.append(pymupdf.Rect(min(xs) * cell - 3, min(ys) * cell - 3, (max(xs) + 1) * cell + 3,
                                    (max(ys) + 1) * cell + 3) & page.rect)
    merged = True
    while merged:  # las zonas que se tocan o se solapan, juntas
        merged = False
        for a in range(len(regions)):
            for b in range(a + 1, len(regions)):
                if (regions[a] + (-6, -6, 6, 6)).intersects(regions[b]):
                    regions[a] = regions[a] | regions[b]
                    del regions[b]
                    merged = True
                    break
            if merged:
                break
    result = []
    for rect in regions:
        edge = rect.x0 <= 1 or rect.y0 <= 1 or rect.x1 >= page.rect.x1 - 1 or rect.y1 >= page.rect.y1 - 1
        if rect.width < 24 or rect.height < 12 or (edge and min(rect.width, rect.height) < 20):
            continue  # motas, o el borde negro de un escáner
        text = sum((line.x1 - line.x0) * (line.y1 - line.y0) for line in lines
                   if _inside((line.x0 + line.x1) / 2, (line.y0 + line.y1) / 2, rect))
        if text > 0.3 * rect.get_area():
            continue  # casi todo es texto ya reconocido (con algún trazo): mejor como texto
        result.append(rect)
    return result


def _column_items(boxes: list[_Box], left: float, right: float) -> list[Item]:
    """Párrafos, imágenes, tablas y filetes de una columna, de arriba abajo."""
    items: list[tuple[float, Item]] = []
    pending: list[_RawLine] = []
    ordered = sorted(boxes, key=lambda b: (b.y0, b.x0))

    def flush() -> None:
        if pending:
            for paragraph in _paragraphs(_visual_lines(pending), left, right):
                items.append((paragraph.y0, paragraph))
            pending.clear()

    for box in ordered:
        if box.kind == "line":
            pending.append(box.obj)
            continue
        # Lo que esté al lado de una imagen o tabla (a su misma altura) sigue en el mismo bloque de texto.
        flush()
        items.append((box.y0, box.obj))
    flush()
    items.sort(key=lambda pair: pair[0])
    result: list[Item] = []
    for _, item in items:
        if isinstance(item, Rule) and result and isinstance(result[-1], Paragraph):
            paragraph = result[-1]
            last = paragraph.lines[-1]
            if paragraph.rule_below is None and 0 <= item.y - last.baseline <= 1.2 * last.size + 6 and \
                    item.x1 - item.x0 >= 0.6 * (paragraph.x1 - paragraph.x0):
                paragraph.rule_below = item
                continue
        result.append(item)
    return result


def _fill_cells(table: Table, lines: list[_RawLine], pictures: list[Picture]) -> None:
    owners: dict[int, list[_RawLine]] = {}
    for line in lines:
        cy = (line.y0 + line.y1) / 2
        # Por su centro o, si es más ancha que su celda, por donde empieza.
        for x in ((line.x0 + line.x1) / 2, line.x0 + 1):
            index = next((i for i, c in enumerate(table.cells) if _inside(x, cy, (c.x0, c.y0, c.x1, c.y1))), None)
            if index is not None:
                owners.setdefault(index, []).append(line)
                break
    visual = {index: _visual_lines(found) for index, found in owners.items()}
    insets = [min(ln.x0 for ln in found) - table.cells[index].x0 for index, found in visual.items() if found]
    table.padding = max(0.0, min(5.4, statistics.median(insets))) if insets else 2.0
    pad = table.padding
    for index, cell in enumerate(table.cells):
        found = visual.get(index, [])
        items: list[Paragraph | Picture] = list(_paragraphs(found, cell.x0 + pad, cell.x1 - pad)) if found else []
        items += [p for p in pictures if _inside((p.x0 + p.x1) / 2, (p.y0 + p.y1) / 2, (cell.x0, cell.y0, cell.x1,
                                                                                        cell.y1))]
        if not items:
            continue
        items.sort(key=lambda item: item.y0)
        cell.paragraphs = items
        top_gap = items[0].y0 - cell.y0
        bottom_gap = cell.y1 - max(item.y1 for item in items)
        if abs(top_gap - bottom_gap) < 2.5 and top_gap > 1:
            cell.valign = "center"
        elif bottom_gap < top_gap - 3:
            cell.valign = "bottom"
        cell.top_gap = max(0.0, top_gap)


def body_size(layouts: list[PageLayout]) -> float:
    """Tamaño de letra del texto normal: el más usado (por número de letras)."""
    counts: dict[float, int] = {}
    for layout in layouts:
        for paragraph in layout.paragraphs():
            for line in paragraph.lines:
                for run in line.runs:
                    counts[run.size] = counts.get(run.size, 0) + len(run.text)
    return max(counts, key=counts.get) if counts else 11.0


def _normal(text: str) -> str:
    return re.sub(r"\W+", " ", text).strip().casefold()


def assign_headings(layouts: list[PageLayout], toc: list[tuple[int, str, int]] | None = None,
                    page_numbers: list[int] | None = None) -> None:
    """Marca los títulos (Título 1, 2, 3...) por el índice del PDF o, si no lo tiene, por su tamaño."""
    if toc:
        wanted: dict[tuple[int, str], int] = {}
        for level, title, page in toc:
            wanted[(page - 1, _normal(title))] = level
        found = False
        for index, layout in enumerate(layouts):
            number = page_numbers[index] if page_numbers else index
            for paragraph in layout.paragraphs(cells=False):
                level = wanted.get((number, _normal(paragraph.text)))
                if level and paragraph.marker is None:
                    paragraph.heading = min(level, 6)
                    found = True
        if found:
            return
    size = body_size(layouts)
    candidates: list[tuple[Paragraph, tuple[float, bool]]] = []
    for layout in layouts:
        for paragraph in layout.paragraphs(cells=False):
            text = paragraph.text.strip()
            if paragraph.marker is not None or paragraph.frame or len(paragraph.lines) > 3 or not text or \
                    len(text) > 160:
                continue
            if not re.search(r"[^\W\d_]", text):
                continue  # números de página, fechas...
            runs = [r for line in paragraph.lines for r in line.runs if r.text.strip()]
            bold = all(r.bold for r in runs)
            psize = max(r.size for r in runs)
            bigger = psize >= size * 1.15 + 0.5
            strong = bold and psize >= size - 0.5 and len(paragraph.lines) == 1 and len(text) <= 90 \
                and not text.endswith((".", ",", ";")) and not layout.ocr
            if bigger or strong:
                candidates.append((paragraph, (psize, bold)))
    styles = sorted({style for _, style in candidates}, key=lambda s: (-s[0], not s[1]))
    for paragraph, style in candidates:
        paragraph.heading = min(6, styles.index(style) + 1)


def prepare_page(doc: pymupdf.Document, index: int) -> pymupdf.Page:
    """La página lista para leerla.

    Con giro (`/Rotate`) y el texto derecho en la página sin girar (alguien la giró al verla), se le quita el giro,
    solo en memoria. Si el texto va derecho tal como se ve (una página apaisada) o no hay texto (un escaneo), se
    queda como está y `analyze_page` la lee como se ve.
    """
    page = doc[index]
    if not page.rotation:
        return page
    horizontal = vertical = 0
    for block in page.get_text("dict", flags=0).get("blocks", []):
        for line in block.get("lines", []):
            chars = sum(len(s["text"]) for s in line["spans"])
            if abs(line["dir"][1]) < 0.05 and line["dir"][0] > 0:
                horizontal += chars
            else:
                vertical += chars
    if horizontal > vertical:
        page.set_rotation(0)
    return page
