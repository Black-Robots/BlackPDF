"""Render perezoso de páginas por teselas, con caché LRU.

PyMuPDF no es seguro entre hilos, así que el render ocurre en el hilo de la
interfaz pero troceado: un temporizador procesa trabajos durante unos pocos
milisegundos y devuelve el control al bucle de eventos. Solo se renderiza
lo visible; mientras tanto se muestra una miniatura escalada.
"""

from __future__ import annotations

import math
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field

import pymupdf
from PySide6.QtCore import QObject, QRect, QTimer, Signal
from PySide6.QtGui import QColor, QImage

from ..core import rendering
from . import theme
from .document import PdfDocument

TILE = 512
THUMB_WIDTH = 240
"""Lado mayor de las miniaturas (píxeles lógicos), si nadie pide más."""
MAX_THUMB_WIDTH = 960
THUMB_STEP = 80
"""Las miniaturas crecen de tanto en tanto: al ensanchar el panel no se rehacen a cada píxel."""
MAX_THUMB_BYTES = 192 * 1024 * 1024
MAX_TILE_BYTES = 320 * 1024 * 1024
MAX_DISPLAY_LISTS = 32
MAX_THUMBS = 600
SLICE_SECONDS = 0.012
DECODE_NOTICEABLE = 0.004
"""Descomprimir una imagen grande que ha tardado más que esto cuenta como un trabajo: se mira el reloj antes de seguir."""
BAND_SECONDS = 0.012
"""Una tesela que tardaría más del doble (un plano con miles de trazos: 40-60 ms) se pinta por franjas de este
rato, para que el bucle de eventos atienda al ratón entre una y otra."""
MIN_BAND = 128
"""Alto mínimo de una franja, en píxeles: cada franja recorre la página entera otra vez, y con más de cuatro
por tesela eso ya se nota (un 15 % más de trabajo con ocho; un 5 % con cuatro)."""


@dataclass(frozen=True)
class TileKey:
    page: int
    scale: int
    """Escala * 1000 redondeada: identifica el nivel de zoom."""
    tx: int
    ty: int
    night: bool


@dataclass
class Tile:
    image: QImage
    rect: QRect
    """Posición en píxeles de dispositivo dentro de la página."""


@dataclass
class _Partial:
    """Una tesela a medio pintar, franja a franja de arriba abajo."""

    key: TileKey
    source: pymupdf.DisplayList
    rect: QRect
    band: int
    """Filas de cada franja."""
    rows: int = 0
    """Filas ya pintadas."""
    parts: list[bytes] = field(default_factory=list)


def invert_luminance(pix: pymupdf.Pixmap) -> None:
    """Invierte la luminosidad conservando el tono (el rojo sigue siendo rojo)."""
    native = getattr(pymupdf.mupdf, "fz_invert_pixmap_luminance", None)
    if native is not None:
        try:
            native(pix.this)
            return
        except Exception:
            pass
    pix.invert_irect(pix.irect)


def night_pixmap(pix: pymupdf.Pixmap) -> None:
    """Como se ven las páginas en modo noche: la luminosidad invertida y teñida con el papel y la tinta del tema."""
    p = theme.current()
    invert_luminance(pix)
    pix.tint_with(_rgb_int(p.qcolor("night_page")), _rgb_int(p.qcolor("night_ink")))


def night_color(color: QColor) -> QColor:
    """El color tal como se ve en modo noche (como las páginas)."""
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 1, 1), False)
    pix.set_pixel(0, 0, (color.red(), color.green(), color.blue()))
    night_pixmap(pix)
    r, g, b = pix.pixel(0, 0)
    return QColor(r, g, b, color.alpha())


def _rgb_int(color: QColor) -> int:
    return (color.red() << 16) | (color.green() << 8) | color.blue()


class PageRenderer(QObject):
    tileReady = Signal(int)
    thumbReady = Signal(int)

    def __init__(self, model: PdfDocument, parent: QObject | None = None):
        super().__init__(parent)
        self._model = model
        self._tiles: OrderedDict[TileKey, Tile] = OrderedDict()
        self._tile_bytes = 0
        self._lists: OrderedDict[int, pymupdf.DisplayList] = OrderedDict()
        self._images: OrderedDict[int, tuple[pymupdf.DisplayList, list[rendering.PlacedImage], dict[int, bool]]] = \
            OrderedDict()
        """Las imágenes grandes de cada página (de su lista de dibujo) y si, a cada escala, caben enteras en la caché."""
        self._decoding: tuple[TileKey | None, set[int]] = (None, set())
        """La tesela que se está preparando y las imágenes suyas que ya se han descomprimido (una vez cada una)."""
        self._partial: _Partial | None = None
        self._cost: dict[int, float] = {}
        """Segundos por píxel que ha costado pintar cada página (lo último medido; baja poco a poco)."""
        self._last_cost = 0.0
        self._thumbs: OrderedDict[tuple[int, bool], QImage] = OrderedDict()
        self._tile_queue: list[tuple[TileKey, float]] = []
        self._thumb_queue: list[tuple[int, bool, float]] = []
        self._thumb_dpr = 1.0
        self._thumb_width = THUMB_WIDTH
        self._thumb_bytes = 0
        self._stale: dict[TileKey, Tile] = {}
        """Lo que se veía antes del último cambio: se pinta mientras llegan las teselas nuevas."""
        self._preview: Callable[[int], pymupdf.Document | None] | None = None
        self._preview_lists: OrderedDict[int, tuple[pymupdf.Document | None, pymupdf.DisplayList | None]] = OrderedDict()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(0)
        self._timer.timeout.connect(self._work)
        model.aboutToReplace.connect(self._drop_lists)
        model.changed.connect(self.invalidate)
        model.layersChanged.connect(self.invalidate)

    # ---------- caché ----------
    def _drop_lists(self) -> None:
        self._lists.clear()
        self._images.clear()
        self._preview_lists.clear()

    def _retire_tiles(self, pages: set[int] | None) -> None:
        """Quita esas teselas de la caché, pero las guarda para pintarlas hasta que lleguen las nuevas."""
        for key in [k for k in self._tiles if pages is None or k.page in pages]:
            tile = self._tiles.pop(key)
            self._tile_bytes -= tile.image.sizeInBytes()
            self._stale[key] = tile

    def release(self) -> None:
        """La pestaña ha pasado a segundo plano: suelta las teselas y las listas de dibujo (lo que más memoria
        ocupa). Las miniaturas se quedan: al volver se ven mientras se dibuja otra vez lo que se ve."""
        self._tiles.clear()
        self._tile_bytes = 0
        self._stale.clear()
        self._partial = None
        self._drop_lists()
        self._tile_queue.clear()

    def invalidate(self, pages=None) -> None:
        if pages is None:
            self._retire_tiles(None)
            self._drop_lists()
            self._thumbs.clear()
            self._thumb_bytes = 0
        else:
            targets = set(pages)
            self._retire_tiles(targets)
            for page in targets:
                self._lists.pop(page, None)
                self._images.pop(page, None)
                self._preview_lists.pop(page, None)
            for key in [k for k in self._thumbs if k[0] in targets]:
                self._thumb_bytes -= self._thumbs.pop(key).sizeInBytes()
        self._tile_queue.clear()
        self._thumb_queue.clear()

    def set_preview(self, builder: Callable[[int], pymupdf.Document | None] | None) -> None:
        """Vista previa en directo de una herramienta (números de página, marca de agua...).

        Las páginas se pintan desde ``builder(i)``: una copia de la página con el cambio aplicado, o None si
        esa página no cambia. Con None se vuelve al documento. Las miniaturas siguen mostrando el original.
        """
        self._preview = builder
        self._preview_lists.clear()
        self._images.clear()
        self._retire_tiles(None)
        self._tile_queue.clear()

    def clear_tiles(self) -> None:
        self._tiles.clear()
        self._tile_bytes = 0

    def keep_latest_scale(self) -> None:
        """Al cambiar de zoom: conserva solo las teselas de la última escala usada.

        El visor las pinta escaladas mientras llegan las de la escala nueva, en vez de la miniatura
        borrosa; así el zoom y el ajuste al abrir un panel no pasan por un borrón.
        """
        if not self._tiles:
            return
        latest = next(reversed(self._tiles))
        for key in [k for k in self._tiles if (k.scale, k.night) != (latest.scale, latest.night)]:
            self._tile_bytes -= self._tiles.pop(key).image.sizeInBytes()

    def fallback_tiles(self, page: int, night: bool, scale: int) -> tuple[int, list[Tile]]:
        """Teselas ya hechas de la página, para pintarlas (escaladas) mientras faltan las de ``scale``.

        Las de otra escala del contenido actual, o lo que se veía antes del último cambio; de la escala
        más cercana.
        """
        by_scale: dict[int, list[Tile]] = {}
        for key, tile in self._stale.items():
            if key.page == page and key.night == night:
                by_scale.setdefault(key.scale, []).append(tile)
        fresh: dict[int, list[Tile]] = {}
        for key, tile in self._tiles.items():
            if key.page == page and key.night == night and key.scale != scale:
                fresh.setdefault(key.scale, []).append(tile)
        by_scale.update(fresh)
        if not by_scale or scale <= 0:
            return 0, []
        best = min(by_scale, key=lambda s: abs(math.log(s / scale)))
        return best, by_scale[best]

    def _display_list(self, index: int) -> pymupdf.DisplayList:
        dl = self._lists.get(index)
        if dl is not None:
            self._lists.move_to_end(index)
            return dl
        dl = self._model.doc[index].get_displaylist(annots=True)
        self._lists[index] = dl
        while len(self._lists) > MAX_DISPLAY_LISTS:
            self._images.pop(self._lists.popitem(last=False)[0], None)
        return dl

    # ---------- consultas ----------
    @staticmethod
    def scale_key(scale: float) -> int:
        return int(round(scale * 1000))

    def tile(self, key: TileKey) -> Tile | None:
        tile = self._tiles.get(key)
        if tile is not None:
            self._tiles.move_to_end(key)
        return tile

    def thumbnail(self, index: int, night: bool = False) -> QImage | None:
        image = self._thumbs.get((index, night))
        if image is not None:
            self._thumbs.move_to_end((index, night))
        return image

    def set_thumbnail_dpr(self, dpr: float) -> None:
        if abs(dpr - self._thumb_dpr) > 0.01:
            self._thumb_dpr = dpr
            self._thumbs.clear()
            self._thumb_bytes = 0

    def set_thumbnail_size(self, pixels: float) -> None:
        """Lado mayor con el que se ven las miniaturas. Si es más de lo que tienen, se vuelven a hacer;
        mientras tanto se sigue viendo la de antes, estirada."""
        size = min(MAX_THUMB_WIDTH, max(THUMB_WIDTH, int(-(-pixels // THUMB_STEP) * THUMB_STEP)))
        if size > self._thumb_width:
            self._thumb_width = size

    def _thumbnail_fresh(self, image: QImage) -> bool:
        return max(image.width(), image.height()) >= self._thumb_width * self._thumb_dpr - 2

    # ---------- peticiones ----------
    def request_tiles(self, keys: list[tuple[TileKey, float]]) -> None:
        """Sustituye la cola de teselas (ordenadas por prioridad)."""
        self._tile_queue = [(k, s) for k, s in keys if k not in self._tiles]
        if self._partial is not None:
            # La tesela que va por franjas se termina la primera si sigue haciendo falta: lo pintado no se tira.
            position = next((i for i, (k, _) in enumerate(self._tile_queue) if k == self._partial.key), None)
            if position is None:
                self._partial = None
            elif position:
                self._tile_queue.insert(0, self._tile_queue.pop(position))
        if not self._tile_queue:
            self._stale.clear()
        self._schedule()

    def pause_tiles(self) -> None:
        """Deja de renderizar lo pedido (durante una animación), sin olvidar lo que se veía."""
        self._tile_queue.clear()

    def request_thumbnail(self, index: int, night: bool = False, priority: bool = False) -> None:
        image = self._thumbs.get((index, night))
        if image is not None and self._thumbnail_fresh(image):
            return
        entry = (index, night, time.monotonic())
        self._thumb_queue = [e for e in self._thumb_queue if e[:2] != (index, night)]
        if priority:
            self._thumb_queue.insert(0, entry)
        else:
            self._thumb_queue.append(entry)
        self._schedule()

    def _schedule(self) -> None:
        if (self._tile_queue or self._thumb_queue) and not self._timer.isActive():
            self._timer.start()

    # ---------- trabajo ----------
    def _work(self) -> None:
        deadline = time.perf_counter() + SLICE_SECONDS
        done_tiles: set[int] = set()
        done_thumbs: set[int] = set()
        count = self._model.page_count
        while time.perf_counter() < deadline and (self._tile_queue or self._thumb_queue):
            if self._tile_queue:
                key, scale = self._tile_queue.pop(0)
                if key in self._tiles or key.page >= count:
                    continue
                if self._decode_image(key, scale):
                    # Descomprimir una foto ya es un rato: la tesela, después de mirar el reloj.
                    self._tile_queue.insert(0, (key, scale))
                    continue
                done = self._render_tile(key, scale)
                if done is None:
                    self._tile_queue.insert(0, (key, scale))  # va por franjas: queda el resto
                elif done:
                    done_tiles.add(key.page)
            else:
                if done_tiles:
                    # Lo que se ve ya está dibujado: que se pinte antes de ponerse con las miniaturas (la de un
                    # escaneado son 50 ms más de espera para ver nítida la página).
                    break
                index, night, _ = self._thumb_queue.pop(0)
                image = self._thumbs.get((index, night))
                if (image is not None and self._thumbnail_fresh(image)) or index >= count:
                    continue
                if self._render_thumbnail(index, night):
                    done_thumbs.add(index)
        if done_tiles and not self._tile_queue:
            # Ya está todo lo que se ve: lo de antes del cambio no hace falta.
            self._stale.clear()
        for page in done_tiles:
            self.tileReady.emit(page)
        for page in done_thumbs:
            self.thumbReady.emit(page)
        self._schedule()

    def _pixmap_to_image(self, pix: pymupdf.Pixmap, night: bool) -> QImage:
        if night:
            night_pixmap(pix)
        image = QImage(pix.samples_mv, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888)
        return image.copy()

    def _tile_list(self, index: int) -> pymupdf.DisplayList:
        """Lo que se pinta de la página: el documento o, con una vista previa, su copia con el cambio."""
        if self._preview is None:
            return self._display_list(index)
        entry = self._preview_lists.get(index)
        if entry is None:
            try:
                doc = self._preview(index)
                entry = (doc, doc[0].get_displaylist(annots=True) if doc is not None else None)
            except Exception:
                entry = (None, None)
            self._preview_lists[index] = entry
            while len(self._preview_lists) > MAX_DISPLAY_LISTS:
                self._preview_lists.popitem(last=False)
        else:
            self._preview_lists.move_to_end(index)
        return entry[1] if entry[1] is not None else self._display_list(index)

    @staticmethod
    def _tile_clip(key: TileKey, scale: float, bounds: pymupdf.Rect) -> pymupdf.Rect:
        x0 = key.tx * TILE / scale
        y0 = key.ty * TILE / scale
        return pymupdf.Rect(x0, y0, x0 + TILE / scale, y0 + TILE / scale) & bounds

    def _decode_image(self, key: TileKey, scale: float) -> bool:
        """Antes de pintar la tesela, deja descomprimida entera una de las imágenes grandes que toca.

        MuPDF descomprime de cada imagen solo la franja de la tesela, y un JPEG no se puede descomprimir a
        trozos: en un libro escaneado descomprimía la foto de la página una vez por tesela (seis teselas,
        seis veces). Con la imagen entera en su caché, todas las teselas la aprovechan.
        True si ha tardado: la tesela queda para la siguiente vuelta.
        """
        try:
            dl = self._tile_list(key.page)
        except Exception:
            return False
        entry = self._images.get(key.page)
        if entry is None or entry[0] is not dl:
            entry = (dl, rendering.placed_images(dl), {})
            self._images[key.page] = entry
            while len(self._images) > MAX_DISPLAY_LISTS:
                self._images.popitem(last=False)
        _, images, fits = entry
        if not images:
            return False
        if key.scale not in fits:
            fits[key.scale] = rendering.fits_cache(images, scale)
        if not fits[key.scale]:
            return False  # no cabrían enteras: como siempre, franja a franja
        clip = self._tile_clip(key, scale, dl.rect)
        if self._decoding[0] != key:
            self._decoding = (key, set())
        tried = self._decoding[1]
        for number, placed in enumerate(images):
            if number in tried or not placed.rect.intersects(clip):
                continue
            # Una sola vez por tesela: si la caché de MuPDF no la guardara, la tesela se pinta igualmente.
            tried.add(number)
            start = time.perf_counter()
            rendering.decode_whole(placed, scale)
            if time.perf_counter() - start > DECODE_NOTICEABLE:
                return True
        return False

    def _note_cost(self, page: int, seconds: float, pixels: int) -> None:
        cost = seconds / max(pixels, 1)
        old = self._cost.get(page)
        # Sube de golpe y baja despacio: en un plano, una zona vacía no dice que la siguiente sea barata.
        self._last_cost = self._cost[page] = cost if old is None else max(cost, old * 0.7)
        if len(self._cost) > 512:
            self._cost = {page: self._last_cost}

    def _band_rows(self, page: int, width: int, height: int) -> int:
        """Filas por franja para pintar esa tesela sin bloquear demasiado; `height` si cabe de una vez."""
        estimate = self._cost.get(page, self._last_cost) * width * height
        if estimate <= 2 * BAND_SECONDS:
            return height
        bands = min(math.ceil(estimate / BAND_SECONDS), max(1, height // MIN_BAND))
        return max(MIN_BAND, math.ceil(height / bands))

    def _render_tile(self, key: TileKey, scale: float) -> bool | None:
        """True si la tesela queda hecha, False si no se puede y None si va por franjas y aún faltan."""
        try:
            dl = self._tile_list(key.page)
        except Exception:
            return False
        clip = self._tile_clip(key, scale, dl.rect)
        if clip.is_empty:
            return False
        matrix = pymupdf.Matrix(scale, scale)
        partial = self._partial
        self._partial = None
        if partial is None or partial.key != key or partial.source is not dl:
            box = (clip * matrix).round()
            band = self._band_rows(key.page, box.width, box.height)
            partial = _Partial(key, dl, QRect(box.x0, box.y0, box.width, box.height), band) if band < box.height else None
        if partial is not None:
            done = self._render_band(partial, dl, clip, matrix, scale)
            if done is not False:
                return done
            # Las franjas no han casado al píxel con la tesela (redondeo): entera, de una vez.
        try:
            start = time.perf_counter()
            pix = dl.get_pixmap(matrix=matrix, alpha=False, clip=clip)
        except Exception:
            return False
        self._note_cost(key.page, time.perf_counter() - start, pix.width * pix.height)
        image = self._pixmap_to_image(pix, key.night)
        self._store_tile(key, Tile(image, QRect(pix.x, pix.y, pix.width, pix.height)))
        return True

    def _render_band(self, partial: _Partial, dl: pymupdf.DisplayList, clip: pymupdf.Rect, matrix: pymupdf.Matrix,
                     scale: float) -> bool | None:
        """Pinta la franja siguiente. True: tesela terminada; None: faltan franjas; False: no casa (se hará entera)."""
        rect = partial.rect
        top = rect.y() + partial.rows
        rows = min(partial.band, rect.height() - partial.rows)
        band_clip = pymupdf.Rect(clip.x0, top / scale, clip.x1, (top + rows) / scale)
        try:
            start = time.perf_counter()
            pix = dl.get_pixmap(matrix=matrix, alpha=False, clip=band_clip)
        except Exception:
            return False
        if (pix.x, pix.y, pix.width, pix.height) != (rect.x(), top, rect.width(), rows):
            return False
        self._note_cost(partial.key.page, time.perf_counter() - start, pix.width * pix.height)
        if partial.key.night:
            night_pixmap(pix)
        partial.parts.append(bytes(pix.samples_mv))
        partial.rows += rows
        if partial.rows < rect.height():
            self._partial = partial
            return None
        data = b"".join(partial.parts)
        image = QImage(data, rect.width(), rect.height(), rect.width() * 3, QImage.Format.Format_RGB888).copy()
        self._store_tile(partial.key, Tile(image, rect))
        return True

    def _store_tile(self, key: TileKey, tile: Tile) -> None:
        image = tile.image
        self._tiles[key] = tile
        self._tile_bytes += image.sizeInBytes()
        while self._tile_bytes > MAX_TILE_BYTES and len(self._tiles) > 1:
            _, old = self._tiles.popitem(last=False)
            self._tile_bytes -= old.image.sizeInBytes()

    def _render_thumbnail(self, index: int, night: bool) -> bool:
        """True si se ha hecho. Si falla no se avisa de que está lista: avisar haría que se volviera a pedir y a
        fallar sin parar (la página se queda en blanco)."""
        try:
            dl = self._display_list(index)
            rect = dl.rect
            scale = self._thumb_width * self._thumb_dpr / max(rect.width, rect.height, 1)
            pix = dl.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        except Exception:
            return False
        image = self._pixmap_to_image(pix, night)
        image.setDevicePixelRatio(self._thumb_dpr)
        old = self._thumbs.pop((index, night), None)
        if old is not None:
            self._thumb_bytes -= old.sizeInBytes()
        self._thumbs[(index, night)] = image
        self._thumb_bytes += image.sizeInBytes()
        # Con miniaturas grandes caben menos: lo que manda es la memoria.
        while len(self._thumbs) > 1 and (len(self._thumbs) > MAX_THUMBS or self._thumb_bytes > MAX_THUMB_BYTES):
            _, dropped = self._thumbs.popitem(last=False)
            self._thumb_bytes -= dropped.sizeInBytes()
        return True
