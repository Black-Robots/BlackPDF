"""Ayudas para dibujar las páginas deprisa (sin Qt): las usa el render por teselas del visor.

MuPDF, al pintar un trozo de página, descomprime de cada imagen solo la franja que cae en ese trozo y guarda
esa franja en su caché. Con un JPEG (un libro escaneado) eso es descomprimir la foto entera una vez por cada
tesela: seis teselas, seis veces. Si la imagen entera ya está en la caché, MuPDF la aprovecha para todas.
"""

from __future__ import annotations

from dataclasses import dataclass

import pymupdf
from pymupdf import mupdf

MIN_PIXELS = 500_000
"""Imágenes más pequeñas se descomprimen en nada: no hace falta adelantarlas."""
MAX_BYTES = 64 * 1024 * 1024
"""Lo que puede ocupar una imagen descomprimida entera para adelantarla (la caché de MuPDF es de 256 MB)."""
MAX_PAGE_BYTES = 128 * 1024 * 1024
"""Y todas las de una página juntas: si no caben a la vez en la caché, se echarían unas a otras."""


@dataclass
class PlacedImage:
    """Una imagen grande de las que dibuja una página."""

    image: mupdf.FzImage
    transform: mupdf.FzMatrix
    """Del cuadrado unidad de la imagen a la página (coordenadas visibles, en puntos)."""
    rect: pymupdf.Rect
    """Lo que ocupa en la página."""


def placed_images(display_list: pymupdf.DisplayList) -> list[PlacedImage]:
    """Las imágenes grandes que pinta esa lista de dibujo (también las de las anotaciones) y sus máscaras."""
    found: list[PlacedImage] = []
    try:
        options = mupdf.FzStextOptions()
        options.flags = pymupdf.TEXT_PRESERVE_IMAGES
        text_page = mupdf.FzStextPage(display_list.this, options)
        for block in text_page:
            if block.m_internal.type != mupdf.FZ_STEXT_BLOCK_IMAGE:
                continue
            image = block.i_image()
            box = block.m_internal.bbox
            rect = pymupdf.Rect(box.x0, box.y0, box.x1, box.y1)
            transform = block.i_transform()
            for part in (image, image.mask()):
                if part.m_internal and part.w() * part.h() >= MIN_PIXELS:
                    found.append(PlacedImage(part, transform, rect))
    except Exception:
        return []  # sin esto solo se pierde el atajo: la página se dibuja igual
    return found


def _size_on_device(placed: PlacedImage, scale: float) -> tuple[float, float]:
    m = placed.transform
    return (scale * (m.a * m.a + m.b * m.b) ** 0.5, scale * (m.c * m.c + m.d * m.d) ** 0.5)


def decoded_bytes(placed: PlacedImage, scale: float) -> int:
    """Lo que ocupa la imagen descomprimida entera a la resolución con que MuPDF la pinta a esa escala.

    MuPDF la descomprime a la mitad, a un cuarto... (hasta 1/64) mientras siga siendo mayor que como se ve.
    """
    width, height = _size_on_device(placed, scale)
    w, h = placed.image.w(), placed.image.h()
    factor = 0
    while factor < 6 and (w >> (factor + 1)) >= int(width) + 2 and (h >> (factor + 1)) >= int(height) + 2:
        factor += 1
    extra = (1 << factor) - 1  # los tamaños reducidos se redondean hacia arriba
    return ((w + extra) >> factor) * ((h + extra) >> factor) * max(1, placed.image.n())


def fits_cache(images: list[PlacedImage], scale: float) -> bool:
    """Si las imágenes de la página, enteras y a esa escala, caben juntas en la caché de MuPDF."""
    sizes = [decoded_bytes(placed, scale) for placed in images]
    return bool(sizes) and max(sizes) <= MAX_BYTES and sum(sizes) <= MAX_PAGE_BYTES


def decode_whole(placed: PlacedImage, scale: float) -> None:
    """Deja en la caché de MuPDF la imagen entera, a la resolución con que se pinta a esa escala.

    Si ya estaba, no cuesta nada. No cambia lo que se dibuja: solo ahorra descomprimirla por franjas.
    """
    image = placed.image
    ctm = mupdf.fz_concat(placed.transform, mupdf.FzMatrix(scale, 0, 0, scale, 0, 0))
    try:
        mupdf.fz_get_pixmap_from_image(image, mupdf.FzIrect(0, 0, image.w(), image.h()), ctm)
    except Exception:
        pass  # una imagen dañada: MuPDF ya la pintará como pueda
