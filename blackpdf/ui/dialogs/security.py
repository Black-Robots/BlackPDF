"""Proteger con contraseña y desbloquear."""

from __future__ import annotations

from PySide6.QtCore import QT_TRANSLATE_NOOP, QTimer
from PySide6.QtWidgets import QCheckBox, QGridLayout, QHBoxLayout, QLineEdit, QProgressBar, QWidget

from ...core.errors import BlackPdfError
from ...core.security import MAX_PASSWORD_LENGTH, Permissions, is_encrypted
from ..widgets import IconButton, label
from .base import ValidationError
from .organize import _SingleSourceDialog


def password_strength(password: str) -> int:
    """0-4: muy débil ... muy fuerte."""
    if not password:
        return 0
    score = 0
    if len(password) >= 8:
        score += 1
    if len(password) >= 12:
        score += 1
    classes = sum((
        any(c.islower() for c in password),
        any(c.isupper() for c in password),
        any(c.isdigit() for c in password),
        any(not c.isalnum() for c in password),
    ))
    if classes >= 2:
        score += 1
    if classes >= 3 and len(password) >= 10:
        score += 1
    return min(score, 4)


class PasswordField(QWidget):
    def __init__(self, placeholder: str, parent=None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.edit = QLineEdit(self)
        self.edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit.setPlaceholderText(placeholder)
        layout.addWidget(self.edit, 1)
        self.reveal = IconButton("eye", self.tr("Mostrar"), self, checkable=True)
        self.reveal.toggled.connect(self._toggle)
        layout.addWidget(self.reveal)

    def _toggle(self, on: bool) -> None:
        self.edit.setEchoMode(QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password)
        self.reveal.set_icon_name("eye-off" if on else "eye")

    def text(self) -> str:
        return self.edit.text()


class ProtectDialog(_SingleSourceDialog):
    icon_name = "lock"
    output_suffix = QT_TRANSLATE_NOOP("OutputSuffix", "protegido")

    def title(self):
        return self.tr("Proteger PDF")

    def description(self):
        return self.tr("Cifra el documento con AES de 256 bits: solo podrá abrirlo quien conozca la contraseña.")

    def action_text(self):
        return self.tr("Proteger")

    def build(self):
        self.add_source()
        self.password = PasswordField(self.tr("Contraseña"))
        self.confirm = PasswordField(self.tr("Repite la contraseña"))
        self.add_row(self.field_block(self.tr("Contraseña de apertura"), self.password),
                     self.field_block(self.tr("Confirmación"), self.confirm))
        strength_row = QWidget()
        strength_layout = QHBoxLayout(strength_row)
        strength_layout.setContentsMargins(0, 0, 0, 0)
        self.meter = QProgressBar()
        self.meter.setRange(0, 4)
        self.meter.setValue(0)
        self.meter.setTextVisible(False)
        self.meter.setFixedWidth(160)
        self.strength = label("", "caption")
        strength_layout.addWidget(self.meter)
        strength_layout.addWidget(self.strength, 1)
        self.form.addWidget(strength_row)
        self.meter.setVisible(False)

        self.restrict = QCheckBox(self.tr("Restringir lo que se puede hacer con el documento"))
        self.form.addWidget(self.restrict)
        self.permissions_box = QWidget()
        grid = QGridLayout(self.permissions_box)
        grid.setContentsMargins(24, 0, 0, 0)
        grid.setVerticalSpacing(8)
        self.allow = {}
        for index, (key, text) in enumerate((
            ("print", self.tr("Permitir imprimir")),
            ("copy", self.tr("Permitir copiar texto e imágenes")),
            ("modify", self.tr("Permitir modificar")),
            ("annotate", self.tr("Permitir anotar")),
            ("forms", self.tr("Permitir rellenar formularios")),
            ("assemble", self.tr("Permitir reorganizar páginas")),
        )):
            box = QCheckBox(text)
            box.setChecked(key in ("print", "forms"))
            self.allow[key] = box
            grid.addWidget(box, index // 2, index % 2)
        self.owner = PasswordField(self.tr("Contraseña de propietario (opcional)"))
        grid.addWidget(self.owner, 3, 0, 1, 2)
        grid.addWidget(label(self.tr(
            "Con la contraseña de propietario se pueden quitar las restricciones más adelante. "
            "Si la dejas vacía se genera una aleatoria."), "caption", wrap=True), 4, 0, 1, 2)
        self.same_owner = label(self.tr(
            "Es la misma que la de apertura: quien pueda abrir el documento podrá quitar las restricciones. "
            "Usa otra o déjala vacía."), "error", wrap=True)
        self.same_owner.setVisible(False)
        grid.addWidget(self.same_owner, 5, 0, 1, 2)
        self.permissions_box.setVisible(False)
        self.form.addWidget(self.permissions_box)
        self.restrict.toggled.connect(self.permissions_box.setVisible)
        self.add_output()
        for field in (self.password, self.confirm, self.owner):
            field.edit.setMaxLength(MAX_PASSWORD_LENGTH)
        self.password.edit.textChanged.connect(self._password_changed)
        self.confirm.edit.textChanged.connect(lambda _: self.refresh())
        self.owner.edit.textChanged.connect(lambda _: self.refresh())
        self.restrict.toggled.connect(lambda _: self.refresh())
        # Al desplegar las restricciones el diálogo crece, en vez de esconderlas tras una barra de desplazamiento.
        self.restrict.toggled.connect(lambda _: QTimer.singleShot(0, self._fit_to_content))
        self.finish_build()

    def _password_changed(self, text: str) -> None:
        score = password_strength(text)
        self.meter.setValue(score)
        names = [self.tr("Muy débil"), self.tr("Débil"), self.tr("Aceptable"), self.tr("Fuerte"), self.tr("Muy fuerte")]
        self.strength.setText(names[score] if text else "")
        self.meter.setVisible(bool(text))
        self.refresh()

    def refresh(self):
        if hasattr(self, "same_owner"):
            # Con las dos iguales, las restricciones no sirven de nada.
            same = self.restrict.isChecked() and bool(self.owner.text()) and self.owner.text() == self.password.text()
            if same != self.same_owner.isVisibleTo(self):
                self.same_owner.setVisible(same)
                QTimer.singleShot(0, self._fit_to_content)
        super().refresh()

    def is_ready(self):
        return self.source.is_ready() and bool(self.password.text()) and self.password.text() == self.confirm.text()

    def job(self):
        source = self.require_source()
        if not self.password.text():
            raise ValidationError(self.tr("Escribe una contraseña."))
        if self.password.text() != self.confirm.text():
            raise ValidationError(self.tr("Las contraseñas no coinciden."))
        output = self.require_output(self.output, [self.source.original_path()])
        permissions = Permissions()
        owner = ""
        if self.restrict.isChecked():
            permissions = Permissions(**{key: box.isChecked() for key, box in self.allow.items()})
            owner = self.owner.text()
        return "blackpdf.core.security:protect_pdf", (source, output, self.password.text(), owner, permissions), \
            self.common_kwargs()


class UnlockDialog(_SingleSourceDialog):
    icon_name = "lock-open"
    output_suffix = QT_TRANSLATE_NOOP("OutputSuffix", "desbloqueado")

    def title(self):
        return self.tr("Desbloquear PDF")

    def description(self):
        return self.tr(
            "Guarda una copia sin contraseña ni restricciones. Necesitas conocer la contraseña si el PDF la pide para abrirse."
        )

    def action_text(self):
        return self.tr("Desbloquear")

    def build(self):
        self.add_source()
        self.form.addWidget(label(self.tr(
            "Usa esta herramienta solo con documentos que te pertenezcan o que tengas permiso para modificar."),
            "caption", wrap=True))
        self.add_output()
        self.finish_build()

    def _protected(self) -> bool:
        if self.source.context is not None:
            return self.source.context.encrypted
        try:
            return is_encrypted(self.source.path)
        except BlackPdfError:
            return True  # que lo diga el error al desbloquear

    def on_source_changed(self):
        self._unprotected = self.source.is_ready() and not self._protected()
        self.set_status(self.tr("Este PDF no tiene contraseña ni restricciones: no hace falta desbloquearlo.")
                        if self._unprotected else "")

    def is_ready(self):
        return self.source.is_ready() and not getattr(self, "_unprotected", False)

    def job(self):
        source = self.require_source()
        output = self.require_output(self.output, [self.source.original_path()])
        return "blackpdf.core.security:unlock_pdf", (source, output, self.source.source_password() or ""), {}



class CleanDialog(_SingleSourceDialog):
    """Limpiar datos ocultos antes de compartir el documento."""

    icon_name = "eye-off"
    output_suffix = QT_TRANSLATE_NOOP("OutputSuffix", "limpio")

    def title(self):
        return self.tr("Limpiar datos ocultos")

    def description(self):
        return self.tr("Quita lo que no se ve pero viaja dentro del PDF antes de enviarlo: autor, programa, "
                       "fechas, JavaScript, adjuntos... El original no se toca.")

    def action_text(self):
        return self.tr("Limpiar")

    def build(self):
        self.add_source()
        self.options: dict[str, QCheckBox] = {}
        hidden = QWidget()
        grid = QGridLayout(hidden)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setVerticalSpacing(8)
        for index, (key, text) in enumerate((
            ("metadata", self.tr("Metadatos: autor, programa, fechas y XMP")),
            ("javascript", self.tr("JavaScript y acciones automáticas")),
            ("attachments", self.tr("Archivos adjuntos")),
            ("thumbnails", self.tr("Miniaturas guardadas en el PDF")),
        )):
            box = QCheckBox(text)
            box.setChecked(True)
            self.options[key] = box
            grid.addWidget(box, index // 2, index % 2)
        self.add_field(self.tr("Datos ocultos"), hidden)
        visible = QWidget()
        grid = QGridLayout(visible)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setVerticalSpacing(8)
        for index, (key, text) in enumerate((
            ("comments", self.tr("Comentarios y anotaciones")),
            ("links", self.tr("Enlaces")),
            ("forms", self.tr("Valores de los formularios")),
            ("hidden_text", self.tr("Texto invisible (también el del OCR)")),
        )):
            box = QCheckBox(text)
            self.options[key] = box
            grid.addWidget(box, index // 2, index % 2)
        self.add_field(self.tr("También cambian lo que se ve"), visible,
                       self.tr("Quitar el texto invisible hace que un escaneo con OCR deje de poder buscarse."))
        self.add_output()
        self.finish_build()

    def job(self):
        source = self.require_source()
        output = self.require_output(self.output, [self.source.original_path()])
        options = {key: box.isChecked() for key, box in self.options.items()}
        return "blackpdf.core.sanitize:clean_pdf", (source, output, options), self.common_kwargs()

    def describe_result(self, result):
        before, after = result.before, result.after
        removed = []
        if before.metadata and not after.metadata or before.xmp and not after.xmp:
            removed.append(self.tr("metadatos"))
        if before.javascript and not after.javascript:
            removed.append(self.tr("JavaScript"))
        for count_before, count_after, one, many in (
            (before.attachments, after.attachments, self.tr("1 adjunto"), self.tr("{0} adjuntos")),
            (before.thumbnails, after.thumbnails, self.tr("1 miniatura"), self.tr("{0} miniaturas")),
            (before.comments, after.comments, self.tr("1 comentario"), self.tr("{0} comentarios")),
            (before.links, after.links, self.tr("1 enlace"), self.tr("{0} enlaces")),
        ):
            gone = count_before - count_after
            if gone > 0:
                removed.append(one if gone == 1 else many.format(gone))
        detail = (self.tr("Se ha quitado: {0}.").format(", ".join(removed)) if removed
                  else self.tr("No había datos ocultos de los elegidos."))
        detail += " " + self.tr("Se ha guardado «{0}».").format(result.path.name)
        return self.tr("Documento limpio"), detail, [result.path]
