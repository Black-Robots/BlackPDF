"""Extraer imágenes: calidad original, sin repetidas, con transparencia y filtro de tamaño."""

from __future__ import annotations

import pymupdf

from blackpdf.core.images import extract_images


def _png(width: int, height: int, alpha: bool) -> bytes:
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, width, height), alpha)
    pix.set_rect(pix.irect, (200, 30, 40, 128) if alpha else (30, 120, 200))
    return pix.tobytes("png")


def _jpeg(width: int, height: int) -> bytes:
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, width, height), False)
    pix.set_rect(pix.irect, (10, 200, 90))
    return pix.tobytes("jpeg")


def test_extracts_each_image_once_with_original_format(tmp_path):
    doc = pymupdf.open()
    photo = _jpeg(300, 200)
    for index in range(2):
        page = doc.new_page()
        page.insert_image(pymupdf.Rect(50, 50, 350, 250), stream=photo)  # la misma foto en dos páginas
    doc[1].insert_image(pymupdf.Rect(50, 300, 250, 500), stream=_png(200, 200, alpha=True))
    doc[1].insert_image(pymupdf.Rect(400, 50, 416, 66), stream=_png(16, 16, alpha=False))  # icono
    source = tmp_path / "fotos.pdf"
    doc.save(source)

    outputs = extract_images(str(source), str(tmp_path / "todas"))
    assert sorted(p.suffix for p in outputs) == [".jpg", ".png", ".png"], "la foto repetida sale una vez"
    jpg = next(p for p in outputs if p.suffix == ".jpg")
    assert jpg.read_bytes() == photo, "la foto sale tal cual, sin recomprimir"
    transparent = [pymupdf.Pixmap(str(p)) for p in outputs if p.suffix == ".png"]
    assert any(pix.alpha for pix in transparent), "la transparencia se conserva"

    big = extract_images(str(source), str(tmp_path / "grandes"), min_size=64)
    assert len(big) == 2, "se omite el icono de 16 px"
    only_first = extract_images(str(source), str(tmp_path / "primera"), pages="1")
    assert len(only_first) == 1


def _with_a_broken_image() -> pymupdf.Document:
    """Una imagen con transparencia que dice medir 100 000 × 100 000 (MuPDF se niega a leerla) y una foto JPEG."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 60), "Texto de la pagina", fontsize=14)
    page.insert_image(pymupdf.Rect(50, 100, 250, 250), stream=_png(200, 150, alpha=True))
    page.insert_image(pymupdf.Rect(50, 300, 350, 500), stream=_jpeg(300, 200))
    broken = page.get_images(full=True)[0][0]
    doc.xref_set_key(broken, "Width", "100000")
    doc.xref_set_key(broken, "Height", "100000")
    return pymupdf.open("pdf", doc.tobytes())


def test_a_damaged_image_is_skipped_and_the_rest_are_extracted(tmp_path):
    """Una sola imagen que MuPDF no puede leer hacía fallar toda la herramienta."""
    outputs = extract_images(_with_a_broken_image(), tmp_path / "fotos")
    assert len(outputs) == 1
    pix = pymupdf.Pixmap(str(outputs[0]))
    assert (pix.width, pix.height) == (300, 200)
