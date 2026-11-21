"""Asistente con cualquier servicio que hable la API de «chat completions» de OpenAI.

Sirve para OpenAI y para los muchos que la imitan, incluidos los modelos locales (Ollama, LM Studio,
llama.cpp...), con los que nada sale del ordenador. Sin dependencias: una petición HTTP por paso.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from ... import __version__
from .chat import SYSTEM_PROMPT, AssistantError, Reply, ToolCall, ToolOutcome, tool_specs

DEFAULT_URL = "https://api.openai.com/v1"
LOCAL_URL = "http://localhost:11434/v1"
TIMEOUT = 600.0
"""Segundos: un modelo local puede tardar minutos en una respuesta larga."""
MAX_RESPONSE = 32 * 1024 * 1024
"""Bytes de una respuesta: ninguna de verdad se acerca, y una sin fin no debe llenar la memoria."""


def is_local(host: str) -> bool:
    """Si esa máquina es este equipo o está en la red local (por donde no pasa nadie más)."""
    host = host.strip("[]").lower()
    if host in ("localhost", "") or host.endswith((".local", ".localhost", ".lan", ".home", ".internal")):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host  # un nombre suelto («servidor») es de la red local
    return address.is_loopback or address.is_private or address.is_link_local


def unencrypted_remote(base_url: str) -> bool:
    """Si la dirección mandaría la clave y el documento sin cifrar a una máquina de fuera (http:// por internet)."""
    parts = urllib.parse.urlsplit(base_url.strip())
    return parts.scheme.lower() == "http" and not is_local(parts.hostname or "")


def endpoint(base_url: str) -> str:
    """Dirección completa de «chat completions» a partir de la que escribe el usuario."""
    text = base_url.strip()
    if not text.lower().startswith(("http://", "https://")):
        raise AssistantError("setup", "la dirección debe empezar por http:// o https://")
    if unencrypted_remote(text):
        raise AssistantError("setup", "con http:// la clave y el documento viajarían sin cifrar: usa https://")
    parts = urllib.parse.urlsplit(text)
    path = parts.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        path += "/chat/completions"
    # Lo que venga detrás de «?» (la versión de la API en algunos servicios) se queda al final.
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Una redirección llevaría la clave a otro servidor: no se sigue (el error dice a dónde quería ir)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _error_text(exc: urllib.error.HTTPError) -> str:
    try:
        payload = json.loads(exc.read().decode("utf-8", "replace"))
    except Exception:
        return f"HTTP {exc.code}"
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or f"HTTP {exc.code}")
    return str(error or f"HTTP {exc.code}")


class CompatibleAssistant:
    def __init__(self, base_url: str = DEFAULT_URL, api_key: str = "", model: str = "", timeout: float = TIMEOUT):
        self.url = endpoint(base_url or DEFAULT_URL)
        self.model = model.strip()
        if not self.model:
            raise AssistantError("setup", "falta el nombre del modelo")
        self._api_key = api_key.strip()
        self._timeout = timeout
        self._tools = [{"type": "function", "function": {"name": spec["name"], "description": spec["description"],
                                                         "parameters": spec["input_schema"]}}
                       for spec in tool_specs()]
        self.messages: list[dict] = []
        self.reset()

    def reset(self) -> None:
        self.messages = [{"role": "system", "content": SYSTEM_PROMPT}]

    def add_user(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    def add_results(self, outcomes: list[ToolOutcome]) -> None:
        images = []
        for outcome in outcomes:
            text = ("ERROR: " if outcome.is_error else "") + outcome.text
            self.messages.append({"role": "tool", "tool_call_id": outcome.call.id, "content": text})
            if outcome.image is not None:
                images.append((outcome.call, outcome.image))
        # Los mensajes de herramienta solo llevan texto: la imagen va detrás, en uno del usuario.
        for call, image in images:
            data = base64.standard_b64encode(image).decode("ascii")
            self.messages.append({"role": "user", "content": [
                {"type": "text", "text": f"Image returned by {call.name} (call {call.id})."},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{data}"}},
            ]})

    def step(self, on_text: Callable[[str], None], cancelled: Callable[[], bool]) -> Reply:
        body = json.dumps({"model": self.model, "messages": self.messages, "tools": self._tools,
                           "stream": False}).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": f"BlackPDF/{__version__}"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        request = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        try:
            with _opener.open(request, timeout=self._timeout) as response:
                data = response.read(MAX_RESPONSE + 1)
            if len(data) > MAX_RESPONSE:
                raise AssistantError("request", "respuesta demasiado grande")
            payload = json.loads(data.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                target = exc.headers.get("Location", "") if exc.headers else ""
                raise AssistantError("model", f"el servicio redirige a otra dirección: {target[:200]}") from exc
            detail = _error_text(exc)
            if exc.code in (401, 403):
                raise AssistantError("auth", detail) from exc
            if exc.code == 404:
                raise AssistantError("model", detail) from exc
            if exc.code == 429:
                raise AssistantError("limit", detail) from exc
            raise AssistantError("busy" if exc.code >= 500 else "request", detail) from exc
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as exc:
            raise AssistantError("network", str(getattr(exc, "reason", exc))) from exc
        except (ValueError, UnicodeDecodeError) as exc:
            raise AssistantError("request", "la respuesta no es JSON") from exc
        if cancelled():
            raise AssistantError("cancelled")
        try:
            choice = payload["choices"][0]
            message = choice["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise AssistantError("request", "respuesta sin mensaje") from exc
        content = message.get("content") or ""
        if isinstance(content, list):  # algunos servicios devuelven el texto por partes
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        calls = []
        raw_calls = [call for call in (message.get("tool_calls") or []) if isinstance(call, dict)]
        for index, call in enumerate(raw_calls):
            function = call.get("function") or {}
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments or "{}")
                except ValueError:
                    arguments = None  # se devuelve al modelo como entrada no válida
            if not call.get("id") or any(call["id"] == other.id for other in calls):
                call["id"] = f"call_{len(self.messages)}_{index}"  # algunos servicios locales no los dan o los repiten
            call.setdefault("type", "function")
            calls.append(ToolCall(str(call["id"]), str(function.get("name", "")), arguments))
        usage = payload.get("usage") or {}
        reply = Reply(text=content, input_tokens=int(usage.get("prompt_tokens") or 0),
                      output_tokens=int(usage.get("completion_tokens") or 0))
        finish = choice.get("finish_reason")
        if finish == "content_filter":
            reply.stop = "refused"
            return reply
        if finish == "length":
            reply.stop = "truncated"
            if calls:
                return reply  # los argumentos pueden estar cortados: no se ejecuta nada
        stored: dict = {"role": "assistant", "content": content}
        if calls and reply.stop != "truncated":
            stored["tool_calls"] = raw_calls
            reply.calls, reply.stop = calls, "tools"
        if content or "tool_calls" in stored:  # un mensaje vacío del asistente hay servicios que luego lo rechazan
            self.messages.append(stored)
        if content:
            on_text(content)
        return reply
