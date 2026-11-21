"""Organización de páginas: rotar, eliminar, duplicar, mover e insertar.

Las funciones `*_pages` modifican el documento recibido; `rotate_pdf` trabaja
de archivo a archivo para la herramienta independiente.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Sequence
from pathlib import Path

import pymupdf

from .comments import place_page_comments
from .document import PdfSource, insert_pages, keep_protection, open_pdf, save_pdf
from .errors import EmptyInputError, InvalidOptionError, LastPageError, NotPdfError
from .progress import ProgressCallback, report
from .ranges import parse_page_selection

A4 = (595.28, 841.89)


def _normalize(doc: pymupdf.Document, indices: Iterable[int]) -> list[int]:
    result = sorted({int(i) for i in indices})
    if not result:
        raise EmptyInputError("sin páginas seleccionadas")
    for index in result:
        if index < 0 or index >= doc.page_count:
            raise InvalidOptionError(f"página {index} fuera de rango", option="pages")
    return result


def rotate_pages(doc: pymupdf.Document, indices: Iterable[int], angle: int) -> None:
    """Gira las páginas `angle` grados en sentido horario (múltiplo de 90)."""
    if angle % 90:
        raise InvalidOptionError("el ángulo debe ser múltiplo de 90", option="angle")
    for index in _normalize(doc, indices):
        page = doc[index]
        page.set_rotation((page.rotation + angle) % 360)
        place_page_comments(page)  # el comentario de la página sigue arriba a la derecha


def delete_pages(doc: pymupdf.Document, indices: Iterable[int]) -> None:
    targets = _normalize(doc, indices)
    if len(targets) >= doc.page_count:
        raise LastPageError("un PDF necesita al menos una página")
    _drop_unreadable_outline(doc)
    doc.delete_pages(targets)


def _drop_unreadable_outline(doc: pymupdf.Document) -> None:
    """Quita los marcadores que MuPDF no puede leer (se muerden la cola: un /Next que vuelve atrás).

    El índice ya sale vacío con ellos, pero al reordenar las páginas MuPDF falla a medias y PyMuPDF no deja borrar
    ninguna. No se pierde nada que se viera."""
    from pymupdf import mupdf

    catalog = doc.pdf_catalog()
    if doc.xref_get_key(catalog, "Outlines")[0] in ("xref", "dict") and doc.outline is None:
        mupdf.pdf_dict_dels(mupdf.pdf_load_object(pymupdf._as_pdf_document(doc), catalog), "Outlines")


def _drop_broken_page_entries(doc: pymupdf.Document, index: int) -> None:
    """Deja la página sin lo que impide copiarla: entradas de /Annots que no son anotaciones (nulos, textos,
    referencias a objetos que no existen) y un /Contents que no es contenido. Nada de eso se veía."""
    from pymupdf import mupdf

    pdf = pymupdf._as_pdf_document(doc)
    page = mupdf.pdf_load_object(pdf, doc.page_xref(index))
    annots = mupdf.pdf_dict_gets(page, "Annots")
    if mupdf.pdf_is_array(annots):
        for position in reversed(range(mupdf.pdf_array_len(annots))):
            if not mupdf.pdf_is_dict(mupdf.pdf_array_get(annots, position)):
                mupdf.pdf_array_delete(annots, position)
    elif not mupdf.pdf_is_null(annots):
        mupdf.pdf_dict_dels(page, "Annots")
    contents = mupdf.pdf_dict_gets(page, "Contents")
    if not (mupdf.pdf_is_null(contents) or mupdf.pdf_is_array(contents) or mupdf.pdf_is_stream(contents)):
        mupdf.pdf_dict_dels(page, "Contents")


def _detach_replies(doc: pymupdf.Document, page: pymupdf.Page) -> dict[int, int]:
    """Quita el /IRT a las respuestas de la página: MuPDF no copia las anotaciones que lo tienen.

    Devuelve {respuesta: anotación a la que responde}.
    """
    from pymupdf import mupdf

    links = {}
    for xref, _kind, _name in page.annot_xrefs():
        kind, value = doc.xref_get_key(xref, "IRT")
        if kind == "xref":
            links[xref] = int(value.split()[0])
    for xref in links:
        mupdf.pdf_dict_dels(mupdf.pdf_load_object(pymupdf._as_pdf_document(doc), xref), "IRT")
    return links


def _copied_annots(page: pymupdf.Page) -> list[int]:
    """Anotaciones en el orden en que se copian (los enlaces y los campos se rehacen aparte)."""
    skip = (pymupdf.PDF_ANNOT_LINK, pymupdf.PDF_ANNOT_WIDGET, pymupdf.PDF_ANNOT_POPUP)
    return [xref for xref, kind, _name in page.annot_xrefs() if kind not in skip]


def _relink_replies(doc: pymupdf.Document, links: dict[int, int], source: list[int], copy: list[int]) -> None:
    """Las respuestas copiadas vuelven a responder a la copia de su anotación."""
    if len(source) != len(copy):
        return
    mapping = dict(zip(source, copy))
    for reply, parent in links.items():
        if reply in mapping and parent in mapping:
            doc.xref_set_key(mapping[reply], "IRT", f"{mapping[parent]} 0 R")


def duplicate_pages(doc: pymupdf.Document, indices: Iterable[int]) -> list[int]:
    """Inserta una copia independiente de cada página justo detrás de ella (con los hilos de comentarios).

    Devuelve los índices de las copias en el documento resultante.
    """
    targets = _normalize(doc, indices)
    for index in reversed(targets):
        _drop_broken_page_entries(doc, index)
        links = _detach_replies(doc, doc[index])
        source = _copied_annots(doc[index])
        doc.fullcopy_page(index, index + 1 if index + 1 < doc.page_count else -1)
        for reply, parent in links.items():
            doc.xref_set_key(reply, "IRT", f"{parent} 0 R")
        _relink_replies(doc, links, source, _copied_annots(doc[index + 1]))
    return [index + offset + 1 for offset, index in enumerate(targets)]


def move_pages(doc: pymupdf.Document, indices: Iterable[int], target: int) -> list[int]:
    """Mueve las páginas seleccionadas para que queden delante de `target`.

    `target` es una posición del orden actual (0..page_count). Las páginas
    movidas conservan su orden relativo. Devuelve sus nuevos índices.
    """
    selected = _normalize(doc, indices)
    order = moved_order(doc.page_count, selected, target)
    if order != list(range(doc.page_count)):
        _select(doc, order)
    insert_at = order.index(selected[0])
    return list(range(insert_at, insert_at + len(selected)))


def moved_order(count: int, selected: Sequence[int], target: int) -> list[int]:
    """El orden de páginas tras mover `selected` (ordenadas, sin repetir) delante de `target`."""
    target = max(0, min(int(target), count))
    chosen = set(selected)
    remaining = [i for i in range(count) if i not in chosen]
    insert_at = sum(1 for i in remaining if i < target)
    return remaining[:insert_at] + list(selected) + remaining[insert_at:]


def reorder_pages(doc: pymupdf.Document, order: Sequence[int]) -> None:
    """Aplica un orden completo de páginas (permutación de 0..n-1)."""
    if sorted(order) != list(range(doc.page_count)):
        raise InvalidOptionError("el orden no es una permutación válida", option="order")
    if list(order) != list(range(doc.page_count)):
        _select(doc, list(order))


def _select(doc: pymupdf.Document, order: list[int]) -> None:
    """`doc.select` con el resto del catálogo intacto.

    MuPDF rehace el catálogo y solo conserva páginas, índice, capas y estructura: mover una miniatura borraba los
    adjuntos, el formulario, las etiquetas de página, los metadatos XMP, el idioma, la acción al abrir... Se
    apuntan antes y se devuelven los que falten después (las páginas son las mismas, así que sus referencias valen).
    """
    catalog = doc.pdf_catalog()
    kept = {key: doc.xref_get_key(catalog, key) for key in doc.xref_get_keys(catalog) if key not in ("Type", "Pages")}
    break_field_cycles(doc)
    _drop_unreadable_outline(doc)
    doc.select(order)
    catalog = doc.pdf_catalog()
    present = set(doc.xref_get_keys(catalog))
    for key, (kind, value) in kept.items():
        if key not in present and kind != "null":
            # Las cadenas llegan ya decodificadas, sin paréntesis: se vuelven a escribir como cadena PDF.
            doc.xref_set_key(catalog, key, pymupdf.get_pdf_str(value) if kind == "string" else value)


_MAX_FIELD_DEPTH = 64


def break_field_cycles(doc: pymupdf.Document) -> None:
    """Deja el árbol de campos de formulario sin ciclos: hay que llamarla antes de `doc.select`.

    MuPDF, al reordenar las páginas, recorre los campos hacia abajo (/Kids) y hacia arriba (/Parent) sin mirar si
    ya ha pasado por ahí: con un /Kids que vuelve a un campo anterior agota la pila y el programa se cierra, y con
    un /Parent en círculo no termina nunca. Se quita la referencia que cierra el círculo; el resto queda igual.
    """
    from pymupdf import mupdf

    pdf = pymupdf._as_pdf_document(doc)
    seen: set[int] = set()
    pending = [mupdf.pdf_dict_getp(mupdf.pdf_trailer(pdf), "Root/AcroForm/Fields")]
    while pending:
        array = pending.pop()
        for position in reversed(range(mupdf.pdf_array_len(array))):
            kid = mupdf.pdf_array_get(array, position)
            number = mupdf.pdf_to_num(kid)
            if number and number in seen:  # ya está en otro sitio del árbol: la segunda vez cierra un círculo
                mupdf.pdf_array_delete(array, position)
                continue
            if number:
                seen.add(number)
            kids = mupdf.pdf_dict_gets(kid, "Kids")
            if mupdf.pdf_is_array(kids):
                pending.append(kids)
    for index in range(doc.page_count):
        annots = mupdf.pdf_dict_gets(mupdf.pdf_load_object(pdf, doc.page_xref(index)), "Annots")
        for position in range(mupdf.pdf_array_len(annots)):
            node = mupdf.pdf_array_get(annots, position)
            if not mupdf.pdf_is_dict(node) or mupdf.pdf_is_null(mupdf.pdf_dict_gets(node, "Parent")):
                continue
            path: set[int] = set()
            while True:
                parent = mupdf.pdf_dict_gets(node, "Parent")
                if not mupdf.pdf_is_dict(parent):
                    break
                path.add(mupdf.pdf_to_num(node))
                if mupdf.pdf_to_num(parent) in path or len(path) > _MAX_FIELD_DEPTH:
                    mupdf.pdf_dict_dels(node, "Parent")
                    break
                node = parent


def neighbour_size(doc: pymupdf.Document, index: int) -> tuple[float, float]:
    """Tamaño visible de la página vecina, o A4 si el documento está vacío."""
    if doc.page_count == 0:
        return A4
    ref = doc[min(max(index - 1, 0), doc.page_count - 1)]
    return ref.rect.width, ref.rect.height


def insert_blank_page(
    doc: pymupdf.Document,
    index: int,
    width: float | None = None,
    height: float | None = None,
) -> int:
    """Inserta una página en blanco en `index` y devuelve su posición."""
    index = max(0, min(int(index), doc.page_count))
    if width is None or height is None:
        width, height = neighbour_size(doc, index)
    if width <= 0 or height <= 0:
        raise InvalidOptionError("tamaño de página no válido", option="size")
    doc.new_page(pno=index if index < doc.page_count else -1, width=width, height=height)
    return index


def insert_pdf_pages(
    doc: pymupdf.Document,
    source: PdfSource,
    index: int,
    pages: Sequence[int] | None = None,
    password: str | None = None,
) -> list[int]:
    """Inserta páginas de otro PDF en `index` (con los hilos de comentarios). Devuelve los nuevos índices."""
    src = open_pdf(source, password)
    try:
        if pages is not None:
            selection = list(pages)
            if not selection:
                raise EmptyInputError("sin páginas que insertar")
            break_field_cycles(src)
            src.select(selection)
        index = max(0, min(int(index), doc.page_count))
        count = src.page_count
        # `src` es una copia: se le pueden quitar los /IRT para que MuPDF copie también las respuestas.
        threads = [(_detach_replies(src, page), _copied_annots(page)) for page in src]
        try:
            if src.is_repaired:
                # Un archivo cortado que MuPDF ha recompuesto: si además le faltan objetos, no se rellenan sus
                # huecos con páginas en blanco dentro del documento del usuario.
                doc.insert_pdf(src, start_at=index if index < doc.page_count else -1)
            else:
                insert_pages(doc, src, start_at=index if index < doc.page_count else -1)
        except RuntimeError as exc:  # «source object number out of range»: un PDF cortado o dañado
            raise NotPdfError(str(exc), path=str(source) if isinstance(source, (str, os.PathLike)) else "") from exc
        for offset, (links, copied) in enumerate(threads):
            _relink_replies(doc, links, copied, _copied_annots(doc[index + offset]))
        return list(range(index, index + count))
    finally:
        src.close()


def extract_document(doc: pymupdf.Document, indices: Sequence[int], toc: list | None = None) -> pymupdf.Document:
    """Documento nuevo con las páginas indicadas, en ese orden.

    Conserva los enlaces entre esas páginas, sus marcadores y los metadatos. Se copia por tramos
    seguidos, sin pasar por una copia del documento entero; no se usa `select` porque quita del
    catálogo formularios, adjuntos y etiquetas. `toc` es `doc.get_toc(simple=False)` ya leído, para
    no repetirlo en cada parte al dividir.
    """
    indices = [int(i) for i in indices]
    if not indices:
        raise EmptyInputError("sin páginas seleccionadas")
    runs: list[list[int]] = []
    for index in indices:
        if runs and index == runs[-1][-1] + 1:
            runs[-1].append(index)
        else:
            runs.append([index])
    out = pymupdf.open()
    for run in runs:
        insert_pages(out, doc, from_page=run[0], to_page=run[-1], links=False)
    positions: dict[int, int] = {}
    for position, index in enumerate(indices):
        positions.setdefault(index, position)
    for position, index in enumerate(indices):
        _copy_links(doc, index, out, out[position], positions)
    kept = _kept_toc(doc, doc.get_toc(simple=False) if toc is None else toc, positions)
    if kept:
        out.set_toc(kept)
    out.set_metadata(dict(doc.metadata or {}))
    keep_protection(out, doc)
    return out


_REF = re.compile(r"\d+\s+\d+\s+R")


def _direct(doc: pymupdf.Document, xref: int, key: str) -> str:
    """Valor de la clave si se puede copiar tal cual a otro documento (sin referencias a objetos)."""
    kind, value = doc.xref_get_key(xref, key)
    if kind == "xref":
        try:
            value = doc.xref_object(int(value.split()[0]), compressed=True)
        except Exception:
            return ""
    elif kind == "null":
        return ""
    return "" if _REF.search(value) else value


def _copy_links(doc: pymupdf.Document, index: int, out: pymupdf.Document, page: pymupdf.Page,
                positions: dict[int, int]) -> None:
    """Enlaces de la página tal cual están en el PDF, con los internos apuntando a su página nueva.

    insert_pdf solo rehace los internos dentro de lo que copia de una vez, no los de destino con nombre,
    y en páginas giradas descoloca el punto de destino; los que van a una página que no está se quitan.
    """
    texts = []
    for link in doc[index].get_links():
        xref = link.get("xref", 0)
        rect = _direct(doc, xref, "Rect") if xref else ""
        if not rect:
            continue
        if link["kind"] in (pymupdf.LINK_GOTO, pymupdf.LINK_NAMED):
            target = link.get("page", -1)
            if target not in positions:
                continue
            dest = doc.xref_get_key(xref, "Dest")
            if dest[0] != "array":
                dest = doc.xref_get_key(xref, "A/D")
            inner = dest[1].strip()[1:-1] if dest[0] == "array" else ""
            if _REF.match(inner.lstrip()):
                view = _REF.sub("", inner, count=1)
            else:  # destino con nombre: MuPDF ya lo ha resuelto (en coordenadas PDF)
                to = pymupdf.Point(link.get("to") or (0, 0))
                view = f"/XYZ {to.x:g} {to.y:g} {link.get('zoom') or 0:g}"
            action = f"/A<</S/GoTo/D[{out.page_xref(positions[target])} 0 R{view}]>>"
        else:
            action = _direct(doc, xref, "A")
            if not action:
                continue
            action = "/A" + action
        style = "".join(f"/{key}{value}" for key in ("Border", "BS", "C", "H", "QuadPoints")
                        if (value := _direct(doc, xref, key)))
        texts.append(f"<</Type/Annot/Subtype/Link/Rect{rect}{style or '/BS<</W 0>>'}{action}>>")
    if texts:
        page._addAnnot_FromString(tuple(texts))


def _kept_toc(doc: pymupdf.Document, toc: list, positions: dict[int, int]) -> list:
    """Marcadores que apuntan a páginas que se quedan; los hijos de uno que se va suben de nivel."""
    kept: list[list] = []
    stack: list[tuple[int, int]] = []  # (nivel original, nivel nuevo) de los antepasados que quedan
    for level, title, page, *rest in toc:
        while stack and stack[-1][0] >= level:
            stack.pop()
        if page >= 1 and page - 1 not in positions:
            continue
        new_level = stack[-1][1] + 1 if stack else 1
        stack.append((level, new_level))
        dest = dict(rest[0]) if rest and isinstance(rest[0], dict) else {}
        dest.pop("xref", None)
        if page < 1 and dest.get("kind") != pymupdf.LINK_URI:
            # Un marcador que abre otro archivo o lanza un programa: esa acción no pasa al documento nuevo (PyMuPDF,
            # además, no sabe volver a escribirla: set_toc fallaba y no se podía dividir ni extraer). Si no tiene
            # nada dentro, se va con las carpetas vacías de más abajo.
            dest = {"kind": pymupdf.LINK_NONE}
        if page >= 1:
            if dest.get("kind") == pymupdf.LINK_NAMED and "to" in dest:
                # El de un destino con nombre viene en coordenadas PDF: se deja como espera set_toc.
                source = doc[page - 1]
                point = pymupdf.Point(dest["to"]) * ~source.rotation_matrix
                dest["to"] = pymupdf.Point(point.x, source.cropbox.height - point.y)
            dest["kind"] = pymupdf.LINK_GOTO
        kept.append([new_level, title, positions[page - 1] + 1 if page >= 1 else -1, dest])
    # Las carpetas (sin página ni otra acción) que se han quedado sin nada dentro sobran.
    result: list[list] = []
    for entry in reversed(kept):
        folder = entry[2] == -1 and entry[3].get("kind", pymupdf.LINK_NONE) == pymupdf.LINK_NONE
        if folder and not (result and result[-1][0] > entry[0]):
            continue
        result.append(entry)
    return result[::-1]


def rotate_pdf(
    source: PdfSource,
    output: str | os.PathLike,
    angle: int,
    pages: str = "",
    password: str | None = None,
    progress: ProgressCallback | None = None,
) -> Path:
    """Herramienta Rotar: gira las páginas indicadas (vacío = todas)."""
    doc = open_pdf(source, password)
    try:
        report(progress, 0, 2)
        indices = parse_page_selection(pages, doc.page_count, allow_empty_all=True)
        rotate_pages(doc, indices, angle)
        report(progress, 1, 2)
        result = save_pdf(doc, output)
        report(progress, 2, 2)
        return result
    finally:
        doc.close()
