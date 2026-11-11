"""PDF a Word (.docx) editable, sin conexión.

El .docx (WordprocessingML) se escribe aquí mismo, sin dependencias, como el .xlsx de
`tables.py`, a partir de la maquetación de cada página (`layout.py`): una sección por página
con su tamaño y márgenes; párrafos con su letra, tamaño, color, alineación, sangrías e
interlineado; listas de verdad; títulos con estilo (para el panel de navegación de Word);
tablas; imágenes en su sitio; enlaces, y varias columnas cuando las hay. Las páginas
escaneadas pueden pasar antes por el OCR para que su texto se pueda editar.
"""

from __future__ import annotations

import hashlib
import os
import re
import zipfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import escape

import pymupdf

from . import layout as lay
from .document import PdfSource, open_pdf
from .files import atomic_write
from .ocr import page_has_text, tessdata_for
from .progress import ProgressCallback, report
from .ranges import parse_page_selection


@dataclass
class WordResult:
    path: Path
    pages: int = 0
    scanned: int = 0
    """Páginas escaneadas que han quedado como imagen (sin reconocer el texto)."""
    recognized: int = 0
    """Páginas cuyo texto se ha reconocido con el OCR."""


# ---------- unidades y texto ----------
def _tw(points: float) -> int:
    """Puntos a vigésimos de punto (twips), la unidad de Word."""
    return round(points * 20)


def _emu(points: float) -> int:
    return round(points * 12700)


def _hex(color: int) -> str:
    return f"{color & 0xFFFFFF:06X}"


_ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")


def _text(value: str) -> str:
    return escape(_ILLEGAL_XML.sub("", value), {'"': "&quot;"})


_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_REL_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
_ROOT_NS = (f'xmlns:w="{_W}" xmlns:r="{_R}" '
            'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"')
_HEADER = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'


def _rpr(run: lay.Run) -> str:
    font = _text(run.font)
    parts = [f'<w:rFonts w:ascii="{font}" w:hAnsi="{font}" w:eastAsia="{font}" w:cs="{font}"/>']
    if run.bold:
        parts.append("<w:b/><w:bCs/>")
    if run.italic:
        parts.append("<w:i/><w:iCs/>")
    if run.strike:
        parts.append("<w:strike/>")
    if run.color:
        parts.append(f'<w:color w:val="{_hex(run.color)}"/>')
    half = max(2, round(run.size * 2))
    parts.append(f'<w:sz w:val="{half}"/><w:szCs w:val="{half}"/>')
    if run.underline:
        parts.append('<w:u w:val="single"/>')
    if run.highlight is not None:
        parts.append(f'<w:shd w:val="clear" w:color="auto" w:fill="{_hex(run.highlight)}"/>')
    if run.script:
        parts.append(f'<w:vertAlign w:val="{"superscript" if run.script == "super" else "subscript"}"/>')
    return "<w:rPr>" + "".join(parts) + "</w:rPr>"


def _run_xml(run: lay.Run) -> str:
    """Un trozo con formato; los tabuladores y saltos de línea del texto, como en Word."""
    body = []
    for piece in re.split(r"([\t\n])", run.text):
        if piece == "\t":
            body.append("<w:tab/>")
        elif piece == "\n":
            body.append("<w:br/>")
        elif piece:
            body.append(f'<w:t xml:space="preserve">{_text(piece)}</w:t>')
    return f"<w:r>{_rpr(run)}{''.join(body)}</w:r>"


# ---------- bloques ----------
@dataclass
class _Block:
    """Un párrafo (o una tabla ya escrita) a la espera de saber si cierra la sección."""

    kind: str
    """«p» o «tbl»."""
    content: str = ""
    before: float = 0.0
    after: float = 0.0
    line: float | None = None
    """Interlineado exacto en puntos, o None para el sencillo de la letra."""
    head: str = ""
    """pStyle, numPr, bordes y tabuladores, ya en XML y en su orden."""
    indent: str = ""
    align: str = ""
    mark: str = ""
    """rPr de la marca de párrafo."""
    section: str = ""

    def xml(self) -> str:
        if self.kind == "tbl":
            return self.content
        spacing = f'<w:spacing w:before="{_tw(max(0.0, self.before))}" w:after="{_tw(max(0.0, self.after))}"'
        if self.line is None:
            spacing += ' w:line="240" w:lineRule="auto"/>'
        else:
            spacing += f' w:line="{max(_tw(self.line), 20)}" w:lineRule="exact"/>'
        jc = f'<w:jc w:val="{self.align}"/>' if self.align else ""
        return (f"<w:p><w:pPr>{self.head}{spacing}{self.indent}{jc}{self.mark}{self.section}</w:pPr>"
                f"{self.content}</w:p>")


@dataclass
class _ListState:
    num_id: int
    levels: list[float] = field(default_factory=list)
    """x de la viñeta de cada nivel."""
    formats: dict[int, lay.ListMarker] = field(default_factory=dict)
    text_x: float = 0.0
    font: str = ""


_ALIGN = {"left": "left", "center": "center", "right": "right", "justify": "both"}
_SYMBOL_FONTS = ("Symbol", "Wingdings", "Webdings", "Open Symbol", "Zapf Dingbats")


class _Docx:
    def __init__(self, archive: zipfile.ZipFile):
        self.archive = archive
        self.blocks: list[_Block] = []
        self.relationships: list[tuple[str, str, str]] = []
        self._media: dict[str, str] = {}
        self._links: dict[str, str] = {}
        self._extensions: set[str] = set()
        self._drawing = 0
        self.lists: list[_ListState] = []
        self._list: _ListState | None = None
        self.fonts: dict[str, int] = {}
        self.font_kinds: dict[str, str] = {}
        self._page_frames: list[_Block] = []

    # ---------- partes ----------
    def _relationship(self, kind: str, target: str) -> str:
        rid = f"rId{len(self.relationships) + 10}"
        self.relationships.append((rid, kind, target))
        return rid

    def media(self, data: bytes, ext: str) -> str:
        digest = hashlib.sha1(data).hexdigest()
        if digest in self._media:
            return self._media[digest]
        name = f"media/image{len(self._media) + 1}.{ext}"
        info = zipfile.ZipInfo("word/" + name, (1980, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_STORED if ext == "jpeg" else zipfile.ZIP_DEFLATED
        self.archive.writestr(info, data)
        self._extensions.add(ext)
        rid = self._relationship("image", name)
        self._media[digest] = rid
        return rid

    def link(self, uri: str) -> str:
        if uri not in self._links:
            # Espacios, eñes y demás, codificados: el destino de una relación tiene que ser un URI válido.
            self._links[uri] = self._relationship("hyperlink", quote(uri, safe=":/?#[]@!$&'()*+,;=%~"))
        return self._links[uri]

    def keep_pictures(self, page: lay.PageLayout) -> None:
        """Guarda ya las imágenes de la página en el archivo, para no tenerlas en memoria hasta el final."""
        for picture in lay.pictures(page):
            if not picture.media:
                picture.media = self.media(picture.data, picture.ext)
                picture.data = b""

    # ---------- dibujos ----------
    def _graphic(self, rid: str, cx: int, cy: int) -> str:
        self._drawing += 1
        number = self._drawing
        return (f'<wp:docPr id="{number}" name="Imagen {number}"/>'
                '<wp:cNvGraphicFramePr><a:graphicFrameLocks noChangeAspect="1"/></wp:cNvGraphicFramePr>'
                '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
                f'<pic:pic><pic:nvPicPr><pic:cNvPr id="{number}" name="imagen{number}"/><pic:cNvPicPr/></pic:nvPicPr>'
                f'<pic:blipFill><a:blip r:embed="{rid}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
                f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
                '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic></a:graphicData></a:graphic>')

    def inline_picture(self, picture: lay.Picture) -> str:
        rid = picture.media or self.media(picture.data, picture.ext)
        cx, cy = _emu(picture.x1 - picture.x0), _emu(picture.y1 - picture.y0)
        return (f'<w:r><w:drawing><wp:inline distT="0" distB="0" distL="0" distR="0"><wp:extent cx="{cx}" cy="{cy}"/>'
                f'<wp:effectExtent l="0" t="0" r="0" b="0"/>{self._graphic(rid, cx, cy)}</wp:inline></w:drawing></w:r>')

    def behind_picture(self, picture: lay.Picture) -> str:
        """Imagen detrás del texto, en su sitio exacto de la página (fondos, membretes)."""
        rid = picture.media or self.media(picture.data, picture.ext)
        cx, cy = _emu(picture.x1 - picture.x0), _emu(picture.y1 - picture.y0)
        return ('<w:r><w:drawing><wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0" '
                f'relativeHeight="{self._drawing + 1}" behindDoc="1" locked="0" layoutInCell="1" allowOverlap="1">'
                '<wp:simplePos x="0" y="0"/>'
                f'<wp:positionH relativeFrom="page"><wp:posOffset>{_emu(picture.x0)}</wp:posOffset></wp:positionH>'
                f'<wp:positionV relativeFrom="page"><wp:posOffset>{_emu(picture.y0)}</wp:posOffset></wp:positionV>'
                f'<wp:extent cx="{cx}" cy="{cy}"/><wp:effectExtent l="0" t="0" r="0" b="0"/><wp:wrapNone/>'
                f'{self._graphic(rid, cx, cy)}</wp:anchor></w:drawing></w:r>')

    # ---------- párrafos ----------
    def _runs(self, paragraph: lay.Paragraph) -> str:
        """Las líneas del párrafo unidas en un texto que fluye (sin saltos de línea a la fuerza)."""
        runs: list[lay.Run] = []
        for number, line in enumerate(paragraph.lines):
            line_runs = []
            for k, segment in enumerate(line.segments):
                copies = [replace(r) for r in segment.runs]
                if k and copies:
                    copies[0].text = "\t" + copies[0].text
                line_runs.extend(copies)
            if number and runs and line_runs:
                last = runs[-1]
                head = line_runs[0].text
                if paragraph.align in ("center", "right"):
                    last.text += "\n"  # títulos y direcciones: cada línea donde estaba
                elif re.search(r"[^\W\d_]-$", last.text) and head[:1].islower():
                    last.text = last.text[:-1]  # palabra partida con guion al final de la línea
                elif not last.text.endswith((" ", "\t", "/")):
                    last.text += " "
            runs.extend(line_runs)
        merged: list[lay.Run] = []
        for run in runs:
            if merged and merged[-1].same_format(run):
                merged[-1].text += run.text
            else:
                merged.append(run)
        for run in merged:
            self.fonts[run.font] = self.fonts.get(run.font, 0) + len(run.text)
        xml = []
        index = 0
        while index < len(merged):
            run = merged[index]
            if run.link:
                group = []
                while index < len(merged) and merged[index].link == run.link:
                    group.append(_run_xml(merged[index]))
                    index += 1
                xml.append(f'<w:hyperlink r:id="{self.link(run.link)}" w:history="1">{"".join(group)}</w:hyperlink>')
                continue
            xml.append(_run_xml(run))
            index += 1
        return "".join(xml)

    def _list_numbering(self, paragraph: lay.Paragraph, column: lay.Column) -> str:
        marker = paragraph.marker
        state = self._list
        if marker is None:
            # Un párrafo a la altura del texto de la lista la continúa; uno más a la izquierda la cierra.
            if state is not None and paragraph.left < state.text_x - 2:
                self._list = None
            return ""
        level = None
        if state is not None:
            for k, x in enumerate(state.levels):
                if abs(x - marker.x) < 3:
                    level = k
                    break
            if level is None:
                if marker.x > state.levels[-1] + 3 and len(state.levels) < 9:
                    state.levels.append(marker.x)
                    level = len(state.levels) - 1
                else:
                    state = None
            elif level == 0 and state.formats.get(0) and (state.formats[0].kind, state.formats[0].suffix) != \
                    (marker.kind, marker.suffix):
                state = None
        if state is None:
            state = _ListState(len(self.lists) + 1, [marker.x])
            text_runs = [r for line in paragraph.lines for r in line.runs if r.text.strip()]
            state.font = text_runs[0].font if text_runs else lay.SANS_FALLBACK
            self.lists.append(state)
            level = 0
        self._list = state
        state.text_x = paragraph.first
        marker.level = level
        state.formats.setdefault(level, marker)
        return f'<w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="{state.num_id}"/></w:numPr>'

    def paragraph(self, paragraph: lay.Paragraph, column: lay.Column, before: float,
                  box: tuple[str, float, float] | None = None, frame: lay.Column | None = None) -> _Block:
        """`box`: (bordes y fondo en XML, x izquierda y x derecha del texto) si va dentro de un recuadro de color.
        `frame`: la columna, si el párrafo va en un marco fijo en su sitio de la página (encabezado o pie)."""
        head = ""
        if paragraph.heading:
            head += f'<w:pStyle w:val="Heading{paragraph.heading}"/>'
        if frame is not None:
            top = _paragraph_box(paragraph)[0]
            head += (f'<w:framePr w:w="{_tw(frame.x1 - frame.x0)}" w:hRule="auto" w:wrap="around" w:hAnchor="page" '
                     f'w:vAnchor="page" w:x="{_tw(frame.x0)}" w:y="{_tw(max(0.0, top))}"/>')
        head += self._list_numbering(paragraph, column)
        if box is not None:
            head += box[0]
        elif paragraph.rule_below is not None:
            rule = paragraph.rule_below
            last = paragraph.lines[-1]
            space = max(0, min(31, round(rule.y - (last.baseline + last.descent))))
            head += (f'<w:pBdr><w:bottom w:val="single" w:sz="{max(2, min(96, round(rule.width * 8)))}" '
                     f'w:space="{space}" w:color="{_hex(rule.color)}"/></w:pBdr>')
        if paragraph.tabs:
            head += "<w:tabs>" + "".join(
                f'<w:tab w:val="{kind}" w:pos="{max(0, _tw(x - column.x0))}"/>' for kind, x in paragraph.tabs) + "</w:tabs>"
        left = paragraph.left if len(paragraph.lines) > 1 else paragraph.first
        first_line = paragraph.first - left
        right = 0.0
        align = paragraph.align
        if box is not None and align in ("center", "right", "justify"):
            left, right = (box[1], column.x1 - box[2]) if align != "justify" else (left, column.x1 - box[2])
            first_line = 0.0 if align != "justify" else first_line
        elif align == "center":
            # Sangrías iguales a los dos lados del centro original: queda centrado donde estaba.
            center = (paragraph.x0 + paragraph.x1) / 2
            half = max(min(center - column.x0, column.x1 - center), (paragraph.x1 - paragraph.x0) / 2)
            left, first_line = max(column.x0, center - half), 0.0
            right = max(0.0, column.x1 - (center + half))
        elif box is not None:
            right = column.x1 - box[2]
        elif align == "right":
            left, first_line = column.x0, 0.0
            right = column.x1 - paragraph.right
        elif align == "justify" and column.x1 - paragraph.right > 3:
            right = column.x1 - paragraph.right
        indent_left = left - column.x0
        if paragraph.marker is not None:
            hanging = max(0.0, paragraph.first - paragraph.marker.x)
            indent = f'<w:ind w:left="{_tw(indent_left)}" w:right="{_tw(max(0, right))}" w:hanging="{_tw(hanging)}"/>'
        elif first_line >= 0:
            indent = (f'<w:ind w:left="{_tw(indent_left)}" w:right="{_tw(max(0, right))}" '
                      f'w:firstLine="{_tw(first_line)}"/>')
        else:
            indent = (f'<w:ind w:left="{_tw(indent_left)}" w:right="{_tw(max(0, right))}" '
                      f'w:hanging="{_tw(-first_line)}"/>')
        first_run = paragraph.lines[0].runs[0]
        mark = f'<w:rPr><w:sz w:val="{max(2, round(first_run.size * 2))}"/></w:rPr>'
        return _Block("p", self._runs(paragraph), before, 0.0, paragraph.line_height, head, indent,
                      _ALIGN.get(align, "left"), mark)

    def picture_block(self, picture: lay.Picture, column: lay.Column, before: float) -> _Block:
        width = column.x1 - column.x0
        center = (picture.x0 + picture.x1) / 2
        indent = ""
        if abs(center - (column.x0 + column.x1) / 2) < max(4, 0.02 * width) and picture.x0 - column.x0 > 6:
            align = "center"
        elif column.x1 - picture.x1 < 4 and picture.x0 - column.x0 > 0.2 * width:
            align = "right"
        else:
            align = "left"
            indent = f'<w:ind w:left="{_tw(max(0.0, picture.x0 - column.x0))}"/>'
        return _Block("p", self.inline_picture(picture), before, 0.0, None, "", indent, align,
                      '<w:rPr><w:sz w:val="2"/></w:rPr>')

    def rule_block(self, rule: lay.Rule, column: lay.Column, before: float) -> _Block:
        head = (f'<w:pBdr><w:bottom w:val="single" w:sz="{max(2, min(96, round(rule.width * 8)))}" w:space="0" '
                f'w:color="{_hex(rule.color)}"/></w:pBdr>')
        indent = (f'<w:ind w:left="{_tw(max(0.0, rule.x0 - column.x0))}" '
                  f'w:right="{_tw(max(0.0, column.x1 - rule.x1))}"/>')
        return _Block("p", "", before, 0.0, 1.0, head, indent, "", '<w:rPr><w:sz w:val="2"/></w:rPr>')

    def spacer(self, height: float) -> _Block:
        return _Block("p", "", 0.0, 0.0, max(1.0, height), "", "", "", '<w:rPr><w:sz w:val="2"/></w:rPr>')

    # ---------- tablas ----------
    def table(self, table: lay.Table, column: lay.Column) -> str:
        widths = [max(1, _tw(b - a)) for a, b in zip(table.cols, table.cols[1:])]
        heights = [b - a for a, b in zip(table.rows, table.rows[1:])]
        rows, cols = len(heights), len(widths)
        grid: list[list[int | None]] = [[None] * cols for _ in range(rows)]
        for index, cell in enumerate(table.cells):
            for r in range(cell.row, min(rows, cell.row + cell.rowspan)):
                for c in range(cell.col, min(cols, cell.col + cell.colspan)):
                    if grid[r][c] is None:
                        grid[r][c] = index
        size = max(2, min(96, round(table.border_width * 8)))
        color = _hex(table.border_color)
        line = f'w:val="single" w:sz="{size}" w:space="0" w:color="{color}"'
        none = 'w:val="nil"'
        sides = {"all": ("top", "left", "bottom", "right", "insideH", "insideV"),
                 "box": ("top", "left", "bottom", "right", "insideH"),
                 "horizontal": ("top", "bottom", "insideH")}[table.borders]
        borders = "".join(f'<w:{side} {line if side in sides else none}/>'
                          for side in ("top", "left", "bottom", "right", "insideH", "insideV"))
        pad = _tw(table.padding)
        xml = [f'<w:tbl><w:tblPr><w:tblW w:w="{sum(widths)}" w:type="dxa"/>'
               f'<w:tblInd w:w="{_tw(table.cols[0] - column.x0)}" w:type="dxa"/>'
               f'<w:tblBorders>{borders}</w:tblBorders><w:tblLayout w:type="fixed"/>'
               f'<w:tblCellMar><w:top w:w="0" w:type="dxa"/><w:left w:w="{pad}" w:type="dxa"/>'
               f'<w:bottom w:w="0" w:type="dxa"/><w:right w:w="{pad}" w:type="dxa"/></w:tblCellMar>'
               '<w:tblLook w:val="0000" w:firstRow="0" w:lastRow="0" w:firstColumn="0" w:lastColumn="0" '
               'w:noHBand="1" w:noVBand="1"/></w:tblPr><w:tblGrid>']
        xml += [f'<w:gridCol w:w="{w}"/>' for w in widths]
        xml.append("</w:tblGrid>")
        for r in range(rows):
            xml.append(f'<w:tr><w:trPr><w:trHeight w:val="{_tw(heights[r])}" w:hRule="atLeast"/></w:trPr>')
            c = 0
            while c < cols:
                index = grid[r][c]
                if index is None:
                    xml.append(f'<w:tc><w:tcPr><w:tcW w:w="{widths[c]}" w:type="dxa"/></w:tcPr><w:p/></w:tc>')
                    c += 1
                    continue
                cell = table.cells[index]
                span = min(cell.colspan, cols - c)
                width = sum(widths[c:c + span])
                props = f'<w:tcW w:w="{width}" w:type="dxa"/>'
                if span > 1:
                    props += f'<w:gridSpan w:val="{span}"/>'
                starts = cell.row == r
                if cell.rowspan > 1:
                    props += '<w:vMerge w:val="restart"/>' if starts else "<w:vMerge/>"
                if cell.fill is not None:
                    props += f'<w:shd w:val="clear" w:color="auto" w:fill="{_hex(cell.fill)}"/>'
                if cell.valign != "top":
                    props += f'<w:vAlign w:val="{cell.valign}"/>'
                body = self._cell_body(cell, table) if starts else "<w:p/>"
                xml.append(f"<w:tc><w:tcPr>{props}</w:tcPr>{body}</w:tc>")
                c += span
            xml.append("</w:tr>")
        xml.append("</w:tbl>")
        return "".join(xml)

    def _cell_body(self, cell: lay.Cell, table: lay.Table) -> str:
        if not cell.paragraphs:
            return "<w:p/>"
        inner = lay.Column(cell.x0 + table.padding, cell.x1 - table.padding)
        saved = self._list
        self._list = None
        blocks = []
        cursor = None
        for item in cell.paragraphs:
            if isinstance(item, lay.Picture):
                top, bottom = item.y0, item.y1
                before = 0.0 if cursor is None else max(0.0, top - cursor)
                blocks.append(self.picture_block(item, inner, before))
            else:
                top, bottom = _paragraph_box(item)
                before = (cell.top_gap if cell.valign == "top" else 0.0) if cursor is None else max(0.0, top - cursor)
                blocks.append(self.paragraph(item, inner, min(before, 24.0) if cursor is None else before))
            cursor = bottom if cursor is None else max(cursor, top) + (bottom - top)
        self._list = saved
        return "".join(block.xml() for block in blocks)

    # ---------- páginas ----------
    def add_page(self, page: lay.PageLayout) -> None:
        """Una página del PDF: una sección nueva con su tamaño y márgenes (y otra por cada franja con columnas)."""
        width, height = page.width, page.height
        page_start = len(self.blocks)
        self._list = None
        for font, kind in page.fonts.items():
            self.font_kinds.setdefault(font, kind)
        if not page.bands:
            self.blocks.append(self.spacer(1.0))
            sections: list[tuple[int, list[lay.Column]]] = [(page_start, [])]
            top = bottom = left = right = 36.0
        else:
            left, right = page.left, width - page.right
            top = max(0.0, page.top - 6)
            # Un poco de holgura abajo: si en Word el texto ocupa algo más, no salta a otra página.
            space = height - page.bottom
            bottom = max(0.0, min(space - 14, space * 0.5))
            cursor = top
            sections = []
            for band in page.bands:
                start = len(self.blocks)
                bottoms = []
                for k, column in enumerate(band.columns):
                    bottoms.append(self._column(column, cursor))
                    if k < len(band.columns) - 1:
                        brk = self.spacer(1.0)
                        brk.content = '<w:r><w:rPr><w:sz w:val="2"/></w:rPr><w:br w:type="column"/></w:r>'
                        self.blocks.append(brk)
                cursor = max(bottoms)
                if len(self.blocks) == start:
                    continue
                if sections and len(sections[-1][1]) == 1 and len(band.columns) == 1:
                    continue  # sigue la misma sección de una columna
                sections.append((start, band.columns))
            if not sections:
                self.blocks.append(self.spacer(1.0))
                sections = [(page_start, [])]
        # Al principio de la página: los marcos fijos (encabezado y pie) y las imágenes de fondo. Así no se van a
        # otra página aunque el texto de esta ocupe en Word algo más que en el PDF.
        prefix = self._page_frames
        self._page_frames = []
        if page.behind:
            anchors = "".join(self.behind_picture(p) for p in page.behind)
            target = next((b for b in self.blocks[page_start:] if b.kind == "p"), None)
            if target is None:
                target = self.spacer(1.0)
                prefix.insert(0, target)
            target.content = anchors + target.content
        if prefix:
            self.blocks[page_start:page_start] = prefix
            sections = [(page_start, sections[0][1])] + [(start + len(prefix), cols) for start, cols in sections[1:]]
        # Cada sección se cierra en su último párrafo (con un párrafo mínimo si acaba en tabla).
        for k in range(len(sections) - 1, -1, -1):
            end = sections[k + 1][0] if k + 1 < len(sections) else len(self.blocks)
            last = self.blocks[end - 1]
            if last.kind != "p":
                last = self.spacer(1.0)
                self.blocks.insert(end, last)
            last.section = self._section(page, top, bottom, left, right, sections[k][1], k == 0)

    def _box(self, items: list, index: int) -> tuple[str, float, float, float, float]:
        """Bordes del color del fondo (hacen de relleno interior) para el grupo de párrafos del recuadro."""
        shade = items[index].shade
        group = []
        for item in items[index:]:
            if not isinstance(item, lay.Paragraph) or item.shade is not shade:
                break
            group.append(item)
        top = _paragraph_box(group[0])[0]
        bottom = _paragraph_box(group[-1])[1]
        pads = [min(31.0, max(0.0, v)) for v in (top - shade.y0, min(p.x0 for p in group) - shade.x0,
                                                  shade.y1 - bottom, shade.x1 - max(p.x1 for p in group))]
        color = _hex(shade.color)
        sides = "".join(f'<w:{side} w:val="single" w:sz="4" w:space="{round(pad)}" w:color="{color}"/>'
                        for side, pad in zip(("top", "left", "bottom", "right"), pads))
        xml = f'<w:pBdr>{sides}</w:pBdr><w:shd w:val="clear" w:color="auto" w:fill="{color}"/>'
        return xml, shade.x0 + pads[1], shade.x1 - pads[3], pads[0], pads[2]

    def _column(self, column: lay.Column, cursor: float) -> float:
        previous: _Block | None = None
        items = column.items
        box = None
        for index, item in enumerate(items):
            if isinstance(item, lay.Paragraph) and item.frame:
                self._page_frames.append(self.paragraph(item, column, 0.0, frame=column))
                continue
            if isinstance(item, lay.Paragraph) and item.shade is not None:
                first = box is None or (index and getattr(items[index - 1], "shade", None) is not item.shade)
                if first:
                    box = self._box(items, index)
                last = index + 1 == len(items) or getattr(items[index + 1], "shade", None) is not item.shade
                top, bottom = _paragraph_box(item)
                height = bottom - top
                if first:
                    # Fuera del recuadro, el espacio de antes; dentro, el relleno de arriba (el borde superior).
                    block = self.paragraph(item, column, max(0.0, item.shade.y0 - cursor), box[:3])
                    cursor = max(cursor, item.shade.y0) + 0.5 + box[3] + height
                else:
                    block = self.paragraph(item, column, max(0.0, top - cursor), box[:3])
                    cursor = max(cursor, top) + height
                if last:
                    cursor += box[4] + 0.5
                    box = None
                self.blocks.append(block)
                previous = block
                continue
            box = None
            if isinstance(item, lay.Paragraph):
                top, bottom = _paragraph_box(item)
                block = self.paragraph(item, column, max(0.0, top - cursor))
            elif isinstance(item, lay.Picture):
                top, bottom = item.y0, item.y1
                block = self.picture_block(item, column, max(0.0, top - cursor))
            elif isinstance(item, lay.Rule):
                top, bottom = item.y - 1.0, item.y + item.width
                block = self.rule_block(item, column, max(0.0, top - cursor))
            else:
                top, bottom = item.y0, item.y1
                gap = max(0.0, top - cursor)
                if previous is not None and previous.kind == "p":
                    previous.after = gap
                elif gap >= 1 or (previous is not None and previous.kind == "tbl"):
                    self.blocks.append(self.spacer(max(1.0, gap)))
                block = _Block("tbl", self.table(item, column))
                self._list = None
            self.blocks.append(block)
            previous = block
            cursor = max(cursor, top) + (bottom - top)
        return cursor

    @staticmethod
    def _section(page: lay.PageLayout, top: float, bottom: float, left: float, right: float,
                 columns: list[lay.Column], page_start: bool) -> str:
        width, height = page.width, page.height
        orient = ' w:orient="landscape"' if width > height else ""
        kind = "nextPage" if page_start else "continuous"
        props = (f'<w:sectPr><w:type w:val="{kind}"/><w:pgSz w:w="{_tw(width)}" w:h="{_tw(height)}"{orient}/>'
                 f'<w:pgMar w:top="{_tw(top)}" w:right="{_tw(max(0.0, right))}" w:bottom="{_tw(bottom)}" '
                 f'w:left="{_tw(max(0.0, left))}" w:header="{_tw(min(top, 36))}" w:footer="{_tw(min(bottom, 36))}" '
                 'w:gutter="0"/>')
        if len(columns) > 1:
            props += f'<w:cols w:num="{len(columns)}" w:space="0" w:equalWidth="0">'
            for k, column in enumerate(columns):
                space = columns[k + 1].x0 - column.x1 if k + 1 < len(columns) else 0
                props += f'<w:col w:w="{_tw(column.x1 - column.x0)}" w:space="{_tw(max(0.0, space))}"/>'
            props += "</w:cols>"
        else:
            props += '<w:cols w:space="720"/>'
        return props + "</w:sectPr>"

    # ---------- documento ----------
    def document_xml(self) -> str:
        blocks = list(self.blocks)
        last_section = ""
        if blocks and blocks[-1].kind == "p" and blocks[-1].section:
            last_section = blocks[-1].section
            blocks[-1].section = ""
        body = "".join(block.xml() for block in blocks)
        return f"{_HEADER}<w:document {_ROOT_NS}><w:body>{body}{last_section}</w:body></w:document>"

    def numbering_xml(self) -> str:
        abstract, nums = [], []
        for state in self.lists:
            levels = []
            for level in sorted(state.formats):
                marker = state.formats[level]
                if marker.kind == "bullet":
                    text = _text(marker.symbol)
                else:
                    text = _text(f"{marker.prefix}%{level + 1}{marker.suffix}")
                run = marker.run
                font = state.font if run is None or run.font in _SYMBOL_FONTS or marker.kind == "bullet" else run.font
                rpr = f'<w:rFonts w:ascii="{_text(font)}" w:hAnsi="{_text(font)}" w:cs="{_text(font)}"/>'
                if run is not None:
                    if run.bold and marker.kind != "bullet":
                        rpr += "<w:b/>"
                    if run.color:
                        rpr += f'<w:color w:val="{_hex(run.color)}"/>'
                    rpr += f'<w:sz w:val="{max(2, round(run.size * 2))}"/>'
                levels.append(
                    f'<w:lvl w:ilvl="{level}"><w:start w:val="{max(1, marker.number)}"/>'
                    f'<w:numFmt w:val="{marker.kind}"/><w:lvlText w:val="{text}"/><w:lvlJc w:val="left"/>'
                    f'<w:pPr><w:ind w:left="{720 * (level + 1)}" w:hanging="360"/></w:pPr><w:rPr>{rpr}</w:rPr></w:lvl>')
            abstract.append(f'<w:abstractNum w:abstractNumId="{state.num_id}">'
                            f'<w:multiLevelType w:val="hybridMultilevel"/>{"".join(levels)}</w:abstractNum>')
            nums.append(f'<w:num w:numId="{state.num_id}"><w:abstractNumId w:val="{state.num_id}"/></w:num>')
        return f'{_HEADER}<w:numbering xmlns:w="{_W}">{"".join(abstract)}{"".join(nums)}</w:numbering>'

    def styles_xml(self, font: str, size: float) -> str:
        font = _text(font)
        half = round(size * 2)
        headings = "".join(
            f'<w:style w:type="paragraph" w:styleId="Heading{n}"><w:name w:val="heading {n}"/>'
            f'<w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:uiPriority w:val="9"/><w:qFormat/>'
            f'<w:pPr><w:keepNext/><w:outlineLvl w:val="{n - 1}"/></w:pPr></w:style>' for n in range(1, 7))
        return (
            f'{_HEADER}<w:styles xmlns:w="{_W}"><w:docDefaults><w:rPrDefault><w:rPr>'
            f'<w:rFonts w:ascii="{font}" w:hAnsi="{font}" w:eastAsia="{font}" w:cs="{font}"/>'
            f'<w:sz w:val="{half}"/><w:szCs w:val="{half}"/></w:rPr></w:rPrDefault>'
            '<w:pPrDefault><w:pPr><w:widowControl w:val="0"/><w:spacing w:after="0" w:line="240" w:lineRule="auto"/>'
            '</w:pPr></w:pPrDefault></w:docDefaults>'
            '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/></w:style>'
            f"{headings}"
            '<w:style w:type="character" w:default="1" w:styleId="DefaultParagraphFont">'
            '<w:name w:val="Default Paragraph Font"/><w:uiPriority w:val="1"/><w:semiHidden/><w:unhideWhenUsed/></w:style>'
            '<w:style w:type="table" w:default="1" w:styleId="TableNormal"><w:name w:val="Normal Table"/>'
            '<w:uiPriority w:val="99"/><w:semiHidden/><w:unhideWhenUsed/><w:tblPr><w:tblInd w:w="0" w:type="dxa"/>'
            '<w:tblCellMar><w:top w:w="0" w:type="dxa"/><w:left w:w="108" w:type="dxa"/><w:bottom w:w="0" w:type="dxa"/>'
            '<w:right w:w="108" w:type="dxa"/></w:tblCellMar></w:tblPr></w:style>'
            '<w:style w:type="numbering" w:default="1" w:styleId="NoList"><w:name w:val="No List"/>'
            '<w:uiPriority w:val="99"/><w:semiHidden/><w:unhideWhenUsed/></w:style>'
            "</w:styles>")

    def font_table_xml(self) -> str:
        """Cada letra con su familia y una alternativa corriente, que Word usa si falta la original."""
        alternatives = {"roman": "Times New Roman", "swiss": "Arial", "modern": "Courier New"}
        fonts = []
        for font in sorted(set(self.fonts) | {state.font for state in self.lists}):
            kind = self.font_kinds.get(font, "swiss")
            alternative = alternatives[kind]
            alt = f'<w:altName w:val="{alternative}"/>' if font != alternative else ""
            pitch = "fixed" if kind == "modern" else "variable"
            fonts.append(f'<w:font w:name="{_text(font)}">{alt}<w:family w:val="{kind}"/><w:pitch w:val="{pitch}"/>'
                         "</w:font>")
        return f'{_HEADER}<w:fonts xmlns:w="{_W}">{"".join(fonts)}</w:fonts>'

    def save(self, metadata: dict, size: float) -> None:
        body_font = max(self.fonts, key=self.fonts.get) if self.fonts else "Calibri"
        parts = {
            "word/fontTable.xml": self.font_table_xml(),
            "word/document.xml": self.document_xml(),
            "word/styles.xml": self.styles_xml(body_font, size),
            "word/numbering.xml": self.numbering_xml(),
            "word/settings.xml": (
                f'{_HEADER}<w:settings xmlns:w="{_W}"><w:defaultTabStop w:val="720"/>'
                '<w:compat><w:compatSetting w:name="compatibilityMode" w:uri="http://schemas.microsoft.com/office/word" '
                'w:val="15"/></w:compat></w:settings>'),
            "docProps/core.xml": self._core(metadata),
        }
        rels = [f'<Relationship Id="rId1" Type="{_R}/styles" Target="styles.xml"/>',
                f'<Relationship Id="rId2" Type="{_R}/numbering" Target="numbering.xml"/>',
                f'<Relationship Id="rId3" Type="{_R}/settings" Target="settings.xml"/>',
                f'<Relationship Id="rId4" Type="{_R}/fontTable" Target="fontTable.xml"/>']
        for rid, kind, target in self.relationships:
            mode = ' TargetMode="External"' if kind == "hyperlink" else ""
            rels.append(f'<Relationship Id="{rid}" Type="{_R}/{kind}" Target="{_text(target)}"{mode}/>')
        parts["word/_rels/document.xml.rels"] = (
            f'{_HEADER}<Relationships xmlns="{_REL_PKG}">{"".join(rels)}</Relationships>')
        parts["_rels/.rels"] = (
            f'{_HEADER}<Relationships xmlns="{_REL_PKG}">'
            f'<Relationship Id="rId1" Type="{_R}/officeDocument" Target="word/document.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/'
            'core-properties" Target="docProps/core.xml"/></Relationships>')
        defaults = "".join(f'<Default Extension="{ext}" ContentType="image/{ext}"/>' for ext in sorted(self._extensions))
        main = "application/vnd.openxmlformats-officedocument.wordprocessingml"
        parts["[Content_Types].xml"] = (
            f'{_HEADER}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            f'<Default Extension="xml" ContentType="application/xml"/>{defaults}'
            f'<Override PartName="/word/document.xml" ContentType="{main}.document.main+xml"/>'
            f'<Override PartName="/word/styles.xml" ContentType="{main}.styles+xml"/>'
            f'<Override PartName="/word/numbering.xml" ContentType="{main}.numbering+xml"/>'
            f'<Override PartName="/word/settings.xml" ContentType="{main}.settings+xml"/>'
            f'<Override PartName="/word/fontTable.xml" ContentType="{main}.fontTable+xml"/>'
            '<Override PartName="/docProps/core.xml" '
            'ContentType="application/vnd.openxmlformats-package.core-properties+xml"/></Types>')
        for name, content in parts.items():
            self.archive.writestr(name, content)

    @staticmethod
    def _core(metadata: dict) -> str:
        fields = ""
        if metadata.get("title"):
            fields += f"<dc:title>{_text(metadata['title'])}</dc:title>"
        if metadata.get("author"):
            fields += f"<dc:creator>{_text(metadata['author'])}</dc:creator>"
        if metadata.get("subject"):
            fields += f"<dc:subject>{_text(metadata['subject'])}</dc:subject>"
        return (f'{_HEADER}<cp:coreProperties '
                'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
                f'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">{fields}</cp:coreProperties>')


def _paragraph_box(paragraph: lay.Paragraph) -> tuple[float, float]:
    """Dónde empieza y acaba el párrafo en Word: líneas de altura fija con la letra apoyada abajo."""
    height = paragraph.line_height
    first = paragraph.lines[0]
    top = first.baseline + first.descent - height
    bottom = top + height * len(paragraph.lines)
    if paragraph.rule_below is not None:
        bottom = max(bottom, paragraph.rule_below.y + paragraph.rule_below.width)
    return top, bottom


# ---------- conversión ----------
def scanned_pages(doc: pymupdf.Document, indices: list[int] | None = None, limit: int = 12) -> tuple[int, int]:
    """(páginas sin texto pero con imágenes, páginas miradas) entre las primeras `limit` de `indices`."""
    indices = list(range(doc.page_count)) if indices is None else indices
    checked = indices[:limit]
    count = 0
    for index in checked:
        page = doc[index]
        if not page_has_text(page) and page.get_images():
            count += 1
    return count, len(checked)


def pdf_to_word(
    source: PdfSource,
    output: str | os.PathLike,
    *,
    pages: str = "",
    ocr: bool = False,
    languages: list[str] | None = None,
    password: str | None = None,
    progress: ProgressCallback | None = None,
) -> WordResult:
    """Convierte el PDF en un .docx editable lo más parecido posible al original.

    Con `ocr`, las páginas escaneadas (sin texto) pasan por el reconocimiento de texto en
    `languages` y salen como texto editable; sin él, salen como imagen.
    """
    doc = open_pdf(source, password)
    try:
        indices = parse_page_selection(pages, doc.page_count, allow_empty_all=True)
        language = tessdata = None
        if ocr:
            languages = languages or ["spa"]
            tessdata = tessdata_for(languages)
            language = "+".join(languages)
        target = Path(output)
        if target.suffix.lower() != ".docx":
            target = target.with_name(target.name + ".docx")
        result = WordResult(target, len(indices))
        total = 2 * len(indices)

        def write(tmp: str) -> None:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as archive:
                writer = _Docx(archive)
                layouts = []
                for done, index in enumerate(indices):
                    report(progress, done, total)
                    page = lay.prepare_page(doc, index)
                    recognized = None
                    if ocr and not page_has_text(page) and page.get_images():
                        # Sobre la imagen de la página tal como se ve: también derecha si el escaneo está girado.
                        pix = page.get_pixmap(dpi=300, alpha=False)
                        recognized = pymupdf.open("pdf", pix.pdfocr_tobytes(language=language, tessdata=tessdata))
                        result.recognized += 1
                    try:
                        page_layout = lay.analyze_page(page, recognized[0] if recognized is not None else None)
                    finally:
                        if recognized is not None:
                            recognized.close()
                    if page_layout.scanned:
                        result.scanned += 1
                    writer.keep_pictures(page_layout)
                    layouts.append(page_layout)
                lay.assign_headings(layouts, doc.get_toc(simple=True), indices)
                size = lay.body_size(layouts)
                for done, page_layout in enumerate(layouts):
                    report(progress, len(indices) + done, total)
                    writer.add_page(page_layout)
                    layouts[done] = None  # las imágenes ya están en el archivo: se libera la memoria
                metadata = {key: (doc.metadata or {}).get(key, "") for key in ("title", "author", "subject")}
                writer.save(metadata, size)

        atomic_write(target, write)
        report(progress, total, total)
        return result
    finally:
        doc.close()

