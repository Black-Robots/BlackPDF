import pymupdf
import pytest

from blackpdf.core import annotation_edit
from blackpdf.core.annotations import add_shape, add_text_markup
from blackpdf.core.comments import (
    add_page_comment,
    add_reply,
    count_comments,
    delete_comment,
    list_comments,
    page_comments,
    set_comment,
)
from blackpdf.core.errors import InvalidOptionError
from blackpdf.core.text import line_rects, page_words, select_words

from .conftest import build_pdf


def test_add_page_comment_and_list():
    doc = build_pdf(2)
    xref = add_page_comment(doc[1], "Revisar cifras", "Ana")
    comments = list_comments(doc)
    assert len(comments) == 1
    comment = comments[0]
    assert comment.page == 1 and comment.xref == xref
    assert comment.content == "Revisar cifras" and comment.author == "Ana"
    assert comment.kind == "Text"
    assert comment.modified, "lleva fecha"
    assert comment.rect.x0 > doc[1].rect.width - 60, "por defecto en la esquina superior derecha"


def test_default_comments_do_not_overlap():
    doc = build_pdf(1)
    add_page_comment(doc[0], "uno", "Ana")
    add_page_comment(doc[0], "dos", "Ana")
    first, second = page_comments(doc[0])
    assert abs(first.rect.y0 - second.rect.y0) >= 20


def test_drawings_are_not_comments():
    """Un comentario es una nota privada; un resaltado o una flecha son dibujos, no comentarios."""
    doc = build_pdf(1)
    page = doc[0]
    words = select_words(page_words(page), pymupdf.Point(70, 130), pymupdf.Point(200, 135))
    add_text_markup(page, "highlight", line_rects(words), (1, 0.8, 0))
    add_shape(page, "arrow", (100, 300), (200, 360))
    assert page_comments(page) == [] and count_comments(doc) == 0
    note = add_page_comment(page, "Importante", "Luis")
    assert [c.xref for c in page_comments(page)] == [note] and count_comments(doc) == 1


def test_comments_are_never_printed_or_exported():
    from blackpdf.core.annotations import add_note
    from blackpdf.core.comments import hidden_comments

    doc = build_pdf(1)
    page = doc[0]
    plain = page.get_svg_image()
    note = add_note(page, (300, 300), "privado")
    page_note = add_page_comment(page, "también privado", "Ana")
    reply = add_reply(page, page_note, "y esta", "Luis")
    for xref in (note.xref, page_note, reply):
        flags = int(doc.xref_get_key(xref, "F")[1])
        assert not flags & pymupdf.PDF_ANNOT_IS_PRINT, "ni siquiera Acrobat los imprime"
    # Una nota de otro programa, con la marca de imprimir y sin /F escrito.
    foreign = page.add_text_annot((400, 400), "de otro programa")
    doc.xref_set_key(foreign.xref, "F", "null")
    page = doc[0]
    clip = pymupdf.Rect(290, 290, 430, 430)

    def ink() -> int:
        pix = page.get_pixmap(clip=clip, annots=True)
        return sum(1 for value in pix.samples[::3] if value < 200)

    before = ink()
    assert before > 0, "en pantalla se ven"
    with hidden_comments(page):
        assert ink() == 0 and page.get_svg_image() == plain, "como si no estuvieran"
    assert ink() == before
    assert "/F " not in doc.xref_object(foreign.xref), "queda como estaba: sin /F (ni a null)"


def test_replies_are_nested_and_deleted_with_parent():
    doc = build_pdf(1)
    page = doc[0]
    parent = add_page_comment(page, "¿Es correcto?", "Ana")
    reply = add_reply(page, parent, "Sí, revisado", "Luis")
    add_reply(page, reply, "Gracias", "Ana")
    roots = page_comments(page)
    assert len(roots) == 1
    assert roots[0].replies[0].content == "Sí, revisado"
    assert roots[0].replies[0].replies[0].content == "Gracias"
    assert count_comments(doc) == 3
    assert delete_comment(page, parent) == 3
    assert count_comments(doc) == 0


def test_comments_survive_save(tmp_path):
    doc = build_pdf(1)
    parent = add_page_comment(doc[0], "Nota", "Ana")
    add_reply(doc[0], parent, "Respuesta", "Luis")
    path = tmp_path / "c.pdf"
    doc.save(path)
    reopened = pymupdf.open(path)
    roots = page_comments(reopened[0])
    assert roots[0].content == "Nota" and roots[0].replies[0].author == "Luis"


def test_comment_position_is_visual_on_rotated_pages():
    doc = build_pdf(1)
    page = doc[0]
    page.set_rotation(90)
    add_page_comment(page, "girada", "Ana", point=(40, 30))
    comment = page_comments(page)[0]
    assert comment.kind == "Text"
    assert comment.rect.x0 == pytest.approx(40, abs=2) and comment.rect.y0 == pytest.approx(30, abs=2)


def test_comment_validation():
    doc = build_pdf(1)
    with pytest.raises(InvalidOptionError):
        add_page_comment(doc[0], "   ", "Ana")
    with pytest.raises(InvalidOptionError):
        set_comment(doc[0], 99999, "x")
    with pytest.raises(InvalidOptionError):
        delete_comment(doc[0], 99999)


@pytest.mark.parametrize("rotation", [0, 90])
def test_editing_the_comment_of_a_text_box_resizes_it(rotation):
    from blackpdf.core.annotations import add_text_box, text_box_size

    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.set_rotation(rotation)
    width, height = text_box_size("Hola", 14)
    annot = add_text_box(page, pymupdf.Rect(40, 40, 40 + width, 40 + height), "Hola", 14)
    text = "Hola, este es mi comentario sobre el cuadro"
    set_comment(page, annot.xref, text, "Ana")
    page = doc[0]
    comment = annotation_edit.describe(page, annot.xref)
    needed = text_box_size(text, 14)
    assert comment.rect.x0 == pytest.approx(40, abs=0.5) and comment.rect.y0 == pytest.approx(40, abs=0.5)
    assert comment.rect.width >= needed[0] - 0.5 and comment.rect.height >= needed[1] - 0.5
    reopened = pymupdf.open("pdf", doc.tobytes())
    assert [line for line in reopened[0].get_text().splitlines() if line.strip()] == [text], "no se corta"


def test_comment_dates_carry_the_offset_of_today():
    """Como en las propiedades: get_pdf_now() ponía el desfase de verano también en invierno."""
    from blackpdf.core.annotations import add_note

    from .conftest import ZONES_WITH_DST, in_time_zone, local_offset

    for zone in ZONES_WITH_DST:
        with in_time_zone(zone):
            doc = build_pdf(1)
            page = doc[0]
            note = add_note(page, (100, 100), "nota")
            assert note.info["creationDate"].endswith(local_offset()), zone
            xref = add_page_comment(page, "otra", "Ana")
            set_comment(page, xref, "cambiada")
            changed = next(a for a in page.annots() if a.xref == xref)
            assert changed.info["modDate"].endswith(local_offset()), zone


def test_a_note_has_the_note_icon_and_is_private():
    doc = build_pdf(1)
    page = doc[0]
    xref = add_page_comment(page, "Revisar", "Ana", point=(100, 120), color=(0.2, 0.6, 1.0), icon="Note")
    annot = next(a for a in page.annots() if a.xref == xref)
    assert doc.xref_get_key(xref, "Name") == ("name", "/Note")
    assert not annot.flags & pymupdf.PDF_ANNOT_IS_PRINT
    [comment] = page_comments(page)
    assert comment.kind == "Text" and comment.color == pytest.approx((0.2, 0.6, 1.0))


def test_removing_a_text_box_border_leaves_no_trace():
    from blackpdf.core import annotations

    doc = build_pdf(1)
    page = doc[0]
    box = annotations.add_text_box(page, pymupdf.Rect(100, 100, 220, 130), "Hola", 12, border=(1, 0, 0))
    assert doc.xref_get_key(box.xref, annotations.BORDER_KEY)[0] == "array"
    annotations.set_text_box_border(box, None)
    assert annotations.BORDER_KEY not in doc.xref_object(box.xref), "la clave ya no está, ni a null"
    assert annotations.text_box_border(box) is None


def test_flattening_and_resizing_keep_notes_as_notes():
    """Aplanar y redimensionar hornean los dibujos, pero las notas siguen siendo notas privadas (no se queman)."""
    from blackpdf.core.forms import flatten_document
    from blackpdf.core.geometry import resize_document

    def build():
        doc = build_pdf(1)
        page = doc[0]
        add_shape(page, "rect", (300, 300), (400, 400), color=(1, 0, 0), width=2)
        note = add_page_comment(page, "Revisar", "Ana", point=(100, 120), color=(0.2, 0.6, 1.0), icon="Note")
        reply = add_reply(page, note, "Hecho", "Luis")
        add_reply(page, reply, "Gracias", "Ana")
        add_page_comment(page, "De la página", "Eva")
        return doc

    doc = build()
    flatten_document(doc, annotations=True, forms=True)
    page = doc[0]
    assert [a.type[1] for a in page.annots()] == ["Text"] * 4, "el recuadro se hornea; las notas, no"
    roots = page_comments(page)
    note = next(c for c in roots if c.content == "Revisar")
    assert note.author == "Ana" and note.rect.x0 == pytest.approx(100, abs=0.5) and note.rect.y0 == pytest.approx(120, abs=0.5)
    assert note.replies[0].content == "Hecho" and note.replies[0].replies[0].content == "Gracias"
    assert note.color == pytest.approx((0.2, 0.6, 1.0))
    from blackpdf.core import annotations

    assert sum(annotations.is_page_comment(a) for a in page.annots()) == 1
    assert all(not a.flags & pymupdf.PDF_ANNOT_IS_PRINT for a in page.annots())

    source = build()
    width, height = source[0].rect.width, source[0].rect.height
    resized = resize_document(source, "A4")
    page = resized[0]
    note = next(c for c in page_comments(page) if c.content == "Revisar")
    scale = min(page.rect.width / width, page.rect.height / height)
    x0 = (page.rect.width - width * scale) / 2 + 100 * scale
    assert note.rect.x0 == pytest.approx(x0, abs=1) and len(note.replies) == 1, "en su sitio, a la nueva escala"


@pytest.mark.parametrize("turns", [1, 2, 3])
def test_page_comment_stays_top_right_when_the_page_turns(turns):
    from blackpdf.core.pages import rotate_pages

    doc = build_pdf(1)
    xref = add_page_comment(doc[0], "De la página", "Ana")
    note = add_page_comment(doc[0], "Nota suelta", "Ana", point=(100, 300), icon="Note")
    for _ in range(turns):
        rotate_pages(doc, [0], 90)
    page = doc[0]
    by_xref = {c.xref: c.rect for c in page_comments(page)}
    corner = by_xref[xref]
    assert corner.x1 > page.rect.width - 40 and corner.y0 < 40, "arriba a la derecha de como se ve ahora"
    assert by_xref[note] != corner, "la nota suelta gira con la página, como un dibujo"


def test_a_note_that_replies_to_itself_can_be_taken_out_and_deleted():
    """Con /IRT a sí misma, PyMuPDF la borraba como «respuesta» y luego ya no la encontraba («Annot is not bound
    to a page»): aplanar, redimensionar o limpiar el documento fallaban."""
    from blackpdf.core.annotations import delete_annotation
    from blackpdf.core.comments import take_notes

    def build() -> pymupdf.Document:
        doc = build_pdf(1)
        note = doc[0].add_text_annot((100, 100), "sola")
        doc.xref_set_key(note.xref, "IRT", f"{note.xref} 0 R")
        return pymupdf.open("pdf", doc.tobytes())

    doc = build()
    notes = take_notes(doc)
    assert [note.content for note in notes] == ["sola"] and not list(doc[0].annots())
    doc = build()
    page = doc[0]
    assert delete_annotation(page, page.first_annot.xref) and not list(page.annots())
