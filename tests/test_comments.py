import pymupdf
import pytest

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


def test_highlight_quote_and_comment():
    doc = build_pdf(1)
    page = doc[0]
    words = select_words(page_words(page), pymupdf.Point(70, 130), pymupdf.Point(200, 135))
    annot = add_text_markup(page, "highlight", line_rects(words), (1, 0.8, 0))
    comments = page_comments(page)
    assert comments[0].kind == "Highlight"
    assert comments[0].quote.startswith("texto de")
    assert comments[0].content == ""
    set_comment(page, annot.xref, "Importante", author="Luis")
    updated = page_comments(page)[0]
    assert updated.content == "Importante" and updated.author == "Luis"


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


def test_shapes_are_commentable_and_rotation_is_visual():
    doc = build_pdf(1)
    page = doc[0]
    page.set_rotation(90)
    add_shape(page, "rect", (20, 20), (80, 60))
    comment = page_comments(page)[0]
    assert comment.kind == "Square"
    assert comment.rect.x0 == pytest.approx(19, abs=2)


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
    [comment] = page_comments(page)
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
