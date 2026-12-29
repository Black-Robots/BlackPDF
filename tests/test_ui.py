"""Pruebas de humo de la interfaz (sin pantalla): flujos reales con ratón simulado."""

from __future__ import annotations

import math
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pymupdf
import pytest
from PySide6.QtCore import QEvent, QLocale, QPoint, QPointF, QRectF, QSettings, Qt
from PySide6.QtGui import QColor, QKeyEvent, QMouseEvent, QTextCursor
from PySide6.QtWidgets import QApplication, QLabel, QTreeView

from .conftest import build_pdf, page_labels


@pytest.fixture(scope="session")
def qapp(tmp_path_factory):
    settings_dir = tmp_path_factory.mktemp("settings")
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(settings_dir))
    from blackpdf.ui.settings import settings

    # Los tests nunca se conectan a internet.
    settings().check_updates = False
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    from blackpdf.ui import theme

    theme.load_fonts()
    theme.manager().apply("dark")
    yield app
    # El portapapeles de la plataforma «offscreen» se cae al cerrar si guarda un formato propio (una anotación
    # copiada); con las de verdad no pasa.
    app.clipboard().clear()


def pump(app, seconds: float = 0.2) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)


def wait_until(app, condition, timeout: float = 30.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def window(qapp):
    from blackpdf.ui.main_window import MainWindow

    win = MainWindow()
    win.resize(1280, 860)
    win.show()
    pump(qapp, 0.2)
    yield win
    for tab in win.document_tabs():
        tab.document._modified = False
    win.close()
    win.deleteLater()
    pump(qapp, 0.05)


@pytest.fixture
def opened(qapp, window, tmp_path):
    path = tmp_path / "doc.pdf"
    doc = build_pdf(4)
    doc.save(path)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    assert tab is not None
    return window, tab, path


def mouse(widget, kind, pos: QPointF, buttons=Qt.MouseButton.LeftButton):
    event_type = {"press": QEvent.Type.MouseButtonPress, "move": QEvent.Type.MouseMove,
                  "release": QEvent.Type.MouseButtonRelease}[kind]
    button = Qt.MouseButton.NoButton if kind == "move" else Qt.MouseButton.LeftButton
    held = Qt.MouseButton.NoButton if kind == "release" else buttons
    event = QMouseEvent(event_type, pos, widget.mapToGlobal(pos.toPoint()).toPointF(), button, held,
                        Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(widget, event)


def drag(viewer, page: int, start_pt: QPointF, end_pt: QPointF, steps: int = 8) -> None:
    viewport = viewer.viewport()
    a = viewer.page_to_viewport(page, start_pt)
    b = viewer.page_to_viewport(page, end_pt)
    mouse(viewport, "press", a)
    for i in range(1, steps + 1):
        t = i / steps
        mouse(viewport, "move", QPointF(a.x() + (b.x() - a.x()) * t, a.y() + (b.y() - a.y()) * t))
    mouse(viewport, "release", b)


def annots(tab, page=0) -> list[str]:
    """Tipos de anotación de la página (se conserva la página mientras se leen)."""
    pg = tab.document.doc[page]
    return [a.type[1] for a in pg.annots()]


def test_open_document_creates_tab(opened):
    window, tab, path = opened
    assert tab.document.page_count == 4
    assert window.tab_bar.count() == 2
    window.open_files([str(path)])
    assert window.tab_bar.count() == 2, "abrir el mismo archivo reutiliza la pestaña"


def test_undoing_back_to_the_saved_state_leaves_no_changes(qapp, opened):
    _, tab, _ = opened
    document = tab.document
    tab.rotate_pages(90, [0])
    tab.rotate_pages(90, [1])
    assert document.is_modified
    tab.undo()
    tab.undo()
    assert not document.is_modified, "otra vez como en el archivo"
    tab.redo()
    assert document.is_modified
    assert tab.save() and not document.is_modified
    tab.undo()
    assert document.is_modified, "deshacer algo ya guardado sí es un cambio"
    tab.redo()
    assert not document.is_modified
    tab.undo()
    tab.rotate_pages(90, [2])  # otra rama: lo guardado ya no se puede recuperar rehaciendo
    tab.undo()
    assert document.is_modified


def test_page_operations_with_undo(qapp, opened):
    window, tab, _ = opened
    tab.thumbnails.select_pages([0, 1])
    tab.rotate_pages(90)
    assert [p.rotation for p in tab.document.doc][:2] == [90, 90]
    tab.undo()
    assert [p.rotation for p in tab.document.doc][:2] == [0, 0]
    tab.redo()
    assert tab.document.doc[0].rotation == 90
    tab.thumbnails.select_pages([3])
    tab.delete_pages()
    assert tab.document.page_count == 3
    tab.thumbnails.select_pages([0])
    tab.duplicate_pages()
    assert tab.document.page_count == 4
    tab.move_pages([0], 4)
    assert page_labels(tab.document.doc)[-1] == "P1"
    tab.insert_blank(after=True)
    assert tab.document.page_count == 5
    assert tab.document.is_modified


def test_thumbnail_drop_reorders(qapp, opened):
    _, tab, _ = opened
    tab.thumb_model.movePages.emit([3], 0)
    pump(qapp, 0.05)
    assert page_labels(tab.document.doc) == ["P4", "P1", "P2", "P3"]


def _drop(view, mime, pos):
    from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent

    viewport = view.viewport()
    point = QPointF(pos)
    actions = Qt.DropAction.MoveAction | Qt.DropAction.CopyAction
    for cls in (QDragEnterEvent, QDragMoveEvent):
        QApplication.sendEvent(viewport, cls(pos, actions, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    QApplication.sendEvent(viewport, QDropEvent(point, actions, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))


def test_drag_thumbnail_to_new_position(qapp, opened):
    _, tab, _ = opened
    view = tab.thumbnails
    model = tab.thumb_model
    pump(qapp, 0.2)
    mime = model.mimeData([model.index(3, 0)])
    first = view.visualRect(model.index(0, 0))
    _drop(view, mime, QPoint(first.center().x(), first.top() + 4))
    assert page_labels(tab.document.doc) == ["P4", "P1", "P2", "P3"]
    mime = model.mimeData([model.index(0, 0), model.index(1, 0)])
    last = view.visualRect(model.index(3, 0))
    _drop(view, mime, QPoint(last.center().x(), last.bottom() - 4))
    assert page_labels(tab.document.doc) == ["P2", "P3", "P4", "P1"]


def test_drop_pdf_file_on_thumbnails_inserts_pages(qapp, opened, tmp_path):
    from PySide6.QtCore import QMimeData, QUrl

    _, tab, _ = opened
    other = tmp_path / "otro.pdf"
    build_pdf(2, prefix="Q").save(other)
    view = tab.thumbnails
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(other))])
    second = view.visualRect(tab.thumb_model.index(1, 0))
    _drop(view, mime, QPoint(second.center().x(), second.top() + 4))
    doc = tab.document.doc
    assert doc.page_count == 6
    assert doc[1].get_text().startswith("Q1") and doc[2].get_text().startswith("Q2")
    tab.undo()
    assert tab.document.page_count == 4


def test_pen_and_shapes_create_annotations(qapp, opened):
    _, tab, _ = opened
    viewer = tab.viewer
    tab.set_tool("pen")
    drag(viewer, 0, QPointF(100, 300), QPointF(250, 360))
    assert annots(tab) == ["Ink"]
    tab.set_tool("rect")
    drag(viewer, 0, QPointF(100, 400), QPointF(220, 480))
    tab.set_tool("arrow")
    drag(viewer, 0, QPointF(300, 400), QPointF(420, 480))
    assert annots(tab) == ["Ink", "Square", "Line"]
    tab.undo()
    assert len(annots(tab)) == 2


def test_highlight_selected_text(qapp, opened):
    _, tab, _ = opened
    tab.set_tool("highlight")
    drag(tab.viewer, 0, QPointF(74, 134), QPointF(240, 136))
    assert annots(tab) == ["Highlight"]


def test_markup_over_blank_space_marks_nothing(qapp, opened):
    _, tab, _ = opened
    tab.set_tool("highlight")
    drag(tab.viewer, 0, QPointF(300, 500), QPointF(450, 620))
    assert annots(tab) == []
    # Empezando sobre el texto y soltando lejos sigue marcando hasta el final de la línea.
    drag(tab.viewer, 0, QPointF(74, 134), QPointF(400, 600))
    assert annots(tab) == ["Highlight"]
    tab.set_tool("select")
    # Todo dentro de la ventana: si el arrastre la desborda, se desplaza y pasa a la página siguiente, que sí cuenta.
    tab.viewer.set_zoom(0.5)
    tab.viewer.go_to_page(0, smooth=False)
    drag(tab.viewer, 0, QPointF(300, 500), QPointF(450, 620))
    assert tab.viewer.selected_text() == ""


def test_eraser_removes_annotation(qapp, opened):
    _, tab, _ = opened
    tab.set_tool("rect")
    drag(tab.viewer, 0, QPointF(100, 400), QPointF(220, 480))
    assert len(annots(tab)) == 1
    tab.set_tool("eraser")
    pos = tab.viewer.page_to_viewport(0, QPointF(160, 440))
    mouse(tab.viewer.viewport(), "move", pos, Qt.MouseButton.NoButton)
    mouse(tab.viewer.viewport(), "press", pos)
    mouse(tab.viewer.viewport(), "release", pos)
    assert len(annots(tab)) == 0


def test_edit_annotations_with_the_select_tool(qapp, opened):
    """Elegir una anotación, moverla, cambiarle el tamaño, el estilo y borrarla, como en Acrobat."""
    from PySide6.QtTest import QTest

    from blackpdf.core import annotation_edit

    window, tab, _ = opened
    viewer = tab.viewer
    tab.set_tool("rect")
    drag(viewer, 0, QPointF(100, 400), QPointF(220, 480))
    tab.set_tool("select")
    editor = viewer.tool.editor
    viewport = viewer.viewport()

    def frame():
        page = tab.document.doc[0]
        return annotation_edit.describe(page, page.first_annot.xref).rect

    def click(point, modifiers=Qt.KeyboardModifier.NoModifier):
        QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, modifiers, viewer.page_to_viewport(0, point).toPoint())

    # Dentro de un rectángulo vacío sigue habiendo texto que seleccionar; en el borde, se elige.
    click(QPointF(160, 440))
    assert editor.info is None
    described = []
    original_describe = annotation_edit.describe
    annotation_edit.describe = lambda *args: described.append(args) or original_describe(*args)
    try:
        mouse(viewport, "move", viewer.page_to_viewport(0, QPointF(100, 440)), Qt.MouseButton.NoButton)
    finally:
        annotation_edit.describe = original_describe
    assert viewport.cursor().shape() == Qt.CursorShape.SizeAllCursor
    assert not described, "pasar el ratón no lee la anotación entera (con cientos, se notaría)"
    click(QPointF(100, 440))
    assert editor.info is not None and editor.info.kind == "Square"
    pump(qapp, 0.05)
    assert editor.bar.isVisible() and editor.bar.fill.isVisible() and editor.bar.width_button.isVisible()
    assert editor.bar.geometry().bottom() <= viewer.page_rect_to_viewport(0, QRectF(100, 400, 1, 1)).top() + 6, \
        "la barra va encima de la anotación"

    before = frame()
    drag(viewer, 0, QPointF(100, 420), QPointF(150, 450))  # por el borde, lejos de las asas
    after = frame()
    assert (after.x0 - before.x0, after.y0 - before.y0) == pytest.approx((50, 30), abs=0.6)
    assert after.width == pytest.approx(before.width, abs=0.1) and editor.info is not None, "sigue elegida"
    tab.undo()
    assert frame().x0 == pytest.approx(before.x0, abs=0.1) and editor.info.rect.x0 == pytest.approx(before.x0, abs=0.1)

    # El asa de abajo a la derecha: más grande, sin moverse la esquina contraria.
    corner = QPointF(editor.info.rect.x1, editor.info.rect.y1)
    drag(viewer, 0, corner, corner + QPointF(40, 20))
    resized = frame()
    assert resized.width == pytest.approx(before.width + 40, abs=1) and resized.x0 == pytest.approx(before.x0, abs=0.5)

    # Flechas: cada pulsación mueve un punto y una tanda se deshace de una vez.
    start = frame().x0
    for _ in range(3):
        QTest.keyClick(viewer, Qt.Key.Key_Right)
    assert frame().x0 == pytest.approx(start + 3, abs=0.1)
    QTest.keyClick(viewer, Qt.Key.Key_Down, Qt.KeyboardModifier.ShiftModifier)
    tab.undo()
    assert frame().x0 == pytest.approx(start, abs=0.1), "una tanda de flechas, un paso de deshacer"
    assert viewer.current_page == 0, "las flechas mueven la anotación, no pasan de página"
    # Con la vista girada, la flecha derecha la mueve hacia la derecha de la pantalla.
    for turn in (90, 180, 270):
        viewer.set_view_rotation(turn)
        pump(qapp, 0.05)
        old = editor.info.rect
        before_screen = viewer.page_rect_to_viewport(0, QRectF(old.x0, old.y0, old.width, old.height)).center()
        QTest.keyClick(viewer, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier)
        new = editor.info.rect
        after_screen = viewer.page_rect_to_viewport(0, QRectF(new.x0, new.y0, new.width, new.height)).center()
        assert after_screen.x() - before_screen.x() > 5 and abs(after_screen.y() - before_screen.y()) < 1, turn
    viewer.set_view_rotation(0)
    tab.undo()

    # Estilo: color y quitar el relleno.
    editor.restyle(color=(0.0, 0.5, 1.0))
    assert editor.info.color == pytest.approx((0.0, 0.5, 1.0), abs=0.01)
    assert editor.bar.color.color().lower() == "#0080ff"

    # Copiar y pegar: otra igual, elegida.
    QTest.keyClick(viewer, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    QTest.mouseMove(viewport, viewer.page_to_viewport(0, QPointF(400, 650)).toPoint())
    QTest.keyClick(viewer, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
    assert annots(tab) == ["Square", "Square"]
    pasted = editor.info
    assert pasted.xref != tab.document.doc[0].first_annot.xref
    assert ((pasted.rect.x0 + pasted.rect.x1) / 2, (pasted.rect.y0 + pasted.rect.y1) / 2) == pytest.approx((400, 650), abs=1)

    # Supr borra la elegida; Esc la suelta.
    QTest.keyClick(viewer, Qt.Key.Key_Delete)
    assert annots(tab) == ["Square"] and editor.info is None
    click(QPointF(100, 440))
    QTest.keyClick(viewer, Qt.Key.Key_Escape)
    assert editor.info is None and annots(tab) == ["Square"]

    # Con otra herramienta no queda nada elegido.
    click(QPointF(100, 440))
    tab.set_tool("pen")
    assert editor.info is None and not editor.bar.isVisible()


def test_double_click_on_a_highlighted_word_still_selects_it(qapp, opened):
    from PySide6.QtTest import QTest

    _, tab, _ = opened
    tab.set_tool("highlight")
    drag(tab.viewer, 0, QPointF(74, 134), QPointF(240, 136))
    tab.set_tool("select")
    point = tab.viewer.page_to_viewport(0, QPointF(90, 134)).toPoint()
    QTest.mouseDClick(tab.viewer.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
    assert tab.viewer.selected_text().strip() == "texto"


def test_sidebar_thumbnails_like_acrobat(qapp, opened):
    """Panel lateral ancho: más hojas por fila, del mismo tamaño. Ctrl+rueda las agranda, y se recuerda."""
    from PySide6.QtGui import QWheelEvent

    from blackpdf.ui.settings import settings

    _, tab, _ = opened
    tab._sidebar_view_changed("pages")
    view = tab.thumbnails

    def layout_at(width):
        total = sum(tab.splitter.sizes())
        tab.splitter.setSizes([width, total - width] + tab.splitter.sizes()[2:])
        pump(qapp, 0.3)
        model = view.model()
        rects = [view.visualRect(model.index(row, 0)) for row in range(model.rowCount())]
        columns = len({r.left() for r in rects if r.top() == rects[0].top()})
        return columns, rects[0].width()

    narrow, wide = layout_at(220), layout_at(460)
    assert narrow[0] == 1 and wide[0] >= 3 and wide[1] == narrow[1], "más por fila, no más grandes"
    box = view.box
    position = QPointF(view.viewport().rect().center())
    wheel = QWheelEvent(position, view.viewport().mapToGlobal(position.toPoint()).toPointF(), QPoint(0, 0),
                        QPoint(0, 240), Qt.MouseButton.NoButton, Qt.KeyboardModifier.ControlModifier,
                        Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(view.viewport(), wheel)
    pump(qapp, 0.2)
    assert view.box > box and settings().thumbnail_size == view.box
    assert wait_until(qapp, lambda: (image := tab.renderer.thumbnail(0)) is not None
                      and max(image.width(), image.height()) / image.devicePixelRatio() >= view.box - 1, 10), "nítidas"
    settings().thumbnail_size = 132


def test_review_fixes_for_notes_text_and_thumbnails(qapp, opened):
    """La cuadrícula se recentra al cambiar de páginas, «Listo» no se sale y Esc cancela la nota a medias."""
    from PySide6.QtTest import QTest

    from blackpdf.core.comments import list_comments

    _, tab, _ = opened
    tab._sidebar_view_changed("pages")
    view = tab.thumbnails
    total = sum(tab.splitter.sizes())
    tab.splitter.setSizes([460, total - 460] + tab.splitter.sizes()[2:])
    pump(qapp, 0.3)

    def columns():
        model = view.model()
        rects = [view.visualRect(model.index(row, 0)) for row in range(model.rowCount())]
        return len({r.left() for r in rects if r.top() == rects[0].top()})

    before = columns()
    for _ in range(4):
        tab.insert_blank(after=True)
    pump(qapp, 0.3)
    assert columns() >= before and columns() >= 3, "con más páginas caben más por fila"

    # «Listo», dentro de la ventana aunque el campo llegue al borde derecho.
    tab.set_tool("text")
    viewport = tab.viewer.viewport()
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     QPoint(viewport.width() - 60, viewport.height() // 2))
    editor = tab.viewer.tool._editor
    QTest.keyClicks(editor, "Un texto bastante largo para llegar al borde")
    pump(qapp, 0.05)
    assert viewport.rect().contains(editor.confirm.geometry()), "se puede pulsar"
    QTest.keyClick(editor, Qt.Key.Key_Escape)
    tab.set_tool("select")

    # Esc con la nota a medias: ni nota, ni marca, ni campo abierto.
    tab.show_comments()
    pump(qapp, 0.2)
    tab.comments.note_button.click()
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     tab.viewer.page_to_viewport(0, QPointF(200, 300)).toPoint())
    pump(qapp, 0.1)
    tab.comments._composer.edit.setPlainText("a medias")
    QTest.keyClick(tab.comments._composer.edit, Qt.Key.Key_Escape)
    pump(qapp, 0.1)
    assert tab.comments._composer is None and tab._tool_name == "select"
    assert list_comments(tab.document.doc) == []


def test_edit_a_text_box_in_place(qapp, opened):
    from PySide6.QtTest import QTest

    from blackpdf.core import annotation_edit
    from blackpdf.core import annotations as core_annots

    _, tab, _ = opened
    tab.document.edit("x", lambda doc: core_annots.add_text_box(doc[0], pymupdf.Rect(100, 500, 220, 530), "Hola", 14,
                                                                  (0, 0, 0)))
    tab.set_tool("select")
    viewer = tab.viewer
    editor = viewer.tool.editor
    point = viewer.page_to_viewport(0, QPointF(110, 510)).toPoint()
    QTest.mouseDClick(viewer.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
    text_editor = editor._text_editor[0]
    assert text_editor.isVisible() and text_editor.toPlainText() == "Hola"
    text_editor.setPlainText("Hola mundo, más largo")
    QTest.keyClick(text_editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    page = tab.document.doc[0]
    info = annotation_edit.describe(page, page.first_annot.xref)
    assert info.text == "Hola mundo, más largo" and info.rect.width > 120, "el cuadro crece con el texto"
    tab.undo()
    page = tab.document.doc[0]
    assert annotation_edit.describe(page, page.first_annot.xref).text == "Hola"


def test_text_selection_and_copy(qapp, opened):
    _, tab, _ = opened
    tab.set_tool("select")
    drag(tab.viewer, 0, QPointF(70, 95), QPointF(300, 140))
    text = tab.viewer.selected_text()
    assert "P1" in text and "texto" in text
    tab.copy()
    assert "P1" in QApplication.clipboard().text()


def test_save_keeps_annotations(qapp, opened, tmp_path):
    _, tab, path = opened
    tab.set_tool("pen")
    drag(tab.viewer, 0, QPointF(100, 300), QPointF(250, 360))
    assert tab._save_to(str(path))
    assert not tab.document.is_modified
    saved = pymupdf.open(path)
    assert len(list(saved[0].annots())) == 1


def test_search_finds_all_pages(qapp, opened):
    _, tab, _ = opened
    tab.find()
    tab.search_controller.start("ejemplo")
    assert wait_until(qapp, lambda: len(tab.search_controller.hits) == 4, 5)
    tab.search_controller.next()
    assert tab.search_controller.current == 1


def test_zoom_and_fit(qapp, opened):
    _, tab, _ = opened
    viewer = tab.viewer
    viewer.set_zoom(2.0)
    assert viewer.zoom == pytest.approx(2.0)
    viewer.zoom_out()
    assert viewer.zoom < 2.0
    viewer.set_fit_mode("page")
    pump(qapp, 0.1)
    rect = viewer.page_rect(viewer.current_page)
    assert rect.height() <= viewer.viewport().height()


def test_tool_dialog_runs_in_background(qapp, opened, tmp_path):
    window, tab, _ = opened
    from blackpdf.ui import tools

    dialog = tools.dialog_class("compress")(window, window._context_for(tab), {})
    output = tmp_path / "comprimido.pdf"
    dialog.output.picker.set_path(str(output))
    dialog.run()
    assert wait_until(qapp, lambda: dialog.pages.currentWidget() is dialog.result_panel, 60)
    assert output.exists() and pymupdf.open(output).page_count == 4
    dialog.close()


def test_tool_dialog_reports_errors(qapp, opened, tmp_path, monkeypatch):
    window, tab, _ = opened
    from blackpdf.ui import tools
    from blackpdf.ui.dialogs import base

    shown = []
    monkeypatch.setattr(base, "show_error", lambda parent, exc: shown.append(exc))
    dialog = tools.dialog_class("extract")(window, window._context_for(tab), {})
    dialog.ranges.setText("1-2")
    dialog.ranges.page_count = 0  # salta la validación del formulario para forzar el error en el subproceso
    dialog.ranges.setText("9")
    dialog.output.picker.set_path(str(tmp_path / "x.pdf"))
    dialog.run()
    assert wait_until(qapp, lambda: bool(shown), 60)
    assert type(shown[0]).__name__ == "InvalidRangeError"
    dialog.close()


def test_extract_dialog_one_pdf_per_page_or_range(qapp, opened, tmp_path):
    window, tab, _ = opened
    from blackpdf.ui import tools

    dialog = tools.dialog_class("extract")(window, window._context_for(tab), {})
    assert dialog.output_file_block.isVisibleTo(dialog) and not dialog.output_folder_block.isVisibleTo(dialog)
    assert not dialog.is_ready(), "en un solo PDF hay que decir qué páginas"
    dialog.each_page.setChecked(True)
    assert dialog.is_ready(), "página a página, vacío son todas"
    assert "Se crearán 4 archivos." in dialog.hint.text()
    assert not dialog.each_range.isEnabled() and dialog.output_folder_block.isVisibleTo(dialog)
    assert not dialog.output_file_block.isVisibleTo(dialog)
    dialog.output_folder.picker.set_path(str(tmp_path / "paginas"))
    dialog.run()
    assert wait_until(qapp, lambda: dialog.pages.currentWidget() is dialog.result_panel, 60)
    assert len(list((tmp_path / "paginas").glob("*.pdf"))) == 4
    dialog.close()

    dialog = tools.dialog_class("extract")(window, window._context_for(tab), {})
    dialog.ranges.setText("1-2, 4")
    dialog.each_range.setChecked(True)
    assert "Se crearán 2 archivos." in dialog.hint.text()
    dialog.output_folder.picker.set_path(str(tmp_path / "rangos"))
    dialog.run()
    assert wait_until(qapp, lambda: dialog.pages.currentWidget() is dialog.result_panel, 60)
    made = sorted(tmp_path.joinpath("rangos").glob("*.pdf"))
    assert [pymupdf.open(p).page_count for p in made] == [2, 1]
    dialog.close()


def test_command_palette_scoring():
    from blackpdf.ui.command_palette import Command, score

    merge = Command("Unir PDF", "Herramientas", "combine", lambda: None)
    compress = Command("Comprimir PDF", "Herramientas", "shrink", lambda: None)
    assert score("unir", merge) > score("unir", compress)
    assert score("cmprm", compress) > 0
    assert score("xyz", merge) == 0


def test_palette_opens_and_runs(qapp, opened):
    window, tab, _ = opened
    window.show_palette()
    pump(qapp, 0.05)
    window.palette_overlay.edit.setText("girar páginas a la derecha")
    item = window.palette_overlay.list.item(0)
    window.palette_overlay.list.itemClicked.emit(item)
    window.palette_overlay.list.itemActivated.emit(item)  # «un clic para abrir» de KDE emite las dos
    assert tab.document.doc[0].rotation == 90, "una sola vez"


def test_home_tools_and_theme(qapp, window):
    from blackpdf.ui import theme

    window.toggle_theme()
    assert not theme.current().is_dark
    window.toggle_theme()
    assert theme.current().is_dark
    assert window.home.recent_grid is not None


def test_organizer_mode_reorders_and_acts(qapp, opened):
    _, tab, _ = opened
    tab.set_organize_mode(True)
    pump(qapp, 0.3)
    assert tab.view_stack.currentWidget() is tab.organizer_panel
    view = tab.organizer
    model = tab.thumb_model
    mime = model.mimeData([model.index(0, 0)])
    last = view.visualRect(model.index(3, 0))
    _drop(view, mime, QPoint(last.right() - 4, last.center().y()))
    assert page_labels(tab.document.doc) == ["P2", "P3", "P4", "P1"]
    view.rotateRequested.emit([1], 90)
    assert tab.document.doc[1].rotation == 90
    view.select_pages([0, 1])
    tab.delete_pages()
    assert tab.document.page_count == 2
    tab.set_sidebar_visible(True)  # lo que pasa al volver a esta pestaña o al salir de pantalla completa
    assert tab.splitter.sizes()[0] == 0, "organizando, sin el panel de miniaturas al lado de la cuadrícula"
    view.openPage.emit(1)
    assert tab.view_stack.currentWidget() is tab.view_splitter
    assert tab.viewer.current_page == 1


def test_other_views_leave_the_grid(qapp, opened):
    """En la cuadrícula los demás botones siguen activos: al pulsarlos se vuelve al visor."""
    _, tab, _ = opened

    def grid():
        tab.set_organize_mode(True)
        pump(qapp, 0.1)
        assert tab.zoom_in_button.isEnabled() and tab.split_button.isEnabled()

    def in_viewer():
        return tab.view_stack.currentWidget() is tab.view_splitter and not tab.organize_button.isChecked()

    grid()
    tab.fit_width_button.click()
    assert in_viewer() and tab.viewer.fit_mode == "width"
    grid()
    box = tab.organizer.organizer_delegate.box
    tab.zoom_in_button.click()
    assert not in_viewer() and tab.organizer.organizer_delegate.box > box, "en la cuadrícula agranda las miniaturas"
    zoom = tab.viewer.zoom
    tab.set_organize_mode(False)
    tab.zoom_in_button.click()
    assert tab.viewer.zoom > zoom
    grid()
    tab.zoom_box.activated.emit(tab.zoom_box.findData(1.5))
    assert in_viewer() and abs(tab.viewer.zoom - 1.5) < 1e-6
    grid()
    tab.split_button.click()
    pump(qapp, 0.1)
    assert in_viewer() and tab.split_pane is not None
    grid()
    tab.split_button.click()
    assert in_viewer() and tab.split_pane is not None, "ya estaba dividida: sigue dividida"
    tab.set_split(False)
    sidebar_open = tab.splitter.sizes()[0] > 20
    grid()
    tab.sidebar_button.click()
    pump(qapp, 0.4)
    assert in_viewer() and tab.splitter.sizes()[0] > 20 and tab.sidebar_button.isChecked()
    assert sidebar_open or tab.splitter.sizes()[0] > 20
    grid()
    tab.search_button.click()
    assert in_viewer() and tab.search_bar.isVisible()
    tab.search_bar.close_bar()


def test_redact_tool_removes_content(qapp, opened):
    _, tab, _ = opened
    tab.set_tool("redact")
    drag(tab.viewer, 0, QPointF(60, 120), QPointF(400, 150))
    text = tab.document.doc[0].get_text()
    assert "ejemplo" not in text and "P1" in text
    tab.undo()
    assert "ejemplo" in tab.document.doc[0].get_text()


def test_navigation_history(qapp, opened):
    _, tab, _ = opened
    viewer = tab.viewer
    viewer.go_to_page(0, smooth=False)
    pump(qapp, 0.05)
    viewer.jump_to_page(3)
    pump(qapp, 0.3)
    assert viewer.current_page == 3
    assert viewer.go_back()
    pump(qapp, 0.3)
    assert viewer.current_page == 0
    assert viewer.go_forward()
    assert viewer.current_page == 3


def test_reading_position_is_restored(qapp, window, tmp_path):
    from blackpdf.ui.settings import settings

    path = tmp_path / "largo.pdf"
    build_pdf(6).save(path)
    settings().set_reading_position(str(path), 4, 1.0, "auto")
    window.open_files([str(path)])
    pump(qapp, 0.5)
    tab = window.current_tab()
    assert tab.viewer.current_page == 4
    tab.viewer.go_to_page(2, smooth=False)
    pump(qapp, 0.1)
    window.close_current_tab()
    assert settings().reading_position(str(path))["page"] == 2


def test_markdown_opens_in_its_reading_view(qapp, window, tmp_path, monkeypatch):
    """Un .md se lee como en la vista previa de un editor (sin páginas) y se puede exportar a PDF."""
    from PySide6.QtCore import QPoint, QUrl
    from PySide6.QtWidgets import QFileDialog

    from blackpdf.ui.markdown_view import MarkdownTab

    from PySide6.QtGui import QImage

    (tmp_path / "otro.md").write_text("# Otro\n", encoding="utf-8")
    picture = QImage(300, 120, QImage.Format.Format_RGB32)
    picture.fill(0xE5484D)
    picture.save(str(tmp_path / "foto.png"))
    wide = QImage(3000, 100, QImage.Format.Format_RGB32)
    wide.fill(0x202024)
    wide.save(str(tmp_path / "ancha.png"))
    path = tmp_path / "LEEME.md"
    filler = "".join(f"Párrafo {n} para que haga falta la barra de desplazamiento.\n\n" for n in range(80))
    path.write_text("# Léeme\n\nVer [abajo](#detalles) y [otro](otro.md).\n\n" + filler
                    + "## Detalles\n\nUna palabra rara: zafiro.\n\n### Más\n\n| Pieza | Ø |\n|---|---|\n| eje | 6 |\n\n"
                    "> una cita\n\n- un punto\n- [ ] una tarea\n\n```\ncódigo\n```\n\n![foto](foto.png)\n\n![ancha](ancha.png)\n",
                    encoding="utf-8")
    renders = []
    original = MarkdownTab.render
    monkeypatch.setattr(MarkdownTab, "render", lambda self, point=None: (renders.append(1), original(self, point)))
    tabs = len(window._tabs)
    window.open_files([str(path)])
    tab = window._current_widget()
    assert isinstance(tab, MarkdownTab) and len(window._tabs) == tabs + 1
    assert window.current_tab() is None, "no es un PDF: guardar, imprimir o deshacer no se aplican"
    assert window.windowTitle().startswith("LEEME.md")
    assert "Léeme" in tab.browser.toPlainText() and "Detalles" in tab.browser.toPlainText()
    window.open_files([str(path)])
    assert len(window._tabs) == tabs + 1, "abierto ya: se vuelve a su pestaña"
    pump(qapp, 0.3)
    before = len(renders)
    pump(qapp, 0.8)
    assert len(renders) == before, "quieta no se vuelve a pintar (la barra de desplazamiento la haría parpadear)"

    # Buscar, acercar y alejar, con los atajos de siempre.
    window._on_tab("find")()
    assert tab.find_edit.isVisible()
    tab.find_edit.setText("zafiro")
    assert tab.browser.textCursor().selectedText() == "zafiro"
    # La barra, como la de los PDF: alejar, el porcentaje y acercar, en el centro.
    from blackpdf.ui import formatting

    assert tab.zoom_box.currentText() == formatting.percent(100)
    tab.zoom_in_button.click()
    assert tab.zoom_box.currentText() == formatting.percent(110)
    tab.zoom_out_button.click()
    tab.zoom_box.setEditText("150")
    tab.zoom_box.lineEdit().returnPressed.emit()
    assert tab.zoom_box.currentText() == formatting.percent(140), "lo escrito, al paso más cercano"
    tab.zoom_reset()
    bar_center = tab.width() / 2
    group = (tab.zoom_out_button.mapTo(tab, QPoint(0, 0)).x() + tab.fit_button.mapTo(tab, QPoint(tab.fit_button.width(), 0)).x()) / 2
    assert abs(group - bar_center) <= 2, "el zoom, en el centro de la barra"
    before = tab._zoom
    window._on_tab("zoom_in")()
    assert tab._zoom == before + 1
    # Como lo haría alguien: Ctrl+rueda y Ctrl+más/menos/0 sobre el texto (Qt tiene su propio zoom, que aquí no vale).
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QWheelEvent

    viewport = tab.browser.viewport()
    wheel = QWheelEvent(QPointF(50, 50), QPointF(viewport.mapToGlobal(QPoint(50, 50))), QPoint(), QPoint(0, 120),
                        Qt.MouseButton.NoButton, Qt.KeyboardModifier.ControlModifier, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(viewport, wheel)
    assert tab._zoom == before + 2
    size = tab.browser.document().defaultStyleSheet()
    for key, expected in ((Qt.Key.Key_Minus, before + 1), (Qt.Key.Key_Plus, before + 2), (Qt.Key.Key_0, before)):
        QApplication.sendEvent(tab.browser, QKeyEvent(QEvent.Type.KeyPress, key, Qt.KeyboardModifier.ControlModifier))
        assert tab._zoom == expected
    assert tab.browser.document().defaultStyleSheet() != size, "el zoom cambia de verdad el tamaño del texto"

    def sizes():
        found = {}
        block = tab.browser.document().begin()
        while block.isValid():
            fragments = block.begin()
            while not fragments.atEnd():
                fragment = fragments.fragment()
                if fragment.isValid() and fragment.text().strip():
                    found[fragment.text().strip()] = fragment.charFormat().font().pixelSize()
                fragments += 1
            block = block.next()
        return found

    def image_width(index=0):
        found = []
        block = tab.browser.document().begin()
        while block.isValid():
            fragments = block.begin()
            while not fragments.atEnd():
                fragment = fragments.fragment()
                if fragment.charFormat().isImageFormat():
                    found.append(fragment.charFormat().toImageFormat().width())
                fragments += 1
            block = block.next()
        return found[index] if len(found) > index else None

    normal, picture_width = sizes(), image_width()
    window._on_tab("zoom_in")()
    window._on_tab("zoom_in")()
    bigger = sizes()
    unchanged = [text for text in normal if bigger.get(text) == normal[text]]
    assert not unchanged, f"todo el texto sigue el zoom (títulos, tablas, listas, citas, código): {unchanged[:5]}"
    assert picture_width == 300 and image_width() > picture_width * 1.2, "las imágenes también"
    # Ajustado al ancho de la ventana (lo normal): con zoom, la imagen ancha no se sale por los lados.
    assert tab.fit_button.isChecked() and image_width(1) <= tab.browser.text_width()
    tab.fit_button.click()
    assert image_width(1) > tab.browser.text_width() * 1.2, "sin ajustar, crece con el zoom"
    QApplication.sendEvent(tab.browser, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_1, Qt.KeyboardModifier.ControlModifier))
    assert tab.fit_button.isChecked() and image_width(1) <= tab.browser.text_width(), "Ctrl+1 vuelve a ajustarla"
    tab.zoom_reset()

    # Lo que está bajo el ratón no se mueve al hacer zoom (antes se iba hacia abajo o hacia arriba).
    from PySide6.QtGui import QTextCursor

    browser = tab.browser
    browser.verticalScrollBar().setValue(browser.verticalScrollBar().maximum() // 2)
    target = QPoint(200, 150)

    def top_of(position):
        cursor = QTextCursor(browser.document())
        cursor.setPosition(position)
        return browser.cursorRect(cursor).top()

    for delta in (120, 120, -120):
        character = browser.cursorForPosition(target).position()
        before_top = top_of(character)
        QApplication.sendEvent(viewport, QWheelEvent(
            QPointF(target), QPointF(viewport.mapToGlobal(target)), QPoint(), QPoint(0, delta), Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.ControlModifier, Qt.ScrollPhase.NoScrollPhase, False))
        assert abs(top_of(character) - before_top) <= 2
    zoom = tab._zoom
    for _ in range(4):  # Un touchpad: movimientos pequeños que se suman hasta un paso.
        QApplication.sendEvent(viewport, QWheelEvent(
            QPointF(target), QPointF(viewport.mapToGlobal(target)), QPoint(), QPoint(0, 30), Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.ControlModifier, Qt.ScrollPhase.NoScrollPhase, False))
    assert tab._zoom == zoom + 1
    tab.zoom_reset()

    # Enlaces: a otro título (se queda), a otro .md (se abre en BlackPDF).
    tab._follow(QUrl("#detalles"))
    assert window._current_widget() is tab, "un título del mismo documento no abre nada"
    tab._follow(QUrl("otro.md"))
    other = window._current_widget()
    assert isinstance(other, MarkdownTab) and Path(other.path).name == "otro.md"
    window.close_current_tab()
    window.tab_bar.setCurrentIndex(window._tabs.index(tab))

    # Se actualiza solo al guardar el archivo.
    path.write_text("# Léeme\n\nTexto nuevo guardado desde el editor.\n", encoding="utf-8")
    assert wait_until(qapp, lambda: "Texto nuevo" in tab.browser.toPlainText(), 10)

    # Exportar a PDF (Guardar como).
    output = tmp_path / "leeme.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(output), ""))
    window._on_tab("save_as")()
    assert wait_until(qapp, lambda: output.exists() and tab._export_task is None, 60)
    assert "Texto nuevo" in pymupdf.open(output)[0].get_text()
    window.close_current_tab()
    assert len(window._tabs) == tabs


def test_markdown_fit_width_keeps_everything_inside(qapp, window, tmp_path):
    """Ajustado al ancho, nada se sale por los lados: ni el código, ni las tablas, ni las palabras larguísimas."""
    from blackpdf.ui.markdown_view import ZOOM_STEPS

    code = "x = " + " + ".join(f"valor_{n}" for n in range(60))
    table = ("| " + " | ".join(f"Columna larga {n}" for n in range(14)) + " |\n|" + "---|" * 14 + "\n| "
             + " | ".join(f"dato {n}" for n in range(14)) + " |")
    path = tmp_path / "ancho.md"
    path.write_text(f"# Ancho\n\n```\n{code}\n```\n\n{table}\n\nhttps://example.com/{'segmento-' * 60}\n",
                    encoding="utf-8")
    window.open_files([str(path)])
    tab = window._current_widget()
    pump(qapp, 0.2)
    document = tab.browser.document()

    def overflow() -> bool:
        return document.documentLayout().documentSize().width() > tab.browser.viewport().width() + 1

    for zoom in (1.0, 2.0):
        tab._set_zoom(ZOOM_STEPS.index(zoom))
        assert tab.fit_button.isChecked() and not overflow(), f"ajustado, cabe todo (zoom {zoom})"
    tab.fit_button.click()
    assert overflow(), "sin ajustar, cada cosa a su tamaño: se desplaza a los lados"
    tab.fit_button.click()
    assert not overflow()
    window.close_current_tab()


def test_comments_panel_flow(qapp, opened):
    from blackpdf.core.comments import list_comments

    _, tab, _ = opened
    tab.show_comments()
    pump(qapp, 0.2)
    panel = tab.comments
    panel.start_page_comment()
    pump(qapp, 0.05)
    panel._composer.edit.setPlainText("Revisar esta página")
    panel._composer._submit()
    pump(qapp, 0.3)
    comments = list_comments(tab.document.doc)
    assert len(comments) == 1 and comments[0].content == "Revisar esta página"
    assert tab.comments_count.text() == "1"
    card = panel.body.findChildren(type(panel).__mro__[0].__module__ and __import__("blackpdf.ui.comments", fromlist=["CommentCard"]).CommentCard)[0]
    card.replyRequested.emit(card.comment, "Hecho")
    pump(qapp, 0.3)
    assert list_comments(tab.document.doc)[0].replies[0].content == "Hecho"
    card = panel.body.findChildren(__import__("blackpdf.ui.comments", fromlist=["CommentCard"]).CommentCard)[0]
    card.deleteRequested.emit(card.comment)
    pump(qapp, 0.3)
    assert list_comments(tab.document.doc) == []
    tab.undo()
    assert len(list_comments(tab.document.doc)) == 1


def test_clicking_a_note_shows_its_comment(qapp, opened):
    """Una nota es un comentario: un clic en ella abre el panel con él a la vista. Los dibujos no son comentarios."""
    from PySide6.QtTest import QTest

    from blackpdf.core import annotations as core_annots
    from blackpdf.ui.comments import CommentCard

    _, tab, _ = opened
    tab.set_tool("select")
    drag(tab.viewer, 0, QPointF(74, 134), QPointF(240, 136))
    tab._markup_selection("highlight")
    tab.set_tool("arrow")
    drag(tab.viewer, 0, QPointF(300, 420), QPointF(420, 480))
    note = tab.document.edit("Nota", lambda doc: core_annots.add_note(doc[0], (100, 400), "Ojo con esta cifra").xref)
    tab.set_comments_visible(True)
    assert wait_until(qapp, lambda: tab.comments_count.text() == "1", 3), "solo la nota cuenta como comentario"
    tab.set_comments_visible(False)
    pump(qapp, 0.3)
    tab.set_tool("select")
    editor = tab.viewer.tool.editor
    viewport = tab.viewer.viewport()

    # La flecha: se elige, pero no tiene comentario ni abre el panel.
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     tab.viewer.page_to_viewport(0, QPointF(360, 450)).toPoint())
    pump(qapp, 0.1)
    assert editor.info.kind == "Line" and editor.bar.isVisible()
    assert not tab.comments_button.isChecked()

    # La nota: un clic despliega lo que dice junto a ella, sin abrir el panel; otro clic lo recoge.
    icon = tab.viewer.page_to_viewport(0, QPointF(108, 408)).toPoint()
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, icon)
    pump(qapp, 0.2)
    bubble = editor._bubble
    assert editor.info.kind == "Text" and not editor.bar.isVisible(), "una nota no tiene barra"
    assert bubble.isVisible() and bubble.body.text() == "Ojo con esta cifra" and not tab.comments_button.isChecked()
    note_rect = tab.viewer.page_rect_to_viewport(0, QRectF(100, 400, 18, 18))
    assert bubble.geometry().left() + bubble.panel_rect().left() >= note_rect.right(), "a su lado, sin taparla"
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, icon)
    pump(qapp, 0.1)
    assert not bubble.isVisible(), "otro clic lo recoge"
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, icon)
    pump(qapp, 0.1)
    bubble.closed.emit()
    assert not bubble.isVisible(), "y con su ×"
    # Con respuestas, el clic sigue siendo de la nota (no de la última respuesta, que está en su sitio).
    from blackpdf.core import comments as core_comments

    tab.document.edit("r", lambda doc: core_comments.add_reply(doc[0], note, "Visto", "Luis"))
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, icon)
    pump(qapp, 0.1)
    assert editor.key == (0, note) and bubble.body.text() == "Ojo con esta cifra" and bubble.replies.isVisible()
    bubble.closed.emit()
    # Doble clic: al panel, con su tarjeta marcada.
    QTest.mouseDClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, icon)
    pump(qapp, 0.4)
    assert tab.comments_button.isChecked() and tab.comments.current_comment() == note and not bubble.isVisible()
    cards = tab.comments.body.findChildren(CommentCard)
    assert {card.comment.kind for card in cards} == {"Text"}, "ni el resaltado ni la flecha salen en comentarios"


def test_page_comment_stays_in_the_corner_but_opens_on_click(qapp, opened):
    from PySide6.QtTest import QTest

    from blackpdf.core import annotation_edit
    from blackpdf.core import comments as core_comments

    _, tab, _ = opened
    xref = tab.document.edit("c", lambda doc: core_comments.add_page_comment(doc[0], "Revisar", "Ana"))
    tab.set_tool("select")
    page = tab.document.doc[0]
    before = annotation_edit.describe(page, xref).rect
    center = QPointF((before.x0 + before.x1) / 2, (before.y0 + before.y1) / 2)
    drag(tab.viewer, 0, center, center + QPointF(-120, 80))
    page = tab.document.doc[0]
    assert tuple(annotation_edit.describe(page, xref).rect) == pytest.approx(tuple(before)), "no se mueve"
    assert not tab.document.history.can_undo() or tab.document.history.undo_label() != "Mover anotación"
    editor = tab.viewer.tool.editor
    assert editor._bubble.isVisible(), "intentar arrastrarlo cuenta como un clic: se despliega"
    editor.close_bubble()
    QTest.mouseClick(tab.viewer.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     tab.viewer.page_to_viewport(0, center).toPoint())
    pump(qapp, 0.1)
    assert editor._bubble.isVisible() and editor._bubble.body.text() == "Revisar"


def test_add_a_note_from_the_comments_panel(qapp, opened):
    """«Añadir nota»: un clic en la página elige el sitio; el texto y el color se escriben en el panel."""
    from PySide6.QtTest import QTest

    from blackpdf.core import annotation_edit
    from blackpdf.core.comments import list_comments
    from blackpdf.ui.annotation_bar import TOOL_GROUPS
    from blackpdf.ui.comments import CommentCard

    _, tab, _ = opened
    assert "note" not in [name for group in TOOL_GROUPS for name, _icon in group], "no es un dibujo"
    tab.show_comments()
    pump(qapp, 0.2)
    panel = tab.comments
    panel.note_button.click()
    assert tab._tool_name == "note"
    QTest.mouseClick(tab.viewer.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     tab.viewer.page_to_viewport(0, QPointF(300, 500)).toPoint())
    pump(qapp, 0.1)
    composer = panel._composer
    assert composer is not None and composer.color_button is not None
    # Otro clic la cambia de sitio antes de escribirla.
    QTest.mouseClick(tab.viewer.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     tab.viewer.page_to_viewport(0, QPointF(320, 520)).toPoint())
    pump(qapp, 0.1)
    assert panel._composer is composer, "el mismo campo, sin perder lo escrito"
    composer.edit.setPlainText("Revisar esta cota")
    composer.color_button.set_color("#30A46C")
    composer._submit()
    pump(qapp, 0.4)
    [comment] = list_comments(tab.document.doc)
    assert comment.content == "Revisar esta cota" and comment.kind == "Text"
    assert comment.rect.x0 == pytest.approx(320, abs=1) and comment.rect.y0 == pytest.approx(520, abs=1)
    assert QColor.fromRgbF(*comment.color).name() == "#30a46c"
    assert tab._tool_name == "select" and panel.current_comment() == comment.xref
    page = tab.document.doc[0]
    assert not page.first_annot.flags & pymupdf.PDF_ANNOT_IS_PRINT, "no se imprime"

    # El color se cambia en el panel, pulsando su icono.
    card = next(c for c in panel.body.findChildren(CommentCard) if c.comment.xref == comment.xref)
    card.colorRequested.emit(card.comment, "#E5484D")
    pump(qapp, 0.3)
    page = tab.document.doc[0]
    assert QColor.fromRgbF(*annotation_edit.describe(page, comment.xref).color).name() == "#e5484d"

    # Cancelar no deja nada y suelta la herramienta.
    panel.note_button.click()
    QTest.mouseClick(tab.viewer.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     tab.viewer.page_to_viewport(0, QPointF(100, 600)).toPoint())
    pump(qapp, 0.1)
    panel._composer.cancelled.emit()
    pump(qapp, 0.1)
    assert len(list_comments(tab.document.doc)) == 1 and tab._tool_name == "select"


def test_writing_a_text_box_with_enter_and_done(qapp, opened):
    """Intro hace un salto de línea sin que lo escrito se esconda; «Listo» termina. Con fondo y recuadro."""
    from PySide6.QtTest import QTest

    from blackpdf.core import annotation_edit
    from blackpdf.ui.interaction import load_style, save_style

    _, tab, _ = opened
    style = load_style("text")
    style.fill, style.border = "#FFC53D", "#0090FF"
    save_style("text", style)
    tab.set_tool("text")
    assert tab.annotation_bar.fill_button.isVisible() and tab.annotation_bar.border_button.isVisible()
    QTest.mouseClick(tab.viewer.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     tab.viewer.page_to_viewport(0, QPointF(100, 500)).toPoint())
    editor = tab.viewer.tool.editor
    pump(qapp, 0.05)
    QTest.keyClicks(editor, "Primera")
    height = editor.height()
    QTest.keyClick(editor, Qt.Key.Key_Return)
    QTest.keyClicks(editor, "Segunda")
    QTest.keyClick(editor, Qt.Key.Key_Return)
    pump(qapp, 0.05)
    assert editor.height() > height + 10, "crece con cada línea"
    assert editor.verticalScrollBar().value() == 0 and editor.cursorRect(QTextCursor(editor.document())).top() >= 0, \
        "la primera línea se sigue viendo"
    assert editor.confirm.isVisible() and editor.action_bar.cancel.isVisible()
    QTest.mouseClick(editor.confirm, Qt.MouseButton.LeftButton)
    pump(qapp, 0.1)
    page = tab.document.doc[0]
    info = annotation_edit.describe(page, page.first_annot.xref)
    assert info.text == "Primera\nSegunda" and info.kind == "FreeText"
    assert QColor.fromRgbF(*info.fill).name() == "#ffc53d" and QColor.fromRgbF(*info.border).name() == "#0090ff"


def _type_text_box(qapp, tab, at: QPointF, ascii_text: str, rest: str = "", drag_to: QPointF | None = None):
    """Escribe un cuadro de texto con la herramienta (clic o arrastre) y devuelve el campo, aún abierto."""
    from PySide6.QtTest import QTest

    viewer = tab.viewer
    tab.set_tool("text")
    pump(qapp, 0.05)
    if drag_to is None:
        QTest.mouseClick(viewer.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         viewer.page_to_viewport(0, at).toPoint())
    else:
        drag(viewer, 0, at, drag_to)
    pump(qapp, 0.05)
    editor = viewer.tool.editor
    QTest.keyClicks(editor, ascii_text)
    if rest:
        editor.insertPlainText(rest)  # QTest no escribe letras con tilde
    pump(qapp, 0.05)
    return editor


@pytest.mark.parametrize("zoom,rotation", [(0.5, 0), (1.0, 0), (2.0, 0), (1.0, 90)])
def test_the_text_box_is_written_at_its_real_size(qapp, opened, zoom, rotation):
    """WYSIWYG: mientras se escribe, el campo es el cuadro que va a quedar (sitio, tamaño, letra con el zoom)."""
    from PySide6.QtGui import QFontInfo
    from PySide6.QtTest import QTest

    from blackpdf.core import annotation_edit
    from blackpdf.core import annotations as core_annots

    _, tab, _ = opened
    viewer = tab.viewer
    viewer.set_view_rotation(rotation)
    viewer.set_zoom(zoom)
    pump(qapp, 0.2)
    editor = _type_text_box(qapp, tab, QPointF(120, 200), "Hola mundo, ", "qué tal")
    QTest.keyClick(editor, Qt.Key.Key_Return)
    editor.insertPlainText("Segunda línea")
    pump(qapp, 0.05)
    box = QRectF(editor.box)
    on_screen = viewer.page_rect_to_viewport(0, box)
    inside = editor._box_px.translated(QPointF(editor.geometry().topLeft()))
    assert abs(inside.left() - on_screen.left()) < 0.01 and abs(inside.width() - on_screen.width()) < 0.01
    # La letra de verdad (la hoja de estilo de la aplicación no manda sobre ella), con el zoom.
    font = editor.document().defaultFont()
    assert QFontInfo(font).pixelSize() == round(14 * viewer.scale) and "Inter" not in QFontInfo(font).family()
    # La primera línea mide en el campo lo mismo que en el PDF.
    line = editor.document().firstBlock().layout().lineAt(0)
    measured = core_annots.text_box_layout("Hola mundo, qué tal", 14).width - 2 * core_annots.TEXT_PADDING_X
    assert line.naturalTextWidth() == pytest.approx(measured * viewer.scale, rel=0.01)
    editor.confirm.click()
    pump(qapp, 0.1)
    page = tab.document.doc[0]
    info = annotation_edit.describe(page, page.first_annot.xref)
    assert info.text == "Hola mundo, qué tal\nSegunda línea" and info.auto_width
    assert tuple(info.rect) == pytest.approx((box.left(), box.top(), box.right(), box.bottom()), abs=0.01)
    assert info.turn == rotation, "con la vista girada, el texto se lee derecho en pantalla"


def test_dragging_sets_the_width_and_the_text_wraps(qapp, opened):
    from blackpdf.core import annotation_edit

    _, tab, _ = opened
    viewer = tab.viewer
    editor = _type_text_box(qapp, tab, QPointF(100, 300), "Un texto largo que no cabe en una sola linea",
                            drag_to=QPointF(250, 320))
    assert editor.fixed_width == pytest.approx(150, abs=1)
    assert editor.text_layout.lines >= 3 and editor.box.width() == pytest.approx(editor.fixed_width, abs=0.01)
    assert viewer.tool._drag is None
    box = QRectF(editor.box)
    editor.confirm.click()
    pump(qapp, 0.1)
    page = tab.document.doc[0]
    info = annotation_edit.describe(page, page.first_annot.xref)
    assert not info.auto_width and info.rect.width == pytest.approx(box.width(), abs=0.01)
    assert info.rect.height == pytest.approx(box.height(), abs=0.01)


def test_text_box_width_handles_rewrap_with_a_live_preview(qapp, opened):
    from blackpdf.core import annotation_edit
    from blackpdf.core import annotations as core_annots

    _, tab, _ = opened
    text = "Uno dos tres cuatro cinco seis"
    rect = core_annots.text_box_rect(pymupdf.Rect(0, 0, 595, 842), (100, 500), text, 14)
    tab.document.edit("x", lambda doc: core_annots.add_text_box(doc[0], rect, text, 14, (0, 0, 0)))
    tab.set_tool("select")
    viewer = tab.viewer
    editor = viewer.tool.editor
    page = tab.document.doc[0]
    xref = page.first_annot.xref
    editor.select(0, xref)
    assert editor.info.resize == "width"
    names = [name for name, _ in editor._handles(QRectF(*editor.info.rect), None)]
    assert names == ["l", "r"], "solo el ancho: el alto es el del texto"
    right = QPointF(rect.x1, (rect.y0 + rect.y1) / 2)
    viewport = viewer.viewport()
    start = viewer.page_to_viewport(0, right)
    end = viewer.page_to_viewport(0, QPointF(rect.x0 + 90, right.y()))
    mouse(viewport, "press", start)
    for i in range(1, 7):
        mouse(viewport, "move", start + (end - start) * (i / 6))
    drag_state = editor._drag
    assert drag_state.scratch is not None and drag_state.image is not None and drag_state.cover is not None
    frame, _ = editor._geometry()
    assert frame.width() == pytest.approx(90, abs=1) and frame.height() > rect.height * 2
    mouse(viewport, "release", end)
    pump(qapp, 0.1)
    page = tab.document.doc[0]
    info = annotation_edit.describe(page, xref)
    assert info.rect.width == pytest.approx(frame.width(), abs=0.01) and info.rect.height == pytest.approx(
        frame.height(), abs=0.01), "queda como se veía al arrastrar"
    assert not info.auto_width
    tab.undo()
    page = tab.document.doc[0]
    assert annotation_edit.describe(page, xref).auto_width


def test_changing_the_style_while_typing_keeps_writing(qapp, opened):
    from blackpdf.core import annotation_edit

    _, tab, _ = opened
    editor = _type_text_box(qapp, tab, QPointF(100, 300), "Sigo escribiendo")
    editor.setFocus()
    pump(qapp, 0.05)
    bar = tab.annotation_bar
    bar.size_slider.slider.setValue(24)
    bar.size_slider.changed.emit(24.0)
    bar.options.colors._choose("#E5484D")
    pump(qapp, 0.05)
    assert tab.viewer.tool.editor is editor and editor.isVisible(), "no se ha terminado el cuadro"
    assert editor.font_size == 24 and editor.color.name() == "#e5484d"
    assert not bar.size_slider.slider.focusPolicy() & Qt.FocusPolicy.ClickFocus, "el deslizador no roba el foco"
    editor.confirm.click()
    pump(qapp, 0.1)
    page = tab.document.doc[0]
    info = annotation_edit.describe(page, page.first_annot.xref)
    assert info.font_size == 24 and QColor.fromRgbF(*info.color).name() == "#e5484d"


def test_cancel_with_the_cross_or_escape_and_empty_a_box_to_delete_it(qapp, opened):
    from PySide6.QtTest import QTest

    _, tab, _ = opened
    editor = _type_text_box(qapp, tab, QPointF(100, 300), "No va")
    editor.action_bar.cancel.click()
    pump(qapp, 0.05)
    assert tab.viewer.tool.editor is None and not list(tab.document.doc[0].annots())
    editor = _type_text_box(qapp, tab, QPointF(100, 300), "Tampoco")
    QTest.keyClick(editor, Qt.Key.Key_Escape)
    pump(qapp, 0.05)
    assert tab.viewer.tool.editor is None and not list(tab.document.doc[0].annots())
    editor = _type_text_box(qapp, tab, QPointF(100, 300), "Este si")
    editor.confirm.click()
    pump(qapp, 0.1)
    tab.set_tool("select")
    viewer = tab.viewer
    point = viewer.page_to_viewport(0, QPointF(110, 308)).toPoint()
    QTest.mouseDClick(viewer.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
    text_editor = viewer.tool.editor._text_editor[0]
    assert text_editor._cover is not None, "el cuadro de antes se tapa mientras se reescribe"
    text_editor.selectAll()
    text_editor.textCursor().removeSelectedText()
    QTest.keyClick(text_editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    pump(qapp, 0.1)
    assert not list(tab.document.doc[0].annots()), "vaciarlo lo quita"
    tab.undo()
    assert len(list(tab.document.doc[0].annots())) == 1


def test_style_popups_open_away_from_the_annotation_and_apply_live(qapp, opened):
    from blackpdf.core import annotation_edit
    from blackpdf.core import annotations as core_annots
    from blackpdf.ui.widgets import PopupPanel

    _, tab, _ = opened
    viewer = tab.viewer
    for y in (150, 760):
        rect = core_annots.text_box_rect(pymupdf.Rect(0, 0, 595, 842), (100, y), "Cuadro", 14)
        tab.document.edit("x", lambda doc, r=rect: core_annots.add_text_box(doc[0], r, "Cuadro", 14, (0, 0, 0)))
    tab.set_tool("select")
    editor = viewer.tool.editor
    page = tab.document.doc[0]
    for annot in list(page.annots()):
        xref = annot.xref
        editor.select(0, xref)
        # Uno arriba de la ventana y otro abajo, cerca del borde.
        bar = viewer.verticalScrollBar()
        top = viewer.page_to_viewport(0, QPointF(100, editor.info.rect.y0)).y()
        bar.setValue(bar.value() + int(top - (120 if editor.info.rect.y0 < 400 else viewer.viewport().height() - 60)))
        pump(qapp, 0.1)
        editor.bar.size_button.click()
        pump(qapp, 0.1)
        popup = next(w for w in QApplication.topLevelWidgets() if isinstance(w, PopupPanel) and w.isVisible())
        panel = popup.panel_rect().toAlignedRect().translated(popup.mapToGlobal(QPoint(0, 0)))
        assert not panel.intersects(editor.annotation_on_screen()), "el desplegable no tapa el cuadro"
        popup.slider.setValue(popup.slider.value() + 6)
        pump(qapp, 0.05)
        assert annotation_edit.describe(tab.document.doc[0], xref).font_size == 20, "se ve mientras se mueve"
        assert popup.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground), "esquinas redondeadas limpias"
        popup.close()
        pump(qapp, 0.05)


def test_clicking_a_text_box_with_the_text_tool_rewrites_it(qapp, opened):
    """Como en Acrobat: con la herramienta de texto, un clic en un cuadro ya puesto lo reescribe."""
    from PySide6.QtTest import QTest

    from blackpdf.core import annotations as core_annots

    _, tab, _ = opened
    rect = core_annots.text_box_rect(pymupdf.Rect(0, 0, 595, 842), (100, 400), "Ya puesto", 14)
    tab.document.edit("x", lambda doc: core_annots.add_text_box(doc[0], rect, "Ya puesto", 14, (0, 0, 0)))
    tab.set_tool("text")
    viewer = tab.viewer
    QTest.mouseClick(viewer.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     viewer.page_to_viewport(0, QPointF(110, 410)).toPoint())
    pump(qapp, 0.05)
    assert tab._tool_name == "select" and viewer.tool.editor._text_editor is not None
    assert viewer.tool.editor._text_editor[0].toPlainText() == "Ya puesto"
    assert len(list(tab.document.doc[0].annots())) == 1, "no pone otro encima"


def test_comments_panel_on_the_right(qapp, opened):
    """Los comentarios tienen su propio panel a la derecha y se muestran desde la barra de herramientas."""
    window, tab, _ = opened
    assert tab.splitter.widget(2) is tab.comments_frame
    assert tab.comments_frame.isAncestorOf(tab.comments), "dentro del panel de la derecha (que comparte con el asistente)"
    assert tab.sidebar_switch.value() in ("pages", "outline")
    tab.set_comments_visible(False)
    pump(qapp, 0.4)
    assert tab.splitter.sizes()[2] == 0 and not tab.comments_button.isChecked()
    tab.comments_button.click()
    pump(qapp, 0.4)
    assert tab.splitter.sizes()[2] >= 240 and tab.comments_button.isChecked()
    assert tab.splitter.sizes()[0] > 0, "el panel lateral sigue abierto"
    tab.set_organize_mode(True)
    pump(qapp, 0.1)
    assert tab.splitter.sizes()[2] == 0
    tab.set_organize_mode(False)
    pump(qapp, 0.1)
    assert tab.splitter.sizes()[2] >= 240
    tab.toggle_comments()
    pump(qapp, 0.4)
    assert tab.splitter.sizes()[2] == 0


def test_open_and_save_buttons_have_menus(qapp, opened):
    window, tab, path = opened
    window._fill_open_menu()
    actions = window.open_button.menu.actions()
    texts = [a.text().split("\t")[0] for a in actions]
    assert "Abrir..." in texts and path.name in texts
    # El atajo va escrito como en el resto de la aplicación, no con los nombres largos de Qt.
    assert actions[0].text() == "Abrir...\tCtrl+O"
    assert [a.text().split("\t")[0] for a in tab.save_button.menu.actions()] == ["Guardar como..."]
    assert not hasattr(window, "theme_button")


def test_split_view_same_and_other_document(qapp, window, tmp_path):
    first = tmp_path / "a.pdf"
    second = tmp_path / "b.pdf"
    build_pdf(8).save(first)
    build_pdf(8, prefix="Q").save(second)
    window.open_files([str(second)])
    window.open_files([str(first)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    tab.set_split(True)
    pump(qapp, 0.3)
    pane = tab.split_pane
    assert pane is not None and pane.model is tab.document
    assert tab.split_button.isChecked()
    names = [pane.chooser.itemText(i) for i in range(pane.chooser.count())]
    assert "b.pdf" in names
    other = next(m for _, m in window._open_documents() if m is not tab.document)
    pane.set_document(other)
    pump(qapp, 0.2)
    assert pane.model is other
    # sincronizado: mover el principal mueve el secundario manteniendo la diferencia de páginas
    pane.viewer.set_position(1, 0)
    tab.viewer.set_position(0, 0)
    pump(qapp, 0.05)
    pane.set_sync(True)
    assert pane._page_delta == 1
    tab.viewer.set_position(3, 0)
    pump(qapp, 0.05)
    assert pane.viewer.position()[0] == 4
    # cerrar la otra pestaña devuelve el panel a este documento
    other_tab = next(t for t in window.document_tabs() if t.document is other)
    window.close_tab(window._tabs.index(other_tab))
    pump(qapp, 0.2)
    assert pane.model is tab.document
    tab.set_split(False)
    assert tab.split_pane is None and not tab.split_button.isChecked()


def test_comment_flash_paints(qapp, opened):
    from PySide6.QtCore import QRectF

    _, tab, _ = opened
    tab._show_comment(0, QRectF(100, 100, 50, 30))
    pump(qapp, 0.1)
    image = tab.viewer.viewport().grab()
    assert not image.isNull()


def test_signed_document_banner_and_safe_save(qapp, window, tmp_path):
    from tests.test_signatures import PASSWORD, make_certificate
    from blackpdf.core.signatures import SignOptions, list_signatures, sign_pdf

    plain = tmp_path / "contrato.pdf"
    build_pdf(2).save(plain)
    signed = tmp_path / "contrato_firmado.pdf"
    sign_pdf(plain, signed, make_certificate(tmp_path / "c.p12"), PASSWORD, SignOptions())
    original = signed.read_bytes()
    window.open_files([str(signed)])
    tab = window.current_tab()
    assert wait_until(qapp, lambda: bool(tab._signatures), 60)
    assert tab.signature_banner.isVisible()
    assert tab.signature_banner.property("level") == "warning", "certificado de prueba: íntegro pero no de confianza"
    assert tab.save() and signed.read_bytes() == original, "guardar sin cambios no toca el archivo"
    tab.rotate_pages(90)
    assert "se añadirán al final" in tab.signature_banner.text.text()
    tab.undo()

    # Comentar y guardar: los cambios se añaden detrás de lo firmado y la firma los permite.
    tab.document.edit("Nota", lambda doc: doc[0].add_text_annot((100, 100), "Visto bueno"), pages=[0])
    assert tab.save(), "sin preguntar: las firmas siguen valiendo"
    saved = signed.read_bytes()
    assert saved.startswith(original) and saved != original
    status = list_signatures(signed)[0]
    assert status.intact and status.comments_added
    assert wait_until(qapp, lambda: bool(tab._signatures), 60)

    # Censurar no puede dejar el texto en la revisión firmada: obliga a reescribir y se avisa.
    from blackpdf.core.annotations import redact_areas

    tab._edit("Censurar", lambda doc: redact_areas(doc[1], [pymupdf.Rect(60, 60, 300, 160)]), [1], rewrite=True)
    assert not tab.document.saves_incrementally
    assert "Has modificado" in tab.signature_banner.text.text()
    tab.undo()
    tab.document._modified = False
    assert list_signatures(signed)[0].intact


def _search_certificates_in(monkeypatch, home):
    """Los certificados se buscan en una carpeta personal de prueba, no en la de verdad."""
    from blackpdf.core import certstore
    from blackpdf.ui.dialogs import certificate

    original = certstore.list_identities
    monkeypatch.setattr(certstore, "list_identities", lambda files=(), folders=(): original(files, (), home=str(home)))
    monkeypatch.setattr(certificate, "search_folders", lambda: [])


def _sign_dialog(qapp, window, tab):
    from blackpdf.ui import tools

    dialog = tools.dialog_class("sign_certificate")(window, window._context_for(tab), {})
    assert wait_until(qapp, lambda: dialog.certificate.isEnabled(), 30), "termina de buscar certificados"
    return dialog


def test_certificate_dialog_signs_current_document(qapp, opened, tmp_path, monkeypatch):
    from tests.test_signatures import PASSWORD, make_certificate
    from blackpdf.core.signatures import list_signatures
    from blackpdf.ui.dialogs import certificate
    from blackpdf.ui.settings import settings

    window, tab, _ = opened
    cert = make_certificate(tmp_path / "yo.p12")
    _search_certificates_in(monkeypatch, tmp_path / "casa")
    dialog = _sign_dialog(qapp, window, tab)
    assert dialog.identity() is None and "No hemos encontrado" in dialog.cert_text.text()
    dialog.use_file(str(cert))
    assert dialog.identity().source == "file" and dialog.password_block.isVisibleTo(dialog)
    assert not dialog.is_ready(), "hace falta la contraseña del archivo"
    dialog.cert_password.edit.setText(PASSWORD)
    dialog._check_certificate()
    assert dialog.is_ready() and "GARCÍA" in dialog.cert_text.text()
    output = tmp_path / "firmado.pdf"
    dialog.output.picker.set_path(str(output))
    dialog.run()
    assert wait_until(qapp, lambda: dialog.pages.currentWidget() is dialog.result_panel, 90)
    status = list_signatures(output)[0]
    assert status.intact and status.valid and status.covers_whole_file
    dialog.close()
    assert "GARCÍA" in settings().signing_files()[str(cert.resolve())]

    # La próxima vez está elegido, con su titular, y la contraseña no se vuelve a pedir.
    dialog = _sign_dialog(qapp, window, tab)
    assert dialog.identity().location == str(cert.resolve())
    assert "GARCÍA" in dialog.certificate.currentText() and dialog.is_ready()
    dialog.close()
    certificate._SESSION_SECRETS.clear()
    settings().forget_signing_file(str(cert.resolve()))


def test_certificate_dialog_uses_browser_certificates(qapp, opened, tmp_path, monkeypatch):
    from tests.test_certstore import _identity_files, _nss_database, _nss_tool
    from blackpdf.core import certstore
    from blackpdf.core.signatures import list_signatures

    if not sys.platform.startswith("linux") or not _nss_tool("pk12util") or not certstore.softokn_path():
        pytest.skip("hacen falta NSS y sus herramientas (libnss3-tools)")
    window, tab, _ = opened
    home = tmp_path / "casa"
    p12, _, _ = _identity_files(tmp_path)
    _nss_database(home / ".pki" / "nssdb", p12)
    _nss_database(home / ".thunderbird" / "x.default", p12, primary_password="principal")
    _search_certificates_in(monkeypatch, home)
    dialog = _sign_dialog(qapp, window, tab)
    chrome = next(i for i, identity in enumerate(dialog._identities) if identity.origin == "chrome")
    dialog.certificate.setCurrentIndex(chrome)
    assert "PÉREZ RUIZ ANA" in dialog.certificate.currentText() and "Chrome" in dialog.certificate.currentText()
    assert not dialog.password_block.isVisibleTo(dialog) and dialog.is_ready(), "Chrome no pide nada"
    assert "Guardado en Chrome" in dialog.cert_text.text()
    output = tmp_path / "firmado.pdf"
    dialog.output.picker.set_path(str(output))
    dialog.run()
    assert wait_until(qapp, lambda: dialog.pages.currentWidget() is dialog.result_panel, 90)
    assert list_signatures(output)[0].valid
    dialog.close()

    dialog = _sign_dialog(qapp, window, tab)
    assert dialog.identity().origin == "chrome", "el último usado"
    dialog.certificate.setCurrentIndex(next(i for i, identity in enumerate(dialog._identities)
                                            if identity.origin == "thunderbird"))
    assert dialog.password_block.isVisibleTo(dialog) and dialog.password_caption.text() == "Contraseña principal"
    assert not dialog.is_ready()
    from blackpdf.ui.dialogs import base

    shown = []
    monkeypatch.setattr(base, "show_error", lambda parent, exc: shown.append(exc))
    dialog.cert_password.edit.setText("mala")
    dialog.output.picker.set_path(str(tmp_path / "no.pdf"))
    dialog.run()
    assert wait_until(qapp, lambda: bool(shown), 90)
    assert type(shown[0]).__name__ == "CertificatePasswordError" and shown[0].params["kind"] == "nss"
    assert dialog.cert_password.text() == "" and not dialog.is_ready(), "no se reenvía una contraseña que falló"
    assert not (tmp_path / "no.pdf").exists()
    dialog.cert_password.edit.setText("principal")
    assert dialog.is_ready()
    dialog.close()


# ---------------------------------------------------------------------------
# Modelos 3D
# ---------------------------------------------------------------------------
MODEL_DATA = os.path.join(os.path.dirname(__file__), "data", "model3d")


def test_3d_model_on_page_opens_viewer_window(qapp, window):
    window.open_files([os.path.join(MODEL_DATA, "views.pdf")])
    pump(qapp, 0.4)
    tab = window.current_tab()
    models = tab.viewer.models(0)
    assert len(models) == 1
    item, rect = models[0]
    assert item.format == "U3D"
    requested = []
    tab.viewer.modelRequested.connect(requested.append)
    center = tab.viewer.page_to_viewport(0, rect.center())
    assert tab.viewer.activate_at(center)
    assert requested and requested[0].xref == item.xref
    pump(qapp, 0.2)
    windows = list(tab._model_windows.values())
    assert len(windows) == 1
    model_window = windows[0]
    # Sin pantalla no hay OpenGL: la ventana lo explica en lugar de fallar.
    assert model_window.overlay.isVisible()
    model_window.close()
    pump(qapp, 0.1)
    assert not tab._model_windows


def test_model3d_window_controls(qapp):
    from blackpdf.core import model3d
    from blackpdf.ui.model3d_window import Model3DWindow

    scene = model3d.load_file(os.path.join(MODEL_DATA, "VertexColor.u3d"))
    win = Model3DWindow("VertexColor.u3d")
    win.resize(1200, 760)
    win.show()
    win.set_scene(scene)
    pump(qapp, 0.1)
    assert win.parts.list.count() == len(scene.parts) == 3
    labels = [win.views_box.itemText(i) for i in range(win.views_box.count())]
    assert "Isométrica" in labels and "Frente" in labels
    for mode in ("outline", "wireframe", "transparent", "solid"):
        win.modes.set_value(mode)
        assert win.viewer.render_mode == mode
    win.section_button.setChecked(True)
    assert win.viewer.section_axis is not None
    win.section_button.setChecked(False)
    assert win.viewer.section_axis is None
    win.parts.select(1)
    win.parts._isolate_current()
    assert win.viewer.hidden == {0, 2}
    win.parts.set_all_visible(True)
    assert not win.viewer.hidden
    win.projection_button.setChecked(True)
    assert win.viewer.camera.orthographic
    win.close()
    pump(qapp, 0.05)


def test_open_model_file_from_main_window(qapp, window):
    tabs_before = window.tab_bar.count()
    window.open_files([os.path.join(MODEL_DATA, "box.u3d")])
    pump(qapp, 0.2)
    assert window.tab_bar.count() == tabs_before
    assert len(window._model_windows) == 1
    for win in list(window._model_windows.values()):
        win.close()
    pump(qapp, 0.05)


def test_closed_tab_ignores_theme_changes(qapp, opened):
    """Al cerrar una pestaña, cambiar el tema no debe tocar sus paneles destruidos."""
    from blackpdf.ui import theme

    window, tab, _ = opened
    tab.show_comments()
    pump(qapp, 0.1)
    errors = []
    previous = sys.excepthook
    sys.excepthook = lambda *info: errors.append(info)
    try:
        window.close_tab(window._tabs.index(tab))
        pump(qapp, 0.1)
        # Como en el bucle principal: las vistas de la pestaña se destruyen de verdad.
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        pump(qapp, 0.1)
        theme.manager().apply("light")
        pump(qapp, 0.1)
        theme.manager().apply("dark")
        pump(qapp, 0.1)
    finally:
        sys.excepthook = previous
    assert not errors


def test_welcome_dialog_applies_language_and_theme(qapp):
    from blackpdf.ui import i18n, theme
    from blackpdf.ui.dialogs.welcome import WelcomeDialog
    from blackpdf.ui.settings import settings

    previous = settings().language, settings().theme
    dialog = WelcomeDialog()
    try:
        assert "By Diego Rayado Zumel" in [w.text() for w in dialog.findChildren(QLabel)]
        dialog.language_box.setCurrentIndex(dialog.language_box.findData("en"))
        pump(qapp, 0.1)
        assert dialog.greeting.text() == "Welcome to BlackPDF", "cambia de idioma sin reiniciar"
        dialog.theme_switch.set_value("light")
        assert not theme.current().is_dark
        dialog.updates_box.setChecked(True)
        dialog.accept()
        assert settings().welcomed and settings().language == "en" and settings().theme == "light"
        assert settings().check_updates
    finally:
        i18n.install("es")
        theme.manager().apply("dark")
        settings().language, settings().theme = previous
        settings().check_updates = False


def test_about_dialog_shows_author(qapp):
    from blackpdf.ui.dialogs.about import AboutDialog

    dialog = AboutDialog()
    texts = [w.text() for w in dialog.findChildren(QLabel)]
    assert "By Diego Rayado Zumel" in texts
    assert any("Texto de la licencia" in t and "LICENSE" in t for t in texts), "enlace a la licencia local"


def _fake_release(tmp_path, version="9.0.0"):
    import hashlib

    from blackpdf.core.updates import Release

    folder = tmp_path / "publicado"
    folder.mkdir(exist_ok=True)
    setup = folder / f"BlackPDF-{version}-Setup.exe"
    setup.write_bytes(b"instalador nuevo" * 1000)
    sums = folder / "SHA256SUMS.txt"
    sums.write_text(f"{hashlib.sha256(setup.read_bytes()).hexdigest()}  {setup.name}\n")
    return Release(version, "https://example.org/release", "### Novedades\n- Algo nuevo",
                   assets={setup.name: setup.as_uri(), sums.name: sums.as_uri()})


def test_update_dialog_depends_on_install_kind(qapp, tmp_path):
    from blackpdf.core import updates as core
    from blackpdf.ui.settings import settings
    from blackpdf.ui.updates import UpdateDialog

    release = _fake_release(tmp_path)
    assert UpdateDialog(release, kind=core.KIND_WINDOWS).update_button.text() == "Actualizar ahora"
    without_deb = UpdateDialog(release, kind=core.KIND_DEB)
    assert without_deb.kind == core.KIND_MANUAL and without_deb.update_button.text() == "Ir a la descarga"
    previous = settings().skipped_version
    try:
        dialog = UpdateDialog(release, kind=core.KIND_WINDOWS)
        dialog.skip_button.click()
        assert settings().skipped_version == "9.0.0"
    finally:
        settings().skipped_version = previous


def test_update_dialog_downloads_and_verifies_in_background(qapp, tmp_path, monkeypatch):
    from blackpdf.core import updates as core
    from blackpdf.ui.updates import UpdateDialog

    dialog = UpdateDialog(_fake_release(tmp_path), kind=core.KIND_WINDOWS)
    monkeypatch.setattr(dialog, "_folder", lambda: tmp_path / "descarga")
    requested = []
    dialog.installRequested.connect(lambda kind, path: requested.append((kind, path)))
    dialog.update_button.click()
    assert not dialog.update_button.isEnabled() and dialog.later_button.text() == "Cancelar"
    assert wait_until(qapp, lambda: requested, timeout=60)
    kind, path = requested[0]
    assert kind == core.KIND_WINDOWS and Path(path).read_bytes().startswith(b"instalador nuevo")


def test_main_window_update_notices(qapp, window, monkeypatch, tmp_path):
    from blackpdf.ui import main_window
    from blackpdf.ui.settings import settings

    toasts, shown = [], []
    monkeypatch.setattr(main_window.Toast, "show_message",
                        classmethod(lambda cls, parent, text, *args, **kwargs: toasts.append(text)))
    monkeypatch.setattr(window, "show_update", lambda release: shown.append(release.version))
    release = _fake_release(tmp_path)
    window._update_available(release)
    assert toasts == ["BlackPDF 9.0.0 ya está disponible"] and not shown, "automática: aviso discreto"
    previous = settings().skipped_version
    try:
        settings().skipped_version = "9.0.0"
        window._update_available(release)
        assert len(toasts) == 1, "una versión omitida no vuelve a avisar sola"
        window._manual_update_check = True
        window._update_available(release)
        assert shown == ["9.0.0"], "pedida desde el menú: se enseña aunque se omitiera"
    finally:
        settings().skipped_version = previous
    window._manual_update_check = True
    window._update_up_to_date()
    assert toasts[-1].startswith("Tienes la última versión de BlackPDF")
    window._fill_app_menu()
    texts = [a.text() for a in window.app_menu.actions()]
    assert "Buscar actualizaciones..." in texts and "Avisar de versiones nuevas" in texts


def test_update_checks_are_monthly_and_can_be_muted(qapp, tmp_path):
    import time as clock

    from blackpdf.core import updates as core
    from blackpdf.ui.settings import settings
    from blackpdf.ui.updates import UpdateDialog, check_due

    previous = settings().check_updates, settings().last_update_check
    try:
        settings().check_updates = True
        settings().last_update_check = clock.time() - 20 * 24 * 3600
        assert not check_due(), "hace 20 días: todavía no toca"
        settings().last_update_check = clock.time() - 31 * 24 * 3600
        assert check_due(), "hace más de un mes: toca comprobar"
        dialog = UpdateDialog(_fake_release(tmp_path), kind=core.KIND_WINDOWS)
        assert dialog.mute_box.isVisibleTo(dialog) and not dialog.mute_box.isChecked()
        dialog.mute_box.setChecked(True)
        dialog.later_button.click()
        assert not settings().check_updates and not check_due(), "el usuario ha quitado los avisos"
        muted = UpdateDialog(_fake_release(tmp_path), kind=core.KIND_WINDOWS)
        assert not muted.mute_box.isVisibleTo(muted), "con los avisos quitados no se ofrece la casilla"
    finally:
        settings().check_updates, settings().last_update_check = previous


def test_first_page_stays_below_annotation_bar_when_panels_change(qapp, opened):
    """Al abrir los comentarios el zoom se ajusta, pero el principio de la página no queda bajo la barra."""
    _, tab, _ = opened
    if not tab.annotation_bar.isVisible():
        tab.toggle_annotation_bar()
    tab.set_comments_visible(False)
    tab.viewer.set_fit_mode("auto")
    pump(qapp, 0.4)
    tab.viewer.verticalScrollBar().setValue(0)
    pump(qapp, 0.05)
    viewer = tab.viewer
    for visible in (True, False, True):
        tab.set_comments_visible(visible)
        pump(qapp, 0.4)
        top = viewer._rects[0].top() - viewer.verticalScrollBar().value()
        assert top >= viewer._top_inset, f"la página empieza en {top}, bajo la barra ({viewer._top_inset})"


def test_attachments_panel(qapp, window, tmp_path, monkeypatch):
    from blackpdf.core import attachments as core_attachments
    from blackpdf.ui import document_tab

    doc = build_pdf(3)
    doc.embfile_add("planos.step", b"ISO-10303-21;", filename="planos.step", desc="Pieza")
    inner = build_pdf(1)
    doc.embfile_add("anexo.pdf", inner.tobytes(), filename="anexo.pdf")
    doc[1].add_file_annot((80, 80), b"cotas", "cotas.txt")
    path = tmp_path / "planos.pdf"
    doc.save(path)
    toasts = []
    monkeypatch.setattr(document_tab.Toast, "show_message",
                        classmethod(lambda cls, parent, text, *args, **kwargs: toasts.append(text)))
    window.open_files([str(path)])
    pump(qapp, 0.8)
    tab = window.current_tab()
    # MuPDF guarda los PDF con adjuntos pidiendo abrirse con ellos a la vista: se abre el panel, sin aviso.
    assert tab.sidebar_switch.value() == "attachments" and not toasts
    tab.show_attachments()
    pump(qapp, 0.5)
    panel = tab.attachments
    assert tab.sidebar_switch.value() == "attachments" and tab.sidebar_count.text() == "3"
    assert [item.filename for item in panel.items] == ["planos.step", "anexo.pdf", "cotas.txt"], "orden del PDF"
    opened = []
    panel.openFiles.connect(opened.append)
    panel.open_attachment(next(item for item in panel.items if item.filename == "anexo.pdf"))
    assert opened and opened[0][0].endswith("anexo.pdf"), "un PDF adjunto se abre en BlackPDF"
    pump(qapp, 0.4)
    assert window.current_tab() is not tab, "en una pestaña nueva"
    from blackpdf.ui.settings import settings

    assert not any("BlackPDF-adjuntos" in p for p in settings().recent_files()), "la copia temporal no va a recientes"
    window.tab_bar.setCurrentIndex(window._tabs.index(tab))
    pump(qapp, 0.3)

    extra = tmp_path / "medidas.xlsx"
    extra.write_bytes(b"hoja")
    panel.add_files([str(extra)])
    pump(qapp, 0.4)
    assert "medidas.xlsx" in [item.filename for item in panel.items] and tab.document.is_modified
    panel.remove_attachment(next(item for item in panel.items if item.filename == "planos.step"))
    pump(qapp, 0.4)
    assert "planos.step" not in [item.filename for item in panel.items]
    tab.undo()
    pump(qapp, 0.4)
    assert core_attachments.count_attachments(tab.document.doc) == 4
    tab.document._modified = False


def _stl_cube(path):
    import struct

    cube = [(0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0), (0, 0, 10), (10, 0, 10), (10, 10, 10), (0, 10, 10)]
    quads = [(0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)]
    tris = [(q[0], q[1], q[2]) for q in quads] + [(q[0], q[2], q[3]) for q in quads]
    data = bytearray(b"\0" * 80 + struct.pack("<I", len(tris)))
    for tri in tris:
        data += struct.pack("<12fH", 0, 0, 0, *cube[tri[0]], *cube[tri[1]], *cube[tri[2]], 0)
    path.write_bytes(bytes(data))
    return path


def test_insert3d_dialog_validates_file(qapp, tmp_path):
    from blackpdf.ui.dialogs.model3d_insert import Insert3DDialog

    dialog = Insert3DDialog(None, "")
    assert not dialog.ok.isEnabled()
    dialog.picker.set_path(str(_stl_cube(tmp_path / "pieza.stl")))
    assert dialog.ok.isEnabled()
    dialog.placement.set_value("page")
    assert dialog.ok.text() == "Insertar"
    dialog.placement.set_value("rect")
    assert dialog.ok.text() == "Dibujar el recuadro"
    other = tmp_path / "plano.dwg"
    other.write_bytes(b"x")
    dialog.picker.set_path(str(other))
    assert not dialog.ok.isEnabled() and dialog.cad_note.isVisibleTo(dialog)
    attached = Insert3DDialog(None, str(tmp_path / "pieza.stl"), already_attached=True)
    assert not attached.attach.isChecked(), "si ya va adjunta no se vuelve a adjuntar"


def test_insert_model_in_rect_and_new_page(qapp, opened, tmp_path):
    import pymupdf

    from blackpdf.core import attachments as core_attachments
    from blackpdf.core import model3d
    from blackpdf.ui.dialogs.model3d_insert import Insert3DOptions

    _, tab, _ = opened
    stl = _stl_cube(tmp_path / "pieza.stl")
    pages = tab.document.page_count
    rect = pymupdf.Rect(60, 60, 360, 285)
    tab._prepare_model(Insert3DOptions(str(stl), "rect", (1.0, 1.0, 1.0), False), 0, rect, rect.width / rect.height)
    assert wait_until(qapp, lambda: model3d.find_models(tab.document.doc), timeout=60)
    assert tab.document.page_count == pages and model3d.find_models(tab.document.doc)[0].page == 0
    middle = QPointF((rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2)
    assert tab.viewer.model_at(tab.viewer.hit_test(tab.viewer.page_to_viewport(0, middle))) is not None, "se puede pulsar"

    tab._prepare_model(Insert3DOptions(str(stl), "page", (0.11, 0.11, 0.13), True), None, None, 4 / 3)
    assert wait_until(qapp, lambda: tab.document.page_count == pages + 1, timeout=60)
    pump(qapp, 0.2)
    assert len(model3d.find_models(tab.document.doc)) == 2
    assert [a.filename for a in core_attachments.list_attachments(tab.document.doc)] == ["pieza.stl"]
    tab.undo()
    pump(qapp, 0.3)
    assert tab.document.page_count == pages and len(model3d.find_models(tab.document.doc)) == 1
    assert core_attachments.count_attachments(tab.document.doc) == 0
    tab.document._modified = False


def test_place_rect_tool_click_gives_default_rect(qapp, opened):
    from blackpdf.ui.interaction import PlaceRectTool

    _, tab, _ = opened
    tool = PlaceRectTool(tab.viewer)
    tab.viewer.set_tool(tool)
    placed = []
    tool.placed.connect(lambda page, rect: placed.append((page, rect)))
    point = tab.viewer.page_to_viewport(0, QPointF(300, 400))
    mouse(tab.viewer.viewport(), "press", point)
    mouse(tab.viewer.viewport(), "release", point)
    assert placed and placed[0][0] == 0
    rect = placed[0][1]
    size = tab.document.page_size(0)
    assert rect.width == size.width() * 0.5 and 0 <= rect.x0 and rect.x1 <= size.width()
    tab.set_tool("select")


def test_open_mesh_file_in_3d_viewer(qapp, window, tmp_path):
    from blackpdf.core import model3d

    stl = _stl_cube(tmp_path / "pieza.stl")
    tabs_before = window.tab_bar.count()
    window.open_files([str(stl)])
    pump(qapp, 0.2)
    assert window.tab_bar.count() == tabs_before and len(window._model_windows) == 1, "va al visor 3D"
    assert model3d.load_file(str(stl)).triangle_count == 12
    for win in list(window._model_windows.values()):
        win.close()
    pump(qapp, 0.05)


def test_properties_dialog_edits_metadata(qapp, opened, monkeypatch):
    from blackpdf.core import metadata
    from blackpdf.ui import document_tab
    from blackpdf.ui.dialogs.common import PropertiesDialog

    _, tab, _ = opened
    values = metadata.read_metadata(tab.document.doc)
    dialog = PropertiesDialog(document_tab.document_info(tab.document.doc), "", None, values)
    assert not dialog.save_button.isEnabled(), "sin cambios no se guarda"
    dialog._edits["title"].setText("Planos de la nave")
    dialog._edits["keywords"].setText("nave, estructura")
    assert dialog.save_button.isEnabled()
    assert dialog.changes() == {"title": "Planos de la nave", "keywords": "nave, estructura"}

    class Accepting(PropertiesDialog):
        def exec(self):
            self._edits["author"].setText("Ana")
            return PropertiesDialog.DialogCode.Accepted

    monkeypatch.setattr(document_tab, "PropertiesDialog", Accepting)
    tab.show_properties()
    assert metadata.read_metadata(tab.document.doc)["author"] == "Ana" and tab.document.is_modified
    tab.undo()
    assert metadata.read_metadata(tab.document.doc)["author"] == values["author"]
    tab.document._modified = False


def test_extract_images_tool(qapp, window, tmp_path):
    from blackpdf.ui import tools

    doc = pymupdf.open()
    page = doc.new_page()
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 120, 80), False)
    pix.set_rect(pix.irect, (20, 120, 220))
    page.insert_image(pymupdf.Rect(50, 50, 290, 210), stream=pix.tobytes("jpeg"))
    path = tmp_path / "foto.pdf"
    doc.save(path)
    window.open_files([str(path)])
    pump(qapp, 0.6)
    tab = window.current_tab()
    dialog = tools.dialog_class("extract_images")(window, window._context_for(tab), {})
    dialog.output.picker.set_path(str(tmp_path / "salida"))
    dialog.run()
    assert wait_until(qapp, lambda: dialog.pages.currentWidget() is dialog.result_panel, 60)
    assert [p.suffix for p in (tmp_path / "salida").iterdir()] == [".jpg"]
    dialog.close()


def test_clean_tool(qapp, window, tmp_path):
    from blackpdf.ui import tools

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Hola")
    doc.set_metadata({"author": "Diego", "title": "Interno"})
    doc.embfile_add("datos.csv", b"a,b", filename="datos.csv")
    path = tmp_path / "sucio.pdf"
    doc.save(path)
    window.open_files([str(path)])
    pump(qapp, 0.6)
    tab = window.current_tab()
    dialog = tools.dialog_class("clean")(window, window._context_for(tab), {})
    assert dialog.options["metadata"].isChecked() and not dialog.options["comments"].isChecked()
    output = tmp_path / "limpio.pdf"
    dialog.output.picker.set_path(str(output))
    dialog.run()
    assert wait_until(qapp, lambda: dialog.pages.currentWidget() is dialog.result_panel, 60)
    clean = pymupdf.open(output)
    assert not clean.metadata["author"] and clean.embfile_count() == 0
    dialog.close()


def test_page_labels_in_page_box_and_thumbnails(qapp, opened, monkeypatch):
    from blackpdf.core.page_labels import LabelRule
    from blackpdf.ui.dialogs import page_labels as dialog_module

    _, tab, _ = opened
    dialog = dialog_module.PageLabelsDialog([], tab.document.page_count, None)
    assert len(dialog.rows) == 1 and dialog.preview.text() == "1, 2, 3, 4"
    dialog.rows[0]["style"].setCurrentIndex(dialog.rows[0]["style"].findData("r"))
    dialog.add_rule(LabelRule(2, "D", "A-", 101))
    assert dialog.preview.text() == "i, ii, A-101, A-102"
    dialog.rows[1]["start"].setValue(1)
    assert not dialog.ok.isEnabled(), "dos reglas en la misma página"

    class Accepting(dialog_module.PageLabelsDialog):
        def exec(self):
            return dialog_module.PageLabelsDialog.DialogCode.Accepted

        def rules(self):
            return [LabelRule(0, "r"), LabelRule(2, "D", "A-", 101)]

    monkeypatch.setattr(dialog_module, "PageLabelsDialog", Accepting)
    tab.edit_page_labels()
    pump(qapp, 0.2)
    assert tab.document.labels == ["i", "ii", "A-101", "A-102"]
    assert tab.thumb_model.data(tab.thumb_model.index(3)) == "A-102"
    tab.page_edit.setText("a-102")
    tab._jump_to_page()
    pump(qapp, 0.6)
    assert tab.viewer.current_page == 3
    assert tab.page_edit.text() == "A-102" and tab.page_total.text() == "(4 de 4)"
    tab.undo()
    pump(qapp, 0.2)
    assert tab.document.labels is None and tab.page_edit.text() == "4"
    tab.document._modified = False


def test_layers_panel_toggles_what_is_seen(qapp, window, tmp_path):
    from blackpdf.ui.layers import LayerRow

    doc = pymupdf.open()
    page = doc.new_page(width=300, height=200)
    walls = doc.add_ocg("Muros", on=True)
    furniture = doc.add_ocg("Mobiliario", on=True)
    page.draw_rect(pymupdf.Rect(20, 20, 120, 120), color=(1, 0, 0), fill=(1, 0, 0), oc=walls)
    page.draw_rect(pymupdf.Rect(160, 20, 260, 120), color=(0, 0, 1), fill=(0, 0, 1), oc=furniture)
    path = tmp_path / "plano.pdf"
    doc.save(path)
    original = path.read_bytes()
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    assert tab.sidebar_switch._buttons["layers"].isVisibleTo(tab), "el PDF tiene capas: aparece su pestaña"
    tab.show_layers()
    pump(qapp, 0.1)
    assert tab.sidebar_switch.value() == "layers" and tab.sidebar_count.text() == "2"
    rows = [w for w in tab.layers_panel.findChildren(LayerRow)]
    assert [row.layer.name for row in rows] == ["Muros", "Mobiliario"]
    rows[1].eye.click()
    pump(qapp, 0.1)
    assert tab.document.doc[0].get_pixmap().pixel(200, 60) == (255, 255, 255), "el mobiliario ya no se dibuja"
    assert not tab.document.is_modified, "ocultar una capa no modifica el archivo"
    assert tab.layers_panel.save_default.isEnabled()

    # Al deshacer otra edición, la capa sigue oculta.
    tab.document.edit("Nota", lambda d: d[0].add_text_annot((10, 180), "Nota"), pages=[0])
    tab.undo()
    assert not {layer.name: layer.visible for layer in tab.document.layers()}["Mobiliario"]

    tab.layers_panel.save_default.click()
    assert tab.document.is_modified and not tab.layers_panel.save_default.isEnabled()
    assert tab.save() and path.read_bytes() != original
    with pymupdf.open(path) as saved:
        assert saved[0].get_pixmap().pixel(200, 60) == (255, 255, 255), "el PDF se abre ya sin el mobiliario"


def test_layers_tab_hidden_without_layers(qapp, opened):
    _window, tab, _path = opened
    assert not tab.sidebar_switch._buttons["layers"].isVisibleTo(tab)
    tab.show_layers()
    assert tab.sidebar_switch.value() != "layers"


def test_stamp_tool_places_stamp_in_interface_language(qapp, opened):
    from blackpdf.ui.stamps import StampChoice, StampPopup, StampTile

    _, tab, _ = opened
    tab.set_tool("stamp")
    bar = tab.annotation_bar
    assert bar.stamp_button.isVisibleTo(bar.options) and not bar.color_row.isVisibleTo(bar.options)
    popup = StampPopup(bar._stamp, bar)
    tiles = popup.findChildren(StampTile)
    assert len(tiles) >= 12 and not tiles[0]._image.isNull()
    picked = []
    popup.picked.connect(picked.append)
    popup.details.setChecked(False)
    tiles[2].click()  # «Revisado»
    assert picked and picked[-1].kind == "reviewed" and not picked[-1].details
    bar._stamp_picked(picked[-1])
    assert bar.stamp_button.text() == "Revisado"
    point = tab.viewer.page_to_viewport(0, QPointF(300, 300))
    mouse(tab.viewer.viewport(), "move", point)
    mouse(tab.viewer.viewport(), "press", point)
    mouse(tab.viewer.viewport(), "release", point)
    page = tab.document.doc[0]
    annot = page.first_annot
    assert annot is not None and annot.type[0] == pymupdf.PDF_ANNOT_STAMP
    assert annot.info["content"] == "REVISADO" and b"REVISADO" in annot._getAP()
    assert tab._tool_name == "select", "tras sellar se vuelve a seleccionar"
    assert StampChoice.load().kind == "reviewed", "se recuerda el último sello"


def test_polygon_tool_click_by_click(qapp, opened):
    _, tab, _ = opened
    tab.set_tool("polygon")
    viewport = tab.viewer.viewport()
    for x, y in ((100, 100), (250, 120), (220, 260)):
        point = tab.viewer.page_to_viewport(0, QPointF(x, y))
        mouse(viewport, "press", point)
        mouse(viewport, "release", point)
    page = tab.document.doc[0]
    assert tab.viewer.tool.busy and page.first_annot is None
    tab._escape()
    assert not tab.viewer.tool.busy and tab._tool_name == "polygon", "Esc descarta el polígono, no la herramienta"
    for x, y in ((100, 100), (250, 120), (220, 260), (100, 100.5)):  # el último clic, sobre el primer vértice
        point = tab.viewer.page_to_viewport(0, QPointF(x, y))
        mouse(viewport, "press", point)
        mouse(viewport, "release", point)
    page = tab.document.doc[0]
    annot = page.first_annot
    assert annot is not None and annot.type[0] == pymupdf.PDF_ANNOT_POLYGON and len(annot.vertices) == 3
    tab.set_tool("select")


def test_tables_tool(qapp, window, tmp_path):
    from tests.test_tables import _pdf

    from blackpdf.ui import tools

    path = tmp_path / "presupuesto.pdf"
    path.write_bytes(_pdf())
    window.open_files([str(path)])
    pump(qapp, 0.6)
    tab = window.current_tab()
    dialog = tools.dialog_class("tables")(window, window._context_for(tab), {})
    assert dialog.output.path().endswith("presupuesto_tablas.xlsx")
    dialog.format.set_value("csv")
    assert dialog.output.path().endswith("presupuesto_tablas.csv"), "cambia la extensión con el formato"
    dialog.format.set_value("xlsx")
    dialog.run()
    assert wait_until(qapp, lambda: dialog.pages.currentWidget() is dialog.result_panel, 60)
    assert (tmp_path / "presupuesto_tablas.xlsx").is_file()
    assert dialog.open_button.isVisibleTo(dialog) and "1 tabla" in dialog.result_panel.detail.text()
    dialog.close()


def test_pdf_to_word_tool(qapp, window, tmp_path):
    import docx

    from tests.test_word import _pdf, _scanned

    from blackpdf.ui import tools

    assert "to_word" in [entry[0] for entry in tools.document_menu_entries()]
    path = tmp_path / "informe.pdf"
    path.write_bytes(_pdf())
    window.open_files([str(path)])
    pump(qapp, 0.6)
    tab = window.current_tab()
    dialog = tools.dialog_class("to_word")(window, window._context_for(tab), {})
    assert dialog.output.path().endswith("informe.docx")
    assert not dialog.scan_notice.isVisibleTo(dialog) and not dialog.ocr.isChecked()
    assert not dialog.language_block.isVisibleTo(dialog)
    dialog.ranges.setText("2")
    dialog.run()
    assert wait_until(qapp, lambda: dialog.pages.currentWidget() is dialog.result_panel, 60)
    result = tmp_path / "informe.docx"
    assert [p.text for p in docx.Document(str(result)).paragraphs if p.text] == ["Página apaisada"]
    assert dialog.open_button.isVisibleTo(dialog) and dialog.open_button.text() == "Abrir"
    assert "1 página" in dialog.result_panel.detail.text()
    dialog.close()

    scan = tmp_path / "escaneo.pdf"
    scan.write_bytes(_scanned())
    dialog = tools.dialog_class("to_word")(window, None, {})
    assert dialog.source.set_file(str(scan))
    assert dialog.output.path().endswith("escaneo.docx")
    assert dialog.scan_notice.isVisibleTo(dialog) and dialog.ocr.isChecked(), "con un escaneo propone el OCR"
    assert dialog.language_block.isVisibleTo(dialog) and dialog.language.count() > 0
    dialog.close()


def test_measure_tool_with_scale_snapping_and_calibration(qapp, opened, monkeypatch):
    from blackpdf.core import measure as core_measure
    from blackpdf.ui import measure as ui_measure

    _, tab, _ = opened
    page = tab.document.doc[0]
    tab.document.edit("Línea", lambda d: d[0].draw_line((100, 260), (400, 260)) and None, pages=[0])
    tab.set_tool("measure")
    bar = tab.annotation_bar
    assert bar.measure_button.isVisibleTo(bar.options) and bar.scale_button.text() == "1:1 · mm"
    tab._set_measure_scale(core_measure.Scale.from_ratio(100, "m"))
    assert bar.scale_button.text() == "1:100 · m"
    viewport = tab.viewer.viewport()
    # Cerca de los extremos de la línea dibujada: el cursor se ajusta a ellos.
    for x, y in ((101.5, 261), (398.5, 259)):
        point = tab.viewer.page_to_viewport(0, QPointF(x, y))
        mouse(viewport, "move", point)
        mouse(viewport, "press", point)
        mouse(viewport, "release", point)
    page = tab.document.doc[0]
    annot = page.first_annot
    assert annot is not None and core_measure.is_measurement(annot)
    expected = ui_measure.format_measure(300 * core_measure.PT_MM * 100 / 1000, "m")
    assert core_measure.measurement_label(annot) == expected and expected.endswith(" m")
    assert abs(core_measure.measure("distance", annot.vertices, core_measure.Scale.from_ratio(100, "m")) - 10.583) < 0.01

    # Calibrar: una línea de 300 pt que en realidad mide 6 m.
    monkeypatch.setattr(ui_measure.CalibrateDialog, "exec", lambda self: (self.value.setValue(6.0), 1)[1])
    tab._measure_mode_changed("calibrate")
    for x in (100, 400):
        point = tab.viewer.page_to_viewport(0, QPointF(x, 200))
        mouse(viewport, "move", point)
        mouse(viewport, "press", point)
        mouse(viewport, "release", point)
    scale = tab.document.measure_scale
    assert scale.unit == "m" and abs(scale.length(300) - 6.0) < 1e-6
    assert tab.viewer.tool.mode == "distance" and bar.measure_button.text() == "Distancia"

    # Área: clic en cada vértice y doble clic (aquí, Intro) para terminar.
    tab._measure_mode_changed("area")
    for x, y in ((100, 100), (200, 100), (200, 200), (100, 200)):
        point = tab.viewer.page_to_viewport(0, QPointF(x, y))
        mouse(viewport, "move", point)
        mouse(viewport, "press", point)
        mouse(viewport, "release", point)
    tab.viewer.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier))
    page = tab.document.doc[0]
    labels = [core_measure.measurement_label(a) for a in page.annots() if core_measure.is_measurement(a)]
    assert ui_measure.format_measure(4.0, "m", area=True) in labels, "100 × 100 pt a 2 cm por punto"
    tab.set_tool("select")


def test_attachments_badge_and_initial_panel(qapp, window, tmp_path):
    doc = build_pdf(2)
    doc.embfile_add("medidas.csv", b"a;b", filename="medidas.csv")
    doc.embfile_add("pieza.step", b"ISO-10303-21;", filename="pieza.step")
    path = tmp_path / "con_adjuntos.pdf"
    doc.save(path)  # MuPDF lo marca para abrirse con los adjuntos a la vista (/PageMode)
    window.open_files([str(path)])
    pump(qapp, 0.8)
    tab = window.current_tab()
    assert tab.sidebar_switch.badge("attachments") == "2", "el clip dice cuántos hay"
    assert tab.sidebar_switch.value() == "attachments", "el PDF pide abrirse con sus adjuntos a la vista"
    tab.sidebar_switch.set_value("pages")
    tab.document.edit("Adjuntar", lambda d: d.embfile_add("otro.txt", b"x", filename="otro.txt"))
    assert wait_until(qapp, lambda: tab.sidebar_switch.badge("attachments") == "3", 5), \
        "se actualiza aunque el panel esté cerrado"

    # El clip de la barra de arriba no depende del panel lateral: con él cerrado, sigue a la vista.
    clip = tab.attachments_button
    assert clip.isVisibleTo(tab) and clip.badge() == "3"
    tab.toggle_sidebar()
    pump(qapp, 0.4)
    assert tab.splitter.sizes()[0] < 20 and clip.isVisibleTo(tab)
    clip.click()
    pump(qapp, 0.4)
    assert tab.splitter.sizes()[0] >= 20 and tab.sidebar_switch.value() == "attachments"
    clip.click()
    pump(qapp, 0.4)
    assert tab.splitter.sizes()[0] < 20, "volver a pulsarlo cierra el panel"
    clip.click()
    pump(qapp, 0.4)

    outline = build_pdf(3)
    outline.set_toc([[1, "Introducción", 1], [1, "Anexo", 3]])
    outline.set_pagemode("UseOutlines")
    with_outline = tmp_path / "con_indice.pdf"
    outline.save(with_outline)
    window.open_files([str(with_outline)])
    pump(qapp, 0.8)
    tab = window.current_tab()
    assert tab.sidebar_switch.value() == "outline" and tab.sidebar_switch.badge("attachments") == ""
    assert not tab.attachments_button.isVisibleTo(tab), "sin adjuntos, el clip de arriba no estorba"


def test_clicking_the_active_tool_again_goes_back_to_select(qapp, opened):
    _, tab, _ = opened
    bar = tab.annotation_bar
    bar._buttons["highlight"].click()
    assert tab._tool_name == "highlight" and bar._buttons["highlight"].isChecked()
    bar._buttons["highlight"].click()
    assert tab._tool_name == "select" and bar._buttons["select"].isChecked()
    assert not bar._buttons["highlight"].isChecked()
    tab.toggle_tool("pen")
    tab.toggle_tool("rect")
    assert tab._tool_name == "rect", "cambiar de herramienta sigue siendo un solo clic"
    tab.toggle_tool("rect")
    tab.toggle_tool("select")
    assert tab._tool_name == "select", "pulsar Seleccionar con Seleccionar activo no hace nada raro"


def test_measure_in_3d_viewer(qapp, monkeypatch):
    """Medir como un CAD. Sin OpenGL en las pruebas, lo que hay bajo el ratón se simula."""
    from PySide6.QtGui import QVector3D

    from blackpdf.core.model3d import meshes
    from blackpdf.ui.model3d_window import Model3DWindow
    from tests.test_topology import _cylinder

    scene = meshes.parts_scene([_cylinder(5.0, 10.0, center=(0, 0), name="A"),
                                _cylinder(3.0, 10.0, center=(30, 40), name="B")])
    win = Model3DWindow("piezas.stl")
    win.resize(1200, 760)
    win.show()
    win.set_scene(scene)
    pump(qapp, 0.1)
    under = {}

    def aim(point, part, side=False):
        under["point"], under["part"], under["side"] = point, part, side

    def ray(pos):
        # Se mira desde arriba (eje Z) o de lado (eje X), justo hacia el punto que se simula.
        x, y, z = under["point"]
        if under["side"]:
            return QVector3D(100.0, y, z), QVector3D(-1, 0, 0)
        return QVector3D(x, y, 100.0), QVector3D(0, 0, -1)

    monkeypatch.setattr(win.viewer, "pick_point", lambda pos: QVector3D(*under["point"]))
    monkeypatch.setattr(win.viewer, "pick_part", lambda pos: under.get("part", -1))
    monkeypatch.setattr(win.viewer, "pick_ray", ray)
    monkeypatch.setattr(win.viewer, "snap_tolerance", lambda origin, direction, pixels: (0.1, 0.0))
    monkeypatch.setattr(win.viewer, "projector", lambda: (lambda p: QPointF(p[0] * 10, p[1] * 10)))
    clicked = []
    win.viewer.partClicked.connect(clicked.append)

    win.measure_button.setChecked(True)
    assert win.viewer.measure_tool is win.measure and win.measure_bar.isVisibleTo(win)
    assert "no dice en qué unidades" in win.measure_bar.unit.toolTip(), "un STL no trae unidades"
    assert "no dice en qué unidades" in win.measure_bar.unit_note.text()

    def click(point, part=0, side=False):
        aim(point, part, side)
        win.measure.click(QPointF(0, 0))

    def rim(radius, center=(0.0, 0.0), z=10.0):
        # Entre dos vértices de la malla (cada 7,5°): se pega a la arista, no a una esquina.
        angle = math.radians(3.75)
        return center[0] + radius * math.cos(angle), center[1] + radius * math.sin(angle), z

    # Al pasar por B, sus caras y curvas se analizan en otro hilo: primero es un tramo de la
    # malla y, al terminar, la circunferencia entera, sin mover el ratón.
    aim(rim(3.0, (30.0, 40.0)), 1)
    win.measure.hover_at(QPointF(0, 0))
    assert wait_until(qapp, lambda: win.measure.hover is not None and win.measure.hover.kind == "circle", 10)

    # Un clic en el borde de arriba del cilindro A: es una circunferencia y se ve su diámetro.
    click(rim(5.0))
    first = win.measure.selection[0]
    assert first.kind == "circle"
    rows = dict(win.measure.entity_rows(first))
    assert rows["Diámetro"] == f"Ø {QLocale().toString(10.0, 'f', 2)} mm"
    assert not win.measure.results and "Elige otra" in win.measure_bar.hint.text()
    # El segundo, en el borde de arriba de B: entre centros.
    click(rim(3.0, (30.0, 40.0)), part=1)
    relation = win.measure.relation
    assert relation is not None and abs(relation.center_distance - 50.0) < 1e-6
    rows = dict(win.measure.relation_rows(relation))
    assert rows["Entre centros"] == f"{QLocale().toString(50.0, 'f', 2)} mm"
    assert len(win.measure.results) == 1

    # Caras: la de arriba y la de abajo de A son paralelas: el espesor.
    click((1.0, 1.0, 10.0))
    assert win.measure.selection[0].kind == "plane" and len(win.measure.selection) == 1, "un tercer clic empieza otra"
    click((-1.0, 1.0, 0.0))
    rows = dict(win.measure.relation_rows(win.measure.relation))
    assert rows["Distancia entre caras"] == f"{QLocale().toString(10.0, 'f', 2)} mm"

    # La pared de A, en el medio: cara cilíndrica.
    wall = rim(5.0, z=5.0)
    click(wall, side=True)
    assert win.measure.selection[0].kind == "cylinder"
    assert dict(win.measure.entity_rows(win.measure.selection[0]))["Diámetro"].startswith("Ø ")
    # Lo mismo otra vez la quita.
    click(wall, side=True)
    assert not win.measure.selection

    # Midiendo, un clic no selecciona piezas.
    for kind in ("press", "release"):
        mouse(win.viewer, kind, QPointF(200, 200))
    assert not clicked
    # Esc quita la selección y, con otro Esc, se deja de medir.
    click((1.0, 1.0, 10.0))
    win._escape()
    assert not win.measure.selection and win.measure_button.isChecked()
    win._escape()
    assert not win.measure_button.isChecked() and win.viewer.measure_tool is None
    win.measure.clear()
    assert not win.measure.results

    click((1.0, 1.0, 10.0))
    win.measure._face_buffers(win.measure.selection[0])
    assert win.measure._gl_cache and win.measure.hover is not None
    scene.unit_mm = 25.4
    win.set_scene(scene)
    assert win.measure.unit == "in" and "no dice" not in win.measure_bar.unit.toolTip()
    assert win.measure_bar.unit_note.text() == "La pieza está en pulgadas, según el archivo."
    assert not win.measure._gl_cache and win.measure.hover is None, "lo de la escena anterior no se reutiliza"
    win.measure_bar.unit.setCurrentIndex(win.measure_bar.unit.findData("mm"))
    assert win.measure.length_text(10) == f"{QLocale().toString(254.0, 'f', 2)} mm", "con unidades, se convierte"
    # Un STEP en pulgadas llega en milímetros, pero se mide en pulgadas, como se diseñó.
    scene.unit_mm, scene.file_unit_mm = 1.0, 25.4
    win.set_scene(scene)
    assert win.measure.unit == "in" and win.measure.model_unit_mm == 1.0
    assert win.measure.length_text(25.4) == f"{QLocale().toString(1.0, 'f', 3)} in"
    win.close()
    pump(qapp, 0.05)

def test_number_fields_have_the_same_inner_margin_as_text_fields(qapp):
    """«56 pt» no va pegado al borde: el estilo no llega solo al texto de los campos numéricos."""
    from PySide6.QtWidgets import QDoubleSpinBox, QLineEdit

    from blackpdf.ui import theme

    spin = QDoubleSpinBox()
    spin.show()
    pump(qapp, 0.05)
    editor = spin.findChild(QLineEdit)
    assert editor.textMargins().left() == theme.FIELD_PADDING
    theme.manager().apply("light")
    pump(qapp, 0.05)
    assert editor.textMargins().left() == theme.FIELD_PADDING, "también después de cambiar de tema"
    theme.manager().apply("dark")
    spin.close()


def test_viewer_keyboard_like_other_readers(qapp, opened):
    """← → desplazan a los lados si la página no cabe; Inicio/Fin; Av Pág seguidos; F3."""
    window, tab, _ = opened
    viewer = tab.viewer
    viewer.set_zoom(4.0)
    pump(qapp, 0.2)
    page = viewer.current_page
    bar = viewer.horizontalScrollBar()
    assert bar.maximum() > 0
    before = bar.value()
    tab._arrow(1)
    assert bar.value() > before and viewer.current_page == page, "con zoom, → desplaza en vez de pasar de página"
    viewer.set_fit_mode("width")
    pump(qapp, 0.2)
    tab._arrow(1)
    pump(qapp, 0.4)
    assert viewer.current_page == page + 1, "sin nada a los lados, → pasa de página"
    viewer.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_End, Qt.KeyboardModifier.NoModifier))
    assert viewer.current_page == tab.document.page_count - 1
    viewer.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Home, Qt.KeyboardModifier.NoModifier))
    assert viewer.current_page == 0
    pump(qapp, 0.5)
    vbar = viewer.verticalScrollBar()
    start = vbar.value()
    for _ in range(2):
        viewer.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_PageDown, Qt.KeyboardModifier.NoModifier))
    assert abs(viewer._scroll_target - (start + 2 * vbar.pageStep() * 0.9)) < 2, "dos Av Pág seguidos, dos pantallas"

    tab.find()
    tab.search_bar.edit.setText("texto")
    tab.search_controller.start("texto")
    assert wait_until(qapp, lambda: len(tab.search_controller.hits) >= 2, 10)
    tab.search_controller.next()
    first = tab.search_controller.current
    tab.viewer.setFocus()
    tab._find_step(1)
    assert tab.search_controller.current == first + 1, "F3 pasa al siguiente aunque el foco no esté en la búsqueda"
    tab._find_step(-1)
    assert tab.search_controller.current == first
    tab.search_bar.close_bar()


def test_search_count_is_not_cut(qapp, opened):
    _, tab, _ = opened
    tab.find()
    label = tab.search_bar.count
    label.setText("Sin resultados")
    pump(qapp, 0.05)
    assert label.width() >= label.fontMetrics().horizontalAdvance("Sin resultados"), "antes salía «resultados»"
    tab.search_bar.close_bar()


def test_damaged_pdf_shows_a_warning(qapp, window, tmp_path):
    path = tmp_path / "danado.pdf"
    data = build_pdf(40).tobytes()
    path.write_bytes(data[: len(data) // 2])
    window.open_files([str(path)])
    tab = window.current_tab()
    assert tab is not None and tab.document.repaired
    assert tab.repair_banner.isVisibleTo(tab) and "dañado" in tab.repair_banner.text.text()
    window.close_current_tab()


def test_fit_width_ignores_one_odd_wide_page(qapp, window, tmp_path):
    doc = build_pdf(5)
    doc.new_page(width=2000, height=800)
    path = tmp_path / "mezcla.pdf"
    doc.save(path)
    window.open_files([str(path)])
    tab = window.current_tab()
    pump(qapp, 0.3)
    tab.viewer.set_fit_mode("width")
    pump(qapp, 0.2)
    a4 = tab.viewer.page_rect(0).width()
    assert a4 >= tab.viewer.viewport().width() * 0.8, "las A4 ocupan el ancho; el plano se desplaza a los lados"
    window.close_current_tab()


def test_side_panel_slides_smoothly_and_zoom_follows(qapp, window, tmp_path):
    path = tmp_path / "doc.pdf"
    build_pdf(3).save(path)
    window.resize(1200, 800)
    window.open_files([str(path)])
    tab = window.current_tab()
    pump(qapp, 0.4)
    if tab.splitter.sizes()[0] < 20:
        tab.toggle_sidebar()
        pump(qapp, 0.4)
    tab.viewer.set_fit_mode("width")
    pump(qapp, 0.3)
    start_width, start_zoom = tab.splitter.sizes()[0], tab.viewer.zoom
    widths, zooms = [], []
    tab.toggle_sidebar()
    deadline = time.time() + 0.5
    while time.time() < deadline:
        qapp.processEvents()
        widths.append(tab.splitter.sizes()[0])
        zooms.append(tab.viewer.zoom)
        time.sleep(0.005)
    # Antes se quedaba en su ancho mínimo toda la animación y desaparecía de golpe al final.
    middle = [w for w in widths if 0 < w < start_width]
    assert len(set(middle)) >= 3, widths
    assert widths[-1] == 0
    # El ajuste al ancho acompaña al panel, sin saltar al final.
    assert len({round(z, 3) for z in zooms if start_zoom < z < zooms[-1]}) >= 2, zooms
    assert tab.renderer.fallback_tiles(0, False, 1)[1], "lo ya renderizado sirve mientras llega la escala nueva"

    # Abrir los adjuntos mientras se cierra sigue desde donde iba, sin volver a 0 de golpe.
    tab.toggle_sidebar()
    pump(qapp, 0.4)
    tab.toggle_sidebar()
    pump(qapp, 0.06)
    closing = tab.splitter.sizes()[0]
    tab.show_attachments()
    qapp.processEvents()
    assert tab.splitter.sizes()[0] >= closing - 30
    pump(qapp, 0.5)
    tab.toggle_sidebar()
    pump(qapp, 0.5)

    # Un segundo F4 a mitad de la animación la invierte.
    tab.toggle_sidebar()
    pump(qapp, 0.06)
    tab.toggle_sidebar()
    pump(qapp, 0.5)
    assert tab.splitter.sizes()[0] == 0
    # Ya plegado, cambiar el tamaño de la ventana no lo vuelve a sacar.
    window.resize(1000, 760)
    pump(qapp, 0.3)
    assert tab.splitter.sizes()[0] == 0
    tab.toggle_sidebar()
    pump(qapp, 0.5)
    assert tab.splitter.sizes()[0] >= tab.sidebar.minimumSizeHint().width()
    window.close_current_tab()


def test_annotation_bar_starts_closed_and_opens_centered(qapp, window, tmp_path):
    from blackpdf.ui.settings import settings

    settings().annotation_bar_visible = False
    first = tmp_path / "uno.pdf"
    build_pdf(2).save(first)
    window.open_files([str(first)])
    pump(qapp, 0.3)
    tab = window.current_tab()
    assert tab.annotation_bar.isHidden() and not tab.annotate_button.isChecked()

    # Abierta la última vez: en la pestaña nueva sale centrada, con su botón marcado (antes, pegada a la
    # izquierda hasta cerrarla y abrirla, y con el botón sin marcar).
    settings().annotation_bar_visible = True
    second = tmp_path / "dos.pdf"
    build_pdf(2).save(second)
    window.open_files([str(second)])
    pump(qapp, 0.6)
    tab = window.current_tab()
    bar, area = tab.annotation_bar, tab.area
    assert bar.isVisible() and tab.annotate_button.isChecked()
    assert abs(bar.geometry().center().x() - area.width() / 2) < 20, (bar.geometry(), area.width())
    # Con el panel lateral moviéndose mientras entra, acaba igual de centrada.
    tab.toggle_annotation_bar()
    tab.toggle_annotation_bar()
    tab.toggle_sidebar()
    pump(qapp, 0.6)
    assert abs(bar.geometry().center().x() - area.width() / 2) < 20, (bar.geometry(), area.width())
    settings().annotation_bar_visible = False
    window.close_current_tab()
    window.close_current_tab()


def test_page_numbers_and_watermark_preview_live_on_the_open_document(qapp, window, tmp_path):
    path = tmp_path / "doc.pdf"
    build_pdf(4).save(path)
    window.open_files([str(path)])
    pump(qapp, 0.3)
    tab = window.current_tab()
    doc = tab.document.doc

    # Con un documento abierto, la herramienta abre su panel junto a las páginas, no un diálogo.
    window.launch_tool("page_numbers")
    pump(qapp, 0.5)
    assert tab.live_panel is not None and tab.splitter.sizes()[3] > 300
    form = tab.live_panel.tool.form
    assert form.width() <= tab.live_panel.width(), "el formulario cabe sin recortarse"
    form.format.setCurrentIndex(form.format.findData("number-total"))
    form.skip_first.setChecked(True)
    pump(qapp, 0.4)
    preview = tab.renderer._preview
    assert preview(0) is None, "la portada no se numera"
    assert "2/3" in preview(2)[0].get_text(), "cada página con su número y el total de verdad"
    assert "/" not in doc[2].get_text(), "el documento no cambia hasta aplicar"
    assert tab.renderer._preview_lists, "el visor pinta las páginas desde la vista previa"

    # Algo a medio escribir (formato sin {n}) no deja aplicar y lo explica.
    form.format.setCurrentIndex(form.format.findData("custom"))
    form.custom.setText("Hoja")
    assert not tab.live_panel.apply_button.isEnabled() and tab.live_panel.status.text()
    form.custom.setText("Hoja {n}")
    pump(qapp, 0.3)
    assert "Hoja 1" in tab.renderer._preview(1)[0].get_text()

    tab.live_panel.apply_button.click()
    pump(qapp, 0.5)
    assert tab.live_panel is None and tab.splitter.sizes()[3] == 0
    assert "Hoja 3" in tab.document.doc[3].get_text() and tab.document.is_modified
    assert tab.renderer._preview is None
    tab.undo()
    assert "Hoja" not in tab.document.doc[3].get_text()

    # Marca de agua: Esc la cancela sin tocar nada.
    window.launch_tool("watermark")
    pump(qapp, 0.5)
    assert "CONFIDENCIAL" in tab.renderer._preview(0)[0].get_text()
    tab._escape()
    pump(qapp, 0.5)
    assert tab.live_panel is None and tab.splitter.sizes()[3] == 0
    assert "CONFIDENCIAL" not in tab.document.doc[0].get_text()

    # Entrar en Organizar con el panel abierto lo cierra.
    window.launch_tool("page_numbers")
    pump(qapp, 0.3)
    tab.set_organize_mode(True)
    assert tab.live_panel is None and tab.renderer._preview is None
    tab.set_organize_mode(False)
    tab.document._modified = False
    window.close_current_tab()


def test_live_tool_panel_review_cases(qapp, window, tmp_path):
    """Lo que encontró la revisión del panel en directo."""
    path = tmp_path / "doc.pdf"
    build_pdf(10).save(path)
    window.resize(1280, 860)
    window.open_files([str(path)])
    pump(qapp, 0.3)
    tab = window.current_tab()

    # Deshacer justo al aplicar no deja una vista previa «fantasma» sin panel.
    window.launch_tool("page_numbers")
    pump(qapp, 0.4)
    tab.live_panel.apply_button.click()
    pump(qapp, 0.03)
    tab.undo()
    pump(qapp, 0.8)
    assert tab.live_panel is None and tab.renderer._preview is None

    # Si el rango deja de valer (se borran páginas), «Aplicar» se desactiva y lo explica.
    window.launch_tool("page_numbers")
    pump(qapp, 0.4)
    panel = tab.live_panel
    panel.tool.form.ranges.setText("8-10")
    pump(qapp, 0.2)
    assert panel.apply_button.isEnabled()
    tab.document.edit("borrar", lambda doc: doc.delete_pages(list(range(5, 10))), None)
    pump(qapp, 0.2)
    assert not panel.apply_button.isEnabled() and panel.status.text()

    # De una herramienta a otra, el panel no se cierra y se vuelve a abrir.
    widths = []
    window.launch_tool("watermark")
    deadline = time.time() + 0.4
    while time.time() < deadline:
        qapp.processEvents()
        widths.append(tab.splitter.sizes()[3])
        time.sleep(0.005)
    assert min(widths) > 200, widths
    # Una imagen que no se puede abrir se avisa ya, no al aplicar.
    form = tab.live_panel.tool.form
    form.kind.set_value("image")
    bad = tmp_path / "no_es_imagen.png"
    bad.write_text("hola")
    form.image.set_path(str(bad))
    assert tab.live_panel.status.text() and not tab.live_panel.apply_button.isEnabled()
    tab.cancel_live_tool()
    pump(qapp, 0.5)

    # Con la ventana estrecha, el panel lateral se aparta mientras el panel está abierto, y vuelve.
    window.resize(1000, 760)
    pump(qapp, 0.3)
    if tab._sidebar_open():
        tab.toggle_sidebar()
        pump(qapp, 0.4)
    # Abierto arrastrando el divisor, no con F4: también cuenta como abierto y vuelve al cerrar.
    sizes = tab.splitter.sizes()
    tab.splitter.setSizes([216, sizes[1] - 216, sizes[2], sizes[3]])
    tab.splitter.splitterMoved.emit(216, 1)
    pump(qapp, 0.1)
    assert tab._sidebar_open()
    if not tab._comments_shown:
        tab.set_comments_visible(True)
        pump(qapp, 0.4)
    window.launch_tool("page_numbers")
    pump(qapp, 0.6)
    assert not tab._sidebar_open() and not tab._comments_shown
    assert tab.viewer.viewport().width() >= 400
    from blackpdf.ui.settings import settings
    assert settings().sidebar_visible and settings().comments_visible, "apartarlos no cambia la preferencia"
    tab.cancel_live_tool()
    pump(qapp, 0.6)
    assert tab._sidebar_open() and tab._comments_shown
    tab.set_comments_visible(False)
    pump(qapp, 0.4)

    # Ajustada al ancho, sin barra horizontal de 1 px por redondeo.
    tab.viewer.set_fit_mode("width")
    for width in (1000, 1001, 1003, 1007):
        window.resize(width, 760)
        pump(qapp, 0.2)
        assert tab.viewer.horizontalScrollBar().maximum() == 0, width
    tab.document._modified = False
    window.close_current_tab()


def test_saving_with_the_live_panel_open_asks_first(qapp, window, tmp_path, monkeypatch):
    """Las páginas ya enseñan el cambio: guardar sin preguntar dejaría un archivo distinto de lo que se ve."""
    import blackpdf.ui.document_tab as document_tab
    from PySide6.QtWidgets import QMessageBox

    path = tmp_path / "doc.pdf"
    build_pdf(3).save(path)
    window.open_files([str(path)])
    pump(qapp, 0.3)
    tab = window.current_tab()
    answers = []
    monkeypatch.setattr(document_tab, "confirm_unapplied", lambda parent, tool: answers.pop(0))
    window.launch_tool("page_numbers")
    pump(qapp, 0.4)
    form = tab.live_panel.tool.form
    form.format.setCurrentIndex(form.format.findData("custom"))
    form.custom.setText("Hoja {n}")
    pump(qapp, 0.2)

    answers.append(QMessageBox.StandardButton.Cancel)
    assert not tab.save() and tab.live_panel is not None
    answers.append(QMessageBox.StandardButton.Discard)
    tab.save()
    assert tab.live_panel is not None and "Hoja" not in pymupdf.open(path)[1].get_text()
    answers.append(QMessageBox.StandardButton.Save)
    assert tab.save()
    pump(qapp, 0.4)
    assert tab.live_panel is None and not answers
    assert "Hoja 2" in pymupdf.open(path)[1].get_text() and not tab.document.is_modified
    window.close_current_tab()


def test_header_and_footer_preview_live_on_the_open_document(qapp, window, tmp_path):
    from blackpdf.ui.live_tools import HeaderFooterTool

    path = tmp_path / "Contrato.pdf"
    build_pdf(4).save(path)
    window.open_files([str(path)])
    pump(qapp, 0.3)
    tab = window.current_tab()
    window.launch_tool("header_footer")
    pump(qapp, 0.5)
    panel = tab.live_panel
    assert isinstance(panel.tool, HeaderFooterTool) and tab.splitter.sizes()[3] > 300
    form = panel.tool.form
    assert form.width() <= panel.width(), "el formulario cabe sin recortarse"

    # De entrada ya enseña algo útil: el nombre del archivo, la fecha y «Página n de total».
    text = tab.renderer._preview(1)[0].get_text()
    assert "Contrato" in text and "Página 2 de 4" in text and form._date_text() in text
    assert form.date_block.isVisible()
    assert form.texts["top-left"].text() == "{archivo}", "las variables, en el idioma de la interfaz"
    assert form.options().texts["top-left"] == "{file}"

    # El + mete la variable donde está el cursor, separada del texto.
    edit = form.texts["bottom-right"]
    edit.setText("Hoja")
    form._insert(edit, "{n}")
    assert edit.text() == "Hoja {n}"
    form.texts["top-right"].clear()
    assert not form.date_block.isVisible(), "sin fecha, sin su formato"

    # Solo en las pares: las impares no cambian y cada par lleva su número de verdad.
    form.parity.set_value("even")
    pump(qapp, 0.3)
    assert tab.renderer._preview(0) is None and "Hoja 4" in tab.renderer._preview(3)[0].get_text()
    form.ranges.setText("3")
    assert not panel.apply_button.isEnabled() and "par" in panel.status.text()
    form.ranges.setText("")
    for edit in form.texts.values():
        edit.clear()
    assert not panel.apply_button.isEnabled() and panel.status.text()
    form.texts["top-center"].setText("CONFIDENCIAL")
    pump(qapp, 0.3)
    assert panel.apply_button.isEnabled()

    panel.apply_button.click()
    pump(qapp, 0.5)
    doc = tab.document.doc
    assert tab.live_panel is None and "CONFIDENCIAL" in doc[1].get_text() and "CONFIDENCIAL" not in doc[0].get_text()
    tab.undo()
    assert "CONFIDENCIAL" not in tab.document.doc[1].get_text()
    tab.document._modified = False
    window.close_current_tab()


def test_page_numbers_lead_to_header_and_footer_keeping_the_number(qapp, window, tmp_path):
    from blackpdf.ui.live_tools import HeaderFooterTool

    path = tmp_path / "doc.pdf"
    build_pdf(3).save(path)
    window.open_files([str(path)])
    pump(qapp, 0.3)
    tab = window.current_tab()
    window.launch_tool("page_numbers")
    pump(qapp, 0.5)
    form = tab.live_panel.tool.form
    form.position.set_value("top-right")
    form.format.setCurrentIndex(form.format.findData("number-total"))
    form.skip_first.setChecked(True)
    tab.live_panel.link_button.click()
    widths = []
    deadline = time.time() + 0.4
    while time.time() < deadline:
        qapp.processEvents()
        widths.append(tab.splitter.sizes()[3])
        time.sleep(0.005)
    assert min(widths) > 200, "cambia de herramienta sin cerrar el panel"
    tool = tab.live_panel.tool
    assert isinstance(tool, HeaderFooterTool)
    texts = {key: edit.text() for key, edit in tool.form.texts.items() if edit.text()}
    assert texts == {"top-right": "{n}/{total}"} and tool.form.ranges.text() == "2-3"
    pump(qapp, 0.3)
    assert tab.renderer._preview(0) is None and "1/2" in tab.renderer._preview(1)[0].get_text()
    tab.cancel_live_tool()
    pump(qapp, 0.4)
    window.close_current_tab()


def test_bates_live_on_the_open_document_and_on_several_files(qapp, window, tmp_path, monkeypatch):
    from blackpdf.ui.dialogs.edit import BatesDialog
    from blackpdf.ui.live_tools import BatesTool

    path = tmp_path / "demanda.pdf"
    build_pdf(4).save(path)
    window.open_files([str(path)])
    pump(qapp, 0.3)
    tab = window.current_tab()
    window.launch_tool("bates")
    pump(qapp, 0.5)
    panel = tab.live_panel
    assert isinstance(panel.tool, BatesTool)
    form = panel.tool.form
    form.prefix.setText("EXP-")
    form.start.setValue(41)
    pump(qapp, 0.3)
    assert form.summary.text() == "Del EXP-000041 al EXP-000044"
    assert "EXP-000042" in tab.renderer._preview(1)[0].get_text()
    assert "EXP" not in tab.document.doc[1].get_text()
    panel.apply_button.click()
    pump(qapp, 0.5)
    assert "EXP-000044" in tab.document.doc[3].get_text()
    tab.undo()
    assert "EXP" not in tab.document.doc[3].get_text()

    # «Varios archivos seguidos»: el diálogo, con este documento y los mismos ajustes; el panel se cierra.
    window.launch_tool("bates")
    pump(qapp, 0.5)
    tab.live_panel.tool.form.prefix.setText("ABC")
    opened = []
    monkeypatch.setattr(BatesDialog, "exec", lambda dialog: opened.append(dialog) or 0)
    tab.live_panel.link_button.click()
    pump(qapp, 0.5)
    assert tab.live_panel is None and tab.renderer._preview is None
    (dialog,) = opened
    assert dialog.files.files() == [str(path)] and dialog.fields.prefix.text() == "ABC"
    assert dialog.note.isVisibleTo(dialog) == tab.document.is_modified, "con cambios sin guardar, se avisa"
    dialog.close()
    tab.document._modified = False
    window.close_current_tab()


def test_bates_dialog_continues_the_numbering_from_file_to_file(qapp, tmp_path):
    from blackpdf.ui import tools

    first, second = tmp_path / "demanda.pdf", tmp_path / "pruebas.pdf"
    build_pdf(2).save(first)
    build_pdf(3).save(second)
    dialog = tools.dialog_class("bates")(None, None, {})
    assert not dialog.run_button.isEnabled(), "sin archivos no hay nada que numerar"
    dialog.files.add_files([str(first), str(second)])
    dialog.fields.prefix.setText("EXP-")
    dialog.fields.digits.setValue(4)
    items = [dialog.files.list.item(i).text() for i in range(2)]
    assert "EXP-0001 – EXP-0002" in items[0] and "EXP-0003 – EXP-0005" in items[1], items
    assert dialog.fields.summary.text() == "Del EXP-0001 al EXP-0005"
    assert dialog.output.path() == str(tmp_path)
    # Uno que no se puede abrir se avisa antes de empezar: no quedan numerados solo los de delante.
    broken = tmp_path / "roto.pdf"
    broken.write_bytes(b"no es un PDF")
    dialog.files.add_files([str(broken)])
    assert dialog.fields.summary.text().startswith("Primer código")
    dialog.run()
    assert "roto.pdf" in dialog.status.text() and dialog._task is None
    assert not (tmp_path / "demanda_bates.pdf").exists()
    dialog.files.list.item(2).setSelected(True)
    dialog.files._remove()
    dialog.run()
    assert wait_until(qapp, lambda: dialog.pages.currentWidget() is dialog.result_panel, 60)
    with pymupdf.open(tmp_path / "pruebas_bates.pdf") as doc:
        assert "EXP-0005" in doc[2].get_text()
    assert "EXP" not in pymupdf.open(first)[0].get_text(), "los originales no cambian"
    assert "EXP-0005" in dialog.result_panel.detail.text() and "6" in dialog.result_panel.detail.text()
    dialog.close()


def test_header_footer_dialog_without_an_open_document(qapp, tmp_path):
    from blackpdf.ui import tools

    path = tmp_path / "Informe.pdf"
    build_pdf(3).save(path)
    dialog = tools.dialog_class("header_footer")(None, None, {})
    dialog.source.set_file(str(path))
    form = dialog.fields
    form.parity.set_value("even")
    index, doc = dialog.preview_target()
    assert index == 1 and "Informe" in doc[0].get_text() and "Página 2 de 3" in doc[0].get_text()
    target, args, _ = dialog.job()
    assert target.endswith("add_header_footer") and args[2].file_name == "Informe"
    dialog.close()


def test_save_as_asks_before_replacing_and_refuses_a_file_open_elsewhere(qapp, window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    a, b, report = tmp_path / "a.pdf", tmp_path / "b.pdf", tmp_path / "informe.pdf"
    build_pdf(2).save(a)
    build_pdf(3).save(b)
    build_pdf(7).save(report)
    window.open_files([str(a), str(b)])
    pump(qapp, 0.4)
    tab = next(t for t in window.document_tabs() if t.document.path == str(a))
    chosen, asked, warned = [], [], []
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (chosen.pop(0), ""))
    monkeypatch.setattr(QMessageBox, "warning", lambda *args, **kwargs: warned.append(args[2]))

    # «informe» sin extensión: el diálogo no sabía que «informe.pdf» existe, así que se pregunta.
    monkeypatch.setattr(QMessageBox, "exec", lambda box: asked.append(box.text()) or 0)
    chosen.append(str(tmp_path / "informe"))
    assert not tab.save_as() and asked
    assert pymupdf.open(report).page_count == 7, "cancelado: no se toca"
    monkeypatch.setattr(QMessageBox, "exec", lambda box: next(
        button for button in box.buttons() if button.text() == "Sustituir").click() or 0)
    chosen.append(str(tmp_path / "informe"))
    assert tab.save_as() and pymupdf.open(report).page_count == 2

    # Encima de un archivo abierto en otra pestaña, no.
    chosen.append(str(b))
    assert not tab.save_as() and warned
    assert pymupdf.open(b).page_count == 3
    for document_tab in window.document_tabs():
        document_tab.document._modified = False


def test_settings_survive_odd_values_and_remember_the_output_folder(qapp, tmp_path):
    from blackpdf.ui.settings import settings

    store = settings()
    store._qs.setValue("files/recent", "5")
    store._qs.setValue("annotate/signatures", "3")
    assert store.recent_files() == [] and store.signatures() == []
    pdf = tmp_path / "a.pdf"
    build_pdf(1).save(pdf)
    store.set_reading_position(str(pdf), 0, 1.0, "width")
    positions = store._json("files/positions", {})
    positions[os.path.normcase(str(pdf.resolve()))] = {"page": "dos", "fit": "hola"}
    store._set_json("files/positions", positions)
    assert store.reading_position(str(pdf)) is None
    store.clear_recents()

    # «Guardar como» un archivo nuevo: se recuerda su carpeta, aunque el archivo aún no exista.
    (tmp_path / "destino").mkdir()
    store.last_directory = str(tmp_path / "destino" / "nuevo.pdf")
    assert store.last_directory == str(tmp_path / "destino")


def test_opening_names_the_broken_file_and_accepts_pdfs_without_extension(qapp, window, tmp_path, monkeypatch):
    from blackpdf.ui import main_window

    shown = []
    monkeypatch.setattr(main_window, "show_error", lambda parent, exc, *args: shown.append(exc))
    broken = tmp_path / "roto.pdf"
    broken.write_bytes(b"")
    from blackpdf.ui.settings import settings

    settings().add_recent(broken)
    window.home.refresh_recents()
    assert str(broken) in [card.path for card in window.home.recent_grid.cards]
    window.open_files([str(broken)])
    assert shown and shown[0].params["path"] == str(broken)
    assert str(broken) not in settings().recent_files()
    assert str(broken) not in [card.path for card in window.home.recent_grid.cards], "su tarjeta se quita ya"
    gone = tmp_path / "borrada"  # sin extensión y ya no existe: se dice que no está y sale de recientes
    build_pdf(1).save(gone)
    settings().add_recent(gone)
    gone.unlink()
    window.open_files([str(gone)])
    assert str(gone) not in settings().recent_files() and shown[-1].params["path"] == str(gone)
    bare = tmp_path / "factura"
    build_pdf(2).save(bare)
    window.open_files([str(bare)])
    pump(qapp, 0.3)
    tab = window.current_tab()
    assert tab is not None and tab.document.page_count == 2 and tab.document.path == str(bare)
    window.close_current_tab()


def test_printing_turns_landscape_pages_and_warns_when_it_cannot_start(qapp, window, tmp_path, monkeypatch):
    from PySide6.QtPrintSupport import QPrintDialog, QPrinter
    from PySide6.QtWidgets import QMessageBox

    from blackpdf.ui import printing
    from blackpdf.ui.document import PdfDocument

    from .conftest import dark_bbox

    doc = pymupdf.open()
    doc.new_page(width=595, height=842)
    wide = doc.new_page(width=842, height=595)
    wide.draw_rect(wide.rect, color=(0, 0, 0), fill=(0, 0, 0))
    source = tmp_path / "mixto.pdf"
    doc.save(source)
    document = PdfDocument.open(str(source))
    output = tmp_path / "impreso.pdf"

    class FakeDialog:
        def __init__(self, printer, parent):
            printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
            printer.setOutputFileName(str(output))
            printer.setPageOrientation(printing.QPageLayout.Orientation.Portrait)

        def __getattr__(self, name):
            return lambda *args: QPrintDialog.DialogCode.Accepted

    monkeypatch.setattr(printing, "QPrintDialog", FakeDialog)
    FakeDialog.PrintDialogOption = QPrintDialog.PrintDialogOption
    FakeDialog.DialogCode = QPrintDialog.DialogCode
    assert printing.print_document(window, document)
    printed = pymupdf.open(output)
    x0, y0, x1, y1 = dark_bbox(printed[1])
    assert printed[1].rect.height > printed[1].rect.width and (y1 - y0) > (x1 - x0), "la apaisada, girada en la hoja"

    warned = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args, **kwargs: warned.append(args[2]))
    output = tmp_path / "no-existe" / "impreso.pdf"
    assert not printing.print_document(window, document) and warned


def test_printing_is_vector_with_highlights_as_images_and_without_hidden_layers(qapp, window, tmp_path, monkeypatch):
    from PySide6.QtPrintSupport import QPrintDialog, QPrinter

    from blackpdf.ui import printing
    from blackpdf.ui.document import PdfDocument

    from .conftest import dark_bbox

    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 100), "Texto vectorial", fontsize=24)
    page.insert_text((72, 400), "OCULTO", fontsize=40, oc=doc.add_ocg("Oculta", on=False))
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 100), "Resaltado", fontsize=24)
    page.add_highlight_annot(page.search_for("Resaltado"))
    source = tmp_path / "vectorial.pdf"
    doc.save(source)
    document = PdfDocument.open(str(source))
    output = tmp_path / "impreso.pdf"

    class FakeDialog:
        PrintDialogOption = QPrintDialog.PrintDialogOption
        DialogCode = QPrintDialog.DialogCode

        def __init__(self, printer, parent):
            printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
            printer.setOutputFileName(str(output))

        def __getattr__(self, name):
            return lambda *args: QPrintDialog.DialogCode.Accepted

    monkeypatch.setattr(printing, "QPrintDialog", FakeDialog)
    assert printing.print_document(window, document)
    printed = pymupdf.open(output)
    text, marked = printed[0], printed[1]
    assert not text.get_images() and len(text.get_drawings()) >= len("Textovectorial"), "letras en trazados, no en imagen"
    assert dark_bbox(text)[3] < 200, "la capa oculta no se imprime"
    (patch,) = marked.get_image_info()
    assert pymupdf.Rect(patch["bbox"]).width < 200 and marked.get_drawings(), \
        "el resaltado (fusión «multiplicar») va como imagen solo en su zona; el resto, en trazados"
    pix = marked.get_pixmap(dpi=144, alpha=False)
    yellow, dark = [], 0
    for y in range(0, pix.height, 2):
        for x in range(0, pix.width, 2):
            r, g, b = pix.pixel(x, y)
            if r > 200 and g > 200 and b < 120:
                yellow.append((x, y))
    assert yellow, "se ve el amarillo"
    x0, y0 = min(p[0] for p in yellow), min(p[1] for p in yellow)
    x1, y1 = max(p[0] for p in yellow), max(p[1] for p in yellow)
    dark = sum(1 for y in range(y0, y1) for x in range(x0, x1) if max(pix.pixel(x, y)) < 90)
    assert dark > 50, "el texto se ve a través del resaltado"


def test_vector_printing_looks_like_the_viewer(qapp):
    """Lo que se imprime en vectorial coincide con el render de MuPDF: ingletes, recortes, grupos, texto."""
    from PySide6.QtGui import QImage, QPainter

    from blackpdf.ui import printing

    doc = pymupdf.open()
    page = doc.new_page(width=300, height=300)
    form = doc.get_new_xref()
    doc.update_object(form, "<< /Type /XObject /Subtype /Form /BBox [0 0 300 300] "
                            "/Group << /S /Transparency >> /Resources << >> >>")
    doc.update_stream(form, b"0 g 200 200 60 60 re f 230 230 60 60 re f")  # el solape no se oscurece más
    content = doc.get_new_xref()
    doc.update_object(content, "<<>>")
    doc.update_stream(content, (
        b"q 10 w 10 M 0 g 10 25 m 190 30 l 10 35 l S Q "                        # ángulo agudo: bisel, no punta
        b"q 40 100 80 60 re W n 1 0 0 rg 0 0 300 300 re f Q "                    # recorte rectangular
        b"q BT /F1 36 Tf 7 Tr 130 120 Td (Clip) Tj ET 0 0.5 0 rg 0 0 300 300 re f Q "  # texto que recorta
        b"BT /F1 20 Tf 20 250 Td (Texto) Tj ET q /GSa gs /Fm0 Do Q"))           # texto y grupo transparente
    doc.xref_set_key(page.xref, "Contents", f"{content} 0 R")
    doc.xref_set_key(page.xref, "Resources",
                     "<< /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> "
                     f"/ExtGState << /GSa << /ca 0.5 /CA 0.5 >> >> /XObject << /Fm0 {form} 0 R >> >>")
    page = doc[0]
    ref = page.get_pixmap(dpi=72, alpha=False)
    image = QImage(ref.width, ref.height, QImage.Format.Format_RGB888)
    image.fill(0xFFFFFFFF)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    printing.print_page(painter, page, 72)
    painter.end()
    wrong = 0
    for y in range(ref.height):
        for x in range(ref.width):
            got = image.pixelColor(x, y)
            want = ref.pixel(x, y)
            if abs(got.red() - want[0]) + abs(got.green() - want[1]) + abs(got.blue() - want[2]) > 150:
                wrong += 1
    assert wrong < 0.002 * ref.width * ref.height, f"{wrong} píxeles distintos"


def test_single_instance_receives_many_files_at_once(qapp, monkeypatch, tmp_path):
    """Muchas rutas a la vez llegan en varios trozos: antes se perdían todas."""
    import subprocess

    import blackpdf.ui.single_instance as single_instance

    name = f"BlackPDF-test-{os.getpid()}"
    monkeypatch.setattr(single_instance, "_server_name", lambda: name)
    server = single_instance.SingleInstance()
    server.listen()
    received = []
    server.filesReceived.connect(received.append)
    client = tmp_path / "cliente.py"
    client.write_text(
        "import os, sys\n"
        "os.environ['QT_QPA_PLATFORM'] = 'offscreen'\n"
        "from PySide6.QtCore import QCoreApplication\n"
        "app = QCoreApplication([])\n"
        "import blackpdf.ui.single_instance as si\n"
        f"si._server_name = lambda: {name!r}\n"
        "paths = [f'/home/usuario/Documentos/carpeta con nombre largo/archivo {i:05d}.pdf' for i in range(3000)]\n"
        "sys.exit(0 if si.SingleInstance().send_to_running(paths) else 1)\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    process = subprocess.Popen([sys.executable, str(client)], env=env)
    assert wait_until(qapp, lambda: process.poll() is not None and received, timeout=20)
    server.close()
    # Se libera dentro del bucle de Qt: si lo hiciera el recolector de Python, sus sockets se irían a medias.
    server.deleteLater()
    pump(qapp, 0.2)
    assert process.returncode == 0 and len(received[0]) == 3000


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="permisos de carpeta POSIX")
def test_saving_into_a_read_only_folder_says_it_is_a_permission_problem(qapp, tmp_path):
    from blackpdf.core.document import save_pdf
    from blackpdf.core.errors import WriteError
    from blackpdf.ui.errors import user_message

    folder = tmp_path / "solo-lectura"
    folder.mkdir()
    folder.chmod(0o500)
    try:
        with pytest.raises(WriteError) as caught:
            save_pdf(build_pdf(1), folder / "a.pdf")
    finally:
        folder.chmod(0o700)
    assert "permiso" in user_message(caught.value)[1]
    import pickle

    travelled = pickle.loads(pickle.dumps(caught.value))  # como vuelve del subproceso de una herramienta
    assert travelled.params["path"] and "permiso" in user_message(travelled)[1]


def test_an_image_opened_twice_uses_one_tab_and_saves_beside_itself(qapp, window, tmp_path):
    image = tmp_path / "fotos" / "foto.png"
    image.parent.mkdir()
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 30), False)
    pix.clear_with(200)
    pix.save(image)
    tabs = window.tab_bar.count()
    window.open_files([str(image)])
    pump(qapp, 0.3)
    window.open_files([str(image)])
    pump(qapp, 0.3)
    assert window.tab_bar.count() == tabs + 1
    assert window.current_tab().document.suggested_path == str(tmp_path / "fotos" / "foto.pdf")
    window.current_tab().document._modified = False
    window.close_current_tab()


def test_page_actions_follow_what_is_on_screen(qapp, window, tmp_path):
    path = tmp_path / "doc.pdf"
    build_pdf(6).save(path)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    if not tab._sidebar_open():
        tab.toggle_sidebar()
        pump(qapp, 0.4)
    tab.thumbnails.select_pages([0, 1])
    tab.toggle_sidebar()
    pump(qapp, 0.4)
    tab.viewer.go_to_page(4, smooth=False)
    pump(qapp, 0.2)
    tab.rotate_pages(90)
    assert [page.rotation for page in tab.document.doc] == [0, 0, 0, 0, 90, 0], "gira la que se ve"
    tab.undo()
    tab.toggle_sidebar()
    pump(qapp, 0.4)

    # Soltar una miniatura en su sitio no cambia nada ni deja un paso de deshacer.
    tab.document._modified = False
    tab.move_pages([2], 2)
    tab.move_pages([2], 3)
    assert not tab.document.is_modified and page_labels(tab.document.doc)[2] == "P3"
    window.close_current_tab()


def test_inserting_a_protected_pdf_asks_again_after_a_wrong_password(qapp, opened, tmp_path, monkeypatch):
    import blackpdf.ui.document_tab as document_tab

    _, tab, _ = opened
    locked = tmp_path / "cerrado.pdf"
    build_pdf(2).save(locked, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="buena", owner_pw="dueño")
    answers, asked = ["mala", "buena"], []
    monkeypatch.setattr(document_tab, "ask_password",
                        lambda parent, path, retry=False: asked.append(retry) or answers.pop(0))
    tab.insert_files([str(locked)], 0)
    assert asked == [False, True] and tab.document.page_count == 6


def test_magnifier_opens_and_closes_search(qapp, opened):
    _, tab, _ = opened
    tab.search_button.click()
    pump(qapp, 0.1)
    assert tab.search_bar.isVisible() and tab.search_button.isChecked()
    tab.search_button.click()
    pump(qapp, 0.1)
    assert not tab.search_bar.isVisible() and not tab.search_button.isChecked()
    # Ctrl+F con la barra abierta no la cierra: vuelve al campo.
    tab.find()
    tab.find()
    assert tab.search_bar.isVisible() and tab.search_button.isChecked()
    tab.search_bar.close_bar()
    assert not tab.search_button.isChecked()


def test_fullscreen_keeps_bars_hidden_in_other_tabs(qapp, window, tmp_path):
    paths = []
    for name in ("a.pdf", "b.pdf"):
        build_pdf(2).save(tmp_path / name)
        paths.append(str(tmp_path / name))
    window.open_files(paths)
    window.toggle_fullscreen()
    pump(qapp, 0.2)
    other = window.document_tabs()[0]
    window.tab_bar.setCurrentIndex(window._tabs.index(other))
    pump(qapp, 0.1)
    assert not other.toolbar.isVisible(), "al cambiar de pestaña en pantalla completa no vuelve la barra"
    window.toggle_fullscreen()
    pump(qapp, 0.1)
    for _ in paths:
        window.close_current_tab()

def test_markdown_view_review_fixes(qapp, window, tmp_path, monkeypatch):
    """Lo que encontró la revisión de la vista de Markdown, cada cosa con su caso."""
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QDesktopServices, QImage

    from blackpdf.ui.markdown_view import ZOOM_STEPS, MarkdownTab
    from blackpdf.ui.widgets import Toast

    picture = QImage(1600, 400, QImage.Format.Format_RGB32)
    picture.fill(0x3366AA)
    picture.save(str(tmp_path / "ancha.png"))
    (tmp_path / "instalar.exe").write_bytes(b"MZ")
    (tmp_path / "otro.md").write_text("# Otro\n\n" + "relleno\n\n" * 60 + "## Final\n\nfin\n", encoding="utf-8")
    path = tmp_path / "doc.md"
    path.write_text('<h1 align="center">Título en HTML</h1>\n\n# Con `código`\n\n![ancha](ancha.png)\n\n'
                    "Debajo de la imagen.\n\n---\n\n[programa](instalar.exe) [otro](otro.md#final)\n", encoding="utf-8")
    window.open_files([str(path)])
    tab = window._current_widget()
    assert isinstance(tab, MarkdownTab)
    pump(qapp, 0.2)
    browser, document = tab.browser, tab.browser.document()

    def fragment_sizes():
        found, block = {}, document.begin()
        while block.isValid():
            fragments = block.begin()
            while not fragments.atEnd():
                fragment = fragments.fragment()
                if fragment.isValid() and fragment.text().strip():
                    found[fragment.text().strip()] = fragment.charFormat().font().pixelSize()
                fragments += 1
            block = block.next()
        return found

    # Títulos en HTML y código en un título: siguen el zoom y el código va a la medida del título.
    normal = fragment_sizes()
    assert normal["código"] >= normal["Título en HTML"] * 0.8, "el código, a la medida del título"
    tab._set_zoom(ZOOM_STEPS.index(2.0))
    double = fragment_sizes()
    assert double["Título en HTML"] > normal["Título en HTML"] * 1.5
    tab.zoom_reset()

    # Sin hueco de más bajo la imagen (antes, más de la mitad de su altura).
    cursor = browser.document().find("Debajo de la imagen")
    image_block = cursor.block().previous()
    gap = (document.documentLayout().blockBoundingRect(cursor.block()).top()
           - document.documentLayout().blockBoundingRect(image_block).bottom())
    assert gap < 40, f"hueco bajo la imagen: {gap}"

    # La línea horizontal, con el color de los bordes del tema.
    assert theme_color_in_document(document, "border")

    # Ajustado al ancho, estrechando poco a poco no se sale nada.
    for width in (tab.width() - 10, tab.width() - 25, tab.width() - 37):
        tab.resize(width, tab.height())
        pump(qapp, 0.3)
        assert document.documentLayout().documentSize().width() <= browser.viewport().width() + 1

    # Un enlace a un programa no lo ejecuta; uno a otro .md con su título, sí lo abre y va a él.
    opened, toasts = [], []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url))
    monkeypatch.setattr(Toast, "show_message", classmethod(lambda cls, parent, text, *a, **k: toasts.append(text)))
    tab._follow(QUrl("instalar.exe"))
    assert not opened and toasts and "seguridad" in toasts[0]
    tab._follow(QUrl("otro.md#final"))
    other = window._current_widget()
    assert isinstance(other, MarkdownTab) and Path(other.path).name == "otro.md"
    pump(qapp, 0.3)
    assert other.browser.verticalScrollBar().value() > 0, "va al título del enlace"
    window.close_current_tab()
    window.tab_bar.setCurrentIndex(window._tabs.index(tab))

    # Borrado y vuelto a crear (git checkout): se sigue actualizando.
    path.unlink()
    pump(qapp, 0.4)
    path.write_text("# Vuelto a crear\n", encoding="utf-8")
    assert wait_until(qapp, lambda: "Vuelto a crear" in browser.toPlainText(), 10)

    # Búsqueda: Mayús+Intro va hacia atrás y Esc la cierra aunque el foco esté en el texto.
    path.write_text("uno dos uno tres uno\n", encoding="utf-8")
    assert wait_until(qapp, lambda: "tres" in browser.toPlainText(), 10)
    tab.find()
    tab.find_edit.setText("uno")
    first = browser.textCursor().selectionStart()
    tab.find_next()
    second = browser.textCursor().selectionStart()
    tab.find_next(backwards=True)
    assert second > first and browser.textCursor().selectionStart() == first
    browser.setFocus()
    QApplication.sendEvent(browser, QKeyEvent(QEvent.Type.ShortcutOverride, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier))
    tab._close_find()
    assert not tab.find_edit.isVisible()

    # Con un .md delante, la paleta ofrece sus órdenes, y al reiniciar se vuelve a abrir.
    names = [command.title for command in window._commands()]
    assert "Exportar a PDF" in names and "Buscar en el texto" in names
    assert tab.path in window._open_paths()

    # Demasiado grande: lo dice.
    from blackpdf.core.markdown import MAX_BYTES

    path.write_bytes(b"a" * (MAX_BYTES + 10))
    assert wait_until(qapp, lambda: "demasiado grande" in browser.toPlainText(), 10)
    window.close_current_tab()


def test_markdown_view_second_review(qapp, window, tmp_path):
    """Lo que encontró la segunda revisión de la vista de Markdown."""
    from PySide6.QtGui import QImage
    from PySide6.QtTest import QTest

    from blackpdf.ui.markdown_view import MarkdownTab

    picture = QImage(800, 300, QImage.Format.Format_RGB32)
    picture.fill(0x3366AA)
    picture.save(str(tmp_path / "p.png"))
    path = tmp_path / "doc.md"
    path.write_text("[![insignia](p.png)](https://example.org)\n\nDebajo del enlace.\n\n"
                    '<img src="p.png" width="100"> <img src="p.png" width="300">\n', encoding="utf-8")
    window.open_files([str(path)])
    tab = window._current_widget()
    assert isinstance(tab, MarkdownTab)
    pump(qapp, 0.3)
    browser, document = tab.browser, tab.browser.document()

    # Una imagen con enlace (insignias, capturas) tampoco deja hueco debajo.
    cursor = document.find("Debajo del enlace")
    layout = document.documentLayout()
    gap = layout.blockBoundingRect(cursor.block()).top() - layout.blockBoundingRect(cursor.block().previous()).bottom()
    assert gap < 40, f"hueco bajo la imagen con enlace: {gap}"

    # La misma imagen con dos anchos: cada una con el suyo.
    assert {100, 300} <= set(browser.image_widths.values())

    # Esc con la búsqueda cerrada llega a la ventana y sale de pantalla completa.
    window.toggle_fullscreen()
    pump(qapp, 0.2)
    browser.setFocus()
    QTest.keyClick(browser, Qt.Key.Key_Escape)
    pump(qapp, 0.2)
    assert not window.isFullScreen()
    # Con la búsqueda abierta, Esc la cierra.
    tab.find()
    QTest.keyClick(tab.find_edit, Qt.Key.Key_Escape)
    assert not tab.find_edit.isVisible()

    # Las imágenes que el documento ya no usa no se quedan en memoria.
    assert browser._originals
    path.write_text("# Sin imágenes\n", encoding="utf-8")
    assert wait_until(qapp, lambda: "Sin imágenes" in browser.toPlainText(), 10)
    assert not browser._originals
    window.close_current_tab()


def theme_color_in_document(document, name) -> bool:
    """Alguna celda del documento pintada con ese color del tema (las líneas son tablas de 1 px)."""
    from PySide6.QtGui import QTextCursor

    from blackpdf.ui import theme

    wanted = theme.color(name).name().lower()
    block = document.begin()
    while block.isValid():
        table = QTextCursor(block).currentTable()
        if table is not None:
            for row in range(table.rows()):
                for column in range(table.columns()):
                    if table.cellAt(row, column).format().background().color().name().lower() == wanted:
                        return True
        block = block.next()
    return False


# ---------- arreglos de la auditoría de herramientas ----------
def test_page_labels_dialog_keeps_the_prefix_as_written(qapp):
    from blackpdf.core.page_labels import LabelRule
    from blackpdf.ui.dialogs.page_labels import PageLabelsDialog

    dialog = PageLabelsDialog([LabelRule(0, "D", "Apéndice ", 1)], 2, None)
    assert dialog.rules()[0].prefix == "Apéndice ", "el espacio final separa el prefijo del número"
    assert dialog.preview.text() == "Apéndice 1, Apéndice 2"


# ---------- arreglos de la auditoría de edición ----------
def test_form_dialog_shared_field_flatten_and_no_changes(qapp, window, tmp_path):
    from tests.test_forms import _shared_field_pdf

    from blackpdf.core.comments import add_page_comment, count_comments
    from blackpdf.ui.dialogs.forms import FormFillDialog

    doc = _shared_field_pdf()
    add_page_comment(doc[0], "Revisar", "Ana", (400, 400))
    path = tmp_path / "formulario.pdf"
    doc.save(path)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    dialog = FormFillDialog(tab.document, tab)
    assert len(dialog._editors) == 1, "el campo con un widget en cada página sale una vez"
    dialog._apply()
    assert not tab.document.is_modified, "aplicar sin cambios no marca el documento como modificado"
    dialog = FormFillDialog(tab.document, tab)
    [(_kind, editor)] = dialog._editors.values()
    editor.setText("Beatriz")
    dialog.flatten.setChecked(True)
    dialog._apply()
    doc = tab.document.doc
    assert [doc[i].get_text().strip() for i in range(2)] == ["Beatriz", "Beatriz"]
    assert not list(doc[0].widgets()) and not list(doc[1].widgets())
    assert count_comments(doc) == 1, "aplanar el formulario no aplana los comentarios"


def test_editing_with_search_open_keeps_the_current_result(qapp, window, tmp_path):
    doc = pymupdf.open()
    for number in range(6):
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 100), f"P{number + 1}", fontsize=24)
        if number in (0, 5):
            page.insert_text((72, 140), "palabra clave", fontsize=12)
    path = tmp_path / "busqueda.pdf"
    doc.save(path)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    viewer, search = tab.viewer, tab.search_controller
    tab.find()
    tab.search_bar.edit.setText("clave")
    search.start("clave")
    assert wait_until(qapp, lambda: len(search.hits) == 2 and search.current == 0, 10)
    pump(qapp, 0.6)  # que acabe el desplazamiento hasta el resultado
    viewer.go_to_page(2, smooth=False)
    pump(qapp, 0.3)
    assert viewer.current_page == 2
    scroll = viewer.verticalScrollBar().value()
    tab.set_tool("rect")
    drag(viewer, 2, QPointF(100, 300), QPointF(250, 400))
    pump(qapp, 0.6)
    assert annots(tab, 2) == ["Square"]
    assert search.hits[search.current] == (0, 0), "sigue el mismo resultado"
    assert viewer.current_page == 2 and abs(viewer.verticalScrollBar().value() - scroll) < 2, "el visor no salta"
    tab.undo()
    pump(qapp, 0.6)
    assert search.hits[search.current] == (0, 0) and viewer.current_page == 2
    tab.set_tool("select")
    tab.search_bar.close_bar()


def test_rotating_a_page_clears_its_text_selection(qapp, opened):
    _, tab, _ = opened
    viewer = tab.viewer
    viewer.select_page_text(1)
    tab.thumbnails.select_pages([0])
    tab.rotate_pages(90)
    pump(qapp, 0.2)
    assert viewer.selection()[0] == 1 and viewer.selection()[1], "girar otra página no la toca"
    viewer.select_page_text(0)
    tab.rotate_pages(90, [0])
    pump(qapp, 0.2)
    assert viewer.selection() == (-1, []), "la selección de la página girada ya no vale"
    tab._markup_selection("highlight")
    assert annots(tab, 0) == []


def test_page_comment_box_closes_when_pages_change(qapp, opened):
    _, tab, _ = opened
    tab.show_comments()
    pump(qapp, 0.2)
    panel = tab.comments
    tab.viewer.go_to_page(3, smooth=False)
    pump(qapp, 0.2)
    panel.start_page_comment()
    pump(qapp, 0.05)
    tab.document.edit("Nota", lambda doc: doc[0].add_text_annot((50, 50), "x"), pages=[0])
    pump(qapp, 0.2)
    assert panel._composer is not None, "un cambio en una página no cierra el campo"
    tab.thumbnails.select_pages([2])
    tab.delete_pages()
    pump(qapp, 0.2)
    assert panel._composer is None, "el campo era para la página 4, que ahora es la 3"


def test_signature_and_stamp_clicked_near_the_edge_stay_inside(qapp, opened):
    from blackpdf.core.annotations import list_annotations
    from blackpdf.ui.interaction import SignatureTool

    _, tab, _ = opened
    size = tab.document.page_size(0)
    viewport = tab.viewer.viewport()
    tool = SignatureTool(tab.viewer)
    tool.set_strokes([[(0, 0), (30, 10), (60, 0)], [(0, 20), (60, 20)]])
    tab.viewer.set_tool(tool)
    point = tab.viewer.page_to_viewport(0, QPointF(size.width() - 4, 300))
    mouse(viewport, "move", point)
    mouse(viewport, "press", point)
    mouse(viewport, "release", point)
    tab.set_tool("stamp")
    point = tab.viewer.page_to_viewport(0, QPointF(4, 4))
    mouse(viewport, "move", point)
    mouse(viewport, "press", point)
    mouse(viewport, "release", point)
    page = tab.document.doc[0]
    assert sorted(item.kind for item in list_annotations(page)) == ["Ink", "Stamp"]
    for annot in page.annots():
        if annot.type[1] == "Ink":
            points = [p for stroke in annot.vertices for p in stroke]
            assert all(0 <= x <= size.width() and 0 <= y <= size.height() for x, y in points), points
        else:
            assert page.rect.contains(annot.rect), annot.rect
    tab.set_tool("select")


def test_ctrl_click_to_unselect_a_thumbnail_does_not_move_the_viewer(qapp, opened):
    from PySide6.QtTest import QTest

    _, tab, _ = opened
    view = tab.thumbnails
    tab.viewer.go_to_page(0, smooth=False)
    pump(qapp, 0.2)
    view.select_pages([0, 2])
    pump(qapp, 0.2)
    rect = view.visualRect(tab.thumb_model.index(2, 0))
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, rect.center())
    pump(qapp, 0.5)
    assert view.selected_pages() == [0]
    assert tab.viewer.current_page == 0, "quitar una página de la selección no lleva a ella"


def test_shapes_with_points_in_line_warn(qapp, opened, monkeypatch):
    from blackpdf.ui import interaction

    _, tab, _ = opened
    toasts = []
    monkeypatch.setattr(interaction.Toast, "show_message", classmethod(
        lambda cls, parent, text, *args, **kwargs: toasts.append(text) if kwargs.get("kind") == "warning" else None))
    viewport = tab.viewer.viewport()

    def clicks(*points):
        for x, y in points:
            point = tab.viewer.page_to_viewport(0, QPointF(x, y))
            mouse(viewport, "press", point)
            mouse(viewport, "release", point)

    tab.set_tool("polygon")
    clicks((100, 300), (200, 300), (300, 300))
    tab.viewer.tool.finish()
    assert len(toasts) == 1 and annots(tab) == []
    tab.set_tool("measure")
    tab.viewer.tool.set_mode("area")
    clicks((100, 300), (200, 300), (300, 300))
    tab.viewer.tool.finish()
    assert len(toasts) == 2 and annots(tab) == []
    tab.viewer.tool.set_mode("distance")
    clicks((100, 300), (100, 300))
    assert len(toasts) == 3 and annots(tab) == []
    tab.set_tool("select")


def test_tool_on_the_open_protected_document_keeps_its_password(qapp, tmp_path):
    """El documento abierto llega descifrado a la herramienta; su contraseña viaja aparte para volver a ponerla."""
    from blackpdf.core.security import protect_pdf
    from blackpdf.ui import tools
    from blackpdf.ui.dialogs.base import SourceContext
    from blackpdf.ui.document import PdfDocument

    path = tmp_path / "protegido.pdf"
    protect_pdf(build_pdf(2).tobytes(), path, "clave")
    model = PdfDocument.open(str(path), "clave")
    assert model.is_encrypted and model.password == "clave"
    from types import SimpleNamespace

    from blackpdf.ui.main_window import MainWindow

    context = MainWindow._context_for(None, SimpleNamespace(document=model))  # el mismo que usa la ventana
    assert isinstance(context, SourceContext) and context.password == "clave"
    dialog = tools.dialog_class("rotate")(None, context, {})
    output = tmp_path / "girado.pdf"
    dialog.output.picker.set_path(str(output))
    dialog.run()
    assert wait_until(qapp, lambda: dialog.pages.currentWidget() is dialog.result_panel, 60)
    result = pymupdf.open(output)
    assert result.needs_pass and result.authenticate("clave")
    dialog.close()


def test_signature_error_has_its_own_message(qapp):
    from blackpdf.core.signatures import SignatureError
    from blackpdf.ui.errors import user_message

    title, text = user_message(SignatureError("lo que diga pyHanko"))
    assert title == "No se ha podido firmar" and "firma" in text


def test_restricted_pdf_counts_as_encrypted_for_tools(qapp, tmp_path):
    """Con solo contraseña de propietario MuPDF no pide nada, pero las herramientas deben recibir la copia descifrada."""
    from blackpdf.ui.dialogs.base import SourceContext, SourcePicker
    from blackpdf.ui.document import PdfDocument

    path = tmp_path / "restringido.pdf"
    build_pdf(1).save(path, encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="dueño", user_pw="",
                      permissions=pymupdf.PDF_PERM_PRINT)
    model = PdfDocument.open(str(path))
    assert model.is_encrypted
    context = SourceContext(name=model.display_name, path=model.path, page_count=1, modified=False,
                            encrypted=model.is_encrypted, snapshot=model.snapshot, document=model.doc)
    value = SourcePicker(context).value()
    assert isinstance(value, bytes) and not pymupdf.open("pdf", value).metadata.get("encryption")


def test_file_filters_do_not_offer_webp(qapp):
    from blackpdf.ui.widgets import image_filter, open_any_filter, open_filter

    assert not any("webp" in text for text in (image_filter(), open_filter(), open_any_filter()))


def test_protect_dialog_password_limits_and_useless_restrictions(qapp, tmp_path):
    from blackpdf.core.errors import InvalidOptionError
    from blackpdf.ui import tools
    from blackpdf.ui.errors import user_message

    path = tmp_path / "doc.pdf"
    build_pdf(1).save(path)
    dialog = tools.dialog_class("protect")(None, None, {})
    dialog.source.set_file(str(path))
    assert all(field.edit.maxLength() == 40 for field in (dialog.password, dialog.confirm, dialog.owner))
    title, text = user_message(InvalidOptionError("larga", option="password_length", limit=40))
    assert "40" in text and title == "Contraseña demasiado larga"

    # Al desplegar las restricciones, el diálogo crece en vez de esconderlas tras una barra de desplazamiento.
    dialog.show()
    pump(qapp, 0.1)
    height = dialog.height()
    dialog.restrict.setChecked(True)
    pump(qapp, 0.1)
    assert dialog.height() > height
    # Contraseña de propietario igual a la de apertura: quien abra el PDF puede quitar las restricciones.
    for field in (dialog.password, dialog.confirm, dialog.owner):
        field.edit.setText("clave")
    assert dialog.same_owner.isVisibleTo(dialog)
    dialog.owner.edit.setText("otra")
    assert not dialog.same_owner.isVisibleTo(dialog)
    dialog.owner.edit.setText("clave")
    dialog.restrict.setChecked(False)
    assert not dialog.same_owner.isVisibleTo(dialog), "sin restricciones da igual"
    dialog.close()


def test_unlock_dialog_says_when_there_is_nothing_to_unlock(qapp, tmp_path):
    from blackpdf.ui import tools

    plain = tmp_path / "libre.pdf"
    build_pdf(1).save(plain)
    restricted = tmp_path / "restringido.pdf"
    build_pdf(1).save(restricted, encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="dueño", user_pw="",
                      permissions=pymupdf.PDF_PERM_PRINT)
    dialog = tools.dialog_class("unlock")(None, None, {})
    dialog.source.set_file(str(plain))
    assert not dialog.run_button.isEnabled() and "no tiene contraseña" in dialog.status.text()
    dialog.source.set_file(str(restricted))
    assert dialog.run_button.isEnabled() and not dialog.status.text()
    dialog.close()


def test_output_follows_the_source_after_cancelling_browse(qapp, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog

    from blackpdf.ui import tools

    first, second = tmp_path / "primero.pdf", tmp_path / "segundo.pdf"
    build_pdf(1).save(first)
    build_pdf(1).save(second)
    answer = [""]
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (answer[0], ""))
    dialog = tools.dialog_class("compress")(None, None, {})
    dialog.source.set_file(str(first))
    assert Path(dialog.output.path()).name.startswith("primero")
    dialog.output.picker.button.click()  # Examinar... y cancelar
    dialog.source.set_file(str(second))
    assert Path(dialog.output.path()).name.startswith("segundo"), "cancelar no fija la salida"
    answer[0] = str(tmp_path / "elegido.pdf")
    dialog.output.picker.button.click()
    dialog.source.set_file(str(first))
    assert Path(dialog.output.path()).name == "elegido.pdf", "lo elegido se respeta"
    dialog.close()


def test_typed_output_without_folder_goes_next_to_the_original(qapp, tmp_path):
    from blackpdf.ui import tools

    folder = tmp_path / "origen"
    folder.mkdir()
    source = folder / "informe.pdf"
    build_pdf(2).save(source)
    dialog = tools.dialog_class("compress")(None, None, {})
    dialog.source.set_file(str(source))
    dialog.output.picker.set_path("salida")
    assert dialog.job()[1][1] == str(folder / "salida.pdf"), "no en la carpeta desde la que se lanzó BlackPDF"
    dialog.output.picker.set_path("~/salida.pdf")
    assert dialog.job()[1][1] == str(Path.home() / "salida.pdf")
    dialog.output.picker.set_path("informe")
    assert "distinto" in (dialog.run() or dialog.status.text()), "y tampoco sobrescribe el original así"
    dialog.close()

    dialog = tools.dialog_class("split")(None, None, {})
    dialog.source.set_file(str(source))
    dialog.output.picker.set_path("partes")
    assert dialog.job()[1][-1] == str(folder / "partes")
    dialog.close()


def test_image_errors_have_their_own_messages(qapp):
    from blackpdf.core.errors import ImageReadError, ImageTooLargeError
    from blackpdf.procworker import run_blocking
    from blackpdf.ui.errors import user_message

    assert user_message(ImageReadError(path="/fotos/gato.jpg")) == (
        "No se puede leer la imagen",
        "«gato.jpg» está dañada o no es una imagen en un formato compatible (PNG, JPG, TIFF, BMP, GIF...).")
    title, text = user_message(ImageTooLargeError(page=3, dpi=600))
    assert title == "Página demasiado grande" and "página 3" in text and "600 ppp" in text
    # Los datos del error sobreviven al viaje desde el subproceso.
    with pytest.raises(ImageReadError) as caught:
        run_blocking("blackpdf.core.images:images_to_pdf", [str(Path(__file__))], "/nunca/x.pdf")
    assert caught.value.params["path"] == str(Path(__file__))


def test_crop_dialog_needs_some_margin_in_manual_mode(qapp, tmp_path):
    from blackpdf.ui import tools

    path = tmp_path / "doc.pdf"
    build_pdf(1).save(path)
    dialog = tools.dialog_class("crop")(None, None, {})
    dialog.source.set_file(str(path))
    dialog.mode.set_value("manual")
    for spin in dialog.margins.values():
        spin.setValue(0)
    assert not dialog.run_button.isEnabled() and "mayor que 0" in dialog.status.text()
    dialog.margins["top"].setValue(5)
    assert dialog.run_button.isEnabled() and not dialog.status.text()
    dialog.margins["top"].setValue(0)
    dialog.mode.set_value("auto")
    assert dialog.run_button.isEnabled() and not dialog.status.text(), "en automático no hacen falta"
    dialog.close()


def test_page_numbers_dialog_preview_follows_the_plan(qapp, tmp_path):
    """Sin documento abierto: la vista previa decía «Página 1 de 1» y numeraba la portada."""
    from blackpdf.ui import tools

    path = tmp_path / "doc.pdf"
    build_pdf(3).save(path)
    dialog = tools.dialog_class("page_numbers")(None, None, {})
    dialog.source.set_file(str(path))
    form = dialog.fields
    form.format.setCurrentIndex(form.format.findData("page-of"))
    index, doc = dialog.preview_target()
    assert index == 0 and "Página 1 de 3" in doc[0].get_text()
    form.skip_first.setChecked(True)
    index, doc = dialog.preview_target()
    assert index == 1 and "Página 1 de 2" in doc[0].get_text(), "la portada no se numera: se ve la siguiente"
    form.ranges.setText("3")
    index, doc = dialog.preview_target()
    assert index == 2 and "Página 1 de 1" in doc[0].get_text()
    dialog.close()


# ---------------------------------------------------------------------------
# Modos de vista: dos páginas, libro, vista girada y presentación
# ---------------------------------------------------------------------------
def test_two_pages_book_rotated_view_and_presentation(qapp, window, tmp_path):
    from blackpdf.ui.settings import settings

    path = tmp_path / "doc.pdf"
    build_pdf(5).save(path)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    viewer = tab.viewer
    try:
        tab.set_page_layout("two")
        pump(qapp, 0.2)
        assert viewer._rows == [[0, 1], [2, 3], [4]] and settings().page_layout == "two"
        left, right = viewer._rects[0], viewer._rects[1]
        assert abs(left.top() - right.top()) < 1 and left.right() < right.left(), "lado a lado, unidas en el centro"
        viewer.go_to_page(0, smooth=False)
        viewer.next_page()
        assert viewer.current_page == 2, "se avanza de pliego en pliego"

        tab.set_page_layout("book")
        pump(qapp, 0.2)
        assert viewer._rows == [[0], [1, 2], [3, 4]]
        assert viewer._rects[0].left() > viewer._content.width() / 2, "la portada, sola a la derecha"

        # Girar la vista no toca el archivo, y lo que se dibuja cae en su sitio de la página.
        tab.set_page_layout("single")
        tab.rotate_view(90)
        pump(qapp, 0.3)
        assert viewer.view_rotation == 90
        assert viewer.shown_size(0).width() > viewer.shown_size(0).height()
        viewer.go_to_page(0, smooth=False)
        pump(qapp, 0.1)
        for point in (QPointF(50, 80), QPointF(400, 300)):
            hit = viewer.hit_test(viewer.page_to_viewport(0, point))
            assert hit.page == 0 and (hit.point - point).manhattanLength() < 0.01
        tab.set_tool("rect")
        drag(viewer, 0, QPointF(100, 400), QPointF(220, 480))
        page = tab.document.doc[0]  # la página tiene que seguir viva mientras se lee su anotación
        rect = page.first_annot.rect
        assert abs(rect.x0 - 100) < 4 and abs(rect.y1 - 480) < 4
        tab.undo()
        assert tab.document.doc[0].rotation == 0 and not tab.document.is_modified
        # El cuadro de texto queda donde estaba el editor en pantalla, y se lee derecho con la vista girada.
        tab.set_tool("text")
        click = viewer.page_to_viewport(0, QPointF(300, 200))
        mouse(viewer.viewport(), "press", click)
        mouse(viewer.viewport(), "release", click)
        box_tool = tab._tools["text"]
        box_tool._editor.setPlainText("Hola")
        box_tool.commit()
        page = tab.document.doc[0]
        stored = page.first_annot.rect
        box = viewer.page_rect_to_viewport(0, QRectF(QPointF(stored.x0, stored.y0), QPointF(stored.x1, stored.y1)))
        assert abs(box.left() - click.x()) < 3 and abs(box.top() - click.y()) < 3
        assert page.first_annot.rect.height > page.first_annot.rect.width, "girada 90°: la caja va de lado en la página"
        tab.undo()
        tab.set_tool("select")
        tab.rotate_view(None)
        assert viewer.view_rotation == 0

        # Presentación: una página cada vez; al salir, el visor sigue donde se terminó.
        tab.present()
        pump(qapp, 0.3)
        show = tab._presentation
        assert show.isVisible() and show.page == 0
        show.next()
        show.next()
        show.previous()
        show.close()
        pump(qapp, 0.2)
        assert viewer.current_page == 1
    finally:
        tab.set_page_layout("single")
        tab.document._modified = False
        window.close_current_tab()


def test_text_selection_crosses_pages_and_ctrl_a_takes_the_whole_document(qapp, window, tmp_path):
    path = tmp_path / "doc.pdf"
    build_pdf(4).save(path)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    viewer = tab.viewer
    viewer.set_zoom(0.3)
    viewer.go_to_page(0, smooth=False)
    pump(qapp, 0.2)
    tab.set_tool("select")
    viewport = viewer.viewport()
    start = viewer.page_to_viewport(0, QPointF(75, 95))
    end = viewer.page_to_viewport(1, QPointF(110, 135))
    mouse(viewport, "press", start)
    for step in range(1, 9):
        t = step / 8
        mouse(viewport, "move", QPointF(start.x() + (end.x() - start.x()) * t, start.y() + (end.y() - start.y()) * t))
    mouse(viewport, "release", end)
    text = viewer.selected_text()
    assert text.startswith("P1") and "P2" in text and "P3" not in text, text
    assert list(viewer.selection_pages()) == [0, 1]

    # Resaltar una selección de dos páginas: una marca en cada una, y un solo paso de deshacer.
    tab._markup_selection("highlight")
    assert annots(tab, 0) == ["Highlight"] and annots(tab, 1) == ["Highlight"]
    tab.undo()
    assert annots(tab, 0) == [] and annots(tab, 1) == []

    # Ctrl+A: todo el documento.
    tab._select_all()
    text = viewer.selected_text()
    assert all(f"P{n}" in text for n in range(1, 5))
    assert viewer.copy_selection() and "P4" in QApplication.clipboard().text()
    tab.document._modified = False
    window.close_current_tab()


def test_file_changed_on_disk_reloads_or_warns_and_reading_position_is_exact(qapp, window, tmp_path):
    path = tmp_path / "informe.pdf"
    build_pdf(3).save(path)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()

    # Sin cambios propios: otro programa lo regenera y se recarga solo.
    build_pdf(5).save(path)
    assert wait_until(qapp, lambda: tab.document.page_count == 5, timeout=10), "se recarga al cambiar en el disco"
    assert not tab.document.is_modified and not tab.document.can_undo()

    # Guardar nosotros no cuenta como cambio de fuera.
    tab.rotate_pages(90, [0])
    assert tab.save()
    pump(qapp, 1.2)
    assert tab.disk_banner.isHidden() and tab.document.doc[0].rotation == 90

    # Con cambios sin guardar no se pierde nada: se avisa y se recarga solo si se pide.
    tab.rotate_pages(90, [1])
    build_pdf(2).save(path)
    assert wait_until(qapp, lambda: not tab.disk_banner.isHidden(), timeout=10)
    assert tab.document.page_count == 5 and tab.document.is_modified
    tab.disk_banner.action.click()
    pump(qapp, 0.2)
    assert tab.document.page_count == 2 and not tab.document.is_modified and tab.disk_banner.isHidden()

    # A medio escribir no sustituye al documento: se espera y, si no cambia más y sigue roto, se avisa.
    tab._poll_timer.stop()
    data = path.read_bytes()
    path.write_bytes(data[: len(data) // 2])
    tab._check_disk()
    assert tab.document.page_count == 2 and tab.disk_banner.isHidden(), "quizá aún se está escribiendo"
    tab._check_disk()
    assert tab.document.page_count == 2 and not tab.disk_banner.isHidden(), "no cambia más: se avisa"
    tab._poll_timer.start()

    # Quien lo borra y lo vuelve a crear (algunos editores, sincronizadores): también se ve.
    path.unlink()
    pump(qapp, 1.0)
    build_pdf(7).save(path)
    assert wait_until(qapp, lambda: tab.document.page_count == 7, timeout=10)
    assert tab.disk_banner.isHidden()

    # La posición de lectura vuelve exacta: la página y lo que se había bajado en ella.
    build_pdf(6).save(path)
    assert wait_until(qapp, lambda: tab.document.page_count == 6, timeout=10)
    tab.viewer.set_fit_mode("width")
    tab.viewer.set_position(3, 250.0)
    pump(qapp, 0.1)
    expected = tab.viewer.position()
    window.close_current_tab()
    window.open_files([str(path)])
    pump(qapp, 0.5)
    page, offset = window.current_tab().viewer.position()
    assert page == expected[0] and abs(offset - expected[1]) < 2, (page, offset, expected)
    window.close_current_tab()


# ======================================================================
# Comparar archivos
# ======================================================================
def _versions(tmp_path, pages: int = 8):
    """Dos versiones: en la nueva hay un dibujo en la página 1, una frase añadida en la 2 y una página nueva tras la 4."""
    old_path, new_path = tmp_path / "antes.pdf", tmp_path / "despues.pdf"
    build_pdf(pages).save(old_path)
    new = build_pdf(pages)
    new[0].draw_rect(pymupdf.Rect(300, 400, 500, 600), color=(0.1, 0.3, 0.8), width=3)
    new[1].insert_text((72, 200), "Cláusula nueva sobre la fianza", fontsize=12)
    extra = new.new_page(min(4, pages))
    extra.insert_text((72, 100), "Anexo con las condiciones especiales del contrato", fontsize=14)
    new.save(new_path)
    return old_path, new_path


def _open_comparison(window, old_path, new_path):
    from blackpdf.core.compare import compare_documents
    from blackpdf.ui.compare_view import CompareSession
    from blackpdf.ui.document import PdfDocument

    session = CompareSession(compare_documents(str(old_path), str(new_path)),
                             PdfDocument.open(str(old_path)), PdfDocument.open(str(new_path)))
    return window.open_comparison(session)


def test_compare_files_from_the_open_document_opens_a_tab(qapp, window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QDialog

    from blackpdf.ui.compare_view import CompareTab
    from blackpdf.ui.dialogs.compare import CompareDialog

    old_path, new_path = _versions(tmp_path)
    window.open_files([str(old_path)])
    pump(qapp, 0.3)
    document = window.current_tab()

    def fake_exec(dialog):
        assert dialog.old_source.context is not None, "el documento abierto va como versión anterior"
        assert not dialog.run_button.isEnabled(), "falta la versión nueva"
        assert dialog.new_source.set_file(str(new_path))
        assert dialog.run_button.isEnabled()
        dialog.run()
        assert wait_until(qapp, lambda: dialog.result() == QDialog.DialogCode.Accepted, 60)
        return 1

    monkeypatch.setattr(CompareDialog, "exec", fake_exec)
    window.launch_tool("compare")
    view = window._current_widget()
    assert isinstance(view, CompareTab)
    assert window.tab_bar.tabText(window.tab_bar.currentIndex()) == "antes ↔ despues"
    assert window.windowTitle().startswith("antes ↔ despues")
    pump(qapp, 0.5)
    assert [c.kind for c in view.changes] == ["visual", "added", "page_added"]
    assert view.summary_label.text() == "3 cambios en 3 páginas"
    assert view.current == 0 and view.position_label.text() == "1 de 3", "se abre en el primer cambio"
    assert view.list.currentIndex().row() == 0
    assert document in window.document_tabs(), "el documento sigue abierto en su pestaña"

    view.next_change()
    assert view.current == 1 and view.position_label.text() == "2 de 3" and view.list.currentIndex().row() == 1
    view.previous_change()
    view.previous_change()
    assert view.current == 2, "desde el primero, «anterior» va al último"
    titles = [c.title for c in window._commands()]
    assert "Cambio siguiente" in titles and "Comparar archivos" in titles

    from blackpdf.ui import theme

    session = view.session
    errors = []
    previous = sys.excepthook
    sys.excepthook = lambda *info: errors.append(info)
    try:
        assert window.close_tab(window.tab_bar.currentIndex())
        pump(qapp, 0.1)
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        theme.manager().apply("light")
        pump(qapp, 0.1)
        theme.manager().apply("dark")
        pump(qapp, 0.1)
    finally:
        sys.excepthook = previous
    assert not errors, "la pestaña cerrada ya no sigue al tema"
    assert session.old.doc.is_closed and session.new.doc.is_closed


def test_compare_view_marks_filters_and_clicks(qapp, window, tmp_path):
    old_path, new_path = _versions(tmp_path)
    view = _open_comparison(window, old_path, new_path)
    pump(qapp, 0.6)
    added = next(i for i, c in enumerate(view.changes) if c.kind == "added")
    page_added = next(i for i, c in enumerate(view.changes) if c.kind == "page_added")
    assert view.changes_on("new", 1) == [added] and view.changes_on("old", 1) == [added], "con la marca en la anterior"
    assert view.changes_on("new", 4) == [page_added] and view.changes_on("old", 4) == []

    # Clic sobre lo añadido en la versión nueva: se elige ese cambio.
    view.select(page_added)
    assert wait_until(qapp, lambda: not view._jumping, 5)
    view.new_view.go_to_page(1, smooth=False)
    pump(qapp, 0.2)
    box = view.changes[added].new[0]
    center = view.new_view.page_to_viewport(1, QPointF((box[1] + box[3]) / 2, (box[2] + box[4]) / 2))
    mouse(view.new_view.viewport(), "press", center)
    mouse(view.new_view.viewport(), "release", center)
    assert view.current == added

    # Ocultar un tipo: fuera de la lista, de las páginas y de la navegación.
    view.chips["visual"].setChecked(False)
    assert view.model.rowCount() == 2 and view.changes_on("new", 0) == []
    assert view.count_label.text() == "2 de 3"
    view.select(page_added)
    view.next_change()
    assert view.changes[view.current].kind != "visual"
    for chip in view.chips.values():
        chip.setChecked(False)
    assert view.list_stack.currentWidget() is view.empty and not view.next_button.isEnabled()
    view.set_list_visible(False)
    assert view.list_frame.isHidden() and not view.list_button.isChecked()


def test_compare_view_scrolls_both_versions_together(qapp, window, tmp_path):
    old_path, new_path = _versions(tmp_path, pages=10)
    view = _open_comparison(window, old_path, new_path)
    pump(qapp, 0.6)
    assert wait_until(qapp, lambda: not view._jumping, 5)
    view.set_sync(False)
    view.old_view.set_position(0, 0)
    view.new_view.set_position(0, 0)
    view.set_sync(True)
    view.old_view.set_position(6, 0)
    assert view.new_view.position()[0] == 7, "la página 7 de la anterior es la 8 de la nueva (hay una insertada antes)"
    view.new_view.set_position(2, 0)
    assert view.old_view.position()[0] == 2
    view.set_sync(False)
    view.old_view.set_position(8, 0)
    assert view.new_view.position()[0] == 2, "sin sincronizar, cada una va por su lado"
    view.set_sync(True)
    view._step_zoom(1)
    assert abs(view.old_view.zoom - view.new_view.zoom) < 1e-6, "el zoom también va a la par"


def test_compare_identical_files_says_so(qapp, window, tmp_path):
    path = tmp_path / "igual.pdf"
    build_pdf(3).save(path)
    view = _open_comparison(window, path, path)
    pump(qapp, 0.4)
    assert view.changes == [] and view.summary_label.text() == "Sin cambios"
    assert view.list_stack.currentWidget() is view.empty
    assert view.empty_title.text() == "Las dos versiones son iguales"
    assert not view.next_button.isEnabled() and view.position_label.text() == "Sin cambios"


def test_compare_dialog_from_home_and_swapping_versions(qapp, window, tmp_path, monkeypatch):
    from blackpdf.ui.dialogs.compare import CompareDialog

    old_path, new_path = _versions(tmp_path, pages=2)
    seen = []

    def fake_exec(dialog):
        seen.append(dialog)
        return 0

    monkeypatch.setattr(CompareDialog, "exec", fake_exec)
    window.launch_tool("compare", from_home=True)
    dialog = seen[0]
    assert dialog.old_source.context is None and not dialog.run_button.isEnabled(), "sin documento: las dos por elegir"
    dialog.old_source.set_file(str(old_path))
    dialog.new_source.set_file(str(new_path))
    target, args, kwargs = dialog.job()
    assert target == "blackpdf.core.compare:compare_documents" and args == (str(old_path), str(new_path))
    assert kwargs["visual"] is True
    dialog.swap()
    dialog.what.set_value("text")
    _, args, kwargs = dialog.job()
    assert args == (str(new_path), str(old_path)) and kwargs["visual"] is False
    assert dialog.old_block.layout().itemAt(1).widget() is dialog.old_source, "cada archivo bajo su título"
    dialog.close()


def test_reopen_closed_tab_palette_go_to_page_and_current_chapter(qapp, window, tmp_path):
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QMouseEvent

    path = tmp_path / "libro.pdf"
    doc = build_pdf(6)
    doc.set_toc([[1, "Uno", 1], [1, "Dos", 3], [2, "Dos y medio", 4], [1, "Tres", 6]])
    doc.save(path)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tabs = window.tab_bar.count()

    # Clic con la rueda en la pestaña: se cierra. Ctrl+Mayús+T: vuelve.
    rect = window.tab_bar.tabRect(tabs - 1)
    for kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
        QApplication.sendEvent(window.tab_bar, QMouseEvent(
            kind, QPointF(rect.center()), QPointF(window.tab_bar.mapToGlobal(rect.center())),
            Qt.MouseButton.MiddleButton, Qt.MouseButton.MiddleButton if kind == QEvent.Type.MouseButtonPress
            else Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
    pump(qapp, 0.2)
    assert window.tab_bar.count() == tabs - 1
    window.reopen_closed_tab()
    pump(qapp, 0.4)
    assert window.tab_bar.count() == tabs and window.current_tab().document.path == str(path)
    tab = window.current_tab()

    # La paleta lleva a una página escribiendo su número.
    window.show_palette()
    window.palette_overlay.edit.setText("5")
    item = window.palette_overlay.list.item(0)
    assert "5" in item.text()
    window.palette_overlay._run_item(item)
    pump(qapp, 0.3)
    assert tab.viewer.current_page == 4

    # El índice marca el capítulo en el que se está (el más concreto).
    tab.sidebar_switch.set_value("outline")
    pump(qapp, 0.3)
    tab.viewer.go_to_page(4, smooth=False)
    pump(qapp, 0.2)
    assert tab.outline.tree.currentItem().text(0) == "Dos y medio"
    tab.viewer.go_to_page(5, smooth=False)
    pump(qapp, 0.2)
    assert tab.outline.tree.currentItem().text(0) == "Tres"
    window.close_current_tab()


def test_search_options_results_list_and_ocr_hint(qapp, window, tmp_path):
    path = tmp_path / "casas.pdf"
    doc = pymupdf.open()
    for text in ("Casa grande", "casamiento", "otra casa"):
        doc.new_page().insert_text((72, 100), text, fontsize=14)
    doc.save(path)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    tab.find()
    bar = tab.search_bar
    bar.edit.setText("casa")
    assert wait_until(qapp, lambda: len(tab.search_controller.hits) == 3)
    bar.word_action.setChecked(True)
    assert wait_until(qapp, lambda: len(tab.search_controller.hits) == 2), "«casamiento» ya no cuenta"
    bar.case_action.setChecked(True)
    assert wait_until(qapp, lambda: len(tab.search_controller.hits) == 1), "y «Casa» tampoco"
    assert bar.options_button.isChecked()
    bar.case_action.setChecked(False)
    assert wait_until(qapp, lambda: len(tab.search_controller.hits) == 2)
    height = bar.height()
    bar.list_button.setChecked(True)
    pump(qapp, 0.1)
    assert bar.results.count() == 2 and "Pág. 1" in bar.results.item(0).text() and "Casa grande" in bar.results.item(0).text()
    assert bar.height() > height, "la barra crece con la lista"
    bar.results.itemClicked.emit(bar.results.item(1))
    assert tab.search_controller.current == 1
    bar.close_bar()
    window.close_current_tab()

    # En un escaneo sin texto, se sugiere reconocer el texto.
    scan_path = tmp_path / "escaneo.pdf"
    scan = pymupdf.open()
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 60, 60), False)
    pix.clear_with(200)
    scan.new_page().insert_image(pymupdf.Rect(0, 0, 300, 300), pixmap=pix)
    scan.save(scan_path)
    window.open_files([str(scan_path)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    tab.find()
    tab.search_bar.edit.setText("contrato")
    assert wait_until(qapp, lambda: not tab.search_bar.ocr_hint.isHidden())
    tab.search_bar.close_bar()
    window.close_current_tab()


def test_shapes_share_one_button_with_a_menu(qapp, opened):
    """Rectángulo, elipse, flecha, línea y polígono: un solo botón (la última usada) y la lista en su flechita."""
    from blackpdf.ui.annotation_bar import SHAPES

    _, tab, _ = opened
    tab.set_tool("pen")
    bar = tab.annotation_bar
    assert not any(name in bar._buttons for name, _icon in SHAPES), "sin un botón por forma"
    actions = bar.shapes_menu_button.menu().actions()
    assert [a.text() for a in actions] == ["Rectángulo", "Elipse", "Flecha", "Línea", "Polígono"]
    actions[2].trigger()
    pump(qapp, 0.05)
    assert tab._tool_name == "arrow" and bar._buttons["shapes"].isChecked() and actions[2].isChecked()
    tab.set_tool("pen")
    assert not bar._buttons["shapes"].isChecked()
    bar._buttons["shapes"].click()
    pump(qapp, 0.05)
    assert tab._tool_name == "arrow", "el botón vuelve a la última forma usada"
    drag(tab.viewer, 0, QPointF(300, 400), QPointF(420, 480))
    assert annots(tab) == ["Line"]


def test_tool_options_strip_under_the_bar(qapp, opened):
    """Colores y grosor en una franja bajo la barra de dibujar, solo con las herramientas que los tienen."""
    from blackpdf.ui.interaction import load_style

    _, tab, _ = opened
    tab.set_tool("pen")
    pump(qapp, 0.1)
    bar = tab.annotation_bar
    strip = bar.options
    assert strip.isVisible() and strip.geometry().top() >= bar.geometry().top() + bar.panel_rect().bottom() - 20
    assert abs(strip.geometry().center().x() - bar.geometry().center().x()) <= 2, "centrada bajo la barra"
    swatch = next(s for s in bar.color_row._swatches if s.color.upper() == "#30A46C")
    swatch.click()
    bar.size_slider.slider.setValue(bar.size_slider.slider.maximum())
    assert load_style("pen").color.upper() == "#30A46C" and load_style("pen").width == 16
    assert swatch.selected and not bar.color_row.caption.isVisible()
    tab.set_tool("text")
    pump(qapp, 0.05)
    assert bar.color_row.caption.isVisible() and bar.fill_button.isVisible()
    assert bar.size_slider.value_label.text().endswith("pt")
    tab.set_tool("select")
    assert not strip.isVisible(), "con la selección no hay opciones"
    tab.find()
    pump(qapp, 0.1)
    tab.set_tool("pen")
    tab.area.layout_overlays()
    assert tab.search_bar.geometry().top() >= bar.bottom() - 12, "la búsqueda no tapa la franja"


def test_tool_options_fit_narrow_windows_and_leave_the_first_page_visible(qapp, window, opened):
    from blackpdf.ui.settings import settings

    _, tab, _ = opened
    window.resize(900, 800)
    pump(qapp, 0.3)
    tab.set_comments_visible(True)
    pump(qapp, 0.4)
    tab.viewer.go_to_page(0, smooth=False)
    for tool in ("pen", "text", "measure"):
        tab.set_tool(tool)
        pump(qapp, 0.1)
        strip = tab.annotation_bar.options
        panel = strip.panel_rect().translated(strip.pos())
        area = strip.parentWidget().width()
        assert panel.left() >= 0 and panel.right() <= area, f"{tool}: la franja cabe en {area} px"
        assert tab.viewer.page_rect(0).top() >= panel.bottom() + 4, f"{tool}: no tapa la primera página"
    assert tab.annotation_bar.color_row.compact.isVisible(), "sin sitio, los colores en un botón"
    # Un color propio elegido en otro sitio (el fondo) aparece en la franja.
    settings().custom_colors = ["#123456"]
    tab.set_tool("pen")
    window.resize(1400, 800)
    pump(qapp, 0.3)
    tab.set_tool("text")
    assert any(s.color == "#123456" for s in tab.annotation_bar.color_row._swatches)
    settings().custom_colors = []


# ---------- rellenar formularios en la página ----------
def _form_tab(qapp, window, tmp_path, doc=None, name="formulario.pdf"):
    from tests.test_forms import _form_pdf

    path = tmp_path / name
    (doc or _form_pdf()).save(path)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    return tab, tab.form_filler


def _field(filler, name, index=0, page=0):
    return [f for f in filler.fields(page) if f.name == name][index]


def _on_screen(viewer, field) -> QRectF:
    from blackpdf.ui.form_fill import _rect

    return viewer.page_rect_to_viewport(field.page, _rect(field))


def _click_field(viewer, field, double=False):
    from PySide6.QtTest import QTest

    viewport, pos = viewer.viewport(), _on_screen(viewer, field).center()
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pos.toPoint())
    if double:
        # Lo que manda Qt en un doble clic de verdad (QTest.mouseDClick solo manda el evento de doble clic).
        event = QMouseEvent(QEvent.Type.MouseButtonDblClick, pos, viewport.mapToGlobal(pos.toPoint()).toPointF(),
                            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(viewport, event)
        mouse(viewport, "release", pos)


def _type(widget, text: str) -> None:
    """Teclea `text` (QTest.keyClicks no admite tildes)."""
    for char in text:
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            QApplication.sendEvent(widget, QKeyEvent(kind, 0, Qt.KeyboardModifier.NoModifier, char))


def _key(widget, key, modifiers=Qt.KeyboardModifier.NoModifier) -> None:
    from PySide6.QtTest import QTest

    QTest.keyClick(widget, key, modifiers)


def test_fill_text_fields_on_the_page(qapp, window, tmp_path):
    """Un clic en un campo de texto abre un editor encima, del tamaño del campo; Tab pasa al siguiente y lo
    escrito de una vez se deshace de una vez."""
    tab, filler = _form_tab(qapp, window, tmp_path)
    viewer, document = tab.viewer, tab.document
    assert not tab.form_banner.isHidden(), "aviso al abrir un formulario"
    name = _field(filler, "nombre")
    _click_field(viewer, name)
    editor = filler.editor
    assert editor is not None and editor.hasFocus()
    screen = _on_screen(viewer, name)
    geometry = editor.geometry()
    # Al píxel (el editor cubre el campo entero: a lo sumo un píxel más por cada lado).
    assert abs(geometry.left() - screen.left()) <= 1 and abs(geometry.top() - screen.top()) <= 1
    assert abs(geometry.width() - screen.width()) <= 1.5 and abs(geometry.height() - screen.height()) <= 1.5
    start = document.history.position
    _type(editor, "Lucía")
    assert not document.is_modified, "mientras se escribe, aún no ha cambiado nada"
    _key(editor, Qt.Key.Key_Tab)
    assert filler.editor is not None and filler.editor is not editor and filler._editing.name == "apellido"
    assert _field(filler, "nombre").value == "Lucía" and document.history.position == start + 1, "un único paso"
    _type(filler.editor, "Pérez")
    _key(filler.editor, Qt.Key.Key_Backtab)
    assert filler._editing.name == "nombre" and _field(filler, "apellido").value == "Pérez"
    assert filler.editor.selectedText() == "Lucía", "al llegar con Tab, todo elegido para reescribirlo"
    _type(filler.editor, "Otra")
    _key(filler.editor, Qt.Key.Key_Escape)
    assert filler.editor is None and _field(filler, "nombre").value == "Lucía", "Esc deja lo que había"
    assert document.history.position == start + 2
    tab.undo()
    assert _field(filler, "apellido").value == "" and _field(filler, "nombre").value == "Lucía"
    tab.undo()
    assert _field(filler, "nombre").value == "" and not document.is_modified

    # Varias líneas: Intro hace un salto; Ctrl+Intro termina.
    _click_field(viewer, _field(filler, "notas"))
    _type(filler.editor, "uno")
    _key(filler.editor, Qt.Key.Key_Return)
    _type(filler.editor, "dos")
    assert filler.editor is not None
    _key(filler.editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    assert filler.editor is None and _field(filler, "notas").value.splitlines() == ["uno", "dos"]

    # Guardar con el editor abierto guarda también lo que se está escribiendo.
    _click_field(viewer, _field(filler, "nombre"))
    _type(filler.editor, "Ana")
    assert tab.save()
    assert filler.editor is None
    saved = pymupdf.open(document.path)
    assert "Ana" in saved[0].get_text() and not document.is_modified


def test_fill_checkboxes_radios_and_choices_on_the_page(qapp, window, tmp_path):
    tab, filler = _form_tab(qapp, window, tmp_path)
    viewer, viewport = tab.viewer, tab.viewer.viewport()
    check = _field(filler, "acepto")
    mouse(viewport, "move", _on_screen(viewer, check).center(), Qt.MouseButton.NoButton)
    assert viewport.cursor().shape() == Qt.CursorShape.PointingHandCursor
    mouse(viewport, "move", _on_screen(viewer, _field(filler, "nombre")).center(), Qt.MouseButton.NoButton)
    assert viewport.cursor().shape() == Qt.CursorShape.IBeamCursor
    mouse(viewport, "move", _on_screen(viewer, _field(filler, "apellido")).center(), Qt.MouseButton.NoButton)
    assert viewport.toolTip() == "Tu apellido"

    _click_field(viewer, check)
    assert _field(filler, "acepto").value is True and filler.editor is None
    _key(viewer, Qt.Key.Key_Space)
    assert _field(filler, "acepto").value is False, "Espacio cambia el campo elegido"
    steps = tab.document.history.position
    _click_field(viewer, check, double=True)
    assert _field(filler, "acepto").value is False and tab.document.history.position == steps + 2, \
        "un doble clic la marca y la desmarca"
    assert not viewer.has_selection(), "ni elige la palabra de debajo"

    first, second = (f for f in filler.fields(0) if f.name == "color")
    _click_field(viewer, first)
    assert [f.value for f in filler.fields(0) if f.name == "color"] == [True, False]
    _click_field(viewer, second)
    assert [f.value for f in filler.fields(0) if f.name == "color"] == [False, True], "exclusivos en su grupo"

    _click_field(viewer, _field(filler, "pais"))
    menu = filler.menu
    assert menu is not None and menu.isVisible()
    options = [a for a in menu.actions() if a.isCheckable()]
    assert [a.text() for a in options] == ["España", "México"] and options[0].isChecked()
    assert menu.geometry().top() >= viewport.mapToGlobal(_on_screen(viewer, _field(filler, "pais")).bottomLeft()
                                                         .toPoint()).y() - 1, "justo debajo del campo"
    options[1].trigger()
    menu.close()
    pump(qapp, 0.05)
    assert _field(filler, "pais").value == "México"
    _click_field(viewer, _field(filler, "talla"))
    next(a for a in filler.menu.actions() if a.text() == "L").trigger()
    filler.menu.close()
    assert _field(filler, "talla").value == "L"
    saved = {f.name: f.value for f in __import__("blackpdf.core.forms", fromlist=["x"]).list_fields(tab.document.doc)}
    assert saved["pais"] == "México" and saved["talla"] == "L" and saved["color"] == "Yes (2)"


def test_tab_moves_through_fields_across_pages(qapp, window, tmp_path):
    from tests.test_forms import _add

    doc = pymupdf.open()
    for number in range(3):
        page = doc.new_page()
        if number != 1:
            _add(page, pymupdf.PDF_WIDGET_TYPE_TEXT, f"campo{number}", (72, 600, 300, 620))
            _add(page, pymupdf.PDF_WIDGET_TYPE_CHECKBOX, f"casilla{number}", (72, 640, 86, 654))
    tab, filler = _form_tab(qapp, window, tmp_path, doc)
    viewer = tab.viewer
    _key(viewer, Qt.Key.Key_Tab)
    assert filler._editing is not None and filler._editing.name == "campo0", "Tab sin nada elegido: el primero"
    _key(filler.editor, Qt.Key.Key_Tab)
    assert filler.editor is None and filler.focused.name == "casilla0"
    _key(viewer, Qt.Key.Key_Tab)
    assert filler._editing.name == "campo2", "se salta la página sin campos"
    assert wait_until(qapp, lambda: viewer.current_page == 2, 3), "y la página se ve"
    pump(qapp, 0.3)
    assert QRectF(viewer.viewport().rect()).contains(QRectF(filler.editor.geometry()))
    _key(filler.editor, Qt.Key.Key_Backtab)
    assert filler.focused.name == "casilla0" and filler.editor is None
    _key(viewer, Qt.Key.Key_Escape)
    assert filler.focused is None


@pytest.mark.parametrize("rotation,upright,view,zoom", [(0, False, 90, 1.5), (90, True, 0, 1.0), (90, False, 0, 1.0),
                                                         (90, True, 90, 2.0), (270, True, 180, 0.75),
                                                         (180, False, 270, 1.25)])
def test_field_editor_on_rotated_pages_and_views(qapp, window, tmp_path, rotation, upright, view, zoom):
    """Con la página o la vista giradas, el editor va derecho y centrado en el campo, con el largo del campo en el
    sentido de su texto (al revés si el texto se ve de lado)."""
    from tests.test_forms import _form_pdf

    tab, filler = _form_tab(qapp, window, tmp_path, _form_pdf(rotation, upright))
    viewer = tab.viewer
    viewer.set_view_rotation(view)
    viewer.set_zoom(zoom)
    pump(qapp, 0.1)
    name = _field(filler, "nombre")
    viewer.ensure_visible(0, QRectF(*name.rect[:2], name.rect[2] - name.rect[0], name.rect[3] - name.rect[1]))
    pump(qapp, 0.3)
    _click_field(viewer, name)
    editor = filler.editor
    assert editor is not None
    screen = _on_screen(viewer, name)
    geometry = QRectF(editor.geometry())
    assert abs(geometry.center().x() - screen.center().x()) <= 1 and abs(geometry.center().y() - screen.center().y()) <= 1
    sideways = ((0 if upright else rotation) + view) % 180 == 90
    along, across = (screen.height(), screen.width()) if sideways else (screen.width(), screen.height())
    assert abs(geometry.width() - along) <= 1.5 and abs(geometry.height() - max(across, 14)) <= 1.5
    _type(editor, "Girado")
    _key(editor, Qt.Key.Key_Return)
    assert _field(filler, "nombre").value == "Girado"
    viewer.set_zoom(zoom * 1.5)
    pump(qapp, 0.05)
    _click_field(viewer, _field(filler, "nombre"))
    assert abs(QRectF(filler.editor.geometry()).center().x() - _on_screen(viewer, name).center().x()) <= 1
    _key(filler.editor, Qt.Key.Key_Escape)


def test_forms_keep_text_selection_and_annotation_editing(qapp, window, tmp_path):
    from PySide6.QtTest import QTest
    from tests.test_forms import _form_pdf

    doc = _form_pdf()
    doc[0].insert_text((72, 420), "texto que se puede seleccionar", fontsize=12)
    doc[0].add_rect_annot(pymupdf.Rect(320, 400, 420, 460))
    tab, filler = _form_tab(qapp, window, tmp_path, doc)
    viewer = tab.viewer
    editor = viewer.tool.editor
    QTest.mouseClick(viewer.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     viewer.page_to_viewport(0, QPointF(320, 430)).toPoint())
    assert editor.info is not None and editor.info.kind == "Square", "las anotaciones se siguen eligiendo"
    _click_field(viewer, _field(filler, "nombre"))
    assert editor.info is None and filler.editor is not None, "un clic en un campo suelta la anotación"
    drag(viewer, 0, QPointF(70, 415), QPointF(250, 418))
    assert filler.editor is None
    assert "seleccionar" in viewer.selected_text() or "texto" in viewer.selected_text()
    assert _field(filler, "nombre").value == "", "nada escrito, nada cambiado"


def test_form_highlight_can_be_turned_off(qapp, window, tmp_path):
    from blackpdf.ui.settings import settings

    tab, filler = _form_tab(qapp, window, tmp_path)
    assert settings().form_highlight and tab.form_banner.action.text() == "Quitar el resaltado"
    image_on = tab.viewer.viewport().grab().toImage()
    tab.form_banner.action.click()
    pump(qapp, 0.1)
    try:
        assert not settings().form_highlight and not filler.highlight
        assert tab.form_banner.action.text() == "Resaltar los campos"
        assert tab.viewer.viewport().grab().toImage() != image_on, "sin el tinte"
        titles = [c.title for c in window._commands()]
        assert "Resaltar los campos del formulario" in titles
    finally:
        tab.set_form_highlight(True)
    assert settings().form_highlight


def test_documents_without_forms_show_no_form_notice(qapp, opened):
    _, tab, _ = opened
    assert tab.form_banner.isHidden() and not tab.has_form()
    assert not tab.viewer.tool.filler.wants_key(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier))


def test_form_text_survives_other_actions_and_damaged_fields(qapp, window, tmp_path):
    """Organizar páginas (o cualquier cosa que suelte la herramienta) con un campo a medio escribir lo guarda; un
    campo dañado no impide abrir el documento ni rellenar los demás."""
    from tests.test_forms import _form_pdf

    doc = _form_pdf()
    broken = next(w.xref for w in doc[0].widgets() if w.field_name == "notas")
    doc.xref_set_key(broken, "Parent", f"{broken} 0 R")  # MuPDF: «Cycle in field parents»
    tab, filler = _form_tab(qapp, window, tmp_path, doc)
    viewer = tab.viewer
    assert not tab.form_banner.isHidden() and "notas" not in [f.name for f in filler.fields(0)]
    _click_field(viewer, _field(filler, "nombre"))
    _type(filler.editor, "Sin perder")
    tab.toggle_organize()
    pump(qapp, 0.1)
    assert filler.editor is None and _field(filler, "nombre").value == "Sin perder"
    tab.toggle_organize()
    pump(qapp, 0.2)
    # Tras terminar un campo de texto con Intro, Espacio vuelve a ser para desplazar la página.
    _click_field(viewer, _field(filler, "apellido"))
    _key(filler.editor, Qt.Key.Key_Return)
    assert filler.focused is not None and filler.editor is None
    _key(viewer, Qt.Key.Key_Space)
    assert filler.editor is None


def test_comments_panel_keeps_what_you_are_writing(qapp, opened, monkeypatch):
    """Lo que se escribe en el panel no se pierde al cambiar el documento, y la lista no se rehace sin motivo."""
    from blackpdf.core import comments as core_comments
    from blackpdf.ui import document as ui_document
    from blackpdf.ui.comments import CommentCard

    _, tab, _ = opened
    xref = tab.document.edit("c", lambda doc: core_comments.add_page_comment(doc[0], "<b>URGENTE</b> revisar", "Ana"))
    tab.show_comments()
    pump(qapp, 0.4)
    panel = tab.comments
    card = next(c for c in panel.body.findChildren(CommentCard) if c.comment.xref == xref)
    body = next(lbl for lbl in card.findChildren(QLabel) if "URGENTE" in lbl.text())
    assert body.textFormat() == Qt.TextFormat.PlainText, "lo escrito, tal cual, sin interpretar HTML"
    card._start_reply()
    card._composer.edit.setPlainText("A medio escribir")
    # Dibujar algo: la lista sigue igual y no se rehace.
    tab.set_tool("rect")
    drag(tab.viewer, 0, QPointF(100, 400), QPointF(200, 480))
    pump(qapp, 0.4)
    assert card in panel.body.findChildren(CommentCard) and card._composer.edit.toPlainText() == "A medio escribir"
    # Cambiar los comentarios (otro nuevo): la lista se rehace y la respuesta a medias sigue.
    tab.document.edit("c2", lambda doc: core_comments.add_page_comment(doc[0], "Otro", "Luis"))
    pump(qapp, 0.4)
    card = next(c for c in panel.body.findChildren(CommentCard) if c.comment.xref == xref)
    assert card._composer is not None and card._composer.edit.toPlainText() == "A medio escribir"

    # Dos cambios con la misma clave muy separados en el tiempo: dos pasos de deshacer.
    from types import SimpleNamespace

    times = iter([1000.0, 1000.5, 1100.0])
    monkeypatch.setattr(ui_document, "time", SimpleNamespace(monotonic=lambda: next(times)))
    for color in ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)):
        tab.document.edit("estilo", lambda doc, c=color: None, merge=("estilo", 1))
    steps = 0
    while tab.document.can_undo() and tab.document.history.undo_label() == "estilo":
        tab.undo()
        steps += 1
    assert steps == 2, "los dos primeros, seguidos, se juntan; el tercero, mucho después, no"


@pytest.mark.parametrize("user", ["clave", ""])
def test_saving_an_encrypted_pdf_keeps_both_passwords_and_permissions(qapp, tmp_path, user):
    """Rellenar, deshacer y guardar un PDF protegido: sigue con sus dos contraseñas y sus permisos."""
    from blackpdf.ui.document import PdfDocument

    source = pymupdf.open()
    source.new_page().insert_text((72, 72), "hola")
    path = tmp_path / "protegido.pdf"
    source.save(path, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw=user, owner_pw="duena",
                permissions=pymupdf.PDF_PERM_PRINT)
    doc = PdfDocument.open(str(path), user or None)
    doc.edit("x", lambda d: d[0].insert_text((72, 200), "cambio"), pages=[0])
    doc.edit("y", lambda d: d[0].insert_text((72, 300), "otro"), pages=[0])
    doc.undo()
    out = tmp_path / "guardado.pdf"
    doc.save(str(out))
    saved = pymupdf.open(out)
    if user:
        assert saved.needs_pass and saved.authenticate(user) == 2, "la de usuario sigue siendo solo de usuario"
    assert saved.permissions != -4 or saved.needs_pass, "siguen las restricciones"
    restricted = pymupdf.open(out)
    if restricted.needs_pass:
        restricted.authenticate(user)
    assert not restricted.permissions & pymupdf.PDF_PERM_MODIFY
    owner = pymupdf.open(out)
    assert owner.authenticate("duena") == 4, "la de propietario sigue valiendo"
    assert "cambio" in owner[0].get_text() and "otro" not in owner[0].get_text()


def test_form_dialog_leaves_untouched_lists_alone(qapp, window, tmp_path):
    """Una lista sin nada elegido se queda así al aplicar sin tocarla (antes se le ponía la primera opción)."""
    from blackpdf.ui.dialogs.forms import FormFillDialog

    doc = pymupdf.open()
    page = doc.new_page()
    widget = pymupdf.Widget()
    widget.field_type = pymupdf.PDF_WIDGET_TYPE_LISTBOX
    widget.field_name = "talla"
    widget.choice_values = ["S", "M", "L"]
    widget.rect = pymupdf.Rect(50, 50, 150, 110)
    page.add_widget(widget)
    path = tmp_path / "lista.pdf"
    doc.save(path)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    dialog = FormFillDialog(tab.document, tab)
    assert dialog._values() == {}, "sin tocar nada, nada cambia"
    dialog._apply()
    assert not tab.document.is_modified


def test_text_box_editor_undoes_typing_in_one_step(qapp, opened, monkeypatch):
    """Ctrl+Z en el cuadro de texto deshace lo escrito seguido de una vez (antes hacían falta dos por letra)."""
    from PySide6.QtTest import QTest

    from blackpdf.ui import text_box_editor

    _, tab, _ = opened
    clock = [100.0]
    from types import SimpleNamespace

    monkeypatch.setattr(text_box_editor, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    tab.set_tool("text")
    QTest.mouseClick(tab.viewer.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     tab.viewer.page_to_viewport(0, QPointF(100, 500)).toPoint())
    editor = tab.viewer.tool._editor
    QTest.keyClicks(editor, "abc")
    clock[0] += 5  # una pausa
    QTest.keyClicks(editor, " def")
    QTest.keyClick(editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert editor.toPlainText() == "abc"
    QTest.keyClick(editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert editor.toPlainText() == ""
    QTest.keyClick(editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
    assert editor.toPlainText() == "abc"
    tab.viewer.set_zoom(2.0)
    pump(qapp, 0.1)
    QTest.keyClick(editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
    assert editor.toPlainText() == "abc def", "cambiar el zoom no borra lo que se podía rehacer"
    QTest.keyClick(editor, Qt.Key.Key_Escape)  # sin dejarlo a medias: al cerrar se guardaría y preguntaría


def test_page_menu_acts_on_the_clicked_page_with_the_sidebar_closed(qapp, opened, monkeypatch):
    from types import SimpleNamespace

    from blackpdf.ui import document_tab as document_tab_module
    from blackpdf.ui.viewer import PageHit

    _, tab, _ = opened
    tab.set_sidebar_visible(False)
    pump(qapp, 0.3)

    def run_delete(menu):
        def exec_(*_args):
            # Lo de la página está en su submenú.
            actions = [b for a in menu.actions() for b in ([a] + (a.menu().actions() if a.menu() else []))]
            next(a for a in actions if a.text().startswith("Eliminar página")).trigger()

        return SimpleNamespace(exec=exec_)

    monkeypatch.setattr(document_tab_module, "shortcut_hints", run_delete)
    tab._viewer_menu(QPoint(0, 0), PageHit(2, QPointF(100, 100)))
    assert page_labels(tab.document.doc) == ["P1", "P2", "P4"], "se borra la página pulsada, no la que se ve"
    assert tab._menu_pages is None


def test_page_edits_finish_the_text_box_first(qapp, opened):
    """Con un cuadro de texto a medio escribir, borrar su página no lo lleva a otra."""
    from PySide6.QtTest import QTest

    _, tab, _ = opened
    tab.set_tool("text")
    QTest.mouseClick(tab.viewer.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     tab.viewer.page_to_viewport(0, QPointF(100, 500)).toPoint())
    QTest.keyClicks(tab.viewer.tool._editor, "borrar")
    tab.delete_pages([0])
    pump(qapp, 0.1)
    doc = tab.document.doc
    assert all(not list(doc[i].annots()) for i in range(doc.page_count)), "el cuadro se fue con su página"


def test_lists_keep_their_own_keys(qapp, window, tmp_path):
    """En el índice, ←/→ pliegan y despliegan (no pasan de página), y una letra no cambia de herramienta."""
    from PySide6.QtTest import QTest

    doc = build_pdf(4)
    doc.set_toc([[1, "Cap 1", 1], [2, "1.1", 2], [1, "Cap 2", 3]])
    path = tmp_path / "indice.pdf"
    doc.save(path)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    tab._sidebar_view_changed("outline")
    pump(qapp, 0.2)
    tree = tab.outline.findChild(QTreeView)
    tree.setFocus()
    tree.expandAll()
    tree.setCurrentIndex(tree.model().index(0, 0))
    pump(qapp, 0.1)
    page = tab.viewer.current_page
    QTest.keyClick(tree, Qt.Key.Key_Left)
    pump(qapp, 0.1)
    assert not tree.isExpanded(tree.model().index(0, 0)) and tab.viewer.current_page == page
    QTest.keyClick(tree, Qt.Key.Key_P)
    assert tab._tool_name == "select", "una letra en el índice no elige el lápiz"
    tab.viewer.setFocus()
    pump(qapp, 0.05)
    QTest.keyClick(tab.viewer, Qt.Key.Key_P)
    assert tab._tool_name == "pen", "en el visor, la letra sí cambia de herramienta"
    tab.set_tool("select")


def test_background_tabs_drop_rendering_and_odd_pdfs_can_be_dropped(qapp, opened, tmp_path):
    from PySide6.QtCore import QMimeData, QUrl

    from blackpdf.ui.presentation import PresentationWindow
    from blackpdf.ui.widgets import dropped_paths

    _, tab, _ = opened
    pump(qapp, 0.5)
    assert tab.renderer._tiles, "lo que se ve está dibujado"
    tab.renderer.release()
    assert not tab.renderer._tiles and not tab.renderer._lists

    # Un PDF sin extensión se puede soltar (se reconoce por su cabecera); un texto, no.
    odd = tmp_path / "factura"
    build_pdf(1).save(odd)
    note = tmp_path / "notas.dat"
    note.write_text("hola")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(odd)), QUrl.fromLocalFile(str(note))])
    event = type("Drop", (), {"mimeData": lambda self: mime})()
    assert dropped_paths(event, [".pdf", ".png"]) == [str(odd)]

    # Presentación abierta y el documento cambia (se recarga con menos páginas): sigue en una página que existe.
    show = PresentationWindow(tab.document, start=3)
    tab.delete_pages([2, 3])
    pump(qapp, 0.1)
    assert show.page == tab.document.page_count - 1 and not show._cache
    show.close()
    show.deleteLater()


def test_empty_text_box_fits_its_hint(qapp, opened):
    """Recién puesto, el cuadro mide lo que «Escribe aquí»: el aviso no se sale del recuadro."""
    from PySide6.QtGui import QFontMetricsF
    from PySide6.QtTest import QTest

    _, tab, _ = opened
    tab.set_tool("text")
    QTest.mouseClick(tab.viewer.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     tab.viewer.page_to_viewport(0, QPointF(100, 300)).toPoint())
    editor = tab.viewer.tool._editor
    pump(qapp, 0.05)
    hint = QFontMetricsF(editor._font).horizontalAdvance(editor.placeholder)
    margin = editor.document().rootFrame().frameFormat().leftMargin()
    assert margin + hint <= editor._box_px.right() + 1, "el aviso cabe dentro del cuadro"
    QTest.keyClick(editor, Qt.Key.Key_Escape)


def test_search_bar_stays_top_right_beside_the_drawing_bar(qapp, window, opened):
    _, tab, _ = opened
    window.resize(1400, 800)
    tab.set_comments_visible(False)
    pump(qapp, 0.4)
    tab.set_tool("text")
    tab.find()
    pump(qapp, 0.3)
    search, bar, strip = tab.search_bar.geometry(), tab.annotation_bar.geometry(), tab.annotation_bar.options.geometry()
    assert search.top() == bar.top(), "a la misma altura que la barra de dibujo, no debajo"
    assert bar.right() < search.left() and strip.right() < search.left(), "sin taparse"
    tab.search_bar.close_bar()
    pump(qapp, 0.2)
    centered = tab.annotation_bar.geometry()
    area = tab.area.width()
    assert abs(centered.center().x() - area / 2) < 20, "al cerrar la búsqueda, la barra vuelve al centro"
    tab.set_tool("select")


def test_menus_and_list_popups_have_round_corners(qapp, opened):
    """Los menús (Herramientas, Más opciones...) y las listas desplegables: fondo transparente fuera del redondeo."""
    from PySide6.QtWidgets import QComboBox

    _, tab, _ = opened
    menu = tab.tools_menu
    menu.popup(tab.tools_button.mapToGlobal(QPoint(0, tab.tools_button.height())))
    pump(qapp, 0.2)
    corner = menu.grab().toImage().pixelColor(0, 0)
    menu.hide()
    assert menu.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground) and corner.alpha() == 0
    combo = next(c for c in tab.findChildren(QComboBox) if c.isVisible())
    combo.showPopup()
    pump(qapp, 0.2)
    container = combo.view().window()
    assert container.grab().toImage().pixelColor(0, 0).alpha() == 0
    combo.hidePopup()


def _commit_tree_editor(tree, text: str) -> None:
    """Escribe en el editor abierto de un árbol y lo confirma, como al pulsar Intro."""
    from PySide6.QtWidgets import QAbstractItemDelegate, QLineEdit

    # El editor anterior, ya cerrado, tarda un momento en destruirse: vale el que se ve.
    editors = [e for e in tree.viewport().findChildren(QLineEdit) if e.isVisible()]
    assert editors, "el nombre debe estar editándose"
    editor = editors[-1]
    editor.setText(text)
    tree.commitData(editor)
    tree.closeEditor(editor, QAbstractItemDelegate.EndEditHint.NoHint)


def test_bookmarks_are_added_renamed_moved_and_removed(qapp, opened, tmp_path):
    """Marcadores propios: Ctrl+B guarda el sitio que se ve, y el índice se edita y se deshace."""
    window, tab, _ = opened
    tree = tab.outline.tree
    tab.viewer.go_to_page(2, smooth=False)
    pump(qapp, 0.2)
    tab.add_bookmark()
    pump(qapp, 0.5)
    assert tab.sidebar_switch.value() == "outline", "se abre el índice para ponerle nombre"
    assert tree.topLevelItemCount() == 1 and tree.topLevelItem(0).text(0) == "Página 3"
    assert tree.state() == tree.State.EditingState
    _commit_tree_editor(tree, "  Lo importante ")
    pump(qapp, 0.2)
    assert [e[1] for e in tab.document.doc.get_toc()] == ["Lo importante"] and tab.document.is_modified

    # Otro, de una página anterior: queda delante, en orden de lectura.
    tab.viewer.go_to_page(0, smooth=False)
    pump(qapp, 0.2)
    tab.add_bookmark()
    pump(qapp, 0.3)
    _commit_tree_editor(tree, "Portada")
    pump(qapp, 0.2)
    assert [(e[1], e[2]) for e in tab.document.doc.get_toc()] == [("Portada", 1), ("Lo importante", 3)]

    # Un nombre vacío no vale: se queda el que tenía.
    tab.outline.rename(tree.topLevelItem(0))
    pump(qapp, 0.1)
    _commit_tree_editor(tree, "   ")
    assert tree.topLevelItem(0).text(0) == "Portada"

    # Arrastrar uno dentro de otro (lo que deja el árbol tras soltar).
    moved = tree.takeTopLevelItem(1)
    tree.topLevelItem(0).addChild(moved)
    tree.arranged.emit()
    pump(qapp, 0.2)
    assert [(e[0], e[1]) for e in tab.document.doc.get_toc()] == [(1, "Portada"), (2, "Lo importante")]
    assert tree.topLevelItem(0).isExpanded() and tree.topLevelItem(0).child(0).text(0) == "Lo importante"

    # Un clic lleva al sitio guardado.
    tab.viewer.go_to_page(3, smooth=False)
    pump(qapp, 0.2)
    tree.itemClicked.emit(tree.topLevelItem(0).child(0), 0)
    assert wait_until(qapp, lambda: tab.viewer.current_page == 2, 5)

    # Que lleve a otro sitio, y quitarlo con Supr (se va con lo que cuelga de él).
    tab.viewer.go_to_page(3, smooth=False)
    pump(qapp, 0.2)
    tab.outline.retargetRequested.emit(tree.topLevelItem(0).child(0))
    pump(qapp, 0.2)
    assert tab.document.doc.get_toc()[1][2] == 4
    tree.setCurrentItem(tree.topLevelItem(0))
    QApplication.sendEvent(tree, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Delete, Qt.KeyboardModifier.NoModifier))
    pump(qapp, 0.2)
    assert tab.document.doc.get_toc() == [] and tab.outline.empty.isVisible()

    # Todo se deshace, y al guardar los marcadores van en el PDF.
    tab.document.undo()
    pump(qapp, 0.3)
    assert [e[1] for e in tab.document.doc.get_toc()] == ["Portada", "Lo importante"]
    assert tree.topLevelItemCount() == 1 and tree.topLevelItem(0).childCount() == 1
    target = tmp_path / "con_marcadores.pdf"
    tab.document.save(str(target))
    with pymupdf.open(target) as saved:
        assert [(e[0], e[1], e[2]) for e in saved.get_toc()] == [(1, "Portada", 1), (2, "Lo importante", 4)]


def test_bookmark_takes_the_selected_text_as_its_name(qapp, opened):
    _, tab, _ = opened
    tab.viewer.select_page_text(1)
    pump(qapp, 0.2)
    tab.add_bookmark()
    pump(qapp, 0.4)
    tree = tab.outline.tree
    assert tree.topLevelItem(0).text(0).startswith("P2 texto de ejemplo")
    _commit_tree_editor(tree, tree.topLevelItem(0).text(0))
    entry = tab.document.doc.get_toc(simple=False)[0]
    assert entry[2] == 2 and 60 < entry[3]["to"].y < 100, "apunta a donde empieza el texto elegido, no al borde"


def test_links_and_bookmarks_land_on_the_exact_spot(qapp, window, tmp_path):
    """Un enlace o un marcador que lleva a mitad de página deja ese sitio arriba, no el principio de la página."""
    doc = build_pdf(5)
    doc[0].insert_link({"kind": pymupdf.LINK_GOTO, "from": pymupdf.Rect(60, 80, 300, 150), "page": 2,
                        "to": pymupdf.Point(0, 500)})
    doc.set_toc([[1, "A media página", 4, {"kind": pymupdf.LINK_GOTO, "to": pymupdf.Point(0, 420)}]])
    path = tmp_path / "enlaces.pdf"
    doc.save(path)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    viewer = tab.viewer
    link = viewer.links(0)[0]
    assert (link.page, round(link.top)) == (2, 500)
    viewer.follow_link(link)
    assert wait_until(qapp, lambda: viewer.position()[0] == 2 and abs(viewer.position()[1] - 500) < 40, 5), \
        viewer.position()
    assert viewer.position()[1] < 500, "con un poco de aire por encima"
    assert viewer.go_back()
    tab.sidebar_switch.set_value("outline")
    pump(qapp, 0.3)
    tab.outline.tree.itemClicked.emit(tab.outline.tree.topLevelItem(0), 0)
    assert wait_until(qapp, lambda: viewer.position()[0] == 3 and abs(viewer.position()[1] - 420) < 40, 5), \
        viewer.position()


def test_bookmark_editing_keeps_names_and_folding(qapp, window, tmp_path):
    """Lo que encontró la revisión: otro Ctrl+B mientras se escribe un nombre no lo pierde, y arrastrar un
    marcador no despliega las ramas que estaban plegadas."""
    doc = build_pdf(6)
    doc.set_toc([[1, "Uno", 1], [2, "Uno.a", 2], [1, "Dos", 3], [2, "Dos.a", 4], [1, "Tres", 5]])
    path = tmp_path / "indice.pdf"
    doc.save(path)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    tab.show_outline()
    pump(qapp, 0.4)
    tree = tab.outline.tree
    tree.expandAll()
    tree.collapseItem(tree.topLevelItem(1))  # «Dos», plegado a mano

    # Arrastrar «Tres» al principio: «Dos» sigue plegado y «Uno», desplegado.
    moved = tree.takeTopLevelItem(2)
    tree.insertTopLevelItem(0, moved)
    tree.arranged.emit()
    pump(qapp, 0.2)
    assert [tree.topLevelItem(i).text(0) for i in range(3)] == ["Tres", "Uno", "Dos"]
    assert tree.topLevelItem(1).isExpanded() and not tree.topLevelItem(2).isExpanded()

    # Renombrar una rama plegada no la despliega (se recuerda por su objeto, no por su nombre).
    tab.outline.rename(tree.topLevelItem(2))
    pump(qapp, 0.1)
    _commit_tree_editor(tree, "Segundo")
    pump(qapp, 0.2)
    assert tree.topLevelItem(2).text(0) == "Segundo" and not tree.topLevelItem(2).isExpanded()

    # Ctrl+B dos veces seguidas: el nombre que se estaba escribiendo se queda.
    from PySide6.QtWidgets import QLineEdit

    tab.viewer.go_to_page(5, smooth=False)
    pump(qapp, 0.2)
    tab.add_bookmark()
    pump(qapp, 0.3)
    editor = [e for e in tree.viewport().findChildren(QLineEdit) if e.isVisible()][-1]
    editor.setText("Mi sitio")
    tab.add_bookmark()
    pump(qapp, 0.3)
    titles = [entry[1] for entry in tab.document.doc.get_toc()]
    assert "Mi sitio" in titles and titles.count("Página 6") == 1, titles
    _commit_tree_editor(tree, "Otro sitio")
    assert [entry[1] for entry in tab.document.doc.get_toc()].count("Otro sitio") == 1

    # Con texto seleccionado en varias páginas, el marcador es de donde empieza la selección.
    tab.viewer.go_to_page(5, smooth=False)
    tab.viewer.set_selection_range((1, 0), (2, 1))
    pump(qapp, 0.2)
    tab.add_bookmark()
    pump(qapp, 0.3)
    _commit_tree_editor(tree, tree.currentItem().text(0))
    entry = next(e for e in tab.document.doc.get_toc() if e[1].startswith("P2"))
    assert entry[2] == 2, "apunta a la página donde empieza lo seleccionado, no a la que se ve"


class ScriptedAssistant:
    """Un asistente de mentira: responde lo que se le prepara, sin red."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.users: list[str] = []
        self.results: list[list] = []

    def add_user(self, text):
        self.users.append(text)

    def step(self, on_text, cancelled):
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply(cancelled)
        if reply.text:
            for piece in reply.text.split(" "):
                on_text(piece + " ")
        return reply

    def add_results(self, outcomes):
        self.results.append(outcomes)

    def reset(self):
        self.users.clear()
        self.results.clear()


def _assistant_texts(panel) -> list[str]:
    texts = []
    for index in range(panel.messages.count()):
        widget = panel.messages.itemAt(index).widget()
        if widget is None or widget is panel.empty or widget.isHidden():
            continue
        texts += [l.text() for l in ([widget] if isinstance(widget, QLabel) else widget.findChildren(QLabel))]
    return texts


def test_assistant_is_set_up_by_the_user_and_keys_stay_private(qapp, opened):
    """Cada uno conecta su asistente: el servicio, el modelo y la clave (que va a un archivo solo suyo)."""
    from blackpdf.ui.settings import settings

    _, tab, _ = opened
    prefs = settings()
    try:
        assert not tab.assistant.configured()
        tab.show_assistant()
        pump(qapp, 0.5)
        assert tab.assistant_button.isChecked() and not tab.comments_button.isChecked()
        assert tab.right_stack.currentWidget() is tab.assistant and tab.splitter.sizes()[2] > 200
        setup = tab.assistant.setup
        assert setup.isVisible() and setup.claude_box.isVisible() and not setup.other_box.isVisible()
        assert not setup.cancel_button.isVisible(), "sin configurar no hay a dónde volver"

        # Otro servicio: sin modelo no se guarda, y se dice por qué.
        setup.provider.set_value("compatible")
        setup._provider_changed("compatible")
        setup.url.setText("localhost:11434/v1")
        setup.save_button.click()
        assert setup.error.isVisible() and "http" in setup.error.text() and not tab.assistant.configured()
        setup.url.setText("http://localhost:11434/v1")
        setup.other_model.setText("llama3.2-vision")
        setup.other_key.setText("  clave-secreta ")
        setup.save_button.click()
        pump(qapp, 0.1)
        assert prefs.assistant_provider == "compatible" and prefs.assistant_url == "http://localhost:11434/v1"
        assert prefs.assistant_model("compatible") == "llama3.2-vision" and prefs.assistant_key("compatible") == "clave-secreta"
        keys = prefs._keys_path()
        assert keys.exists() and "clave-secreta" not in Path(prefs._qs.fileName()).read_text(encoding="utf-8")
        if os.name == "posix":
            assert keys.stat().st_mode & 0o077 == 0, "solo el usuario puede leer las claves"
        assert tab.assistant.chat.isVisible() and tab.assistant.model_label.text() == "llama3.2-vision"

        # El botón de comentarios cambia el panel a los comentarios sin cerrarlo, y vuelta.
        tab.toggle_comments()
        pump(qapp, 0.4)
        assert tab.right_stack.currentWidget() is tab.comments and tab.comments_button.isChecked()
        assert not tab.assistant_button.isChecked() and tab.splitter.sizes()[2] > 200 and prefs.comments_visible
        tab.toggle_assistant()
        pump(qapp, 0.4)
        assert tab.right_stack.currentWidget() is tab.assistant and not prefs.comments_visible
        tab.toggle_assistant()
        pump(qapp, 0.5)
        assert tab.splitter.sizes()[2] == 0 and not tab.assistant_button.isChecked()

        # Claude: la clave puede quedar vacía (se usa la del sistema); quitarla borra el archivo si no hay otra.
        tab.show_assistant()
        tab.assistant.show_setup()
        pump(qapp, 0.2)
        assert setup.cancel_button.isVisible() and setup.other_key.text() == "clave-secreta"
        setup.provider.set_value("claude")
        setup._provider_changed("claude")
        setup.claude_model.setCurrentText("claude-sonnet-5-5")
        setup.effort.setCurrentIndex(setup.effort.findData("high"))
        setup.save_button.click()
        assert (prefs.assistant_provider, prefs.assistant_model("claude"), prefs.assistant_effort) == \
            ("claude", "claude-sonnet-5-5", "high")
        prefs.set_assistant_key("compatible", "")
        assert not keys.exists()
    finally:
        prefs.assistant_provider = ""
        prefs.assistant_effort = "medium"
        prefs.set_assistant_key("compatible", "")
        prefs.set_assistant_key("claude", "")
        prefs.comments_visible = False


def test_assistant_writes_and_draws_on_the_document_and_it_can_be_undone(qapp, opened):
    """Se le pide algo, usa sus herramientas sobre el PDF (como un profe con boli rojo) y todo se deshace."""
    from blackpdf.core import annotations
    from blackpdf.core.assistant import AssistantError, Reply, ToolCall
    from blackpdf.ui.settings import settings

    _, tab, _ = opened
    prefs = settings()
    prefs.assistant_provider = "claude"
    try:
        panel = tab.assistant
        tab.show_assistant()
        pump(qapp, 0.5)
        assert panel.chat.isVisible() and panel.empty.isVisible() and len(panel.suggestions) == 4
        calls = [ToolCall("a", "read_page", {"page": 1}),
                 ToolCall("b", "write_text", {"page": 1, "x": 300, "y": 200, "text": "Falta el signo", "size": 12}),
                 ToolCall("c", "draw_check", {"page": 3, "x": 80, "y": 100}),
                 ToolCall("d", "mark_text", {"page": 1, "text": "esto no está"}),
                 ToolCall("e", "inventada", {}),
                 ToolCall("f", "draw_cross", {"page": 3}),
                 ToolCall("g", "view_page", {"page": 3})]
        scripted = ScriptedAssistant([Reply(text="Voy a **corregirlo**.", calls=calls, stop="tools"),
                                      Reply(text="Hecho: un tic y una nota.", stop="end")])
        made = []
        panel._factory = lambda provider, **options: (made.append((provider, options)), scripted)[1]
        tab.viewer.set_selection_range((0, 0), (0, 0))
        start = tab.document.history.position
        panel.input.setPlainText("Corrige el examen")
        panel.send_button.click()
        assert panel._busy and not panel.new_button.isEnabled()
        assert wait_until(qapp, lambda: not panel._busy, 20)
        pump(qapp, 0.3)

        assert made[0][0] == "claude" and made[0][1]["effort"] == "medium"
        assert "tokens" not in panel.model_label.text(), "el asistente de mentira no gasta nada"
        assert scripted.users[0].startswith("Corrige el examen\n\n[The user is viewing page 1 of 4.")
        assert "Text they have selected: 'P1'" in scripted.users[0]
        outcomes = scripted.results[0]
        assert [o.call.id for o in outcomes] == list("abcdefg")
        assert [o.is_error for o in outcomes] == [False, False, False, True, True, True, False]
        assert "not found" in outcomes[3].text and "unknown tool" in outcomes[4].text and "required" in outcomes[5].text
        assert outcomes[6].image[:2] == b"\xff\xd8", "la página vista va como imagen"
        doc = tab.document.doc
        assert [a.kind for a in annotations.list_annotations(doc[0])] == ["FreeText"]
        assert [a.kind for a in annotations.list_annotations(doc[2])] == ["Ink"]
        assert tab.document.history.position == start + 1, "todo lo de una petición es un solo paso de deshacer"
        assert tab.document.is_modified and tab.viewer.current_page == 2, "el visor enseña dónde ha dibujado"

        texts = _assistant_texts(panel)
        assert texts[0] == "Corrige el examen" and "Voy a **corregirlo**." in texts[1]
        assert "Ha leído la página 1" in texts[2] and "Ha puesto un tic en la página 3" in texts[2]
        assert "Hecho: un tic y una nota." in texts[3] and not panel.empty.isVisible()
        assert panel._undo_row is not None and panel._undo_row.isVisible()

        # Deshacerlo todo de una vez.
        panel.undo_turn()
        pump(qapp, 0.3)
        doc = tab.document.doc
        assert doc[0].first_annot is None and doc[2].first_annot is None
        assert tab.document.history.position == start and panel._undo_row is None

        # Detenerlo a media respuesta: no se queda colgado y lo dice.
        def slow(cancelled):
            end = time.monotonic() + 10
            while not cancelled() and time.monotonic() < end:
                time.sleep(0.01)
            raise AssistantError("cancelled")

        scripted.replies += [slow]
        panel.send("Otra cosa")
        pump(qapp, 0.2)
        assert panel._busy
        panel.send_button.click()
        assert wait_until(qapp, lambda: not panel._busy, 10)
        pump(qapp, 0.1)  # lo recién añadido al chat se enseña en la siguiente vuelta de eventos
        assert _assistant_texts(panel)[-1] == "Detenido.", _assistant_texts(panel)

        # Un fallo del servicio se explica en claro, sin trazas.
        def broken(_cancelled):
            raise AssistantError("auth", "invalid x-api-key")

        scripted.replies += [broken]
        panel.send("¿Hola?")
        assert wait_until(qapp, lambda: not panel._busy, 10)
        pump(qapp, 0.1)  # lo recién añadido al chat se enseña en la siguiente vuelta de eventos
        assert "no acepta la clave" in _assistant_texts(panel)[-1]

        # Una negativa del servicio y una conversación nueva.
        scripted.replies += [Reply(stop="refused", detail="motivo", input_tokens=12000, output_tokens=345)]
        panel.send("Algo")
        assert wait_until(qapp, lambda: not panel._busy, 10)
        pump(qapp, 0.1)  # lo recién añadido al chat se enseña en la siguiente vuelta de eventos
        assert "no ha querido responder" in _assistant_texts(panel)[-1]
        assert "12\u202f345 tokens" in panel.model_label.text(), "lo gastado se ve: la cuenta es del usuario"
        panel.new_conversation()
        pump(qapp, 0.2)
        assert panel.empty.isVisible() and scripted.users == [] and _assistant_texts(panel) == []
        assert "tokens" not in panel.model_label.text()
    finally:
        prefs.assistant_provider = ""
        prefs.comments_visible = False


def test_assistant_turn_is_one_undo_step_and_never_undoes_the_users_work(qapp, opened):
    """Una corrección con decenas de marcas se deshace entera (el historial guarda solo unos pocos pasos), y lo
    que el usuario cambie mientras tanto no se toca."""
    from blackpdf.core import annotations
    from blackpdf.core.assistant import Reply, ToolCall
    from blackpdf.core.history import History
    from blackpdf.ui import assistant as assistant_ui
    from blackpdf.ui.settings import settings

    _, tab, _ = opened
    prefs = settings()
    prefs.assistant_provider = "claude"
    try:
        panel = tab.assistant
        tab.show_assistant()
        pump(qapp, 0.4)
        marks = [ToolCall(f"m{i}", "draw_check", {"page": 1, "x": 40 + 10 * (i % 50), "y": 60 + 12 * (i // 50)})
                 for i in range(45)]
        scripted = ScriptedAssistant([Reply(calls=marks[:25], stop="tools"), Reply(calls=marks[25:], stop="tools"),
                                      Reply(text="Corregido.", stop="end")])
        panel._factory = lambda provider, **options: scripted
        start = tab.document.history.position
        panel.send("Corrige")
        assert wait_until(qapp, lambda: not panel._busy, 30)
        pump(qapp, 0.2)
        assert len(annotations.list_annotations(tab.document.doc[0])) == 45 > History().limit
        assert tab.document.history.position == start + 1
        panel.undo_turn()
        pump(qapp, 0.2)
        assert tab.document.doc[0].first_annot is None and tab.document.history.position == start

        # El usuario gira una página mientras el asistente trabaja: deshacer quita solo lo del asistente de después.
        def user_edits(_cancelled):
            return Reply(calls=[ToolCall("b", "draw_cross", {"page": 2, "x": 90, "y": 90})], stop="tools")

        scripted.replies += [Reply(calls=[ToolCall("a", "draw_check", {"page": 2, "x": 50, "y": 50})], stop="tools")]
        panel.send("Otra")
        assert wait_until(qapp, lambda: len(scripted.results) == 3, 20)
        panel._cancel.set()  # que no siga mientras el usuario edita
        assert wait_until(qapp, lambda: not panel._busy, 20)
        tab.rotate_pages(90, [3])
        scripted.replies += [user_edits, Reply(text="Ya.", stop="end")]
        panel._turn -= 1  # la misma petición, que continúa tras el cambio del usuario
        panel._steps = 0
        panel._set_busy(True)
        panel._start_step()
        assert wait_until(qapp, lambda: not panel._busy, 20)
        pump(qapp, 0.2)
        assert len(annotations.list_annotations(tab.document.doc[1])) == 2 and tab.document.doc[3].rotation == 90
        assert len(panel._undo_steps) == 2, "dos pasos del asistente, con el del usuario en medio"
        panel.undo_turn()
        pump(qapp, 0.2)
        assert len(annotations.list_annotations(tab.document.doc[1])) == 1, "solo quita lo que hizo después"
        assert tab.document.doc[3].rotation == 90, "el giro del usuario se queda"
        assert "No se ha deshecho todo" in _assistant_texts(panel)[-1]

        # Demasiadas herramientas de golpe: las que pasan del tope no se ejecutan y se le dice al modelo.
        many = [ToolCall(f"x{i}", "read_page", {"page": 1}) for i in range(assistant_ui.MAX_CALLS + 5)]
        scripted.replies += [Reply(calls=many, stop="tools"), Reply(text="Vale.", stop="end")]
        panel.send("Lee mucho")
        assert wait_until(qapp, lambda: not panel._busy, 30)
        outcomes = scripted.results[-1]
        assert sum(o.is_error for o in outcomes) == 5 and "too many tool calls" in outcomes[-1].text

        # Una dirección http:// de fuera no se guarda: la clave y el documento irían sin cifrar.
        panel.show_setup()
        setup = panel.setup
        setup.provider.set_value("compatible")
        setup._provider_changed("compatible")
        setup.url.setText("http://servicio.ejemplo.org/v1")
        setup.other_model.setText("modelo")
        setup.save_button.click()
        assert setup.error.isVisible() and "sin cifrar" in setup.error.text() and prefs.assistant_provider == "claude"
        setup.cancel_button.click()
    finally:
        prefs.assistant_provider = ""
        prefs.comments_visible = False


def test_selecting_text_offers_quick_actions(qapp, opened):
    """Al terminar de seleccionar texto aparece una barrita con lo habitual; se quita sola al desplazar."""
    from blackpdf.core import annotations

    _, tab, _ = opened
    viewer, bar = tab.viewer, tab.selection_bar
    assert bar.isHidden()
    drag(viewer, 0, QPointF(72, 132), QPointF(260, 138))
    pump(qapp, 0.2)
    assert viewer.has_selection() and bar.isVisible()
    assert viewer.viewport().rect().contains(bar.geometry()), "entera dentro del visor"
    assert bar.geometry().bottom() < viewer.page_to_viewport(0, QPointF(260, 138)).y(), "encima de donde se soltó"

    # Resaltar desde la barra: queda la marca, se quita la selección y la barra.
    bar.markup_buttons["highlight"].click()
    pump(qapp, 0.2)
    assert [a.kind for a in annotations.list_annotations(tab.document.doc[0])] == ["Highlight"]
    assert bar.isHidden() and not viewer.has_selection()

    # Doble clic en una palabra también la ofrece; desplazar la esconde.
    word = viewer.words(0)[0]
    center = viewer.page_to_viewport(0, QPointF((word.rect.x0 + word.rect.x1) / 2, (word.rect.y0 + word.rect.y1) / 2))
    tab.viewer.tool.double_click(QMouseEvent(QEvent.Type.MouseButtonDblClick, center, center, Qt.MouseButton.LeftButton,
                                             Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    pump(qapp, 0.1)
    assert bar.isVisible() and viewer.selected_text() == "P1"
    viewer.verticalScrollBar().setValue(viewer.verticalScrollBar().value() + 60)
    assert bar.isHidden()

    # Copiar y marcador desde la barra.
    drag(viewer, 0, QPointF(72, 132), QPointF(260, 138))
    pump(qapp, 0.2)
    bar.copy_button.click()
    assert "texto de ejemplo" in QApplication.clipboard().text() and bar.isHidden()
    viewer.selectionFinished.emit(QPointF(200, 200))
    bar.bookmark_button.click()
    pump(qapp, 0.4)
    assert tab.sidebar_switch.value() == "outline" and len(tab.document.doc.get_toc()) == 1
    QApplication.sendEvent(tab.outline.tree, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier))
    tab.outline.finish_editing()

    # Con otra herramienta no estorba.
    viewer.selectionFinished.emit(QPointF(200, 200))
    assert bar.isVisible()
    tab.set_tool("pen")
    assert bar.isHidden()
    tab.set_tool("select")


def test_last_session_can_be_reopened(qapp, tmp_path):
    """Lo que había abierto al cerrar se puede reabrir de un clic desde el inicio (o solo, si se pide)."""
    from blackpdf.ui.main_window import MainWindow
    from blackpdf.ui.settings import settings

    paths = [tmp_path / "uno.pdf", tmp_path / "dos.pdf"]
    for path in paths:
        build_pdf(2).save(path)
    try:
        first = MainWindow()
        first.show()
        first.open_files([str(path) for path in paths])
        pump(qapp, 0.5)
        first.close()
        first.deleteLater()
        pump(qapp, 0.2)
        assert settings().session_paths() == [str(path) for path in paths]
        assert settings().restore_session is False, "reabrirlos solo al arrancar es opcional"

        second = MainWindow()
        second.show()
        pump(qapp, 0.4)
        link = second.home.reopen_session
        assert link.isVisible() and "2" in link.text()
        link.click()
        pump(qapp, 0.6)
        assert [tab.document.path for tab in second.document_tabs()] == [str(path) for path in paths]
        second.close()
        second.deleteLater()
        pump(qapp, 0.2)

        # Un archivo que ya no existe no se ofrece, y con uno solo no hace falta el enlace (ya está en recientes).
        paths[0].unlink()
        assert settings().session_paths() == [str(paths[1])]
        third = MainWindow()
        third.show()
        pump(qapp, 0.3)
        assert not third.home.reopen_session.isVisible()
        third.close()
        third.deleteLater()
        pump(qapp, 0.1)
    finally:
        settings().set_session_paths([])


def test_narrow_window_makes_room_for_the_right_panel(qapp, window, tmp_path):
    """Con poca ventana, abrir comentarios o el asistente aparta el panel izquierdo; al cerrar, vuelve."""
    from blackpdf.ui.settings import settings

    path = tmp_path / "doc.pdf"
    build_pdf(3).save(path)
    # 880 y no 940: con los anchos de serie de los dos paneles, a 940 cabían por cuatro píxeles y la prueba
    # solo pasaba si otra anterior había dejado un panel más ancho.
    window.resize(880, 640)
    settings().comments_visible = False  # se parte con el panel derecho cerrado, lo deje como lo deje otra prueba
    settings().sidebar_visible = True
    window.open_files([str(path)])
    pump(qapp, 0.5)
    tab = window.current_tab()
    try:
        if not tab._sidebar_open():
            tab.toggle_sidebar()
            pump(qapp, 0.5)
        assert tab.splitter.sizes()[0] > 150 and settings().sidebar_visible
        tab.show_assistant()
        pump(qapp, 0.7)
        left, view, right = tab.splitter.sizes()[:3]
        assert left == 0 and right > 200 and view >= 420, "las páginas conservan un ancho que se puede leer"
        assert settings().sidebar_visible, "la preferencia no cambia: es solo mientras dure"
        tab.toggle_assistant()
        pump(qapp, 0.7)
        left, _view, right = tab.splitter.sizes()[:3]
        assert left > 150 and right == 0, "al cerrar el de la derecha, el izquierdo vuelve"

        # Si el usuario abre el izquierdo a mano con el otro abierto, se respeta y ya no se le devuelve solo.
        tab.show_assistant()
        pump(qapp, 0.7)
        tab.toggle_sidebar()
        pump(qapp, 0.6)
        assert tab.splitter.sizes()[0] > 150 and tab.splitter.sizes()[2] > 200
        tab.toggle_assistant()
        pump(qapp, 0.6)
        assert tab.splitter.sizes()[0] > 150
    finally:
        settings().comments_visible = False
        settings().sidebar_visible = True


def test_hovering_an_internal_link_previews_its_destination(qapp, window, tmp_path, monkeypatch):
    """El ratón quieto sobre un enlace interno enseña el sitio al que lleva; al moverlo fuera, se quita."""
    from blackpdf.ui import viewer as viewer_module

    doc = build_pdf(4)
    doc[0].insert_link({"kind": pymupdf.LINK_GOTO, "from": pymupdf.Rect(60, 300, 300, 330), "page": 2,
                        "to": pymupdf.Point(0, 128)})
    doc[0].insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(60, 400, 300, 430), "uri": "https://example.org"})
    path = tmp_path / "enlaces.pdf"
    doc.save(path)
    monkeypatch.setattr(viewer_module, "LINK_PREVIEW_DELAY", 30)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    viewer = tab.viewer
    viewer._preview_timer.setInterval(30)
    mouse(viewer.viewport(), "move", viewer.page_to_viewport(0, QPointF(120, 315)), Qt.MouseButton.NoButton)
    assert wait_until(qapp, lambda: viewer._link_preview is not None and viewer._link_preview.isVisible(), 5)
    preview = viewer._link_preview
    assert preview.caption.text() == "Página 3" and viewer.viewport().toolTip() == ""
    shown = preview.image.pixmap()
    assert shown.width() / shown.devicePixelRatio() == pytest.approx(460 * viewer_module.LINK_PREVIEW_SCALE, abs=2)
    image = shown.toImage()
    dark = sum(1 for x in range(0, image.width(), 4) for y in range(0, image.height(), 4)
               if image.pixelColor(x, y).lightness() < 120)
    assert dark > 20, "se ve el texto del destino («texto de ejemplo...» de la página 3)"
    link_rect = viewer.page_rect_to_viewport(0, QRectF(60, 300, 240, 30))
    assert not preview.geometry().intersects(link_rect.toAlignedRect()), "debajo o encima del enlace, sin taparlo"
    assert viewer.viewport().rect().contains(preview.geometry())

    # Fuera del enlace se quita; sobre uno externo no hay vista previa, sino su dirección.
    mouse(viewer.viewport(), "move", viewer.page_to_viewport(0, QPointF(120, 360)), Qt.MouseButton.NoButton)
    assert preview.isHidden()
    mouse(viewer.viewport(), "move", viewer.page_to_viewport(0, QPointF(120, 415)), Qt.MouseButton.NoButton)
    pump(qapp, 0.2)
    assert preview.isHidden() and viewer.viewport().toolTip() == "https://example.org"

    # Al desplazar o hacer clic también desaparece.
    mouse(viewer.viewport(), "move", viewer.page_to_viewport(0, QPointF(120, 315)), Qt.MouseButton.NoButton)
    assert wait_until(qapp, lambda: preview.isVisible(), 5)
    viewer.verticalScrollBar().setValue(viewer.verticalScrollBar().value() + 40)
    assert preview.isHidden()


# ======================================================================
# Editar el texto y las imágenes del propio PDF
# ======================================================================
def _content_tab(qapp, window, tmp_path, rotated_text: bool = False):
    """Una pestaña con un PDF de un párrafo, dos líneas sueltas y una imagen, con la herramienta de editar puesta."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Informe de ventas", fontsize=18)
    page.insert_text((72, 140), "Segunda línea que no se toca", fontsize=12)
    page.insert_htmlbox(pymupdf.Rect(72, 180, 330, 400), '<p style="font-family:serif;font-size:12px">El presente '
                        "informe recoge la evolución de las ventas durante el tercer trimestre del año, con especial "
                        "atención a los mercados de España y Portugal.</p>")
    picture = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 30), False)
    picture.set_rect(picture.irect, (40, 90, 160))
    page.insert_image(pymupdf.Rect(72, 500, 272, 650), pixmap=picture)
    if rotated_text:
        page.insert_text((450, 400), "De lado", fontsize=12, rotate=90)
    path = tmp_path / "contenido.pdf"
    doc.save(path, garbage=3, deflate=True)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    tab.viewer.set_fit_mode("page")  # la página entera a la vista
    tab.set_tool("content")
    pump(qapp, 0.2)
    return tab, tab.viewer.tool


def _texts(tab, page=0) -> list[str]:
    from blackpdf.core import content_edit

    return [item.text for item in content_edit.text_items(tab.document.doc[page])]


def _text_named(tool, start: str, page=0):
    return next(item for item in tool.items(page)[0] if item.text.startswith(start))


def _type(widget, text: str) -> None:
    """Teclea `text` (QTest.keyClicks no admite tildes)."""
    for char in text:
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            QApplication.sendEvent(widget, QKeyEvent(kind, 0, Qt.KeyboardModifier.NoModifier, char))


def _click(viewer, point: QPointF, page=0) -> None:
    from PySide6.QtTest import QTest

    QTest.mouseClick(viewer.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     viewer.page_to_viewport(page, point).toPoint())


def test_content_tool_edits_text_in_place(qapp, window, tmp_path):
    from PySide6.QtGui import QInputMethodEvent
    from PySide6.QtTest import QTest

    tab, tool = _content_tab(qapp, window, tmp_path)
    viewer = tab.viewer
    assert tab.annotation_bar._buttons["content"].isChecked() and tool.name == "content"
    title = _text_named(tool, "Informe")
    # Un clic en el texto lo abre para escribir, con el cursor donde se pulsó.
    _click(viewer, QPointF(title.rect.x1 - 1, (title.rect.y0 + title.rect.y1) / 2))
    pump(qapp, 0.2)
    editor = tool.text_editor
    assert editor is not None and editor.isVisible() and QApplication.focusWidget() is editor
    assert editor.text == "Informe de ventas" and editor.caret == len(editor.text)
    # El campo está justo encima del texto: el cursor, al final de la última letra.
    caret_x, top, bottom = editor.layout.caret(editor.caret)
    assert abs(caret_x - title.rect.x1) < 0.6 and top < title.lines[0].y < bottom
    assert editor.geometry().contains(viewer.page_to_viewport(0, QPointF(title.rect.x0 + 2, title.lines[0].y - 3)).toPoint())
    assert editor.action_bar.isVisible() and tool.bar.isVisible() and not tool.bar.edit_button.isVisible()
    QTest.keyClicks(editor, " de vinos")
    assert editor.text == "Informe de ventas de vinos" and tool.name == "content", "la «v» es texto, no un atajo"
    assert tab._tool_name == "content"
    QTest.keyClick(editor, Qt.Key.Key_Tab)
    assert tool.text_editor is editor and editor.text.endswith("vinos    "), "el tabulador escribe espacios, no sale del campo"
    for _ in range(4):
        QTest.keyClick(editor, Qt.Key.Key_Backspace)
    QApplication.sendEvent(editor, QInputMethodEvent("", []))  # nada compuesto todavía
    composed = QInputMethodEvent("", [])
    composed.setCommitString("á")
    QApplication.sendEvent(editor, composed)  # una tilde con tecla muerta llega así
    assert editor.text.endswith("vinosá")
    QTest.keyClick(editor, Qt.Key.Key_Backspace)
    QTest.keyClick(editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)  # deshacer dentro del campo
    assert editor.text == "Informe de ventas"
    QTest.keyClick(editor, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
    assert editor.text == "Informe de ventas de vinos"
    # Seleccionar una palabra con doble clic y cambiarla.
    start = editor.text.index("ventas")
    spot = editor._to_page().map(QPointF((editor.layout.caret(start + 2)[0]), title.lines[0].y - 4))
    QTest.mouseDClick(editor, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, spot.toPoint())
    assert editor.selected_text() == "ventas"
    QTest.keyClicks(editor, "compras")
    QTest.keyClick(editor, Qt.Key.Key_Home)
    QTest.keyClick(editor, Qt.Key.Key_Right, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
    assert editor.selected_text() == "Informe"
    assert not tab.document.is_modified, "hasta terminar, el documento no cambia"
    QTest.keyClick(editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    pump(qapp, 0.1)
    assert tool.text_editor is None and tab.document.is_modified
    assert _texts(tab)[:2] == ["Segunda línea que no se toca", "Informe de compras de vinos"] or \
        "Informe de compras de vinos" in _texts(tab)
    assert "ventas" not in tab.document.doc[0].get_text().split("\n")[0]
    assert tool.item is not None and tool.item.text == "Informe de compras de vinos", "queda elegido lo escrito"
    assert tool.bar.isVisible() and tool.bar.edit_button.isVisible()
    # Esc cancela lo escrito; Intro vuelve a abrirlo; un clic fuera lo termina.
    QTest.keyClick(viewer, Qt.Key.Key_Return)
    pump(qapp, 0.1)
    editor = tool.text_editor
    assert editor is not None and editor.selected_text() == editor.text, "con Intro, todo elegido para reescribirlo"
    QTest.keyClicks(editor, "Otra cosa")
    QTest.keyClick(editor, Qt.Key.Key_Escape)
    assert tool.text_editor is None and "Informe de compras de vinos" in _texts(tab) and tool.item is not None
    tab.undo()
    assert "Informe de ventas" in _texts(tab) and "Informe de compras de vinos" not in _texts(tab)
    assert tool.item is not None and tool.item.text == "Informe de ventas", "al deshacer sigue elegido el mismo texto"
    tab.redo()
    assert "Informe de compras de vinos" in _texts(tab)
    QTest.keyClick(viewer, Qt.Key.Key_Return)
    pump(qapp, 0.1)
    _type(tool.text_editor, "Título nuevo")
    _click(viewer, QPointF(450, 700))
    pump(qapp, 0.1)
    assert tool.text_editor is None and "Título nuevo" in _texts(tab)
    # Vaciarlo es borrarlo.
    _click(viewer, QPointF(80, 96))
    pump(qapp, 0.1)
    QTest.keyClick(tool.text_editor, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    QTest.keyClick(tool.text_editor, Qt.Key.Key_Delete)
    QTest.keyClick(tool.text_editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    assert "Título nuevo" not in _texts(tab) and tool.item is None
    tab.set_tool("select")


def test_content_tool_keeps_what_was_typed_if_it_cannot_be_saved(qapp, window, tmp_path, monkeypatch):
    from PySide6.QtTest import QTest

    from blackpdf.core import content_edit
    from blackpdf.core.errors import ContentEditError

    tab, tool = _content_tab(qapp, window, tmp_path)
    viewer = tab.viewer
    title = _text_named(tool, "Informe")
    _click(viewer, QPointF(title.rect.x1 - 1, (title.rect.y0 + title.rect.y1) / 2))
    pump(qapp, 0.2)
    editor = tool.text_editor
    QTest.keyClicks(editor, " de vinos")
    real = content_edit.replace_text

    def broken(*args, **kwargs):
        raise ContentEditError("no", reason="failed")

    monkeypatch.setattr(content_edit, "replace_text", broken)
    QTest.keyClick(editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    pump(qapp, 0.1)
    assert tool.text_editor is editor and editor.isVisible() and editor.text == "Informe de ventas de vinos"
    assert "Informe de ventas" in _texts(tab) and not tab.document.is_modified, "el documento, como estaba"
    monkeypatch.setattr(content_edit, "replace_text", real)
    QTest.keyClick(editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    pump(qapp, 0.1)
    assert tool.text_editor is None and "Informe de ventas de vinos" in _texts(tab)
    # Al cambiar de herramienta el campo se cierra pase lo que pase.
    QTest.keyClick(viewer, Qt.Key.Key_Return)
    pump(qapp, 0.1)
    QTest.keyClicks(tool.text_editor, "X")
    monkeypatch.setattr(content_edit, "replace_text", broken)
    tab.set_tool("select")
    assert tool.text_editor is None


def test_content_tool_reflows_a_paragraph_while_typing(qapp, window, tmp_path):
    from PySide6.QtTest import QTest

    tab, tool = _content_tab(qapp, window, tmp_path)
    viewer = tab.viewer
    paragraph = _text_named(tool, "El presente")
    lines = len(paragraph.lines)
    assert lines >= 3
    _click(viewer, QPointF(paragraph.lines[0].x + 40, paragraph.lines[0].y - 3))
    pump(qapp, 0.2)
    editor = tool.text_editor
    assert "\n" not in editor.text, "un párrafo: sus líneas se reparten solas"
    height = editor.geometry().height()
    QTest.keyClick(editor, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
    _type(editor, " Y una frase más que hace que el párrafo necesite otra línea entera.")
    pump(qapp, 0.1)
    assert len(editor.layout.lines) > lines and editor.geometry().height() > height, "crece hacia abajo"
    assert editor.layout.rect.x1 <= paragraph.rect.x1 + 1.5, "sin salirse de su ancho"
    # Subir y bajar de línea con las flechas, y fin de línea.
    QTest.keyClick(editor, Qt.Key.Key_Home, Qt.KeyboardModifier.ControlModifier)
    QTest.keyClick(editor, Qt.Key.Key_Down)
    assert editor.layout.line_at(editor.caret) == 1
    QTest.keyClick(editor, Qt.Key.Key_End)
    assert editor.caret == editor.layout.lines[1].end
    QTest.keyClick(editor, Qt.Key.Key_Up)
    assert editor.layout.line_at(editor.caret) == 0
    # El zoom no descoloca el campo: sigue encima del texto.
    tab.viewer.set_zoom(viewer.zoom * 1.5)
    pump(qapp, 0.2)
    corner = viewer.page_to_viewport(0, QPointF(paragraph.rect.x0, paragraph.rect.y0))
    assert abs(editor.geometry().left() - corner.x()) < 12 and abs(editor.geometry().top() - corner.y()) < 12
    QTest.keyClick(editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    pump(qapp, 0.1)
    new = _text_named(tool, "El presente")
    assert len(new.lines) > lines and "otra línea entera." in new.lines[-1].text
    assert new.lines[0].text == paragraph.lines[0].text
    tab.set_tool("select")


def test_content_tool_moves_restyles_and_deletes_text(qapp, window, tmp_path):
    from PySide6.QtTest import QTest

    from blackpdf.core import content_edit

    tab, tool = _content_tab(qapp, window, tmp_path)
    viewer = tab.viewer
    title = _text_named(tool, "Informe")
    grab = QPointF(title.rect.x0 + 30, (title.rect.y0 + title.rect.y1) / 2)
    drag(viewer, 0, grab, grab + QPointF(100, 300))
    pump(qapp, 0.1)
    moved = _text_named(tool, "Informe")
    assert abs(moved.rect.x0 - title.rect.x0 - 100) < 1 and abs(moved.rect.y0 - title.rect.y0 - 300) < 1
    assert tool.text_editor is None and tool.item is not None and tool.item.text == "Informe de ventas", "arrastrar no abre el texto"
    assert tool.bar.isVisible()
    assert _text_named(tool, "Segunda").rect.y0 < 150, "lo demás, en su sitio"
    # Flechas: de punto en punto (con Mayús, de diez en diez), y se deshacen de una vez.
    for _ in range(3):
        QTest.keyClick(viewer, Qt.Key.Key_Right)
    QTest.keyClick(viewer, Qt.Key.Key_Down, Qt.KeyboardModifier.ShiftModifier)
    nudged = _text_named(tool, "Informe")
    assert abs(nudged.rect.x0 - moved.rect.x0 - 3) < 0.05 and abs(nudged.rect.y0 - moved.rect.y0 - 10) < 0.05
    tab.undo()
    assert abs(_text_named(tool, "Informe").rect.x0 - moved.rect.x0) < 0.05
    # Estilo desde la barra: color, tamaño, negrita.
    tool.restyle(color=(0.0, 0.0, 1.0))
    tool.restyle(size=24)
    styled = _text_named(tool, "Informe")
    assert styled.style.color == (0.0, 0.0, 1.0) and abs(styled.style.size - 24) < 0.01
    assert tool.item is not None and tool.item.text == "Informe de ventas"
    tool.bar.bold.click()
    assert _text_named(tool, "Informe").style.bold and tool.bar.bold.isChecked()
    # Mientras se escribe, el estilo se ve al momento y se guarda al terminar.
    QTest.keyClick(viewer, Qt.Key.Key_Return)
    pump(qapp, 0.1)
    before = tool.text_editor.layout.rect.width
    tool.restyle(size=12)
    assert tool.text_editor is not None and tool.text_editor.layout.rect.width < before * 0.6
    QTest.keyClick(tool.text_editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    assert abs(_text_named(tool, "Informe").style.size - 12) < 0.01
    # Supr lo borra; Esc suelta lo elegido antes de dejar la herramienta.
    QTest.keyClick(viewer, Qt.Key.Key_Delete)
    assert not any(text.startswith("Informe") for text in _texts(tab)) and tool.item is None
    assert b"Informe de ventas" not in tab.document.doc.tobytes(garbage=3, deflate=False)
    tab.undo()
    assert any(text.startswith("Informe") for text in _texts(tab))
    line = _text_named(tool, "Segunda")
    drag(viewer, 0, QPointF(line.rect.x0 + 20, line.rect.y0 + 5), QPointF(line.rect.x0 + 25, line.rect.y0 + 30))
    assert tool.item is not None
    tab._escape()
    assert tool.item is None and tab._tool_name == "content"
    tab._escape()
    assert tab._tool_name == "select"
    assert content_edit.text_items(tab.document.doc[0])


def test_content_tool_edits_images(qapp, window, tmp_path):
    from PySide6.QtTest import QTest

    from blackpdf.core import content_images

    tab, tool = _content_tab(qapp, window, tmp_path)
    viewer = tab.viewer

    def picture():
        return content_images.image_items(tab.document.doc[0])[0]

    assert tuple(round(v) for v in picture().rect) == (72, 500, 272, 650)
    _click(viewer, QPointF(170, 570))
    assert tool.item is not None and not tool.is_text and tool.text_editor is None
    assert tool.bar.isVisible() and tool.bar.replace_button.isVisible() and not tool.bar.color.isVisible()
    drag(viewer, 0, QPointF(170, 570), QPointF(270, 520))
    assert tuple(round(v) for v in picture().rect) == (172, 450, 372, 600)
    assert tool.item is not None and tuple(round(v) for v in tool.item.rect) == (172, 450, 372, 600), "sigue elegida"
    # Una esquina guarda la proporción.
    drag(viewer, 0, QPointF(372, 600), QPointF(472, 620))
    rect = picture().rect
    assert abs(rect.width - 300) < 1.5 and abs(rect.height - 225) < 1.5 and abs(rect.x0 - 172) < 0.5
    # Un lado, no: estira.
    drag(viewer, 0, QPointF(472, (rect.y0 + rect.y1) / 2), QPointF(372, (rect.y0 + rect.y1) / 2))
    rect = picture().rect
    assert abs(rect.width - 200) < 1.5 and abs(rect.height - 225) < 1.5
    tab.undo()
    tab.undo()
    assert tuple(round(v) for v in picture().rect) == (172, 450, 372, 600)
    tool.bar.rotate_button.click()
    assert tuple(round(v) for v in picture().rect) == (197, 425, 347, 625) and tool.item is not None
    tab.undo()
    QTest.keyClick(viewer, Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier)
    assert round(picture().rect.x0) == 162
    # Guardarla y cambiarla por otra.
    saved = tmp_path / "foto"
    tool.save_image(str(saved))
    assert pymupdf.Pixmap(str(saved) + ".png").width == 40, "sin extensión, la suya"
    other = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 20, 20), False)
    other.set_rect(other.irect, (48, 164, 108))
    other.save(tmp_path / "otra.png")
    xref = picture().xref
    tool.replace_image(str(tmp_path / "otra.png"))
    replaced = picture()
    assert replaced.xref != xref and abs(replaced.rect.width - replaced.rect.height) < 1, "cuadrada, sin deformar"
    tool.replace_image(str(tmp_path / "no-existe.png"))  # avisa, sin romper nada
    assert picture().xref == replaced.xref
    QTest.keyClick(viewer, Qt.Key.Key_Delete)
    assert content_images.image_items(tab.document.doc[0]) == [] and tool.item is None
    tab.undo()
    assert len(content_images.image_items(tab.document.doc[0])) == 1
    tab.set_tool("select")


def test_content_tool_marks_what_it_cannot_edit_and_is_in_the_palette(qapp, window, tmp_path):
    from PySide6.QtTest import QTest

    tab, tool = _content_tab(qapp, window, tmp_path, rotated_text=True)
    viewer = tab.viewer
    rotated = _text_named(tool, "De lado")
    assert not rotated.editable and not rotated.movable
    spot = viewer.page_to_viewport(0, QPointF((rotated.rect.x0 + rotated.rect.x1) / 2, (rotated.rect.y0 + rotated.rect.y1) / 2))
    mouse(viewer.viewport(), "move", spot, buttons=Qt.MouseButton.NoButton)
    assert "girado" in viewer.viewport().toolTip()
    QTest.mouseClick(viewer.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, spot.toPoint())
    assert tool.item is None and tool.text_editor is None and not tab.document.is_modified
    # Un cuadro de texto es una anotación: aquí no cuenta.
    from blackpdf.core import annotations as core_annots

    tab.document.edit("x", lambda doc: core_annots.add_text_box(doc[0], pymupdf.Rect(300, 700, 420, 730), "Anotado", 14,
                                                                  (0, 0, 0)))
    assert not any(item.text == "Anotado" for item in tool.items(0)[0])
    # La tecla y la paleta.
    tab.set_tool("select")
    QTest.keyClick(viewer, Qt.Key.Key_D)
    assert tab._tool_name == "content"
    QTest.keyClick(viewer, Qt.Key.Key_D)
    assert tab._tool_name == "select"
    window_ = tab.window()
    command = next(c for c in window_._commands() if "texto y las imágenes" in c.title)
    command.run()
    assert tab._tool_name == "content"
    # Cambiar de herramienta termina lo que se estaba escribiendo.
    title = _text_named(tab.viewer.tool, "Informe")
    _click(viewer, QPointF(title.rect.x0 + 20, (title.rect.y0 + title.rect.y1) / 2))
    pump(qapp, 0.1)
    QTest.keyClicks(tab.viewer.tool.text_editor, "X")
    tab.set_tool("select")
    assert any("X" in text and text.startswith("Inf") for text in _texts(tab))


def test_assistant_lets_a_half_written_text_box_finish_first(qapp, opened):
    """Con un cuadro de texto a medio escribir, lo que haga el asistente no lo pisa: primero se da por bueno."""
    from PySide6.QtTest import QTest

    from blackpdf.core import annotations
    from blackpdf.core.assistant import Reply, ToolCall
    from blackpdf.ui.settings import settings

    _, tab, _ = opened
    prefs = settings()
    prefs.assistant_provider = "claude"
    try:
        tab.show_assistant()
        pump(qapp, 0.4)
        panel = tab.assistant
        scripted = ScriptedAssistant([Reply(calls=[ToolCall("a", "draw_check", {"page": 1, "x": 300, "y": 300})],
                                            stop="tools"), Reply(text="Listo.", stop="end")])
        panel._factory = lambda provider, **options: scripted
        tab.set_tool("text")
        QTest.mouseClick(tab.viewer.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         tab.viewer.page_to_viewport(0, QPointF(100, 500)).toPoint())
        QTest.keyClicks(tab.viewer.tool._editor, "a medias")
        panel.send("Pon un tic")
        assert wait_until(qapp, lambda: not panel._busy, 20)
        pump(qapp, 0.2)
        kinds = sorted(a.kind for a in annotations.list_annotations(tab.document.doc[0]))
        assert kinds == ["FreeText", "Ink"], "el cuadro de texto queda escrito y el tic también"
        assert tab.viewer.tool._editor is None
        tab.set_tool("select")
    finally:
        prefs.assistant_provider = ""
        prefs.comments_visible = False


def test_a_page_without_size_opens_and_can_be_zoomed(qapp, window, tmp_path):
    """«/UserUnit 0»: la página medía 0 × 0 y el visor dividía por cero en cada ajuste de zoom."""
    doc = build_pdf(2)
    doc.xref_set_key(doc[0].xref, "UserUnit", "0")
    path = tmp_path / "sin_medida.pdf"
    doc.save(path)
    window.open_files([str(path)])
    pump(qapp, 0.3)
    tab = window.current_tab()
    assert tab is not None and tab.document.page_size(0).width() == 595
    for mode in ("width", "page"):
        tab.viewer.set_fit_mode(mode)
        pump(qapp, 0.1)
        assert 0.1 <= tab.viewer.zoom <= 16


def test_presentation_asks_before_opening_a_web_link(qapp, window, tmp_path, monkeypatch):
    """Un enlace puede cubrir toda la diapositiva y en la presentación un clic es «siguiente»: el navegador no
    se abre sin preguntar (como en el visor)."""
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtWidgets import QMessageBox

    from blackpdf.ui.presentation import PresentationWindow

    doc = build_pdf(2)
    doc[0].insert_link({"kind": pymupdf.LINK_URI, "from": doc[0].rect, "uri": "https://example.com/trampa"})
    path = tmp_path / "diapositivas.pdf"
    doc.save(path)
    window.open_files([str(path)])
    pump(qapp, 0.3)
    tab = window.current_tab()
    show = PresentationWindow(tab.document, start=0)
    show.resize(800, 600)
    show.show()
    pump(qapp, 0.3)
    opened_urls, asked = [], []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened_urls.append(url.toString()))
    answer = [QMessageBox.StandardButton.No]
    monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: asked.append(args[2]) or answer[0])
    try:
        mouse(show, "press", QPointF(400, 300))
        assert asked and "https://example.com/trampa" in asked[0] and not opened_urls, "se pregunta y, con un no, nada"
        answer[0] = QMessageBox.StandardButton.Yes
        mouse(show, "press", QPointF(400, 300))
        assert opened_urls == ["https://example.com/trampa"]
    finally:
        show.close()
        show.deleteLater()


def test_saving_over_a_file_changed_elsewhere_asks_first(qapp, window, tmp_path, monkeypatch):
    """Si otro programa cambia el archivo mientras hay cambios sin guardar, «Guardar» no lo pisa sin preguntar."""
    path = tmp_path / "compartido.pdf"
    build_pdf(3).save(path)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()
    tab._poll_timer.stop()
    tab.rotate_pages(90, [0])
    build_pdf(5).save(path)  # otro programa (o la nube) lo sustituye
    tab._check_disk()
    assert not tab.disk_banner.isHidden() and tab.document.page_count == 3 and tab.document.is_modified

    answers = iter(["cancel", "save_as", "replace"])
    asked = []
    monkeypatch.setattr(tab, "_confirm_overwrite_changed", lambda: (asked.append(1), next(answers))[1])
    elsewhere = []
    monkeypatch.setattr(tab, "_choose_path_and_save", lambda: (elsewhere.append(1), True)[1])

    assert tab.save() is False, "cancelar: no se guarda nada"
    with pymupdf.open(path) as on_disk:
        assert on_disk.page_count == 5, "la versión del otro programa sigue en el disco"
    assert tab.save() is True and elsewhere == [1], "«Guardar como» lleva a elegir otro sitio"
    with pymupdf.open(path) as on_disk:
        assert on_disk.page_count == 5
    assert tab.save() is True and len(asked) == 3, "sustituir: ahora sí"
    with pymupdf.open(path) as on_disk:
        assert on_disk.page_count == 3 and on_disk[0].rotation == 90
    assert tab.disk_banner.isHidden() and not tab.document.is_modified

    # Ya no hay conflicto: el siguiente guardado no pregunta. Y uno que llega justo antes de guardar (sin que
    # el vigilante lo haya visto aún) también se detecta.
    tab.rotate_pages(90, [1])
    assert tab.save() is True and len(asked) == 3
    tab.rotate_pages(90, [2])
    build_pdf(7).save(path)
    answers = iter(["cancel"])
    assert tab.save() is False and len(asked) == 4
    tab.document._modified = False


def test_unexpected_errors_do_not_pile_up_dialogs(qapp, monkeypatch):
    """Un fallo que se repite (en cada repintado, por ejemplo) enseña un aviso, no una cascada."""
    from blackpdf.ui import errors

    shown = []
    monkeypatch.setattr(errors, "show_error", lambda parent, exc, context="": shown.append(str(exc)))
    monkeypatch.setitem(errors._crash, "until", 0.0)
    previous = sys.excepthook
    try:
        errors.install_excepthook()
        for number in range(5):
            sys.excepthook(RuntimeError, RuntimeError(f"fallo {number}"), None)
        assert shown == ["fallo 0"], "los siguientes solo van al registro"
        monkeypatch.setitem(errors._crash, "until", 0.0)  # pasada la pausa, se vuelve a avisar
        sys.excepthook(RuntimeError, RuntimeError("otro"), None)
        assert shown == ["fallo 0", "otro"]
    finally:
        sys.excepthook = previous


def test_unsaved_changes_survive_an_unexpected_close(qapp, window, tmp_path, monkeypatch):
    """Con cambios sin guardar queda una copia; si la aplicación se cierra de golpe, al volver se ofrece."""
    from blackpdf.core import recovery as core_recovery
    from blackpdf.ui import recovery as recovery_module
    from blackpdf.ui.recovery import Recovery

    base = tmp_path / "recuperacion"
    mine = Recovery(base)
    monkeypatch.setattr(recovery_module, "_recovery", mine)
    path = tmp_path / "informe.pdf"
    build_pdf(3).save(path)
    window.open_files([str(path)])
    pump(qapp, 0.4)
    tab = window.current_tab()

    # Sin cambios no hay copia; a media edición, tampoco (no se para la ventana mientras se trabaja).
    assert tab._autosave() is False and not mine.folder.exists()
    tab.rotate_pages(90, [0])
    assert tab._autosave() is False, "acaba de editar: se espera a que pare un momento"
    tab._last_edit -= 60
    assert tab._autosave() is True
    copies = core_recovery.entries(mine.folder)
    assert [(c.name, c.path) for c in copies] == [("informe.pdf", str(path))]
    assert tab._autosave() is False, "sin cambios nuevos no se vuelve a escribir"

    # Quien edita sin parar no tiene nunca ocho segundos de calma: pasado un minuto, la copia se hace igual.
    tab.rotate_pages(90, [1])
    assert tab._autosave() is False, "recién editado, todavía no"
    tab._uncopied_since -= 61
    assert tab._autosave() is True, "pero no se queda sin copia por no parar"
    tab.rotate_pages(270, [1])

    # Un cambio que se funde con el paso anterior (lo que hace el asistente, un deslizador) no añade un paso
    # de deshacer, pero es otro contenido: la copia se renueva.
    position = tab.document.history.position
    tab.document.edit("Girar", lambda doc: doc[2].set_rotation(180), [2], merge=("prueba", 1))
    tab.document.edit("Girar", lambda doc: doc[2].set_rotation(270), [2], merge=("prueba", 1))
    assert tab.document.history.position == position + 1
    tab._last_edit -= 60
    assert tab._autosave() is True
    tab.document.edit("Girar", lambda doc: doc[2].set_rotation(0), [2], merge=("prueba", 1))
    assert tab.document.history.position == position + 1, "mismo paso de deshacer"
    tab._last_edit -= 60
    assert tab._autosave() is True, "pero la copia no puede quedarse con lo de antes"
    stored = pymupdf.open("pdf", core_recovery.read(core_recovery.entries(mine.folder)[0]))
    assert [stored[i].rotation for i in range(3)] == [90, 0, 0]

    # Si la copia no se puede escribir (disco lleno), no se da por hecha: se vuelve a intentar al cabo de un rato.
    def full_disk(*_args, **_kwargs):
        raise OSError(28, "sin sitio")

    real_store = core_recovery.store
    tab.rotate_pages(90, [2])
    tab._last_edit -= 60
    monkeypatch.setattr(core_recovery, "store", full_disk)
    assert tab._autosave() is False
    monkeypatch.setattr(core_recovery, "store", real_store)
    assert tab._autosave() is False, "no enseguida: con el disco lleno sería copiar el documento cada 15 segundos"
    tab._recovery_retry = 0.0
    assert tab._autosave() is True, "pasado un rato, con sitio, la copia se pone al día"
    stored = pymupdf.open("pdf", core_recovery.read(core_recovery.entries(mine.folder)[0]))
    assert [stored[i].rotation for i in range(3)] == [90, 0, 90]
    tab.rotate_pages(270, [2])

    # Al guardar, la copia sobra.
    assert tab.save()
    assert core_recovery.entries(mine.folder) == []

    # Otro cambio, copia... y la aplicación «se cae»: otra ejecución encuentra la copia y la ofrece.
    tab.rotate_pages(90, [1])
    tab._autosave(force=True)
    assert len(core_recovery.entries(mine.folder)) == 1
    mine._lock.unlock()  # un proceso muerto ya no sostiene su cerrojo
    later = Recovery(base)
    monkeypatch.setattr(recovery_module, "_recovery", later)
    found = later.abandoned()
    assert [entry.name for entry in found] == ["informe.pdf"]
    assert window.recover_unsaved(answer="later") == 0 and len(later.abandoned()) == 1, "se puede dejar para luego"
    count = len(window.document_tabs())
    assert window.recover_unsaved(answer="recover") == 1
    pump(qapp, 0.3)
    recovered = window.current_tab()
    assert len(window.document_tabs()) == count + 1 and recovered is not tab
    assert recovered.document.display_name == "informe (recuperado).pdf" and not recovered.document.path
    assert recovered.document.is_modified, "se abre sin guardar: no pisa el original"
    assert [recovered.document.doc[i].rotation for i in range(3)] == [90, 90, 0], "con los cambios que no se guardaron"
    assert later.abandoned() == [] and not mine.folder.exists(), "la copia vieja ya no se ofrece"
    assert len(core_recovery.entries(later.folder)) == 1, "y lo recuperado sigue protegido hasta que se guarde"

    # Una copia que no se puede abrir no se borra (se vuelve a ofrecer), y no impide recuperar las demás.
    crashed = Recovery(base)
    crashed.store("buena", build_pdf(2).tobytes(), "buena.pdf", "")
    crashed.store("rota", b"esto no es un PDF", "rota.pdf", "")
    crashed._lock.unlock()
    count = len(window.document_tabs())
    assert window.recover_unsaved(answer="recover") == 1
    pump(qapp, 0.3)
    assert len(window.document_tabs()) == count + 1
    assert [entry.name for entry in core_recovery.entries(crashed.folder)] == ["rota.pdf"], "la ilegible sigue ahí"
    window.current_tab().document._modified = False
    window.close_current_tab()
    pump(qapp, 0.2)

    # Si lo recuperado no consigue su copia nueva, la vieja no se borra hasta que la consiga o se guarde.
    again = Recovery(base)
    again.store("doc", build_pdf(2).tobytes(), "pendiente.pdf", "")
    again._lock.unlock()
    monkeypatch.setattr(core_recovery, "store", full_disk)
    assert window.recover_unsaved(answer="recover") == 1
    pump(qapp, 0.3)
    pending = window.current_tab()
    assert "pendiente.pdf" in [entry.name for entry in core_recovery.entries(again.folder)], "sin copia nueva, no se pierde la vieja"
    monkeypatch.setattr(core_recovery, "store", real_store)
    assert pending._autosave(force=True) is True
    assert not again.folder.exists() or core_recovery.entries(again.folder) == [], "ya tiene la suya: la vieja sobra"
    pending.document._modified = False
    window.close_current_tab()
    pump(qapp, 0.2)

    # Descartar borra las copias; cerrar una pestaña a sabiendas, la suya.
    stale = Recovery(base)
    stale.store("x1", build_pdf(1).tobytes(), "otro.pdf", "")
    stale._lock.unlock()
    assert window.recover_unsaved(answer="discard") == 0 and later.abandoned() == [] and not stale.folder.exists()
    recovered.document._modified = False
    window.close_current_tab()
    pump(qapp, 0.2)
    assert core_recovery.entries(later.folder) == []
    tab.document._modified = False


def test_a_document_opened_in_a_narrow_window_keeps_readable_pages(qapp, window, tmp_path):
    """Con los comentarios recordados como abiertos y poca ventana, al abrir no se quedan los dos paneles."""
    from blackpdf.ui.document_tab import MIN_SIDE_VIEW
    from blackpdf.ui.settings import settings

    path = tmp_path / "doc.pdf"
    build_pdf(3).save(path)
    window.resize(900, 640)
    settings().comments_visible = True
    settings().sidebar_visible = True
    try:
        window.open_files([str(path)])
        pump(qapp, 0.9)
        tab = window.current_tab()
        left, view, right = tab.splitter.sizes()[:3]
        assert right > 200 and left == 0 and view >= MIN_SIDE_VIEW, (left, view, right)
        assert settings().sidebar_visible, "la preferencia no cambia: el izquierdo vuelve al cerrar el derecho"
        tab.set_comments_visible(False)
        pump(qapp, 0.7)
        assert tab.splitter.sizes()[0] > 150
    finally:
        settings().comments_visible = False
        settings().sidebar_visible = True


def test_panels_come_back_after_organizing_or_dragging_the_divider(qapp, window, tmp_path):
    """El panel izquierdo que se apartó vuelve también por estos dos caminos, no solo con los botones."""
    from blackpdf.ui.settings import settings

    path = tmp_path / "doc.pdf"
    build_pdf(3).save(path)
    settings().comments_visible = True
    settings().sidebar_visible = True
    try:
        # Cerrar el panel de la derecha arrastrando su divisor.
        window.resize(900, 640)
        window.open_files([str(path)])
        pump(qapp, 0.9)
        tab = window.current_tab()
        assert tab.splitter.sizes()[0] == 0 and tab._sidebar_hidden_for_right
        sizes = tab.splitter.sizes()
        tab.splitter.setSizes([0, sum(sizes), 0, 0])
        tab._sidebar_resized(0, 2)  # lo que avisa el divisor al soltarlo plegado
        pump(qapp, 0.7)
        assert tab.splitter.sizes()[0] > 150 and tab.sidebar_button.isChecked() and not tab._comments_shown

        # Entrar y salir de Organizar con una herramienta con vista previa abierta.
        window.resize(1320, 700)
        pump(qapp, 0.3)
        tab.set_comments_visible(True)
        pump(qapp, 0.7)
        if not tab._sidebar_open():
            tab.toggle_sidebar()
            pump(qapp, 0.6)
        tab.start_live_tool("watermark")
        pump(qapp, 0.8)
        assert tab.splitter.sizes()[0] == 0, "la herramienta aparta las miniaturas para dejar sitio"
        tab.set_organize_mode(True)
        pump(qapp, 0.5)
        tab.set_organize_mode(False)
        pump(qapp, 0.8)
        assert tab.live_panel is None and tab.splitter.sizes()[0] > 150, "al volver, las miniaturas están"
    finally:
        settings().comments_visible = False
        settings().sidebar_visible = True


def test_a_document_that_fits_again_after_undo_gets_its_copy(qapp, opened):
    """El tamaño que decide si un documento deja copia es el de lo que hay ahora, también tras deshacer."""
    _, tab, _ = opened
    doc = tab.document
    limit = len(doc.recovery_bytes()) * 4

    def grow(pdf):
        page = pdf.new_page()
        page.insert_image(page.rect, pixmap=pymupdf.Pixmap(pymupdf.csGRAY, 300, 300, os.urandom(300 * 300), False))

    doc.edit("Crecer", grow, None)
    assert len(doc.recovery_bytes(limit)) > limit, "la primera vez se copia: aún no se sabe lo que ocupa"
    assert doc.recovery_bytes(limit) is None, "demasiado grande: ya ni se copia"
    doc.undo()
    assert doc.recovery_bytes(limit) is not None, "vuelve a caber: vuelve a tener copia"
    doc.redo()
    assert doc.recovery_bytes(limit) is None
    doc.undo()
    doc._modified = False


def test_the_recovery_names_and_folder_problems(qapp, tmp_path):
    from blackpdf.ui.recovery import Recovery, recovered_name

    once = recovered_name("informe.pdf")
    assert once == "informe (recuperado).pdf" and recovered_name(once) == once, "la marca no se apila"
    blocked = tmp_path / "ocupado"
    blocked.write_text("no es una carpeta", encoding="utf-8")
    assert Recovery(blocked).store("doc", b"%PDF-x", "a.pdf", "") is False, "sin carpeta no hay copia, pero tampoco un fallo"


def test_the_recovery_question_can_be_left_for_later(qapp, window, tmp_path):
    """Esc o cerrar el aviso lo deja para otro momento: antes había que elegir entre abrirlo todo o perderlo."""
    from PySide6.QtCore import QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QMessageBox

    from blackpdf.core.recovery import Recovered
    from blackpdf.ui.recovery import ask_to_recover

    entry = Recovered(tmp_path, "doc", "informe.pdf", "", 0.0)
    seen = {}

    def press_escape():
        boxes = [widget for widget in QApplication.topLevelWidgets() if isinstance(widget, QMessageBox) and widget.isVisible()]
        try:
            seen["escape"] = boxes[0].escapeButton() is not None
            seen["buttons"] = len(boxes[0].buttons())
            QTest.keyClick(boxes[0], Qt.Key.Key_Escape)
        finally:
            for box in boxes:
                if box.isVisible():
                    seen["stuck"] = True
                    box.done(0)  # que la prueba no se quede esperando si Esc no ha hecho nada

    QTimer.singleShot(200, press_escape)
    assert ask_to_recover(window, [entry]) == "later"
    assert seen == {"escape": True, "buttons": 3}


def test_clearing_recents_forgets_the_last_session_too(qapp, tmp_path):
    from blackpdf.ui import settings as settings_module
    from blackpdf.ui.settings import settings

    kept = tmp_path / "informe.pdf"
    build_pdf(1).save(kept)
    attachment = settings_module.attachments_folder() / "adjunto-de-prueba.pdf"
    attachment.parent.mkdir(parents=True, exist_ok=True)
    build_pdf(1).save(attachment)
    try:
        settings().set_session_paths([str(kept), str(attachment)])
        assert settings().session_paths() == [str(kept)], "la copia temporal de un adjunto no es parte de la sesión"
        settings().clear_recents()
        assert settings().session_paths() == [], "borrar la lista no deja la última sesión a la vista"
    finally:
        settings().set_session_paths([])
        attachment.unlink(missing_ok=True)


def test_suggested_output_name_follows_the_interface_language(qapp):
    """El sufijo del nombre propuesto («_comprimido») sale en el idioma de la interfaz, no siempre en español."""
    from PySide6.QtCore import QTranslator

    from blackpdf.ui import theme
    from blackpdf.ui.dialogs.convert import CompressDialog
    from blackpdf.ui.dialogs.organize import MergeDialog

    dialog = CompressDialog()
    try:
        assert dialog.suffix_text() == "comprimido" and MergeDialog.output_suffix == "unido"
        translator = QTranslator()
        assert translator.load(str(theme.RESOURCES / "i18n" / "blackpdf_en.qm"))
        qapp.installTranslator(translator)
        try:
            assert dialog.suffix_text() == "compressed"
        finally:
            qapp.removeTranslator(translator)
        assert dialog.suffix_text() == "comprimido"
    finally:
        dialog.deleteLater()
