"""Documento abierto en el editor: PDF en memoria, historial y estado."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from pathlib import Path

import pymupdf
from PySide6.QtCore import QObject, QSizeF, Signal

from ..core import document as core_document
from ..core import layers as core_layers
from ..core import page_labels as core_page_labels
from ..core.errors import BlackPdfError, IncrementalSaveError, NotPdfError
from ..core.history import History


MERGE_SECONDS = 2.5
"""Pasos con la misma clave que se juntan en uno para deshacer, si van seguidos (como mucho a esta distancia)."""


class NoChange(Exception):
    """La operación de `PdfDocument.edit` la lanza cuando ve que no puede hacerse antes de tocar el documento:
    `edit` la deja pasar sin apuntar un paso de deshacer ni restaurar nada."""


class PdfDocument(QObject):
    """Envoltorio Qt de un `pymupdf.Document` editable.

    Toda modificación pasa por `edit()`, que guarda una instantánea previa
    para deshacer (máximo 30) y emite `changed` con las páginas afectadas
    (None = cambió la estructura: páginas añadidas, borradas o movidas).
    """

    changed = Signal(object)
    aboutToReplace = Signal()
    modifiedChanged = Signal(bool)
    historyChanged = Signal()
    pathChanged = Signal(str)
    layersChanged = Signal()
    """Se ha encendido o apagado una capa: cambia lo que se ve, no el archivo."""

    def __init__(self, doc: pymupdf.Document, path: str | None = None, password: str | None = None,
                 encrypted: bool = False, parent: QObject | None = None):
        super().__init__(parent)
        self._doc = doc
        self._path = str(path) if path else ""
        self._password = password
        self._encrypted = encrypted
        self._permissions = doc.permissions if encrypted else -1
        self._history = History()
        self._modified = False
        self._clean_position: int | None = 0
        """Posición del historial que coincide con el archivo (None: ninguna, hay que guardarlo)."""
        self._merge_key: object = None
        self._merge_position = -1
        self._merge_time = 0.0
        """Clave y posición del último paso, para juntar con él el siguiente si lleva la misma clave."""
        self.repaired = False
        """MuPDF tuvo que reconstruir el archivo al abrirlo (estaba dañado): puede que falten partes."""
        self._sizes: list[QSizeF] = []
        self._labels: list[str] | None | bool = False
        self._untitled_name = ""
        self._source_suffix = ".pdf"
        self._source_path = ""  # la imagen, EPUB... de la que se convirtió (sin ruta propia hasta guardarlo)
        self._base: bytes | None = None
        """Contenido del archivo firmado tal como se abrió: se guarda añadiéndole los cambios."""
        self._rewrite_needed = False
        self._layers_touched = False
        self._copy_size = 0
        """Lo que ocupó la última copia para deshacer (para reservar ese sitio en la siguiente)."""
        self.measure_scale = None
        """Escala elegida o calibrada para medir en esta sesión (None: la del PDF, o tamaño real)."""
        self._recompute_sizes()

    # ---------- creación ----------
    @classmethod
    def open(cls, path: str, password: str | None = None) -> "PdfDocument":
        data = core_document.read_file(path)
        encrypted = False
        try:
            with pymupdf.open(stream=data, filetype="pdf") as probe:
                # Con solo contraseña de propietario MuPDF lo abre sin pedir nada y needs_pass e is_encrypted
                # quedan en False, pero sigue cifrado (las herramientas deben recibir la copia descifrada).
                encrypted = bool(probe.is_encrypted or probe.needs_pass or (probe.metadata or {}).get("encryption"))
        except Exception:
            encrypted = False
        is_pdf = core_document.is_pdf_file(path)
        try:
            doc = core_document.open_pdf(data if is_pdf else path, password)
        except BlackPdfError as exc:
            exc.params["path"] = path  # el aviso nombra el archivo, no «documento» (al soltar varios, cuál falló)
            raise
        model = cls(doc, path if is_pdf else None, password, encrypted)
        model.repaired = bool(is_pdf and core_document.was_repaired(doc))
        if is_pdf:
            from ..core.signatures import has_signatures

            try:
                # Si MuPDF tuvo que reconstruirlo al abrir, no se le puede añadir una revisión.
                if has_signatures(doc) and not doc.is_repaired:
                    model._base = data
            except Exception:
                pass
        if not is_pdf:
            model._untitled_name = Path(path).stem + ".pdf"
            model._source_suffix = Path(path).suffix.lower()
            model._source_path = path
            model._modified = True
            model._clean_position = None  # una imagen o un EPUB convertido aún no es ningún PDF guardado
        return model

    @classmethod
    def from_bytes(cls, data: bytes, name: str) -> "PdfDocument":
        model = cls(core_document.open_pdf(data))
        model._untitled_name = name
        model._modified = True
        model._clean_position = None
        return model

    # ---------- propiedades ----------
    @property
    def doc(self) -> pymupdf.Document:
        return self._doc

    @property
    def path(self) -> str:
        return self._path

    @property
    def display_name(self) -> str:
        if self._path:
            return Path(self._path).name
        return self._untitled_name or self.tr("Sin título.pdf")

    @property
    def short_name(self) -> str:
        """Nombre sin extensión, para pestañas."""
        return Path(self.display_name).stem

    @property
    def format_suffix(self) -> str:
        """Formato de origen (".pdf", ".png", ".epub"...); tras guardar, siempre ".pdf"."""
        return ".pdf" if self._path else self._source_suffix

    @property
    def suggested_path(self) -> str:
        if self._path:
            return self._path
        if self._source_path:
            return str(Path(self._source_path).with_suffix(".pdf"))  # junto a la imagen de la que viene
        return self._untitled_name or self.tr("documento.pdf")

    @property
    def source_path(self) -> str:
        """El archivo del que viene: el propio PDF o, si se convirtió, la imagen o el EPUB."""
        return self._path or self._source_path

    @property
    def page_count(self) -> int:
        # Al cerrar una pestaña el documento se cierra antes de que Qt destruya
        # sus vistas: si alguna pregunta entre medias, no tiene páginas.
        return 0 if self._doc.is_closed else self._doc.page_count

    @property
    def is_modified(self) -> bool:
        return self._modified

    @property
    def is_encrypted(self) -> bool:
        return self._encrypted

    @property
    def password(self) -> str | None:
        """Contraseña con la que se abrió (None si no la pedía): las herramientas protegen el resultado con ella."""
        return self._password

    @property
    def history(self) -> History:
        return self._history

    @property
    def saves_incrementally(self) -> bool:
        """Si al guardar se añadirán los cambios al final del archivo (las firmas siguen cubriendo lo firmado)."""
        return self._base is not None and not self._rewrite_needed

    def page_size(self, index: int) -> QSizeF:
        """Tamaño visible (con rotación) en puntos."""
        return self._sizes[index]

    def page_sizes(self) -> list[QSizeF]:
        return self._sizes

    def snapshot(self) -> bytes:
        """Contenido actual (incluye cambios sin guardar), para herramientas."""
        return self._copy()

    def recovery_bytes(self, limit: int = 0) -> bytes | None:
        """El documento con sus cambios, para la copia de recuperación; None si no se debe dejar una (uno cifrado:
        su copia pediría la contraseña al recuperarla, y sin cifrar no debe quedar en el disco) o si la última
        copia que se hizo de él ya pasaba de `limit` bytes (copiarlo entero para tirarlo paraba la ventana)."""
        if self._encrypted or self._doc.is_closed or self._doc.page_count < 1:
            return None
        if limit and self._copy_size > limit:
            return None
        return self._copy()

    def _copy(self, keep_encryption: bool = False) -> bytes:
        data = core_document.snapshot(self._doc, keep_encryption, self._copy_size)
        self._copy_size = len(data)
        return data

    def _history_bytes(self) -> bytes:
        """Copia para deshacer. La de un archivo cifrado, con su cifrado: al deshacer sigue siendo el mismo
        archivo cifrado, y al guardar se conservan sus dos contraseñas y sus permisos (sin él, se guardaría
        con la contraseña tecleada para todo, o sin cifrar si solo tenía contraseña de propietario)."""
        return self._copy(bool(self._encrypted and (self._doc.metadata or {}).get("encryption")))

    def _from_history(self, data: bytes) -> pymupdf.Document:
        doc = core_document.restore(data)
        if doc.needs_pass:
            doc.authenticate(self._password or "")
        return doc

    # ---------- edición ----------
    @property
    def labels(self) -> list[str] | None:
        """Etiquetas de página («A-101»...) o None si el documento no tiene."""
        if self._labels is False:
            try:
                self._labels = core_page_labels.page_labels(self._doc) if self._doc.is_pdf else None
            except Exception:
                self._labels = None
        return self._labels

    def page_label(self, index: int) -> str:
        labels = self.labels
        return labels[index] if labels and 0 <= index < len(labels) else str(index + 1)

    def _recompute_sizes(self, pages: Iterable[int] | None = None) -> None:
        self._labels = False
        if pages is None or len(self._sizes) != self._doc.page_count:
            self._sizes = []
            for page in self._doc:
                rect = page.rect
                self._sizes.append(QSizeF(rect.width, rect.height))
            return
        for index in pages:
            rect = self._doc[index].rect
            self._sizes[index] = QSizeF(rect.width, rect.height)

    def _set_modified(self, value: bool) -> None:
        if value != self._modified:
            self._modified = value
            self.modifiedChanged.emit(value)

    def edit(self, label: str, operation: Callable[[pymupdf.Document], object],
             pages: Iterable[int] | None = None, *, rewrite: bool = False, merge: object = None,
             lasting: bool = False):
        """Aplica `operation(doc)` con posibilidad de deshacer.

        Si la operación falla a medias se restaura el estado anterior. `rewrite`
        indica que lo quitado no debe seguir dentro del archivo (censurar, quitar un
        adjunto): entonces un documento firmado se guarda entero, no añadiendo cambios.
        Con `merge`, si el paso anterior llevaba la misma clave y no ha pasado nada en medio
        (ni deshacer ni guardar), los dos se deshacen de una vez: los saltos de un deslizador
        o las flechas al mover una anotación. Con `lasting`, además, por mucho tiempo que pase entre uno y otro:
        todo lo que hace el asistente en una petición es un solo paso, aunque tarde minutos.
        """
        before = self._history_bytes()
        try:
            result = operation(self._doc)
        except NoChange:
            raise  # no ha tocado nada: ni paso de deshacer ni documento que restaurar
        except BaseException:
            self._replace(self._from_history(before))
            self.changed.emit(None)
            raise
        position = self._history.position
        now = time.monotonic()
        # Solo lo seguido (un deslizador, unas flechas): dos cambios de color con minutos de diferencia son dos pasos.
        merged = (merge is not None and merge == self._merge_key and position == self._merge_position
                  and self._clean_position != position
                  and (lasting or now - self._merge_time <= MERGE_SECONDS))
        self.last_merged = merged
        if not merged:
            self._history.push(label, before)
        self._merge_key, self._merge_position, self._merge_time = merge, self._history.position, now
        if self._clean_position is not None and self._clean_position > position:
            self._clean_position = None  # lo guardado estaba en lo que se podía rehacer, que ya no existe
        self._rewrite_needed = self._rewrite_needed or rewrite
        affected = None if pages is None else sorted(set(pages))
        self._recompute_sizes(affected)
        self._set_modified(self._history.position != self._clean_position)
        self.historyChanged.emit()
        self.changed.emit(affected)
        return result

    def _replace(self, new_doc: pymupdf.Document) -> None:
        self.aboutToReplace.emit()
        old = self._doc
        # Las capas encendidas o apagadas no viajan en el contenido: se vuelven a aplicar.
        state = core_layers.current_state(old) if self._layers_touched else None
        self._doc = new_doc
        core_layers.restore_state(new_doc, state)
        self._recompute_sizes()
        try:
            old.close()
        except Exception:
            pass

    def can_undo(self) -> bool:
        return self._history.can_undo()

    def can_redo(self) -> bool:
        return self._history.can_redo()

    def undo(self) -> None:
        if not self._history.can_undo():
            return
        data = self._history.undo(self._history_bytes())
        self._replace(self._from_history(data))
        self._copy_size = len(data)  # el tamaño de lo que hay ahora: lo usa la copia de recuperación
        # Deshacer hasta lo que hay en el archivo lo deja como sin cambios.
        self._set_modified(self._history.position != self._clean_position)
        self.historyChanged.emit()
        self.changed.emit(None)

    def redo(self) -> None:
        if not self._history.can_redo():
            return
        data = self._history.redo(self._history_bytes())
        self._replace(self._from_history(data))
        self._copy_size = len(data)
        self._set_modified(self._history.position != self._clean_position)
        self.historyChanged.emit()
        self.changed.emit(None)

    def reload(self, accept_repaired: bool = True) -> None:
        """Vuelve a leer el archivo del disco, que otro programa ha cambiado.

        El historial de deshacer era de la versión anterior: se descarta, y el documento queda sin cambios.
        Sin `accept_repaired`, un archivo que MuPDF tendría que reparar (quizá a medio escribir) no sustituye al
        actual: NotPdfError."""
        if not self._path:
            return
        data = core_document.read_file(self._path)
        doc = core_document.open_pdf(data, self._password)
        if doc.is_repaired and not accept_repaired and not self.repaired:
            doc.close()
            raise NotPdfError("incompleto o dañado", path=self._path)
        encrypted = bool((doc.metadata or {}).get("encryption"))
        self._encrypted = encrypted
        self._permissions = doc.permissions if encrypted else -1
        self._replace(doc)
        self.repaired = bool(doc.is_repaired)
        self._base = None
        try:
            from ..core.signatures import has_signatures

            if has_signatures(doc) and not doc.is_repaired:
                self._base = data
        except Exception:
            pass
        self._history.clear()
        self._clean_position = self._history.position
        self._rewrite_needed = False
        self._set_modified(False)
        self.historyChanged.emit()
        self.changed.emit(None)

    # ---------- capas ----------
    def layers(self) -> list[core_layers.Layer]:
        return core_layers.list_layers(self._doc)

    def set_layer_visible(self, number: int, visible: bool) -> None:
        core_layers.set_visible(self._doc, number, visible)
        self._layers_touched = True
        self.layersChanged.emit()

    def set_all_layers_visible(self, visible: bool) -> None:
        core_layers.set_all_visible(self._doc, visible)
        self._layers_touched = True
        self.layersChanged.emit()

    # ---------- guardado ----------
    def save(self, path: str | None = None) -> str:
        """Guarda en `path` (o en la ruta actual). Conserva el cifrado original.

        Un documento firmado se guarda añadiendo los cambios al final, si se puede.
        """
        target = path or self._path
        if not target:
            raise ValueError("sin ruta de destino")
        if self.saves_incrementally:
            try:
                self._base = core_document.save_incremental(self._doc, self._base, target, self._password)
            except IncrementalSaveError:
                self._base = None  # el siguiente intento lo reescribe, ya avisado
                raise
            return self._saved(target)
        self._save_full(target)
        # Con el archivo reescrito las firmas ya no valen: no hay nada que conservar.
        self._base = None
        self._rewrite_needed = False
        return self._saved(target)

    def _saved(self, target: str) -> str:
        if target != self._path:
            self._path = str(target)
            self.pathChanged.emit(self._path)
        self._clean_position = self._history.position
        self._set_modified(False)
        return self._path

    def _save_full(self, target: str) -> None:
        options: dict = {"garbage": core_document.interactive_garbage(self._doc), "deflate": True}
        if self._encrypted and (self._doc.metadata or {}).get("encryption"):
            # Sigue siendo el archivo cifrado que se abrió: con su propio cifrado se conservan sus dos contraseñas y sus
            # permisos. Cifrarlo con la que se tecleó haría dueño a quien solo podía abrirlo, y sin contraseña
            # tecleada (uno con solo contraseña de propietario) se quedaba sin cifrar.
            options["encryption"] = pymupdf.PDF_ENCRYPT_KEEP
        elif self._encrypted and self._password:
            # Una copia ya descifrada (tras deshacer, por ejemplo): solo se conoce la contraseña tecleada.
            options.update(
                encryption=pymupdf.PDF_ENCRYPT_AES_256,
                user_pw=self._password,
                owner_pw=self._password,
                permissions=self._permissions if self._permissions != -1 else pymupdf.PDF_PERM_PRINT,
            )
        core_document.save_pdf(self._doc, target, **options)
