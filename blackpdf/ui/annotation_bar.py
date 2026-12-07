"""Barra flotante de anotación sobre el visor."""

from __future__ import annotations

from PySide6.QtCore import QCoreApplication, QEasingCurve, QPoint, QPropertyAnimation, QSize, Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QMenu, QSlider, QToolButton, QVBoxLayout, QWidget

from . import formatting, icons, theme
from .interaction import PRESET_COLORS, STYLED_TOOLS, WIDTH_TOOLS, ToolStyle, load_style
from .measure import mode_names
from .settings import settings
from .stamps import StampChoice, StampPopup
from .text_box_editor import KEEP_EDITING
from .widgets import SHADOW_TOP, ColorButton, ColorSwatch, FloatingPanel, IconButton, PopupPanel, separator

SHAPES = (("rect", "square"), ("ellipse", "circle"), ("arrow", "move-up-right"), ("line", "minus"),
          ("polygon", "pentagon"))
"""Van juntas en un botón con desplegable: el botón es la última forma usada."""
SHAPE_ICONS = dict(SHAPES)

TOOL_GROUPS = (
    (("select", "mouse-pointer-2"), ("hand", "hand")),
    (("content", "file-pen-line"),),
    (("pen", "pencil"), ("highlight", "highlighter"), ("underline", "underline"), ("strikeout", "strikethrough")),
    (("shapes", "square"),),
    (("text", "type"), ("stamp", "stamp"), ("signature", "signature")),
    (("measure", "ruler"),),
    (("redact", "eye-off"), ("eraser", "eraser")),
)


def _tr(text: str) -> str:
    return QCoreApplication.translate("AnnotationTools", text)


def tool_labels() -> dict[str, str]:
    return {
        "select": _tr("Seleccionar texto (V o Esc)"),
        "hand": _tr("Mano (H)"),
        "content": _tr("Editar el texto y las imágenes del PDF (D)"),
        "pen": _tr("Lápiz (P)"),
        "highlight": _tr("Resaltar (R)"),
        "underline": _tr("Subrayar (U)"),
        "strikeout": _tr("Tachar (T)"),
        "rect": _tr("Rectángulo"),
        "ellipse": _tr("Elipse"),
        "arrow": _tr("Flecha"),
        "line": _tr("Línea"),
        "polygon": _tr("Polígono: clic en cada vértice; doble clic o Intro para cerrar"),
        "stamp": _tr("Sello: Aprobado, Borrador, Revisado... (S)"),
        "measure": _tr("Medir distancias, perímetros y áreas a escala (M)"),
        "text": _tr("Cuadro de texto (X)"),
        "note": _tr("Nota (N)"),
        "signature": _tr("Firma (F)"),
        "eraser": _tr("Goma: borra la anotación bajo el cursor (E)"),
        "redact": _tr("Censurar: elimina de forma definitiva lo que cubras (C)"),
    }


COMPACT_HIDDEN = ("underline", "strikeout")

TOOL_SHORTCUTS = {
    "select": "V", "hand": "H", "content": "D", "pen": "P", "highlight": "R", "underline": "U",
    "strikeout": "T", "text": "X", "note": "N", "stamp": "S", "signature": "F", "measure": "M", "eraser": "E", "redact": "C",
}


class WidthPopup(PopupPanel):
    changed = Signal(float)

    def __init__(self, value: float, minimum: float, maximum: float, step: float, suffix: str, title: str, parent=None):
        super().__init__(parent, inner=(12, 8, 12, 12))
        self._step = step
        self._suffix = suffix
        layout = QVBoxLayout(self)
        self.apply_margins(layout)
        layout.setSpacing(4)
        header = QHBoxLayout()
        caption = QLabel(title)
        caption.setProperty("role", "caption")
        header.addWidget(caption)
        header.addStretch(1)
        self.value_label = QLabel()
        header.addWidget(self.value_label)
        layout.addLayout(header)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(int(minimum / step), int(maximum / step))
        self.slider.setValue(int(round(value / step)))
        self.slider.setFixedWidth(200)
        self.slider.valueChanged.connect(self._changed)
        layout.addWidget(self.slider)
        self._update_label()

    def _changed(self, raw: int) -> None:
        self._update_label()
        self.changed.emit(raw * self._step)

    def _update_label(self) -> None:
        value = self.slider.value() * self._step
        text = formatting.decimal(value)
        self.value_label.setText(f"{text} {self._suffix}")


OPTION_HEIGHT = 30
"""Alto de todo lo de la franja de opciones: así mide lo mismo con cualquier herramienta."""
OPTIONS_SPACE = 48
"""Lo que ocupa la franja bajo la barra: el visor deja ese hueco encima de la primera página."""


class SizeSlider(QWidget):
    """Grosor del trazo o tamaño del texto: un deslizador con su cifra, siempre a la vista."""

    changed = Signal(float)

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 0, 4, 0)
        layout.setSpacing(8)
        self.setFixedHeight(OPTION_HEIGHT)
        self.slider = QSlider(Qt.Orientation.Horizontal, self)
        self.slider.setFixedWidth(110)
        # Con el ratón no se lleva el foco: se cambia el tamaño del texto y se sigue escribiendo.
        self.slider.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.slider.valueChanged.connect(self._moved)
        # Arrastrando, la cifra cambia al momento y se guarda al soltar; con el teclado, a cada paso.
        self.slider.sliderReleased.connect(lambda: self.changed.emit(self.value()))
        layout.addWidget(self.slider)
        self.value_label = QLabel(self)
        self.value_label.setMinimumWidth(44)
        layout.addWidget(self.value_label)
        self._step = 1.0

    def configure(self, value: float, minimum: float, maximum: float, step: float, title: str) -> None:
        self._step = step
        self.slider.blockSignals(True)
        self.slider.setRange(int(round(minimum / step)), int(round(maximum / step)))
        self.slider.setValue(int(round(value / step)))
        self.slider.blockSignals(False)
        self.setToolTip(title)
        self._update_label()

    def value(self) -> float:
        return self.slider.value() * self._step

    def _moved(self, _raw: int) -> None:
        self._update_label()
        if not self.slider.isSliderDown():
            self.changed.emit(self.value())

    def set_narrow(self, narrow: bool) -> None:
        self.slider.setFixedWidth(64 if narrow else 110)

    def _update_label(self) -> None:
        self.value_label.setText(f"{formatting.decimal(self.value())} pt")


class ColorRow(QWidget):
    """Los colores, a un clic: los de siempre, los propios y «+» para elegir otro."""

    picked = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(OPTION_HEIGHT)
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self._swatches: list[ColorSwatch] = []
        self._current = ""
        self._custom_colors: list[str] = []
        self._narrow = False
        # Con el cuadro de texto, una «T» delante: estos colores son los del texto (el fondo y el recuadro van aparte).
        self.caption = QLabel(self)
        self.caption.setContentsMargins(2, 0, 6, 0)
        self.caption.setToolTip(self.tr("Color del texto"))
        self.caption.hide()
        self._layout.addWidget(self.caption)
        # Con poco sitio, en vez de la fila de colores, el color actual (que abre todos al pulsarlo).
        self.compact = ColorButton("#E5484D", PRESET_COLORS, self)
        self.compact.colorChanged.connect(self._choose)
        self.compact.hide()
        self._layout.addWidget(self.compact)
        self.more = IconButton("plus", self.tr("Otro color..."), self, size=26, icon_size=14)
        self.more.clicked.connect(self._custom)
        self._paint_caption()
        theme.manager().changed.connect(self._paint_caption)
        self._build()

    def _paint_caption(self) -> None:
        self.caption.setPixmap(icons.pixmap("type", 16, icons.ROLE_MUTED, self.devicePixelRatioF()))

    def sync_custom_colors(self) -> None:
        """Los colores propios pueden haberse elegido en otro sitio (el fondo, el recuadro...)."""
        if settings().custom_colors != self._custom_colors:
            self._build()

    def set_narrow(self, narrow: bool) -> None:
        self._narrow = narrow
        for swatch in self._swatches:
            swatch.setVisible(not narrow)
        self.more.setVisible(not narrow)
        self.compact.setVisible(narrow)

    def _build(self) -> None:
        for swatch in self._swatches:
            swatch.setParent(None)
            swatch.deleteLater()
        self._swatches = []
        self._layout.removeWidget(self.more)
        self._custom_colors = list(settings().custom_colors)
        colors = list(PRESET_COLORS) + [c for c in self._custom_colors if c not in PRESET_COLORS][:4]
        for value in colors:
            swatch = ColorSwatch(value, self, 26)
            swatch.clicked.connect(lambda _=False, v=value: self._choose(v))
            swatch.setVisible(not self._narrow)
            self._layout.addWidget(swatch)
            self._swatches.append(swatch)
        self._layout.addWidget(self.more)
        self.set_color(self._current)

    def set_color(self, value: str) -> None:
        self._current = value
        self.compact.set_color(value or "#E5484D")
        for swatch in self._swatches:
            swatch.selected = swatch.color.lower() == value.lower()
            swatch.update()

    def _choose(self, value: str) -> None:
        self.set_color(value)
        self.picked.emit(value)

    def _custom(self) -> None:
        from PySide6.QtGui import QColor
        from PySide6.QtWidgets import QColorDialog

        color = QColorDialog.getColor(QColor(self._current or "#E5484D"), self.window(), self.tr("Elegir color"))
        if not color.isValid():
            return
        value = color.name()
        stored = settings().custom_colors
        if value not in stored and value.upper() not in PRESET_COLORS:
            settings().custom_colors = ([value] + stored)[:6]
            self._build()
        self._choose(value)


class ToolOptions(FloatingPanel):
    """Franja bajo la barra de anotación con las opciones de la herramienta elegida."""

    def __init__(self, parent: QWidget):
        super().__init__(parent, inner=(8, 4, 8, 4), radius=10.0)
        self.setObjectName("ToolOptions")
        self.setProperty(KEEP_EDITING, True)  # se cambian las opciones sin dejar de escribir un cuadro de texto
        layout = QHBoxLayout(self)
        self.apply_margins(layout)
        layout.setSpacing(6)
        self._layout = layout
        self._groups: list[tuple[QWidget, list[QWidget]]] = []
        self.colors = ColorRow(self)
        self.hide()

    def add_group(self, *widgets: QWidget) -> None:
        """Un grupo de controles; entre grupos visibles, una línea."""
        line = separator(vertical=True)
        line.setParent(self)
        self._layout.addWidget(line)
        for widget in widgets:
            self._layout.addWidget(widget)
        self._groups.append((line, list(widgets)))

    def refresh(self, visible: bool | None = None) -> None:
        shown = 0
        for line, widgets in self._groups:
            any_visible = any(not w.isHidden() for w in widgets)
            line.setVisible(any_visible and shown > 0)
            shown += int(any_visible)
        if visible is not None:
            self.setVisible(visible and shown > 0)
        self.adjustSize()

    def fit(self, width: int) -> None:
        """Que quepa en `width`: si no, los colores se recogen en un botón y el deslizador se acorta."""
        for narrow in (False, True):
            self.colors.set_narrow(narrow)
            for widget in self.findChildren(SizeSlider):
                widget.set_narrow(narrow)
            self.adjustSize()
            if self.sizeHint().width() <= width:
                break


class AnnotationBar(FloatingPanel):
    toolSelected = Signal(str)
    styleChanged = Signal(str, object)
    stampChanged = Signal(object)
    measureModeChanged = Signal(str)
    scaleRequested = Signal()

    def __init__(self, parent: QWidget):
        super().__init__(parent, inner=(6, 5, 6, 5))
        self.setProperty(KEEP_EDITING, True)
        self._labels = tool_labels()
        layout = QHBoxLayout(self)
        self.apply_margins(layout)
        layout.setSpacing(2)
        self._buttons: dict[str, IconButton] = {}
        for group_index, group in enumerate(TOOL_GROUPS):
            if group_index:
                layout.addSpacing(4)
                layout.addWidget(separator(vertical=True))
                layout.addSpacing(4)
            for name, icon_name in group:
                if name == "shapes":
                    self._add_shapes(layout)
                    continue
                button = IconButton(icon_name, self._labels[name], self, checkable=True, size=34, icon_size=18)
                button.clicked.connect(lambda _=False, n=name: self.toolSelected.emit(n))
                layout.addWidget(button)
                self._buttons[name] = button
        self.more_button = IconButton("ellipsis", self.tr("Más herramientas"), self, checkable=True, size=34)
        self.more_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.more_menu = QMenu(self.more_button)
        for name in COMPACT_HIDDEN:
            icon_name = dict(item for group in TOOL_GROUPS for item in group)[name]
            action = self.more_menu.addAction(icons.icon(icon_name), self._labels[name])
            action.triggered.connect(lambda _=False, n=name: self.toolSelected.emit(n))
        self.more_button.setMenu(self.more_menu)
        self.more_button.setVisible(False)
        layout.addWidget(self.more_button)
        self._compact = False
        # Las opciones de la herramienta (colores, grosor, sello, escala...) van en una franja debajo.
        self.options = ToolOptions(parent)
        options = self.options
        self.color_row = options.colors
        self.color_row.picked.connect(self._color_changed)
        # Cuadro de texto: fondo y recuadro, cada uno con su color o sin él.
        self.fill_button = ColorButton("", PRESET_COLORS, options, allow_none=True, kind="fill")
        self.fill_button.setToolTip(self.tr("Fondo"))
        self.fill_button.colorChanged.connect(lambda value: self._box_changed("fill", value))
        self.border_button = ColorButton("", PRESET_COLORS, options, allow_none=True, kind="border")
        self.border_button.setToolTip(self.tr("Recuadro"))
        self.border_button.colorChanged.connect(lambda value: self._box_changed("border", value))
        for button in (self.fill_button, self.border_button):
            button.setFixedSize(OPTION_HEIGHT, OPTION_HEIGHT)
        self.size_slider = SizeSlider(options)
        self.size_slider.changed.connect(self._size_changed)
        self.stamp_button = IconButton("chevron-down", self.tr("Elegir sello"), options, size=OPTION_HEIGHT, icon_size=14,
                                       text=" ")
        # La flechita a la derecha del nombre del sello.
        self.stamp_button.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.stamp_button.clicked.connect(self._open_stamps)
        self._stamp = StampChoice.load()
        self.measure_button = IconButton("chevron-down", self.tr("Qué medir"), options, size=OPTION_HEIGHT, icon_size=14,
                                         text=" ")
        self.measure_button.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.measure_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.measure_menu = QMenu(self.measure_button)
        # El botón va al revés (texto y flecha a su derecha); su menú, no: iconos a la izquierda, como todos.
        self.measure_menu.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        for key, icon_name in (("distance", "ruler"), ("perimeter", "spline"), ("area", "pentagon")):
            action = self.measure_menu.addAction(icons.icon(icon_name), mode_names()[key])
            action.triggered.connect(lambda _=False, k=key: self.measureModeChanged.emit(k))
        self.measure_menu.addSeparator()
        calibrate = self.measure_menu.addAction(icons.icon("ruler"), self.tr("Calibrar con una medida conocida..."))
        calibrate.triggered.connect(lambda: self.measureModeChanged.emit("calibrate"))
        self.measure_button.setMenu(self.measure_menu)
        self.scale_button = IconButton("chevron-down", self.tr("Escala"), options, size=OPTION_HEIGHT, icon_size=14,
                                       text=" ")
        self.scale_button.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.scale_button.clicked.connect(self.scaleRequested)
        options.add_group(self.stamp_button)
        options.add_group(self.measure_button, self.scale_button)
        options.add_group(self.color_row)
        options.add_group(self.fill_button, self.border_button)
        options.add_group(self.size_slider)
        self._active = "select"
        self._style: ToolStyle | None = None
        self._slide = QPropertyAnimation(self, b"pos", self)
        self._slide.setDuration(theme.ANIMATION_MS)
        self._slide.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.set_stamp(self._stamp)
        self.set_active("select")

    def _add_shapes(self, layout: QHBoxLayout) -> None:
        """Rectángulo, elipse, flecha, línea y polígono en un solo botón, con la lista en una flechita al lado."""
        self._shape = settings().last_shape if settings().last_shape in SHAPE_ICONS else "rect"
        button = IconButton(SHAPE_ICONS[self._shape], self._labels[self._shape], self, checkable=True, size=34,
                            icon_size=18)
        button.clicked.connect(lambda: self.toolSelected.emit(self._shape))
        layout.addWidget(button)
        self._buttons["shapes"] = button
        self.shapes_menu_button = IconButton("chevron-down", self.tr("Formas"), self, size=34, icon_size=14)
        self.shapes_menu_button.setFixedWidth(18)
        self.shapes_menu_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(self.shapes_menu_button)
        self._shape_actions = {}
        names = {"rect": self.tr("Rectángulo"), "ellipse": self.tr("Elipse"), "arrow": self.tr("Flecha"),
                 "line": self.tr("Línea"), "polygon": self.tr("Polígono")}
        for name, icon_name in SHAPES:
            action = menu.addAction(icons.icon(icon_name), names[name])
            action.setCheckable(True)
            action.triggered.connect(lambda _=False, n=name: self.toolSelected.emit(n))
            self._shape_actions[name] = action
        self.shapes_menu_button.setMenu(menu)
        layout.addWidget(self.shapes_menu_button)

    def _set_shape(self, name: str) -> None:
        if name != self._shape:
            self._shape = name
            settings().last_shape = name
        button = self._buttons["shapes"]
        button.set_icon_name(SHAPE_ICONS[name])
        button.setToolTip(self._labels[name])

    def set_compact(self, compact: bool) -> None:
        """Con poco espacio, las herramientas menos usadas pasan al menú «Más»."""
        if compact == self._compact:
            return
        self._compact = compact
        for name in COMPACT_HIDDEN:
            self._buttons[name].setVisible(not compact)
        self.more_button.setVisible(compact)
        self.set_active(self._active)

    def full_width(self) -> int:
        """Ancho que ocupa la barra sin compactar."""
        hidden_width = sum(self._buttons[n].sizeHint().width() + 2 for n in COMPACT_HIDDEN)
        width = self.sizeHint().width()
        if self._compact:
            width += hidden_width - self.more_button.sizeHint().width()
        return width

    def set_active(self, name: str) -> None:
        self._active = name
        if name in SHAPE_ICONS:
            self._set_shape(name)
        for key, button in self._buttons.items():
            button.setChecked(key == name or (key == "shapes" and name in SHAPE_ICONS))
        for key, action in self._shape_actions.items():
            action.setChecked(key == name)
        in_menu = self._compact and name in COMPACT_HIDDEN
        self.more_button.setChecked(in_menu)
        icon_name = dict(item for group in TOOL_GROUPS for item in group).get(name, "ellipsis") if in_menu else "ellipsis"
        self.more_button.set_icon_name(icon_name)
        styled = name in STYLED_TOOLS
        sized = name in WIDTH_TOOLS or name == "text"
        self.color_row.setVisible(styled)
        self.fill_button.setVisible(name == "text")
        self.border_button.setVisible(name == "text")
        self.size_slider.setVisible(sized)
        self.stamp_button.setVisible(name == "stamp")
        self.measure_button.setVisible(name == "measure")
        self.scale_button.setVisible(name == "measure")
        if styled:
            self._style = load_style(name)
            self.color_row.sync_custom_colors()
            self.color_row.set_color(self._style.color)
            self.color_row.caption.setVisible(name == "text")
            self.fill_button.set_color(self._style.fill)
            self.border_button.set_color(self._style.border)
        if sized and self._style is not None:
            if name == "text":
                self.size_slider.configure(self._style.font_size, 6, 72, 1, self.tr("Tamaño del texto"))
            else:
                self.size_slider.configure(self._style.width, 0.5, 16, 0.5, self.tr("Grosor del trazo"))
        self.adjustSize()
        self.options.refresh(visible=not self.isHidden() and (styled or name in ("stamp", "measure")))
        self._place_options()

    def set_style(self, style: ToolStyle) -> None:
        self._style = style
        self.color_row.set_color(style.color)

    def set_stamp(self, choice: StampChoice) -> None:
        self._stamp = choice
        self.stamp_button.setText(choice.label)
        self.options.refresh()
        self._place_options()

    def set_measure(self, mode: str, scale: str) -> None:
        names = dict(mode_names(), calibrate=self.tr("Calibrar"))
        self.measure_button.setText(names.get(mode, mode))
        self.scale_button.setText(scale)
        self.options.refresh()
        self._place_options()

    def _open_stamps(self) -> None:
        popup = StampPopup(self._stamp, self)
        popup.picked.connect(self._stamp_picked)
        popup.show_below(self.stamp_button)

    def _stamp_picked(self, choice: StampChoice) -> None:
        self.set_stamp(choice)
        self.stampChanged.emit(choice)

    def _box_changed(self, part: str, value: str) -> None:
        if self._style is None:
            return
        setattr(self._style, part, value)
        self.styleChanged.emit(self._active, self._style)

    def _color_changed(self, value: str) -> None:
        if self._style is None:
            return
        self._style.color = value
        self.styleChanged.emit(self._active, self._style)

    def _size_changed(self, value: float) -> None:
        if self._style is None:
            return
        if self._active == "text":
            self._style.font_size = value
        else:
            self._style.width = value
        self.styleChanged.emit(self._active, self._style)

    def bottom(self) -> int:
        """Borde inferior de lo que se ve (la barra y, si está, la franja de opciones)."""
        widget = self.options if self.options.isVisible() else self
        return int(widget.geometry().top() + widget.panel_rect().bottom())

    def _place_options(self) -> None:
        options = self.options
        if not options.isVisible():
            return
        parent = options.parentWidget()
        limit = getattr(self, "_right_limit", None)
        if parent is not None:
            limit = parent.width() if limit is None else min(limit, parent.width())
            options.fit(limit - 8)
        options.adjustSize()
        bar = self.geometry()
        x = bar.center().x() - options.width() // 2
        if parent is not None:
            x = max(0, min(x, limit - options.width()))
        # Pegada debajo: el panel visible de la franja empieza 6 px bajo el de la barra.
        y = int(bar.top() + self.panel_rect().bottom() + 6 - (options.panel_rect().top()))
        options.move(x, y)
        options.raise_()

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self._place_options()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.set_active(self._active)

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self.options.hide()

    def needed_width(self, limit: int) -> int:
        """Lo que ocupan a lo ancho la barra y, si está, su franja de opciones (recogida, si hace falta, para
        caber en `limit`)."""
        self.adjustSize()
        width = self.width()
        if not self.options.isHidden():
            self.options.fit(limit - 8)
            self.options.adjustSize()
            width = max(width, self.options.width())
        return width

    def place(self, area_width: int, top: int, animate: bool = False, right: int | None = None) -> None:
        """Centrada en el visor o, con `right`, en el hueco que queda a su izquierda (la búsqueda va a la derecha)."""
        self.adjustSize()
        self._right_limit = right
        span = right if right is not None else area_width
        target = QPoint(max(0, (span - self.width()) // 2), top - SHADOW_TOP)
        if animate:
            self._slide.stop()
            self._slide.setStartValue(QPoint(target.x(), top - 16))
            self._slide.setEndValue(target)
            self._slide.start()
        elif self._slide.state() == QPropertyAnimation.State.Running:
            # El visor ha cambiado de ancho mientras entraba: que acabe en el sitio nuevo, no en el viejo.
            self._slide.setEndValue(target)
        else:
            self.move(target)

    def sizeHint(self) -> QSize:
        return super().sizeHint()
