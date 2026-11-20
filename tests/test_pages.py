import pymupdf
import pytest

from blackpdf.core.errors import EmptyInputError, InvalidOptionError, LastPageError
from blackpdf.core.pages import (
    delete_pages,
    duplicate_pages,
    extract_document,
    insert_blank_page,
    insert_pdf_pages,
    move_pages,
    moved_order,
    reorder_pages,
    rotate_pages,
    rotate_pdf,
)

from .conftest import build_pdf, page_labels


def test_rotate_pages_accumulates():
    doc = build_pdf(3)
    rotate_pages(doc, [0, 2], 90)
    rotate_pages(doc, [0], 90)
    assert [p.rotation for p in doc] == [180, 0, 90]
    rotate_pages(doc, [2], -90)
    assert doc[2].rotation == 0


def test_rotate_rejects_odd_angles():
    with pytest.raises(InvalidOptionError):
        rotate_pages(build_pdf(1), [0], 45)


def test_delete_pages():
    doc = build_pdf(4)
    delete_pages(doc, [1, 3])
    assert page_labels(doc) == ["P1", "P3"]


def test_delete_all_pages_is_refused():
    doc = build_pdf(2)
    with pytest.raises(LastPageError):
        delete_pages(doc, [0, 1])


def test_delete_requires_selection():
    with pytest.raises(EmptyInputError):
        delete_pages(build_pdf(2), [])


def test_duplicate_pages():
    doc = build_pdf(3)
    new = duplicate_pages(doc, [0, 2])
    assert page_labels(doc) == ["P1", "P1", "P2", "P3", "P3"]
    assert new == [1, 4]


def test_duplicate_is_independent():
    doc = build_pdf(1)
    duplicate_pages(doc, [0])
    doc[1].add_rect_annot(pymupdf.Rect(10, 10, 50, 50))
    assert len(list(doc[0].annots())) == 0


@pytest.mark.parametrize(
    "selection,target,expected,new_indices",
    [
        ([0], 3, ["P2", "P3", "P1", "P4"], [2]),
        ([3], 0, ["P4", "P1", "P2", "P3"], [0]),
        ([0, 2], 4, ["P2", "P4", "P1", "P3"], [2, 3]),
        ([1, 3], 1, ["P1", "P2", "P4", "P3"], [1, 2]),
        ([1], 1, ["P1", "P2", "P3", "P4"], [1]),
    ],
)
def test_move_pages(selection, target, expected, new_indices):
    doc = build_pdf(4)
    assert move_pages(doc, selection, target) == new_indices
    assert page_labels(doc) == expected


def test_reorder_pages():
    doc = build_pdf(3)
    reorder_pages(doc, [2, 0, 1])
    assert page_labels(doc) == ["P3", "P1", "P2"]
    with pytest.raises(InvalidOptionError):
        reorder_pages(doc, [0, 0, 1])


def test_insert_blank_page_uses_neighbour_size():
    doc = build_pdf(2, size=(300, 400))
    index = insert_blank_page(doc, 1)
    assert index == 1 and doc.page_count == 3
    assert (doc[1].rect.width, doc[1].rect.height) == (300, 400)
    assert doc[1].get_text().strip() == ""
    insert_blank_page(doc, 99, 200, 200)
    assert doc[-1].rect.width == 200


def test_insert_pdf_pages(make_pdf):
    other = make_pdf(pages=3, prefix="Q")
    doc = build_pdf(2)
    new = insert_pdf_pages(doc, other, 1, pages=[2, 0])
    assert new == [1, 2]
    labels = [label for label in page_labels(doc)]
    assert doc.page_count == 4
    assert doc[1].get_text().startswith("Q3")
    assert doc[2].get_text().startswith("Q1")
    assert labels[0] == "P1" and labels[3] == "P2"


def test_insert_pdf_at_end(make_pdf):
    doc = build_pdf(1)
    insert_pdf_pages(doc, make_pdf(pages=2, prefix="Q"), doc.page_count)
    assert doc[2].get_text().startswith("Q2")


def test_extract_document_keeps_order():
    out = extract_document(build_pdf(4), [3, 0])
    assert page_labels(out) == ["P4", "P1"]


def test_rotate_pdf_tool(make_pdf, tmp_path):
    output = tmp_path / "girado.pdf"
    rotate_pdf(make_pdf(pages=3), output, 270, pages="2-3")
    doc = pymupdf.open(output)
    assert [p.rotation for p in doc] == [0, 270, 270]


def test_moved_order_tells_when_nothing_moves():
    assert moved_order(4, [1], 1) == [0, 1, 2, 3] == moved_order(4, [1], 2), "soltada en su sitio"
    assert moved_order(4, [0, 1], 4) == [2, 3, 0, 1]


def test_duplicate_and_insert_keep_comment_replies(tmp_path):
    from blackpdf.core.annotations import add_shape
    from blackpdf.core.comments import add_page_comment, add_reply, page_comments

    doc = build_pdf(1)
    page = doc[0]
    root = add_page_comment(page, "Comentario raíz", "Ana", (100, 100))
    reply = add_reply(page, root, "Respuesta", "Luis")
    add_reply(page, reply, "Respuesta a la respuesta", "Eva")
    shape = add_shape(page, "rect", (200, 200), (300, 300))
    add_reply(page, shape.xref, "Sobre el recuadro", "Eva")
    doc = pymupdf.open("pdf", doc.tobytes())
    path = tmp_path / "comentado.pdf"
    doc.save(path)

    def threads(page):
        def tree(comment):
            return (comment.content, [tree(r) for r in comment.replies])
        return sorted(tree(c) for c in page_comments(page))

    expected = threads(doc[0])
    # El recuadro es un dibujo, no un comentario: lo que alguien escribió sobre él sale como comentario suelto.
    assert expected == sorted([("Sobre el recuadro", []),
                               ("Comentario raíz", [("Respuesta", [("Respuesta a la respuesta", [])])])])
    duplicate_pages(doc, [0])
    assert threads(doc[0]) == expected and threads(doc[1]) == expected
    reply_xrefs = [a.irt_xref for a in doc[1].annots() if a.irt_xref]
    assert reply_xrefs and all(x in [a.xref for a in doc[1].annots()] for x in reply_xrefs), "en la copia"
    insert_pdf_pages(doc, str(path), 2)
    assert doc.page_count == 3 and threads(doc[2]) == expected


def test_insert_damaged_pdf_is_a_clear_error(tmp_path):
    from blackpdf.core.errors import NotPdfError

    data = build_pdf(6).tobytes()
    path = tmp_path / "truncado.pdf"
    path.write_bytes(data[: len(data) // 2])
    doc = build_pdf(2)
    with pytest.raises(NotPdfError) as error:
        insert_pdf_pages(doc, str(path), 1)
    assert error.value.params.get("path") == str(path)


def test_moving_pages_keeps_attachments_form_labels_and_the_rest_of_the_catalog():
    doc = build_pdf(3)
    doc.embfile_add("a.txt", b"hola")
    widget = pymupdf.Widget()
    widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    widget.field_name = "nombre"
    widget.field_value = "Ana"
    widget.rect = pymupdf.Rect(72, 100, 200, 120)
    doc[0].add_widget(widget)
    doc.set_page_labels([{"startpage": 0, "prefix": "A-", "style": "D", "firstpagenum": 1}])
    doc.xref_set_key(doc.pdf_catalog(), "Lang", "(es-ES)")
    doc = pymupdf.open("pdf", doc.tobytes())
    move_pages(doc, [0], 3)
    reorder_pages(doc, [2, 0, 1])
    saved = pymupdf.open("pdf", doc.tobytes(garbage=3))
    assert saved.embfile_count() == 1 and saved.embfile_get("a.txt") == b"hola"
    assert saved.is_form_pdf and [w.field_value for p in saved for w in p.widgets()] == ["Ana"]
    assert [p.get_label() for p in saved] == ["A-1", "A-2", "A-3"]
    assert saved.xref_get_key(saved.pdf_catalog(), "Lang") == ("string", "es-ES")
    assert page_labels(saved) == ["P1", "P2", "P3"]


_HOSTILE = {
    # /PageLabels cuyo /Kids vuelve a sí mismo: MuPDF lo recorría sin fin al insertar o borrar una página.
    "labels": """
x = doc.get_new_xref()
doc.update_object(x, f"<</Kids[{x} 0 R {x} 0 R]>>")
doc.xref_set_key(doc.pdf_catalog(), "PageLabels", f"{x} 0 R")
""",
    # La raíz del árbol de páginas con /Parent (ella misma).
    "pages_parent": """
x = int(doc.xref_get_key(doc.pdf_catalog(), "Pages")[1].split()[0])
doc.xref_set_key(x, "Parent", f"{x} 0 R")
""",
    # Campos de formulario cuyo /Kids vuelve a un campo anterior.
    "field_kids": """
a, b, w = doc.get_new_xref(), doc.get_new_xref(), doc.get_new_xref()
doc.update_object(a, f"<</T(a)/Kids[{b} 0 R]>>")
doc.update_object(b, f"<</T(b)/Parent {a} 0 R/Kids[{a} 0 R {w} 0 R]>>")
doc.update_object(w, f"<</Type/Annot/Subtype/Widget/Rect[72 600 300 630]/FT/Tx/T(c)/Parent {b} 0 R>>")
doc.xref_set_key(doc[0].xref, "Annots", f"[{w} 0 R]")
doc.xref_set_key(doc.pdf_catalog(), "AcroForm", f"<</Fields[{a} 0 R]>>")
""",
    # Un campo suelto (ni siquiera hay /AcroForm) cuyo /Parent da vueltas.
    "field_parent": """
a, b, w = doc.get_new_xref(), doc.get_new_xref(), doc.get_new_xref()
doc.update_object(a, f"<</T(a)/Parent {b} 0 R>>")
doc.update_object(b, f"<</T(b)/Parent {a} 0 R>>")
doc.update_object(w, f"<</Type/Annot/Subtype/Widget/Rect[72 600 300 630]/FT/Tx/Parent {a} 0 R>>")
doc.xref_set_key(doc[0].xref, "Annots", f"[{w} 0 R]")
""",
}


@pytest.mark.parametrize("kind", sorted(_HOSTILE))
def test_organizing_pages_survives_trees_that_loop(kind, tmp_path):
    """Con estos PDF, MuPDF se caía (pila agotada) o no terminaba nunca al duplicar, insertar, borrar o mover
    páginas. Va en otro proceso y con límite de tiempo: si vuelve a pasar, la prueba falla en vez de llevarse
    por delante a las demás."""
    import subprocess
    import sys
    from pathlib import Path

    code = f"""
import sys
import pymupdf
from blackpdf.core import pages
from blackpdf.core.document import open_pdf
doc = pymupdf.open()
for number in range(3):
    doc.new_page().insert_text((72, 100), f"P{{number + 1}}")
{_HOSTILE[kind]}
other = pymupdf.open()
other.new_page()
doc = open_pdf(doc.tobytes())
pages.duplicate_pages(doc, [0])
pages.insert_blank_page(doc, 0)
pages.insert_pdf_pages(doc, other.tobytes(), 1)
pages.delete_pages(doc, [0])
pages.move_pages(doc, [0], doc.page_count)
pages.reorder_pages(doc, list(reversed(range(doc.page_count))))
copy = pymupdf.open("pdf", doc.tobytes(garbage=3))
assert copy.page_count == 5 and not copy.is_repaired
print([page.get_text().strip() for page in copy])
"""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=60, text=True,
                          cwd=Path(__file__).resolve().parent.parent)
    assert done.returncode == 0, done.stderr[-600:]
    assert done.stdout.strip().endswith("['', 'P3', 'P2', 'P1', 'P1']"), done.stdout
