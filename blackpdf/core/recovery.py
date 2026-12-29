"""Copias de recuperación de los documentos con cambios sin guardar.

Si la aplicación se cierra de golpe (un fallo de MuPDF con un PDF retorcido, un corte de luz), lo que no se
había guardado se perdía. Mientras se trabaja, cada documento con cambios deja una copia en la carpeta de su
sesión: `<clave>.pdf` con el documento tal como estaba y `<clave>.json` con su nombre y de dónde venía. Al
guardar o cerrar con normalidad, la copia se borra. Aquí solo se leen y se escriben; qué sesiones siguen vivas
lo sabe la interfaz (`ui/recovery.py`).
"""

from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

MAX_BYTES = 200 * 1024 * 1024
"""Documentos mayores no dejan copia: escribir cientos de megas cada poco estorbaría más de lo que protege."""


@dataclass(frozen=True)
class Recovered:
    folder: Path
    key: str
    name: str
    """Nombre del documento («informe.pdf»)."""
    path: str
    """De qué archivo venía, o «» si aún no se había guardado nunca."""
    saved: float
    """Cuándo se hizo la copia (segundos desde 1970)."""

    @property
    def data_path(self) -> Path:
        return self.folder / f"{self.key}.pdf"


def _replace(target: Path, data: bytes) -> None:
    """Escribe aparte y sustituye de una vez: un corte a medias no deja una copia rota."""
    draft = target.with_name(target.name + ".tmp")
    # Solo para su dueño: es el documento entero, aunque el original no lo pudiera leer nadie más.
    try:
        with open(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(draft, target)
    except OSError:
        try:
            draft.unlink()  # con el disco lleno no se deja además el trozo a medias
        except OSError:
            pass
        raise


def _private_folder(folder: Path) -> None:
    """La carpeta de la sesión, sin acceso para los demás usuarios del equipo."""
    if not folder.is_dir():
        folder.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(folder, 0o700)
        except OSError:
            pass


def store(folder: str | os.PathLike, key: str, data: bytes, name: str, path: str = "") -> bool:
    """Guarda (o renueva) la copia de un documento. False si es demasiado grande para dejarla."""
    if len(data) > MAX_BYTES:
        discard(folder, key)
        return False
    folder = Path(folder)
    _private_folder(folder)
    _replace(folder / f"{key}.pdf", data)
    # La ficha, después: una copia sin ficha no se ofrece (está a medio escribir).
    info = {"name": name, "path": path, "saved": time.time()}
    # En ASCII: un nombre de archivo antiguo que no es UTF-8 (Linux lo entrega con bytes sueltos) no se puede
    # escribir como UTF-8, y la copia se quedaba sin ficha.
    _replace(folder / f"{key}.json", json.dumps(info).encode("ascii"))
    return True


def discard(folder: str | os.PathLike, key: str) -> None:
    """Borra la copia de un documento (ya está guardado, o se cerró a sabiendas sin guardar)."""
    for suffix in (".json", ".pdf", ".json.tmp", ".pdf.tmp"):
        try:
            (Path(folder) / f"{key}{suffix}").unlink()
        except OSError:
            pass


def entries(folder: str | os.PathLike) -> list[Recovered]:
    """Las copias enteras que hay en una carpeta de sesión, de la más antigua a la más reciente."""
    folder = Path(folder)
    found = []
    try:
        cards = sorted(folder.glob("*.json"))
    except OSError:
        return []
    for card in cards:
        try:
            info = json.loads(card.read_text(encoding="utf-8"))
            if not isinstance(info, dict) or not (folder / f"{card.stem}.pdf").is_file():
                continue
            found.append(Recovered(folder, card.stem, str(info.get("name") or "documento.pdf"),
                                   str(info.get("path") or ""), float(info.get("saved") or 0.0)))
        except (OSError, ValueError, TypeError):
            continue
    return sorted(found, key=lambda entry: entry.saved)


def read(entry: Recovered) -> bytes:
    return entry.data_path.read_bytes()


def remove_session(folder: str | os.PathLike) -> None:
    """Borra una carpeta de sesión entera (ya recuperada, descartada o terminada sin nada pendiente)."""
    shutil.rmtree(folder, ignore_errors=True)
