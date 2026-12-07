import pymupdf
import pytest

from blackpdf.core.annotations import (
    add_ink,
    add_note,
    add_polygon,
    add_shape,
    add_signature,
    add_stamp,
    add_text_box,
    add_text_markup,
    annotation_at,
    delete_annotation,
    list_annotations,
    normalize_strokes,
    set_note_text,
    stamp_size,
    strokes_aspect,
    text_box_size,
    to_visual_rect,
)
from blackpdf.core.errors import InvalidOptionError
from blackpdf.core.text import line_rects, page_words, select_words

from .conftest import build_pdf, dark_bbox


def _page(rotation=0, width=300, height=400):
    doc = pymupdf.open()
    page = doc.new_page(width=width, height=height)
    page.set_rotation(rotation)
    return doc, page


def test_ink_annotation():
    doc, page = _page()
    annot = add_ink(page, [[(10, 10), (50, 60), (90, 20)]], color=(1, 0, 0), width=3)
    assert annot.type[1] == "Ink"
    assert annot.colors["stroke"] == pytest.approx((1, 0, 0))
    assert annot.border["width"] == 3


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_coordinates_are_visual_on_rotated_pages(rotation):
    doc, page = _page(rotation)
    add_shape(page, "rect", (10, 10), (60, 40), color=(0, 0, 0), width=2)
    x0, y0, x1, y1 = dark_bbox(page)
    assert x0 == pytest.approx(9, abs=2) and y0 == pytest.approx(9, abs=2)
    assert x1 == pytest.approx(60, abs=2) and y1 == pytest.approx(40, abs=2)


@pytest.mark.parametrize("kind", ["rect", "ellipse", "line", "arrow"])
def test_shapes(kind):
    doc, page = _page()
    annot = add_shape(page, kind, (20, 20), (120, 90))
    assert annot is not None
    assert dark_bbox(page, threshold=250) is not None


def test_arrow_has_head():
    doc, page = _page()
    annot = add_shape(page, "arrow", (20, 20), (120, 90))
    assert annot.line_ends[1] == pymupdf.PDF_ANNOT_LE_CLOSED_ARROW


def test_too_small_shapes_are_rejected():
    doc, page = _page()
    with pytest.raises(InvalidOptionError):
        add_shape(page, "rect", (10, 10), (10.2, 10.2))
    with pytest.raises(InvalidOptionError):
        add_shape(page, "hexagon", (0, 0), (10, 10))


def test_text_markup_on_selected_words():
    doc = build_pdf(1)
    page = doc[0]
    words = page_words(page)
    chosen = select_words(words, pymupdf.Point(70, 130), pymupdf.Point(400, 135))
    assert [w.text for w in chosen][:2] == ["texto", "de"]
    for kind in ("highlight", "underline", "strikeout", "squiggly"):
        annot = add_text_markup(page, kind, line_rects(chosen), color=(1, 0.8, 0))
        assert annot.type[1].lower().startswith(kind[:5])
    with pytest.raises(InvalidOptionError):
        add_text_markup(page, "highlight", [], (1, 1, 0))


def test_text_box_is_upright_on_rotated_page():
    doc, page = _page(rotation=90)
    width, height = text_box_size("Hola mundo", 14)
    add_text_box(page, pymupdf.Rect(20, 20, 20 + width, 20 + height), "Hola mundo", font_size=14)
    x0, y0, x1, y1 = dark_bbox(page)
    assert (x1 - x0) > 2 * (y1 - y0)
    assert "Hola mundo" in page.first_annot.info["content"]
    with pytest.raises(InvalidOptionError):
        add_text_box(page, pymupdf.Rect(0, 0, 10, 10), "   ")


def test_note_and_edit():
    doc, page = _page()
    annot = add_note(page, (100, 100), "Revisar")
    assert annot.type[1] == "Text"
    assert set_note_text(page, annot.xref, "Hecho")
    assert page.first_annot.info["content"] == "Hecho"


def test_signature_fits_rect_and_aspect():
    strokes = [[(0, 0), (100, 50)], [(0, 50), (100, 0)]]
    assert strokes_aspect(normalize_strokes(strokes)) == pytest.approx(2.0)
    doc, page = _page()
    annot = add_signature(page, pymupdf.Rect(50, 50, 250, 250), strokes, color=(0, 0, 0), width=2)
    points = [pymupdf.Point(v) for stroke in annot.vertices for v in stroke]
    xs, ys = [p.x for p in points], [p.y for p in points]
    assert max(xs) - min(xs) == pytest.approx(200, abs=1)
    assert max(ys) - min(ys) == pytest.approx(100, abs=1)
    assert min(ys) == pytest.approx(100, abs=1), "centrada verticalmente en el rectángulo"
    with pytest.raises(InvalidOptionError):
        normalize_strokes([])


def test_annotation_hit_testing_and_delete():
    doc, page = _page()
    ink = add_ink(page, [[(10, 10), (200, 10)]], width=2)
    rect = add_shape(page, "rect", (50, 100), (150, 200))
    assert annotation_at(page, (100, 11)) == ink.xref
    assert annotation_at(page, (100, 40)) is None, "lejos del trazo no cuenta"
    assert annotation_at(page, (100, 150)) == rect.xref
    assert {a.kind for a in list_annotations(page)} == {"Ink", "Square"}
    assert delete_annotation(page, rect.xref)
    assert not delete_annotation(page, 99999)
    assert annotation_at(page, (100, 150)) is None


def test_hit_testing_on_rotated_page():
    doc, page = _page(rotation=90)
    shape = add_shape(page, "rect", (10, 10), (60, 40))
    assert annotation_at(page, (30, 25)) == shape.xref
    visual = list_annotations(page)[0].rect
    assert visual.x0 == pytest.approx(9, abs=2) and visual.x1 == pytest.approx(61, abs=2)


def test_redaction_removes_text_for_real():
    from blackpdf.core.annotations import redact_areas, redact_text

    doc = build_pdf(2)
    page = doc[0]
    words = [w for w in page.get_text("words") if w[4] == "ejemplo"]
    rect = pymupdf.Rect(words[0][:4])
    assert redact_areas(page, [rect]) == 1
    assert "ejemplo" not in page.get_text()
    assert "texto" in page.get_text(), "el resto del texto se conserva"
    assert len(list(page.annots())) == 0
    pix = page.get_pixmap(clip=rect)
    assert min(pix.samples) < 30, "queda un recuadro negro"
    assert redact_text(doc, "buscar") == 2
    assert all("buscar" not in p.get_text() for p in doc)
    with pytest.raises(InvalidOptionError):
        redact_text(doc, "  ")


def test_redaction_on_rotated_page_uses_visual_coordinates():
    from blackpdf.core.annotations import redact_areas

    doc, page = _page(rotation=90)
    page.insert_text(pymupdf.Point(20, 40) * page.derotation_matrix, "SECRETO", fontsize=20, rotate=90)
    assert "SECRETO" in page.get_text()
    redact_areas(page, [pymupdf.Rect(10, 10, 200, 60)])
    assert "SECRETO" not in page.get_text()


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_stamp_is_upright_and_keeps_its_shape(rotation):
    doc, page = _page(rotation=rotation, width=400, height=500)
    width, height = stamp_size("Aprobado", "Ana · 21/10/2026")
    assert width > 2 * height
    area = pymupdf.Rect(20, 20, 380, 140)  # más alto de la cuenta: el sello no se deforma
    annot = add_stamp(page, area, "Aprobado", (0.1, 0.5, 0.3), "Ana · 21/10/2026", "approved")
    visual = to_visual_rect(page, annot.rect)
    assert abs(visual.width / visual.height - width / height) < 0.02
    assert abs((visual.x0 + visual.x1) / 2 - 200) < 1 and abs((visual.y0 + visual.y1) / 2 - 80) < 1
    x0, y0, x1, y1 = dark_bbox(page, threshold=230)
    assert (x1 - x0) > 2 * (y1 - y0), "se ve derecho, como la página"
    assert annot.info["content"] == "APROBADO\nAna · 21/10/2026"


def test_stamp_text_is_in_the_reader_language_and_survives_edits():
    from blackpdf.core.comments import set_comment

    doc, page = _page()
    add_stamp(page, pymupdf.Rect(20, 20, 280, 80), "Revisión", (0.8, 0.3, 0.0))
    reopened = pymupdf.open(stream=doc.tobytes(), filetype="pdf")
    page = reopened[0]
    annot = page.first_annot
    assert b"(REVISI\\323N) Tj" in annot._getAP(), "en WinAnsi, con su tilde"
    set_comment(page, annot.xref, "Pendiente de la firma del cliente")
    assert b"REVISI" in page.first_annot._getAP(), "MuPDF no lo vuelve a dibujar en inglés"
    with pytest.raises(InvalidOptionError):
        add_stamp(page, pymupdf.Rect(0, 0, 100, 40), "   ")


def test_polygon():
    doc, page = _page(rotation=90)
    annot = add_polygon(page, [(20, 20), (120, 30), (120, 30), (80, 120), (20, 20)], (1, 0, 0), 2, fill=(1, 1, 0))
    assert annot.type[0] == pymupdf.PDF_ANNOT_POLYGON and len(annot.vertices) == 3
    assert annot.colors["fill"] == [1.0, 1.0, 0.0]
    with pytest.raises(InvalidOptionError):
        add_polygon(page, [(10, 10), (50, 50), (90, 90)])
    with pytest.raises(InvalidOptionError):
        add_polygon(page, [(10, 10), (50, 50)])


def test_text_box_is_wide_enough_for_accented_text():
    doc, page = _page(width=595, height=842)
    text = "Año de la ñandú acción"
    width, height = text_box_size(text, 12)
    add_text_box(page, pymupdf.Rect(72, 72, 72 + width, 72 + height), text, 12)
    reopened = pymupdf.open("pdf", doc.tobytes())
    lines = [line for line in reopened[0].get_text().splitlines() if line.strip()]
    assert lines == [text], "no salta de línea solo"


def test_redact_text_also_removes_it_from_notes_and_comments():
    from blackpdf.core.annotations import redact_text
    from blackpdf.core.comments import add_reply, list_comments

    doc = build_pdf(2)
    doc[0].insert_text((72, 200), "La clave es SECRETO123", fontsize=12)
    note = add_note(doc[0], (300, 300), "Recuerda secreto123 mañana")
    add_reply(doc[0], note.xref, "Vale, SECRETO123", "Luis")
    shape = add_shape(doc[1], "rect", (100, 300), (200, 400))
    doc.xref_set_key(shape.xref, "RC", "(<body><p>SECRETO123</p></body>)")
    shape.set_info(content="Sin SECRETO123 aquí")
    assert redact_text(doc, "SECRETO123") == 4
    assert "SECRETO123" not in doc[0].get_text()
    comments = list_comments(doc)
    texts = [comments[0].content, comments[0].replies[0].content, doc[1].first_annot.info["content"]]
    assert texts == ["Recuerda ██████████ mañana", "Vale, ██████████", "Sin ██████████ aquí"]
    assert b"SECRETO123" not in doc.tobytes(garbage=4, expand=255).upper()


def test_text_box_turns_with_the_view_so_it_reads_upright():
    doc = pymupdf.open()
    page = doc.new_page(width=300, height=300)
    add_text_box(page, pymupdf.Rect(100, 50, 140, 250), "ARRIBA", 20, turn=90)
    lines = [line for block in page.get_text("dict")["blocks"] for line in block.get("lines", [])]
    assert lines and lines[0]["dir"] == (0.0, -1.0), "girado contra la vista: derecho en una vista girada 90°"


def test_redaction_still_happens_when_the_image_under_it_cannot_be_read(monkeypatch):
    """Si MuPDF no puede leer la imagen para borrarle solo los píxeles tapados, se quita entera: nunca se queda
    sin censurar lo que el usuario ha pedido censurar."""
    doc = build_pdf(1)
    page = doc[0]
    page.insert_image(pymupdf.Rect(72, 300, 272, 420), pixmap=pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 50, 30), False))
    doc = pymupdf.open("pdf", doc.tobytes())
    page = doc[0]
    real = pymupdf.Page.apply_redactions
    asked = []

    def picky(self, images=2, graphics=1, text=0):
        asked.append(images)
        if images == pymupdf.PDF_REDACT_IMAGE_PIXELS:
            raise RuntimeError("code=2: image is too large or damaged")
        return real(self, images=images, graphics=graphics, text=text)

    monkeypatch.setattr(pymupdf.Page, "apply_redactions", picky)
    from blackpdf.core import annotations as core_annotations

    assert core_annotations.redact_areas(page, [pymupdf.Rect(60, 120, 400, 440)]) == 1
    assert asked == [pymupdf.PDF_REDACT_IMAGE_PIXELS, pymupdf.PDF_REDACT_IMAGE_REMOVE]
    assert "ejemplo" not in page.get_text() and "P1" in page.get_text(), "lo de la zona se va; lo de fuera, no"
    assert not page.get_image_info(), "la imagen que tocaba la zona se quita entera"
    assert not list(page.annots(types=[pymupdf.PDF_ANNOT_REDACT]))
