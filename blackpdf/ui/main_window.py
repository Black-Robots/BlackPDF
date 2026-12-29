"""Ventana principal: cabecera con pestañas, inicio y documentos abiertos."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QProcess, QSize, Qt, QTimer
from PySide6.QtGui import QAction, QCloseEvent, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QStackedWidget,
    QTabBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .. import APP_NAME, __version__
from ..core.document import OPENABLE_EXTENSIONS, is_pdf_file
from ..core.model3d import MODEL_EXTENSIONS
from ..core import updates as core_updates
from ..core.errors import BlackPdfError, FileOpenError, PasswordRequiredError, WrongPasswordError
from ..core.markdown import MARKDOWN_EXTENSIONS
from . import i18n, icons, platform, tasks, theme, tools
from .command_palette import Command, CommandPalette
from .compare_view import CompareTab
from .dialogs.about import AboutDialog, ShortcutsDialog
from .dialogs.base import SourceContext
from .dialogs.common import ask_password
from .dialogs.forms import FormFillDialog
from .document import PdfDocument
from .document_tab import DocumentTab
from .live_tools import LIVE_TOOLS
from .markdown_view import MarkdownTab
from .keys import shortcut_text
from .errors import show_error
from .home import HomePage
from .updates import UpdateChecker, UpdateDialog, check_due
from .settings import settings
from .widgets import (
    IconButton,
    SearchPill,
    SplitButton,
    TabCloseButton,
    Toast,
    dropped_paths,
    format_icon,
    menu_section,
    open_any_filter,
    open_filter,
    shortcut_hints,
)


class HeaderTabBar(QTabBar):
    """Pestañas de la cabecera: el «+» va justo detrás de la última."""

    def mouseReleaseEvent(self, event) -> None:
        # Clic con la rueda en una pestaña: se cierra, como en un navegador.
        if event.button() == Qt.MouseButton.MiddleButton:
            index = self.tabAt(event.position().toPoint())
            if index > 0:
                self.tabCloseRequested.emit(index)
                return
        super().mouseReleaseEvent(event)


    def minimumSizeHint(self) -> QSize:
        # Qt reserva siempre el sitio de las flechas de desplazamiento; si todas
        # las pestañas caben no hacen falta y dejarían un hueco antes del «+».
        minimum = super().minimumSizeHint()
        return QSize(min(minimum.width(), self.sizeHint().width()), minimum.height())

    def minimumTabSizeHint(self, index: int) -> QSize:
        # Sin sitio, las pestañas de documentos se acortan solo hasta aquí y luego se
        # desplazan con las flechas: así el nombre se sigue leyendo.
        size = super().minimumTabSizeHint(index)
        if index > 0:
            size.setWidth(max(size.width(), min(self.tabSizeHint(index).width(), 172)))
        return size


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(icons.app_icon())
        self.setAcceptDrops(True)
        self.setMinimumSize(QSize(900, 600))
        self.restart_paths: list[str] | None = None
        """Documentos que reabrir si la ventana se cerró para reiniciar (cambio de idioma)."""
        self._tabs: list[QWidget] = []
        self._closed_paths: list[str] = []
        """Archivos de las pestañas cerradas, para reabrirlos (Ctrl+Mayús+T)."""
        self._actions: list[QAction] = []
        self._fullscreen_restore = False
        self._model_windows: dict[str, QWidget] = {}

        central = QWidget(self)
        central.setObjectName("Window")
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.header = self._build_header()
        root.addWidget(self.header)
        self.stack = QStackedWidget(central)
        root.addWidget(self.stack, 1)
        self.setCentralWidget(central)

        self.home = HomePage(self)
        self.home.openRequested.connect(self.open_dialog)
        self.home.filesDropped.connect(self.open_files)
        self.home.recentActivated.connect(lambda path: self.open_files([path]))
        self.home.sessionRequested.connect(lambda: self.open_files(settings().session_paths()))
        self.home.toolActivated.connect(lambda tool_id: self.launch_tool(tool_id, from_home=True))
        self._add_page(self.home, icons.icon("house"), self.tr("Inicio"), closable=False)
        self.tab_bar.setTabToolTip(0, self.tr("Inicio"))

        self.palette_overlay = CommandPalette(central)
        self._install_actions()
        theme.manager().changed.connect(self._theme_changed)

        geometry = settings().window_geometry()
        if geometry is not None:
            self.restoreGeometry(geometry)
        else:
            self.resize(1320, 860)
        self._update_window_title()
        QTimer.singleShot(0, self._theme_changed)

        self._update_checker = UpdateChecker(self)
        self._update_checker.available.connect(self._update_available)
        self._update_checker.upToDate.connect(self._update_up_to_date)
        self._update_checker.failed.connect(self._update_failed)
        self._manual_update_check = False
        if check_due():
            # Como mucho una vez al mes, unos segundos después de arrancar para no retrasar la apertura.
            QTimer.singleShot(4000, self._update_checker.check)

    # ======================================================================
    # Cabecera
    # ======================================================================
    def _build_header(self) -> QFrame:
        header = QFrame(self)
        header.setObjectName("Header")
        header.setFixedHeight(52)
        layout = QHBoxLayout(header)
        layout.setContentsMargins(18, 0, 10, 0)
        layout.setSpacing(6)
        brand = QLabel(APP_NAME)
        brand.setProperty("role", "brand")
        layout.addWidget(brand)
        layout.addSpacing(14)

        self.tab_bar = HeaderTabBar(header)
        self.tab_bar.setDocumentMode(True)
        self.tab_bar.setTabsClosable(True)
        self.tab_bar.setMovable(True)
        self.tab_bar.tabMoved.connect(self._tab_moved)
        self._fixing_home = False
        self.tab_bar.setExpanding(False)
        self.tab_bar.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.tab_bar.setUsesScrollButtons(True)
        self.tab_bar.setIconSize(QSize(16, 16))
        self.tab_bar.setDrawBase(False)
        self.tab_bar.currentChanged.connect(self._tab_changed)
        self.tab_bar.tabCloseRequested.connect(self.close_tab)
        self.tab_bar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tab_bar.customContextMenuRequested.connect(self._tab_menu)
        layout.addWidget(self.tab_bar, 0, Qt.AlignmentFlag.AlignVCenter)
        # «+» junto a las pestañas, como en un navegador; la flechita muestra los recientes.
        self.open_button = SplitButton("plus", self.tr("Abrir ({0})").format(shortcut_text("Ctrl+O")),
                                       self.tr("Abrir reciente"), header)
        self.open_button.clicked.connect(self.open_dialog)
        self.open_button.menu.aboutToShow.connect(self._fill_open_menu)
        layout.addWidget(self.open_button, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addStretch(1)

        self.palette_button = SearchPill(self.tr("Buscar herramientas y acciones"), shortcut_text("Ctrl+K"), header)
        self.palette_button.setToolTip(self.tr("Paleta de comandos ({0})").format(shortcut_text("Ctrl+K")))
        self.palette_button.clicked.connect(self.show_palette)
        layout.addWidget(self.palette_button)
        layout.addSpacing(6)
        menu_button = IconButton("menu", self.tr("Menú"), header)
        menu_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.app_menu = QMenu(self)
        self.app_menu.aboutToShow.connect(self._fill_app_menu)
        menu_button.setMenu(self.app_menu)
        layout.addWidget(menu_button)
        return header

    def _fill_app_menu(self) -> None:
        menu = self.app_menu
        menu.clear()
        menu.addAction(icons.icon("folder-open"), self.tr("Abrir..."), QKeySequence("Ctrl+O"), self.open_dialog)
        recent_menu = menu.addMenu(icons.icon("clock"), self.tr("Abrir reciente"))
        recent_menu.setToolTipsVisible(True)
        self._add_recents(recent_menu)
        menu.addSeparator()
        tools_menu = menu.addMenu(icons.icon("wrench"), self.tr("Herramientas"))
        for key, name in tools.categories():
            menu_section(tools_menu, name)
            for item in tools.tool_specs():
                if item.category == key:
                    tools_menu.addAction(icons.icon(item.icon), item.title, lambda t=item.id: self.launch_tool(t))
        theme_menu = menu.addMenu(icons.icon("palette"), self.tr("Tema"))
        for mode, name in (("dark", self.tr("Oscuro")), ("light", self.tr("Claro")), ("system", self.tr("Según el sistema"))):
            action = theme_menu.addAction(name, lambda m=mode: self.set_theme(m))
            action.setCheckable(True)
            action.setChecked(theme.manager().mode == mode)
        language_menu = menu.addMenu(icons.icon("languages"), self.tr("Idioma"))
        chosen = settings().language
        system_name = i18n.language_name(i18n.system_language())
        options = [("auto", self.tr("Según el sistema ({0})").format(system_name))] + list(i18n.LANGUAGES)
        for code, name in options:
            action = language_menu.addAction(name, lambda c=code: self.set_language(c))
            action.setCheckable(True)
            action.setChecked(chosen == code or (code == "auto" and chosen not in i18n.codes()))
        menu.addSeparator()
        menu.addAction(icons.icon("refresh-cw"), self.tr("Buscar actualizaciones..."), self.check_for_updates)
        session = menu.addAction(self.tr("Reabrir los documentos al iniciar"))
        session.setCheckable(True)
        session.setChecked(settings().restore_session)
        session.toggled.connect(lambda on: setattr(settings(), "restore_session", on))
        notify = menu.addAction(self.tr("Avisar de versiones nuevas"))
        notify.setCheckable(True)
        notify.setChecked(settings().check_updates)
        notify.toggled.connect(lambda on: setattr(settings(), "check_updates", on))
        menu.addAction(icons.icon("keyboard"), self.tr("Atajos de teclado"), lambda: ShortcutsDialog(self).exec())
        menu.addAction(icons.icon("info"), self.tr("Acerca de BlackPDF"), lambda: AboutDialog(self).exec())
        menu.addSeparator()
        menu.addAction(icons.icon("x"), self.tr("Salir"), QKeySequence("Ctrl+Q"), self.close)
        shortcut_hints(menu)

    def _fill_open_menu(self) -> None:
        menu = self.open_button.menu
        menu.clear()
        menu.addAction(icons.icon("folder-open"), self.tr("Abrir..."), QKeySequence("Ctrl+O"), self.open_dialog)
        menu_section(menu, self.tr("Recientes"))
        self._add_recents(menu)
        shortcut_hints(menu)

    def _add_recents(self, menu: QMenu) -> None:
        recents = [p for p in settings().recent_files() if Path(p).exists()]
        for path in recents:
            action = menu.addAction(format_icon(Path(path).suffix), Path(path).name,
                                    lambda p=path: self.open_files([p]))
            action.setToolTip(path)
        if not recents:
            empty = menu.addAction(self.tr("No hay archivos recientes"))
            empty.setEnabled(False)
        else:
            menu.addSeparator()
            menu.addAction(self.tr("Borrar lista"), self._clear_recents)

    def _clear_recents(self) -> None:
        settings().clear_recents()
        self.home.refresh_recents()

    # ======================================================================
    # Pestañas
    # ======================================================================
    def _add_page(self, widget: QWidget, icon, title: str, closable: bool = True) -> int:
        self._tabs.append(widget)
        self.stack.addWidget(widget)
        index = self.tab_bar.addTab(icon, title)
        if not closable:
            for side in (QTabBar.ButtonPosition.RightSide, QTabBar.ButtonPosition.LeftSide):
                self.tab_bar.setTabButton(index, side, None)
        else:
            close = TabCloseButton(self.tab_bar)
            close.setToolTip(self.tr("Cerrar ({0})").format(shortcut_text("Ctrl+W")))
            close.clicked.connect(lambda _=False, w=widget: self.close_tab(self._tabs.index(w)))
            self.tab_bar.setTabButton(index, QTabBar.ButtonPosition.RightSide, close)
        return index

    def _open_documents(self) -> list:
        # Sin el que se está cerrando (su pestaña aún está en la lista cuando avisa a las demás).
        return [(tab.document.display_name, tab.document) for tab in self.document_tabs()
                if not tab.document.doc.is_closed and not getattr(tab, "_closing", False)]

    def _tab_moved(self, origin: int, target: int) -> None:
        widget = self._tabs.pop(origin)
        self._tabs.insert(target, widget)
        if self._tabs[0] is not self.home and not self._fixing_home:
            # La pestaña de inicio siempre va la primera.
            self._fixing_home = True
            self.tab_bar.moveTab(self._tabs.index(self.home), 0)
            self._fixing_home = False

    def _current_widget(self) -> QWidget | None:
        index = self.tab_bar.currentIndex()
        return self._tabs[index] if 0 <= index < len(self._tabs) else None

    def current_tab(self) -> DocumentTab | None:
        index = self.tab_bar.currentIndex()
        if 0 <= index < len(self._tabs):
            widget = self._tabs[index]
            return widget if isinstance(widget, DocumentTab) else None
        return None

    def document_tabs(self) -> list[DocumentTab]:
        return [w for w in self._tabs if isinstance(w, DocumentTab)]

    def _tab_changed(self, index: int) -> None:
        if 0 <= index < len(self._tabs):
            self.stack.setCurrentWidget(self._tabs[index])
            widget = self._tabs[index]
            if isinstance(widget, DocumentTab):
                # En pantalla completa, también la pestaña a la que se pasa va sin barras.
                widget.set_sidebar_visible(not self.isFullScreen())
                QTimer.singleShot(0, widget.viewer.setFocus)
            elif isinstance(widget, MarkdownTab):
                QTimer.singleShot(0, widget.browser.setFocus)
            elif isinstance(widget, CompareTab):
                QTimer.singleShot(0, widget.focus_view)
            else:
                self.home.refresh_recents()
        self._update_window_title()
        self._update_actions()

    def _tab_title(self, tab: DocumentTab) -> str:
        return tab.document.short_name

    def _refresh_tab(self, tab: DocumentTab) -> None:
        if tab in self._tabs:
            index = self._tabs.index(tab)
            self.tab_bar.setTabText(index, self._tab_title(tab))
            self.tab_bar.setTabIcon(index, format_icon(tab.document.format_suffix))
            self.tab_bar.setTabToolTip(index, tab.document.path or tab.title())
            button = self.tab_bar.tabButton(index, QTabBar.ButtonPosition.RightSide)
            if isinstance(button, TabCloseButton):
                button.set_modified(tab.document.is_modified)
        self._update_window_title()

    def _update_window_title(self) -> None:
        tab = self.current_tab()
        widget = self._current_widget()
        if isinstance(widget, MarkdownTab):
            self.setWindowTitle(f"{Path(widget.path).name} - {APP_NAME}")
            self.setWindowModified(False)
        elif isinstance(widget, CompareTab):
            self.setWindowTitle(f"{widget.title()} - {APP_NAME}")
            self.setWindowModified(False)
        elif tab is None:
            self.setWindowTitle(APP_NAME)
            self.setWindowModified(False)
        else:
            self.setWindowTitle(f"{tab.title()}[*] - {APP_NAME}")
            self.setWindowModified(tab.document.is_modified)

    def close_tab(self, index: int) -> bool:
        if index <= 0 or index >= len(self._tabs):
            return False
        tab = self._tabs[index]
        if isinstance(tab, (MarkdownTab, CompareTab)):
            tab.shutdown()
        if isinstance(tab, DocumentTab):
            if not tab.maybe_close():
                return False
            tab.shutdown()
            tab._closing = True
            for other in self.document_tabs():
                if other is not tab:
                    other.document_closing(tab.document)
        closed = tab.document.path if isinstance(tab, DocumentTab) else getattr(tab, "path", "")
        if closed and isinstance(tab, (DocumentTab, MarkdownTab)):
            self._closed_paths = [p for p in self._closed_paths if p != closed][-19:] + [closed]
        self._tabs.pop(index)
        self.tab_bar.removeTab(index)
        self.stack.removeWidget(tab)
        tab.deleteLater()
        if isinstance(tab, DocumentTab):
            QTimer.singleShot(0, tab.document.doc.close)
        if self.tab_bar.count() == 1:
            self.tab_bar.setCurrentIndex(0)
        return True

    def close_current_tab(self) -> None:
        index = self.tab_bar.currentIndex()
        if index > 0:
            self.close_tab(index)

    def reopen_closed_tab(self) -> None:
        """Vuelve a abrir la última pestaña cerrada (si su archivo sigue ahí)."""
        while self._closed_paths:
            path = self._closed_paths.pop()
            if Path(path).exists():
                self.open_files([path])
                return
        Toast.show_message(self, self.tr("No hay pestañas cerradas que reabrir"), duration=1800)

    def _tab_menu(self, pos) -> None:
        index = self.tab_bar.tabAt(pos)
        if index <= 0:
            return
        menu = QMenu(self)
        tab = self._tabs[index]
        menu.addAction(icons.icon("x"), self.tr("Cerrar"), lambda: self.close_tab(self._tabs.index(tab)))
        menu.addAction(self.tr("Cerrar las demás"), lambda: self._close_others(tab))
        if self._closed_paths:
            menu.addAction(self.tr("Reabrir la pestaña cerrada"), QKeySequence("Ctrl+Shift+T"), self.reopen_closed_tab)
        shortcut_hints(menu)
        shown = tab.document.path if isinstance(tab, DocumentTab) else getattr(tab, "path", "")
        if shown:
            menu.addSeparator()
            menu.addAction(icons.icon("folder-open"), self.tr("Mostrar en la carpeta"),
                           lambda: platform.reveal_in_folder(shown))
        menu.exec(self.tab_bar.mapToGlobal(pos))
        menu.deleteLater()

    def _close_others(self, keep: QWidget) -> None:
        for widget in list(self._tabs):
            if widget is not keep and isinstance(widget, (DocumentTab, MarkdownTab, CompareTab)):
                if not self.close_tab(self._tabs.index(widget)):
                    return

    def next_tab(self, step: int = 1) -> None:
        count = self.tab_bar.count()
        if count > 1:
            self.tab_bar.setCurrentIndex((self.tab_bar.currentIndex() + step) % count)

    # ======================================================================
    # Abrir
    # ======================================================================
    def open_dialog(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, self.tr("Abrir"), settings().last_directory, open_any_filter())
        if paths:
            settings().last_directory = paths[0]
            self.open_files(paths)

    def open_files(self, paths: list[str]) -> None:
        last: DocumentTab | None = None
        for path in paths:
            tab = self._open_one(path)
            if tab is not None:
                last = tab
        if last is not None:
            # Antes, la anchura definitiva de las pestañas: con varias a la vez Qt
            # calcularía el desplazamiento con la barra estrecha y dejaría un hueco.
            self.header.layout().activate()
            self.tab_bar.setCurrentIndex(self._tabs.index(last))

    def open_and_raise(self, paths: list[str]) -> None:
        if self.isMinimized():
            # Sin showNormal(): una ventana maximizada y minimizada vuelve maximizada.
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        if not self.isVisible():
            self.show()
        self.raise_()
        self.activateWindow()
        self.open_files(paths)

    def _find_open(self, path: str) -> QWidget | None:
        try:
            target = Path(path).resolve()
        except OSError:
            return None
        for widget in self._tabs:
            if isinstance(widget, MarkdownTab) and Path(widget.path) == target:
                return widget
        for tab in self.document_tabs():
            if tab.document.source_path:  # una imagen abierta dos veces, una sola pestaña
                try:
                    if Path(tab.document.source_path).resolve() == target:
                        return tab
                except OSError:
                    continue
        return None

    def _open_one(self, path: str) -> QWidget | None:
        existing = self._find_open(path)
        if existing is not None:
            return existing
        if Path(path).suffix.lower() in MODEL_EXTENSIONS:
            self.open_model_file(path)
            return None
        if Path(path).suffix.lower() in MARKDOWN_EXTENSIONS:
            return self.open_markdown(path)
        # Uno que ya no existe sigue adelante: al abrirlo se avisa de que no está y se quita de recientes.
        if Path(path).suffix.lower() not in OPENABLE_EXTENSIONS and Path(path).exists() and not is_pdf_file(path):
            Toast.show_message(self, self.tr("«{0}» no es un formato compatible").format(Path(path).name), kind="warning")
            return None
        password = None
        retry = False
        while True:
            try:
                model = PdfDocument.open(path, password)
                break
            except PasswordRequiredError:
                pass
            except WrongPasswordError:
                retry = True
            except BlackPdfError as exc:
                show_error(self, exc)
                settings().remove_recent(path)
                self.home.refresh_recents()
                return None
            except Exception as exc:
                show_error(self, exc, f"Abrir {path}")
                return None
            password = ask_password(self, path, retry)
            if password is None:
                return None
        return self._add_document_tab(model)

    def _add_document_tab(self, model: PdfDocument) -> DocumentTab:
        """Una pestaña para un documento ya abierto (de un archivo, o recuperado de una copia)."""
        tab = DocumentTab(model, self)
        tab.documents_provider = self._open_documents
        tab.set_tools_menu(tools.document_menu_entries())
        tab.titleChanged.connect(lambda t=tab: self._refresh_tab(t))
        tab.toolRequested.connect(lambda tool_id, preset, t=tab: self.launch_tool(tool_id, preset, tab=t))
        tab.openRequested.connect(self.open_files)
        tab.fullscreenRequested.connect(self.toggle_fullscreen)
        tab.document.historyChanged.connect(self._update_actions)
        index = self._add_page(tab, format_icon(model.format_suffix), self._tab_title(tab))
        self._refresh_tab(tab)
        self.tab_bar.setTabToolTip(index, model.path or model.display_name)
        if model.path:
            settings().add_recent(model.path)
        return tab

    def recover_unsaved(self, entries: list | None = None, answer: str | None = None) -> int:
        """Ofrece abrir lo que quedó sin guardar en un cierre inesperado. Devuelve cuántos documentos ha abierto.

        Cada copia se abre como documento nuevo sin guardar («informe (recuperado).pdf»): no pisa el original,
        y se guarda donde se quiera."""
        from ..core import recovery as core_recovery
        from .recovery import ask_to_recover, recovered_name, recovery

        entries = recovery().abandoned() if entries is None else entries
        if not entries:
            return 0
        answer = answer or ask_to_recover(self, entries)
        if answer == "later":
            return 0
        if answer != "recover":
            recovery().finish(entries)
            return 0
        opened = 0
        last = None
        unreadable = []
        for entry in entries:
            try:
                model = PdfDocument.from_bytes(core_recovery.read(entry), recovered_name(entry.name))
            except Exception:
                unreadable.append(entry)  # no impide abrir las demás, y no se borra: se volverá a ofrecer
                continue
            last = self._add_document_tab(model)
            # Sigue protegida hasta que se guarde. La copia vieja solo se borra cuando la nueva está escrita:
            # si ahora no se puede (disco lleno), se queda hasta que la pestaña consiga la suya o se guarde.
            last._recovered_from = entry
            last._autosave(force=True)
            opened += 1
        if last is not None:
            self.header.layout().activate()
            self.tab_bar.setCurrentIndex(self._tabs.index(last))
        if unreadable:
            names = ", ".join(f"«{entry.name}»" for entry in unreadable[:3]) + ("…" if len(unreadable) > 3 else "")
            Toast.show_message(self, self.tr("No se ha podido abrir la copia de {0}. Sigue guardada en {1}").format(
                names, str(unreadable[0].folder)), kind="warning", duration=12000)
        return opened

    def open_markdown(self, path: str) -> MarkdownTab | None:
        """Un .md, en su vista de lectura (como la vista previa de un editor), no como PDF."""
        if not Path(path).is_file():
            show_error(self, FileOpenError("no existe", path=path))
            settings().remove_recent(path)
            return None
        tab = MarkdownTab(path, self)
        tab.openRequested.connect(self.open_files)
        tab.openAtRequested.connect(self._open_markdown_at)
        index = self._add_page(tab, format_icon(Path(path).suffix), Path(path).name)
        self.tab_bar.setTabToolTip(index, tab.path)
        settings().add_recent(tab.path)
        return tab

    def _open_markdown_at(self, path: str, anchor: str) -> None:
        """Un enlace a otro Markdown con un título («guía.md#instalación»): se abre y se va a ese título."""
        self.open_files([path])
        widget = self._current_widget()
        if anchor and isinstance(widget, MarkdownTab):
            widget.go_to_anchor(anchor)

    def open_model_file(self, path: str) -> None:
        """Abre un archivo .u3d o .prc en el visor 3D."""
        from .model3d_window import Model3DWindow, show_window

        try:
            key = str(Path(path).resolve())
        except OSError:
            key = path
        window = self._model_windows.get(key)
        if window is not None:
            show_window(window)
            return
        window = Model3DWindow(Path(path).name, str(Path(path).parent), self)
        self._model_windows[key] = window
        window.closed.connect(lambda k=key: self._model_windows.pop(k, None))
        window.load("blackpdf.core.model3d:load_file", path)
        show_window(window)
        settings().add_recent(path)

    # ======================================================================
    # Herramientas
    # ======================================================================
    def _context_for(self, tab: DocumentTab | None) -> SourceContext | None:
        if tab is None:
            return None
        model = tab.document
        return SourceContext(
            name=model.display_name,
            path=model.path,
            page_count=model.page_count,
            modified=model.is_modified,
            encrypted=model.is_encrypted,
            snapshot=model.snapshot,
            document=model.doc,
            password=model.password,
        )

    def launch_tool(self, tool_id: str, preset: dict | None = None, tab: DocumentTab | None = None,
                    from_home: bool = False) -> None:
        item = tools.spec(tool_id)
        if item is None:
            return
        if tab is None and not from_home:
            tab = self.current_tab()
        if tab is not None:
            tab.finish_editing()  # lo que se está escribiendo en un campo también cuenta para la herramienta
        if item.editor:
            self._launch_editor_tool(tool_id, tab)
            return
        if tab is not None and tool_id in LIVE_TOOLS and not (preset or {}).get("batch"):
            # Sobre el documento abierto: ajustes en un panel y las páginas ya con el cambio, en directo.
            # («batch»: varios archivos a la vez, en el diálogo de la herramienta.)
            self.tab_bar.setCurrentIndex(self._tabs.index(tab))
            tab.start_live_tool(tool_id, preset)
            return
        dialog_class = tools.dialog_class(tool_id)
        if dialog_class is None:
            return
        dialog = dialog_class(self, self._context_for(tab), preset or {})
        dialog.openFiles.connect(self.open_files)
        if hasattr(dialog, "compared"):
            dialog.compared.connect(self.open_comparison)
        dialog.exec()
        dialog.deleteLater()

    def open_comparison(self, session) -> CompareTab:
        """El resultado de «Comparar archivos», en su propia pestaña."""
        tab = CompareTab(session, self)
        tab.openRequested.connect(self.open_files)
        index = self._add_page(tab, icons.icon("git-compare"), tab.title())
        self.tab_bar.setTabToolTip(index, tab.tooltip())
        self.header.layout().activate()
        self.tab_bar.setCurrentIndex(index)
        return tab

    def _launch_editor_tool(self, tool_id: str, tab: DocumentTab | None) -> None:
        if tab is None:
            paths, _ = QFileDialog.getOpenFileNames(self, self.tr("Elegir documento"), settings().last_directory, open_filter())
            if not paths:
                return
            settings().last_directory = paths[0]
            self.open_files(paths[:1])
            tab = self.current_tab()
            if tab is None:
                return
        else:
            self.tab_bar.setCurrentIndex(self._tabs.index(tab))
        if tool_id == "forms":
            FormFillDialog(tab.document, self).exec()
        elif tool_id == "sign":
            tab.set_tool("signature")
        elif tool_id == "annotate":
            if tab.annotation_bar.isHidden():
                tab.toggle_annotation_bar()
            tab.set_tool("pen")
        elif tool_id == "organize":
            tab.set_organize_mode(True)
        elif tool_id == "insert3d":
            tab.insert_model_3d()

    # ======================================================================
    # Acciones globales
    # ======================================================================
    def _action(self, name: str, shortcuts, slot, needs_document: bool = False) -> QAction:
        action = QAction(name, self)
        if isinstance(shortcuts, (list, tuple)):
            action.setShortcuts([QKeySequence(s) for s in shortcuts])
        elif shortcuts:
            action.setShortcuts(QKeySequence.keyBindings(shortcuts) if isinstance(shortcuts, QKeySequence.StandardKey) else [QKeySequence(shortcuts)])
        action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        action.triggered.connect(slot)
        action.setProperty("needs_document", needs_document)
        action.setProperty("tab_method", getattr(slot, "method", ""))
        self.addAction(action)
        return action

    def _on_tab(self, method: str):
        def call():
            widget = self._current_widget()
            if isinstance(widget, (DocumentTab, MarkdownTab)) and hasattr(widget, method):
                getattr(widget, method)()
        call.method = method
        return call

    def _install_actions(self) -> None:
        self._actions = [
            self._action(self.tr("Abrir"), "Ctrl+O", self.open_dialog),
            self._action(self.tr("Cerrar pestaña"), ["Ctrl+W", "Ctrl+F4"], self.close_current_tab),
            self._action(self.tr("Reabrir la pestaña cerrada"), "Ctrl+Shift+T", self.reopen_closed_tab),
            self._action(self.tr("Pestaña siguiente"), ["Ctrl+Tab", "Ctrl+PgDown"], lambda: self.next_tab(1)),
            self._action(self.tr("Pestaña anterior"), ["Ctrl+Shift+Tab", "Ctrl+PgUp"], lambda: self.next_tab(-1)),
            self._action(self.tr("Paleta de comandos"), ["Ctrl+K", "Ctrl+Shift+P"], self.show_palette),
            self._action(self.tr("Guardar"), "Ctrl+S", self._on_tab("save"), True),
            self._action(self.tr("Guardar como"), "Ctrl+Shift+S", self._on_tab("save_as"), True),
            self._action(self.tr("Imprimir"), "Ctrl+P", self._on_tab("print_document"), True),
            self._action(self.tr("Deshacer"), "Ctrl+Z", self._on_tab("undo"), True),
            self._action(self.tr("Rehacer"), ["Ctrl+Y", "Ctrl+Shift+Z"], self._on_tab("redo"), True),
            self._action(self.tr("Buscar"), "Ctrl+F", self._on_tab("find"), True),
            self._action(self.tr("Acercar"), ["Ctrl++", "Ctrl+=", "+"], self._on_tab("zoom_in"), True),
            self._action(self.tr("Alejar"), ["Ctrl+-", "-"], self._on_tab("zoom_out"), True),
            self._action(self.tr("Pantalla completa"), "F11", self.toggle_fullscreen),
            self._action(self.tr("Salir"), "Ctrl+Q", self.close),
        ]

    def _update_actions(self) -> None:
        widget = self._current_widget()
        for action in self._actions:
            if action.property("needs_document"):
                # En un Markdown solo tienen sentido buscar, el zoom y «Guardar como» (exportar a PDF).
                method = action.property("tab_method") or ""
                action.setEnabled(isinstance(widget, DocumentTab) or (
                    isinstance(widget, MarkdownTab) and method in ("find", "zoom_in", "zoom_out", "save_as")))

    def show_palette(self) -> None:
        self.palette_overlay.open(self._commands(), self._commands_for)

    def _commands_for(self, query: str) -> list[Command]:
        """Órdenes que dependen de lo escrito: un número (o una etiqueta, «A-3») lleva a esa página."""
        from ..core.page_labels import find_page

        tab = self.current_tab()
        text = query.strip()
        if tab is None or not text:
            return []
        for prefix in (self.tr("página"), "pág.", "pag", "p."):
            if text.lower().startswith(prefix):
                text = text[len(prefix):].strip()
                break
        index = find_page(tab.document.labels, text, tab.document.page_count)
        if index is None:
            return []
        title = self.tr("Ir a la página {0}").format(tab.document.page_label(index))
        return [Command(title, self.tr("Navegación"), "file", lambda: tab.viewer.jump_to_page(index))]

    def _commands(self) -> list[Command]:
        tr = self.tr
        commands = [
            Command(tr("Abrir archivo"), tr("Archivo"), "folder-open", self.open_dialog, shortcut_text("Ctrl+O"), "open"),
            Command(tr("Ir al inicio"), tr("Navegación"), "house", lambda: self.tab_bar.setCurrentIndex(0)),
            Command(tr("Cambiar tema claro u oscuro"), tr("Apariencia"), "sun", self.toggle_theme, keywords="tema modo"),
            Command(tr("Atajos de teclado"), tr("Ayuda"), "keyboard", lambda: ShortcutsDialog(self).exec()),
            Command(tr("Buscar actualizaciones"), tr("Ayuda"), "refresh-cw", self.check_for_updates,
                    keywords="actualizar version nueva update"),
            Command(tr("Acerca de BlackPDF"), tr("Ayuda"), "info", lambda: AboutDialog(self).exec()),
        ]
        widget = self._current_widget()
        if isinstance(widget, MarkdownTab):
            doc = tr("Documento")
            commands += [
                Command(tr("Buscar en el texto"), doc, "search", widget.find, shortcut_text("Ctrl+F")),
                Command(tr("Acercar"), doc, "zoom-in", widget.zoom_in, shortcut_text("Ctrl++")),
                Command(tr("Alejar"), doc, "zoom-out", widget.zoom_out, shortcut_text("Ctrl+-")),
                Command(tr("Ajustar al ancho de la ventana"), doc, "move-horizontal", widget.fit_button.toggle,
                        shortcut_text("Ctrl+1")),
                Command(tr("Exportar a PDF"), doc, "file-output", widget.save_as, shortcut_text("Ctrl+Shift+S")),
            ]
        elif isinstance(widget, CompareTab):
            commands += widget.commands()
        tab = self.current_tab()
        if tab is not None:
            doc = tr("Documento")
            commands += [
                Command(tr("Guardar"), doc, "save", tab.save, shortcut_text("Ctrl+S")),
                Command(tr("Guardar como..."), doc, "save", tab.save_as, shortcut_text("Ctrl+Shift+S")),
                Command(tr("Imprimir"), doc, "printer", tab.print_document, shortcut_text("Ctrl+P")),
                Command(tr("Deshacer"), doc, "undo-2", tab.undo, shortcut_text("Ctrl+Z")),
                Command(tr("Rehacer"), doc, "redo-2", tab.redo, shortcut_text("Ctrl+Y")),
                Command(tr("Buscar en el documento"), doc, "search", tab.find, shortcut_text("Ctrl+F")),
                Command(tr("Propiedades del documento"), doc, "info", tab.show_properties, shortcut_text("Ctrl+D")),
                Command(tr("Etiquetas de página"), tr("Páginas"), "hash", tab.edit_page_labels,
                        keywords="numerar numeracion romanos planos hojas"),
                Command(tr("Girar páginas a la derecha"), tr("Páginas"), "rotate-cw", lambda: tab.rotate_pages(90)),
                Command(tr("Girar páginas a la izquierda"), tr("Páginas"), "rotate-ccw", lambda: tab.rotate_pages(-90)),
                Command(tr("Eliminar páginas seleccionadas"), tr("Páginas"), "trash-2", tab.delete_pages, shortcut_text("Del")),
                Command(tr("Duplicar páginas"), tr("Páginas"), "copy", tab.duplicate_pages),
                Command(tr("Insertar página en blanco"), tr("Páginas"), "file-plus-2", tab.insert_blank),
                Command(tr("Insertar páginas desde archivo"), tr("Páginas"), "file-input", tab.insert_from_file),
                Command(tr("Ajustar al ancho"), tr("Vista"), "move-horizontal", lambda: tab.viewer.set_fit_mode("width"), shortcut_text("Ctrl+1")),
                Command(tr("Página completa"), tr("Vista"), "scan", lambda: tab.viewer.set_fit_mode("page"), shortcut_text("Ctrl+2")),
                Command(tr("Tamaño real"), tr("Vista"), "zoom-in", lambda: tab.viewer.set_zoom(1.0), shortcut_text("Ctrl+0")),
                Command(tr("Modo noche"), tr("Vista"), "moon", lambda: tab.set_night_mode(not tab.viewer.night_mode), shortcut_text("Ctrl+M")),
                Command(tr("Panel lateral"), tr("Vista"), "panel-left", tab.toggle_sidebar, "F4"),
                Command(tr("Organizar páginas"), tr("Páginas"), "layout-grid", tab.toggle_organize, shortcut_text("Ctrl+G")),
                Command(tr("Vista dividida"), tr("Vista"), "columns-2", tab.toggle_split, shortcut_text("Ctrl+\\")),
                Command(tr("Comentarios"), tr("Comentarios"), "message-square", tab.show_comments),
                *([Command(tr("Quitar el resaltado de los campos") if settings().form_highlight
                           else tr("Resaltar los campos del formulario"), tr("Vista"), "highlighter",
                           lambda: tab.set_form_highlight(not settings().form_highlight),
                           keywords="formulario campos rellenar")] if tab.has_form() else []),
                Command(tr("Capas"), tr("Vista"), "layers", tab.show_layers,
                        keywords="capa layer ocg contenido opcional plano"),
                Command(tr("Archivos adjuntos"), tr("Documento"), "paperclip", tab.show_attachments,
                        keywords="adjunto incrustado embedded attachment step"),
                Command(tr("Adjuntar archivo al PDF"), tr("Documento"), "paperclip",
                        lambda: tab.attachments.add_files(), keywords="adjuntar incrustar meter archivo"),
                Command(tr("Comentar esta página"), tr("Comentarios"), "message-square-plus",
                        lambda: (tab.show_comments(), tab.comments.start_page_comment())),
                Command(tr("Asistente de IA"), tr("Herramientas"), "sparkles", tab.show_assistant,
                        shortcut_text("Ctrl+I"), keywords="ia inteligencia artificial chat claude gpt corregir resumir"),
                Command(tr("Añadir marcador"), tr("Navegación"), "bookmark-plus", tab.add_bookmark,
                        shortcut_text("Ctrl+B"), keywords="favorito índice guardar página"),
                Command(tr("Añadir PDF al documento"), tr("Páginas"), "file-plus", tab.add_document_pages),
                Command(tr("Ver modelos 3D del documento"), tr("Vista"), "box", tab.show_models, keywords="3d u3d prc cad"),
                Command(tr("Pantalla completa"), tr("Vista"), "expand", self.toggle_fullscreen, "F11"),
                Command(tr("Presentación"), tr("Vista"), "presentation", tab.present, "F5",
                        keywords="proyectar diapositivas presentar"),
                Command(tr("Una página"), tr("Vista"), "file", lambda: tab.set_page_layout("single"),
                        keywords="continua simple modo de vista"),
                Command(tr("Dos páginas"), tr("Vista"), "book-open", lambda: tab.set_page_layout("two"),
                        keywords="doble lado a lado pliego modo de vista"),
                Command(tr("Dos páginas con portada"), tr("Vista"), "book-text", lambda: tab.set_page_layout("book"),
                        keywords="libro revista portada modo de vista"),
                Command(tr("Girar la vista a la derecha"), tr("Vista"), "rotate-cw", lambda: tab.rotate_view(90),
                        keywords="rotar vista sin cambiar el archivo"),
                Command(tr("Girar la vista a la izquierda"), tr("Vista"), "rotate-ccw", lambda: tab.rotate_view(-90),
                        keywords="rotar vista sin cambiar el archivo"),
                Command(tr("Editar el texto y las imágenes del PDF"), doc, "file-pen-line",
                        lambda: tab.set_tool("content"), keywords="editar pdf cambiar texto imagen contenido acrobat"),
            ]
            for name, icon_name, title in (
                ("pen", "pencil", tr("Lápiz")), ("highlight", "highlighter", tr("Resaltar texto")),
                ("underline", "underline", tr("Subrayar texto")), ("strikeout", "strikethrough", tr("Tachar texto")),
                ("rect", "square", tr("Rectángulo")), ("ellipse", "circle", tr("Elipse")), ("arrow", "move-up-right", tr("Flecha")),
                ("line", "minus", tr("Línea")), ("text", "type", tr("Cuadro de texto")), ("note", "sticky-note", tr("Nota")),
                ("signature", "signature", tr("Firmar")), ("eraser", "eraser", tr("Goma de borrar anotaciones")),
            ):
                commands.append(Command(title, tr("Anotar"), icon_name, lambda n=name: tab.set_tool(n)))
        for item in tools.tool_specs():
            commands.append(Command(item.title, tr("Herramientas"), item.icon,
                                    lambda t=item.id: self.launch_tool(t), keywords=item.description))
        for path in settings().recent_files()[:8]:
            if Path(path).exists():
                commands.append(Command(Path(path).name, tr("Recientes"), "clock", lambda p=path: self.open_files([p]),
                                        keywords=path))
        # Las pestañas abiertas, para saltar a una escribiendo su nombre.
        for position, widget in enumerate(self._tabs[1:], start=1):
            commands.append(Command(self.tab_bar.tabText(position), tr("Pestañas abiertas"), "files",
                                    lambda w=widget: self.tab_bar.setCurrentIndex(self._tabs.index(w)),
                                    keywords="pestaña tab documento abierto"))
        if self._closed_paths:
            commands.append(Command(tr("Reabrir la pestaña cerrada"), tr("Navegación"), "rotate-ccw",
                                    self.reopen_closed_tab, shortcut_text("Ctrl+Shift+T")))
        return commands

    # ======================================================================
    # Actualizaciones
    # ======================================================================
    def check_for_updates(self) -> None:
        """Comprobación pedida desde el menú: siempre responde, haya o no versión nueva."""
        self._manual_update_check = True
        Toast.show_message(self, self.tr("Buscando actualizaciones..."), duration=1500)
        self._update_checker.check()

    def _update_available(self, release) -> None:
        manual, self._manual_update_check = self._manual_update_check, False
        if manual:
            self.show_update(release)
        elif release.version != settings().skipped_version:
            Toast.show_message(self, self.tr("BlackPDF {0} ya está disponible").format(release.version),
                               self.tr("Ver novedades"), lambda: self.show_update(release), duration=10000)

    def _update_up_to_date(self) -> None:
        if self._manual_update_check:
            self._manual_update_check = False
            Toast.show_message(self, self.tr("Tienes la última versión de BlackPDF ({0})").format(__version__),
                               kind="success")

    def _update_failed(self, exc) -> None:
        # La comprobación automática falla en silencio (por ejemplo, sin conexión).
        if self._manual_update_check:
            self._manual_update_check = False
            show_error(self, exc)

    def show_update(self, release) -> None:
        dialog = UpdateDialog(release, self)
        dialog.installRequested.connect(
            lambda kind, path: QTimer.singleShot(0, lambda: self.install_update(kind, path)))
        dialog.exec()
        dialog.deleteLater()

    def install_update(self, kind: str, path: str) -> None:
        """Termina la actualización ya descargada y comprobada."""
        if kind == core_updates.KIND_APPIMAGE:
            self.restart()
            return
        if kind != core_updates.KIND_WINDOWS:
            return
        paths = self._open_paths()
        if not self.close():
            return
        # El instalador cierra BlackPDF si sigue abierto, actualiza y lo vuelve a abrir (/relaunch=1).
        settings().set_reopen_paths(paths)
        settings().sync()
        QProcess.startDetached(path, ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/relaunch=1"])
        QApplication.instance().quit()

    # ======================================================================
    # Tema y pantalla completa
    # ======================================================================
    def toggle_theme(self) -> None:
        self.set_theme("light" if theme.current().is_dark else "dark")

    def set_theme(self, mode: str) -> None:
        settings().theme = mode
        theme.manager().apply(mode)

    def _theme_changed(self) -> None:
        platform.apply_title_bar_theme(self, theme.current().is_dark)
        for widget in self.findChildren(QWidget):
            widget.update()

    def toggle_fullscreen(self) -> None:
        tab = self.current_tab()
        if self.isFullScreen():
            self.header.setVisible(True)
            for document_tab in self.document_tabs():
                document_tab.set_sidebar_visible(True)
            if self._fullscreen_restore:
                self.showMaximized()
            else:
                self.showNormal()
        else:
            self._fullscreen_restore = self.isMaximized()
            self.header.setVisible(False)
            if tab is not None:
                tab.set_sidebar_visible(False)
            self.showFullScreen()
            Toast.show_message(self, self.tr("Pulsa F11 para salir de pantalla completa"), duration=2500)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape and self.isFullScreen():
            self.toggle_fullscreen()
            return
        super().keyPressEvent(event)

    # ======================================================================
    # Arrastrar y soltar, cierre
    # ======================================================================
    def dragEnterEvent(self, event) -> None:
        if dropped_paths(event, OPENABLE_EXTENSIONS + MODEL_EXTENSIONS):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        paths = dropped_paths(event, OPENABLE_EXTENSIONS + MODEL_EXTENSIONS)
        if paths:
            event.acceptProposedAction()
            self.open_files(paths)

    # ======================================================================
    # Idioma
    # ======================================================================
    def set_language(self, code: str) -> None:
        settings().language = code
        settings().sync()
        target = i18n.resolve(code)
        if target == i18n.current():
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(self.tr("Cambiar idioma"))
        box.setText("<b>" + self.tr("BlackPDF se mostrará en {0}").format(i18n.language_name(target)) + "</b>")
        box.setInformativeText(self.tr("Hay que reiniciar la aplicación. Los documentos abiertos se volverán a abrir."))
        restart = box.addButton(self.tr("Reiniciar ahora"), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(self.tr("Más tarde"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(restart)
        box.exec()
        if box.clickedButton() is restart:
            self.restart()

    def _open_paths(self) -> list[str]:
        """Los archivos abiertos en pestañas (PDF guardados y Markdown), para volver a abrirlos al reiniciar."""
        return [tab.document.path if isinstance(tab, DocumentTab) else tab.path for tab in self._tabs
                if isinstance(tab, MarkdownTab) or (isinstance(tab, DocumentTab) and tab.document.path)]

    def restart(self) -> None:
        """Cierra (preguntando por los cambios sin guardar) y vuelve a abrir la aplicación."""
        paths = self._open_paths()
        self.restart_paths = paths
        if not self.close():
            self.restart_paths = None
            return
        QApplication.instance().quit()

    def closeEvent(self, event: QCloseEvent) -> None:
        for tab in list(self.document_tabs()):
            index = self._tabs.index(tab)
            self.tab_bar.setCurrentIndex(index)
            if not tab.maybe_close():
                event.ignore()
                return
        # Lo que queda abierto es la sesión: se puede reabrir desde el inicio, o sola al arrancar si se pide.
        session = [tab.document.path if isinstance(tab, DocumentTab) else tab.path
                   for tab in self._tabs if isinstance(tab, (DocumentTab, MarkdownTab))]
        settings().set_session_paths([path for path in session if path])
        for tab in self._tabs:
            if isinstance(tab, (DocumentTab, MarkdownTab, CompareTab)):
                tab.shutdown()
        # Las ventanas 3D son ventanas aparte: abiertas, la aplicación no terminaría al cerrar esta.
        for window in list(self._model_windows.values()):
            window.close()
        tasks.cancel_all()
        if not any(isinstance(widget, MainWindow) and widget is not self and widget.isVisible()
                   for widget in QApplication.topLevelWidgets()):
            from .recovery import recovery

            recovery().close()  # salida normal: no queda ninguna copia de esta ejecución
        settings().set_window_geometry(self.saveGeometry())
        settings().sync()
        event.accept()
