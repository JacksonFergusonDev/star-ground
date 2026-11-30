"""pdfium reads a page's objects as pdfminer laid them out, in a worker of its own.

`guard.GuardedPage` makes pdfplumber's objects of what pdfium reads
(`pdf.pdfium_objects`), in a worker process (`pdf.pdfium_worker`). Each
equivalence test reads one small PDF both ways: with pdfplumber's own
pdfminer layout, the reference, and with Star Ground's reader. The
isolation tests replace the worker with one that crashes, stalls or fails.
"""

import io
import os
import signal
import sys
import time
from collections.abc import Iterator
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

import pdfplumber
import pypdfium2 as pdfium
import pytest
from fastapi.testclient import TestClient

from star_ground.bom_lib import BOMParserContext, FileUpload, InputMethod
from star_ground.bom_lib.errors import (
    CrashedPageError,
    CrowdedPageError,
    ErrorKind,
    HeavyPageError,
    HeavyStreamError,
)
from star_ground.bom_lib.pdf import guard, pdfium_worker
from star_ground.bom_lib.pdf.document import parse_pdf
from star_ground.bom_lib.pdf.pdfium_objects import (
    Limits,
    PageReader,
    PageRefusedError,
    Refusal,
)
from star_ground.server import Settings, create_app
from tests.pdfs import assemble, stream, text_pdf

_HELVETICA = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
_TOLERANCE = 1e-3


def _page(
    content: bytes,
    *forms: bytes,
    box: str = "0 0 612 792",
    rotate: int = 0,
    font: bytes = _HELVETICA,
) -> bytes:
    """A one-page PDF drawing the content in a font, with forms /Fm0, /Fm1…

    Args:
        content: The page's content stream.
        forms: Form or image XObjects, numbered from 6.
        box: The page's MediaBox.
        rotate: The page's rotation.
        font: The font, /F1.
    """
    names = " ".join(f"/Fm{n} {6 + n} 0 R" for n in range(len(forms)))
    return assemble(
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        f"<< /Type /Page /Parent 2 0 R /MediaBox [{box}] /Rotate {rotate} "
        f"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> "
        f"/XObject << {names} >> >> >>".encode(),
        stream(content),
        font,
        *forms,
    )


def _form(content: bytes, matrix: str = "1 0 0 1 0 0", more: str = "") -> bytes:
    return stream(
        content,
        f"/Subtype /Form /BBox [0 0 612 792] /Matrix [{matrix}] "
        f"/Resources << /Font << /F1 5 0 R >> {more} >> ",
    )


def _objects(page: Any) -> dict[str, list[dict[str, Any]]]:
    return {
        kind: page.objects.get(kind, [])
        for kind in ("char", "rect", "line", "curve", "image")
    }


def _both(data: bytes) -> Iterator[tuple[str, dict[str, Any], dict[str, Any]]]:
    """Each object as pdfminer lays it out, and as Star Ground reads it."""
    with pdfplumber.open(io.BytesIO(data)) as reference:
        expected = _objects(reference.pages[0])
    with guard.open_pdf(data, "Test") as pdf:
        (page,) = guard.list_pages(pdf, "Test")
        guard.parse_page(page, 0, "Test")
        got = _objects(page)
    for kind in expected:
        assert len(got[kind]) == len(expected[kind]), kind
        for want, have in zip(expected[kind], got[kind], strict=True):
            yield kind, want, have


def _same(data: bytes) -> None:
    """Asserts both readings hold the same objects, where they're compared."""
    for kind, want, have in _both(data):
        keys = ["x0", "x1", "top", "bottom", "doctop", "width", "height"]
        if kind == "char":
            keys.append("size")
            assert have["text"] == want["text"]
            assert have["fontname"] == want["fontname"]
            assert have["upright"] == want["upright"]
        for key in keys:
            assert have[key] == pytest.approx(want[key], abs=_TOLERANCE), (kind, key)
        if kind in ("rect", "line", "curve"):
            assert have["pts"] == pytest.approx(want["pts"], abs=_TOLERANCE)
            for flag in ("stroke", "fill", "evenodd"):
                assert have[flag] == want[flag], (kind, flag)
        if kind == "image":
            assert have["srcsize"] == want["srcsize"]


_TEXT = (
    b"BT /F1 10 Tf 50 700 Td (R1 10k) Tj ET "
    b"BT /F1 10 Tf 0 1 -1 0 300 300 Tm (VOLUME) Tj ET "
    b"BT /F1 10 Tf 0.866 0.5 -0.5 0.866 400 400 Tm (FOOTSWITCH) Tj ET "
    b"BT /F1 10 Tf -1 0 0 -1 500 500 Tm (Upside) Tj ET "
    b"BT /F1 10 Tf 2 0 0 1 100 100 Tm (Wide) Tj ET "
    b"BT /F1 8 Tf 50 Tz 5 Ts 3 Tc 0.5 Tw 100 200 Td [(C1) -250 (100n)] TJ ET "
    b"q 2 0 0 2 0 0 cm BT /F1 10 Tf 10 10 Td (Scaled) Tj ET Q"
)
_SHAPES = (
    b"10 20 30 40 re f 100 200 30 -40 re S "
    b"0.5 w 20 600 m 300 600 l S 20 590 m 300 590 l 300 400 l S "
    b"300 300 m 310 300 l 310 310 l 300 310 l h f* "
    b"50 50 m 60 80 90 80 100 50 c S 50 50 m 60 80 100 50 v S "
    b"1 0 0 1 5 5 cm 400 50 m 450 60 l 430 90 l h B "
    b"[3 2] 1 d 20 700 m 300 700 l S"
)


@pytest.mark.parametrize("rotate", [0, 90, 180, 270])
@pytest.mark.parametrize("box", ["0 0 612 792", "10 20 622 812"])
def test_text_and_shapes_are_read_as_pdfminer_lays_them_out(
    rotate: int, box: str
) -> None:
    _same(_page(_TEXT + b" " + _SHAPES, box=box, rotate=rotate))


def test_shapes_and_text_inside_forms_are_read(tmp_path: Path) -> None:
    # A ruled table drawn in a form, inside another form, moved and scaled.
    inner = _form(
        b"0.5 w 20 600 m 300 600 l S 20 580 m 300 580 l S 20 560 m 300 560 l S "
        b"20 560 m 20 600 l S 300 560 m 300 600 l S "
        b"BT /F1 10 Tf 30 585 Td (R1 10k) Tj ET",
        matrix="0.5 0 0 0.5 10 10",
    )
    # (pdfminer misplaces what a form draws after drawing another form, in
    # the inner form's coordinates, so the rectangle comes first here.)
    outer = _form(b"50 50 20 20 re f /Fm1 Do", more="/XObject << /Fm1 7 0 R >>")
    data = _page(b"q 1 0 0 1 30 40 cm /Fm0 Do Q /Fm1 Do", outer, inner)
    _same(data)
    path = tmp_path / "forms.pdf"
    path.write_bytes(data)
    with guard.open_pdf(str(path), "Forms") as pdf:
        (page,) = guard.list_pages(pdf, "Forms")
        guard.parse_page(page, 0, "Forms")
        assert len(page.lines) == 10


def test_images_are_placed_as_pdfminer_places_them() -> None:
    image = stream(
        b"\x00\x80\xff\x40",
        "/Subtype /Image /Width 2 /Height 2 /ColorSpace /DeviceGray "
        "/BitsPerComponent 8 ",
    )
    _same(
        _page(
            b"q 200 0 0 100 50 600 cm /Fm0 Do Q q 0 50 -50 0 300 300 cm /Fm0 Do Q",
            image,
        )
    )


def test_text_printed_twice_a_hair_apart_is_read_twice() -> None:
    # pdfium's text page keeps only the first copy (as some programs fake
    # bold); pdfminer reads both, and Star Ground drops both as overprint.
    _same(
        _page(
            b"BT /F1 10 Tf 50 700 Td (R7 THRESHLD) Tj ET "
            b"BT /F1 10 Tf 50.3 700.2 Td (R7 THRESHLD) Tj ET "
            b"BT /F1 10 Tf 50 600 Td (R8) Tj ET"
        )
    )


def test_a_space_set_on_its_own_is_read() -> None:
    # A space draws nothing, so pdfium's text page leaves out a text object
    # holding only one, as typesetters that place each word write them.
    _same(
        _page(
            b"BT /F1 10 Tf 50 700 Td (Mount) Tj ET BT /F1 10 Tf 82.8 700 Td ( ) Tj ET "
            b"BT /F1 10 Tf 85.6 700 Td (the) Tj ET"
        )
    )


def test_a_glyph_mapped_to_no_text_is_named_by_its_code() -> None:
    # pdfminer names a glyph its font gives no text by its code, which the
    # title reader refuses ('NostalgiTone 70s Bri(cid:21)sh').
    for _, want, have in _both(_page(b"BT /F1 10 Tf 50 700 Td (Bri\x15sh) Tj ET")):
        assert have["text"] == want["text"]
    with guard.open_pdf(_page(b"BT /F1 10 Tf 50 700 Td (Bri\x15sh) Tj ET"), "T") as pdf:
        (page,) = guard.list_pages(pdf, "T")
        guard.parse_page(page, 0, "T")
        assert "(cid:21)" in "".join(c["text"] for c in page.chars)


def test_fractional_widths_set_characters_where_pdfminer_does() -> None:
    # pdfium keeps widths in whole thousandths of an em: a font of widths
    # like 556.15234 sets each character short, and the line drifts.
    widths = " ".join(["556.15234"] * 95)
    font = (
        b"<< /Type /Font /Subtype /TrueType /BaseFont /Fractional /FirstChar 32 "
        b"/LastChar 126 /Widths [" + widths.encode() + b"] /FontDescriptor "
        b"<< /Type /FontDescriptor /FontName /Fractional /Flags 32 /Descent -210 "
        b"/Ascent 900 /FontBBox [0 -210 1000 900] /ItalicAngle 0 /StemV 80 >> >>"
    )
    _same(
        _page(b"BT /F1 12 Tf 50 700 Td (R1 10k R2 22k R3 47k R4 100k) Tj ET", font=font)
    )


def _pdfium_page(data: bytes) -> Iterator[Any]:
    document = pdfium.PdfDocument(data)
    page = document[0]
    try:
        yield page
    finally:
        page.close()
        document.close()


_IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def test_a_page_of_too_many_shapes_is_refused_from_its_count() -> None:
    data = _page(b"0 0 1 1 re f " * 20_000)
    for page in _pdfium_page(data):
        with pytest.raises(PageRefusedError) as refused:
            PageReader().read(page, _IDENTITY, Limits(20_000, 1 << 20), {})
        assert refused.value.refusal is Refusal.HEAVY
        # Within the budget, every shape is kept.
        read = PageReader().read(page, _IDENTITY, Limits(20_000, 128 << 20), {})
        assert len(read.paths) == 20_000


def test_a_path_of_too_many_segments_is_refused_from_its_count() -> None:
    data = _page(b"0 0 m " + b"1 1 l " * 50_000 + b"S")
    for page in _pdfium_page(data):
        with pytest.raises(PageRefusedError) as refused:
            PageReader().read(page, _IDENTITY, Limits(20_000, 16 << 20), {})
        assert refused.value.refusal is Refusal.HEAVY


def test_a_page_of_too_many_characters_is_refused() -> None:
    data = _page(b"BT /F1 2 Tf 10 700 Td (" + b"1 " * 600 + b") Tj ET")
    for page in _pdfium_page(data):
        with pytest.raises(PageRefusedError) as refused:
            PageReader().read(page, _IDENTITY, Limits(500, 64 << 20), {})
        assert refused.value.refusal is Refusal.CROWDED


def test_a_page_of_forms_within_forms_is_refused_from_their_counts() -> None:
    # Each form holds 2,000 rectangles; pdfium's counts are read, not them.
    shapes = _form(b"0 0 1 1 re f " * 2_000)
    holder = _form(b"/Fm1 Do " * 20, more="/XObject << /Fm1 7 0 R >>")
    data = _page(b"/Fm0 Do", holder, shapes)
    for page in _pdfium_page(data):
        with pytest.raises(PageRefusedError) as refused:
            PageReader().read(page, _IDENTITY, Limits(20_000, 16 << 20), {})
        assert refused.value.refusal is Refusal.HEAVY


def test_rendering_is_pdfplumbers() -> None:
    data = _page(_TEXT + b" " + _SHAPES)
    with pdfplumber.open(io.BytesIO(data)) as reference:
        expected = reference.pages[0].to_image(resolution=100).original
    with guard.open_pdf(data, "Render") as pdf:
        (page,) = guard.list_pages(pdf, "Render")
        got = page.to_image(resolution=100).original
    assert got.size == expected.size
    assert got.tobytes() == expected.tobytes()


def test_the_same_image_on_two_pages_has_one_digest() -> None:
    image = b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 "
    image += b"/ColorSpace /DeviceGray /BitsPerComponent 8 /Length 1 >>\nstream\n"
    image += b"\x80\nendstream"
    other = image.replace(b"\x80\n", b"\x40\n")
    data = assemble(
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 5 0 R "
        b"/Resources << /XObject << /Im0 6 0 R /Im1 7 0 R >> >> >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 5 0 R "
        b"/Resources << /XObject << /Im0 6 0 R /Im1 7 0 R >> >> >>",
        stream(b"q 100 0 0 100 0 0 cm /Im0 Do Q q 50 0 0 50 200 200 cm /Im1 Do Q"),
        image,
        other,
    )
    with guard.open_pdf(data, "Images") as pdf:
        first, second = guard.list_pages(pdf, "Images")
        digests = [first.image_digests(), second.image_digests()]
    assert digests[0] == digests[1]
    assert digests[0][0] != digests[0][1]


def test_the_worker_stops_with_its_document() -> None:
    with guard.open_pdf(text_pdf("R1 10k"), "Stops") as pdf:
        (page,) = guard.list_pages(pdf, "Stops")
        guard.parse_page(page, 0, "Stops")
        worker = pdf.pdfium._process
        assert worker.is_alive()
    assert not worker.is_alive()


# Workers put in the real one's place. A worker is started by the fork
# server, so they're found by name, from this module. A crash is a signal
# that ends the worker with no Python exception: SIGTERM, since SIGSEGV and
# SIGABRT (pdfium's real crashes, told apart by `test_deaths_are_told_apart`)
# leave a crash report behind on macOS.


def dying_on_opening(connection: Connection) -> None:
    connection.recv()
    connection.recv_bytes()
    os.kill(os.getpid(), signal.SIGTERM)


def dying_on_a_page(connection: Connection) -> None:
    connection.recv()
    data = connection.recv_bytes()
    connection.send(pdfium_worker.Opened(len(pdfium.PdfDocument(data))))
    connection.recv()
    os.kill(os.getpid(), signal.SIGTERM)


def killed_on_a_page(connection: Connection) -> None:
    connection.recv()
    data = connection.recv_bytes()
    connection.send(pdfium_worker.Opened(len(pdfium.PdfDocument(data))))
    connection.recv()
    os.kill(os.getpid(), signal.SIGKILL)


def stalling(connection: Connection) -> None:
    connection.recv()
    connection.recv_bytes()
    time.sleep(60)


def failing(connection: Connection) -> None:
    connection.recv()
    data = connection.recv_bytes()
    connection.send(pdfium_worker.Opened(len(pdfium.PdfDocument(data))))
    connection.recv()
    connection.send(pdfium_worker.Failed("Traceback: ValueError: the worker's bug"))


def _reading(content: bytes) -> Any:
    return BOMParserContext().process(
        InputMethod.UPLOAD_FILE, FileUpload("crash.pdf", content), "X"
    )


@pytest.mark.parametrize("worker", [dying_on_opening, dying_on_a_page])
def test_a_crash_in_pdfium_is_explained_and_the_server_carries_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker: Any
) -> None:
    content = text_pdf("R1 10k")
    path = tmp_path / "crash.pdf"
    path.write_bytes(content)
    monkeypatch.setattr(pdfium_worker, "WORKER", worker)
    with pytest.raises(CrashedPageError):
        parse_pdf(str(path), "Crash")
    (error,) = _reading(content).stats.errors
    assert error.kind == ErrorKind.UNREADABLE_PDF
    assert error.bug is None
    if worker is dying_on_a_page:
        assert error.message.startswith("Page 1 of this PDF")

    # The server's process lives on, and reads the next document.
    client = TestClient(create_app(Settings(requests_per_minute=10_000)))
    crashed = client.post(
        "/api/documents/read",
        files={"file": ("crash.pdf", content, "application/pdf")},
    )
    assert crashed.status_code == 200
    assert "damaged in a way that stopped Star Ground" in crashed.text
    monkeypatch.setattr(pdfium_worker, "WORKER", pdfium_worker.serve)
    read = client.post(
        "/api/documents/read",
        files={"file": ("fine.pdf", text_pdf("R2 22k"), "application/pdf")},
    )
    assert read.status_code == 200
    assert '"parts_found":1' in read.text


def test_a_worker_killed_for_its_memory_is_a_heavy_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "killed.pdf"
    path.write_bytes(text_pdf("R1 10k"))
    monkeypatch.setattr(pdfium_worker, "WORKER", killed_on_a_page)
    with pytest.raises(HeavyPageError):
        parse_pdf(str(path), "Killed")


@pytest.mark.parametrize(
    ("code", "page", "expected"),
    [
        (-signal.SIGSEGV, 2, CrashedPageError),
        (-signal.SIGABRT, 2, CrashedPageError),
        (-signal.SIGBUS, None, CrashedPageError),
        (-signal.SIGTERM, 2, CrashedPageError),
        (1, 2, CrashedPageError),
        (-signal.SIGKILL, 2, HeavyPageError),
        (-signal.SIGKILL, None, HeavyStreamError),
    ],
)
def test_deaths_are_told_apart(code: int, page: int | None, expected: type) -> None:
    error = pdfium_worker.death_error(code, page)
    assert type(error) is expected
    assert error.kind == ErrorKind.UNREADABLE_PDF


def test_a_stalled_worker_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "stall.pdf"
    path.write_bytes(text_pdf("R1 10k"))
    monkeypatch.setattr(pdfium_worker, "WORKER", stalling)
    monkeypatch.setattr(pdfium_worker, "REQUEST_SECONDS", 0.5)
    start = time.monotonic()
    with pytest.raises(HeavyStreamError):
        parse_pdf(str(path), "Stall")
    assert time.monotonic() - start < 10


def test_a_bug_in_the_worker_is_reported_as_a_bug(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(pdfium_worker, "WORKER", failing)
    (error,) = _reading(text_pdf("R1 10k")).stats.errors
    assert error.kind == ErrorKind.BUG
    assert error.bug is not None
    assert "the worker's bug" not in error.message
    assert "the worker's bug" in caplog.text


def test_refusals_reach_the_builder_as_before(tmp_path: Path) -> None:
    crowded = tmp_path / "crowded.pdf"
    crowded.write_bytes(
        _page(
            b"BT /F1 2 Tf 10 700 Td (" + b"1" * (guard.MAX_PAGE_CHARS + 1) + b") Tj ET"
        )
    )
    with pytest.raises(CrowdedPageError):
        parse_pdf(str(crowded), "Crowded")
    heavy = tmp_path / "heavy.pdf"
    heavy.write_bytes(_page(b"0 0 1 1 re f " * 120_000))
    with pytest.raises(HeavyPageError):
        parse_pdf(str(heavy), "Heavy")


@pytest.mark.skipif(sys.platform != "linux", reason="macOS doesn't limit memory")
def test_a_worker_past_its_memory_is_refused_not_a_bug(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 40,000 lines are well within the page's budget, but not a worker's
    # address space this small: the page fails, as the builder's error.
    monkeypatch.setattr(pdfium_worker, "MEMORY_BYTES", 160 << 20)
    path = tmp_path / "hungry.pdf"
    path.write_bytes(_page(b"0 0 m 1 1 l S " * 40_000))
    with pytest.raises((HeavyPageError, CrashedPageError)):
        parse_pdf(str(path), "Hungry")
    (error,) = _reading(path.read_bytes()).stats.errors
    assert error.kind == ErrorKind.UNREADABLE_PDF
    assert error.bug is None


def test_the_server_starts_a_worker_as_it_starts(mocker: Any) -> None:
    warm = mocker.patch.object(pdfium_worker, "warm")
    with TestClient(create_app(Settings())):
        deadline = time.monotonic() + 10
        while not warm.called and time.monotonic() < deadline:
            time.sleep(0.01)
    warm.assert_called_once_with()


def test_warming_leaves_a_worker_ready() -> None:
    pdfium_worker.warm()
    started = pdfium_worker._STANDBY.take(pdfium_worker.serve)
    assert started.process.is_alive()
    started.connection.close()
    started.process.join(5)
