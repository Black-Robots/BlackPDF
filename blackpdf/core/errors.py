"""Errores previstos de las operaciones PDF.

Cada error lleva los datos necesarios para que la interfaz construya un
mensaje claro y traducido; nunca se muestra la traza al usuario.
"""

from __future__ import annotations


class BlackPdfError(Exception):
    """Base de todos los errores previstos."""

    def __init__(self, detail: str = "", **params):
        super().__init__(detail)
        self.detail = detail
        self.params = params


class FileOpenError(BlackPdfError):
    """No se pudo abrir o leer un archivo (params: path)."""


class NotPdfError(BlackPdfError):
    """El archivo no es un PDF ni un formato convertible (params: path)."""


class DocumentTooLargeError(BlackPdfError):
    """El archivo es demasiado grande para convertirlo en documento (params: path)."""


class PasswordRequiredError(BlackPdfError):
    """El documento está cifrado y hace falta contraseña (params: path)."""


class WrongPasswordError(BlackPdfError):
    """La contraseña indicada no es correcta (params: path)."""


class InvalidRangeError(BlackPdfError):
    """El texto de rangos de páginas no es válido (params: spec, page_count)."""


class EmptyInputError(BlackPdfError):
    """No se ha indicado ningún archivo o página sobre la que trabajar."""


class InvalidOptionError(BlackPdfError):
    """Una opción tiene un valor fuera de rango (params: option)."""


class LastPageError(BlackPdfError):
    """Se intentó eliminar todas las páginas de un documento."""


class ReadOnlyFile(PermissionError):
    """El archivo que se iba a sustituir está protegido contra escritura (la carpeta sí deja escribir)."""


class WriteError(BlackPdfError):
    """No se pudo escribir el archivo de salida (params: path; denied si fue por falta de permiso; read_only si
    lo protegido es el propio archivo)."""

    @property
    def denied(self) -> bool:
        return bool(self.params.get("denied")) or isinstance(self.__cause__, PermissionError)

    @property
    def read_only(self) -> bool:
        return bool(self.params.get("read_only")) or isinstance(self.__cause__, ReadOnlyFile)

    def __reduce__(self):
        # La causa no viaja con pickle (del subproceso de una herramienta a la ventana): se anota antes.
        if isinstance(self.__cause__, PermissionError):
            self.params["denied"] = True
        if isinstance(self.__cause__, ReadOnlyFile):
            self.params["read_only"] = True
        return super().__reduce__()


class ImageReadError(BlackPdfError):
    """Una imagen no se puede leer: está dañada o no es un formato de imagen conocido (params: path)."""


class ImageTooLargeError(BlackPdfError):
    """La página es demasiado grande para convertirla en imagen a esa resolución (params: page, dpi)."""


class ContentEditError(BlackPdfError):
    """No se puede cambiar ese texto o esa imagen de la página (params: reason).

    reason: «stale» (la página ha cambiado), «font» (no hay fuente con la que escribirlo), «rotated», «hidden»,
    «type3», «layer», «overprint» o «stroke» (texto que no se sabe rehacer), «form» o «inline» (imagen que no se
    puede tocar por separado) o «failed» (no se ha podido hacer sin tocar el resto de la página)."""


class IncrementalSaveError(BlackPdfError):
    """No se puede añadir una revisión al original (estaba dañado): hay que guardarlo entero."""


class OcrUnavailableError(BlackPdfError):
    """Tesseract no está instalado o no se encuentran sus idiomas."""


class OperationCancelled(Exception):
    """El usuario canceló la operación en curso."""


class Model3DError(BlackPdfError):
    """El modelo 3D no se puede leer: formato desconocido o datos dañados (params: path)."""


class CadUnavailableError(BlackPdfError):
    """Falta el componente que lee STEP e IGES (gmsh) (params: path)."""


class Model3DEmptyError(BlackPdfError):
    """El modelo 3D se ha leído pero no contiene geometría visible (params: path)."""


class UpdateCheckError(BlackPdfError):
    """No se pudo consultar si hay versiones nuevas (sin conexión o GitHub no responde)."""


class UpdateDownloadError(BlackPdfError):
    """No se pudo descargar la versión nueva."""


class UpdateVerifyError(BlackPdfError):
    """La descarga no coincide con la suma SHA-256 publicada (o no hay suma con la que comprobarla)."""
