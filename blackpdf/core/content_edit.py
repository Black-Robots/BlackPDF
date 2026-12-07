"""Editar el texto del propio PDF: cambiarlo, moverlo, borrarlo o darle otro tamaño, color o estilo.

No son anotaciones: es el contenido de la página. Todo va en coordenadas *visibles* (`page.rect`).

Cómo se hace, y por qué así (está comprobado con PDFs de LibreOffice, Chrome y LaTeX):

- **Qué hay**: `text_items` lee las líneas y los bloques que ve MuPDF (solo el contenido, sin anotaciones) y los
  junta en párrafos. De cada letra se sabe su glifo, su sitio exacto y su fuente (la traza de MuPDF).
- **Quitar**: MuPDF borra del flujo de contenido los glifos que tocan una censura. Se pone una censura diminuta, sin
  relleno, en el centro de cada glifo del texto elegido: se van esos glifos y ninguno más, y lo demás no se mueve.
- **Escribir**: con la fuente del documento y sus propios códigos (`content_fonts`), glifo a glifo. Una línea que
  no cambia vuelve a quedar idéntica, letra por letra en su sitio; una que cambia se compone de nuevo con los
  avances de la fuente. Si a la fuente le falta una letra, ese estilo entero pasa a una parecida.
- **Comprobar**: después de cada cambio se vuelve a leer la página; si falta o sobra una sola letra de las que no
  se tocaban, se lanza `ContentEditError` y `PdfDocument.edit` deja el documento como estaba.

Lo reescrito queda al final del contenido de la página: encima de lo demás.
"""

from __future__ import annotations

import statistics
from contextlib import contextmanager
from dataclasses import dataclass, field, replace

import pymupdf
from pymupdf import extra, mupdf

from . import content_fonts as fonts
from . import content_stream as stream
from .annotations import to_pdf_matrix
from .errors import ContentEditError

FLAGS = pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_PRESERVE_LIGATURES
SPACE_EM = 0.28
"""Ancho de un espacio, en partes del tamaño de la letra, cuando la fuente no tiene uno ni se puede medir."""
MIN_SIZE, MAX_SIZE = 2.0, 400.0
_EPS = 0.05
"""Medio lado de la censura que se pone en el centro de cada glifo, en puntos."""
_NEAR = 0.06
"""Cuánto puede variar el sitio de un glifo entre dos lecturas (redondeos al escribir el flujo)."""

Color = tuple[float, float, float]


# ======================================================================
# Lo que hay en la página
# ======================================================================
@dataclass(frozen=True)
class TextStyle:
    """Cómo va escrito un tramo de texto."""

    font: str
    """Nombre de la fuente, sin el prefijo de subconjunto."""
    size: float
    color: Color
    bold: bool = False
    italic: bool = False
    serif: bool = False
    mono: bool = False
    stretch: float = 1.0
    """Escala horizontal de las letras (1 = la normal)."""
    opacity: float = 1.0
    rise: float = 0.0
    """Cuánto sube sobre la línea base (un superíndice), en puntos."""
    origin: int = 0
    """De cuál de los estilos del elemento viene (su fuente es la de ese)."""
    ascent: float = 0.8
    descent: float = -0.2


@dataclass(frozen=True)
class Glyph:
    """Un glifo de la página."""

    text: str
    """Las letras que representa (una ligadura, varias); vacío si no se sabe."""
    gid: int
    x: float
    y: float
    advance: float
    style: int
    cx: float = 0.0
    cy: float = 0.0
    """El centro de su caja (por donde se le quita de la página)."""


@dataclass(frozen=True)
class TextLine:
    text: str
    attrs: tuple[int, ...]
    """Estilo de cada carácter de `text`."""
    owners: tuple[int, ...]
    """Glifo de cada carácter (-1: un espacio que no tiene glifo, solo hueco)."""
    glyphs: tuple[Glyph, ...]
    x: float
    y: float
    """Donde empieza la línea base."""
    width: float


@dataclass(frozen=True)
class TextItem:
    """Un texto de la página que se elige y se edita de una vez: una línea suelta o un párrafo."""

    index: int
    rect: pymupdf.Rect
    lines: tuple[TextLine, ...]
    styles: tuple[TextStyle, ...]
    font_xrefs: tuple[int, ...]
    """El objeto de fuente de cada estilo (0: no se ha encontrado)."""
    editable: bool = True
    """Se puede cambiar lo que dice."""
    movable: bool = True
    """Se puede mover, borrar o cambiar de color (aunque no se sepa leer)."""
    reason: str = ""
    """Por qué no se puede editar: «rotated», «hidden», «type3», «font», «layer», «overprint», «stroke» o
    «encoding» (no se sabe qué letras son: se puede mover y borrar, pero no reescribir)."""
    align: str = "left"
    leading: float = 0.0
    width: float = 0.0
    """Ancho en el que se reparte el párrafo."""
    left: float = 0.0
    indent: float = 0.0
    """Cuánto entra la primera línea respecto a `left`."""
    tracking: float = 0.0
    """Espacio de más entre letras, en puntos."""
    space: float = SPACE_EM
    """Ancho de un espacio en partes del tamaño, para las fuentes que no tienen glifo de espacio."""

    @property
    def text(self) -> str:
        return "\n".join(line.text for line in self.lines)

    @property
    def style(self) -> TextStyle:
        """El estilo que más letras tiene."""
        counts: dict[int, int] = {}
        for line in self.lines:
            for attr in line.attrs:
                counts[attr] = counts.get(attr, 0) + 1
        return self.styles[max(counts, key=counts.get)] if counts else self.styles[0]


@contextmanager
def _full_font_names():
    """Mientras dura, MuPDF da los nombres de las fuentes con su prefijo de subconjunto («ABCDEF+Arial»): hace falta
    para saber cuál de las fuentes de la página es cada una."""
    before = pymupdf.TOOLS.set_subset_fontnames()
    pymupdf.TOOLS.set_subset_fontnames(True)
    try:
        yield
    finally:
        pymupdf.TOOLS.set_subset_fontnames(bool(before))


def _derotation(page: pymupdf.Page):
    return pymupdf.JM_matrix_from_py(page.derotation_matrix)


def _trace(page: pymupdf.Page) -> list[dict]:
    """La traza de texto del contenido de la página (sin anotaciones), en coordenadas sin girar."""
    result: list[dict] = []
    device = extra.JM_new_texttrace_device(result)
    mupdf.fz_run_page_contents(page.this, device, _derotation(page), mupdf.FzCookie())
    mupdf.fz_close_device(device)
    return result


def _raw(page: pymupdf.Page) -> dict:
    """Bloques, líneas y letras del contenido de la página (sin anotaciones), en coordenadas sin girar."""
    ctm = _derotation(page)
    bounds = mupdf.fz_transform_rect(mupdf.fz_bound_page(page.this), ctm)
    text_page = mupdf.FzStextPage(bounds)
    device = mupdf.fz_new_stext_device(text_page, mupdf.FzStextOptions(FLAGS))
    mupdf.fz_run_page_contents(page.this, device, ctm, mupdf.FzCookie())
    mupdf.fz_close_device(device)
    return pymupdf.TextPage(text_page).extractRAWDICT()


def _key(x: float, y: float) -> tuple[int, int]:
    return round(x * 50), round(y * 50)


@dataclass
class _Line:
    chars: list[tuple[str, tuple, int]] = field(default_factory=list)
    """(carácter, clave de estilo, glifo o -1)."""
    glyphs: list[list] = field(default_factory=list)
    """[texto, gid, x, y, avance, clave de estilo, centro x, centro y]."""
    reason: str = ""
    x: float = 0.0
    y: float = 0.0
    width: float = 0.0
    size: float = 0.0
    top: float = 0.0
    bottom: float = 0.0
    box: pymupdf.Rect | None = None
    """El recuadro de la línea tal como lo da MuPDF (el que vale si no es horizontal)."""


def _read_lines(page: pymupdf.Page) -> list[list[_Line]]:
    """Las líneas de cada bloque de texto, ya en coordenadas visibles y con cada letra unida a su glifo."""
    doc = page.parent
    with _full_font_names():
        raw = _raw(page)
        trace = _trace(page)
        xrefs = fonts.font_names(doc, page)
    rotation = page.rotation_matrix
    # Cada glifo de la traza, por su origen.
    index: dict[tuple[int, int], list[tuple[dict, tuple]]] = {}
    for span in trace:
        for char in span["chars"]:
            index.setdefault(_key(*char[2]), []).append((span, char))
    blocks: list[list[_Line]] = []
    for block in raw.get("blocks", []):
        if block.get("type") != 0:
            continue
        lines: list[_Line] = []
        for raw_line in block.get("lines", []):
            line = _Line()
            direction = pymupdf.Point(raw_line.get("dir", (1, 0))) * pymupdf.Matrix(
                rotation.a, rotation.b, rotation.c, rotation.d, 0, 0)
            if raw_line.get("wmode", 0) != 0 or abs(direction.x - 1) > 0.01 or abs(direction.y) > 0.01:
                line.reason = "rotated"
            touched: list[tuple[int, int]] = []
            pending: list[int] = []
            """Las letras que faltan por llegar del último glifo, si es una ligadura."""
            for raw_span in raw_line.get("spans", []):
                flags = int(raw_span.get("flags", 0))
                mean = float(raw_span.get("size", 0.0))
                color_value = int(raw_span.get("color", 0))
                color = ((color_value >> 16 & 255) / 255, (color_value >> 8 & 255) / 255, (color_value & 255) / 255)
                for raw_char in raw_span.get("chars", []):
                    if pending and ord(raw_char["c"][:1] or " ") == pending[0]:
                        # Otra letra de la ligadura (MuPDF la da ya donde empieza el glifo siguiente).
                        pending.pop(0)
                        line.glyphs[-1][0] += raw_char["c"]
                        line.chars.append((raw_char["c"], line.chars[-1][1], len(line.glyphs) - 1))
                        continue
                    pending = []
                    key = _key(*raw_char["origin"])
                    queue = index.get(key)
                    while queue and queue[0][1][1] < 0:
                        queue.pop(0)  # continuaciones sueltas
                    if not queue:
                        # Sin glifo: un espacio que MuPDF deduce de un hueco, o texto que no es de la página.
                        if raw_char["c"].isspace() and line.chars:
                            line.chars.append((" ", line.chars[-1][1], -1))
                        continue
                    span, char = queue.pop(0)
                    touched.append(key)
                    ucs, gid, origin, box = char
                    while queue and queue[0][1][1] < 0:
                        pending.append(queue.pop(0)[1][0])
                    name = span["font"]
                    found = xrefs.get(name, [])
                    xref = found[0] if len(found) == 1 else 0
                    across = float(span["size"]) or mean or 1.0
                    size = mean * mean / across if mean else across
                    stretch = across / size if size else 1.0
                    if abs(stretch - 1) < 0.01:
                        stretch = 1.0
                    kind = int(span.get("type", 0))
                    if kind == 3 and not line.reason:
                        line.reason = "hidden"
                    elif kind != 0 and not line.reason:
                        line.reason = "stroke"
                    if span.get("layer") and not line.reason:
                        line.reason = "layer"
                    if not xref and not line.reason:
                        line.reason = "font"
                    elif xref and not line.reason:
                        font_kind = fonts.font_kind(doc, xref)
                        if font_kind == "type3":
                            line.reason = "type3"
                        elif not font_kind:
                            line.reason = "font"
                    components = span.get("color") or ()
                    if span.get("colorspace") == 3 and len(components) == 3:
                        color = tuple(round(float(v), 5) for v in components)
                    elif span.get("colorspace") == 1 and len(components) == 1:
                        color = (round(float(components[0]), 5),) * 3
                    point = pymupdf.Point(origin) * rotation
                    advance = abs((box[2] - box[0]) * span["dir"][0]) + abs((box[3] - box[1]) * span["dir"][1])
                    short = name.split("+", 1)[-1]
                    style = (short, xref, round(size, 4), color, bool(flags & 16) or fonts.name_is_bold(short),
                             bool(flags & 2) or fonts.name_is_italic(short), bool(flags & 4), bool(flags & 8),
                             round(stretch, 3), round(float(span.get("opacity", 1.0)), 3),
                             round(float(span.get("ascender", 0.8)), 4), round(float(span.get("descender", -0.2)), 4))
                    text = raw_char["c"] if ucs != 0xFFFD else ""
                    if not text and not line.reason:
                        line.reason = "encoding"
                    center = pymupdf.Point((box[0] + box[2]) / 2, (box[1] + box[3]) / 2) * rotation
                    line.glyphs.append([text, gid, point.x, point.y, advance, style, center.x, center.y])
                    line.chars.append((raw_char["c"], style, len(line.glyphs) - 1))
            # Glifos de más en el mismo sitio (negrita hecha pintando dos veces): no se sabría rehacerla.
            if any(index.get(key) and any(c[1][1] >= 0 for c in index[key]) for key in touched) and not line.reason:
                line.reason = "overprint"
            while line.chars and line.chars[-1][0].isspace() and line.chars[-1][2] < 0:
                line.chars.pop()
            if not line.glyphs or not "".join(c[0] for c in line.chars).strip():
                continue
            ys = [round(g[3], 2) for g in line.glyphs]
            line.y = statistics.mode(ys)
            line.x = line.glyphs[0][2]
            line.width = max(g[2] + g[4] for g in line.glyphs) - line.x
            sizes = [g[5][2] for g in line.glyphs]
            line.size = statistics.mode(sizes)
            line.box = (pymupdf.Rect(raw_line["bbox"]) * rotation).normalize()
            line.top = min(g[3] - g[5][10] * g[5][2] for g in line.glyphs)
            line.bottom = max(g[3] - g[5][11] * g[5][2] for g in line.glyphs)
            lines.append(line)
        if lines:
            blocks.append(lines)
    return blocks


def _group(lines: list[_Line]) -> list[list[_Line]]:
    """Junta en párrafos las líneas seguidas de un bloque: una debajo de otra, con la misma letra y el mismo
    interlineado. Dos en la misma línea base (celdas de una tabla, una viñeta y su texto) van por separado."""
    groups: list[list[_Line]] = []
    for line in lines:
        group = groups[-1] if groups else None
        if group is not None and _continues(group, line):
            group.append(line)
        else:
            groups.append([line])
    return groups


def _continues(group: list[_Line], line: _Line) -> bool:
    last = group[-1]
    if line.reason != last.reason:
        return False
    if abs(line.size - last.size) > 0.05 * last.size:
        return False
    step = line.y - last.y
    if not 0.6 * last.size < step < 3.0 * last.size:
        return False
    if len(group) > 1:
        leading = group[1].y - group[0].y
        if abs(step - leading) > 0.12 * leading:
            return False
    left = min(l.x for l in group)
    right = max(l.x + l.width for l in group)
    overlap = min(right, line.x + line.width) - max(left, line.x)
    return overlap > 0.5 * min(right - left, line.width)


def _measure(lines: list[_Line]) -> dict:
    """Alineación, interlineado, ancho y espaciado de un párrafo, sacados de cómo está puesto."""
    size = lines[0].size
    lefts = [line.x for line in lines]
    rights = [line.x + line.width for line in lines]
    left = min(lefts[1:]) if len(lines) > 1 else lefts[0]
    right = max(rights)
    align, indent = "left", lefts[0] - left
    if len(lines) > 1:
        tolerance = max(1.0, 0.08 * size)
        centers = [(a + b) / 2 for a, b in zip(lefts, rights)]
        same_left = all(abs(x - lefts[0]) <= tolerance for x in lefts)
        body_left = all(abs(x - left) <= tolerance for x in lefts[1:])
        full = len(lines) >= 3 and all(abs(x - right) <= tolerance for x in rights[:-1])
        if same_left:
            align = "justify" if full else "left"
        elif all(abs(c - centers[0]) <= tolerance for c in centers):
            align = "center"
        elif all(abs(x - right) <= tolerance for x in rights):
            align = "right"
        elif body_left:
            align = "justify" if full else "left"  # con sangría (o sangría francesa) en la primera línea
        else:
            align = "ragged"
        if align in ("center", "right", "ragged"):
            left, indent = min(lefts), 0.0
    steps = [b.y - a.y for a, b in zip(lines, lines[1:])]
    leading = statistics.median(steps) if steps else 1.2 * size
    gaps: list[float] = []
    spaces: list[float] = []
    for line in lines:
        for (_c, _s, owner), (_c2, _s2, owner2) in zip(line.chars, line.chars[1:]):
            if owner < 0 or owner2 < 0 or owner == owner2:
                continue
            a, b = line.glyphs[owner], line.glyphs[owner2]
            if a[0].isspace() or b[0].isspace() or a[5] != b[5] or abs(a[3] - b[3]) > 0.01:
                continue
            gaps.append(b[2] - a[2] - a[4])
        for position, (_c, _s, owner) in enumerate(line.chars):
            if owner >= 0 or not 0 < position < len(line.chars) - 1:
                continue
            before, after = line.chars[position - 1][2], line.chars[position + 1][2]
            if before >= 0 and after >= 0:
                a, b = line.glyphs[before], line.glyphs[after]
                spaces.append((b[2] - a[2] - a[4]) / max(a[5][2], 1e-6))
    tracking = statistics.median(gaps) if len(gaps) >= 3 else 0.0
    if abs(tracking) < 0.004 * size:
        tracking = 0.0
    space = statistics.median(spaces) if spaces else SPACE_EM
    return {"align": align, "leading": leading, "left": left, "indent": indent, "width": right - left,
            "tracking": tracking, "space": min(max(space, 0.1), 1.0)}


def text_items(page: pymupdf.Page) -> list[TextItem]:
    """Los textos de la página que se pueden elegir, en el orden en que están en ella."""
    items: list[TextItem] = []
    for block in _read_lines(page):
        for group in _group(block):
            keys: list[tuple] = []
            lines: list[TextLine] = []
            for line in group:
                for glyph in line.glyphs:
                    if glyph[5] not in keys:
                        keys.append(glyph[5])
                glyphs = tuple(Glyph(g[0], g[1], g[2], g[3], g[4], keys.index(g[5]), g[6], g[7]) for g in line.glyphs)
                lines.append(TextLine("".join(c[0] for c in line.chars), tuple(keys.index(c[1]) for c in line.chars),
                                      tuple(c[2] for c in line.chars), glyphs, line.x, line.y, line.width))
            styles = []
            for position, key in enumerate(keys):
                rise = 0.0
                for line in group:  # lo que sube sobre la línea base de su línea
                    ys = [g[3] for g in line.glyphs if g[5] == key]
                    if ys:
                        rise = round(line.y - statistics.mode([round(y, 2) for y in ys]), 2)
                        break
                styles.append(TextStyle(font=key[0], size=key[2], color=key[3], bold=key[4], italic=key[5],
                                        serif=key[6], mono=key[7], stretch=key[8], opacity=key[9], rise=rise,
                                        origin=position, ascent=key[10], descent=key[11]))
            reason = next((line.reason for line in group if line.reason), "")
            rect = pymupdf.Rect(min(l.x for l in group), min(l.top for l in group),
                                max(l.x + l.width for l in group), max(l.bottom for l in group))
            if reason == "rotated":  # no va en horizontal: lo anterior no vale
                rect = pymupdf.Rect(group[0].box)
                for line in group[1:]:
                    rect |= line.box
            items.append(TextItem(index=len(items), rect=rect, lines=tuple(lines), styles=tuple(styles),
                                  font_xrefs=tuple(key[1] for key in keys), editable=not reason,
                                  movable=reason in ("", "encoding"), reason=reason,
                                  **_measure(group)))
    return items


def text_item_at(items: list[TextItem], point, tolerance: float = 1.0) -> TextItem | None:
    """El texto bajo el punto (el más pequeño, si se pisan)."""
    x, y = point
    inside = [item for item in items if item.rect.x0 - tolerance <= x <= item.rect.x1 + tolerance
              and item.rect.y0 - tolerance <= y <= item.rect.y1 + tolerance]
    return min(inside, key=lambda item: item.rect.width * item.rect.height) if inside else None


def find_item(page: pymupdf.Page, item: TextItem) -> TextItem:
    """El mismo texto tal como está ahora en la página; `ContentEditError` si ya no está (la página ha cambiado)."""
    items = text_items(page)
    if item.index < len(items) and _same(items[item.index], item):
        return items[item.index]
    for other in items:
        if _same(other, item):
            return other
    raise ContentEditError("el texto ya no está en la página", reason="stale")


def _same(a: TextItem, b: TextItem) -> bool:
    return (a.text == b.text and abs(a.rect.x0 - b.rect.x0) < 0.5 and abs(a.rect.y0 - b.rect.y0) < 0.5
            and abs(a.rect.x1 - b.rect.x1) < 0.5 and abs(a.rect.y1 - b.rect.y1) < 0.5)


# ======================================================================
# El texto que se edita: de las líneas a párrafos, y vuelta
# ======================================================================
def _first_word(line: TextLine) -> float:
    """Ancho de la primera palabra de la línea, tal como está puesta."""
    end = line.x
    for char, owner in zip(line.text, line.owners):
        if char.isspace():
            break
        if owner >= 0:
            glyph = line.glyphs[owner]
            end = max(end, glyph.x + glyph.advance)
    return end - line.x


def editing_text(page: pymupdf.Page, item: TextItem) -> tuple[str, tuple[int, ...]]:
    """El texto del elemento para editarlo y el estilo de cada carácter. Si el párrafo se puede volver a repartir
    (`reflows`), donde sigue en la línea de abajo porque no cabía más las dos líneas van unidas por un espacio;
    donde la línea se cortó antes de llenarse (fin de párrafo, guion de fin de línea), va un salto. Si no, un
    salto en cada línea."""
    return _Composer(page, item).editing_text()


def reflows(page: pymupdf.Page, item: TextItem) -> bool:
    """Si al escribir en el elemento sus líneas se vuelven a repartir a lo ancho (un párrafo) o cada una va por
    su cuenta."""
    return _Composer(page, item).reflows()


def _soft_break(item: TextItem, position: int) -> bool:
    if item.align == "ragged":
        return False
    line, following = item.lines[position], item.lines[position + 1]
    text = line.text.rstrip()
    if text.endswith(("-", "­")) and following.text[:1].islower():
        return False  # una palabra partida con guion: juntarla o separarla sería inventar
    size = item.styles[line.attrs[-1]].size if line.attrs else item.style.size
    room = item.width - (line.x + line.width - item.left)
    if item.align in ("center", "right"):
        room = item.width - line.width
    return _first_word(following) + item.space * size > room + 0.25


# ======================================================================
# Componer: de texto a glifos colocados
# ======================================================================
@dataclass
class Placed:
    """Un glifo listo para escribirse."""

    code: int
    x: float
    y: float
    advance: float
    """Avance natural (el de la fuente a ese tamaño), sin espaciado de más."""
    style: int
    xref: int


@dataclass
class LaidLine:
    start: int
    end: int
    """La línea es `text[start:end]`."""
    x: float
    y: float
    width: float
    stops: list[float]
    """Dónde va el cursor antes de cada carácter de la línea y, el último, al final."""
    placed: list[Placed]
    top: float
    bottom: float


@dataclass
class Layout:
    """Cómo queda un texto: sus líneas, con cada glifo en su sitio."""

    text: str
    lines: list[LaidLine]
    rect: pymupdf.Rect
    styles: tuple[TextStyle, ...]
    substituted: tuple[str, ...] = ()
    """Fuentes del documento que no tenían todas las letras y se han cambiado por una parecida."""
    missing: str = ""
    """Caracteres que no tiene ninguna fuente disponible (no se escriben)."""

    def line_at(self, position: int) -> int:
        """La línea en la que cae el carácter `position` del texto."""
        for number, line in enumerate(self.lines):
            if position <= line.end:
                return number
        return len(self.lines) - 1

    def caret(self, position: int) -> tuple[float, float, float]:
        """Dónde va el cursor antes del carácter `position`: (x, arriba, abajo)."""
        line = self.lines[self.line_at(position)]
        offset = min(max(position - line.start, 0), len(line.stops) - 1)
        return line.stops[offset], line.top, line.bottom

    def position_at(self, x: float, y: float) -> int:
        """El hueco entre letras más cercano al punto."""
        line = min(self.lines, key=lambda candidate: 0.0 if candidate.top <= y <= candidate.bottom
                   else min(abs(y - candidate.top), abs(y - candidate.bottom)))
        offset = min(range(len(line.stops)), key=lambda number: abs(line.stops[number] - x))
        return line.start + offset


@dataclass
class _Unit:
    """Un trozo indivisible al componer: un glifo (que puede ser una ligadura) o un espacio."""

    start: int
    count: int
    style: int
    code: int | None
    advance: float
    space: bool


class _Composer:
    """Compone el texto de un elemento en una página: resuelve con qué fuente va cada estilo y coloca los glifos."""

    def __init__(self, page: pymupdf.Page, item: TextItem):
        self.page = page
        self.doc = page.parent
        self.item = item
        self.substituted: list[str] = []
        self.missing: set[str] = set()
        self._tables: dict[int, tuple[fonts.FontTable | None, int]] = {}
        self._known: dict[int, dict[str, int]] = {}
        """Por estilo: lo que ya pinta cada glifo del elemento (texto -> código), aunque la tabla de la fuente no
        sepa llegar a él por su texto (dos glifos con la misma letra, por ejemplo)."""
        self._reflows: bool | None = None
        self._plain: tuple[str, tuple[int, ...]] | None = None

    # ---------- el texto que se edita ----------
    def _joined(self, soft: bool) -> tuple[str, tuple[int, ...]]:
        item = self.item
        parts: list[str] = []
        attrs: list[int] = []
        for position, line in enumerate(item.lines):
            text = line.text.rstrip()
            parts.append(text)
            attrs.extend(line.attrs[:len(text)])
            if position + 1 < len(item.lines):
                parts.append(" " if soft and _soft_break(item, position) else "\n")
                attrs.append(line.attrs[len(text) - 1] if text else 0)
        return "".join(parts), tuple(attrs)

    def reflows(self) -> bool:
        """Si el párrafo se puede volver a repartir en líneas al escribir: solo cuando, repartiéndolo sin cambiar
        nada, sale con las mismas líneas que tiene (si no, tocar una letra lo descolocaría entero)."""
        if self._reflows is None:
            item = self.item
            self._reflows = False
            if len(item.lines) > 1 and item.align != "ragged":
                text, attrs = self._joined(soft=True)
                if "\n" not in text or " " in text:
                    layout = self.compose(text, attrs, item.styles, reflow=True)
                    got = [text[line.start:line.end].rstrip() for line in layout.lines]
                    self._reflows = got == [line.text.rstrip() for line in item.lines]
        return self._reflows

    def editing_text(self) -> tuple[str, tuple[int, ...]]:
        if self._plain is None:
            self._plain = self._joined(soft=self.reflows())
        return self._plain

    # ---------- fuentes ----------
    def _own_table(self, style: TextStyle) -> tuple[fonts.FontTable | None, int]:
        """La fuente del documento para el estilo: la suya o, si se le ha cambiado la negrita o la cursiva, su
        pareja en la página."""
        base = self.item.styles[style.origin]
        xref = self.item.font_xrefs[style.origin]
        if (style.bold, style.italic) != (base.bold, base.italic):
            xref = fonts.sibling(self.page, base.font, style.bold, style.italic)
        if not xref:
            return None, 0
        return fonts.font_table(self.doc, xref), xref

    def _match(self, number: int, table: fonts.FontTable, run: str, position: int) -> tuple[int, int | None]:
        """El glifo más largo que empieza en `run[position]`: (cuántas letras, código o None)."""
        known = self._known.get(number, {})
        longest = max(table.longest, max((len(text) for text in known), default=1))
        for length in range(min(longest, len(run) - position), 0, -1):
            piece = run[position:position + length]
            code = known.get(piece)
            if code is None:
                code = table.code_for_text(piece)
                if code is not None and table.ink.get(code) is False:
                    code = None  # la fuente dice tenerla, pero su glifo está vacío
            if code is not None:
                return length, code
        if run[position] == fonts.SOFT_HYPHEN:  # el guion de partir palabras, con una fuente que no lo trae
            return 1, table.code_for_text("-")
        return 1, None

    def _writes(self, number: int, table: fonts.FontTable, runs: list[str]) -> bool:
        """La fuente puede escribir todos esos tramos (contando sus ligaduras)."""
        for run in runs:
            position = 0
            while position < len(run):
                length, code = self._match(number, table, run, position)
                if code is None:
                    return False
                position += length
        return True

    def _learn(self, number: int, style: TextStyle, table: fonts.FontTable, xref: int) -> None:
        """Apunta lo que pinta cada glifo del elemento que va con ese estilo y esa misma fuente."""
        known: dict[str, int] = {}
        if style.origin < len(self.item.styles) and xref == self.item.font_xrefs[style.origin]:
            for line in self.item.lines:
                for glyph in line.glyphs:
                    if glyph.style == style.origin and glyph.text and glyph.text not in known and not glyph.text.isspace():
                        code = table.code_for_glyph(glyph.gid, glyph.text)
                        if code is not None:
                            known[glyph.text] = code
        self._known[number] = known

    def resolve(self, styles: tuple[TextStyle, ...], text: str, attrs: tuple[int, ...]) -> None:
        """Decide la fuente de cada estilo según las letras que tiene que escribir."""
        self._tables.clear()
        self._known.clear()
        self.substituted.clear()
        self.missing.clear()
        runs: dict[int, list[str]] = {}
        start = 0
        for position in range(len(text) + 1):  # tramos seguidos del mismo estilo, sin espacios
            if position == len(text) or text[position].isspace() or attrs[position] != attrs[start]:
                if position > start and not text[start].isspace():
                    runs.setdefault(attrs[start], []).append(text[start:position])
                start = position if position < len(text) and not text[position].isspace() else position + 1
        unchanged = self._plain is not None and (text, attrs) == self._plain
        for number, style in enumerate(styles):
            wanted = runs.get(number, [])
            table, xref = self._own_table(style)
            if table is not None:
                self._learn(number, style, table, xref)
                used = set(self._known[number].values())
                fonts.check_ink(self.doc, table, [code for code in (
                    table.code_for_text(char) for char in set("".join(wanted)) if not char.isspace())
                    if code is not None and code not in used])
                same_font = style.origin < len(self.item.styles) and xref == self.item.font_xrefs[style.origin]
                if (unchanged and same_font) or self._writes(number, table, wanted):
                    self._tables[number] = (table, xref)
                    continue
            # A la fuente del documento le falta alguna letra: el estilo entero pasa a una parecida.
            self._known[number] = {}
            chars = set("".join(wanted))
            keys = fonts.replacement_keys(fonts.family_of(style.serif, style.mono, style.font), style.bold,
                                          style.italic, style.font)
            key = fonts.best_replacement(keys, "".join(sorted(chars)))
            xref = fonts.embed(self.page, key)
            table = fonts.font_table(self.doc, xref)
            if table is None:
                raise ContentEditError("no hay fuente con la que escribir", reason="font")
            self.missing.update(c for c in chars if self._match(number, table, c, 0)[1] is None)
            self._tables[number] = (table, xref)
            base = self.item.styles[style.origin]
            if (style.bold, style.italic) == (base.bold, base.italic) and base.font not in self.substituted:
                self.substituted.append(base.font)

    def keeps_font(self, number: int, style: TextStyle) -> bool:
        """El estilo se escribe con la misma fuente y de la misma forma que el original: sus glifos valen tal cual."""
        if style.origin >= len(self.item.styles) or number not in self._tables:
            return False
        base = self.item.styles[style.origin]
        same = (style.size, style.stretch, style.bold, style.italic, style.rise) == (
            base.size, base.stretch, base.bold, base.italic, base.rise)
        return same and self._tables[number][1] == self.item.font_xrefs[style.origin]

    # ---------- unidades ----------
    def _units(self, text: str, attrs: tuple[int, ...], styles: tuple[TextStyle, ...], start: int, end: int) -> list[_Unit]:
        units: list[_Unit] = []
        position = start
        while position < end:
            number = attrs[position]
            style = styles[number]
            table, _xref = self._tables[number]
            scale = style.size * style.stretch
            char = text[position]
            if char.isspace():
                code = table.code_for_text(" ")
                advance = table.advance(code) * scale if code is not None else self.item.space * style.size
                units.append(_Unit(position, 1, number, code, advance + self.item.tracking, True))
                position += 1
                continue
            stop = position
            while stop < end and attrs[stop] == number and not text[stop].isspace():
                stop += 1
            count, code = self._match(number, table, text[position:stop], 0)
            if code is None:
                units.append(_Unit(position, 1, number, None, 0.0, False))  # sin glifo en ninguna fuente
            else:
                units.append(_Unit(position, count, number, code, table.advance(code) * scale + self.item.tracking, False))
            position += count
        return units

    # ---------- líneas ----------
    def compose(self, text: str, attrs: tuple[int, ...], styles: tuple[TextStyle, ...], *, reflow: bool | None = None,
                dx: float = 0.0, dy: float = 0.0, scale: float = 1.0) -> Layout:
        """`text` (los párrafos, separados por saltos de línea) colocado donde está el elemento, movido (dx, dy).

        `scale` es cuánto ha cambiado el tamaño de la letra: el interlineado cambia con él."""
        item = self.item
        if len(attrs) != len(text):
            raise ContentEditError("texto y estilos no casan", reason="failed")
        if reflow is None:
            reflow = self.reflows()
        self.resolve(styles, text, attrs)
        leading = item.leading * scale
        lines: list[LaidLine] = []
        offset = 0
        for paragraph in text.split("\n"):
            end = offset + len(paragraph)
            units = self._units(text, attrs, styles, offset, end)
            first = True
            for chunk, last in self._wrap(units, reflow, scale):
                lines.append(self._line(text, attrs, styles, chunk, len(lines), offset, first, last, leading, reflow, scale))
                first = False
            offset = end + 1
        for line in lines:
            line.x += dx
            line.y += dy
            line.top += dy
            line.bottom += dy
            line.stops = [stop + dx for stop in line.stops]
            for glyph in line.placed:
                glyph.x += dx
                glyph.y += dy
        left = min(line.x for line in lines)
        rect = pymupdf.Rect(left, min(line.top for line in lines),
                            max(max(line.x + line.width for line in lines), left + 1), max(line.bottom for line in lines))
        return Layout(text, lines, rect, styles, tuple(self.substituted), "".join(sorted(self.missing)))

    def _limit(self, first: bool, scale: float = 1.0) -> float:
        item = self.item
        return item.width - (item.indent * scale if first and item.align in ("left", "justify") else 0.0)

    def _wrap(self, units: list[_Unit], reflow: bool, scale: float = 1.0):
        """Parte las unidades de un párrafo en líneas: [(unidades de la línea, es la última)]."""
        if not units or not reflow:
            yield units, True
            return
        start = 0
        first = True
        while start < len(units):
            limit = self._limit(first, scale) + 0.25
            width = 0.0
            cut = None
            position = start
            while position < len(units):
                unit = units[position]
                if unit.space:
                    if position > start and not units[position - 1].space:
                        cut = position  # el primer espacio de los que haya seguidos
                elif width + unit.advance - self.item.tracking > limit and cut is not None:
                    break
                width += unit.advance
                position += 1
            if position >= len(units):
                yield units[start:], True
                return
            following = cut
            while following < len(units) and units[following].space:
                following += 1  # los espacios donde se parte la línea no se escriben
            if following >= len(units):
                yield units[start:cut], True
                return
            yield units[start:cut], False
            start = following
            first = False

    def _line(self, text: str, attrs, styles, units: list[_Unit], number: int, offset: int, first: bool,
              last: bool, leading: float, reflow: bool, scale: float) -> LaidLine:
        item = self.item
        original = item.lines[number] if number < len(item.lines) else None
        ratio = leading / item.leading if item.leading else 1.0
        if original is not None:
            y = item.lines[0].y + (original.y - item.lines[0].y) * ratio
        else:
            y = item.lines[0].y + (item.lines[-1].y - item.lines[0].y) * ratio + (number - len(item.lines) + 1) * leading
        start = units[0].start if units else offset
        end = units[-1].start + units[-1].count if units else start
        line_text = text[start:end]
        line_attrs = tuple(attrs[start:end])
        natural = sum(unit.advance for unit in units) - (item.tracking if units else 0.0)
        right = item.left + item.width
        # Dónde empieza.
        if not reflow:
            x = original.x if original is not None else item.lines[-1].x
            if item.align == "center":
                middle = (original.x + original.width / 2) if original is not None else item.left + item.width / 2
                x = middle - natural / 2
            elif item.align == "right":
                x = right - natural
        elif item.align == "center":
            x = item.left + (item.width - natural) / 2
        elif item.align == "right":
            x = right - natural
        else:
            x = item.left + (item.indent * scale if first else 0.0)
        numbers = set(line_attrs)
        if not numbers:
            numbers = {attrs[min(start, len(attrs) - 1)] if attrs else 0}
        top = y - max(styles[n].ascent * styles[n].size + styles[n].rise for n in numbers)
        bottom = y - min(styles[n].descent * styles[n].size + styles[n].rise for n in numbers)
        # La línea no ha cambiado: sus glifos de antes, cada uno en su sitio.
        reusable = original is not None and bool(line_attrs) and all(self.keeps_font(n, styles[n]) for n in numbers)
        before = original.text.rstrip() if original is not None else ""
        if reusable and line_text.rstrip() == before and line_attrs[:len(before)] == original.attrs[:len(before)]:
            placed, stops = self._reuse(original, len(original.glyphs), len(before), y, styles)
            if placed is not None:
                stops += [stops[-1]] * (len(line_text) + 1 - len(stops))
                return LaidLine(start, end, original.x, y, original.width, stops, placed, top, bottom)
        # Justificado: las líneas que llenaban el ancho lo siguen llenando, repartiendo el hueco entre sus espacios.
        extra = 0.0
        full = (not last) if reflow else (original is not None and original.x + original.width > right - 1.0
                                          and number + 1 < len(item.lines))
        if item.align == "justify" and full and units:
            inner = [unit for unit in units if unit.space]
            if inner:
                room = right - x - natural
                biggest = max(unit.advance for unit in inner)
                if -0.4 * biggest * len(inner) <= room <= 3.0 * biggest * len(inner):
                    extra = room / len(inner)
        pen = x
        placed: list[Placed] = []
        stops: list[float] = []
        begin = 0
        # Si empieza igual que antes, ese principio se deja exactamente como estaba (en las líneas que no se
        # reparten enteras: alineadas a la izquierda).
        if reusable and extra == 0.0 and item.align in ("left", "justify", "ragged"):
            common = 0
            while (common < min(len(line_text), len(original.text)) and line_text[common] == original.text[common]
                   and line_attrs[common] == original.attrs[common]):
                common += 1
            while common > 0 and (original.owners[common - 1] < 0 or (
                    common < len(original.text) and original.owners[common] == original.owners[common - 1])):
                common -= 1  # hasta el final de un glifo de verdad
            skip = 0
            while skip < len(units) and units[skip].start - start < common:
                skip += 1
            whole = skip == 0 or units[skip - 1].start + units[skip - 1].count - start <= common
            if common > 0 and whole:
                count = original.owners[common - 1] + 1
                kept, kept_stops = self._reuse(original, count, common, y, styles)
                if kept:
                    x = original.x
                    placed, stops = kept, kept_stops[:-1]
                    final = original.glyphs[count - 1]
                    pen = final.x + final.advance + item.tracking
                    begin = skip
        for unit in units[begin:]:
            style = styles[unit.style]
            for k in range(unit.count):
                stops.append(pen + unit.advance * k / unit.count)
            if unit.code is not None:
                placed.append(Placed(unit.code, pen, y - style.rise, unit.advance - item.tracking, unit.style,
                                     self._tables[unit.style][1]))
            pen += unit.advance + (extra if unit.space else 0.0)
        finish = pen - item.tracking if (placed or units) else x
        stops.append(max(finish, x))
        return LaidLine(start, end, x, y, max(finish - x, 0.0), stops, placed, top, bottom)

    def _reuse(self, original: TextLine, count: int, chars: int, y: float, styles):
        """Los `count` primeros glifos de la línea original (sus `chars` primeros caracteres), tal cual estaban."""
        placed: list[Placed] = []
        for glyph in original.glyphs[:count]:
            table, xref = self._tables[glyph.style]
            code = table.code_for_glyph(glyph.gid, glyph.text)
            if code is None and not table.complete:
                table = fonts.font_table(self.doc, xref, complete=True)
                code = table.code_for_glyph(glyph.gid, glyph.text)
            if code is None:
                return None, []
            style = styles[glyph.style]
            natural = table.advance(code) * style.size * style.stretch
            placed.append(Placed(code, glyph.x, glyph.y - original.y + y, natural, glyph.style, xref))
        stops: list[float] = []
        pen = original.x
        for position in range(chars):
            owner = original.owners[position]
            if owner >= 0:
                glyph = original.glyphs[owner]
                same = [k for k in range(len(original.owners)) if original.owners[k] == owner]
                stops.append(glyph.x + glyph.advance * same.index(position) / len(same))
                pen = glyph.x + glyph.advance
            else:
                stops.append(pen)
        stops.append(pen)
        return placed, stops


# ======================================================================
# Quitar y escribir
# ======================================================================
def _glyph_marks(page: pymupdf.Page) -> list[tuple[int, int, int, str]]:
    """Cada glifo de la página como (x, y, gid, fuente), para comparar el antes y el después."""
    rotation = page.rotation_matrix
    marks = []
    with _full_font_names():
        trace = _trace(page)
    for span in trace:
        for _ucs, gid, origin, _box in span["chars"]:
            if gid >= 0:
                point = pymupdf.Point(origin) * rotation
                marks.append((round(point.x / _NEAR / 2), round(point.y / _NEAR / 2), gid, span["font"]))
    return marks


def _near(mark: tuple, pool: dict) -> tuple | None:
    """La marca igual o vecina (por el redondeo) que quede en `pool`."""
    x, y, gid, _font = mark
    for dx in (0, -1, 1):
        for dy in (0, -1, 1):
            candidate = (x + dx, y + dy, gid)
            if pool.get(candidate, 0) > 0:
                return candidate
    return None


def _pool(marks: list[tuple]) -> dict:
    pool: dict[tuple, int] = {}
    for x, y, gid, _font in marks:
        pool[(x, y, gid)] = pool.get((x, y, gid), 0) + 1
    return pool


def _item_marks(item: TextItem) -> list[tuple]:
    return [(round(g.x / _NEAR / 2), round(g.y / _NEAR / 2), g.gid, "") for line in item.lines for g in line.glyphs]


def _annots_text(doc: pymupdf.Document, page: pymupdf.Page) -> tuple[str, str, int]:
    """La lista /Annots de la página: (tipo, texto, xref del objeto si es indirecta)."""
    kind, value = doc.xref_get_key(page.xref, "Annots")
    if kind == "xref":
        number = int(value.split()[0])
        return "xref", doc.xref_object(number, compressed=True), number
    return kind, value, 0


def _link_xrefs(page: pymupdf.Page) -> list[int]:
    """Los enlaces de la página, leídos de su lista de anotaciones."""
    return [entry[0] for entry in page.annot_xrefs() if entry[1] == pymupdf.PDF_ANNOT_LINK]


def _remove_glyphs(page: pymupdf.Page, item: TextItem) -> None:
    """Quita del contenido de la página los glifos del elemento, y nada más."""
    doc = page.parent
    stream.write(page, stream.read(page))  # un flujo propio: MuPDF lo reescribe, y otra página puede compartirlo
    # Lo que la censura de MuPDF se llevaría por delante sin que nadie lo haya pedido: las censuras pendientes
    # que ya hubiera (se aplicarían) y los enlaces que tocan el texto (los borra).
    pending = [annot.xref for annot in page.annots(types=(pymupdf.PDF_ANNOT_REDACT,))]
    for xref in pending:
        doc.xref_set_key(xref, "Subtype", "/BlackPDFPending")
    links = [(xref, doc.xref_object(xref, compressed=True)) for xref in _link_xrefs(page)]
    matrix = to_pdf_matrix(page)
    quads: list[str] = []
    bounds = pymupdf.Rect()
    for line in item.lines:
        for glyph in line.glyphs:
            cx, cy = glyph.cx, glyph.cy
            rect = (pymupdf.Rect(cx - _EPS, cy - _EPS, cx + _EPS, cy + _EPS) * matrix).normalize()
            bounds = pymupdf.Rect(rect) if not quads else bounds | rect
            quads.append("%s %s %s %s %s %s %s %s" % tuple(stream.number(v) for v in (
                rect.x0, rect.y1, rect.x1, rect.y1, rect.x0, rect.y0, rect.x1, rect.y0)))
    try:
        if quads:
            # Una sola censura con un recuadro por glifo (una anotación por glifo tarda diez veces más).
            annot = page.add_redact_annot(pymupdf.Rect(0, 0, 1, 1), fill=False, cross_out=False)
            doc.xref_set_key(annot.xref, "QuadPoints", "[%s]" % " ".join(quads))
            doc.xref_set_key(annot.xref, "Rect", "[%s %s %s %s]" % tuple(stream.number(v) for v in bounds))
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE, graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                              text=pymupdf.PDF_REDACT_TEXT_REMOVE)
    finally:
        for xref in pending:
            doc.xref_set_key(xref, "Subtype", "/Redact")
    alive = set(_link_xrefs(page))  # no `get_links()`: tras la censura su lista en memoria ya no casa y falla
    lost = [(xref, source) for xref, source in links if xref not in alive]
    if lost:
        for xref, source in lost:
            doc.update_object(xref, source)
        kind, value, number = _annots_text(doc, page)
        refs = " ".join(f"{xref} 0 R" for xref, _source in lost)
        merged = (value.strip()[:-1] + " " + refs + "]") if kind in ("array", "xref") and value.strip().endswith("]") \
            else "[" + refs + "]"
        if kind == "xref":
            doc.update_object(number, merged)
        else:
            doc.xref_set_key(page.xref, "Annots", merged)


def _resource_names(page: pymupdf.Page) -> dict[int, str]:
    return {font[0]: font[4] for font in page.get_fonts(full=True) if font[-1] == 0}


def _emit(page: pymupdf.Page, layout: Layout) -> bytes:
    """El trozo de flujo de contenido que pinta `layout`."""
    doc = page.parent
    matrix = to_pdf_matrix(page)
    names = _resource_names(page)
    tables = {}
    parts: list[str] = ["q", "BT"]
    state: tuple | None = None
    run: list[Placed] = []

    def flush() -> None:
        if not run:
            return
        style = layout.styles[run[0].style]
        table = tables[run[0].xref]
        unit = style.size * style.stretch / 1000.0
        origin = pymupdf.Point(run[0].x, run[0].y) * matrix
        parts.append("%s %s %s %s %s %s Tm" % (
            stream.number(matrix.a), stream.number(matrix.b), stream.number(-matrix.c), stream.number(-matrix.d),
            stream.number(origin.x, 6), stream.number(origin.y, 6)))
        pieces: list[str] = []
        codes: list[str] = []
        pen = run[0].x
        for position, glyph in enumerate(run):
            codes.append(table.hex(glyph.code))
            pen += glyph.advance
            if position + 1 < len(run):
                adjust = (pen - run[position + 1].x) / unit
                if abs(adjust) > 0.004:
                    pieces.append("<%s>" % "".join(codes))
                    pieces.append(stream.number(round(adjust, 3)))
                    codes = []
                    pen = run[position + 1].x
        pieces.append("<%s>" % "".join(codes))
        parts.append("[%s] TJ" % " ".join(pieces))
        run.clear()

    for line in layout.lines:
        for glyph in line.placed:
            style = layout.styles[glyph.style]
            key = (glyph.xref, glyph.style, round(glyph.y, 3))
            if key != state:
                flush()
                if glyph.xref not in tables:
                    tables[glyph.xref] = fonts.font_table(doc, glyph.xref)
                name = names.get(glyph.xref)
                if name is None:
                    name = "%sF%d" % (fonts.RESOURCE_PREFIX, glyph.xref)
                    doc.xref_set_key(page.xref, "Resources/Font/" + name, f"{glyph.xref} 0 R")
                    names[glyph.xref] = name
                if state is None or state[:2] != key[:2]:
                    parts.append("/%s %s Tf %s Tz %s %s %s rg" % (
                        name, stream.number(style.size), stream.number(style.stretch * 100),
                        stream.number(style.color[0]), stream.number(style.color[1]), stream.number(style.color[2])))
                    if style.opacity < 0.999:
                        alpha = "%sA%d" % (fonts.RESOURCE_PREFIX, round(style.opacity * 1000))
                        doc.xref_set_key(page.xref, "Resources/ExtGState/" + alpha,
                                         "<</ca %s>>" % stream.number(style.opacity))
                        parts.append("/%s gs" % alpha)
                state = key
            run.append(glyph)
    flush()
    parts += ["ET", "Q"]
    return "\n".join(parts).encode("latin-1")


def _write(page: pymupdf.Page, item: TextItem, layout: Layout | None) -> None:
    """Quita el elemento y escribe `layout` (None: solo lo quita). Comprueba que en la página no ha cambiado nada más."""
    before = _glyph_marks(page)
    try:
        _remove_glyphs(page, item)
        expected = _pool(before)
        for mark in _item_marks(item):
            found = _near(mark, expected)
            if found is None:
                raise ContentEditError("el texto ya no está en la página", reason="stale")
            expected[found] -= 1
        remaining = _pool(_glyph_marks(page))
        if sum(remaining.values()) != sum(expected.values()):
            raise ContentEditError("no se ha podido quitar el texto sin tocar el resto", reason="failed")
        for (x, y, gid), count in expected.items():
            for _ in range(count):
                found = _near((x, y, gid, ""), remaining)
                if found is None:
                    raise ContentEditError("no se ha podido quitar el texto sin tocar el resto", reason="failed")
                remaining[found] -= 1
        placed = [glyph for line in layout.lines for glyph in line.placed] if layout is not None else []
        if placed:
            stream.append(page, _emit(page, layout))
            after = _pool(_glyph_marks(page))
            wrong = sum(after.values()) != sum(expected.values()) + len(placed)
            for glyph in placed:
                gid = fonts.font_table(page.parent, glyph.xref).codes[glyph.code][1]
                found = None if wrong else _near((round(glyph.x / _NEAR / 2), round(glyph.y / _NEAR / 2), gid, ""), after)
                if found is None:
                    raise ContentEditError("el texto escrito no es el esperado", reason="failed")
                after[found] -= 1
    except (RuntimeError, ValueError, mupdf.FzErrorBase) as error:
        raise ContentEditError(str(error), reason="failed") from error


def _checked(page: pymupdf.Page, item: TextItem, rewrite: bool = True) -> TextItem:
    current = find_item(page, item)
    if not (current.editable if rewrite else current.movable):
        raise ContentEditError("este texto no se puede editar", reason=current.reason or "font")
    return current


def restyle(style: TextStyle, *, size: float | None = None, color: Color | None = None, bold: bool | None = None,
            italic: bool | None = None) -> TextStyle:
    """El estilo con otro tamaño, color, negrita o cursiva."""
    changes: dict = {}
    if size is not None:
        changes["size"] = min(max(float(size), MIN_SIZE), MAX_SIZE)
        changes["rise"] = style.rise * changes["size"] / style.size if style.size else style.rise
    if color is not None:
        changes["color"] = tuple(float(v) for v in color[:3])
    if bold is not None:
        changes["bold"] = bool(bold)
    if italic is not None:
        changes["italic"] = bool(italic)
    return replace(style, **changes) if changes else style


def restyled(item: TextItem, styles: tuple[TextStyle, ...] | None = None, *, size: float | None = None,
             color: Color | None = None, bold: bool | None = None, italic: bool | None = None) -> tuple[TextStyle, ...]:
    """Los estilos del elemento con el cambio aplicado a todos. El tamaño es el de la letra que más hay: las demás
    (un superíndice, un título dentro del párrafo) cambian en proporción."""
    current = tuple(styles) if styles is not None else item.styles
    factor = None
    if size is not None:
        base = item.style.size if styles is None else _dominant(item, current).size
        factor = min(max(float(size), MIN_SIZE), MAX_SIZE) / base if base else 1.0
    return tuple(restyle(style, size=style.size * factor if factor is not None else None, color=color, bold=bold,
                         italic=italic) for style in current)


def _dominant(item: TextItem, styles: tuple[TextStyle, ...]) -> TextStyle:
    counts: dict[int, int] = {}
    for line in item.lines:
        for attr in line.attrs:
            counts[attr] = counts.get(attr, 0) + 1
    return styles[max(counts, key=counts.get)] if counts else styles[0]


def _scale(item: TextItem, styles: tuple[TextStyle, ...]) -> float:
    base = item.style.size
    return _dominant(item, styles).size / base if base else 1.0


def _layout(composer: _Composer, text: str | None, attrs, styles, dx: float, dy: float) -> Layout:
    item = composer.item
    own_text, own_attrs = composer.editing_text()
    styles = tuple(styles) if styles is not None else item.styles
    if text is None:
        text, attrs = own_text, own_attrs
    elif attrs is None:
        attrs = spread_attrs(own_text, own_attrs, text)
    return composer.compose(text, tuple(attrs), styles, dx=dx, dy=dy, scale=_scale(item, styles))


def layout_text(page: pymupdf.Page, item: TextItem, text: str | None = None, attrs: tuple[int, ...] | None = None,
                styles: tuple[TextStyle, ...] | None = None, *, dx: float = 0.0, dy: float = 0.0) -> Layout:
    """Cómo quedaría el elemento con ese texto y esos estilos. Sin `text`, el suyo. No cambia el contenido de la
    página, pero puede añadir al documento la fuente de repuesto que haga falta."""
    return _layout(_Composer(page, item), text, attrs, styles, dx, dy)


def spread_attrs(old_text: str, old_attrs: tuple[int, ...], new_text: str) -> tuple[int, ...]:
    """El estilo de cada carácter de `new_text`: lo que no cambia por delante y por detrás conserva el suyo, y lo
    nuevo de en medio toma el del carácter anterior."""
    if not old_attrs:
        return tuple(0 for _ in new_text)
    head = 0
    while head < min(len(old_text), len(new_text)) and old_text[head] == new_text[head]:
        head += 1
    tail = 0
    while (tail < min(len(old_text), len(new_text)) - head
           and old_text[len(old_text) - 1 - tail] == new_text[len(new_text) - 1 - tail]):
        tail += 1
    fill = old_attrs[head - 1] if head > 0 else old_attrs[0]
    middle = len(new_text) - head - tail
    return tuple(old_attrs[:head]) + (fill,) * middle + tuple(old_attrs[len(old_attrs) - tail:] if tail else ())


def replace_text(page: pymupdf.Page, item: TextItem, text: str | None = None, attrs: tuple[int, ...] | None = None,
                 styles: tuple[TextStyle, ...] | None = None, *, dx: float = 0.0, dy: float = 0.0) -> Layout:
    """Cambia el texto del elemento (o, sin `text`, solo sus estilos o su sitio) y devuelve cómo ha quedado.

    El texto de antes se quita del contenido de la página (no se tapa) y el nuevo se escribe en su lugar con la
    misma fuente; si a esta le falta alguna letra, con una parecida (`Layout.substituted`). Vacío, lo borra."""
    current = _checked(page, item, rewrite=text is not None or styles is not None)
    if text is not None and not text.strip():
        _write(page, current, None)
        return Layout("", [], pymupdf.Rect(current.rect), current.styles)
    layout = layout_text(page, current, text, attrs, styles, dx=dx, dy=dy)
    _write(page, current, layout)
    return layout


def move_text(page: pymupdf.Page, item: TextItem, dx: float, dy: float) -> pymupdf.Rect:
    """Mueve el texto (dx, dy) puntos. Queda letra por letra como estaba, solo que en otro sitio."""
    return replace_text(page, item, dx=dx, dy=dy).rect


def delete_text(page: pymupdf.Page, item: TextItem) -> None:
    """Quita el texto del contenido de la página. Vale también para el que no se puede editar."""
    _write(page, find_item(page, item), None)


def restyle_text(page: pymupdf.Page, item: TextItem, *, size: float | None = None, color: Color | None = None,
                 bold: bool | None = None, italic: bool | None = None) -> Layout:
    """Cambia el tamaño, el color, la negrita o la cursiva de todo el elemento."""
    current = _checked(page, item)
    return replace_text(page, current, styles=restyled(current, size=size, color=color, bold=bold, italic=italic))


# ======================================================================
# Ver cómo va a quedar mientras se escribe
# ======================================================================
class TextPreview:
    """Una copia aparte de la página, sin el texto elegido, para pintar cómo queda mientras se escribe: lo mismo
    que se guardará, con las mismas fuentes. El documento de verdad no se toca hasta `replace_text`."""

    def __init__(self, page: pymupdf.Page, item: TextItem):
        self.doc = pymupdf.open()
        try:
            self.doc.insert_pdf(page.parent, from_page=page.number, to_page=page.number, widgets=False)
            self.page = self.doc[0]
            self.item = find_item(self.page, item)
            if not self.item.editable:
                raise ContentEditError("este texto no se puede editar", reason=self.item.reason or "font")
            self._composer = _Composer(self.page, self.item)
            self.text, self.attrs = self._composer.editing_text()
            self.reflow = self._composer.reflows()
            self.styles = self.item.styles
            _write(self.page, self.item, None)
            self._base = stream.read(self.page)
            self._xref = stream.write(self.page, self._base)
        except BaseException:
            self.doc.close()
            raise

    def layout(self, text: str | None = None, attrs: tuple[int, ...] | None = None,
               styles: tuple[TextStyle, ...] | None = None, *, dx: float = 0.0, dy: float = 0.0) -> Layout:
        return _layout(self._composer, text, attrs, styles, dx, dy)

    def pixmap(self, layout: Layout | None, clip: pymupdf.Rect, zoom: float) -> pymupdf.Pixmap:
        """La zona `clip` de la página con `layout` escrito (None: sin el texto)."""
        written = layout is not None and any(line.placed for line in layout.lines)
        if written:
            self.doc.update_stream(self._xref, stream.wrapped(self._base) + b"\n" + _emit(self.page, layout))
        try:
            return self.page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False)
        finally:
            if written:
                self.doc.update_stream(self._xref, self._base)

    def close(self) -> None:
        if not self.doc.is_closed:
            self.doc.close()
