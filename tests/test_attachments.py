"""Archivos adjuntos: del documento y de anotaciones de página."""

from __future__ import annotations

import pymupdf
import pytest

from blackpdf.core import attachments as att
from blackpdf.core.errors import FileOpenError

STEP = b"ISO-10303-21;\nHEADER;\nENDSEC;\n" * 50


def make_doc() -> pymupdf.Document:
    doc = pymupdf.open()
    doc.new_page()
    page = doc.new_page()
    doc.embfile_add("planos.step", STEP, filename="planos.step", ufilename="planos.step", desc="Modelo 3D")
    page.add_file_annot((100, 120), b"medidas", "medidas.txt", desc="Cotas de la pieza")
    # Guardar y volver a abrir: así se lee igual que un PDF recibido.
    return pymupdf.open("pdf", doc.tobytes())


def test_lists_document_and_page_attachments():
    doc = make_doc()
    items = att.list_attachments(doc)
    assert [(a.kind, a.filename, a.page) for a in items] == [
        (att.KIND_DOCUMENT, "planos.step", None), (att.KIND_PAGE, "medidas.txt", 1)]
    assert items[0].size == len(STEP) and items[0].description == "Modelo 3D"
    assert items[1].description == "Cotas de la pieza" and items[1].rect is not None
    assert att.count_attachments(doc) == 2
    assert att.read_attachment(doc, items[0]) == STEP
    assert att.read_attachment(doc, items[1]) == b"medidas"


def test_save_all_never_overwrites_or_escapes_folder(tmp_path):
    doc = make_doc()
    doc.embfile_add("../../fuera.txt", b"x", filename="../../fuera.txt")
    folder = tmp_path / "adjuntos"
    folder.mkdir()
    (folder / "planos.step").write_bytes(b"ya estaba")
    paths = att.save_all(doc, att.list_attachments(doc), str(folder))
    names = sorted(p.split("/")[-1] for p in paths)
    assert names == ["fuera.txt", "medidas.txt", "planos (2).step"]
    assert (folder / "planos.step").read_bytes() == b"ya estaba"
    assert (folder / "planos (2).step").read_bytes() == STEP
    assert not (tmp_path / "fuera.txt").exists()


def test_safe_filename():
    assert att.safe_filename("../../etc/passwd") == "passwd"
    assert att.safe_filename("C:\\Windows\\a<b>.txt") == "a_b_.txt"
    assert att.safe_filename("CON.txt") == "_CON.txt"
    assert att.safe_filename("") == "adjunto"


def test_add_and_remove_attachments(tmp_path):
    doc = make_doc()
    source = tmp_path / "planos.step"
    source.write_bytes(b"otro")
    name = att.add_attachment(doc, str(source), "Revisión B")
    assert name == "planos (2).step", "no sustituye a un adjunto con el mismo nombre"
    added = [a for a in att.list_attachments(doc) if a.name == name][0]
    assert added.filename == "planos.step" and added.description == "Revisión B"
    assert att.read_attachment(doc, added) == b"otro"
    for item in att.list_attachments(doc):
        att.remove_attachment(doc, item)
    assert att.list_attachments(doc) == []
    with pytest.raises(FileOpenError):
        att.add_attachment(doc, str(tmp_path / "no-existe.step"))


def test_dangerous_types():
    assert att.is_dangerous("factura.pdf.exe") and att.is_dangerous("script.JS")
    assert att.is_dangerous("instalar.bat") and att.is_dangerous("acceso.lnk")
    assert not att.is_dangerous("planos.step") and not att.is_dangerous("datos.xlsx")


def test_names_with_accents_are_readable_and_never_repeated(tmp_path):
    # PyMuPDF 1.28 devuelve «aÃ±o.txt» y solo encuentra el adjunto por ese nombre roto.
    doc = pymupdf.open()
    page = doc.new_page()
    sources = []
    for folder, data in (("c", b"uno"), ("d", b"dos")):
        source = tmp_path / folder / "año.txt"
        source.parent.mkdir()
        source.write_bytes(data)
        sources.append(source)
    first = att.add_attachment(doc, str(sources[0]))
    second = att.add_attachment(doc, str(sources[1]))
    assert first != second, "el segundo «año.txt» no se mezcla con el primero"
    page.add_file_annot((100, 100), b"plano", "diseño.dxf")
    doc = pymupdf.open("pdf", doc.tobytes())
    items = att.list_attachments(doc)
    assert [a.filename for a in items] == ["año.txt", "año.txt", "diseño.dxf"]
    assert [att.read_attachment(doc, a) for a in items] == [b"uno", b"dos", b"plano"]
    paths = att.save_all(doc, items, str(tmp_path / "salida"))
    assert sorted(p.split("/")[-1] for p in paths) == ["año (2).txt", "año.txt", "diseño.dxf"]
    att.remove_attachment(doc, items[0])
    assert [att.read_attachment(doc, a) for a in att.list_attachments(doc)] == [b"dos", b"plano"]


def test_page_attachment_position_is_visible_on_rotated_page():
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    page.set_rotation(90)
    page.add_file_annot(pymupdf.Point(650, 80) * page.derotation_matrix, b"hola", "datos.txt")
    item = att.list_attachments(doc)[0]
    assert pymupdf.Rect(item.rect).contains(pymupdf.Point(641, 88)), "el icono se ve arriba a la derecha"


def test_an_attachment_without_a_file_inside_is_not_listed():
    """Un icono de adjunto sin archivo dentro, o una entrada que no lleva archivo, dejaban sin lista a todos los
    demás («file entry not found», «bad xref»)."""
    doc = pymupdf.open()
    page = doc.new_page()
    empty = page.add_file_annot((50, 50), b"x", "vacio.txt")
    doc.xref_set_key(empty.xref, "FS", "<</Type/Filespec/F(vacio.txt)>>")
    page.add_file_annot((100, 120), b"medidas", "medidas.txt")
    doc.embfile_add("bueno.txt", b"hola", filename="bueno.txt")
    doc.embfile_add("roto.txt", b"adios", filename="roto.txt")
    import re

    head, tail = doc.xref_object(doc.pdf_catalog(), compressed=True).split("(roto.txt)<<", 1)
    tail = re.sub(r"/EF<</F \d+ 0 R>>", "/EF<</F 99999 0 R>>", tail, count=1)  # su archivo: un objeto que no existe
    doc.update_object(doc.pdf_catalog(), head + "(roto.txt)<<" + tail)
    doc = pymupdf.open("pdf", doc.tobytes())
    items = att.list_attachments(doc)
    assert sorted(item.filename for item in items) == ["bueno.txt", "medidas.txt"]
    assert att.count_attachments(doc) == 2


@pytest.mark.parametrize("name", ["factura.exe.", "factura.exe ", "factura.exe .", "factura.bat. ", "factura.exe..",
                                  "factura.exe\u00a0", "factura.cmd . . ", "carpeta/..\\factura.EXE.",
                                  "informe.settingcontent-ms"])
def test_a_program_with_a_disguised_name_is_still_dangerous(name):
    """Con un punto o un espacio detrás, el nombre no «termina» en .exe, pero el archivo se guarda como .exe (esa
    cola la quitan safe_filename y Windows) y abrirlo lo ejecutaría: se juzga el nombre con el que se guardaría."""
    saved = att.safe_filename(name)
    assert saved == saved.strip().strip("."), "ni puntos ni espacios en los extremos"
    assert att.is_dangerous(name) and att.is_dangerous(saved)
    item = att.Attachment(att.KIND_DOCUMENT, "k", name, 10)
    assert item.dangerous and item.extension == "." + saved.rsplit(".", 1)[1].lower()


def test_harmless_names_are_not_blocked():
    for name in ("planos.step", "datos.xlsx", "notas.", "exe", ".exe", "foto.exe.jpg", "informe final .pdf"):
        assert not att.is_dangerous(name), name
