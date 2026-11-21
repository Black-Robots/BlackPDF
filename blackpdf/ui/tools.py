"""Catálogo de herramientas: tarjetas de inicio, menús y paleta de comandos."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QCoreApplication


def _tr(text: str) -> str:
    return QCoreApplication.translate("Tools", text)


@dataclass(frozen=True)
class ToolSpec:
    id: str
    title: str
    description: str
    icon: str
    category: str
    editor: bool = False
    """True si la herramienta trabaja dentro del editor (abre el documento)."""


def categories() -> list[tuple[str, str]]:
    return [
        ("organize", _tr("Organizar")),
        ("optimize", _tr("Optimizar")),
        ("convert", _tr("Convertir")),
        ("edit", _tr("Editar y firmar")),
        ("security", _tr("Seguridad")),
    ]


def tool_specs() -> list[ToolSpec]:
    return [
        ToolSpec("merge", _tr("Unir PDF"), _tr("Combina varios PDF en uno, en el orden que quieras."), "combine", "organize"),
        ToolSpec("split", _tr("Dividir PDF"), _tr("Separa por rangos, cada N páginas o página a página."), "scissors", "organize"),
        ToolSpec("organize", _tr("Organizar páginas"), _tr("Reordena, gira, duplica o elimina páginas arrastrando."), "layout-grid", "organize", True),
        ToolSpec("alternate", _tr("Alternar páginas"), _tr("Intercala dos PDF. Ideal para escaneos a doble cara."), "shuffle", "organize"),
        ToolSpec("extract", _tr("Extraer páginas"), _tr("Crea un PDF nuevo solo con las páginas elegidas."), "file-output", "organize"),
        ToolSpec("rotate", _tr("Rotar PDF"), _tr("Gira todas las páginas o solo algunas."), "rotate-cw", "organize"),
        ToolSpec("compress", _tr("Comprimir PDF"), _tr("Reduce el tamaño manteniendo la mejor calidad posible."), "shrink", "optimize"),
        ToolSpec("ocr", _tr("Reconocer texto (OCR)"), _tr("Hace buscable y copiable el texto de documentos escaneados."), "scan-text", "optimize"),
        ToolSpec("to_word", _tr("PDF a Word"), _tr("Convierte el PDF en un Word editable, con su formato."), "file-type", "convert"),
        ToolSpec("to_images", _tr("PDF a imagen"), _tr("Convierte cada página en PNG o JPG."), "image", "convert"),
        ToolSpec("extract_images", _tr("Extraer imágenes"), _tr("Guarda las fotos del PDF con su calidad original."), "image-down", "convert"),
        ToolSpec("tables", _tr("Tablas a Excel"), _tr("Pasa las tablas del PDF a Excel o CSV."), "sheet", "convert"),
        ToolSpec("from_images", _tr("Imagen a PDF"), _tr("Convierte fotos y escaneos en un PDF."), "images", "convert"),
        ToolSpec("annotate", _tr("Anotar y dibujar"), _tr("Lápiz, resaltador, formas, texto y notas."), "pen-line", "edit", True),
        ToolSpec("sign", _tr("Firmar PDF"), _tr("Dibuja tu firma una vez y estámpala donde quieras."), "signature", "edit", True),
        ToolSpec("insert3d", _tr("Modelo 3D en PDF"), _tr("Mete piezas STEP, STL, OBJ... para verlas en 3D en el PDF."), "box", "edit", True),
        ToolSpec("forms", _tr("Rellenar formulario"), _tr("Completa formularios PDF y, si quieres, aplánalos."), "text-cursor-input", "edit", True),
        ToolSpec("watermark", _tr("Marca de agua"), _tr("Estampa texto o una imagen con opacidad y giro."), "stamp", "edit"),
        ToolSpec("page_numbers", _tr("Números de página"), _tr("Numera las páginas con el formato que elijas."), "hash", "edit"),
        ToolSpec("header_footer", _tr("Encabezado y pie de página"), _tr("Texto arriba y abajo: número, fecha, nombre del archivo..."), "file-type", "edit"),
        ToolSpec("bates", _tr("Numeración Bates"), _tr("Un código en cada página (EXP-000001) que sigue de un archivo a otro."), "file-stack", "edit"),
        ToolSpec("crop", _tr("Recortar márgenes"), _tr("Elimina márgenes blancos de forma automática o manual."), "crop", "edit"),
        ToolSpec("resize", _tr("Cambiar tamaño"), _tr("Ajusta las páginas a A4, Carta y otros tamaños."), "scaling", "edit"),
        ToolSpec("flatten", _tr("Aplanar PDF"), _tr("Fija anotaciones y formularios en el contenido."), "layers", "edit"),
        ToolSpec("compare", _tr("Comparar archivos"), _tr("Mira qué ha cambiado entre dos versiones de un PDF."), "git-compare", "security"),
        ToolSpec("sign_certificate", _tr("Firma digital"), _tr("Firma con tu certificado (FNMT, DNIe, empresa) con validez legal."), "shield-check", "security"),
        ToolSpec("protect", _tr("Proteger PDF"), _tr("Cifra con contraseña AES de 256 bits."), "lock", "security"),
        ToolSpec("clean", _tr("Limpiar datos ocultos"), _tr("Quita autor, fechas, JavaScript y adjuntos antes de enviar."), "eye-off", "security"),
        ToolSpec("unlock", _tr("Desbloquear PDF"), _tr("Quita la contraseña y las restricciones."), "lock-open", "security"),
    ]


def spec(tool_id: str) -> ToolSpec | None:
    return next((t for t in tool_specs() if t.id == tool_id), None)


def dialog_class(tool_id: str):
    from .dialogs import certificate, compare, convert, edit, ocr, organize, security

    return {
        "merge": organize.MergeDialog,
        "split": organize.SplitDialog,
        "alternate": organize.AlternateDialog,
        "extract": organize.ExtractDialog,
        "rotate": organize.RotateDialog,
        "compress": convert.CompressDialog,
        "to_word": convert.PdfToWordDialog,
        "to_images": convert.PdfToImagesDialog,
        "extract_images": convert.ExtractImagesDialog,
        "tables": convert.TablesDialog,
        "from_images": convert.ImagesToPdfDialog,
        "watermark": edit.WatermarkDialog,
        "page_numbers": edit.PageNumbersDialog,
        "header_footer": edit.HeaderFooterDialog,
        "bates": edit.BatesDialog,
        "crop": edit.CropDialog,
        "resize": edit.ResizeDialog,
        "flatten": edit.FlattenDialog,
        "protect": security.ProtectDialog,
        "unlock": security.UnlockDialog,
        "clean": security.CleanDialog,
        "ocr": ocr.OcrDialog,
        "sign_certificate": certificate.CertificateSignDialog,
        "compare": compare.CompareDialog,
    }.get(tool_id)


CATEGORY_ICONS = {"organize": "files", "optimize": "zap", "convert": "arrow-right-left", "edit": "pen-line",
                  "security": "shield"}


def document_menu_groups() -> list[tuple[str, str, list[ToolSpec]]]:
    """Herramientas aplicables al documento abierto, por categorías: (título, icono, herramientas)."""
    order = ["compress", "ocr", "insert3d", "watermark", "page_numbers", "header_footer", "bates", "crop", "resize",
             "flatten", "forms", "split", "extract", "rotate", "merge", "alternate", "to_word", "to_images",
             "extract_images", "tables", "compare", "sign_certificate", "protect", "unlock", "clean"]
    specs = {t.id: t for t in tool_specs()}
    groups = []
    for key, title in categories():
        items = [specs[tool_id] for tool_id in order if specs[tool_id].category == key]
        if items:
            groups.append((title, CATEGORY_ICONS.get(key, "layout-grid"), items))
    return groups
