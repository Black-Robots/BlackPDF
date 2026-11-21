"""Asistente de IA sobre el documento abierto: herramientas, conversación y servicios."""

from .chat import SYSTEM_PROMPT, Assistant, AssistantError, Reply, ToolCall, ToolOutcome
from .tools import TOOLS, Tool, ToolError, ToolResult, run_tool

PROVIDERS = ("claude", "compatible")


def create(provider: str, api_key: str = "", model: str = "", base_url: str = "", effort: str = "medium") -> Assistant:
    """El asistente del servicio elegido: «claude» o «compatible» (API de OpenAI, también modelos locales)."""
    if provider == "claude":
        from .claude import ClaudeAssistant

        return ClaudeAssistant(api_key, model, effort)
    if provider == "compatible":
        from .compatible import CompatibleAssistant

        return CompatibleAssistant(base_url, api_key, model)
    raise AssistantError("setup", "no hay ningún asistente configurado")


__all__ = ["PROVIDERS", "SYSTEM_PROMPT", "TOOLS", "Assistant", "AssistantError", "Reply", "Tool", "ToolCall",
           "ToolError", "ToolOutcome", "ToolResult", "create", "run_tool"]
