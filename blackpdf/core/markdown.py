"""Markdown (.md) a PDF, para leerlo en el visor como cualquier otro documento.

El texto se pasa a HTML con markdown-it-py (CommonMark, con tablas y tachado) y PyMuPDF lo
maqueta en páginas A4 con la fuente Inter: títulos, listas, tablas, código, citas, imágenes de
la carpeta del archivo y enlaces que se pueden pulsar (también los que van a otro título).
"""

from __future__ import annotations

import os
import re
import unicodedata
from pathlib import Path

import pymupdf

from .errors import NotPdfError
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


def _slug(text: str, used: dict[str, int]) -> str:
    """Identificador de un título, como los de GitHub: «Cómo empezar» → «cómo-empezar»."""
    text = unicodedata.normalize("NFC", text.strip().lower())
    slug = re.sub(r"[^\w\- ]", "", text).replace(" ", "-") or "titulo"
    count = used.get(slug, 0)
    used[slug] = count + 1
    return slug if count == 0 else f"{slug}-{count}"


def to_html(text: str) -> tuple[str, str]:
    """El HTML del Markdown y el texto del primer título (para el título del documento)."""
    from markdown_it import MarkdownIt

    md = MarkdownIt("commonmark", {"html": True}).enable(["table", "strikethrough"])
    used: dict[str, int] = {}
    title = ""

    def heading_open(self, tokens, index, options, env):
        nonlocal title
        content = tokens[index + 1].content if index + 1 < len(tokens) else ""
        tokens[index].attrSet("id", _slug(content, used))
        if not title and tokens[index].tag == "h1":
            title = content
        return self.renderToken(tokens, index, options, env)

    md.add_render_rule("heading_open", heading_open)
    return md.render(text), title


def _read_text(path: Path) -> str:
    data = path.read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def markdown_to_pdf(path: str | os.PathLike) -> bytes:
    """Maqueta el archivo Markdown como un PDF A4 y devuelve sus bytes."""
    source = Path(path)
    try:
        text = _read_text(source)
    except OSError as exc:
        from .errors import FileOpenError

        raise FileOpenError(str(exc), path=str(path)) from exc
    html, title = to_html(text)
    # Las fuentes de BlackPDF y la carpeta del archivo, para sus imágenes con rutas relativas.
    archive = pymupdf.Archive(str(FONTS_DIR))
    archive.add(pymupdf.Archive(str(source.resolve().parent)))
    try:
        story = pymupdf.Story(html=html or "<p></p>", user_css=CSS, archive=archive)
        content = PAGE + (MARGIN, MARGIN, -MARGIN, -MARGIN)
        doc = story.write_with_links(lambda _number, _filled: (PAGE, content, None))
    except Exception as exc:
        raise NotPdfError(str(exc), path=str(path)) from exc
    _number_pages(doc)
    doc.set_metadata({"title": title or source.stem, "creator": "BlackPDF", "producer": "BlackPDF"})
    try:
        return doc.tobytes(garbage=3, deflate=True)
    finally:
        doc.close()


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
