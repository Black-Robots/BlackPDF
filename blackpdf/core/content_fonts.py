"""Las fuentes con las que se reescribe el texto de una página.

Lo que se cambia se escribe, siempre que se pueda, con la fuente que ya tiene el documento y con SUS códigos:
así queda idéntico aunque la fuente sea un subconjunto sin tabla de caracteres (lo normal en un PDF), que ni
MuPDF ni Qt sabrían usar por su cuenta. Qué código pinta qué letra, y cuánto avanza, se averigua sondeando: se
lleva la fuente a un documento aparte, se muestra cada código y se lee lo que MuPDF entiende.

Si a la fuente le falta alguna letra de las que se escriben, se usa una parecida: las Nimbus que trae MuPDF
(equivalentes a Helvetica, Times y Courier) y, para lo que estas no tienen, la Inter de la aplicación.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache

import pymupdf
from pymupdf import mupdf

from .text import FONTS_DIR

PROBE_SIZE = 1000.0
MAX_CODES = 65536
_CACHE = "_blackpdf_font_tables"

_BUILTIN = {
    # (familia, negrita, cursiva) -> fuente de MuPDF
    ("sans", False, False): "helv", ("sans", False, True): "heit", ("sans", True, False): "hebo", ("sans", True, True): "hebi",
    ("serif", False, False): "tiro", ("serif", False, True): "tiit", ("serif", True, False): "tibo", ("serif", True, True): "tibi",
    ("mono", False, False): "cour", ("mono", False, True): "coit", ("mono", True, False): "cobo", ("mono", True, True): "cobi",
}
_INTER = {(False, False): "Inter-Regular.ttf", (False, True): "Inter-Italic.ttf", (True, False): "Inter-Bold.ttf",
          (True, True): "Inter-BoldItalic.ttf"}
RESOURCE_PREFIX = "BPDF"
"""Así empiezan, en los recursos de la página, los nombres de las fuentes que pone BlackPDF."""


@dataclass
class FontTable:
    """Lo que sabe pintar una fuente del documento: código -> (texto, glifo, avance en em)."""

    xref: int
    two_bytes: bool
    codes: dict[int, tuple[str, int, float]] = field(default_factory=dict)
    by_text: dict[str, int] = field(default_factory=dict)
    by_gid: dict[int, list[int]] = field(default_factory=dict)
    complete: bool = True
    """Se han sondeado todos los códigos posibles (en una fuente compuesta, al principio solo los del ToUnicode)."""
    signature: str = ""
    """El objeto de la fuente tal como era al sondearla: si el documento se renumera (al guardar), ya no vale."""
    ink: dict[int, bool] = field(default_factory=dict)
    """Códigos comprobados: si su glifo pinta algo (ver `check_ink`)."""

    def add(self, code: int, text: str, gid: int, advance: float) -> None:
        self.codes[code] = (text, gid, advance)
        self.by_gid.setdefault(gid, []).append(code)
        if text and "�" not in text and text not in self.by_text:
            self.by_text[text] = code

    def code_for_glyph(self, gid: int, text: str = "") -> int | None:
        """El código que pinta el glifo `gid` (si varios, el que además dice `text`)."""
        found = self.by_gid.get(gid)
        if not found:
            return None
        for code in found:
            if self.codes[code][0] == text:
                return code
        return found[0]

    def code_for_text(self, text: str) -> int | None:
        return self.by_text.get(text)

    def advance(self, code: int) -> float:
        return self.codes[code][2]

    def hex(self, code: int) -> str:
        return "%04X" % code if self.two_bytes else "%02X" % code

    @property
    def longest(self) -> int:
        """Cuántos caracteres tiene el texto más largo que pinta un solo glifo (una ligadura)."""
        return max((len(text) for text in self.by_text), default=1)


def _name(doc: pymupdf.Document, xref: int, key: str) -> str:
    try:
        kind, value = doc.xref_get_key(xref, key)
    except (RuntimeError, ValueError):
        return ""
    return value if kind == "name" else ""


def font_kind(doc: pymupdf.Document, xref: int) -> str:
    """«simple» (códigos de un byte), «cid» (dos bytes, Identity), «type3» o «» (no se puede escribir con ella)."""
    subtype = _name(doc, xref, "Subtype")
    if subtype in ("/Type1", "/MMType1", "/TrueType"):
        return "simple"
    if subtype == "/Type3":
        return "type3"
    if subtype == "/Type0" and _name(doc, xref, "Encoding") == "/Identity-H":
        return "cid"
    return ""


def _decode_name(value: str) -> str:
    """Un nombre PDF («/Charis#20SIL») como texto."""
    return re.sub(r"#([0-9A-Fa-f]{2})", lambda match: chr(int(match.group(1), 16)), value.lstrip("/"))


def font_names(doc: pymupdf.Document, page: pymupdf.Page) -> dict[str, list[int]]:
    """Nombre con el que MuPDF llama a cada fuente de la página -> sus objetos. El de una fuente compuesta es el
    de su fuente descendiente, que puede no ser el mismo que el suyo."""
    names: dict[str, list[int]] = {}
    for entry in page.get_fonts(full=True):
        xref = entry[0]
        found = {entry[3]}
        if entry[2] == "Type0":
            try:
                kind, value = doc.xref_get_key(xref, "DescendantFonts")
                if kind == "xref":
                    value = doc.xref_object(int(value.split()[0]), compressed=True)
                match = re.search(r"(\d+)\s+0\s+R", value)
                if match:
                    kind, value = doc.xref_get_key(int(match.group(1)), "BaseFont")
                    if kind == "name":
                        found.add(_decode_name(value))
            except (RuntimeError, ValueError):
                pass
        for name in found:
            if xref not in names.setdefault(name, []):
                names[name].append(xref)
    return names


_BFCHAR = re.compile(rb"beginbfchar(.*?)endbfchar", re.S)
_BFRANGE = re.compile(rb"beginbfrange(.*?)endbfrange", re.S)
_HEX = re.compile(rb"<([0-9A-Fa-f\s]*)>")
_RANGE = re.compile(rb"<([0-9A-Fa-f\s]+)>\s*<([0-9A-Fa-f\s]+)>\s*(\[[^\]]*\]|<[0-9A-Fa-f\s]*>)")


def _unicode_codes(doc: pymupdf.Document, xref: int) -> list[int]:
    """Los códigos que el ToUnicode de una fuente compuesta dice saber leer (vacío si no tiene o no se entiende)."""
    try:
        kind, value = doc.xref_get_key(xref, "ToUnicode")
        if kind != "xref":
            return []
        data = doc.xref_stream(int(value.split()[0])) or b""
    except (RuntimeError, ValueError):
        return []
    codes: set[int] = set()
    for block in _BFCHAR.findall(data):
        found = _HEX.findall(block)
        for source in found[0::2]:
            try:
                codes.add(int(source.replace(b" ", b""), 16))
            except ValueError:
                pass
    for block in _BFRANGE.findall(data):
        for low, high, _target in _RANGE.findall(block):
            try:
                first, last = int(low, 16), int(high, 16)
            except ValueError:
                continue
            if 0 <= first <= last < MAX_CODES and last - first < 4096:
                codes.update(range(first, last + 1))
    return sorted(code for code in codes if 0 <= code < MAX_CODES)


def _probe(doc: pymupdf.Document, xref: int, codes: list[int], two_bytes: bool) -> dict[int, tuple[str, int, float]]:
    """Muestra cada código dos veces seguidas en un documento aparte y lee de la traza qué texto y qué glifo salen
    y cuánto avanza (lo que avanza según el PDF, no según el archivo de la fuente)."""
    if not codes:
        return {}
    scratch = pymupdf.open()
    try:
        grafted = mupdf.pdf_graft_object(pymupdf._as_pdf_document(scratch),
                                         mupdf.pdf_new_indirect(pymupdf._as_pdf_document(doc), xref, 0))
        rows = len(codes)
        page = scratch.new_page(width=4 * PROBE_SIZE, height=rows + 10)
        scratch.xref_set_key(page.xref, "Resources", "<</Font<</F0 %d 0 R>>>>" % mupdf.pdf_to_num(grafted))
        pattern = "%04X" if two_bytes else "%02X"
        parts = ["BT /F0 %d Tf" % PROBE_SIZE]
        for row, code in enumerate(codes):
            text = pattern % code
            parts.append("1 0 0 1 0 %d Tm <%s%s> Tj" % (row + 5, text, text))
        parts.append("ET")
        stream = scratch.get_new_xref()
        scratch.update_object(stream, "<<>>")
        scratch.update_stream(stream, "\n".join(parts).encode())
        scratch.xref_set_key(page.xref, "Contents", "%d 0 R" % stream)
        height = page.rect.height
        seen: dict[int, list[tuple[int, int, float]]] = {}
        for span in page.get_texttrace():
            for ucs, gid, origin, _bbox in span["chars"]:
                row = round(height - origin[1]) - 5
                if 0 <= row < rows:
                    seen.setdefault(row, []).append((ucs, gid, origin[0]))
    finally:
        scratch.close()
    result: dict[int, tuple[str, int, float]] = {}
    for row, chars in seen.items():
        half = len(chars) // 2
        if half == 0 or len(chars) % 2 or chars[0][1] < 0:
            continue
        text = "".join(chr(ucs) for ucs, _gid, _x in chars[:half] if ucs > 0)
        result[codes[row]] = (text, chars[0][1], (chars[half][2] - chars[0][2]) / PROBE_SIZE)
    return result


def font_table(doc: pymupdf.Document, xref: int, complete: bool = False) -> FontTable | None:
    """La tabla de la fuente `xref` del documento, o None si con esa fuente no se puede escribir.

    Con `complete`, una fuente compuesta se sondea entera (65536 códigos, unas décimas de segundo) si aún no lo estaba.
    """
    cache = doc.__dict__.setdefault(_CACHE, {})
    try:
        signature = doc.xref_object(xref, compressed=True)
    except (RuntimeError, ValueError):
        return None
    table = cache.get(xref)
    if xref in cache and (table.signature if table is not None else cache.get(("sin", xref))) != signature:
        cache.pop(xref)  # ese número es ahora otro objeto
        table = None
    if table is None and xref not in cache:
        kind = font_kind(doc, xref)
        if kind not in ("simple", "cid"):
            cache[xref] = None
            cache[("sin", xref)] = signature
            return None
        two_bytes = kind == "cid"
        codes = list(range(256)) if not two_bytes else _unicode_codes(doc, xref)
        table = FontTable(xref, two_bytes, complete=not two_bytes, signature=signature)
        try:
            found = _probe(doc, xref, codes, two_bytes)
        except (RuntimeError, ValueError, mupdf.FzErrorBase):
            cache[xref] = None
            cache[("sin", xref)] = signature
            return None
        for code in sorted(found):
            table.add(code, *found[code])
        cache[xref] = table
    if table is not None and complete and not table.complete:
        table.complete = True
        try:
            found = _probe(doc, xref, [code for code in range(MAX_CODES) if code not in table.codes], True)
        except (RuntimeError, ValueError, mupdf.FzErrorBase):
            found = {}
        for code in sorted(found):
            table.add(code, *found[code])
    return table


INK_CELL = 24
"""Lado de la casilla en la que se pinta cada glifo para ver si tiene dibujo, en puntos (y en píxeles)."""


def check_ink(doc: pymupdf.Document, table: FontTable, codes) -> None:
    """Apunta en `table.ink` si el glifo de cada código pinta algo.

    Hay subconjuntos que conservan en el ToUnicode letras cuyo dibujo ya han quitado (los que hace el propio
    MuPDF): escribir con ellas dejaría huecos. Se pintan en un documento aparte y se mira si hay tinta."""
    pending = [code for code in sorted(set(codes)) if code in table.codes and code not in table.ink]
    if not pending:
        return
    columns = 32
    rows = (len(pending) + columns - 1) // columns
    scratch = pymupdf.open()
    try:
        grafted = mupdf.pdf_graft_object(pymupdf._as_pdf_document(scratch),
                                         mupdf.pdf_new_indirect(pymupdf._as_pdf_document(doc), table.xref, 0))
        page = scratch.new_page(width=columns * INK_CELL, height=rows * INK_CELL)
        scratch.xref_set_key(page.xref, "Resources", "<</Font<</F0 %d 0 R>>>>" % mupdf.pdf_to_num(grafted))
        parts = ["BT /F0 10 Tf"]
        for number, code in enumerate(pending):
            x = (number % columns) * INK_CELL + 7
            y = (rows - 1 - number // columns) * INK_CELL + 8
            parts.append("1 0 0 1 %d %d Tm <%s> Tj" % (x, y, table.hex(code)))
        parts.append("ET")
        stream = scratch.get_new_xref()
        scratch.update_object(stream, "<<>>")
        scratch.update_stream(stream, "\n".join(parts).encode())
        scratch.xref_set_key(page.xref, "Contents", "%d 0 R" % stream)
        pixmap = page.get_pixmap(colorspace=pymupdf.csGRAY, alpha=False)
        samples, stride = pixmap.samples, pixmap.stride
    except (RuntimeError, ValueError, mupdf.FzErrorBase):
        return  # sin poder comprobarlo, se dan por buenos
    finally:
        scratch.close()
    for number, code in enumerate(pending):
        left, top = (number % columns) * INK_CELL, (number // columns) * INK_CELL
        table.ink[code] = any(
            min(samples[(top + line) * stride + left:(top + line) * stride + left + INK_CELL]) < 200
            for line in range(INK_CELL))


# ---------- fuentes de repuesto ----------
_MONO_NAMES = re.compile(r"mono|courier|consolas|menlo|typewriter|cmtt|fixed|terminal", re.I)
_SANS_NAMES = re.compile(
    r"sans|arial|helvetica|inter|calibri|verdana|tahoma|segoe|roboto|lato|ubuntu|carlito|gothic|grotesk|futura|"
    r"frutiger|univers|avenir|montserrat|poppins|nunito|trebuchet|myriad|dejavu(?!serif)|cantarell|cmss", re.I)
_SERIF_NAMES = re.compile(
    r"serif|times|georgia|garamond|cambria|palatino|minion|charis|bookman|caslon|baskerville|didot|bodoni|"
    r"century|constantia|utopia|charter|cmr|sfrm|roman", re.I)


def family_of(serif: bool, mono: bool, name: str = "") -> str:
    """«sans», «serif» o «mono». Manda el nombre de la fuente, si se reconoce: la marca de «con remates» que
    lleva el PDF falla a menudo (Inter sale como con remates)."""
    base = name.split("+", 1)[-1]
    if _MONO_NAMES.search(base):
        return "mono"
    if re.search(r"sans", base, re.I):
        return "sans"
    if _SERIF_NAMES.search(base) and not _SANS_NAMES.search(base):
        return "serif"
    if _SANS_NAMES.search(base):
        return "sans"
    return "mono" if mono else "serif" if serif else "sans"


def replacement_keys(family: str, bold: bool, italic: bool, name: str = "") -> list[str]:
    """De la más parecida a la que tiene más letras."""
    inter = "inter:" + _INTER[(bold, italic)]
    keys = [_BUILTIN[(family, bold, italic)]]
    if family == "mono":
        keys.append(_BUILTIN[("sans", bold, italic)])
    keys.append(inter)
    if family_stem(name).startswith("inter"):
        keys.insert(0, inter)  # la misma familia, entera
    return keys


@lru_cache(maxsize=32)
def replacement_font(key: str) -> pymupdf.Font:
    if key.startswith("inter:"):
        return pymupdf.Font(fontfile=str(FONTS_DIR / key[6:]))
    return pymupdf.Font(fontname=key)


SOFT_HYPHEN = "\u00ad"
"""El guion con que se parte una palabra al final de la línea: si la fuente no lo tiene, vale el guion normal."""


def coverage(key: str, text: str) -> int:
    """Cuántos caracteres de `text` sabe escribir la fuente de repuesto `key`."""
    font = replacement_font(key)
    return sum(1 for char in text if char.isspace() or font.has_glyph(ord(char))
               or (char == SOFT_HYPHEN and font.has_glyph(ord("-"))))


def covers(key: str, text: str) -> bool:
    return coverage(key, text) == len(text)


def best_replacement(keys: list[str], text: str) -> str:
    """De las fuentes de repuesto, la primera que lo escribe todo; si ninguna, la que más."""
    return max(keys, key=lambda key: coverage(key, text))


def resource_name(key: str) -> str:
    return RESOURCE_PREFIX + re.sub(r"[^A-Za-z0-9]", "", key.split(":")[-1].split(".")[0])


def embed(page: pymupdf.Page, key: str) -> int:
    """Mete la fuente de repuesto `key` en la página (una vez) y devuelve su xref."""
    name = resource_name(key)
    for font in page.get_fonts(full=True):
        if font[4] == name and font[-1] == 0:
            return font[0]
    return page.insert_font(fontname=name, fontbuffer=replacement_font(key).buffer)


_STYLE_WORDS = re.compile(
    r"(bold|black|heavy|semibold|demibold|demi|medium|light|thin|regular|roman|book|italic|oblique|ital|"
    r"condensed|narrow|mt|ps|std|pro)", re.I)


def family_stem(name: str) -> str:
    """El nombre de la familia sin el prefijo de subconjunto ni el estilo: «ABCDEF+Arial-BoldMT» -> «arial»."""
    base = name.split("+", 1)[-1]
    base = re.split(r"[-,]", base, maxsplit=1)[0] if re.search(r"[-,]", base) else base
    base = _STYLE_WORDS.sub("", base)
    return re.sub(r"[^a-z0-9]", "", base.lower())


def name_is_bold(name: str) -> bool:
    return bool(re.search(r"bold|black|heavy|semibold|demi", name.split("+", 1)[-1], re.I))


def name_is_italic(name: str) -> bool:
    return bool(re.search(r"italic|oblique|-it$|ital", name.split("+", 1)[-1], re.I))


def sibling(page: pymupdf.Page, name: str, bold: bool, italic: bool) -> int:
    """Otra fuente de la página de la misma familia con el estilo pedido (la negrita de la que se usa, por ejemplo);
    0 si no hay."""
    stem = family_stem(name)
    if not stem:
        return 0
    for font in page.get_fonts(full=True):
        base = font[3]
        if family_stem(base) == stem and name_is_bold(base) == bold and name_is_italic(base) == italic:
            return font[0]
    return 0
