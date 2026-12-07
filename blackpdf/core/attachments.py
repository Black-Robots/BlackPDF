"""Archivos adjuntos de un PDF: los del documento y los de anotaciones de página.

Un PDF puede llevar otros archivos dentro (por ejemplo, planos.pdf con el modelo .step):
- adjuntos del documento: la lista de archivos incrustados (EmbeddedFiles);
- adjuntos de página: anotaciones FileAttachment, con un icono en un punto de una página.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import pymupdf

from .errors import FileOpenError, WriteError

KIND_DOCUMENT = "document"
KIND_PAGE = "page"

DANGEROUS_EXTENSIONS = frozenset({
    ".exe", ".com", ".scr", ".pif", ".bat", ".cmd", ".msi", ".msp", ".msix", ".appx", ".dll", ".cpl",
    ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".hta", ".lnk", ".reg", ".jar",
    ".sh", ".bash", ".run", ".bin", ".appimage", ".deb", ".rpm", ".desktop", ".py", ".pyw", ".app",
    ".command", ".url", ".iso", ".img", ".vhd", ".vhdx",
    ".scf", ".inf", ".msc", ".wsc", ".sct", ".chm", ".application", ".gadget", ".jnlp", ".cab", ".diagcab",
    ".settingcontent-ms", ".library-ms", ".search-ms", ".xll", ".ps1xml", ".psc1", ".vb", ".ws",
    ".zsh", ".ksh", ".csh", ".fish", ".pl", ".rb", ".php",
})
"""Programas y scripts: no se abren con doble clic (podrían ejecutar código); solo se guardan."""


@dataclass
class Attachment:
    kind: str
    """KIND_DOCUMENT o KIND_PAGE."""
    name: str
    """Nombre interno (adjunto del documento) o xref de la anotación."""
    filename: str
    size: int
    """Tamaño sin comprimir en bytes (-1 si el PDF no lo indica)."""
    description: str = ""
    page: int | None = None
    xref: int = 0
    rect: tuple[float, float, float, float] | None = None
    """Posición del icono en la página (adjuntos de página)."""

    @property
    def extension(self) -> str:
        """La del nombre con el que se guardaría (ver `is_dangerous`)."""
        return Path(safe_filename(self.filename)).suffix.lower()

    @property
    def dangerous(self) -> bool:
        return is_dangerous(self.filename)


def is_dangerous(filename: str) -> bool:
    """Si es un programa o un script, mirando el nombre con el que acabaría en el disco.

    Un PDF puede llamar al adjunto «factura.exe.» o «factura.bat » (con un punto o un espacio detrás): tal cual no
    termina en .exe, pero se guarda como «factura.exe» —`safe_filename` y el propio Windows quitan esa cola— y al
    abrirlo se ejecutaría.
    """
    return Path(safe_filename(filename)).suffix.lower() in DANGEROUS_EXTENSIONS


def safe_filename(name: str, fallback: str = "adjunto") -> str:
    """Nombre de archivo sin carpetas ni caracteres no válidos (un PDF podría traer «../../algo»)."""
    name = re.split(r"[\\/]", name or "")[-1]
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name)
    # Ni puntos ni espacios (de ningún tipo) en los extremos: Windows los quita al crear el archivo, y lo que
    # quedase detrás de ellos sería otra extensión.
    while name != (stripped := name.strip().strip(".")):
        name = stripped
    if name.upper().split(".")[0] in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                                       *(f"LPT{i}" for i in range(1, 10))}:
        name = "_" + name
    return name[:200] or fallback


def _readable(text: str) -> str:
    """Nombre tal como es: PyMuPDF 1.28 lee los nombres en UTF-8 como si fueran Latin-1 («aÃ±o.txt»)."""
    try:
        return text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


def _page_attachments(doc: pymupdf.Document) -> list[Attachment]:
    items = []
    for number in range(doc.page_count):
        # Sin cargar la página: la lista de anotaciones dice si hay algún adjunto. Cargarlas todas (3.000 páginas,
        # tras cada edición, para el número del clip) eran 27 ms; así, 4.
        try:
            kinds = [kind for _xref, kind, _name in doc.page_annot_xrefs(number)]
        except Exception:
            kinds = None  # una lista de anotaciones rara: se mira la página, como siempre
        if kinds is not None and pymupdf.PDF_ANNOT_FILE_ATTACHMENT not in kinds:
            continue
        page = doc[number]
        for annot in page.annots(types=[pymupdf.PDF_ANNOT_FILE_ATTACHMENT]):
            try:
                info = annot.file_info
            except Exception:
                continue  # un icono de adjunto sin archivo dentro (PyMuPDF: «file entry not found»): no hay nada que listar
            description = info.get("description") or annot.info.get("content") or ""
            filename = _readable(info.get("filename") or "") or f"adjunto-{annot.xref}"
            rect = annot.rect * page.rotation_matrix
            items.append(Attachment(KIND_PAGE, str(annot.xref), filename, int(info.get("size", -1) or -1),
                                    description, page.number, annot.xref, (rect.x0, rect.y0, rect.x1, rect.y1)))
    return items


def list_attachments(doc: pymupdf.Document) -> list[Attachment]:
    """Adjuntos del documento y de sus páginas, en este orden."""
    items = []
    for name in doc.embfile_names():
        # `name` se guarda tal cual lo da PyMuPDF: es con el que lo encuentra embfile_get.
        try:
            info = doc.embfile_info(name)
        except Exception:
            continue  # la entrada apunta a un objeto que no existe o no lleva archivo: no hay nada que abrir ni guardar
        filename = _readable(info.get("ufilename") or info.get("filename") or name)
        items.append(Attachment(KIND_DOCUMENT, name, filename, int(info.get("size", -1) or -1),
                                info.get("description") or ""))
    return items + _page_attachments(doc)


def count_attachments(doc: pymupdf.Document) -> int:
    """Cuántos adjuntos hay (los mismos que da `list_attachments`: los ilegibles no cuentan)."""
    return len(list_attachments(doc))


def _annotation(doc: pymupdf.Document, attachment: Attachment):
    page = doc[attachment.page]
    for annot in page.annots(types=[pymupdf.PDF_ANNOT_FILE_ATTACHMENT]):
        if annot.xref == attachment.xref:
            return page, annot
    raise FileOpenError("el adjunto ya no está en el documento", path=attachment.filename)


def read_attachment(doc: pymupdf.Document, attachment: Attachment) -> bytes:
    """Contenido del adjunto."""
    try:
        if attachment.kind == KIND_DOCUMENT:
            return doc.embfile_get(attachment.name)
        page, annot = _annotation(doc, attachment)
        return annot.get_file()
    except FileOpenError:
        raise
    except Exception as exc:
        raise FileOpenError(str(exc), path=attachment.filename) from exc


def unique_path(folder: Path, filename: str) -> Path:
    """`folder/filename` sin pisar nada: «plano (2).step» si ya existe."""
    path = folder / filename
    stem, suffix = Path(filename).stem, Path(filename).suffix
    number = 2
    while path.exists():
        path = folder / f"{stem} ({number}){suffix}"
        number += 1
    return path


def save_attachment(doc: pymupdf.Document, attachment: Attachment, path: str) -> str:
    data = read_attachment(doc, attachment)
    try:
        Path(path).write_bytes(data)
    except OSError as exc:
        raise WriteError(str(exc), path=path) from exc
    return str(path)


def save_all(doc: pymupdf.Document, attachments: list[Attachment], folder: str) -> list[str]:
    """Guarda varios adjuntos en una carpeta; nunca sobrescribe ni escribe fuera de ella."""
    target = Path(folder)
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise WriteError(str(exc), path=folder) from exc
    return [save_attachment(doc, item, str(unique_path(target, safe_filename(item.filename))))
            for item in attachments]


def add_attachment(doc: pymupdf.Document, path: str, description: str = "") -> str:
    """Adjunta un archivo al documento. Devuelve su nombre interno (único), el de `Attachment.name`."""
    source = Path(path)
    try:
        data = source.read_bytes()
    except OSError as exc:
        raise FileOpenError(str(exc), path=path) from exc
    existing = {_readable(name) for name in doc.embfile_names()}
    name, number = source.name, 2
    while name in existing:
        name = f"{source.stem} ({number}){source.suffix}"
        number += 1
    doc.embfile_add(name, data, filename=source.name, ufilename=source.name, desc=description or None)
    return next((key for key in doc.embfile_names() if _readable(key) == name), name)


def remove_attachment(doc: pymupdf.Document, attachment: Attachment) -> None:
    if attachment.kind == KIND_DOCUMENT:
        doc.embfile_del(attachment.name)
        return
    from .annotations import remove_annot

    page, annot = _annotation(doc, attachment)
    remove_annot(page, annot)
