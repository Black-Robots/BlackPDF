import pymupdf
import pytest

from blackpdf.core.files import human_size, safe_filename, unique_path, with_suffix_name
from blackpdf.core.navigation import get_outline, initial_panel, page_links, page_text, search_page
from blackpdf.core.text import FONT_CHOICES, font_for, line_rects, page_words, select_words, words_text

from .conftest import build_pdf


def test_outline_tree():
    doc = build_pdf(4)
    doc.set_toc([[1, "Uno", 1], [2, "Uno.a", 2], [2, "Uno.b", 3], [1, "Dos", 4]])
    roots = get_outline(doc)
    assert [r.title for r in roots] == ["Uno", "Dos"]
    assert [c.title for c in roots[0].children] == ["Uno.a", "Uno.b"]
    assert roots[1].page == 3


def test_search_is_case_insensitive_and_visual():
    doc = build_pdf(1)
    page = doc[0]
    hits = search_page(page, "EJEMPLO")
    assert len(hits) == 1
    page.set_rotation(90)
    rotated = search_page(page, "ejemplo")[0]
    assert rotated.height > rotated.width, "en una página girada el resultado se ve vertical"
    assert search_page(page, "   ") == []


def test_links():
    doc = build_pdf(2)
    page = doc[0]
    page.insert_link({"kind": pymupdf.LINK_GOTO, "from": pymupdf.Rect(10, 10, 50, 30), "page": 1, "to": pymupdf.Point(0, 0)})
    page.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(10, 40, 50, 60), "uri": "https://example.org"})
    page = doc.reload_page(page)
    links = page_links(page)
    assert any(l.page == 1 for l in links)
    assert any(l.uri == "https://example.org" for l in links)


def test_page_text_with_clip():
    page = build_pdf(1)[0]
    assert "P1" in page_text(page)
    assert page_text(page, pymupdf.Rect(0, 120, 600, 150)).startswith("texto")


def test_word_selection_and_text():
    page = build_pdf(1)[0]
    words = page_words(page)
    chosen = select_words(words, pymupdf.Point(60, 90), pymupdf.Point(500, 140))
    text = words_text(chosen)
    assert text.startswith("P1")
    assert "buscar" in text
    assert len(line_rects(chosen)) == 2
    assert select_words([], pymupdf.Point(0, 0), pymupdf.Point(1, 1)) == []


def test_dragging_over_blank_space_selects_nothing():
    words = page_words(build_pdf(1)[0])
    # Muy lejos del texto: antes salía elegida la palabra más cercana, a cientos de puntos.
    assert select_words(words, pymupdf.Point(300, 500), pymupdf.Point(450, 620)) == []
    # Del margen izquierdo hasta pasado el final de la línea sí elige la línea entera.
    line = select_words(words, pymupdf.Point(50, 136), pymupdf.Point(560, 136))
    assert words_text(line) == "texto de ejemplo para buscar"
    # Empezando sobre el texto y soltando lejos, hasta el final.
    assert words_text(select_words(words, pymupdf.Point(74, 134), pymupdf.Point(400, 600))).startswith("texto")


def test_fonts():
    font, name, file = font_for("helv")
    assert name == "helv" and file is None
    font, name, file = font_for("helv", text="日本")
    assert file and file.endswith(".ttf")
    font, name, file = font_for("inter")
    assert file and font.text_length("abc", fontsize=10) > 0
    assert "inter" in FONT_CHOICES


def test_file_helpers(tmp_path):
    assert safe_filename('a<b>:c?.pdf') == "a_b__c_.pdf"
    assert safe_filename("   ") == "documento"
    target = tmp_path / "x.pdf"
    assert unique_path(target) == target
    target.write_bytes(b"1")
    assert unique_path(target).name == "x (2).pdf"
    assert with_suffix_name(tmp_path / "doc.pdf", "comprimido").name == "doc_comprimido.pdf"
    assert human_size(512) == "512 B"
    assert human_size(2048) == "2,0 KB"
    assert human_size(5 * 1024 * 1024) == "5,0 MB"
    assert human_size(1536, ".") == "1.5 KB"


def test_initial_panel_follows_page_mode():
    doc = build_pdf(1)
    assert initial_panel(doc) is None
    for mode, panel in (("UseAttachments", "attachments"), ("UseOutlines", "outline"), ("UseOC", "layers"),
                        ("UseThumbs", "pages"), ("FullScreen", None)):
        doc.set_pagemode(mode)
        reopened = pymupdf.open(stream=doc.tobytes(), filetype="pdf")
        assert initial_panel(reopened) == panel, mode


def test_selection_anchor_between_pages():
    from blackpdf.core.text import selection_anchor

    doc = build_pdf(1)
    words = page_words(doc[0])
    assert selection_anchor(words, pymupdf.Point(80, 135), forward=True) == 1, "la palabra más cercana"
    assert selection_anchor(words, pymupdf.Point(80, 800), forward=True) is None, "por debajo del texto: nada"
    assert selection_anchor(words, pymupdf.Point(80, 20), forward=False) is None, "por encima, hacia atrás: nada"
    assert selection_anchor([], pymupdf.Point(0, 0), forward=True) is None


def test_search_options_case_and_whole_word_and_snippets():
    from blackpdf.core.navigation import looks_scanned, search_page, search_snippet

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Casa casa CASA casamiento", fontsize=12)
    page.insert_text((72, 140), "otra linea sin nada", fontsize=12)
    assert len(search_page(page, "casa")) == 4, "por defecto: sin mayúsculas y dentro de palabras"
    assert len(search_page(page, "casa", match_case=True)) == 2
    assert len(search_page(page, "casa", whole_word=True)) == 3
    assert len(search_page(page, "casa", match_case=True, whole_word=True)) == 1
    hit = search_page(page, "CASA", match_case=True)[0]
    assert "CASA" in search_snippet(page, hit) and "otra" not in search_snippet(page, hit)
    assert not looks_scanned(doc)
    scan = pymupdf.open()
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 50, 50), False)
    pix.clear_with(180)
    scan.new_page().insert_image(pymupdf.Rect(0, 0, 200, 200), pixmap=pix)
    assert looks_scanned(scan)


def test_a_page_that_cannot_be_read_does_not_look_scanned():
    """Con el contenido de una página dañado (aquí, 100 000 estados gráficos anidados) MuPDF se niega a leerla:
    al buscar sin resultados, la comprobación de «parece escaneado» lanzaba la excepción hasta la ventana."""
    from blackpdf.core.navigation import looks_scanned

    doc = build_pdf(1)
    doc.update_stream(doc[0].get_contents()[0], b"q " * 100000 + b"0 0 10 10 re f")
    doc = pymupdf.open("pdf", doc.tobytes())
    with pytest.raises(Exception):
        doc[0].get_text("text")
    assert looks_scanned(doc) is False
