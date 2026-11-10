"""Unidades de una pieza, sacadas de los datos de su archivo."""

from __future__ import annotations

import struct
from pathlib import Path

import pymupdf
import pytest

from blackpdf.core import model3d
from blackpdf.core.model3d import insert, meshes, units
from blackpdf.core.model3d.prc import model_unit_mm
from blackpdf.core.model3d.prc_writer import write_prc

from .test_model3d_insert import _stl

PLACA = Path(__file__).resolve().parent.parent / "blackpdf" / "resources" / "model3d" / "placa.step"
MM = "#430 = ( LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.) );"


def _step(tmp_path: Path, unit: str, name: str = "pieza.step") -> Path:
    path = tmp_path / name
    path.write_text(PLACA.read_text().replace(MM, unit))
    return path


def test_step_units(tmp_path):
    assert units.step_unit_mm(str(PLACA)) == 1.0
    inch = ("#430 = ( CONVERSION_BASED_UNIT('INCH',#9430) LENGTH_UNIT()\n NAMED_UNIT(#9431) );\n"
            "#9430 = LENGTH_MEASURE_WITH_UNIT(LENGTH_MEASURE(25.4),#9432);\n"
            "#9432 = ( LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.) );")
    assert units.step_unit_mm(str(_step(tmp_path, inch, "in.step"))) == 25.4, "aunque la entidad ocupe dos líneas"
    assert units.step_unit_mm(str(_step(tmp_path, MM.replace(".MILLI.", ".CENTI."), "cm.step"))) == 10.0
    assert units.step_unit_mm(str(_step(tmp_path, MM.replace(".MILLI.", "$"), "m.step"))) == 1000.0
    # La pulgada se define con milímetros: aunque esa base vaya antes en el archivo, la pieza está en pulgadas.
    base_first = ("#9432 = ( LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.) );\n"
                  "#9430 = LENGTH_MEASURE_WITH_UNIT(LENGTH_MEASURE(25.4),#9432);\n"
                  "#430 = ( CONVERSION_BASED_UNIT('INCH',#9430) LENGTH_UNIT() NAMED_UNIT(#9431) );")
    assert units.step_unit_mm(str(_step(tmp_path, base_first, "base.step"))) == 25.4
    no_context = _step(tmp_path, base_first, "sin_contexto.step")
    no_context.write_text(no_context.read_text().replace("GLOBAL_UNIT_ASSIGNED_CONTEXT", "OTRO_CONTEXTO"))
    assert units.step_unit_mm(str(no_context)) == 25.4, "sin contexto, la que no es base de otra"
    nothing = tmp_path / "sin.step"
    nothing.write_text("ISO-10303-21;\nDATA;\n#1=CARTESIAN_POINT('',(0.,0.,0.));\nENDSEC;\n")
    assert units.step_unit_mm(str(nothing)) is None
    assert units.step_unit_mm(str(tmp_path / "no-existe.step")) is None


def _iges(path: Path, global_section: str) -> Path:
    lines = ["Prueba de unidades".ljust(72) + "S      1"]
    for number, start in enumerate(range(0, len(global_section), 72), 1):
        lines.append(global_section[start:start + 72].ljust(72) + f"G{number:7d}")
    lines.append(" " * 72 + "D      1")
    path.write_text("\n".join(lines) + "\n")
    return path


def test_iges_units(tmp_path):
    def section(flag: str, name: str, delimiter: str = ",", end: str = ";") -> str:
        values = ["1H" + delimiter, "1H" + end, "4HSLOT", "8HSLOT.IGS", "6HBRAVO", "4HV3.0", "32", "38", "6", "38",
                  "15", "4HSLOT", "1.", flag, name, "8", "0.08", "13H871006.192927", "1.E-06", "6.",
                  "13HD. A. HARROD", "8HAPPLICON", "4", "0"]
        return delimiter.join(values) + end

    assert units.iges_unit_mm(str(_iges(tmp_path / "in.igs", section("1", "4HINCH")))) == 25.4
    assert units.iges_unit_mm(str(_iges(tmp_path / "mm.igs", section("2", "2HMM")))) == 1.0
    assert units.iges_unit_mm(str(_iges(tmp_path / "cm.igs", section("10", "2HCM")))) == 10.0
    assert units.iges_unit_mm(str(_iges(tmp_path / "name.igs", section("3", "4HFEET")))) == 304.8, \
        "con el indicador 3 manda el nombre"
    assert units.iges_unit_mm(str(_iges(tmp_path / "sep.igs", section("6", "1HM", "/", "#")))) == 1000.0, \
        "con otros separadores"


def test_units_written_in_mesh_headers(tmp_path):
    assert units.text_unit_mm("solid pieza UNITS=INCH") == 25.4
    assert units.text_unit_mm("# Units: cm") == 10.0
    assert units.text_unit_mm("solid pieza de 10 mm") is None, "solo cuando dice que es la unidad"
    assert units.text_unit_mm("# units in the file are unknown") is None, "hace falta «=» o «:»"
    stl = _stl(tmp_path / "cubo.stl")
    data = bytearray(stl.read_bytes())
    data[:24] = b"Exported units=mm      ."[:24]
    stl.write_bytes(bytes(data))
    assert units.mesh_header_unit_mm(str(stl)) == 1.0
    obj = tmp_path / "cubo.obj"
    obj.write_text("# Exportado\n# units = meters\nv 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")
    scene = meshes.load_mesh_file(str(obj))
    assert scene.unit_mm == scene.file_unit_mm == 1000.0
    plain = meshes.load_mesh_file(str(_stl(tmp_path / "liso.stl")))
    assert plain.unit_mm is None and plain.file_unit_mm is None, "un STL que no dice nada"


@pytest.mark.skipif(not meshes.cad_available(), reason="gmsh no está instalado")
def test_step_in_inches_is_measured_in_millimeters_and_shown_in_inches(tmp_path):
    inch = ("#430 = ( CONVERSION_BASED_UNIT('INCH',#9430) LENGTH_UNIT() NAMED_UNIT(#9431) );\n"
            "#9430 = LENGTH_MEASURE_WITH_UNIT(LENGTH_MEASURE(25.4),#9432);\n"
            "#9432 = ( LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.) );")
    scene = meshes.load_mesh_file(str(_step(tmp_path, inch)))
    assert scene.unit_mm == 1.0 and scene.file_unit_mm == 25.4
    lo, hi = scene.bounds()
    assert hi[0] - lo[0] == pytest.approx(30 * 25.4, rel=1e-6), "OpenCASCADE la pasa a milímetros"


def test_prc_keeps_its_unit(tmp_path):
    parts = meshes.read_parts(str(_stl(tmp_path / "cubo.stl")))
    assert model_unit_mm(write_prc(parts, "Cubo", unit_mm=25.4)) == 25.4
    assert model_unit_mm(write_prc(parts, "Cubo")) is None, "sin unidad conocida no se inventa"
    assert model_unit_mm(b"no es PRC") is None
    scene = model3d.pdf3d.decode(write_prc(parts, "Cubo", unit_mm=10.0), "PRC")
    assert scene.unit_mm == scene.file_unit_mm == 10.0


def test_inserted_gltf_keeps_meters_and_pdf_units_win(tmp_path):
    gltf = tmp_path / "cubo.gltf"
    positions = struct.pack("<9f", 0, 0, 0, 1, 0, 0, 0, 1, 0)
    import base64
    import json

    gltf.write_text(json.dumps({
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0]}], "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
        "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3",
                       "min": [0, 0, 0], "max": [1, 1, 0]}],
        "bufferViews": [{"buffer": 0, "byteLength": len(positions)}],
        "buffers": [{"byteLength": len(positions),
                     "uri": "data:application/octet-stream;base64," + base64.b64encode(positions).decode()}],
    }))
    doc = pymupdf.open()
    doc.new_page()
    rect = pymupdf.Rect(72, 100, 472, 400)
    insert.insert_model(doc, 0, rect, insert.prepare(str(gltf), aspect=rect.width / rect.height))
    found = model3d.find_models(doc)[0]
    embedded = model3d.extract_from_pdf(doc, found.xref)
    assert model3d.load_embedded(embedded).unit_mm == 1000.0, "glTF va en metros y el PRC lo dice"
    doc.xref_set_key(found.xref, "3DU", "<< /TSm 2.5 /TSn (cm) >>")
    embedded = model3d.extract_from_pdf(doc, found.xref)
    scene = model3d.load_embedded(embedded)
    assert scene.unit_mm == scene.file_unit_mm == 25.0, "el diccionario /3DU del PDF manda"
