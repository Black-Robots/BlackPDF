"""Render por teselas: lo que lo hace rápido no debe cambiar lo que se dibuja ni dejar nada sin dibujar."""

from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pymupdf
import pytest

from blackpdf.core import rendering


def _noise_jpeg(width: int, height: int, seed: int = 1) -> bytes:
    """Una «foto» con mucho detalle: tarda en descomprimirse, como una página escaneada."""
    block = bytes((i * 37 + seed * 101 + (i >> 3) * 11) % 256 for i in range(4096))
    samples = (block * (width * height * 3 // len(block) + 1))[: width * height * 3]
    pix = pymupdf.Pixmap(pymupdf.csRGB, width, height, samples, False)
    return pix.tobytes("jpg", jpg_quality=90)


def _scanned(pages: int = 1, size=(2000, 1500)) -> pymupdf.Document:
    """Páginas A4 con una foto grande cada una (distinta en cada página) y una imagen pequeña."""
    doc = pymupdf.open()
    small = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 60, 40), False)
    small.clear_with(120)
    for number in range(pages):
        page = doc.new_page()
        page.insert_image(pymupdf.Rect(40, 60, 555, 446), stream=_noise_jpeg(*size, seed=number + 1))
        page.insert_image(pymupdf.Rect(40, 500, 100, 540), pixmap=small)
    return pymupdf.open("pdf", doc.tobytes())


def _tile(dl: pymupdf.DisplayList, tx: int, ty: int, scale: float, size: int = 256) -> pymupdf.Pixmap:
    x0, y0 = tx * size / scale, ty * size / scale
    clip = pymupdf.Rect(x0, y0, x0 + size / scale, y0 + size / scale) & dl.rect
    return dl.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False, clip=clip)


def _whole_page(doc: pymupdf.Document, scale: float, page: int = 0) -> pymupdf.Pixmap:
    """La página entera de una vez, en un documento recién abierto: la referencia de cómo se dibuja."""
    fresh = pymupdf.open("pdf", doc.tobytes())
    return fresh[page].get_displaylist(annots=True).get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)


def _same_as(whole: pymupdf.Pixmap, tile: pymupdf.Pixmap) -> bool:
    piece = pymupdf.Pixmap(pymupdf.csRGB, tile.irect, False)
    piece.copy(whole, tile.irect)
    return piece.samples == tile.samples


def test_placed_images_lists_the_large_images_with_their_place():
    doc = _scanned()
    dl = doc[0].get_displaylist(annots=True)
    images = rendering.placed_images(dl)
    assert len(images) == 1, "la imagen pequeña no hace falta adelantarla"
    placed = images[0]
    assert (placed.image.w(), placed.image.h()) == (2000, 1500)
    assert abs(placed.rect - pymupdf.Rect(40, 60, 555, 446)) < 1


def test_placed_images_includes_the_mask_of_a_transparent_image():
    doc = pymupdf.open()
    page = doc.new_page()
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 1000, 800), True)
    pix.clear_with(90)
    page.insert_image(pymupdf.Rect(50, 50, 550, 450), pixmap=pix)
    doc = pymupdf.open("pdf", doc.tobytes())
    images = rendering.placed_images(doc[0].get_displaylist(annots=True))
    assert len(images) == 2, "la imagen y su máscara de transparencia"
    assert all((item.image.w(), item.image.h()) == (1000, 800) for item in images)


def test_placed_images_of_a_page_without_images_is_empty():
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 100), "solo texto")
    assert rendering.placed_images(doc[0].get_displaylist(annots=True)) == []


def test_decoded_bytes_follows_the_resolution_mupdf_decodes_at():
    doc = _scanned()
    placed = rendering.placed_images(doc[0].get_displaylist(annots=True))[0]
    # 2000 x 1500 puesta en 515 x 386 pt. A escala 4 se ve a 2060 px: entera. A escala 1, a 515 px: a un cuarto
    # sería 500 px (menos de lo que se ve), así que a la mitad. A escala 0,1 (51 px), a 1/32.
    assert rendering.decoded_bytes(placed, 4.0) == 2000 * 1500 * 3
    assert rendering.decoded_bytes(placed, 1.0) == 1000 * 750 * 3
    assert rendering.decoded_bytes(placed, 0.1) == 63 * 47 * 3
    # Es la cuenta que hace MuPDF: lo que devuelve al pedirle la imagen entera a esa escala mide eso.
    image = placed.image
    for scale in (4.0, 1.9, 1.0, 0.45, 0.1):
        ctm = pymupdf.mupdf.fz_concat(placed.transform, pymupdf.mupdf.FzMatrix(scale, 0, 0, scale, 0, 0))
        pix = pymupdf.mupdf.fz_get_pixmap_from_image(image, pymupdf.mupdf.FzIrect(0, 0, image.w(), image.h()), ctm)[0]
        assert pix.w() * pix.h() * pix.n() == rendering.decoded_bytes(placed, scale), scale
    assert rendering.fits_cache([placed], 1.0)
    assert not rendering.fits_cache([], 1.0)


def test_images_too_big_for_the_cache_are_left_alone():
    class Huge:
        def w(self):
            return 20000

        def h(self):
            return 15000

        def n(self):
            return 3

    transform = pymupdf.mupdf.FzMatrix(500, 0, 0, 375, 0, 0)
    huge = rendering.PlacedImage(Huge(), transform, pymupdf.Rect(0, 0, 500, 375))
    assert not rendering.fits_cache([huge], 40.0), "entera serían 900 MB"
    assert rendering.fits_cache([huge], 1.0), "vista pequeña se descomprime reducida y sí cabe"
    many = [huge] * 40
    assert not rendering.fits_cache(many, 4.0), "cada una cabe, todas juntas no"


@pytest.mark.parametrize("scale", [0.6, 1.0, 1.7, 2.0])
def test_tiles_from_the_whole_image_match_the_page_drawn_in_one_go(scale):
    """Con la imagen entera en la caché, cada tesela es exactamente el trozo que le toca de la página pintada de
    una vez (franja a franja, MuPDF la remuestrea desde otro origen y las teselas no casan al píxel)."""
    doc = _scanned()
    whole = _whole_page(doc, scale)
    dl = doc[0].get_displaylist(annots=True)
    for placed in rendering.placed_images(dl):
        rendering.decode_whole(placed, scale)
    for tx, ty in ((0, 0), (1, 1), (2, 1), (1, 2)):
        assert _same_as(whole, _tile(dl, tx, ty, scale)), (tx, ty)


def test_whole_image_in_the_cache_serves_every_tile():
    doc = _scanned(pages=2, size=(3000, 2200))
    scale = 2.0
    cold = doc[0].get_displaylist(annots=True)
    start = time.perf_counter()
    _tile(cold, 1, 1, scale)
    _tile(cold, 2, 2, scale)
    by_strips = time.perf_counter() - start
    warm = doc[1].get_displaylist(annots=True)
    for placed in rendering.placed_images(warm):
        rendering.decode_whole(placed, scale)
    start = time.perf_counter()
    _tile(warm, 1, 1, scale)
    _tile(warm, 2, 2, scale)
    from_cache = time.perf_counter() - start
    # Sin adelantarla, cada tesela descomprime su franja del JPEG (decenas de ms); con ella en caché, solo la pinta.
    assert from_cache * 3 < by_strips, (from_cache, by_strips)


# ---------- el render del visor ----------
@pytest.fixture(scope="module")
def qapp(tmp_path_factory):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication

    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(tmp_path_factory.mktemp("settings")))
    app = QApplication.instance() or QApplication([])
    yield app
    app.clipboard().clear()


def _renderer(doc: pymupdf.Document):
    from blackpdf.ui.document import PdfDocument
    from blackpdf.ui.render import PageRenderer

    model = PdfDocument(doc)
    return model, PageRenderer(model)


def _request_page(renderer, scale: float, page: int = 0) -> list:
    from blackpdf.ui.render import TILE, PageRenderer, TileKey

    size = renderer._model.page_size(page)
    columns = int(size.width() * scale // TILE) + 1
    rows = int(size.height() * scale // TILE) + 1
    keys = [TileKey(page, PageRenderer.scale_key(scale), tx, ty, False) for ty in range(rows) for tx in range(columns)]
    renderer.request_tiles([(key, scale) for key in keys])
    return keys


def _finish(renderer, limit: int = 2000) -> None:
    for _ in range(limit):
        if not renderer._tile_queue:
            return
        renderer._work()
    raise AssertionError("el render no termina")


def test_renderer_decodes_each_large_image_before_its_tiles(qapp, monkeypatch):
    model, renderer = _renderer(_scanned())
    calls = []
    original = rendering.decode_whole
    monkeypatch.setattr(rendering, "decode_whole", lambda placed, scale: (calls.append(scale), original(placed, scale)))
    keys = _request_page(renderer, 1.5)
    _finish(renderer)
    assert calls and all(scale == 1.5 for scale in calls)
    assert all(renderer.tile(key) is not None for key in keys), "todas las teselas, dibujadas"
    # Lo dibujado es lo que pinta MuPDF con la página entera de una vez.
    whole = _whole_page(model.doc, 1.5)
    for key in keys:
        tile = renderer.tile(key)
        piece = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(tile.rect.x(), tile.rect.y(), tile.rect.right() + 1,
                                                           tile.rect.bottom() + 1), False)
        piece.copy(whole, piece.irect)
        image = tile.image
        rows = [bytes(image.constScanLine(y))[: image.width() * 3] for y in range(image.height())]
        assert b"".join(rows) == bytes(piece.samples), (key.tx, key.ty)


def test_renderer_draws_the_tiles_even_if_the_image_never_stays_cached(qapp, monkeypatch):
    """Si descomprimirla tarda siempre (la caché de MuPDF no la guarda), se intenta una vez por tesela y se pinta."""
    _model, renderer = _renderer(_scanned())
    calls = []

    def slow(placed, scale):
        calls.append(scale)
        time.sleep(0.006)

    monkeypatch.setattr(rendering, "decode_whole", slow)
    keys = _request_page(renderer, 1.0)
    _finish(renderer)
    assert all(renderer.tile(key) is not None for key in keys)
    touching = [key for key in keys
                if renderer._tile_clip(key, 1.0, pymupdf.Rect(0, 0, 595, 842)).intersects(pymupdf.Rect(40, 60, 555, 446))]
    assert len(calls) == len(touching), "una vez por cada tesela que toca la imagen, no en bucle"


def test_renderer_leaves_pages_without_large_images_alone(qapp, monkeypatch):
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 100), "solo texto")
    _model, renderer = _renderer(doc)
    monkeypatch.setattr(rendering, "decode_whole", lambda placed, scale: pytest.fail("no hay nada que adelantar"))
    keys = _request_page(renderer, 1.0)
    _finish(renderer)
    assert all(renderer.tile(key) is not None for key in keys)


def test_renderer_forgets_the_images_of_a_changed_page(qapp):
    model, renderer = _renderer(_scanned(pages=2))
    for page in (0, 1):
        _request_page(renderer, 1.0, page)
        _finish(renderer)
    assert set(renderer._images) == {0, 1}
    renderer.invalidate([0])
    assert set(renderer._images) == {1}, "la lista de dibujo de la página 1 ya no vale: sus imágenes tampoco"
    renderer.release()
    assert not renderer._images and not renderer._lists


def test_finished_tiles_are_painted_before_any_thumbnail_starts(qapp):
    """La tanda que termina las teselas no sigue con las miniaturas: primero se ve la página nítida."""
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 100), "solo texto")
    _model, renderer = _renderer(doc)
    events = []
    renderer.tileReady.connect(lambda page: events.append("tesela"))
    renderer.thumbReady.connect(lambda page: events.append("miniatura"))
    renderer.request_thumbnail(0)
    keys = _request_page(renderer, 1.0)
    renderer._work()
    assert all(renderer.tile(key) is not None for key in keys), "unas teselas de texto caben en una tanda"
    assert renderer.thumbnail(0) is None and events == ["tesela"]
    renderer._work()
    assert renderer.thumbnail(0) is not None and events == ["tesela", "miniatura"]


# ---------- teselas por franjas (páginas lentas de dibujar) ----------
def _drawing(lines: int = 400) -> pymupdf.Document:
    """Una página con trazos y texto por toda ella (sin imágenes)."""
    doc = pymupdf.open()
    page = doc.new_page()
    shape = page.new_shape()
    for i in range(lines):
        x = 20 + (i * 37) % 550
        y = 20 + (i * 53) % 800
        shape.draw_line((x, y), (x + 40, y + 25))
        shape.finish(color=((i % 7) / 7, (i % 5) / 5, (i % 3) / 3), width=0.3 + (i % 4) * 0.4)
    shape.commit()
    for i in range(30):
        page.insert_text((30 + (i * 17) % 300, 40 + i * 26), f"cota {i} - plano de prueba", fontsize=7 + i % 5)
    return pymupdf.open("pdf", doc.tobytes())


def _text_page() -> pymupdf.Document:
    doc = pymupdf.open()
    page = doc.new_page()
    for i in range(60):
        page.insert_text((40, 30 + i * 13), f"línea {i}: texto de ejemplo para llenar la página de lado a lado, sin trazos",
                         fontsize=9)
    return pymupdf.open("pdf", doc.tobytes())


def _image_bytes(image) -> bytes:
    return b"".join(bytes(image.constScanLine(y))[: image.width() * 3] for y in range(image.height()))


def _difference(a: bytes, b: bytes) -> tuple[int, float]:
    """Mayor diferencia entre dos imágenes iguales de tamaño (0-255) y qué parte de sus valores difiere."""
    assert len(a) == len(b)
    deltas = [abs(x - y) for x, y in zip(a, b) if x != y]
    return max(deltas, default=0), len(deltas) / max(1, len(a))


def _slow(renderer) -> None:
    """Como si la página fuera lenta de dibujar: cada tesela, en cuatro franjas."""
    renderer._last_cost = 1e-6
    renderer._cost.clear()


@pytest.mark.parametrize("night", [False, True])
def test_a_tile_painted_in_bands_is_the_same_tile(qapp, night):
    from blackpdf.ui.render import TILE, PageRenderer, TileKey, night_pixmap

    model, renderer = _renderer(_text_page())
    scale = 1.37
    key = TileKey(0, PageRenderer.scale_key(scale), 0, 1, night)
    _slow(renderer)
    steps = []
    while True:
        done = renderer._render_tile(key, scale)
        steps.append(done)
        if done is not None:
            break
        _slow(renderer)  # que la medida real (rápida) no la devuelva a pintarse entera
        assert renderer.tile(key) is None, "a medias no se enseña"
    assert steps == [None, None, None, True], "cuatro franjas"
    expected = _tile(model.doc[0].get_displaylist(annots=True), 0, 1, scale, TILE)
    if night:
        night_pixmap(expected)
    tile = renderer.tile(key)
    assert (tile.rect.x(), tile.rect.y(), tile.rect.width(), tile.rect.height()) == (
        expected.x, expected.y, expected.width, expected.height)
    assert _image_bytes(tile.image) == bytes(expected.samples)


def test_bands_of_a_drawing_differ_no_more_than_tiles_already_do(qapp):
    """Los trazos finos no salen idénticos al píxel según por dónde se recorte (MuPDF redondea el suavizado de los
    bordes desde el recorte): pasa ya entre una tesela y la página entera, y por franjas no debe ir a más."""
    from blackpdf.ui.render import TILE, PageRenderer, TileKey

    model, renderer = _renderer(_drawing())
    scale = 1.37
    key = TileKey(0, PageRenderer.scale_key(scale), 0, 1, False)
    _slow(renderer)
    while renderer._render_tile(key, scale) is None:
        _slow(renderer)
    banded = _image_bytes(renderer.tile(key).image)
    dl = model.doc[0].get_displaylist(annots=True)
    whole_tile = _tile(dl, 0, 1, scale, TILE)
    page = dl.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
    from_page = pymupdf.Pixmap(pymupdf.csRGB, whole_tile.irect, False)
    from_page.copy(page, whole_tile.irect)
    usual, _ = _difference(bytes(whole_tile.samples), bytes(from_page.samples))
    worst, share = _difference(banded, bytes(whole_tile.samples))
    assert worst <= max(usual * 2, 24) and share < 0.05, (worst, share, usual)


def test_a_cheap_page_is_painted_whole(qapp):
    from blackpdf.ui.render import PageRenderer, TileKey

    _model, renderer = _renderer(_drawing(lines=5))
    key = TileKey(0, PageRenderer.scale_key(1.0), 0, 0, False)
    assert renderer._render_tile(key, 1.0) is True and renderer._partial is None


def test_bands_started_before_an_edit_are_not_mixed_with_the_new_page(qapp):
    from blackpdf.ui.render import TILE, PageRenderer, TileKey

    model, renderer = _renderer(_drawing())
    scale = 1.0
    key = TileKey(0, PageRenderer.scale_key(scale), 0, 0, False)
    _slow(renderer)
    assert renderer._render_tile(key, scale) is None, "primera franja, de la página de antes"
    model.edit("Dibujar", lambda doc: doc[0].draw_rect(pymupdf.Rect(10, 10, 300, 300), fill=(1, 0, 0)), pages=[0])
    _slow(renderer)
    while renderer._render_tile(key, scale) is None:
        _slow(renderer)
    expected = _tile(model.doc[0].get_displaylist(annots=True), 0, 0, scale, TILE)
    # Con una franja de antes (sin el cuadrado rojo) la diferencia sería de cientos; el suavizado, unas unidades.
    worst, _ = _difference(_image_bytes(renderer.tile(key).image), bytes(expected.samples))
    assert worst <= 24, "entera con lo de ahora"


def test_the_tile_in_progress_is_finished_first_or_dropped(qapp):
    from blackpdf.ui.render import PageRenderer, TileKey

    _model, renderer = _renderer(_drawing())
    scale = 1.0
    keys = [TileKey(0, PageRenderer.scale_key(scale), tx, ty, False) for ty in range(2) for tx in range(2)]
    _slow(renderer)
    assert renderer._render_tile(keys[3], scale) is None
    renderer.request_tiles([(key, scale) for key in keys])
    assert renderer._tile_queue[0][0] == keys[3], "la que va a medias, la primera: lo pintado no se tira"
    renderer.request_tiles([(key, scale) for key in keys[:2]])
    assert renderer._partial is None, "ya no se ve: se suelta"
    _finish(renderer)
    assert all(renderer.tile(key) is not None for key in keys[:2])


def test_work_emits_a_banded_tile_once_when_it_is_complete(qapp):
    _model, renderer = _renderer(_drawing())
    ready = []
    renderer.tileReady.connect(ready.append)
    _slow(renderer)
    keys = _request_page(renderer, 0.5)
    assert len(keys) == 1
    _finish(renderer)
    assert renderer.tile(keys[0]) is not None and ready == [0]
