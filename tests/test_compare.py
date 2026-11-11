"""Comparar dos versiones de un PDF: páginas emparejadas, texto palabra a palabra y cambios visuales."""

from __future__ import annotations

import io
import pickle

import pymupdf
import pytest

from blackpdf.core import compare
from blackpdf.core.compare import (
    ADDED,
    CHANGED,
    PAGE_ADDED,
    PAGE_REMOVED,
    PAGE_ROTATED,
    REMOVED,
    VISUAL,
    compare_documents,
)
from blackpdf.core.errors import PasswordRequiredError
from blackpdf.core.text import page_words

CLAUSE = ("El arrendatario pagará una renta mensual de 1.200 euros durante los doce meses del contrato. "
          "La fianza equivale a dos mensualidades y se devolverá al terminar si la vivienda está en buen estado. ")


def clause(number: int) -> str:
    return f"Cláusula {number}. " + CLAUSE * 2 + f"Fin de la cláusula {number}."


def build(texts, width=450, size=(595, 842), image_gray=None, rotate=0, drawing=None) -> pymupdf.Document:
    doc = pymupdf.open()
    for text in texts:
        page = doc.new_page(width=size[0], height=size[1])
        page.insert_textbox(pymupdf.Rect(72, 72, 72 + width, 600), text, fontsize=11)
        if image_gray is not None:
            pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 60, 40), False)
            pix.clear_with(image_gray)
            page.insert_image(pymupdf.Rect(380, 660, 520, 760), pixmap=pix)
        if drawing is not None:
            page.draw_rect(pymupdf.Rect(*drawing), color=(0.1, 0.1, 0.6), width=2)
        if rotate:
            page.set_rotation(rotate)
    return pymupdf.open(stream=doc.tobytes(), filetype="pdf")


def flow(paragraphs, fontsize=11) -> pymupdf.Document:
    """Texto que pasa de una página a la siguiente, como un procesador de textos."""
    html = "".join(f"<p>{p}</p>" for p in paragraphs)
    story = pymupdf.Story(html=html, user_css=f"p {{ font-size: {fontsize}px; margin-bottom: 6px; }}")
    buffer = io.BytesIO()
    writer = pymupdf.DocumentWriter(buffer)
    mediabox = pymupdf.Rect(0, 0, 595, 842)
    more = True
    while more:
        device = writer.begin_page(mediabox)
        more, _ = story.place(mediabox + (72, 72, -72, -72))
        story.draw(device)
        writer.end_page()
    writer.close()
    return pymupdf.open(stream=buffer.getvalue(), filetype="pdf")


def run(old, new, visual=True):
    return compare._compare(old, new, visual, None)


def word_rect(doc, page, text):
    return next(w.rect for w in page_words(doc[page]) if w.text == text)


def inside(box, rect, tolerance=2.0):
    return (box[1] >= rect.x0 - tolerance and box[2] >= rect.y0 - tolerance
            and box[3] <= rect.x1 + tolerance and box[4] <= rect.y1 + tolerance)


TEXTS = [clause(n) for n in range(1, 5)]


def test_identical_documents_have_no_changes():
    result = run(build(TEXTS), build(TEXTS))
    assert result.identical and result.changes == []
    assert result.pairs == [(0, 0), (1, 1), (2, 2), (3, 3)]
    assert result.changed_pages() == 0


def test_changed_word_with_its_position_in_both_versions():
    texts = list(TEXTS)
    texts[1] = texts[1].replace("1.200 euros", "1.500 euros", 1)
    old, new = build(TEXTS), build(texts)
    result = run(old, new)
    assert [c.kind for c in result.changes] == [CHANGED]
    change = result.changes[0]
    assert (change.old_text, change.new_text) == ("1.200", "1.500")
    assert (change.old_page, change.new_page) == (1, 1)
    assert inside(change.old[0], word_rect(old, 1, "1.200"))
    assert inside(change.new[0], word_rect(new, 1, "1.500"))
    assert result.changed_pages() == 1


def test_added_and_removed_words_mark_where_they_go_in_the_other_version():
    texts = list(TEXTS)
    texts[2] = texts[2].replace("doce meses del", "doce meses completos del", 1)
    texts[3] = texts[3].replace("en buen estado", "en estado", 1)
    old, new = build(TEXTS), build(texts)
    result = run(old, new)
    kinds = {c.kind: c for c in result.changes}
    assert sorted(kinds) == [ADDED, REMOVED]
    added, removed = kinds[ADDED], kinds[REMOVED]
    assert added.new_text == "completos" and added.old == [] and added.new_page == 2
    assert added.old_mark is not None and added.old_mark[0] == 2
    assert abs(added.old_mark[1] - word_rect(old, 2, "meses").x1) < 1, "la marca va justo detrás de «meses»"
    assert removed.old_text == "buen" and removed.new == [] and removed.old_page == 3
    assert removed.new_mark is not None and removed.new_mark[0] == 3


def test_nearby_changes_are_one_change():
    texts = list(TEXTS)
    texts[0] = texts[0].replace("una renta mensual de 1.200", "una cuota mensual de 1.300", 1)
    result = run(build(TEXTS), build(texts))
    assert len(result.changes) == 1
    assert result.changes[0].old_text == "renta mensual de 1.200"
    assert result.changes[0].new_text == "cuota mensual de 1.300"


def test_page_inserted_in_the_middle_keeps_the_others_paired():
    texts = TEXTS[:2] + ["Anexo nuevo con las condiciones especiales que no estaban en la primera versión."] + TEXTS[2:]
    result = run(build(TEXTS), build(texts))
    assert result.pairs == [(0, 0), (1, 1), (None, 2), (2, 3), (3, 4)]
    assert [c.kind for c in result.changes] == [PAGE_ADDED]
    assert result.changes[0].new == [(2, 0.0, 0.0, 595.0, 842.0)]
    assert result.counterpart(2, from_old=False) in (1, 2), "una página nueva se sincroniza con la vecina"


def test_page_deleted_is_one_change():
    result = run(build(TEXTS), build(TEXTS[:1] + TEXTS[2:]))
    assert result.pairs == [(0, 0), (1, None), (2, 1), (3, 2)]
    assert [c.kind for c in result.changes] == [PAGE_REMOVED], "sin restos de texto de la página quitada"
    assert result.changes[0].old_page == 1
    assert result.counterpart(2, from_old=True) == 1


def test_moved_page_is_removed_and_added_but_the_rest_stays_paired():
    texts = [TEXTS[0], TEXTS[2], TEXTS[3], TEXTS[1]]
    result = run(build(TEXTS), build(texts))
    assert (0, 0) in result.pairs and (2, 1) in result.pairs and (3, 2) in result.pairs
    assert {c.kind for c in result.changes} == {PAGE_ADDED, PAGE_REMOVED}


def test_line_breaks_and_spacing_do_not_count():
    result = run(build(TEXTS), build(TEXTS, width=300))
    assert result.changes == []


def test_text_flowing_to_the_next_page_is_not_a_change():
    paragraphs = [f"Párrafo {n}. " + "La comisión revisará cada solicitud con atención y responderá por escrito. " * 6
                  for n in range(1, 40)]
    changed = list(paragraphs)
    changed.insert(1, "Este párrafo es nuevo y empuja todo el texto que viene detrás a las páginas siguientes. " * 3)
    changed[20] = changed[20].replace("atención", "mucha atención", 1)
    result = run(flow(paragraphs), flow(changed))
    assert [c.kind for c in result.changes] == [ADDED, ADDED]
    assert result.changes[0].new_text.startswith("Este párrafo es nuevo")
    assert result.changes[1].new_text == "mucha"
    bigger = run(flow(paragraphs), flow(paragraphs, fontsize=13))
    assert bigger.changes == [], "con letra más grande hay más páginas, pero el texto es el mismo"


def test_word_split_with_hyphen_at_line_end_is_the_same_word():
    old, new = pymupdf.open(), pymupdf.open()
    page = old.new_page()
    page.insert_text((72, 100), "La compara-", fontsize=12)
    page.insert_text((72, 116), "ción final del contrato", fontsize=12)
    new.new_page().insert_text((72, 100), "La comparación final del contrato", fontsize=12)
    assert run(old, new).changes == []


def test_changed_image_is_a_visual_change_where_the_image_is():
    result = run(build(TEXTS[:2], image_gray=60), build(TEXTS[:2], image_gray=200))
    assert [c.kind for c in result.changes] == [VISUAL, VISUAL]
    for change in result.changes:
        assert inside(change.old[0], pymupdf.Rect(380, 660, 520, 760), tolerance=10)
        assert change.old[0][1:] == change.new[0][1:]
    text_only = run(build(TEXTS[:2], image_gray=60), build(TEXTS[:2], image_gray=200), visual=False)
    assert text_only.changes == [] and not text_only.visual


def test_new_drawing_is_found_and_text_changes_are_not_visual():
    texts = list(TEXTS[:1])
    texts[0] = texts[0].replace("1.200", "9.999", 1)
    result = run(build(TEXTS[:1]), build(texts, drawing=(100, 650, 300, 760)))
    kinds = sorted(c.kind for c in result.changes)
    assert kinds == [CHANGED, VISUAL], "el texto cambiado no sale también como cambio visual"
    visual = next(c for c in result.changes if c.kind == VISUAL)
    assert inside(visual.new[0], pymupdf.Rect(100, 650, 300, 760), tolerance=10)


def test_color_change_with_the_same_brightness_is_found():
    def logo(color):
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_text((112, 69), "Inmobiliaria Olivo, alquiler y venta de viviendas", fontsize=12)
        page.draw_rect(pymupdf.Rect(72, 48, 104, 80), color=None, fill=color)
        return doc

    # Azul y naranja con casi el mismo gris: en blanco y negro serían iguales.
    result = run(logo((0.13, 0.42, 0.75)), logo((0.85, 0.35, 0.15)))
    assert [c.kind for c in result.changes] == [VISUAL]
    assert inside(result.changes[0].new[0], pymupdf.Rect(72, 48, 104, 80), tolerance=10)


def test_bigger_page_with_content_outside_the_smaller_one():
    old = build(TEXTS[:1])
    new = build(TEXTS[:1], size=(595, 1000), drawing=(100, 900, 300, 980))
    result = run(old, new)
    visual = [c for c in result.changes if c.kind == VISUAL]
    assert len(visual) == 1 and visual[0].old == [], "lo que está fuera de la página anterior solo va en la nueva"
    assert inside(visual[0].new[0], pymupdf.Rect(100, 900, 300, 980), tolerance=10)


def test_rotated_page_reports_the_turn_and_text_in_visible_coordinates():
    texts = list(TEXTS[:2])
    texts[0] = texts[0].replace("1.200", "1.500", 1)
    old, new = build(TEXTS[:2]), build(texts, rotate=90)
    result = run(old, new)
    kinds = [c.kind for c in result.changes]
    assert kinds.count(PAGE_ROTATED) == 2 and kinds.count(CHANGED) == 1
    change = next(c for c in result.changes if c.kind == CHANGED)
    visible = word_rect(new, 0, "1.500")
    assert inside(change.new[0], visible)
    assert visible.width < visible.height, "en la página girada la palabra va en vertical"


def test_page_size_change_and_content_outside_each_version():
    old = build(TEXTS[:1], size=(842, 595), drawing=(650, 100, 800, 200))  # apaisada: más ancha y más baja
    new = build(TEXTS[:1], drawing=(100, 650, 300, 760))
    result = run(old, new)
    assert compare.PAGE_RESIZED in [c.kind for c in result.changes]
    visual = [c for c in result.changes if c.kind == VISUAL]
    only_old = [c for c in visual if not c.new]
    only_new = [c for c in visual if not c.old]
    assert len(only_old) == 1 and inside(only_old[0].old[0], pymupdf.Rect(650, 100, 800, 200), tolerance=10)
    assert len(only_new) == 1 and inside(only_new[0].new[0], pymupdf.Rect(100, 650, 300, 760), tolerance=10)
    assert run(build(TEXTS[:1]), build(TEXTS[:1])).changes == []


def test_scan_and_the_same_scan_with_ocr_are_the_same_pages():
    def scans(ocr: bool):
        doc = pymupdf.open()
        for gray in (30, 90, 150):
            page = doc.new_page()
            pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 40), False)
            pix.clear_with(gray)
            page.insert_image(pymupdf.Rect(80, 80 + gray, 500, 300 + gray), pixmap=pix)
            if ocr:  # texto invisible encima, como el que deja el OCR
                page.insert_text((90, 100 + gray), f"Texto reconocido de la página {gray}", fontsize=12, render_mode=3)
        return pymupdf.open(stream=doc.tobytes(), filetype="pdf")

    result = run(scans(False), scans(True))
    assert result.pairs == [(0, 0), (1, 1), (2, 2)]
    assert {c.kind for c in result.changes} == {ADDED}, "solo el texto reconocido, sin páginas quitadas ni añadidas"


def test_sliding_blocks_keep_every_word_accounted_for():
    import random

    rnd = random.Random(7)
    cases = [(list("2000212222"), list("2")), (list("0012"), list("0012102112"))]  # bloque corrido hasta un extremo
    for _ in range(400):
        cases.append(([rnd.choice("ab") for _ in range(rnd.randrange(0, 12))],
                      [rnd.choice("ab") for _ in range(rnd.randrange(0, 12))]))
    for a, b in cases:
        pages_a = sorted(rnd.randrange(3) for _ in a)
        pages_b = sorted(rnd.randrange(3) for _ in b)
        ops = compare._slide(compare._diff(a, b), a, b, pages_a, pages_b)
        i = j = 0
        for tag, i1, i2, j1, j2 in ops:
            assert (i1, j1) == (i, j), (a, b, ops)
            if tag == "equal":
                assert a[i1:i2] == b[j1:j2], (a, b, ops)
            i, j = i2, j2
        assert (i, j) == (len(a), len(b)), (a, b, ops)


def test_pages_without_text_are_paired_by_their_look():
    def scans(grays):
        doc = pymupdf.open()
        for gray in grays:
            page = doc.new_page()
            pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 40), False)
            pix.clear_with(gray)
            page.insert_image(pymupdf.Rect(100, 100 + gray, 400, 300 + gray), pixmap=pix)
        return pymupdf.open(stream=doc.tobytes(), filetype="pdf")

    grays = [10, 60, 110, 160, 210]
    result = run(scans(grays), scans(grays[:2] + [240] + grays[2:]))
    assert result.pairs == [(0, 0), (1, 1), (None, 2), (2, 3), (3, 4), (4, 5)]
    assert [c.kind for c in result.changes] == [PAGE_ADDED]


def test_repeated_identical_pages_stay_in_order():
    blank = [""] * 6
    texts = blank[:3] + ["Una página con texto en medio de las páginas en blanco del documento."] + blank[3:]
    result = run(build(blank), build(texts))
    assert result.pairs == [(0, 0), (1, 1), (2, 2), (None, 3), (3, 4), (4, 5), (5, 6)]


def test_long_documents_are_fast_and_report_progress():
    import time

    texts = [clause(n) for n in range(1, 241)]
    changed = list(texts)
    changed[120] = changed[120].replace("fianza", "garantía", 1)
    del changed[30]
    calls = []
    start = time.monotonic()
    result = compare._compare(build(texts), build(changed), True, lambda done, total: calls.append((done, total)))
    assert time.monotonic() - start < 30
    assert sorted(c.kind for c in result.changes) == [CHANGED, PAGE_REMOVED]
    assert calls[-1][0] == calls[-1][1]
    assert all(a[0] <= b[0] for a, b in zip(calls, calls[1:])), "el progreso no va hacia atrás"


def test_unrelated_documents_do_not_pair_pages():
    other = [f"Texto totalmente distinto número {n} sobre otro asunto con otras palabras." * 4 for n in range(4)]
    result = run(build(TEXTS), build(other))
    assert all(old is None or new is None for old, new in result.pairs)
    assert result.counts()[PAGE_ADDED] == 4 and result.counts()[PAGE_REMOVED] == 4


def test_result_survives_the_trip_from_the_subprocess(tmp_path):
    from blackpdf.procworker import run_blocking

    old_path, new_path = tmp_path / "antes.pdf", tmp_path / "despues.pdf"
    texts = list(TEXTS)
    texts[0] = texts[0].replace("1.200", "1.500", 1)
    build(TEXTS).save(old_path)
    build(texts).save(new_path)
    result = run_blocking("blackpdf.core.compare:compare_documents", str(old_path), str(new_path))
    assert [c.kind for c in result.changes] == [CHANGED]
    assert result.row_of(result.changes[0]) == 0
    assert pickle.loads(pickle.dumps(result)).changes == result.changes


def test_sources_from_memory_and_with_password(tmp_path):
    protected = tmp_path / "protegido.pdf"
    build(TEXTS).save(protected, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="clave", owner_pw="clave")
    with pytest.raises(PasswordRequiredError):
        compare_documents(str(protected), build(TEXTS).tobytes())
    result = compare_documents(str(protected), build(TEXTS).tobytes(), old_password="clave")
    assert result.identical and result.old_count == result.new_count == 4
