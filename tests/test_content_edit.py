"""Editar el texto y las imágenes del propio PDF (`core/content_edit`, `content_images`, `content_fonts`,
`content_stream`), con PDFs hechos en la propia prueba."""

from __future__ import annotations

import pymupdf
import pytest

from blackpdf.core import content_edit as ce
from blackpdf.core import content_fonts as cf
from blackpdf.core import content_images as ci
from blackpdf.core import content_stream as cs
from blackpdf.core.errors import ContentEditError, ImageReadError

PARAGRAPH = ("El presente informe recoge la evolución de las ventas durante el tercer trimestre del año, con especial "
             "atención a los mercados de España y Portugal. Los resultados muestran un crecimiento sostenido.")


def reopen(doc: pymupdf.Document) -> pymupdf.Document:
    """Como tras guardar y abrir: lo que no aguante eso, no vale."""
    return pymupdf.open("pdf", doc.tobytes(garbage=3, deflate=True))


def html_page(html: str, rect=(50, 50, 400, 500), **page) -> pymupdf.Document:
    """Una página con texto en fuentes incrustadas como subconjunto (lo que hace `insert_htmlbox`)."""
    doc = pymupdf.open()
    doc.new_page(**page).insert_htmlbox(pymupdf.Rect(rect), html)
    return reopen(doc)


def plain_page(lines=("Primera línea de prueba", "Segunda línea de prueba"), fontname="helv", size=12.0,
               step=30.0) -> pymupdf.Document:
    doc = pymupdf.open()
    page = doc.new_page()
    for number, text in enumerate(lines):
        page.insert_text((72, 100 + step * number), text, fontname=fontname, fontsize=size)
    return reopen(doc)


def rotated_page(rotation: int, lines=("Texto girado con la página", "Otra línea")) -> pymupdf.Document:
    """Una página girada con texto que se lee derecho tal como se ve."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.set_rotation(rotation)
    for number, text in enumerate(lines):
        page.insert_text(pymupdf.Point(72, 100 + 30 * number) * page.derotation_matrix, text, fontsize=12,
                         rotate=rotation)
    return reopen(doc)


def shared_copy(doc: pymupdf.Document) -> pymupdf.Document:
    """Añade una segunda página que comparte con la primera el flujo de contenido y los recursos."""
    first = doc[0]
    first_xref, size = first.xref, first.rect
    contents = doc.xref_get_key(first_xref, "Contents")[1]
    kind, value = doc.xref_get_key(first_xref, "Resources")
    if kind != "xref":
        shared = doc.get_new_xref()
        doc.update_object(shared, value)
        doc.xref_set_key(first_xref, "Resources", f"{shared} 0 R")
        value = f"{shared} 0 R"
    second = doc.new_page(width=size.width, height=size.height).xref  # crear la página invalida las de antes
    doc.xref_set_key(second, "Contents", contents)
    doc.xref_set_key(second, "Resources", value)
    return pymupdf.open("pdf", doc.tobytes())


def subset_page(text: str = "Total pagado", size: float = 14.0) -> pymupdf.Document:
    """Una página con una fuente incrustada como subconjunto de verdad: solo lleva las letras de `text`."""
    from blackpdf.core.text import FONTS_DIR

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 100), text, fontname="inter", fontfile=str(FONTS_DIR / "Inter-Regular.ttf"),
                               fontsize=size)
    doc.subset_fonts()
    return reopen(doc)


def item_with(page: pymupdf.Page, text: str) -> ce.TextItem:
    return next(item for item in ce.text_items(page) if text in item.text)


def marks(page: pymupdf.Page, without: ce.TextItem | None = None) -> list:
    """Cada glifo de la página (letra, sitio), para comprobar que lo demás no se mueve."""
    skip = {(round(g.x, 1), round(g.y, 1)) for line in without.lines for g in line.glyphs} if without else set()
    found = []
    for item in ce.text_items(page):
        for line in item.lines:
            for glyph in line.glyphs:
                if (round(glyph.x, 1), round(glyph.y, 1)) not in skip:
                    found.append((glyph.text, round(glyph.x, 1), round(glyph.y, 1)))
    return sorted(found)


def differing(a: pymupdf.Pixmap, b: pymupdf.Pixmap, level: int = 48) -> int:
    """Píxeles que cambian de verdad entre dos imágenes de la página (no un matiz del suavizado)."""
    assert (a.width, a.height) == (b.width, b.height)
    first, second = a.samples, b.samples  # una sola vez: cada acceso hace una copia
    if first == second:
        return 0
    return sum(1 for i in range(0, len(first), a.n) if abs(first[i] - second[i]) > level)


def image_bytes(color=(40, 90, 160), size=(40, 30), alpha: int | None = None) -> bytes:
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, *size), alpha is not None)
    pixmap.set_rect(pixmap.irect, color + ((alpha,) if alpha is not None else ()))
    return pixmap.tobytes("png")


# ======================================================================
# Flujo de contenido
# ======================================================================
def test_tokens_reads_operators_strings_and_inline_images():
    data = (b"q 1 0 0 1 10 20 cm % comentario\n/Im0 Do Q BT /F1 12 Tf (a \\) b) Tj [(x) -20 <0041>] TJ ET\n"
            b"BI /W 1 /H 1 /BPC 8 /CS /G ID \xffEI Q\nEI\n/P <</MCID 0>> BDC EMC")  # un «EI» dentro de los datos
    ops = cs.tokens(data)
    assert [op.name for op in ops] == ["q", "cm", "Do", "Q", "BT", "Tf", "Tj", "TJ", "ET", "BI", "BDC", "EMC"]
    assert ops[6].operands == [b"(a \\) b)"]
    assert ops[7].operands == [b"[(x) -20 <0041>]"]
    assert data[ops[2].start:ops[2].end] == b"/Im0 Do"
    cs.annotate(ops)
    assert tuple(ops[2].ctm) == (1, 0, 0, 1, 10, 20) and ops[2].depth == 1


def test_needs_wrap_only_when_state_leaks():
    assert not cs.needs_wrap(cs.tokens(b"q 1 0 0 -1 0 800 cm BT ET Q"))
    assert cs.needs_wrap(cs.tokens(b"1 0 0 -1 0 800 cm BT ET"))  # la matriz se queda puesta
    assert cs.needs_wrap(cs.tokens(b"q BT ET"))  # un q sin cerrar
    assert cs.wrapped(b"0.5 g") == b"q\n0.5 g\nQ\n" and cs.wrapped(b"q 0.5 g Q") == b"q 0.5 g Q"


def test_group_of_takes_the_clip_but_not_other_drawings():
    ops = cs.tokens(b"q 0 0 10 10 re W n q 5 0 0 5 0 0 cm /Im0 Do Q Q q 0 0 5 5 re f /Im1 Do Q")
    first = next(i for i, op in enumerate(ops) if op.name == "Do")
    assert (ops[cs.group_of(ops, first)[0]].start, ops[cs.group_of(ops, first)[1]].name) == (0, "Q")
    assert cs.group_of(ops, first) == (0, first + 2)
    second = max(i for i, op in enumerate(ops) if op.name == "Do")
    assert cs.group_of(ops, second) == (second, second)  # comparte bloque con un relleno: solo ella


def test_splice_and_number():
    assert cs.splice(b"0123456789", [(6, 8, b"X"), (1, 2, b""), (3, 3, b"ab")]) == b"02ab345X89"
    assert [cs.number(v) for v in (1.0, -0.0, 0.123456789, 1e-7, 250.5)] == ["1", "0", "0.12346", "0", "250.5"]


def test_append_keeps_new_content_upright_on_a_flipped_page():
    doc = pymupdf.open()
    page = doc.new_page(width=200, height=200)
    cs.write(page, b"1 0 0 -1 0 200 cm 0 0 1 rg 10 10 50 50 re f")  # todo al revés y sin q/Q, como algunos productores
    cs.append(page, b"1 0 0 rg 100 100 50 50 re f")
    pixmap = page.get_pixmap()
    assert pixmap.pixel(125, 75)[:3] == (255, 0, 0)  # donde se pidió (con el origen abajo), no reflejado
    assert pixmap.pixel(30, 30)[:3] == (0, 0, 255)


# ======================================================================
# Fuentes
# ======================================================================
def test_font_table_of_a_subset_font_knows_its_letters_and_widths():
    doc = subset_page("Texto de prueba")
    page = doc[0]
    entry = page.get_fonts(full=True)[0]
    assert "+" in entry[3] and len(doc.extract_font(entry[0])[3]) < 40_000  # un subconjunto pequeño
    table = cf.font_table(doc, entry[0])
    assert table is not None and cf.font_table(doc, entry[0]) is table  # se sondea una vez
    # El ToUnicode sigue prometiendo la «Z», pero su dibujo ya no está en el subconjunto.
    with_ink, without = table.code_for_text("T"), table.code_for_text("Z")
    cf.check_ink(doc, table, [with_ink, without])
    assert table.ink == {with_ink: True, without: False}
    code = table.code_for_text("e")
    assert 0.2 < table.advance(code) < 0.8
    assert table.code_for_glyph(table.codes[code][1], "e") == code


def test_font_table_of_a_standard_font_and_unsupported_kinds():
    doc = plain_page()
    xref = doc[0].get_fonts()[0][0]
    table = cf.font_table(doc, xref)
    assert not table.two_bytes and table.hex(table.code_for_text("A")) == "41"
    assert table.advance(table.code_for_text(" ")) == pytest.approx(0.278, abs=0.002)
    assert cf.font_kind(doc, xref) == "simple" and cf.font_kind(doc, doc[0].xref) == ""
    assert cf.font_table(doc, doc[0].xref) is None


def test_replacement_fonts_match_style_and_cover_text():
    assert cf.replacement_keys("serif", True, False)[0] == "tibo"
    assert cf.replacement_keys("mono", False, True)[:2] == ["coit", "heit"]
    assert cf.covers("helv", "año €") and not cf.covers("helv", "日本")
    doc = pymupdf.open()
    page = doc.new_page()
    xref = cf.embed(page, "tibo")
    assert cf.embed(page, "tibo") == xref  # una sola vez por página
    assert cf.font_table(doc, xref).code_for_text("€") is not None


def test_font_names_siblings_and_replacement_helpers():
    doc = html_page('<p style="font-family:sans-serif;font-size:14px">mar <b>amar</b></p>')
    page = doc[0]
    names = cf.font_names(doc, page)
    assert {xref for found in names.values() for xref in found} == {font[0] for font in page.get_fonts(full=True)}
    item = ce.text_items(page)[0]
    plain = next(number for number, style in enumerate(item.styles) if not style.bold)
    bold = next(number for number, style in enumerate(item.styles) if style.bold)
    assert all(xref > 0 for xref in item.font_xrefs)  # cada estilo ha encontrado su fuente por el nombre
    assert cf.sibling(page, item.styles[plain].font, True, False) == item.font_xrefs[bold]
    assert cf.sibling(page, item.styles[bold].font, False, False) == item.font_xrefs[plain]
    assert cf.sibling(page, item.styles[plain].font, True, True) == 0  # no hay negrita cursiva en la página
    assert cf.resource_name("inter:Inter-Bold.ttf") == "BPDFInterBold" and cf.resource_name("helv") == "BPDFhelv"
    assert cf.replacement_font("tiro").has_glyph(ord("€")) and "Inter" in cf.replacement_font("inter:Inter-Regular.ttf").name
    assert cf.family_of(True, False, "ABCDEF+Inter-Regular") == "sans"  # el nombre manda sobre la marca del PDF
    assert cf.family_of(False, False, "TimesNewRomanPSMT") == "serif" and cf.family_of(False, False, "Courier") == "mono"
    assert cf.family_of(True, False) == "serif" and cf.family_of(False, True) == "mono" and cf.family_of(False, False) == "sans"
    assert cf.replacement_keys("sans", False, False, "ABCDEF+Inter-Regular")[0] == "inter:Inter-Regular.ttf"


def test_soft_hyphen_and_best_replacement():
    assert cf.covers("tiro", "difi\u00adcil") and cf.coverage("tiro", "a日") == 1
    assert cf.best_replacement(["tiro", "inter:Inter-Regular.ttf"], "año\u00ad") == "tiro"  # la primera que vale
    assert cf.best_replacement(["cour", "helv"], "日本") == "cour" and cf.best_replacement(["cour", "helv"], "Ω") in ("cour", "helv")
    doc = plain_page(("Palabra de partir",))
    page = doc[0]
    item = ce.text_items(page)[0]
    # La omega no está en la fuente: todo pasa a una de repuesto, que escribe el guion de partir como guion normal.
    layout = ce.replace_text(page, item, "difi\u00adcil de partir Ω")
    assert layout.substituted and layout.missing == ""
    new = ce.text_items(page)[0]
    assert new.text.replace("\u00ad", "-") == "difi-cil de partir Ω" and len(new.styles) == 1


def test_family_names():
    assert cf.family_stem("ABCDEF+Arial-BoldMT") == cf.family_stem("Arial") == "arial"
    assert cf.name_is_bold("XYZABC+Calibri-Bold") and not cf.name_is_bold("Calibri")
    assert cf.name_is_italic("Times-Italic") and cf.name_is_italic("Helvetica-Oblique") and not cf.name_is_italic("Arial")


# ======================================================================
# Qué hay en la página
# ======================================================================
def test_text_items_groups_paragraph_lines_and_keeps_table_cells_apart():
    doc = html_page(f'<p style="font-family:sans-serif;font-size:11px;text-align:justify">{PARAGRAPH}</p>',
                    rect=(50, 50, 330, 500))
    doc[0].insert_text((60, 300), "Producto", fontsize=11)
    doc[0].insert_text((200, 300), "Unidades", fontsize=11)
    items = ce.text_items(doc[0])
    paragraph = item_with(doc[0], "El presente")
    assert len(paragraph.lines) >= 4 and paragraph.align == "justify" and paragraph.editable
    assert paragraph.lines[0].y < paragraph.lines[1].y and paragraph.leading == pytest.approx(
        paragraph.lines[1].y - paragraph.lines[0].y, abs=0.1)
    assert paragraph.style.size == pytest.approx(11, abs=0.1)
    cells = [item.text for item in items if item.text in ("Producto", "Unidades")]
    assert cells == ["Producto", "Unidades"]  # en la misma línea, cada una por su lado
    assert all(len(line.attrs) == len(line.text) == len(line.owners) for item in items for line in item.lines)


def test_text_items_reads_styles_fonts_and_colours():
    doc = html_page('<p style="font-family:serif;font-size:16px">Normal <b>negrita</b> '
                    '<i style="color:#cc0000">cursiva</i></p>')
    item = ce.text_items(doc[0])[0]
    assert item.text == "Normal negrita cursiva"
    by_word = {word: item.styles[item.lines[0].attrs[item.text.index(word)]] for word in ("Normal", "negrita", "cursiva")}
    assert (by_word["Normal"].bold, by_word["negrita"].bold, by_word["cursiva"].italic) == (False, True, True)
    assert by_word["cursiva"].color == pytest.approx((0.8, 0, 0), abs=0.01) and by_word["Normal"].color == (0, 0, 0)
    assert by_word["Normal"].serif and all(xref > 0 for xref in item.font_xrefs)
    assert item.style == by_word["Normal"] or item.style == by_word["negrita"] or item.style == by_word["cursiva"]


def test_text_items_ignores_annotations_and_marks_what_cannot_be_edited():
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Texto de la página", fontsize=12)
    page.insert_text((300, 300), "Girado", fontsize=12, rotate=90)
    page.insert_text((72, 200), "Invisible", fontsize=12, render_mode=3)
    page.add_freetext_annot(pymupdf.Rect(72, 400, 300, 430), "Cuadro de texto")
    doc = reopen(doc)
    items = {item.text: item for item in ce.text_items(doc[0])}
    assert "Cuadro de texto" not in items  # es una anotación, no contenido
    assert items["Texto de la página"].editable and items["Texto de la página"].movable
    assert (items["Girado"].editable, items["Girado"].reason) == (False, "rotated")
    assert (items["Invisible"].editable, items["Invisible"].movable, items["Invisible"].reason) == (False, False, "hidden")


def test_text_items_on_a_rotated_page_are_in_visible_coordinates():
    doc = rotated_page(90, ("Línea en una página girada",))
    page = doc[0]
    item = ce.text_items(page)[0]
    assert item.editable and item.rect.width > 5 * item.rect.height  # se lee derecha, tal como se ve
    word = next(w for w in page.get_text("words") if w[4] == "Línea")
    assert pymupdf.Rect(word[:4]) * page.rotation_matrix in pymupdf.Rect(item.rect) + (-2, -2, 2, 2)
    sideways = plain_page(("De lado",))
    sideways[0].set_rotation(90)
    assert ce.text_items(reopen(sideways)[0])[0].reason == "rotated"  # el texto va con el papel: se lee de lado


def test_text_item_at_prefers_the_smallest():
    doc = plain_page()
    items = ce.text_items(doc[0])
    first = items[0]
    assert ce.text_item_at(items, (first.rect.x0 + 5, (first.rect.y0 + first.rect.y1) / 2)) is first
    assert ce.text_item_at(items, (500, 700)) is None


# ======================================================================
# Cambiar el texto
# ======================================================================
def test_rewriting_without_changes_leaves_the_page_identical():
    doc = html_page(f'<p style="font-family:serif;font-size:12px;text-align:justify">{PARAGRAPH}</p>'
                    '<p style="font-family:sans-serif">Otro párrafo <b>con negrita</b> debajo.</p>')
    page = doc[0]
    before, glyphs = page.get_pixmap(dpi=120), marks(page)
    for item in ce.text_items(page):
        ce.replace_text(page, ce.find_item(page, item))
    assert marks(page) == glyphs
    assert differing(page.get_pixmap(dpi=120), before) == 0
    again = reopen(doc)
    assert sorted(i.text for i in ce.text_items(again[0])) == sorted(i.text for i in ce.text_items(doc[0]))


def test_replace_text_keeps_the_document_font_and_the_rest_of_the_page():
    doc = html_page('<p style="font-family:serif;font-size:14px">Informe de ventas del trimestre</p>'
                    '<p style="font-family:serif;font-size:14px">Segunda línea sin tocar</p>')
    page = doc[0]
    item = item_with(page, "Informe")
    others = marks(page, without=item)
    fonts_before = {font[0] for font in page.get_fonts()}
    layout = ce.replace_text(page, item, "Informe de ventas del semestre")  # todas las letras están en la fuente
    assert layout.substituted == () and layout.missing == ""
    assert {font[0] for font in page.get_fonts()} == fonts_before  # no se ha añadido ninguna fuente
    new = item_with(page, "semestre")
    assert new.text == "Informe de ventas del semestre" and new.styles[0].font == item.styles[0].font
    assert new.lines[0].x == pytest.approx(item.lines[0].x, abs=0.01) and new.lines[0].y == pytest.approx(item.lines[0].y, abs=0.01)
    assert marks(page, without=new) == others  # lo demás, ni una letra movida
    assert "trimestre" not in reopen(doc)[0].get_text()  # quitado de verdad, no tapado
    assert layout.rect.x0 == pytest.approx(new.rect.x0, abs=0.5) and layout.rect.x1 == pytest.approx(new.rect.x1, abs=0.5)


def test_replace_text_leaves_the_unchanged_start_of_the_line_in_place():
    doc = html_page('<p style="font-family:serif;font-size:14px">Informe de ventas del trimestre</p>')
    page = doc[0]
    item = ce.text_items(page)[0]
    ce.replace_text(page, item, "Informe de ventas del mes")
    new = ce.text_items(page)[0]
    kept = len("Informe de ventas del ")
    old_x = [g.x for g in item.lines[0].glyphs][:kept]
    assert [g.x for g in new.lines[0].glyphs][:kept] == pytest.approx(old_x, abs=0.01)


def test_replace_text_falls_back_to_a_similar_font_when_a_letter_is_missing():
    doc = subset_page("Total pagado")
    page = doc[0]
    item = ce.text_items(page)[0]
    ce.replace_text(page, item, "Total dado")  # con las letras que tiene: su fuente
    same = ce.text_items(page)[0]
    assert same.text == "Total dado" and same.font_xrefs == item.font_xrefs
    layout = ce.replace_text(page, same, "Total pagado: 1.250 €")  # ni «:» ni cifras ni € en el subconjunto
    assert layout.substituted == ("Inter Regular",) and layout.missing == ""
    new = ce.text_items(page)[0]
    assert new.text == "Total pagado: 1.250 €" and new.font_xrefs != item.font_xrefs
    assert len(new.styles) == 1 and "Inter" in new.styles[0].font  # la Inter entera, toda la línea igual
    assert new.lines[0].y == pytest.approx(item.lines[0].y, abs=0.01) and new.style.size == item.style.size
    again = reopen(doc)
    assert again[0].get_text().strip() == "Total pagado: 1.250 €"
    pixmap = again[0].get_pixmap(clip=new.rect, dpi=100, colorspace=pymupdf.csGRAY)
    columns = [min(pixmap.samples[x + y * pixmap.stride] for y in range(pixmap.height)) for x in range(pixmap.width)]
    assert sum(1 for value in columns[len(columns) // 2:] if value < 128) > 20  # lo nuevo se ve: no son huecos


def test_replace_text_reflows_a_paragraph_inside_its_width():
    doc = html_page(f'<p style="font-family:serif;font-size:12px">{PARAGRAPH}</p>', rect=(50, 50, 330, 500))
    page = doc[0]
    item = ce.text_items(page)[0]
    assert ce.reflows(page, item)
    text, attrs = ce.editing_text(page, item)
    assert "\n" not in text and text == PARAGRAPH  # las líneas, unidas: es un párrafo
    lines = len(item.lines)
    layout = ce.replace_text(page, item, text.replace("ventas", "ventas netas de la empresa en todos sus mercados"))
    new = ce.text_items(page)[0]
    assert len(new.lines) == lines + 1 == len(layout.lines)  # ha crecido hacia abajo
    assert new.rect.x1 <= item.rect.x1 + 1.0 and new.rect.y1 > item.rect.y1 + 5
    assert new.lines[0].text == item.lines[0].text  # la primera línea no cambia: ni se toca
    assert [g.x for g in new.lines[0].glyphs] == pytest.approx([g.x for g in item.lines[0].glyphs], abs=0.01)
    assert new.leading == pytest.approx(item.leading, abs=0.05)
    assert " ".join(line.text.strip() for line in new.lines) == text.replace(
        "ventas", "ventas netas de la empresa en todos sus mercados")


def test_replace_text_keeps_justified_lines_full():
    doc = html_page(f'<p style="font-family:serif;font-size:12px;text-align:justify">{PARAGRAPH}</p>',
                    rect=(50, 50, 330, 500))
    page = doc[0]
    item = ce.text_items(page)[0]
    assert item.align == "justify"
    text, _attrs = ce.editing_text(page, item)
    ce.replace_text(page, item, text.replace("informe", "documento de resultados"))
    new = ce.text_items(page)[0]
    right = item.rect.x1
    assert all(line.x + line.width == pytest.approx(right, abs=1.0) for line in new.lines[:-1])
    assert new.lines[-1].x + new.lines[-1].width < right - 5


def test_replace_text_with_line_breaks_and_empty_text():
    doc = plain_page(("Una sola línea",))
    page = doc[0]
    item = ce.text_items(page)[0]
    layout = ce.replace_text(page, item, "Primera\nSegunda")
    assert len(layout.lines) == 2 and layout.lines[1].y - layout.lines[0].y == pytest.approx(1.2 * 12, abs=0.1)
    assert [i.text for i in ce.text_items(page)] == ["Primera\nSegunda"]
    ce.replace_text(page, ce.text_items(page)[0], "   ")  # vacío: se borra
    assert ce.text_items(page) == [] and reopen(doc)[0].get_text().strip() == ""


def test_spread_attrs_keeps_styles_around_an_edit():
    old, attrs = "ab CD ef", (0, 0, 0, 1, 1, 0, 0, 0)
    assert ce.spread_attrs(old, attrs, "ab CxD ef") == (0, 0, 0, 1, 1, 1, 0, 0, 0)
    assert ce.spread_attrs(old, attrs, "ab D ef") == (0, 0, 0, 1, 0, 0, 0)
    assert ce.spread_attrs(old, attrs, "Zab CD ef")[0] == 0 and ce.spread_attrs("", (), "nuevo") == (0,) * 5


def test_editing_text_keeps_hard_breaks_between_short_lines():
    doc = plain_page(("Corta", "Otra línea bastante más larga"), step=14.4)
    page = doc[0]
    item = ce.text_items(page)[0]
    assert len(item.lines) == 2
    assert ce.editing_text(page, item)[0] == "Corta\nOtra línea bastante más larga"  # cabía más: es un salto


def test_layout_gives_caret_stops_for_every_letter():
    doc = html_page('<p style="font-family:serif;font-size:14px">office fin</p>')  # con ligaduras si las hay
    page = doc[0]
    item = ce.text_items(page)[0]
    layout = ce.layout_text(page, item)
    line = layout.lines[0]
    assert len(line.stops) == len(item.text) + 1 and line.stops == sorted(line.stops)
    assert layout.caret(0)[0] == pytest.approx(item.rect.x0, abs=0.01) and layout.caret(len(item.text))[0] == pytest.approx(item.rect.x1, abs=0.6)
    middle = (line.stops[3] + line.stops[4]) / 2
    assert layout.position_at(middle - 0.1, line.y) == 3 and layout.position_at(middle + 0.1, line.y) == 4
    assert layout.position_at(-50, line.y) == 0 and layout.position_at(5000, line.y - 500) == len(item.text)
    assert layout.line_at(2) == 0


# ======================================================================
# Mover, borrar y cambiar el estilo
# ======================================================================
def test_move_text_moves_only_that_text_and_keeps_every_glyph():
    doc = html_page('<p style="font-family:serif;font-size:14px">Título <b>movido</b></p><p>Texto que se queda</p>')
    page = doc[0]
    item = item_with(page, "Título")
    others = marks(page, without=item)
    rect = ce.move_text(page, item, 40, 120)
    moved = item_with(page, "Título")
    assert moved.rect.x0 == pytest.approx(item.rect.x0 + 40, abs=0.05) and moved.rect.y0 == pytest.approx(item.rect.y0 + 120, abs=0.05)
    assert rect.x0 == pytest.approx(moved.rect.x0, abs=0.5)
    assert [(g.text, g.gid) for g in moved.lines[0].glyphs] == [(g.text, g.gid) for g in item.lines[0].glyphs]
    assert [g.x - 40 for g in moved.lines[0].glyphs] == pytest.approx([g.x for g in item.lines[0].glyphs], abs=0.01)
    assert moved.styles == item.styles and marks(page, without=moved) == others


def test_delete_text_removes_it_from_the_file():
    doc = plain_page(("Dato confidencial", "Se queda"))
    page = doc[0]
    ce.delete_text(page, item_with(page, "confidencial"))
    assert [item.text for item in ce.text_items(page)] == ["Se queda"]
    assert b"confidencial" not in doc.tobytes(garbage=3, deflate=False)
    assert reopen(doc)[0].get_text().strip() == "Se queda"


def test_restyle_text_changes_size_colour_and_weight():
    doc = html_page('<p style="font-family:serif;font-size:16px">Texto <b>mezclado</b></p>')
    page = doc[0]
    item = ce.text_items(page)[0]
    ce.restyle_text(page, item, size=24, color=(0, 0, 1))
    bigger = ce.text_items(page)[0]
    assert bigger.text == item.text and bigger.style.size == pytest.approx(24, abs=0.01)
    assert all(style.color == (0, 0, 1) for style in bigger.styles)
    assert bigger.lines[0].y == pytest.approx(item.lines[0].y, abs=0.01) and bigger.rect.x0 == pytest.approx(item.rect.x0, abs=0.05)
    assert bigger.rect.width == pytest.approx(item.rect.width * 1.5, rel=0.03)
    assert [style.bold for style in bigger.styles] == [style.bold for style in item.styles]  # cada tramo, el suyo
    ce.restyle_text(page, bigger, bold=True)
    bold = ce.text_items(page)[0]
    assert all(style.bold for style in bold.styles) and bold.text == item.text


def test_restyle_uses_the_bold_font_of_the_document_when_it_has_one():
    doc = html_page('<p style="font-family:sans-serif;font-size:14px">mar <b>amar rama</b></p>')
    page = doc[0]
    item = ce.text_items(page)[0]
    bold_font = next(style.font for style in item.styles if style.bold)
    ce.restyle_text(page, item, bold=True)  # «mar» se puede escribir con la negrita que ya hay
    new = ce.text_items(page)[0]
    assert {style.font for style in new.styles} == {bold_font}


def test_restyled_scales_every_style_from_the_main_one():
    doc = html_page('<p style="font-family:serif;font-size:16px">Texto normal <span style="font-size:8px">mini</span></p>')
    item = ce.text_items(doc[0])[0]
    styles = ce.restyled(item, size=24)
    main = item.style.size
    assert sorted(round(style.size / base.size, 3) for style, base in zip(styles, item.styles)) == [round(24 / main, 3)] * 2
    assert ce.restyle(item.styles[0], size=1e6).size == ce.MAX_SIZE and ce.restyle(item.styles[0]) is item.styles[0]


def test_text_on_a_rotated_page_is_edited_where_it_is_seen():
    doc = rotated_page(270)
    page = doc[0]
    item = item_with(page, "girado")
    others = marks(page, without=item)
    ce.replace_text(page, item, "Texto cambiado")
    new = item_with(page, "cambiado")
    assert new.lines[0].x == pytest.approx(item.lines[0].x, abs=0.01) and new.lines[0].y == pytest.approx(item.lines[0].y, abs=0.01)
    assert marks(page, without=new) == others
    ce.move_text(page, new, 10, 20)
    assert item_with(page, "cambiado").rect.x0 == pytest.approx(new.rect.x0 + 10, abs=0.05)


def test_text_on_a_page_with_shifted_boxes_and_a_flipped_matrix():
    doc = pymupdf.open()
    page = doc.new_page(width=400, height=400)
    page.insert_text((60, 100), "Con la caja movida", fontsize=12)
    doc.xref_set_key(page.xref, "MediaBox", "[-50 -30 350 370]")
    doc.xref_set_key(page.xref, "CropBox", "[-20 -10 300 300]")
    cs.write(page, b"1 0 0 -1 0 340 cm 1 0 0 -1 0 340 cm\n" + cs.read(page))  # dos vueltas: se ve igual, sin q/Q
    doc = reopen(doc)
    page = doc[0]
    item = ce.text_items(page)[0]
    before = page.get_pixmap(dpi=100)
    ce.replace_text(page, item)
    assert differing(page.get_pixmap(dpi=100), before) == 0
    ce.replace_text(page, ce.text_items(page)[0], "Con la caja cambiada")
    new = ce.text_items(page)[0]
    assert new.text == "Con la caja cambiada" and new.lines[0].y == pytest.approx(item.lines[0].y, abs=0.01)


def test_editing_keeps_links_and_pending_redactions_of_the_page():
    doc = plain_page(("Visita la web del proyecto", "Texto pendiente de censurar"))
    page = doc[0]
    target = item_with(page, "Visita")
    page.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(target.rect), "uri": "https://example.org/"})
    page.add_redact_annot(item_with(page, "pendiente").rect)
    doc = reopen(doc)
    page = doc[0]
    ce.replace_text(page, item_with(page, "Visita"), "Visita la página del proyecto")
    assert [link["uri"] for link in page.get_links()] == ["https://example.org/"]  # MuPDF lo habría borrado
    assert [annot.type[1] for annot in page.annots()] == ["Redact"]  # y esta la habría aplicado
    assert "pendiente de censurar" in page.get_text()
    again = reopen(doc)
    assert [link["uri"] for link in again[0].get_links()] == ["https://example.org/"]


def test_editing_a_text_under_a_link_keeps_every_link_of_the_page():
    doc = plain_page(("Visita la web del proyecto", "Otra línea con su enlace"))
    page = doc[0]
    uris = ["https://example.org/uno", "https://example.org/dos"]
    for start, uri in zip(("Visita", "Otra"), uris):
        page.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(item_with(page, start).rect), "uri": uri})
    doc = reopen(doc)
    # Con dos enlaces, la lista que PyMuPDF guarda de ellos se desfasa tras la censura: no hay que preguntarle.
    ce.replace_text(doc[0], item_with(doc[0], "Visita"), "Visita la página")
    assert sorted(link["uri"] for link in doc[0].get_links()) == sorted(uris)
    ce.move_text(doc[0], item_with(doc[0], "Otra"), 0, 40)
    ce.delete_text(doc[0], item_with(doc[0], "Visita"))
    assert sorted(link["uri"] for link in reopen(doc)[0].get_links()) == sorted(uris)
    preview = ce.TextPreview(doc[0], item_with(doc[0], "Otra"))  # abrirlo para escribir tampoco falla
    preview.close()


def test_paragraph_with_first_line_indent_keeps_it_when_the_size_changes():
    font, size, width, indent = pymupdf.Font("helv"), 12.0, 300.0, 24.0
    lines, current = [], ""
    for word in PARAGRAPH.split():  # repartido como lo haría cualquier programa: hasta que no cabe otra palabra
        longer = f"{current} {word}".strip()
        if current and font.text_length(longer, size) > width - (indent if not lines else 0.0):
            lines.append(current)
            current = word
        else:
            current = longer
    lines.append(current)
    doc = pymupdf.open()
    page = doc.new_page()
    for number, text in enumerate(lines):
        page.insert_text((72 + (indent if number == 0 else 0), 100 + 14.4 * number), text, fontsize=size)
    doc = reopen(doc)
    item = ce.text_items(doc[0])[0]
    assert len(item.lines) == len(lines) >= 3 and item.indent == pytest.approx(indent, abs=0.1)
    assert ce.reflows(doc[0], item) and ce.editing_text(doc[0], item)[0] == PARAGRAPH
    layout = ce.restyle_text(doc[0], item, size=18)
    assert len(layout.lines) > len(lines)
    assert layout.lines[0].x - layout.lines[1].x == pytest.approx(indent * 1.5, abs=0.1)  # la sangría crece con la letra
    right = item.left + item.width
    assert all(line.x + line.width <= right + 1.0 for line in layout.lines)  # y la primera línea no se sale


def test_editing_a_page_does_not_touch_its_copy():
    doc = shared_copy(plain_page(("Página original", "Segunda línea")))
    assert doc[0].get_contents() == doc[1].get_contents() and doc[0].xref != doc[1].xref
    ce.replace_text(doc[0], item_with(doc[0], "original"), "Página cambiada")
    assert "Página cambiada" in doc[0].get_text() and "Página original" in doc[1].get_text()
    ce.delete_text(doc[1], item_with(doc[1], "Segunda"))
    assert "Segunda" in doc[0].get_text() and "Segunda" not in doc[1].get_text()


def test_text_inside_a_form_xobject_is_edited_only_on_this_page():
    source = pymupdf.open()
    source.new_page(width=300, height=100).insert_text((20, 50), "Dentro del formulario", fontsize=14)
    doc = pymupdf.open()
    for _ in range(2):
        doc.new_page().show_pdf_page(pymupdf.Rect(50, 100, 350, 200), source, 0)
    doc = reopen(doc)
    ce.replace_text(doc[0], ce.text_items(doc[0])[0], "Fuera del formulario")
    assert doc[0].get_text().strip() == "Fuera del formulario" and doc[1].get_text().strip() == "Dentro del formulario"


def test_encrypted_document_can_be_edited(tmp_path):
    path = tmp_path / "cifrado.pdf"
    plain_page(("Texto cifrado",)).save(path, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="clave", owner_pw="dueña")
    doc = pymupdf.open(path)
    assert doc.authenticate("clave")
    ce.replace_text(doc[0], ce.text_items(doc[0])[0], "Texto descifrado")
    again = pymupdf.open("pdf", doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_KEEP))
    assert again.authenticate("clave") and again[0].get_text().strip() == "Texto descifrado"


def test_stale_and_non_editable_items_are_refused():
    doc = plain_page(("Texto de la página",))
    page = doc[0]
    page.insert_text((300, 300), "Girado", fontsize=12, rotate=90)
    item = item_with(page, "Texto")
    rotated = item_with(page, "Girado")
    ce.replace_text(page, item, "Otro texto")
    with pytest.raises(ContentEditError) as stale:
        ce.replace_text(page, item, "Tarde")
    assert stale.value.params["reason"] == "stale"
    with pytest.raises(ContentEditError) as fixed:
        ce.move_text(page, rotated, 5, 5)
    assert fixed.value.params["reason"] == "rotated"
    assert "Otro texto" in page.get_text() and "Girado" in page.get_text()
    ce.delete_text(page, rotated)  # borrar sí se puede
    assert "Girado" not in page.get_text()


def test_text_preview_shows_the_result_without_touching_the_document():
    doc = html_page('<p style="font-family:serif;font-size:14px">Informe de ventas</p><p>Debajo</p>')
    page = doc[0]
    item = item_with(page, "Informe")
    contents, objects = cs.read(page), doc.xref_length()
    preview = ce.TextPreview(page, item)
    try:
        assert preview.text == "Informe de ventas" and len(preview.attrs) == len(preview.text)
        clip = pymupdf.Rect(item.rect) + (-5, -5, 120, 5)
        empty = preview.pixmap(None, clip, 2.0)
        same = preview.pixmap(preview.layout(), clip, 2.0)
        longer = preview.pixmap(preview.layout("Informe de ventas netas"), clip, 2.0)
        real = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), clip=clip)
        assert differing(same, real) == 0  # sin cambios, lo que hay
        assert differing(empty, real) > 50 and differing(longer, real) > 20
        assert differing(preview.pixmap(None, clip, 2.0), empty) == 0  # cada vista parte de la página sin el texto
        layout = preview.layout("Informe de ventas netas", styles=ce.restyled(preview.item, preview.styles, size=20))
        assert layout.rect.width > item.rect.width * 1.5
        expected = preview.layout("Informe de ventas netas").rect
    finally:
        preview.close()
    assert (cs.read(page), doc.xref_length()) == (contents, objects)  # el documento de verdad, intacto
    done = ce.replace_text(page, item, "Informe de ventas netas")
    assert done.rect.x1 == pytest.approx(expected.x1, abs=0.01)  # y queda como se veía


# ======================================================================
# Imágenes
# ======================================================================
def image_page(alpha: int | None = None, clip: bool = False) -> pymupdf.Document:
    """Una página con texto, un logotipo puesto dos veces y una foto (recortada, con `clip`)."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 60), "Texto sobre las imágenes", fontsize=12)
    logo = image_bytes((229, 72, 77), (40, 40), alpha)
    xref = page.insert_image(pymupdf.Rect(72, 100, 152, 180), stream=logo)
    page.insert_image(pymupdf.Rect(300, 100, 340, 140), xref=xref)
    page.insert_image(pymupdf.Rect(72, 300, 272, 450), stream=image_bytes((40, 90, 160), (40, 30)))
    if clip:
        data, ops, found = ci._load(page)
        begin, end = cs.group_of(ops, found[2])
        to_pdf = ~page.transformation_matrix
        area = pymupdf.Rect(72, 300, 172, 450) * to_pdf  # solo se ve la mitad izquierda
        head = "q %s %s %s %s re W n\n" % tuple(cs.number(v) for v in (area.x0, area.y0, area.width, area.height))
        cs.write(page, cs.splice(data, [(ops[begin].start, ops[begin].start, head.encode()), (ops[end].end, ops[end].end, b"\nQ")]))
    return reopen(doc)


def test_image_items_lists_every_time_an_image_is_painted():
    doc = image_page()
    items = ci.image_items(doc[0])
    assert [tuple(round(v) for v in item.rect) for item in items] == [(72, 100, 152, 180), (300, 100, 340, 140), (72, 300, 272, 450)]
    assert items[0].xref == items[1].xref != items[2].xref and [item.index for item in items] == [0, 1, 2]
    assert (items[2].width, items[2].height) == (40, 30) and all(item.editable for item in items)
    assert ci.image_item_at(items, (310, 110)) is items[1] and ci.image_item_at(items, (500, 600)) is None


def test_move_and_resize_image_change_only_that_one_and_keep_its_quality():
    doc = image_page()
    page = doc[0]
    items = ci.image_items(page)
    text = page.get_text()
    stream_before = doc.xref_stream_raw(items[0].xref)
    rect = ci.move_image(page, items[0], 100, 50)
    assert tuple(round(v) for v in rect) == (172, 150, 252, 230)
    after = ci.image_items(page)
    assert tuple(round(v) for v in after[1].rect) == (300, 100, 340, 140)  # la otra vez que sale, en su sitio
    assert after[0].xref == items[0].xref and doc.xref_stream_raw(items[0].xref) == stream_before  # sin recodificar
    rect = ci.resize_image(page, after[2], pymupdf.Rect(100, 500, 200, 575))
    assert tuple(round(v) for v in rect) == (100, 500, 200, 575) and page.get_text() == text
    pixmap = reopen(doc)[0].get_pixmap()
    assert pixmap.pixel(210, 190)[:3] == (229, 72, 77) and pixmap.pixel(110, 140)[:3] == (255, 255, 255)
    assert pixmap.pixel(150, 540)[:3] == (40, 90, 160) and pixmap.pixel(170, 380)[:3] == (255, 255, 255)


def test_moving_an_image_many_times_does_not_nest_the_content():
    doc = image_page()
    page = doc[0]
    for _ in range(12):
        ci.move_image(page, ci.image_items(page)[0], 3, 2)
    assert tuple(round(v) for v in ci.image_items(page)[0].rect) == (108, 124, 188, 204)
    assert max(op.depth for op in cs.tokens(cs.read(page))) <= 2


def test_a_clipped_image_moves_with_its_clip():
    doc = image_page(clip=True)
    page = doc[0]
    photo = ci.image_items(page)[2]
    before = page.get_pixmap()
    assert before.pixel(120, 380)[:3] == (40, 90, 160) and before.pixel(220, 380)[:3] == (255, 255, 255)  # recortada
    ci.move_image(page, photo, 200, 100)
    after = reopen(doc)[0].get_pixmap()
    assert after.pixel(320, 480)[:3] == (40, 90, 160)  # la mitad que se veía, en el sitio nuevo
    assert after.pixel(420, 480)[:3] == (255, 255, 255) and after.pixel(120, 380)[:3] == (255, 255, 255)


def test_rotate_image_turns_it_on_its_centre():
    doc = image_page()
    page = doc[0]
    photo = ci.image_items(page)[2]  # 200 × 150 con centro en (172, 375)
    rect = ci.rotate_image(page, photo)
    assert tuple(round(v) for v in rect) == (97, 275, 247, 475)
    back = ci.rotate_image(page, ci.image_items(page)[2], clockwise=False)
    assert tuple(round(v) for v in back) == (72, 300, 272, 450)


def test_delete_image_removes_one_use_and_frees_the_last():
    doc = image_page()
    page = doc[0]
    items = ci.image_items(page)
    logo, photo = items[0].xref, items[2].xref
    ci.delete_image(page, items[0])
    left = ci.image_items(page)
    assert [tuple(round(v) for v in item.rect) for item in left] == [(300, 100, 340, 140), (72, 300, 272, 450)]
    assert logo in [entry[0] for entry in page.get_images()]  # aún se usa
    ci.delete_image(page, left[1])
    assert photo not in [entry[0] for entry in page.get_images()]
    saved = reopen(doc)
    assert len(saved[0].get_images()) == 1 and "Texto sobre las imágenes" in saved[0].get_text()
    assert saved[0].get_pixmap().pixel(170, 380)[:3] == (255, 255, 255)


def test_replace_image_fits_the_new_one_and_leaves_other_uses(tmp_path):
    new = tmp_path / "nueva.png"
    new.write_bytes(image_bytes((48, 164, 108), (20, 40)))  # el doble de alta que de ancha
    doc = image_page()
    page = doc[0]
    items = ci.image_items(page)
    rect = ci.replace_image(page, items[0], str(new))
    assert tuple(round(v) for v in rect) == (92, 100, 132, 180)  # centrada en el hueco de 80 × 80, sin deformar
    after = ci.image_items(page)
    assert after[0].xref != items[0].xref and after[1].xref == items[1].xref  # el otro logotipo sigue igual
    pixmap = reopen(doc)[0].get_pixmap()
    assert pixmap.pixel(112, 140)[:3] == (48, 164, 108) and pixmap.pixel(320, 120)[:3] == (229, 72, 77)
    assert pixmap.pixel(76, 140)[:3] == (255, 255, 255)
    with pytest.raises(ImageReadError):
        ci.replace_image(page, after[0], str(tmp_path / "no-existe.png"))
    bad = tmp_path / "rota.png"
    bad.write_bytes(b"esto no es una imagen")
    with pytest.raises(ImageReadError):
        ci.replace_image(page, after[0], str(bad))


def test_image_with_transparency_keeps_it_when_moved_and_extracted(tmp_path):
    doc = image_page(alpha=128)
    page = doc[0]
    item = ci.image_items(page)[0]
    assert item.alpha and ci.image_extension(page, item) == "png"
    ci.move_image(page, item, 0, 30)
    item = ci.image_items(page)[0]
    saved = pymupdf.Pixmap(ci.extract_image(page, item, str(tmp_path / "logo.png")))
    assert saved.alpha and saved.pixel(5, 5)[3] == 128 and (saved.width, saved.height) == (40, 40)
    pixel = reopen(doc)[0].get_pixmap().pixel(110, 170)[:3]  # guardar renumera los objetos del documento...
    assert pixel[0] > 200 and 110 < pixel[1] < 220  # el rojo, a medias con el blanco del papel
    flat = pymupdf.Pixmap(ci.extract_image(page, item, str(tmp_path / "logo.jpg")))  # ...y se sigue encontrando
    assert not flat.alpha and flat.pixel(5, 5)[0] > 200 and flat.pixel(5, 5)[1] > 110  # sobre blanco


def test_extract_image_writes_the_original_jpeg(tmp_path):
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 32, 32), False)
    pixmap.set_rect(pixmap.irect, (40, 90, 160))
    jpeg = pixmap.tobytes("jpeg")
    doc = pymupdf.open()
    doc.new_page().insert_image(pymupdf.Rect(50, 50, 150, 150), stream=jpeg)
    doc = reopen(doc)
    item = ci.image_items(doc[0])[0]
    assert ci.image_extension(doc[0], item) == "jpg"
    assert open(ci.extract_image(doc[0], item, str(tmp_path / "foto.jpg")), "rb").read() == jpeg  # tal cual, sin recodificar
    assert pymupdf.Pixmap(ci.extract_image(doc[0], item, str(tmp_path / "foto.png"))).pixel(3, 3)[2] > 140


def test_images_on_a_rotated_page_and_stale_items():
    doc = image_page()
    doc[0].set_rotation(90)
    doc = reopen(doc)
    page = doc[0]
    items = ci.image_items(page)
    shown = sorted(tuple(round(v) for v in pymupdf.Rect(info["bbox"]) * page.rotation_matrix) for info in page.get_image_info())
    assert sorted(tuple(round(v) for v in item.rect) for item in items) == shown  # donde se ven
    rect = ci.move_image(page, items[2], -20, 30)
    assert tuple(round(v) for v in rect) == tuple(round(v) for v in pymupdf.Rect(items[2].rect) + (-20, 30, -20, 30))
    with pytest.raises(ContentEditError) as stale:
        ci.move_image(page, items[2], 5, 5)  # ya no está donde decía
    assert stale.value.params["reason"] == "stale"
    with pytest.raises(ContentEditError):
        ci.resize_image(page, ci.image_items(page)[0], pymupdf.Rect(0, 0, 1, 1))


def test_find_image_own_resources_and_matrix_text():
    from dataclasses import replace

    doc = shared_copy(image_page())
    page = doc[0]
    item = ci.image_items(page)[2]
    assert ci.find_image(page, item) == item
    with pytest.raises(ContentEditError):
        ci.find_image(page, replace(item, rect=pymupdf.Rect(0, 0, 5, 5)))
    shared = doc.xref_get_key(page.xref, "Resources")
    cs.own_resources(page)
    assert doc.xref_get_key(page.xref, "Resources") != shared  # ya son solo suyos
    assert doc.xref_get_key(doc[1].xref, "Resources") == shared and len(ci.image_items(doc[0])) == 3
    assert cs.matrix_text(pymupdf.Matrix(2, 0, 0, 0.5, 10, -3.25)) == "2 0 0 0.5 10 -3.25"


def test_images_inside_a_form_are_listed_but_not_editable():
    source = pymupdf.open()
    source.new_page(width=200, height=200).insert_image(pymupdf.Rect(20, 20, 120, 120), stream=image_bytes())
    doc = pymupdf.open()
    doc.new_page().show_pdf_page(pymupdf.Rect(100, 100, 300, 300), source, 0)
    doc = reopen(doc)
    items = ci.image_items(doc[0])
    assert len(items) == 1 and (items[0].editable, items[0].reason) == (False, "form")
    assert tuple(round(v) for v in items[0].rect) == (120, 132, 220, 208)  # 4:3 dentro de 100 × 100
    with pytest.raises(ContentEditError):
        ci.delete_image(doc[0], items[0])


def test_image_editing_does_not_touch_a_page_sharing_its_content():
    doc = shared_copy(image_page())
    ci.delete_image(doc[0], ci.image_items(doc[0])[2])
    assert len(ci.image_items(doc[0])) == 2 and len(ci.image_items(doc[1])) == 3
    assert reopen(doc)[1].get_pixmap().pixel(170, 380)[:3] == (40, 90, 160)
