"""Rellenar formularios: campos con varios widgets."""

import pymupdf

from blackpdf.core.forms import fill_fields, list_fields


def _shared_field_pdf() -> pymupdf.Document:
    """Un campo «nombre» con un widget en cada página (un padre con /Kids), como los de Acrobat."""
    doc = pymupdf.open()
    for _ in range(2):
        page = doc.new_page()
        widget = pymupdf.Widget()
        widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        widget.field_name = "nombre"
        widget.rect = pymupdf.Rect(72, 72, 300, 96)
        widget.field_value = "Ana"
        page.add_widget(widget)
    doc = pymupdf.open("pdf", doc.tobytes())
    kids = [w.xref for page in doc for w in page.widgets()]
    old_fields = doc.xref_get_key(doc.pdf_catalog(), "AcroForm/Fields")[1]
    parent = doc.get_new_xref()
    doc.update_object(parent, f"<</FT/Tx/T(nombre)/V(Ana)/Kids[{kids[0]} 0 R {kids[1]} 0 R]>>")
    for xref in kids:
        for key in ("T", "FT", "V"):
            doc.xref_set_key(xref, key, "null")
        doc.xref_set_key(xref, "Parent", f"{parent} 0 R")
    assert old_fields.count("R") == 2
    doc.xref_set_key(doc.pdf_catalog(), "AcroForm/Fields", f"[{parent} 0 R]")
    return pymupdf.open("pdf", doc.tobytes(garbage=1))


def test_field_on_several_pages_is_listed_once_and_keeps_the_new_value():
    doc = _shared_field_pdf()
    fields = list_fields(doc)
    assert [f.name for f in fields] == ["nombre"], "un campo, aunque tenga un widget en cada página"
    assert len(fields[0].keys) == 2 and fields[0].key == fields[0].keys[0]
    # Lo que envía el diálogo: el valor de cada campo para todos sus widgets.
    fill_fields(doc, {key: "Beatriz" for key in fields[0].keys})
    assert [f.value for f in list_fields(doc)] == ["Beatriz"]
    assert [doc[i].get_text().strip() for i in range(2)] == ["Beatriz", "Beatriz"]

