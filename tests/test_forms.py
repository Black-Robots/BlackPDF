"""Rellenar formularios: campos con varios widgets, campos de cada página, radios exclusivos y orden de tabulación."""

import pymupdf
import pytest

from blackpdf.core.errors import InvalidOptionError
from blackpdf.core.forms import (
    FieldKey,
    field_at,
    field_pages,
    fill_fields,
    has_fields,
    has_fillable_fields,
    list_fields,
    next_field,
    page_fields,
    pick_field,
    set_field_value,
)


def _shared_field_pdf() -> pymupdf.Document:
    """Un campo «nombre» con un widget en cada página (un padre con /Kids), como los de Acrobat."""
    doc = pymupdf.open()
    for _ in range(2):
        page = doc.new_page()
        widget = pymupdf.Widget()
        widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        widget.field_name = "nombre"
        widget.rect = pymupdf.Rect(72, 72, 300, 96)
        widget.field_value = "Ana"
        page.add_widget(widget)
    doc = pymupdf.open("pdf", doc.tobytes())
    kids = [w.xref for page in doc for w in page.widgets()]
    old_fields = doc.xref_get_key(doc.pdf_catalog(), "AcroForm/Fields")[1]
    parent = doc.get_new_xref()
    doc.update_object(parent, f"<</FT/Tx/T(nombre)/V(Ana)/Kids[{kids[0]} 0 R {kids[1]} 0 R]>>")
    for xref in kids:
        for key in ("T", "FT", "V"):
            doc.xref_set_key(xref, key, "null")
        doc.xref_set_key(xref, "Parent", f"{parent} 0 R")
    assert old_fields.count("R") == 2
    doc.xref_set_key(doc.pdf_catalog(), "AcroForm/Fields", f"[{parent} 0 R]")
    return pymupdf.open("pdf", doc.tobytes(garbage=1))


def _add(page, kind, name, rect, **values):
    widget = pymupdf.Widget()
    widget.field_type = kind
    widget.field_name = name
    widget.rect = pymupdf.Rect(rect) * page.derotation_matrix  # el rectángulo, tal como se ve
    for key, value in values.items():
        setattr(widget, key, value)
    page.add_widget(widget)


def _form_pdf(rotation: int = 0, upright: bool = False) -> pymupdf.Document:
    """Uno de cada: texto, varias líneas, casilla, dos radios (al estilo PyMuPDF), desplegable y lista.

    Se crean desordenados para comprobar que el orden de tabulación es el de lectura. En una página girada, con
    `upright` el texto de los campos se lee derecho (/MK /R, como los hace Acrobat); si no, gira con la página."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.set_rotation(rotation)
    text, check, radio = pymupdf.PDF_WIDGET_TYPE_TEXT, pymupdf.PDF_WIDGET_TYPE_CHECKBOX, pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON
    _add(page, pymupdf.PDF_WIDGET_TYPE_LISTBOX, "talla", (72, 260, 250, 300), choice_values=["S", "M", "L"],
         field_value="M")
    _add(page, text, "notas", (72, 100, 300, 160), field_flags=pymupdf.PDF_TX_FIELD_IS_MULTILINE)
    _add(page, text, "apellido", (320, 72, 500, 92), text_font="Cour", text_fontsize=11, text_color=(0, 0, 1),
         field_label="Tu apellido")
    _add(page, text, "nombre", (72, 72, 300, 92))
    _add(page, check, "acepto", (72, 170, 86, 184))
    _add(page, radio, "color", (100, 200, 114, 214), field_value=False)
    _add(page, radio, "color", (72, 200, 86, 214), field_value=False)
    _add(page, pymupdf.PDF_WIDGET_TYPE_COMBOBOX, "pais", (72, 230, 250, 250), choice_values=["España", "México"],
         field_value="España")
    if upright and rotation:
        for widget in page.widgets():
            doc.xref_set_key(widget.xref, "MK/R", str(rotation))
    return pymupdf.open("pdf", doc.tobytes())


def _acrobat_radios() -> pymupdf.Document:
    """Un grupo de radios como los de Acrobat: un padre «color» y cada opción un hijo con su valor («Verde azulado»
    lleva un espacio, que en el archivo es «#20»)."""
    doc = pymupdf.open()
    page = doc.new_page()
    for x in (72, 120):
        _add(page, pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON, "color", (x, 72, x + 14, 86), field_value=False)
    doc = pymupdf.open("pdf", doc.tobytes())
    kids = [w.xref for w in doc[0].widgets()]
    parent = doc.get_new_xref()
    doc.update_object(parent, f"<</FT/Btn/Ff 49152/T(color)/V/Off/Kids[{kids[0]} 0 R {kids[1]} 0 R]>>")
    for xref, state in zip(kids, ("Rojo", "Verde#20azulado")):
        for key in ("T", "FT", "V", "Ff"):
            doc.xref_set_key(xref, key, "null")
        doc.xref_set_key(xref, "Parent", f"{parent} 0 R")
        on, off = doc.xref_get_key(xref, "AP/N/Yes")[1], doc.xref_get_key(xref, "AP/N/Off")[1]
        doc.xref_set_key(xref, "AP/N", f"<</{state} {on}/Off {off}>>")
    doc.xref_set_key(doc.pdf_catalog(), "AcroForm/Fields", f"[{parent} 0 R]")
    return pymupdf.open("pdf", doc.tobytes(garbage=1))


def _by_name(doc, page=0):
    result = {}
    for item in page_fields(doc, page):
        result.setdefault(item.name, []).append(item)
    return result


def test_field_on_several_pages_is_listed_once_and_keeps_the_new_value():
    doc = _shared_field_pdf()
    fields = list_fields(doc)
    assert [f.name for f in fields] == ["nombre"], "un campo, aunque tenga un widget en cada página"
    assert len(fields[0].keys) == 2 and fields[0].key == fields[0].keys[0]
    # Lo que envía el diálogo: el valor de cada campo para todos sus widgets.
    fill_fields(doc, {key: "Beatriz" for key in fields[0].keys})
    assert [f.value for f in list_fields(doc)] == ["Beatriz"]
    assert [doc[i].get_text().strip() for i in range(2)] == ["Beatriz", "Beatriz"]


def test_filling_one_widget_changes_the_field_on_every_page():
    doc = _shared_field_pdf()
    key = page_fields(doc, 1)[0].key
    assert field_pages(doc, key) == [0, 1]
    assert set_field_value(doc, key, "Carmen") == {0, 1}
    assert set_field_value(doc, key, "Carmen") == set(), "sin cambios, ninguna página"
    saved = pymupdf.open("pdf", doc.tobytes())
    assert [saved[i].get_text().strip() for i in range(2)] == ["Carmen", "Carmen"]


def test_page_fields_reads_each_kind_in_reading_order():
    doc = _form_pdf()
    fields = page_fields(doc, 0)
    assert [f.name for f in fields] == ["nombre", "apellido", "notas", "acepto", "color", "color", "pais", "talla"]
    named = _by_name(doc)
    assert named["nombre"][0].kind == "text" and named["nombre"][0].value == ""
    assert named["notas"][0].multiline
    assert named["acepto"][0].kind == "checkbox" and named["acepto"][0].value is False
    assert [f.rect[0] for f in named["color"]] == [72, 100], "en la fila, de izquierda a derecha"
    assert named["pais"][0].options == ["España", "México"] and named["pais"][0].value == "España"
    assert named["talla"][0].kind == "listbox" and named["talla"][0].value == "M"
    surname = named["apellido"][0]
    assert surname.rect == (320, 72, 500, 92)
    assert (surname.font, surname.font_size, surname.text_color) == ("Cour", 11, (0, 0, 1))
    assert surname.tooltip == "Tu apellido" and surname.label == "Tu apellido"
    assert all(f.editable and f.turn == 0 for f in fields)


@pytest.mark.parametrize("rotation", [90, 180, 270])
@pytest.mark.parametrize("upright", [False, True])
def test_page_fields_use_visible_coordinates_on_rotated_pages(rotation, upright):
    doc = _form_pdf(rotation, upright)
    name = _by_name(doc)["nombre"][0]
    assert name.rect == pytest.approx((72, 72, 300, 92))
    assert name.turn == (0 if upright else rotation), "sin /MK /R, el texto del campo se ve girado con la página"
    assert field_at(doc, 0, (180, 82)).name == "nombre"
    set_field_value(doc, name.key, "Hola")
    saved = pymupdf.open("pdf", doc.tobytes())
    assert "Hola" in saved[0].get_text()


def test_hidden_widgets_are_skipped_and_explicit_tab_order_is_kept():
    doc = _form_pdf()
    page = doc[0]
    hidden = _by_name(doc)["acepto"][0].key.xref
    doc.xref_set_key(hidden, "F", "6")  # oculto
    doc.xref_set_key(page.xref, "Tabs", "/S")
    names = [f.name for f in page_fields(doc, 0)]
    assert "acepto" not in names
    assert names[:3] == ["talla", "notas", "apellido"], "/S: el orden de la lista de anotaciones"


def test_pick_field_prefers_the_widget_on_top():
    doc = pymupdf.open()
    page = doc.new_page()
    _add(page, pymupdf.PDF_WIDGET_TYPE_TEXT, "abajo", (50, 50, 300, 100))
    _add(page, pymupdf.PDF_WIDGET_TYPE_CHECKBOX, "encima", (60, 60, 80, 80))
    fields = page_fields(doc, 0)
    assert pick_field(fields, (70, 70)).name == "encima"
    assert pick_field(fields, (200, 90)).name == "abajo"
    assert pick_field(fields, (10, 10)) is None
    assert field_at(doc, 0, (500, 500)) is None


def test_text_values_keep_any_character_and_can_be_emptied():
    doc = _form_pdf()
    key = _by_name(doc)["nombre"][0].key
    assert set_field_value(doc, key, "Lucía «€» Ωmega") == {0}
    assert _by_name(doc)["nombre"][0].value == "Lucía «€» Ωmega"
    assert "Lucía «€» Ωmega" in pymupdf.open("pdf", doc.tobytes())[0].get_text()
    assert set_field_value(doc, key, "") == {0}
    assert _by_name(doc)["nombre"][0].value == ""
    assert "Lucía" not in pymupdf.open("pdf", doc.tobytes())[0].get_text()


def test_checkbox_and_choices():
    doc = _form_pdf()
    named = _by_name(doc)
    check = named["acepto"][0].key
    assert set_field_value(doc, check, True) == {0}
    assert _by_name(doc)["acepto"][0].value is True
    assert set_field_value(doc, check, True) == set()
    assert set_field_value(doc, check, False) == {0}
    assert _by_name(doc)["acepto"][0].value is False
    set_field_value(doc, named["pais"][0].key, "México")
    set_field_value(doc, named["talla"][0].key, "L")
    named = _by_name(pymupdf.open("pdf", doc.tobytes()))
    assert named["pais"][0].value == "México" and named["talla"][0].value == "L"


def test_choice_with_export_values_shows_the_text_and_stores_the_value():
    doc = _form_pdf()
    xref = _by_name(doc)["pais"][0].key.xref
    doc.xref_set_key(xref, "Opt", "[[(ES)(España)][(MX)(México)]]")
    doc.xref_set_key(xref, "V", "(ES)")
    field = _by_name(doc)["pais"][0]
    assert field.options == ["España", "México"] and field.value == "España"
    set_field_value(doc, field.key, "México")
    assert doc.xref_get_key(xref, "V")[1] == "MX"
    assert _by_name(doc)["pais"][0].value == "México"


def test_radio_buttons_with_the_same_name_are_exclusive():
    doc = _form_pdf()
    first, second = (f.key for f in _by_name(doc)["color"])
    set_field_value(doc, first, True)
    assert [f.value for f in _by_name(doc)["color"]] == [True, False]
    set_field_value(doc, second, True)
    saved = pymupdf.open("pdf", doc.tobytes())
    assert [f.value for f in _by_name(saved)["color"]] == [False, True], "marcar una desmarca las demás"
    group = next(f for f in list_fields(saved) if f.name == "color")
    assert group.options == ["Yes", "Yes (2)"], "las dos opciones valen «Yes»: se distinguen por su número"
    assert group.value == "Yes (2)" and len(group.keys) == 2


def test_acrobat_radio_group_keeps_its_values():
    doc = _acrobat_radios()
    red, teal = page_fields(doc, 0)
    assert (red.on_state, teal.on_state) == ("Rojo", "Verde azulado"), "sin los #20 del archivo"
    assert set_field_value(doc, teal.key, True) == {0}
    parent = int(doc.xref_get_key(teal.key.xref, "Parent")[1].split()[0])
    assert "/V/Verde#20azulado" in doc.xref_object(parent, compressed=True)
    assert [f.value for f in page_fields(doc, 0)] == [False, True]
    set_field_value(doc, red.key, "Rojo")
    assert [f.value for f in page_fields(doc, 0)] == [True, False]
    set_field_value(doc, red.key, "")
    assert [f.value for f in page_fields(doc, 0)] == [False, False]
    with pytest.raises(InvalidOptionError):
        set_field_value(doc, red.key, "Azul")
    group = list_fields(doc)[0]
    assert group.options == ["Rojo", "Verde azulado"] and group.value == ""


def test_next_field_follows_the_tab_order_across_pages_and_wraps():
    doc = pymupdf.open()
    for number in range(4):
        page = doc.new_page()
        if number == 2:
            continue  # una página sin campos en medio
        _add(page, pymupdf.PDF_WIDGET_TYPE_TEXT, f"b{number}", (72, 200, 300, 220))
        _add(page, pymupdf.PDF_WIDGET_TYPE_TEXT, f"a{number}", (72, 100, 300, 120))
        _add(page, pymupdf.PDF_WIDGET_TYPE_TEXT, f"solo{number}", (320, 100, 500, 120),
             field_flags=pymupdf.PDF_FIELD_IS_READ_ONLY)
    doc = pymupdf.open("pdf", doc.tobytes())
    order = []
    current = next_field(doc, None)
    for _ in range(7):
        order.append(current.name)
        current = next_field(doc, current.key)
    assert order == ["a0", "b0", "a1", "b1", "a3", "b3", "a0"], "salta los de solo lectura y vuelve al principio"
    back = next_field(doc, page_fields(doc, 0)[0].key, backwards=True)
    assert back.name == "b3"
    assert next_field(doc, None, page=2).name == "a3", "sin campo elegido: el primero desde esa página"
    assert next_field(doc, None, backwards=True, page=1).name == "b1"
    assert next_field(pymupdf.open(), None) is None


def test_has_fillable_fields():
    assert has_fillable_fields(_form_pdf())
    doc = pymupdf.open()
    page = doc.new_page()
    assert not has_fields(doc) and not has_fillable_fields(doc)
    _add(page, pymupdf.PDF_WIDGET_TYPE_SIGNATURE, "firma", (72, 72, 200, 120))
    _add(page, pymupdf.PDF_WIDGET_TYPE_TEXT, "fijo", (72, 140, 200, 160), field_flags=pymupdf.PDF_FIELD_IS_READ_ONLY)
    doc = pymupdf.open("pdf", doc.tobytes())
    assert has_fields(doc) and not has_fillable_fields(doc), "una firma o un campo fijo no se rellenan"


def test_set_field_value_rejects_a_widget_from_another_page():
    doc = _shared_field_pdf()
    key = page_fields(doc, 0)[0].key
    with pytest.raises(InvalidOptionError):
        set_field_value(doc, FieldKey(1, key.xref), "x")
    with pytest.raises(InvalidOptionError):
        set_field_value(doc, FieldKey(5, key.xref), "x")


def test_a_damaged_field_does_not_hide_the_others():
    """Un campo con su /Parent en ciclo hace fallar a MuPDF: se deja fuera y los demás siguen funcionando."""
    doc = _form_pdf()
    broken = _by_name(doc)["nombre"][0].key
    doc.xref_set_key(broken.xref, "Parent", f"{broken.xref} 0 R")
    doc = pymupdf.open("pdf", doc.tobytes())
    assert has_fillable_fields(doc)
    names = [f.name for f in page_fields(doc, 0)]
    assert "nombre" not in names and "apellido" in names
    assert [f.name for f in list_fields(doc)][:2] == ["apellido", "notas"]
    assert next_field(doc, None).name == "apellido"
    assert set_field_value(doc, _by_name(doc)["acepto"][0].key, True) == {0}
