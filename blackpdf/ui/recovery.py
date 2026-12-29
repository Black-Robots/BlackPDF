"""Recuperación de cambios sin guardar tras un cierre inesperado.

Cada ejecución tiene su carpeta de copias (junto a las preferencias) con un cerrojo. Al arrancar, las
carpetas de otras ejecuciones cuyo cerrojo ya no es de nadie (se cerraron de golpe) traen lo que no se llegó a
guardar: se ofrece abrirlo. Las copias las escribe cada pestaña (`DocumentTab._autosave`).
"""

from __future__ import annotations

import uuid
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QLockFile
from PySide6.QtWidgets import QMessageBox, QWidget

from ..core import recovery as core_recovery
from ..core.recovery import Recovered
from .settings import settings

LOCK_NAME = "sesion.lock"


def _tr(text: str) -> str:
    return QCoreApplication.translate("Recovery", text)


class Recovery:
    def __init__(self, base: Path | None = None):
        self.base = Path(base) if base is not None else Path(settings()._qs.fileName()).parent / "recovery"
        self.folder = self.base / uuid.uuid4().hex[:12]
        self._lock: QLockFile | None = None
        self._claimed: dict[Path, QLockFile] = {}

    def _hold(self) -> None:
        """La carpeta de esta ejecución, con su cerrojo: mientras viva, nadie más la da por abandonada."""
        if self._lock is None:
            core_recovery._private_folder(self.folder)
            self._lock = QLockFile(str(self.folder / LOCK_NAME))
            self._lock.setStaleLockTime(0)  # no caduca con el tiempo: solo si el proceso ya no existe
            self._lock.tryLock(0)

    def store(self, key: str, data: bytes, name: str, path: str) -> bool:
        try:
            self._hold()
            return core_recovery.store(self.folder, key, data, name, path)
        except Exception:
            return False  # disco lleno, carpeta sin permiso...: se sigue trabajando sin copia, nunca con un aviso

    def discard(self, key: str) -> None:
        if self._lock is not None:
            core_recovery.discard(self.folder, key)

    def abandoned(self) -> list[Recovered]:
        """Lo que dejaron sin guardar otras ejecuciones que ya no están (se cerraron de golpe). Las carpetas
        vacías de sesiones muertas se limpian de paso."""
        found: list[Recovered] = []
        try:
            folders = [folder for folder in self.base.iterdir() if folder.is_dir() and folder != self.folder]
        except OSError:
            return []
        for folder in folders:
            if folder in self._claimed:
                found += core_recovery.entries(folder)
                continue
            lock = QLockFile(str(folder / LOCK_NAME))
            lock.setStaleLockTime(0)
            if not lock.tryLock(0):
                continue  # la tiene otra ventana de BlackPDF que sigue abierta
            copies = core_recovery.entries(folder)
            if copies:
                self._claimed[folder] = lock  # nuestra hasta que se recupere o se descarte
                found += copies
            else:
                lock.unlock()
                core_recovery.remove_session(folder)
        return found

    def finish(self, entries: list[Recovered]) -> None:
        """Esas copias ya están abiertas (o descartadas): fuera, con su carpeta si se queda vacía."""
        for entry in entries:
            core_recovery.discard(entry.folder, entry.key)
        for folder in {entry.folder for entry in entries}:
            if not core_recovery.entries(folder):
                lock = self._claimed.pop(folder, None)
                if lock is not None:
                    lock.unlock()
                core_recovery.remove_session(folder)

    def close(self) -> None:
        """Al salir con normalidad: no queda nada de esta ejecución."""
        for lock in self._claimed.values():
            lock.unlock()  # lo que no se quiso ni recuperar ni descartar se volverá a ofrecer
        self._claimed.clear()
        if self._lock is not None:
            self._lock.unlock()
            self._lock = None
            core_recovery.remove_session(self.folder)


_recovery: Recovery | None = None


def recovery() -> Recovery:
    global _recovery
    if _recovery is None:
        _recovery = Recovery()
    return _recovery


def recovered_name(name: str) -> str:
    """«informe.pdf» pasa a «informe (recuperado).pdf»: se abre sin título, para guardarlo donde se quiera."""
    path = Path(name)
    mark = _tr("{0} (recuperado)")
    if path.stem.endswith(mark.format("")):
        return path.stem + (path.suffix or ".pdf")  # recuperado por segunda vez: la marca no se apila
    return mark.format(path.stem) + (path.suffix or ".pdf")


def ask_to_recover(parent: QWidget | None, entries: list[Recovered]) -> str:
    """Pregunta qué hacer con lo que quedó sin guardar: «recover», «discard» o «later»."""
    names = "\n".join(f"«{entry.name}»" for entry in entries[:8]) + ("\n…" if len(entries) > 8 else "")
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Information)
    box.setWindowTitle(_tr("Recuperar cambios"))
    box.setText("<b>" + _tr("BlackPDF se cerró sin guardar algunos cambios") + "</b>")
    box.setInformativeText(_tr("Quedó una copia de:\n{0}\n\n¿Abrirla para seguir donde lo dejaste?").format(names))
    recover = box.addButton(_tr("Recuperar"), QMessageBox.ButtonRole.AcceptRole)
    discard = box.addButton(_tr("Descartar"), QMessageBox.ButtonRole.DestructiveRole)
    # Sin un botón que sirva de «cancelar», ni Esc ni cerrar la ventana hacían nada: había que elegir entre
    # abrirlo todo ya o perderlo para siempre.
    later = box.addButton(_tr("Más tarde"), QMessageBox.ButtonRole.RejectRole)
    box.setEscapeButton(later)
    box.setDefaultButton(recover)
    box.exec()
    clicked = box.clickedButton()
    return "recover" if clicked is recover else "discard" if clicked is discard else "later"
