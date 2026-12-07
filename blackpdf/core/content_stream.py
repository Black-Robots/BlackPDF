"""El flujo de contenido de una página, operador a operador.

Lo justo para tocar una imagen sin rehacer la página: saber dónde está cada operador, con qué matriz se
dibuja y dentro de qué bloque `q … Q` va, y volver a escribir el flujo cambiando solo esos bytes. El texto
no se toca aquí (eso lo hace MuPDF, que sabe medir cada letra): ver `content_edit`.
"""

from __future__ import annotations

from dataclasses import dataclass

import pymupdf

_SPACE = b"\x00\t\n\x0c\r "
_DELIMITERS = b"()<>[]{}/%"
_PAINT = frozenset(("S", "s", "f", "F", "f*", "B", "B*", "b", "b*", "sh", "Do", "BI", "Tj", "TJ", "'", '"'))
"""Operadores que pintan algo."""
_STATE = frozenset(("cm", "w", "J", "j", "M", "d", "ri", "i", "gs", "g", "G", "rg", "RG", "k", "K", "cs", "CS", "sc",
                    "SC", "scn", "SCN", "W", "W*", "Tf", "Tc", "Tw", "Tz", "TL", "Tr", "Ts"))
"""Operadores que dejan cambiado el estado gráfico para lo que venga después."""


def identity() -> pymupdf.Matrix:
    return pymupdf.Matrix(1, 0, 0, 1, 0, 0)


@dataclass
class Op:
    """Un operador con sus operandos, y dónde está en el flujo."""

    name: str
    operands: list[bytes]
    start: int
    """Donde empieza su primer operando (o el operador, si no lleva)."""
    end: int
    """Justo después del operador."""
    depth: int = 0
    """Cuántos `q` hay abiertos al llegar a él."""
    ctm: pymupdf.Matrix | None = None
    """Matriz con la que se pinta (solo en los que pintan y en `q`)."""


def _skip_string(data: bytes, pos: int) -> int:
    depth = 1
    pos += 1
    size = len(data)
    while pos < size and depth:
        char = data[pos]
        if char == 0x5C:  # barra invertida: lo siguiente va tal cual
            pos += 1
        elif char == 0x28:
            depth += 1
        elif char == 0x29:
            depth -= 1
        pos += 1
    return pos


def _skip_inline_image(data: bytes, pos: int) -> int:
    """De justo después de `ID` hasta después del `EI` que cierra la imagen."""
    size = len(data)
    while True:
        found = data.find(b"EI", pos)
        if found < 0:
            return size
        before = found == 0 or data[found - 1] in _SPACE
        after = found + 2 >= size or data[found + 2] in _SPACE or data[found + 2] in _DELIMITERS
        if before and after:
            return found + 2
        pos = found + 2


def tokens(data: bytes) -> list[Op]:
    """Los operadores del flujo, en orden. Un flujo dañado se lee hasta donde se pueda."""
    result: list[Op] = []
    operands: list[bytes] = []
    first = -1
    pos, size = 0, len(data)
    nesting = 0
    """Dentro de `[ ]` o `<< >>`: lo que hay son operandos, no operadores."""
    group_start = -1
    while pos < size:
        char = data[pos]
        if char in _SPACE:
            pos += 1
            continue
        start = pos
        if char == 0x25:  # % comentario
            while pos < size and data[pos] not in b"\r\n":
                pos += 1
            continue
        if char == 0x28:
            pos = _skip_string(data, pos)
        elif char == 0x3C and data[pos:pos + 2] == b"<<":
            nesting += 1
            pos += 2
            if nesting == 1:
                group_start = start
            continue
        elif char == 0x3E and data[pos:pos + 2] == b">>":
            nesting = max(0, nesting - 1)
            pos += 2
            if nesting == 0 and group_start >= 0:
                if first < 0:
                    first = group_start
                operands.append(data[group_start:pos])
                group_start = -1
            continue
        elif char == 0x3C:
            close = data.find(b">", pos)
            pos = size if close < 0 else close + 1
        elif char == 0x5B:
            nesting += 1
            pos += 1
            if nesting == 1:
                group_start = start
            continue
        elif char == 0x5D:
            nesting = max(0, nesting - 1)
            pos += 1
            if nesting == 0 and group_start >= 0:
                if first < 0:
                    first = group_start
                operands.append(data[group_start:pos])
                group_start = -1
            continue
        elif char == 0x2F:
            pos += 1
            while pos < size and data[pos] not in _SPACE and data[pos] not in _DELIMITERS:
                pos += 1
        else:
            while pos < size and data[pos] not in _SPACE and data[pos] not in _DELIMITERS:
                pos += 1
            if pos == start:  # un delimitador suelto (`)`, `}`...): se salta
                pos += 1
                continue
        if nesting:
            continue
        token = data[start:pos]
        head = token[:1]
        if head in (b"/", b"(", b"<") or head.isdigit() or head in (b"+", b"-", b".") or token in (b"true", b"false", b"null"):
            if first < 0:
                first = start
            operands.append(token)
            continue
        name = token.decode("latin-1")
        if name == "ID":  # los datos de una imagen en línea: hasta su EI, todo es un solo operador «BI»
            pos = _skip_inline_image(data, pos)
            begin = next((i for i in range(len(result) - 1, -1, -1) if result[i].name == "BI"), None)
            if begin is not None:
                opened = result[begin]
                del result[begin:]
                result.append(Op("BI", [], opened.start, pos))
            operands, first = [], -1
            continue
        result.append(Op(name, operands, first if first >= 0 else start, pos))
        operands, first = [], -1
    return result


def _matrix(operands: list[bytes]) -> pymupdf.Matrix | None:
    try:
        values = [float(v) for v in operands[-6:]]
    except ValueError:
        return None
    return pymupdf.Matrix(*values) if len(values) == 6 else None


def annotate(ops: list[Op]) -> None:
    """Pone en cada operador la profundidad de `q` y, en los que pintan, la matriz con la que lo hacen."""
    stack: list[pymupdf.Matrix] = []
    ctm = identity()
    for op in ops:
        op.depth = len(stack)
        if op.name == "q":
            op.ctm = pymupdf.Matrix(ctm)
            stack.append(pymupdf.Matrix(ctm))
        elif op.name == "Q":
            if stack:
                ctm = stack.pop()
            op.depth = len(stack)
        elif op.name == "cm":
            matrix = _matrix(op.operands)
            if matrix is not None:
                ctm = matrix * ctm
        elif op.name in _PAINT:
            op.ctm = pymupdf.Matrix(ctm)


def needs_wrap(ops: list[Op]) -> bool:
    """Si lo que se añada detrás heredaría un estado gráfico cambiado (una matriz, un recorte, un color...) o un
    `q` sin cerrar: entonces hay que envolver lo que hay en `q … Q` antes de añadir nada."""
    depth = 0
    for op in ops:
        if op.name == "q":
            depth += 1
        elif op.name == "Q":
            if depth == 0:
                return True
            depth -= 1
        elif depth == 0 and op.name in _STATE:
            return True
    return depth != 0


def group_of(ops: list[Op], index: int) -> tuple[int, int]:
    """El bloque `q … Q` más grande que rodea al operador `index` sin pintar nada más (su recorte, su
    transparencia...): (primer operador, último). Si no hay ninguno, el propio operador."""
    opened: list[int] = []
    blocks: list[tuple[int, int]] = []
    for position, op in enumerate(ops):
        if op.name == "q":
            opened.append(position)
        elif op.name == "Q" and opened:
            begin = opened.pop()
            if begin < index < position:
                blocks.append((begin, position))
    best = (index, index)
    for begin, end in blocks:  # de dentro afuera
        painted = sum(1 for op in ops[begin:end + 1] if op.name in _PAINT)
        if painted != 1:
            break
        best = (begin, end)
    return best


def number(value: float, digits: int = 5) -> str:
    """Un número como se escribe en un flujo: sin notación científica ni ceros de más."""
    text = f"{value:.{digits}f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def matrix_text(matrix: pymupdf.Matrix) -> str:
    return " ".join(number(v) for v in matrix)


def splice(data: bytes, changes: list[tuple[int, int, bytes]]) -> bytes:
    """`data` con cada tramo (inicio, fin) cambiado por sus bytes. Los tramos no se pisan."""
    out: list[bytes] = []
    last = 0
    for start, end, replacement in sorted(changes, key=lambda change: change[0]):
        out.append(data[last:start])
        out.append(replacement)
        last = end
    out.append(data[last:])
    return b"".join(out)


# ---------- el contenido de una página ----------
def read(page: pymupdf.Page) -> bytes:
    """Todo el contenido de la página, sus flujos uno tras otro."""
    doc = page.parent
    return b"\n".join(doc.xref_stream(xref) or b"" for xref in page.get_contents())


def write(page: pymupdf.Page, data: bytes) -> int:
    """Deja `data` como único contenido de la página, en un flujo nuevo: los de antes no se tocan, porque otra
    página puede estar usándolos (una copia de esta, por ejemplo). Devuelve su xref."""
    doc = page.parent
    xref = doc.get_new_xref()
    doc.update_object(xref, "<<>>")
    doc.update_stream(xref, data)
    doc.xref_set_key(page.xref, "Contents", f"{xref} 0 R")
    if getattr(page, "_image_info", None) is not None:
        page._image_info = None  # PyMuPDF guarda la lista de imágenes de la página: ya no vale
    return xref


def wrapped(data: bytes) -> bytes:
    """`data` de forma que lo que se añada detrás se pinte con el estado gráfico de partida."""
    return b"q\n" + data + b"\nQ\n" if needs_wrap(tokens(data)) else data


def append(page: pymupdf.Page, data: bytes) -> int:
    """Añade `data` al final del contenido (encima de lo que hay)."""
    return write(page, wrapped(read(page)) + b"\n" + data)


def own_resources(page: pymupdf.Page) -> None:
    """Hace propios de la página sus recursos y su lista de XObject: así se les puede quitar una entrada sin
    tocar los de otras páginas que los compartan."""
    from pymupdf import mupdf

    obj = pymupdf._as_pdf_page(page.this).obj()
    resources = mupdf.pdf_dict_get_inheritable(obj, mupdf.PDF_ENUM_NAME_Resources)
    if not resources.m_internal:
        return
    own = mupdf.pdf_copy_dict(resources)
    mupdf.pdf_dict_put(obj, mupdf.PDF_ENUM_NAME_Resources, own)
    xobjects = mupdf.pdf_dict_get(own, mupdf.PDF_ENUM_NAME_XObject)
    if xobjects.m_internal:
        mupdf.pdf_dict_put(own, mupdf.PDF_ENUM_NAME_XObject, mupdf.pdf_copy_dict(xobjects))
