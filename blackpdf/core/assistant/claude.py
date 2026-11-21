"""Asistente con Claude, a través de la librería oficial de Anthropic.

La conversación es la lista de mensajes de la API de Mensajes, que solo crece: lo que responde el modelo se
guarda tal cual (con sus bloques de razonamiento), porque los modelos actuales comprueban que el historial no
se haya tocado. Las respuestas llegan en streaming, para enseñar el texto según se escribe.
"""

from __future__ import annotations

import base64
from typing import Callable

from .chat import SYSTEM_PROMPT, AssistantError, Reply, ToolCall, ToolOutcome, tool_specs

DEFAULT_MODEL = "claude-opus-5-5"
MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2")
"""Los que se ofrecen en la lista; se puede escribir cualquier otro."""
EFFORTS = ("low", "medium", "high")
FALLBACK_BETA = "server-side-fallback-2026-07-01"
_FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}
"""Modelos que pueden negarse por sus filtros de seguridad y admiten que otro continúe la respuesta."""
_EFFORT_PREFIXES = ("claude-fable-5", "claude-mythos-5", "claude-opus-5", "claude-sonnet-5", "claude-haiku-5",
                    "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-4-6")
_LARGE_OUTPUT = 64000
_SAFE_OUTPUT = 16000
MAX_JSON_RETRIES = 2


class ClaudeAssistant:
    def __init__(self, api_key: str = "", model: str = DEFAULT_MODEL, effort: str = "medium", client=None):
        """Sin `api_key`, la librería busca las credenciales del entorno (ANTHROPIC_API_KEY o un perfil de
        `ant auth login`). `client` es para las pruebas."""
        self.model = model.strip() or DEFAULT_MODEL
        self.effort = effort if effort in EFFORTS else "medium"
        self.messages: list[dict] = []
        self._tools = [{**spec, "eager_input_streaming": True} for spec in tool_specs()]
        self._client = client
        self._api_key = api_key.strip()

    def _connect(self):
        if self._client is None:
            try:
                import anthropic
            except ImportError as exc:
                raise AssistantError("setup", "falta la librería anthropic") from exc
            try:
                self._client = anthropic.Anthropic(api_key=self._api_key) if self._api_key else anthropic.Anthropic()
            except anthropic.AnthropicError as exc:
                raise AssistantError("auth", str(exc)) from exc
        return self._client

    def reset(self) -> None:
        self.messages = []

    def add_user(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    def add_results(self, outcomes: list[ToolOutcome]) -> None:
        """Todos los resultados de un paso van en un solo mensaje (es lo que espera la API)."""
        blocks = []
        for outcome in outcomes:
            block: dict = {"type": "tool_result", "tool_use_id": outcome.call.id, "content": outcome.text}
            if outcome.image is not None:
                data = base64.standard_b64encode(outcome.image).decode("ascii")
                block["content"] = [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}},
                    {"type": "text", "text": outcome.text},
                ]
            if outcome.is_error:
                block["is_error"] = True
            blocks.append(block)
        if blocks:
            self.messages.append({"role": "user", "content": blocks})

    def _request(self) -> dict:
        known = self.model.startswith(_EFFORT_PREFIXES)
        request: dict = {
            "model": self.model,
            "max_tokens": _LARGE_OUTPUT if known else _SAFE_OUTPUT,
            "system": SYSTEM_PROMPT,
            "tools": self._tools,
            "messages": self.messages,
            # Las instrucciones y las herramientas no cambian: se cobran una vez y luego se leen de la caché.
            "cache_control": {"type": "ephemeral"},
        }
        if known:
            request["output_config"] = {"effort": self.effort}
        if self.model in _FALLBACK_MODELS:
            request["betas"] = [FALLBACK_BETA]
            request["fallbacks"] = "default"
        return request

    def step(self, on_text: Callable[[str], None], cancelled: Callable[[], bool]) -> Reply:
        import anthropic

        client = self._connect()
        json_retries = 0
        while True:
            try:
                with client.beta.messages.stream(**self._request()) as stream:
                    for event in stream:
                        if cancelled():
                            raise AssistantError("cancelled")
                        if event.type == "text":
                            on_text(event.text)
                    response = stream.get_final_message()
            except ValueError as exc:
                # Una entrada de herramienta que la librería no ha podido leer: se repite el paso (pocas veces).
                json_retries += 1
                if json_retries > MAX_JSON_RETRIES:
                    raise AssistantError("request", str(exc)) from exc
                continue
            except anthropic.AuthenticationError as exc:
                raise AssistantError("auth", exc.message) from exc
            except anthropic.PermissionDeniedError as exc:
                raise AssistantError("auth", exc.message) from exc
            except anthropic.NotFoundError as exc:
                raise AssistantError("model", exc.message) from exc
            except anthropic.RateLimitError as exc:
                raise AssistantError("limit", exc.message) from exc
            except anthropic.BadRequestError as exc:
                raise AssistantError("request", exc.message) from exc
            except anthropic.APIStatusError as exc:
                raise AssistantError("busy" if exc.status_code >= 500 else "request", exc.message) from exc
            except anthropic.APIConnectionError as exc:
                raise AssistantError("network", str(exc)) from exc
            if response.stop_reason == "pause_turn":
                self.messages.append({"role": "assistant", "content": response.content})
                continue
            return self._reply(response)

    def _reply(self, response) -> Reply:
        text = "".join(block.text for block in response.content if block.type == "text")
        calls = [ToolCall(block.id, block.name, block.input) for block in response.content if block.type == "tool_use"]
        usage = response.usage
        reply = Reply(text=text, input_tokens=getattr(usage, "input_tokens", 0) or 0,
                      output_tokens=getattr(usage, "output_tokens", 0) or 0)
        if response.stop_reason == "refusal":
            # Una negativa puede cortar una herramienta a medias: no se ejecuta nada ni se guarda en el historial.
            details = getattr(response, "stop_details", None)
            reply.stop, reply.detail = "refused", (getattr(details, "explanation", "") or "")
            return reply
        if response.stop_reason == "max_tokens":
            reply.stop = "truncated"
            if calls:
                return reply  # una entrada cortada parece válida y no lo es: no se ejecuta
            self.messages.append({"role": "assistant", "content": response.content})
            return reply
        self.messages.append({"role": "assistant", "content": response.content})
        if calls:
            reply.calls, reply.stop = calls, "tools"
        return reply
