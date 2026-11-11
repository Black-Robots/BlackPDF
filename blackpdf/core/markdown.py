"""Markdown (.md): a HTML para leerlo en su vista y a PDF para exportarlo.

El texto se pasa a HTML con markdown-it-py (CommonMark, con tablas y tachado). Para exportar,
PyMuPDF lo maqueta en páginas A4 con la fuente Inter: títulos, listas, tablas, código, citas,
imágenes de la carpeta del archivo y enlaces que se pueden pulsar (también los que van a otro título).
"""

from __future__ import annotations

import functools
import io
import os
import re
import struct
import unicodedata
from pathlib import Path
from urllib.parse import unquote

import pymupdf

from .errors import DocumentTooLargeError, FileOpenError, NotPdfError, WriteError
from .files import atomic_write
from .progress import ProgressCallback, report
from .text import FONTS_DIR

MARKDOWN_EXTENSIONS = (".md", ".markdown")
PAGE = pymupdf.paper_rect("a4")
MARGIN = 56.0
"""Márgenes de la página (2 cm), en puntos."""

CSS = """
@font-face { font-family: Inter; src: url(Inter-Regular.ttf); }
@font-face { font-family: Inter; src: url(Inter-Bold.ttf); font-weight: bold; }
@font-face { font-family: Inter; src: url(Inter-Italic.ttf); font-style: italic; }
@font-face { font-family: Inter; src: url(Inter-BoldItalic.ttf); font-weight: bold; font-style: italic; }
body { font-family: Inter, sans-serif; font-size: 10.5pt; line-height: 1.5; color: #1f2328; }
h1, h2, h3, h4, h5, h6 { font-weight: bold; line-height: 1.25; margin-top: 16pt; margin-bottom: 8pt; }
h1 { font-size: 22pt; } h2 { font-size: 16pt; } h3 { font-size: 13pt; } h4 { font-size: 11pt; }
h5, h6 { font-size: 10.5pt; color: #57606a; }
p, ul, ol, table, pre, blockquote { margin-top: 0; margin-bottom: 8pt; }
li { margin-bottom: 2pt; }
code { font-family: monospace; font-size: 9.5pt; background-color: #eff1f3; }
pre { font-family: monospace; font-size: 9pt; line-height: 1.4; background-color: #f6f8fa; padding: 8pt; }
pre code { background-color: #f6f8fa; }
blockquote { color: #57606a; border-left: 3pt solid #d0d7de; padding-left: 10pt; margin-left: 0; }
table { border-collapse: collapse; }
th, td { border: 0.5pt solid #d0d7de; padding: 3pt 6pt; }
th { font-weight: bold; background-color: #f6f8fa; }
hr { border: 0; border-top: 0.75pt solid #d0d7de; margin: 12pt 0; }
img { max-width: 100%; }
"""
FOOTER_COLOR = (0.45, 0.47, 0.5)


LINK_SCHEMES = ("http://", "https://", "mailto:")
"""Enlaces que se conservan: a la web, al correo y a otro título del documento. Los demás (a otros
archivos, «javascript:»...) se quedan como texto."""
MAX_BYTES = 2 * 1024 * 1024
"""Más que esto no es un documento para leer: maquetarlo dejaría la ventana parada mucho rato."""


def _anchor(text: str) -> str:
    """Un título o un ancla («#Cómo-Empezar», «#c%C3%B3mo-empezar») como identificador: «cómo-empezar»."""
    text = unicodedata.normalize("NFC", unquote(text).strip().lower())
    return re.sub(r"[^\w\- ]", "", text).replace(" ", "-")


def _is_relative(href: str) -> bool:
    """Una ruta a otro archivo, sin esquema («docs/guía.md»; no «javascript:...» ni «file:///...»)."""
    return bool(href) and not href.startswith(("#", "/", "\\")) and not re.match(r"^[a-zA-Z][\w+.-]*:", href)


def _plain(token) -> str:
    """El texto de un título sin su formato (sin asteriscos, sin la dirección de los enlaces)."""
    return "".join(child.content for child in token.children or () if child.type in ("text", "code_inline"))


def to_html(text: str, local_links: bool = False) -> tuple[str, str]:
    """El HTML del Markdown y el texto del primer título (para el título del documento).

    ``local_links``: conservar los enlaces a otros archivos («otro.md», «docs/plano.pdf»), que sirven
    al leerlo en BlackPDF pero no en un PDF exportado.
    """
    from markdown_it import MarkdownIt

    md = MarkdownIt("commonmark", {"html": True}).enable(["table", "strikethrough"])
    env: dict = {}
    tokens = md.parse(text, env)
    title, used = "", set()
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and index + 1 < len(tokens):
            plain = _plain(tokens[index + 1])
            base = slug = _anchor(plain) or "titulo"
            number = 0
            while slug in used:  # Títulos repetidos: «medidas», «medidas-1»...
                number += 1
                slug = f"{base}-{number}"
            used.add(slug)
            token.attrSet("id", slug)
            if not title and token.tag == "h1":
                title = plain.strip()
    for token in tokens:
        kept: list[bool] = []
        for child in token.children or ():
            if child.type == "link_open":
                href = str(child.attrGet("href") or "")
                keep = href.lower().startswith(LINK_SCHEMES) or (local_links and _is_relative(href))
                if href.startswith("#"):
                    target = _anchor(href[1:])
                    keep = target in used
                    child.attrSet("href", "#" + target)
                kept.append(keep)
                if not keep:
                    child.type, child.tag = "html_inline", ""  # Sin enlace: solo su texto.
                    child.content, child.attrs = "", {}
            elif child.type == "link_close" and kept:
                if not kept.pop():
                    child.type, child.tag, child.content = "html_inline", "", ""
    html = md.renderer.render(tokens, md.options, env)
    # Listas de tareas («- [x] hecha»): casillas en vez de corchetes, y sin viñeta, como en GitHub.
    html = re.sub(r"<li>(<p>)?\[([ xX])\] ", lambda m: f"<li>{m.group(1) or ''}{'☐' if m.group(2) == ' ' else '☑'} ", html)
    html = re.sub(r"<ul>(?=\s*<li>(?:<p>)?[☐☑])", '<ul style="list-style-type:none; margin-left:0;">', html)
    return html, title


FONT_FILES = ("Inter-Regular.ttf", "Inter-Bold.ttf", "Inter-Italic.ttf", "Inter-BoldItalic.ttf")


def _without_tables(data: bytes, drop: set[bytes]) -> bytes:
    """La fuente TrueType sin esas tablas (se rehace el índice de tablas)."""
    version, count = struct.unpack(">IH", data[:6])
    tables = []
    for i in range(count):
        tag, checksum, offset, length = struct.unpack(">4sIII", data[12 + 16 * i:28 + 16 * i])
        if tag not in drop:
            tables.append((tag, checksum, data[offset:offset + length]))
    size = len(tables)
    power = 1 << (size.bit_length() - 1)
    header = struct.pack(">IHHHH", version, size, power * 16, power.bit_length() - 1, size * 16 - power * 16)
    start = 12 + 16 * size
    directory, body = b"", b""
    for tag, checksum, blob in tables:
        directory += struct.pack(">4sIII", tag, checksum, start + len(body), len(blob))
        body += blob + b"\0" * (-len(blob) % 4)
    return header + directory + body


@functools.cache
def _document_fonts() -> tuple[tuple[bytes, str], ...]:
    """Inter para los documentos, sin sus sustituciones (GSUB). Con ellas, el guion de «UTF-16» sale
    como una variante que al copiar o buscar no es un guion; el espaciado (GPOS) se mantiene."""
    return tuple((_without_tables((FONTS_DIR / name).read_bytes(), {b"GSUB"}), name) for name in FONT_FILES)


def _read_text(path: Path) -> str:
    data = path.read_bytes()
    if len(data) > MAX_BYTES:
        raise DocumentTooLargeError(f"{len(data)} bytes", path=str(path))
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _layout(html: str, archive, page_limit: int, links: bool) -> pymupdf.Document:
    """Reparte el HTML en páginas A4. Para si algo no cabe en una página (un elemento enorme no
    avanzaría nunca) o salen más páginas de las razonables para ese texto."""
    story = pymupdf.Story(html=html or "<p></p>", user_css=CSS, archive=archive)
    content = PAGE + (MARGIN, MARGIN, -MARGIN, -MARGIN)
    stalled = 0

    def page_for(number: int, filled) -> tuple:
        nonlocal stalled
        stalled = stalled + 1 if number and pymupdf.Rect(filled).is_empty else 0
        if number > page_limit or stalled > 2:
            raise DocumentTooLargeError("no cabe en páginas")
        return PAGE, content, None

    if links:
        return story.write_with_links(page_for)
    stream = io.BytesIO()
    writer = pymupdf.DocumentWriter(stream)
    story.write(writer, page_for)
    writer.close()
    return pymupdf.open("pdf", stream.getvalue())


def markdown_to_pdf(path: str | os.PathLike) -> bytes:
    """Maqueta el archivo Markdown como un PDF A4 y devuelve sus bytes."""
    source = Path(path)
    try:
        text = _read_text(source)
    except OSError as exc:
        raise FileOpenError(str(exc), path=str(path)) from exc
    html, title = to_html(text)
    # Las fuentes de BlackPDF y la carpeta del archivo, para sus imágenes con rutas relativas.
    archive = pymupdf.Archive()
    for data, name in _document_fonts():
        archive.add(data, name)
    archive.add(pymupdf.Archive(str(source.resolve().parent)))
    page_limit = 50 + len(text) // 100
    try:
        try:
            doc = _layout(html, archive, page_limit, links=True)
        except DocumentTooLargeError:
            raise
        except RuntimeError:
            # Un enlace del HTML del propio archivo a un título que no existe: sin enlaces.
            doc = _layout(html, archive, page_limit, links=False)
    except DocumentTooLargeError as exc:
        raise DocumentTooLargeError(exc.detail, path=str(path)) from exc
    except Exception as exc:
        raise NotPdfError(str(exc), path=str(path)) from exc
    _number_pages(doc)
    doc.set_metadata({"title": title or source.stem, "creator": "BlackPDF", "producer": "BlackPDF"})
    try:
        return doc.tobytes(garbage=3, deflate=True)
    finally:
        doc.close()


def export_pdf(path: str | os.PathLike, output: str | os.PathLike, *, progress: ProgressCallback | None = None) -> Path:
    """Exporta el Markdown como PDF A4 en ``output``."""
    report(progress, 0, 2)
    data = markdown_to_pdf(path)
    report(progress, 1, 2)
    try:
        target = atomic_write(output, lambda tmp: Path(tmp).write_bytes(data))
    except OSError as exc:
        raise WriteError(str(exc), path=str(output)) from exc
    report(progress, 2, 2)
    return target


def _number_pages(doc: pymupdf.Document) -> None:
    """«2 / 5» al pie de cada página, si hay más de una."""
    if doc.page_count < 2:
        return
    font = pymupdf.Font(fontfile=str(FONTS_DIR / "Inter-Regular.ttf"))
    for index, page in enumerate(doc):
        label = f"{index + 1} / {doc.page_count}"
        width = font.text_length(label, fontsize=8.5)
        writer = pymupdf.TextWriter(page.rect, color=FOOTER_COLOR)
        writer.append(((page.rect.width - width) / 2, page.rect.height - MARGIN / 2), label, font=font, fontsize=8.5)
        writer.write_text(page)
