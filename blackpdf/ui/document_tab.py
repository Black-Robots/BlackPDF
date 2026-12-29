"""Pestaña de documento: barra de herramientas, panel lateral y visor."""

from __future__ import annotations

import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import pymupdf
from PySide6.QtCore import (
    QAbstractAnimation,
    QEasingCurve,
    QFileSystemWatcher,
    QPoint,
    QPointF,
    QRect,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import QActionGroup, QCursor, QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMenu,
    QMessageBox,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QToolButton,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from ..core import pages as core_pages
from ..core import recovery as core_recovery
from ..core.errors import BlackPdfError, WrongPasswordError
from ..core.document import document_info, is_pdf_file, needs_password, open_pdf
from ..core.ranges import format_page_ranges
from . import formatting, icons, tasks, theme
from .annotation_bar import OPTIONS_SPACE, TOOL_SHORTCUTS, AnnotationBar
from .dialogs.common import PropertiesDialog, ask_password, confirm_discard, confirm_unapplied
from .dialogs.signature import SignatureDialog
from .document import PdfDocument
from .errors import show_crash, show_error
from .interaction import (
    STYLED_TOOLS,
    MeasureTool,
    NoteTool,
    PlaceRectTool,
    RedactTool,
    SelectTool,
    SignatureTool,
    StampTool,
    TextTool,
    create_tool,
)
from .keys import shortcut_text
from .attachments import AttachmentsPanel
from .layers import LayersPanel
from .live_tools import LIVE_TOOLS, PANEL_WIDTH, LiveToolPanel
from .comments import CommentsPanel
from .assistant import AssistantPanel
from .outline import OutlinePanel
from .recovery import recovery
from .selection_bar import SelectionBar
from .printing import print_document
from .render import PageRenderer
from .search import SearchBar, SearchController
from .split_view import SplitPane
from .settings import settings
from .thumbnails import OrganizerView, ThumbnailModel, ThumbnailView
from .viewer import PdfViewer
from .widgets import (
    SHADOW_TOP,
    AutoStack,
    Button,
    IconButton,
    SectionLabel,
    SegmentedControl,
    SplitButton,
    Toast,
    ask_save_path,
    open_filter,
    pdf_filter,
    separator,
    shortcut_hints,
)

BUSY_PAGES = 20
"""Con una selección de más páginas, copiarla o marcarla enseña el cursor de espera."""

MIN_LIVE_VIEW = 520
"""Ancho mínimo para las páginas con el panel de una herramienta en directo abierto."""
MIN_SIDE_VIEW = 420
"""Ancho mínimo que debe quedarle a las páginas con el panel de la derecha abierto; si no, se aparta el izquierdo."""
RECOVERY_CHECK_MS = 15000
"""Cada cuánto se mira si hay cambios nuevos que copiar para recuperarlos tras un cierre inesperado."""
RECOVERY_IDLE = 8.0
"""Segundos sin editar antes de hacer esa copia (copiar el documento detiene la ventana un instante)."""
RECOVERY_MAX_WAIT = 60.0
"""Pero nunca más de esto con cambios sin copiar: quien trabaja sin pausas (corrigiendo un examen, por ejemplo)
no dejaba ninguna copia."""
RECOVERY_RETRY = 120.0
"""Tras una copia que no se ha podido escribir (disco lleno), cuánto se espera para volver a intentarlo."""

ZOOM_PRESETS = (50, 75, 100, 125, 150, 200, 300, 400, 800, 1600)




class ViewerArea(QWidget):
    """Contenedor del visor con widgets flotantes encima."""

    def __init__(self, viewer: PdfViewer, parent=None):
        super().__init__(parent)
        self.viewer = viewer
        viewer.setParent(self)
        self.annotation_bar: AnnotationBar | None = None
        self.search_bar: SearchBar | None = None

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.viewer.setGeometry(self.rect())
        self.layout_overlays()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.layout_overlays()

    def layout_overlays(self, animate: bool = False) -> None:
        # isHidden y no isVisible: con la pestaña aún sin mostrar, isVisible es falso y la barra se quedaba
        # donde estuviera (pegada a la izquierda) hasta cerrarla y abrirla.
        drawing = self.annotation_bar is not None and not self.annotation_bar.isHidden()
        searching = self.search_bar is not None and not self.search_bar.isHidden()
        search_width = 0
        if searching:
            self.search_bar.adjustSize()
            search_width = min(max(self.search_bar.sizeHint().width(), 408), self.width() - 4)
            self.search_bar.resize(search_width, self.search_bar.height())
        side_by_side = False
        if drawing:
            bar = self.annotation_bar
            # La búsqueda siempre arriba a la derecha: la barra de dibujo se aparta a su izquierda si caben las dos
            # (compactándose y recogiendo los colores de la franja si hace falta).
            right = self.width() - search_width - 10 - 12
            if searching:
                bar.set_compact(bar.full_width() > right)
                side_by_side = bar.needed_width(right) <= right
            if not side_by_side:
                bar.set_compact(bar.full_width() > self.width() - 32)
            bar.place(self.width() - 14, 12, animate, right=right if side_by_side else None)
        if searching:
            top = 12
            if drawing and not side_by_side:
                top = self.annotation_bar.bottom() + 10  # sin sitio al lado (ventana estrecha): debajo
            self.search_bar.move(self.width() - search_width - 10, top - SHADOW_TOP)


class SignatureBanner(QFrame):
    """Barra bajo la barra de herramientas con el estado de las firmas digitales."""

    detailsRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("SignatureBanner")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 8, 10, 8)
        layout.setSpacing(10)
        self.icon = QLabel(self)
        layout.addWidget(self.icon)
        self.text = QLabel(self)
        self.text.setWordWrap(True)
        layout.addWidget(self.text, 1)
        self.details = Button(self.tr("Ver firmas"), "ghost", "file-badge", self)
        self.details.clicked.connect(self.detailsRequested)
        layout.addWidget(self.details)
        self.hide()

    def show_state(self, level: str, icon_name: str, text: str, details: bool = True) -> None:
        from .dialogs.certificate import ROLE_FOR_LEVEL

        self.setProperty("level", level)
        self.style().unpolish(self)
        self.style().polish(self)
        role = ROLE_FOR_LEVEL.get(level, icons.ROLE_MUTED)
        self.icon.setPixmap(icons.pixmap(icon_name, 18, role, self.devicePixelRatioF()))
        self.text.setText(text)
        self.details.setVisible(details)
        self.show()


class NoticeBanner(QFrame):
    """Barra de aviso bajo la barra de herramientas, con una acción y una X para cerrarla."""

    actionRequested = Signal()

    def __init__(self, action: str, icon_name: str, parent=None):
        super().__init__(parent)
        self.setObjectName("SignatureBanner")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 8, 10, 8)
        layout.setSpacing(10)
        self.icon = QLabel(self)
        layout.addWidget(self.icon)
        self.text = QLabel(self)
        self.text.setWordWrap(True)
        layout.addWidget(self.text, 1)
        self.action = Button(action, "ghost", icon_name, self)
        self.action.clicked.connect(self.actionRequested)
        layout.addWidget(self.action)
        close = IconButton("x", self.tr("Cerrar"), self, size=26, icon_size=14)
        close.clicked.connect(self.hide)
        layout.addWidget(close)
        self.hide()

    def show_message(self, level: str, icon_name: str, text: str) -> None:
        from .dialogs.certificate import ROLE_FOR_LEVEL

        self.setProperty("level", level)
        self.style().unpolish(self)
        self.style().polish(self)
        self.icon.setPixmap(icons.pixmap(icon_name, 18, ROLE_FOR_LEVEL.get(level, icons.ROLE_MUTED),
                                         self.devicePixelRatioF()))
        self.text.setText(text)
        self.show()


class DocumentTab(QWidget):
    titleChanged = Signal()
    toolRequested = Signal(str, dict)
    openRequested = Signal(list)
    fullscreenRequested = Signal()

    def __init__(self, document: PdfDocument, parent=None):
        super().__init__(parent)
        self.document = document
        self.renderer = PageRenderer(document, self)
        self.viewer = PdfViewer(document, self.renderer)
        self.viewer.set_page_layout(settings().page_layout)
        self._tools: dict[str, object] = {}
        self._tool_name = "select"
        self._menu_pages: list[int] | None = None
        """Las páginas del menú del botón derecho mientras está abierto (para sus acciones de página)."""
        self._sidebar_width = settings().sidebar_width
        self._comments_width = settings().comments_width
        self._comments_shown = settings().comments_visible

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.toolbar = self._build_toolbar()
        root.addWidget(self.toolbar)
        self.signature_banner = SignatureBanner(self)
        self.signature_banner.detailsRequested.connect(self.show_signatures)
        root.addWidget(self.signature_banner)
        self.repair_banner = SignatureBanner(self)
        root.addWidget(self.repair_banner)
        self.disk_banner = NoticeBanner(self.tr("Recargar"), "refresh-cw", self)
        self.disk_banner.actionRequested.connect(self.reload_from_disk)
        root.addWidget(self.disk_banner)
        self.form_banner = NoticeBanner(self.tr("Quitar el resaltado"), "highlighter", self)
        self.form_banner.actionRequested.connect(lambda: self.set_form_highlight(not settings().form_highlight))
        root.addWidget(self.form_banner)
        if document.repaired:
            # MuPDF lo ha reconstruido al abrirlo: puede que falten páginas, y si se guarda se perderían.
            self.repair_banner.show_state("warning", "triangle-alert", self.tr(
                "Este archivo estaba dañado y BlackPDF lo ha reparado al abrirlo: puede que falten páginas o "
                "partes. Guarda una copia con otro nombre antes de cambiar el original."), details=False)
        self._signatures: list = []
        # Si otro programa cambia el archivo, se recarga (o se avisa, si hay cambios sin guardar).
        self._watcher = QFileSystemWatcher(self)
        self._disk_timer = QTimer(self)
        self._disk_timer.setSingleShot(True)
        self._disk_timer.setInterval(700)  # quien escribe suele hacerlo en varios pasos
        self._disk_timer.timeout.connect(self._check_disk)
        self._watcher.fileChanged.connect(lambda _path: self._disk_timer.start())
        self._disk_stamp: tuple[int, int] | None = None
        self._pending_stamp: tuple[int, int] | None = None
        # El vigilante no se entera en algunas carpetas de red ni de quien borra y vuelve a crear el archivo:
        # además, un vistazo ligero (solo la fecha y el tamaño) cada pocos segundos.
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(2500)
        self._poll_timer.timeout.connect(self._check_disk)
        self._poll_timer.start()
        self._watch_file()
        document.pathChanged.connect(lambda _path: self._watch_file())
        # La posición de lectura se guarda poco después de dejar de moverse, no solo al cerrar.
        self._position_timer = QTimer(self)
        self._position_timer.setSingleShot(True)
        self._position_timer.setInterval(2000)
        self._position_timer.timeout.connect(self.remember_position)
        self.viewer.verticalScrollBar().valueChanged.connect(lambda _value: self._position_timer.start())
        self._signature_task = None

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter.setChildrenCollapsible(True)
        self.splitter.setHandleWidth(1)
        self.sidebar = self._build_sidebar()
        self.area = ViewerArea(self.viewer)
        self.organizer_panel = self._build_organizer()
        self.view_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.view_splitter.setHandleWidth(1)
        self.view_splitter.setChildrenCollapsible(False)
        self.view_splitter.addWidget(self.area)
        self.split_pane: SplitPane | None = None
        self.documents_provider = None
        self.view_stack = AutoStack(self)
        self.view_stack.addWidget(self.view_splitter)
        self.view_stack.addWidget(self.organizer_panel)
        self._organizing = False
        self._sidebar_before_organize = True
        self.comments_frame = self._build_comments_panel()
        self.splitter.addWidget(self.sidebar)
        self.splitter.addWidget(self.view_stack)
        self.splitter.addWidget(self.comments_frame)
        # El panel de las herramientas con vista previa en directo (números de página, marca de agua...).
        self.live_frame = QFrame(self)
        live_layout = QVBoxLayout(self.live_frame)
        live_layout.setContentsMargins(0, 0, 0, 0)
        self.live_panel: LiveToolPanel | None = None
        self._presentation = None
        self._closing_live = False
        self._sidebar_hidden_for_live = False
        self._sidebar_hidden_for_right = False
        self._room_checked = False
        self._comments_hidden_for_live = False
        self.splitter.addWidget(self.live_frame)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setStretchFactor(2, 0)
        self.splitter.setStretchFactor(3, 0)
        self.splitter.splitterMoved.connect(self._sidebar_resized)
        root.addWidget(self.splitter, 1)

        self.search_controller = SearchController(document, self.viewer, self)
        self.search_bar = SearchBar(self.search_controller, self.area)
        self.search_bar.hide()
        self.search_bar.closed.connect(self.viewer.setFocus)
        self.search_bar.closed.connect(lambda: self.search_button.setChecked(False))
        self.search_bar.redactRequested.connect(self.redact_search_results)
        self.search_bar.resized.connect(lambda: self.area.layout_overlays())
        self.search_bar.closed.connect(lambda: self.area.layout_overlays())  # la barra de dibujo vuelve al centro
        self.search_bar.ocrRequested.connect(lambda: self.request_tool("ocr"))
        self.area.search_bar = self.search_bar

        self.annotation_bar = AnnotationBar(self.area)
        self.annotation_bar.toolSelected.connect(self.toggle_tool)
        self.annotation_bar.styleChanged.connect(self._style_changed)
        self.annotation_bar.stampChanged.connect(self._stamp_changed)
        self.annotation_bar.measureModeChanged.connect(self._measure_mode_changed)
        self.annotation_bar.scaleRequested.connect(self._open_scale_popup)
        self.area.annotation_bar = self.annotation_bar
        self.annotation_bar.setVisible(settings().annotation_bar_visible)
        self.annotate_button.setChecked(not self.annotation_bar.isHidden())

        self._sidebar_anim = QVariantAnimation(self)
        self._sidebar_anim.setDuration(theme.ANIMATION_MS)
        self._sidebar_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._sidebar_anim.valueChanged.connect(self._apply_sidebar_width)
        self._sidebar_anim.finished.connect(lambda: self._panel_animation_done(self.sidebar, left=True))
        self._comments_anim = QVariantAnimation(self)
        self._comments_anim.setDuration(theme.ANIMATION_MS)
        self._comments_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._comments_anim.valueChanged.connect(lambda width: self._set_panel_widths(right=width))
        self._comments_anim.finished.connect(lambda: self._panel_animation_done(self.comments_frame, left=False))
        self._live_anim = QVariantAnimation(self)
        self._live_anim.setDuration(theme.ANIMATION_MS)
        self._live_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._live_anim.valueChanged.connect(lambda width: self._set_panel_widths(live=width))
        self._live_anim.finished.connect(self._live_animation_done)
        self._live_timer = QTimer(self)
        self._live_timer.setSingleShot(True)
        self._live_timer.setInterval(80)
        self._live_timer.timeout.connect(self._refresh_live_preview)

        self.viewer.zoomChanged.connect(self._on_zoom)
        self.viewer.currentPageChanged.connect(self._on_page)
        # Acciones rápidas junto al texto recién seleccionado; se quitan al deseleccionar, desplazar o ampliar.
        self.selection_bar = SelectionBar(self.viewer.viewport())
        self.selection_bar.copyRequested.connect(lambda: (self.copy(), self.selection_bar.hide()))
        self.selection_bar.markupRequested.connect(
            lambda kind: (self.selection_bar.hide(), self._markup_selection(kind), self.viewer.clear_selection()))
        self.selection_bar.bookmarkRequested.connect(lambda: (self.selection_bar.hide(), self.add_bookmark()))
        self.selection_bar.askRequested.connect(lambda: (self.selection_bar.hide(), self.show_assistant()))
        self.viewer.selectionFinished.connect(
            lambda point: self.selection_bar.show_near(point, self.viewer.top_inset))
        self.viewer.selectionChanged.connect(lambda has: None if has else self.selection_bar.hide())
        self.viewer.zoomChanged.connect(lambda _zoom: self.selection_bar.hide())
        self.viewer.verticalScrollBar().valueChanged.connect(lambda _value: self.selection_bar.hide())
        self.viewer.horizontalScrollBar().valueChanged.connect(lambda _value: self.selection_bar.hide())
        self.document.changed.connect(lambda _pages: self.selection_bar.hide())
        # Cada página de un juego de planos puede tener su escala.
        self.viewer.currentPageChanged.connect(
            lambda _page: self._update_measure_bar() if self._tool_name == "measure" else None)
        self.viewer.fitModeChanged.connect(self._on_fit_mode)
        self.viewer.pageLayoutChanged.connect(self._on_view_mode)
        self.viewer.viewRotationChanged.connect(self._on_view_mode)
        self.viewer.contextMenuRequested.connect(self._viewer_menu)
        self.viewer.modelRequested.connect(self.open_model)
        self._model_windows: dict[int, QWidget] = {}
        document.historyChanged.connect(self._update_actions)
        document.modifiedChanged.connect(lambda _: self.titleChanged.emit())
        # Copia de recuperación: con cambios sin guardar y un rato sin editar, queda una copia por si la
        # aplicación se cierra de golpe; al guardar (o deshacer hasta lo guardado) o cerrar, se borra.
        self._recovery_key = uuid.uuid4().hex[:12]
        # Qué versión del documento tiene ya su copia. Se cuenta cada cambio, no el paso de deshacer: varios
        # cambios seguidos se funden en un mismo paso (todo lo que hace el asistente en una petición, un
        # deslizador), y deshacer y hacer otra cosa deja el mismo número de pasos con otro contenido.
        self._revision = 0
        self._recovery_revision: int | None = None
        self._recovered_from = None  # la copia de la que viene, si aún no hay una nueva que la sustituya
        self._last_edit = 0.0
        self._uncopied_since: float | None = None  # desde cuándo hay cambios que aún no están en la copia
        self._recovery_retry = 0.0  # no reintentar antes de este momento una copia que ha fallado
        document.changed.connect(self._note_change)
        document.historyChanged.connect(self._note_change)
        document.modifiedChanged.connect(lambda modified: None if modified else self._drop_recovery())
        self._recovery_timer = QTimer(self)
        self._recovery_timer.setInterval(RECOVERY_CHECK_MS)
        self._recovery_timer.timeout.connect(self._autosave)
        self._recovery_timer.start()
        document.pathChanged.connect(lambda _: self.titleChanged.emit())
        document.changed.connect(self._on_document_changed)
        document.changed.connect(lambda _pages: self._live_document_changed())

        self.set_tool("select")
        self._announce_form()
        self.set_night_mode(settings().night_mode)
        self._install_shortcuts()
        self._update_actions()
        self._on_page(0)
        self._on_zoom(self.viewer.zoom)
        self._on_fit_mode(self.viewer.fit_mode)
        self._on_view_mode()
        QTimer.singleShot(0, self._initial_layout)
        QTimer.singleShot(150, self._check_signatures)
        QTimer.singleShot(400, self._open_initial_panel)
        document.modifiedChanged.connect(self._signed_document_modified)
        document.changed.connect(lambda _pages: self._signed_document_modified(self.document.is_modified))

    # ======================================================================
    # Construcción
    # ======================================================================
    def _button(self, icon: str, tip: str, slot, shortcut: str = "", checkable: bool = False) -> IconButton:
        text = f"{tip} ({shortcut_text(shortcut)})" if shortcut else tip
        button = IconButton(icon, text, self, checkable=checkable)
        button.clicked.connect(slot)
        return button

    def _build_toolbar(self) -> QFrame:
        bar = QFrame(self)
        bar.setObjectName("DocToolbar")
        bar.setFixedHeight(48)
        # El ancho mínimo lo gestiona _adapt_toolbar ocultando grupos: así la ventana puede estrecharse.
        bar.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(2)

        self.sidebar_button = self._button("panel-left", self.tr("Panel lateral"), self.toggle_sidebar, "F4", True)
        layout.addWidget(self.sidebar_button)
        self.organize_button = self._button("layout-grid", self.tr("Organizar páginas"), self.toggle_organize, "Ctrl+G", True)
        layout.addWidget(self.organize_button)
        self.split_button = self._button("columns-2", self.tr("Vista dividida"), self.toggle_split, "Ctrl+\\", True)
        layout.addWidget(self.split_button)
        layout.addSpacing(4)
        layout.addWidget(separator(True))
        layout.addSpacing(4)
        self.save_button = SplitButton(
            "save", f"{self.tr('Guardar')} ({shortcut_text('Ctrl+S')})", self.tr("Guardar como..."), bar
        )
        self.save_button.clicked.connect(self.save)
        self.save_button.menu.addAction(icons.icon("save"), self.tr("Guardar como..."), QKeySequence("Ctrl+Shift+S"),
                                        self.save_as)
        shortcut_hints(self.save_button.menu)
        self.undo_button = self._button("undo-2", self.tr("Deshacer"), self.undo, "Ctrl+Z")
        self.redo_button = self._button("redo-2", self.tr("Rehacer"), self.redo, "Ctrl+Y")
        layout.addWidget(self.save_button)
        layout.addSpacing(2)
        for button in (self.undo_button, self.redo_button):
            layout.addWidget(button)
        layout.addSpacing(4)
        layout.addWidget(separator(True))
        layout.addSpacing(8)

        self.page_edit = QLineEdit(bar)
        self.page_edit.setFixedWidth(52)
        self.page_edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.page_edit.setToolTip(self.tr("Ir a la página"))
        self.page_edit.returnPressed.connect(self._jump_to_page)
        layout.addWidget(self.page_edit)
        self.page_total = QLabel("", bar)
        self.page_total.setProperty("role", "muted")
        layout.addSpacing(6)
        layout.addWidget(self.page_total)
        layout.addStretch(1)

        self.zoom_out_button = self._button("zoom-out", self.tr("Alejar"), self.zoom_out, "Ctrl+-")
        layout.addWidget(self.zoom_out_button)
        self.zoom_box = QComboBox(bar)
        self.zoom_box.setEditable(True)
        self.zoom_box.setFixedWidth(112)
        self.zoom_box.setObjectName("ZoomBox")
        self.zoom_box.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        for value in ZOOM_PRESETS:
            self.zoom_box.addItem(formatting.percent(value), value / 100)
        self.zoom_box.activated.connect(lambda i: (self.leave_organize(), self.viewer.set_zoom(self.zoom_box.itemData(i))))
        self.zoom_box.lineEdit().returnPressed.connect(self._in_viewer(self._zoom_from_text))
        self.zoom_box.lineEdit().setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.zoom_box)
        self.zoom_in_button = self._button("zoom-in", self.tr("Acercar"), self.zoom_in, "Ctrl++")
        layout.addWidget(self.zoom_in_button)
        self.fit_width_button = self._button(
            "move-horizontal", self.tr("Ajustar al ancho"), self._in_viewer(lambda: self.viewer.set_fit_mode("width")), "Ctrl+1", True
        )
        self.fit_page_button = self._button(
            "scan", self.tr("Página completa"), self._in_viewer(lambda: self.viewer.set_fit_mode("page")), "Ctrl+2", True
        )
        layout.addWidget(self.fit_width_button)
        layout.addWidget(self.fit_page_button)
        self.layout_button = IconButton("file", self.tr("Modo de vista"), self)
        self.layout_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.layout_menu = QMenu(self)
        self.layout_button.setMenu(self.layout_menu)
        self._fill_layout_menu()
        layout.addWidget(self.layout_button)
        layout.addSpacing(4)
        self._rotate_separator = separator(True)
        layout.addWidget(self._rotate_separator)
        layout.addSpacing(4)
        self.rotate_left_button = self._button("rotate-ccw", self.tr("Girar a la izquierda"), lambda: self.rotate_pages(-90), "Ctrl+Shift+L")
        self.rotate_right_button = self._button("rotate-cw", self.tr("Girar a la derecha"), lambda: self.rotate_pages(90), "Ctrl+Shift+R")
        layout.addWidget(self.rotate_left_button)
        layout.addWidget(self.rotate_right_button)
        layout.addStretch(1)

        self.annotate_button = self._button("pen-line", self.tr("Barra de anotación"), self.toggle_annotation_bar, "Ctrl+E", True)
        self.comments_button = self._button("message-square", self.tr("Comentarios"), self.toggle_comments, "", True)
        self.assistant_button = self._button("sparkles", self.tr("Asistente de IA"), self.toggle_assistant, "Ctrl+I", True)
        # Solo con adjuntos: así no se olvidan aunque el panel lateral esté cerrado.
        self.attachments_button = self._button("paperclip", self.tr("Archivos adjuntos"), self.toggle_attachments)
        self.attachments_button.setVisible(False)
        self.search_button = self._button("search", self.tr("Buscar"), self.toggle_find, "Ctrl+F", True)
        self.night_button = self._button("moon", self.tr("Modo noche"), lambda: self.set_night_mode(not self.viewer.night_mode), "Ctrl+M", True)
        self.fullscreen_button = self._button("expand", self.tr("Pantalla completa"), self.fullscreenRequested.emit, "F11")
        for button in (self.annotate_button, self.comments_button, self.assistant_button, self.attachments_button,
                       self.search_button, self.night_button, self.fullscreen_button):
            layout.addWidget(button)
        layout.addSpacing(4)
        layout.addWidget(separator(True))
        layout.addSpacing(4)

        self.tools_button = IconButton("wrench", self.tr("Herramientas"), self, text=self.tr("Herramientas"))
        self.tools_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.tools_menu = QMenu(self)
        self.tools_button.setMenu(self.tools_menu)
        layout.addWidget(self.tools_button)

        self.more_button = IconButton("ellipsis", self.tr("Más opciones"), self)
        self.more_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.more_menu = QMenu(self)
        self.more_button.setMenu(self.more_menu)
        self._fill_more_menu()
        layout.addWidget(self.more_button)
        return bar

    LAYOUT_ICONS = {"single": "file", "two": "book-open", "book": "book-text"}

    def _fill_layout_menu(self) -> None:
        menu = self.layout_menu
        group = QActionGroup(self)
        self._layout_actions = {}
        for key, text in (("single", self.tr("Una página")), ("two", self.tr("Dos páginas")),
                          ("book", self.tr("Dos páginas con portada"))):
            action = menu.addAction(icons.icon(self.LAYOUT_ICONS[key]), text, lambda k=key: self.set_page_layout(k))
            action.setCheckable(True)
            group.addAction(action)
            self._layout_actions[key] = action
        menu.addSeparator()
        menu.addAction(icons.icon("rotate-cw"), self.tr("Girar la vista a la derecha"), lambda: self.rotate_view(90))
        menu.addAction(icons.icon("rotate-ccw"), self.tr("Girar la vista a la izquierda"), lambda: self.rotate_view(-90))
        self._unrotate_action = menu.addAction(self.tr("Quitar el giro de la vista"), lambda: self.rotate_view(None))
        menu.addSeparator()
        menu.addAction(icons.icon("presentation"), self.tr("Presentación"), QKeySequence("F5"), self.present)
        shortcut_hints(menu)
        menu.aboutToShow.connect(self._update_layout_menu)

    def _update_layout_menu(self) -> None:
        self._layout_actions[self.viewer.page_layout].setChecked(True)
        self._unrotate_action.setVisible(self.viewer.view_rotation != 0)

    def set_page_layout(self, layout: str) -> None:
        """Una página, dos páginas o dos con portada; se recuerda para los documentos que se abran después."""
        self.leave_organize()
        settings().page_layout = layout
        self.viewer.set_page_layout(layout)

    def rotate_view(self, degrees: int | None) -> None:
        """Gira solo la vista (como Acrobat): el archivo no cambia. None la deja derecha."""
        self.leave_organize()
        if degrees is None:
            self.viewer.set_view_rotation(0)
        else:
            self.viewer.rotate_view(degrees)

    def _on_view_mode(self, *_args) -> None:
        self.layout_button.set_icon_name(self.LAYOUT_ICONS[self.viewer.page_layout])
        rotation = self.viewer.view_rotation
        tip = self.tr("Modo de vista")
        if rotation:
            tip += " · " + self.tr("vista girada {0}°").format(rotation)
        self.layout_button.setToolTip(tip)

    def present(self) -> None:
        """Presentación a pantalla completa desde la página actual; al salir, el visor sigue donde se terminó."""
        from .presentation import PresentationWindow

        if self.document.page_count == 0:
            return
        if self._presentation is not None:
            self._presentation.raise_()
            return
        window = PresentationWindow(self.document, self.viewer.current_page, self.viewer.view_rotation,
                                    self.window().screen())
        window.finished.connect(lambda page: self.viewer.go_to_page(page, smooth=False))
        window.finished.connect(lambda _page: setattr(self, "_presentation", None))
        self._presentation = window
        window.start()

    def _fill_more_menu(self) -> None:
        menu = self.more_menu
        menu.addAction(icons.icon("save"), self.tr("Guardar como..."), QKeySequence("Ctrl+Shift+S"), self.save_as)
        menu.addAction(icons.icon("printer"), self.tr("Imprimir..."), QKeySequence("Ctrl+P"), self.print_document)
        menu.addSeparator()
        menu.addAction(icons.icon("copy"), self.tr("Copiar texto seleccionado"), QKeySequence("Ctrl+C"), self.copy)
        menu.addAction(icons.icon("text-select"), self.tr("Seleccionar todo el texto"), QKeySequence("Ctrl+A"),
                       lambda: self.viewer.select_all_text())
        menu.addSeparator()
        menu.addAction(icons.icon("hash"), self.tr("Etiquetas de página..."), lambda: self.edit_page_labels())
        menu.addAction(icons.icon("info"), self.tr("Propiedades del documento"), QKeySequence("Ctrl+D"), self.show_properties)
        shortcut_hints(menu)

    def set_tools_menu(self, entries: list[tuple[str, str, str]]) -> None:
        """Entradas (id, icono, título) del menú Herramientas: todas a la vista, en una lista (en una pantalla
        donde no quepa, el menú se desplaza)."""
        self.tools_menu.clear()
        for tool_id, icon_name, title in entries:
            if tool_id == "-":
                self.tools_menu.addSeparator()
                continue
            action = self.tools_menu.addAction(icons.icon(icon_name), title)
            action.triggered.connect(lambda _=False, t=tool_id: self.request_tool(t))

    def _build_sidebar(self) -> QFrame:
        frame = QFrame(self)
        frame.setObjectName("Sidebar")
        frame.setMinimumWidth(0)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(10, 10, 10, 8)
        layout.setSpacing(10)
        self.sidebar_switch = SegmentedControl(
            [("pages", ""), ("outline", ""), ("layers", ""), ("attachments", "")],
            frame,
            icons_map={"pages": "layout-grid", "outline": "list-tree", "layers": "layers", "attachments": "paperclip"},
            tooltips={"pages": self.tr("Páginas"), "outline": self.tr("Índice"), "layers": self.tr("Capas"),
                      "attachments": self.tr("Archivos adjuntos")},
        )
        layout.addWidget(self.sidebar_switch)
        header = QHBoxLayout()
        header.setContentsMargins(2, 0, 2, 0)
        self.sidebar_title = SectionLabel(self.tr("Páginas"), frame)
        header.addWidget(self.sidebar_title)
        header.addStretch(1)
        self.sidebar_count = QLabel("", frame)
        self.sidebar_count.setProperty("role", "caption")
        header.addWidget(self.sidebar_count)
        layout.addLayout(header)
        self.sidebar_stack = QStackedWidget(frame)
        self.thumb_model = ThumbnailModel(self.document, self.renderer, self)
        self.thumbnails = ThumbnailView(frame, box=settings().thumbnail_size)
        self.thumbnails.boxChanged.connect(lambda box: setattr(settings(), "thumbnail_size", box))
        self.thumbnails.setModel(self.thumb_model)
        self.thumbnails.pageActivated.connect(lambda p: self.viewer.go_to_page(p))
        self.thumbnails.contextMenuAt.connect(self._thumbnail_menu)
        self.thumb_model.movePages.connect(self.move_pages)
        self.thumb_model.insertFiles.connect(self.insert_files)
        self.outline = OutlinePanel(self.document, frame)
        self.outline.targetRequested.connect(lambda page, top: self.viewer.jump_to_page(page, top or None))
        self.outline.addRequested.connect(self.add_bookmark)
        self.outline.retargetRequested.connect(
            lambda node: self.outline.retarget(node, *self._viewed_place()))
        self.viewer.currentPageChanged.connect(self.outline.set_current_page)
        self.attachments = AttachmentsPanel(self.document, frame)
        self.attachments.openFiles.connect(self.openRequested)
        self.attachments.insert3dRequested.connect(lambda path: self.insert_model_3d(path, already_attached=True))
        self.attachments.locate.connect(self._show_comment)
        self.attachments.countChanged.connect(lambda _: self._refresh_attachments_badge())
        # El número del clip se mantiene al día aunque el panel esté cerrado (adjuntar desde el menú...).
        self._badge_timer = QTimer(self)
        self._badge_timer.setSingleShot(True)
        self._badge_timer.setInterval(250)
        self._badge_timer.timeout.connect(self._refresh_attachments_badge)
        self.document.changed.connect(lambda _pages: self._badge_timer.start())
        self.layers_panel = LayersPanel(self.document, frame)
        self.layers_panel.countChanged.connect(self._layers_count_changed)
        self.sidebar_switch.set_option_visible("layers", self.layers_panel.count() > 0)
        self.sidebar_stack.addWidget(self.thumbnails)
        self.sidebar_stack.addWidget(self.outline)
        self.sidebar_stack.addWidget(self.layers_panel)
        self.sidebar_stack.addWidget(self.attachments)
        layout.addWidget(self.sidebar_stack, 1)
        self.add_pdf_button = Button(self.tr("Añadir PDF"), "", "file-plus", frame)
        self.add_pdf_button.setToolTip(self.tr(
            "Añade las páginas de otro PDF o de imágenes al final. "
            "También puedes soltar archivos sobre las miniaturas."))
        self.add_pdf_button.clicked.connect(self.add_document_pages)
        layout.addWidget(self.add_pdf_button)
        self.sidebar_hint = QLabel(self.tr("Mantén pulsada una página y arrástrala para moverla"), frame)
        self.sidebar_hint.setProperty("role", "caption")
        self.sidebar_hint.setWordWrap(True)
        self.sidebar_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.sidebar_hint)
        self.sidebar_switch.changed.connect(self._sidebar_view_changed)
        self._refresh_attachments_badge()
        return frame

    def _update_sidebar_header(self) -> None:
        key = self.sidebar_switch.value()
        titles = {"pages": self.tr("Páginas"), "outline": self.tr("Índice"), "layers": self.tr("Capas"),
                  "attachments": self.tr("Adjuntos")}
        self.sidebar_title.setText(titles.get(key, "").upper())
        if key == "pages":
            self.sidebar_count.setText(str(self.document.page_count))
        elif key in ("attachments", "layers"):
            count = (self.attachments if key == "attachments" else self.layers_panel).count()
            self.sidebar_count.setText(str(count) if count else "")
        else:
            self.sidebar_count.setText("")

    def _build_comments_panel(self) -> QFrame:
        """Panel de comentarios a la derecha de las páginas, independiente del panel lateral."""
        frame = QFrame(self)
        frame.setObjectName("CommentsSidebar")
        frame.setMinimumWidth(0)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(10, 10, 10, 8)
        layout.setSpacing(10)
        header = QHBoxLayout()
        header.setContentsMargins(2, 0, 0, 0)
        header.setSpacing(6)
        self.right_title = SectionLabel(self.tr("Comentarios").upper(), frame)
        header.addWidget(self.right_title)
        header.addStretch(1)
        self.comments_count = QLabel("", frame)
        self.comments_count.setProperty("role", "caption")
        header.addWidget(self.comments_count)
        hide = IconButton("x", self.tr("Ocultar el panel"), frame, size=26, icon_size=14)
        hide.clicked.connect(lambda: self.set_comments_visible(False))
        header.addWidget(hide)
        layout.addLayout(header)
        self.comments = CommentsPanel(self.document, lambda: self.viewer.current_page, frame)
        self.comments.commentActivated.connect(self._show_comment)
        self.comments.countChanged.connect(self._comments_count_changed)
        self.comments.notePlacementRequested.connect(self._choose_note_place)
        self.comments.noteFinished.connect(self._note_finished)
        self.comments.noteColorChanged.connect(self._note_color_changed)
        # El mismo panel de la derecha enseña los comentarios o el asistente de IA.
        self.assistant = AssistantPanel(self.document, self._assistant_context, frame)
        self.assistant.pageTouched.connect(self._assistant_touched)
        # Un cuadro de texto o un campo a medio escribir se termina antes de que el asistente toque el documento.
        self.assistant.aboutToChange.connect(lambda: self.finish_editing())
        self.right_stack = QStackedWidget(frame)
        self.right_stack.addWidget(self.comments)
        self.right_stack.addWidget(self.assistant)
        self._right_mode = "comments"
        layout.addWidget(self.right_stack, 1)
        return frame

    def _set_right_mode(self, mode: str) -> None:
        """Qué enseña el panel de la derecha: «comments» o «assistant»."""
        self._right_mode = mode
        assistant = mode == "assistant"
        self.right_stack.setCurrentWidget(self.assistant if assistant else self.comments)
        self.right_title.setText((self.tr("Asistente") if assistant else self.tr("Comentarios")).upper())
        self.comments_count.setVisible(not assistant)
        self._check_right_buttons()

    def _check_right_buttons(self) -> None:
        self.comments_button.setChecked(self._comments_shown and self._right_mode == "comments")
        self.assistant_button.setChecked(self._comments_shown and self._right_mode == "assistant")

    def _assistant_context(self) -> tuple[int, str]:
        """Página que se está viendo y texto seleccionado, para que el asistente sepa de qué se le habla."""
        selected = " ".join(self.viewer.selected_text().split()) if self.viewer.has_selection() else ""
        return self.viewer.current_page, selected

    def _assistant_touched(self, page: int) -> None:
        """El asistente acaba de escribir o dibujar en esa página: se enseña, para verlo trabajar."""
        if page not in self.viewer.visible_pages():
            self.viewer.go_to_page(page)

    def show_assistant(self) -> None:
        """Abre el asistente de IA en el panel de la derecha."""
        if self._organizing:
            self.set_organize_mode(False)
        self._set_right_mode("assistant")
        if not self._comments_shown:
            self.set_comments_visible(True)
        else:
            settings().comments_visible = False  # lo que queda abierto es el asistente, no los comentarios
        self.assistant.focus_input()

    def toggle_assistant(self) -> None:
        if self._comments_shown and self._right_mode == "assistant":
            if self.leave_organize():
                self._check_right_buttons()
                return
            self.set_comments_visible(False)
        else:
            self.show_assistant()

    def show_attachments(self) -> None:
        """Abre el panel lateral en la pestaña de adjuntos."""
        if self._organizing:
            self.set_organize_mode(False)
        if not self._sidebar_open():
            settings().sidebar_visible = True
            self.sidebar_button.setChecked(True)
            self._animate_sidebar(self.splitter.sizes()[0], self._sidebar_width)
        self.sidebar_switch.set_value("attachments")

    def show_outline(self) -> None:
        """Abre el panel lateral en el índice."""
        if self._organizing:
            self.set_organize_mode(False)
        if not self._sidebar_open():
            settings().sidebar_visible = True
            self.sidebar_button.setChecked(True)
            self._animate_sidebar(self.splitter.sizes()[0], self._sidebar_width)
        self.sidebar_switch.set_value("outline")

    def _viewed_place(self) -> tuple[int, float]:
        """Página y altura dentro de ella (en puntos visibles) de lo primero que se ve en el visor."""
        # `position` ya sabe que, en el hueco entre dos páginas, la que se ve es la de abajo.
        page, top = self.viewer.position()
        if self.viewer.view_rotation != 0:
            top = 0.0
        # Con el principio de la página a la vista, el marcador es de la página entera.
        return page, (top if top > 12 else 0.0)

    def add_bookmark(self) -> None:
        """Guarda en el índice el sitio que se está viendo (con el texto seleccionado como nombre, si lo hay)."""
        if not self.document.page_count:
            return
        self.finish_editing()
        page, top = self._viewed_place()
        selected = ""
        if self.viewer.has_selection():
            # El marcador es de donde empieza lo seleccionado, y se llama como eso (aunque siga en otras páginas).
            first, words = self.viewer.selection()
            selected = " ".join(" ".join(word.text for word in words).split())
            if selected:
                page, top = first, max(0.0, min(word.rect.y0 for word in words) - 4)
        title = selected[:120] or self.tr("Página {0}").format(self.document.page_label(page))
        self.show_outline()
        self.outline.add(title, page, top)

    def _layers_count_changed(self, count: int) -> None:
        """La pestaña de capas solo aparece en los PDF que las tienen."""
        self.sidebar_switch.set_option_visible("layers", count > 0)
        if not count and self.sidebar_switch.value() == "layers":
            self.sidebar_switch.set_value("pages")
        self._update_sidebar_header()

    def show_layers(self) -> None:
        """Abre el panel lateral en la pestaña de capas."""
        if not self.layers_panel.count():
            Toast.show_message(self.window(), self.tr("Este documento no tiene capas."), duration=2200)
            return
        if self._organizing:
            self.set_organize_mode(False)
        if not self._sidebar_open():
            settings().sidebar_visible = True
            self.sidebar_button.setChecked(True)
            self._animate_sidebar(self.splitter.sizes()[0], self._sidebar_width)
        self.sidebar_switch.set_value("layers")

    def _refresh_attachments_badge(self) -> None:
        """Los adjuntos pasan desapercibidos: el clip del panel lateral lleva cuántos hay."""
        count = self.attachments.count()
        text = "" if not count else "99+" if count > 99 else str(count)
        self.sidebar_switch.set_badge("attachments", text)
        button = self.sidebar_switch._buttons["attachments"]
        button.setToolTip(self.tr("Archivos adjuntos ({0})").format(count) if count else self.tr("Archivos adjuntos"))
        if hasattr(self, "attachments_button"):
            self.attachments_button.set_badge(text)
            self.attachments_button.setVisible(count > 0)
            self.attachments_button.setToolTip(self.tr("Este PDF lleva un archivo adjunto") if count == 1
                                               else self.tr("Este PDF lleva {0} archivos adjuntos").format(count))
        self._update_sidebar_header()

    def toggle_attachments(self) -> None:
        """El clip de la barra: abre los adjuntos y, si ya se están viendo, cierra el panel lateral."""
        if (self._sidebar_open() and not self._organizing
                and self.sidebar_switch.value() == "attachments"):
            self.toggle_sidebar()
        else:
            self.show_attachments()

    def _open_initial_panel(self) -> None:
        """Panel con el que el PDF pide abrirse (/PageMode); si trae adjuntos y no pide nada, se avisa."""
        from ..core.navigation import initial_panel

        panel = initial_panel(self.document.doc)
        if panel == "attachments" and self.attachments.count():
            self.show_attachments()
            return
        if panel in ("outline", "pages") or (panel == "layers" and self.layers_panel.count()):
            self.sidebar_switch.set_value(panel)
        self._announce_attachments()

    def _announce_attachments(self) -> None:
        count = self.attachments.count()
        if not count:
            return
        text = (self.tr("Este PDF lleva un archivo adjunto") if count == 1
                else self.tr("Este PDF lleva {0} archivos adjuntos").format(count))
        Toast.show_message(self.window(), text, self.tr("Ver"), self.show_attachments, duration=6000)

    def _comments_count_changed(self, count: int) -> None:
        self.comments_count.setText(str(count) if count else "")

    def _show_comment(self, page: int, rect) -> None:
        self.viewer.ensure_visible(page, rect)
        self.viewer.flash(page, rect)

    def show_comments(self, edit_xref: int | None = None, reveal_xref: int | None = None) -> None:
        """Abre el panel de comentarios; con `edit_xref`, para escribir ese; con `reveal_xref`, para verlo."""
        self._set_right_mode("comments")
        if not self._comments_shown:
            self.set_comments_visible(True)
        else:
            settings().comments_visible = True
        if edit_xref is not None:
            self.comments.edit_comment_later(edit_xref)
        elif reveal_xref is not None:
            self.comments.reveal_comment_later(reveal_xref)

    def toggle_comments(self) -> None:
        if self.leave_organize() and self._comments_shown:
            self._check_right_buttons()
            return
        if self._comments_shown and self._right_mode != "comments":
            self.show_comments()  # estaba el asistente: el botón cambia a los comentarios, no cierra el panel
            return
        self._set_right_mode("comments")
        self.set_comments_visible(not self._comments_shown)

    def set_comments_visible(self, visible: bool, remember: bool = True) -> None:
        """Abre o cierra el panel de la derecha (con los comentarios o con el asistente, según `_right_mode`)."""
        self._comments_shown = visible
        if remember:
            # Lo que se recuerda entre sesiones es si estaban abiertos los comentarios.
            settings().comments_visible = visible and self._right_mode == "comments"
        self._check_right_buttons()
        if visible:
            self._make_room_for_right()
        elif self._sidebar_hidden_for_right:
            self._sidebar_hidden_for_right = False
            if (not self._sidebar_open() and not self._organizing and not self._sidebar_hidden_for_live
                    and settings().sidebar_visible):
                self._slide_sidebar(True)
        self._animate_panel(self._comments_anim, self.comments_frame, self.splitter.sizes()[2],
                            self._comments_width if visible else 0)

    def _make_room_for_right(self) -> None:
        """En una ventana estrecha, con los dos paneles la página quedaba en una franja: el izquierdo se aparta
        mientras dure el de la derecha (sin cambiar la preferencia) y vuelve al cerrarlo."""
        sizes = self.splitter.sizes()
        left = sizes[0] if self._sidebar_open() else 0
        room = sum(sizes) - left - self._comments_width - (sizes[3] if len(sizes) > 3 else 0)
        if left and room < MIN_SIDE_VIEW and not self._organizing:
            self._sidebar_hidden_for_right = True
            self._slide_sidebar(False)

    def _sidebar_view_changed(self, key: str) -> None:
        pages = key == "pages"
        widget = {"pages": self.thumbnails, "outline": self.outline, "layers": self.layers_panel,
                  "attachments": self.attachments}[key]
        self.sidebar_stack.setCurrentWidget(widget)
        self.add_pdf_button.setVisible(pages)
        self.sidebar_hint.setVisible(pages)
        self._update_sidebar_header()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._adapt_toolbar()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._room_checked:
            QTimer.singleShot(0, self._check_room_once)  # cuando los paneles ya tienen su ancho

    def _check_room_once(self) -> None:
        """Recién abierto, con el panel de la derecha recordado como abierto: la misma regla que al abrirlo a
        mano. Solo una vez: después manda lo que el usuario abra y cierre."""
        if self._room_checked or not self.isVisible() or sum(self.splitter.sizes()) <= 0:
            return
        self._room_checked = True
        if self._comments_shown:
            self._make_room_for_right()

    def _adapt_toolbar(self) -> None:
        """Con poco ancho se ocultan primero los controles menos usados (siguen en menús y atajos)."""
        width = self.width()
        self.tools_button.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon if width >= 1180 else Qt.ToolButtonStyle.ToolButtonIconOnly
        )
        self.tools_button.setProperty("variant", "text" if width >= 1180 else "")
        groups = (
            ((self._rotate_separator, self.rotate_left_button, self.rotate_right_button), 1080),
            ((self.fit_width_button, self.fit_page_button, self.layout_button), 980),
            ((self.night_button, self.fullscreen_button), 900),
            ((self.page_total,), 820),
            ((self.zoom_box,), 760),
        )
        for widgets, threshold in groups:
            for widget in widgets:
                widget.setVisible(width >= threshold)
        compact = width < 1100
        for button in getattr(self, "_organizer_text_buttons", []):
            button.setText("" if compact else button.property("label"))

    def _build_organizer(self) -> QWidget:
        panel = QWidget(self)
        panel.setObjectName("OrganizerPanel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        bar = QFrame(panel)
        bar.setObjectName("DocToolbar")
        bar_layout = QHBoxLayout(bar)
        bar_layout.setContentsMargins(20, 10, 16, 10)
        bar_layout.setSpacing(6)
        texts = QVBoxLayout()
        texts.setSpacing(2)
        title = QLabel(self.tr("Organizar páginas"))
        title.setProperty("role", "cardtitle")
        hint = QLabel(self.tr("Arrastra las páginas para reordenarlas. Ctrl+rueda cambia el tamaño. "
                              "Doble clic abre la página."))
        hint.setProperty("role", "caption")
        hint.setWordWrap(True)
        hint.setMinimumWidth(120)
        texts.addWidget(title)
        texts.addWidget(hint)
        bar_layout.addLayout(texts, 1)
        self._organizer_text_buttons = []
        for icon_name, text, slot in (
            ("file-plus", self.tr("Añadir PDF"), self.add_document_pages),
            ("file-plus-2", self.tr("Página en blanco"), lambda: self.insert_blank(True)),
        ):
            button = Button(text, "ghost", icon_name, bar)
            button.setProperty("label", text)
            button.setToolTip(text)
            button.clicked.connect(slot)
            bar_layout.addWidget(button)
            self._organizer_text_buttons.append(button)
        bar_layout.addWidget(separator(True))
        for icon_name, tip, slot in (
            ("rotate-ccw", self.tr("Girar a la izquierda"), lambda: self.rotate_pages(-90)),
            ("rotate-cw", self.tr("Girar a la derecha"), lambda: self.rotate_pages(90)),
            ("copy", self.tr("Duplicar"), self.duplicate_pages),
            ("file-output", self.tr("Extraer a un PDF nuevo"), self.extract_pages),
            ("trash-2", self.tr("Eliminar"), self.delete_pages),
        ):
            button = IconButton(icon_name, tip, bar)
            button.clicked.connect(slot)
            bar_layout.addWidget(button)
        bar_layout.addWidget(separator(True))
        done = Button(self.tr("Volver al documento"), "primary", "check", bar)
        done.clicked.connect(lambda: self.set_organize_mode(False))
        bar_layout.addWidget(done)
        layout.addWidget(bar)
        self.organizer = OrganizerView(panel)
        self.organizer.setModel(self.thumb_model)
        self.organizer.setObjectName("Organizer")
        self.organizer.rotateRequested.connect(lambda pages, angle: self.rotate_pages(angle, pages))
        self.organizer.deleteRequested.connect(lambda pages: self.delete_pages(pages))
        self.organizer.openPage.connect(self._open_from_organizer)
        self.organizer.contextMenuAt.connect(lambda pos: self._thumbnail_menu(pos, self.organizer))
        layout.addWidget(self.organizer, 1)
        return panel

    def toggle_organize(self) -> None:
        self.set_organize_mode(not self._organizing)

    def set_organize_mode(self, on: bool) -> None:
        if on == self._organizing:
            self.organize_button.setChecked(on)
            return
        if on and self.live_panel is not None:
            # Antes de marcar el modo: al cerrarse, la herramienta devuelve los paneles que había apartado, y
            # organizando no los devolvía (se quedaban cerrados al volver).
            self.cancel_live_tool(animate=False)
        self._organizing = on
        self.organize_button.setChecked(on)
        if on:
            if self.viewer.tool is not None:
                self.viewer.tool.cancel()
            if self.search_bar.isVisible():
                self.search_bar.close_bar()
            self._sidebar_before_organize = self._sidebar_open()
            self._stop_panel_animations()
            self.organizer.select_pages(self.thumbnails.selected_pages() or [self.viewer.current_page])
            self.view_stack.setCurrentWidget(self.organizer_panel)
            self._set_panel_widths(left=0, right=0)
            self.organizer.setFocus()
        else:
            self.view_stack.setCurrentWidget(self.view_splitter)
            self._set_panel_widths(left=self._sidebar_width if self._sidebar_before_organize else 0,
                                   right=self._comments_width if self._comments_shown else 0)
            self.viewer.setFocus()

    def leave_organize(self) -> bool:
        """Vuelve de la cuadrícula al visor (al pulsar otra vista). Devuelve si estaba en ella."""
        if not self._organizing:
            return False
        self.set_organize_mode(False)
        return True

    def zoom_in(self) -> None:
        """En la cuadrícula agranda las miniaturas (como Ctrl+rueda); si no, acerca el documento."""
        if self._organizing:
            self.organizer.set_box(round(self.organizer.organizer_delegate.box * 1.15))
        else:
            self.viewer.zoom_in()

    def zoom_out(self) -> None:
        if self._organizing:
            self.organizer.set_box(round(self.organizer.organizer_delegate.box / 1.15))
        else:
            self.viewer.zoom_out()

    def _in_viewer(self, slot):
        """`slot` envuelto para que antes salga de la cuadrícula."""
        def call():
            self.leave_organize()
            slot()
        return call

    def _open_from_organizer(self, page: int) -> None:
        self.set_organize_mode(False)
        self.viewer.go_to_page(page, smooth=False)

    # ---------- vista dividida ----------
    def toggle_split(self) -> None:
        if self.leave_organize() and self.split_pane is not None:
            self.split_button.setChecked(True)
            return
        self.set_split(self.split_pane is None)

    def set_split(self, on: bool, model: PdfDocument | None = None) -> None:
        if on and self.split_pane is None:
            pane = SplitPane(self.viewer, self.document, self.documents_provider, self.view_splitter)
            pane.closeRequested.connect(lambda: self.set_split(False))
            self.view_splitter.addWidget(pane)
            pane.set_document(model or self.document, page=self.viewer.current_page)
            pane.set_night_mode(self.viewer.night_mode)
            total = max(self.view_splitter.width(), 2)
            self.view_splitter.setSizes([total // 2, total - total // 2])
            self.split_pane = pane
        elif not on and self.split_pane is not None:
            pane = self.split_pane
            self.split_pane = None
            pane.shutdown()
            pane.hide()
            pane.setParent(None)
            pane.deleteLater()
            self.viewer.setFocus()
        elif on and model is not None and self.split_pane is not None:
            self.split_pane.set_document(model)
        self.split_button.setChecked(self.split_pane is not None)

    def document_closing(self, model: PdfDocument) -> None:
        if self.split_pane is not None:
            self.split_pane.document_closing(model)

    def page_view(self) -> ThumbnailView:
        """Vista de páginas activa: la cuadrícula de organizar o el panel lateral."""
        return self.organizer if self._organizing else self.thumbnails

    def _install_shortcuts(self) -> None:
        context = Qt.ShortcutContext.WidgetWithChildrenShortcut
        # Las teclas sueltas (las de las herramientas) y las flechas no son de la pestaña cuando se está en una lista
        # o en el índice: ahí sirven para moverse y plegar (y una «F» no debe abrir la firma).
        self._letter_shortcuts: list[QShortcut] = []
        self._arrow_shortcuts: list[QShortcut] = []
        for name, key in TOOL_SHORTCUTS.items():
            shortcut = QShortcut(QKeySequence(key), self, context=context)
            shortcut.activated.connect(lambda n=name: self.toggle_tool(n))
            self._letter_shortcuts.append(shortcut)
        for view in (self.thumbnails, self.organizer):
            delete = QShortcut(QKeySequence(QKeySequence.StandardKey.Delete), view, context=Qt.ShortcutContext.WidgetShortcut)
            delete.activated.connect(self.delete_pages)
        organize = QShortcut(QKeySequence("Ctrl+G"), self, context=context)
        organize.activated.connect(self.toggle_organize)
        split = QShortcut(QKeySequence("Ctrl+\\"), self, context=context)
        split.activated.connect(self.toggle_split)
        for key, slot in (
            ("Ctrl+Shift+L", lambda: self.rotate_pages(-90)),
            ("Ctrl+Shift+R", lambda: self.rotate_pages(90)),
            ("Ctrl+1", self._in_viewer(lambda: self.viewer.set_fit_mode("width"))),
            ("Ctrl+2", self._in_viewer(lambda: self.viewer.set_fit_mode("page"))),
            ("Ctrl+0", self._in_viewer(lambda: self.viewer.set_zoom(1.0))),
            ("Ctrl+M", lambda: self.set_night_mode(not self.viewer.night_mode)),
            ("Ctrl+E", self.toggle_annotation_bar),
            ("Ctrl+C", self.copy),
            ("Ctrl+A", self._select_all),
            ("Ctrl+D", self.show_properties),
            ("Ctrl+B", self.add_bookmark),
            ("Ctrl+I", self.toggle_assistant),
            ("F5", self.present),
            ("F4", self.toggle_sidebar),
            ("Escape", self._escape),
            ("Right", lambda: self._arrow(1)),
            ("Left", lambda: self._arrow(-1)),
            ("F3", lambda: self._find_step(1)),
            ("Shift+F3", lambda: self._find_step(-1)),
            ("Alt+Left", self.viewer.go_back),
            ("Alt+Right", self.viewer.go_forward),
        ):
            shortcut = QShortcut(QKeySequence(key), self, context=context)
            shortcut.activated.connect(slot)
            if key in ("Right", "Left"):
                self._arrow_shortcuts.append(shortcut)
        QApplication.instance().focusChanged.connect(self._focus_changed)

    def _focus_changed(self, _old, new) -> None:
        """Con una lista, el índice o cualquier vista de elementos enfocada, sus teclas son suyas."""
        in_list = isinstance(new, QAbstractItemView)
        in_tree_or_results = isinstance(new, (QTreeView, QListWidget))
        for shortcut in self._arrow_shortcuts:
            shortcut.setEnabled(not in_list)
        for shortcut in self._letter_shortcuts:
            shortcut.setEnabled(not in_tree_or_results)

    def _initial_layout(self) -> None:
        visible = settings().sidebar_visible
        self.sidebar_button.setChecked(visible)
        self._check_right_buttons()
        self._set_panel_widths(left=self._sidebar_width if visible else 0,
                               right=self._comments_width if self._comments_shown else 0)
        self._update_top_inset()
        self.area.layout_overlays()
        saved = settings().reading_position(self.document.path) if self.document.path else None
        if saved and 0 <= int(saved.get("page", 0)) < self.document.page_count:
            fit = str(saved.get("fit", "auto"))
            if fit:
                self.viewer.set_fit_mode(fit)
            else:
                self.viewer.set_zoom(float(saved.get("zoom", 1.0)))
            # Donde se dejó, con lo que se había bajado dentro de la página.
            self.viewer.go_to_page(int(saved["page"]), smooth=False)
            if "offset" in saved:
                self.viewer.set_position(int(saved["page"]), float(saved["offset"]))
        else:
            self.viewer.set_fit_mode("auto")
        self.viewer.setFocus()

    # ---------- firmas digitales ----------
    def _check_signatures(self) -> None:
        from ..core.signatures import has_signatures

        path = self.document.path
        if not path or not path.lower().endswith(".pdf"):
            return
        try:
            signed = has_signatures(self.document.doc)
        except Exception:
            return
        if not signed:
            return
        self.signature_banner.show_state("", "shield", self.tr("Comprobando las firmas digitales..."), details=False)
        task = tasks.start("blackpdf.core.signatures:list_signatures", path)
        task.signals.succeeded.connect(self._signatures_checked)
        task.signals.failed.connect(lambda _: self.signature_banner.hide())
        task.signals.crashed.connect(lambda _: self.signature_banner.hide())
        self._signature_task = task

    def _signatures_checked(self, statuses) -> None:
        from .dialogs.certificate import status_text

        self._signatures = list(statuses or [])
        if not self._signatures:
            self.signature_banner.hide()
            return
        if self.document.is_modified:
            self._signed_document_modified(True)
            return
        levels = [s.level for s in self._signatures]
        level = "invalid" if "invalid" in levels else ("warning" if "warning" in levels else "valid")
        if len(self._signatures) == 1:
            icon_name, text = status_text(self._signatures[0])
        else:
            count = len(self._signatures)
            icon_name = {"valid": "shield-check", "warning": "shield-alert", "invalid": "shield-x"}[level]
            text = {
                "valid": self.tr("{0} firmas digitales. Todas son válidas y el documento no se ha modificado."),
                "warning": self.tr("{0} firmas digitales. Revisa los detalles: alguna requiere atención."),
                "invalid": self.tr("{0} firmas digitales. Al menos una no es válida."),
            }[level].format(count)
        self.signature_banner.show_state(level, icon_name, text)

    def _signed_document_modified(self, modified: bool) -> None:
        if not modified or not self._signatures:
            return
        if self.document.saves_incrementally:
            self.signature_banner.show_state("", "shield", self.tr(
                "Al guardar, tus cambios se añadirán al final del documento firmado sin tocar lo firmado. "
                "Los comentarios están permitidos; cualquier otro cambio constará como hecho después de firmar."))
            return
        self.signature_banner.show_state("warning", "shield-alert", self.tr(
            "Has modificado un documento firmado: al guardar, sus firmas dejarán de ser válidas. "
            "Si guardas con otro nombre, el archivo original las conserva intactas."))

    def show_signatures(self) -> None:
        from .dialogs.certificate import SignaturesDialog

        if not self._signatures:
            return
        dialog = SignaturesDialog(self._signatures, self)
        dialog.goToSignature.connect(lambda page, rect: (self.viewer.ensure_visible(page, rect), self.viewer.flash(page, rect)))
        dialog.exec()

    def remember_position(self) -> None:
        """Dónde se estaba leyendo (la página de arriba y cuánto se había bajado en ella), para volver ahí."""
        if self.document.path and self.document.page_count:
            page, offset = self.viewer.position()
            settings().set_reading_position(self.document.path, page, self.viewer.zoom, self.viewer.fit_mode, offset)

    # ---------- cambios en el disco ----------
    def _file_stamp(self) -> tuple[int, int] | None:
        try:
            info = os.stat(self.document.path)
        except (OSError, TypeError, ValueError):
            return None
        return info.st_mtime_ns, info.st_size

    def _watch_file(self) -> None:
        """Vigila el archivo y apunta cómo es ahora: así un guardado nuestro no cuenta como cambio de fuera."""
        watched = self._watcher.files()
        if watched:
            self._watcher.removePaths(watched)
        path = self.document.path
        if path and os.path.exists(path):
            self._watcher.addPath(path)
        self._disk_stamp = self._file_stamp()
        self._pending_stamp = None
        self._disk_conflict = False
        self.disk_banner.hide()  # recién guardado o abierto: lo de antes ya no vale

    def _check_disk(self) -> None:
        stamp = self._file_stamp()
        # Guardar «en el sitio» sustituye el archivo y el vigilante lo pierde: se vuelve a poner.
        if self.document.path and stamp is not None and self.document.path not in self._watcher.files():
            self._watcher.addPath(self.document.path)
        if stamp is None or stamp == self._disk_stamp:
            return  # borrado (quizá lo esté volviendo a crear; el sondeo lo verá), o es lo mismo que ya tenemos
        name = self.document.display_name
        if self.document.is_modified:
            self._disk_stamp = stamp
            self._disk_conflict = True  # «Guardar» preguntará antes de pisar lo que ha escrito el otro programa
            self.disk_banner.show_message("warning", "refresh-cw", self.tr(
                "«{0}» ha cambiado fuera de BlackPDF. Si lo recargas perderás los cambios que no has guardado."
            ).format(name))
            return
        try:
            self._reload(accept_repaired=False)
        except BlackPdfError:
            if stamp == self._pending_stamp:
                # Ya falló igual y el archivo no ha vuelto a cambiar: no es que se esté escribiendo, está dañado.
                self._disk_stamp = stamp
                self.disk_banner.show_message("warning", "triangle-alert", self.tr(
                    "«{0}» ha cambiado en el disco, pero parece incompleto o dañado. Sigues viendo la versión "
                    "anterior.").format(name))
            else:
                self._pending_stamp = stamp  # quizá aún se está escribiendo: se vuelve a probar en un momento
            return
        self._disk_stamp = stamp
        Toast.show_message(self.window(), self.tr("«{0}» ha cambiado en el disco y se ha actualizado.").format(name),
                           duration=2600)

    def reload_from_disk(self) -> None:
        """«Recargar» de la banda: el archivo como está ahora en el disco, aunque haya que repararlo."""
        try:
            self._reload(accept_repaired=True)
        except BlackPdfError as exc:
            show_error(self, exc)
            return
        if self.document.repaired:
            self.repair_banner.show_state("warning", "triangle-alert", self.tr(
                "Este archivo estaba dañado y BlackPDF lo ha reparado al abrirlo: puede que falten páginas o "
                "partes. Guarda una copia con otro nombre antes de cambiar el original."), details=False)

    def _reload(self, accept_repaired: bool) -> None:
        page, offset = self.viewer.position()
        self.document.reload(accept_repaired=accept_repaired)
        self._disk_stamp = self._file_stamp()
        self._pending_stamp = None
        self._disk_conflict = False
        self.disk_banner.hide()
        self.viewer.set_position(min(page, self.document.page_count - 1), offset)
        # Puede que otro programa lo haya firmado (o le haya quitado la firma): se vuelve a mirar.
        self._signatures = []
        self.signature_banner.hide()
        QTimer.singleShot(0, self._check_signatures)

    # ======================================================================
    # Estado
    # ======================================================================
    def title(self) -> str:
        return self.document.display_name

    def _update_actions(self) -> None:
        undo, redo = self.document.can_undo(), self.document.can_redo()
        self.undo_button.setEnabled(undo)
        self.redo_button.setEnabled(redo)
        label = self.document.history.undo_label()
        self.undo_button.setToolTip(
            self.tr("Deshacer {0} ({1})").format(label.lower(), shortcut_text("Ctrl+Z")) if label
            else self.tr("Deshacer ({0})").format(shortcut_text("Ctrl+Z"))
        )
        redo_label = self.document.history.redo_label()
        self.redo_button.setToolTip(
            self.tr("Rehacer {0} ({1})").format(redo_label.lower(), shortcut_text("Ctrl+Y")) if redo_label
            else self.tr("Rehacer ({0})").format(shortcut_text("Ctrl+Y"))
        )

    def _live_document_changed(self) -> None:
        # Mientras se cierra no: si no, la vista previa volvería a ponerse sin panel (deshacer justo al aplicar).
        if self.live_panel is not None and not self._closing_live:
            self.live_panel.tool.form.set_page_count(self.document.page_count)
            self.live_panel.refresh()
            self._live_timer.start()

    def _on_document_changed(self, pages) -> None:
        self._on_page(self.viewer.current_page)
        self._update_sidebar_header()

    def _on_zoom(self, zoom: float) -> None:
        # La lista marca el valor en el que se está (o ninguno, si no es uno de los suyos).
        match = next((i for i in range(self.zoom_box.count()) if abs(self.zoom_box.itemData(i) - zoom) < 0.005), -1)
        self.zoom_box.setCurrentIndex(match)
        self.zoom_box.lineEdit().setText(formatting.percent(zoom * 100))

    def _on_fit_mode(self, mode: str) -> None:
        self.fit_width_button.setChecked(mode == "width")
        self.fit_page_button.setChecked(mode == "page")

    def _on_page(self, page: int) -> None:
        labels = self.document.labels
        if labels:
            # Con etiquetas («A-101»), la página física va entre paréntesis.
            text = self.document.page_label(page)
            self.page_edit.setFixedWidth(min(140, max(52, self.page_edit.fontMetrics().horizontalAdvance(
                max(labels, key=len)) + 24)))
            self.page_edit.setText(text)
            self.page_total.setText(self.tr("({0} de {1})").format(page + 1, self.document.page_count))
        else:
            self.page_edit.setFixedWidth(52)
            self.page_edit.setText(str(page + 1))
            self.page_total.setText(self.tr("de {0}").format(self.document.page_count))
        self.thumbnails.set_current_page(page)

    def _jump_to_page(self) -> None:
        from ..core.page_labels import find_page

        index = find_page(self.document.labels, self.page_edit.text(), self.document.page_count)
        if index is None:
            self._on_page(self.viewer.current_page)
            return
        self.viewer.jump_to_page(index)
        self.viewer.setFocus()

    def _zoom_from_text(self) -> None:
        text = self.zoom_box.lineEdit().text().replace("%", "").replace(",", ".").strip()
        try:
            value = float(text)
        except ValueError:
            self._on_zoom(self.viewer.zoom)
            return
        self.viewer.set_zoom(value / 100)
        self.viewer.setFocus()

    # ======================================================================
    # Panel lateral, barras y modos
    # ======================================================================
    def toggle_sidebar(self) -> None:
        if self.leave_organize() and self._sidebar_open():
            self.sidebar_button.setChecked(True)
            return
        visible = not self._sidebar_open()
        settings().sidebar_visible = visible
        self._sidebar_hidden_for_right = False  # lo decide el usuario: ya no se le devuelve solo
        self._slide_sidebar(visible)

    def _slide_sidebar(self, visible: bool) -> None:
        """Abre o cierra el panel lateral sin cambiar la preferencia guardada."""
        self.sidebar_button.setChecked(visible)
        self._animate_sidebar(self.splitter.sizes()[0], self._sidebar_width if visible else 0)

    # ---------- herramientas con vista previa en directo ----------
    def start_live_tool(self, tool_id: str, preset: dict | None = None) -> None:
        """Abre el panel de la herramienta a la derecha y muestra el documento ya con el cambio."""
        if self._closing_live:
            self._live_anim.stop()
            self._live_animation_done()
        if self.live_panel is not None:
            # De una herramienta a otra: se cambia el contenido sin cerrar y volver a abrir el panel.
            self._discard_live_panel()
        self.leave_organize()
        if self.viewer.tool is not None:
            self.viewer.tool.cancel()
        tool = LIVE_TOOLS[tool_id](preset or {}, self)
        tool.form.set_page_count(self.document.page_count)
        tool.toolRequested.connect(self._live_tool_link)
        panel = LiveToolPanel(tool, self.live_frame)
        panel.applyRequested.connect(self.apply_live_tool)
        panel.cancelRequested.connect(self.cancel_live_tool)
        tool.form.changed.connect(self._live_timer.start)
        self.live_frame.layout().addWidget(panel)
        self.live_panel = panel
        self._refresh_live_preview()
        width = max(PANEL_WIDTH, self.live_frame.minimumSizeHint().width())
        sizes = self.splitter.sizes()
        # Si las páginas se quedarían en una franja estrecha, los otros paneles se apartan mientras tanto.
        room = sum(sizes) - sizes[0] - sizes[2] - width
        if self._sidebar_open() and room < MIN_LIVE_VIEW:
            # Solo mientras dura: si se cierra la aplicación con el panel abierto, no se recuerdan cerrados.
            self._sidebar_hidden_for_live = True
            self._slide_sidebar(False)
            room += sizes[0]
        if self._comments_shown and room < MIN_LIVE_VIEW:
            self._comments_hidden_for_live = True
            if self._sidebar_hidden_for_right:
                # El izquierdo ya estaba apartado por el panel de la derecha: sigue apartado mientras dure la
                # herramienta (cerrar ese panel lo devolvía, y las páginas se quedaban en una franja).
                self._sidebar_hidden_for_right = False
                self._sidebar_hidden_for_live = True
            self.set_comments_visible(False, remember=False)
        self._animate_panel(self._live_anim, self.live_frame, sizes[3], width)
        panel.apply_button.setFocus()

    def _refresh_live_preview(self) -> None:
        if self.live_panel is None or self._closing_live:
            return
        tool = self.live_panel.tool
        # Con un ajuste a medio escribir se sigue viendo lo último que valía.
        if tool.form.is_ready():
            try:
                self.renderer.set_preview(tool.builder(self.document))
            except BlackPdfError:
                return
            self.viewer.viewport().update()

    def apply_live_tool(self) -> None:
        if self.live_panel is None or not self.live_panel.tool.form.is_ready():
            return
        tool = self.live_panel.tool
        self._live_timer.stop()
        try:
            tool.apply(self.document)
        except BlackPdfError as exc:
            show_error(self, exc)
            return
        self._close_live_panel(animate=True)
        Toast.show_message(self.window(), self.tr("Hecho. Puedes deshacerlo con Ctrl+Z; se guarda al guardar el documento."),
                           duration=3200)

    def cancel_live_tool(self, animate: bool = True) -> None:
        if self.live_panel is not None:
            self._close_live_panel(animate)

    def _live_tool_link(self, tool_id: str, preset: dict) -> None:
        """El enlace del panel: otra herramienta en el mismo panel o, para varios archivos, su diálogo."""
        if preset.get("batch"):
            self.cancel_live_tool()
        self.toolRequested.emit(tool_id, preset)

    def _discard_live_panel(self) -> None:
        self._live_timer.stop()
        panel, self.live_panel = self.live_panel, None
        if panel is not None:
            panel.setParent(None)
            panel.deleteLater()
        self.renderer.set_preview(None)

    def _close_live_panel(self, animate: bool) -> None:
        self._live_timer.stop()
        self.renderer.set_preview(None)
        self.viewer.viewport().update()
        self._closing_live = True
        # Primero el panel de la derecha y luego el izquierdo, que solo vuelve si caben los dos.
        if self._comments_hidden_for_live:
            self._comments_hidden_for_live = False
            reopen = settings().comments_visible or self._right_mode == "assistant"
            if not self._comments_shown and not self._organizing and reopen:
                self.set_comments_visible(True)
        if self._sidebar_hidden_for_live:
            self._sidebar_hidden_for_live = False
            # Si mientras tanto se cerró a mano (F4), se respeta.
            if not self._sidebar_open() and not self._organizing and settings().sidebar_visible:
                sizes = self.splitter.sizes()
                room = sum(sizes) - self._sidebar_width - self._comments_width
                if self._comments_shown and room < MIN_SIDE_VIEW:
                    self._sidebar_hidden_for_right = True  # volverá al cerrar el panel de la derecha
                else:
                    self._slide_sidebar(True)
        if animate:
            self._animate_panel(self._live_anim, self.live_frame, self.splitter.sizes()[3], 0)
        else:
            self._live_anim.stop()
            self._live_animation_done()
        self.viewer.setFocus()

    def _live_animation_done(self) -> None:
        self.live_frame.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.live_frame.layout().setEnabled(True)
        if getattr(self, "_closing_live", False):
            self._closing_live = False
            panel, self.live_panel = self.live_panel, None
            if panel is not None:
                panel.setParent(None)
                panel.deleteLater()
            self._set_panel_widths(live=0)
        else:
            self._set_panel_widths(live=self.splitter.sizes()[3])
        self.live_frame.layout().activate()
        if not self._panels_moving():
            self.viewer.hold_renders(False)

    def _sidebar_open(self) -> bool:
        """Si el panel lateral está abierto o abriéndose (un segundo F4 a mitad de animación la invierte)."""
        if self._sidebar_anim.state() == QAbstractAnimation.State.Running:
            return self._sidebar_anim.endValue() > 0
        return self.splitter.sizes()[0] >= 20

    def _stop_panel_animations(self) -> None:
        for animation, panel, left in ((self._sidebar_anim, self.sidebar, True),
                                       (self._comments_anim, self.comments_frame, False)):
            if animation.state() == QAbstractAnimation.State.Running:
                animation.stop()
                self._panel_animation_done(panel, left)
        if self._live_anim.state() == QAbstractAnimation.State.Running:
            self._live_anim.stop()
            self._live_animation_done()

    def _panels_moving(self) -> bool:
        return any(a.state() == QAbstractAnimation.State.Running
                   for a in (self._sidebar_anim, self._comments_anim, self._live_anim))

    def _animate_sidebar(self, start: int, end: int) -> None:
        self._animate_panel(self._sidebar_anim, self.sidebar, start, end)

    def _animate_panel(self, animation: QVariantAnimation, panel: QWidget, start: int, end: int) -> None:
        """Abre o cierra un panel del divisor con un movimiento continuo.

        QSplitter no deja un panel entre 1 px y su ancho mínimo: lo dejaría quieto toda la animación
        y al final desaparecería de golpe. Mientras dura, el panel puede tener cualquier ancho y su
        contenido se queda con el ancho final, recortado, en vez de aplastarse.
        """
        animation.stop()
        if end > 0:
            end = max(end, panel.minimumSizeHint().width())
        layout = panel.layout()
        layout.setEnabled(True)
        layout.setGeometry(QRect(0, 0, max(start, end), panel.height()))
        layout.setEnabled(False)
        panel.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.viewer.hold_renders(True)
        animation.setStartValue(start)
        animation.setEndValue(end)
        animation.start()

    def _panel_animation_done(self, panel: QWidget, left: bool) -> None:
        panel.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        panel.layout().setEnabled(True)
        width = self.splitter.sizes()[0 if left else 2]
        # Con su ancho mínimo de nuevo en vigor, el divisor vuelve a plegarlo del todo si quedó a 0.
        self._set_panel_widths(**{"left" if left else "right": width})
        panel.layout().activate()
        if not self._panels_moving():
            self.viewer.hold_renders(False)

    def _apply_sidebar_width(self, width) -> None:
        self._set_panel_widths(left=width)

    def _set_panel_widths(self, left=None, right=None, live=None) -> None:
        """Ancho del panel lateral (izquierda), del de comentarios y del de la herramienta en directo
        (derecha); el visor ocupa el resto."""
        sizes = self.splitter.sizes()
        total = sum(sizes) or self.width()
        left = sizes[0] if left is None else int(left)
        right = sizes[2] if right is None else int(right)
        if live is None:
            live = sizes[3] if self.live_panel is not None else 0
        live = int(live)
        self.splitter.setSizes([left, max(0, total - left - right - live), right, live])

    def _sidebar_resized(self, pos: int, index: int) -> None:
        sizes = self.splitter.sizes()
        left, right = sizes[0], sizes[2]
        # Mientras el panel se abre o se cierra solo, su ancho de paso no es el que eligió el usuario.
        if left >= 160 and self._sidebar_anim.state() != QAbstractAnimation.State.Running:
            self._sidebar_width = left
            settings().sidebar_width = left
        if index == 1 and (left > 20) != settings().sidebar_visible:
            settings().sidebar_visible = left > 20  # abierto o cerrado arrastrando el divisor, como con F4
        if index == 2:
            if right >= 240:
                self._comments_width = right
                settings().comments_width = right
            if (right > 20) != self._comments_shown:
                self._comments_shown = right > 20
                settings().comments_visible = self._comments_shown and self._right_mode == "comments"
                if not self._comments_shown and self._sidebar_hidden_for_right:
                    # Cerrado arrastrando su divisor: el izquierdo, que se había apartado por él, vuelve
                    # igual que al cerrarlo con su botón.
                    self._sidebar_hidden_for_right = False
                    if (not self._sidebar_open() and not self._organizing and not self._sidebar_hidden_for_live
                            and settings().sidebar_visible):
                        self._slide_sidebar(True)
            self._check_right_buttons()
        self.sidebar_button.setChecked(self._sidebar_open())  # abierto o abriéndose

    def set_sidebar_visible(self, visible: bool) -> None:
        self.toolbar.setVisible(visible)
        # Organizando, las miniaturas ya son la cuadrícula; con una herramienta en directo, se apartó para dar sitio.
        left = (visible and settings().sidebar_visible and not self._organizing
                and not self._sidebar_hidden_for_live and not self._sidebar_hidden_for_right)
        self._set_panel_widths(left=self._sidebar_width if left else 0,
                               right=self._comments_width if visible and self._comments_shown else 0)

    def toggle_annotation_bar(self) -> None:
        if self.leave_organize() and not self.annotation_bar.isHidden():
            self.annotate_button.setChecked(True)
            return
        visible = self.annotation_bar.isHidden()
        settings().annotation_bar_visible = visible
        self.annotation_bar.setVisible(visible)
        self.annotate_button.setChecked(visible)
        if not visible:
            self.set_tool("select")
        self._update_top_inset()
        self.area.layout_overlays(animate=visible)

    def _update_top_inset(self) -> None:
        # Con la barra se reserva también el sitio de su franja de opciones: así no tapa el principio de la
        # primera página y nada se mueve al cambiar de herramienta.
        self.viewer.set_top_inset(0 if self.annotation_bar.isHidden() else 56 + OPTIONS_SPACE)

    def set_night_mode(self, enabled: bool) -> None:
        settings().night_mode = enabled
        self.viewer.set_night_mode(enabled)
        self.thumb_model.set_night(enabled)
        self.thumbnails.night = enabled
        self.night_button.setChecked(enabled)
        if getattr(self, "split_pane", None) is not None:
            self.split_pane.set_night_mode(enabled)

    def find(self) -> None:
        self.leave_organize()
        # Solo una palabra o una frase sirve para buscar: no se lee el texto de una selección de varias páginas.
        text = self.viewer.selected_text().strip() if len(self.viewer.selection_pages()) <= 1 else ""
        self.search_bar.open_bar(text if text and "\n" not in text else "")
        self.search_button.setChecked(True)
        self.area.layout_overlays()

    def toggle_find(self) -> None:
        """La lupa de la barra: abre la búsqueda y, si ya está abierta, la cierra."""
        if self.search_bar.isHidden():
            self.find()
        else:
            self.search_bar.close_bar()

    def _arrow(self, step: int) -> None:
        """← y →: con la página más ancha que la ventana, desplazan a los lados; si no, pasan de página."""
        bar = self.viewer.horizontalScrollBar()
        if bar.maximum() > 0 and (step < 0 < bar.value() or step > 0 and bar.value() < bar.maximum()):
            bar.setValue(bar.value() + step * max(40, bar.pageStep() // 8))
        elif step > 0:
            self.viewer.next_page()
        else:
            self.viewer.previous_page()

    def _find_step(self, step: int) -> None:
        """F3 y Mayús+F3: resultado siguiente o anterior, con la barra de búsqueda abierta o no."""
        controller = self.search_controller
        if not controller.hits:
            self.find()
            return
        if not self.search_bar.isVisible():
            self.search_bar.show()
            self.search_button.setChecked(True)
            self.area.layout_overlays()
        controller.next() if step > 0 else controller.previous()

    def _select_all(self) -> None:
        """Ctrl+A: todas las páginas si el foco está en las miniaturas; si no, todo el texto del documento."""
        if self.thumbnails.hasFocus():
            self.thumbnails.selectAll()
            return
        if self.split_pane is not None and self.split_pane.viewer is not None and self.split_pane.viewer.hasFocus():
            self.split_pane.viewer.select_all_text()  # el de la vista dividida, que es el que copiará Ctrl+C
            return
        editor = getattr(self.viewer.tool, "editor", None)
        if editor is not None:
            editor.clear()  # con todo el texto elegido, Ctrl+C copia el texto y no una anotación que siguiera elegida
        self.viewer.select_all_text()

    def _escape(self) -> None:
        if self.window().isFullScreen():
            self.fullscreenRequested.emit()
        elif self.search_bar.isVisible():
            self.search_bar.close_bar()
        elif self.live_panel is not None:
            self.cancel_live_tool()
        elif self.comments.writing_note():
            self.comments.cancel_note()  # la nota a medias, con su marca, y se vuelve a seleccionar
        elif getattr(self.viewer.tool, "busy", False):
            self.viewer.tool.cancel()  # primero se descarta el polígono a medias
        elif self._tool_name not in ("select", "hand"):
            self.set_tool("select")
        else:
            self.viewer.clear_selection()

    def toggle_tool(self, name: str) -> None:
        """Elegir una herramienta; volver a pulsar la que ya está activa (o su tecla) la suelta."""
        if name == self._tool_name and name not in ("select", "hand"):
            self.set_tool("select")
        else:
            self.set_tool(name)

    def set_tool(self, name: str) -> None:
        self.selection_bar.hide()
        if name == "signature":
            dialog = SignatureDialog(self)
            if dialog.exec() != SignatureDialog.DialogCode.Accepted or not dialog.strokes():
                self.annotation_bar.set_active(self._tool_name)
                return
            strokes = dialog.strokes()
        else:
            strokes = None
        if name not in ("select", "hand", "note") and self.annotation_bar.isHidden():
            self.toggle_annotation_bar()  # las notas son comentarios: van con su panel, no con la barra de dibujar
        tool = self._tools.get(name)
        if tool is None:
            tool = create_tool(name, self.viewer)
            if isinstance(tool, (SignatureTool, StampTool)):
                tool.finished.connect(lambda: self.set_tool("select"))
            if isinstance(tool, MeasureTool):
                tool.scale_for = self._measure_scale
                tool.calibrated.connect(self._calibrate_measure)
            if isinstance(tool, RedactTool):
                tool.finished.connect(lambda: Toast.show_message(
                    self.window(), self.tr("Contenido censurado de forma definitiva"), self.tr("Deshacer"), self.undo))
            if isinstance(tool, SelectTool) and tool.editor is not None:
                tool.editor.commentRequested.connect(lambda xref: self.show_comments(reveal_xref=xref))
            if isinstance(tool, NoteTool):
                tool.placed.connect(self._note_placed)
            if isinstance(tool, TextTool):
                tool.editRequested.connect(self._edit_text_box)
            self._tools[name] = tool
        if isinstance(tool, SignatureTool) and strokes:
            tool.set_strokes(strokes)
        if isinstance(tool, StampTool):
            self.annotation_bar.set_stamp(tool.choice)
        if isinstance(tool, MeasureTool):
            self._update_measure_bar()
        if name == "polygon" and not settings().hint_seen("polygon"):
            Toast.show_message(self.window(), self.tr(
                "Haz clic en cada vértice. Para cerrar el polígono, doble clic, Intro o clic en el primer vértice."),
                duration=5000)
        self._tool_name = name
        self.viewer.set_tool(tool)
        self.annotation_bar.set_active(name)
        self.area.layout_overlays()

    def _edit_text_box(self, page: int, xref: int) -> None:
        """Con la herramienta de texto, un clic en un cuadro ya puesto lo deja reescribir (con la de seleccionar)."""
        self.set_tool("select")
        editor = getattr(self.viewer.tool, "editor", None)
        if editor is not None:
            editor.select(page, xref)
            editor.edit_text()

    # ---------- medir ----------
    def _measure_scale(self, page: int, point=None):
        from ..core import measure as core_measure

        if self.document.measure_scale is not None:
            return self.document.measure_scale
        if 0 <= page < self.document.page_count:
            try:
                found = core_measure.page_scale(self.document.doc[page], point)
            except Exception:
                found = None
            if found is not None:
                return found
        return core_measure.Scale()

    def _update_measure_bar(self) -> None:
        from .measure import scale_text

        tool = self._tools.get("measure")
        mode = tool.mode if isinstance(tool, MeasureTool) else "distance"
        self.annotation_bar.set_measure(mode, scale_text(self._measure_scale(self.viewer.current_page)))

    def _measure_mode_changed(self, mode: str) -> None:
        tool = self._tools.get("measure")
        if not isinstance(tool, MeasureTool):
            return
        tool.set_mode(mode)
        self._update_measure_bar()
        if mode == "calibrate":
            Toast.show_message(self.window(), self.tr(
                "Traza una línea sobre algo cuya medida conozcas, por ejemplo una cota del plano."), duration=4500)
        elif mode != "distance" and not settings().hint_seen("measure_" + mode):
            Toast.show_message(self.window(), self.tr(
                "Haz clic en cada vértice. Para terminar, doble clic o Intro."), duration=4000)

    def _open_scale_popup(self) -> None:
        from ..core import measure as core_measure
        from .measure import ScalePopup

        page = self.viewer.current_page
        try:
            from_document = core_measure.page_scale(self.document.doc[page])
        except Exception:
            from_document = None
        popup = ScalePopup(self._measure_scale(page), from_document, self.annotation_bar)
        popup.picked.connect(self._set_measure_scale)
        popup.calibrateRequested.connect(lambda: self._measure_mode_changed("calibrate"))
        popup.show_below(self.annotation_bar.scale_button)

    def _set_measure_scale(self, scale) -> None:
        self.document.measure_scale = scale
        self._update_measure_bar()

    def _calibrate_measure(self, length_pt: float) -> None:
        from .measure import CalibrateDialog, scale_text

        dialog = CalibrateDialog(length_pt, self._measure_scale(self.viewer.current_page).unit, self)
        accepted = dialog.exec() == CalibrateDialog.DialogCode.Accepted
        if accepted:
            self.document.measure_scale = dialog.scale()
        self._measure_mode_changed("distance")
        if accepted:
            Toast.show_message(self.window(), self.tr("Escala calibrada: {0}").format(
                scale_text(self.document.measure_scale)), kind="success")

    def _stamp_changed(self, choice) -> None:
        choice.save()
        tool = self._tools.get("stamp")
        if isinstance(tool, StampTool):
            tool.set_choice(choice)

    def _style_changed(self, name: str, style) -> None:
        tool = self._tools.get(name)
        if tool is not None and hasattr(tool, "set_style"):
            tool.set_style(style)
        elif name in STYLED_TOOLS:
            from .interaction import save_style

            save_style(name, style)

    # ======================================================================
    # Páginas
    # ======================================================================
    def target_pages(self) -> list[int]:
        if self._menu_pages:
            return list(self._menu_pages)  # el menú del botón derecho sobre una página: esa página
        view = self.page_view()
        # Una selección de miniaturas que no se ve (panel cerrado o en otra vista) no cuenta: Ctrl+Mayús+R giraría
        # páginas elegidas hace rato. Entonces vale la página que se está viendo.
        selected = view.selected_pages() if view.isVisible() and not view.visibleRegion().isEmpty() else []
        return selected if selected else [self.viewer.current_page]

    def _edit(self, label: str, operation, pages=None, rewrite: bool = False):
        # Lo que se esté escribiendo en la página (un cuadro de texto, un campo) se termina antes: si no, al
        # girar, borrar o mover páginas acabaría en otra.
        self.finish_editing()
        try:
            return self.document.edit(label, operation, pages, rewrite=rewrite)
        except BlackPdfError as exc:
            show_error(self, exc)
        except Exception as exc:
            show_error(self, exc, label)
        return None

    def rotate_pages(self, angle: int, pages: list[int] | None = None) -> None:
        pages = pages or self.target_pages()
        self._edit(self.tr("Girar páginas"), lambda doc: core_pages.rotate_pages(doc, pages, angle), pages)

    def delete_pages(self, pages: list[int] | None = None) -> None:
        pages = pages or self.target_pages()
        self.finish_editing()
        try:
            self.document.edit(self.tr("Eliminar páginas"), lambda doc: core_pages.delete_pages(doc, pages))
        except BlackPdfError as exc:
            show_error(self, exc)
            return
        except Exception as exc:
            show_error(self, exc, self.tr("Eliminar páginas"))
            return
        count = len(pages)
        text = self.tr("Página eliminada") if count == 1 else self.tr("{0} páginas eliminadas").format(count)
        Toast.show_message(self.window(), text, self.tr("Deshacer"), self.undo)

    def duplicate_pages(self) -> None:
        pages = self.target_pages()
        result = self._edit(self.tr("Duplicar páginas"), lambda doc: core_pages.duplicate_pages(doc, pages))
        if result:
            self.page_view().select_pages(result)

    def move_pages(self, rows: list, target: int) -> None:
        if not rows:
            return
        order = core_pages.moved_order(self.document.page_count, sorted(set(rows)), target)
        if order == list(range(self.document.page_count)):
            return  # soltada en su sitio: ni cambio ni paso de deshacer
        result = self._edit(self.tr("Mover páginas"), lambda doc: core_pages.move_pages(doc, rows, target))
        if result:
            QTimer.singleShot(0, lambda: self.page_view().select_pages(result))

    def insert_blank(self, after: bool = True) -> None:
        pages = self.target_pages()
        index = (max(pages) + 1) if after else min(pages)
        result = self._edit(self.tr("Insertar página en blanco"), lambda doc: core_pages.insert_blank_page(doc, index))
        if result is not None:
            QTimer.singleShot(0, lambda: (self.page_view().select_pages([result]), self.viewer.go_to_page(result)))

    def add_document_pages(self) -> None:
        """Añade otro PDF (o imágenes) al final del documento."""
        paths, _ = QFileDialog.getOpenFileNames(self, self.tr("Añadir PDF"), settings().last_directory, open_filter())
        if not paths:
            return
        settings().last_directory = paths[0]
        self.insert_files(paths, self.document.page_count)

    def insert_from_file(self, after: bool = True) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, self.tr("Insertar páginas de otro archivo"),
                                                settings().last_directory, open_filter())
        if not paths:
            return
        settings().last_directory = paths[0]
        pages = self.target_pages()
        self.insert_files(paths, (max(pages) + 1) if after else min(pages))

    def insert_files(self, paths: list, index: int) -> None:
        sources = []
        for path in paths:
            password = None
            try:
                if is_pdf_file(path) and needs_password(path):
                    retry = False
                    while True:  # una contraseña equivocada se vuelve a pedir, sin repetir toda la inserción
                        password = ask_password(self, path, retry)
                        if password is None:
                            return
                        try:
                            open_pdf(path, password).close()
                            break
                        except WrongPasswordError:
                            retry = True
            except BlackPdfError as exc:
                show_error(self, exc)
                return
            sources.append((path, password))

        def operation(doc):
            position = index
            inserted = []
            for path, password in sources:
                added = core_pages.insert_pdf_pages(doc, path, position, password=password)
                inserted.extend(added)
                position += len(added)
            return inserted

        result = self._edit(self.tr("Insertar páginas"), operation)
        if result:
            count = len(result)
            text = self.tr("1 página añadida") if count == 1 else self.tr("{0} páginas añadidas").format(count)
            Toast.show_message(self.window(), text + ". " + self.tr("Arrastra las miniaturas para colocarlas."),
                               kind="success")
            QTimer.singleShot(0, lambda: (self.page_view().select_pages(result), self.viewer.go_to_page(result[0])))

    def redact_search_results(self, query: str) -> None:
        from ..core.annotations import redact_text

        count = len(self.search_controller.hits)
        if not query or not count:
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(self.tr("Censurar"))
        box.setText("<b>" + self.tr("¿Censurar {0} apariciones de «{1}»?").format(count, query) + "</b>")
        box.setInformativeText(self.tr(
            "El texto se eliminará del documento, también de las notas y los comentarios, y en las páginas quedará "
            "un recuadro negro en su lugar. "
            "Puedes deshacerlo con Ctrl+Z mientras no cierres el documento."))
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        box.button(QMessageBox.StandardButton.Yes).setText(self.tr("Censurar"))
        box.button(QMessageBox.StandardButton.Cancel).setText(self.tr("Cancelar"))
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        result = self._edit(self.tr("Censurar"), lambda doc: redact_text(doc, query), rewrite=True)
        if result:
            self.search_bar.close_bar()
            Toast.show_message(self.window(), self.tr("{0} apariciones censuradas").format(result),
                               self.tr("Deshacer"), self.undo)

    def extract_pages(self) -> None:
        pages = self.target_pages()
        spec = format_page_ranges(pages)
        self.request_tool("extract", {"pages": spec})

    def request_tool(self, tool_id: str, preset: dict | None = None) -> None:
        options = dict(preset or {})
        selected = self.page_view().selected_pages()
        options.setdefault("pages", format_page_ranges(selected) if len(selected) > 1 else "")
        self.toolRequested.emit(tool_id, options)

    # ======================================================================
    # Menús contextuales
    # ======================================================================
    def _page_actions(self, menu: QMenu) -> None:
        count = len(self.target_pages())
        plural = count > 1
        menu.addAction(icons.icon("rotate-cw"), self.tr("Girar a la derecha"), lambda: self.rotate_pages(90))
        menu.addAction(icons.icon("rotate-ccw"), self.tr("Girar a la izquierda"), lambda: self.rotate_pages(-90))
        menu.addSeparator()
        menu.addAction(icons.icon("copy"), self.tr("Duplicar páginas") if plural else self.tr("Duplicar página"), self.duplicate_pages)
        menu.addAction(icons.icon("file-plus-2"), self.tr("Insertar página en blanco detrás"), lambda: self.insert_blank(True))
        menu.addAction(icons.icon("file-plus-2"), self.tr("Insertar página en blanco delante"), lambda: self.insert_blank(False))
        menu.addAction(icons.icon("file-input"), self.tr("Insertar desde archivo..."), lambda: self.insert_from_file(True))
        if count == 1 and self.document.doc.is_pdf:
            menu.addAction(icons.icon("hash"), self.tr("Numerar desde esta página..."),
                           lambda: self.edit_page_labels(self.target_pages()[0]))
        menu.addSeparator()
        menu.addAction(icons.icon("file-output"), self.tr("Extraer páginas..."), self.extract_pages)
        menu.addAction(icons.icon("image"), self.tr("Exportar como imagen..."),
                       lambda: self.request_tool("to_images", {"pages": format_page_ranges(self.target_pages())}))
        menu.addSeparator()
        delete = menu.addAction(icons.icon("trash-2", icons.ROLE_DANGER),
                                self.tr("Eliminar páginas") if plural else self.tr("Eliminar página"), self.delete_pages)
        delete.setShortcut(QKeySequence(QKeySequence.StandardKey.Delete))

    def _thumbnail_menu(self, pos: QPoint, view: ThumbnailView | None = None) -> None:
        view = view or self.thumbnails
        index = view.indexAt(pos)
        if index.isValid() and index.row() not in view.selected_pages():
            view.select_pages([index.row()])
        menu = QMenu(self)
        self._page_actions(menu)
        shortcut_hints(menu).exec(view.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _viewer_menu(self, global_pos, hit) -> None:
        menu = QMenu(self)
        # Sin leer las palabras: tras Ctrl+A en un escaneo de mil páginas, el menú no debe esperar a todas.
        if self.viewer.has_selection():
            menu.addAction(icons.icon("copy"), self.tr("Copiar"), QKeySequence("Ctrl+C"), self.copy)
            menu.addAction(icons.icon("highlighter"), self.tr("Resaltar"), lambda: self._markup_selection("highlight"))
            menu.addAction(icons.icon("underline"), self.tr("Subrayar"), lambda: self._markup_selection("underline"))
            menu.addAction(icons.icon("strikethrough"), self.tr("Tachar"), lambda: self._markup_selection("strikeout"))
            menu.addAction(icons.icon("search"), self.tr("Buscar en el documento"), self.find)
            menu.addSeparator()
        model = self.viewer.model_at(hit)
        if model is not None:
            menu.addAction(icons.icon("box"), self.tr("Ver el modelo 3D"), lambda: self.open_model(model))
            menu.addSeparator()
        editor = getattr(self.viewer.tool, "editor", None)
        if hit is not None and editor is not None:
            # Con la herramienta de selección, el botón derecho sobre una anotación la elige y ofrece qué hacer con ella.
            found = editor.annotation_at(self.viewer.page_to_viewport(hit.page, hit.point))
            if found is not None:
                editor.select(*found)
            if editor.info is not None and found is not None:
                info = editor.info
                if info.kind == "FreeText" and info.styles:
                    menu.addAction(icons.icon("text-cursor-input"), self.tr("Cambiar el texto"), editor.edit_text)
                if info.copyable:
                    menu.addAction(icons.icon("copy"), self.tr("Copiar la anotación"), QKeySequence("Ctrl+C"), editor.copy)
                    if info.deletable:
                        menu.addAction(icons.icon("scissors"), self.tr("Cortar la anotación"), QKeySequence("Ctrl+X"),
                                       editor.cut)
                    menu.addAction(icons.icon("copy"), self.tr("Duplicar la anotación"), editor.duplicate)
                if info.deletable:
                    menu.addAction(icons.icon("trash-2", icons.ROLE_DANGER), self.tr("Borrar la anotación"),
                                   QKeySequence(QKeySequence.StandardKey.Delete), editor.delete)
                menu.addSeparator()
        if hit is not None and editor is not None:
            from .annotation_select import _clipboard_has_annotation

            if _clipboard_has_annotation():
                point = self.viewer.page_to_viewport(hit.page, hit.point)
                menu.addAction(icons.icon("file-input"), self.tr("Pegar la anotación aquí"), QKeySequence("Ctrl+V"),
                               lambda: editor.paste_at(hit.page, point))
                menu.addSeparator()
        if hit is not None:
            from ..core.annotations import annotation_at

            tolerance = 4 / max(self.viewer.scale, 0.1)
            page = self.document.doc[hit.page]
            xref = annotation_at(page, (hit.point.x(), hit.point.y()), tolerance)
            note = xref is not None and any(x == xref and kind == pymupdf.PDF_ANNOT_TEXT
                                            for x, kind, _id in page.annot_xrefs())
            if note and editor is None:
                # Con la herramienta de selección basta un clic en la nota; con las de dibujar, no.
                menu.addAction(icons.icon("message-square-text"), self.tr("Ver el comentario"),
                               lambda: self.show_comments(reveal_xref=xref))
            menu.addAction(icons.icon("sticky-note"), self.tr("Añadir nota aquí"),
                           lambda: self._note_placed(hit.page, hit.point))
            menu.addAction(icons.icon("box"), self.tr("Insertar modelo 3D..."), lambda: self.insert_model_3d())
            menu.addAction(icons.icon("text-select"), self.tr("Seleccionar texto de la página"),
                           lambda: self.viewer.select_page_text(hit.page))
            menu.addSeparator()
            self.page_view().select_pages([hit.page])
            # Con el panel de páginas cerrado esa selección no se ve y no contaría: el menú es de esta página.
            self._menu_pages = [hit.page]
            # Lo de la página, en su submenú: con todo en una lista el menú no cabía en un portátil.
            self._page_actions(menu.addMenu(icons.icon("file"), self.tr("Página")))
            menu.addSeparator()
        menu.addAction(icons.icon("move-horizontal"), self.tr("Ajustar al ancho"), lambda: self.viewer.set_fit_mode("width"))
        menu.addAction(icons.icon("scan"), self.tr("Página completa"), lambda: self.viewer.set_fit_mode("page"))
        try:
            shortcut_hints(menu).exec(global_pos)
        finally:
            self._menu_pages = None
        menu.deleteLater()

    # ---------- notas ----------
    def _choose_note_place(self) -> None:
        """«Añadir nota» en el panel: se elige el sitio con un clic en la página."""
        self.set_tool("note")
        Toast.show_message(self.window(), self.tr("Haz clic en la página donde quieras la nota."), duration=3000)

    def _note_placed(self, page: int, point) -> None:
        """Sitio elegido: la nota se escribe (texto y color) en el panel de comentarios."""
        if self._tool_name != "note":
            self.set_tool("note")
        tool = self._tools.get("note")
        if isinstance(tool, NoteTool):
            tool.pending = (page, QPointF(point))
            tool.update()
        self.show_comments()
        self.comments.start_note(page, QPointF(point))

    def _note_color_changed(self, value: str) -> None:
        tool = self._tools.get("note")
        if isinstance(tool, NoteTool):
            tool.style.color = value
            tool.update()

    def _note_finished(self) -> None:
        tool = self._tools.get("note")
        if isinstance(tool, NoteTool):
            tool.cancel()
        if self._tool_name == "note":
            self.set_tool("select")

    def _markup_selection(self, kind: str) -> None:
        from ..core import annotations as core_annots
        from ..core.text import line_rects
        from .interaction import load_style

        # Una selección puede cruzar páginas: una marca por página, todas en un solo paso de deshacer.
        with self._busy(len(self.viewer.selection_pages()) > BUSY_PAGES):
            marks = [(page, line_rects(words)) for page in self.viewer.selection_pages()
                     if (words := self.viewer.selected_words(page))]
        if not marks:
            return
        style = load_style(kind)
        labels = {"highlight": self.tr("Resaltar"), "underline": self.tr("Subrayar"), "strikeout": self.tr("Tachar")}
        self._edit(
            labels[kind],
            lambda doc: [core_annots.add_text_markup(doc[page], kind, rects, style.rgb(), style.opacity).xref
                         for page, rects in marks][0],
            [page for page, _ in marks],
        )
        self.viewer.clear_selection()

    # ======================================================================
    # Archivo
    # ======================================================================
    def copy(self) -> None:
        if self.split_pane is not None and self.split_pane.viewer is not None and self.split_pane.viewer.hasFocus():
            if self.split_pane.viewer.copy_selection():
                Toast.show_message(self.window(), self.tr("Texto copiado"), kind="success", duration=1800)
            return
        with self._busy(len(self.viewer.selection_pages()) > BUSY_PAGES):
            copied = self.viewer.copy_selection()
        if copied:
            Toast.show_message(self.window(), self.tr("Texto copiado"), kind="success", duration=1800)

    @contextmanager
    def _busy(self, slow: bool = True):
        """Cursor de espera mientras dura algo que puede tardar (leer el texto de cientos de páginas)."""
        if slow:
            QGuiApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            yield
        finally:
            if slow:
                QGuiApplication.restoreOverrideCursor()

    def undo(self) -> None:
        # Lo que se está escribiendo en un campo cuenta como un paso: deshacer lo quita (y rehacer lo devuelve).
        self.finish_editing()
        self.document.undo()

    def redo(self) -> None:
        self.finish_editing()
        self.document.redo()

    def finish_editing(self) -> None:
        """Termina lo que se esté escribiendo sobre la página (un campo de formulario, un cuadro de texto), para que
        cuente al guardar, imprimir o usar una herramienta."""
        tool = self.viewer.tool
        if tool is not None:
            tool.finish_editing()

    # ---------- formularios ----------
    @property
    def form_filler(self):
        """El que rellena los campos de formulario en la página (el de la herramienta de selección)."""
        return getattr(self._tools.get("select"), "filler", None)

    def has_form(self) -> bool:
        filler = self.form_filler
        return filler is not None and filler.has_fields()

    def _announce_form(self) -> None:
        """Un aviso discreto al abrir un formulario: se rellena en la página, y los campos se pueden resaltar o no."""
        if not self.has_form():
            return
        self.form_banner.show_message("", "text-cursor-input", self.tr(
            "Este documento tiene un formulario: haz clic en un campo para rellenarlo. Tab pasa al siguiente."))
        self._form_highlight_changed()

    def set_form_highlight(self, on: bool) -> None:
        """Los campos, con un tinte o sin él (en todas las pestañas: es una preferencia)."""
        settings().form_highlight = on
        window = self.window()
        tabs = list(window.document_tabs()) if hasattr(window, "document_tabs") else []
        for tab in tabs + ([] if self in tabs else [self]):
            tab._form_highlight_changed()

    def _form_highlight_changed(self) -> None:
        on = settings().form_highlight
        self.form_banner.action.setText(self.tr("Quitar el resaltado") if on else self.tr("Resaltar los campos"))
        self.viewer.viewport().update()

    def _settle_live_tool(self) -> bool:
        """Guardar con el panel en directo abierto: se pregunta si aplicarlo, porque las páginas ya lo enseñan."""
        panel = self.live_panel
        if panel is None or self._closing_live or not panel.tool.form.is_ready():
            return True
        answer = confirm_unapplied(self, panel.tool.title())
        if answer == QMessageBox.StandardButton.Save:
            self.apply_live_tool()
            return self.live_panel is None or self._closing_live  # si no se pudo aplicar, no se guarda
        return answer == QMessageBox.StandardButton.Discard

    def save(self) -> bool:
        self.finish_editing()
        if not self._settle_live_tool():
            return False
        if not self.document.path:
            return self._choose_path_and_save()
        if not self.document.is_modified:
            # Nunca se reescribe un archivo sin cambios (rompería, por ejemplo, sus firmas digitales).
            Toast.show_message(self.window(), self.tr("No hay cambios que guardar"), duration=1800)
            return True
        stamp = self._file_stamp()
        if self._disk_conflict or (stamp is not None and self._disk_stamp is not None and stamp != self._disk_stamp):
            # Otro programa ha cambiado el archivo: guardar encima se llevaría por delante esa versión.
            choice = self._confirm_overwrite_changed()
            if choice == "save_as":
                return self._choose_path_and_save()
            if choice != "replace":
                return False
        if self._signatures and not self.document.saves_incrementally:
            answer = QMessageBox.question(
                self, self.tr("Documento firmado"),
                self.tr("Este documento tiene firmas digitales. Si lo guardas con cambios, sus firmas dejarán de "
                        "ser válidas.\n\n¿Guardar de todos modos? Con «Guardar como» el original conserva las firmas."),
            )
            if answer != QMessageBox.StandardButton.Yes:
                return False
        return self._save_to(self.document.path)

    def _autosave(self, force: bool = False) -> bool:
        """Renueva la copia de recuperación si hay cambios nuevos y no se está editando ahora mismo."""
        document = self.document
        if not document.is_modified:
            self._uncopied_since = None  # deshacer hasta lo guardado deja avisos de cambio, pero nada que copiar
            return False
        revision = self._revision
        if revision == self._recovery_revision:
            return False
        now = time.monotonic()
        if not force:
            waited = now - (self._uncopied_since if self._uncopied_since is not None else now)
            if now - self._last_edit < RECOVERY_IDLE and waited < RECOVERY_MAX_WAIT:
                return False  # a media edición no se para la ventana: ya se hará al parar un momento
            if now < self._recovery_retry:
                return False
        try:
            data = document.recovery_bytes(core_recovery.MAX_BYTES)
        except Exception:
            self._recovery_retry = now + RECOVERY_RETRY
            return False  # se vuelve a intentar más adelante
        if data is None or len(data) > core_recovery.MAX_BYTES:
            # Cifrado o demasiado grande: no deja copia, y no se vuelve a mirar hasta el siguiente cambio.
            self._recovery_revision = revision
            self._uncopied_since = None
            recovery().discard(self._recovery_key)
            return False
        if not recovery().store(self._recovery_key, data, document.display_name, document.path):
            self._recovery_retry = now + RECOVERY_RETRY
            return False  # disco lleno o sin permiso: la copia anterior sigue ahí y se reintenta luego
        self._recovery_revision = revision  # solo cuando la copia está escrita de verdad
        self._uncopied_since = None
        self._recovery_retry = 0.0
        self._settle_recovered()
        return True

    def _note_change(self, *_args) -> None:
        self._revision += 1
        self._last_edit = time.monotonic()
        if self._uncopied_since is None:
            self._uncopied_since = self._last_edit

    def _settle_recovered(self) -> None:
        """La copia de la que se recuperó este documento ya no hace falta: hay una nueva, se ha guardado o se
        ha cerrado a sabiendas."""
        entry, self._recovered_from = self._recovered_from, None
        if entry is not None:
            recovery().finish([entry])

    def _drop_recovery(self) -> None:
        self._recovery_revision = None
        self._uncopied_since = None
        self._recovery_retry = 0.0
        recovery().discard(self._recovery_key)
        self._settle_recovered()

    def _confirm_overwrite_changed(self) -> str:
        """El archivo ha cambiado fuera desde que se abrió: «replace» (pisarlo), «save_as» o «cancel»."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(self.tr("El archivo ha cambiado"))
        box.setText("<b>" + self.tr("«{0}» ha cambiado fuera de BlackPDF").format(self.document.display_name) + "</b>")
        box.setInformativeText(self.tr(
            "Si lo guardas ahora, tu versión sustituirá a la que hay en el disco. Con «Guardar como» conservas las dos."))
        replace = box.addButton(self.tr("Sustituir"), QMessageBox.ButtonRole.DestructiveRole)
        save_as = box.addButton(self.tr("Guardar como..."), QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(box.addButton(self.tr("Cancelar"), QMessageBox.ButtonRole.RejectRole))
        box.exec()
        clicked = box.clickedButton()
        return "replace" if clicked is replace else "save_as" if clicked is save_as else "cancel"

    def save_as(self) -> bool:
        self.finish_editing()
        return self._settle_live_tool() and self._choose_path_and_save()

    def _choose_path_and_save(self) -> bool:
        suggested = self.document.suggested_path
        if not Path(suggested).is_absolute():
            suggested = str(Path(settings().last_directory) / suggested)
        path = ask_save_path(self, self.tr("Guardar como"), suggested, pdf_filter())
        if not path:
            return False
        settings().last_directory = path
        if self._open_elsewhere(path):
            QMessageBox.warning(self, self.tr("Guardar como"), self.tr(
                "«{0}» está abierto en otra pestaña. Ciérrala antes de sustituirlo, o guarda con otro nombre."
            ).format(Path(path).name))
            return False
        return self._save_to(path)

    def _open_elsewhere(self, path: str) -> bool:
        """Si ese archivo está abierto en otra pestaña: guardar encima dejaría dos pestañas con el mismo archivo."""
        if self.documents_provider is None:
            return False
        try:
            target = Path(path).resolve()
            return any(document is not self.document and document.path and Path(document.path).resolve() == target
                       for _name, document in self.documents_provider())
        except OSError:
            return False

    def _save_to(self, path: str) -> bool:
        self.viewer.setCursor(Qt.CursorShape.WaitCursor)
        try:
            self.document.save(path)
        except BlackPdfError as exc:
            show_error(self, exc)
            return False
        except Exception as exc:
            show_error(self, exc, "Guardar")
            return False
        finally:
            self.viewer.unsetCursor()
        settings().add_recent(path)
        self._watch_file()  # lo que acabamos de escribir no es «un cambio de otro programa»
        Toast.show_message(self.window(), self.tr("Guardado en {0}").format(Path(path).name), kind="success", duration=2200)
        if self._signatures:
            self._signatures = []
            self.signature_banner.hide()
            QTimer.singleShot(0, self._check_signatures)
        self.titleChanged.emit()
        return True

    def maybe_close(self) -> bool:
        tool = self.viewer.tool
        if tool is not None:
            tool.deactivate()
        if not self.document.is_modified:
            return True
        answer = confirm_discard(self, self.document.display_name)
        if answer == QMessageBox.StandardButton.Save:
            return self.save()
        return answer == QMessageBox.StandardButton.Discard

    def print_document(self) -> None:
        self.finish_editing()
        try:
            print_document(self, self.document, self.viewer.current_page)
        except Exception as exc:
            show_error(self, exc, "Imprimir")

    # ======================================================================
    # Modelos 3D
    # ======================================================================
    def models_3d(self) -> list:
        from ..core import model3d

        try:
            return model3d.find_models(self.document.doc)
        except Exception:
            return []

    def open_model(self, item) -> None:
        """Abre el modelo 3D en su propia ventana (o la trae al frente)."""
        from ..core import model3d
        from .model3d_window import Model3DWindow, show_window

        window = self._model_windows.get(item.xref)
        if window is not None:
            show_window(window)
            return
        try:
            embedded = model3d.extract_from_pdf(self.document.doc, item.xref)
        except BlackPdfError as exc:
            show_error(self, exc)
            return
        name = self.document.short_name
        window = Model3DWindow(name, self.tr("Página {0}").format(item.page + 1), self.window())
        self._model_windows[item.xref] = window
        window.closed.connect(lambda xref=item.xref: self._model_windows.pop(xref, None))
        window.load("blackpdf.core.model3d:load_embedded", embedded, name)
        show_window(window)

    def show_models(self) -> None:
        """Abre el único modelo 3D o deja elegir entre varios."""
        found = self.models_3d()
        if not found:
            Toast.show_message(self.window(), self.tr("Este documento no contiene modelos 3D"))
            return
        if len(found) == 1:
            self.open_model(found[0])
            return
        menu = QMenu(self)
        for item in found:
            menu.addAction(icons.icon("box"), self.tr("Página {0} · {1}").format(item.page + 1, item.format),
                           lambda i=item: self.open_model(i))
        menu.exec(QCursor.pos())
        menu.deleteLater()

    # ---------- insertar modelos 3D ----------
    def insert_model_3d(self, path: str = "", already_attached: bool = False) -> None:
        """Mete una pieza 3D en el PDF: en un recuadro que se dibuja o en una página nueva."""
        from PySide6.QtWidgets import QDialog

        from .dialogs.model3d_insert import Insert3DDialog

        if self._organizing:
            self.set_organize_mode(False)
        dialog = Insert3DDialog(self, path, already_attached)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        options = dialog.options()
        if options.placement == "page":
            size = self.document.page_size(self.viewer.current_page)
            margin = min(size.width(), size.height()) * 0.06
            self._prepare_model(options, None, None,
                                (size.width() - 2 * margin) / max(1.0, size.height() - 2 * margin))
            return
        tool = PlaceRectTool(self.viewer)
        tool.placed.connect(lambda page, rect: self._prepare_model(options, page, rect, rect.width / rect.height))
        tool.finished.connect(lambda: self.set_tool("select"))
        self._tool_name = "place"
        self.viewer.set_tool(tool)
        self.annotation_bar.set_active("")
        Toast.show_message(self.window(), self.tr("Arrastra un recuadro donde quieras la vista 3D (Esc para cancelar)"),
                           duration=6000)

    def _prepare_model(self, options, page, rect, aspect: float) -> None:
        """Convierte la pieza en segundo plano (un STEP grande puede tardar) y luego la inserta."""
        from PySide6.QtWidgets import QProgressDialog

        progress = QProgressDialog(self.tr("Preparando el modelo 3D..."), self.tr("Cancelar"), 0, 0, self.window())
        progress.setWindowTitle(self.tr("Insertar modelo 3D"))
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        task = tasks.start("blackpdf.core.model3d.insert:prepare", options.path, aspect, options.background)

        def finished(handler):
            def call(*args):
                progress.close()
                progress.deleteLater()
                self._model_task = None
                handler(*args)
            return call

        task.signals.progress.connect(lambda done, total: (progress.setRange(0, total), progress.setValue(done)))
        task.signals.succeeded.connect(finished(lambda prepared: self._insert_prepared(options, page, rect, prepared)))
        task.signals.failed.connect(finished(lambda exc: show_error(self, exc)))
        task.signals.crashed.connect(finished(lambda details: show_crash(self, details)))
        task.signals.cancelled.connect(finished(lambda: None))
        progress.canceled.connect(task.cancel)
        progress.show()
        self._model_task = task

    def _insert_prepared(self, options, page, rect, prepared) -> None:
        from ..core import attachments as core_attachments
        from ..core.model3d import insert as model_insert

        current = self.viewer.current_page

        def operation(doc):
            if page is None:
                index, target = model_insert.new_page_rect(doc, current)
            else:
                index, target = page, rect
            model_insert.insert_model(doc, index, target, prepared)
            if options.attach_original:
                core_attachments.add_attachment(doc, options.path, self.tr("Archivo original del modelo 3D"))
            return index

        index = self._edit(self.tr("Insertar modelo 3D"), operation)
        if index is None:
            return
        QTimer.singleShot(0, lambda: self.viewer.go_to_page(index))
        Toast.show_message(self.window(), self.tr("Modelo 3D insertado. Haz clic en él para verlo en 3D."),
                           self.tr("Deshacer"), self.undo, kind="success", duration=6000)

    def edit_page_labels(self, start_at: int | None = None) -> None:
        """Etiquetas de página: «i, ii, iii», «A-101»... (se puede deshacer)."""
        from ..core import page_labels
        from .dialogs.page_labels import PageLabelsDialog

        if not self.document.doc.is_pdf:
            return
        dialog = PageLabelsDialog(page_labels.read_rules(self.document.doc), self.document.page_count, self, start_at)
        if dialog.exec() != PageLabelsDialog.DialogCode.Accepted:
            return
        rules = dialog.rules()
        self._edit(self.tr("Etiquetas de página"), lambda doc: page_labels.set_rules(doc, rules) or True)

    def show_properties(self) -> None:
        from ..core import metadata

        values = metadata.read_metadata(self.document.doc) if self.document.doc.is_pdf else None
        dialog = PropertiesDialog(document_info(self.document.doc), self.document.path, self, values)
        if dialog.exec() == PropertiesDialog.DialogCode.Accepted and values is not None and dialog.changes():
            changes = dialog.changes()
            if self._edit(self.tr("Cambiar propiedades"), lambda doc: metadata.set_metadata(doc, changes) or True):
                Toast.show_message(self.window(), self.tr("Propiedades cambiadas. Guarda el PDF para conservarlas."),
                                   kind="success")

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        if not event.spontaneous():
            # Otra pestaña al frente: lo dibujado de esta no hace falta (con varias pestañas grandes se acumulaban
            # cientos de MB). Las miniaturas se quedan y al volver se ve en seguida.
            self.renderer.release()

    def shutdown(self) -> None:
        self.remember_position()
        # Cerrada a sabiendas (guardando o descartando): su copia de recuperación ya no hace falta.
        self._recovery_timer.stop()
        self._drop_recovery()
        if self._presentation is not None:
            self._presentation.close()
        for window in list(self._model_windows.values()):
            window.close()
        if self.split_pane is not None:
            self.split_pane.shutdown()
        self.search_controller.stop()
        self.assistant.shutdown()
        if self.viewer.tool is not None:
            self.viewer.tool.cancel()
