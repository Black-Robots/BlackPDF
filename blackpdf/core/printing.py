"""Impresión vectorial: qué hay que dibujar de cada página, sin Qt.

MuPDF convierte la página (con sus anotaciones, sus formularios y solo las capas que se ven) en
SVG: el texto como trazados y los sombreados como imágenes. Ese SVG usa siempre el mismo puñado
de elementos, y aquí se traduce a una lista de órdenes de dibujo sencillas que la interfaz pinta
con QPainter sobre la impresora; así el texto y las líneas salen nítidos a cualquier resolución.
QtSvg no sirve para eso: no respeta los recortes (clip-path) y su motor PDF traza cada relleno
con un borde fantasma.

Lo que el SVG solo puede expresar con modos de fusión (el resaltador), máscaras suaves o patrones
se imprime como imagen solo en su zona («parches»). Si los parches ocupan media página, si aparece
algo que no se sabe traducir o una imagen enorme, la página entera va como imagen, como antes.

Órdenes de `Drawing.ops` (coordenadas del SVG: la página visible multiplicada por `SVG_SCALE`):
    ("save",) / ("restore",)
    ("transform", matriz)                       se añade a la transformación actual
    ("opacity", alfa)                           multiplica la opacidad actual
    ("clip", clave)                             recorta con `clips[clave]`
    ("fill", ruta, matriz|None, rgb, alfa, par_impar)
    ("stroke", ruta, matriz|None, rgb, alfa, Pen)
    ("image", imagen, matriz|None, (x, y, ancho, alto))
    ("stencil", máscara, matriz|None, (x, y, ancho, alto), rgb, alfa)      máscara de 1 bit pintada de un color
    ("masked", imagen, máscara, matriz|None, (x, y, ancho, alto))   imagen con su máscara de luminancia
Las matrices son (a, b, c, d, e, f) como en SVG: x' = a·x + c·y + e, y' = b·x + d·y + f.
"""

from __future__ import annotations

import base64
import re
import struct
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import NamedTuple

import pymupdf

from .comments import hidden_comments

SVG_SCALE = 4.0
"""Los sombreados que MuPDF pasa a imagen salen a 72 × 4 = 288 ppp."""
MAX_SVG_CHARS = 64 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
"""Qt no lee imágenes de más de 256 MB; con margen, lo que pase de aquí va como imagen de página."""
MAX_PATCH_SHARE = 0.5
MAX_PATCHES = 400
PATCH_MARGIN = 1.0
"""Puntos alrededor de cada parche, para que no se vea la costura."""

Matrix = tuple[float, float, float, float, float, float]
RGB = tuple[int, int, int]


class Pen(NamedTuple):
    width: float
    """0: la línea más fina que dé la impresora (una línea de grosor 0 en el PDF)."""
    cap: str
    join: str
    miter: float
    dashes: tuple[float, ...]
    offset: float


@dataclass
class Drawing:
    width: float
    height: float
    ops: list[tuple] = field(default_factory=list)
    paths: dict[str, list[tuple]] = field(default_factory=dict)
    """("M", x, y), ("L", x, y), ("C", x1, y1, x2, y2, x, y) o ("Z",)."""
    clips: dict[str, list[tuple[str, Matrix | None, bool]]] = field(default_factory=dict)
    """Rutas (clave, matriz, par_impar) cuya unión es el recorte."""
    images: dict[str, bytes] = field(default_factory=dict)
    """PNG o JPEG."""
    skipped: list[pymupdf.Rect] = field(default_factory=list)
    """Zonas (en coordenadas del SVG) que no se dibujan aquí y van como imagen."""


@dataclass
class PagePlan:
    drawing: Drawing | None
    """None: la página entera va como imagen."""
    patches: list[pymupdf.Rect]
    """Zonas en coordenadas visibles de la página que van como imagen encima del dibujo."""
    reason: str = ""
    """Por qué la página (o parte) va como imagen; vacío si todo es vectorial."""


class Unsupported(Exception):
    """El SVG lleva algo que no se sabe traducir: la página va como imagen."""


def plan_page(page: pymupdf.Page, scale: float = SVG_SCALE) -> PagePlan:
    """Cómo imprimir la página: dibujo vectorial con parches, o imagen entera."""
    try:
        with hidden_comments(page):  # los comentarios no se imprimen
            svg = page.get_svg_image(matrix=pymupdf.Matrix(scale, scale), text_as_path=True)
    except Exception as exc:
        return PagePlan(None, [], f"svg: {exc}")
    if len(svg) > MAX_SVG_CHARS:
        return PagePlan(None, [], "svg enorme")
    try:
        drawing = parse_svg(svg)
    except Unsupported as exc:
        return PagePlan(None, [], str(exc))
    except Exception as exc:  # un SVG raro nunca debe impedir imprimir: esa página va como imagen
        return PagePlan(None, [], f"svg ilegible: {exc!r}")
    if len(drawing.skipped) > 4 * MAX_PATCHES:
        return PagePlan(None, [], "demasiadas zonas como imagen")
    patches = merge_rects([r * (1 / scale) for r in drawing.skipped], page.rect, PATCH_MARGIN)
    if len(patches) > MAX_PATCHES or sum(r.width * r.height for r in patches) > MAX_PATCH_SHARE * page.rect.width * page.rect.height:
        return PagePlan(None, [], "demasiada zona como imagen")
    return PagePlan(drawing, patches, "parches" if patches else "")


def render_area(page: pymupdf.Page, dpi: float, clip: pymupdf.Rect | None = None) -> pymupdf.Pixmap:
    """La página (o una zona, en coordenadas visibles) como imagen RGB, con anotaciones y las capas que se ven.

    La imagen cubre `pix.irect` / (dpi / 72) en coordenadas de la página (el recorte se redondea hacia fuera).
    """
    zoom = max(dpi, 1.0) / 72
    with hidden_comments(page):
        return page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False, annots=True)


def merge_rects(rects: list[pymupdf.Rect], bounds: pymupdf.Rect, margin: float = 0.0) -> list[pymupdf.Rect]:
    """Une las zonas que se tocan (con margen) y las recorta a la página."""
    pending = [pymupdf.Rect(r.x0 - margin, r.y0 - margin, r.x1 + margin, r.y1 + margin) & bounds for r in rects]
    pending = [r for r in pending if not r.is_empty]
    merged: list[pymupdf.Rect] = []
    while pending:
        current = pending.pop()
        grown = True
        while grown:
            grown = False
            for other in pending[:]:
                if current.intersects(other):
                    current |= other
                    pending.remove(other)
                    grown = True
            for other in merged[:]:
                if current.intersects(other):
                    current |= other
                    merged.remove(other)
                    grown = True
        merged.append(current)
    return merged


# ======================================================================
# Traducción del SVG
# ======================================================================
_NUMBER = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_COMMAND = re.compile(r"([A-Za-z])([^A-Za-z]*)")
_DATA_TEXT = re.compile(r' data-text="[^"]*"')
_NAMED = {"black": (0, 0, 0), "white": (255, 255, 255)}
_STYLE = {"fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin",
          "stroke-miterlimit", "stroke-dasharray", "stroke-dashoffset", "stroke-opacity"}
_ALLOWED = {
    "svg": {"version", "width", "height", "viewBox", "xmlns"},
    "g": {"transform", "clip-path", "mask", "opacity", "style", "id", "groupmode", "label"},
    "path": _STYLE | {"transform", "d", "id"},
    "use": _STYLE | {"transform", "href", "x", "y", "width", "height", "id"},
    "image": {"transform", "x", "y", "width", "height", "href", "id"},
    "rect": _STYLE | {"transform", "x", "y", "width", "height", "mask", "id"},
}
_DEFINITIONS = {"defs", "clipPath", "mask", "pattern", "symbol"}
IDENTITY = pymupdf.Matrix(1, 0, 0, 1, 0, 0)
"""Ojo: `pymupdf.Matrix()` sin argumentos es la matriz cero, no la identidad."""


def parse_svg(svg: str) -> Drawing:
    """Traduce el SVG de una página (el que escribe MuPDF) a órdenes de dibujo."""
    return _Parser(svg).run()


def parse_path(d: str) -> list[tuple]:
    """Los datos de una ruta SVG como segmentos absolutos M/L/C/Z."""
    segments: list[tuple] = []
    x = y = sx = sy = 0.0
    for letter, args in _COMMAND.findall(d):
        values = [float(v) for v in _NUMBER.findall(args)]
        command = letter.upper()
        relative = letter.islower()
        if command == "Z":
            segments.append(("Z",))
            x, y = sx, sy
            continue
        size = {"M": 2, "L": 2, "H": 1, "V": 1, "C": 6}.get(command)
        if size is None:
            raise Unsupported(f"orden de ruta {letter}")
        if not values or len(values) % size:
            raise Unsupported(f"ruta mal formada: {letter}")
        for i in range(0, len(values), size):
            chunk = values[i:i + size]
            if command == "H":
                x = chunk[0] + (x if relative else 0)
                segments.append(("L", x, y))
            elif command == "V":
                y = chunk[0] + (y if relative else 0)
                segments.append(("L", x, y))
            elif command == "C":
                if relative:
                    chunk = [v + (x if j % 2 == 0 else y) for j, v in enumerate(chunk)]
                segments.append(("C", *chunk))
                x, y = chunk[4], chunk[5]
            else:
                nx, ny = chunk
                if relative:
                    nx, ny = nx + x, ny + y
                if command == "M" and i == 0:
                    segments.append(("M", nx, ny))
                    sx, sy = nx, ny
                else:
                    segments.append(("L", nx, ny))
                x, y = nx, ny
    return segments


def image_size(data: bytes) -> tuple[int, int]:
    """Ancho y alto en píxeles de un PNG o un JPEG, leyendo solo la cabecera."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return struct.unpack(">II", data[16:24])
    if data.startswith(b"\xff\xd8"):
        pos = 2
        while pos + 9 < len(data):
            if data[pos] != 0xFF:
                pos += 1
                continue
            marker = data[pos + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7 or marker == 0xFF:
                pos += 1 if marker == 0xFF else 2
                continue
            length = struct.unpack(">H", data[pos + 2:pos + 4])[0]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                height, width = struct.unpack(">HH", data[pos + 5:pos + 9])
                return width, height
            pos += 2 + length
    raise Unsupported("imagen en un formato inesperado")


def _tag(el: ET.Element) -> str:
    return el.tag.rsplit("}", 1)[-1]


def _matrix(text: str | None) -> pymupdf.Matrix | None:
    if not text:
        return None
    name, _, rest = text.strip().partition("(")
    values = [float(v) for v in _NUMBER.findall(rest)]
    if name.strip() != "matrix" or len(values) != 6:
        raise Unsupported(f"transformación {text[:40]}")
    return pymupdf.Matrix(*values)


def _tuple(m: pymupdf.Matrix | None) -> Matrix | None:
    return None if m is None else (m.a, m.b, m.c, m.d, m.e, m.f)


def _color(text: str) -> RGB:
    text = text.strip()
    if text in _NAMED:
        return _NAMED[text]
    if text.startswith("#") and len(text) == 7:
        return int(text[1:3], 16), int(text[3:5], 16), int(text[5:7], 16)
    if text.startswith("#") and len(text) == 4:
        return tuple(int(c * 2, 16) for c in text[1:])  # type: ignore[return-value]
    raise Unsupported(f"color {text[:20]}")


def _reference(text: str) -> str:
    match = re.fullmatch(r"\s*url\(#([^)]+)\)\s*", text)
    if not match:
        raise Unsupported(f"referencia {text[:30]}")
    return match.group(1)


def _number(attrs: dict[str, str], key: str, default: float = 0.0) -> float:
    value = attrs.get(key)
    if value is None:
        return default
    if value.endswith("%"):
        raise Unsupported("medida en porcentaje")
    return float(value)


class _Parser:
    def __init__(self, svg: str):
        self.root = ET.fromstring(_DATA_TEXT.sub("", svg))
        if _tag(self.root) != "svg":
            raise Unsupported("no es un SVG")
        attrs = self._attrs(self.root)
        box = [float(v) for v in _NUMBER.findall(attrs.get("viewBox", ""))]
        if len(box) != 4 or box[0] or box[1]:
            raise Unsupported("viewBox inesperado")
        self.drawing = Drawing(box[2], box[3])
        self.canvas = pymupdf.Rect(0, 0, box[2], box[3])
        self.ids = {el.get("id"): el for el in self.root.iter() if el.get("id")}
        self.bboxes: dict[str, pymupdf.Rect] = {}
        self.counter = 0
        self.depth = 0

    def run(self) -> Drawing:
        for child in self.root:
            if _tag(child) not in _DEFINITIONS:
                self._draw(child, IDENTITY, self.canvas, {})
        return self.drawing

    # --- utilidades --------------------------------------------------
    def _attrs(self, el: ET.Element) -> dict[str, str]:
        tag = _tag(el)
        allowed = _ALLOWED.get(tag)
        if allowed is None:
            raise Unsupported(f"elemento <{tag}>")
        attrs = {key.rsplit("}", 1)[-1]: value for key, value in el.attrib.items()}
        unknown = set(attrs) - allowed
        if unknown:
            raise Unsupported(f"atributo {sorted(unknown)[0]} en <{tag}>")
        return attrs

    def _key(self, prefix: str) -> str:
        self.counter += 1
        return f"_{prefix}{self.counter}"

    def _path(self, el: ET.Element, attrs: dict[str, str]) -> str:
        key = attrs.get("id") or self._key("p")
        if key not in self.drawing.paths:
            self.drawing.paths[key] = parse_path(attrs.get("d", ""))
        return key

    def _bbox(self, key: str) -> pymupdf.Rect:
        box = self.bboxes.get(key)
        if box is None:
            xs: list[float] = []
            ys: list[float] = []
            for segment in self.drawing.paths[key]:
                xs.extend(segment[1::2])
                ys.extend(segment[2::2])
            box = pymupdf.Rect(min(xs), min(ys), max(xs), max(ys)) if xs else pymupdf.Rect()
            self.bboxes[key] = box
        return box

    def _image(self, attrs: dict[str, str]) -> str:
        href = attrs.get("href", "")
        key = attrs.get("id") or self._key("i")
        if key in self.drawing.images:
            return key
        head, _, payload = href.partition(",")
        if not head.startswith("data:image/") or not head.endswith(";base64"):
            raise Unsupported("imagen que no va incrustada")
        data = base64.b64decode("".join(payload.split()))
        width, height = image_size(data)
        if width * height > MAX_IMAGE_PIXELS:
            raise Unsupported("imagen enorme")
        self.drawing.images[key] = data
        return key

    def _box(self, attrs: dict[str, str]) -> tuple[float, float, float, float]:
        return (_number(attrs, "x"), _number(attrs, "y"), _number(attrs, "width"), _number(attrs, "height"))

    def _skip(self, el: ET.Element, ctm: pymupdf.Matrix, clip: pymupdf.Rect) -> None:
        area = self._bounds(el, ctm) & clip
        if not area.is_empty:
            self.drawing.skipped.append(area)

    # --- dibujo ------------------------------------------------------
    def _draw(self, el: ET.Element, ctm: pymupdf.Matrix, clip: pymupdf.Rect, inherit: dict[str, str]) -> None:
        """`inherit`: relleno y trazo que llegan de un <use> (los glifos Type3 sin color propio)."""
        tag = _tag(el)
        if tag == "g":
            self._group(el, ctm, clip, inherit)
        elif tag == "path":
            attrs = self._attrs(el)
            self._shape(el, self._path(el, attrs), {**inherit, **attrs}, ctm, clip)
        elif tag == "use":
            self._use(el, ctm, clip, inherit)
        elif tag == "image":
            attrs = self._attrs(el)
            self.drawing.ops.append(("image", self._image(attrs), _tuple(_matrix(attrs.get("transform"))),
                                     self._box(attrs)))
        elif tag == "rect":
            self._rect(el, ctm, clip, inherit)
        elif tag in _DEFINITIONS:
            return
        else:
            raise Unsupported(f"elemento <{tag}>")

    def _group(self, el: ET.Element, ctm: pymupdf.Matrix, clip: pymupdf.Rect, inherit: dict[str, str]) -> None:
        attrs = self._attrs(el)
        style = attrs.get("style", "").strip().rstrip(";")
        if style:
            if not style.startswith("mix-blend-mode:"):
                raise Unsupported(f"estilo {style[:40]}")
            if style.split(":", 1)[1].strip() != "normal":
                self._skip(el, ctm, clip)
                return
        matrix = _matrix(attrs.get("transform"))
        inner = matrix * ctm if matrix else ctm
        opacity = float(attrs.get("opacity", 1))
        if opacity <= 0:
            return
        if opacity < 1 and not self._lone_shape(el):
            # La opacidad de un grupo se aplica al grupo ya compuesto; QPainter solo sabe aplicarla a
            # cada elemento, y donde se solapasen saldría distinto.
            self._skip(el, ctm, clip)
            return
        clips = [_reference(attrs["clip-path"])] if "clip-path" in attrs else []
        if "mask" in attrs:
            mask = _reference(attrs["mask"])
            if self._masked_group(el, attrs, mask, matrix):
                return
            mask_clips = self._mask_as_clip(mask)
            if mask_clips is None:
                self._skip(el, ctm, clip)
                return
            clips.extend(mask_clips)
        ops = self.drawing.ops
        ops.append(("save",))
        if matrix:
            ops.append(("transform", _tuple(matrix)))
        for key in clips:
            clip = clip & (self._clip(key) * inner)
            ops.append(("clip", key))
        if opacity < 1:
            ops.append(("opacity", opacity))
        if not clip.is_empty:
            for child in el:
                self._draw(child, inner, clip, inherit)
        ops.append(("restore",))

    def _lone_shape(self, el: ET.Element) -> bool:
        """Si el grupo dibuja una sola cosa que no se pisa a sí misma: una imagen, o una forma con solo relleno o solo trazo."""
        children = [child for child in el if _tag(child) not in _DEFINITIONS]
        if len(children) != 1:
            return False
        child = children[0]
        tag = _tag(child)
        attrs = {k.rsplit("}", 1)[-1]: v for k, v in child.attrib.items()}
        if tag == "g":
            return set(attrs) <= {"transform", "id"} and self._lone_shape(child)
        if tag == "image":
            return True
        if tag == "use":
            target = self.ids.get(attrs.get("href", "").lstrip("#"))
            if target is None or _tag(target) != "path":
                return False
        elif tag not in ("path", "rect"):
            return False
        return "mask" not in attrs and (attrs.get("fill", "black") == "none" or attrs.get("stroke", "none") == "none")

    def _mask_as_clip(self, key: str) -> list[str] | None:
        """Una máscara de luminancia hecha solo de formas blancas y opacas es un recorte.

        Así escribe MuPDF el texto que se usa como recorte (modo 7): mejor recortar en vectorial.
        Devuelve los recortes que hay que aplicar (las formas y, si la máscara la tiene, su región).
        """
        clip_key = f"mask:{key}"
        region_key = f"maskregion:{key}"
        if clip_key in self.drawing.clips:
            return [clip_key, region_key] if region_key in self.drawing.clips else [clip_key]
        mask = self.ids.get(key)
        if mask is None or _tag(mask) != "mask":
            raise Unsupported("máscara rota")
        attrs = {k.rsplit("}", 1)[-1]: v for k, v in mask.attrib.items()}
        if (set(attrs) - {"id", "mask-type", "x", "y", "width", "height", "maskUnits", "maskContentUnits"}
                or attrs.get("mask-type", "luminance") != "luminance"
                or attrs.get("maskContentUnits", "userSpaceOnUse") != "userSpaceOnUse"
                or ("x" in attrs and attrs.get("maskUnits") != "userSpaceOnUse")):
            return None
        parts: list[tuple[str, Matrix | None, bool]] = []
        if not self._white_shapes(mask, IDENTITY, parts) or not parts:
            return None
        bounds = pymupdf.Rect()
        for path, matrix, _evenodd in parts:
            bounds |= self._bbox(path) * pymupdf.Matrix(*matrix)
        self.drawing.clips[clip_key] = parts
        self.bboxes[f"clip:{clip_key}"] = bounds
        if "x" not in attrs:
            return [clip_key]
        x, y, w, h = self._box(attrs)
        self.drawing.paths[region_key] = [("M", x, y), ("L", x + w, y), ("L", x + w, y + h), ("L", x, y + h), ("Z",)]
        self.drawing.clips[region_key] = [(region_key, None, False)]
        self.bboxes[f"clip:{region_key}"] = pymupdf.Rect(x, y, x + w, y + h)
        return [clip_key, region_key]

    def _white_shapes(self, el: ET.Element, matrix: pymupdf.Matrix, parts: list) -> bool:
        for child in el:
            tag = _tag(child)
            if tag in _DEFINITIONS:
                continue
            attrs = {k.rsplit("}", 1)[-1]: v for k, v in child.attrib.items()}
            local = _matrix(attrs.get("transform"))
            inner = local * matrix if local else matrix
            if tag == "g":
                if set(attrs) - {"transform", "id"} or not self._white_shapes(child, inner, parts):
                    return False
                continue
            if (set(attrs) - {"transform", "d", "id", "fill", "fill-rule", "href", "x", "y"}
                    or attrs.get("fill", "black").strip() not in ("#ffffff", "#fff", "white")):
                return False
            if tag == "path":
                path = self._path(child, attrs)
            elif tag == "use":
                target = self.ids.get(attrs.get("href", "").lstrip("#"))
                if target is None or _tag(target) != "path":
                    return False
                target_attrs = self._attrs(target)
                if set(target_attrs) - {"id", "d", "transform"}:
                    return False
                path = self._path(target, target_attrs)
                own = _matrix(target_attrs.get("transform"))
                inner = pymupdf.Matrix(1, 0, 0, 1, _number(attrs, "x"), _number(attrs, "y")) * inner
                inner = own * inner if own else inner
            else:
                return False
            parts.append((path, _tuple(inner), attrs.get("fill-rule", "nonzero").strip() == "evenodd"))
        return True

    def _shape(self, el: ET.Element, key: str, attrs: dict[str, str], ctm: pymupdf.Matrix,
               clip: pymupdf.Rect, extra: pymupdf.Matrix | None = None) -> None:
        matrix = _matrix(attrs.get("transform"))
        if extra is not None:
            matrix = extra * matrix if matrix else extra
        fill = attrs.get("fill", "black").strip()
        stroke = attrs.get("stroke", "none").strip()
        if fill.startswith("url(") or stroke.startswith("url("):
            self._skip(el, ctm, clip)
            return
        if not self.drawing.paths[key]:  # el glifo del espacio
            return
        ops = self.drawing.ops
        if fill != "none":
            alpha = float(attrs.get("fill-opacity", 1))
            if alpha > 0:
                ops.append(("fill", key, _tuple(matrix), _color(fill), min(alpha, 1.0),
                            attrs.get("fill-rule", "nonzero").strip() == "evenodd"))
        if stroke != "none":
            alpha = float(attrs.get("stroke-opacity", 1))
            if alpha > 0:
                ops.append(("stroke", key, _tuple(matrix), _color(stroke), min(alpha, 1.0), self._pen(attrs)))

    def _pen(self, attrs: dict[str, str]) -> Pen:
        dashes = attrs.get("stroke-dasharray", "none").strip()
        values = () if dashes == "none" else tuple(abs(float(v)) for v in _NUMBER.findall(dashes))
        if values and not any(values):
            values = ()
        return Pen(float(attrs.get("stroke-width", 0)), attrs.get("stroke-linecap", "butt").strip(),
                   attrs.get("stroke-linejoin", "miter").strip(), float(attrs.get("stroke-miterlimit", 4)),
                   values, float(attrs.get("stroke-dashoffset", 0)))

    def _use(self, el: ET.Element, ctm: pymupdf.Matrix, clip: pymupdf.Rect, inherit: dict[str, str]) -> None:
        attrs = self._attrs(el)
        target = self.ids.get(_reference("url(" + attrs.get("href", "") + ")"))
        if target is None:
            raise Unsupported("referencia rota")
        offset = pymupdf.Matrix(1, 0, 0, 1, _number(attrs, "x"), _number(attrs, "y"))
        matrix = _matrix(attrs.get("transform"))
        placed = offset * matrix if matrix else offset
        style = {**inherit, **{k: v for k, v in attrs.items() if k in _STYLE}}
        tag = _tag(target)
        if tag == "path":
            target_attrs = self._attrs(target)
            merged = {**style, **target_attrs}
            merged.pop("transform", None)
            local = _matrix(target_attrs.get("transform"))
            self._shape(el, self._path(target, target_attrs), merged, ctm, clip,
                        extra=local * placed if local else placed)
        elif tag == "image":
            target_attrs = self._attrs(target)
            local = _matrix(target_attrs.get("transform"))
            self.drawing.ops.append(("image", self._image(target_attrs), _tuple(local * placed if local else placed),
                                     self._box(target_attrs)))
        elif tag == "g":  # un glifo de una fuente Type3: su propio dibujo
            self.depth += 1
            if self.depth > 8:
                raise Unsupported("<use> anidados")
            self.drawing.ops.extend((("save",), ("transform", _tuple(placed))))
            self._group(target, placed * ctm, clip, style)
            self.drawing.ops.append(("restore",))
            self.depth -= 1
        else:
            raise Unsupported(f"<use> de <{tag}>")

    def _rect(self, el: ET.Element, ctm: pymupdf.Matrix, clip: pymupdf.Rect, inherit: dict[str, str]) -> None:
        attrs = {**inherit, **self._attrs(el)}
        x, y, w, h = self._box(attrs)
        mask = attrs.get("mask")
        if mask is None:
            key = self._key("r")
            self.drawing.paths[key] = [("M", x, y), ("L", x + w, y), ("L", x + w, y + h), ("L", x, y + h), ("Z",)]
            self._shape(el, key, attrs, ctm, clip)
            return
        # Una máscara de imagen de 1 bit (letras de fuentes de mapa de bits, sellos...): un
        # rectángulo de color con la imagen como máscara, los dos en el mismo sitio.
        found = self._image_mask(_reference(mask))
        fill = attrs.get("fill", "black").strip()
        if found is None or fill.startswith("url(") or attrs.get("stroke", "none") != "none":
            self._skip(el, ctm, clip)
            return
        image, matrix, box = found
        if not _same(matrix, IDENTITY) or not _close(box, (x, y, w, h)):
            self._skip(el, ctm, clip)
            return
        alpha = float(attrs.get("fill-opacity", 1))
        if fill == "none" or alpha <= 0:
            return
        data = self.drawing.images[image]
        if image_size(data) == (1, 1):
            # Las reglas (líneas de tablas, de fracciones) de muchos PDF hechos con dvips o
            # Ghostscript son una máscara de un solo píxel estirada: mejor un rectángulo vectorial.
            coverage = pymupdf.Pixmap(data).pixel(0, 0)[0] / 255
            if coverage == 1:
                attrs = {**attrs, "fill-opacity": str(alpha)}
                attrs.pop("mask")
                key = self._key("r")
                self.drawing.paths[key] = [("M", x, y), ("L", x + w, y), ("L", x + w, y + h), ("L", x, y + h), ("Z",)]
                self._shape(el, key, attrs, ctm, clip)
                return
            if coverage == 0:
                return
        self.drawing.ops.append(("stencil", image, _tuple(_matrix(attrs.get("transform"))), box,
                                 _color(fill), min(alpha, 1.0)))

    def _masked_group(self, el: ET.Element, attrs: dict[str, str], mask: str, matrix: pymupdf.Matrix | None) -> bool:
        """Una imagen con su máscara de transparencia (SMask): se compone y se pinta como una imagen."""
        if "clip-path" in attrs or float(attrs.get("opacity", 1)) < 1:
            return False
        found = self._image_mask(mask)
        content = self._single_image(el, IDENTITY)
        if found is None or content is None:
            return False
        mask_image, mask_matrix, mask_box = found
        image, image_matrix, image_box = content
        if not _same(mask_matrix, image_matrix) or not _close(mask_box, image_box):
            return False
        self.drawing.ops.append(("masked", image, mask_image,
                                 _tuple(image_matrix * matrix if matrix else image_matrix), image_box))
        return True

    def _image_mask(self, key: str) -> tuple[str, pymupdf.Matrix, tuple] | None:
        """Si la máscara es de luminancia y solo lleva una imagen, cuál y dónde (si no, None: va como imagen)."""
        mask = self.ids.get(key)
        if mask is None or _tag(mask) != "mask":
            raise Unsupported("máscara rota")
        attrs = {k.rsplit("}", 1)[-1]: v for k, v in mask.attrib.items()}
        if set(attrs) - {"id", "mask-type", "x", "y", "width", "height", "maskUnits", "maskContentUnits"}:
            return None
        if attrs.get("maskContentUnits", "userSpaceOnUse") != "userSpaceOnUse":
            return None
        if attrs.get("mask-type", "luminance") != "luminance":
            return None  # una máscara de tipo alfa: va como imagen (Qt no saca el alfa de un PNG gris)
        found = self._single_image(mask, IDENTITY)
        if found is None:
            return None
        image, matrix, box = found
        if "x" in attrs:
            region = pymupdf.Rect(float(attrs["x"]), float(attrs["y"]),
                                  float(attrs["x"]) + float(attrs["width"]), float(attrs["y"]) + float(attrs["height"]))
            if attrs.get("maskUnits") != "userSpaceOnUse" or not region.contains(pymupdf.Rect(*_corners(box)) * matrix):
                return None
        return image, matrix, box

    def _single_image(self, el: ET.Element, matrix: pymupdf.Matrix) -> tuple[str, pymupdf.Matrix, tuple] | None:
        """Si el elemento solo contiene una imagen (dentro de grupos que solo la mueven), cuál y dónde."""
        children = list(el)
        if len(children) != 1:
            return None
        child = children[0]
        tag = _tag(child)
        attrs = {k.rsplit("}", 1)[-1]: v for k, v in child.attrib.items()}
        local = _matrix(attrs.get("transform"))
        inner = local * matrix if local else matrix
        if tag == "g":
            if set(attrs) - {"transform"}:
                return None
            return self._single_image(child, inner)
        if tag == "image":
            return self._image(self._attrs(child)), inner, self._box(attrs)
        if tag == "use":
            target = self.ids.get(attrs.get("href", "").lstrip("#"))
            if target is None or _tag(target) != "image" or set(attrs) - {"href", "x", "y", "transform"}:
                return None
            target_attrs = self._attrs(target)
            offset = pymupdf.Matrix(1, 0, 0, 1, _number(attrs, "x"), _number(attrs, "y"))
            own = _matrix(target_attrs.get("transform"))
            placed = offset * inner
            return self._image(target_attrs), own * placed if own else placed, self._box(target_attrs)
        return None

    def _clip(self, key: str) -> pymupdf.Rect:
        """Prepara el recorte `key` y devuelve sus límites en su propio espacio."""
        if key in self.drawing.clips:
            return self.bboxes[f"clip:{key}"]
        el = self.ids.get(key)
        if el is None or _tag(el) != "clipPath":
            raise Unsupported("recorte roto")
        attrs = {k.rsplit("}", 1)[-1]: v for k, v in el.attrib.items()}
        if set(attrs) - {"id", "clipPathUnits"} or attrs.get("clipPathUnits", "userSpaceOnUse") != "userSpaceOnUse":
            raise Unsupported("recorte con opciones")
        parts: list[tuple[str, Matrix | None, bool]] = []
        bounds = pymupdf.Rect()
        for child in el:
            tag = _tag(child)
            child_attrs = {k.rsplit("}", 1)[-1]: v for k, v in child.attrib.items()}
            if set(child_attrs) - {"transform", "d", "clip-rule", "href", "id", "x", "y", "width", "height"}:
                raise Unsupported("recorte con estilos")
            matrix = _matrix(child_attrs.get("transform"))
            if tag == "path":
                path = self._path(child, child_attrs)
            elif tag == "use":
                target = self.ids.get(child_attrs.get("href", "").lstrip("#"))
                if target is None or _tag(target) != "path":
                    raise Unsupported("recorte con <use> raro")
                target_attrs = self._attrs(target)
                path = self._path(target, target_attrs)
                offset = pymupdf.Matrix(1, 0, 0, 1, _number(child_attrs, "x"), _number(child_attrs, "y"))
                matrix = offset * matrix if matrix else offset
                child_attrs.setdefault("clip-rule", target_attrs.get("clip-rule", "nonzero"))
            elif tag == "rect":
                x, y, w, h = self._box(child_attrs)
                path = self._key("r")
                self.drawing.paths[path] = [("M", x, y), ("L", x + w, y), ("L", x + w, y + h), ("L", x, y + h), ("Z",)]
            else:
                raise Unsupported(f"recorte con <{tag}>")
            parts.append((path, _tuple(matrix), child_attrs.get("clip-rule", "nonzero").strip() == "evenodd"))
            bounds |= self._bbox(path) * matrix if matrix else self._bbox(path)
        self.drawing.clips[key] = parts
        self.bboxes[f"clip:{key}"] = bounds
        return bounds

    # --- límites de lo que se salta ------------------------------------
    def _bounds(self, el: ET.Element, ctm: pymupdf.Matrix) -> pymupdf.Rect:
        """Rectángulo (en coordenadas del SVG) que cubre lo que dibujaría el elemento; por exceso."""
        tag = _tag(el)
        attrs = {k.rsplit("}", 1)[-1]: v for k, v in el.attrib.items()}
        try:
            matrix = _matrix(attrs.get("transform"))
        except Unsupported:
            return pymupdf.Rect(self.canvas)
        inner = matrix * ctm if matrix else ctm
        if tag == "g":
            box = pymupdf.Rect()
            for child in el:
                if _tag(child) not in _DEFINITIONS:
                    box |= self._bounds(child, inner)
            if "clip-path" in attrs:
                try:
                    box &= self._clip(_reference(attrs["clip-path"])) * inner
                except Unsupported:
                    pass
            return box
        if tag in ("image", "rect"):
            try:
                return pymupdf.Rect(*_corners(self._box(attrs))) * inner
            except (Unsupported, ValueError):
                return pymupdf.Rect(self.canvas)
        if tag in ("path", "use"):
            target, target_attrs = el, attrs
            if tag == "use":
                target = self.ids.get(attrs.get("href", "").lstrip("#"))
                if target is None:
                    return pymupdf.Rect(self.canvas)
                target_attrs = {k.rsplit("}", 1)[-1]: v for k, v in target.attrib.items()}
                inner = pymupdf.Matrix(1, 0, 0, 1, float(attrs.get("x", 0)), float(attrs.get("y", 0))) * inner
                if _tag(target) != "path":
                    return self._bounds(target, inner)
            try:
                box = pymupdf.Rect(self._bbox(self._path(target, target_attrs)))
                own = _matrix(target_attrs.get("transform")) if target is not el else None
            except Unsupported:
                return pymupdf.Rect(self.canvas)
            if own is not None:
                inner = own * inner
            if attrs.get("stroke", target_attrs.get("stroke", "none")) != "none":
                grow = float(attrs.get("stroke-width", target_attrs.get("stroke-width", 0))) * 2
                box = pymupdf.Rect(box.x0 - grow, box.y0 - grow, box.x1 + grow, box.y1 + grow)
            box = box * inner
            # Margen para el suavizado y las líneas de grosor 0 (o rectas sin anchura).
            return pymupdf.Rect(box.x0 - 2, box.y0 - 2, box.x1 + 2, box.y1 + 2)
        return pymupdf.Rect(self.canvas)


def _corners(box: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    x, y, w, h = box
    return x, y, x + w, y + h


def _same(a: pymupdf.Matrix, b: pymupdf.Matrix) -> bool:
    return all(abs(p - q) <= 1e-4 * max(1.0, abs(p), abs(q)) for p, q in zip(a, b))


def _close(a: tuple, b: tuple) -> bool:
    return all(abs(p - q) <= 1e-4 * max(1.0, abs(p), abs(q)) for p, q in zip(a, b))
