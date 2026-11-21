"""Conversión entre PDF e imágenes."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

import pymupdf

from .document import PdfSource, open_pdf, read_file, save_pdf, source_stem
from .comments import hidden_comments
from .errors import BlackPdfError, EmptyInputError, ImageReadError, ImageTooLargeError, InvalidOptionError, WriteError
from .files import safe_filename, unique_path
from .geometry import PAPER_SIZES
from .progress import ProgressCallback, report
from .ranges import parse_page_selection

IMAGE_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff",
    ".pnm", ".pgm", ".ppm", ".pbm", ".jxr", ".psd",
)  # WebP no: MuPDF no lo lee
OUTPUT_FORMATS = ("png", "jpg")


def _make_folder(folder: Path) -> None:
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise WriteError(str(exc), path=str(folder)) from exc


def _save_image(target: Path, save) -> None:
    """Escribe con ``save()``; si no se puede (sin permiso, sin espacio), es un error de escritura, no del PDF."""
    try:
        save()
    except (OSError, pymupdf.mupdf.FzErrorSystem) as exc:
        raise WriteError(str(exc), path=str(target)) from exc


def pdf_to_images(
    source: PdfSource,
    out_dir: str | os.PathLike,
    *,
    fmt: str = "png",
    dpi: int = 150,
    pages: str = "",
    jpg_quality: int = 90,
    base_name: str | None = None,
    password: str | None = None,
    progress: ProgressCallback | None = None,
) -> list[Path]:
    """Exporta cada página como imagen: `nombre_p001.png`, `nombre_p002.png`..."""
    fmt = fmt.lower().lstrip(".")
    if fmt == "jpeg":
        fmt = "jpg"
    if fmt not in OUTPUT_FORMATS:
        raise InvalidOptionError(f"formato {fmt}", option="format")
    if not 36 <= dpi <= 1200:
        raise InvalidOptionError(f"resolución {dpi}", option="dpi")
    doc = open_pdf(source, password)
    try:
        indices = parse_page_selection(pages, doc.page_count, allow_empty_all=True)
        folder = Path(out_dir)
        _make_folder(folder)
        base = safe_filename(base_name or source_stem(source))
        digits = max(3, len(str(doc.page_count)))
        outputs: list[Path] = []
        for position, index in enumerate(indices):
            report(progress, position, len(indices))
            try:
                page = doc[index]
                with hidden_comments(page):  # los comentarios no se exportan
                    pix = page.get_pixmap(dpi=dpi, alpha=False, annots=True)
            except (pymupdf.mupdf.FzErrorLimit, MemoryError) as exc:
                raise ImageTooLargeError(str(exc), page=index + 1, dpi=dpi) from exc
            target = unique_path(folder / f"{base}_p{index + 1:0{digits}d}.{fmt}")
            if fmt == "jpg":
                _save_image(target, lambda: pix.save(str(target), output="jpg", jpg_quality=int(jpg_quality)))
            else:
                _save_image(target, lambda: pix.save(str(target), output="png"))
            outputs.append(target)
        report(progress, len(indices), len(indices))
        return outputs
    finally:
        doc.close()


def _fit_rect(box: pymupdf.Rect, width: float, height: float) -> pymupdf.Rect:
    """Rectángulo de `width`x`height` escalado para caber centrado en `box`."""
    scale = min(box.width / width, box.height / height)
    w, h = width * scale, height * scale
    x0 = box.x0 + (box.width - w) / 2
    y0 = box.y0 + (box.height - h) / 2
    return pymupdf.Rect(x0, y0, x0 + w, y0 + h)


def images_to_pdf(
    images: Sequence[str | os.PathLike],
    output: str | os.PathLike,
    *,
    page_size: str = "original",
    orientation: str = "auto",
    margin: float = 0.0,
    progress: ProgressCallback | None = None,
) -> Path:
    """Crea un PDF con una página por imagen (o por fotograma en TIFF/GIF).

    page_size: "original" (la página toma el tamaño de la imagen) o una clave
    de `PAPER_SIZES`. orientation: "auto", "portrait" o "landscape".
    margin: margen en puntos alrededor de la imagen.
    """
    if not images:
        raise EmptyInputError("no hay imágenes")
    if page_size != "original" and page_size not in PAPER_SIZES:
        raise InvalidOptionError(f"tamaño {page_size}", option="page_size")
    if orientation not in ("auto", "portrait", "landscape"):
        raise InvalidOptionError(f"orientación {orientation}", option="orientation")
    if margin < 0:
        raise InvalidOptionError("margen negativo", option="margin")

    out = pymupdf.open()
    try:
        for position, image_path in enumerate(images):
            report(progress, position, len(images) + 1)
            data = read_file(image_path)
            suffix = Path(image_path).suffix.lower().lstrip(".") or "png"
            try:
                _add_image_pages(out, data, suffix, page_size, orientation, margin)
            except (RuntimeError, ValueError, pymupdf.mupdf.FzErrorBase) as exc:
                # MuPDF abre la imagen sin leerla: falla al cargar la página o al insertarla.
                raise ImageReadError(str(exc), path=str(image_path)) from exc
        report(progress, len(images), len(images) + 1)
        path = save_pdf(out, output, garbage=3)
        report(progress, len(images) + 1, len(images) + 1)
        return path
    finally:
        out.close()


def _add_image_pages(out: pymupdf.Document, data: bytes, suffix: str, page_size: str, orientation: str,
                     margin: float) -> None:
    img_doc = pymupdf.open(stream=data, filetype=suffix)
    frames_pdf = None
    try:
        frames = img_doc.page_count
        if frames > 1:
            # TIFF/GIF con varios fotogramas: una página por fotograma.
            frames_pdf = pymupdf.open("pdf", img_doc.convert_to_pdf())
        for frame in range(frames):
            img_rect = img_doc[frame].rect
            if img_rect.is_empty:
                raise ValueError("imagen vacía")
            page = _new_page_for(out, img_rect, page_size, orientation, margin)
            box = page.rect + (margin, margin, -margin, -margin)
            if box.is_empty:
                box = page.rect
            target = _fit_rect(box, img_rect.width, img_rect.height)
            if frames_pdf is None:
                page.insert_image(target, stream=data)
            else:
                page.show_pdf_page(target, frames_pdf, frame)
    finally:
        if frames_pdf is not None:
            frames_pdf.close()
        img_doc.close()


def _new_page_for(
    doc: pymupdf.Document,
    img_rect: pymupdf.Rect,
    page_size: str,
    orientation: str,
    margin: float,
) -> pymupdf.Page:
    if page_size == "original":
        return doc.new_page(width=img_rect.width + 2 * margin, height=img_rect.height + 2 * margin)
    width, height = PAPER_SIZES[page_size]
    landscape = orientation == "landscape" or (
        orientation == "auto" and img_rect.width > img_rect.height
    )
    if landscape:
        width, height = max(width, height), min(width, height)
    else:
        width, height = min(width, height), max(width, height)
    return doc.new_page(width=width, height=height)


_KEEP_AS_IS = {"jpeg": "jpg", "jpg": "jpg", "png": "png", "jpx": "jp2", "tiff": "tif", "bmp": "bmp", "gif": "gif"}


def _extract_image(doc: pymupdf.Document, xref: int, smask: int, folder: Path, stem: str) -> Path | None:
    extracted = doc.extract_image(xref)
    if not extracted:
        return None
    ext = _KEEP_AS_IS.get(extracted.get("ext", "").lower())
    if ext and not smask:
        target = unique_path(folder / f"{stem}.{ext}")
        _save_image(target, lambda: target.write_bytes(extracted["image"]))
        return target
    pix = pymupdf.Pixmap(doc, xref)
    if smask:
        try:
            pix = pymupdf.Pixmap(pix, pymupdf.Pixmap(doc, smask))
        except Exception:
            pass  # la máscara no casa con la imagen (otro tamaño, más de un canal): la imagen, sin transparencia
    if pix.colorspace is not None and pix.colorspace.n > 3:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    target = unique_path(folder / f"{stem}.png")
    _save_image(target, lambda: pix.save(str(target), output="png"))
    return target


def extract_images(
    source: PdfSource,
    out_dir: str | os.PathLike,
    *,
    pages: str = "",
    min_size: int = 0,
    base_name: str | None = None,
    password: str | None = None,
    progress: ProgressCallback | None = None,
) -> list[Path]:
    """Guarda las imágenes del PDF con su calidad original, cada una una sola vez.

    Las que tienen transparencia se guardan en PNG con ella; los formatos que pocos
    programas abren (JBIG2, fax) también se pasan a PNG. Con ``min_size`` se omiten
    las imágenes más pequeñas (iconos, viñetas, logotipos diminutos).
    """
    doc = open_pdf(source, password)
    try:
        indices = parse_page_selection(pages, doc.page_count, allow_empty_all=True)
        folder = Path(out_dir)
        _make_folder(folder)
        base = safe_filename(base_name or source_stem(source))
        digits = max(3, len(str(doc.page_count)))
        seen: set[int] = set()
        outputs: list[Path] = []
        for position, index in enumerate(indices):
            report(progress, position, len(indices))
            for number, info in enumerate(doc[index].get_images(full=True), 1):
                xref, smask, width, height = info[0], info[1], info[2], info[3]
                if xref in seen or min(width, height) < min_size:
                    continue
                seen.add(xref)
                stem = f"{base}_p{index + 1:0{digits}d}_{len(outputs) + 1:03d}"
                try:
                    target = _extract_image(doc, xref, smask, folder, stem)
                except BlackPdfError:
                    raise  # no se pudo escribir: eso sí detiene la herramienta
                except Exception:
                    # Una imagen dañada o desmesurada (MuPDF no la puede leer; tampoco se ve en la página): se salta
                    # y se sacan las demás.
                    continue
                if target is not None:
                    outputs.append(target)
        report(progress, len(indices), len(indices))
        return outputs
    finally:
        doc.close()
