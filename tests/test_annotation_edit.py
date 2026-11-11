import pymupdf
import pytest

from blackpdf.core import annotation_edit as edit
from blackpdf.core import annotations as annots
from blackpdf.core import comments, measure
from blackpdf.core.errors import InvalidOptionError
from blackpdf.core.text import line_rects, page_words, select_words

from .conftest import build_pdf, dark_bbox

ROTATIONS = [0, 90, 180, 270]
KINDS = ["rect", "ellipse", "line", "arrow", "polygon", "ink", "text", "note", "stamp", "signature", "distance",
         "area"]


def _page(rotation=0, crop=True):
    """Página girada y con la CropBox desplazada: lo visible no empieza en el origen del PDF."""
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    if crop:
        page.set_cropbox(pymupdf.Rect(40, 30, 560, 770))
    page.set_rotation(rotation)
    return doc, page


def _add(page, kind):
    black = (0, 0, 0)
    if kind in ("rect", "ellipse", "line", "arrow"):
        return annots.add_shape(page, kind, (100, 100), (220, 180), color=black, width=2)
    if kind == "polygon":
        return annots.add_polygon(page, [(100, 100), (220, 110), (160, 180)], color=black, width=2)
    if kind == "ink":
        return annots.add_ink(page, [[(100, 100), (220, 180)], [(100, 180), (220, 100)]], color=black, width=2)
    if kind == "text":
        return annots.add_text_box(page, pymupdf.Rect(100, 100, 220, 140), "Hola mundo", 14, black)
    if kind == "note":
        return annots.add_note(page, (100, 100), "Revisar", black)
    if kind == "stamp":
        return annots.add_stamp(page, pymupdf.Rect(100, 100, 260, 160), "Aprobado", black, kind="approved")
    if kind == "signature":
        return annots.add_signature(page, pymupdf.Rect(100, 100, 260, 160), [[(0, 0), (1, 0.4), (2, 0)]], black, 2)
    if kind == "distance":
        return measure.add_measurement(page, "distance", [(100, 120), (240, 120)], measure.Scale(), "49 mm", black)
    return measure.add_measurement(page, "area", [(100, 100), (220, 100), (220, 180), (100, 180)], measure.Scale(),
                                   "1.190 mm²", black)


def _reload(doc, xref):
    page = doc[0]
    return page, edit.describe(page, xref)


@pytest.mark.parametrize("rotation", ROTATIONS)
@pytest.mark.parametrize("kind", KINDS)
def test_move_every_kind_on_rotated_pages(rotation, kind):
    doc, page = _page(rotation)
    xref = _add(page, kind).xref
    before = edit.describe(page, xref)
    seen = dark_bbox(page)
    edit.move(page, xref, 50, 30)
    page, after = _reload(doc, xref)
    assert after.rect.x0 == pytest.approx(before.rect.x0 + 50, abs=0.5)
    assert after.rect.y0 == pytest.approx(before.rect.y0 + 30, abs=0.5)
    moved = dark_bbox(page)
    assert moved[0] == pytest.approx(seen[0] + 50, abs=1) and moved[1] == pytest.approx(seen[1] + 30, abs=1)
    assert moved[2] - moved[0] == pytest.approx(seen[2] - seen[0], abs=1), "se mueve sin deformarse"
    # Guardado y vuelto a abrir sigue en su sitio (lo de la geometría y el /Rect van a la par).
    again = pymupdf.open("pdf", doc.tobytes())
    assert dark_bbox(again[0]) == pytest.approx(moved, abs=1)


def test_move_keeps_line_geometry_and_markup_does_not_move():
    doc, page = _page(90)
    line = _add(page, "arrow").xref
    edit.move(page, line, 10, 20)
    page, info = _reload(doc, line)
    assert tuple(info.ends[0]) == pytest.approx((110, 120), abs=0.01) and tuple(info.ends[1]) == pytest.approx((230, 200), abs=0.01)
    annot = next(a for a in page.annots() if a.xref == line)
    annot.update()  # aunque MuPDF la vuelva a dibujar, sale donde se dejó
    assert dark_bbox(page)[0] == pytest.approx(110, abs=2)
    marked = build_pdf(1)
    text_page = marked[0]
    words = select_words(page_words(text_page), pymupdf.Point(70, 130), pymupdf.Point(300, 135))
    highlight = annots.add_text_markup(text_page, "highlight", line_rects(words), (1, 1, 0)).xref
    info = edit.describe(text_page, highlight)
    assert not info.movable and info.resize == "" and info.styles == ("color", "opacity")
    with pytest.raises(InvalidOptionError):
        edit.move(text_page, highlight, 5, 5)


@pytest.mark.parametrize("rotation", ROTATIONS)
@pytest.mark.parametrize("kind", ["rect", "ellipse", "polygon", "ink", "text", "stamp", "signature", "area"])
def test_resize_to_frame(rotation, kind):
    doc, page = _page(rotation)
    xref = _add(page, kind).xref
    info = edit.describe(page, xref)
    frame = pymupdf.Rect(info.rect.x0 + 20, info.rect.y0 + 10, info.rect.x0 + 20 + info.rect.width * 1.5,
                         info.rect.y0 + 10 + info.rect.height * 1.5)
    edit.resize(page, xref, frame)
    page, after = _reload(doc, xref)
    if kind == "text":
        # Un cuadro de texto toma el ancho; el alto es el que necesita su texto.
        assert info.resize == "width" and after.resize == "width" and not after.auto_width
        frame.y1 = frame.y0 + annots.text_box_size("Hola mundo", 14, frame.width)[1]
    assert tuple(after.rect) == pytest.approx(tuple(frame), abs=1.5)
    seen = dark_bbox(page, threshold=250)
    assert seen[0] >= frame.x0 - 2 and seen[2] <= frame.x1 + 2
    if kind == "text":
        assert after.font_size == info.font_size, "el cuadro crece, la letra no"
    else:
        assert seen[2] - seen[0] > info.rect.width * 1.2, "lo dibujado crece con el marco"


def test_resize_keeps_stroke_width_and_rejects_tiny_frames():
    doc, page = _page(0)
    xref = _add(page, "ink").xref
    edit.resize(page, xref, pymupdf.Rect(50, 50, 400, 300))
    page, info = _reload(doc, xref)
    assert info.width == pytest.approx(2)
    with pytest.raises(InvalidOptionError):
        edit.resize(page, xref, pymupdf.Rect(50, 50, 51, 300))
    note = _add(page, "note").xref
    with pytest.raises(InvalidOptionError):
        edit.resize(page, note, pymupdf.Rect(50, 50, 200, 200))


@pytest.mark.parametrize("rotation", ROTATIONS)
def test_line_ends_and_measurement_value(rotation):
    doc, page = _page(rotation)
    line = _add(page, "arrow").xref
    edit.set_line_ends(page, line, (50, 300), (300, 300))
    page, info = _reload(doc, line)
    assert tuple(info.ends[0]) == pytest.approx((50, 300), abs=0.01) and tuple(info.ends[1]) == pytest.approx((300, 300), abs=0.01)
    assert info.arrow and info.resize == "ends"
    seen = dark_bbox(page)
    assert seen[0] == pytest.approx(50, abs=2) and seen[2] == pytest.approx(300, abs=3)
    distance = _add(page, "distance").xref
    page = doc[0]
    edit.set_line_ends(page, distance, (100, 400), (100 + 72, 400),
                       relabel=lambda kind, value, unit: f"{kind} {value:.1f} {unit}")
    page = doc[0]
    annot = next(a for a in page.annots() if a.xref == distance)
    assert measure.measurement_label(annot) == "distance 25.4 mm"
    assert annot.info["content"] == "distance 25.4 mm", "el comentario era la cifra: cambia con ella"
    with pytest.raises(InvalidOptionError):
        edit.set_line_ends(page, distance, (10, 10), (10.2, 10))


def test_resizing_an_area_measures_again():
    doc, page = _page(90)
    xref = _add(page, "area").xref
    info = edit.describe(page, xref)
    frame = pymupdf.Rect(info.rect.x0, info.rect.y0, info.rect.x0 + (info.rect.width - 12) * 2 + 12, info.rect.y1)
    edit.resize(page, xref, frame)
    page = doc[0]
    annot = next(a for a in page.annots() if a.xref == xref)
    value = float(measure.measurement_label(annot).split()[0])
    assert value == pytest.approx(240 * 80 * measure.PT_MM ** 2, rel=0.03)


def test_restyle_shapes():
    doc, page = _page(90)
    xref = _add(page, "rect").xref
    edit.restyle(page, xref, color=(0, 0, 1), fill=(1, 1, 0), width=6, opacity=0.5)
    page, info = _reload(doc, xref)
    assert info.color == pytest.approx((0, 0, 1)) and info.fill == pytest.approx((1, 1, 0))
    assert info.width == 6 and info.opacity == pytest.approx(0.5, abs=0.01)
    edit.restyle(page, xref, fill=None, opacity=1.0)
    page, info = _reload(doc, xref)
    assert info.fill is None and info.opacity == 1.0
    arrow = _add(page, "arrow").xref
    edit.restyle(page, arrow, color=(1, 0, 0))
    page = doc[0]
    annot = next(a for a in page.annots() if a.xref == arrow)
    assert annot.colors["fill"] == pytest.approx((1, 0, 0)), "la punta, del color de la flecha"
    with pytest.raises(InvalidOptionError):
        edit.restyle(page, arrow, fill=(1, 0, 0))
    with pytest.raises(InvalidOptionError):
        edit.restyle(page, xref, width=0)


def test_restyle_text_box_note_stamp_and_measurement():
    doc, page = _page(270)
    box = _add(page, "text").xref
    before = edit.describe(page, box)
    edit.restyle(page, box, color=(1, 0, 0), fill=(1, 1, 0.8), font_size=28)
    page, info = _reload(doc, box)
    assert info.color == pytest.approx((1, 0, 0)) and info.fill == pytest.approx((1, 1, 0.8))
    assert info.font_size == 28
    width, height = annots.text_box_size("Hola mundo", 28)
    assert (info.rect.width, info.rect.height) == pytest.approx((width, height), abs=0.5), "se ajusta a la letra"
    assert tuple(info.rect.tl) == pytest.approx(tuple(before.rect.tl), abs=0.5)
    edit.restyle(page, box, fill=None)
    page, info = _reload(doc, box)
    assert info.fill is None and info.text == "Hola mundo"
    note = _add(page, "note").xref
    edit.restyle(page, note, color=(0, 0.5, 1), opacity=0.4)
    page, info = _reload(doc, note)
    assert info.color == pytest.approx((0, 0.5, 1)) and info.opacity == pytest.approx(0.4, abs=0.01)
    stamp = _add(page, "stamp").xref
    edit.restyle(page, stamp, color=(1, 0, 0))
    page = doc[0]
    pix = page.get_pixmap(clip=edit.describe(page, stamp).rect)
    reds = [pix.pixel(x, y) for x in range(pix.width) for y in range(pix.height)]
    assert any(r > 200 and g < 60 and b < 60 for r, g, b in reds), "el sello se ve rojo"
    assert "APROBADO" in edit.describe(page, stamp).text
    distance = _add(page, "distance").xref
    edit.restyle(page, distance, color=(0, 0.6, 0), width=3)
    page = doc[0]
    annot = next(a for a in page.annots() if a.xref == distance)
    stream = doc.xref_stream(int(doc.xref_get_key(distance, "AP/N")[1].split()[0]))
    assert b"49 mm" in stream and b"3.00 w" in stream, "la medida conserva su cifra"
    assert measure.measurement_label(annot) == "49 mm"
    with pytest.raises(InvalidOptionError):
        edit.restyle(page, distance, opacity=0.5)


def test_foreign_stamps_keep_their_look():
    doc, page = _page(0)
    stamp = page.add_stamp_annot(pymupdf.Rect(100, 100, 300, 160), stamp=0)
    info = edit.describe(page, stamp.xref)
    assert info.styles == () and info.resize == "ratio" and info.movable


def test_pick_shapes_by_their_outline_and_fills_by_their_inside():
    doc, page = _page(90)
    hollow = _add(page, "rect").xref
    full = annots.add_shape(page, "ellipse", (300, 300), (400, 400), color=(0, 0, 0), fill=(1, 0, 0))
    ink = _add(page, "ink").xref
    items = edit.targets(page)
    assert edit.pick(items, (101, 140), 3) == hollow, "en el borde"
    assert edit.pick(items, (130, 105), 3) is None, "dentro de un rectángulo vacío se sigue seleccionando texto"
    assert edit.pick(items, (350, 350), 3) == full.xref
    assert edit.pick(items, (301, 301), 3) is None, "fuera de la elipse, aunque dentro de su recuadro"
    assert edit.pick(items, (160, 140), 3) == ink, "en el cruce de los trazos"
    assert edit.pick(items, (140, 105), 3) is None


def test_pick_skips_hidden_and_follows_highlight_lines():
    doc = build_pdf(1)
    page = doc[0]
    words = select_words(page_words(page), pymupdf.Point(70, 90), pymupdf.Point(150, 135))
    rects = line_rects(words)
    assert len(rects) == 2
    highlight = annots.add_text_markup(page, "highlight", rects, (1, 1, 0)).xref
    items = edit.targets(page)
    assert edit.pick(items, rects[0].tl + (2, 2), 1) == highlight
    # Junto a la línea más corta, dentro del recuadro de todo el resaltado pero fuera de sus líneas.
    short, long_ = sorted(rects, key=lambda r: r.width)
    gap = pymupdf.Point((short.x1 + long_.x1) / 2, (short.y0 + short.y1) / 2)
    assert gap in edit.targets(page)[0].rect and edit.pick(items, gap, 1) is None
    hidden = annots.add_shape(page, "rect", (300, 300), (400, 400), fill=(0, 0, 0))
    hidden.set_flags(pymupdf.PDF_ANNOT_IS_HIDDEN)
    assert edit.pick(edit.targets(page), (350, 350), 1) is None


def test_locked_annotations_only_show():
    doc, page = _page(0)
    annot = _add(page, "rect")
    annot.set_flags(pymupdf.PDF_ANNOT_IS_LOCKED)
    info = edit.describe(page, annot.xref)
    assert not info.movable and info.resize == "" and info.styles == () and not info.deletable


@pytest.mark.parametrize("kind", ["rect", "text", "stamp", "distance", "signature", "note"])
def test_duplicate_on_the_same_page(kind):
    doc, page = _page(90)
    xref = _add(page, kind).xref
    original = edit.describe(page, xref)
    copy = edit.duplicate(page, xref)
    page = doc[0]
    assert sorted(a.xref for a in page.annots()) == sorted([xref, copy])
    info = edit.describe(page, copy)
    assert info.kind == original.kind and info.text == original.text
    assert info.rect.x0 == pytest.approx(original.rect.x0 + 12, abs=0.5)
    assert info.rect.y0 == pytest.approx(original.rect.y0 + 12, abs=0.5)
    edit.move(page, copy, 100, 0)  # la copia es independiente: moverla no mueve la original
    page = doc[0]
    assert tuple(edit.describe(page, xref).rect) == pytest.approx(tuple(original.rect), abs=0.01)
    again = pymupdf.open("pdf", doc.tobytes())
    assert len(list(again[0].annots())) == 2


@pytest.mark.parametrize("source_rotation, target_rotation", [(0, 90), (90, 0), (180, 270), (270, 270)])
@pytest.mark.parametrize("kind", ["stamp", "text", "distance", "ellipse"])
def test_paste_on_a_page_with_another_rotation(kind, source_rotation, target_rotation):
    doc, page = _page(source_rotation)
    xref = _add(page, kind).xref
    seen = dark_bbox(page)
    data = edit.copy_annotation(page, xref)
    other, target = _page(target_rotation, crop=False)
    pasted = edit.paste_annotation(target, data, at=(300, 400))
    target = other[0]
    info = edit.describe(target, pasted)
    assert info.rect.width == pytest.approx(edit.describe(page, xref).rect.width, abs=1.5)
    assert tuple((info.rect.tl + info.rect.br) / 2) == pytest.approx((300, 400), abs=1)
    pasted_seen = dark_bbox(target)
    assert pasted_seen[2] - pasted_seen[0] == pytest.approx(seen[2] - seen[0], abs=2), "se ve igual de derecha"
    assert pasted_seen[3] - pasted_seen[1] == pytest.approx(seen[3] - seen[1], abs=2)


def test_paste_stays_inside_the_page_and_drops_links_to_the_original():
    doc, page = _page(0)
    note = _add(page, "note").xref
    comments.add_reply(page, note, "Respuesta", "Ana")
    page = doc[0]
    data = edit.copy_annotation(page, note)
    pasted = edit.paste_annotation(page, data, offset=(5000, 5000))
    page = doc[0]
    rect = edit.describe(page, pasted).rect
    assert rect.x1 <= page.rect.x1 + 0.5 and rect.y1 <= page.rect.y1 + 0.5
    assert doc.xref_get_key(pasted, "IRT")[0] == "null" and doc.xref_get_key(pasted, edit.COPY_KEY)[0] == "null"
    assert len(list(page.annots())) == 3, "no se copian las respuestas"
    with pytest.raises(InvalidOptionError):
        edit.paste_annotation(page, build_pdf(1).tobytes())


@pytest.mark.parametrize("turn", [0, 90])
def test_set_text_fits_the_box(turn):
    doc, page = _page(90)
    xref = annots.add_text_box(page, pymupdf.Rect(100, 100, 200, 130), "Hola", 14, turn=turn).xref
    edit.set_text(page, xref, "Hola\nque tal estas hoy")
    page, info = _reload(doc, xref)
    assert info.text == "Hola\nque tal estas hoy"
    width, height = annots.text_box_size("Hola\nque tal estas hoy", 14)
    if turn:
        width, height = height, width
    assert info.rect.width == pytest.approx(width, abs=1) and info.rect.height == pytest.approx(height, abs=1)
    # Donde empieza el texto no se mueve: arriba a la izquierda o, girado 90°, abajo a la izquierda.
    assert tuple(info.rect.bl if turn else info.rect.tl) == pytest.approx((100, 130 if turn else 100), abs=0.5)
    with pytest.raises(InvalidOptionError):
        edit.set_text(page, xref, "  ")
    # Editar el comentario de un cuadro de texto lo ajusta igual.
    comments.set_comment(page, xref, "Corto")
    page, info = _reload(doc, xref)
    width, height = annots.text_box_size("Corto", 14)
    assert info.rect.width == pytest.approx(height if turn else width, abs=1)


def test_text_box_background_and_border_have_their_own_colors():
    """Fondo y recuadro con o sin color, cada uno el suyo (MuPDF pintaría el recuadro del color del texto)."""
    doc, page = _page(90)
    xref = annots.add_text_box(page, pymupdf.Rect(100, 100, 260, 140), "Con recuadro", 14, (0, 0, 0),
                               fill=(1, 1, 0.8), border=(1, 0, 0)).xref
    info = edit.describe(page, xref)
    assert "border" in info.styles and info.border == pytest.approx((1, 0, 0)) and info.fill == pytest.approx((1, 1, 0.8))

    def edge_and_inside():
        frame = edit.describe(page, xref).rect
        pix = page.get_pixmap(clip=frame + (-1, -1, 1, 1))
        return pix.pixel(1, pix.height // 2), pix.pixel(pix.width // 2, 3)

    edge, inside = edge_and_inside()
    assert edge[0] > 200 and edge[1] < 60, "recuadro rojo con el texto negro"
    edit.restyle(page, xref, border=(0, 0, 1))
    assert edge_and_inside()[0][2] > 200 and edit.describe(page, xref).border == pytest.approx((0, 0, 1))
    edit.set_text(page, xref, "Con recuadro y más texto")
    edit.restyle(page, xref, font_size=20)
    assert edge_and_inside()[0][2] > 200, "rehacer el dibujo no le quita su color"
    edit.restyle(page, xref, border=None, fill=None)
    info = edit.describe(page, xref)
    assert info.border is None and info.fill is None
    assert edge_and_inside() == ((255, 255, 255), (255, 255, 255)), "ni recuadro ni fondo"


def test_replies_are_not_picked_on_the_page():
    """Una respuesta va en el sitio de su comentario: un clic ahí elige el comentario."""
    doc, page = _page(0, crop=False)
    note = annots.add_note(page, (100, 100), "Hola").xref
    reply = comments.add_reply(page, note, "respuesta", "Ana")
    page = doc[0]
    xrefs = [target.xref for target in edit.targets(page)]
    assert note in xrefs and reply not in xrefs
    assert edit.pick(edit.targets(page), (105, 105)) == note


def test_page_comments_stay_in_their_corner():
    """El comentario de la página va en su esquina superior derecha: no se mueve ni se duplica. Las notas, sí."""
    doc, page = _page(0, crop=False)
    corner = comments.add_page_comment(page, "De la página", "Ana")
    note = comments.add_page_comment(page, "Nota", "Ana", point=(100, 100), icon="Note")
    page = doc[0]
    info = edit.describe(page, corner)
    assert not info.movable and not info.copyable and info.deletable
    assert edit.describe(page, note).movable
    assert {t.xref: t.movable for t in edit.targets(page)} == {corner: False, note: True}
    with pytest.raises(InvalidOptionError):
        edit.move(page, corner, -50, 50)
    assert annots.is_page_comment(next(a for a in page.annots() if a.xref == corner))


def test_moving_a_note_takes_its_replies_along():
    doc, page = _page(90)
    note = annots.add_note(page, (100, 100), "Hola").xref
    reply = comments.add_reply(page, note, "respuesta", "Ana")
    comments.add_reply(page, reply, "y otra", "Luis")

    def rects():
        found = {}

        def walk(items):
            for item in items:
                found[item.content] = item.rect
                walk(item.replies)

        walk(comments.list_comments(doc))
        return found

    before = rects()
    edit.move(doc[0], note, 120, 60)
    after = rects()
    for name in ("Hola", "respuesta", "y otra"):
        moved = (after[name].x0 - before[name].x0, after[name].y0 - before[name].y0)
        assert moved == pytest.approx((120, 60), abs=0.5), f"{name} se mueve con su nota"
