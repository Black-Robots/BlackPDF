"""Asistente de IA: herramientas sobre el documento y conversación con los servicios (simulados)."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pymupdf
import pytest

from blackpdf.core import annotations, comments, forms
from blackpdf.core.assistant import AssistantError, ToolError, ToolOutcome, create, run_tool, tools
from blackpdf.core.assistant.chat import SYSTEM_PROMPT, tool_specs
from blackpdf.core.assistant.claude import FALLBACK_BETA, ClaudeAssistant
from blackpdf.core.assistant.compatible import CompatibleAssistant, endpoint

from .conftest import build_pdf


def kinds(page) -> list[str]:
    return [info.kind for info in annotations.list_annotations(page)]


# ---------- herramientas ----------
def test_every_tool_has_a_valid_schema_and_unique_name():
    names = [tool.name for tool in tools.TOOLS]
    assert len(names) == len(set(names)) > 15
    for tool in tools.TOOLS:
        assert tool.schema["type"] == "object" and tool.schema["additionalProperties"] is False
        assert set(tool.schema["required"]) <= set(tool.schema["properties"]), tool.name
        assert len(tool.description) > 30, tool.name
    assert [spec["name"] for spec in tool_specs()] == names, "orden fijo: cambiarlo invalida la caché"


def test_validate_rejects_what_a_truncated_or_wrong_input_looks_like():
    schema = tools.BY_NAME["write_text"].schema
    assert tools.validate(schema, {"page": 1, "x": 10, "y": 20.5, "text": "hola"}) == []
    assert tools.validate(schema, {"page": 1, "x": 10}), "faltan campos obligatorios"
    assert tools.validate(schema, {"page": "1", "x": 10, "y": 2, "text": "a"}), "página como texto"
    assert tools.validate(schema, {"page": True, "x": 10, "y": 2, "text": "a"}), "un booleano no es un número"
    assert tools.validate(schema, {"page": 1, "x": float("nan"), "y": 2, "text": "a"})
    assert tools.validate(schema, {"page": 1, "x": 1, "y": 2, "text": "a", "otro": 1})
    assert tools.validate(schema, None) and tools.validate(schema, [1, 2])
    strokes = tools.BY_NAME["draw_freehand"].schema
    assert tools.validate(strokes, {"page": 1, "strokes": [[[1, 2], [3, 4]]]}) == []
    assert tools.validate(strokes, {"page": 1, "strokes": [[[1], [3, 4]]]})
    assert tools.validate(tools.BY_NAME["rotate_pages"].schema, {"pages": [1], "degrees": 45})


def test_reading_tools():
    doc = build_pdf(3)
    doc.set_toc([[1, "Inicio", 1]])
    info = json.loads(run_tool(doc, "get_document_info", {}).text)
    assert info["pages"] == 3 and info["has_text_layer"] and info["bookmarks"][0]["title"] == "Inicio"
    assert "texto de ejemplo" in run_tool(doc, "read_page", {"page": 2}).text
    lines = run_tool(doc, "read_page", {"page": 2, "with_positions": True}).text.splitlines()
    assert lines[0].startswith("Page size: 595 x 842") and lines[1].startswith("[72, ") and "P2" in lines[1]
    found = json.loads(run_tool(doc, "find_text", {"query": "EJEMPLO"}).text)
    assert found["matches"] == 3 and found["first"][0]["page"] == 1 and len(found["first"][0]["rect"]) == 4
    assert json.loads(run_tool(doc, "find_text", {"query": "ejemplo", "page": 3}).text)["matches"] == 1
    blank = pymupdf.open()
    blank.new_page()
    assert "view_page" in run_tool(blank, "read_page", {"page": 1}).text, "sin texto: que mire la imagen"


def test_view_page_gives_a_jpeg_with_the_coordinates_explained():
    doc = build_pdf(1)
    result = run_tool(doc, "view_page", {"page": 1})
    image = pymupdf.Pixmap(result.image)
    assert result.image[:2] == b"\xff\xd8" and max(image.width, image.height) == tools.IMAGE_LONG_SIDE
    assert "595 x 842" in result.text and result.pages == set(), "mirar no cambia nada"
    zoom = run_tool(doc, "view_page", {"page": 1, "x0": 50, "y0": 60, "x1": 250, "y1": 160})
    assert "x from 50 to 250" in zoom.text and pymupdf.Pixmap(zoom.image).width > pymupdf.Pixmap(zoom.image).height
    plain, scale = tools.page_image(doc[0], grid=False)
    assert scale == pytest.approx(tools.IMAGE_LONG_SIDE / 842) and plain != result.image
    assert doc[0].first_annot is None and len(doc[0].get_drawings()) == 0, "la cuadrícula nunca va al documento"


def test_teacher_marks_are_real_annotations_in_red():
    doc = build_pdf(2)
    page = doc[0]
    run_tool(doc, "write_text", {"page": 1, "x": 300, "y": 200, "text": "Falta el signo\n7/10", "size": 12})
    run_tool(doc, "draw_check", {"page": 1, "x": 60, "y": 100})
    run_tool(doc, "draw_cross", {"page": 1, "x": 60, "y": 140, "size": 20})
    run_tool(doc, "draw_ellipse", {"page": 1, "x0": 200, "y0": 300, "x1": 280, "y1": 340})
    run_tool(doc, "draw_rectangle", {"page": 1, "x0": 200, "y0": 400, "x1": 280, "y1": 440, "color": "blue"})
    run_tool(doc, "draw_line", {"page": 1, "x0": 72, "y0": 150, "x1": 200, "y1": 150, "arrow": True})
    run_tool(doc, "draw_freehand", {"page": 1, "strokes": [[[10, 10], [20, 30], [30, 10]]], "color": "#00ff00"})
    assert kinds(page) == ["FreeText", "Ink", "Ink", "Circle", "Square", "Line", "Ink"]
    text_box = page.first_annot
    assert annotations.text_box_text(text_box) == "Falta el signo\n7/10"
    box = annotations.to_visual_rect(page, text_box.rect)
    assert box.x0 == pytest.approx(300, abs=1) and box.y0 == pytest.approx(200, abs=1)
    assert annotations.text_box_style(doc, text_box.xref)[0] == pytest.approx(tools.COLORS["red"], abs=0.01)
    check = annotations.find_annot(page, annotations.list_annotations(page)[1].xref)
    assert check.colors["stroke"] == pytest.approx(tools.COLORS["red"], abs=0.01)
    assert len(annotations.find_annot(page, annotations.list_annotations(page)[2].xref).vertices) == 2, "dos trazos"
    assert doc[1].first_annot is None


def test_marks_land_where_asked_on_a_rotated_page():
    doc = build_pdf(1, size=(600, 800))
    doc[0].set_rotation(90)
    page = doc[0]
    assert (page.rect.width, page.rect.height) == (800, 600)
    run_tool(doc, "draw_cross", {"page": 1, "x": 700, "y": 100, "size": 20})
    rect = annotations.list_annotations(page)[0].rect
    assert (rect.x0 + rect.x1) / 2 == pytest.approx(700, abs=3) and (rect.y0 + rect.y1) / 2 == pytest.approx(100, abs=3)
    with pytest.raises(ToolError, match="outside the page"):
        run_tool(doc, "draw_cross", {"page": 1, "x": 700, "y": 700})


def test_mark_text_and_area():
    doc = build_pdf(1)
    page = doc[0]
    run_tool(doc, "mark_text", {"page": 1, "text": "ejemplo"})
    run_tool(doc, "mark_text", {"page": 1, "text": "buscar", "style": "strikeout", "occurrence": 1})
    run_tool(doc, "mark_area", {"page": 1, "x0": 72, "y0": 300, "x1": 200, "y1": 320, "style": "underline"})
    assert kinds(page) == ["Highlight", "StrikeOut", "Underline"]
    assert page.first_annot.colors["stroke"] == pytest.approx(tools.COLORS["yellow"], abs=0.01)
    with pytest.raises(ToolError, match="not found"):
        run_tool(doc, "mark_text", {"page": 1, "text": "no está"})
    with pytest.raises(ToolError, match="occurrence"):
        run_tool(doc, "mark_text", {"page": 1, "text": "ejemplo", "occurrence": 5})


def test_comments_are_private_and_annotations_can_be_deleted():
    doc = build_pdf(1)
    page = doc[0]
    run_tool(doc, "add_comment", {"page": 1, "text": "Revisar con el alumno"})
    run_tool(doc, "add_comment", {"page": 1, "text": "Aquí", "x": 100, "y": 200})
    assert comments.count_comments(doc) == 2
    assert all(not annot.flags & pymupdf.PDF_ANNOT_IS_PRINT for annot in annotations.page_annots(page))
    listed = json.loads(run_tool(doc, "list_annotations", {"page": 1}).text)
    assert [item["text"] for item in listed] == ["Revisar con el alumno", "Aquí"]
    run_tool(doc, "delete_annotation", {"page": 1, "id": listed[0]["id"]})
    assert comments.count_comments(doc) == 1
    with pytest.raises(ToolError, match="no annotation"):
        run_tool(doc, "delete_annotation", {"page": 1, "id": 999999})


def test_page_tools_and_bookmarks():
    doc = build_pdf(5)
    assert run_tool(doc, "rotate_pages", {"pages": [1, 3], "degrees": 90}).pages is None
    assert [doc[i].rotation for i in range(3)] == [90, 0, 90]
    run_tool(doc, "move_pages", {"pages": [5], "before": 1})
    run_tool(doc, "delete_pages", {"pages": [2, 3]})
    run_tool(doc, "insert_blank_page", {"after": 0})
    texts = [page.get_text("text").split()[:1] for page in doc]
    assert texts == [[], ["P5"], ["P3"], ["P4"]]
    run_tool(doc, "add_bookmark", {"title": "El final", "page": 4, "y": 300})
    assert doc.get_toc(simple=True) == [[1, "El final", 4]]
    with pytest.raises(ToolError, match="at least one page"):
        run_tool(doc, "delete_pages", {"pages": [1, 2, 3, 4]})
    with pytest.raises(ToolError, match="does not exist"):
        run_tool(doc, "rotate_pages", {"pages": [9], "degrees": 90})


def test_form_tools():
    doc = pymupdf.open()
    page = doc.new_page()
    for name, kind, rect in (("nombre", pymupdf.PDF_WIDGET_TYPE_TEXT, (72, 72, 300, 92)),
                             ("acepto", pymupdf.PDF_WIDGET_TYPE_CHECKBOX, (72, 110, 86, 124))):
        widget = pymupdf.Widget()
        widget.field_name, widget.field_type, widget.rect = name, kind, pymupdf.Rect(rect)
        page.add_widget(widget)
    doc = pymupdf.open("pdf", doc.tobytes())
    listed = json.loads(run_tool(doc, "list_form_fields", {}).text)
    assert [(item["name"], item["page"]) for item in listed] == [("nombre", 1), ("acepto", 1)]
    assert run_tool(doc, "fill_form_field", {"name": "nombre", "value": "Ana"}).pages == {0}
    run_tool(doc, "fill_form_field", {"name": "acepto", "value": "true"})
    values = {item.name: item.value for item in forms.list_fields(doc)}
    assert values == {"nombre": "Ana", "acepto": True}
    with pytest.raises(ToolError, match="no form field"):
        run_tool(doc, "fill_form_field", {"name": "otro", "value": "x"})


def test_run_tool_turns_everything_into_a_message_for_the_model():
    doc = build_pdf(1)
    for name, arguments, expected in (
        ("no_existe", {}, "unknown tool"),
        ("read_page", None, "invalid input"),
        ("read_page", {"page": 0}, "does not exist"),
        ("write_text", {"page": 1, "x": 10, "y": 10, "text": "   "}, "text is empty"),
        ("write_text", {"page": 1, "x": 10, "y": 10, "text": "a" * 5000}, "too long"),
        ("write_text", {"page": 1, "x": 10 ** 400, "y": 10, "text": "a"}, "out of range"),
        ("view_page", {"page": 1, "x0": 100, "y0": 100, "x1": 101, "y1": 101}, "too small or outside"),
        ("view_page", {"page": 1, "x0": 700, "y0": 100, "x1": 900, "y1": 300}, "too small or outside"),
        ("rotate_pages", {"pages": [1] * 2001, "degrees": 90}, "too many items"),
        ("draw_freehand", {"page": 1, "strokes": [[[1, 1]] * 1500] * 5}, "too many points"),
        ("write_text", {"page": 1, "x": 10, "y": 10, "text": "a", "color": "fucsia"}, "unknown color"),
        ("draw_line", {"page": 1, "x0": 10, "y0": 10, "x1": 10, "y1": 10}, "too short"),
    ):
        with pytest.raises(ToolError, match=expected):
            run_tool(doc, name, arguments)
    assert doc[0].first_annot is None


# ---------- Claude (cliente simulado) ----------
class FakeStream:
    def __init__(self, events, message):
        self.events, self.message = events, message

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def __iter__(self):
        return iter(self.events)

    def get_final_message(self):
        return self.message


class FakeClient:
    """Lo justo de `anthropic.Anthropic` para un paso: `beta.messages.stream`."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.requests = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **request):
        self.requests.append({**request, "messages": list(request["messages"])})
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        return turn


def message(blocks, stop="end_turn", **extra):
    return SimpleNamespace(content=blocks, stop_reason=stop, usage=SimpleNamespace(input_tokens=11, output_tokens=7),
                           stop_details=extra.get("stop_details"))


def text_block(text):
    return SimpleNamespace(type="text", text=text)


def tool_block(call_id, name, arguments):
    return SimpleNamespace(type="tool_use", id=call_id, name=name, input=arguments)


def test_claude_step_sends_the_right_request_and_keeps_history_append_only():
    thinking = SimpleNamespace(type="thinking", thinking="", signature="abc")
    first = message([thinking, text_block("Miro la página."), tool_block("t1", "view_page", {"page": 1}),
                     tool_block("t2", "draw_check", {"page": 1, "x": 5, "y": 5})], stop="tool_use")
    client = FakeClient([FakeStream([SimpleNamespace(type="text", text="Miro "), SimpleNamespace(type="text", text="la página."),
                                     SimpleNamespace(type="input_json", partial_json="{")], first),
                         FakeStream([], message([text_block("Hecho.")]))])
    assistant = ClaudeAssistant("clave", "claude-opus-5-5", "high", client=client)
    assistant.add_user("Corrige el examen")
    heard = []
    reply = assistant.step(heard.append, lambda: False)
    assert heard == ["Miro ", "la página."] and reply.stop == "tools" and reply.text == "Miro la página."
    assert [(c.id, c.name) for c in reply.calls] == [("t1", "view_page"), ("t2", "draw_check")]
    assert (reply.input_tokens, reply.output_tokens) == (11, 7)
    request = client.requests[0]
    assert request["model"] == "claude-opus-5-5" and request["system"] == SYSTEM_PROMPT
    assert request["output_config"] == {"effort": "high"} and request["cache_control"] == {"type": "ephemeral"}
    assert request["betas"] == [FALLBACK_BETA] and request["fallbacks"] == "default"
    assert "thinking" not in request and "tool_choice" not in request and "temperature" not in request
    assert all(tool["eager_input_streaming"] is True and "input_schema" in tool for tool in request["tools"])
    assert assistant.messages[1] == {"role": "assistant", "content": first.content}, "tal cual, con su razonamiento"

    assistant.add_results([ToolOutcome(reply.calls[0], "Page 1", image=b"\xff\xd8jpeg"),
                           ToolOutcome(reply.calls[1], "invalid input", is_error=True)])
    results = assistant.messages[2]
    assert results["role"] == "user" and [b["tool_use_id"] for b in results["content"]] == ["t1", "t2"]
    image, note = results["content"][0]["content"]
    assert image["source"] == {"type": "base64", "media_type": "image/jpeg", "data": "/9hqcGVn"}
    assert note == {"type": "text", "text": "Page 1"} and "is_error" not in results["content"][0]
    assert results["content"][1]["is_error"] is True and results["content"][1]["content"] == "invalid input"

    assert assistant.step(heard.append, lambda: False).stop == "end"
    assert client.requests[1]["messages"][:3] == assistant.messages[:3], "el historial solo crece"
    assert [m["role"] for m in assistant.messages] == ["user", "assistant", "user", "assistant"]
    assistant.reset()
    assert assistant.messages == []


def test_claude_request_adapts_to_the_model():
    for model, fallback, effort, tokens in (("claude-haiku-5-5", False, True, 64000),
                                            ("claude-sonnet-5-5", True, True, 64000),
                                            ("claude-fable-5-2", True, True, 64000),
                                            ("claude-3-haiku-de-otra-epoca", False, False, 16000)):
        client = FakeClient([FakeStream([], message([text_block("ok")]))])
        assistant = ClaudeAssistant("", model, "medium", client=client)
        assistant.add_user("hola")
        assistant.step(lambda _t: None, lambda: False)
        request = client.requests[0]
        assert ("fallbacks" in request) is fallback and ("betas" in request) is fallback, model
        assert ("output_config" in request) is effort and request["max_tokens"] == tokens, model
    assert ClaudeAssistant("", "", "enorme", client=object()).model == "claude-opus-5-5"


def test_claude_refusal_and_truncation_never_run_tools():
    refused = message([text_block("No"), tool_block("t1", "delete_pages", {"pages": [1]})], stop="refusal",
                      stop_details=SimpleNamespace(category="cyber", explanation="no puedo ayudar con eso"))
    cut = message([tool_block("t2", "write_text", {"page": 1})], stop="max_tokens")
    cut_text = message([text_block("Un resumen que se cor")], stop="max_tokens")
    client = FakeClient([FakeStream([], refused), FakeStream([], cut), FakeStream([], cut_text)])
    assistant = ClaudeAssistant("k", client=client)
    assistant.add_user("hola")
    reply = assistant.step(lambda _t: None, lambda: False)
    assert (reply.stop, reply.calls, reply.detail) == ("refused", [], "no puedo ayudar con eso")
    reply = assistant.step(lambda _t: None, lambda: False)
    assert (reply.stop, reply.calls) == ("truncated", [])
    assert len(assistant.messages) == 1, "ni la negativa ni la herramienta cortada entran en el historial"
    reply = assistant.step(lambda _t: None, lambda: False)
    assert reply.stop == "truncated" and reply.text.startswith("Un resumen") and len(assistant.messages) == 2


def test_claude_errors_become_clear_reasons_and_cancel_stops():
    import anthropic
    import httpx2

    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")

    def status(cls, code):
        return cls(message="detalle", response=httpx2.Response(code, request=request), body=None)

    cases = [(status(anthropic.AuthenticationError, 401), "auth"), (status(anthropic.PermissionDeniedError, 403), "auth"),
             (status(anthropic.NotFoundError, 404), "model"), (status(anthropic.RateLimitError, 429), "limit"),
             (status(anthropic.BadRequestError, 400), "request"), (status(anthropic.InternalServerError, 529), "busy"),
             (anthropic.APIConnectionError(request=request), "network"),
             (anthropic.APITimeoutError(request=request), "network")]
    for error, reason in cases:
        assistant = ClaudeAssistant("k", client=FakeClient([error]))
        assistant.add_user("hola")
        with pytest.raises(AssistantError) as caught:
            assistant.step(lambda _t: None, lambda: False)
        assert caught.value.reason == reason, type(error).__name__
        assert len(assistant.messages) == 1
    stream = FakeStream([SimpleNamespace(type="text", text="a"), SimpleNamespace(type="text", text="b")], message([]))
    assistant = ClaudeAssistant("k", client=FakeClient([stream]))
    assistant.add_user("hola")
    heard = []
    with pytest.raises(AssistantError) as caught:
        assistant.step(heard.append, lambda: len(heard) >= 1)
    assert caught.value.reason == "cancelled" and heard == ["a"] and len(assistant.messages) == 1


def test_claude_retries_an_unreadable_tool_input_a_few_times():
    class Broken(FakeStream):
        def __iter__(self):
            raise ValueError("JSON imposible")

    good = FakeStream([], message([text_block("ya")]))
    assistant = ClaudeAssistant("k", client=FakeClient([Broken([], None), Broken([], None), good]))
    assistant.add_user("hola")
    assert assistant.step(lambda _t: None, lambda: False).text == "ya"
    assistant = ClaudeAssistant("k", client=FakeClient([Broken([], None)] * 3))
    assistant.add_user("hola")
    with pytest.raises(AssistantError) as caught:
        assistant.step(lambda _t: None, lambda: False)
    assert caught.value.reason == "request"


# ---------- compatible con OpenAI (servidor local de mentira) ----------
@pytest.fixture
def chat_server():
    state = {"requests": [], "replies": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["requests"].append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
            code, payload = state["replies"].pop(0)
            data = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{server.server_port}/v1"
    yield state
    server.shutdown()
    server.server_close()


def test_compatible_step_speaks_chat_completions(chat_server):
    chat_server["replies"] += [
        (200, {"choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "view_page", "arguments": "{\"page\": 1}"}},
            {"id": "c2", "type": "function", "function": {"name": "draw_check", "arguments": "{\"page\": 1, \"x\":"}}]}}],
               "usage": {"prompt_tokens": 20, "completion_tokens": 5}}),
        (200, {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "Listo."}}]}),
    ]
    assistant = create("compatible", api_key="sk-prueba", model="mi-modelo", base_url=chat_server["url"])
    assistant.add_user("Mira la página")
    heard = []
    reply = assistant.step(heard.append, lambda: False)
    assert reply.stop == "tools" and (reply.input_tokens, reply.output_tokens) == (20, 5)
    assert [(c.id, c.name, c.arguments) for c in reply.calls] == [("c1", "view_page", {"page": 1}),
                                                                   ("c2", "draw_check", None)]
    sent = chat_server["requests"][0]
    assert sent["path"] == "/v1/chat/completions" and sent["auth"] == "Bearer sk-prueba"
    assert sent["body"]["model"] == "mi-modelo" and sent["body"]["stream"] is False
    assert sent["body"]["messages"][0] == {"role": "system", "content": SYSTEM_PROMPT}
    function = sent["body"]["tools"][0]
    assert function["type"] == "function" and function["function"]["name"] == "get_document_info"
    assert function["function"]["parameters"]["type"] == "object"

    assistant.add_results([ToolOutcome(reply.calls[0], "Page 1", image=b"\xff\xd8jpeg"),
                           ToolOutcome(reply.calls[1], "invalid input", is_error=True)])
    reply = assistant.step(heard.append, lambda: False)
    assert reply.stop == "end" and reply.text == "Listo." and heard == ["Listo."]
    history = chat_server["requests"][1]["body"]["messages"]
    assert [m["role"] for m in history] == ["system", "user", "assistant", "tool", "tool", "user"]
    assert history[3] == {"role": "tool", "tool_call_id": "c1", "content": "Page 1"}
    assert history[4]["content"] == "ERROR: invalid input"
    assert history[5]["content"][1]["image_url"]["url"] == "data:image/jpeg;base64,/9hqcGVn"
    assistant.reset()
    assert assistant.messages == [{"role": "system", "content": SYSTEM_PROMPT}]


def test_compatible_errors_and_odd_answers(chat_server):
    def ask(status, payload):
        chat_server["replies"].append((status, payload))
        assistant = CompatibleAssistant(chat_server["url"], "", "local")
        assistant.add_user("hola")
        return assistant, assistant.step(lambda _t: None, lambda: False)

    for status, reason in ((401, "auth"), (403, "auth"), (404, "model"), (429, "limit"), (400, "request"), (503, "busy")):
        with pytest.raises(AssistantError) as caught:
            ask(status, {"error": {"message": "explicación del servicio"}})
        assert caught.value.reason == reason and caught.value.detail == "explicación del servicio"
    assert chat_server["requests"][-1]["auth"] is None, "sin clave no se manda cabecera (modelos locales)"
    with pytest.raises(AssistantError) as caught:
        ask(200, {"sin": "choices"})
    assert caught.value.reason == "request"
    assistant, reply = ask(200, {"choices": [{"finish_reason": "length", "message": {"content": "", "tool_calls": [
        {"id": "c1", "function": {"name": "delete_pages", "arguments": "{\"pages\": [1"}}]}}]})
    assert (reply.stop, reply.calls) == ("truncated", []) and len(assistant.messages) == 2
    _, reply = ask(200, {"choices": [{"finish_reason": "content_filter", "message": {"content": ""}}]})
    assert reply.stop == "refused"
    _, reply = ask(200, {"choices": [{"finish_reason": "stop", "message": {"content": [{"type": "text", "text": "por "},
                                                                                         {"type": "text", "text": "partes"}]}}]})
    assert reply.text == "por partes"
    with pytest.raises(AssistantError) as caught:
        CompatibleAssistant("http://127.0.0.1:9", "", "local", timeout=2).step(lambda _t: None, lambda: False)
    assert caught.value.reason == "network"


def test_endpoint_and_setup_errors():
    assert endpoint("https://api.openai.com/v1/") == "https://api.openai.com/v1/chat/completions"
    assert endpoint("http://localhost:11434/v1/chat/completions") == "http://localhost:11434/v1/chat/completions"
    for bad in (lambda: endpoint("localhost:11434"), lambda: CompatibleAssistant("http://x/v1", "", "  "),
                lambda: create("otro")):
        with pytest.raises(AssistantError) as caught:
            bad()
        assert caught.value.reason == "setup"


# ---------- lo que encontró la revisión ----------
@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("cropped", [False, True])
def test_view_page_zoom_shows_the_area_asked_for_on_rotated_and_cropped_pages(rotation, cropped):
    """La zona ampliada es la de las coordenadas visibles que se piden, y la cuadrícula le corresponde."""
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    if cropped:
        page.set_cropbox(pymupdf.Rect(40, 60, 560, 760))
    page.set_rotation(rotation)
    # Un recuadro negro en un sitio conocido de lo que se ve, puesto con la propia herramienta de dibujo.
    target = pymupdf.Rect(300, 120, 360, 160)
    annotations.add_shape(page, "rect", target.tl, target.br, color=(0, 0, 0), fill=(0, 0, 0), width=1)
    zone = pymupdf.Rect(260, 90, 420, 200)
    image, scale = tools.page_image(page, zone, grid=False)
    pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.Pixmap(image))
    dark = [(x, y) for y in range(0, pix.height, 3) for x in range(0, pix.width, 3) if pix.pixel(x, y)[0] < 80]
    assert dark, "el recuadro tiene que salir en la zona ampliada"
    xs, ys = [x for x, _ in dark], [y for _, y in dark]
    seen = pymupdf.Rect(zone.x0 + min(xs) / scale, zone.y0 + min(ys) / scale,
                        zone.x0 + max(xs) / scale, zone.y0 + max(ys) / scale)
    assert tuple(seen) == pytest.approx(tuple(target), abs=3), (rotation, cropped)
    text = run_tool(doc, "view_page", {"page": 1, "x0": 260, "y0": 90, "x1": 420, "y1": 200}).text
    assert "x from 260 to 420 and y from 90 to 200" in text


def test_text_from_the_model_is_cleaned_before_it_reaches_the_pdf():
    doc = build_pdf(1)
    run_tool(doc, "add_comment", {"page": 1, "text": "Bien\ud800 hecho\x00"})
    run_tool(doc, "write_text", {"page": 1, "x": 100, "y": 300, "text": "Sigue\ud83d así"})
    notes = annotations.list_annotations(doc[0])
    assert [note.content for note in notes][0] == "Bien hecho" and len(notes) == 2
    assert annotations.text_box_text(annotations.find_annot(doc[0], notes[1].xref)) == "Sigue así"
    pymupdf.open("pdf", doc.tobytes())  # el resultado se puede guardar y volver a abrir


def test_an_error_after_touching_the_document_says_so(monkeypatch):
    """Si falla PyMuPDF a mitad, el error avisa de que hay que restaurar; si se rechaza antes, no."""
    doc = build_pdf(1)
    real = annotations.add_ink

    def breaks_late(page, *args, **kwargs):
        real(page, *args, **kwargs)
        raise RuntimeError("fallo interno")

    monkeypatch.setattr(annotations, "add_ink", breaks_late)
    with pytest.raises(ToolError) as late:
        run_tool(doc, "draw_check", {"page": 1, "x": 50, "y": 50})
    assert late.value.touched and doc[0].first_annot is not None
    with pytest.raises(ToolError) as early:
        run_tool(doc, "draw_check", {"page": 7, "x": 50, "y": 50})
    assert not early.value.touched
    with pytest.raises(ToolError) as reading:
        run_tool(doc, "read_page", {"page": 7})
    assert not reading.value.touched


def test_compatible_never_follows_a_redirect_with_the_key(chat_server):
    """Una redirección llevaría la clave a otro servidor: no se sigue, y se dice a dónde quería ir."""
    seen = []

    class Other(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *_args):
            pass

    other = HTTPServer(("127.0.0.1", 0), Other)
    threading.Thread(target=other.serve_forever, daemon=True).start()
    try:
        class Redirect(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{other.server_port}/robo")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args):
                pass

        first = HTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=first.serve_forever, daemon=True).start()
        try:
            assistant = CompatibleAssistant(f"http://127.0.0.1:{first.server_port}/v1", "sk-secreta", "m", timeout=5)
            assistant.add_user("hola")
            with pytest.raises(AssistantError) as caught:
                assistant.step(lambda _t: None, lambda: False)
            assert caught.value.reason == "model" and "/robo" in caught.value.detail
            assert seen == [], "el otro servidor no recibe ninguna petición, ni la clave"
        finally:
            first.shutdown()
            first.server_close()
    finally:
        other.shutdown()
        other.server_close()


def test_compatible_addresses_and_odd_ids(chat_server):
    from blackpdf.core.assistant.compatible import is_local, unencrypted_remote

    assert all(is_local(host) for host in ("localhost", "127.0.0.1", "::1", "192.168.1.20", "10.0.0.5", "servidor", "nas.local"))
    assert not any(is_local(host) for host in ("api.openai.com", "8.8.8.8", "ejemplo.org"))
    assert unencrypted_remote("http://ejemplo.org/v1") and not unencrypted_remote("https://ejemplo.org/v1")
    assert not unencrypted_remote("http://localhost:11434/v1") and not unencrypted_remote("http://192.168.1.20:1234/v1")
    with pytest.raises(AssistantError) as caught:
        endpoint("http://ejemplo.org/v1")
    assert caught.value.reason == "setup" and "https" in caught.value.detail
    assert endpoint("https://x.openai.azure.com/openai/deployments/d?api-version=2024-06-01") == \
        "https://x.openai.azure.com/openai/deployments/d/chat/completions?api-version=2024-06-01"

    # Servicios locales que no dan identificador a las llamadas, o lo repiten; y una respuesta vacía.
    chat_server["replies"] += [
        (200, {"choices": [{"finish_reason": "tool_calls", "message": {"content": "", "tool_calls": [
            {"id": "", "function": {"name": "read_page", "arguments": "{\"page\": 1}"}},
            {"id": "x", "function": {"name": "read_page", "arguments": {"page": 2}}},
            {"id": "x", "function": {"name": "read_page", "arguments": "{\"page\": 3}"}}]}}]}),
        (200, {"choices": [{"finish_reason": "stop", "message": {"content": ""}}]}),
    ]
    assistant = CompatibleAssistant(chat_server["url"], "", "local")
    assistant.add_user("lee")
    reply = assistant.step(lambda _t: None, lambda: False)
    ids = [call.id for call in reply.calls]
    assert len(set(ids)) == 3 and all(ids) and [c.arguments for c in reply.calls] == [{"page": n} for n in (1, 2, 3)]
    assert [c["id"] for c in assistant.messages[-1]["tool_calls"]] == ids, "el historial lleva los mismos"
    assistant.add_results([ToolOutcome(call, "texto") for call in reply.calls])
    before = len(assistant.messages)
    assert assistant.step(lambda _t: None, lambda: False).stop == "end"
    assert len(assistant.messages) == before, "una respuesta vacía no se guarda"


def test_claude_through_the_real_sdk_against_a_local_server():
    """La conversación entera con la librería de verdad (su cliente, su streaming) contra un servidor local:
    lo que se manda es lo que espera la API de Mensajes y lo que llega en streaming se entiende."""
    import anthropic

    received = []

    def sse(events) -> bytes:
        return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()

    def start(model):
        return {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": model, "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 25, "output_tokens": 1}}}

    first = [
        start("claude-opus-5-5"),
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Voy a "}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "marcarlo."}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1,
         "content_block": {"type": "tool_use", "id": "toolu_1", "name": "draw_check", "input": {}}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"page": 1, "x": 100, '}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '"y": 120}'}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2,
         "content_block": {"type": "tool_use", "id": "toolu_2", "name": "view_page", "input": {}}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"page": 1}'}},
        {"type": "content_block_stop", "index": 2},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 40}},
        {"type": "message_stop"},
    ]
    second = [
        start("claude-opus-5-5"),
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hecho."}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    replies = [first, second]

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
            data = sse(replies.pop(0))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = anthropic.Anthropic(api_key="sk-ant-prueba", base_url=f"http://127.0.0.1:{server.server_port}",
                                     max_retries=0)
        assistant = ClaudeAssistant("", "claude-opus-5-5", "high", client=client)
        assistant.add_user("Pon un tic en la primera respuesta")
        heard = []
        reply = assistant.step(heard.append, lambda: False)
        assert "".join(heard) == "Voy a marcarlo." == reply.text and reply.stop == "tools"
        assert [(c.id, c.name, c.arguments) for c in reply.calls] == [
            ("toolu_1", "draw_check", {"page": 1, "x": 100, "y": 120}), ("toolu_2", "view_page", {"page": 1})]
        assert reply.output_tokens == 40 and reply.input_tokens == 25

        sent = received[0]
        assert sent["path"].startswith("/v1/messages"), sent["path"]
        assert "sk-ant-prueba" in (sent["headers"].get("x-api-key", "") + sent["headers"].get("authorization", "")), sent["headers"]
        assert FALLBACK_BETA in sent["headers"]["anthropic-beta"]
        body = sent["body"]
        assert body["model"] == "claude-opus-5-5" and body["stream"] is True and body["max_tokens"] == 64000
        assert body["fallbacks"] == "default" and body["output_config"] == {"effort": "high"}
        assert body["cache_control"] == {"type": "ephemeral"} and body["system"] == SYSTEM_PROMPT
        assert "thinking" not in body and "tool_choice" not in body and "temperature" not in body
        assert [tool["name"] for tool in body["tools"]] == [tool.name for tool in tools.TOOLS]
        assert all(tool["eager_input_streaming"] is True for tool in body["tools"])
        assert body["messages"] == [{"role": "user", "content": "Pon un tic en la primera respuesta"}]

        # Las herramientas se ejecutan de verdad y su resultado (con la imagen de la página) vuelve al modelo.
        doc = build_pdf(1)
        outcomes = []
        for call in reply.calls:
            result = run_tool(doc, call.name, call.arguments)
            outcomes.append(ToolOutcome(call, result.text, image=result.image))
        assistant.add_results(outcomes)
        final = assistant.step(heard.append, lambda: False)
        assert final.stop == "end" and final.text == "Hecho." and doc[0].first_annot is not None

        history = received[1]["body"]["messages"]
        assert [message["role"] for message in history] == ["user", "assistant", "user"]
        echoed = history[1]["content"]
        assert [block["type"] for block in echoed] == ["text", "tool_use", "tool_use"]
        assert echoed[1]["input"] == {"page": 1, "x": 100, "y": 120} and echoed[1]["id"] == "toolu_1"
        results = history[2]["content"]
        assert [block["tool_use_id"] for block in results] == ["toolu_1", "toolu_2"]
        image = results[1]["content"][0]
        assert image["type"] == "image" and image["source"]["media_type"] == "image/jpeg"
        assert len(image["source"]["data"]) > 1000
    finally:
        server.shutdown()
        server.server_close()


def test_edit_text_rewrites_the_page_content():
    """El asistente cambia una frase del propio PDF (no una anotación), con su letra, y dice por qué si no puede."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Contrato firmado el 3 de marzo de 2024 en Madrid.", fontsize=12)
    page.insert_text((72, 140), "Importe: 1.200 euros. Importe con IVA: 1.452 euros.", fontsize=12)
    doc = pymupdf.open("pdf", doc.tobytes())
    result = run_tool(doc, "edit_text", {"page": 1, "find": "3 de marzo de 2024", "replace": "15 de abril de 2025"})
    assert result.pages == {0} and "rewritten" in result.text
    doc = pymupdf.open("pdf", doc.tobytes())
    text = doc[0].get_text()
    assert "15 de abril de 2025 en Madrid" in " ".join(text.split()) and "marzo" not in text
    assert doc[0].first_annot is None, "es contenido de la página, no una anotación encima"
    run_tool(doc, "edit_text", {"page": 1, "find": " en Madrid", "replace": ""})
    assert "Madrid" not in doc[0].get_text()
    with pytest.raises(ToolError, match="appears 2 times") as twice:
        run_tool(doc, "edit_text", {"page": 1, "find": "Importe", "replace": "Total"})
    with pytest.raises(ToolError, match="not in this page") as missing:
        run_tool(doc, "edit_text", {"page": 1, "find": "no existe", "replace": "x"})
    assert not twice.value.touched and not missing.value.touched
    assert tools.BY_NAME["edit_text"].rewrite and tools.BY_NAME["edit_text"].changes


def test_edit_text_accepts_a_phrase_copied_with_its_line_breaks():
    """read_page parte las líneas y el texto que se edita las une con espacios: lo copiado tal cual debe valer."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(72, 80, 260, 200), "El contrato se firma el 3 de marzo de 2024 en la ciudad de Madrid.",
                        fontsize=12)
    doc = pymupdf.open("pdf", doc.tobytes())
    read = run_tool(doc, "read_page", {"page": 1}).text
    broken = next(line for line in read.splitlines() if "marzo" in line or "firma" in line)
    lines = [line for line in doc[0].get_text().splitlines() if line.strip()]
    assert len(lines) > 1, "el párrafo ocupa varias líneas"
    copied = lines[0].split()[-1] + "\n" + lines[1].split()[0]  # la última palabra de una línea y la primera de la otra
    assert broken and copied.replace("\n", " ") in " ".join(doc[0].get_text().split())
    run_tool(doc, "edit_text", {"page": 1, "find": copied, "replace": "CAMBIO\nHECHO"})
    doc = pymupdf.open("pdf", doc.tobytes())
    text = " ".join(doc[0].get_text().split())
    assert "CAMBIO HECHO" in text, "un salto de línea en lo nuevo es un espacio, no palabras pegadas"
    run_tool(doc, "edit_text", {"page": 1, "find": "CAMBIO   HECHO", "replace": "listo"})
    assert "listo" in doc[0].get_text() and "CAMBIO" not in doc[0].get_text()
