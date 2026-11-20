"""Etiquetas de página."""

from __future__ import annotations

import pymupdf
import pytest

from blackpdf.core import page_labels as pl
from blackpdf.core.errors import InvalidOptionError


def _doc(pages: int = 8) -> pymupdf.Document:
    doc = pymupdf.open()
    for _ in range(pages):
        doc.new_page()
    return doc


def test_styles():
    assert [pl.format_number("r", n) for n in (1, 4, 9, 14, 2026)] == ["i", "iv", "ix", "xiv", "mmxxvi"]
    assert [pl.format_number("A", n) for n in (1, 26, 27, 53)] == ["A", "Z", "AA", "AAA"]
    assert pl.format_number("", 5) == ""


def test_rules_roundtrip_and_match_mupdf():
    doc = _doc()
    rules = [pl.LabelRule(0, "r"), pl.LabelRule(3, "D", "A-", 101), pl.LabelRule(7, "", "Anexo")]
    pl.set_rules(doc, rules)
    doc = pymupdf.open("pdf", doc.tobytes())
    labels = pl.page_labels(doc)
    assert labels == ["i", "ii", "iii", "A-101", "A-102", "A-103", "A-104", "Anexo"]
    assert labels == [doc[i].get_label() for i in range(doc.page_count)], "igual que MuPDF"
    pl.set_rules(doc, [])
    assert pl.page_labels(doc) is None


def test_pages_before_first_rule_keep_numbers():
    assert pl.labels_from_rules([pl.LabelRule(2, "D", "P", 1)], 4) == ["1", "2", "P1", "P2"]


def test_find_page():
    labels = ["i", "ii", "A-101", "A-102"]
    assert pl.find_page(labels, "a-102", 4) == 3
    assert pl.find_page(labels, "2", 4) == 1, "un número sin etiqueta igual es la página física"
    assert pl.find_page(labels, "Z", 4) is None and pl.find_page(None, "9", 4) is None
    assert pl.find_page(None, "²", 4) is None, "isdigit() lo daba por número e int() fallaba"


def test_invalid_rules():
    with pytest.raises(InvalidOptionError):
        pl.set_rules(_doc(), [pl.LabelRule(0), pl.LabelRule(0, "r")])
    with pytest.raises(InvalidOptionError):
        pl.set_rules(_doc(), [pl.LabelRule(20)])


@pytest.mark.parametrize("prefix", ["Apéndice ", "Anexo (B)-", "Ñ-", "x\\y", "a)b", "(", "Глава ", "日本", "A "])
def test_prefixes_with_any_character_roundtrip(prefix):
    doc = _doc(3)
    pl.set_rules(doc, [pl.LabelRule(0, "r"), pl.LabelRule(1, "D", prefix, 1)])
    doc = pymupdf.open("pdf", doc.tobytes())
    assert pl.page_labels(doc) == ["i", prefix + "1", prefix + "2"]


def test_reads_utf16_prefix_written_by_other_programs():
    doc = _doc(2)
    nums = "0<</S/D/P<FEFF0041007000E90020>>>1<</P(Ap\\351ndice )/S/R/St 4>>"
    doc.xref_set_key(doc.pdf_catalog(), "PageLabels", f"<</Kids[<</Nums[{nums}]>>]>>")
    assert pl.page_labels(doc) == ["Apé 1", "Apéndice IV"]


def test_a_label_tree_that_loops_is_read_once():
    """Dos /Kids que vuelven al mismo nodo: con solo el tope de profundidad eran 2^32 visitas (la ventana se
    quedaba parada al abrir el PDF)."""
    doc = _doc(3)
    x = doc.get_new_xref()
    doc.update_object(x, f"<</Nums[0<</S/r>>]/Kids[{x} 0 R {x} 0 R]>>")
    doc.xref_set_key(doc.pdf_catalog(), "PageLabels", f"{x} 0 R")
    assert pl.read_rules(doc) == [pl.LabelRule(0, "r")]
    # Al abrirlo con BlackPDF esas etiquetas se quitan: MuPDF se caía con ellas al insertar o borrar páginas.
    from blackpdf.core.document import open_pdf

    opened = open_pdf(doc.tobytes())
    assert opened.xref_get_key(opened.pdf_catalog(), "PageLabels")[0] == "null" and pl.page_labels(opened) is None


def test_absurd_label_numbers_and_prefixes_stay_short():
    """«/St 2000000000» en romanos eran dos millones de emes por página; en letras, 76 millones de veces la misma."""
    assert pl.format_number("R", 3999) == "MMMCMXCIX" and pl.format_number("a", 27) == "aa"
    assert pl.format_number("R", 2_000_000_000) == "2000000000"
    assert pl.format_number("a", 2_000_000_000) == "2000000000"
    doc = _doc(2)
    doc.xref_set_key(doc.pdf_catalog(), "PageLabels", f"<</Nums[0<</S/A/St 2000000000/P({'x' * 5000})>>]>>")
    labels = pl.page_labels(doc)
    assert labels == ["x" * pl.MAX_PREFIX + "2000000000", "x" * pl.MAX_PREFIX + "2000000001"]
