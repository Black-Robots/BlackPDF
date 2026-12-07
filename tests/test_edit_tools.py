"""Marca de agua, números de página, recorte y redimensionado."""

import pymupdf
import pytest

from blackpdf.core.errors import EmptyInputError, InvalidOptionError
from blackpdf.core.geometry import Margins, content_bbox, crop_pdf, resize_pdf
from blackpdf.core.document import page_copy
from blackpdf.core.numbering import (
    PageNumberOptions,
    add_page_numbers,
    apply_page_numbers,
    numbering_plan,
    preview_page_numbers,
)
from blackpdf.core.watermark import WatermarkOptions, add_watermark, apply_watermark, preview_watermark

from .conftest import build_pdf, dark_bbox


def _blank(width=300, height=300, rotation=0):
    doc = pymupdf.open()
    page = doc.new_page(width=width, height=height)
    page.set_rotation(rotation)
    return doc


def test_text_watermark_center(make_pdf, tmp_path):
    output = tmp_path / "marca.pdf"
    options = WatermarkOptions(text="CONFIDENCIAL", opacity=0.5, rotation=0, color=(0, 0, 0), font_size=30)
    add_watermark(make_pdf(pages=2), output, options)
    doc = pymupdf.open(output)
    for page in doc:
        assert "CONFIDENCIAL" in page.get_text()


def test_watermark_is_semitransparent():
    doc = _blank()
    apply_watermark(doc, WatermarkOptions(text="XXXX", opacity=0.3, rotation=0, color=(0, 0, 0), font_size=60))
    pix = doc[0].get_pixmap(colorspace=pymupdf.csGRAY)
    darkest = min(pix.samples)
    assert 150 < darkest < 220, "con opacidad 0,3 el negro debe verse gris claro"


def test_watermark_rotation_is_counter_clockwise():
    doc = _blank(400, 400)
    apply_watermark(doc, WatermarkOptions(text="HHHHHHHHHH", rotation=45, opacity=1, color=(0, 0, 0), font_size=40))
    pix = doc[0].get_pixmap(colorspace=pymupdf.csGRAY)

    def ink(x0, y0, x1, y1):
        return sum(
            1 for y in range(y0, y1) for x in range(x0, x1) if pix.samples[y * pix.stride + x] < 128
        )

    assert ink(250, 50, 350, 150) > ink(250, 250, 350, 350), "debe subir hacia la derecha"


def test_watermark_upright_on_rotated_page():
    doc = _blank(200, 400, rotation=90)
    apply_watermark(doc, WatermarkOptions(text="WIDETEXTWIDE", rotation=0, opacity=1, color=(0, 0, 0), font_size=30))
    x0, y0, x1, y1 = dark_bbox(doc[0])
    assert (x1 - x0) > 2 * (y1 - y0), "el texto debe verse horizontal"


def test_watermark_positions_and_tile():
    doc = _blank(400, 400)
    apply_watermark(doc, WatermarkOptions(text="AB", rotation=0, opacity=1, color=(0, 0, 0), position="top-left", margin=10))
    x0, y0, _, _ = dark_bbox(doc[0])
    assert x0 < 40 and y0 < 40
    tiled = _blank(400, 400)
    apply_watermark(tiled, WatermarkOptions(text="AB", rotation=30, opacity=1, position="tile", font_size=20))
    assert len(tiled[0].get_text("words")) > 6


def test_image_watermark(make_image, tmp_path):
    doc = _blank(400, 400)
    image = make_image(100, 50, gray=0)
    apply_watermark(doc, WatermarkOptions(image_path=str(image), opacity=0.5, rotation=0, image_scale=0.5))
    x0, y0, x1, y1 = dark_bbox(doc[0])
    assert x1 - x0 == pytest.approx(200, abs=3)
    assert y1 - y0 == pytest.approx(100, abs=3)


def test_watermark_validation():
    with pytest.raises(EmptyInputError):
        WatermarkOptions().validate()
    with pytest.raises(InvalidOptionError):
        WatermarkOptions(text="a", opacity=0).validate()


def test_watermark_non_latin_text_uses_embedded_font():
    doc = _blank()
    apply_watermark(doc, WatermarkOptions(text="Привет", rotation=0, opacity=1))
    assert "Привет" in doc[0].get_text()


def test_page_numbers_formats(make_pdf, tmp_path):
    output = tmp_path / "numerado.pdf"
    add_page_numbers(make_pdf(pages=3), output, PageNumberOptions(template="Página {n} de {total}"))
    doc = pymupdf.open(output)
    assert "Página 2 de 3" in doc[1].get_text()


def test_page_numbers_start_skip_and_position():
    doc = build_pdf(3, size=(300, 400))
    apply_page_numbers(doc, PageNumberOptions(start=5, skip_first=True, position="top-right", template="{n}/{total}"))
    assert "5/6" in doc[1].get_text() and "6/6" in doc[2].get_text()
    assert "/" not in doc[0].get_text()
    words = [w for w in doc[1].get_text("words") if w[4] == "5/6"]
    x0, y0, x1, y1 = words[0][:4]
    assert x1 > 240 and y0 < 60


def test_page_numbers_on_rotated_page_are_upright_at_bottom():
    doc = _blank(200, 400, rotation=90)
    apply_page_numbers(doc, PageNumberOptions(template="Página {n} de {total}", font_size=14, margin=10))
    x0, y0, x1, y1 = dark_bbox(doc[0])
    assert (x1 - x0) > 3 * (y1 - y0)
    assert y1 > doc[0].rect.height - 30


def test_page_numbers_validation():
    with pytest.raises(InvalidOptionError):
        PageNumberOptions(template="sin numero").validate()
    with pytest.raises(InvalidOptionError):
        PageNumberOptions(position="centro").validate()


def test_crop_margins(make_pdf, tmp_path):
    output = tmp_path / "recortado.pdf"
    crop_pdf(make_pdf(pages=1, size=(400, 400)), output, Margins(10, 20, 30, 40))
    page = pymupdf.open(output)[0]
    assert (round(page.rect.width), round(page.rect.height)) == (340, 360)


def test_crop_margins_on_rotated_page_follow_visual_sides():
    doc = _blank(200, 400, rotation=90)
    from blackpdf.core.geometry import crop_page

    crop_page(doc[0], Margins(top=50, right=0, bottom=0, left=0))
    assert (round(doc[0].rect.width), round(doc[0].rect.height)) == (400, 150)


def test_auto_crop(tmp_path):
    doc = _blank(400, 400)
    doc[0].draw_rect(pymupdf.Rect(100, 120, 200, 260), color=(0, 0, 0), fill=(0, 0, 0))
    box = content_bbox(doc[0])
    assert box.x0 == pytest.approx(100, abs=1.5) and box.y1 == pytest.approx(260, abs=1.5)
    source = tmp_path / "s.pdf"
    doc.save(source)
    output = tmp_path / "auto.pdf"
    crop_pdf(source, output, auto=True, padding=10)
    page = pymupdf.open(output)[0]
    assert page.rect.width == pytest.approx(120, abs=3)
    assert page.rect.height == pytest.approx(160, abs=3)
    x0, y0, x1, y1 = dark_bbox(page)
    assert x0 == pytest.approx(10, abs=2) and y0 == pytest.approx(10, abs=2)


def test_crop_requires_margins(make_pdf, tmp_path):
    with pytest.raises(InvalidOptionError):
        crop_pdf(make_pdf(), tmp_path / "x.pdf", Margins())
    with pytest.raises(InvalidOptionError):
        crop_pdf(make_pdf(size=(100, 100)), tmp_path / "x.pdf", Margins.uniform(60))


def test_resize_to_a4_keeps_content_and_rotation(tmp_path):
    doc = _blank(200, 100)
    doc[0].insert_text((20, 50), "ABC", fontsize=20)
    doc[0].add_rect_annot(pymupdf.Rect(5, 5, 30, 30))
    rotated = doc.new_page(width=100, height=200)
    rotated.insert_text((10, 30), "ROT", fontsize=12)
    rotated.set_rotation(90)
    source = tmp_path / "s.pdf"
    doc.save(source)
    output = tmp_path / "a4.pdf"
    resize_pdf(source, output, "A4")
    out = pymupdf.open(output)
    assert (round(out[0].rect.width), round(out[0].rect.height)) == (842, 595)
    assert "ABC" in out[0].get_text()
    assert len(list(out[0].annots())) == 0, "las anotaciones quedan incorporadas"
    assert out[1].rotation == 0 and out[1].rect.width > out[1].rect.height
    x0, y0, x1, y1 = dark_bbox(out[1])
    assert (y1 - y0) > (x1 - x0), "el texto girado sigue viéndose girado"


@pytest.mark.parametrize("box", ["[0 0 0 0]", "[0 0 null null]", "[(a)(b)(c)(d)]"])
def test_resize_keeps_the_content_of_a_page_with_a_broken_mediabox(tmp_path, box):
    """Una /MediaBox sin superficie: MuPDF enseña la página como Carta; redimensionada salía en blanco."""
    doc = _blank(612, 792)
    doc[0].insert_text((72, 100), "CONTENIDO", fontsize=24)
    doc.xref_set_key(doc[0].xref, "MediaBox", box)
    source = tmp_path / "caja.pdf"
    doc.save(source)
    shown = pymupdf.open(source)[0]
    assert (shown.rect.width, shown.rect.height) == (612, 792) and "CONTENIDO" in shown.get_text()
    output = tmp_path / "a4.pdf"
    resize_pdf(source, output, "A4")
    page = pymupdf.open(output)[0]
    assert "CONTENIDO" in page.get_text()
    assert dark_bbox(page) is not None, "la página se sigue viendo"


def test_resize_letter_portrait(make_pdf, tmp_path):
    output = tmp_path / "carta.pdf"
    resize_pdf(make_pdf(pages=1, size=(300, 300)), output, "letter", "portrait")
    page = pymupdf.open(output)[0]
    assert (page.rect.width, page.rect.height) == (612, 792)


def test_page_copy_leaves_the_original_alone():
    doc = build_pdf(3)
    doc[1].set_rotation(90)
    copy = page_copy(doc, 1)
    assert copy.page_count == 1 and copy[0].rotation == 90 and "P2" in copy[0].get_text()
    copy[0].insert_text((50, 50), "cambio")
    assert "cambio" not in doc[1].get_text()


def test_page_copy_keeps_hidden_layers_hidden():
    doc = pymupdf.open()
    page = doc.new_page()
    hidden = doc.add_ocg("Cotas", on=False)
    shown = doc.add_ocg("Muebles", on=True)
    page.insert_text((72, 100), "COTAS", oc=hidden)
    page.insert_text((72, 140), "MUEBLES", oc=shown)
    text = page_copy(doc, 0)[0].get_text()
    assert "MUEBLES" in text and "COTAS" not in text, "la vista previa no enseña capas ocultas"
    # Lo que el usuario enciende en el visor también se ve en la copia.
    doc.set_layer_ui_config(0, 0)
    assert "COTAS" in page_copy(doc, 0)[0].get_text()


def test_numbering_plan_skips_the_cover_and_follows_the_range():
    options = PageNumberOptions(start=1, skip_first=True)
    assert numbering_plan([0, 1, 2, 3], options) == {1: (1, 3), 2: (2, 3), 3: (3, 3)}
    assert numbering_plan([2, 3, 4], PageNumberOptions(start=5)) == {2: (5, 7), 3: (6, 7), 4: (7, 7)}
    assert numbering_plan([], options) == {}


def test_numbering_plan_follows_page_order_whatever_the_range_says():
    # «5-1» numera de la 1 a la 5 en orden; con «2-5,1» la portada sigue sin número.
    assert numbering_plan([4, 3, 2, 1, 0], PageNumberOptions()) == {i: (i + 1, 5) for i in range(5)}
    assert numbering_plan([1, 2, 3, 4, 0], PageNumberOptions(skip_first=True)) == {i: (i, 4) for i in range(1, 5)}
    assert numbering_plan([2, 2, 1], PageNumberOptions()) == {1: (1, 2), 2: (2, 2)}


def test_live_preview_of_page_numbers_matches_the_result():
    doc = build_pdf(4)
    options = PageNumberOptions(template="{n}/{total}", skip_first=True)
    plan = numbering_plan(list(range(doc.page_count)), options)
    assert preview_page_numbers(doc, 0, options, plan) is None, "la portada no se numera"
    preview = preview_page_numbers(doc, 2, options, plan)
    assert "2/3" in preview[0].get_text()
    assert "/" not in doc[2].get_text(), "el original no cambia"
    apply_page_numbers(doc, options)
    assert preview[0].get_text() == doc[2].get_text()


def test_live_preview_of_watermark():
    doc = build_pdf(3)
    options = WatermarkOptions(text="BORRADOR")
    assert preview_watermark(doc, 0, options, {1, 2}) is None
    preview = preview_watermark(doc, 1, options, {1, 2})
    assert "BORRADOR" in preview[0].get_text() and "BORRADOR" not in doc[1].get_text()


def test_euro_dashes_and_quotes_are_not_lost():
    """Las fuentes base-14 solo cubren Latin-1: €, – y “ ” salían como «·»."""
    text = "Ñandú – “borrador” €"
    doc = _blank(500, 300)
    apply_watermark(doc, WatermarkOptions(text=text, rotation=0, opacity=1, font_size=20))
    assert text in doc[0].get_text()
    preview = preview_watermark(_blank(500, 300), 0, WatermarkOptions(text=text, rotation=0, font_size=20), {0})
    assert text in preview[0].get_text()
    options = PageNumberOptions(template="– {n} –")
    doc = build_pdf(2)
    apply_page_numbers(doc, options)
    assert "– 2 –" in doc[1].get_text()
    preview = preview_page_numbers(build_pdf(2), 1, options, numbering_plan([0, 1], options))
    assert "– 2 –" in preview[0].get_text()


def _half_transparent_png(path, rgb):
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 100), True)
    pix.set_rect(pix.irect, (*rgb, 255))
    pix.set_alpha(bytes([128]) * (100 * 100), premultiply=True)
    pix.save(str(path))
    return path


@pytest.mark.parametrize("opacity", [1.0, 0.5])
def test_image_watermark_opacity_combines_with_the_image_alpha(tmp_path, opacity):
    """Un PNG rojo al 50 % sobre blanco: la opacidad multiplica su alfa una vez y el color no se oscurece."""
    image = _half_transparent_png(tmp_path / "logo.png", (255, 0, 0))
    doc = _blank(200, 200)
    apply_watermark(doc, WatermarkOptions(image_path=str(image), opacity=opacity, rotation=0, image_scale=0.5))
    red, green, blue = doc[0].get_pixmap().pixel(100, 100)
    alpha = 128 / 255 * opacity
    assert red == pytest.approx(255, abs=3)
    assert green == pytest.approx(255 * (1 - alpha), abs=4) and blue == green


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_watermark_lands_where_asked_on_rotated_cropped_pages(rotation):
    """Con la CropBox desplazada (márgenes recortados) y la página girada, la marca va donde se ve arriba a la derecha."""
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    page.set_cropbox(pymupdf.Rect(50, 100, 450, 700))
    page.set_rotation(rotation)
    apply_watermark(doc, WatermarkOptions(text="WM", position="top-right", rotation=0, opacity=1, color=(0, 0, 0),
                                          font_size=30, margin=10))
    page = doc[0]
    x0, y0, x1, y1 = dark_bbox(page)
    width, height = page.rect.width, page.rect.height
    assert x1 > width * 0.7 and y0 < height * 0.2, f"arriba a la derecha de lo que se ve ({x0:.0f},{y0:.0f})"
    assert x1 <= width and y1 <= height and (x1 - x0) > (y1 - y0), "entera, dentro y derecha"


def test_crop_works_when_the_cropbox_of_the_pdf_is_not_inside_its_mediabox(tmp_path):
    """PyMuPDF no admite una CropBox nueva en una página cuya caja se sale de la MediaBox («CropBox not in
    MediaBox»): se recorta con la MediaBox y queda a la vista la misma zona."""
    doc = _blank(595, 842)
    doc[0].insert_text((72, 100), "DENTRO", fontsize=24)
    doc.xref_set_key(doc[0].xref, "CropBox", "[-200 -200 300 842]")
    source = tmp_path / "caja.pdf"
    doc.save(source)
    shown = pymupdf.open(source)[0]
    assert (shown.rect.width, shown.rect.height) == (300, 842)
    expected = shown.get_pixmap(clip=pymupdf.Rect(10, 10, 290, 832))
    output = tmp_path / "recortado.pdf"
    crop_pdf(source, output, Margins.uniform(10))
    page = pymupdf.open(output)[0]
    assert (round(page.rect.width), round(page.rect.height)) == (280, 822)
    assert "DENTRO" in page.get_text()
    assert page.get_pixmap().samples == expected.samples, "queda a la vista la zona que se pidió"


def test_tiled_watermark_grows_on_huge_pages_instead_of_multiplying():
    """En un plano de 5 m el mosaico eran más de 30 000 marcas diminutas (minutos de espera): se agrandan para
    que no pasen de 40 por lado. En una página normal no cambia nada."""
    from blackpdf.core import watermark

    options = watermark.WatermarkOptions(text="X", font_size=14, position="tile")
    stamp = watermark.build_stamp(options)
    doc = pymupdf.open()
    doc.new_page()
    doc.new_page(width=14400, height=14400)
    normal, huge = doc[0], doc[1]
    small = watermark._placements(normal, stamp[0].rect, options)
    big = watermark._placements(huge, stamp[0].rect, options)
    assert 4 < len(small) < 2500 and len(big) <= (watermark.MAX_TILES_PER_SIDE + 2) ** 2
    assert big[0].width > small[0].width * 5, "las marcas crecen con la página"
    side = min(huge.rect.width / big[0].width, huge.rect.height / big[0].height)
    assert side >= watermark.MAX_TILES_PER_SIDE / 2, "y siguen siendo un mosaico, no una sola marca"
