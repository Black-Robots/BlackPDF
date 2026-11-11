"""Instancia única: abrir un PDF con la app ya abierta lo añade como pestaña."""

from __future__ import annotations

import getpass
import json
import re
import sys

from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket


def _server_name() -> str:
    try:
        user = getpass.getuser()
    except Exception:
        user = "user"
    return "BlackPDF-" + re.sub(r"[^A-Za-z0-9_-]", "_", user)


class SingleInstance(QObject):
    filesReceived = Signal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._name = _server_name()
        self._server: QLocalServer | None = None

    def send_to_running(self, paths: list[str]) -> bool:
        """True si otra instancia recibió los archivos (esta debe terminar)."""
        socket = QLocalSocket()
        socket.connectToServer(self._name)
        if not socket.waitForConnected(400):
            return False
        if sys.platform.startswith("win"):
            # Permite que la instancia abierta pase al frente al recibir el archivo.
            try:
                import ctypes

                ctypes.windll.user32.AllowSetForegroundWindow(-1)
            except Exception:
                pass
        socket.write(json.dumps({"open": paths}).encode("utf-8"))
        socket.flush()
        while socket.bytesToWrite() > 0 and socket.waitForBytesWritten(1000):
            pass
        socket.disconnectFromServer()
        return True

    def listen(self) -> None:
        server = QLocalServer(self)
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not server.listen(self._name):
            QLocalServer.removeServer(self._name)
            server.listen(self._name)
        server.newConnection.connect(self._accept)
        self._server = server

    def close(self) -> None:
        """Deja de recibir archivos (antes de reiniciar la aplicación)."""
        if self._server is not None:
            self._server.close()
            self._server = None
            QLocalServer.removeServer(self._name)

    def _accept(self) -> None:
        while self._server is not None and self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            # Muchas rutas llegan en varios trozos: se juntan hasta que el mensaje está completo.
            buffer = bytearray()
            socket.readyRead.connect(lambda s=socket, b=buffer: self._read(s, b))
            socket.disconnected.connect(lambda s=socket, b=buffer: self._read(s, b))
            socket.disconnected.connect(socket.deleteLater)

    def _read(self, socket: QLocalSocket, buffer: bytearray) -> None:
        try:
            buffer.extend(bytes(socket.readAll()))
        except RuntimeError:
            pass  # el socket ya se liberó (la última señal llega después de cerrar)
        if not buffer:
            return
        try:
            payload = json.loads(buffer.decode("utf-8"))
        except ValueError:
            return  # aún falta el resto
        buffer.clear()
        if isinstance(payload, dict) and isinstance(payload.get("open"), list):
            self.filesReceived.emit([p for p in payload["open"] if isinstance(p, str)])
