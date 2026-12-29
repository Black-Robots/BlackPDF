**BlackPDF** is a free and open PDF viewer and editor that works offline: your documents never leave your computer.
Available in English, Spanish, Portuguese and French.

### Downloads

| System | File |
|---|---|
| Windows 10 (1903+) / 11 | `BlackPDF-<version>-Setup.exe` |
| Linux (glibc 2.35+) | `BlackPDF-<version>-x86_64.AppImage` |
| Debian, Ubuntu, Mint | `blackpdf_<version>_amd64.deb` |

The Windows installer is not code-signed yet: if SmartScreen shows a warning, click **More info** and **Run anyway**.
`SHA256SUMS.txt` contains the checksums of every file.

### What's new in 1.6.0

- **An AI assistant, if you want one**: connect your own (Claude, any service compatible with OpenAI, or a
  model running on your computer) and ask for things in your own words: summarise, find something, fill in
  a form, number the pages... It can also write and draw on the document, for example to mark an exam in red
  the way a teacher would. It only works on the document you have open, every change can be undone, and
  nothing is sent anywhere until you set it up yourself.
- **Edit the text and images of the PDF itself**: click a paragraph to rewrite it in place with its own font,
  move it, delete it or change its size and colour. Images can be moved, resized, rotated, replaced and removed.
- **A preview of each PDF in Windows File Explorer**: the first page instead of an icon.
- **Unsaved changes survive a crash or a power cut**: the next time you open BlackPDF it offers to bring them
  back. Password-protected documents and those over 200 MB are not covered yet.
- **PDF to Word**: an editable .docx that looks like the original, made on your computer.
- **Compare two versions** of a PDF side by side, with the changes marked.
- **Headers, footers and Bates numbering**. Page numbers and watermarks are shown on the document while you
  adjust them.
- **Fill in forms right on the page**, like in Acrobat.
- **Your own bookmarks**: add, rename and reorder them in the outline. Links and bookmarks jump to the exact
  spot, and hovering over a link inside the document shows where it leads.
- **Comments are private notes**: they are never printed or exported. One click shows what a note says next to
  it. Text boxes can have a background and a border, and all the shapes share one button.
- **More ways to read**: two pages, book mode, rotated view and presentation; search with options and a list
  of results; quick actions when you select text; and reopening the documents you had open last time.
- **Markdown files** (.md) open in their own reading view.
- **Measure 3D parts** in the units the part was designed in, with the exact geometry of STEP and IGES files.
- **Sharper printing**: text and lines at the printer's own resolution.
- **Faster with large documents** and sturdier with damaged PDFs, plus a long list of fixes.
- **A safer 3D reader**: a STEP or IGES file made with bad intent could run commands on your computer when
  you opened it. That is fixed. If you open 3D files from people you do not know, please update.

### New in 1.4.0

- **Sign with the certificates you already have, without looking for files**: like in Acrobat, BlackPDF finds
  them for you. On Windows, the ones installed in the system (also your ID card with the reader connected)
  and in Firefox; on Linux, the ones in Firefox, Chrome and Thunderbird and on cards with a reader; and the .pfx or .p12 files
  you have already used or keep in Downloads or Documents. The last one you used is already chosen, and the
  password or PIN is only asked for when needed.
- **Extract pages into separate PDFs**: one PDF per page (a 12-page document gives 12 PDFs) or one per range
  ("1-3, 5-6" gives two PDFs).

### New in 1.3.0

- **Measure in the 3D viewer, like in a CAD program**: move the cursor over the part and it recognises what is
  underneath: a corner, an edge, a circle or an arc, or a face. Click once to see its length, diameter, radius or
  area. Click a second one to see the distance between them, between the centres of two holes, the thickness
  between parallel faces, the angle and how far apart they are along X, Y and Z. Units come from the file
  (STEP, IGES, glTF, 3MF...) or you choose them. Saved images include the measurements.

### New in 1.1.0


- **Attachments**: see, open, save, add and remove the files a PDF carries inside, such as a 3D part or a
  spreadsheet sent along with a drawing. A paperclip with a counter tells you they are there.
- **3D parts in your PDFs**: insert STEP, IGES, STL, OBJ, 3MF, glTF, PRC or U3D models that anyone can rotate.
- **Measure to scale**: distances, perimeters and areas on drawings, using the drawing's own scale, a usual
  one (1:50, 1:100...) or one you calibrate with a known length.
- **Layers**: show or hide the layers of a drawing and choose which ones are visible when it opens.
- **Stamps** (Approved, Draft, Reviewed... in your language, with your name and the date) and **polygons**.
- **Tables to Excel or CSV**, with the numbers ready to add up.
- **Extract images** at their original quality.
- **Remove hidden data** before sharing: metadata, scripts, attachments and more.
- **Page labels** (i, ii, iii or A-101...) and editable document properties (title, author...).
- **Signed PDFs**: your comments are added without breaking the digital signatures.
- Click the active tool again to go back to selecting.

### Highlights

- Viewer with tabs, thumbnails, outline, search, night mode and split view.
- Organize, merge, split, alternate, extract, rotate, compress and convert PDFs.
- Annotations and threaded comments compatible with Acrobat; redaction.
- Digital signatures with your certificate (PAdES) and signature verification.
- Built-in OCR in four languages.
- 3D viewer for U3D and PRC models embedded in PDFs.
- Optional update notices (at most once a month, you choose on first launch): the Windows version and the AppImage update themselves.

---

**BlackPDF** es un visor y editor de PDF libre y gratuito que funciona sin conexión: tus documentos nunca salen de tu equipo.
Disponible en español, inglés, portugués y francés. El instalador de Windows aún no está firmado: si SmartScreen muestra un aviso,
pulsa **Más información** y **Ejecutar de todas formas**.

**Novedades de la 1.6.0**

- **Un asistente de IA, si lo quieres**: conecta el tuyo (Claude, cualquier servicio compatible con OpenAI o
  un modelo que funcione en tu equipo) y pídele las cosas con tus palabras: resumir, buscar algo, rellenar un
  formulario, numerar las páginas... También escribe y dibuja sobre el documento, por ejemplo para corregir
  un examen en rojo como lo haría un profesor. Solo trabaja sobre el documento que tienes abierto, cada cambio
  se puede deshacer y no se envía nada a ningún sitio hasta que tú lo configuras.
- **Editar el texto y las imágenes del propio PDF**: haz clic en un párrafo para reescribirlo en el sitio con
  su misma letra, moverlo, borrarlo o cambiarle el tamaño y el color. Las imágenes se mueven, se estiran, se
  giran, se sustituyen y se quitan.
- **Vista previa de cada PDF en el Explorador de archivos de Windows**: la primera página en vez de un icono.
- **Los cambios sin guardar sobreviven a un cierre inesperado o a un corte de luz**: la próxima vez que abras
  BlackPDF te ofrece recuperarlos. Los documentos protegidos con contraseña y los de más de 200 MB aún no.
- **PDF a Word**: un .docx editable y fiel al original, hecho en tu equipo.
- **Comparar dos versiones** de un PDF lado a lado, con los cambios marcados.
- **Encabezados, pies de página y numeración Bates**. Los números de página y la marca de agua se ven sobre el
  documento mientras los ajustas.
- **Rellenar formularios en la propia página**, como en Acrobat.
- **Tus propios marcadores**: añádelos, cámbiales el nombre y ordénalos en el índice. Los enlaces y los
  marcadores saltan al sitio exacto, y al pasar el ratón por un enlace interno se ve a dónde lleva.
- **Los comentarios son notas privadas**: nunca se imprimen ni se exportan. Con un clic, una nota muestra lo
  que dice junto a ella. Los cuadros de texto pueden llevar fondo y recuadro, y todas las formas están en un
  solo botón.
- **Más formas de leer**: dos páginas, modo libro, vista girada y presentación; búsqueda con opciones y lista
  de resultados; acciones rápidas al seleccionar texto; y reabrir los documentos que tenías abiertos la última vez.
- **Archivos Markdown** (.md) en su propia vista de lectura.
- **Medir piezas 3D** en las unidades en que se diseñaron, con la geometría exacta de los archivos STEP e IGES.
- **Impresión más nítida**: texto y líneas a la resolución de la impresora.
- **Más rápido con documentos grandes** y más resistente con PDF dañados, además de una larga lista de arreglos.
- **Lector 3D más seguro**: un archivo STEP o IGES hecho con mala intención podía ejecutar órdenes en tu
  equipo al abrirlo. Ya está arreglado. Si abres archivos 3D de gente que no conoces, actualiza.

**Llegó en la 1.4.0**

- **Firma con los certificados que ya tienes, sin buscar archivos**: como en Acrobat, BlackPDF los encuentra
  solo. En Windows, los instalados en el sistema (también tu DNIe con el lector conectado) y en Firefox; en
  Linux, los de Firefox, Chrome y Thunderbird y los de las tarjetas con lector; y los archivos .pfx o .p12 que ya hayas usado
  o tengas en Descargas o Documentos. El último que usaste ya está elegido, y la contraseña o el PIN solo se
  piden cuando hacen falta.
- **Extraer páginas en PDF separados**: un PDF por página (un documento de 12 páginas da 12 PDF) o uno por
  rango («1-3, 5-6» da dos PDF).

**Llegó en la 1.3.0**

- **Medir en el visor 3D como en un programa de CAD**: al pasar el cursor por la pieza reconoce lo que hay
  debajo: una esquina, una arista, una circunferencia o un arco, o una cara. Con un clic ves su longitud,
  diámetro, radio o área. Con un segundo, la distancia entre los dos, entre los centros de dos agujeros, el
  espesor entre caras paralelas, el ángulo y lo que se separan en X, Y y Z. Las unidades salen del archivo
  (STEP, IGES, glTF, 3MF...) o las eliges tú. La imagen guardada lleva las medidas.

**Llegó en la 1.1.0**

- **Archivos adjuntos**: ver, abrir, guardar, añadir y quitar los archivos que lleva un PDF dentro, como una pieza
  en 3D o una hoja de cálculo enviadas con un plano. Un clip con el número avisa de que están ahí.
- **Piezas 3D en tus PDF**: mete modelos STEP, IGES, STL, OBJ, 3MF, glTF, PRC o U3D que cualquiera puede girar.
- **Medir a escala**: distancias, perímetros y áreas en planos, con la escala del propio plano, una de las
  habituales (1:50, 1:100...) o una que calibras con una medida conocida.
- **Capas**: muestra u oculta las capas de un plano y elige cuáles se ven al abrirlo.
- **Sellos** (Aprobado, Borrador, Revisado... en tu idioma, con tu nombre y la fecha) y **polígonos**.
- **Tablas a Excel o CSV**, con los números listos para sumar.
- **Extraer imágenes** con su calidad original.
- **Limpiar datos ocultos** antes de compartir: metadatos, scripts, adjuntos y más.
- **Etiquetas de página** (i, ii, iii o A-101...) y propiedades del documento editables (título, autor...).
- **PDF firmados**: tus comentarios se añaden sin estropear las firmas digitales.
- Volver a pulsar la herramienta activa vuelve a seleccionar.

Además: visor con pestañas, miniaturas, índice, búsqueda, modo noche y vista dividida; organizar, unir, dividir, alternar,
extraer, girar, comprimir y convertir; anotaciones y comentarios compatibles con Acrobat; firma digital con certificado;
OCR en cuatro idiomas; visor 3D (U3D y PRC) y avisos opcionales de versiones nuevas (como mucho una vez al mes).
