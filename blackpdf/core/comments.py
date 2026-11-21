"""Comentarios: notas privadas sobre el documento y sus respuestas en hilo.

Un comentario es una nota (anotación PDF /Text): texto que se guarda dentro del PDF y que en
pantalla se ve como un icono, pero que no se imprime ni se exporta. Los dibujos y las marcas
(flechas, formas, resaltados, sellos...) son otra cosa: se ven, se imprimen y no son comentarios.
Las respuestas son notas con /IRT apuntando a la original, como hacen Acrobat y otros lectores.
Las coordenadas que se reciben y devuelven son las visibles de la página.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

import pymupdf
from pymupdf import mupdf

from . import annotation_edit, annotations, measure
from .document import format_pdf_date
from .errors import InvalidOptionError
from .metadata import pdf_date

NOTE_SIZE = 20


@dataclass
class Comment:
    page: int
    xref: int
    kind: str
    """Tipo PDF de la anotación: "Text", "FreeText", "Highlight", "Ink"..."""
    content: str
    author: str
    modified: str
    rect: pymupdf.Rect
    """Rectángulo visible."""
    color: tuple[float, float, float] | None = None
    replies: list["Comment"] = field(default_factory=list)


def _comment(page: pymupdf.Page, annot: pymupdf.Annot) -> Comment:
    info = annot.info or {}
    colors = annot.colors or {}
    stroke = colors.get("stroke") or colors.get("fill")
    return Comment(
        page=page.number,
        xref=annot.xref,
        kind=annot.type[1],
        content=(info.get("content") or "").strip(),
        author=(info.get("title") or "").strip(),
        modified=format_pdf_date(info.get("modDate") or info.get("creationDate") or ""),
        rect=pymupdf.Rect(annot.rect) * page.rotation_matrix,
        color=tuple(stroke[:3]) if stroke and len(stroke) >= 3 else None,
    )


def is_comment(annot: pymupdf.Annot) -> bool:
    return annot.type[0] == pymupdf.PDF_ANNOT_TEXT


def page_comments(page: pymupdf.Page) -> list[Comment]:
    """Comentarios de una página, con sus respuestas anidadas, de arriba abajo."""
    items: dict[int, Comment] = {}
    parents: dict[int, int] = {}
    for annot in annotations.page_annots(page):
        if not is_comment(annot):
            continue
        items[annot.xref] = _comment(page, annot)
        if annot.irt_xref:
            parents[annot.xref] = annot.irt_xref
    roots: list[Comment] = []
    for xref, comment in items.items():
        parent = parents.get(xref)
        if parent in items:
            items[parent].replies.append(comment)
        else:
            roots.append(comment)
    roots.sort(key=lambda c: (round(c.rect.y0), c.rect.x0))
    return roots


def list_comments(doc: pymupdf.Document) -> list[Comment]:
    """Todos los comentarios del documento, en orden de página y posición."""
    result: list[Comment] = []
    for page in doc:
        result.extend(page_comments(page))
    return result


def count_comments(doc: pymupdf.Document) -> int:
    total = 0
    for page in doc:
        total += sum(1 for _xref, kind, _id in page.annot_xrefs() if kind == pymupdf.PDF_ANNOT_TEXT)
    return total


@dataclass
class SavedNote:
    """Una nota apartada del documento (para volver a ponerla tal cual)."""

    page: int
    point: tuple[float, float]
    """Esquina superior izquierda de su icono, en coordenadas visibles."""
    content: str
    author: str
    created: str
    modified: str
    color: tuple[float, float, float] | None
    icon: str
    page_comment: bool
    reply_to: int | None
    """Posición en la lista de la nota a la que responde."""


def take_notes(doc: pymupdf.Document) -> list[SavedNote]:
    """Saca las notas (los comentarios) del documento y las devuelve, para volver a ponerlas con `put_notes`.

    Para lo que hornea las anotaciones en la página (aplanar, redimensionar): las notas son privadas y no se
    queman en el contenido; se apartan y luego vuelven como notas.
    """
    saved: list[SavedNote] = []
    for page in doc:
        pending = [a for a in annotations.page_annots(page) if is_comment(a)]
        index_of = {}
        # Cada una detrás de aquella a la que responde: al volver a ponerlas, la referencia ya existe.
        notes = []
        while pending:
            ready = [a for a in pending if a.irt_xref not in {p.xref for p in pending}]
            if not ready:
                ready = pending  # una referencia en círculo (archivo raro): tal cual
            notes += ready
            pending = [a for a in pending if a not in ready]
        for annot in notes:
            info = annot.info or {}
            colors = annot.colors or {}
            stroke = colors.get("stroke")
            visible = pymupdf.Rect(annot.rect) * page.rotation_matrix
            index_of[annot.xref] = len(saved)
            saved.append(SavedNote(
                page=page.number, point=(visible.normalize().x0, visible.normalize().y0),
                content=info.get("content") or "", author=info.get("title") or "",
                created=info.get("creationDate") or "", modified=info.get("modDate") or "",
                color=tuple(stroke[:3]) if stroke and len(stroke) >= 3 else None,
                icon=doc.xref_get_key(annot.xref, "Name")[1].lstrip("/") or "Note",
                page_comment=annotations.is_page_comment(annot),
                reply_to=index_of.get(annot.irt_xref),
            ))
        for xref in sorted(index_of, reverse=True):
            annot = annotations.find_annot(page, xref)
            if annot is not None:
                annotations.remove_annot(page, annot)
    return saved


def put_notes(doc: pymupdf.Document, notes: list[SavedNote], place=None) -> None:
    """Vuelve a poner las notas de `take_notes`. `place(página, punto)` da su sitio nuevo (si la página cambió)."""
    created: list[int] = []
    for note in notes:
        point = place(note.page, note.point) if place is not None else note.point
        page = doc[note.page]
        annot = page.add_text_annot(pymupdf.Point(point) * page.derotation_matrix, note.content, icon=note.icon)
        if note.color is not None:
            annot.set_colors(stroke=note.color)
        if note.reply_to is not None and note.reply_to < len(created):
            annot.set_irt_xref(created[note.reply_to])
        annotations.make_private(annot)
        if note.page_comment:
            annotations.mark_page_comment(annot)
        info = {"title": note.author, "content": note.content}
        if note.created:
            info["creationDate"] = note.created
        if note.modified:
            info["modDate"] = note.modified
        annot.set_info(**info)
        annot.update()
        created.append(annot.xref)


@contextmanager
def hidden_comments(page: pymupdf.Page) -> Iterator[None]:
    """Las notas de la página, ocultas mientras dura el bloque: lo que se imprime o se exporta no las lleva.

    Se tocan a bajo nivel y se dejan exactamente como estaban (con /F o sin él), así que el documento
    no cambia: ni para deshacer ni para guardar añadiendo cambios.
    """
    doc = page.parent
    saved: list[tuple[int, str | None]] = []
    try:
        for xref, kind, _id in page.annot_xrefs():
            if kind != pymupdf.PDF_ANNOT_TEXT:
                continue
            found, value = doc.xref_get_key(xref, "F")
            saved.append((xref, value if found == "int" else None))
            flags = int(value) if found == "int" else 0
            doc.xref_set_key(xref, "F", str(flags | pymupdf.PDF_ANNOT_IS_HIDDEN))
        yield
    finally:
        for xref, value in saved:
            if value is not None:
                doc.xref_set_key(xref, "F", value)
            else:
                # No tenía /F: se quita del todo (escrita a null, la clave se quedaría en el archivo).
                mupdf.pdf_dict_dels(mupdf.pdf_load_object(pymupdf._as_pdf_document(doc), xref), "F")


def _find(page: pymupdf.Page, xref: int) -> pymupdf.Annot:
    annot = annotations.find_annot(page, xref)
    if annot is None:
        raise InvalidOptionError(f"anotación {xref} no encontrada", option="xref")
    return annot


def _stamp(annot: pymupdf.Annot, author: str | None = None, content: str | None = None) -> None:
    now = pdf_date()
    info = {"modDate": now}
    if not (annot.info or {}).get("creationDate"):
        info["creationDate"] = now
    if author is not None:
        info["title"] = author
    if content is not None:
        info["content"] = content
    annot.set_info(**info)
    if annot.type[0] == pymupdf.PDF_ANNOT_FREE_TEXT:
        annotations.draw_text_box(annot)
    else:
        annot.update()
    if measure.is_measurement(annot):
        measure.redraw(annot.parent, annot)  # update() dibuja la figura sin su cifra


def set_comment(page: pymupdf.Page, xref: int, text: str, author: str | None = None) -> None:
    """Cambia el texto del comentario de una anotación (vacío = sin comentario)."""
    annot = _find(page, xref)
    text = text.strip()
    if annot.type[0] == pymupdf.PDF_ANNOT_FREE_TEXT and text:
        # En un cuadro de texto el comentario es lo que se lee en la página: el cuadro se ajusta a él.
        annotation_edit.fit_text_box(page, annot, text)
    _stamp(annot, author=author, content=text)


def add_page_comment(
    page: pymupdf.Page,
    text: str,
    author: str,
    point: tuple[float, float] | None = None,
    color: tuple[float, float, float] = (1.0, 0.78, 0.2),
    icon: str = "Comment",
) -> int:
    """Nota de comentario en la página. Sin punto, es el comentario de la página entera: va en su esquina superior
    derecha y no se mueve. `icon`: «Comment» (bocadillo) o «Note» (pósit)."""
    if not text.strip():
        raise InvalidOptionError("comentario vacío", option="text")
    whole_page = point is None
    if point is None:
        taken = [c.rect for c in page_comments(page) if c.kind == "Text"]
        x = page.rect.width - NOTE_SIZE - 16
        y = 16.0
        while any(abs(r.x0 - x) < NOTE_SIZE and abs(r.y0 - y) < NOTE_SIZE for r in taken):
            y += NOTE_SIZE + 8
        point = (x, y)
    target = pymupdf.Point(point) * page.derotation_matrix
    annot = page.add_text_annot(target, text.strip(), icon=icon)
    annot.set_colors(stroke=color)
    annotations.make_private(annot)
    if whole_page:
        annotations.mark_page_comment(annot)
    _stamp(annot, author=author)
    return annot.xref


def place_page_comments(page: pymupdf.Page) -> None:
    """Los comentarios de la página, otra vez en su esquina superior derecha (al girarla se irían a otra)."""
    marked = sorted((a for a in annotations.page_annots(page) if annotations.is_page_comment(a)),
                    key=lambda a: a.xref)
    x = page.rect.width - NOTE_SIZE - 16
    for position, annot in enumerate(marked):
        visible = (pymupdf.Rect(annot.rect) * page.rotation_matrix).normalize()
        dx, dy = x - visible.x0, 16.0 + position * (NOTE_SIZE + 8) - visible.y0
        if abs(dx) > 0.01 or abs(dy) > 0.01:
            annotation_edit.shift(page, annot, dx, dy)


def add_reply(page: pymupdf.Page, parent_xref: int, text: str, author: str) -> int:
    """Respuesta a un comentario existente (anotación de texto con /IRT)."""
    if not text.strip():
        raise InvalidOptionError("respuesta vacía", option="text")
    parent = _find(page, parent_xref)
    corner = pymupdf.Point(parent.rect.x0, parent.rect.y0)
    reply = page.add_text_annot(corner, text.strip(), icon="Comment")
    reply.set_irt_xref(parent.xref)
    colors = parent.colors or {}
    if colors.get("stroke"):
        reply.set_colors(stroke=colors["stroke"])
    annotations.make_private(reply)
    _stamp(reply, author=author)
    return reply.xref


def delete_comment(page: pymupdf.Page, xref: int) -> int:
    """Elimina la anotación y sus respuestas. Devuelve cuántas se borraron."""
    doomed = {xref}
    changed = True
    replies = [(annot.xref, annot.irt_xref) for annot in annotations.page_annots(page) if annot.irt_xref]
    while changed:
        changed = False
        for child, parent in replies:
            if parent in doomed and child not in doomed:
                doomed.add(child)
                changed = True
    removed = 0
    for target in sorted(doomed, reverse=True):
        # Se vuelve a buscar cada vez: borrar una anotación invalida las demás referencias.
        annot = annotations.find_annot(page, target)
        if annot is not None:
            annotations.remove_annot(page, annot)
            removed += 1
    if removed == 0:
        raise InvalidOptionError(f"anotación {xref} no encontrada", option="xref")
    return removed
