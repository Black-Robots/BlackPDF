"""Índice (marcadores), búsqueda de texto y enlaces, en coordenadas visibles."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import pymupdf


@dataclass
class OutlineItem:
    title: str
    page: int
    """Índice de página base 0, o -1 si el marcador no apunta a una página."""
    level: int
    children: list["OutlineItem"] = field(default_factory=list)
    index: int = -1
    """Posición en orden de lectura (la que usan las funciones de `core.outline`)."""
    top: float = 0.0
    """Altura visible dentro de la página a la que lleva; 0 = el principio."""
    open: bool = False
    """Si el documento pide enseñarlo desplegado."""
    xref: int = 0
    """Número de su objeto en el PDF: lo identifica aunque cambie de sitio o de nombre."""


PANELS_BY_PAGE_MODE = {"UseOutlines": "outline", "UseThumbs": "pages", "UseOC": "layers",
                       "UseAttachments": "attachments"}


def initial_panel(doc: pymupdf.Document) -> str | None:
    """Panel con el que el PDF pide abrirse (/PageMode): «outline», «pages», «layers», «attachments» o None."""
    try:
        return PANELS_BY_PAGE_MODE.get(doc.pagemode) if doc.is_pdf else None
    except Exception:
        return None


def get_outline(doc: pymupdf.Document) -> list[OutlineItem]:
    """Árbol de marcadores del documento."""
    roots: list[OutlineItem] = []
    stack: list[OutlineItem] = []
    for index, (level, title, page, dest) in enumerate(doc.get_toc(simple=False)):
        number = page - 1 if 1 <= page <= doc.page_count else -1
        item = OutlineItem(title=title.strip() or "-", page=number, level=level, index=index,
                           open=dest.get("collapse") is False, xref=int(dest.get("xref") or 0))
        if number >= 0:
            # Los destinos corrientes llegan ya en coordenadas visibles; los que van por nombre hay que
            # resolverlos uno a uno: se hace al seguirlos (`outline_top`), no al listar miles de marcadores.
            item.top = -1.0 if dest.get("kind") == pymupdf.LINK_NAMED else target_point(doc, dest)[1]
        while stack and stack[-1].level >= level:
            stack.pop()
        if stack:
            stack[-1].children.append(item)
        else:
            roots.append(item)
        stack.append(item)
    return roots


def outline_top(doc: pymupdf.Document, item: OutlineItem) -> float:
    """Altura visible dentro de su página a la que lleva el marcador (0 = el principio)."""
    if item.top >= 0 or item.page < 0:
        return max(0.0, item.top)
    try:
        return target_point(doc, doc.get_toc(simple=False)[item.index][3])[1]
    except Exception:
        return 0.0


def target_point(doc: pymupdf.Document, dest: dict) -> tuple[float, float]:
    """(izquierda, arriba) visibles del destino de un enlace o de un marcador (los diccionarios de `get_links` y
    `get_toc(simple=False)`); 0 donde el destino no lo dice (/Fit, o /XYZ con null: «el principio»).

    Los destinos corrientes ya vienen en coordenadas visibles. Los que van por nombre vienen en las del PDF y con
    (0, 0) también cuando no dicen nada, que convertido sería el pie de la página: esos los resuelve MuPDF.
    """
    x = y = float("nan")
    if dest.get("kind") == pymupdf.LINK_NAMED:
        name = dest.get("nameddest")
        if name:
            try:
                _page, x, y = doc.resolve_link("#nameddest=" + str(name))
            except Exception:
                pass
    elif dest.get("to") is not None:
        x, y = pymupdf.Point(dest["to"])
    return (float(x) if x == x and x > 0 else 0.0, float(y) if y == y and y > 0 else 0.0)


def search_page(page: pymupdf.Page, query: str, match_case: bool = False, whole_word: bool = False) -> list[pymupdf.Rect]:
    """Rectángulos visibles de cada aparición de `query`.

    Por defecto sin distinguir mayúsculas y también dentro de palabras (la búsqueda de MuPDF, que además
    encuentra frases partidas entre líneas). Con `match_case` o `whole_word` se busca carácter a carácter
    dentro de cada línea."""
    query = query.strip()
    if not query:
        return []
    matrix = page.rotation_matrix
    if not match_case and not whole_word:
        return [pymupdf.Rect(rect) * matrix for rect in page.search_for(query)]
    pattern = r"\s+".join(re.escape(part) for part in query.split())
    if whole_word:
        pattern = rf"(?<!\w){pattern}(?!\w)"
    regex = re.compile(pattern, 0 if match_case else re.IGNORECASE)
    rects = []
    for block in page.get_text("rawdict")["blocks"]:
        for line in block.get("lines", []):
            chars = [char for span in line["spans"] for char in span["chars"]]
            text = "".join(char["c"] for char in chars)
            for match in regex.finditer(text):
                area = pymupdf.Rect()
                for char in chars[match.start():match.end()]:
                    area |= pymupdf.Rect(char["bbox"])
                if not area.is_empty:
                    rects.append(area * matrix)
    return rects


def search_snippet(page: pymupdf.Page, rect: pymupdf.Rect, width: int = 90, words: list | None = None) -> str:
    """El trozo de la línea donde está un resultado (`rect` en coordenadas visibles), para la lista de resultados.

    Con muchos resultados en la misma página conviene pasar sus `words` (page.get_text("words")), leídas una vez:
    leer el texto de la página para cada resultado era lo que congelaba la lista (unos 30 ms cada uno).
    """
    if words is None:
        words = page.get_text("words")
    area = pymupdf.Rect(rect) * ~page.rotation_matrix
    top, bottom = area.y0 + area.height * 0.25, area.y1 - area.height * 0.25
    line = sorted((w for w in words if w[3] > top and w[1] < bottom), key=lambda w: (w[5], w[6], w[7], w[0]))
    text = " ".join(" ".join(w[4] for w in line).split())
    inside = [w[4] for w in line if pymupdf.Rect(w[:4]).intersect(area).get_area() > 0.5 * pymupdf.Rect(w[:4]).get_area()]
    found = " ".join(" ".join(inside).split())
    position = text.lower().find(found.lower()) if found else -1
    if len(text) <= width or position < 0:
        return text[:width]
    start = max(0, min(position - width // 3, len(text) - width))
    return ("…" if start else "") + text[start:start + width].strip() + ("…" if start + width < len(text) else "")


def looks_scanned(doc: pymupdf.Document, sample: int = 8) -> bool:
    """Si el documento parece un escaneo sin texto (hay imágenes pero no se puede buscar en él): conviene OCR."""
    pages = range(min(sample, doc.page_count))
    try:
        if any(doc[index].get_text("text").strip() for index in pages):
            return False
        return any(doc[index].get_images() for index in pages)
    except Exception:
        return False  # una página que MuPDF no puede leer (contenido dañado): el OCR tampoco podría con ella


@dataclass(frozen=True)
class PageLink:
    rect: pymupdf.Rect
    """Rectángulo visible."""
    page: int
    """Destino interno (base 0) o -1."""
    uri: str
    """Destino externo o cadena vacía."""
    top: float = 0.0
    """Altura visible dentro de la página de destino a la que lleva; 0 = el principio."""


def page_links(page: pymupdf.Page) -> list[PageLink]:
    matrix = page.rotation_matrix
    doc = page.parent
    links = []
    for link in page.get_links():
        kind = link.get("kind")
        rect = pymupdf.Rect(link.get("from", pymupdf.Rect())) * matrix
        target = link.get("page", -1)
        if kind in (pymupdf.LINK_GOTO, pymupdf.LINK_NAMED) and target is not None and 0 <= target < doc.page_count:
            links.append(PageLink(rect, int(target), "", target_point(doc, link)[1]))
        elif kind == pymupdf.LINK_URI and link.get("uri"):
            links.append(PageLink(rect, -1, str(link["uri"])))
    return links


def preview_area(page: pymupdf.Page, top: float, width: float = 460.0, height: float = 190.0) -> pymupdf.Rect:
    """Zona visible de la página que enseña la vista previa de un enlace que lleva a la altura `top`.

    Empieza un poco por encima del destino y, a lo ancho, en el margen del texto que hay ahí (la cita o el
    título al que se va), para que se lea desde el principio de la línea; sin texto, centrada."""
    from .text import page_words

    rect = page.rect
    width, height = min(width, rect.width), min(height, rect.height)
    y0 = max(0.0, min(float(top) - 14, rect.height - height))
    lefts = [word.rect.x0 for word in page_words(page) if word.rect.y1 > y0 + 14 and word.rect.y0 < y0 + height]
    x0 = min(lefts) - 14 if lefts else (rect.width - width) / 2
    x0 = max(0.0, min(x0, rect.width - width))
    return pymupdf.Rect(x0, y0, x0 + width, y0 + height)


PREVIEW_MAX_CONTENT = 600_000
"""Bytes de dibujo (comprimidos) a partir de los cuales una página no se pinta para una vista previa."""
PREVIEW_MAX_PIXELS = 20_000_000
"""Lo mismo en píxeles de imagen: un escaneo a 600 ppp pasa de 30 millones."""


def heavy_to_preview(page: pymupdf.Page) -> bool:
    """Si pintar la página costaría demasiado para algo tan pasajero como la vista previa de un enlace: un
    plano con cientos de miles de trazos o un escaneo enorme tardan segundos, y la vista previa se pinta de una
    vez. Se mira sin leer el contenido: lo que ocupa su dibujo y el tamaño de sus imágenes."""
    doc = page.parent
    try:
        content = 0
        for xref in page.get_contents():
            kind, value = doc.xref_get_key(xref, "Length")
            if kind == "xref":  # «/Length 5 0 R»: lo que escribe Ghostscript, entre otros
                value = doc.xref_object(int(value.split()[0])).strip()
                kind = "int" if value.isdigit() else ""
            content += int(value) if kind == "int" else 0
        # Cada imagen una vez, aunque la página la use con varios nombres.
        pixels = sum({image[0]: int(image[2]) * int(image[3]) for image in page.get_images()}.values())
    except Exception:
        return False
    return content > PREVIEW_MAX_CONTENT or pixels > PREVIEW_MAX_PIXELS


def page_text(page: pymupdf.Page, clip: pymupdf.Rect | None = None) -> str:
    """Texto de la página o de una zona visible."""
    if clip is not None:
        clip = pymupdf.Rect(clip) * page.derotation_matrix
    return page.get_text("text", clip=clip, sort=True).strip()
