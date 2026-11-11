"""Impresión vectorial: traducción de la página a órdenes de dibujo y lo que va como imagen."""

from __future__ import annotations

import pymupdf
import pytest

from blackpdf.core import printing

S = printing.SVG_SCALE


def _raw_page(content: bytes, resources: str = "<<>>", size=(300, 300)) -> tuple[pymupdf.Document, pymupdf.Page]:
    doc = pymupdf.open()
    page = doc.new_page(width=size[0], height=size[1])
    xref = doc.get_new_xref()
    doc.update_object(xref, "<<>>")
    doc.update_stream(xref, content)
    doc.xref_set_key(page.xref, "Contents", f"{xref} 0 R")
    doc.xref_set_key(page.xref, "Resources", resources)
    return doc, doc[0]


def _ops(plan: printing.PagePlan, kind: str) -> list[tuple]:
    return [op for op in plan.drawing.ops if op[0] == kind]


def test_text_and_lines_are_vector_paths():
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Texto nítido", fontsize=20)
    page.clean_contents()
    xref = page.get_contents()[0]
    doc.update_stream(xref, doc.xref_stream(xref) + b"\nq 0 w 0 G 72 722 m 300 722 l S "
                                                    b"2 w [4 2] 0 d 0 0 1 RG 72 712 m 300 712 l S Q")
    plan = printing.plan_page(page)
    assert plan.drawing is not None and plan.patches == [] and plan.reason == ""
    assert (plan.drawing.width, plan.drawing.height) == (595 * S, 842 * S)
    fills = _ops(plan, "fill")
    assert len(fills) == len("Textonítido")  # una por letra; los espacios no dibujan nada
    assert all(plan.drawing.paths[op[1]] for op in fills) and not plan.drawing.images
    strokes = {op[5].width: op for op in _ops(plan, "stroke")}
    assert set(strokes) == {0, 2}, "la línea de grosor 0 sigue siendo la más fina posible"
    assert strokes[2][3] == (0, 0, 255) and strokes[2][5].dashes == (4, 2)


def test_clips_are_kept():
    """QtSvg se los saltaba: el círculo se salía del recorte."""
    _doc, page = _raw_page(b"q 50 150 100 100 re W n 0 0 1 rg 0 0 300 300 re f Q")
    plan = printing.plan_page(page)
    clips = _ops(plan, "clip")
    assert len(clips) == 1
    ((path, matrix, _evenodd),) = plan.drawing.clips[clips[0][1]]
    to_svg = pymupdf.Matrix(*matrix) if matrix else pymupdf.Matrix(1, 0, 0, 1, 0, 0)
    points = [pymupdf.Point(s[1], s[2]) * to_svg for s in plan.drawing.paths[path] if s[0] in "ML"]
    box = pymupdf.Rect(min(p.x for p in points), min(p.y for p in points), max(p.x for p in points), max(p.y for p in points))
    assert box == pymupdf.Rect(50, 50, 150, 150) * S, "en coordenadas visibles, con y hacia abajo"


def test_highlight_goes_as_image_patch_and_the_rest_as_vector():
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Un texto resaltado", fontsize=14)
    word = page.search_for("resaltado")[0]
    annot = page.add_highlight_annot(word)
    plan = printing.plan_page(page)
    assert plan.drawing is not None and len(plan.patches) == 1
    margin = printing.PATCH_MARGIN + 0.5
    assert plan.patches[0].contains(word)
    assert pymupdf.Rect(annot.rect.x0 - margin, annot.rect.y0 - margin, annot.rect.x1 + margin,
                        annot.rect.y1 + margin).contains(plan.patches[0])
    assert all(op[3] != (255, 255, 0) for op in _ops(plan, "fill")), "el amarillo no tapa el texto"
    assert len(_ops(plan, "fill")) == len("Untextoresaltado")


def test_hidden_layers_are_not_printed():
    doc = pymupdf.open()
    page = doc.new_page()
    shown = doc.add_ocg("Se ve", on=True)
    hidden = doc.add_ocg("Oculta", on=False)
    page.insert_text((72, 100), "AB", fontsize=20, oc=shown)
    page.insert_text((72, 140), "CDE", fontsize=20, oc=hidden)
    doc = pymupdf.open("pdf", doc.tobytes())  # como en la aplicación, que lo abre de un archivo
    page = doc[0]
    assert len(_ops(printing.plan_page(page), "fill")) == 2
    number = next(item["number"] for item in doc.layer_ui_configs() if item["text"] == "Se ve")
    doc.set_layer_ui_config(number, 2)  # apagada en el visor
    page = doc[0]
    assert _ops(printing.plan_page(page), "fill") == []


def test_annotations_and_form_fields_are_printed():
    doc = pymupdf.open()
    page = doc.new_page()
    ink = page.add_ink_annot([[(80, 450), (120, 480), (160, 450)]])
    ink.set_colors(stroke=(1, 0, 0))
    ink.update()
    widget = pymupdf.Widget()
    widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    widget.field_name = "nombre"
    widget.field_value = "Ana"
    widget.rect = pymupdf.Rect(300, 520, 520, 545)
    page.add_widget(widget)
    plan = printing.plan_page(page)
    assert any(op[3] == (255, 0, 0) for op in _ops(plan, "stroke"))
    assert len(_ops(plan, "fill")) >= 3, "las letras del campo"


def test_rotated_page_is_drawn_as_seen():
    doc = pymupdf.open()
    page = doc.new_page(width=200, height=100)
    page.draw_rect(pymupdf.Rect(10, 10, 30, 30), color=None, fill=(1, 0, 0))
    page.set_rotation(90)
    plan = printing.plan_page(page)
    assert (plan.drawing.width, plan.drawing.height) == (100 * S, 200 * S)


def test_images_keep_their_transparency_and_bitmap_masks_their_colour():
    doc = pymupdf.open()
    page = doc.new_page()
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 16, 16), True)
    pix.set_rect(pix.irect, (255, 0, 0, 128))
    page.insert_image(pymupdf.Rect(50, 50, 150, 150), stream=pix.tobytes("png"))
    plan = printing.plan_page(page)
    (masked,) = _ops(plan, "masked")
    assert masked[1] in plan.drawing.images and masked[2] in plan.drawing.images

    stencil = (b"q 0 0.5 0 rg 100 0 0 100 50 50 cm BI /W 8 /H 8 /IM true /BPC 1 ID "
               + bytes([0b10101010, 0b01010101] * 4) + b" EI Q "
               b"q 1 0 0 rg 200 0 0 2 50 200 cm BI /W 1 /H 1 /IM true /BPC 1 /D [1 0] ID \xff EI Q")
    _doc, page = _raw_page(stencil)
    plan = printing.plan_page(page)
    (op,) = _ops(plan, "stencil")
    assert op[4] == (0, 128, 0)
    rule = [f for f in _ops(plan, "fill") if f[3] == (255, 0, 0)]
    assert len(rule) == 1, "una regla de un píxel estirado se dibuja como rectángulo"


def test_type3_glyphs_are_drawn():
    charproc = b"1000 0 d0 0 0.6 0 rg 100 0 800 700 re f"
    doc = pymupdf.open()
    page = doc.new_page(width=300, height=300)
    proc = doc.get_new_xref()
    doc.update_object(proc, "<<>>")
    doc.update_stream(proc, charproc)
    xref = doc.get_new_xref()
    doc.update_object(xref, "<<>>")
    doc.update_stream(xref, b"BT /F3 20 Tf 50 100 Td (aaa) Tj ET")
    doc.xref_set_key(page.xref, "Contents", f"{xref} 0 R")
    doc.xref_set_key(page.xref, "Resources",
                     "<< /Font << /F3 << /Type /Font /Subtype /Type3 /FontBBox [0 0 1000 1000] "
                     f"/FontMatrix [0.001 0 0 0.001 0 0] /CharProcs << /a {proc} 0 R >> "
                     "/Encoding << /Type /Encoding /Differences [97 /a] >> /FirstChar 97 /LastChar 97 "
                     "/Widths [1000] /Resources << >> >> >> >>")
    plan = printing.plan_page(doc[0])
    assert plan.drawing is not None and plan.reason == ""
    assert len([op for op in _ops(plan, "fill") if op[3] == (0, 153, 0)]) == 3


def test_soft_masks_and_blend_modes_go_as_image_patches():
    content = b"0 0 1 rg 20 20 60 60 re f q /GSm gs 1 1 0 rg 10 10 50 50 re f Q"
    _doc, page = _raw_page(content, "<< /ExtGState << /GSm << /BM /Multiply >> >> >>")
    plan = printing.plan_page(page)
    assert plan.drawing is not None
    (patch,) = plan.patches
    assert patch.contains(pymupdf.Rect(10, 240, 60, 290)) and patch.width < 55

    doc = pymupdf.open()
    page = doc.new_page(width=300, height=300)
    group = doc.get_new_xref()
    doc.update_object(group, "<< /Type /XObject /Subtype /Form /BBox [0 0 300 300] "
                             "/Group << /S /Transparency /CS /DeviceRGB >> /Resources << >> >>")
    doc.update_stream(group, b"1 g 0 0 150 300 re f 0 g 150 0 150 300 re f")
    content = doc.get_new_xref()
    doc.update_object(content, "<<>>")
    doc.update_stream(content, b"q /GSs gs 1 0 0 rg 100 100 100 30 re f Q 0 0 1 rg 10 10 20 20 re f")
    doc.xref_set_key(page.xref, "Contents", f"{content} 0 R")
    doc.xref_set_key(page.xref, "Resources", f"<< /ExtGState << /GSs << /SMask << /S /Luminosity /G {group} 0 R >> >> >> >>")
    plan = printing.plan_page(doc[0])
    assert plan.drawing is not None and len(plan.patches) == 1
    assert plan.patches[0].contains(pymupdf.Rect(100, 170, 200, 200))
    assert [op[3] for op in _ops(plan, "fill")] == [(0, 0, 255)], "lo enmascarado no se dibuja dos veces"


def test_text_used_as_a_clip_stays_vector():
    """MuPDF escribe el texto que recorta (modo 7) como una máscara de letras blancas: es un recorte."""
    _doc, page = _raw_page(b"q BT /F1 40 Tf 7 Tr 20 200 Td (Recorte) Tj ET 1 0 0 rg 0 0 300 300 re f Q",
                           "<< /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >>")
    plan = printing.plan_page(page)
    assert plan.drawing is not None and plan.patches == []
    clips = [plan.drawing.clips[op[1]] for op in _ops(plan, "clip")]
    assert any(len(parts) == len("Recorte") for parts in clips)
    assert [op[3] for op in _ops(plan, "fill")] == [(255, 0, 0)]


def test_transparent_group_with_overlaps_goes_as_image_patch():
    """La opacidad de un grupo se aplica al grupo entero: dos rectángulos que se pisan no se suman."""
    doc = pymupdf.open()
    page = doc.new_page(width=300, height=300)
    form = doc.get_new_xref()
    doc.update_object(form, "<< /Type /XObject /Subtype /Form /BBox [0 0 300 300] "
                            "/Group << /S /Transparency >> /Resources << >> >>")
    doc.update_stream(form, b"0 0 1 rg 50 50 100 100 re f 100 100 100 100 re f")
    content = doc.get_new_xref()
    doc.update_object(content, "<<>>")
    doc.update_stream(content, b"1 0 0 rg 0 0 300 20 re f q /GSa gs /Fm0 Do Q")
    doc.xref_set_key(page.xref, "Contents", f"{content} 0 R")
    doc.xref_set_key(page.xref, "Resources",
                     f"<< /ExtGState << /GSa << /ca 0.5 /CA 0.5 >> >> /XObject << /Fm0 {form} 0 R >> >>")
    plan = printing.plan_page(doc[0])
    assert plan.drawing is not None and len(plan.patches) == 1
    assert plan.patches[0].contains(pymupdf.Rect(50, 100, 200, 250)), "coordenadas visibles, con y hacia abajo"
    assert [op[3] for op in _ops(plan, "fill")] == [(255, 0, 0)]


def test_whole_page_goes_as_image_when_patches_cover_most_of_it():
    _doc, page = _raw_page(b"q /GSm gs 1 1 0 rg 0 0 300 300 re f Q", "<< /ExtGState << /GSm << /BM /Multiply >> >> >>")
    plan = printing.plan_page(page)
    assert plan.drawing is None and plan.patches == [] and plan.reason


def test_huge_images_and_unknown_svg_go_as_image(monkeypatch):
    doc = pymupdf.open()
    page = doc.new_page()
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 40), False)
    page.insert_image(pymupdf.Rect(50, 50, 150, 150), stream=pix.tobytes("png"))
    assert printing.plan_page(page).drawing is not None
    monkeypatch.setattr(printing, "MAX_IMAGE_PIXELS", 1000)
    plan = printing.plan_page(page)
    assert plan.drawing is None and "imagen" in plan.reason

    svg = '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10" viewBox="0 0 10 10"><text>hola</text></svg>'
    with pytest.raises(printing.Unsupported):
        printing.parse_svg(svg)
    svg = svg.replace("<text>hola</text>", '<path d="M0 0A5 5 0 0 1 10 10"/>')
    with pytest.raises(printing.Unsupported):
        printing.parse_svg(svg)
    monkeypatch.setattr(pymupdf.Page, "get_svg_image", lambda *args, **kwargs: svg)
    assert printing.plan_page(page).drawing is None


def test_parse_path_handles_relative_and_shorthand_commands():
    assert printing.parse_path("M1 2h3v4l1 1c1 1 2 2 3 3zm1-1L.5.5") == [
        ("M", 1, 2), ("L", 4, 2), ("L", 4, 6), ("L", 5, 7), ("C", 6, 8, 7, 9, 8, 10), ("Z",),
        ("M", 2, 1), ("L", 0.5, 0.5)]
    assert printing.parse_path("M0 0 10 0 10 10Z") == [("M", 0, 0), ("L", 10, 0), ("L", 10, 10), ("Z",)]


def test_merge_rects_joins_touching_areas_and_clips_to_the_page():
    page = pymupdf.Rect(0, 0, 100, 100)
    merged = printing.merge_rects([pymupdf.Rect(10, 10, 20, 20), pymupdf.Rect(21, 10, 30, 20),
                                   pymupdf.Rect(60, 60, 120, 70)], page, margin=1)
    assert sorted(tuple(r) for r in merged) == [(9, 9, 31, 21), (59, 59, 100, 71)]


def test_render_area_covers_the_requested_zone():
    doc = pymupdf.open()
    page = doc.new_page(width=200, height=100)
    page.draw_rect(pymupdf.Rect(10, 10, 30, 30), color=None, fill=(1, 0, 0))
    pix = printing.render_area(page, 144, pymupdf.Rect(10, 10, 30, 30))
    assert (pix.x, pix.y, pix.width, pix.height) == (20, 20, 40, 40)
    assert pix.pixel(20, 20) == (255, 0, 0) and pix.n == 3
