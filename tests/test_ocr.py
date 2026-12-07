import pymupdf
import pytest

from blackpdf.core.errors import OcrUnavailableError
from blackpdf.core.ocr import available_languages, ocr_available, ocr_pdf, page_has_text


def _scanned_pdf(path, text="Factura numero 2024 del cliente"):
    """PDF con una página que solo contiene la imagen de un texto (como un escaneo)."""
    source = pymupdf.open()
    page = source.new_page(width=420, height=200)
    page.insert_text((30, 100), text, fontsize=20)
    pix = page.get_pixmap(dpi=200)
    scanned = pymupdf.open()
    target = scanned.new_page(width=420, height=200)
    target.insert_image(target.rect, pixmap=pix)
    target2 = scanned.new_page(width=420, height=200)
    target2.insert_text((30, 60), "Esta pagina ya tiene texto digital suficiente", fontsize=12)
    scanned.save(path)
    return path


def test_bundled_languages_are_found():
    languages = available_languages()
    assert "spa" in languages and "eng" in languages
    assert ocr_available()


def test_ocr_makes_scans_searchable(tmp_path):
    source = _scanned_pdf(tmp_path / "escaneo.pdf")
    assert not page_has_text(pymupdf.open(source)[0])
    output = tmp_path / "ocr.pdf"
    ocr_pdf(source, output, languages=["spa"], dpi=200)
    doc = pymupdf.open(output)
    assert doc.page_count == 2
    assert "Factura" in doc[0].get_text()
    assert doc[0].rect.width == pytest.approx(420, abs=0.5)
    assert len(doc[1].get_images()) == 0, "la página con texto se copia tal cual"


def test_ocr_rejects_missing_language(tmp_path):
    with pytest.raises(OcrUnavailableError):
        ocr_pdf(_scanned_pdf(tmp_path / "s.pdf"), tmp_path / "o.pdf", languages=["klingon"])


def test_ocr_does_not_burn_notes_into_the_scan(tmp_path):
    from blackpdf.core.comments import add_page_comment

    doc = pymupdf.open(_scanned_pdf(tmp_path / "escaneo.pdf"))
    add_page_comment(doc[0], "privada", "Ana", point=(370, 150), icon="Note")
    source = tmp_path / "con_nota.pdf"
    doc.save(source)
    output = tmp_path / "ocr.pdf"
    ocr_pdf(source, output, languages=["spa"], dpi=150, pages="1")
    page = pymupdf.open(output)[0]
    pix = page.get_pixmap(clip=pymupdf.Rect(365, 145, 395, 175), annots=False)
    assert sum(1 for value in pix.samples[::3] if value < 200) == 0, "el icono de la nota no queda en la imagen"


@pytest.mark.skipif(not ocr_available(), reason="sin datos de idioma de Tesseract")
def test_a_page_too_big_for_the_resolution_is_a_clear_error(tmp_path):
    """Un plano de 5 m a 100 ppp son 20 000 × 20 000 píxeles: MuPDF se niega y antes salía su error en crudo."""
    from blackpdf.core.errors import ImageTooLargeError

    doc = pymupdf.open()
    doc.new_page(width=14400, height=14400)
    source = tmp_path / "plano.pdf"
    doc.save(source)
    with pytest.raises(ImageTooLargeError) as error:
        ocr_pdf(source, tmp_path / "ocr.pdf", dpi=100, skip_text_pages=False)
    assert error.value.params == {"page": 1, "dpi": 100}
