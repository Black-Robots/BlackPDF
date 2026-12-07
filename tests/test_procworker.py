import pymupdf
import pytest

from blackpdf.core.errors import InvalidRangeError
from blackpdf.procworker import ProcessJob, run_blocking

from .conftest import page_labels


def test_runs_tool_in_subprocess(make_pdf, tmp_path):
    output = tmp_path / "extraido.pdf"
    result = run_blocking("blackpdf.core.split:extract_pages", str(make_pdf(pages=3)), "3", str(output))
    assert result == output
    assert page_labels(output) == ["P3"]


def test_errors_cross_the_process_boundary(make_pdf, tmp_path):
    with pytest.raises(InvalidRangeError) as info:
        run_blocking("blackpdf.core.split:extract_pages", str(make_pdf(pages=3)), "9", str(tmp_path / "x.pdf"))
    assert info.value.params["page_count"] == 3


def test_reports_progress(make_pdf, tmp_path):
    sources = [str(make_pdf(pages=1)) for _ in range(4)]
    job = ProcessJob("blackpdf.core.merge:merge_pdfs", (sources, str(tmp_path / "m.pdf")))
    job.start()
    kinds = []
    try:
        while True:
            message = job.next_message(0.5)
            if message is None:
                continue
            kinds.append(message.kind)
            if message.kind != "progress":
                break
    finally:
        job.close()
    assert kinds[-1] == "done"
    assert "progress" in kinds
    assert pymupdf.open(tmp_path / "m.pdf").page_count == 4


def test_rejects_foreign_targets():
    with pytest.raises(RuntimeError):
        run_blocking("os:system", "echo")


def test_cancelling_removes_only_its_own_half_written_files(tmp_path):
    """Un trabajo cortado mientras guardaba no deja su temporal en la carpeta del usuario (ni toca el de otro)."""
    from blackpdf.core.files import remove_temporaries, temp_prefix

    out = tmp_path / "salida"
    out.mkdir()
    mine = out / f"{temp_prefix(1234)}abc.pdf"
    other = out / f"{temp_prefix(999)}xyz.pdf"
    keep = out / "resultado.pdf"
    for path in (mine, other, keep):
        path.write_bytes(b"%PDF")
    job = ProcessJob("blackpdf.core.merge:merge_pdfs", ([str(tmp_path / "a.pdf")], str(out / "unido.pdf")),
                     {"carpeta": str(out)})
    assert out in job._output_folders() and tmp_path in job._output_folders()
    assert remove_temporaries(job._output_folders(), 1234) == 1
    assert not mine.exists() and other.exists() and keep.exists()


def test_a_worker_that_dies_leaves_no_half_written_file(tmp_path):
    """El subproceso muere a medio trabajo (sin memoria, una caída de MuPDF): la interfaz recibe «crash» y el
    temporal que estaba escribiendo no se queda en la carpeta del usuario (antes solo se limpiaba al cancelar)."""
    import pymupdf

    from blackpdf.core.files import temp_prefix

    source = tmp_path / "largo.pdf"
    doc = pymupdf.open()
    for _ in range(300):
        doc.new_page()
    doc.save(source)
    out = tmp_path / "imagenes"
    out.mkdir()
    job = ProcessJob("blackpdf.core.images:pdf_to_images", (str(source), str(out)), {"dpi": 600})
    job.start()
    try:
        message = None
        for _ in range(600):  # hasta que haya empezado a trabajar
            message = job.next_message(0.1)
            if message is not None:
                break
        assert message is not None and message.kind == "progress"
        half_written = out / f"{temp_prefix(job._process.pid)}a_medias.pdf"
        half_written.write_bytes(b"%PDF a medias")
        job._process.kill()
        kinds = []
        for _ in range(600):
            message = job.next_message(0.1)
            if message is not None and message.kind != "progress":
                kinds.append(message.kind)
                break
        assert kinds == ["crash"]
        assert not half_written.exists()
    finally:
        job.close()
