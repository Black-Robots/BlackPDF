"""Comprobación rápida de una instalación (`BlackPDF --self-test`).

Verifica que los recursos están empaquetados, que PyMuPDF renderiza y que
los subprocesos de trabajo arrancan desde el ejecutable. Devuelve 0 si todo
va bien. Pensado para validar las compilaciones de Windows y Linux.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path


def _report(lines: list[str], target: str | None) -> None:
    text = "\n".join(lines) + "\n"
    if target:
        Path(target).write_text(text, encoding="utf-8")
    if sys.stdout is not None:
        try:
            sys.stdout.write(text)
            sys.stdout.flush()
        except (OSError, ValueError):
            pass


def _signature_check(folder: Path, source: Path) -> bool:
    """Firma con un certificado de prueba y comprueba que la firma es íntegra."""
    import datetime as dt

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID

    from .core.signatures import SignOptions, list_signatures, sign_pdf

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Prueba BlackPDF")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=2)).sign(key, hashes.SHA256()))
    p12 = folder / "prueba.p12"
    p12.write_bytes(pkcs12.serialize_key_and_certificates(
        b"prueba", key, cert, None, serialization.BestAvailableEncryption(b"x")))
    signed = folder / "firmado.pdf"
    sign_pdf(source, signed, p12, "x", SignOptions(visible=True))
    statuses = list_signatures(signed)
    return len(statuses) == 1 and statuses[0].intact and statuses[0].valid


def _model3d_check(resources: Path) -> bool:
    """Decodifica un cubo U3D de ejemplo (decodificador aritmético y mallas)."""
    from .core.model3d import u3d

    scene = u3d.decode((resources / "model3d" / "cubo.u3d").read_bytes())
    return scene.triangle_count == 12


def _prc_check(resources: Path) -> bool | None:
    """Lee dos cubos con teselación comprimida con la biblioteca nativa.

    None si la biblioteca no está compilada (normal en desarrollo); en la
    aplicación empaquetada tiene que estar.
    """
    from .core.model3d import prc_native

    if not prc_native.available():
        return False if getattr(sys, "frozen", False) else None
    scene = prc_native.decode_file(str(resources / "model3d" / "cubos.prc"))
    return scene.triangle_count == 24 and [part.name for part in scene.parts] == ["Base", "Columna"]


def _cad_check(resources: Path) -> bool | None:
    """Lee un STEP con gmsh, lo convierte a PRC y lo mete en un PDF (todo el camino de «Modelo 3D en PDF»).

    None si gmsh no está instalado (posible en desarrollo); en la aplicación empaquetada tiene que estar.
    """
    import pymupdf

    from .core import model3d
    from .core.model3d import insert, meshes

    if not meshes.cad_available():
        return False if getattr(sys, "frozen", False) else None
    step = str(resources / "model3d" / "placa.step")
    parts = meshes.read_parts(step)
    prepared = insert.prepare(step, aspect=4 / 3)
    doc = pymupdf.open()
    doc.new_page()
    insert.insert_model(doc, 0, pymupdf.Rect(72, 72, 472, 372), prepared)
    found = model3d.find_models(pymupdf.open("pdf", doc.tobytes()))
    return len(parts) == 1 and len(parts[0].triangles) > 20 and len(found) == 1 and prepared.format == "PRC"


def _markdown_check(folder: Path) -> bool:
    """Un .md se abre como PDF, con su título, sus cursivas y sus enlaces."""
    from .core.document import open_pdf

    source = folder / "prueba.md"
    source.write_text("# Prueba\n\nTexto en *cursiva* y un [enlace](https://blackrobots.org).\n", encoding="utf-8")
    doc = open_pdf(str(source))
    try:
        fonts = {font[3] for font in doc[0].get_fonts()}
        return "Prueba" in doc[0].get_text() and "Inter Italic" in fonts and bool(doc[0].get_links())
    finally:
        doc.close()


def _word_check(folder: Path, source: Path) -> bool:
    """PDF a Word: el .docx se crea en el subproceso y lleva el texto."""
    import zipfile

    from .procworker import run_blocking

    result = run_blocking("blackpdf.core.word:pdf_to_word", str(source), str(folder / "prueba.docx"))
    with zipfile.ZipFile(result.path) as archive:
        return "Prueba de BlackPDF" in archive.read("word/document.xml").decode("utf-8")


def _assistant_check() -> bool:
    """El asistente de IA: sus herramientas actúan sobre un PDF y la librería de Claude viaja con la aplicación
    (se carga solo al usarlo, así que un paquete sin ella no fallaría hasta entonces). No conecta con nada."""
    import pymupdf

    from .core.assistant import create, run_tool

    doc = pymupdf.open()
    try:
        doc.new_page()
        run_tool(doc, "draw_check", {"page": 1, "x": 100, "y": 100})
        image = run_tool(doc, "view_page", {"page": 1}).image
        client = create("claude", api_key="sk-ant-autocomprobacion")._connect()
        return doc[0].first_annot is not None and image[:2] == b"\xff\xd8" and client is not None
    finally:
        doc.close()


def _thumbnail_check(folder: Path, source: Path) -> bool:
    """La vista previa para el explorador de archivos: la imagen de la primera página y, en el programa de
    Windows, la biblioteca que el Explorador carga para pedirla (el instalador registra esa ruta)."""
    import sys

    from .core.thumbnail import save_thumbnail

    output = folder / "vista-previa.bmp"
    save_thumbnail(source, output, 256)
    library = Path(sys.executable).parent / "_internal" / "blackthumb.dll"
    packaged_for_windows = sys.platform == "win32" and getattr(sys, "frozen", False)
    return output.read_bytes()[:2] == b"BM" and (not packaged_for_windows or library.is_file())


def _translations_check() -> bool:
    """Las traducciones compiladas viajan con la aplicación y se pueden leer."""
    from PySide6.QtCore import QTranslator

    from .ui.i18n import LANGUAGES, SOURCE_LANGUAGE, TRANSLATIONS

    for code, _ in LANGUAGES:
        if code == SOURCE_LANGUAGE:
            continue
        translator = QTranslator()
        if not translator.load(str(TRANSLATIONS / f"blackpdf_{code}.qm")):
            return False
        if translator.translate("Tools", "Unir PDF") in ("", "Unir PDF"):
            return False
    return True


def _gui_check() -> bool:
    """Crea la ventana principal sin pantalla, abre un PDF y renderiza una página."""
    import time

    import pymupdf
    from PySide6.QtWidgets import QApplication

    from PySide6.QtCore import QSettings

    app = QApplication.instance() or QApplication(["BlackPDF", "-platform", "offscreen"])
    from .ui import theme
    from .ui.main_window import MainWindow

    theme.load_fonts()
    theme.manager().apply("dark")
    with tempfile.TemporaryDirectory() as folder:
        # Preferencias en una carpeta temporal: la prueba no toca las del usuario.
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, folder)
        from .ui.settings import settings

        settings().check_updates = False  # la prueba no se conecta a internet
        path = Path(folder) / "interfaz.pdf"
        doc = pymupdf.open()
        doc.new_page().insert_text((72, 72), "Interfaz", fontsize=18)
        doc.save(path)
        doc.close()
        window = MainWindow()
        window.resize(1100, 760)
        window.show()
        window.open_files([str(path)])
        end = time.monotonic() + 1.5
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.01)
        tab = window.current_tab()
        ok = tab is not None and tab.renderer.thumbnail(0) is not None and not window.grab().isNull()
        if tab is not None:
            tab.document._modified = False
        window.close()
        app.processEvents()
        return ok


def run(target: str | None = None) -> int:
    lines: list[str] = []
    ok = True
    skip_qt = bool(os.environ.get("BLACKPDF_SELFTEST_SKIP_GUI"))

    def check(name: str, condition: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and condition
        lines.append(f"{'OK  ' if condition else 'FAIL'} {name}{(': ' + detail) if detail else ''}")

    try:
        import pymupdf

        from . import __version__
        from .core.ocr import available_languages
        from .core.text import FONTS_DIR
        from .procworker import run_blocking

        lines.append(f"BlackPDF {__version__} - PyMuPDF {pymupdf.VersionBind} - Python {sys.version.split()[0]}")
        resources = Path(__file__).resolve().parent / "resources"
        check("iconos", (resources / "icons" / "file-text.svg").exists())
        check("fuentes", (FONTS_DIR / "Inter-Regular.ttf").exists())
        check("icono de la aplicación", (resources / "app" / "blackpdf.svg").exists())
        check("idiomas OCR", "spa" in available_languages())

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "prueba.pdf"
            doc = pymupdf.open()
            page = doc.new_page()
            page.insert_text((72, 72), "Prueba de BlackPDF", fontsize=18)
            doc.save(source)
            pix = doc[0].get_pixmap(dpi=72)
            check("render", pix.width > 0)

            def attempt(name: str, function, skip_reason: str = "") -> None:
                """Cada comprobación por separado: un fallo no oculta el resultado de las demás."""
                try:
                    result = function()
                except Exception as exc:
                    check(name, False, repr(exc))
                    return
                if result is None:
                    lines.append(f"SKIP {name} ({skip_reason})")
                else:
                    check(name, bool(result))

            def compress() -> bool:
                output = Path(folder) / "salida.pdf"
                result = run_blocking("blackpdf.core.compress:compress_pdf", str(source), str(output), "medium")
                return output.exists() and result.compressed_size > 0

            attempt("subproceso de trabajo", compress)
            attempt("firma digital", lambda: _signature_check(Path(folder), source))
            # Sin Qt (Wine no trae la ICU de Windows) no se pueden cargar las traducciones.
            attempt("traducciones", lambda: None if skip_qt else _translations_check(), "sin Qt")
            attempt("modelos 3D", lambda: _model3d_check(resources))
            attempt("modelos PRC nativos", lambda: _prc_check(resources), "biblioteca sin compilar")
            attempt("CAD STEP y piezas 3D en PDF", lambda: _cad_check(resources), "gmsh no instalado")
            attempt("Markdown", lambda: _markdown_check(Path(folder)))
            attempt("PDF a Word", lambda: _word_check(Path(folder), source))
            attempt("asistente de IA", _assistant_check)
            attempt("vista previa para el explorador", lambda: _thumbnail_check(Path(folder), source))
    except Exception as exc:  # cualquier fallo debe quedar en el informe
        check("ejecución", False, repr(exc))
    if skip_qt:
        lines.append("SKIP interfaz")
    else:
        try:
            check("interfaz", _gui_check())
        except Exception as exc:
            check("interfaz", False, repr(exc))
    lines.append("RESULTADO: " + ("OK" if ok else "FALLO"))
    _report(lines, target)
    return 0 if ok else 1
