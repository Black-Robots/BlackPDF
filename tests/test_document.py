import os
import stat

import pymupdf
import pytest

from blackpdf.core.document import (
    document_info,
    format_pdf_date,
    incremental_update,
    needs_password,
    open_pdf,
    restore,
    save_pdf,
    snapshot,
    source_size,
    source_stem,
)
from blackpdf.core.errors import (
    FileOpenError,
    IncrementalSaveError,
    NotPdfError,
    PasswordRequiredError,
    WriteError,
    WrongPasswordError,
)
from blackpdf.core.security import protect_pdf

from .conftest import build_pdf, page_labels


def test_open_from_path_bytes_and_document(make_pdf):
    path = make_pdf(pages=2)
    from_path = open_pdf(path)
    from_bytes = open_pdf(path.read_bytes())
    from_doc = open_pdf(from_path)
    assert from_path.page_count == from_bytes.page_count == from_doc.page_count == 2
    from_doc.delete_page(0)
    assert from_path.page_count == 2, "la copia no debe tocar el original"


def test_open_does_not_lock_file(make_pdf, tmp_path):
    path = make_pdf(pages=1)
    doc = open_pdf(path)
    save_pdf(doc, path)
    assert page_labels(path) == ["P1"]


def test_open_missing_file(tmp_path):
    with pytest.raises(FileOpenError):
        open_pdf(tmp_path / "no-existe.pdf")


def test_open_garbage(tmp_path):
    bad = tmp_path / "malo.pdf"
    bad.write_bytes(b"esto no es un pdf")
    with pytest.raises(NotPdfError):
        open_pdf(bad)


def test_open_image_converts_to_pdf(make_image):
    doc = open_pdf(make_image(fmt="png"))
    assert doc.is_pdf and doc.page_count == 1


def test_password_flow(make_pdf, tmp_path):
    locked = tmp_path / "cifrado.pdf"
    protect_pdf(make_pdf(pages=1), locked, "secreto")
    assert needs_password(locked)
    with pytest.raises(PasswordRequiredError):
        open_pdf(locked)
    with pytest.raises(WrongPasswordError):
        open_pdf(locked, "otra")
    assert open_pdf(locked, "secreto").page_count == 1


def test_incremental_update_appends_only_the_changes():
    import re

    import pymupdf

    base = build_pdf(3).tobytes(garbage=3, deflate=True, use_objstms=1)
    doc = open_pdf(base)
    doc[0].add_text_annot((100, 100), "Nota")
    doc = restore(doc.tobytes())  # deshacer/rehacer reabre el documento: los números de objeto se conservan
    doc[2].add_highlight_annot(pymupdf.Rect(72, 80, 160, 105))
    data = incremental_update(doc, base)
    assert data.startswith(base) and len(re.findall(rb"%%EOF", data)) == 2
    result = pymupdf.open(stream=data, filetype="pdf")
    assert [len(list(page.annots())) for page in result] == [1, 0, 1] and not result.is_repaired
    assert "P2" in result[1].get_text()
    # Sin cambios no se añade nada nuevo que importe: el contenido es el mismo.
    again = pymupdf.open(stream=incremental_update(result, data), filetype="pdf")
    assert [len(list(page.annots())) for page in again] == [1, 0, 1]


def test_incremental_update_keeps_encryption(make_pdf, tmp_path):
    import pymupdf

    locked = tmp_path / "cifrado.pdf"
    protect_pdf(make_pdf(pages=2), locked, "secreto")
    base = locked.read_bytes()
    doc = open_pdf(base, "secreto")
    doc[1].add_text_annot((80, 80), "Confidencial")
    data = incremental_update(doc, base, "secreto")
    assert data.startswith(base)
    result = pymupdf.open(stream=data, filetype="pdf")
    assert result.needs_pass and result.authenticate("secreto")
    assert [len(list(page.annots())) for page in result] == [0, 1]
    assert b"Confidencial" not in data, "lo añadido también va cifrado"


def test_incremental_update_refuses_damaged_original():
    data = build_pdf(1).tobytes()
    damaged = data.replace(b"startxref", b"startxrfe")  # MuPDF tiene que reconstruirlo al abrir
    doc = open_pdf(damaged)
    with pytest.raises(IncrementalSaveError):
        incremental_update(doc, damaged)


def test_incremental_update_refuses_a_file_with_data_before_the_header():
    """Con basura delante de «%PDF-» MuPDF abre el archivo sin repararlo, pero la revisión que añade sale con
    la tabla de objetos rota: no se escribe encima de un PDF firmado algo que haya que reparar."""
    data = b"correo reenviado\r\n" * 20 + build_pdf(2).tobytes(garbage=3)
    assert not pymupdf.open(stream=data, filetype="pdf").is_repaired, "si lo reparase, ya se negaba antes"
    doc = open_pdf(data)
    doc[0].add_text_annot((100, 100), "Nota")
    with pytest.raises(IncrementalSaveError):
        incremental_update(doc, data)


@pytest.mark.skipif(os.name == "nt", reason="permisos POSIX")
def test_save_is_atomic_and_keeps_permissions(make_pdf):
    path = make_pdf(pages=2)
    os.chmod(path, 0o640)
    doc = open_pdf(path)
    doc.delete_page(0)
    save_pdf(doc, path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert page_labels(path) == ["P2"]
    leftovers = [p for p in path.parent.iterdir() if p.name.startswith(".blackpdf-")]
    assert not leftovers


@pytest.mark.skipif(os.name == "nt", reason="enlaces simbólicos")
def test_saving_through_a_symlink_updates_the_real_file(make_pdf, tmp_path):
    real = make_pdf(pages=2)
    link = tmp_path / "enlace.pdf"
    link.symlink_to(real)
    doc = open_pdf(link)
    doc.delete_page(0)
    save_pdf(doc, link)
    assert link.is_symlink(), "el enlace sigue siendo un enlace"
    assert page_labels(real) == ["P2"], "y el archivo real tiene los cambios"


@pytest.mark.skipif(os.name == "nt", reason="el tamaño de la pila se fija con rlimit")
def test_saving_a_long_chain_of_bookmarks_does_not_overflow_the_stack(tmp_path):
    """Al guardar, MuPDF recorre de forma recursiva los marcadores de un mismo nivel (enlazados uno tras otro): con
    20 000 y la pila de 1 MB del hilo principal en Windows, el programa se cerraba a medio guardar."""
    import resource
    import subprocess
    import sys

    output = tmp_path / "marcadores.pdf"
    code = (
        "import sys, pymupdf\n"
        "from blackpdf.core.document import open_pdf, save_pdf\n"
        "doc = pymupdf.open()\n"
        "doc.new_page()\n"
        "doc.set_toc([[1, f'Entrada {i}', 1] for i in range(20000)])\n"
        "save_pdf(open_pdf(doc.tobytes()), sys.argv[1], garbage=1)\n"
    )
    megabyte = 1024 * 1024
    done = subprocess.run([sys.executable, "-c", code, str(output)], capture_output=True, timeout=120,
                          preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_STACK, (megabyte, megabyte)))
    assert done.returncode == 0, done.stderr.decode(errors="replace")[-400:]
    saved = pymupdf.open(output)
    assert len(saved.get_toc()) == 20000 and not saved.is_repaired


def test_deep_stack_returns_the_value_and_raises_in_the_caller():
    from blackpdf.core.document import with_deep_stack

    assert with_deep_stack(lambda: 6 * 7) == 42
    with pytest.raises(ZeroDivisionError):
        with_deep_stack(lambda: 1 / 0)


def test_saving_from_the_window_skips_the_slow_deduplication_in_huge_documents(monkeypatch):
    from blackpdf.core import document

    doc = build_pdf(2)
    assert document.interactive_garbage(doc) == 3
    monkeypatch.setattr(document, "INTERACTIVE_DEDUP_OBJECTS", doc.xref_length() - 1)
    assert document.interactive_garbage(doc) == 2, "comparar cada objeto con todos tarda minutos con 40 000"


def test_a_pdf_without_extension_is_recognised(make_pdf, tmp_path):
    from blackpdf.core.document import is_pdf_file

    real = make_pdf(pages=1)
    bare = tmp_path / "factura"
    bare.write_bytes(real.read_bytes())
    text = tmp_path / "notas"
    text.write_text("hola")
    assert is_pdf_file(bare) and not is_pdf_file(text) and is_pdf_file(real)
    assert open_pdf(bare).page_count == 1


def test_saving_a_protected_pdf_keeps_both_passwords_and_its_permissions(tmp_path):
    original = tmp_path / "c.pdf"
    build_pdf(2).save(original, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="usuario", owner_pw="dueño",
                      permissions=pymupdf.PDF_PERM_PRINT)
    for typed in ("dueño", "usuario"):
        output = tmp_path / f"guardado-{typed}.pdf"
        save_pdf(open_pdf(original, typed), output)
        saved = pymupdf.open(output)
        assert saved.needs_pass and saved.authenticate("usuario") and saved.permissions & pymupdf.PDF_PERM_PRINT
        assert not saved.permissions & pymupdf.PDF_PERM_MODIFY, "con la de usuario, sus restricciones siguen"
        assert pymupdf.open(output).authenticate("dueño"), "y la de propietario sigue abriéndolo"


def test_pickled_write_error_remembers_a_permission_problem():
    import pickle

    try:
        try:
            raise PermissionError(13, "Permission denied")
        except PermissionError as cause:
            raise WriteError("no", path="x.pdf") from cause
    except WriteError as exc:
        error = exc
    assert error.denied and pickle.loads(pickle.dumps(error)).denied
    assert not pickle.loads(pickle.dumps(WriteError("no", path="x.pdf"))).denied


def test_snapshot_roundtrip():
    doc = build_pdf(3)
    data = snapshot(doc)
    copy = restore(data)
    assert page_labels(copy) == ["P1", "P2", "P3"]


def _same_objects(first: bytes, second: bytes) -> bool:
    """Los dos PDF llevan los mismos objetos con los mismos números (todo menos el /ID, que MuPDF renueva al escribir)."""
    one, two = pymupdf.open("pdf", first), pymupdf.open("pdf", second)
    if one.xref_length() != two.xref_length():
        return False

    def content(doc, xref):
        try:
            text = doc.xref_object(xref, compressed=True)
        except Exception:
            return None  # libre
        return text, doc.xref_stream_raw(xref) if doc.xref_is_stream(xref) else None

    if any(content(one, xref) != content(two, xref) for xref in range(1, one.xref_length())):
        return False
    return all(one.xref_get_key(-1, key) == two.xref_get_key(-1, key) for key in ("Root", "Info", "Size"))


def _edited() -> pymupdf.Document:
    """Un documento abierto de un archivo comprimido y con cambios encima, como el del editor."""
    doc = pymupdf.open("pdf", build_pdf(6).tobytes(garbage=3, deflate=True))
    page = doc[1]
    page.add_highlight_annot(pymupdf.Rect(72, 80, 200, 110))
    page.add_text_annot((300, 300), "nota")
    doc[2].set_rotation(90)
    doc.delete_page(4)
    doc.set_metadata({"title": "Título"})
    return doc


def test_snapshot_is_exactly_what_tobytes_writes():
    """La copia para deshacer se escribe por otro camino (más rápido) que `tobytes()`: debe ser lo mismo, con los
    mismos números de objeto (de eso depende guardar un documento firmado añadiendo solo los cambios)."""
    doc = _edited()
    data = snapshot(doc)
    reference = doc.tobytes()
    # El tamaño puede bailar unos bytes: el identificador del archivo (/ID) lleva una mitad al azar en cada
    # escritura, y según qué bytes salgan se escriben con más o menos escapes.
    assert abs(len(data) - len(reference)) <= 64 and _same_objects(data, reference)
    assert page_labels(restore(data)) == ["P1", "P2", "P3", "P4", "P6"]
    assert restore(data)[2].rotation == 90 and len(list(restore(data)[1].annots())) == 2
    assert _same_objects(snapshot(doc, size_hint=len(data)), reference), "con el tamaño de la anterior, igual"
    assert not _same_objects(data, build_pdf(6).tobytes()), "la comparación distingue documentos distintos"


def test_snapshot_keeps_the_encryption_when_asked():
    protected = build_pdf(2).tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="abrir", owner_pw="dueño",
                                     permissions=pymupdf.PDF_PERM_PRINT)
    doc = pymupdf.open("pdf", protected)
    assert doc.authenticate("abrir")
    data = snapshot(doc, keep_encryption=True)
    reference = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_KEEP)
    kept, usual = restore(data), restore(reference)
    assert kept.needs_pass and usual.needs_pass
    # Las dos contraseñas y los permisos, como en la copia que hacía `tobytes()`.
    assert kept.authenticate("abrir") == usual.authenticate("abrir") != 0
    assert kept.permissions == usual.permissions and page_labels(kept) == ["P1", "P2"]
    assert restore(data).authenticate("dueño") == restore(reference).authenticate("dueño") != 0
    assert restore(data).authenticate("otra") == 0
    plain = restore(snapshot(doc))
    assert not plain.needs_pass and page_labels(plain) == ["P1", "P2"]


def test_snapshot_falls_back_to_tobytes(monkeypatch):
    """Si el camino rápido no vale (otra versión de PyMuPDF, o un documento enorme de pocos objetos), el de siempre."""
    from blackpdf.core import document as core_document

    doc = _edited()
    reference = doc.tobytes()

    def broken(*_args):
        raise AttributeError("sin esa función interna")

    monkeypatch.setattr(core_document, "_write_to_buffer", broken)
    assert _same_objects(snapshot(doc), reference)
    monkeypatch.undo()
    # Grande y de objetos enormes: no se escribe en el búfer (sería copiarlo todo una vez más).
    monkeypatch.setattr(core_document, "_BUFFER_UP_TO", 0)
    monkeypatch.setattr(core_document, "_LARGE_OBJECT", 0)
    assert core_document._write_to_buffer(doc, False, len(reference)) is None
    assert _same_objects(snapshot(doc, size_hint=len(reference)), reference)


def test_source_helpers(make_pdf):
    path = make_pdf(pages=1, name="informe anual.pdf")
    assert source_stem(path) == "informe anual"
    assert source_stem(b"x") == "documento"
    assert source_size(path) == path.stat().st_size


def test_document_info():
    doc = build_pdf(2)
    doc.set_metadata({"title": "Prueba", "author": "Ana", "creationDate": "D:20240131120500+01'00'"})
    info = document_info(doc)
    assert info.page_count == 2
    assert info.title == "Prueba" and info.author == "Ana"
    assert info.created == "31/01/2024 12:05"
    assert round(info.page_size[0]) == 595


def test_format_pdf_date():
    assert format_pdf_date("D:20231105") == "05/11/2023"
    assert format_pdf_date("") == ""
    assert format_pdf_date("basura") == ""


@pytest.mark.parametrize("tool", ["compress", "watermark", "numbers", "rotate", "extract", "split", "crop", "resize",
                                  "flatten", "clean"])
def test_tools_keep_the_open_password_of_the_original(make_pdf, tmp_path, tool):
    """El resultado de un PDF que pedía contraseña la sigue pidiendo (la misma), en AES-256."""
    import pymupdf

    from blackpdf.core import compress, forms, geometry, numbering, pages, sanitize, split, watermark

    protected = tmp_path / "protegido.pdf"
    protect_pdf(make_pdf(pages=3), protected, "clave")
    out = tmp_path / "salida.pdf"
    run = {
        "compress": lambda: compress.compress_pdf(protected, out, "high", password="clave"),
        "watermark": lambda: watermark.add_watermark(protected, out, watermark.WatermarkOptions(text="X"),
                                                     password="clave"),
        "numbers": lambda: numbering.add_page_numbers(protected, out, numbering.PageNumberOptions(), password="clave"),
        "rotate": lambda: pages.rotate_pdf(protected, out, 90, password="clave"),
        "extract": lambda: split.extract_pages(protected, "2", out, password="clave"),
        "split": lambda: split.split_every(protected, 5, tmp_path / "partes", password="clave"),
        "crop": lambda: geometry.crop_pdf(protected, out, geometry.Margins.uniform(10), password="clave"),
        "resize": lambda: geometry.resize_pdf(protected, out, "A5", password="clave"),
        "flatten": lambda: forms.flatten_pdf(protected, out, password="clave"),
        "clean": lambda: sanitize.clean_pdf(protected, out, password="clave"),
    }[tool]
    result = run()
    path = result[0] if isinstance(result, list) else getattr(result, "path", result)
    doc = pymupdf.open(path)
    assert doc.needs_pass and doc.authenticate("clave")
    assert "AES" in doc.metadata["encryption"] and "256" in doc.metadata["encryption"]


def test_the_unlocked_copy_of_the_open_document_is_protected_again(make_pdf, tmp_path):
    """El documento abierto en el editor llega descifrado (su contenido actual), con la contraseña aparte."""
    import pymupdf

    from blackpdf.core.pages import rotate_pdf

    out = tmp_path / "salida.pdf"
    rotate_pdf(build_pdf(2).tobytes(), out, 90, password="clave")
    assert pymupdf.open(out).needs_pass
    rotate_pdf(build_pdf(2).tobytes(), out, 90)
    assert not pymupdf.open(out).needs_pass


def test_opens_a_pdf_whose_page_tree_lies_about_its_count():
    """/Count dice 9 y hay 2 páginas: MuPDF no abría ninguna («Invalid number of pages»); se cuentan las que hay."""
    from blackpdf.core.document import was_repaired

    source = build_pdf(2)
    pages_xref = int(source.xref_get_key(source.pdf_catalog(), "Pages")[1].split()[0])
    source.xref_set_key(pages_xref, "Count", "9")
    data = source.tobytes()
    raw = pymupdf.open(stream=data, filetype="pdf")
    with pytest.raises(Exception):  # según el caso, al contar («Invalid number of pages») o al cargar la tercera
        raw.load_page(raw.page_count - 1)
    doc = open_pdf(data)
    assert page_labels(doc) == ["P1", "P2"] and was_repaired(doc)
    assert page_labels(pymupdf.open("pdf", doc.tobytes(garbage=3))) == ["P1", "P2"]
    assert not was_repaired(open_pdf(build_pdf(1).tobytes()))


def test_opens_the_pages_that_are_left_when_the_page_tree_loops():
    source = build_pdf(2)
    pages_xref = int(source.xref_get_key(source.pdf_catalog(), "Pages")[1].split()[0])
    source.xref_set_key(pages_xref, "Kids", f"[{source.page_xref(0)} 0 R {pages_xref} 0 R {source.page_xref(1)} 0 R]")
    source.xref_set_key(pages_xref, "Count", "3")
    doc = open_pdf(source.tobytes())
    assert page_labels(doc) == ["P1", "P2"]


def test_a_pdf_whose_only_page_cannot_be_loaded_is_a_clear_error():
    from blackpdf.core.errors import NotPdfError

    source = build_pdf(1)
    pages_xref = int(source.xref_get_key(source.pdf_catalog(), "Pages")[1].split()[0])
    source.xref_set_key(pages_xref, "Kids", f"[{pages_xref} 0 R]")
    with pytest.raises(NotPdfError):
        open_pdf(source.tobytes())


def test_a_page_with_user_unit_zero_keeps_its_size():
    """«/UserUnit 0» dejaba la página en 0 × 0: el visor dividía por cero a cada repintado y las herramientas
    fallaban («rect must be finite and not empty»). Sin ese valor (como si fuera 1), se ve con su tamaño."""
    source = build_pdf(2)
    source.xref_set_key(source[0].xref, "UserUnit", "0")
    source.xref_set_key(source[1].xref, "UserUnit", "2")
    data = source.tobytes()
    assert pymupdf.open(stream=data, filetype="pdf")[0].rect.is_empty
    doc = open_pdf(data)
    assert (doc[0].rect.width, doc[0].rect.height) == (595, 842)
    assert (doc[1].rect.width, doc[1].rect.height) == (1190, 1684), "un valor válido se respeta"


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="permisos POSIX")
def test_saving_over_a_read_only_file_is_refused(make_pdf):
    """Sustituir un archivo solo necesita permiso en su carpeta: «Guardar» pisaba sin avisar uno protegido contra
    escritura. Ahora es un error de permiso (el aviso propone guardarlo en otro sitio) y el archivo no cambia."""
    path = make_pdf(pages=1)
    os.chmod(path, 0o444)
    before = path.read_bytes()
    try:
        with pytest.raises(WriteError) as error:
            save_pdf(build_pdf(3), path)
        assert error.value.denied and error.value.read_only, "es el archivo, no la carpeta, lo protegido"
        import pickle

        assert pickle.loads(pickle.dumps(error.value)).read_only, "también cuando viene del subproceso de una herramienta"
        from blackpdf.ui.errors import user_message

        assert "protegido contra escritura" in user_message(error.value)[1]
        assert path.read_bytes() == before and stat.S_IMODE(path.stat().st_mode) == 0o444
        assert [p.name for p in path.parent.iterdir() if p.name.startswith(".blackpdf-")] == []
    finally:
        os.chmod(path, 0o644)


def test_an_empty_branch_of_the_page_tree_is_not_a_page():
    """Una rama /Pages sin /Kids no aporta páginas (MuPDF tampoco la cuenta): el documento se abre tal cual, sin
    darlo por dañado ni inventarle una página que luego no se podría cargar."""
    from blackpdf.core.document import was_repaired

    source = build_pdf(2)
    pages_xref = int(source.xref_get_key(source.pdf_catalog(), "Pages")[1].split()[0])
    empty = source.get_new_xref()
    source.update_object(empty, f"<</Type/Pages/Parent {pages_xref} 0 R>>")
    source.xref_set_key(pages_xref, "Kids", f"[{source.page_xref(0)} 0 R {empty} 0 R {source.page_xref(1)} 0 R]")
    doc = open_pdf(source.tobytes())
    assert page_labels(doc) == ["P1", "P2"] and not was_repaired(doc)



def test_an_odd_rotation_inherited_from_the_root_is_read_as_it_is_drawn():
    """El giro raro también puede venir heredado de la raíz del árbol de páginas, no solo de la página."""
    doc = pymupdf.open()
    doc.new_page(width=600, height=800)
    root = doc.xref_get_key(doc.pdf_catalog(), "Pages")[1].split()[0]
    doc.xref_set_key(int(root), "Rotate", "100")
    doc.xref_set_key(doc[0].xref, "Rotate", "null")
    opened = open_pdf(doc.tobytes())
    assert opened[0].rotation == 90 and (opened[0].rect.width, opened[0].rect.height) == (800, 600)


@pytest.mark.parametrize("written, seen", [(45, 90), (100, 90), (135, 180), (30, 0), (315, 0), (225, 270)])
def test_a_rotation_that_is_not_a_right_angle_is_read_as_it_is_drawn(written, seen):
    """/Rotate 45: MuPDF pinta la página girada 90 y PyMuPDF decía 0; lo que se ponía encima caía en otro sitio."""
    from blackpdf.core import annotations

    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    page.insert_text((72, 100), "arriba", fontsize=20)
    doc.xref_set_key(page.xref, "Rotate", str(written))
    opened = open_pdf(doc.tobytes())
    page = opened[0]
    assert page.rotation == seen
    assert (page.rect.width, page.rect.height) == ((800, 600) if seen in (90, 270) else (600, 800))
    # Una marca puesta donde se ve la palabra queda justo sobre ella.
    word = pymupdf.Rect(page.get_text("words")[0][:4]) * page.rotation_matrix
    annotations.add_shape(page, "rect", word.tl, word.br, color=(1, 0, 0))
    marked = annotations.list_annotations(page)[0].rect
    assert tuple(marked) == pytest.approx(tuple(word), abs=2)
    pix = page.get_pixmap()
    assert (pix.width, pix.height) == (round(page.rect.width), round(page.rect.height))
