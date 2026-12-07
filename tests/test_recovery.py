"""Copias de recuperación de documentos con cambios sin guardar."""

import json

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
