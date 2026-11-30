"""Reads a PDF with pdfium in a process of its own, so a crash stops only it.

pdfium is C++: a damaged or hostile file can make it crash (a segfault or an
abort), which takes the process with it. The server reads several documents
at once in one process, so each document is read by a worker process of its
own (`PdfiumDocument`), forked from multiprocessing's fork server, which
imports pdfium once. A worker that dies, or takes too long, fails its own
document with an error the builder can read; the server carries on.

A worker reads one document and exits: nothing a hostile file leaves in
pdfium's memory reaches another document. Starting one takes a few
milliseconds (about 4 on Linux, 8 on macOS), so one is started ahead
(`_Standby`), ready for the next document.

Each request is answered with what was asked for, a `Refused` when the page
is too big or pdfium can't read it, or a `Failed` carrying the traceback of a
bug in the worker's own code, which the reading records as a bug.
"""

import contextlib
import logging
import multiprocessing
import pickle
import resource
import signal
import sys
import threading
import traceback
import weakref
from dataclasses import dataclass
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from typing import Any

from PIL import Image

from star_ground.bom_lib.errors import (
    CrashedPageError,
    CrowdedPageError,
    HeavyPageError,
    HeavyStreamError,
    StarGroundError,
    UnreadablePdfError,
)
from star_ground.bom_lib.pdf.pdfium_objects import (
    FontFacts,
    Limits,
    Matrix,
    PageObjects,
    PageReader,
    PageRefusedError,
    Refusal,
)

logger = logging.getLogger(__name__)

# The longest a worker may take over one request: opening the document,
# reading a page, or rendering one. The corpus's busiest page reads in about
# a tenth of a second, and a page at `guard.MAX_PAGE_CONTENT_BYTES` of tiny
# shapes in about one; only a file built to stall pdfium takes longer.
REQUEST_SECONDS = 60.0
# How long a closed worker is given to exit before it's killed.
_EXIT_SECONDS = 1.0
# The most address space a worker may map, on Linux (`RLIMIT_AS`), so a
# file pdfium reads past every other bound fails its page rather than
# taking the instance. A worker starts at about 100 MiB (Python, pdfium,
# Pillow). Reading the corpus's busiest pages (Tonepad Rebote 3 Delay,
# GuitarPCB DumbleTone Deluxe) peaks at about 235 MiB, and a page of tiny
# shapes at `guard.MAX_PAGE_CONTENT_BYTES` at about 300 MiB. Rendering a page
# for OCR takes far more, since pdfium decodes a page's photos whole: of the
# 128 Five Cats documents, 4 need over 1 GiB, and the wiring diagram of the
# vintage Fuzz Face needs about 2 GiB (it fails at 1.5). So the bound is set
# above what any build document needs rather than at a share of Cloud Run's
# 2 GiB for 4 requests at once: a worker's resident memory stays well below
# what it maps, and when the instance runs short the kernel's kill of a
# worker is told as a heavy page (`death_error`). A worker past the bound
# fails its page: Python's allocations raise MemoryError (`HeavyPageError`),
# pdfium's end the worker (`CrashedPageError`). macOS doesn't enforce the
# limit, so it's left unset there.
MEMORY_BYTES = 3 << 30

_CONTEXT = multiprocessing.get_context("forkserver")
# The fork server imports pdfium and this module once, for every worker, and
# the program's main module, which a worker would otherwise import again on
# starting (multiprocessing prepares each child so).
_CONTEXT.set_forkserver_preload([__name__, "__main__"])


class WorkerBugError(Exception):
    """A bug in the worker's own code, with the worker's traceback.

    Args:
        trace: The traceback, as the worker formatted it.
    """


@dataclass(frozen=True, slots=True)
class PageRequest:
    """Read a page's objects (`PageReader.read`)."""

    index: int
    ctm: Matrix
    limits: Limits
    fonts: dict[str, FontFacts]


@dataclass(frozen=True, slots=True)
class DigestRequest:
    """Digest a page's images (`PageReader.image_digests`)."""

    index: int


@dataclass(frozen=True, slots=True)
class RenderRequest:
    """Render a page as pdfplumber's `Page.to_image` does.

    Attributes:
        index: The page, counting from 0.
        scale: Pixels per point.
    """

    index: int
    scale: float


@dataclass(frozen=True, slots=True)
class Opened:
    """The document opened, with this many pages."""

    pages: int


@dataclass(frozen=True, slots=True)
class Refused:
    """The page was refused (`PageRefusedError`)."""

    refusal: Refusal


@dataclass(frozen=True, slots=True)
class Failed:
    """The worker's own code failed."""

    trace: str


@dataclass(frozen=True, slots=True)
class Rendered:
    """A rendered page: an RGB image's size and pixels."""

    size: tuple[int, int]
    pixels: bytes


Request = PageRequest | DigestRequest | RenderRequest
Answer = PageObjects | list[str] | Rendered | Refused | Failed


def _answer(document: Any, reader: PageReader, request: Request) -> Answer:
    """What the worker answers a request with."""
    import pypdfium2 as pdfium

    try:
        page = document[request.index]
    except pdfium.PdfiumError:
        return Refused(Refusal.UNREADABLE)
    try:
        match request:
            case PageRequest(ctm=ctm, limits=limits, fonts=fonts):
                return reader.read(page, ctm, limits, fonts)
            case DigestRequest():
                return reader.image_digests(page)
            case RenderRequest(scale=scale):
                # pdfplumber's `get_page_image`, which opens the file again
                # in the server's own process.
                image = (
                    page.render(
                        scale=scale,
                        no_smoothtext=True,
                        no_smoothpath=True,
                        no_smoothimage=True,
                        prefer_bgrx=True,
                    )
                    .to_pil()
                    .convert("RGB")
                )
                return Rendered(image.size, image.tobytes())
    except PageRefusedError as e:
        return Refused(e.refusal)
    except MemoryError:
        return Refused(Refusal.HEAVY)
    finally:
        page.close()


def serve(connection: Connection) -> None:
    """A worker's life: open the document it's sent, then answer requests.

    The first message is the most memory it may map (`MEMORY_BYTES`), the
    second the PDF's bytes; then each request is answered in turn, until the
    parent sends None or goes away.

    Args:
        connection: The worker's end of the pipe to its parent.
    """
    import pypdfium2 as pdfium

    try:
        memory = connection.recv()
        if sys.platform == "linux":
            resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
        data = connection.recv_bytes()
    except EOFError:
        return  # A standby nobody took.
    try:
        document = pdfium.PdfDocument(data)
    except pdfium.PdfiumError:
        connection.send(Refused(Refusal.UNREADABLE))
        return
    reader = PageReader()
    connection.send(Opened(len(document)))
    while True:
        try:
            request = connection.recv()
        except EOFError:
            break
        if request is None:
            break
        try:
            answer = _answer(document, reader, request)
        except Exception:
            answer = Failed(traceback.format_exc())
        try:
            data = pickle.dumps(answer, pickle.HIGHEST_PROTOCOL)
        except MemoryError:
            data = pickle.dumps(Refused(Refusal.HEAVY))
        del answer
        connection.send_bytes(data)
    document.close()


# The function a worker runs; tests put one in its place that crashes.
WORKER = serve


@dataclass(frozen=True, slots=True)
class _Started:
    """A worker started, waiting for its document."""

    process: BaseProcess
    connection: Connection
    target: Any


def _start(target: Any) -> _Started:
    parent, child = _CONTEXT.Pipe()
    process = _CONTEXT.Process(target=target, args=(child,), daemon=True)
    process.start()
    child.close()
    return _Started(process, parent, target)


class _Standby:
    """A worker started ahead, for the next document to take."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ready: _Started | None = None

    def warm(self) -> None:
        """Starts a worker for later, if none is waiting."""
        with self._lock:
            if self._ready is None:
                self._ready = _start(serve)

    def take(self, target: Any) -> _Started:
        """A started worker running `target`, and another started for later."""
        with self._lock:
            ready, self._ready = self._ready, None
            if ready is not None and (
                ready.target is not target or not ready.process.is_alive()
            ):
                ready.connection.close()
                ready = None
            if ready is None:
                ready = _start(target)
            if target is serve:
                self._ready = _start(target)
            return ready


_STANDBY = _Standby()


def warm() -> None:
    """Starts the fork server and a worker, ready for the first document.

    Starting the fork server takes about a third of a second, which the
    first document read would otherwise wait for. A server calls this as it
    starts; anything else starts them when it first reads a PDF.
    """
    _STANDBY.warm()


def _stop(process: BaseProcess, connection: Connection) -> None:
    """Asks a worker to exit, and kills it if it doesn't."""
    with contextlib.suppress(OSError, ValueError):
        connection.send(None)
    connection.close()
    process.join(_EXIT_SECONDS)
    if process.is_alive():
        process.kill()
        process.join(_EXIT_SECONDS)


def death_error(code: int | None, page: int | None) -> StarGroundError:
    """The error a worker's death on a page is told as.

    A worker killed from outside (`SIGKILL`: on Linux, the kernel short of
    memory) was holding a page too big; any other death (pdfium's segfault
    or abort, or an exit without answering) is a file pdfium can't read.

    Args:
        code: The worker's exit code, negative for the signal that ended it.
        page: The page it was reading, counting from 1, or None when the
            file was opening.
    """
    if code == -signal.SIGKILL:
        return HeavyPageError(page) if page is not None else HeavyStreamError()
    return CrashedPageError(page)


class PdfiumDocument:
    """A PDF open in a pdfium worker of its own, until it's closed.

    Every answer that isn't what was asked for is raised as the error the
    builder sees, on the page it was read for.

    The worker is sent the document at once, and opens it while the caller
    goes on; whether it could is known at the first request (`pages`).

    Args:
        data: The PDF's bytes.
        source_name: The document, for the log.
    """

    def __init__(self, data: bytes, source_name: str) -> None:
        self._source_name = source_name
        # The page being read ahead, and answers to pages read ahead.
        self._ahead: PageRequest | None = None
        self._early: dict[int, Answer] = {}
        started = _STANDBY.take(WORKER)
        self._process = started.process
        self._connection = started.connection
        self._closer = weakref.finalize(self, _stop, self._process, self._connection)
        with contextlib.suppress(OSError):  # It died; receiving says how.
            self._connection.send(MEMORY_BYTES)
            self._connection.send_bytes(data)
        self._pages: int | None = None

    @property
    def pages(self) -> int:
        """How many pages pdfium finds, once it has opened the document.

        The worker opens it while pdfminer does, and this waits for it.

        Raises:
            UnreadablePdfError: pdfium can't open the file.
            CrashedPageError: The file crashed pdfium as it opened.
            HeavyStreamError: Opening it took longer than `REQUEST_SECONDS`.
        """
        if self._pages is None:
            opened = self._receive(None)
            if isinstance(opened, Refused):
                self.close()
                logger.info("pdfium couldn't open %s", self._source_name)
                raise UnreadablePdfError
            if not isinstance(opened, Opened):
                self.close()
                raise WorkerBugError(f"The worker answered {opened!r} to the document")
            self._pages = opened.pages
        return self._pages

    def read_page(self, request: PageRequest) -> PageObjects:
        """A page's objects (`PageReader.read`), read ahead or now.

        Args:
            request: The page, and what reading it takes.

        Raises:
            CrowdedPageError: It holds more than `limits.chars` characters.
            HeavyPageError: Its objects would take more than
                `limits.layout_bytes`, or reading it took longer than
                `REQUEST_SECONDS`.
            UnreadablePdfError: pdfium can't read it.
            CrashedPageError: It crashed pdfium.
            WorkerBugError: The worker's own code failed.
        """
        answer = self._ask(request, request.index, request.limits)
        if not isinstance(answer, PageObjects):
            raise WorkerBugError(f"The worker answered {answer!r} to a page")
        return answer

    def read_ahead(self, request: PageRequest) -> None:
        """Starts the worker reading a page, while the caller reads another.

        Its answer is kept for `read_page`, and any failure raised then. At
        most one page is read ahead; asking for another reads none.
        """
        if (
            self._ahead is not None
            or request.index in self._early
            or not self._closer.alive
            or self._pages is None
            or not 0 <= request.index < self._pages
        ):
            return
        with contextlib.suppress(OSError):  # It died; receiving says how.
            self._connection.send(request)
        self._ahead = request

    def image_digests(self, index: int) -> list[str]:
        """A digest of each of a page's images (`PageReader.image_digests`).

        Raises:
            The errors of `read_page`.
        """
        answer = self._ask(DigestRequest(index), index, None)
        if not isinstance(answer, list):
            raise WorkerBugError(f"The worker answered {answer!r} to digests")
        return answer

    def render(self, index: int, scale: float) -> Image.Image:
        """A page rendered as pdfplumber's `Page.to_image` renders it, in RGB.

        Args:
            index: The page, counting from 0.
            scale: Pixels per point.

        Raises:
            The errors of `read_page`.
        """
        answer = self._ask(RenderRequest(index, scale), index, None)
        if not isinstance(answer, Rendered):
            raise WorkerBugError(f"The worker answered {answer!r} to a rendering")
        return Image.frombytes("RGB", answer.size, answer.pixels)

    def close(self) -> None:
        """Lets the worker go. Closing again does nothing."""
        self._closer()

    def _ask(self, request: Request, index: int, limits: Limits | None) -> Answer:
        page = index + 1
        if not 0 <= index < self.pages:
            # pdfminer found a page pdfium doesn't.
            logger.info("pdfium has no page %d in %s", page, self._source_name)
            raise UnreadablePdfError
        answer: Answer
        if isinstance(request, PageRequest) and index in self._early:
            answer = self._early.pop(index)
        elif (
            isinstance(request, PageRequest)
            and self._ahead is not None
            and self._ahead.index == index
        ):
            self._ahead = None
            answer = self._receive(page)
        else:
            self._settle()
            if not self._closer.alive:
                raise CrashedPageError(page)
            with contextlib.suppress(OSError):  # It died; receiving says how.
                self._connection.send(request)
            answer = self._receive(page)
        match answer:
            case Refused(refusal=Refusal.CROWDED):
                raise CrowdedPageError(page, limits.chars if limits else 0)
            case Refused(refusal=Refusal.HEAVY):
                raise HeavyPageError(page)
            case Refused():
                logger.info(
                    "pdfium couldn't read page %d of %s", page, self._source_name
                )
                raise UnreadablePdfError
            case Failed(trace=trace):
                raise WorkerBugError(trace)
        return answer

    def _settle(self) -> None:
        """Receives the answer to the page read ahead, if any, and keeps it.

        Raises:
            The errors of `_receive`, for the page read ahead.
        """
        if self._ahead is not None:
            ahead, self._ahead = self._ahead, None
            self._early[ahead.index] = self._receive(ahead.index + 1)

    def _receive(self, page: int | None) -> Any:
        """The worker's answer, once it comes.

        Args:
            page: The page asked about, counting from 1, or None for the
                document as it opens.

        Raises:
            CrashedPageError: The worker died.
            HeavyPageError: It took longer than `REQUEST_SECONDS` over a page,
                or was killed for its memory.
            HeavyStreamError: The same, as the document opened.
        """
        died = False
        try:
            if self._connection.poll(REQUEST_SECONDS):
                return self._connection.recv()
        except EOFError, OSError:
            died = True
        if not died:
            self._process.kill()
        self.close()
        code = self._process.exitcode
        if died:
            logger.warning(
                "pdfium's worker died (exit code %s) on page %s of %s",
                code,
                page,
                self._source_name,
            )
            raise death_error(code, page)
        logger.warning(
            "pdfium took over %d s on page %s of %s",
            REQUEST_SECONDS,
            page,
            self._source_name,
        )
        raise HeavyPageError(page) if page is not None else HeavyStreamError()
