"""Editar el índice (marcadores): añadir, renombrar, mover, apuntar a otro sitio y quitar."""

import pymupdf
import pytest

from blackpdf.core import annotations, outline
from blackpdf.core.errors import InvalidOptionError
from blackpdf.core.navigation import get_outline, outline_top, page_links

from .conftest import build_pdf


def flat(doc) -> list[tuple[int, str, int]]:
    return [(level, title, page) for level, title, page in doc.get_toc(simple=True)]


def reopened(doc) -> pymupdf.Document:
    return pymupdf.open("pdf", doc.tobytes(garbage=3))


def with_toc() -> pymupdf.Document:
    doc = build_pdf(8)
    doc.set_toc([[1, "Cap 1", 1], [2, "1.1", 2, {"kind": pymupdf.LINK_GOTO, "to": pymupdf.Point(0, 400)}],
                 [2, "1.2", 4], [1, "Cap 2", 6]], collapse=0)
    return doc


def test_add_to_a_document_without_outline():
    doc = build_pdf(3)
    assert outline.add(doc, "  Mi   marcador\n", 1, 250) == 0
    doc = reopened(doc)
    assert flat(doc) == [(1, "Mi marcador", 2)]
    item = get_outline(doc)[0]
    assert (item.page, item.index) == (1, 0) and item.top == pytest.approx(250)


def test_add_goes_in_reading_order():
    doc = with_toc()
    # Entre «Cap 1» (pág. 1) y «1.1» (pág. 2): entra como el primero de dentro del capítulo.
    assert outline.add(doc, "Nota", 0, 300) == 1
    # Tras «1.2», que no tiene nada dentro: a su mismo nivel.
    assert outline.add(doc, "Tabla", 4, 0) == 4
    # Delante de todo lo que hay en la página 2 (que apunta a la altura 400).
    assert outline.add(doc, "Antes", 1, 100) == 2
    assert flat(reopened(doc)) == [(1, "Cap 1", 1), (2, "Nota", 1), (2, "Antes", 2), (2, "1.1", 2), (2, "1.2", 4),
                                   (2, "Tabla", 5), (1, "Cap 2", 6)]


def test_add_keeps_untouched_destinations_exactly():
    doc = with_toc()
    xref = doc.get_toc(simple=False)[1][3]["xref"]
    doc.xref_set_key(xref, "Dest", f"[{doc.page_xref(1)} 0 R/FitH 321]")
    doc.xref_set_key(xref, "C", "[1 0 0]")
    before = doc.xref_object(xref, compressed=True)
    outline.add(doc, "Al final", 7)
    after = doc.xref_object(xref, compressed=True)
    assert "/Dest[9 0 R/FitH 321]".replace("9 0 R", f"{doc.page_xref(1)} 0 R") in after and "/C[1 0 0]" in after
    assert before.count("/Title") == after.count("/Title") == 1


def test_add_on_rotated_and_cropped_pages_lands_where_asked():
    doc = build_pdf(3, size=(600, 800))
    doc[1].set_rotation(90)
    doc[2].set_cropbox(pymupdf.Rect(50, 100, 500, 700))
    outline.add(doc, "Girada", 1, 150)
    outline.add(doc, "Recortada", 2, 220)
    doc = reopened(doc)
    items = get_outline(doc)
    assert [(i.title, i.page) for i in items] == [("Girada", 1), ("Recortada", 2)]
    assert outline_top(doc, items[0]) == pytest.approx(150, abs=0.5)
    assert outline_top(doc, items[1]) == pytest.approx(220, abs=0.5)


def test_rename_and_retarget():
    doc = with_toc()
    outline.rename(doc, 3, "Capítulo dos: ñ €")
    outline.retarget(doc, 2, 7, 222)
    doc = reopened(doc)
    assert flat(doc)[2:] == [(2, "1.2", 8), (1, "Capítulo dos: ñ €", 6)]
    assert outline_top(doc, get_outline(doc)[0].children[1]) == pytest.approx(222, abs=0.5)
    with pytest.raises(InvalidOptionError):
        outline.rename(doc, 0, "   ")
    with pytest.raises(InvalidOptionError):
        outline.rename(doc, 9, "No existe")
    with pytest.raises(InvalidOptionError):
        outline.retarget(doc, 0, 99)


def test_retarget_replaces_an_action():
    doc = build_pdf(3)
    doc.set_toc([[1, "Web", -1, {"kind": pymupdf.LINK_URI, "uri": "https://example.org"}]])
    outline.retarget(doc, 0, 2)
    doc = reopened(doc)
    assert flat(doc) == [(1, "Web", 3)]
    assert "/A" not in doc.xref_object(doc.get_toc(simple=False)[0][3]["xref"], compressed=True)


def test_remove_takes_the_children_and_leaves_valid_links():
    doc = with_toc()
    assert outline.remove(doc, 0) == 3
    doc = reopened(doc)
    assert flat(doc) == [(1, "Cap 2", 6)]
    text = doc.xref_object(doc.get_toc(simple=False)[0][3]["xref"], compressed=True)
    assert "/Prev" not in text and "/Next" not in text and "null" not in text
    assert outline.remove(doc, 0) == 1
    assert doc.get_toc() == [] and doc.xref_get_key(doc.pdf_catalog(), "Outlines")[0] == "null"
    assert reopened(doc).get_toc() == []


def test_arrange_moves_nests_and_fixes_level_jumps():
    doc = with_toc()
    # «Cap 2» delante, «1.2» colgando de «1.1» y un salto de nivel imposible (de 1 a 3) que se corrige.
    outline.arrange(doc, [(3, 3), (0, 1), (1, 2), (2, 3)])
    doc = reopened(doc)
    assert flat(doc) == [(1, "Cap 2", 6), (1, "Cap 1", 1), (2, "1.1", 2), (3, "1.2", 4)]
    root = int(doc.xref_get_key(doc.pdf_catalog(), "Outlines")[1].split()[0])
    assert doc.xref_get_key(root, "Count") == ("int", "4"), "todo desplegado: se ven los cuatro"
    with pytest.raises(InvalidOptionError):
        outline.arrange(doc, [(0, 1), (0, 1)])


def test_arrange_keeps_folded_branches_folded():
    doc = build_pdf(4)
    doc.set_toc([[1, "A", 1], [2, "A.1", 2], [1, "B", 3]], collapse=1)
    assert get_outline(doc)[0].open is False
    outline.arrange(doc, [(2, 1), (0, 1), (1, 2)])
    doc = reopened(doc)
    items = get_outline(doc)
    assert [i.title for i in items] == ["B", "A"] and items[1].open is False
    root = int(doc.xref_get_key(doc.pdf_catalog(), "Outlines")[1].split()[0])
    assert doc.xref_get_key(root, "Count") == ("int", "2"), "lo de dentro de un marcador plegado no cuenta"
    assert doc.xref_get_key(doc.get_toc(simple=False)[1][3]["xref"], "Count") == ("int", "-1")


def test_damaged_outline_is_rebuilt_before_editing():
    doc = with_toc()
    first, second = (entry[3]["xref"] for entry in doc.get_toc(simple=False)[:2])
    # Un índice con un ciclo: el último hermano vuelve al primero.
    doc.xref_set_key(doc.get_toc(simple=False)[2][3]["xref"], "Next", f"{second} 0 R")
    doc.init_doc()
    outline.add(doc, "Nuevo", 7)
    doc = reopened(doc)
    assert "Nuevo" in [title for _level, title, _page in flat(doc)] and first


def test_place_for_and_only_pdf():
    doc = with_toc()
    assert outline.place_for(doc, 0, 0) == outline.Place(1, 2)
    assert outline.place_for(doc, 7) == outline.Place(4, 1)
    assert outline.place_for(build_pdf(2), 1) == outline.Place(0, 1)
    with pytest.raises(InvalidOptionError):
        outline.add(doc, "", 0)
    with pytest.raises(InvalidOptionError):
        outline.add(doc, "Fuera", 99)


def test_links_carry_the_exact_destination():
    doc = build_pdf(4, size=(600, 800))
    doc[2].set_rotation(90)
    doc[3].set_cropbox(pymupdf.Rect(50, 100, 500, 700))
    texts = []
    for target in (1, 2, 3):
        xref = doc.page_xref(target)
        texts.append(f"<</Type/Annot/Subtype/Link/Rect[10 {700 - 40 * target} 100 {730 - 40 * target}]"
                     f"/Dest[{xref} 0 R/XYZ 100 500 0]>>")
        texts.append(f"<</Type/Annot/Subtype/Link/Rect[110 {700 - 40 * target} 200 {730 - 40 * target}]"
                     f"/Dest(n{target})>>")
    texts.append(f"<</Type/Annot/Subtype/Link/Rect[10 500 100 530]/Dest[{doc.page_xref(1)} 0 R/Fit]>>")
    doc[0]._addAnnot_FromString(tuple(texts))
    names = "".join(f"(n{t})[{doc.page_xref(t)} 0 R/XYZ 100 500 0]" for t in (1, 2, 3))
    doc.xref_set_key(doc.pdf_catalog(), "Names", f"<</Dests<</Names[{names}]>>>>")
    doc = reopened(doc)
    links = page_links(doc[0])
    assert len(links) == 7
    for link in links[:6]:
        expected = pymupdf.Point(100, 500) * ~annotations.to_pdf_matrix(doc[link.page])
        assert link.top == pytest.approx(expected.y, abs=0.5), link
    assert links[6].page == 1 and links[6].top == 0, "/Fit lleva al principio de la página"


@pytest.mark.parametrize("view, top", [("/Fit", 0), ("/FitB", 0), ("/FitH null", 0), ("/XYZ null null 0", 0),
                                        ("/XYZ 10 null 0", 0), ("/FitH 300", 542), ("/XYZ 100 500 0", 342)])
def test_named_destinations_without_a_height_go_to_the_top_of_the_page(view, top):
    """MuPDF da (0, 0) en coordenadas PDF cuando el destino no dice altura: no es el pie de la página."""
    doc = build_pdf(2)
    doc[0]._addAnnot_FromString(("<</Type/Annot/Subtype/Link/Rect[10 700 100 730]/Dest(sitio)>>",))
    doc.xref_set_key(doc.pdf_catalog(), "Names", f"<</Dests<</Names[(sitio)[{doc.page_xref(1)} 0 R{view}]]>>>>")
    doc.set_toc([[1, "Por nombre", 2]])
    doc.xref_set_key(doc.get_toc(simple=False)[0][3]["xref"], "Dest", "(sitio)")
    doc = reopened(doc)
    link = page_links(doc[0])[0]
    assert link.page == 1 and link.top == pytest.approx(top, abs=0.5)
    item = get_outline(doc)[0]
    assert item.page == 1 and item.xref > 0 and outline_top(doc, item) == pytest.approx(top, abs=0.5)
    assert outline.place_for(doc, 1, 0).index == (1 if top <= outline.SAME_PLACE else 0)


def test_outline_top_of_named_destination():
    doc = build_pdf(3, size=(600, 800))
    doc[1].set_rotation(90)
    doc.set_toc([[1, "Por nombre", 2]])
    xref = doc.get_toc(simple=False)[0][3]["xref"]
    doc.xref_set_key(doc.pdf_catalog(), "Names", f"<</Dests<</Names[(aqui)[{doc.page_xref(1)} 0 R/XYZ 100 500 0]]>>>>")
    doc.xref_set_key(xref, "Dest", "(aqui)")
    doc = reopened(doc)
    item = get_outline(doc)[0]
    expected = pymupdf.Point(100, 500) * ~annotations.to_pdf_matrix(doc[1])
    assert item.page == 1 and outline_top(doc, item) == pytest.approx(expected.y, abs=0.5)


def test_preview_area_starts_at_the_text_it_points_to():
    from blackpdf.core.navigation import preview_area

    doc = build_pdf(1)  # texto en x=72: «P1» en y≈80-100 y una línea en y≈130-142
    page = doc[0]
    area = preview_area(page, 128)
    assert area.y0 == pytest.approx(114) and (area.width, area.height) == (460, 190)
    assert area.x0 == pytest.approx(72 - 14), "desde el margen del texto, no desde el borde de la página"
    assert preview_area(page, 0).y0 == 0 and preview_area(page, 9999).y1 == pytest.approx(page.rect.height)
    blank = pymupdf.open()
    blank.new_page(width=600, height=800)
    assert preview_area(blank[0], 300).x0 == pytest.approx(70), "sin texto, centrada"
    small = pymupdf.open()
    small.new_page(width=200, height=120)
    assert tuple(preview_area(small[0], 50)) == (0, 0, 200, 120), "una página menor que la vista: entera"
    page.set_rotation(90)
    rotated = preview_area(page, 100)
    assert rotated.x1 <= page.rect.width and rotated.y1 <= page.rect.height
