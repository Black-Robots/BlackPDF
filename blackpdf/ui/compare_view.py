"""Comparar archivos: las dos versiones lado a lado, los cambios marcados y su lista.

Es una pestaña propia: cabe a lo ancho, se puede volver al documento y a la comparación cuando se
quiera, y funciona igual con un documento abierto que con dos archivos elegidos desde el inicio.
Las dos versiones se abren aparte, solo para leer: lo que se haga en otras pestañas no la cambia.
"""

from __future__ import annotations

import html
import time
import warnings
from dataclasses import dataclass

from PySide6.QtCore import (
    QAbstractListModel,
    QCoreApplication,
    QModelIndex,
    QPointF,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QKeySequence, QPainter, QPainterPath, QPen, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListView,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..core import compare as core
from . import icons, theme
from .command_palette import Command
from .document import PdfDocument
from .interaction import SelectTool
from .keys import shortcut_text
from .render import PageRenderer
from .viewer import PdfViewer
from .widgets import IconButton, SectionLabel, label, separator

GROUPS = ("changed", "added", "removed", "visual")
GROUP_OF = {
    core.CHANGED: "changed",
    core.ADDED: "added",
    core.PAGE_ADDED: "added",
    core.REMOVED: "removed",
    core.PAGE_REMOVED: "removed",
    core.VISUAL: "visual",
    core.PAGE_ROTATED: "visual",
    core.PAGE_RESIZED: "visual",
}
GROUP_COLOR = {"changed": "diff_changed", "added": "diff_added", "removed": "diff_removed", "visual": "diff_visual"}
WHOLE_PAGE = (core.PAGE_ADDED, core.PAGE_REMOVED, core.PAGE_ROTATED, core.PAGE_RESIZED)
NEXT_KEY = "F7"
PREVIOUS_KEY = "Shift+F7"
JUMP_MS = 320
"""Lo que dura un salto a un cambio (el desplazamiento animado del visor y un margen)."""


def _tr(text: str) -> str:
    return QCoreApplication.translate("Compare", text)


def group_label(group: str) -> str:
    return {
        "changed": _tr("Cambiado"),
        "added": _tr("Añadido"),
        "removed": _tr("Eliminado"),
        "visual": _tr("Imágenes y dibujos"),
    }[group]


def kind_title(kind: str) -> str:
    return {
        core.CHANGED: _tr("Texto cambiado"),
        core.ADDED: _tr("Texto añadido"),
        core.REMOVED: _tr("Texto eliminado"),
        core.VISUAL: _tr("Imagen o dibujo distinto"),
        core.PAGE_ADDED: _tr("Página añadida"),
        core.PAGE_REMOVED: _tr("Página eliminada"),
        core.PAGE_ROTATED: _tr("Página girada"),
        core.PAGE_RESIZED: _tr("Tamaño de página distinto"),
    }[kind]


def describe(change: core.Change) -> str:
    kind = change.kind
    if kind == core.CHANGED:
        return _tr("«{0}» → «{1}»").format(change.old_text, change.new_text)
    if kind == core.ADDED:
        return _tr("«{0}»").format(change.new_text)
    if kind == core.REMOVED:
        return _tr("«{0}»").format(change.old_text)
    if kind == core.VISUAL:
        if change.old and change.new:
            return _tr("La zona marcada se ve distinta en las dos versiones.")
        return _tr("Solo está en la versión nueva.") if change.new else _tr("Solo estaba en la versión anterior.")
    if kind == core.PAGE_ADDED:
        return _tr("No está en la versión anterior.")
    if kind == core.PAGE_REMOVED:
        return _tr("Ya no está en la versión nueva.")
    if kind == core.PAGE_RESIZED:
        return _tr("La página mide distinto en las dos versiones.")
    return _tr("Se ve con otra orientación.")


def page_text(change: core.Change) -> str:
    old, new = change.old_page, change.new_page
    if change.kind in (core.ADDED, core.PAGE_ADDED):
        old = None
    elif change.kind in (core.REMOVED, core.PAGE_REMOVED):
        new = None
    if old is not None and new is not None and old != new:
        return _tr("Pág. {0} → {1}").format(old + 1, new + 1)
    page = new if new is not None else old
    return _tr("Pág. {0}").format((page or 0) + 1)


def tooltip(change: core.Change) -> str:
    return f"<b>{html.escape(kind_title(change.kind))}</b><br>{html.escape(describe(change))}"


def summary_text(result: core.Comparison) -> str:
    count, pages = len(result.changes), result.changed_pages()
    if not count:
        return _tr("Sin cambios")
    if count == 1:
        return _tr("1 cambio en 1 página")
    if pages == 1:
        return _tr("{0} cambios en 1 página").format(count)
    return _tr("{0} cambios en {1} páginas").format(count, pages)


@dataclass
class CompareSession:
    """Lo que necesita la pestaña: el resultado y las dos versiones abiertas para verlas."""

    result: core.Comparison
    old: PdfDocument
    new: PdfDocument


def _color(group: str, alpha: float = 1.0) -> QColor:
    color = theme.current().qcolor(GROUP_COLOR[group])
    color.setAlphaF(alpha)
    return color


def _box_rect(box: core.Box) -> QRectF:
    return QRectF(box[1], box[2], box[3] - box[1], box[4] - box[2])


# ======================================================================
# Marcas sobre las páginas
# ======================================================================
class CompareTool(SelectTool):
    """Selección de texto normal y, encima, los cambios de esta versión (clic en uno: se elige)."""

    name = "compare"
    edit_annotations = False

    def __init__(self, viewer: PdfViewer, tab: "CompareTab", side: str):
        super().__init__(viewer)
        self.tab = tab
        self.side = side

    def paint_page(self, painter: QPainter, page: int) -> None:
        for index in self.tab.changes_on(self.side, page):
            self.tab.paint_change(painter, index, self.side, page, self.viewer.scale)

    def press(self, event):
        hit = self.viewer.hit_test(event.position())
        self._pressed_change = self.tab.change_at(self.side, hit.page, hit.point) if hit is not None else None
        super().press(event)

    def release(self, event):
        clicked = getattr(self, "_pressed_change", None)
        dragging = self._dragging
        super().release(event)
        if clicked is not None and not dragging:
            self.tab.select(clicked)

    def hover(self, event):
        hit = self.viewer.hit_test(event.position())
        index = self.tab.change_at(self.side, hit.page, hit.point) if hit is not None else None
        if index is None:
            self._hover_links(event)
            return
        change = self.tab.changes[index]
        self.viewer.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
        self.viewer.viewport().setToolTip(tooltip(change))


# ======================================================================
# Lista de cambios
# ======================================================================
class ChangeListModel(QAbstractListModel):
    def __init__(self, changes: list[core.Change], parent=None):
        super().__init__(parent)
        self.changes = changes
        self.items: list[int] = []

    def set_items(self, items: list[int]) -> None:
        self.beginResetModel()
        self.items = list(items)
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.items)

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.items):
            return None
        if role == Qt.ItemDataRole.UserRole:
            return self.items[index.row()]
        if role == Qt.ItemDataRole.ToolTipRole:
            change = self.changes[self.items[index.row()]]
            return tooltip(change)
        return None


class ChangeDelegate(QStyledItemDelegate):
    ROW = 64

    def __init__(self, tab: "CompareTab"):
        super().__init__(tab)
        self.tab = tab

    def sizeHint(self, option, index) -> QSize:
        return QSize(option.rect.width(), self.ROW)

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        change_index = index.data(Qt.ItemDataRole.UserRole)
        if change_index is None:
            return
        change = self.tab.changes[change_index]
        group = GROUP_OF[change.kind]
        p = theme.current()
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(option.rect).adjusted(4, 2, -4, -2)  # 4 px entre tarjetas
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        if selected or hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(p.qcolor("accent_soft") if selected else p.qcolor("hover"))
            painter.drawRoundedRect(rect, theme.RADIUS, theme.RADIUS)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(_color(group))
        painter.drawRoundedRect(QRectF(rect.left() + 8, rect.top() + 12, 4, rect.height() - 24), 2, 2)

        left = rect.left() + 24
        width = rect.width() - 24 - 12
        top = rect.top() + 12
        small = QFont(option.font)
        small.setPixelSize(12)
        page = page_text(change)
        page_width = QFontMetrics(small).horizontalAdvance(page) + 4
        title_font = QFont(option.font)
        title_font.setPixelSize(13)
        title_font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(title_font)
        painter.setPen(p.qcolor("text"))
        title_rect = QRectF(left, top, width - page_width - 8, 16)
        painter.drawText(title_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                         QFontMetrics(title_font).elidedText(kind_title(change.kind), Qt.TextElideMode.ElideRight,
                                                             int(title_rect.width())))
        painter.setFont(small)
        painter.setPen(p.qcolor("text_muted"))
        painter.drawText(QRectF(left + width - page_width, top, page_width, 16),
                         Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, page)
        painter.setPen(p.qcolor("text_secondary"))
        detail_rect = QRectF(left, top + 20, width, 16)
        painter.drawText(detail_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                         QFontMetrics(small).elidedText(describe(change), Qt.TextElideMode.ElideRight,
                                                        int(detail_rect.width())))
        painter.restore()


class KindChip(QToolButton):
    """Leyenda y filtro a la vez: el color de un tipo de cambio, cuántos hay, y clic para ocultarlos."""

    def __init__(self, group: str, count: int, parent=None):
        super().__init__(parent)
        self.group = group
        self.count = count
        self.setCheckable(True)
        self.setChecked(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(28)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setToolTip(_tr("Mostrar u ocultar: {0}").format(group_label(group)))
        self.toggled.connect(self.update)

    def _font(self) -> QFont:
        font = QFont(self.font())
        font.setPixelSize(12)
        return font

    def sizeHint(self) -> QSize:
        metrics = QFontMetrics(self._font())
        # Punto (12 + 8), texto, 8 de separación, número y 12 de margen.
        width = 12 + 8 + 8 + metrics.horizontalAdvance(group_label(self.group)) + 8 \
            + metrics.horizontalAdvance(str(self.count)) + 12
        return QSize(width, 28)

    def minimumSizeHint(self) -> QSize:
        return QSize(64, 28)

    def paintEvent(self, event) -> None:
        p = theme.current()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        on = self.isChecked()
        hovered = self.underMouse()
        painter.setPen(QPen(p.qcolor("border_strong" if on else "border"), 1))
        painter.setBrush(p.qcolor("hover") if hovered else (p.qcolor("surface_alt") if on else Qt.BrushStyle.NoBrush))
        painter.drawRoundedRect(rect, theme.RADIUS, theme.RADIUS)
        dot = QRectF(rect.left() + 12, rect.center().y() - 4, 8, 8)
        if on:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(_color(self.group))
        else:
            painter.setPen(QPen(_color(self.group), 1.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(dot)
        font = self._font()
        painter.setFont(font)
        metrics = QFontMetrics(font)
        count = str(self.count)
        count_width = metrics.horizontalAdvance(count)
        text_rect = QRectF(dot.right() + 8, rect.top(), rect.right() - dot.right() - 8 - count_width - 20, rect.height())
        painter.setPen(p.qcolor("text" if on else "text_faint"))
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                         metrics.elidedText(group_label(self.group), Qt.TextElideMode.ElideRight, int(text_rect.width())))
        painter.setPen(p.qcolor("text_muted" if on else "text_faint"))
        painter.drawText(QRectF(rect.right() - count_width - 12, rect.top(), count_width, rect.height()),
                         Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, count)
        painter.end()

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.update()


class ElidedLabel(QLabel):
    """Nombre de archivo que se corta con «…» si no cabe, con el nombre entero de aviso."""

    def __init__(self, text: str, parent=None):
        super().__init__(parent)
        self._full = text
        self.setToolTip(text)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(40)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.setText(self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideMiddle, self.width()))


# ======================================================================
# Una versión
# ======================================================================
class ComparePane(QWidget):
    openRequested = Signal(str)

    def __init__(self, title: str, model: PdfDocument, tab: "CompareTab", side: str):
        super().__init__(tab)
        self.model = model
        self.side = side
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        bar = QFrame(self)
        bar.setObjectName("PaneBar")
        bar.setFixedHeight(40)
        row = QHBoxLayout(bar)
        row.setContentsMargins(12, 0, 8, 0)
        row.setSpacing(8)
        dot = QLabel(bar)
        dot.setPixmap(icons.pixmap("file-text", 16, icons.ROLE_MUTED, self.devicePixelRatioF()))
        row.addWidget(dot)
        row.addWidget(SectionLabel(title, bar))
        self.name_label = ElidedLabel(model.display_name, bar)
        self.name_label.setToolTip(model.path or model.display_name)
        row.addWidget(self.name_label, 1)
        self.page_label = label("", "caption")
        row.addWidget(self.page_label)
        self.open_button = IconButton("external-link", self.tr("Abrir esta versión en una pestaña"), bar,
                                      size=28, icon_size=16)
        self.open_button.setVisible(bool(model.path))
        self.open_button.clicked.connect(lambda: self.openRequested.emit(model.path))
        row.addWidget(self.open_button)
        layout.addWidget(bar)
        self.renderer = PageRenderer(model, self)
        self.viewer = PdfViewer(model, self.renderer, self)
        self.viewer.set_tool(CompareTool(self.viewer, tab, side))
        self.viewer.currentPageChanged.connect(self._update_page)
        layout.addWidget(self.viewer, 1)
        self._update_page()

    def _update_page(self, *_args) -> None:
        if self.model.page_count:
            self.page_label.setText(self.tr("Página {0} de {1}").format(self.viewer.current_page + 1,
                                                                        self.model.page_count))


# ======================================================================
# Pestaña
# ======================================================================
class CompareTab(QWidget):
    openRequested = Signal(list)

    def __init__(self, session: CompareSession, parent=None):
        super().__init__(parent)
        self.session = session
        self.result = session.result
        self.changes = self.result.changes
        self._current = -1
        self._selected_at = 0.0
        self._shown = set(GROUPS)
        self._visible: list[int] = list(range(len(self.changes)))
        self._sync = True
        self._syncing = False
        self._jumping = False
        self._zooming = False
        self._delta = 0.0
        """Lo que se separan las dos versiones (en puntos de la nueva) desde el último salto a un cambio."""
        self._by_page: dict[str, dict[int, list[int]]] = {"old": {}, "new": {}}
        for index, change in enumerate(self.changes):
            for side, boxes, mark in (("old", change.old, change.old_mark), ("new", change.new, change.new_mark)):
                pages = {box[0] for box in boxes} | ({mark[0]} if mark else set())
                for page in pages:
                    self._by_page[side].setdefault(page, []).append(index)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_toolbar())
        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter.setChildrenCollapsible(False)
        self.old_pane = ComparePane(self.tr("Anterior"), session.old, self, "old")
        self.new_pane = ComparePane(self.tr("Nueva"), session.new, self, "new")
        for pane in (self.old_pane, self.new_pane):
            pane.setMinimumWidth(220)
            pane.openRequested.connect(lambda path: self.openRequested.emit([path]))
            self.splitter.addWidget(pane)
        self.list_frame = self._build_list()
        self.splitter.addWidget(self.list_frame)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setStretchFactor(2, 0)
        root.addWidget(self.splitter, 1)

        self.old_view.verticalScrollBar().valueChanged.connect(lambda _v: self._scrolled("old"))
        self.new_view.verticalScrollBar().valueChanged.connect(lambda _v: self._scrolled("new"))
        self.old_view.zoomChanged.connect(lambda _z: self._zoomed(self.old_view, self.new_view))
        self.new_view.zoomChanged.connect(lambda _z: self._zoomed(self.new_view, self.old_view))
        for view in (self.old_view, self.new_view):
            view.fitModeChanged.connect(self._fit_changed)
        self._jump_timer = QTimer(self)
        self._jump_timer.setSingleShot(True)
        self._jump_timer.setInterval(JUMP_MS)
        self._jump_timer.timeout.connect(self._end_jump)
        theme.manager().changed.connect(self._theme_changed)

        context = Qt.ShortcutContext.WidgetWithChildrenShortcut
        QShortcut(QKeySequence(NEXT_KEY), self, context=context).activated.connect(self.next_change)
        QShortcut(QKeySequence(PREVIOUS_KEY), self, context=context).activated.connect(self.previous_change)

        self._refresh_list()
        QTimer.singleShot(0, self._start)

    # ---------- construcción ----------
    @property
    def old_view(self) -> PdfViewer:
        return self.old_pane.viewer

    @property
    def new_view(self) -> PdfViewer:
        return self.new_pane.viewer

    @property
    def current(self) -> int:
        """Cambio elegido (índice en `changes`) o -1."""
        return self._current

    def _build_toolbar(self) -> QFrame:
        bar = QFrame(self)
        bar.setObjectName("DocToolbar")
        bar.setFixedHeight(48)
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(16, 0, 8, 0)
        layout.setSpacing(4)
        glyph = QLabel(bar)
        glyph.setPixmap(icons.pixmap("git-compare", 18, icons.ROLE_ACCENT, self.devicePixelRatioF()))
        layout.addWidget(glyph)
        layout.addSpacing(4)
        self.summary_label = label(summary_text(self.result), "cardtitle")
        layout.addWidget(self.summary_label)
        layout.addStretch(1)
        self.previous_button = IconButton("chevron-up", f"{self.tr('Cambio anterior')} ({shortcut_text(PREVIOUS_KEY)})", bar)
        self.previous_button.clicked.connect(self.previous_change)
        self.position_label = label("", "muted")
        self.position_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.position_label.setMinimumWidth(72)
        self.next_button = IconButton("chevron-down", f"{self.tr('Cambio siguiente')} ({shortcut_text(NEXT_KEY)})", bar)
        self.next_button.clicked.connect(self.next_change)
        for widget in (self.previous_button, self.position_label, self.next_button):
            layout.addWidget(widget)
        layout.addStretch(1)
        self.zoom_out_button = IconButton("zoom-out", self.tr("Alejar"), bar)
        self.zoom_out_button.clicked.connect(lambda: self._step_zoom(-1))
        self.zoom_in_button = IconButton("zoom-in", self.tr("Acercar"), bar)
        self.zoom_in_button.clicked.connect(lambda: self._step_zoom(1))
        self.fit_button = IconButton("move-horizontal", self.tr("Ajustar al ancho"), bar, checkable=True)
        self.fit_button.clicked.connect(lambda: self.set_fit("width"))
        self.sync_button = IconButton("link-2", self.tr("Desplazamiento sincronizado"), bar, checkable=True)
        self.sync_button.setChecked(True)
        self.sync_button.toggled.connect(self.set_sync)
        for widget in (self.zoom_out_button, self.zoom_in_button, self.fit_button, self.sync_button):
            layout.addWidget(widget)
        layout.addSpacing(4)
        layout.addWidget(separator(True))
        layout.addSpacing(4)
        self.list_button = IconButton("panel-right", self.tr("Lista de cambios"), bar, checkable=True)
        self.list_button.setChecked(True)
        self.list_button.toggled.connect(self.set_list_visible)
        layout.addWidget(self.list_button)
        return bar

    def _build_list(self) -> QFrame:
        frame = QFrame(self)
        frame.setObjectName("CommentsSidebar")
        frame.setMinimumWidth(260)
        frame.setMaximumWidth(420)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(12, 12, 12, 8)
        layout.setSpacing(12)
        header = QHBoxLayout()
        header.setContentsMargins(2, 0, 0, 0)
        header.addWidget(SectionLabel(self.tr("Cambios"), frame))
        header.addStretch(1)
        self.count_label = label("", "caption")
        header.addWidget(self.count_label)
        layout.addLayout(header)

        counts = {group: 0 for group in GROUPS}
        for change in self.changes:
            counts[GROUP_OF[change.kind]] += 1
        self.chips: dict[str, KindChip] = {}
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        shown = [group for group in GROUPS if counts[group]]
        for position, group in enumerate(shown):
            chip = KindChip(group, counts[group], frame)
            chip.toggled.connect(lambda on, g=group: self.set_group_visible(g, on))
            # Dos por fila; si sobra uno, ocupa la fila entera («Imágenes y dibujos» no cabe en media).
            alone = position == len(shown) - 1 and position % 2 == 0
            grid.addWidget(chip, position // 2, position % 2, 1, 2 if alone else 1)
            self.chips[group] = chip
        if shown:
            layout.addLayout(grid)

        self.list_stack = QStackedWidget(frame)
        self.model = ChangeListModel(self.changes, self)
        self.list = QListView(frame)
        self.list.setModel(self.model)
        self.list.setItemDelegate(ChangeDelegate(self))
        self.list.setUniformItemSizes(True)
        self.list.setMouseTracking(True)
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setFrameShape(QFrame.Shape.NoFrame)
        self.list.selectionModel().currentChanged.connect(self._list_current)
        self.list.clicked.connect(self._list_clicked)
        self.list_stack.addWidget(self.list)
        self.empty = QWidget(frame)
        empty_layout = QVBoxLayout(self.empty)
        empty_layout.setContentsMargins(8, 32, 8, 8)
        empty_layout.setSpacing(8)
        self.empty_icon = QLabel(self.empty)
        self.empty_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(self.empty_icon)
        self.empty_title = label("", "cardtitle")
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_title.setWordWrap(True)
        empty_layout.addWidget(self.empty_title)
        self.empty_detail = label("", "caption", wrap=True)
        self.empty_detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(self.empty_detail)
        empty_layout.addStretch(1)
        self.list_stack.addWidget(self.empty)
        layout.addWidget(self.list_stack, 1)
        if not self.result.visual:
            note = label(self.tr("Solo se ha comparado el texto."), "caption", wrap=True)
            layout.addWidget(note)
        return frame

    def _start(self) -> None:
        width = max(self.splitter.width(), 900)
        side = 300 if self.list_frame.isVisible() else 0
        half = (width - side) // 2
        self.splitter.setSizes([half, width - side - half, side])
        self.set_fit("width")
        if self._visible:
            self.select(self._visible[0])
        else:
            self._update_position()

    def title(self) -> str:
        return f"{self.session.old.short_name} ↔ {self.session.new.short_name}"

    def tooltip(self) -> str:
        return self.tr("Comparación de «{0}» (anterior) y «{1}» (nueva)").format(
            self.session.old.display_name, self.session.new.display_name)

    # ---------- cambios por página ----------
    def changes_on(self, side: str, page: int) -> list[int]:
        return [i for i in self._by_page[side].get(page, ()) if GROUP_OF[self.changes[i].kind] in self._shown]

    def change_at(self, side: str, page: int, point: QPointF) -> int | None:
        """El cambio bajo ese punto (en pt); si hay varios, el más pequeño (una página entera, lo último)."""
        best, best_area = None, float("inf")
        for index in self.changes_on(side, page):
            change = self.changes[index]
            boxes = change.old if side == "old" else change.new
            mark = change.old_mark if side == "old" else change.new_mark
            candidates = [_box_rect(b).adjusted(-2, -2, 2, 2) for b in boxes if b[0] == page]
            if mark is not None and mark[0] == page:
                candidates.append(_box_rect(mark).adjusted(-4, -2, 4, 2))
            for rect in candidates:
                if rect.contains(point):
                    area = rect.width() * rect.height() * (1000 if change.kind in WHOLE_PAGE else 1)
                    if area < best_area:
                        best, best_area = index, area
        return best

    def paint_change(self, painter: QPainter, index: int, side: str, page: int, scale: float) -> None:
        change = self.changes[index]
        group = GROUP_OF[change.kind]
        current = index == self._current
        pixel = 1.0 / max(scale, 0.05)
        boxes = [b for b in (change.old if side == "old" else change.new) if b[0] == page]
        painter.save()
        for box in boxes:
            rect = _box_rect(box)
            if change.kind in WHOLE_PAGE:
                inset = rect.adjusted(2 * pixel, 2 * pixel, -2 * pixel, -2 * pixel)
                painter.setPen(QPen(_color(group), (4 if current else 3) * pixel))
                painter.setBrush(_color(group, 0.12 if current else 0.07))
                painter.drawRect(inset)
                continue
            if change.kind == core.VISUAL:
                pen = QPen(_color(group), (2 if current else 1.5) * pixel)
                pen.setStyle(Qt.PenStyle.SolidLine if current else Qt.PenStyle.DashLine)
                painter.setPen(pen)
                painter.setBrush(_color(group, 0.22 if current else 0.12))
                painter.drawRoundedRect(rect.adjusted(-2, -2, 2, 2), 2, 2)
                continue
            area = rect.adjusted(-1, -1, 1, 1)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(_color(group, 0.42 if current else 0.28))
            painter.drawRoundedRect(area, 1.5, 1.5)
            # Además del color, una forma: tachado lo eliminado y subrayado lo añadido (por si no se distinguen los colores).
            if change.kind == core.REMOVED:
                painter.setPen(QPen(_color(group), 1.4 * pixel))
                middle = rect.center().y()
                painter.drawLine(QPointF(rect.left(), middle), QPointF(rect.right(), middle))
            elif change.kind == core.ADDED:
                painter.setPen(QPen(_color(group), 1.6 * pixel))
                painter.drawLine(QPointF(rect.left(), rect.bottom() + 0.5), QPointF(rect.right(), rect.bottom() + 0.5))
            if current:
                painter.setPen(QPen(_color(group), 2 * pixel))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(area.adjusted(-1.5, -1.5, 1.5, 1.5), 2, 2)
        mark = change.old_mark if side == "old" else change.new_mark
        if mark is not None and mark[0] == page:
            # Dónde iría (o dónde estaba) en esta versión: una línea vertical con dos puntas, como un cursor.
            x, top, bottom = mark[1], mark[2], mark[4]
            color = _color(group)
            painter.setPen(QPen(color, (2.4 if current else 1.6) * pixel))
            painter.drawLine(QPointF(x, top), QPointF(x, bottom))
            tip = 3.0
            path = QPainterPath()
            for y, direction in ((top, 1), (bottom, -1)):
                path.moveTo(x - tip, y - direction * tip * 0.2)
                path.lineTo(x + tip, y - direction * tip * 0.2)
                path.lineTo(x, y + direction * tip)
                path.closeSubpath()
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawPath(path)
        painter.restore()

    # ---------- lista y filtros ----------
    def set_group_visible(self, group: str, visible: bool) -> None:
        if visible:
            self._shown.add(group)
        else:
            self._shown.discard(group)
        chip = self.chips.get(group)
        if chip is not None and chip.isChecked() != visible:
            chip.setChecked(visible)
        self._refresh_list()
        for view in (self.old_view, self.new_view):
            view.viewport().update()

    def _refresh_list(self) -> None:
        self._visible = [i for i, c in enumerate(self.changes) if GROUP_OF[c.kind] in self._shown]
        self.model.set_items(self._visible)
        if not self.changes:
            self.empty_icon.setPixmap(icons.pixmap("circle-check", 40, icons.ROLE_SUCCESS, self.devicePixelRatioF()))
            self.empty_title.setText(self.tr("Las dos versiones son iguales"))
            self.empty_detail.setText(self.tr("No hay cambios en el texto ni en las imágenes.") if self.result.visual
                                      else self.tr("No hay cambios en el texto."))
        else:
            self.empty_icon.setPixmap(icons.pixmap("eye-off", 32, icons.ROLE_MUTED, self.devicePixelRatioF()))
            self.empty_title.setText(self.tr("Todos los cambios están ocultos"))
            self.empty_detail.setText(self.tr("Activa algún tipo de cambio de arriba para verlo."))
        self.list_stack.setCurrentWidget(self.list if self._visible else self.empty)
        total = len(self.changes)
        self.count_label.setText(str(total) if len(self._visible) == total else
                                 self.tr("{0} de {1}").format(len(self._visible), total))
        if self._current not in self._visible:
            self._current = -1
        self._sync_list_selection()
        self._update_position()

    def _sync_list_selection(self) -> None:
        selection = self.list.selectionModel()
        selection.blockSignals(True)
        if self._current in self._visible:
            row = self._visible.index(self._current)
            index = self.model.index(row)
            self.list.setCurrentIndex(index)
            self.list.scrollTo(index)
        else:
            self.list.clearSelection()
            selection.clearCurrentIndex()
        selection.blockSignals(False)
        self.list.viewport().update()

    def _list_current(self, index: QModelIndex, _previous=None) -> None:
        change = index.data(Qt.ItemDataRole.UserRole) if index.isValid() else None
        if change is not None:
            self.select(change)

    def _list_clicked(self, index: QModelIndex) -> None:
        # Uno nuevo ya lo ha elegido currentChanged; volver a pulsar el elegido lo vuelve a enseñar.
        change = index.data(Qt.ItemDataRole.UserRole) if index.isValid() else None
        if change == self._current and time.monotonic() - self._selected_at > 0.4:
            self.select(change)

    def _update_position(self) -> None:
        count = len(self._visible)
        if self._current in self._visible:
            self.position_label.setText(self.tr("{0} de {1}").format(self._visible.index(self._current) + 1, count))
        elif count:
            self.position_label.setText(self.tr("{0} cambios").format(count) if count != 1 else self.tr("1 cambio"))
        else:
            self.position_label.setText(self.tr("Sin cambios"))
        for button in (self.previous_button, self.next_button):
            button.setEnabled(count > 0)

    def set_list_visible(self, visible: bool) -> None:
        if self.list_button.isChecked() != visible:
            self.list_button.setChecked(visible)
        self.list_frame.setVisible(visible)

    # ---------- navegación ----------
    def next_change(self) -> None:
        self._step(1)

    def previous_change(self) -> None:
        self._step(-1)

    def _step(self, direction: int) -> None:
        if not self._visible:
            return
        if self._current in self._visible:
            position = (self._visible.index(self._current) + direction) % len(self._visible)
        else:
            position = 0 if direction > 0 else len(self._visible) - 1
        self.select(self._visible[position])

    def select(self, index: int) -> None:
        """Elige un cambio: se marca, se ve en las dos versiones y se señala en la lista."""
        if not 0 <= index < len(self.changes):
            return
        self._current = index
        self._selected_at = time.monotonic()
        self._sync_list_selection()
        self._update_position()
        change = self.changes[index]
        self._jumping = True
        self._jump_timer.start()
        for side, view in (("old", self.old_view), ("new", self.new_view)):
            target = self._target(change, side)
            if target is None:
                page = change.new_page if side == "old" else change.old_page
                if page is not None:
                    other = self.result.counterpart(page, from_old=side == "new")
                    if other not in view.visible_pages():
                        view.go_to_page(other)
            else:
                page, rect = target
                if change.kind in WHOLE_PAGE:
                    view.go_to_page(page)
                else:
                    view.ensure_visible(page, rect)
                    view.flash(page, rect)
            view.viewport().update()

    def _target(self, change: core.Change, side: str) -> tuple[int, QRectF] | None:
        boxes = change.old if side == "old" else change.new
        if boxes:
            page = boxes[0][0]
            rect = QRectF()
            for box in boxes:
                if box[0] == page:
                    rect = rect.united(_box_rect(box)) if not rect.isNull() else _box_rect(box)
            return page, rect
        mark = change.old_mark if side == "old" else change.new_mark
        if mark is not None:
            return mark[0], _box_rect(mark).adjusted(-3, 0, 3, 0)
        return None

    def _end_jump(self) -> None:
        self._jumping = False
        self._capture_delta()

    # ---------- desplazamiento y zoom sincronizados ----------
    def set_sync(self, enabled: bool) -> None:
        self._sync = enabled
        if self.sync_button.isChecked() != enabled:
            self.sync_button.setChecked(enabled)
        self.sync_button.set_icon_name("link-2" if enabled else "link-2-off")
        if enabled:
            self._capture_delta()

    @staticmethod
    def _content_pt(view: PdfViewer, page: int, offset: float) -> float:
        """Posición vertical (en puntos desde el principio del documento) de un punto de una página."""
        if not 0 <= page < view.model.page_count:
            return 0.0
        return (view.page_rect(page).top() + view.verticalScrollBar().value()) / view.scale + offset

    def _mapped(self, from_old: bool, shift: float = 0.0) -> tuple[PdfViewer, int, float]:
        """Dónde debería estar la otra versión según la parte de arriba de esta.

        `shift` se suma (en puntos de esta versión) antes de pasar a la otra página.
        """
        source, target = (self.old_view, self.new_view) if from_old else (self.new_view, self.old_view)
        page, offset = source.position()
        other = self.result.counterpart(page, from_old=from_old)
        source_height = source.model.page_size(page).height() if source.model.page_count else 1.0
        target_height = target.model.page_size(other).height() if 0 <= other < target.model.page_count else source_height
        return target, other, (offset + shift) * target_height / max(source_height, 1.0)

    def _capture_delta(self) -> None:
        if not self.old_view.model.page_count or not self.new_view.model.page_count:
            return
        target, page, offset = self._mapped(from_old=True)
        actual_page, actual_offset = target.position()
        self._delta = self._content_pt(target, actual_page, actual_offset) - self._content_pt(target, page, offset)

    def _scrolled(self, side: str) -> None:
        if not self._sync or self._syncing or self._jumping or self._zooming:
            return
        if side == "old":
            target, page, offset = self._mapped(True)
            offset += self._delta  # el desfase va en puntos de la nueva
        else:
            target, page, offset = self._mapped(False, -self._delta)
        self._syncing = True
        try:
            target.set_position(page, offset)
        finally:
            self._syncing = False

    def _zoomed(self, source: PdfViewer, target: PdfViewer) -> None:
        # Con «ajustar al ancho» cada versión se ajusta a su mitad; con zoom libre, las dos a la par.
        if self._zooming or source.fit_mode:
            return
        self._zooming = True
        try:
            target.set_zoom(source.zoom)
        finally:
            self._zooming = False
        if not self._jumping:
            self._scrolled(self._side_of(source))

    def _side_of(self, view: PdfViewer) -> str:
        return "old" if view is self.old_view else "new"

    def _step_zoom(self, direction: int) -> None:
        view = self.new_view
        view.zoom_in() if direction > 0 else view.zoom_out()

    def set_fit(self, mode: str) -> None:
        self._zooming = True
        try:
            for view in (self.old_view, self.new_view):
                view.set_fit_mode(mode)
        finally:
            self._zooming = False

    def _fit_changed(self, _mode: str) -> None:
        self.fit_button.setChecked(self.old_view.fit_mode == "width" and self.new_view.fit_mode == "width")

    def _theme_changed(self) -> None:
        for chip in self.chips.values():
            chip.update()
        self._refresh_list()

    # ---------- paleta y cierre ----------
    def commands(self) -> list[Command]:
        tr = self.tr
        group = tr("Comparar")
        return [
            Command(tr("Cambio siguiente"), group, "chevron-down", self.next_change, shortcut_text(NEXT_KEY),
                    keywords="comparar diferencia siguiente"),
            Command(tr("Cambio anterior"), group, "chevron-up", self.previous_change, shortcut_text(PREVIOUS_KEY),
                    keywords="comparar diferencia anterior"),
            Command(tr("Desplazamiento sincronizado"), group, "link-2", lambda: self.set_sync(not self._sync),
                    keywords="sincronizar enlazar"),
            Command(tr("Lista de cambios"), group, "panel-right", lambda: self.set_list_visible(self.list_frame.isHidden())),
        ]

    def focus_view(self) -> None:
        self.new_view.setFocus()

    def shutdown(self) -> None:
        """Al cerrar la pestaña (o la ventana): las dos versiones se abrieron solo para esto."""
        if getattr(self, "_closed", False):
            return
        self._closed = True
        self._jump_timer.stop()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                theme.manager().changed.disconnect(self._theme_changed)
            except (RuntimeError, TypeError):
                pass
        for model in (self.session.old, self.session.new):
            QTimer.singleShot(0, model.doc.close)
