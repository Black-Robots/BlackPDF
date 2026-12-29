"""Apertura y guardado de documentos, comunes a todas las herramientas."""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar, Union

import pymupdf

from .errors import (
    BlackPdfError,
    FileOpenError,
    IncrementalSaveError,
    NotPdfError,
    PasswordRequiredError,
    WrongPasswordError,
    WriteError,
)
from .files import atomic_write
from .markdown import MARKDOWN_EXTENSIONS, markdown_to_pdf

PdfSource = Union[str, os.PathLike, bytes, pymupdf.Document]
"""Ruta a un archivo, contenido en memoria o documento ya abierto."""
T = TypeVar("T")

PDF_EXTENSIONS = (".pdf",)
CONVERTIBLE_EXTENSIONS = (
    ".xps", ".oxps", ".epub", ".cbz", ".fb2", ".mobi", ".md", ".markdown",
    ".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff",
    ".pnm", ".pgm", ".ppm", ".pbm", ".jxr", ".psd",
)  # WebP no: MuPDF no lo lee
OPENABLE_EXTENSIONS = PDF_EXTENSIONS + CONVERTIBLE_EXTENSIONS

pymupdf.TOOLS.mupdf_display_errors(False)
pymupdf.TOOLS.mupdf_display_warnings(False)


def _filetype_for(path: Path) -> str:
    if is_pdf_file(path):
        return "pdf"
    return path.suffix.lower().lstrip(".") or "pdf"


def is_pdf_file(path: str | os.PathLike) -> bool:
    """Si es un PDF: por la extensión o, si no tiene una conocida, por la cabecera. El gestor de archivos manda a
    BlackPDF cualquier PDF, también uno sin extensión («factura») o con otra («scan.dat»)."""
    suffix = Path(path).suffix.lower()
    if suffix in PDF_EXTENSIONS:
        return True
    if suffix in CONVERTIBLE_EXTENSIONS:
        return False
    try:
        with open(path, "rb") as handle:
            return b"%PDF-" in handle.read(1024)
    except OSError:
        return False


def read_file(path: str | os.PathLike) -> bytes:
    try:
        return Path(path).read_bytes()
    except OSError as exc:
        raise FileOpenError(str(exc), path=str(path)) from exc


def open_pdf(source: PdfSource, password: str | None = None) -> pymupdf.Document:
    """Abre `source` y devuelve siempre un documento PDF nuevo en memoria.

    - Las rutas se leen completas a memoria: el archivo no queda bloqueado
      y se puede sobrescribir al guardar (importante en Windows).
    - Un `pymupdf.Document` se copia, así el original nunca se modifica.
    - Los formatos convertibles (imágenes, XPS, EPUB, Markdown...) se pasan a PDF.
    """
    label = "documento"
    if isinstance(source, pymupdf.Document):
        data = source.tobytes() if source.is_pdf else source.convert_to_pdf()
        filetype = "pdf"
    elif isinstance(source, (bytes, bytearray, memoryview)):
        data = bytes(source)
        filetype = "pdf"
    else:
        path = Path(source)
        label = str(path)
        if path.suffix.lower() in MARKDOWN_EXTENSIONS:
            data, filetype = markdown_to_pdf(path), "pdf"
        else:
            data = read_file(path)
            filetype = _filetype_for(path)

    try:
        doc = pymupdf.open(stream=data, filetype=filetype)
    except Exception as exc:
        raise NotPdfError(str(exc), path=label) from exc

    if doc.needs_pass:
        if not password:
            doc.close()
            raise PasswordRequiredError(path=label)
        if not doc.authenticate(password):
            doc.close()
            raise WrongPasswordError(path=label)

    if not doc.is_pdf:
        try:
            converted = doc.convert_to_pdf()
        except Exception as exc:
            raise NotPdfError(str(exc), path=label) from exc
        finally:
            doc.close()
        doc = pymupdf.open(stream=converted, filetype="pdf")

    try:
        count = _checked_page_count(doc)
    except Exception as exc:
        doc.close()
        raise NotPdfError(str(exc), path=label) from exc
    if count == 0:
        doc.close()
        raise NotPdfError("sin páginas", path=label)
    _defuse(doc)
    if password:
        keep_protection(doc, password)
    return doc


_TREE_DEPTH = 32
_TREE_NODES = 20000
_PAGE_TREE_NODES = 5_000_000
_REBUILT = "_blackpdf_rebuilt"


def was_repaired(doc: pymupdf.Document) -> bool:
    """Si hubo que recomponer el archivo al abrirlo (lo hiciera MuPDF o `open_pdf`): puede que falten partes."""
    return bool(doc.is_repaired or getattr(doc, _REBUILT, False))


def _checked_page_count(doc: pymupdf.Document) -> int:
    """Páginas del documento, tras comprobar que su árbol de páginas dice la verdad (y arreglarlo si no).

    MuPDF se fía de los /Count: si dicen 9 y hay 2, o si una rama vuelve a un nodo anterior, da un número de
    páginas que luego no puede cargar («Invalid number of pages», «cycle in page tree»). Otros lectores recorren
    el árbol y abren las que hay; aquí se rehacen los /Count y se quitan las ramas que no llevan a ninguna página.
    """
    try:
        claimed = doc.page_count
    except Exception:
        claimed = -1
    count = _walk_page_tree(doc, repair=False)
    if count < 0 or count != claimed:
        count = _walk_page_tree(doc, repair=True)
        setattr(doc, _REBUILT, True)
        if count != doc.page_count:
            raise ValueError("el árbol de páginas no se puede recomponer")
    if count:
        doc.load_page(0)
    return count


def _walk_page_tree(doc: pymupdf.Document, repair: bool) -> int:
    """Cuenta las páginas recorriendo el árbol. Sin `repair` devuelve -1 en cuanto algo no cuadra (un /Count que
    no es la suma de lo que cuelga, un hijo que no es un diccionario o que ya salió antes); con `repair` lo corrige."""
    from pymupdf import mupdf

    pdf = pymupdf._as_pdf_document(doc)
    root = mupdf.pdf_dict_gets(mupdf.pdf_dict_gets(mupdf.pdf_trailer(pdf), "Root"), "Pages")
    if not mupdf.pdf_is_dict(root):
        return 0
    turn = mupdf.pdf_dict_gets(root, "Rotate")
    if not mupdf.pdf_is_null(turn) and mupdf.pdf_to_int(turn) % 90:
        # El giro también se hereda desde la raíz: mismo arreglo que en cada nodo (ver más abajo).
        mupdf.pdf_dict_puts(root, "Rotate", mupdf.pdf_new_int((mupdf.pdf_to_int(turn) + 45) // 90 * 90 % 360))
    seen = {mupdf.pdf_to_num(root)}
    budget = _PAGE_TREE_NODES
    frames = [[root, mupdf.pdf_dict_gets(root, "Kids"), 0, 0]]  # nodo, sus /Kids, hijo siguiente, páginas contadas
    result = 0
    while frames:
        frame = frames[-1]
        node, kids, position, total = frame
        if position < mupdf.pdf_array_len(kids):
            kid = mupdf.pdf_array_get(kids, position)
            number = mupdf.pdf_to_num(kid)
            budget -= 1
            if not mupdf.pdf_is_dict(kid) or (number and number in seen) or budget < 0:
                if not repair:
                    return -1
                mupdf.pdf_array_delete(kids, position)
                continue
            if number:
                seen.add(number)
            frame[2] += 1
            turn = mupdf.pdf_dict_gets(kid, "Rotate")
            if not mupdf.pdf_is_null(turn) and mupdf.pdf_to_int(turn) % 90:
                # Un giro que no es múltiplo de 90 (45, 100...): MuPDF lo pinta redondeado al más cercano, pero
                # PyMuPDF dice que la página no está girada, y todo lo que se le pone encima (anotaciones,
                # recortes, marcas de búsqueda) caía en otro sitio. Se deja escrito el giro que de verdad se ve.
                mupdf.pdf_dict_puts(kid, "Rotate", mupdf.pdf_new_int((mupdf.pdf_to_int(turn) + 45) // 90 * 90 % 360))
            below = mupdf.pdf_dict_gets(kid, "Kids")
            if mupdf.pdf_is_array(below):
                frames.append([kid, below, 0, 0])
            elif mupdf.pdf_to_name(mupdf.pdf_dict_gets(kid, "Type")) == "Pages":
                pass  # una rama vacía (sin /Kids): no es una página y MuPDF tampoco la cuenta
            else:
                frame[3] += 1
                unit = mupdf.pdf_dict_gets(kid, "UserUnit")
                if not mupdf.pdf_is_null(unit) and mupdf.pdf_to_real(unit) <= 0:
                    # «/UserUnit 0» deja la página sin tamaño (0 × 0): no se puede pintar ni medir. Sin él vale 1.
                    mupdf.pdf_dict_dels(kid, "UserUnit")
            continue
        frames.pop()
        if mupdf.pdf_to_int(mupdf.pdf_dict_gets(node, "Count")) != total:
            if not repair:
                return -1
            mupdf.pdf_dict_puts(node, "Count", mupdf.pdf_new_int(total))
        if frames:
            frames[-1][3] += total
        else:
            result = total
    return result


def _defuse(doc: pymupdf.Document) -> None:
    """Quita del catálogo lo que hace caerse o colgarse a MuPDF al añadir o quitar páginas.

    - /PageLabels cuyo árbol se muerde la cola (un /Kids que vuelve a un antepasado) o no se acaba nunca: MuPDF lo
      recorre sin mirar ciclos cada vez que se inserta, duplica o borra una página, hasta agotar la pila.
    - /Parent en la raíz del árbol de páginas: sube por él sin fin al contar las páginas de cada rama.
    Ni unas etiquetas así ni ese /Parent valen para nada: el documento se ve igual sin ellos.
    """
    from pymupdf import mupdf

    root = mupdf.pdf_dict_gets(mupdf.pdf_trailer(pymupdf._as_pdf_document(doc)), "Root")
    budget = [_TREE_NODES]

    def sound(node, path: frozenset[int], depth: int) -> bool:
        if not mupdf.pdf_is_dict(node):
            return True
        number = mupdf.pdf_to_num(node)
        budget[0] -= 1
        if depth > _TREE_DEPTH or budget[0] < 0 or (number and number in path):
            return False
        kids = mupdf.pdf_dict_gets(node, "Kids")
        below = path | {number} if number else path
        return all(sound(mupdf.pdf_array_get(kids, i), below, depth + 1) for i in range(mupdf.pdf_array_len(kids)))

    if not sound(mupdf.pdf_dict_gets(root, "PageLabels"), frozenset(), 0):
        mupdf.pdf_dict_dels(root, "PageLabels")
    pages = mupdf.pdf_dict_gets(root, "Pages")
    if mupdf.pdf_is_dict(pages) and not mupdf.pdf_is_null(mupdf.pdf_dict_gets(pages, "Parent")):
        mupdf.pdf_dict_dels(pages, "Parent")


_PASSWORD = "_blackpdf_password"


def keep_protection(doc: pymupdf.Document, source: pymupdf.Document | str) -> None:
    """`save_pdf` guardará `doc` pidiendo la contraseña de apertura indicada o la de `source`.

    `open_pdf` la anota en lo que abre con contraseña: el resultado de una herramienta sigue protegido
    como el original. Vale también la copia ya descifrada del documento abierto, que llega con la suya.
    Los documentos nuevos hechos a partir de otro la heredan con `keep_protection(nuevo, original)`.
    """
    password = source if isinstance(source, str) else getattr(source, _PASSWORD, None)
    if password:
        setattr(doc, _PASSWORD, password)


def kept_protection(doc: pymupdf.Document) -> dict:
    """Opciones de guardado (AES-256) con la contraseña que se anotó con `keep_protection`, o vacío."""
    password = getattr(doc, _PASSWORD, None)
    if not password:
        return {}
    if (doc.metadata or {}).get("encryption"):
        # Sigue siendo el archivo cifrado que se abrió: guardarlo con su propio cifrado (KEEP; sin indicarlo, MuPDF
        # lo quita) conserva sus dos contraseñas y sus permisos. Cifrarlo con la que se tecleó dejaría fuera la otra.
        return {"encryption": pymupdf.PDF_ENCRYPT_KEEP}
    # Una copia nueva o ya descifrada: solo se conoce la contraseña tecleada, que sirve para abrir y para todo.
    return {"encryption": pymupdf.PDF_ENCRYPT_AES_256, "user_pw": password, "owner_pw": password}


def needs_password(path: str | os.PathLike) -> bool:
    """Indica si el archivo pide contraseña para abrirse."""
    if Path(path).suffix.lower() in MARKDOWN_EXTENSIONS:
        return False
    try:
        with pymupdf.open(stream=read_file(path), filetype=_filetype_for(Path(path))) as doc:
            return bool(doc.needs_pass)
    except BlackPdfError:
        raise
    except Exception as exc:
        raise NotPdfError(str(exc), path=str(path)) from exc


DEEP_STACK_BYTES = 128 * 1024 * 1024
_stack_lock = threading.Lock()


def with_deep_stack(function: Callable[[], T]) -> T:
    """Ejecuta `function()` en un hilo con mucha pila y espera a que termine.

    Al guardar quitando lo que sobra (`garbage`), MuPDF recorre los objetos de forma recursiva: una cadena larga
    (los marcadores de un mismo nivel van enlazados uno tras otro: 15 000 bastan) agota la pila del hilo principal
    —1 MB en Windows, 8 MB en Linux— y el programa se cierra a medio guardar. MuPDF sigue usándose desde un solo
    hilo a la vez: quien llama se queda esperando. Si no se puede crear el hilo, se ejecuta aquí mismo.
    """
    outcome: list = []

    def run() -> None:
        try:
            outcome.append((True, function()))
        except BaseException as exc:  # se vuelve a lanzar en el hilo que llamó
            outcome.append((False, exc))

    with _stack_lock:
        try:
            previous = threading.stack_size(DEEP_STACK_BYTES)
        except (ValueError, RuntimeError):
            return function()
        try:
            thread = threading.Thread(target=run, name="blackpdf-guardar")
            thread.start()
        except (RuntimeError, MemoryError):
            return function()
        finally:
            threading.stack_size(previous)
    thread.join()
    done, value = outcome[0]
    if not done:
        raise value
    return value


INTERACTIVE_DEDUP_OBJECTS = 5000
"""Juntar los objetos repetidos (`garbage=3`) compara cada uno con todos: medido, 0,2 s con 3.000 objetos, 0,7 s
con 6.000, 1,6 s con 9.000 (frente a 0,13 s sin ello) y más de 20 s con 40.000. Las herramientas lo hacen igual
(van aparte, con su barra de progreso); «Guardar» solo hasta aquí: por encima el archivo sale en torno a un 10 %
mayor y «Comprimir» lo recupera."""


def interactive_garbage(doc: pymupdf.Document) -> int:
    """Nivel de `garbage` para guardar desde la ventana sin dejarla parada con un documento enorme."""
    return 3 if doc.xref_length() <= INTERACTIVE_DEDUP_OBJECTS else 2


def save_pdf(doc: pymupdf.Document, path: str | os.PathLike, **options) -> Path:
    """Guarda `doc` en `path` de forma atómica y con compresión razonable.

    Si se abrió con contraseña, el resultado la sigue pidiendo, salvo que `options` diga otro cifrado.
    """
    settings = {"garbage": 3, "deflate": True}
    if "encryption" not in options:
        settings.update(kept_protection(doc))
    settings.update(options)
    try:
        return atomic_write(path, lambda tmp: with_deep_stack(lambda: doc.save(tmp, **settings)))
    except BlackPdfError:
        raise
    except Exception as exc:
        raise WriteError(str(exc), path=str(path)) from exc


_BUFFER_UP_TO = 48 * 1024 * 1024
_LARGE_OBJECT = 64 * 1024


def snapshot(doc: pymupdf.Document, keep_encryption: bool = False, size_hint: int = 0) -> bytes:
    """Copia completa del documento para deshacer/rehacer: lo mismo que `doc.tobytes()`, pero deprisa.

    `tobytes()` escribe en un `io.BytesIO`, con una llamada a Python por cada trozo: en un PDF de miles de
    objetos (3.000 páginas, o 5.000 anotaciones) eso eran 130-250 ms en cada edición. Aquí MuPDF escribe en un
    búfer suyo, con las mismas opciones (sin limpiar ni comprimir: los objetos conservan su número).
    `keep_encryption` conserva el cifrado del documento (sus dos contraseñas y permisos). `size_hint` es lo que
    ocupó la copia anterior, si se sabe.

    Un documento grande hecho de pocos objetos enormes (un libro escaneado de cientos de MB) se copia con
    `tobytes()`: ahí los trozos son pocos y el búfer supondría copiarlo todo una vez más.
    """
    options = {"encryption": pymupdf.PDF_ENCRYPT_KEEP} if keep_encryption else {}
    if doc.is_closed or doc.is_encrypted or not doc.is_pdf or doc.page_count < 1:
        return doc.tobytes(**options)  # los casos raros (y sus errores), como siempre
    try:
        data = _write_to_buffer(doc, keep_encryption, size_hint)
    except Exception:
        data = None  # otra versión de PyMuPDF sin estas funciones internas: el camino de siempre
    return data if data is not None else doc.tobytes(**options)


def _write_to_buffer(doc: pymupdf.Document, keep_encryption: bool, size_hint: int) -> bytes | None:
    """El documento escrito por MuPDF en un búfer suyo, o None si conviene más `tobytes()`."""
    from pymupdf import mupdf

    pdf = pymupdf._as_pdf_document(doc)
    size = max(int(size_hint), int(getattr(pdf.m_internal, "file_size", 0) or 0))
    if size > _BUFFER_UP_TO and size / max(1, doc.xref_length()) > _LARGE_OBJECT:
        return None
    # Las mismas opciones que pone `Document.save` para `tobytes()` sin argumentos.
    options = mupdf.PdfWriteOptions()
    options.do_incremental = 0
    options.do_ascii = 0
    options.do_compress = 0
    options.do_compress_images = 0
    options.do_compress_fonts = 0
    options.do_decompress = 0
    options.do_garbage = 0
    options.do_pretty = 0
    options.do_linear = 0
    options.do_clean = 0
    options.do_sanitize = 0
    options.dont_regenerate_id = 0
    options.do_appearance = 0
    options.do_encrypt = pymupdf.PDF_ENCRYPT_KEEP if keep_encryption else pymupdf.PDF_ENCRYPT_NONE
    options.permissions = 4095
    options.reproducible = False
    options.do_preserve_metadata = 1
    options.do_use_objstms = 0
    options.compression_effort = 0
    pdf.m_internal.resynth_required = 0
    pymupdf.JM_embedded_clean(pdf)
    pymupdf.JM_ensure_identity(pdf)
    buffer = mupdf.fz_new_buffer(size + 65536)
    output = mupdf.FzOutput(buffer)
    try:
        mupdf.pdf_write_document(pdf, output, options)
    finally:
        output.fz_close_output()
    return bytes(mupdf.fz_buffer_extract_copy(buffer))


def _same_object(doc: pymupdf.Document, xref: int, text: str, stream: bytes | None) -> bool:
    try:
        if doc.xref_object(xref, compressed=True) != text:
            return False
        if stream is None:
            return not doc.xref_is_stream(xref)
        return doc.xref_is_stream(xref) and doc.xref_stream_raw(xref) == stream
    except Exception:
        return False  # libre en el original o recién reservado


def incremental_update(doc: pymupdf.Document, base: bytes, password: str | None = None) -> bytes:
    """``base`` intacto más una revisión con lo que ``doc`` ha cambiado respecto a él.

    Es como guardan los programas que respetan las firmas digitales: lo firmado queda
    byte a byte igual y los cambios se añaden al final. ``doc`` debe venir de ``base``
    (abierto desde él, aunque haya pasado por deshacer/rehacer): los objetos conservan
    su número y basta con copiar los que difieren. Se hace sobre un documento nuevo
    porque MuPDF no admite dos guardados incrementales con el mismo objeto.
    """
    from pymupdf import mupdf

    if not base.startswith(b"%PDF-"):
        # Con algo delante de la cabecera, las posiciones del original cuentan desde «%PDF-» y las de la revisión
        # desde el principio del archivo: MuPDF lo abre sin reparar, pero lo que escribe sale con la tabla rota.
        raise IncrementalSaveError("hay datos antes de la cabecera")
    target = pymupdf.open(stream=base, filetype="pdf")
    try:
        if target.needs_pass and not target.authenticate(password or ""):
            raise WrongPasswordError()
        if target.is_repaired:
            raise IncrementalSaveError("el original estaba dañado")
        pdf = pymupdf._as_pdf_document(target)
        count = doc.xref_length()
        while target.xref_length() < count:
            target.get_new_xref()
        for xref in range(1, count):
            try:
                text = doc.xref_object(xref, compressed=True)
            except Exception:
                text = ""
            if not text or text == "null":
                continue  # libre: lo que hubiera en el original queda sin usar
            stream = doc.xref_stream_raw(xref) if doc.xref_is_stream(xref) else None
            if _same_object(target, xref, text, stream):
                continue
            target.update_object(xref, text)
            if stream is not None:
                # Tal cual (ya comprimido): el diccionario copiado indica sus filtros.
                mupdf.pdf_update_stream(pdf, mupdf.pdf_load_object(pdf, xref),
                                        mupdf.fz_new_buffer_from_copied_data(stream), 1)
        for key in ("Root", "Info"):
            value = doc.xref_get_key(-1, key)
            if value[0] == "xref" and value != target.xref_get_key(-1, key):
                target.xref_set_key(-1, key, value[1])
        options = mupdf.PdfWriteOptions()
        options.do_incremental = 1
        buffer = mupdf.fz_new_buffer(len(base) + 65536)
        output = mupdf.FzOutput(buffer)
        try:
            mupdf.pdf_write_document(pdf, output, options)
        except Exception as exc:
            raise IncrementalSaveError(str(exc)) from exc
        finally:
            output.fz_close_output()
        data = bytes(mupdf.fz_buffer_extract_copy(buffer))
    finally:
        target.close()
    if not data.startswith(base):
        raise IncrementalSaveError("la revisión no se añadió al final")
    _check_revision(data, password)
    return data


def _check_revision(data: bytes, password: str | None) -> None:
    """Lo que se va a escribir encima de un archivo firmado se tiene que poder abrir tal cual, sin reparar."""
    try:
        with pymupdf.open(stream=data, filetype="pdf") as written:
            if written.needs_pass:
                written.authenticate(password or "")
            damaged = written.is_repaired or written.page_count < 1
    except Exception as exc:
        raise IncrementalSaveError(str(exc)) from exc
    if damaged:
        raise IncrementalSaveError("la revisión deja el archivo dañado")


def save_incremental(doc: pymupdf.Document, base: bytes, target: str | os.PathLike,
                     password: str | None = None) -> bytes:
    """Escribe en ``target`` el original con los cambios añadidos al final; devuelve el contenido escrito."""
    data = incremental_update(doc, base, password)
    try:
        atomic_write(target, lambda tmp: Path(tmp).write_bytes(data))
    except OSError as exc:
        raise WriteError(str(exc), path=str(target)) from exc
    return data


MAX_RESERVED_OBJECTS = 1_000_000
_REFERENCE = re.compile(r"(\d+) \d+ R")
_OUT_OF_RANGE = "source object number out of range"


def reserve_missing_objects(doc: pymupdf.Document) -> bool:
    """Hace sitio en la tabla de objetos a los números que el PDF nombra y no existen. Devuelve si había alguno.

    Un PDF dañado (o hecho con prisas) puede apuntar a un objeto que no está: «99 0 R» con 20 objetos. MuPDF lo
    lee como nulo en todas partes menos al copiar páginas a otro documento, donde se niega. Con el número
    reservado (vacío), la copia sale igual que se ve.
    """
    from pymupdf import mupdf

    length = doc.xref_length()
    highest = 0
    for xref in range(1, length):
        try:
            text = doc.xref_object(xref, compressed=True)
        except Exception:
            continue  # libre
        for match in _REFERENCE.finditer(text):
            highest = max(highest, int(match.group(1)))
    if highest < length or highest - length >= MAX_RESERVED_OBJECTS:
        return False
    pdf = pymupdf._as_pdf_document(doc)
    while mupdf.pdf_xref_len(pdf) <= highest:
        mupdf.pdf_create_object(pdf)
    return True


def retry_with_missing_objects(target: pymupdf.Document, source: pymupdf.Document, action: Callable[[], T],
                               undo: Callable[[], None] | None = None) -> T:
    """`action()` copia algo de `source` a `target`; si MuPDF se niega porque `source` nombra objetos que no
    existen, se reservan, se deshace lo que quedó a medias (`undo`) y se repite. Cualquier otro fallo sigue su curso."""
    try:
        return action()
    except Exception as exc:
        if _OUT_OF_RANGE not in str(exc) or not reserve_missing_objects(source):
            raise
    # PyMuPDF guarda por cada origen la tabla de lo ya copiado, con el tamaño que tenía: hay que empezarla de nuevo.
    target.Graftmaps.pop(getattr(source, "_graft_id", None), None)
    if undo is not None:
        undo()
    return action()


def insert_pages(target: pymupdf.Document, source: pymupdf.Document, **options) -> None:
    """`target.insert_pdf(source, ...)` que también copia de un PDF con referencias a objetos que no existen."""
    before = target.page_count
    start = options.get("start_at", -1)
    first = before if start < 0 or start > before else start

    def undo() -> None:
        added = target.page_count - before  # las páginas anteriores a la que falló ya estaban dentro
        if added > 0:
            target.delete_pages(list(range(first, first + added)))

    retry_with_missing_objects(target, source, lambda: target.insert_pdf(source, **options), undo)


def drop_broken_page_entries(doc: pymupdf.Document, index: int) -> None:
    """Deja la página sin lo que impide copiarla: entradas de /Annots que no son anotaciones (nulos, textos,
    referencias a objetos que no existen) y un /Contents que no lleva a ningún contenido. Nada de eso se veía."""
    from pymupdf import mupdf

    page = mupdf.pdf_load_object(pymupdf._as_pdf_document(doc), doc.page_xref(index))
    annots = mupdf.pdf_dict_gets(page, "Annots")
    if mupdf.pdf_is_array(annots):
        for position in reversed(range(mupdf.pdf_array_len(annots))):
            if not mupdf.pdf_is_dict(mupdf.pdf_array_get(annots, position)):
                mupdf.pdf_array_delete(annots, position)
    elif mupdf.pdf_is_indirect(annots) or not mupdf.pdf_is_null(annots):
        mupdf.pdf_dict_dels(page, "Annots")
    contents = mupdf.pdf_dict_gets(page, "Contents")
    usable = mupdf.pdf_is_array(contents) or mupdf.pdf_is_stream(contents)
    if not usable and (mupdf.pdf_is_indirect(contents) or not mupdf.pdf_is_null(contents)):
        mupdf.pdf_dict_dels(page, "Contents")


def page_copy(doc: pymupdf.Document, index: int) -> pymupdf.Document:
    """Un documento nuevo con solo esa página (y sus anotaciones), para probar un cambio sin tocar el original."""
    copy = pymupdf.open()
    insert_pages(copy, doc, from_page=index, to_page=index)
    _copy_layer_states(doc, copy)
    return copy


def _copy_layer_states(source: pymupdf.Document, copy: pymupdf.Document) -> None:
    """insert_pdf copia las capas (OCG) de la página pero no el catálogo que dice cuáles se ven: sin él, MuPDF
    las pinta todas, también las ocultas. Se copia lo que se ve ahora en el visor."""
    try:
        states = source.get_ocgs()
    except (RuntimeError, ValueError):
        return
    if not states:
        return
    by_object: dict[str, set[bool]] = {}
    by_name: dict[str, set[bool]] = {}
    for xref, item in states.items():
        by_object.setdefault(source.xref_object(xref, compressed=True), set()).add(bool(item.get("on")))
        by_name.setdefault(item.get("name", ""), set()).add(bool(item.get("on")))
    on, off = [], []
    for xref in range(1, copy.xref_length()):
        if copy.xref_get_key(xref, "Type") != ("name", "/OCG"):
            continue
        seen = by_object.get(copy.xref_object(xref, compressed=True)) or by_name.get(copy.xref_get_key(xref, "Name")[1])
        (off if seen == {False} else on).append(xref)
    if on or off:
        refs = " ".join(f"{xref} 0 R" for xref in on + off)
        hidden = " ".join(f"{xref} 0 R" for xref in off)
        copy.xref_set_key(copy.pdf_catalog(), "OCProperties", f"<</OCGs[{refs}]/D<</BaseState/ON/OFF[{hidden}]>>>>")


def restore(data: bytes) -> pymupdf.Document:
    return pymupdf.open(stream=data, filetype="pdf")


def source_stem(source: PdfSource, fallback: str = "documento") -> str:
    if isinstance(source, (str, os.PathLike)):
        return Path(source).stem or fallback
    if isinstance(source, pymupdf.Document) and source.name:
        return Path(source.name).stem or fallback
    return fallback


def source_size(source: PdfSource) -> int:
    if isinstance(source, (bytes, bytearray, memoryview)):
        return len(source)
    if isinstance(source, pymupdf.Document):
        return len(source.tobytes())
    try:
        return Path(source).stat().st_size
    except OSError:
        return 0


@dataclass(frozen=True)
class DocumentInfo:
    page_count: int
    title: str
    author: str
    subject: str
    creator: str
    producer: str
    created: str
    modified: str
    encrypted: bool
    pdf_version: str
    has_forms: bool
    page_size: tuple[float, float]


def document_info(doc: pymupdf.Document) -> DocumentInfo:
    meta = doc.metadata or {}
    first = doc[0].rect if doc.page_count else pymupdf.Rect()
    return DocumentInfo(
        page_count=doc.page_count,
        title=meta.get("title", "") or "",
        author=meta.get("author", "") or "",
        subject=meta.get("subject", "") or "",
        creator=meta.get("creator", "") or "",
        producer=meta.get("producer", "") or "",
        created=format_pdf_date(meta.get("creationDate", "") or ""),
        modified=format_pdf_date(meta.get("modDate", "") or ""),
        encrypted=bool(meta.get("encryption")),
        pdf_version=(meta.get("format", "") or "").replace("PDF ", ""),
        has_forms=bool(doc.is_form_pdf),
        page_size=(first.width, first.height),
    )


def format_pdf_date(value: str) -> str:
    """`D:20240131120000+01'00'` -> `31/01/2024 12:00`."""
    digits = value[2:] if value.startswith("D:") else value
    if len(digits) < 8 or not digits[:8].isdigit():
        return ""
    year, month, day = digits[0:4], digits[4:6], digits[6:8]
    text = f"{day}/{month}/{year}"
    if len(digits) >= 12 and digits[8:12].isdigit():
        text += f" {digits[8:10]}:{digits[10:12]}"
    return text
