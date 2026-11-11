"""Abrir archivos Markdown (.md) como PDF."""

from __future__ import annotations

import pymupdf

from blackpdf.core.document import OPENABLE_EXTENSIONS, needs_password, open_pdf
from blackpdf.core.markdown import markdown_to_pdf, to_html

SAMPLE = """# Guía de la pieza

Texto con *cursiva*, **negrita** y ~~tachado~~. Ver [las medidas](#medidas) o [la web](https://blackrobots.org).

## Medidas

| Elemento | Diámetro |
|----------|---------:|
| Taladro  | 6 mm     |

```
código
```

![plano](imagenes/plano.png)

## Medidas
"""


def test_html_with_titles_tables_and_anchors():
    html, title = to_html(SAMPLE)
    assert title == "Guía de la pieza"
    assert '<h2 id="medidas">' in html and '<h2 id="medidas-1">' in html, "dos títulos iguales, dos anclas"
    assert "<table>" in html and "<s>tachado</s>" in html and "<em>cursiva</em>" in html
    assert to_html("<b>HTML</b> dentro")[0].count("<b>") == 1, "el HTML del Markdown se respeta"


def test_markdown_to_pdf(tmp_path):
    (tmp_path / "imagenes").mkdir()
    image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 20), False)
    image.set_rect(image.irect, (229, 72, 77))
    image.save(str(tmp_path / "imagenes" / "plano.png"))
    source = tmp_path / "guia.md"
    source.write_text(SAMPLE, encoding="utf-8")
    doc = pymupdf.open("pdf", markdown_to_pdf(source))
    page = doc[0]
    assert doc.metadata["title"] == "Guía de la pieza" and page.rect == pymupdf.paper_rect("a4")
    text = page.get_text()
    assert "Guía de la pieza" in text and "Taladro" in text and "código" in text
    fonts = {font[3] for font in page.get_fonts()}
    assert {"Inter Regular", "Inter Bold", "Inter Italic"} <= fonts
    links = page.get_links()
    assert any(link.get("uri") == "https://blackrobots.org" for link in links)
    assert any(link["kind"] == pymupdf.LINK_GOTO for link in links), "el enlace a otro título lleva a él"
    assert page.get_images(), "la imagen de la carpeta del archivo"


def test_long_markdown_has_page_numbers(tmp_path):
    source = tmp_path / "largo.md"
    source.write_text("\n\n".join(f"Párrafo {n} con algo de texto para ocupar sitio." for n in range(200)))
    doc = pymupdf.open("pdf", markdown_to_pdf(source))
    assert doc.page_count > 2
    assert f"2 / {doc.page_count}" in doc[1].get_text(), "número de página al pie"
    assert doc.metadata["title"] == "largo", "sin título, el nombre del archivo"


def test_open_markdown_like_any_document(tmp_path):
    assert ".md" in OPENABLE_EXTENSIONS and ".markdown" in OPENABLE_EXTENSIONS
    source = tmp_path / "notas.markdown"
    source.write_bytes("# Notas\n\nAñadido en latin-1: ñ".encode("latin-1"))
    assert not needs_password(source)
    doc = open_pdf(str(source))
    assert doc.is_pdf and "Notas" in doc[0].get_text() and "ñ" in doc[0].get_text()
    empty = tmp_path / "vacio.md"
    empty.write_text("")
    assert open_pdf(str(empty)).page_count == 1, "un archivo vacío también se abre"


def test_links_and_anchors_never_break_the_document(tmp_path):
    source = tmp_path / "indice.md"
    source.write_text(
        "# Cómo empezar\n\n## **Negrita** y `código`\n\n"
        "[a](#cómo-empezar) [b](#C%C3%B3mo-Empezar) [c](#negrita-y-código) [rota](#no-existe) "
        "[archivo](otro.md) [js](javascript:alert(1)) [web](https://blackrobots.org)\n\n"
        '<a href="#tampoco-existe">HTML con un ancla rota</a>\n', encoding="utf-8")
    html, title = to_html(source.read_text(encoding="utf-8"))
    assert title == "Cómo empezar"
    assert '<h2 id="negrita-y-código">' in html, "el ancla sale del texto, sin el formato"
    assert html.count('href="#cómo-empezar"') == 2 and 'href="#negrita-y-código"' in html
    assert 'href="#no-existe"' not in html and 'href="otro.md"' not in html, "quedan como texto"
    assert 'href="javascript' not in html and ">rota<" not in html and " rota " in html
    doc = pymupdf.open("pdf", markdown_to_pdf(source))
    assert "HTML con un ancla rota" in doc[0].get_text(), "se abre aunque el HTML enlace a algo que no existe"


def test_what_does_not_fit_is_refused_instead_of_hanging(tmp_path):
    import pytest

    from blackpdf.core.errors import DocumentTooLargeError
    from blackpdf.core.markdown import MAX_BYTES

    for number, html in enumerate(("<p style='font-size:5000pt'>hola</p>", "<p style='margin-top:5000pt'>hola</p>")):
        source = tmp_path / f"enorme{number}.md"
        source.write_text(html)
        with pytest.raises(DocumentTooLargeError):
            markdown_to_pdf(source)
    big = tmp_path / "grande.md"
    big.write_bytes(b"a" * (MAX_BYTES + 1))
    with pytest.raises(DocumentTooLargeError):
        open_pdf(str(big))
    wide = tmp_path / "utf16.md"
    wide.write_bytes("# Título en UTF-16\n".encode("utf-16"))
    assert "Título en UTF-16" in pymupdf.open("pdf", markdown_to_pdf(wide))[0].get_text()


def test_export_and_links_for_the_reading_view(tmp_path):
    from blackpdf.core.markdown import export_pdf

    html, _ = to_html("[guía](docs/guía.md) [abs](/etc/passwd) [web](https://blackrobots.org)", local_links=True)
    assert 'href="docs/gu%C3%ADa.md"' in html, "al leerlo, los enlaces a otros archivos de al lado sirven"
    assert "/etc/passwd" not in html.split(">abs<")[0] and 'href="https://blackrobots.org"' in html
    source = tmp_path / "guia.md"
    source.write_text("# Guía\n\nTexto.\n", encoding="utf-8")
    output = export_pdf(source, tmp_path / "guia.pdf")
    assert output.exists() and "Guía" in pymupdf.open(output)[0].get_text()


def test_task_lists_show_checkboxes_in_the_view_and_the_pdf(tmp_path):
    html, _ = to_html("- [x] hecha\n- [ ] pendiente\n")
    assert "☑ hecha" in html and "☐ pendiente" in html and "list-style-type:none" in html
    source = tmp_path / "tareas.md"
    source.write_text("# Tareas\n\n- [x] hecha\n- [ ] pendiente\n", encoding="utf-8")
    text = pymupdf.open("pdf", markdown_to_pdf(source))[0].get_text()
    assert "☑ hecha" in text and "☐ pendiente" in text
    assert "[x]" not in text and "•" not in text
