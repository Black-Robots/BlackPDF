"""Comparar dos versiones de un PDF y decir qué ha cambiado.

1. Se emparejan las páginas aunque se hayan insertado o quitado páginas en medio: primero las de
   texto idéntico, y entre ellas las más parecidas (palabras en común o, sin texto, la imagen).
2. El texto se compara palabra a palabra en todo el documento de una vez, así que los cambios de
   espacios, de saltos de línea o un párrafo que pasa a la página siguiente no cuentan como cambio.
3. Imágenes y dibujos: cada pareja de páginas se renderiza a baja resolución, con el texto tapado
   (ya lo compara el paso anterior), y las zonas de píxeles distintos son los cambios.

Todo va en coordenadas visibles (`page.rect`, ya girada). El resultado solo tiene tipos simples:
vuelve sin problemas del subproceso en el que se ejecuta.
"""

from __future__ import annotations

import difflib
import hashlib
import math
import unicodedata
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field

import pymupdf

from .document import PdfSource, open_pdf
from .progress import ProgressCallback, report

ADDED = "added"
REMOVED = "removed"
CHANGED = "changed"
VISUAL = "visual"
PAGE_ADDED = "page_added"
PAGE_REMOVED = "page_removed"
PAGE_ROTATED = "page_rotated"
PAGE_RESIZED = "page_resized"
KINDS = (CHANGED, ADDED, REMOVED, VISUAL, PAGE_ADDED, PAGE_REMOVED, PAGE_ROTATED, PAGE_RESIZED)
SIZE_TOLERANCE = 1.0
"""Diferencia de tamaño de página (en puntos) que no cuenta: redondeos de quien hizo el PDF."""

Box = tuple[int, float, float, float, float]
"""(página, x0, y0, x1, y1) en coordenadas visibles de esa página."""

MATCH_THRESHOLD = 0.3
"""Semejanza mínima (0-1) para considerar que dos páginas son la misma con cambios."""
MIN_WORDS = 3
"""Con menos palabras, una página se compara por su aspecto y no por su texto."""
THUMB = 32
"""Lado de la miniatura con la que se comparan las páginas sin texto."""
VISUAL_ZOOM = 0.5
"""Resolución de la comparación de píxeles (36 ppp: un píxel son dos puntos)."""
CELL = 4
"""Lado, en píxeles, de las celdas en las que se agrupan los píxeles distintos (8 pt)."""
PIXEL_TOLERANCE = 40
"""Diferencia de un canal de color (0-255) a partir de la cual un píxel ha cambiado: el suavizado no cuenta."""
MAX_REGIONS = 8
"""Más zonas distintas en una página que estas se dan como un solo cambio."""
SNIPPET = 160
"""Caracteres del texto de cada cambio que se guardan para la lista."""
DIRECT_DIFF = 2_000_000
"""Por debajo de este producto de longitudes, difflib compara directamente; por encima, por anclas."""


@dataclass
class Change:
    """Un cambio. `old` y `new` son sus zonas en cada versión (vacío si en esa versión no está)."""

    kind: str
    old: list[Box] = field(default_factory=list)
    new: list[Box] = field(default_factory=list)
    old_text: str = ""
    new_text: str = ""
    old_mark: Box | None = None
    """En lo añadido: dónde estaría en la versión anterior (una línea fina)."""
    new_mark: Box | None = None
    """En lo eliminado: dónde estaba, en la versión nueva."""

    @property
    def old_page(self) -> int | None:
        box = self.old[0] if self.old else self.old_mark
        return box[0] if box else None

    @property
    def new_page(self) -> int | None:
        box = self.new[0] if self.new else self.new_mark
        return box[0] if box else None


@dataclass
class Comparison:
    old_count: int
    new_count: int
    pairs: list[tuple[int | None, int | None]]
    """Páginas emparejadas en orden: (anterior, nueva); None si la página solo está en una versión."""
    changes: list[Change]
    visual: bool = True
    """Si se compararon también las imágenes y los dibujos."""

    @property
    def identical(self) -> bool:
        return not self.changes

    def counts(self) -> dict[str, int]:
        counts = dict.fromkeys(KINDS, 0)
        for change in self.changes:
            counts[change.kind] += 1
        return counts

    def row_of(self, change: Change) -> int:
        """Fila de `pairs` en la que está el cambio."""
        rows = self._rows()
        if change.new_page is not None and ("new", change.new_page) in rows:
            return rows[("new", change.new_page)]
        if change.old_page is not None and ("old", change.old_page) in rows:
            return rows[("old", change.old_page)]
        return 0

    def changed_pages(self) -> int:
        """Páginas (parejas) con algún cambio."""
        return len({self.row_of(change) for change in self.changes})

    def _rows(self) -> dict[tuple[str, int], int]:
        rows = getattr(self, "_row_cache", None)
        if rows is None:
            rows = {}
            for row, (old, new) in enumerate(self.pairs):
                if old is not None:
                    rows[("old", old)] = row
                if new is not None:
                    rows[("new", new)] = row
            self._row_cache = rows
        return rows

    def counterpart(self, page: int, from_old: bool) -> int:
        """Página de la otra versión que va con `page` (la más cercana si no tiene pareja)."""
        other = 1 if from_old else 0
        rows = self._rows()
        row = rows.get(("old" if from_old else "new", page))
        if row is None:
            return 0
        for distance in range(len(self.pairs)):
            for candidate in (row - distance, row + distance):
                if 0 <= candidate < len(self.pairs) and self.pairs[candidate][other] is not None:
                    return self.pairs[candidate][other]
        return 0

    def __getstate__(self):
        state = dict(self.__dict__)
        state.pop("_row_cache", None)
        return state


# ======================================================================
# Texto
# ======================================================================
@dataclass
class _Words:
    """Palabras de un documento en orden, con su posición."""

    keys: list[str] = field(default_factory=list)
    """Palabra normalizada: lo que se compara."""
    texts: list[str] = field(default_factory=list)
    pages: list[int] = field(default_factory=list)
    rects: list[tuple] = field(default_factory=list)
    """Una o dos cajas (x0, y0, x1, y1, línea): dos si la palabra estaba partida con guion al final de
    línea. La línea es un número global del documento."""
    page_start: list[int] = field(default_factory=list)


def _normalize(text: str) -> str:
    # NFKC: las ligaduras («ﬁ») y los espacios raros cuentan como lo que son.
    return unicodedata.normalize("NFKC", text).replace("\xad", "").strip()


def _page_words(page: pymupdf.Page, index: int, out: _Words, line_base: int) -> int:
    """Añade las palabras de la página a `out`. Devuelve el siguiente número de línea libre."""
    matrix = page.rotation_matrix
    rotated = page.rotation != 0
    raw = page.get_text("words", sort=False)
    line_ids: dict[tuple[int, int], int] = {}
    words = []
    for x0, y0, x1, y1, text, block, line, _number in raw:
        key = _normalize(text)
        if not key:
            continue
        if rotated:
            rect = pymupdf.Rect(x0, y0, x1, y1) * matrix
            x0, y0, x1, y1 = rect.x0, rect.y0, rect.x1, rect.y1
        line_id = line_ids.setdefault((block, line), line_base + len(line_ids))
        words.append([key, text, line_id, (x0, y0, x1, y1, line_id)])
    position = 0
    while position < len(words):
        key, text, line_id, rect = words[position]
        rects = (rect,)
        following = words[position + 1] if position + 1 < len(words) else None
        # «compara-» al final de una línea y «ción» al principio de la siguiente: es una palabra.
        if (following is not None and len(key) > 1 and key[-1] in "-\u2010" and following[2] != line_id
                and following[0][:1].islower()):
            key = key[:-1] + following[0]
            text = text[:-1] + following[1] if text[-1:] in "-\u2010" else text + following[1]
            rects = (rect, following[3])
            position += 1
        out.keys.append(key)
        out.texts.append(text)
        out.pages.append(index)
        out.rects.append(rects)
        position += 1
    return line_base + len(line_ids)


def _longest_increasing(pairs: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Subsecuencia más larga creciente en el segundo valor (los pares ya van ordenados por el primero)."""
    tails: list[int] = []
    tails_index: list[int] = []
    previous = [-1] * len(pairs)
    for index, (_, value) in enumerate(pairs):
        slot = bisect_left(tails, value)
        if slot == len(tails):
            tails.append(value)
            tails_index.append(index)
        else:
            tails[slot] = value
            tails_index[slot] = index
        previous[index] = tails_index[slot - 1] if slot else -1
    result = []
    index = tails_index[-1] if tails_index else -1
    while index >= 0:
        result.append(pairs[index])
        index = previous[index]
    return result[::-1]


def _diff(a: list[str], b: list[str], sync: list[tuple[int, int]] = ()) -> list[tuple[str, int, int, int, int]]:
    """Operaciones de difflib (equal/replace/delete/insert) entre dos listas largas de palabras.

    difflib es cuadrático en lo que no coincide: con documentos enteros se parte antes el problema
    por palabras que salen una sola vez en cada versión (anclas, como el «patience diff»), y solo
    se le pasan los tramos entre anclas. Si en un tramo grande no hay anclas (un vocabulario muy
    repetitivo), se corta por `sync`: posiciones que se corresponden en las dos versiones (el
    principio de cada pareja de páginas).
    """
    out: list[tuple[str, int, int, int, int]] = []
    sync = sorted(sync)
    sync_a = [i for i, _ in sync]

    def emit(tag: str, i1: int, i2: int, j1: int, j2: int) -> None:
        if i1 == i2 and j1 == j2:
            return
        if out and out[-1][0] == tag:
            last = out[-1]
            if last[2] == i1 and last[4] == j1:
                out[-1] = (tag, last[1], i2, last[3], j2)
                return
        out.append((tag, i1, i2, j1, j2))

    def solve(alo: int, ahi: int, blo: int, bhi: int, depth: int) -> None:
        start_a, start_b = alo, blo
        while alo < ahi and blo < bhi and a[alo] == b[blo]:
            alo += 1
            blo += 1
        emit("equal", start_a, alo, start_b, blo)
        end_a, end_b = ahi, bhi
        while ahi > alo and bhi > blo and a[ahi - 1] == b[bhi - 1]:
            ahi -= 1
            bhi -= 1
        if alo == ahi or blo == bhi:
            emit("delete" if alo < ahi else "insert", alo, ahi, blo, bhi)
        elif (ahi - alo) * (bhi - blo) <= DIRECT_DIFF:
            matcher = difflib.SequenceMatcher(None, a[alo:ahi], b[blo:bhi], autojunk=False)
            for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                emit(tag, alo + i1, alo + i2, blo + j1, blo + j2)
        else:
            anchors = _unique_anchors(alo, ahi, blo, bhi) if depth < 8 else []
            if anchors:
                i, j = alo, blo
                for anchor_a, anchor_b in anchors:
                    solve(i, anchor_a, j, anchor_b, depth + 1)
                    emit("equal", anchor_a, anchor_a + 1, anchor_b, anchor_b + 1)
                    i, j = anchor_a + 1, anchor_b + 1
                solve(i, ahi, j, bhi, depth + 1)
            else:
                cuts = [(i, j) for i, j in sync[bisect_left(sync_a, alo + 1):bisect_left(sync_a, ahi)]
                        if blo < j < bhi]
                if cuts:
                    i, j = alo, blo
                    for cut_a, cut_b in cuts + [(ahi, bhi)]:
                        if cut_a > i and cut_b > j or (cut_a, cut_b) == (ahi, bhi):
                            solve(i, cut_a, j, cut_b, depth + 1)
                            i, j = cut_a, cut_b
                else:
                    matcher = difflib.SequenceMatcher(None, a[alo:ahi], b[blo:bhi], autojunk=True)
                    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                        emit(tag, alo + i1, alo + i2, blo + j1, blo + j2)
        emit("equal", ahi, end_a, bhi, end_b)

    def _unique_anchors(alo: int, ahi: int, blo: int, bhi: int) -> list[tuple[int, int]]:
        count_a = Counter(a[alo:ahi])
        count_b = Counter(b[blo:bhi])
        where_b = {}
        for j in range(blo, bhi):
            key = b[j]
            if count_b[key] == 1 and count_a.get(key) == 1:
                where_b[key] = j
        return _longest_increasing([(i, where_b[a[i]]) for i in range(alo, ahi) if a[i] in where_b])

    solve(0, len(a), 0, len(b), 0)
    return out


def _slide(opcodes: list[tuple], a: list[str], b: list[str], pages_a: list[int], pages_b: list[int]) -> list[tuple]:
    """Coloca cada bloque solo borrado o solo añadido donde menos páginas toque.

    Con palabras repetidas un bloque puede correrse sin cambiar el resultado: borrar «2. ... Cláusula»
    o «Cláusula 2. ...» es lo mismo. difflib elige cualquiera; aquí se prefiere el que no cruza de
    página (y, a igualdad, el que empieza al principio de una), para no partir una página borrada en
    dos cambios; después, el que empieza una frase («La tasa ... el arrendatario.» mejor que
    «arrendatario. La tasa ... el»).
    """
    ops = [list(op) for op in opcodes]
    for k, op in enumerate(ops):
        if op[0] not in ("delete", "insert"):
            continue
        before = ops[k - 1] if k > 0 and ops[k - 1][0] == "equal" else None
        after = ops[k + 1] if k + 1 < len(ops) and ops[k + 1][0] == "equal" else None
        if before is None and after is None:
            continue
        seq, pages, lo, hi = (a, pages_a, op[1], op[2]) if op[0] == "delete" else (b, pages_b, op[3], op[4])

        def cost(shift: int):
            start, end = lo + shift, hi + shift
            starts_page = start == 0 or pages[start - 1] != pages[start]
            starts_sentence = start == 0 or seq[start - 1][-1:] in ".;:!?"
            return pages[end - 1] - pages[start], not starts_page, not starts_sentence, abs(shift)

        best, best_cost = 0, cost(0)
        room = before[2] - before[1] if before else 0
        shift = 0
        while -shift < room and seq[lo + shift - 1] == seq[hi + shift - 1]:
            shift -= 1
            if cost(shift) < best_cost:
                best, best_cost = shift, cost(shift)
        room = after[2] - after[1] if after else 0
        shift = 0
        while shift < room and seq[lo + shift] == seq[hi + shift]:
            shift += 1
            if cost(shift) < best_cost:
                best, best_cost = shift, cost(shift)
        if best:
            for index in (1, 2, 3, 4):
                op[index] += best
            if before:
                before[2] += best
                before[4] += best
            if after:
                after[1] += best
                after[3] += best
    # Los tramos iguales se rehacen entre los distintos: al correr un bloque hasta el principio o el
    # final no hay vecino que alargar, y lo que deja libre también es igual.
    result: list[tuple] = []
    i = j = 0
    for op in ops:
        if op[0] == "equal":
            continue
        if op[1] > i or op[3] > j:
            result.append(("equal", i, op[1], j, op[3]))
        result.append(tuple(op))
        i, j = op[2], op[4]
    if i < len(a) or j < len(b):
        result.append(("equal", i, len(a), j, len(b)))
    return result


def _snippet(texts: list[str]) -> str:
    text = " ".join(texts)
    return text if len(text) <= SNIPPET else text[: SNIPPET - 1].rstrip() + "…"


def _line_boxes(words: _Words, indexes: range | list[int]) -> list[Box]:
    """Cajas de las palabras, unidas por líneas: una caja por trozo de línea."""
    boxes: list[Box] = []
    current_line = None
    for index in indexes:
        for x0, y0, x1, y1, line in words.rects[index]:
            if line == current_line:
                page, bx0, by0, bx1, by1 = boxes[-1]
                boxes[-1] = (page, min(bx0, x0), min(by0, y0), max(bx1, x1), max(by1, y1))
            else:
                boxes.append((words.pages[index], x0, y0, x1, y1))
                current_line = line
    return boxes


def _mark(words: _Words, position: int) -> Box | None:
    """Una línea fina donde iría algo insertado delante de la palabra `position`."""
    if not words.keys:
        return None
    if position > 0:
        x0, y0, x1, y1, _line = words.rects[position - 1][-1]
        return (words.pages[position - 1], x1, y0, x1, y1)
    x0, y0, x1, y1, _line = words.rects[0][0]
    return (words.pages[0], x0, y0, x0, y1)


# ======================================================================
# Páginas
# ======================================================================
@dataclass
class _PageInfo:
    words: frozenset
    count: int
    key: str
    rotation: int
    size: tuple[float, float]
    thumb: bytes = b""
    """Miniatura en gris: para emparejar páginas sin texto (o con texto solo en una versión, como un
    escaneado y el mismo con OCR)."""
    ink: int = 0
    """Cuánto hay dibujado en la miniatura (suma de lo que no es blanco)."""


def _thumbnail(page: pymupdf.Page) -> bytes:
    rect = page.rect
    matrix = pymupdf.Matrix(THUMB / max(rect.width, 1), THUMB / max(rect.height, 1))
    pix = page.get_pixmap(matrix=matrix, colorspace=pymupdf.csGRAY, alpha=False, annots=True)
    rows = [pix.samples[y * pix.stride: y * pix.stride + pix.width] for y in range(pix.height)]
    data = b"".join(row[:THUMB].ljust(THUMB, b"\xff") for row in rows[:THUMB])
    return data.ljust(THUMB * THUMB, b"\xff")


def _page_info(page: pymupdf.Page, keys: list[str]) -> _PageInfo:
    rect = page.rect
    thumb = _thumbnail(page)
    info = _PageInfo(frozenset(keys), len(keys), "", page.rotation, (rect.width, rect.height), thumb,
                     255 * len(thumb) - sum(thumb))
    if len(keys) >= MIN_WORDS:
        info.key = "t" + hashlib.blake2b("\n".join(keys).encode("utf-8"), digest_size=16).hexdigest()
    else:
        coarse = bytes(value // 32 for value in thumb)
        info.key = "i" + hashlib.blake2b(coarse + " ".join(keys).encode("utf-8"), digest_size=16).hexdigest()
    return info


def _similarity(a: _PageInfo, b: _PageInfo) -> float:
    if a.key == b.key:
        return 1.0
    if a.count >= MIN_WORDS and b.count >= MIN_WORDS:
        common = len(a.words & b.words)
        return common / (len(a.words) + len(b.words) - common) if common else 0.0
    if a.thumb and b.thumb:
        # Por el aspecto. La diferencia, comparada con lo que hay dibujado («tinta»): dos fotos distintas
        # en el mismo sitio se parecen poco aunque casi toda la página sea blanca en las dos.
        difference = sum(abs(x - y) for x, y in zip(a.thumb, b.thumb))
        ink = a.ink + b.ink
        return max(0.0, 1.0 - difference / ink) if ink > 255 else 1.0 - difference / (255.0 * len(a.thumb))
    return 0.0


def _align_gap(old: list[_PageInfo], new: list[_PageInfo], alo: int, ahi: int, blo: int, bhi: int) -> list[tuple]:
    """Empareja las páginas de un tramo entre dos anclas (programación dinámica, como Needleman-Wunsch)."""
    head, tail = [], []
    while alo < ahi and blo < bhi and old[alo].key == new[blo].key:
        head.append((alo, blo))
        alo, blo = alo + 1, blo + 1
    while ahi > alo and bhi > blo and old[ahi - 1].key == new[bhi - 1].key:
        tail.append((ahi - 1, bhi - 1))
        ahi, bhi = ahi - 1, bhi - 1
    return head + _align_rest(old, new, alo, ahi, blo, bhi) + tail[::-1]


def _align_rest(old: list[_PageInfo], new: list[_PageInfo], alo: int, ahi: int, blo: int, bhi: int) -> list[tuple]:
    k, m = ahi - alo, bhi - blo
    if k == 0 or m == 0:
        return [(i, None) for i in range(alo, ahi)] + [(None, j) for j in range(blo, bhi)]
    if k * m > 4_000_000:
        # Miles de páginas sin nada en común: se emparejan por orden, sin buscar.
        shared = min(k, m)
        return ([(alo + i, blo + i) for i in range(shared)] + [(i, None) for i in range(alo + shared, ahi)]
                + [(None, j) for j in range(blo + shared, bhi)])
    band = None
    if k * m > 40_000:
        band = max(24, abs(k - m) + 12)  # documentos muy distintos: solo cerca de la diagonal
    score = [[0.0] * (m + 1) for _ in range(k + 1)]
    move = [[0] * (m + 1) for _ in range(k + 1)]  # 0 fin, 1 pareja, 2 sobra la anterior, 3 sobra la nueva
    for i in range(k + 1):
        move[i][0] = 2 if i else 0
    for j in range(1, m + 1):
        move[0][j] = 3
    for i in range(1, k + 1):
        row, previous = score[i], score[i - 1]
        moves = move[i]
        for j in range(1, m + 1):
            best, choice = previous[j], 2
            if row[j - 1] > best:
                best, choice = row[j - 1], 3
            if band is None or abs((i - 1) * m / k - (j - 1)) <= band:
                similarity = _similarity(old[alo + i - 1], new[blo + j - 1])
                if similarity >= MATCH_THRESHOLD and previous[j - 1] + similarity - MATCH_THRESHOLD > best:
                    best, choice = previous[j - 1] + similarity - MATCH_THRESHOLD, 1
            row[j] = best
            moves[j] = choice
    result = []
    i, j = k, m
    while i or j:
        choice = move[i][j]
        if choice == 1:
            result.append((alo + i - 1, blo + j - 1))
            i, j = i - 1, j - 1
        elif choice == 2:
            result.append((alo + i - 1, None))
            i -= 1
        else:
            result.append((None, blo + j - 1))
            j -= 1
    result.reverse()
    # Dentro de cada hueco entre parejas, primero lo que se quitó y luego lo que se añadió.
    ordered, pending_old, pending_new = [], [], []
    for pair in result:
        if pair[0] is not None and pair[1] is not None:
            ordered += pending_old + pending_new + [pair]
            pending_old, pending_new = [], []
        elif pair[0] is not None:
            pending_old.append(pair)
        else:
            pending_new.append(pair)
    return ordered + pending_old + pending_new


def align_pages(old: list[_PageInfo], new: list[_PageInfo]) -> list[tuple[int | None, int | None]]:
    """Parejas de páginas en orden.

    Fijan el camino las páginas idénticas que solo salen una vez en cada versión (una página en
    blanco o una plantilla repetida no sirven: emparejarían páginas desplazadas); entre ellas se busca
    la pareja más parecida.
    """
    keys_old, keys_new = [p.key for p in old], [p.key for p in new]
    count_old, count_new = Counter(keys_old), Counter(keys_new)
    where_new = {key: j for j, key in enumerate(keys_new) if count_new[key] == 1}
    anchors = _longest_increasing([(i, where_new[key]) for i, key in enumerate(keys_old)
                                   if count_old[key] == 1 and key in where_new])
    pairs: list[tuple[int | None, int | None]] = []
    i, j = 0, 0
    for anchor_old, anchor_new in anchors + [(len(old), len(new))]:
        pairs += _align_gap(old, new, i, anchor_old, j, anchor_new)
        if anchor_old < len(old):
            pairs.append((anchor_old, anchor_new))
        i, j = anchor_old + 1, anchor_new + 1
    return pairs


# ======================================================================
# Imágenes y dibujos
# ======================================================================
@dataclass
class _Raster:
    width: int
    height: int
    stride: int
    data: bytearray
    """Píxeles RGB (3 bytes por píxel), fila a fila."""


def _render(page: pymupdf.Page, text_boxes: list[tuple]) -> _Raster:
    # En color: en gris, un logotipo que pasa de azul a naranja podría quedarse igual.
    pix = page.get_pixmap(matrix=pymupdf.Matrix(VISUAL_ZOOM, VISUAL_ZOOM), colorspace=pymupdf.csRGB,
                          alpha=False, annots=True)
    raster = _Raster(pix.width, pix.height, pix.stride, bytearray(pix.samples))
    # El texto ya se compara palabra a palabra: aquí se tapa de blanco, con un píxel de margen para
    # tildes y colas. A mano y por filas: `Pixmap.set_rect` va píxel a píxel y es muy lento.
    z, data, stride = VISUAL_ZOOM, raster.data, raster.stride
    for x0, y0, x1, y1 in text_boxes:
        left, right = max(0, int(x0 * z) - 1), min(raster.width, math.ceil(x1 * z) + 1)
        if right <= left:
            continue
        white = b"\xff" * (3 * (right - left))
        for y in range(max(0, int(y0 * z) - 1), min(raster.height, math.ceil(y1 * z) + 1)):
            data[y * stride + 3 * left: y * stride + 3 * right] = white
    return raster


def _changed_cells(old: _Raster, new: _Raster) -> tuple[set, set, set]:
    """Celdas distintas en la zona común y, en cada versión, celdas con algo fuera de la otra página."""
    sa, sb = old.data, new.data
    if old.width == new.width and old.height == new.height and sa == sb:
        return set(), set(), set()
    width, height = min(old.width, new.width), min(old.height, new.height)
    stride_a, stride_b = old.stride, new.stride
    step = 3 * CELL
    common: set[tuple[int, int]] = set()
    for y in range(height):
        row_a = sa[y * stride_a: y * stride_a + 3 * width]
        row_b = sb[y * stride_b: y * stride_b + 3 * width]
        if row_a == row_b:
            continue
        cy = y // CELL
        for x in range(0, 3 * width, step):
            cell = (x // step, cy)
            cell_a, cell_b = row_a[x: x + step], row_b[x: x + step]
            if cell_a != cell_b and cell not in common:
                if any(abs(p - q) > PIXEL_TOLERANCE for p, q in zip(cell_a, cell_b)):
                    common.add(cell)
    extras = []
    for raster in (old, new):
        extra: set[tuple[int, int]] = set()
        extras.append(extra)
        if raster.width <= width and raster.height <= height:
            continue
        for y in range(raster.height):
            row = raster.data[y * raster.stride: y * raster.stride + 3 * raster.width]
            start = 0 if y >= height else width
            for x in range(start - start % CELL, raster.width, CELL):
                piece = row[3 * max(x, start): 3 * (x + CELL)]
                if piece and min(piece) < 255 - PIXEL_TOLERANCE:
                    extra.add((x // CELL, y // CELL))
    return common, extras[0], extras[1]


def _regions(cells: set[tuple[int, int]]) -> list[tuple[int, int, int, int]]:
    """Grupos de celdas cercanas (se unen las que están a una celda de distancia) como cajas de celdas."""
    pending = set(cells)
    regions = []
    while pending:
        seed = pending.pop()
        stack = [seed]
        x0 = x1 = seed[0]
        y0 = y1 = seed[1]
        while stack:
            cx, cy = stack.pop()
            x0, x1, y0, y1 = min(x0, cx), max(x1, cx), min(y0, cy), max(y1, cy)
            for dx in (-2, -1, 0, 1, 2):
                for dy in (-2, -1, 0, 1, 2):
                    neighbour = (cx + dx, cy + dy)
                    if neighbour in pending:
                        pending.remove(neighbour)
                        stack.append(neighbour)
        regions.append((x0, y0, x1, y1))
    regions.sort(key=lambda r: (r[1], r[0]))
    return regions


def _cell_box(page: int, region: tuple[int, int, int, int], size: tuple[float, float]) -> Box:
    scale = CELL / VISUAL_ZOOM
    x0, y0, x1, y1 = region
    return (page, max(0.0, x0 * scale), max(0.0, y0 * scale), min(size[0], (x1 + 1) * scale), min(size[1], (y1 + 1) * scale))


def visual_changes(old_page: pymupdf.Page, new_page: pymupdf.Page, old_index: int, new_index: int,
                   old_text: list[tuple] = (), new_text: list[tuple] = ()) -> list[Change]:
    """Zonas con imágenes o dibujos distintos entre dos páginas (el texto de `*_text` no cuenta)."""
    text_boxes = list(old_text) + list(new_text)
    old_pix = _render(old_page, text_boxes)
    new_pix = _render(new_page, text_boxes)
    common, extra_old, extra_new = _changed_cells(old_pix, new_pix)
    old_size = (old_page.rect.width, old_page.rect.height)
    new_size = (new_page.rect.width, new_page.rect.height)
    changes = []
    for region in _regions(common):
        changes.append(Change(VISUAL, [_cell_box(old_index, region, old_size)], [_cell_box(new_index, region, new_size)]))
    # Lo que queda fuera de la otra página (más ancha o más alta) solo está en una versión.
    for region in _regions(extra_old):
        changes.append(Change(VISUAL, [_cell_box(old_index, region, old_size)], []))
    for region in _regions(extra_new):
        changes.append(Change(VISUAL, [], [_cell_box(new_index, region, new_size)]))
    if len(changes) > MAX_REGIONS:
        changes = [Change(VISUAL, [box for c in changes for box in c.old], [box for c in changes for box in c.new])]
    return changes


# ======================================================================
# Comparación completa
# ======================================================================
def _text_changes(old_words: _Words, new_words: _Words, opcodes, row_old: dict[int, int],
                  row_new: dict[int, int]) -> list[Change]:
    """Los tramos distintos del texto como cambios, uno por pareja de páginas."""

    def one_page(words: _Words, start: int, end: int) -> bool:
        return end <= start or words.pages[start] == words.pages[end - 1]

    spans: list[list[int]] = []  # [inicio, fin) en cada versión
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            continue
        if spans:
            last = spans[-1]
            gap_old, gap_new = i1 - last[1], j1 - last[3]
            if gap_old == gap_new <= 2 and one_page(old_words, last[0], i2) and one_page(new_words, last[2], j2):
                # «cambió A, igual "de", cambió B»: un solo cambio que incluye la palabra de en medio.
                last[1], last[3] = i2, j2
                continue
        spans.append([i1, i2, j1, j2])
    groups = [(list(range(i1, i2)), list(range(j1, j2)), i1, j1) for i1, i2, j1, j2 in spans]

    changes = []
    for old_range, new_range, insert_old, insert_new in groups:
        by_row: dict[int, tuple[list[int], list[int]]] = {}
        for index in old_range:
            by_row.setdefault(row_old.get(old_words.pages[index], 0), ([], []))[0].append(index)
        for index in new_range:
            by_row.setdefault(row_new.get(new_words.pages[index], 0), ([], []))[1].append(index)
        for row in sorted(by_row):
            old_part, new_part = by_row[row]
            if old_part and new_part:
                kind = CHANGED
            elif new_part:
                kind = ADDED
            else:
                kind = REMOVED
            change = Change(
                kind,
                _line_boxes(old_words, old_part),
                _line_boxes(new_words, new_part),
                _snippet([old_words.texts[i] for i in old_part]),
                _snippet([new_words.texts[i] for i in new_part]),
            )
            if kind == ADDED:
                change.old_mark = _mark(old_words, insert_old)
            elif kind == REMOVED:
                change.new_mark = _mark(new_words, insert_new)
            changes.append(change)
    return changes


def _read(doc: pymupdf.Document, progress, done: int, total: int) -> tuple[_Words, list[_PageInfo]]:
    words = _Words()
    infos = []
    line = 0
    for index in range(doc.page_count):
        page = doc[index]
        words.page_start.append(len(words.keys))
        line = _page_words(page, index, words, line)
        infos.append(_page_info(page, words.keys[words.page_start[-1]:]))
        report(progress, done + index + 1, total)
    words.page_start.append(len(words.keys))
    return words, infos


def _page_text_boxes(words: _Words, page: int) -> list[tuple]:
    """Cajas del texto de la página, una por línea."""
    lines: dict[int, list[float]] = {}
    for index in range(words.page_start[page], words.page_start[page + 1]):
        for x0, y0, x1, y1, line in words.rects[index]:
            box = lines.get(line)
            if box is None:
                lines[line] = [x0, y0, x1, y1]
            else:
                box[0], box[1], box[2], box[3] = min(box[0], x0), min(box[1], y0), max(box[2], x1), max(box[3], y1)
    return [tuple(box) for box in lines.values()]


def _full_page(page: int, size: tuple[float, float]) -> Box:
    return (page, 0.0, 0.0, size[0], size[1])


def compare_documents(old: PdfSource, new: PdfSource, old_password: str | None = None,
                      new_password: str | None = None, visual: bool = True,
                      progress: ProgressCallback | None = None) -> Comparison:
    """Compara la versión anterior (`old`) con la nueva (`new`).

    `visual=False` compara solo el texto (mucho más rápido en documentos largos con muchas imágenes).
    """
    old_doc = open_pdf(old, old_password)
    try:
        new_doc = open_pdf(new, new_password)
    except Exception:
        old_doc.close()
        raise
    try:
        return _compare(old_doc, new_doc, visual, progress)
    finally:
        old_doc.close()
        new_doc.close()


def _compare(old_doc: pymupdf.Document, new_doc: pymupdf.Document, visual: bool, progress) -> Comparison:
    n, m = old_doc.page_count, new_doc.page_count
    visual_steps = min(n, m) if visual else 0
    total = n + m + 1 + visual_steps
    old_words, old_infos = _read(old_doc, progress, 0, total)
    new_words, new_infos = _read(new_doc, progress, n, total)

    pairs = align_pages(old_infos, new_infos)
    row_old = {old: row for row, (old, _new) in enumerate(pairs) if old is not None}
    row_new = {new: row for row, (_old, new) in enumerate(pairs) if new is not None}

    sync = [(old_words.page_start[old], new_words.page_start[new]) for old, new in pairs
            if old is not None and new is not None]
    opcodes = _slide(_diff(old_words.keys, new_words.keys, sync), old_words.keys, new_words.keys,
                     old_words.pages, new_words.pages)
    report(progress, n + m + 1, total)
    changes = _text_changes(old_words, new_words, opcodes, row_old, row_new)

    # Una página sin pareja es nueva (o se quitó) solo si su texto no está en la otra versión: si
    # no, es texto que se ha movido de página (un párrafo añadido antes empuja el resto).
    equal_old = bytearray(len(old_words.keys))
    equal_new = bytearray(len(new_words.keys))
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            equal_old[i1:i2] = b"\x01" * (i2 - i1)
            equal_new[j1:j2] = b"\x01" * (j2 - j1)
    whole_pages = []
    for old, new in pairs:
        if old is not None and new is not None:
            continue
        words, equal, page, infos = (new_words, equal_new, new, new_infos) if old is None else (old_words, equal_old, old, old_infos)
        start, end = words.page_start[page], words.page_start[page + 1]
        if end == start or sum(equal[start:end]) < (end - start) / 2:
            box = _full_page(page, infos[page].size)
            whole_pages.append(Change(PAGE_ADDED, [], [box]) if old is None else Change(PAGE_REMOVED, [box], []))
    covered_new = {c.new[0][0] for c in whole_pages if c.kind == PAGE_ADDED}
    covered_old = {c.old[0][0] for c in whole_pages if c.kind == PAGE_REMOVED}
    changes = [c for c in changes
               if not (c.kind == ADDED and c.new and all(box[0] in covered_new for box in c.new))
               and not (c.kind == REMOVED and c.old and all(box[0] in covered_old for box in c.old))]
    changes += whole_pages

    matched = [(old, new) for old, new in pairs if old is not None and new is not None]
    for step, (old, new) in enumerate(matched):
        old_info, new_info = old_infos[old], new_infos[new]
        if old_info.rotation != new_info.rotation:
            # Girada, todo se ve en otro sitio: compararla píxel a píxel no diría nada útil.
            changes.append(Change(PAGE_ROTATED, [_full_page(old, old_info.size)], [_full_page(new, new_info.size)]))
            continue
        if any(abs(x - y) > SIZE_TOLERANCE for x, y in zip(old_info.size, new_info.size)):
            changes.append(Change(PAGE_RESIZED, [_full_page(old, old_info.size)], [_full_page(new, new_info.size)]))
        if visual:
            changes += visual_changes(old_doc[old], new_doc[new], old, new,
                                      _page_text_boxes(old_words, old), _page_text_boxes(new_words, new))
            report(progress, n + m + 1 + (step + 1) * visual_steps // max(len(matched), 1), total)
    report(progress, total, total)

    result = Comparison(n, m, pairs, [], visual)

    def order(change: Change):
        row = result.row_of(change)
        box = (change.new or change.old or [change.new_mark or change.old_mark or (0, 0, 0, 0, 0)])[0]
        whole = change.kind in (PAGE_ADDED, PAGE_REMOVED, PAGE_ROTATED, PAGE_RESIZED)
        return row, not whole, round(box[2], 1), box[1]

    result.changes = sorted(changes, key=order)
    return result
