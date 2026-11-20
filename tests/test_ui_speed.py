"""Lo que hace que la interfaz vaya ligera: cosas que no deben volver a hacerse antes de tiempo o de más."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pymupdf

from . import test_ui
from .test_ui import pump, wait_until

# Las mismas fixtures que las pruebas de la interfaz (la aplicación y una ventana recién abierta).
qapp = test_ui.qapp
window = test_ui.window


def _with_notes(path, notes: int = 3) -> None:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "texto", fontsize=12)
    for number in range(notes):
        page.add_text_annot((100, 150 + 40 * number), f"Nota {number + 1}")
    doc.save(path)
    doc.close()


def test_closed_comments_panel_is_not_built_on_open(qapp, window, tmp_path):
    """Con el panel de comentarios cerrado, abrir el documento no construye su lista (una tarjeta por comentario:
    con cientos, la primera página tardaba segundos en verse)."""
    from blackpdf.ui.comments import CommentCard
    from blackpdf.ui.settings import settings

    settings().comments_visible = False
    path = tmp_path / "notas.pdf"
    _with_notes(path)
    window.open_files([str(path)])
    pump(qapp, 0.6)
    tab = window.current_tab()
    assert tab.splitter.sizes()[2] == 0, "el panel está cerrado"
    assert not tab.comments.body.findChildren(CommentCard)
    try:
        tab.set_comments_visible(True)
        assert wait_until(qapp, lambda: len(tab.comments.body.findChildren(CommentCard)) == 3, 5), \
            "al abrirlo, la lista se hace"
    finally:
        tab.set_comments_visible(False)
        pump(qapp, 0.4)
