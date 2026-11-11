"""Cuadros de texto: margen interior, medidas en cualquier alfabeto, ancho automático o fijo y giros."""

import pymupdf
import pytest

from blackpdf.core import annotation_edit as edit
from blackpdf.core import annotations as annots
from blackpdf.core.errors import InvalidOptionError

ZOOM = 4
LIGHT_BORDER = (0.6, 0.8, 1.0)
"""Recuadro claro: no cuenta como tinta del texto."""


def _page(rotation=0, width=420, height=595):
    doc = pymupdf.open()
    page = doc.new_page(width=width, height=height)
    page.set_rotation(rotation)
    return doc, page


def _box(page, text, size=14, at=(40, 40), turn=0, width=None, **style):
    rect = annots.text_box_rect(page, at, text, size, turn, width)
    return annots.add_text_box(page, rect, text, size, (0, 0, 0), turn=turn, auto_width=width is None, **style)


def _ink(page, rect, threshold=110):
    """Caja (visible, en pt) de lo oscuro dentro de `rect`: el texto, sin el fondo ni un recuadro claro."""
    pix = page.get_pixmap(matrix=pymupdf.Matrix(ZOOM, ZOOM), colorspace=pymupdf.csGRAY, alpha=False)
    x0, y0 = int(rect.x0 * ZOOM), int(rect.y0 * ZOOM)
    x1, y1 = int(rect.x1 * ZOOM), int(rect.y1 * ZOOM)
    xs, ys = [], []
    for y in range(max(0, y0), min(pix.height, y1)):
        row = pix.samples[y * pix.stride: y * pix.stride + pix.width]
        for x in range(max(0, x0), min(pix.width, x1)):
            if row[x] < threshold:
                xs.append(x)
                ys.append(y)
    assert xs, "no se ve el texto"
    return pymupdf.Rect(min(xs) / ZOOM, min(ys) / ZOOM, (max(xs) + 1) / ZOOM, (max(ys) + 1) / ZOOM)


def _lines(page):
    """Líneas base distintas del texto de la página (con el de las anotaciones) y su caja, en visible."""
    raw = page.get_text("rawdict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)
    chars = [c for b in raw["blocks"] for line in b.get("lines", []) for s in line["spans"] for c in s["chars"]
             if not c["c"].isspace()]
    return chars


@pytest.mark.parametrize("rotation", [0, 90])
@pytest.mark.parametrize("turn", [0, 90, 180, 270])
def test_the_text_has_the_same_pleasant_margin_on_every_side(rotation, turn):
    doc, page = _page(rotation)
    annot = _box(page, "Hola mundo", 14, at=(200, 200), turn=turn, fill=(1, 0.95, 0.6), border=LIGHT_BORDER)
    box = annots.to_visual_rect(page, annot.rect)
    ink = _ink(page, box)
    gaps = [ink.x0 - box.x0, ink.y0 - box.y0, box.x1 - ink.x1, box.y1 - ink.y1]
    # 6 pt a los lados y 4 pt desde lo más alto y lo más bajo que pueden llegar las letras: unos 7 pt a la vista.
    assert all(5.5 <= gap <= 8.5 for gap in gaps), gaps
    assert max(gaps) - min(gaps) < 2, f"parejo: {gaps}"


def test_accents_and_descenders_stay_inside_with_room():
    doc, page = _page()
    for size, at in ((10, (20, 20)), (14, (20, 80)), (48, (20, 160))):
        annot = _box(page, "ÁRBOL Ñandú gpq", size, at=at, border=LIGHT_BORDER)
        box = annots.to_visual_rect(page, annot.rect)
        ink = _ink(page, box + (-20, -20, 20, 20))
        assert ink in box
        assert min(ink.y0 - box.y0, box.y1 - ink.y1) >= 3, (size, ink, box)


@pytest.mark.parametrize("text", [
    "Año de la ñandú acción: 12 € – «hola»",
    "Привет, мир",
    "Γειά σου κόσμε",
    "你好，世界",
    "こんにちは世界",
    "שלום עולם",
    "مرحبا بالعالم",
    "Hola 😀 qué tal",
    "Mezcla ñ Привет 你好",
])
def test_any_script_fits_on_its_lines_and_survives_reopening(text):
    """Las medidas salen de MuPDF: con las de Helvetica, el cirílico, el chino... saltaban de línea y se cortaban."""
    doc, page = _page()
    annot = _box(page, text + "\nY otra línea", 12)
    box = annots.to_visual_rect(page, annot.rect)
    assert annots.text_box_layout(text + "\nY otra línea", 12).lines == 2
    reopened = pymupdf.open("pdf", doc.tobytes())
    page = reopened[0]
    chars = _lines(page)
    baselines = {round(c["origin"][1]) for c in chars}
    assert len(baselines) == 2, "ni salta de línea solo ni se pierde una línea"
    assert max(c["bbox"][2] for c in chars) <= box.x1 - annots.TEXT_PADDING_X + 0.5, "cabe a lo ancho"


def test_fixed_width_wraps_and_a_long_word_widens_the_box():
    layout = annots.text_box_layout("uno dos tres cuatro cinco seis siete ocho", 12, width=100)
    assert layout.width == pytest.approx(100) and layout.lines >= 3
    assert layout.height == pytest.approx(2 * annots.TEXT_PADDING_Y + (annots.TEXT_ASCENT + annots.TEXT_DESCENT) * 12
                                          + (layout.lines - 1) * 1.2 * 12)
    long = annots.text_box_layout("Supercalifragilisticoespialidoso y más", 12, width=80)
    assert long.width > 150 and long.lines == 2, "MuPDF no parte la palabra: el cuadro se ensancha para que no se corte"
    doc, page = _page()
    annot = _box(page, "Supercalifragilisticoespialidoso y más", 12, width=80, fill=(0.9, 1, 0.9))
    box = annots.to_visual_rect(page, annot.rect)
    assert _ink(page, box + (-50, -5, 300, 5)).x1 <= box.x1 - 5


def test_an_almost_empty_box_has_a_minimum_width():
    layout = annots.text_box_layout("i", 14)
    assert layout.width == pytest.approx(2 * annots.TEXT_PADDING_X + 14, abs=0.2)
    assert annots.text_box_layout("", 14).lines == 1
    doc, page = _page()
    with pytest.raises(InvalidOptionError):
        _box(page, " \n\t ")


def test_tabs_and_carriage_returns_are_cleaned():
    doc, page = _page()
    annot = _box(page, "a\tb\r\nc", 12)
    assert annot.info["content"] == "a    b\nc"


def test_the_box_stays_inside_the_page():
    doc, page = _page(width=300, height=200)
    near_right = annots.text_box_rect(page, (280, 20), "Un texto que no cabe", 12)
    assert near_right.x1 <= 300 + 1e-6 and near_right.x0 < 280, "se corre hacia dentro"
    too_long = annots.text_box_rect(page, (10, 20), "palabra " * 30, 12)
    assert too_long.width <= 300 + 1e-6 and too_long.x0 >= 0 and too_long.height > 40, "más ancho que la página: salta"
    near_bottom = annots.text_box_rect(page, (20, 195), "Abajo\ndel todo", 12)
    assert near_bottom.y1 <= 200 + 1e-6
    # Girado 90°: el texto empieza abajo a la izquierda y crece hacia arriba.
    turned = annots.text_box_rect(page, (50, 150), "Hola", 12, turn=90)
    assert tuple(turned.bl) == pytest.approx((50, 150)) and turned.height > turned.width


def test_the_drawing_is_kept_when_saving_reopening_and_moving():
    doc, page = _page(90)
    annot = _box(page, "Guardado", 14, fill=(1, 1, 0.8), border=(1, 0, 0))
    xref = annot.xref
    ap = int(doc.xref_get_key(xref, "AP/N")[1].split()[0])
    stream = doc.xref_stream(ap)
    assert doc.xref_get_key(xref, "CL")[0] == "null", "sin la línea de llamada que pone PyMuPDF"
    reopened = pymupdf.open("pdf", doc.tobytes())
    page = reopened[0]
    assert reopened.xref_stream(ap) == stream, "MuPDF no lo vuelve a dibujar al abrirlo"
    bbox = [float(v) for v in reopened.xref_get_key(ap, "BBox")[1].strip("[]").split()]
    rect = [float(v) for v in reopened.xref_get_key(xref, "Rect")[1].strip("[]").split()]
    assert bbox == pytest.approx(rect, abs=0.01), "/BBox igual a /Rect: ningún visor la estira"
    edit.move(page, xref, 30, 10)
    box = edit.describe(page, xref).rect
    assert _ink(page, box + (-1, -1, 1, 1)) in box


def test_set_text_keeps_a_fixed_width_and_refits_an_automatic_one():
    doc, page = _page()
    auto = _box(page, "Hola", 12, at=(20, 20)).xref
    fixed = _box(page, "Hola", 12, at=(20, 200), width=120).xref
    long = "Un texto bastante más largo que el primero"
    edit.set_text(page, auto, long)
    edit.set_text(page, fixed, long)
    a, f = edit.describe(page, auto), edit.describe(page, fixed)
    assert a.auto_width and not f.auto_width
    assert (a.rect.width, a.rect.height) == pytest.approx(annots.text_box_size(long, 12), abs=0.01)
    assert f.rect.width == pytest.approx(120) and f.rect.height == pytest.approx(
        annots.text_box_size(long, 12, 120)[1], abs=0.01), "con ancho fijo, salta de línea y crece en alto"
    edit.restyle(page, fixed, font_size=20)
    f = edit.describe(page, fixed)
    assert f.rect.width == pytest.approx(120) and f.rect.height == pytest.approx(
        annots.text_box_size(long, 20, 120)[1], abs=0.01)


def test_changing_the_width_with_the_handles_rewraps_and_never_cuts():
    doc, page = _page()
    xref = _box(page, "Uno dos tres cuatro cinco", 12, at=(40, 40)).xref
    info = edit.describe(page, xref)
    assert info.resize == "width" and info.auto_width
    narrow = pymupdf.Rect(info.rect.x0, info.rect.y0, info.rect.x0 + 60, info.rect.y0 + 5)
    preview = edit.text_box_resized(page, xref, narrow)
    edit.resize(page, xref, narrow)
    after = edit.describe(page, xref)
    assert not after.auto_width and after.rect.width == pytest.approx(60)
    assert after.rect.height > info.rect.height * 2, "el alto es el del texto, aunque se pidiera menos"
    assert tuple(after.rect) == pytest.approx(tuple(preview), abs=0.01), "lo que se ve al arrastrar es lo que queda"
    chars = _lines(page)
    assert max(c["bbox"][3] for c in chars) <= after.rect.y1 and len({round(c["origin"][1]) for c in chars}) >= 3


def test_opacity_survives_the_redraw():
    doc, page = _page()
    xref = _box(page, "Translúcido", 14, fill=(1, 1, 0)).xref
    edit.restyle(page, xref, opacity=0.5)
    ap = int(doc.xref_get_key(xref, "AP/N")[1].split()[0])
    assert doc.xref_stream(ap).startswith(b"/H gs")
    assert edit.describe(page, xref).opacity == pytest.approx(0.5, abs=0.01)


def test_rich_text_from_another_program_gives_way_to_the_new_text():
    doc, page = _page()
    annot = page.add_freetext_annot(pymupdf.Rect(40, 40, 200, 80), "Viejo", fontsize=12, fontname="helv")
    annot.update()
    doc.xref_set_key(annot.xref, "RC", "(<body><p>Viejo</p></body>)")
    info = edit.describe(page, annot.xref)
    assert not info.auto_width and info.resize == "box", "con texto enriquecido, como lo dibuja su programa"
    edit.set_text(page, annot.xref, "Nuevo")
    assert doc.xref_get_key(annot.xref, "RC")[0] == "null"
    assert "Nuevo" in page.get_text() and "Viejo" not in page.get_text()
    assert edit.describe(page, annot.xref).resize == "width"


def test_text_frame_helpers_follow_the_turned_text():
    doc, page = _page(90)
    annot = _box(page, "Hola", 12, at=(100, 200), turn=270, border=(1, 0, 0))
    box = annots.to_visual_rect(page, annot.rect)
    assert annots.text_box_turn(page, annot) == 270 and annots.is_auto_width(annot)
    assert tuple(annots.text_box_anchor(page, annot)) == pytest.approx((100, 200)), "donde empieza el texto"
    assert tuple(annots.text_anchor(box, 270)) == pytest.approx((100, 200))
    frame = annots.text_box_frame(page, annot)
    assert (frame.width, frame.height) == pytest.approx((box.height, box.width)), "el ancho, el de las líneas"
    assert annots.text_box_style(doc, annot.xref) == ((0.0, 0.0, 0.0), 12.0)
    assert annots.text_box_border(annot) == pytest.approx((1, 0, 0))
    assert len(annots.text_font_data()) > 10000, "la Helvetica de MuPDF, para escribir con sus medidas"


def test_a_scratch_copy_is_the_same_box_on_a_page_like_this_one():
    doc = pymupdf.open()
    page = doc.new_page(width=420, height=595)
    page.set_cropbox(pymupdf.Rect(20, 30, 400, 580))
    page.set_rotation(90)
    xref = _box(page, "Copia aparte", 14, at=(60, 60), turn=90, fill=(1, 1, 0)).xref
    before = doc.xref_object(xref)
    info = edit.describe(page, xref)
    copy, copied = edit.scratch_copy(page, xref)
    try:
        other = edit.describe(copy[0], copied)
        assert tuple(other.rect) == pytest.approx(tuple(info.rect), abs=0.01) and other.turn == info.turn == 90
        edit.resize(copy[0], copied, pymupdf.Rect(other.rect.x0, other.rect.y0, other.rect.x1, other.rect.y0 + 40))
    finally:
        copy.close()
    assert doc.xref_object(xref) == before, "lo que se haga con la copia no toca el documento"


@pytest.mark.parametrize("with_flags", [True, False])
def test_rendering_without_the_annotation_leaves_it_as_it_was(with_flags):
    doc, page = _page()
    annot = page.add_freetext_annot(pymupdf.Rect(40, 40, 200, 80), "Oculta un momento", fontsize=14,
                                    fontname="helv", fill_color=(1, 1, 0))
    annot.update()
    xref = annot.xref
    if not with_flags:
        pymupdf.mupdf.pdf_dict_dels(pymupdf.mupdf.pdf_annot_obj(annot.this), "F")
    before = doc.xref_object(xref)
    clip = pymupdf.Rect(40, 40, 200, 80)
    shown = page.get_pixmap(clip=clip, alpha=False)
    hidden = edit.render_without(page, xref, clip, 1.0)
    assert shown.pixel(5, 5) != (255, 255, 255) and hidden.pixel(5, 5) == (255, 255, 255)
    assert doc.xref_object(xref) == before, "ni /F null ni nada: el documento no cambia"


def test_rich_text_boxes_from_other_programs_keep_their_text():
    """Un cuadro enriquecido sin /Contents (solo /RC) se lee con su texto: al reescribirlo no sale vacío."""
    import pymupdf

    from blackpdf.core import annotation_edit, annotations

    doc = pymupdf.open()
    page = doc.new_page()
    annot = page.add_freetext_annot(pymupdf.Rect(100, 100, 300, 160), "<p>Hola <b>negrita</b></p><p>y otra</p>",
                                    richtext=True, fill_color=(1, 1, 0.7), border_width=1)
    xref = annot.xref
    doc.xref_set_key(xref, "Contents", "null")
    page = doc[0]
    annot = page.load_annot(xref)
    assert annotations.text_box_text(annot) == "Hola negrita\ny otra"
    assert annotation_edit.describe(page, xref).text == "Hola negrita\ny otra"


def test_cmyk_text_color_from_other_programs():
    import pymupdf

    from blackpdf.core import annotations

    doc = pymupdf.open()
    page = doc.new_page()
    annot = page.add_freetext_annot(pymupdf.Rect(100, 100, 300, 140), "Rojo", fontsize=14)
    doc.xref_set_key(annot.xref, "DA", "(0 1 1 0 k /Helv 14 Tf)")
    color, size = annotations.text_box_style(doc, annot.xref)
    assert color == pytest.approx((1.0, 0.0, 0.0)) and size == 14
