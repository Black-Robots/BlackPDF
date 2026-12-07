"""Panel del asistente de IA: una conversación al lado del documento.

El usuario elige su servicio (Claude, o cualquiera compatible con la API de OpenAI, también local) y le pide
cosas; el asistente las hace sobre el documento con las herramientas de `core.assistant`. La red va en un
hilo aparte, un paso cada vez; las herramientas se ejecutan aquí, en el hilo de la interfaz (PyMuPDF no admite
otro), cada una como un paso que se puede deshacer.
"""

from __future__ import annotations

import threading

from PySide6.QtCore import QT_TRANSLATE_NOOP, QCoreApplication, QEvent, QObject, QRunnable, Qt, QThreadPool, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QScrollArea,
    QStackedLayout,
    QVBoxLayout,
    QWidget,
)

from ..core import assistant as core_assistant
from ..core.assistant import AssistantError, Reply, ToolCall, ToolError, ToolOutcome, tools
from ..core.assistant.claude import DEFAULT_MODEL, MODELS
from ..core.assistant.compatible import DEFAULT_URL, LOCAL_URL, unencrypted_remote
from .document import NoChange, PdfDocument
from .settings import settings
from .widgets import Button, IconButton, SegmentedControl, label

MAX_STEPS = 60
"""Pasos seguidos del modelo en una petición: corta un asistente que se quede dando vueltas."""
MAX_SELECTION = 1500
MAX_CALLS = 80
"""Herramientas que se ejecutan de una misma respuesta; al resto se les dice que son demasiadas."""

ACTIONS = {
    "get_document_info": QT_TRANSLATE_NOOP("AssistantPanel", "Ha consultado el documento"),
    "read_page": QT_TRANSLATE_NOOP("AssistantPanel", "Ha leído la página {0}"),
    "view_page": QT_TRANSLATE_NOOP("AssistantPanel", "Ha mirado la página {0}"),
    "find_text": QT_TRANSLATE_NOOP("AssistantPanel", "Ha buscado en el texto"),
    "list_annotations": QT_TRANSLATE_NOOP("AssistantPanel", "Ha revisado las anotaciones de la página {0}"),
    "list_form_fields": QT_TRANSLATE_NOOP("AssistantPanel", "Ha consultado el formulario"),
    "write_text": QT_TRANSLATE_NOOP("AssistantPanel", "Ha escrito en la página {0}"),
    "edit_text": QT_TRANSLATE_NOOP("AssistantPanel", "Ha cambiado un texto de la página {0}"),
    "draw_check": QT_TRANSLATE_NOOP("AssistantPanel", "Ha puesto un tic en la página {0}"),
    "draw_cross": QT_TRANSLATE_NOOP("AssistantPanel", "Ha puesto una cruz en la página {0}"),
    "draw_line": QT_TRANSLATE_NOOP("AssistantPanel", "Ha trazado una línea en la página {0}"),
    "draw_ellipse": QT_TRANSLATE_NOOP("AssistantPanel", "Ha rodeado algo en la página {0}"),
    "draw_rectangle": QT_TRANSLATE_NOOP("AssistantPanel", "Ha dibujado un recuadro en la página {0}"),
    "draw_freehand": QT_TRANSLATE_NOOP("AssistantPanel", "Ha dibujado en la página {0}"),
    "mark_text": QT_TRANSLATE_NOOP("AssistantPanel", "Ha marcado texto en la página {0}"),
    "mark_area": QT_TRANSLATE_NOOP("AssistantPanel", "Ha marcado una zona de la página {0}"),
    "add_comment": QT_TRANSLATE_NOOP("AssistantPanel", "Ha dejado un comentario en la página {0}"),
    "delete_annotation": QT_TRANSLATE_NOOP("AssistantPanel", "Ha borrado una anotación de la página {0}"),
    "rotate_pages": QT_TRANSLATE_NOOP("AssistantPanel", "Ha girado páginas"),
    "delete_pages": QT_TRANSLATE_NOOP("AssistantPanel", "Ha eliminado páginas"),
    "move_pages": QT_TRANSLATE_NOOP("AssistantPanel", "Ha movido páginas"),
    "insert_blank_page": QT_TRANSLATE_NOOP("AssistantPanel", "Ha insertado una página en blanco"),
    "add_bookmark": QT_TRANSLATE_NOOP("AssistantPanel", "Ha añadido un marcador"),
    "fill_form_field": QT_TRANSLATE_NOOP("AssistantPanel", "Ha rellenado un campo del formulario"),
}
SUGGESTIONS = (
    QT_TRANSLATE_NOOP("AssistantPanel", "Resume este documento"),
    QT_TRANSLATE_NOOP("AssistantPanel", "Corrige este examen en rojo, como un profesor"),
    QT_TRANSLATE_NOOP("AssistantPanel", "Resalta las ideas principales"),
    QT_TRANSLATE_NOOP("AssistantPanel", "Explícame esta página"),
)


ERRORS = {
    "auth": QT_TRANSLATE_NOOP("AssistantPanel", "El servicio no acepta la clave. Revísala en los ajustes del asistente."),
    "model": QT_TRANSLATE_NOOP(
        "AssistantPanel", "El servicio no conoce ese modelo o esa dirección. Revísalos en los ajustes del asistente."),
    "limit": QT_TRANSLATE_NOOP(
        "AssistantPanel", "Has llegado al límite de uso del servicio. Espera un poco y vuelve a intentarlo."),
    "busy": QT_TRANSLATE_NOOP("AssistantPanel", "El servicio no responde ahora mismo. Vuelve a intentarlo en un momento."),
    "network": QT_TRANSLATE_NOOP(
        "AssistantPanel", "No se ha podido conectar con el servicio. Comprueba la conexión y la dirección."),
    "setup": QT_TRANSLATE_NOOP("AssistantPanel", "Falta configurar el asistente."),
    "request": QT_TRANSLATE_NOOP("AssistantPanel", "El servicio ha rechazado la petición."),
}


def error_text(error: AssistantError) -> str:
    """Mensaje claro para el usuario de por qué el asistente no ha respondido."""
    text = QCoreApplication.translate("AssistantPanel", ERRORS.get(error.reason, ERRORS["request"]))
    if error.reason in ("request", "model", "setup") and error.detail:
        text += "\n" + error.detail[:400]  # lo que dice el propio servicio, que suele explicar qué falta
    return text


class StepSignals(QObject):
    text = Signal(int, str)
    finished = Signal(int, object)
    failed = Signal(int, object)


class StepWorker(QRunnable):
    """Un paso del modelo (una petición al servicio) fuera del hilo de la interfaz."""

    def __init__(self, assistant, generation: int, cancel: threading.Event):
        super().__init__()
        self.assistant, self.generation, self.cancel = assistant, generation, cancel
        self.signals = StepSignals()

    def run(self) -> None:
        try:
            reply = self.assistant.step(lambda piece: self.signals.text.emit(self.generation, piece), self.cancel.is_set)
        except AssistantError as error:
            self.signals.failed.emit(self.generation, error)
        except Exception as error:  # nunca debe caerse el hilo sin avisar al panel
            self.signals.failed.emit(self.generation, AssistantError("request", str(error)))
        else:
            self.signals.finished.emit(self.generation, reply)


class MessageInput(QPlainTextEdit):
    """Intro envía; Mayús+Intro, salto de línea. Crece con el texto hasta unas pocas líneas."""

    submitted = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTabChangesFocus(True)
        self.document().contentsChanged.connect(self._fit)
        self._fit()

    def _fit(self) -> None:
        lines = max(1, int(self.document().size().height()))
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded if lines > 6
                                        else Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFixedHeight(min(lines, 6) * self.fontMetrics().lineSpacing() + 20)

    def event(self, event) -> bool:
        # Esc es de este campo, no del atajo de la pestaña.
        if event.type() == QEvent.Type.ShortcutOverride and event.key() == Qt.Key.Key_Escape:
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (
                event.modifiers() & (Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.ControlModifier)):
            self.submitted.emit()
            return
        super().keyPressEvent(event)


class SetupView(QWidget):
    """Elegir el servicio del asistente y su clave."""

    saved = Signal()
    cancelled = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(label(self.tr("Conecta tu asistente"), "cardtitle"))
        layout.addWidget(label(self.tr(
            "Pídele lo que necesites y lo hará sobre el documento: resumir, resaltar, corregir un examen, "
            "ordenar páginas... Usa tu propia cuenta del servicio que prefieras."), "muted", wrap=True))
        self.provider = SegmentedControl([("claude", "Claude"), ("compatible", self.tr("Otro servicio"))], self)
        self.provider.changed.connect(self._provider_changed)
        layout.addWidget(self.provider)

        self.claude_box = QWidget(self)
        claude = QVBoxLayout(self.claude_box)
        claude.setContentsMargins(0, 0, 0, 0)
        claude.setSpacing(6)
        claude.addWidget(label(self.tr("Clave de la API de Anthropic"), "caption"))
        self.claude_key = QLineEdit(self.claude_box)
        self.claude_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.claude_key.setPlaceholderText("sk-ant-...")
        claude.addWidget(self.claude_key)
        claude.addWidget(label(self.tr("Si la dejas vacía se usa la del sistema (ANTHROPIC_API_KEY)."), "caption",
                               wrap=True))
        claude.addWidget(label(self.tr("Modelo"), "caption"))
        self.claude_model = QComboBox(self.claude_box)
        self.claude_model.setEditable(True)
        self.claude_model.addItems(MODELS)
        claude.addWidget(self.claude_model)
        claude.addWidget(label(self.tr("Cuánto se lo piensa"), "caption"))
        self.effort = QComboBox(self.claude_box)
        for key, text in (("low", self.tr("Rápido")), ("medium", self.tr("Equilibrado")), ("high", self.tr("Minucioso"))):
            self.effort.addItem(text, key)
        claude.addWidget(self.effort)
        layout.addWidget(self.claude_box)

        self.other_box = QWidget(self)
        other = QVBoxLayout(self.other_box)
        other.setContentsMargins(0, 0, 0, 0)
        other.setSpacing(6)
        other.addWidget(label(self.tr("Dirección del servicio (API compatible con OpenAI)"), "caption", wrap=True))
        self.url = QLineEdit(self.other_box)
        self.url.setPlaceholderText(DEFAULT_URL)
        other.addWidget(self.url)
        local = Button(self.tr("Usar un modelo local (Ollama)"), "ghost", "", self.other_box)
        local.clicked.connect(lambda: self.url.setText(LOCAL_URL))
        other.addWidget(local, 0, Qt.AlignmentFlag.AlignLeft)
        other.addWidget(label(self.tr("Clave (si el servicio la pide)"), "caption"))
        self.other_key = QLineEdit(self.other_box)
        self.other_key.setEchoMode(QLineEdit.EchoMode.Password)
        other.addWidget(self.other_key)
        other.addWidget(label(self.tr("Modelo"), "caption"))
        self.other_model = QLineEdit(self.other_box)
        self.other_model.setPlaceholderText("gpt-5, llama3.2-vision, qwen2.5vl...")
        other.addWidget(self.other_model)
        layout.addWidget(self.other_box)

        self.error = label("", "error", wrap=True)
        self.error.hide()
        layout.addWidget(self.error)
        layout.addWidget(label(self.tr(
            "Al usarlo, el texto y las imágenes de las páginas que el asistente necesite se envían a ese "
            "servicio. Con un modelo local, nada sale de tu equipo. La clave se guarda solo en este ordenador."),
            "caption", wrap=True))
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_button = Button(self.tr("Cancelar"), "ghost", "", self)
        self.cancel_button.clicked.connect(self.cancelled)
        buttons.addWidget(self.cancel_button)
        self.save_button = Button(self.tr("Guardar"), "primary", "", self)
        self.save_button.clicked.connect(self._save)
        buttons.addWidget(self.save_button)
        layout.addLayout(buttons)
        layout.addStretch(1)
        self.load()

    def load(self) -> None:
        """Enseña lo guardado (al abrir los ajustes)."""
        prefs = settings()
        self.provider.set_value(prefs.assistant_provider or "claude")
        self.claude_key.setText(prefs.assistant_key("claude"))
        self.claude_model.setCurrentText(prefs.assistant_model("claude") or DEFAULT_MODEL)
        self.effort.setCurrentIndex(max(0, self.effort.findData(prefs.assistant_effort)))
        self.url.setText(prefs.assistant_url)
        self.other_key.setText(prefs.assistant_key("compatible"))
        self.other_model.setText(prefs.assistant_model("compatible"))
        self.cancel_button.setVisible(bool(prefs.assistant_provider))
        self.error.hide()
        self._provider_changed(self.provider.value())

    def _provider_changed(self, key: str) -> None:
        self.claude_box.setVisible(key == "claude")
        self.other_box.setVisible(key == "compatible")

    def _save(self) -> None:
        prefs = settings()
        provider = self.provider.value()
        if provider == "compatible":
            url, model = self.url.text().strip() or DEFAULT_URL, self.other_model.text().strip()
            problem = ""
            if not url.lower().startswith(("http://", "https://")):
                problem = self.tr("La dirección debe empezar por http:// o https://")
            elif unencrypted_remote(url):
                problem = self.tr("Con http:// la clave y el documento viajarían sin cifrar por internet. "
                                  "Usa https:// (http:// solo vale para tu equipo o tu red local).")
            elif not model:
                problem = self.tr("Escribe el nombre del modelo.")
            if problem:
                self.error.setText(problem)
                self.error.show()
                return
            prefs.assistant_url = url
            prefs.set_assistant_model("compatible", model)
            prefs.set_assistant_key("compatible", self.other_key.text())
        else:
            prefs.set_assistant_key("claude", self.claude_key.text())
            prefs.set_assistant_model("claude", self.claude_model.currentText().strip() or DEFAULT_MODEL)
            prefs.assistant_effort = self.effort.currentData()
        prefs.assistant_provider = provider
        self.error.hide()
        self.saved.emit()


class AssistantPanel(QWidget):
    pageTouched = Signal(int)
    """Página (base 0) en la que el asistente acaba de escribir o dibujar: el visor la enseña."""
    aboutToChange = Signal()
    """El asistente va a cambiar el documento: lo que se esté escribiendo sobre la página debe darse por bueno."""

    def __init__(self, document: PdfDocument, context, parent=None):
        """`context()` devuelve (página que se ve, texto seleccionado) para acompañar cada mensaje."""
        super().__init__(parent)
        self.document = document
        self._context = context
        self._assistant = None
        self._factory = core_assistant.create
        self._busy = False
        self._generation = 0
        self._steps = 0
        self._cancel = threading.Event()
        self._segment: QLabel | None = None
        self._actions: QLabel | None = None
        self._action_lines: list[list] = []
        self._turn = 0
        self._turn_steps: list[int] = []
        """Posiciones del historial que son de esta petición: lo único que «Deshacer lo que ha hecho» quita."""
        self._undo_row: QWidget | None = None
        self._undo_steps: list[int] = []
        self._editing_setup = False
        self._tokens = 0
        """Lo gastado en esta conversación (entrada más salida de cada paso): la cuenta es del usuario."""
        self._made_with: tuple | None = None
        """Los ajustes con los que se creó el asistente: si cambian, la conversación empieza de nuevo."""

        self._stack = QStackedLayout(self)
        self._stack.setContentsMargins(0, 0, 0, 0)
        self.setup = SetupView(self)
        self.setup.saved.connect(self._setup_closed)
        self.setup.cancelled.connect(self._setup_closed)
        self._stack.addWidget(self.setup)

        self.chat = QWidget(self)
        chat = QVBoxLayout(self.chat)
        chat.setContentsMargins(0, 0, 0, 0)
        chat.setSpacing(8)
        top = QHBoxLayout()
        top.setContentsMargins(2, 0, 0, 0)
        top.setSpacing(2)
        self.model_label = label("", "caption")
        top.addWidget(self.model_label, 1)
        self.new_button = IconButton("plus", self.tr("Nueva conversación"), self.chat, size=26, icon_size=14)
        self.new_button.clicked.connect(self.new_conversation)
        top.addWidget(self.new_button)
        self.settings_button = IconButton("settings-2", self.tr("Ajustes del asistente"), self.chat, size=26, icon_size=14)
        self.settings_button.clicked.connect(self.show_setup)
        top.addWidget(self.settings_button)
        chat.addLayout(top)

        self.scroll = QScrollArea(self.chat)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.column = QWidget(self.scroll)
        self.messages = QVBoxLayout(self.column)
        self.messages.setContentsMargins(0, 0, 6, 0)
        self.messages.setSpacing(8)
        self.empty = QWidget(self.column)
        empty = QVBoxLayout(self.empty)
        empty.setContentsMargins(0, 8, 0, 0)
        empty.setSpacing(6)
        empty.addWidget(label(self.tr("¿Qué hago con este documento?"), "cardtitle"))
        empty.addWidget(label(self.tr("Puedo leerlo, escribir y dibujar encima, y ordenar sus páginas. "
                                      "Todo lo que cambie se puede deshacer."), "muted", wrap=True))
        self.suggestions: list[Button] = []
        for text in SUGGESTIONS:
            button = Button(self.tr(text), "", "", self.empty)
            button.setProperty("align", "left")
            button.clicked.connect(lambda _=False, t=text: self.send(self.tr(t)))
            self.suggestions.append(button)
            empty.addWidget(button)
        self.messages.addWidget(self.empty)
        self.messages.addStretch(1)
        self.scroll.setWidget(self.column)
        chat.addWidget(self.scroll, 1)

        self.status = label("", "caption")
        self.status.hide()
        chat.addWidget(self.status)
        row = QHBoxLayout()
        row.setSpacing(6)
        self.input = MessageInput(self.chat)
        self.input.setPlaceholderText(self.tr("Pídele algo al asistente..."))
        self.input.submitted.connect(self._submit)
        row.addWidget(self.input, 1)
        self.send_button = IconButton("arrow-up", self.tr("Enviar (Intro)"), self.chat, size=32, icon_size=16)
        self.send_button.clicked.connect(self._send_or_stop)
        row.addWidget(self.send_button, 0, Qt.AlignmentFlag.AlignBottom)
        chat.addLayout(row)
        self._stack.addWidget(self.chat)

        self._dots = QTimer(self)
        self._dots.setInterval(450)
        self._dots.timeout.connect(self._tick)
        self._tick_count = 0
        self._refresh_mode()

    # ---------- ajustes ----------
    def configured(self) -> bool:
        return bool(settings().assistant_provider)

    def _refresh_mode(self) -> None:
        provider = settings().assistant_provider
        self._show_model()
        self._stack.setCurrentWidget(self.chat if provider else self.setup)

    def _show_model(self) -> None:
        """El modelo en uso y, cuando ya se ha gastado algo, cuántos tokens lleva la conversación."""
        prefs = settings()
        provider = prefs.assistant_provider
        text = prefs.assistant_model(provider) or (DEFAULT_MODEL if provider == "claude" else "")
        if self._tokens:
            text += "  ·  " + self.tr("{0} tokens").format(f"{self._tokens:,}".replace(",", "\u202f"))
        self.model_label.setText(text)

    def show_setup(self) -> None:
        if self._busy:
            return
        self.setup.load()
        self._editing_setup = True
        self._stack.setCurrentWidget(self.setup)

    def _setup_closed(self) -> None:
        self._editing_setup = False
        self._refresh_mode()
        self.focus_input()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        # Los ajustes son de la aplicación: pueden haberse cambiado desde otra pestaña.
        if not self._busy and not self._editing_setup:
            self._refresh_mode()

    @staticmethod
    def _signature() -> tuple:
        prefs = settings()
        provider = prefs.assistant_provider
        return (provider, prefs.assistant_model(provider), prefs.assistant_url, prefs.assistant_effort,
                prefs.assistant_key(provider))

    def focus_input(self) -> None:
        if self._stack.currentWidget() is self.chat:
            self.input.setFocus()

    # ---------- conversación ----------
    def _clear_messages(self) -> None:
        while self.messages.count() > 2:  # quedan el estado vacío y el muelle
            item = self.messages.takeAt(1)
            if item.widget() is not None:
                item.widget().deleteLater()
        self.empty.show()
        self._segment = self._actions = self._undo_row = None
        self._undo_steps = []

    def new_conversation(self) -> None:
        if self._busy:
            return
        if self._assistant is not None:
            self._assistant.reset()
        self._clear_messages()
        self._tokens = 0
        self._show_model()
        self.focus_input()

    def _add(self, widget: QWidget) -> None:
        self.empty.hide()
        self.messages.insertWidget(self.messages.count() - 1, widget)
        QTimer.singleShot(0, self._scroll_down)

    def _scroll_down(self) -> None:
        bar = self.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _text_label(self, text: str, role: str = "") -> QLabel:
        widget = QLabel(text, self.column)
        widget.setWordWrap(True)
        widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        if role:
            widget.setProperty("role", role)
        return widget

    def _add_user(self, text: str) -> None:
        bubble = QFrame(self.column)
        bubble.setProperty("role", "panel")
        inner = QVBoxLayout(bubble)
        inner.setContentsMargins(10, 8, 10, 8)
        message = self._text_label(text)
        message.setTextFormat(Qt.TextFormat.PlainText)
        inner.addWidget(message)
        self._add(bubble)

    def _note(self, text: str, role: str = "caption") -> None:
        message = self._text_label(text, role)
        message.setTextFormat(Qt.TextFormat.PlainText)
        self._add(message)

    def _submit(self) -> None:
        text = self.input.toPlainText().strip()
        if text and not self._busy:
            self.input.clear()
            self.send(text)

    def _send_or_stop(self) -> None:
        if self._busy:
            self.stop()
        else:
            self._submit()

    def send(self, text: str) -> None:
        """Manda una petición al asistente (con la página que se ve y lo seleccionado como contexto)."""
        text = text.strip()
        if not text or self._busy:
            return
        if not self.configured():
            self.show_setup()
            return
        if self._assistant is None or self._made_with != self._signature():
            prefs = settings()
            provider = prefs.assistant_provider
            if self._assistant is not None:
                self._clear_messages()  # otro servicio u otro modelo: no hereda la conversación del anterior
            self._assistant = None
            self._tokens = 0
            try:
                self._assistant = self._factory(provider, api_key=prefs.assistant_key(provider),
                                                model=prefs.assistant_model(provider), base_url=prefs.assistant_url,
                                                effort=prefs.assistant_effort)
            except AssistantError as error:
                self._add_user(text)
                self._note(error_text(error), "error")
                return
            self._made_with = self._signature()
        self._add_user(text)
        page, selected = self._context()
        context = f"[The user is viewing page {page + 1} of {self.document.page_count}."
        if selected:
            context += f" Text they have selected: {selected[:MAX_SELECTION]!r}"
        self._assistant.add_user(f"{text}\n\n{context}]")
        self._steps = 0
        self._turn += 1
        self._turn_steps = []
        self._undo_row = None
        self._set_busy(True)
        self._start_step()

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.send_button.set_icon_name("square" if busy else "arrow-up")
        self.send_button.setToolTip(self.tr("Detener") if busy else self.tr("Enviar (Intro)"))
        self.new_button.setEnabled(not busy)
        self.settings_button.setEnabled(not busy)
        self.status.setVisible(busy)
        if busy:
            self._tick_count = 0
            self._tick()
            self._dots.start()
        else:
            self._dots.stop()

    def _tick(self) -> None:
        self._tick_count += 1
        self.status.setText(self.tr("Trabajando") + "." * (1 + self._tick_count % 3))

    def _start_step(self) -> None:
        self._generation += 1
        self._steps += 1
        self._segment = None
        self._cancel = threading.Event()
        worker = StepWorker(self._assistant, self._generation, self._cancel)
        worker.signals.text.connect(self._on_text)
        worker.signals.finished.connect(self._on_reply)
        worker.signals.failed.connect(self._on_failed)
        self._worker_signals = worker.signals  # que viva mientras dure el paso
        QThreadPool.globalInstance().start(worker)

    def stop(self) -> None:
        """Deja de trabajar: lo ya hecho se queda (y se puede deshacer)."""
        if self._busy:
            self._cancel.set()
            self.status.setText(self.tr("Deteniendo..."))

    def _on_text(self, generation: int, piece: str) -> None:
        if generation != self._generation or not piece:
            return
        if self._segment is None:
            self._segment = self._text_label("")
            self._segment.setTextFormat(Qt.TextFormat.MarkdownText)
            self._segment.setProperty("raw", "")
            self._add(self._segment)
        raw = (self._segment.property("raw") or "") + piece
        self._segment.setProperty("raw", raw)
        self._segment.setText(raw)
        QTimer.singleShot(0, self._scroll_down)

    def _on_failed(self, generation: int, error: AssistantError) -> None:
        if generation != self._generation:
            return
        if error.reason == "cancelled":
            self._note(self.tr("Detenido."))
        else:
            self._note(error_text(error), "error")
        self._finish_turn()

    def _on_reply(self, generation: int, reply: Reply) -> None:
        if generation != self._generation:
            return
        self._tokens += reply.input_tokens + reply.output_tokens
        self._show_model()
        if reply.text and self._segment is None:
            self._on_text(generation, reply.text)  # servicios sin streaming: el texto llega al final
        if reply.stop == "tools":
            outcomes = [self._run(call) if index < MAX_CALLS else ToolOutcome(
                call, f"too many tool calls in one step (the limit is {MAX_CALLS}); continue in the next step",
                is_error=True) for index, call in enumerate(reply.calls)]
            self._assistant.add_results(outcomes)
            if self._cancel.is_set():
                self._note(self.tr("Detenido."))
            elif self._steps >= MAX_STEPS:
                self._note(self.tr("El asistente ha dado demasiados pasos seguidos y se ha detenido. "
                                   "Pídele que continúe si hace falta."))
            else:
                self._start_step()
                return
        elif reply.stop == "refused":
            self._note(self.tr("El servicio no ha querido responder a esta petición.")
                       + ("\n" + reply.detail if reply.detail else ""), "error")
        elif reply.stop == "truncated":
            self._note(self.tr("La respuesta se ha cortado por ser demasiado larga. Pídele que continúe."))
        self._finish_turn()

    def _finish_turn(self) -> None:
        self._set_busy(False)
        self._actions = None
        if self._turn_steps:
            self._undo_steps = list(self._turn_steps)
            row = QWidget(self.column)
            layout = QHBoxLayout(row)
            layout.setContentsMargins(0, 0, 0, 0)
            undo = Button(self.tr("Deshacer lo que ha hecho"), "ghost", "undo-2", row)
            undo.clicked.connect(self.undo_turn)
            layout.addWidget(undo)
            layout.addStretch(1)
            self._undo_row = row
            self._add(row)
        self.focus_input()

    def undo_turn(self) -> None:
        """Deshace lo que hizo el asistente en la última petición, y solo eso: si el usuario ha cambiado algo
        entre medias o después, se para ahí (lo suyo no se toca) y se le dice."""
        if not self._undo_steps or self._busy:
            return
        steps = self._undo_steps
        self._undo_steps = []
        while steps and self.document.can_undo() and self.document.history.position == steps[-1]:
            self.document.undo()
            steps.pop()
        if self._undo_row is not None:
            self._undo_row.hide()
            self._undo_row = None
        if steps:
            self._note(self.tr("No se ha deshecho todo: has hecho otros cambios después. Sigue con Ctrl+Z."))

    # ---------- herramientas ----------
    def _log_action(self, name: str, page: int | None) -> None:
        text = self.tr(ACTIONS.get(name, name))
        if "{0}" in text:
            text = text.format(self.document.page_label(page) if page is not None else "?")
        last = self.messages.itemAt(self.messages.count() - 2)
        if self._actions is None or last is None or last.widget() is not self._actions:
            # Las acciones van bajo el texto que las anuncia; si después ha escrito algo más, lista nueva.
            self._actions = self._text_label("", "caption")
            self._actions.setTextFormat(Qt.TextFormat.PlainText)
            self._action_lines = []
            self._add(self._actions)
        if self._action_lines and self._action_lines[-1][0] == text:
            self._action_lines[-1][1] += 1
        else:
            self._action_lines.append([text, 1])
        shown = self._action_lines[-8:]
        lines = [f"{line} ×{count}" if count > 1 else line for line, count in shown]
        if len(self._action_lines) > len(shown):
            lines.insert(0, "…")
        self._actions.setText("\n".join(lines))
        QTimer.singleShot(0, self._scroll_down)

    def _run(self, call: ToolCall) -> ToolOutcome:
        """Ejecuta lo que pide el modelo sobre el documento; lo que cambia, como un paso que se puede deshacer."""
        if self._cancel.is_set():
            return ToolOutcome(call, "The user stopped the assistant before this ran.", is_error=True)
        tool = tools.BY_NAME.get(call.name)
        try:
            if tool is None or not tool.changes:
                result = tools.run_tool(self.document.doc, call.name, call.arguments)
            else:
                touched: set[int] = set()

                def operation(doc):
                    try:
                        done = tools.run_tool(doc, call.name, call.arguments)
                    except ToolError as error:
                        if error.touched:
                            raise  # falló a mitad: `edit` devuelve el documento a como estaba
                        raise NoChange(str(error)) from error  # lo rechazó antes de tocar nada
                    touched.update(done.pages or ())
                    return done

                self.aboutToChange.emit()
                # Todo lo de una petición es un solo paso de deshacer (el historial guarda unos pocos), salvo
                # que el usuario cambie algo entre medias: entonces lo siguiente del asistente es otro paso.
                result = self.document.edit(self.tr("Asistente"), operation, pages=None if tool.whole else touched,
                                            rewrite=tool.rewrite, merge=("assistant", id(self), self._turn),
                                            lasting=True)
                if not self.document.last_merged:
                    self._turn_steps.append(self.document.history.position)
        except (ToolError, NoChange) as error:
            return ToolOutcome(call, str(error), is_error=True)
        except Exception as error:  # un fallo inesperado no debe dejar la conversación a medias
            return ToolOutcome(call, f"could not do it: {error}", is_error=True)
        try:
            self._log_action(call.name, result.page)
            if tool is not None and tool.changes and result.page is not None:
                self.pageTouched.emit(result.page)
        except Exception:  # contarlo en el chat nunca debe dejar la conversación a medias
            pass
        return ToolOutcome(call, result.text, image=result.image)

    def shutdown(self) -> None:
        """Al cerrar la pestaña: que lo que quede en marcha no toque nada."""
        self._generation += 1
        self._cancel.set()
