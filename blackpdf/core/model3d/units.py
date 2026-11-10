"""Unidades en que está una pieza, sacadas de los datos del propio archivo.

Cada formato las guarda a su manera: STEP en su unidad de longitud (SI_UNIT o una unidad
convertida como la pulgada), IGES en su sección global, PRC en el modelo y los PDF 2.0 en el
diccionario de unidades de la anotación 3D. STL y OBJ no las guardan, aunque algunos
programas las escriben en la cabecera o en un comentario.

Todo se expresa en milímetros por unidad del archivo.
"""

from __future__ import annotations

import re
from pathlib import Path

SI_PREFIXES = {"": 1000.0, "KILO": 1_000_000.0, "HECTO": 100_000.0, "DECA": 10_000.0, "DECI": 100.0,
               "CENTI": 10.0, "MILLI": 1.0, "MICRO": 0.001, "NANO": 0.000001}
NAMES_MM = {
    "mm": 1.0, "millimeter": 1.0, "millimetre": 1.0, "millimeters": 1.0, "millimetres": 1.0,
    "cm": 10.0, "centimeter": 10.0, "centimetre": 10.0, "centimeters": 10.0, "centimetres": 10.0,
    "m": 1000.0, "meter": 1000.0, "metre": 1000.0, "meters": 1000.0, "metres": 1000.0,
    "in": 25.4, "inch": 25.4, "inches": 25.4, "\"": 25.4,
    "ft": 304.8, "foot": 304.8, "feet": 304.8,
    "um": 0.001, "µm": 0.001, "micron": 0.001, "microns": 0.001, "micrometer": 0.001, "micrometre": 0.001,
    "mil": 0.0254, "thou": 0.0254, "km": 1_000_000.0, "dm": 100.0, "yard": 914.4, "yd": 914.4,
    "mi": 1_609_344.0, "mile": 1_609_344.0, "miles": 1_609_344.0,
}
IGES_UNITS = {1: 25.4, 2: 1.0, 4: 304.8, 5: 1_609_344.0, 6: 1000.0, 7: 1_000_000.0, 8: 0.0254, 9: 0.001,
              10: 10.0, 11: 0.0000254}
"""Indicador de unidades de la sección global de IGES (el 3 quiere decir «la que diga el nombre»)."""

CHUNK = 4 * 1024 * 1024


def name_mm(name: str) -> float | None:
    """Milímetros de una unidad escrita con su nombre («mm», «inch», «metre»...)."""
    return NAMES_MM.get(name.strip().strip(".").lower())


# ---------- STEP ----------
_STEP_ENTITY = re.compile(r"#(\d+)\s*=\s*\(([^;]*?\bLENGTH_UNIT\s*\(\s*\)[^;]*)\)\s*;")
_STEP_SI = re.compile(r"\bSI_UNIT\s*\(\s*(?:\.(\w+)\.|\$)\s*,\s*\.METRE\.\s*\)")
_STEP_CONVERTED = re.compile(r"\bCONVERSION_BASED_UNIT\s*\(\s*'([^']*)'")
_STEP_CONTEXT = re.compile(r"\bGLOBAL_UNIT_ASSIGNED_CONTEXT\s*\(\s*\(([^)]*)\)")
_STEP_MEASURE = re.compile(r"\bLENGTH_MEASURE_WITH_UNIT\s*\([^;]*?,\s*#(\d+)\s*\)")


def step_unit_mm(path: str) -> float | None:
    """La unidad de longitud de un STEP, por ejemplo ``( LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.) )``
    o una unidad convertida (``CONVERSION_BASED_UNIT('INCH', ...)``).

    Manda la que usa el contexto de la geometría (GLOBAL_UNIT_ASSIGNED_CONTEXT). Una pulgada se define
    con otra unidad de longitud (los milímetros de 25,4 mm), que no es la de la pieza.
    """
    tail = ""
    units: dict[str, float] = {}
    """Cada unidad de longitud, por su número de entidad, en el orden del archivo."""
    used: list[str] = []
    bases: set[str] = set()
    fallback = None
    try:
        with open(path, "rb") as handle:
            while True:
                block = handle.read(CHUNK)
                if not block:
                    break
                # Las entidades pueden partirse en varias líneas: los saltos no cuentan en STEP.
                text = (tail + block.decode("latin-1").replace("\r", "").replace("\n", "")).upper()
                # Solo lo que está entero: lo del final, cortado, se mira con el trozo siguiente.
                cut = text.rfind(";") + 1
                whole, tail = text[:cut], text[cut:]
                for match in _STEP_ENTITY.finditer(whole):
                    found = _step_entity_mm(match.group(2))
                    if found is not None:
                        units.setdefault(match.group(1), found)
                for match in _STEP_CONTEXT.finditer(whole):
                    used += [item.strip().lstrip("#") for item in match.group(1).split(",")]
                bases.update(match.group(1) for match in _STEP_MEASURE.finditer(whole))
                if fallback is None:
                    si = _STEP_SI.search(whole)
                    if si is not None:
                        fallback = SI_PREFIXES.get(si.group(1) or "")
                if len(tail) > CHUNK:
                    tail = tail[-4096:]
    except OSError:
        return None
    for number in used:
        if number in units:
            return units[number]
    for number, value in units.items():
        if number not in bases:
            return value
    return next(iter(units.values()), fallback)


def _step_entity_mm(body: str) -> float | None:
    si = _STEP_SI.search(body)
    if si is not None:
        return SI_PREFIXES.get(si.group(1) or "")
    converted = _STEP_CONVERTED.search(body)
    if converted is not None:
        return name_mm(converted.group(1))
    return None


# ---------- IGES ----------
def _iges_parameters(text: str) -> list[str]:
    """Parámetros de la sección global, con sus textos Hollerith («2HMM») ya leídos.

    Los dos primeros dicen qué separa los parámetros y qué cierra la sección («1H,,1H;,...»).
    """
    delimiter, end = ",", ";"
    values: list[str] = []
    i, size = 0, len(text)
    while i <= size and len(values) < 30:
        j = i
        while j < size and text[j] == " ":
            j += 1
        hollerith = re.match(r"(\d+)H", text[j:])
        if hollerith:
            start = j + hollerith.end()
            value = text[start:start + int(hollerith.group(1))]
            k = start + len(value)
        else:
            k = j
            while k < size and text[k] not in (delimiter, end):
                k += 1
            value = text[j:k].strip()
        values.append(value)
        if len(values) == 1 and value:
            delimiter = value
        elif len(values) == 2 and value:
            end = value
        if k >= size or text[k] == end:
            break
        i = k + 1
    return values


def iges_unit_mm(path: str) -> float | None:
    """La unidad de un IGES: el indicador 14 de la sección global (y el nombre del 15 si hace falta)."""
    lines: list[str] = []
    try:
        with open(path, "rb") as handle:
            for raw in handle:
                line = raw.decode("latin-1").rstrip("\r\n")
                kind = line[72:73]
                if kind == "G":
                    lines.append(line[:72])
                elif kind in ("D", "P", "T") or len(lines) > 200:
                    break
    except OSError:
        return None
    values = _iges_parameters("".join(lines))
    if len(values) < 15:
        return None
    try:
        flag = int(float(values[13] or "1"))
    except ValueError:
        flag = 0
    if flag == 3 or flag not in IGES_UNITS:
        return name_mm(values[14]) if values[14] else None
    return IGES_UNITS[flag]


# ---------- STL y OBJ ----------
_TEXT_UNIT = re.compile(r"\bunits?\s*[=:]\s*\"?([a-zµ\"]+)", re.IGNORECASE)
"""«units=mm» o «Units: inch»: hace falta el «=» o los dos puntos (si no, «units in the file» serían pulgadas)."""


def text_unit_mm(text: str) -> float | None:
    """Unidad escrita en una cabecera o un comentario («units=mm», «Units: inch»...)."""
    for match in _TEXT_UNIT.finditer(text):
        found = name_mm(match.group(1))
        if found is not None:
            return found
    return None


def mesh_header_unit_mm(path: str) -> float | None:
    """Algunos programas escriben la unidad en la cabecera de un STL o en los comentarios de un OBJ."""
    suffix = Path(path).suffix.lower()
    try:
        with open(path, "rb") as handle:
            head = handle.read(80 if suffix == ".stl" else 8192)
    except OSError:
        return None
    text = head.decode("latin-1")
    if suffix == ".obj":
        text = "\n".join(line for line in text.splitlines() if line.lstrip().startswith("#"))
    elif text.lower().startswith("solid"):
        text = text.splitlines()[0] if text.splitlines() else text
    return text_unit_mm(text)
