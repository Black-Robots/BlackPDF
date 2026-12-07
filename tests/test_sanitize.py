"""Limpiar datos ocultos: quita lo elegido y deja lo demás."""

from __future__ import annotations

import pymupdf

from blackpdf.core.sanitize import clean_pdf, inspect


def _dirty(path):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Contenido visible", fontsize=14)
    doc.set_metadata({"title": "Informe", "author": "Diego", "creator": "Programa interno v3"})
    doc.set_xml_metadata('<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
                         '<rdf:Description rdf:about=""/></rdf:RDF></x:xmpmeta>')
    doc.embfile_add("datos.xlsx", b"hoja", filename="datos.xlsx")
    page.add_text_annot((300, 300), "Comentario interno")
    page.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(72, 60, 200, 80), "uri": "https://example.org"})
    # JavaScript al abrir el documento.
    js = doc.get_new_xref()
    doc.update_object(js, "<< /S /JavaScript /JS (app.alert('hola');) >>")
    doc.xref_set_key(doc.pdf_catalog(), "OpenAction", f"{js} 0 R")
    doc.save(path)
    return path


def test_inspect_finds_hidden_data(tmp_path):
    found = inspect(pymupdf.open(_dirty(tmp_path / "sucio.pdf")))
    assert {"title", "author", "creator"} <= set(found.metadata) and found.xmp
    assert found.javascript >= 1 and found.attachments == 1 and found.comments == 1 and found.links == 1


def test_default_clean_keeps_what_is_visible(tmp_path):
    source = _dirty(tmp_path / "sucio.pdf")
    result = clean_pdf(str(source), str(tmp_path / "limpio.pdf"))
    after = result.after
    assert not after.metadata and not after.xmp and after.javascript == 0 and after.attachments == 0
    assert after.comments == 1 and after.links == 1, "por defecto no se tocan comentarios ni enlaces"
    clean = pymupdf.open(result.path)
    assert "Contenido visible" in clean[0].get_text()
    assert b"Diego" not in result.path.read_bytes() and b"app.alert" not in result.path.read_bytes()
    assert pymupdf.open(source).metadata["author"] == "Diego", "el original no se toca"


def test_optional_cleaning(tmp_path):
    source = _dirty(tmp_path / "sucio.pdf")
    result = clean_pdf(str(source), str(tmp_path / "limpio.pdf"),
                       {"comments": True, "links": True, "metadata": False})
    assert result.after.comments == 0 and result.after.links == 0
    assert "author" in result.after.metadata, "lo que no se marca se conserva"


def test_clean_leaves_no_traces_of_attachments_or_scripts(tmp_path):
    """El adjunto de página quedaba como icono de un archivo vacío y el JavaScript de un campo como /JS ()."""
    doc = pymupdf.open(_dirty(tmp_path / "sucio.pdf"))
    page = doc[0]
    page.add_file_annot((400, 400), b"adjunto en la pagina", "anexo.txt")
    widget = pymupdf.Widget()
    widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    widget.field_name = "importe"
    widget.rect = pymupdf.Rect(72, 500, 300, 530)
    widget.script_change = "app.alert('campo');"
    page.add_widget(widget)
    link = doc.get_new_xref()
    doc.update_object(link, "<</Type/Annot/Subtype/Link/Rect[72 600 200 620]/A<</S/JavaScript/JS(app.alert(1))>>>>")
    doc.xref_set_key(page.xref, "Annots", doc.xref_get_key(page.xref, "Annots")[1][:-1] + f" {link} 0 R]")
    source = tmp_path / "muy_sucio.pdf"
    doc.save(source)
    before = inspect(pymupdf.open(source))
    assert before.attachments == 2 and before.javascript >= 3

    result = clean_pdf(source, tmp_path / "limpio.pdf")
    assert result.after.attachments == 0 and result.after.javascript == 0, "el resumen cuadra con lo quitado"
    clean = pymupdf.open(result.path)
    assert [a.type[0] for a in clean[0].annots()] == [pymupdf.PDF_ANNOT_TEXT]
    assert [w.field_name for w in clean[0].widgets()] == ["importe"], "el campo se queda, sin su script"
    for xref in range(1, clean.xref_length()):
        assert "JavaScript" not in clean.xref_object(xref) and "/JS" not in clean.xref_object(xref)


def test_inspect_counts_the_fields_of_a_form_whose_tree_loops():
    """Cargar los campos de un formulario con /Parent en círculo lanza «cycle in resources»: se cuentan sin
    cargarlos (y Limpiar deja de fallar al abrir su panel)."""
    from blackpdf.core.sanitize import inspect

    doc = pymupdf.open()
    doc.new_page()
    a, b, w = doc.get_new_xref(), doc.get_new_xref(), doc.get_new_xref()
    doc.update_object(a, f"<</T(a)/Parent {b} 0 R>>")
    doc.update_object(b, f"<</T(b)/Parent {a} 0 R>>")
    doc.update_object(w, f"<</Type/Annot/Subtype/Widget/Rect[72 600 300 630]/FT/Tx/Parent {a} 0 R>>")
    doc.xref_set_key(doc[0].xref, "Annots", f"[{w} 0 R]")
    doc = pymupdf.open("pdf", doc.tobytes())
    assert inspect(doc).form_fields == 1
