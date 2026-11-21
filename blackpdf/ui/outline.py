"""Panel de índice (marcadores del documento): seguirlos y editarlos."""

from __future__ import annotations

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, QPoint, QRectF, Qt, Signal
from PySide6.QtGui import QKeyEvent, QPainter
from PySide6.QtWidgets import (
    QAbstractItemDelegate,
    QAbstractItemView,
    QLabel,
    QLineEdit,
    QMenu,
    QStackedLayout,
    QStyledItemDelegate,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core import outline as core_outline
from ..core.navigation import OutlineItem, get_outline, outline_top
from . import icons, theme
from .document import PdfDocument
from .errors import show_error
from .widgets import Button

INDEX_ROLE = Qt.ItemDataRole.UserRole + 1
ITEM_ROLE = Qt.ItemDataRole.UserRole + 2


class NameDelegate(QStyledItemDelegate):
    """El nombre se edita ocupando la fila entera (el relleno de las filas dejaba el editor sin altura)."""

    def updateEditorGeometry(self, editor, option, index) -> None:
        editor.setGeometry(option.rect.adjusted(0, -1, 0, 1))


class OutlineTree(QTreeWidget):
    """El árbol: se reordena arrastrando y avisa cuando algo ha cambiado de sitio."""

    arranged = Signal()
    removeRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("OutlineTree")
        self.setMouseTracking(True)
        self._hover = QPersistentModelIndex()

    def mouseMoveEvent(self, event) -> None:
        super().mouseMoveEvent(event)
        self._set_hover(self.indexAt(event.position().toPoint()))

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self._set_hover(QModelIndex())

    def _set_hover(self, index) -> None:
        if QPersistentModelIndex(index) != self._hover:
            self._hover = QPersistentModelIndex(index)
            self.viewport().update()

    def drawRow(self, painter, option, index) -> None:
        """La fila elegida (y la del ratón) se pinta de lado a lado y de una pieza: con el estilo quedaba partida
        entre la sangría y el texto."""
        name = None
        if self.selectionModel().isSelected(index):
            name = "accent_soft"
        elif self._hover.isValid() and index == QModelIndex(self._hover):
            name = "hover"
        if name is not None:
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.color(name))
            row = QRectF(option.rect).adjusted(0, 1, 0, -1)
            row.setLeft(0)
            row.setRight(self.viewport().width())
            painter.drawRoundedRect(row, theme.RADIUS_SMALL, theme.RADIUS_SMALL)
            painter.restore()
        super().drawRow(painter, option, index)

    def dropEvent(self, event) -> None:
        super().dropEvent(event)
        self.arranged.emit()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Delete and self.state() != self.State.EditingState:
            self.removeRequested.emit()
            return
        super().keyPressEvent(event)


class OutlinePanel(QWidget):
    targetRequested = Signal(int, float)
    """Página y altura visible dentro de ella (0 = el principio) del marcador elegido."""
    addRequested = Signal()
    """Se pide un marcador nuevo de lo que se está viendo (lo sabe quien tiene el visor)."""
    retargetRequested = Signal(object)
    """Se pide que ese marcador (su nodo) lleve al sitio que se está viendo."""

    def __init__(self, document: PdfDocument, parent=None):
        super().__init__(parent)
        self.document = document
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        holder = QWidget(self)
        self._stack = QStackedLayout(holder)
        self.tree = OutlineTree(holder)
        self.tree.setHeaderHidden(True)
        self.tree.setIndentation(14)
        self.tree.setUniformRowHeights(True)
        self.tree.setAnimated(True)
        self.tree.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.EditKeyPressed)
        self.tree.setItemDelegate(NameDelegate(self.tree))
        self.tree.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.tree.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu)
        self.tree.itemClicked.connect(self._activate)
        self.tree.itemActivated.connect(self._activate)
        self.tree.itemChanged.connect(self._renamed)
        self.tree.arranged.connect(self._arranged)
        self.tree.removeRequested.connect(lambda: self.remove(self.tree.currentItem()))
        # Como los demás paneles vacíos: su icono arriba y el texto debajo.
        self.empty = QWidget(holder)
        empty_layout = QVBoxLayout(self.empty)
        empty_layout.setContentsMargins(8, 32, 8, 8)
        empty_layout.setSpacing(10)
        glyph = QLabel(self.empty)
        glyph.setPixmap(icons.pixmap("bookmark", 28, icons.ROLE_MUTED, self.devicePixelRatioF()))
        glyph.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(glyph)
        self.empty_text = QLabel(
            self.tr("Este documento no tiene índice.\nAñade un marcador para volver a una página con un clic."), self.empty)
        self.empty_text.setProperty("role", "muted")
        self.empty_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_text.setWordWrap(True)
        empty_layout.addWidget(self.empty_text)
        empty_layout.addStretch(1)
        self._stack.addWidget(self.tree)
        self._stack.addWidget(self.empty)
        layout.addWidget(holder, 1)
        self.add_button = Button(self.tr("Añadir marcador"), "", "bookmark-plus", self)
        self.add_button.setToolTip(self.tr("Guarda en el índice el sitio que estás viendo (Ctrl+B)"))
        self.add_button.clicked.connect(self.addRequested)
        layout.addWidget(self.add_button)
        self._dirty = True
        self._loading = False
        self._nodes: list[tuple[int, QTreeWidgetItem]] = []
        """Marcadores en orden de lectura con su página, para saber en qué capítulo se está."""
        self._page = 0
        self._closed: set | None = None
        """Marcadores que el usuario tiene plegados (None hasta que se dibuja el árbol por primera vez)."""
        document.changed.connect(self._mark_dirty)

    # ---------- dibujar ----------
    def _mark_dirty(self, pages) -> None:
        if pages is None:
            self._dirty = True
            if self.isVisible():
                self.refresh()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._dirty:
            self.refresh()
        self.set_current_page(self._page)

    def count(self) -> int:
        return len(self._nodes)

    @staticmethod
    def _key(node: QTreeWidgetItem):
        """Algo que distinga al marcador aunque cambie de sitio o de nombre al editar el índice: su objeto."""
        item: OutlineItem = node.data(0, ITEM_ROLE)
        return item.xref or (item.title, item.page, item.level)

    def _remember_folding(self) -> None:
        if not self._nodes:
            return
        # Solo los que ya tenían algo dentro: uno que acaba de recibir un marcador arrastrado se enseña desplegado.
        self._closed = {self._key(node) for _page, node in self._nodes
                        if node.childCount() and not node.isExpanded() and node.data(0, ITEM_ROLE).children}

    def refresh(self, select: int | None = None) -> None:
        """Vuelve a leer el índice. `select` es la posición del marcador que debe quedar elegido."""
        self._remember_folding()
        self._dirty = False
        self._loading = True
        self._nodes = []
        self.tree.clear()
        try:
            roots = get_outline(self.document.doc)
        except Exception:
            roots = []
        for item in roots:
            self.tree.addTopLevelItem(self._build(item))
        if self._closed is None:
            if roots and len(roots) <= 12:
                self.tree.expandToDepth(0)
        else:
            for _page, node in self._nodes:
                if node.childCount():
                    node.setExpanded(self._key(node) not in self._closed)
        self._loading = False
        self._stack.setCurrentWidget(self.tree if roots else self.empty)
        chosen = self.node_at(select) if select is not None else None
        if chosen is not None:
            parent = chosen.parent()
            while parent is not None:
                parent.setExpanded(True)
                parent = parent.parent()
            self.tree.setCurrentItem(chosen)
            self.tree.scrollToItem(chosen)

    def _build(self, item: OutlineItem) -> QTreeWidgetItem:
        node = QTreeWidgetItem([item.title])
        node.setData(0, Qt.ItemDataRole.UserRole, item.page)
        node.setData(0, INDEX_ROLE, item.index)
        node.setData(0, ITEM_ROLE, item)
        node.setToolTip(0, item.title)
        node.setFlags(node.flags() | Qt.ItemFlag.ItemIsEditable | Qt.ItemFlag.ItemIsDragEnabled
                      | Qt.ItemFlag.ItemIsDropEnabled)
        self._nodes.append((item.page, node))
        for child in item.children:
            node.addChild(self._build(child))
        return node

    def node_at(self, index: int) -> QTreeWidgetItem | None:
        """El marcador que ocupa esa posición en orden de lectura."""
        return self._nodes[index][1] if 0 <= index < len(self._nodes) else None

    def set_current_page(self, page: int) -> None:
        """Marca el capítulo en el que se está leyendo: el último marcador (el más concreto) que empieza en esa
        página o antes. Solo lo enseña: no salta a ninguna parte."""
        self._page = page
        if not self.isVisible() or self._dirty or self.tree.state() == self.tree.State.EditingState:
            return
        current = None
        for start, node in self._nodes:
            if 0 <= start <= page and (current is None or start >= current[0]):
                current = (start, node)
        node = current[1] if current else None
        if node is not self.tree.currentItem():
            self.tree.setCurrentItem(node) if node is not None else self.tree.clearSelection()
        if node is not None:
            self.tree.scrollToItem(node)

    def _activate(self, node: QTreeWidgetItem) -> None:
        item: OutlineItem = node.data(0, ITEM_ROLE)
        if item is not None and item.page >= 0:
            self.targetRequested.emit(item.page, outline_top(self.document.doc, item))

    # ---------- editar ----------
    def _edit(self, label: str, operation) -> bool:
        """Aplica el cambio al índice (se puede deshacer). Las páginas no cambian: no hay nada que redibujar."""
        try:
            self.document.edit(label, operation, pages=[])
        except Exception as exc:
            self.refresh()
            show_error(self.window(), exc, "Índice")
            return False
        return True

    def finish_editing(self) -> None:
        """Da por bueno el nombre que se esté escribiendo, como al pulsar Intro."""
        if self.tree.state() != self.tree.State.EditingState:
            return
        editors = [editor for editor in self.tree.viewport().findChildren(QLineEdit) if editor.isVisible()]
        if editors:
            self.tree.commitData(editors[-1])
            self.tree.closeEditor(editors[-1], QAbstractItemDelegate.EndEditHint.NoHint)

    def add(self, title: str, page: int, top: float) -> None:
        """Añade un marcador hacia ese sitio y lo deja listo para escribirle el nombre."""
        self.finish_editing()  # otro Ctrl+B mientras se escribía un nombre: ese nombre no se pierde
        added: list[int] = []
        if not self._edit(self.tr("Añadir marcador"),
                          lambda doc: added.append(core_outline.add(doc, title, page, top))):
            return
        self.refresh(select=added[0])
        node = self.node_at(added[0])
        if node is not None and self.isVisible():
            self.tree.setFocus()
            self.tree.editItem(node, 0)

    def rename(self, node: QTreeWidgetItem | None) -> None:
        if node is not None:
            self.tree.setCurrentItem(node)
            self.tree.editItem(node, 0)

    def _renamed(self, node: QTreeWidgetItem, _column: int) -> None:
        if self._loading:
            return
        item: OutlineItem = node.data(0, ITEM_ROLE)
        title = core_outline.clean_title(node.text(0))
        if not title or title == item.title:
            self._loading = True
            node.setText(0, item.title)
            self._loading = False
            return
        index = node.data(0, INDEX_ROLE)
        if self._edit(self.tr("Cambiar el nombre del marcador"), lambda doc: core_outline.rename(doc, index, title)):
            self.refresh(select=index)

    def remove(self, node: QTreeWidgetItem | None) -> None:
        if node is None:
            return
        index = node.data(0, INDEX_ROLE)
        if self._edit(self.tr("Eliminar marcador"), lambda doc: core_outline.remove(doc, index)):
            self.refresh()
            neighbour = self.node_at(min(index, self.count() - 1))
            if neighbour is not None:
                self.tree.setCurrentItem(neighbour)

    def retarget(self, node: QTreeWidgetItem | None, page: int, top: float) -> None:
        """El marcador pasa a llevar al sitio que se está viendo."""
        if node is None:
            return
        index = node.data(0, INDEX_ROLE)
        if self._edit(self.tr("Cambiar el destino del marcador"),
                      lambda doc: core_outline.retarget(doc, index, page, top)):
            self.refresh(select=index)

    def _order(self) -> list[tuple[int, int]]:
        """(posición que tenía, nivel) de cada marcador tal como está ahora el árbol."""
        order: list[tuple[int, int]] = []

        def walk(node: QTreeWidgetItem, level: int) -> None:
            order.append((node.data(0, INDEX_ROLE), level))
            for row in range(node.childCount()):
                walk(node.child(row), level + 1)

        for row in range(self.tree.topLevelItemCount()):
            walk(self.tree.topLevelItem(row), 1)
        return order

    def _arranged(self) -> None:
        order = self._order()
        before = [(node.data(0, INDEX_ROLE), node.data(0, ITEM_ROLE).level) for _page, node in self._nodes]
        if order == before:
            return
        self._remember_folding()  # antes de dar el árbol por viejo: lo plegado a mano sigue plegado
        moved = self.tree.currentItem()
        moved_index = moved.data(0, INDEX_ROLE) if moved is not None else None
        position = next((new for new, (old, _level) in enumerate(order) if old == moved_index), None)
        self._nodes = []  # el árbol ya no es el que se dibujó: que no se use para recordar lo plegado
        self._edit(self.tr("Mover marcador"), lambda doc: core_outline.arrange(doc, order))
        self.refresh(select=position)

    def _menu(self, pos: QPoint) -> None:
        node = self.tree.itemAt(pos)
        menu = QMenu(self)
        if node is not None:
            menu.addAction(icons.icon("pencil"), self.tr("Cambiar nombre"), lambda: self.rename(node))
            menu.addAction(icons.icon("crosshair"), self.tr("Apuntar al sitio que estoy viendo"),
                           lambda: self.retargetRequested.emit(node))
            menu.addAction(icons.icon("trash-2"), self.tr("Eliminar marcador"), lambda: self.remove(node))
            menu.addSeparator()
        menu.addAction(icons.icon("bookmark-plus"), self.tr("Añadir marcador"), self.addRequested)
        if node is not None and (node.childCount() or self.tree.topLevelItemCount() > 1):
            menu.addSeparator()
            menu.addAction(self.tr("Desplegar todo"), self.tree.expandAll)
            menu.addAction(self.tr("Plegar todo"), self.tree.collapseAll)
        menu.exec(self.tree.viewport().mapToGlobal(pos))
