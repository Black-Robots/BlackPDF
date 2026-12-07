"""Editar las imágenes del propio PDF: moverlas, cambiarles el tamaño, girarlas, cambiarlas por otra, sacarlas a
un archivo o quitarlas.

Todo en coordenadas *visibles* (`page.rect`). Una imagen está en la página porque el flujo de contenido la pinta
con un operador `Do` bajo una matriz; aquí se toca esa vez que se pinta, no el objeto de la imagen (que puede
estar repetido en otra página o en la misma: un logotipo):

- **Mover, estirar, girar**: se cambia la matriz con la que se pinta, en el sitio donde está en el flujo. La
  imagen no se vuelve a codificar (misma calidad, misma transparencia) y sigue en su capa: encima y debajo de lo
  mismo que antes. Si iba recortada (lo habitual al exportar de Word o de un navegador), el recorte va con ella.
- **Quitar**: se quita ese `Do`; si la página ya no la usa, también su entrada en los recursos, para que al
  guardar no quede dentro del archivo.
- **Cambiar por otra**: se añade la imagen nueva al documento y ese `Do` pasa a pintar la nueva, ajustada dentro
  del hueco de la anterior sin deformarse.

No se tocan las imágenes en línea (`BI … EI`) ni las que van dentro de un formulario XObject: se listan como no
editables.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pymupdf

from . import content_stream as stream
from .annotations import to_pdf_matrix
from .errors import ContentEditError, ImageReadError, WriteError

MIN_SIDE = 4.0
"""Lado mínimo de una imagen al cambiarle el tamaño, en puntos."""


@dataclass(frozen=True)
class ImageItem:
    """Una vez que la página pinta una imagen."""

    index: int
    """Su posición entre las imágenes que pinta el contenido de la página (-1: no es del contenido directo)."""
    xref: int
    name: str
    """Nombre con el que la página la llama en sus recursos."""
    rect: pymupdf.Rect
    """El recuadro que ocupa, en coordenadas visibles."""
    width: int = 0
    height: int = 0
    """Tamaño en píxeles."""
    editable: bool = True
    reason: str = ""
    """Por qué no se puede tocar: «form» (va dentro de un formulario) o «inline» (va escrita en el propio contenido)."""
    alpha: bool = False
    """Tiene transparencia (una máscara)."""


def _close(a: pymupdf.Rect, b: pymupdf.Rect, tolerance: float = 1.0) -> bool:
    return all(abs(u - v) <= tolerance for u, v in zip(a, b))


def _page_images(page: pymupdf.Page) -> dict[str, tuple]:
    """Nombre en los recursos de la página -> su entrada de `get_images` (solo las del contenido directo)."""
    return {entry[7]: entry for entry in page.get_images(full=True) if entry[-1] == 0}


def _load(page: pymupdf.Page) -> tuple[bytes, list[stream.Op], list[int]]:
    """El contenido de la página, sus operadores y cuáles de ellos pintan una imagen de los recursos."""
    data = stream.read(page)
    ops = stream.tokens(data)
    stream.annotate(ops)
    names = _page_images(page)
    found = [position for position, op in enumerate(ops)
             if op.name == "Do" and op.operands and op.operands[-1][1:].decode("latin-1") in names]
    return data, ops, found


def _visible_rect(page: pymupdf.Page, ctm: pymupdf.Matrix) -> pymupdf.Rect:
    """Dónde cae el cuadrado unidad de una imagen pintada con `ctm`, en coordenadas visibles."""
    to_visible = ~to_pdf_matrix(page)
    quad = pymupdf.Quad(pymupdf.Point(0, 0) * ctm * to_visible, pymupdf.Point(1, 0) * ctm * to_visible,
                        pymupdf.Point(0, 1) * ctm * to_visible, pymupdf.Point(1, 1) * ctm * to_visible)
    return quad.rect


def image_items(page: pymupdf.Page) -> list[ImageItem]:
    """Las imágenes que se ven en la página, en el orden en que se pintan."""
    doc = page.parent
    _data, ops, found = _load(page)
    names = _page_images(page)
    items: list[ImageItem] = []
    for index, position in enumerate(found):
        op = ops[position]
        name = op.operands[-1][1:].decode("latin-1")
        entry = names[name]
        items.append(ImageItem(index=index, xref=entry[0], name=name, rect=_visible_rect(page, op.ctm),
                               width=int(entry[2]), height=int(entry[3]), alpha=bool(entry[1])))
    # Las que no pinta el contenido directo: dentro de un formulario, o en línea.
    try:
        shown = page.get_image_info(xrefs=True)
    except (RuntimeError, ValueError):
        shown = []
    rotation = page.rotation_matrix
    for info in shown:
        rect = pymupdf.Rect(info["bbox"]) * rotation
        xref = int(info.get("xref") or 0)
        if any(item.xref == xref and _close(item.rect, rect) for item in items):
            continue
        reason = "form" if xref else "inline"
        if xref and doc.xref_get_key(xref, "Subtype")[1] != "/Image":
            continue
        items.append(ImageItem(index=-1, xref=xref, name="", rect=rect, width=int(info.get("width", 0)),
                               height=int(info.get("height", 0)), editable=False, reason=reason))
    return items


def image_item_at(items: list[ImageItem], point, tolerance: float = 1.0) -> ImageItem | None:
    """La imagen bajo el punto: la que se pinta la última (la de encima) de las más pequeñas."""
    x, y = point
    inside = [item for item in items if item.rect.x0 - tolerance <= x <= item.rect.x1 + tolerance
              and item.rect.y0 - tolerance <= y <= item.rect.y1 + tolerance]
    return min(inside, key=lambda item: item.rect.width * item.rect.height) if inside else None


def find_image(page: pymupdf.Page, item: ImageItem) -> ImageItem:
    """La misma imagen tal como está ahora en la página (al guardar, el documento puede renumerar sus objetos)."""
    for other in image_items(page):
        if other.index == item.index and other.name == item.name and _close(other.rect, item.rect):
            return other
    raise ContentEditError("la imagen ya no está en la página", reason="stale")


def _locate(page: pymupdf.Page, item: ImageItem) -> tuple[bytes, list[stream.Op], int]:
    """El operador que pinta `item` ahora; `ContentEditError` si la página ya no es la que era."""
    if not item.editable or item.index < 0:
        raise ContentEditError("esta imagen no se puede tocar", reason=item.reason or "form")
    data, ops, found = _load(page)
    if item.index >= len(found):
        raise ContentEditError("la imagen ya no está en la página", reason="stale")
    position = found[item.index]
    op = ops[position]
    same_name = op.operands[-1][1:].decode("latin-1") == item.name
    if not same_name or not _close(_visible_rect(page, op.ctm), item.rect):
        raise ContentEditError("la imagen ya no está en la página", reason="stale")
    return data, ops, position


def _transform(page: pymupdf.Page, item: ImageItem, change: pymupdf.Matrix) -> pymupdf.Rect:
    """Aplica a la imagen la transformación `change` (en coordenadas visibles) y devuelve su recuadro nuevo."""
    data, ops, position = _locate(page, item)
    begin, end = stream.group_of(ops, position)
    start_ctm = ops[begin].ctm
    if abs(start_ctm.a * start_ctm.d - start_ctm.b * start_ctm.c) < 1e-12:
        raise ContentEditError("la imagen está pintada con una matriz degenerada", reason="failed")
    matrix = to_pdf_matrix(page)
    in_pdf = ~matrix * change * matrix
    local = start_ctm * in_pdf * ~start_ctm
    follower = ops[begin + 1] if begin != end and begin + 1 < len(ops) else None
    if follower is not None and follower.name == "cm" and len(follower.operands) >= 6:
        # El bloque ya empieza poniendo una matriz: se cambia esa (así mover diez veces no anida diez bloques).
        try:
            current = pymupdf.Matrix(*[float(v) for v in follower.operands[-6:]])
        except ValueError as error:
            raise ContentEditError("matriz ilegible", reason="failed") from error
        text = (stream.matrix_text(current * local) + " cm").encode("latin-1")
        changes = [(follower.start, follower.end, text)]
    else:
        head = ("q " + stream.matrix_text(local) + " cm\n").encode("latin-1")
        changes = [(ops[begin].start, ops[begin].start, head), (ops[end].end, ops[end].end, b"\nQ")]
    stream.write(page, stream.splice(data, changes))
    after = image_items(page)
    expected = (item.rect.quad * change).rect
    if item.index >= len(after) or not _close(after[item.index].rect, expected):
        raise ContentEditError("la imagen no ha quedado donde debía", reason="failed")
    return after[item.index].rect


def move_image(page: pymupdf.Page, item: ImageItem, dx: float, dy: float) -> pymupdf.Rect:
    """Mueve la imagen (dx, dy) puntos."""
    return _transform(page, item, pymupdf.Matrix(1, 0, 0, 1, dx, dy))


def resize_image(page: pymupdf.Page, item: ImageItem, rect: pymupdf.Rect) -> pymupdf.Rect:
    """Deja la imagen ocupando `rect` (la mueve y la estira lo que haga falta)."""
    target = pymupdf.Rect(rect).normalize()
    old = item.rect
    if old.width < 1e-6 or old.height < 1e-6 or target.width < MIN_SIDE or target.height < MIN_SIDE:
        raise ContentEditError("imagen demasiado pequeña", reason="failed")
    sx, sy = target.width / old.width, target.height / old.height
    change = pymupdf.Matrix(sx, 0, 0, sy, target.x0 - old.x0 * sx, target.y0 - old.y0 * sy)
    return _transform(page, item, change)


def rotate_image(page: pymupdf.Page, item: ImageItem, clockwise: bool = True) -> pymupdf.Rect:
    """Gira la imagen 90° sobre su centro, en el sentido de las agujas del reloj (o al contrario)."""
    center = (item.rect.tl + item.rect.br) / 2
    turn = pymupdf.Matrix(0, 1, -1, 0, 0, 0) if clockwise else pymupdf.Matrix(0, -1, 1, 0, 0, 0)
    change = pymupdf.Matrix(1, 0, 0, 1, -center.x, -center.y) * turn * pymupdf.Matrix(1, 0, 0, 1, center.x, center.y)
    return _transform(page, item, change)


def _forget_unused(page: pymupdf.Page, name: str) -> None:
    """Si el contenido de la página ya no pinta `name`, lo quita de sus recursos."""
    _data, ops, _found = _load(page)
    wanted = ("/" + name).encode("latin-1")
    if any(op.name == "Do" and op.operands and op.operands[-1] == wanted for op in ops):
        return
    from pymupdf import mupdf

    stream.own_resources(page)
    obj = pymupdf._as_pdf_page(page.this).obj()
    resources = mupdf.pdf_dict_get(obj, mupdf.PDF_ENUM_NAME_Resources)
    xobjects = mupdf.pdf_dict_get(resources, mupdf.PDF_ENUM_NAME_XObject)
    if xobjects.m_internal:
        mupdf.pdf_dict_dels(xobjects, name)


def delete_image(page: pymupdf.Page, item: ImageItem) -> None:
    """Quita la imagen de la página (esa vez que se pinta; las demás, si las hay, se quedan)."""
    data, ops, position = _locate(page, item)
    begin, end = stream.group_of(ops, position)
    stream.write(page, stream.splice(data, [(ops[begin].start, ops[end].end, b"")]))
    _forget_unused(page, item.name)


def replace_image(page: pymupdf.Page, item: ImageItem, path: str) -> pymupdf.Rect:
    """Cambia la imagen por la del archivo `path`, dentro del hueco que ocupaba y sin deformarla. Solo cambia esa
    vez que se pinta: si la misma imagen sale en otro sitio, allí sigue la de antes."""
    _locate(page, item)  # antes de añadir nada: que la imagen siga ahí
    try:
        probe = pymupdf.Pixmap(str(path))
        width, height = probe.width, probe.height
        probe = None
    except Exception as error:
        raise ImageReadError(str(error), path=str(path)) from error
    if width < 1 or height < 1:
        raise ImageReadError("imagen vacía", path=str(path))
    before = set(_page_images(page))
    try:
        new_xref = page.insert_image(pymupdf.Rect(0, 0, 1, 1), filename=str(path))
    except Exception as error:
        raise ImageReadError(str(error), path=str(path)) from error
    names = _page_images(page)
    new_name = next((name for name, entry in names.items() if entry[0] == new_xref and name not in before), None)
    if new_name is None:
        new_name = next((name for name, entry in names.items() if entry[0] == new_xref), None)
    if new_name is None:
        raise ContentEditError("no se ha podido añadir la imagen", reason="failed")
    data, ops, found = _load(page)
    # insert_image la ha pintado al final: ese dibujo sobra.
    last = found[-1]
    begin, end = stream.group_of(ops, last)
    changes = [(ops[begin].start, ops[end].end, b"")]
    target = ops[found[item.index]]
    # Dentro del cuadrado de la anterior, centrada y con su proporción.
    ctm = target.ctm
    side_x = (ctm.a ** 2 + ctm.b ** 2) ** 0.5
    side_y = (ctm.c ** 2 + ctm.d ** 2) ** 0.5
    if side_x < 1e-9 or side_y < 1e-9:
        raise ContentEditError("la imagen está pintada con una matriz degenerada", reason="failed")
    ratio = width / height
    if side_x / side_y > ratio:
        sx, sy = side_y * ratio / side_x, 1.0
    else:
        sx, sy = 1.0, side_x / ratio / side_y
    fit = pymupdf.Matrix(sx, 0, 0, sy, (1 - sx) / 2, (1 - sy) / 2)
    text = "q %s cm /%s Do Q" % (stream.matrix_text(fit), new_name)
    changes.append((target.start, target.end, text.encode("latin-1")))
    stream.write(page, stream.splice(data, changes))
    _forget_unused(page, item.name)
    after = image_items(page)
    if item.index >= len(after) or after[item.index].xref != new_xref:
        raise ContentEditError("la imagen no se ha cambiado", reason="failed")
    return after[item.index].rect


def image_extension(page: pymupdf.Page, item: ImageItem) -> str:
    """La extensión con la que la imagen se guarda tal cual está, sin recodificarla: «jpg» o, si no, «png»."""
    doc = page.parent
    item = find_image(page, item)
    if not item.xref:
        return "png"
    try:
        info = doc.extract_image(item.xref)
    except (RuntimeError, ValueError):
        return "png"
    if info and info.get("ext") in ("jpeg", "jpg") and not info.get("smask") and info.get("colorspace") in (1, 3):
        return "jpg"
    return "png"


def extract_image(page: pymupdf.Page, item: ImageItem, path: str) -> str:
    """Guarda la imagen en `path`. Un JPEG guardado como .jpg sale tal cual está en el PDF; lo demás se convierte
    (a PNG con su transparencia, o a JPEG sobre blanco). Devuelve la ruta."""
    doc = page.parent
    item = find_image(page, item)
    if not item.xref:
        raise ContentEditError("esta imagen no se puede sacar", reason=item.reason or "inline")
    target = Path(path)
    suffix = target.suffix.lower().lstrip(".")
    try:
        if suffix in ("jpg", "jpeg") and image_extension(page, item) == "jpg":
            data = doc.extract_image(item.xref)["image"]
        else:
            pixmap = pymupdf.Pixmap(doc, item.xref)
            kind, value = doc.xref_get_key(item.xref, "SMask")
            if kind == "xref":
                if pixmap.colorspace is not None and pixmap.colorspace.n > 3:
                    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pixmap)
                if pixmap.alpha:
                    pixmap = pymupdf.Pixmap(pixmap, 0)
                pixmap = pymupdf.Pixmap(pixmap, pymupdf.Pixmap(doc, int(value.split()[0])))
            elif pixmap.colorspace is None or pixmap.colorspace.n > 3:
                pixmap = pymupdf.Pixmap(pymupdf.csRGB, pixmap)
            if suffix in ("jpg", "jpeg"):
                if pixmap.alpha:  # un JPEG no tiene transparencia: sobre blanco
                    with pymupdf.open() as scratch:
                        sheet = scratch.new_page(width=pixmap.width, height=pixmap.height)
                        sheet.insert_image(sheet.rect, pixmap=pixmap)
                        pixmap = sheet.get_pixmap(alpha=False)
                data = pixmap.tobytes("jpeg", jpg_quality=92)
            else:
                data = pixmap.tobytes("png")
    except (RuntimeError, ValueError) as error:
        raise ContentEditError(str(error), reason="failed") from error
    try:
        target.write_bytes(data)
    except OSError as error:
        raise WriteError(str(error), path=str(target)) from error
    return str(target)
