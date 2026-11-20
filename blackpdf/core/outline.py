"""Editar el índice (marcadores) del documento: añadir, cambiar de nombre, mover, apuntar a otro sitio y quitar.

`Document.set_toc` de PyMuPDF reescribe el índice entero y convierte cada destino a su manera: se pierde lo
que no entiende (acciones, destinos con nombre, vistas /FitH...) y descoloca los de páginas giradas o
recortadas. Aquí los marcadores que ya existían conservan su objeto tal cual; solo se rehacen los enlaces
entre ellos (/Parent, /First, /Last, /Prev, /Next, /Count), que es lo único que cambia al mover o quitar.

Un marcador se nombra por su posición en orden de lectura (la de `navigation.get_outline`), empezando en 0.
Las posiciones dentro de la página van en coordenadas visibles.
"""

from __future__ import annotations

from dataclasses import dataclass

import pymupdf
from pymupdf import mupdf

from . import annotations
from .errors import InvalidOptionError

MAX_TITLE = 300
SAME_PLACE = 72.0
"""Un marcador nuevo va detrás de los que empiezan hasta esta distancia (puntos) más abajo: el título que
se ve arriba de la pantalla al guardarlo es el del capítulo en el que se está, no el siguiente."""


@dataclass
class _Entry:
    xref: int
    level: int
    open: bool = True


@dataclass(frozen=True)
class Place:
    """Sitio de un marcador nuevo: delante de qué posición se pone y a qué nivel (1 = arriba del todo)."""
    index: int
    level: int


def clean_title(title: str) -> str:
    """El título en una sola línea y sin espacios de sobra."""
    return " ".join(str(title).split())[:MAX_TITLE].strip()


def _usable(toc: list) -> bool:
    xrefs = [entry[3].get("xref", 0) for entry in toc]
    return all(xref > 0 for xref in xrefs) and len(set(xrefs)) == len(xrefs)


def _read(doc: pymupdf.Document) -> list[_Entry]:
    """Marcadores en orden de lectura. Un índice dañado (objetos repetidos o sin número) se rehace antes."""
    if not doc.is_pdf:
        raise InvalidOptionError("solo los PDF tienen marcadores editables", option="outline")
    toc = doc.get_toc(simple=False)
    if not _usable(toc):
        doc.set_toc([[level, title, page] for level, title, page, _dest in toc])
        toc = doc.get_toc(simple=False)
        if not _usable(toc):
            raise InvalidOptionError("el índice del documento está dañado", option="outline")
    entries = []
    for level, _title, _page, dest in toc:
        xref = dest["xref"]
        kind, value = doc.xref_get_key(xref, "Count")
        entries.append(_Entry(xref, level, not (kind == "int" and int(value) < 0)))
    return entries


def _drop(doc: pymupdf.Document, xref: int, *keys: str) -> None:
    """Quita esas claves del objeto (`xref_set_key(..., "null")` las dejaría escritas con valor null)."""
    obj = mupdf.pdf_load_object(pymupdf._as_pdf_document(doc), xref)
    for key in keys:
        mupdf.pdf_dict_dels(obj, key)


def _root(doc: pymupdf.Document, create: bool) -> int:
    catalog = doc.pdf_catalog()
    kind, value = doc.xref_get_key(catalog, "Outlines")
    if kind == "xref":
        return int(value.split()[0])
    if not create:
        return 0
    xref = doc.get_new_xref()
    doc.update_object(xref, "<</Type/Outlines>>")
    doc.xref_set_key(catalog, "Outlines", f"{xref} 0 R")
    return xref


def _relink(doc: pymupdf.Document, entries: list[_Entry]) -> None:
    """Rehace el árbol con los marcadores en ese orden y con esos niveles (se corrigen los saltos de nivel)."""
    if not entries:
        _drop(doc, doc.pdf_catalog(), "Outlines")
        doc.init_doc()
        return
    root = _root(doc, create=True)
    children: dict[int, list[int]] = {root: []}
    is_open = {root: True}
    stack: list[tuple[int, int]] = [(0, root)]
    level = 0
    for entry in entries:
        level = max(1, min(entry.level, level + 1))
        while stack[-1][0] >= level:
            stack.pop()
        children[stack[-1][1]].append(entry.xref)
        children[entry.xref] = []
        is_open[entry.xref] = entry.open
        stack.append((level, entry.xref))

    shown: dict[int, int] = {}

    def count(xref: int) -> int:
        """Descendientes que se verían con `xref` desplegado (/Count)."""
        if xref not in shown:
            shown[xref] = sum(1 + (count(kid) if is_open[kid] else 0) for kid in children[xref])
        return shown[xref]

    # De las hojas hacia arriba, para no bajar por el árbol con recursión (hay índices muy hondos).
    for entry in reversed(entries):
        count(entry.xref)
    for parent, kids in children.items():
        if kids:
            doc.xref_set_key(parent, "First", f"{kids[0]} 0 R")
            doc.xref_set_key(parent, "Last", f"{kids[-1]} 0 R")
            total = count(parent)
            doc.xref_set_key(parent, "Count", str(total if is_open[parent] else -total))
        else:
            _drop(doc, parent, "First", "Last", "Count")
        for position, kid in enumerate(kids):
            doc.xref_set_key(kid, "Parent", f"{parent} 0 R")
            for key, other in (("Prev", position - 1), ("Next", position + 1)):
                if 0 <= other < len(kids):
                    doc.xref_set_key(kid, key, f"{kids[other]} 0 R")
                else:
                    _drop(doc, kid, key)
    doc.init_doc()  # MuPDF guarda el índice leído: que lo vuelva a leer


def _destination(doc: pymupdf.Document, page: int, y: float | None) -> str:
    """/Dest hacia esa altura (visible) de la página, sin cambiar el zoom de quien lo siga."""
    if not 0 <= page < doc.page_count:
        raise InvalidOptionError("página fuera del documento", option="page")
    target = doc[page]
    height = target.rect.height
    top = 0.0 if y is None else max(0.0, min(float(y), height))
    point = pymupdf.Point(0, top) * annotations.to_pdf_matrix(target)
    return f"[{doc.page_xref(page)} 0 R/XYZ {point.x:g} {point.y:g} 0]"


def _check(entries: list[_Entry], index: int) -> None:
    if not 0 <= index < len(entries):
        raise InvalidOptionError("ese marcador no existe", option="index")


def _subtree(entries: list[_Entry], index: int) -> int:
    """Posición siguiente al marcador y a todo lo que cuelga de él."""
    end = index + 1
    while end < len(entries) and entries[end].level > entries[index].level:
        end += 1
    return end


def place_for(doc: pymupdf.Document, page: int, y: float = 0.0) -> Place:
    """Dónde va, en orden de lectura, un marcador nuevo de esa página y altura: justo detrás del último que
    empieza antes. Si ese tiene otros dentro, el nuevo entra como el primero de ellos."""
    toc = doc.get_toc(simple=False)
    last = -1
    for index, (_level, _title, number, dest) in enumerate(toc):
        if number < 1:
            continue
        if number - 1 < page or (number - 1 == page and _top(doc, number - 1, dest) <= y + SAME_PLACE):
            last = index
    if last < 0:
        return Place(0, 1)
    level = toc[last][0]
    if last + 1 < len(toc) and toc[last + 1][0] > level:
        level = toc[last + 1][0]
    return Place(last + 1, level)


def _top(doc: pymupdf.Document, page: int, dest: dict) -> float:
    """Altura visible a la que apunta un destino de `get_toc(simple=False)`; 0 si no dice ninguna."""
    to = dest.get("to")
    if to is None:
        return 0.0
    point = pymupdf.Point(to)
    if dest.get("kind") == pymupdf.LINK_NAMED:
        # Los destinos con nombre llegan en coordenadas PDF; los demás, ya en visibles.
        point = point * ~annotations.to_pdf_matrix(doc[page])
    return point.y if point.y == point.y and point.y > 0 else 0.0


def target_top(doc: pymupdf.Document, page: int, dest: dict) -> float:
    """Altura visible dentro de la página a la que lleva un marcador (para saltar justo ahí)."""
    try:
        return _top(doc, page, dest)
    except Exception:
        return 0.0


def add(doc: pymupdf.Document, title: str, page: int, y: float | None = None, place: Place | None = None) -> int:
    """Añade un marcador hacia `page` (a la altura visible `y`, o al principio). Devuelve su posición."""
    title = clean_title(title)
    if not title:
        raise InvalidOptionError("el marcador necesita un nombre", option="title")
    entries = _read(doc)
    destination = _destination(doc, page, y)
    if place is None:
        place = place_for(doc, page, y or 0.0)
    index = max(0, min(place.index, len(entries)))
    xref = doc.get_new_xref()
    doc.update_object(xref, f"<</Title{pymupdf.get_pdf_str(title)}/Dest{destination}>>")
    entries.insert(index, _Entry(xref, max(1, place.level)))
    _relink(doc, entries)
    return index


def rename(doc: pymupdf.Document, index: int, title: str) -> None:
    title = clean_title(title)
    if not title:
        raise InvalidOptionError("el marcador necesita un nombre", option="title")
    entries = _read(doc)
    _check(entries, index)
    doc.xref_set_key(entries[index].xref, "Title", pymupdf.get_pdf_str(title))
    doc.init_doc()


def retarget(doc: pymupdf.Document, index: int, page: int, y: float | None = None) -> None:
    """Hace que el marcador lleve a otra página y altura."""
    entries = _read(doc)
    _check(entries, index)
    destination = _destination(doc, page, y)
    xref = entries[index].xref
    _drop(doc, xref, "A")
    doc.xref_set_key(xref, "Dest", destination)
    doc.init_doc()


def remove(doc: pymupdf.Document, index: int) -> int:
    """Quita el marcador y los que cuelgan de él. Devuelve cuántos se han quitado."""
    entries = _read(doc)
    _check(entries, index)
    end = _subtree(entries, index)
    _relink(doc, entries[:index] + entries[end:])
    return end - index


def arrange(doc: pymupdf.Document, order: list[tuple[int, int]]) -> None:
    """Recoloca el índice: `order` son (posición actual, nivel nuevo) en el orden en que deben quedar.
    Los que no aparecen se quitan."""
    entries = _read(doc)
    seen: set[int] = set()
    result = []
    for index, level in order:
        _check(entries, index)
        if index in seen:
            raise InvalidOptionError("marcador repetido", option="order")
        seen.add(index)
        result.append(_Entry(entries[index].xref, max(1, int(level)), entries[index].open))
    _relink(doc, result)
