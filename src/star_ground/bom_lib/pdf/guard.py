"""Opens a PDF and reads its pages within bounds, for every reader of one.

A build document is a few hundred kilobytes; a hostile upload can ask a
reader for gigabytes from far less. So each place Star Ground opens a PDF
goes through here: `open_pdf` bounds what the structure decodes to as
pdfminer opens the file, `list_pages` the page count, and a page
(`GuardedPage`) what it runs and what is kept of it as pdfium reads it.

pdfminer reads the document's structure (its objects, page tree and page
sizes), which pdfplumber is built on. pdfium reads each page's drawing, in a
worker process of the document's own (`pdfium_worker`), and its characters,
shapes and images become pdfplumber's objects (`pdfium_objects`).
"""

import logging
import numbers
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from io import BufferedReader, BytesIO
from typing import Any, BinaryIO, NoReturn, cast

from pdfminer.layout import LTPage
from pdfminer.pdfinterp import PDFResourceManager
from pdfminer.pdfpage import PDFPage
from pdfminer.pdfparser import PDFParser
from pdfminer.pdftypes import PDFStream, resolve_all
from pdfminer.psparser import PSStackEntry
from pdfplumber.display import DEFAULT_RESOLUTION, PageImage
from pdfplumber.page import Page
from pdfplumber.pdf import PDF
from pdfplumber.utils.exceptions import MalformedPDFException, PdfminerException
from pdfplumber.utils.pdfinternals import resolve_and_decode

from star_ground.bom_lib.errors import (
    HeavyPageError,
    HeavyStreamError,
    StarGroundError,
    TooManyPagesError,
    UnreadablePdfError,
)
from star_ground.bom_lib.pdf.content import OpaqueStreamError, content_bytes, decoded
from star_ground.bom_lib.pdf.crypt import CryptDocument
from star_ground.bom_lib.pdf.fonts import page_fonts
from star_ground.bom_lib.pdf.pdfium_objects import Limits, Matrix
from star_ground.bom_lib.pdf.pdfium_worker import PageRequest, PdfiumDocument

logger = logging.getLogger(__name__)

# The most pages a PDF may have. The longest corpus document has 34; a longer
# one isn't a build document, and every page costs seconds of shared CPU.
MAX_PDF_PAGES = 60
# The most characters a page may hold. The sample documents' busiest page
# holds 2,142, and a page of 6pt text about 10,000. Reading time grows with
# the characters (a page of 60,000 takes seconds), so a page past this is
# refused from pdfium's count, before any character is made.
MAX_PAGE_CHARS = 20_000
# The most bytes of drawing instructions a page may run: its content streams
# and the forms they draw, a form counted every time it's drawn (see
# `content_bytes`). They compress a thousandfold or more, so this is what
# stops a small upload asking pdfium to decode gigabytes. Schematics and
# board art drawn as vector paths run the most: of the 1,241 build documents
# in the local corpus, 11 have a page past 1 MiB and the busiest runs
# 3,089,047 bytes (Tonepad Rebote 3 Delay, page 1).
MAX_PAGE_CONTENT_BYTES = 4 << 20
# The most memory a page's objects may take, estimated from what pdfium
# holds of the page before any object is made (`pdfium_objects`). Memory
# follows what a page draws, not its bytes: a page of drawing instructions at
# the bound above takes about 90 MiB when it's a schematic, and several GiB
# when it draws only tiny filled rectangles or text, so a page is refused
# from its counts before its objects are made. The corpus's busiest layouts
# are estimated at 107 MiB (GuitarPCB DumbleTone Deluxe, page 2) and 99 MiB
# (Tonepad Rebote 3 Delay, page 1, which tracemalloc measures at about 90
# MiB); a schematic drawn the same way up to the bound above would take
# about 170 MiB.
MAX_PAGE_LAYOUT_BYTES = 192 << 20
# The most bytes all of a document's streams may decode to. pdfminer decodes
# the streams holding a file's objects and cross-reference table as it opens
# it, whole, and keeps what any stream decodes to. The sample documents'
# streams decode to 400,000 bytes in all; even a page at the bound above on
# each of 60 pages is 63 MiB.
MAX_DOCUMENT_STREAM_BYTES = 64 << 20


class _Budget:
    """What a document's streams may still decode to."""

    def __init__(self) -> None:
        self.left = MAX_DOCUMENT_STREAM_BYTES


class _GuardedStream(PDFStream):
    """A stream that refuses to decode past its document's budget."""

    def __init__(
        self,
        stream: PDFStream,
        budget: _Budget,
    ) -> None:
        super().__init__(stream.attrs, stream.rawdata or b"", stream.decipher)
        self._budget = budget

    def decode(self) -> None:
        """Decodes the stream, after finding it within the budget.

        What the budget was checked with is kept as the stream's data, so the
        stream is decrypted and decoded once. A stream whose filters use a
        predictor, which `decoded` leaves out, is decoded again by pdfminer
        (they're the small cross-reference streams).

        Raises:
            HeavyStreamError: The stream decodes to more than the budget has
                left, or is damaged after a first filter.
        """
        if self.data is None and self.rawdata is not None:
            data = self._check()
            if data is not None and not any(
                isinstance(params, dict) and "Predictor" in params
                for _, params in self.get_filters()
            ):
                self.data, self.rawdata = data, None
                return
        super().decode()

    def _check(self) -> bytes | None:
        """What the stream decodes to, charged to the budget.

        Returns:
            The data, or None for a stream `decoded` can't bound.
        """

        def mend(step: int, data: bytes) -> None:
            # pdfminer's way of reading damaged Flate data takes quadratic
            # time; whole data is read at once. Only a first filter's data
            # is mended: after another filter, the damage is refused.
            if step:
                raise HeavyStreamError
            self.rawdata = zlib.compress(data, 1)
            self.decipher = None

        try:
            data = decoded(self, self._budget.left, mend)
        except OpaqueStreamError:
            return None  # Images, which pdfminer never reads.
        if data is None:
            raise HeavyStreamError
        self._budget.left -= len(data)
        return data


class _GuardedParser(PDFParser):
    """A parser whose streams decode within a budget."""

    def __init__(self, fp: BinaryIO) -> None:
        super().__init__(fp)
        self._budget = _Budget()

    def push(self, *objs: PSStackEntry[Any]) -> None:
        super().push(
            *(
                (pos, _GuardedStream(obj, self._budget))
                if isinstance(obj, PDFStream)
                else (pos, obj)
                for pos, obj in objs
            )
        )


def _page_matrix(page: PDFPage) -> Matrix:
    """The matrix pdfminer lays a page out with, from its PDF coordinates.

    Its rotation is applied and its MediaBox's corner moved to the origin,
    as `PDFPageInterpreter.process_page` does.
    """
    x0, y0, x1, y1 = page.mediabox
    match page.rotate:
        case 90:
            return (0, -1, 1, 0, -y0, x1)
        case 180:
            return (-1, 0, 0, -1, x1, y1)
        case 270:
            return (0, 1, -1, 0, y1, -x0)
    return (1, 0, 0, 1, -x0, -y0)


class GuardedPage(Page):
    """A pdfplumber page whose objects pdfium reads, within bounds.

    pdfplumber lays a page out with pdfminer and makes its objects of the
    layout; this makes the same objects of what pdfium reads
    (`pdfium_objects`), in a worker process (`pdfium_worker`). pdfminer
    still reads the document's structure: its page tree, each page's size,
    and how many bytes its drawing instructions run.
    """

    pdf: GuardedPDF

    @property
    def layout(self) -> LTPage:
        """Not kept: pdfium reads the page, not pdfminer's layout.

        Raises:
            AttributeError: Always.
        """
        raise AttributeError("A GuardedPage has no pdfminer layout")

    def parse_objects(self) -> dict[str, list[dict[str, Any]]]:
        """The page's characters, shapes and images, as pdfplumber's objects.

        Raises:
            HeavyPageError: Its drawing instructions pass
                `MAX_PAGE_CONTENT_BYTES`, or its objects
                `MAX_PAGE_LAYOUT_BYTES`.
            CrowdedPageError: It holds more than `MAX_PAGE_CHARS` characters.
            UnreadablePdfError: pdfium can't read it.
            CrashedPageError: It crashed pdfium.
            HeavyStreamError: Its streams decode to more than the document's
                budget.
            PdfminerException: pdfminer can't read the streams it draws.
        """
        request = self._ready or self._request()
        read = self.pdf.pdfium.read_page(request)
        self._read_next()
        objects: dict[str, list[dict[str, Any]]] = {}
        number = self.page_number
        if read.chars:
            objects["char"] = [
                self._placed(
                    {
                        "x0": c.x0,
                        "y0": c.y0,
                        "x1": c.x1,
                        "y1": c.y1,
                        "width": c.x1 - c.x0,
                        "height": c.y1 - c.y0,
                        "matrix": c.matrix,
                        "fontname": c.fontname,
                        "adv": c.adv,
                        "upright": c.upright,
                        "size": c.size,
                        "mcid": c.mcid,
                        "tag": c.tag,
                        "object_type": "char",
                        "page_number": number,
                        "text": c.text,
                        "stroking_color": c.stroking_color,
                        "non_stroking_color": c.non_stroking_color,
                    }
                )
                for c in read.chars
            ]
        for p in read.paths:
            objects.setdefault(p.object_type, []).append(
                self._placed(
                    {
                        "x0": p.x0,
                        "y0": p.y0,
                        "x1": p.x1,
                        "y1": p.y1,
                        "width": p.x1 - p.x0,
                        "height": p.y1 - p.y0,
                        "pts": [self.point2coord(pt) for pt in p.pts],
                        "linewidth": p.linewidth,
                        "stroke": p.stroke,
                        "fill": p.fill,
                        "evenodd": p.evenodd,
                        "stroking_color": p.stroking_color,
                        "non_stroking_color": p.non_stroking_color,
                        "mcid": p.mcid,
                        "tag": p.tag,
                        "object_type": p.object_type,
                        "page_number": number,
                        "path": [
                            (op, *map(self.point2coord, points))
                            for op, *points in p.path
                        ],
                        "dash": p.dash,
                    }
                )
            )
        if read.images:
            objects["image"] = [
                self._placed(
                    {
                        "x0": i.x0,
                        "y0": i.y0,
                        "x1": i.x1,
                        "y1": i.y1,
                        "width": i.x1 - i.x0,
                        "height": i.y1 - i.y0,
                        "srcsize": i.srcsize,
                        "mcid": i.mcid,
                        "tag": i.tag,
                        "object_type": "image",
                        "page_number": number,
                    }
                )
                for i in read.images
            ]
        return objects

    # A page's request, made when the page before it was read (`_read_next`).
    _ready: PageRequest | None = None

    def _request(self) -> PageRequest:
        """What pdfium's worker needs to read the page, once it's checked.

        Raises:
            HeavyPageError: Its drawing instructions pass
                `MAX_PAGE_CONTENT_BYTES`.
            HeavyStreamError: Its streams decode to more than the document's
                budget.
            UnreadablePdfError: An encrypted stream is damaged.
            PdfminerException: pdfminer can't read the streams it draws.
        """
        try:
            ran = content_bytes(self.page_obj, MAX_PAGE_CONTENT_BYTES)
        except StarGroundError:
            raise
        except Exception as e:
            # pdfminer can't read the structure the page draws with.
            raise PdfminerException(e) from e
        if ran is None:
            raise HeavyPageError(self.page_number)
        return PageRequest(
            self.page_number - 1,
            _page_matrix(self.page_obj),
            Limits(MAX_PAGE_CHARS, MAX_PAGE_LAYOUT_BYTES),
            page_fonts(self.page_obj, self.pdf.rsrcmgr),
        )

    def _read_next(self) -> None:
        """Starts pdfium's worker reading the next page, while this one's read.

        Every reader reads a document's pages in order, so the worker reads
        the next while Star Ground reads this one. A next page that fails its
        checks is left to fail when it's read itself.
        """
        pages = self.pdf.pages
        if self.page_number >= len(pages):
            return
        following = pages[self.page_number]
        if following._ready is not None or hasattr(following, "_objects"):
            return
        try:
            following._ready = following._request()
        except Exception:
            return  # Raised again when it's read.
        self.pdf.pdfium.read_ahead(following._ready)

    def _placed(self, attr: dict[str, Any]) -> dict[str, Any]:
        """An object placed on the page as pdfplumber's `process_object` places it.

        pdfminer measures from the MediaBox's corner, upwards; pdfplumber
        from the page's top, in the document's coordinates.
        """
        mb_x0, mb_top = self.mediabox[:2]
        attr["top"] = (self.height - attr["y1"]) + mb_top
        attr["bottom"] = (self.height - attr["y0"]) + mb_top
        attr["doctop"] = self.initial_doctop + attr["top"]
        if mb_x0 != 0:
            attr["x0"] = attr["x0"] + mb_x0
            attr["x1"] = attr["x1"] + mb_x0
        return attr

    def image_digests(self) -> list[str]:
        """A digest of each image's data, in the order `images` lists them.

        Two images with the same data have the same digest, on any page.

        Raises:
            The errors of `parse_objects`.
        """
        return self.pdf.pdfium.image_digests(self.page_number - 1)

    def to_image(
        self,
        resolution: float | None = None,
        width: float | None = None,
        height: float | None = None,
        antialias: bool = False,
        force_mediabox: bool = False,
    ) -> PageImage:
        """The page rendered as pdfplumber renders it, by pdfium's worker.

        pdfplumber renders with pdfium in the server's own process; this
        renders in the document's worker, where a crash stops only the
        worker. Only a resolution is taken, and no antialiasing.

        Args:
            resolution: Pixels per inch (72 by default).
            width: Not taken.
            height: Not taken.
            antialias: Not taken.
            force_mediabox: Whether to show the MediaBox rather than the
                CropBox.

        Raises:
            ValueError: A width, height or antialiasing was asked for.
            CrashedPageError: Rendering crashed pdfium.
        """
        if width is not None or height is not None or antialias:
            raise ValueError("A guarded page renders at a resolution only")
        resolution = resolution or DEFAULT_RESOLUTION
        original = self.pdf.pdfium.render(self.page_number - 1, resolution / 72)
        return PageImage(
            self,
            original=original,
            resolution=resolution,
            force_mediabox=force_mediabox,
        )


class GuardedPDF(PDF):
    """A pdfplumber document that decodes within bounds.

    pdfplumber builds its parser itself, so this builds the document as
    pdfplumber does, with a parser of its own. Its pages are read by pdfium,
    in a worker started when the first page is read and stopped when the
    document closes.

    Args:
        stream: The open file.
        source_name: The document, for the log.
    """

    def __init__(self, stream: BufferedReader | BytesIO, source_name: str) -> None:
        # pdfplumber's constructor, but for the parser it makes.
        self._source_name = source_name
        self._pdfium: PdfiumDocument | None = None
        self.stream = stream
        self.stream_is_external = False
        self.path = None
        self.pages_to_parse = None
        self.laparams = None
        self.password = None
        self.unicode_norm = None
        self.raise_unicode_errors = True
        try:
            self.doc = CryptDocument(_GuardedParser(stream))
        except StarGroundError:
            raise
        except Exception as e:
            raise PdfminerException(e) from e
        self.rsrcmgr = PDFResourceManager()
        self.metadata = {}
        for info in self.doc.info:
            self.metadata.update(info)
        for key, value in self.metadata.items():
            try:
                self.metadata[key] = resolve_and_decode(value)
            except Exception as e:
                # A metadata value that can't be read is no reason to fail.
                logger.info("Metadata key %s could not be read: %s", key, e)

    @property
    def pdfium(self) -> PdfiumDocument:
        """The document in pdfium's worker, which opens it as pdfminer does.

        Whether pdfium could open it is known when a page is first read
        (`PdfiumDocument.pages`).
        """
        if self._pdfium is None:
            self.stream.seek(0)
            self._pdfium = PdfiumDocument(self.stream.read(), self._source_name)
        return self._pdfium

    @property
    def pages(self) -> list[GuardedPage]:  # type: ignore[override]
        """The pages, as pdfplumber lists them, each read within bounds."""
        if not hasattr(self, "_pages"):
            self._pages: list[Page] = []
            doctop = 0.0
            for number, page_obj in enumerate(self._page_objs(), start=1):
                page = GuardedPage(self, page_obj, number, initial_doctop=doctop)
                self._pages.append(page)
                doctop += float(page.height)
        return cast(list[GuardedPage], self._pages)

    def _page_objs(self) -> Iterator[PDFPage]:
        """The page tree's pages, failing as pdfplumber's listing does."""
        pages = PDFPage.create_pages(self.doc)
        while True:
            try:
                yield next(pages)
            except StopIteration:
                return
            except Exception as e:
                raise PdfminerException(e) from e

    def close(self) -> None:
        """Closes the file, the pages that were listed, and pdfium's worker.

        Unlike pdfplumber's, this doesn't list the pages first, which fails
        the same way for a damaged page tree.
        """
        pages = getattr(self, "_pages", ())
        self.flush_cache()
        for page in pages:
            page.close()
        if self._pdfium is not None:
            self._pdfium.close()
        if not self.stream_is_external:
            self.stream.close()


@contextmanager
def open_pdf(source: str | bytes, source_name: str) -> Iterator[GuardedPDF]:
    """Opens a PDF, bounding what its structure decodes to.

    Args:
        source: A path, or the PDF's bytes.
        source_name: The document, for the log.

    Yields:
        The open document, closed afterwards.

    Raises:
        UnreadablePdfError: The file can't be opened as a PDF.
        HeavyStreamError: Its structure decodes to far more than a build
            document's.
    """
    stream: BufferedReader | BytesIO | None = None
    try:
        stream = BytesIO(source) if isinstance(source, bytes) else open(source, "rb")  # noqa: SIM115
        pdf = GuardedPDF(stream, source_name)
    except StarGroundError:
        if stream is not None:
            stream.close()
        raise
    except Exception as e:
        if stream is not None:
            stream.close()
        # Whatever is raised here, the file is no PDF that can be opened.
        logger.info("Couldn't open %s as a PDF: %s", source_name, e)
        raise UnreadablePdfError from e
    try:
        # pdfium's worker opens the document while pdfminer lists its pages.
        pdf.pdfium  # noqa: B018
        yield pdf
    finally:
        pdf.close()


# The boxes pdfplumber reads from a page when the pages are listed: the
# MediaBox always, the others when the page has them.
_BOXES = ("MediaBox", "CropBox", "TrimBox", "BleedBox", "ArtBox")


def _unsized(page: PDFPage) -> bool:
    """Whether pdfplumber can't read a page's size.

    It reads each box as four numbers, and the rotation as a number. A page
    missing its MediaBox, or with a box of three numbers or a rotation that
    is text, fails with a `TypeError` or `IndexError`, not its own error.
    """
    for name in _BOXES:
        if name != "MediaBox" and name not in page.attrs:
            continue
        box = resolve_all(page.attrs.get(name))
        if not (
            isinstance(box, list)
            and len(box) >= 4
            and all(isinstance(v, numbers.Number) for v in box)
        ):
            return True
    rotation = resolve_all(page.attrs.get("Rotate"))
    return rotation is not None and not isinstance(rotation, numbers.Number)


def list_pages(pdf: GuardedPDF, source_name: str) -> list[GuardedPage]:
    """The PDF's pages, as pdfplumber lists them, if there aren't too many.

    Listing them reads the page tree and each page's size, so a damaged file
    can open and still fail here.

    Raises:
        UnreadablePdfError: The page tree or a page's size is damaged.
        TooManyPagesError: The PDF is far longer than a build document.
    """
    try:
        pages = pdf.pages
    except (PdfminerException, MalformedPDFException) as e:
        # pdfminer couldn't walk the page tree, or a box holds a non-number.
        _refuse(e, f"Couldn't list the pages of {source_name}: {e}")
    except (TypeError, IndexError) as e:
        # A box missing or too short, which pdfplumber doesn't check for. The
        # pages up to the failing one are walked again; any other failure is
        # a bug.
        if not any(_unsized(page) for page in PDFPage.create_pages(pdf.doc)):
            raise
        logger.info("A page of %s has no readable size: %s", source_name, e)
        raise UnreadablePdfError from e
    if len(pages) > MAX_PDF_PAGES:
        raise TooManyPagesError(len(pages), MAX_PDF_PAGES)
    return pages


def _refuse(error: Exception, message: str) -> NoReturn:
    """Raises Star Ground's error pdfminer wrapped, else the file is unreadable."""
    cause = error.args[0] if error.args else None
    if isinstance(cause, StarGroundError):
        raise cause from error
    logger.info(message)
    raise UnreadablePdfError from error


def parse_page(page: Page, number: int, source_name: str) -> None:
    """Reads a page's drawing, if it's readable and not far too big.

    pdfplumber reads a page when its contents are first asked for, so every
    reader of a page calls this first.

    Args:
        page: The page, as `list_pages` lists it, not yet read.
        number: The page, counting from 0.
        source_name: The document, for the log.

    Raises:
        HeavyPageError: Its drawing instructions pass `MAX_PAGE_CONTENT_BYTES`,
            or its objects `MAX_PAGE_LAYOUT_BYTES`.
        UnreadablePdfError: pdfminer can't read its structure, or pdfium its
            drawing.
        CrowdedPageError: It holds more than `MAX_PAGE_CHARS` characters.
        HeavyStreamError: Its streams decode to more than the document's
            budget.
        CrashedPageError: It crashed pdfium.
    """
    try:
        page.objects  # noqa: B018
    except PdfminerException as e:
        _refuse(e, f"Couldn't read page {number + 1} of {source_name}: {e}")
