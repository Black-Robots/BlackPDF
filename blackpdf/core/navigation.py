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
                           open=dest.get("collapse") is False)
        to = dest.get("to")
        if number >= 0 and to is not None:
            # Los destinos corrientes llegan ya en coordenadas visibles; los que van por nombre, en las del
            # PDF, y hay que abrir su página para convertirlos: se hace al seguirlos (`outline_top`).
            if dest.get("kind") == pymupdf.LINK_NAMED:
                item.top = -1.0
            elif to[1] == to[1] and to[1] > 0:
                item.top = float(to[1])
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
    from . import outline

    try:
        toc = doc.get_toc(simple=False)
        return outline.target_top(doc, item.page, toc[item.index][3])
    except Exception:
        return 0.0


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
    if any(doc[index].get_text("text").strip() for index in pages):
        return False
    return any(doc[index].get_images() for index in pages)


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
    left: float = 0.0
    """Lo mismo en horizontal; 0 = sin indicar."""


def _link_target(doc: pymupdf.Document, link: dict) -> tuple[float, float]:
    """(izquierda, arriba) visibles del destino de un enlace interno de `get_links`; 0 donde no lo dice."""
    to = link.get("to")
    if to is None:
        return 0.0, 0.0
    point = pymupdf.Point(to)
    if link.get("kind") == pymupdf.LINK_NAMED:
        # Los destinos con nombre llegan en coordenadas PDF; los demás, ya en visibles.
        from . import annotations

        try:
            point = point * ~annotations.to_pdf_matrix(doc[int(link["page"])])
        except Exception:
            return 0.0, 0.0
    return (point.x if point.x == point.x and point.x > 0 else 0.0,
            point.y if point.y == point.y and point.y > 0 else 0.0)


def page_links(page: pymupdf.Page) -> list[PageLink]:
    matrix = page.rotation_matrix
    doc = page.parent
    links = []
    for link in page.get_links():
        kind = link.get("kind")
        rect = pymupdf.Rect(link.get("from", pymupdf.Rect())) * matrix
        target = link.get("page", -1)
        if kind in (pymupdf.LINK_GOTO, pymupdf.LINK_NAMED) and target is not None and 0 <= target < doc.page_count:
            left, top = _link_target(doc, link)
            links.append(PageLink(rect, int(target), "", top, left))
        elif kind == pymupdf.LINK_URI and link.get("uri"):
            links.append(PageLink(rect, -1, str(link["uri"])))
    return links


def page_text(page: pymupdf.Page, clip: pymupdf.Rect | None = None) -> str:
    """Texto de la página o de una zona visible."""
    if clip is not None:
        clip = pymupdf.Rect(clip) * page.derotation_matrix
    return page.get_text("text", clip=clip, sort=True).strip()
