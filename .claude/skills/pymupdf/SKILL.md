---
name: pymupdf
description: Trampas de PyMuPDF/MuPDF ya encontradas en BlackPDF (coordenadas y giro, apariencias que MuPDF redibuja, sellos, guardado incremental, capas, adjuntos, objetos que se liberan) y cómo esquivarlas. Úsala antes de escribir o depurar código de blackpdf/core o pruebas que toquen PDFs.
user-invocable: false
paths:
  - "blackpdf/core/**"
  - "tests/**"
---

# PyMuPDF en BlackPDF: lo que ya se sabe

Antes de dar por buena una idea sobre cómo se comporta PyMuPDF, compruébala con un experimento
pequeño en el directorio temporal (o pide al subagente `explorador-pymupdf`). Cuando descubras
algo nuevo que haya costado, añádelo aquí en una línea.

## Objetos que se liberan
- `doc[0].first_annot`, `pymupdf.open(p)[0].get_text()`: la página (o el documento) temporal se
  libera y la anotación queda «not bound to any page» o con datos vacíos. Guarda la página en una
  variable: `page = doc[0]; annot = page.first_annot`. Igual con documentos: `with pymupdf.open(p) as d:`.

## Coordenadas
- Core y la interfaz trabajan en coordenadas **visibles** (`page.rect`, ya girada).
- Visibles → sin girar: `p * page.derotation_matrix`. Sin girar → visibles: `p * page.rotation_matrix`.
- Visibles → espacio PDF (y hacia arriba): `p * annotations.to_pdf_matrix(page)` (y `~` para volver).
  Nada de `~page.transformation_matrix`: en páginas giradas no incluye el desplazamiento de la CropBox.
- `page.add_*_annot(...)` recibe coordenadas **sin girar** (PyMuPDF quita el giro un momento).
- `annot.set_rect(r)` espera coordenadas **sin girar**; `annot.rect`, `annot.vertices` y
  `page.get_cdrawings()` también vienen sin girar.
- Un `/Rect` escrito a mano con `xref_set_key` va en espacio PDF.

## Apariencias (/AP) que MuPDF redibuja
- `annot.update()` vuelve a generar la apariencia de los tipos que MuPDF sabe dibujar (línea,
  polígono, polilínea, formas, texto libre...) si algo la marcó como sucia (`set_colors`,
  `set_info` tras reabrir, `set_rect`...). Una apariencia propia se pierde.
- Orden correcto con apariencia propia: colores, autor, contenido y nombre → `update()` →
  `annot._setAP(stream)` → `BBox`, `Matrix` y `Resources` con `xref_set_key`. Nada de `update()` después.
- Las medidas (`core/measure.py`) se redibujan con `measure.redraw(page, annot)` después de
  cualquier `update()`; `core/comments._stamp` ya lo hace.
- Sellos: MuPDF solo redibuja los de `/Name` estándar (Approved, Draft...). Con un nombre propio
  (`/BlackPDF.approved`) respeta la apariencia siempre.
- `add_stamp_annot` ajusta el rectángulo a la proporción de su sello en inglés: fíjalo después con `set_rect`.
- Apariencia girada: `BBox` en el sentido en que se ve y `Matrix` = giro de `page.rotation`
  (`[cos sin -sin cos 0 0]`): el visor ajusta el BBox transformado al `/Rect`.
- Fuentes estándar en apariencias: WinAnsi (cp1252). Escapa `( ) \` y escribe >127 en octal
  (`annotations.pdf_string`). Mejor la fuente como diccionario directo en `Resources` que como
  objeto: si no, cada redibujado deja un objeto suelto.
- `pymupdf.get_text_length(texto)` mide mal las cadenas con tildes: mide letra a letra
  (`annotations.text_width`).
- Texto libre (FreeText): MuPDF deja de margen 2 × el grosor del recuadro (sin recuadro, 0), consume /RD (encoge el
  /Rect y lo pone a 0), no parte palabras largas y no dibuja tabuladores. Primera línea base a 0,8 × tamaño bajo lo
  alto (0,9 con hebreo, árabe, tailandés o emojis), interlineado 1,2. BlackPDF lo dibuja con `annotations.draw_text_box`.
- PyMuPDF pone un /CL (línea de llamada) a todo `add_freetext_annot`, aunque no la tenga: se quita.
- `annot.get_textpage()` recorta al /Rect de la anotación: para medir su texto entero, `page.get_textpage()`.

## Guardado
- PyMuPDF no guarda de forma incremental un documento abierto desde memoria, y MuPDF rompe el
  archivo si se guarda dos veces en incremental con el mismo objeto. BlackPDF lo resuelve en
  `core/document.incremental_update`: abre los bytes originales y copia solo los objetos que han
  cambiado (los números de objeto se conservan al deshacer, porque `tobytes()` sin `garbage` no renumera).
- Si MuPDF tuvo que reconstruir el archivo al abrirlo (`doc.is_repaired`), no admite incremental.
- Al guardar un PDF con adjuntos, MuPDF le pone `/PageMode /UseAttachments`.
- `doc.tobytes()` no guarda qué capas se ven en ese momento (el estado de `set_layer_ui_config`).

## Capas (OCG)
- `set_layer_ui_config(n, 0|2)` cambia lo que se dibuja al momento, pero no el archivo; las
  `DisplayList` hechas antes no se enteran (hay que vaciar la caché del render).
- `get_ocgs()[xref]["on"]` refleja el estado actual; `get_layer(-1)` es la vista inicial guardada.
- Las capas bloqueadas no cambian y los grupos de opción única los gestiona MuPDF.

## Diccionarios y flujos a bajo nivel
- `xref_set_key(x, "Clave", "null")` no borra la clave: usa `mupdf.pdf_dict_dels(obj, "Clave")`.
- `fz_buffer_extract` vacía los flujos de un documento en memoria: usa `fz_buffer_extract_copy`.
- `doc.xref_object(x)` lanza una excepción en objetos libres: envuélvelo en `try`.
- Para que la lista de anotaciones de MuPDF vea una anotación creada a mano, `pdf_create_annot_raw`.
- `doc.scrub()` deja `/JS ()` vacíos y `/PageMode /UseAttachments`: `sanitize._finish_scrub`.
- `doc.select()` rehace el catálogo con solo Pages, Outlines, OCProperties y StructTreeRoot: se pierden
  AcroForm, Names (adjuntos, destinos), PageLabels, Metadata, OpenAction... Para sacar páginas, `pages.extract_document`.
- `insert_pdf` no copia los enlaces con destino con nombre ni los que van a páginas de otra llamada, y en
  páginas giradas descoloca el punto de destino; `links=False` no copia ninguno (`pages._copy_links`).
- `set_page_labels`/`get_page_labels` no escapan ni decodifican el prefijo: `page_labels.set_rules`/`read_rules`.

## Formularios (`core/forms.py`)
- `page.widgets()` busca cada widget recorriendo toda la lista: con 200 campos, ~40 ms. Se leen a bajo nivel
  (`pdf_first_widget`/`pdf_next_widget`), ~8 ms.
- Un campo dañado (un /Parent en ciclo) hace que MuPDF lance `mupdf.FzErrorBase`, que NO es RuntimeError ni
  ValueError: captúralo por campo, no para todo el formulario.
- PyMuPDF no deja crear un radio ya marcado (`field_value=True` da «bad xref»): se crea sin marcar y se marca después.
- Sin `/MK /R`, el texto de un campo en una página girada se ve girado con ella; Acrobat pone `/MK /R` = giro de la página.

## Otros
- `page.find_tables()` escribe un aviso por la salida estándar: llama antes a `pymupdf.no_recommend_layout()`.
- `pymupdf.get_pdf_now()` pone siempre el desfase de verano (en invierno, una hora menos): `metadata.pdf_date()`.
- `insert_text` con una base-14 solo escribe Latin-1 (€, – y “ ” salen «·»): `text.font_for` pasa a Inter.
- Los pixmaps llevan el color premultiplicado y `set_alpha` lo vuelve a multiplicar: la opacidad, con `/ca`.
- MuPDF no lee WebP, y PyMuPDF no cifra con contraseñas de más de 40 caracteres.
- MuPDF abre sin pedir nada un PDF con solo contraseña de propietario (`needs_pass` e `is_encrypted` en
  False): el cifrado se ve en `doc.metadata["encryption"]`.
- `doc.save()` sin `encryption` guarda SIN cifrar aunque el original lo estuviera: para conservar sus dos
  contraseñas y permisos, `encryption=pymupdf.PDF_ENCRYPT_KEEP` (lo hace `save_pdf` vía `kept_protection`).
- `doc.needs_pass` en un documento YA autenticado hace que MuPDF pruebe la contraseña vacía y lo deja sin poder
  descifrar: el texto sale vacío y lo que se guarde, ilegible. Solo se pregunta antes de `authenticate`.
- PyMuPDF es monohilo: nada de usarlo desde hilos. Lo largo va en un subproceso con
  `tasks.start("blackpdf.core.modulo:funcion", ...)`.
- pyHanko marca como «OTHER» cualquier anotación añadida tras firmar; BlackPDF decide si solo son
  comentarios con `signatures.comments_only_after`.
- `pymupdf.Matrix()` sin argumentos es la matriz CERO, no la identidad: `pymupdf.Matrix(1, 0, 0, 1, 0, 0)`.
- Las capas (`add_ocg(on=False)`) de un documento recién creado en memoria no se aplican al dibujar hasta
  reabrirlo (`pymupdf.open("pdf", doc.tobytes())`); en la aplicación siempre viene de un archivo.

## SVG de `page.get_svg_image` (impresión vectorial, `core/printing.py`)
- Omite `stroke-width` solo en las líneas de grosor 0; el texto que recorta (modo 7) sale como `<mask>`
  de letras blancas; `data-text` puede llevar caracteres no válidos en XML (quítalo antes de analizarlo).
- Los sombreados salen como imagen a la escala de `matrix` (con la identidad, a 72 ppp).
- QtSvg no sirve para pintarlo: ignora `clip-path` y `mix-blend-mode`, y su motor PDF traza cada relleno con
  un lápiz `NoBrush` de 1 unidad (glifos engordados).

## Contenido de la página (edición de texto e imágenes, `core/content_*.py`)
- `page.get_links()` lanza `IndexError` después de `apply_redactions` si la página tiene dos enlaces o más:
  léelos antes y repónlos después.
- `doc.tobytes(garbage=3)` (o 4) renumera los objetos **del documento vivo**, no solo los de la copia: los
  números guardados antes dejan de valer. Para una copia que no toque nada, `garbage=0` o `core.document.snapshot`.
- `doc.copy_page` no duplica nada: la copia apunta al mismo objeto de contenido. Editar una edita las dos.
- `doc.subset_fonts()` deja en el `/ToUnicode` las letras de los glifos que ha quitado: que una letra salga en
  la tabla no quiere decir que la fuente pueda dibujarla. Compruébalo pintándola.
- En el texto estructurado (`rawdict`), la segunda letra de una ligadura sale colocada en el origen del glifo
  siguiente.
- Una fuente Type0 se llama como el `/BaseFont` de su descendiente, no como el suyo.
- `pymupdf.Font(fontbuffer=doc.extract_font(xref)[-1])` no sirve con los subconjuntos de LibreOffice
  (`has_glyph` devuelve 0 para todo): se escribe con el objeto de fuente del documento y sus propios códigos.
