"""Vista previa de un archivo: su primera página, pequeña.

Sirve para las tarjetas de recientes de la pantalla de inicio y para que el explorador de archivos enseñe
el contenido del PDF en vez de un icono (`BlackPDF --thumbnail`, que en Windows usa la extensión del
explorador de `native/thumb`). No usa `open_pdf`: aquí no hace falta una copia editable en memoria, solo
mirar la primera página, y cuanto antes.
"""

from __future__ import annotations

import os
import struct
from pathlib import Path

import pymupdf

from . import comments
from .errors import BlackPdfError, FileOpenError, InvalidOptionError, NotPdfError, PasswordRequiredError

MIN_SIZE, MAX_SIZE = 16, 2048
MARKDOWN = (".md", ".markdown")


def first_page(path: str | os.PathLike, size: int = 256) -> pymupdf.Pixmap:
    """La primera página de `path` (PDF, imagen, XPS, EPUB, Markdown...) dentro de un cuadro de `size` píxeles.

    Sin los comentarios privados (no se enseñan fuera del visor). Un documento con contraseña no tiene vista
    previa: PasswordRequiredError. Uno que no se puede leer: NotPdfError o FileOpenError.
    """
    if not MIN_SIZE <= int(size) <= MAX_SIZE:
        raise InvalidOptionError("tamaño de miniatura fuera de rango", option="size")
    source = Path(path)
    if not source.is_file():
        raise FileOpenError("no existe", path=str(source))
    try:
        if source.suffix.lower() in MARKDOWN:
            from .markdown import markdown_to_pdf

            doc = pymupdf.open("pdf", markdown_to_pdf(source))
        else:
            doc = pymupdf.open(str(source))
    except BlackPdfError:
        raise
    except Exception as exc:
        raise NotPdfError(str(exc), path=str(source)) from exc
    try:
        if doc.needs_pass:
            raise PasswordRequiredError(path=str(source))
        try:
            if doc.page_count < 1:
                raise NotPdfError("sin páginas", path=str(source))
            page = doc[0]
            rect = page.rect
            if rect.width <= 0 or rect.height <= 0:
                raise NotPdfError("página sin tamaño", path=str(source))
            scale = int(size) / max(rect.width, rect.height)
            if not doc.is_pdf:
                return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
            with comments.hidden_comments(page):
                return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        except BlackPdfError:
            raise
        except Exception as exc:
            raise NotPdfError(str(exc), path=str(source)) from exc
    finally:
        doc.close()


def bmp_bytes(pix: pymupdf.Pixmap) -> bytes:
    """El pixmap como BMP de 32 bits sin comprimir: Windows lo carga sin más librerías que la suya, y es la
    profundidad que el Explorador exige a quien le da una miniatura («a DIB section and 32 bits per pixel»).
    El cuarto byte de cada punto va a 255 (opaco)."""
    if pix.n != 3 or pix.alpha:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)  # gris, CMYK o con transparencia: a RGB
    width, height, stride = pix.width, pix.height, pix.stride
    samples = pix.samples
    opaque = b"\xff" * width
    rows = []
    for y in range(height - 1, -1, -1):  # de abajo arriba, y en orden azul-verde-rojo
        line = samples[y * stride:y * stride + width * 3]
        row = bytearray(width * 4)
        row[0::4], row[1::4], row[2::4], row[3::4] = line[2::3], line[1::3], line[0::3], opaque
        rows.append(bytes(row))
    data = b"".join(rows)
    header = struct.pack("<2sIHHI", b"BM", 54 + len(data), 0, 0, 54)
    info = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 32, 0, len(data), 2835, 2835, 0, 0)
    return header + info + data


def save_thumbnail(path: str | os.PathLike, output: str | os.PathLike, size: int = 256) -> tuple[int, int]:
    """Escribe la vista previa de `path` en `output`: BMP si acaba en «.bmp», PNG si no. Devuelve su tamaño."""
    pix = first_page(path, size)
    target = Path(output)
    data = bmp_bytes(pix) if target.suffix.lower() == ".bmp" else pix.tobytes("png")
    draft = target.with_name(target.name + ".tmp")
    draft.write_bytes(data)
    os.replace(draft, target)  # nunca queda una imagen a medias para quien la espera
    return pix.width, pix.height


def save_many(jobs: list[tuple[str, str]], size: int = 256, progress=None) -> list[str]:
    """Varias vistas previas de una vez (las de recientes), cada una en su salida. Devuelve las salidas que se
    han podido hacer; una que falla (con contraseña, dañada, borrada) se salta sin parar las demás."""
    done = []
    for number, (path, output) in enumerate(jobs, start=1):
        try:
            save_thumbnail(path, output, size)
            done.append(output)
        except (BlackPdfError, OSError):
            pass
        if progress is not None:
            progress(number, len(jobs))
    return done


def main(arguments: list[str]) -> int:
    """`BlackPDF --thumbnail ENTRADA SALIDA [TAMAÑO]`: 0 si se ha escrito la vista previa, 1 si no se puede."""
    if len(arguments) < 2:
        return 2
    try:
        size = int(arguments[2]) if len(arguments) > 2 else 256
        save_thumbnail(arguments[0], arguments[1], max(MIN_SIZE, min(size, MAX_SIZE)))
    except Exception:
        # Sea lo que sea: quien llama es el Explorador y un fallo aquí solo significa «sin vista previa».
        # Una excepción suelta en el programa empaquetado abriría un aviso en medio de la carpeta.
        return 1
    return 0
