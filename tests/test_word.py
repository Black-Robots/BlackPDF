"""PDF a Word (.docx): se lee el resultado con python-docx."""

from __future__ import annotations

import zipfile

import docx
import pymupdf
import pytest
from docx.shared import RGBColor

from blackpdf.core import layout, word
from blackpdf.core.errors import InvalidRangeError
from blackpdf.core.ocr import ocr_available

LONG = ("Este párrafo largo ocupa varias líneas en el PDF y en Word tiene que quedar como un solo párrafo, "
        "sin saltos de línea a la fuerza, para poder editarlo con comodidad sin que el texto se descoloque.")
ROWS = [["Partida", "Cantidad", "Total"], ["Ladrillo", "1.200", "420,00"], ["Cemento", "40", "244,00"]]
NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}


def _words(text: str, width: float, size: float) -> list[str]:
    """Reparte `text` en líneas que caben en `width` con Helvetica de tamaño `size`."""
    lines, current = [], ""
    for chunk in text.split():
        candidate = f"{current} {chunk}".strip()
        if pymupdf.get_text_length(candidate, "helv", size) > width and current:
            lines.append(current)
            current = chunk
        else:
            current = candidate
    return lines + [current]


def _pdf() -> bytes:
    """Una página con de todo: título, párrafo largo con negrita, cursiva y color, listas, tabla, imagen y enlace;
    y otra apaisada."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 80), "Informe de obra", fontsize=24, fontname="hebo")
    y = 120
    for line in _words(LONG, 440, 11):
        page.insert_text((72, y), line, fontsize=11)
        y += 14
    page.insert_text((72, y + 10), "Texto en", fontsize=11)
    page.insert_text((120, y + 10), "negrita", fontsize=11, fontname="hebo")
    page.insert_text((165, y + 10), "y en", fontsize=11)
    page.insert_text((190, y + 10), "cursiva", fontsize=11, fontname="heit")
    page.insert_text((235, y + 10), "y en rojo.", fontsize=11, color=(0.8, 0, 0))
    y += 40
    for item in ("Primera tarea pendiente", "Segunda tarea pendiente"):
        page.insert_text((80, y), "•", fontsize=11)
        page.insert_text((98, y), item, fontsize=11)
        y += 15
    y += 10
    for number, item in enumerate(("Pedir presupuesto", "Firmar contrato"), 1):
        page.insert_text((80, y), f"{number}.", fontsize=11)
        page.insert_text((98, y), item, fontsize=11)
        y += 15
    y += 15
    for r, row in enumerate(ROWS):
        for c, text in enumerate(row):
            rect = pymupdf.Rect(72 + c * 120, y + r * 22, 72 + (c + 1) * 120, y + (r + 1) * 22)
            page.draw_rect(rect, color=(0, 0, 0), width=0.7)
            page.insert_text((rect.x0 + 5, rect.y0 + 15), text, fontsize=10, fontname="hebo" if r == 0 else "helv")
    y += len(ROWS) * 22 + 20
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 60, 40), False)
    pix.clear_with(200)
    page.insert_image(pymupdf.Rect(72, y, 192, y + 80), pixmap=pix)
    y += 110
    page.insert_text((72, y), "Más información en la web", fontsize=11, color=(0, 0, 0.8))
    page.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(72, y - 11, 220, y + 3),
                      "uri": "https://blackrobots.org/blackpdf"})
    landscape = doc.new_page(width=842, height=595)
    landscape.insert_text((72, 80), "Página apaisada", fontsize=14)
    return doc.tobytes()


def _convert(tmp_path, data: bytes, **options) -> tuple[word.WordResult, docx.document.Document]:
    source = tmp_path / "origen.pdf"
    source.write_bytes(data)
    result = word.pdf_to_word(source, tmp_path / "resultado.docx", **options)
    return result, docx.Document(str(result.path))


def _paragraph(document, start: str):
    return next(p for p in document.paragraphs if p.text.startswith(start))


def test_text_paragraphs_and_formatting(tmp_path):
    result, document = _convert(tmp_path, _pdf())
    assert result.pages == 2 and result.path.suffix == ".docx"
    assert any(p.text == LONG for p in document.paragraphs), "las líneas de un párrafo se unen en uno solo"
    styled = _paragraph(document, "Texto en")
    assert styled.text == "Texto en negrita y en cursiva y en rojo."
    runs = {run.text.strip(): run for run in styled.runs}
    assert runs["negrita"].bold and not runs["negrita"].italic
    assert runs["cursiva"].italic and not runs["cursiva"].bold
    assert runs["y en rojo."].font.color.rgb == RGBColor(0xCC, 0x00, 0x00)
    assert runs["negrita"].font.name == "Arial", "Helvetica pasa a Arial"
    assert runs["negrita"].font.size.pt == 11
    title = _paragraph(document, "Informe de obra")
    assert title.style.name.lower() == "heading 1" and title.runs[0].bold and title.runs[0].font.size.pt == 24


def test_lists_are_real_word_lists(tmp_path):
    _, document = _convert(tmp_path, _pdf())
    bullets = [p for p in document.paragraphs if p.text.endswith("tarea pendiente")]
    numbered = [p for p in document.paragraphs if p.text in ("Pedir presupuesto", "Firmar contrato")]
    assert [p.text for p in bullets] == ["Primera tarea pendiente", "Segunda tarea pendiente"], "sin la viñeta"
    assert len(numbered) == 2, "sin el número"
    for paragraph in bullets + numbered:
        assert paragraph._p.pPr.numPr is not None
    bullet_id = bullets[0]._p.pPr.numPr.numId.val
    number_id = numbered[0]._p.pPr.numPr.numId.val
    assert bullets[1]._p.pPr.numPr.numId.val == bullet_id and bullet_id != number_id
    numbering = document.part.numbering_part.element
    formats = {num.get(f"{{{NS['w']}}}val") for num in numbering.findall(".//w:numFmt", NS)}
    assert formats == {"bullet", "decimal"}


def test_tables_images_and_links(tmp_path):
    _, document = _convert(tmp_path, _pdf())
    assert len(document.tables) == 1
    table = document.tables[0]
    assert [[cell.text for cell in row.cells] for row in table.rows] == ROWS
    assert table.rows[0].cells[0].paragraphs[0].runs[0].bold
    assert len(document.inline_shapes) == 1
    shape = document.inline_shapes[0]
    assert shape.width.pt == pytest.approx(120, abs=0.5) and shape.height.pt == pytest.approx(80, abs=0.5)
    links = [rel for rel in document.part.rels.values() if rel.reltype.endswith("/hyperlink")]
    assert [rel.target_ref for rel in links] == ["https://blackrobots.org/blackpdf"]
    linked = _paragraph(document, "Más información")
    assert linked._p.find("w:hyperlink", NS) is not None


def test_one_section_per_page_with_its_size(tmp_path):
    _, document = _convert(tmp_path, _pdf())
    sizes = [(round(s.page_width.pt), round(s.page_height.pt)) for s in document.sections]
    assert sizes == [(595, 842), (842, 595)]
    assert document.sections[1].orientation == 1, "la página apaisada sale apaisada"
    assert document.sections[0].left_margin.pt == pytest.approx(72, abs=1)
    _, only = _convert(tmp_path, _pdf(), pages="2")
    assert [p.text for p in only.paragraphs if p.text] == ["Página apaisada"]
    with pytest.raises(InvalidRangeError):
        word.pdf_to_word(tmp_path / "origen.pdf", tmp_path / "x.docx", pages="9")


def test_package_is_valid_and_extension_added(tmp_path):
    source = tmp_path / "origen.pdf"
    source.write_bytes(_pdf())
    result = word.pdf_to_word(source, tmp_path / "sin_extension")
    assert result.path.name == "sin_extension.docx" and result.path.is_file()
    with zipfile.ZipFile(result.path) as archive:
        names = set(archive.namelist())
        assert {"[Content_Types].xml", "word/document.xml", "word/styles.xml", "word/numbering.xml",
                "word/fontTable.xml"} <= names
        fonts = archive.read("word/fontTable.xml").decode()
        assert 'w:name="Arial"' in fonts


def test_two_columns(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 60), "Dos columnas", fontsize=16, fontname="hebo")
    text = "Texto de relleno que ocupa toda la columna de un lado a otro sin cortarse. " * 8
    for k, x in enumerate((72, 320)):
        y = 100
        for line in _words(f"Columna {k + 1}. {text}", 200, 10):
            page.insert_text((x, y), line, fontsize=10)
            y += 13
    _, document = _convert(tmp_path, doc.tobytes())
    body = document.element.body
    cols = [c for c in body.iter(f"{{{NS['w']}}}cols") if c.get(f"{{{NS['w']}}}num") == "2"]
    assert len(cols) == 1, "una sección a dos columnas"
    texts = [p.text for p in document.paragraphs if p.text]
    assert texts[0] == "Dos columnas"
    assert texts[1].startswith("Columna 1.") and texts[2].startswith("Columna 2."), "en orden de lectura"
    breaks = [br for br in body.iter(f"{{{NS['w']}}}br") if br.get(f"{{{NS['w']}}}type") == "column"]
    assert len(breaks) == 1


def _scanned(text: str = "Factura numero 2024 del cliente") -> bytes:
    source = pymupdf.open()
    page = source.new_page(width=420, height=200)
    page.insert_text((30, 100), text, fontsize=20)
    pix = page.get_pixmap(dpi=200)
    scanned = pymupdf.open()
    scanned.new_page(width=420, height=200).insert_image(pymupdf.Rect(0, 0, 420, 200), pixmap=pix)
    return scanned.tobytes()


def test_scanned_page_without_ocr_is_an_image(tmp_path):
    data = _scanned()
    with pymupdf.open("pdf", data) as doc:
        assert word.scanned_pages(doc) == (1, 1)
    result, document = _convert(tmp_path, data)
    assert result.scanned == 1 and result.recognized == 0
    assert len(document.inline_shapes) == 1 and not any(p.text.strip() for p in document.paragraphs)


@pytest.mark.skipif(not ocr_available(), reason="sin datos de Tesseract")
def test_scanned_page_with_ocr_is_editable_text(tmp_path):
    result, document = _convert(tmp_path, _scanned(), ocr=True, languages=["spa"])
    assert result.recognized == 1 and result.scanned == 0
    assert "Factura" in " ".join(p.text for p in document.paragraphs)
    assert len(document.inline_shapes) == 0, "sin el escaneo debajo: el texto ya está"


def test_rotated_page_reads_upright(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Texto derecho en una página girada", fontsize=12)
    page.set_rotation(90)
    _, document = _convert(tmp_path, doc.tobytes())
    assert [p.text for p in document.paragraphs if p.text] == ["Texto derecho en una página girada"]


@pytest.mark.parametrize("rotation", [90, 270])
def test_landscape_page_made_with_rotate(tmp_path, rotation):
    """Folio en vertical con /Rotate y el texto girado con él (como las páginas apaisadas de LaTeX): se lee como se
    ve, apaisada y con el texto derecho."""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.set_rotation(rotation)
    for y, text in ((100, "Tabla apaisada de resultados"), (140, "Segunda línea de la página girada")):
        page.insert_text(pymupdf.Point(72, y) * page.derotation_matrix, text, fontsize=14, rotate=rotation)
    _, document = _convert(tmp_path, doc.tobytes())
    assert [p.text for p in document.paragraphs if p.text] == ["Tabla apaisada de resultados",
                                                               "Segunda línea de la página girada"]
    section = document.sections[0]
    assert (round(section.page_width.pt), round(section.page_height.pt)) == (842, 595)
    assert section.left_margin.pt == pytest.approx(72, abs=1)


def _rotated_scan() -> bytes:
    """Escaneo apaisado guardado en vertical con /Rotate 90, como hacen muchos escáneres."""
    source = pymupdf.open()
    page = source.new_page(width=842, height=595)
    page.insert_text((60, 300), "Factura numero 2024 del cliente", fontsize=36)
    pix = page.get_pixmap(dpi=150)
    scanned = pymupdf.open()
    target = scanned.new_page(width=595, height=842)
    target.insert_image(target.rect, pixmap=pix, rotate=90)
    target.set_rotation(90)
    return scanned.tobytes()


def test_rotated_scan_keeps_its_orientation(tmp_path):
    with pymupdf.open("pdf", _rotated_scan()) as doc:
        assert doc[0].rect.width > doc[0].rect.height
    result, document = _convert(tmp_path, _rotated_scan())
    section = document.sections[0]
    assert section.page_width.pt > section.page_height.pt, "se ve apaisada, como en el visor"
    shape = document.inline_shapes[0]
    assert shape.width.pt > shape.height.pt and result.scanned == 1
    if ocr_available():
        result, document = _convert(tmp_path, _rotated_scan(), ocr=True, languages=["spa"])
        assert "Factura" in " ".join(p.text for p in document.paragraphs), "el OCR lee la imagen derecha"


def test_huge_page_is_scaled_to_word_limit(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page(width=3168, height=2000)
    page.insert_text((200, 300), "Plano de planta", fontsize=40)
    _, document = _convert(tmp_path, doc.tobytes())
    section = document.sections[0]
    assert round(section.page_width.pt) == 1584 and round(section.page_height.pt) == 1000
    run = _paragraph(document, "Plano de planta").runs[0]
    assert run.font.size.pt == pytest.approx(20, abs=0.5), "todo a la mitad, también la letra"


def test_background_image_goes_behind_text(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page()
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 40), False)
    pix.clear_with(230)
    page.insert_image(page.rect, pixmap=pix)
    page.insert_text((72, 100), "Texto sobre un fondo", fontsize=12)
    _, document = _convert(tmp_path, doc.tobytes())
    xml = document.element.xml
    assert 'behindDoc="1"' in xml and len(document.inline_shapes) == 0
    assert any(p.text == "Texto sobre un fondo" for p in document.paragraphs)


def test_word_font_names():
    assert layout.word_font("ABCDEF+Calibri-Bold") == "Calibri"
    assert layout.word_font("TimesNewRomanPSMT") == "Times New Roman"
    assert layout.word_font("ArialMT") == "Arial"
    assert layout.word_font("NimbusRomNo9L-Regu") == "Times New Roman"
    assert layout.word_font("Carlito") == "Calibri", "las letras libres equivalentes, por la de Office"
    assert layout.word_font("SegoeUI-Semibold") == "Segoe UI"
    assert layout.word_font("T1_0", flags=4) == "Times New Roman", "un nombre sin sentido: por su aspecto"
    assert layout.word_font("CMTT10") == "Courier New"


def test_list_markers():
    assert layout._list_marker("•", None).kind == "bullet"
    assert layout._list_marker("", None).symbol == "•", "la viñeta de Symbol"
    marker = layout._list_marker("3.", None)
    assert (marker.kind, marker.number, marker.suffix) == ("decimal", 3, ".")
    assert layout._list_marker("(b)", None).kind == "lowerLetter"
    assert layout._list_marker("iv.", None).kind == "lowerRoman"
    assert layout._list_marker("1.2.", None) is None, "la numeración de varios niveles se queda como texto"


def test_a_page_with_a_damaged_image_is_still_converted(tmp_path):
    """Con una imagen que MuPDF no puede leer, la página sale con su texto y sin esa imagen (antes fallaba todo)."""
    from .test_extract_images import _with_a_broken_image

    source = tmp_path / "foto_rota.pdf"
    source.write_bytes(_with_a_broken_image().tobytes())
    output = tmp_path / "foto_rota.docx"
    word.pdf_to_word(source, output)
    assert "Texto de la pagina" in "\n".join(p.text for p in docx.Document(str(output)).paragraphs)
