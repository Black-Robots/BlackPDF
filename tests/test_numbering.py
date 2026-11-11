"""Encabezado y pie de página y numeración Bates (los números de página están en test_edit_tools.py)."""

import pymupdf
import pytest

from blackpdf.core.errors import EmptyInputError, InvalidOptionError
from blackpdf.core.numbering import (
    BatesOptions,
    HeaderFooterOptions,
    add_bates_numbers,
    add_header_footer,
    apply_bates,
    apply_header_footer,
    bates_code,
    bates_output_name,
    fill_template,
    header_footer_plan,
    preview_bates,
    preview_header_footer,
)

from .conftest import build_pdf, dark_bbox


def _words(page, text):
    """Recuadros (visibles) de las palabras ``text`` de la página."""
    return [pymupdf.Rect(w[:4]) * page.rotation_matrix for w in page.get_text("words") if w[4] == text]


# ---------------------------------------------------------------- encabezado y pie
def test_fill_template_replaces_the_variables_and_keeps_other_braces():
    text = fill_template("{file} · Página {n} de {total} · {date} · {borrador}", 3, 12, "11/11/2026", "Contrato")
    assert text == "Contrato · Página 3 de 12 · 11/11/2026 · {borrador}"
    assert fill_template("{n}{n}", 7, 9) == "77"


def test_header_footer_in_the_six_positions_at_once():
    doc = build_pdf(2, size=(400, 500))
    texts = {"top-left": "AA", "top-center": "BB", "top-right": "CC",
             "bottom-left": "DD", "bottom-center": "EE", "bottom-right": "FF"}
    changed = apply_header_footer(doc, HeaderFooterOptions(texts=texts, margin_x=20, margin_y=20, font_size=12))
    assert changed == [0, 1]
    page = doc[1]
    (aa,), (bb,), (cc,) = _words(page, "AA"), _words(page, "BB"), _words(page, "CC")
    (dd,), (ee,), (ff,) = _words(page, "DD"), _words(page, "EE"), _words(page, "FF")
    assert aa.x0 == pytest.approx(20, abs=1) and cc.x1 == pytest.approx(380, abs=1)
    assert abs((bb.x0 + bb.x1) / 2 - 200) < 2 and abs((ee.x0 + ee.x1) / 2 - 200) < 2
    assert max(aa.y1, bb.y1, cc.y1) < 50, "el encabezado, arriba"
    assert min(dd.y0, ee.y0, ff.y0) > 450, "el pie, abajo"
    assert dd.x0 == pytest.approx(20, abs=1) and ff.x1 == pytest.approx(380, abs=1)


def test_header_footer_variables_on_each_page():
    doc = build_pdf(3)
    options = HeaderFooterOptions(texts={"top-left": "{file}", "top-right": "{date}",
                                         "bottom-center": "Página {n} de {total}"},
                                  date="11 de noviembre de 2026", file_name="Contrato de alquiler")
    apply_header_footer(doc, options)
    text = doc[1].get_text()
    assert "Contrato de alquiler" in text and "11 de noviembre de 2026" in text and "Página 2 de 3" in text


def test_header_footer_plan_counts_the_range_and_parity_only_chooses_where():
    # Páginas 3-10 empezando en 1: la página 3 es la 1 y el total es 8.
    plan = header_footer_plan(list(range(2, 10)), HeaderFooterOptions(texts={"top-left": "x"}))
    assert plan[2] == (1, 8) and plan[9] == (8, 8) and len(plan) == 8
    # Solo las impares (páginas 3, 5, 7, 9): cada una conserva su número dentro del rango.
    odd = header_footer_plan(list(range(2, 10)), HeaderFooterOptions(texts={"top-left": "x"}, parity="odd"))
    assert odd == {2: (1, 8), 4: (3, 8), 6: (5, 8), 8: (7, 8)}
    even = header_footer_plan(list(range(6)), HeaderFooterOptions(texts={"top-left": "x"}, parity="even", start=10))
    assert even == {1: (11, 15), 3: (13, 15), 5: (15, 15)}
    assert header_footer_plan([0], HeaderFooterOptions(texts={"top-left": "x"}, parity="even")) == {}


def test_header_footer_only_on_even_pages_of_a_range():
    doc = build_pdf(6)
    changed = apply_header_footer(doc, HeaderFooterOptions(texts={"bottom-right": "Hoja {n}"}, parity="even"),
                                  [1, 2, 3, 4])
    assert changed == [1, 3]
    assert "Hoja 1" in doc[1].get_text() and "Hoja 3" in doc[3].get_text()
    assert all("Hoja" not in doc[i].get_text() for i in (0, 2, 4, 5))


def test_header_on_a_rotated_page_is_upright_at_the_visible_top():
    doc = pymupdf.open()
    doc.new_page(width=200, height=400).set_rotation(90)
    apply_header_footer(doc, HeaderFooterOptions(texts={"top-center": "ENCABEZADO LARGO"}, font_size=14, margin_y=10))
    x0, y0, x1, y1 = dark_bbox(doc[0])
    assert (x1 - x0) > 3 * (y1 - y0), "derecho, no de lado"
    assert y0 < 30, "arriba de lo que se ve"


def test_header_footer_with_non_latin_file_name():
    doc = build_pdf(1)
    apply_header_footer(doc, HeaderFooterOptions(texts={"top-left": "{file} – {n}"}, file_name="Отчёт"))
    assert "Отчёт – 1" in doc[0].get_text()


def test_header_footer_validation():
    with pytest.raises(EmptyInputError):
        HeaderFooterOptions().validate()
    with pytest.raises(EmptyInputError):
        HeaderFooterOptions(texts={"top-left": "   "}).validate()
    with pytest.raises(InvalidOptionError):
        HeaderFooterOptions(texts={"middle": "x"}).validate()
    with pytest.raises(InvalidOptionError):
        HeaderFooterOptions(texts={"top-left": "x"}, parity="some").validate()
    with pytest.raises(InvalidOptionError):
        HeaderFooterOptions(texts={"top-left": "x"}, margin_x=-1).validate()


def test_live_preview_of_header_footer_matches_the_result():
    doc = build_pdf(4)
    options = HeaderFooterOptions(texts={"top-right": "{n}/{total}"}, parity="odd")
    plan = header_footer_plan(list(range(4)), options)
    assert preview_header_footer(doc, 1, options, plan) is None, "la página 2 es par"
    preview = preview_header_footer(doc, 2, options, plan)
    assert "3/4" in preview[0].get_text()
    assert "/" not in doc[2].get_text(), "el original no cambia"
    apply_header_footer(doc, options)
    assert preview[0].get_text() == doc[2].get_text()


def test_add_header_footer_to_a_file_names_it_after_the_file(make_pdf, tmp_path):
    source = make_pdf(pages=3, name="Informe anual.pdf")
    output = add_header_footer(source, tmp_path / "salida.pdf",
                               HeaderFooterOptions(texts={"top-left": "{file}", "bottom-center": "{n}"}, pages="2-3"))
    with pymupdf.open(output) as doc:
        assert "Informe anual" not in doc[0].get_text()
        assert "Informe anual" in doc[1].get_text() and "2" in doc[2].get_text().split()


# ---------------------------------------------------------------- Bates
def test_bates_code_pads_with_zeros():
    assert bates_code(BatesOptions(prefix="EXP-", digits=6), 1) == "EXP-000001"
    assert bates_code(BatesOptions(prefix="ABC", digits=3, suffix="-C"), 42) == "ABC042-C"
    assert bates_code(BatesOptions(digits=2), 1234) == "1234", "con más cifras de las pedidas, entero"


def test_apply_bates_numbers_every_page_and_returns_the_next_number():
    doc = build_pdf(3, size=(400, 500))
    options = BatesOptions(prefix="EXP-", digits=6, start=41, margin=20, font_size=10)
    assert apply_bates(doc, options) == 44
    for index, code in enumerate(("EXP-000041", "EXP-000042", "EXP-000043")):
        (rect,) = _words(doc[index], code)
        assert rect.x1 == pytest.approx(380, abs=1) and rect.y1 > 470, "abajo a la derecha"


def test_live_preview_of_bates():
    doc = build_pdf(3)
    options = BatesOptions(prefix="DOC", digits=4, position="top-left")
    preview = preview_bates(doc, 2, options)
    assert "DOC0003" in preview[0].get_text() and "DOC" not in doc[2].get_text()
    apply_bates(doc, options)
    assert preview[0].get_text() == doc[2].get_text()


def test_bates_validation():
    for options in (BatesOptions(digits=0), BatesOptions(digits=16), BatesOptions(start=-1),
                    BatesOptions(position="center"), BatesOptions(font_size=0)):
        with pytest.raises(InvalidOptionError):
            options.validate()


def test_bates_on_several_files_continues_the_numbering(make_pdf, tmp_path):
    first, second = make_pdf(pages=2, name="demanda.pdf"), make_pdf(pages=3, name="pruebas.pdf")
    before = first.read_bytes()
    folder = tmp_path / "numerados"
    seen = []
    outputs = add_bates_numbers([first, second], folder, BatesOptions(prefix="EXP-", digits=4, start=7),
                                progress=lambda done, total: seen.append((done, total)))
    assert [p.name for p in outputs] == ["demanda_bates.pdf", "pruebas_bates.pdf"]
    with pymupdf.open(outputs[0]) as doc:
        assert "EXP-0007" in doc[0].get_text() and "EXP-0008" in doc[1].get_text()
    with pymupdf.open(outputs[1]) as doc:
        assert [("EXP-%04d" % n) in doc[i].get_text() for i, n in enumerate((9, 10, 11))] == [True] * 3
    assert first.read_bytes() == before, "el original no se toca"
    assert seen[-1][0] == seen[-1][1]

    # Otra vez en la misma carpeta: nunca se sobrescribe, se añade « (2)».
    again = add_bates_numbers([first], folder, BatesOptions())
    assert again[0].name == "demanda_bates (2).pdf"
    # Y en la carpeta de los originales tampoco se pisan.
    beside = add_bates_numbers([first], first.parent, BatesOptions())
    assert beside[0] != first and first.read_bytes() == before


def test_bates_keeps_the_password_of_protected_files(make_pdf, tmp_path):
    source = make_pdf(pages=1, name="secreto.pdf")
    with pymupdf.open(source) as doc:
        doc.save(tmp_path / "cifrado.pdf", encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="clave", owner_pw="clave")
    (output,) = add_bates_numbers([tmp_path / "cifrado.pdf"], tmp_path, BatesOptions(), passwords={0: "clave"})
    with pymupdf.open(output) as doc:
        assert doc.needs_pass and doc.authenticate("clave")
        assert "000001" in doc[0].get_text()


def test_bates_needs_some_file(tmp_path):
    with pytest.raises(EmptyInputError):
        add_bates_numbers([], tmp_path, BatesOptions())


def test_bates_output_name(tmp_path):
    assert bates_output_name(tmp_path / "Demanda inicial.pdf", 0) == "Demanda inicial_bates.pdf"
    assert bates_output_name(b"%PDF-1.7", 2) == "documento_3_bates.pdf", "del contenido en memoria, por su posición"
    assert bates_output_name("a/b:c?.pdf", 0, "num") == "b_c__num.pdf"
