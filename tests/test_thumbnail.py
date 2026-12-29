"""Vista previa de un archivo (su primera página) para el inicio y el explorador de archivos."""

import struct

import pymupdf
import pytest

from blackpdf.core import thumbnail
from blackpdf.core.comments import add_page_comment
from blackpdf.core.errors import FileOpenError, InvalidOptionError, NotPdfError, PasswordRequiredError

from .conftest import build_pdf


def test_first_page_fits_the_box_and_shows_the_content(make_pdf):
    path = make_pdf(pages=3)
    pix = thumbnail.first_page(path, 256)
    assert (pix.width, pix.height) == (181, 256) and pix.n == 3, "A4 vertical dentro del cuadro"
    dark = sum(1 for y in range(pix.height) for x in range(pix.width) if pix.pixel(x, y)[0] < 200)
    assert dark > 20, "se ve el texto de la primera página"
    assert thumbnail.first_page(path, 64).height == 64
    with pytest.raises(InvalidOptionError):
        thumbnail.first_page(path, 5)
    with pytest.raises(InvalidOptionError):
        thumbnail.first_page(path, 99999)


def test_landscape_rotated_and_private_comments(tmp_path):
    doc = build_pdf(1, size=(842, 595))
    doc[0].set_rotation(90)
    add_page_comment(doc[0], "nota privada", "Ana", (200, 200))
    path = tmp_path / "apaisado.pdf"
    doc.save(path)
    pix = thumbnail.first_page(path, 200)
    assert pix.height == 200 and pix.width in (141, 142), "como se ve en el visor: girada (vertical)"
    doc[0].delete_annot(doc[0].first_annot)
    plain = tmp_path / "sin-nota.pdf"
    doc.save(plain)
    assert thumbnail.first_page(plain, 200).samples == pix.samples, "los comentarios privados no salen en la vista previa"


def test_images_markdown_and_other_formats(tmp_path, make_image):
    image = make_image(width=300, height=100, fmt="png", gray=40)
    pix = thumbnail.first_page(image, 120)
    assert (pix.width, pix.height) == (120, 40) and pix.pixel(60, 20)[0] < 80
    note = tmp_path / "leeme.md"
    note.write_text("# Título\n\nUn párrafo de prueba.\n", encoding="utf-8")
    assert thumbnail.first_page(note, 128).height == 128


def test_what_has_no_preview_says_why(tmp_path):
    locked = tmp_path / "secreto.pdf"
    build_pdf(1).save(locked, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="clave", owner_pw="clave")
    with pytest.raises(PasswordRequiredError):
        thumbnail.first_page(locked)
    broken = tmp_path / "roto.pdf"
    broken.write_bytes(b"esto no es un PDF")
    with pytest.raises(NotPdfError):
        thumbnail.first_page(broken)
    with pytest.raises(FileOpenError):
        thumbnail.first_page(tmp_path / "no-existe.pdf")
    with pytest.raises(FileOpenError):
        thumbnail.first_page(tmp_path)


def test_bmp_is_a_real_32_bit_bitmap(make_pdf, tmp_path):
    path = make_pdf(pages=1)
    pix = thumbnail.first_page(path, 100)
    data = thumbnail.bmp_bytes(pix)
    magic, size, _r1, _r2, offset = struct.unpack("<2sIHHI", data[:14])
    header, width, height, planes, bits, compression = struct.unpack("<IiiHHI", data[14:34])
    assert (magic, offset, header, planes, bits, compression) == (b"BM", 54, 40, 1, 32, 0), "32 bits: lo que pide el Explorador"
    assert (width, height) == (pix.width, pix.height) and size == len(data)
    assert (len(data) - 54) == width * 4 * height, "cuatro bytes por punto, sin relleno"
    # Primer píxel del archivo = esquina inferior izquierda de la imagen, en azul-verde-rojo y opaco.
    red, green, blue = pix.pixel(0, pix.height - 1)
    assert tuple(data[54:58]) == (blue, green, red, 255)
    assert set(data[57::4]) == {255}, "ningún punto transparente"
    # MuPDF lo lee como imagen y da los mismos píxeles.
    back = pymupdf.Pixmap(data)
    assert (back.width, back.height) == (pix.width, pix.height) and back.pixel(40, 30)[:3] == pix.pixel(40, 30)
    gray = pymupdf.Pixmap(pymupdf.csGRAY, pix)
    assert thumbnail.bmp_bytes(gray)[:2] == b"BM" and len(thumbnail.bmp_bytes(gray)) == len(data)


def test_save_one_and_many_and_the_command_line(make_pdf, tmp_path):
    path = make_pdf(pages=2)
    assert thumbnail.save_thumbnail(path, tmp_path / "a.png", 128) == (91, 128)
    assert (tmp_path / "a.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    thumbnail.save_thumbnail(path, tmp_path / "a.bmp", 128)
    assert (tmp_path / "a.bmp").read_bytes()[:2] == b"BM" and not list(tmp_path.glob("*.tmp"))
    broken = tmp_path / "roto.pdf"
    broken.write_bytes(b"nada")
    steps = []
    done = thumbnail.save_many([(str(path), str(tmp_path / "1.png")), (str(broken), str(tmp_path / "2.png")),
                                (str(path), str(tmp_path / "3.png"))], 64, lambda i, n: steps.append((i, n)))
    assert done == [str(tmp_path / "1.png"), str(tmp_path / "3.png")] and steps == [(1, 3), (2, 3), (3, 3)]
    assert not (tmp_path / "2.png").exists(), "el que falla se salta sin parar los demás"

    assert thumbnail.main([str(path), str(tmp_path / "cli.bmp"), "96"]) == 0
    assert pymupdf.Pixmap(str(tmp_path / "cli.bmp")).height == 96
    assert thumbnail.main([str(broken), str(tmp_path / "no.bmp")]) == 1 and not (tmp_path / "no.bmp").exists()
    assert thumbnail.main([str(path)]) == 2
    assert thumbnail.main([str(path), str(tmp_path / "enorme.png"), "999999"]) == 0, "un tamaño exagerado se recorta"
    assert thumbnail.main([str(path), str(tmp_path / "x.png"), "abc"]) == 1
