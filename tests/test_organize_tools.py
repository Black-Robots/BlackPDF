"""Unir, dividir, alternar y extraer."""

import pymupdf
import pytest

from blackpdf.core.alternate import alternate_pdfs, interleave_order
from blackpdf.core.errors import EmptyInputError, InvalidRangeError
from blackpdf.core.merge import merge_pdfs
from blackpdf.core.split import extract_pages, split_by_ranges, split_each_page, split_every

from .conftest import page_labels


def test_merge_keeps_order_and_adds_bookmarks(make_pdf, tmp_path):
    a = make_pdf(pages=2, prefix="A", name="primero.pdf")
    b = make_pdf(pages=1, prefix="B", name="segundo.pdf")
    output = tmp_path / "unido.pdf"
    steps = []
    merge_pdfs([b, a], output, progress=lambda d, t: steps.append((d, t)))
    doc = pymupdf.open(output)
    assert [p.get_text().split()[0] for p in doc] == ["B1", "A1", "A2"]
    assert doc.get_toc() == [[1, "segundo", 1], [1, "primero", 2]]
    assert steps and steps[-1][0] == steps[-1][1]


def test_merge_nests_existing_bookmarks(make_pdf, tmp_path):
    a = make_pdf(pages=2, name="libro.pdf")
    doc = pymupdf.open(a)
    doc.set_toc([[1, "Capítulo", 2]])
    doc.saveIncr()
    doc.close()
    output = tmp_path / "unido.pdf"
    merge_pdfs([make_pdf(pages=1, name="portada.pdf"), a], output)
    assert pymupdf.open(output).get_toc() == [[1, "portada", 1], [1, "libro", 2], [2, "Capítulo", 3]]


def test_merge_without_bookmarks(make_pdf, tmp_path):
    output = tmp_path / "unido.pdf"
    merge_pdfs([make_pdf(), make_pdf()], output, add_bookmarks=False)
    assert pymupdf.open(output).get_toc() == []


def _with_toc(path, toc):
    doc = pymupdf.open(path)
    doc.set_toc(toc)
    doc.saveIncr()
    doc.close()
    return path


def test_merge_keeps_bookmarks_without_destination(make_pdf, tmp_path):
    # Un marcador «carpeta» (sin destino) con hijos: soltarlo dejaba a los hijos colgando.
    a = _with_toc(make_pdf(pages=3, name="libro.pdf"), [[1, "Parte", -1], [2, "Uno", 2], [2, "Dos", 3]])
    output = tmp_path / "unido.pdf"
    merge_pdfs([make_pdf(pages=1, name="portada.pdf"), a], output)
    assert pymupdf.open(output).get_toc() == [
        [1, "portada", 1], [1, "libro", 2], [2, "Parte", -1], [3, "Uno", 3], [3, "Dos", 4]]


def test_merge_without_file_bookmarks_keeps_the_original_ones(make_pdf, tmp_path):
    a = _with_toc(make_pdf(pages=2, name="a.pdf"), [[1, "Capítulo A", 2]])
    b = _with_toc(make_pdf(pages=2, name="b.pdf"), [[1, "Capítulo B", 1], [2, "Apartado", 2]])
    output = tmp_path / "unido.pdf"
    merge_pdfs([a, b], output, add_bookmarks=False)
    assert pymupdf.open(output).get_toc() == [[1, "Capítulo A", 2], [1, "Capítulo B", 3], [2, "Apartado", 4]]


def test_merge_requires_files(tmp_path):
    with pytest.raises(EmptyInputError):
        merge_pdfs([], tmp_path / "x.pdf")


def test_split_by_ranges(make_pdf, tmp_path):
    source = make_pdf(pages=10, name="informe.pdf")
    outputs = split_by_ranges(source, "1-3,5,8-10", tmp_path / "partes")
    assert [p.name for p in outputs] == ["informe_1-3.pdf", "informe_5.pdf", "informe_8-10.pdf"]
    assert page_labels(outputs[0]) == ["P1", "P2", "P3"]
    assert page_labels(outputs[2]) == ["P8", "P9", "P10"]


def test_split_invalid_range(make_pdf, tmp_path):
    with pytest.raises(InvalidRangeError):
        split_by_ranges(make_pdf(pages=3), "2-9", tmp_path)


def test_split_every(make_pdf, tmp_path):
    outputs = split_every(make_pdf(pages=7, name="a.pdf"), 3, tmp_path / "out")
    assert [len(pymupdf.open(p)) for p in outputs] == [3, 3, 1]
    assert outputs[-1].name == "a_7.pdf"


def test_split_each_page_does_not_overwrite(make_pdf, tmp_path):
    source = make_pdf(pages=2, name="b.pdf")
    first = split_each_page(source, tmp_path / "out")
    second = split_each_page(source, tmp_path / "out")
    assert [p.name for p in first] == ["b_1.pdf", "b_2.pdf"]
    assert [p.name for p in second] == ["b_1 (2).pdf", "b_2 (2).pdf"]


def test_extract_pages(make_pdf, tmp_path):
    output = tmp_path / "extraido.pdf"
    extract_pages(make_pdf(pages=5), "5,1-2", output)
    assert page_labels(output) == ["P5", "P1", "P2"]


def test_interleave_order():
    assert interleave_order(3, 3) == [0, 3, 1, 4, 2, 5]
    assert interleave_order(3, 3, reverse_b=True) == [0, 5, 1, 4, 2, 3]
    assert interleave_order(3, 1) == [0, 3, 1, 2]
    assert interleave_order(1, 3) == [0, 1, 2, 3]


def test_alternate_pdfs_for_double_sided_scan(make_pdf, tmp_path):
    fronts = make_pdf(pages=3, prefix="F")
    backs = make_pdf(pages=3, prefix="B")
    output = tmp_path / "alternado.pdf"
    alternate_pdfs(fronts, backs, output, reverse_b=True)
    texts = [p.get_text().split()[0] for p in pymupdf.open(output)]
    assert texts == ["F1", "B3", "F2", "B2", "F3", "B1"]


def test_extract_pages_separately(make_pdf, tmp_path):
    from blackpdf.core.split import extract_pages_separately

    source = make_pdf(pages=12, name="informe.pdf")
    every = extract_pages_separately(source, "", tmp_path / "todas")
    assert len(every) == 12 and every[0].name == "informe_1.pdf" and every[-1].name == "informe_12.pdf"
    assert all(len(pymupdf.open(p)) == 1 for p in every) and page_labels(every[4]) == ["P5"]

    chosen = extract_pages_separately(source, "5, 1-2", tmp_path / "algunas")
    assert [p.name for p in chosen] == ["informe_5.pdf", "informe_1.pdf", "informe_2.pdf"]

    ranges = extract_pages_separately(source, "1-3, 5-6", tmp_path / "rangos", each="range")
    assert [p.name for p in ranges] == ["informe_1-3.pdf", "informe_5-6.pdf"]
    assert page_labels(ranges[0]) == ["P1", "P2", "P3"] and page_labels(ranges[1]) == ["P5", "P6"]

    with pytest.raises(InvalidRangeError):
        extract_pages_separately(source, "", tmp_path / "nada", each="range")
    with pytest.raises(InvalidRangeError):
        extract_pages_separately(source, "13", tmp_path / "fuera")


def _linked_book(path):
    """Seis páginas con enlaces internos (uno a una página girada), índice, metadatos y un campo."""
    doc = pymupdf.open()
    for number in range(1, 7):
        page = doc.new_page()
        page.insert_text((72, 100), f"P{number}", fontsize=24)
    doc[3].set_rotation(90)
    doc[0].insert_link({"kind": pymupdf.LINK_GOTO, "from": pymupdf.Rect(72, 80, 200, 110), "page": 3,
                        "to": pymupdf.Point(100, 200)})
    doc[0].insert_link({"kind": pymupdf.LINK_GOTO, "from": pymupdf.Rect(72, 200, 200, 230), "page": 5})
    doc[0].insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(72, 300, 200, 330), "uri": "https://a.es"})
    doc[3].insert_link({"kind": pymupdf.LINK_GOTO, "from": pymupdf.Rect(72, 80, 200, 110), "page": 0})
    doc[1].insert_link({"kind": pymupdf.LINK_GOTO, "from": pymupdf.Rect(72, 80, 200, 110), "page": 2})
    # Enlace a un destino con nombre (como los de LaTeX): insert_pdf no los copia.
    doc.xref_set_key(doc.pdf_catalog(), "Names", f"<</Dests<</Names[(cap3)[{doc.page_xref(2)} 0 R/XYZ 0 500 0]]>>>>")
    named = doc.get_new_xref()
    doc.update_object(named, "<</Type/Annot/Subtype/Link/Rect[72 600 200 620]/Dest(cap3)>>")
    doc.xref_set_key(doc.page_xref(1), "Annots", doc.xref_get_key(doc.page_xref(1), "Annots")[1][:-1] + f" {named} 0 R]")
    doc.set_toc([[1, "Uno", 1], [1, "Parte", 2], [2, "Tres", 3], [2, "Cuatro", 4], [1, "Seis", 6]])
    doc.set_metadata({"title": "Libro", "author": "Ana"})
    widget = pymupdf.Widget()
    widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    widget.field_name = "nombre"
    widget.rect = pymupdf.Rect(72, 400, 300, 430)
    doc[3].add_widget(widget)
    doc.save(path)
    return path


def _links(doc):
    return [sorted((link["kind"], link.get("page", link.get("uri"))) for link in page.get_links()) for page in doc]


def test_extract_keeps_links_bookmarks_and_metadata(tmp_path):
    source = _linked_book(tmp_path / "libro.pdf")
    output = tmp_path / "extraido.pdf"
    extract_pages(source, "4,1,2-3", output)
    doc = pymupdf.open(output)
    assert page_labels(doc) == ["P4", "P1", "P2", "P3"]
    assert _links(doc) == [[(1, 1)], [(1, 0), (2, "https://a.es")], [(1, 3), (1, 3)], []], \
        "los enlaces entre páginas extraídas siguen; los que iban a la 6 se quitan"
    original = pymupdf.open(source)
    same_place = [next(link["to"] for link in d[i].get_links() if link["kind"] == pymupdf.LINK_GOTO)
                  for d, i in ((original, 0), (doc, 1))]
    assert same_place[0] == same_place[1], "al mismo sitio de la página girada"
    assert doc.get_toc() == [[1, "Uno", 2], [1, "Parte", 3], [2, "Tres", 4], [2, "Cuatro", 1]]
    assert doc.metadata["title"] == "Libro" and doc.metadata["author"] == "Ana"
    assert doc.is_form_pdf and [w.field_name for w in doc[0].widgets()] == ["nombre"]
    extract_pages(source, "4,1,3", output)
    assert pymupdf.open(output).get_toc() == [[1, "Uno", 2], [1, "Tres", 3], [1, "Cuatro", 1]], \
        "sin «Parte», sus hijos suben de nivel"


def test_split_keeps_links_inside_each_part(tmp_path):
    source = _linked_book(tmp_path / "libro.pdf")
    first, second = split_by_ranges(source, "1-2,3-6", tmp_path / "partes")
    assert _links(pymupdf.open(first)) == [[(2, "https://a.es")], []]
    assert _links(pymupdf.open(second)) == [[], [], [], []]
    assert pymupdf.open(second).get_toc() == [[1, "Tres", 1], [1, "Cuatro", 2], [1, "Seis", 4]]
    assert pymupdf.open(first).get_toc() == [[1, "Uno", 1], [1, "Parte", 2]], "«Parte» lleva a la página 2"
    assert pymupdf.open(second).metadata["title"] == "Libro"
    parts = split_every(source, 3, tmp_path / "trozos")
    assert _links(pymupdf.open(parts[0])) == [[(2, "https://a.es")], [(1, 2), (1, 2)], []]
    assert pymupdf.open(parts[0]).get_toc() == [[1, "Uno", 1], [1, "Parte", 2], [2, "Tres", 3]]


def test_extract_keeps_web_bookmarks_and_named_destinations(tmp_path):
    doc = pymupdf.open()
    for number in range(1, 4):
        doc.new_page().insert_text((72, 100), f"P{number}")
    doc.xref_set_key(doc.pdf_catalog(), "Names", f"<</Dests<</Names[(cap3)[{doc.page_xref(2)} 0 R/XYZ 0 500 0]]>>>>")
    doc.set_toc([[1, "Web", -1, {"kind": pymupdf.LINK_URI, "uri": "https://a.es"}], [1, "Carpeta", -1],
                 [2, "Dos", 2], [1, "Tres", 3]])
    named = doc.get_toc(False)[3][3]["xref"]
    doc.xref_set_key(named, "A", "null")
    doc.xref_set_key(named, "Dest", "(cap3)")
    source = tmp_path / "libro.pdf"
    doc.save(source)
    output = tmp_path / "extraido.pdf"
    extract_pages(source, "1,3", output)
    result = pymupdf.open(output)
    assert result.get_toc() == [[1, "Web", -1], [1, "Tres", 2]], "la carpeta sin nada dentro sobra; la web no"
    item = result.get_toc(False)[1][3]["xref"]
    assert "/XYZ 0 500" in result.xref_get_key(item, "A/D")[1], "al mismo sitio que el destino con nombre"


def test_alternating_keeps_the_form(tmp_path):
    def with_field(path):
        doc = pymupdf.open()
        page = doc.new_page()
        widget = pymupdf.Widget()
        widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        widget.field_name = "nombre"
        widget.rect = pymupdf.Rect(50, 50, 200, 70)
        page.add_widget(widget)
        doc.save(path)
        return path

    output = tmp_path / "alterno.pdf"
    alternate_pdfs(with_field(tmp_path / "a.pdf"), with_field(tmp_path / "b.pdf"), output)
    result = pymupdf.open(output)
    assert result.is_form_pdf, "el formulario sigue siendo un formulario"
