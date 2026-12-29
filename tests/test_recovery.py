"""Copias de recuperación de documentos con cambios sin guardar."""

import json
import os
import stat

import pytest

from blackpdf.core import recovery

from .conftest import build_pdf


def test_store_list_read_and_discard(tmp_path):
    folder = tmp_path / "sesion"
    data = build_pdf(2).tobytes()
    assert recovery.entries(folder) == [], "una carpeta que no existe no tiene copias"
    assert recovery.store(folder, "abc", data, "informe.pdf", "/docs/informe.pdf")
    assert recovery.store(folder, "def", data[:100], "Sin título.pdf")
    found = recovery.entries(folder)
    assert [(e.key, e.name, e.path) for e in found] == [("abc", "informe.pdf", "/docs/informe.pdf"), ("def", "Sin título.pdf", "")]
    assert recovery.read(found[0]) == data and found[0].saved > 0
    # Renovar la copia sustituye la anterior, sin dejar temporales.
    assert recovery.store(folder, "abc", data + b"%", "informe.pdf", "/docs/informe.pdf")
    assert recovery.read(recovery.entries(folder)[-1]).endswith(b"%")
    assert not list(folder.glob("*.tmp"))
    recovery.discard(folder, "abc")
    assert [e.key for e in recovery.entries(folder)] == ["def"]
    recovery.discard(folder, "no-existe")
    recovery.remove_session(folder)
    assert not folder.exists()


def test_half_written_or_damaged_copies_are_not_offered(tmp_path):
    folder = tmp_path / "sesion"
    recovery.store(folder, "buena", b"%PDF-1.7 datos", "a.pdf")
    (folder / "sin-ficha.pdf").write_bytes(b"%PDF a medio escribir")  # se cortó antes de escribir la ficha
    (folder / "sin-datos.json").write_text(json.dumps({"name": "b.pdf"}), encoding="utf-8")
    (folder / "rota.json").write_text("{no es json", encoding="utf-8")
    (folder / "rota.pdf").write_bytes(b"x")
    (folder / "lista.json").write_text("[1, 2]", encoding="utf-8")
    (folder / "lista.pdf").write_bytes(b"x")
    assert [e.key for e in recovery.entries(folder)] == ["buena"]


def test_documents_too_large_leave_no_copy(tmp_path, monkeypatch):
    folder = tmp_path / "sesion"
    recovery.store(folder, "doc", b"pequeno", "a.pdf")
    monkeypatch.setattr(recovery, "MAX_BYTES", 10)
    assert recovery.store(folder, "doc", b"x" * 11, "a.pdf") is False
    assert recovery.entries(folder) == [], "y la copia vieja, que ya no vale, se quita"


@pytest.mark.skipif(os.name == "nt", reason="permisos de POSIX")
def test_copies_are_private_to_their_owner(tmp_path):
    """La copia es el documento entero: nadie más del equipo debe poder leerla, fuera como fuera el original."""
    folder = tmp_path / "base" / "sesion"
    recovery.store(folder, "doc", b"%PDF-contenido", "privado.pdf")
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    for name in ("doc.pdf", "doc.json"):
        assert stat.S_IMODE((folder / name).stat().st_mode) == 0o600
    recovery.store(folder, "doc", b"%PDF-otra", "privado.pdf")
    assert stat.S_IMODE((folder / "doc.pdf").stat().st_mode) == 0o600, "al renovarla, igual"


def test_a_file_name_that_is_not_utf8_still_gets_its_copy(tmp_path):
    """Un nombre antiguo en Latin-1 llega con bytes sueltos: la ficha se escribía en UTF-8 y fallaba."""
    folder = tmp_path / "sesion"
    name = "a\udcf1o.pdf"
    assert recovery.store(folder, "doc", b"%PDF-x", name, "/carpeta/" + name) is True
    assert [(e.name, e.path) for e in recovery.entries(folder)] == [(name, "/carpeta/" + name)]


def test_a_failed_write_leaves_no_half_written_piece(tmp_path, monkeypatch):
    folder = tmp_path / "sesion"
    recovery.store(folder, "doc", b"%PDF-vieja", "a.pdf")

    def no_room(_descriptor):
        raise OSError(28, "No queda espacio")

    monkeypatch.setattr(recovery.os, "fsync", no_room)
    with pytest.raises(OSError):
        recovery.store(folder, "doc", b"%PDF-nueva", "a.pdf")
    assert sorted(path.name for path in folder.iterdir()) == ["doc.json", "doc.pdf"], "sin restos .tmp"
    assert recovery.read(recovery.entries(folder)[0]) == b"%PDF-vieja", "y la copia anterior sigue entera"
