"""Reads a PDF page's characters, paths and images with pdfium, within bounds.

pdfplumber lays a page out with pdfminer, in Python; pdfium (`pypdfium2`)
reads the same page in C++ in a fraction of the time. This reads what
pdfplumber's readers use, as pdfminer reports it: a character's box, size,
font and matrix, each painted shape as a line, rectangle or curve, and each
image's box, all in pdfminer's coordinates (y up, from the page's corner, the
page's rotation applied). `guard.GuardedPage` makes pdfplumber's objects of
them.

Where pdfium and pdfminer measure differently, pdfminer's measure is rebuilt:

- A character's box is its advance across, and from the font's descent to
  one em above it, through the character's matrix, as pdfminer draws it.
  pdfium's own ("loose") box spans the font's ascent instead, and is only
  used to find the advance. Its size is the box's height, as pdfminer's is.
- The descent of the standard fonts (Helvetica, Times-Roman…) is pdfminer's,
  from the Adobe metrics it ships: pdfium substitutes a face of its own for
  them, with other metrics.
- Letters of a ligature ('ﬁ') share one glyph, and pdfium gives each its own
  character with the glyph's box: they're joined into one, as pdfminer reads
  them.
- Characters come in the order the page draws them. pdfium's text page puts
  some text earlier, which pdfplumber's readers would see.
- A path of several shapes is a shape each (a move starts one), as pdfminer
  paints them, and each is classed as a line, rectangle or curve by
  pdfminer's rules.

Some values differ in form from pdfminer's. Nothing in Star Ground or in
pdfplumber's text and table readers reads them: a character's matrix and
`adv` include horizontal scaling (`Tz`), and its matrix's origin text rise
(`Ts`); colours are RGB from 0 to 1, as pdfium converts them, not the colour
space's own components; an image has no stream, name, colour space or bit
depth (`image_digests` stands in for reading its stream).

Everything a page keeps is counted before it's built (`Limits`), from what
pdfium holds already: a page too big to keep is refused
(`PageRefusedError`) before any of it is made into objects. This runs in a
worker process (`pdfium_worker`), never in the server's own, since a hostile
file can crash pdfium.
"""

import ctypes
import hashlib
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, NamedTuple, cast

import pypdfium2 as pdfium
import pypdfium2.raw as raw
from pdfminer.fontmetrics import FONT_METRICS

# A transformation, as PDF writes one: (a, b, c, d, e, f).
Matrix = tuple[float, float, float, float, float, float]
Point = tuple[float, float]
Box = tuple[float, float, float, float]
Color = tuple[float, ...]
# A path segment as pdfminer gives one: its operator, then its points.
PathSegment = tuple[Any, ...]

# What pdfplumber keeps of each thing a page draws, measured with
# tracemalloc on `Page.objects`: a character, a form or image, a painted
# shape, and each point of a shape's path. A filled rectangle (five points)
# takes about 4.2 KB, a line 2.9 KB, a curve 1.2 KB a segment.
CHAR_BYTES = 2_000
FIGURE_BYTES = 2_000
SHAPE_BYTES = 2_000
POINT_BYTES = 500
# Every object a page or form holds keeps at least this much: what's charged
# for each of them, from their count alone, before any is visited.
_LEAST_BYTES = min(CHAR_BYTES, FIGURE_BYTES, SHAPE_BYTES)

_IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
# The ligatures pdfium spells out, by the letters it spells them with.
_LIGATURES = {
    "ff": "\ufb00",
    "fi": "\ufb01",
    "fl": "\ufb02",
    "ffi": "\ufb03",
    "ffl": "\ufb04",
    "ft": "\ufb05",
    "st": "\ufb06",
}
# A text object narrower than this draws nothing, and pdfium's text page
# leaves it out (`kSizeEpsilon`).
_EMPTY = 0.01
# pdfium's text page leaves out a text object repeating one of this many
# before it.
_REPEATS = 5
# What a text object drawing nothing sets, most likely first: a space, a
# zero-width space (as Word sets in Gautami), a tab, a no-break space.
_BLANKS = (" ", "\u200b", "\t", "\u00a0")
# A character no font has (one for private use): pdfium measures it at the
# font's default width.
_ABSENT = 0xF8FF
# Bytes kept of a font's or mark's name.
_NAME_BYTES = 256
# The most forms within forms followed. `content.content_bytes` refuses a
# page whose forms nest deeper than 16 before pdfium reads it.
_MAX_DEPTH = 32


class Refusal(StrEnum):
    """Why a page was refused rather than read."""

    CROWDED = "crowded"
    HEAVY = "heavy"
    UNREADABLE = "unreadable"


class PageRefusedError(Exception):
    """A page too big to keep, or one pdfium can't read.

    Args:
        refusal: Why it was refused.
    """

    def __init__(self, refusal: Refusal) -> None:
        super().__init__(refusal.value)
        self.refusal = refusal


@dataclass(frozen=True, slots=True)
class Limits:
    """The most a page may keep.

    Attributes:
        chars: The most characters.
        layout_bytes: The most memory its objects may take, estimated with
            `CHAR_BYTES`, `FIGURE_BYTES`, `SHAPE_BYTES` and `POINT_BYTES`.
    """

    chars: int
    layout_bytes: int


class FontFacts(NamedTuple):
    """A font as pdfminer measures it, from its dictionary (`fonts.page_fonts`).

    Attributes:
        fontname: pdfminer's name for it: its descriptor's `/FontName`.
        descent: Its descent below the baseline, per unit of size.
        widths: Characters' advances per unit of size, by text, where pdfium
            rounds the font's widths (`fonts._widths`); empty where it
            doesn't.
    """

    fontname: str
    descent: float
    widths: dict[str, float]


class CharRecord(NamedTuple):
    """A character, as pdfminer's `LTChar` holds it."""

    text: str
    fontname: str
    size: float
    adv: float
    upright: bool
    x0: float
    y0: float
    x1: float
    y1: float
    matrix: Matrix
    stroking_color: Color
    non_stroking_color: Color
    mcid: int | None
    tag: str | None


class PathRecord(NamedTuple):
    """A painted shape, as pdfminer's `LTLine`, `LTRect` or `LTCurve` holds it.

    Attributes:
        object_type: 'line', 'rect' or 'curve'.
    """

    object_type: str
    x0: float
    y0: float
    x1: float
    y1: float
    pts: list[Point]
    path: list[PathSegment]
    linewidth: float
    stroke: bool
    fill: bool
    evenodd: bool
    stroking_color: Color | None
    non_stroking_color: Color | None
    dash: tuple[list[float], float]
    mcid: int | None
    tag: str | None


class ImageRecord(NamedTuple):
    """An image, as pdfminer's `LTImage` holds its place and size."""

    x0: float
    y0: float
    x1: float
    y1: float
    srcsize: tuple[int, int]
    mcid: int | None
    tag: str | None


@dataclass(slots=True)
class PageObjects:
    """What a page draws, each kind in the order the page draws it."""

    chars: list[CharRecord] = field(default_factory=list)
    paths: list[PathRecord] = field(default_factory=list)
    images: list[ImageRecord] = field(default_factory=list)


def multiply(m1: Matrix, m0: Matrix) -> Matrix:
    """`m1` then `m0`, as pdfminer's `mult_matrix` composes them."""
    a1, b1, c1, d1, e1, f1 = m1
    a0, b0, c0, d0, e0, f0 = m0
    return (
        a0 * a1 + c0 * b1,
        b0 * a1 + d0 * b1,
        a0 * c1 + c0 * d1,
        b0 * c1 + d0 * d1,
        a0 * e1 + c0 * f1 + e0,
        b0 * e1 + d0 * f1 + f0,
    )


def _apply(m: Matrix, x: float, y: float) -> Point:
    a, b, c, d, e, f = m
    return (a * x + c * y + e, b * x + d * y + f)


def _apply_rect(m: Matrix, x0: float, y0: float, x1: float, y1: float) -> Box:
    """The box around a rectangle through a matrix (`apply_matrix_rect`)."""
    a, b, c, d, e, f = m
    xs = (
        a * x0 + c * y0 + e,
        a * x1 + c * y0 + e,
        a * x1 + c * y1 + e,
        a * x0 + c * y1 + e,
    )
    ys = (
        b * x0 + d * y0 + f,
        b * x1 + d * y0 + f,
        b * x1 + d * y1 + f,
        b * x0 + d * y1 + f,
    )
    return (min(xs), min(ys), max(xs), max(ys))


def _address(handle: Any) -> int:
    """A pdfium handle's address, the same for every handle to one object."""
    return ctypes.cast(handle, ctypes.c_void_p).value or 0


class _Item(NamedTuple):
    """A page object found walking the page.

    Attributes:
        handle: pdfium's object.
        kind: Its type (`FPDF_PAGEOBJ_TEXT`…).
        matrix: From its coordinates to the PDF's, through its forms.
    """

    handle: Any
    kind: int
    matrix: Matrix


class _Font(NamedTuple):
    """What a character's box needs of its font.

    Attributes:
        handle: pdfium's font.
        name: pdfminer's name for it.
        widths: pdfminer's advances per unit of size, where pdfium's are
            rounded (`FontFacts.widths`).
        descent: pdfminer's descent, per unit of size (negative).
        height: pdfium's ascent less its descent, per unit of size: the
            height of pdfium's loose boxes.
    """

    handle: Any
    name: str
    descent: float
    height: float
    widths: dict[str, float]


class _Glyph(NamedTuple):
    """A character as pdfium reads it, before pdfminer's box is made of it.

    Attributes:
        key: Its text object's address.
        order: Where its text object comes in the page's drawing.
        text: Its text.
        font: Its font.
        size: The font's size.
        advance: Its advance across, before horizontal scaling.
        matrix: Its matrix in the PDF's coordinates, from its origin.
        loose: pdfium's loose box.
        stroke: Its stroking colour.
        fill: Its filling colour.
        mcid: Its marked-content ID.
        tag: Its innermost tag.
    """

    key: int
    order: int
    text: str
    font: _Font
    size: float
    advance: float
    matrix: Matrix
    loose: Box
    stroke: Color
    fill: Color
    mcid: int | None
    tag: str | None


def _char(glyph: _Glyph, ctm: Matrix) -> CharRecord:
    """A character as pdfminer's `LTChar` measures it, on the page.

    Its box spans its advance across, and from the font's descent to one em
    above it, through its matrix and then the page's.
    """
    matrix = multiply(glyph.matrix, ctm)
    descent = glyph.font.descent * glyph.size
    x0, y0, x1, y1 = _apply_rect(
        matrix, 0.0, descent, glyph.advance, descent + glyph.size
    )
    a, b, c, d = matrix[:4]
    return CharRecord(
        text=glyph.text,
        fontname=glyph.font.name,
        size=y1 - y0,
        adv=glyph.advance,
        upright=a * d > 0 and b * c <= 0,
        x0=x0,
        y0=y0,
        x1=x1,
        y1=y1,
        matrix=matrix,
        stroking_color=glyph.stroke,
        non_stroking_color=glyph.fill,
        mcid=glyph.mcid,
        tag=glyph.tag,
    )


class _Budget:
    """What a page's objects may still take."""

    def __init__(self, limit: int) -> None:
        self.left = limit

    def charge(self, size: int) -> None:
        """Takes `size` bytes from the budget.

        Raises:
            PageRefusedError: The budget is spent.
        """
        self.left -= size
        if self.left < 0:
            raise PageRefusedError(Refusal.HEAVY)


class PageReader:
    """Reads pdfium pages, with ctypes values of its own for pdfium to fill.

    A reader is used by one thread at a time; each worker process has one.
    """

    def __init__(self) -> None:
        self._rect = raw.FS_RECTF()
        self._matrix = raw.FS_MATRIX()
        self._dx = ctypes.c_double()
        self._dy = ctypes.c_double()
        self._fx = ctypes.c_float()
        self._fy = ctypes.c_float()
        self._fill = ctypes.c_int()
        self._stroke = ctypes.c_int()
        self._r = ctypes.c_uint()
        self._g = ctypes.c_uint()
        self._b = ctypes.c_uint()
        self._a = ctypes.c_uint()
        self._ux = ctypes.c_uint()
        self._uy = ctypes.c_uint()
        self._name = ctypes.create_string_buffer(_NAME_BYTES)
        self._wide = (ctypes.c_ushort * _NAME_BYTES)()
        self._length = ctypes.c_ulong()
        self._fonts: dict[int, _Font] = {}
        self._facts: dict[str, FontFacts] = {}

    def read(
        self,
        page: pdfium.PdfPage,
        ctm: Matrix,
        limits: Limits,
        fonts: dict[str, FontFacts],
    ) -> PageObjects:
        """The page's characters, shapes and images, if it can keep them.

        Args:
            page: The page, loaded.
            ctm: pdfminer's matrix from the PDF's coordinates to the page's
                (its rotation, and its MediaBox's corner at the origin).
            limits: The most the page may keep.
            fonts: The page's fonts as pdfminer measures them, by base font
                name; a font not among them is measured by pdfium.

        Raises:
            PageRefusedError: The page holds more than `limits.chars`
                characters (`Refusal.CROWDED`), or its objects would take
                more than `limits.layout_bytes` (`Refusal.HEAVY`).
        """
        budget = _Budget(limits.layout_bytes)
        self._facts = fonts
        items = self._walk(page.raw, budget)
        textpage = page.get_textpage()
        try:
            objects = PageObjects(
                chars=self._chars(textpage.raw, items, ctm, limits, budget)
            )
        finally:
            textpage.close()
        for item in items:
            if item.kind == raw.FPDF_PAGEOBJ_PATH:
                objects.paths.extend(self._shapes(item, ctm, budget))
            elif item.kind == raw.FPDF_PAGEOBJ_IMAGE:
                objects.images.append(self._image(item, ctm))
        return objects

    def image_digests(self, page: pdfium.PdfPage) -> list[str]:
        """A digest of each image's data, in the order `read` lists the images.

        Two images with the same data have the same digest, wherever drawn.
        """
        budget = _Budget(1 << 62)
        digests = []
        for item in self._walk(page.raw, budget):
            if item.kind != raw.FPDF_PAGEOBJ_IMAGE:
                continue
            size = raw.FPDFImageObj_GetImageDataRaw(item.handle, None, 0)
            data = ctypes.create_string_buffer(max(size, 1))
            raw.FPDFImageObj_GetImageDataRaw(item.handle, data, size)
            digests.append(hashlib.sha256(data.raw[:size]).hexdigest())
        return digests

    def _object_matrix(self, handle: Any) -> Matrix:
        m = self._matrix
        if not raw.FPDFPageObj_GetMatrix(handle, m):
            return _IDENTITY
        return (m.a, m.b, m.c, m.d, m.e, m.f)

    def _walk(self, page: Any, budget: _Budget) -> list[_Item]:
        """The page's objects in the order it draws them, forms opened.

        What each will keep is charged from counts pdfium has already: a page
        or form of a million objects is refused after one count, a path of a
        million segments after another, before any is visited.

        Raises:
            PageRefusedError: The objects would pass the budget, or forms
                nest deeper than `_MAX_DEPTH`.
        """
        found: list[_Item] = []
        count = max(raw.FPDFPage_CountObjects(page), 0)
        budget.charge(count * _LEAST_BYTES)
        # The forms being walked: each one's handle, count, next object,
        # matrix to the PDF's coordinates and depth. The page has no handle.
        stack: list[tuple[Any, int, int, Matrix, int]] = [
            (None, count, 0, _IDENTITY, 0)
        ]
        while stack:
            form, count, index, to_pdf, depth = stack.pop()
            while index < count:
                handle = (
                    raw.FPDFPage_GetObject(page, index)
                    if form is None
                    else raw.FPDFFormObj_GetObject(form, index)
                )
                index += 1
                if not handle:
                    budget.charge(-_LEAST_BYTES)
                    continue
                kind = raw.FPDFPageObj_GetType(handle)
                matrix = multiply(self._object_matrix(handle), to_pdf)
                if kind == raw.FPDF_PAGEOBJ_PATH:
                    segments = max(raw.FPDFPath_CountSegments(handle), 0)
                    budget.charge(SHAPE_BYTES + segments * POINT_BYTES - _LEAST_BYTES)
                elif kind == raw.FPDF_PAGEOBJ_IMAGE:
                    budget.charge(FIGURE_BYTES - _LEAST_BYTES)
                elif kind == raw.FPDF_PAGEOBJ_FORM:
                    if depth >= _MAX_DEPTH:
                        raise PageRefusedError(Refusal.HEAVY)
                    inner = max(raw.FPDFFormObj_CountObjects(handle), 0)
                    budget.charge(FIGURE_BYTES - _LEAST_BYTES + inner * _LEAST_BYTES)
                    stack.append((form, count, index, to_pdf, depth))
                    form, count, index, to_pdf = handle, inner, 0, matrix
                    depth += 1
                    continue
                else:
                    # Text is charged by its characters; shadings keep nothing.
                    budget.charge(-_LEAST_BYTES)
                found.append(_Item(handle, kind, matrix))
        return found

    def _font(self, text_object: Any) -> _Font:
        """The font of a text object, as its characters' boxes need it.

        Fonts are kept by pdfium's handle, which is one font's for the whole
        document, so `fonts` of the first page a font is met on stand.
        """
        handle = raw.FPDFTextObj_GetFont(text_object)
        key = _address(handle)
        font = self._fonts.get(key)
        if font is not None:
            return font
        name = ""
        ascent = descent = 0.0
        if handle:
            length = raw.FPDFFont_GetBaseFontName(handle, self._name, _NAME_BYTES)
            if 0 < length <= _NAME_BYTES:
                name = self._name.raw[: length - 1].decode("latin-1")
            if raw.FPDFFont_GetAscent(handle, 1.0, self._fx):
                ascent = self._fx.value
            if raw.FPDFFont_GetDescent(handle, 1.0, self._fx):
                descent = self._fx.value
        facts = self._facts.get(name)
        if facts is None:
            # pdfminer reads the standard fonts' descent from their Adobe
            # metrics, the rest from the font's descriptor.
            metrics = FONT_METRICS.get(name)
            mined = (
                float(cast(float, metrics[0]["Descent"])) / 1000 if metrics else descent
            )
            facts = FontFacts(name, -abs(mined), {})
        font = _Font(
            handle, facts.fontname, facts.descent, ascent - descent, facts.widths
        )
        self._fonts[key] = font
        return font

    def _mark(self, handle: Any) -> tuple[int | None, str | None]:
        """A page object's marked-content ID and innermost tag, if any."""
        mcid = raw.FPDFPageObj_GetMarkedContentID(handle)
        marks = raw.FPDFPageObj_CountMarks(handle)
        tag = None
        if marks > 0:
            mark = raw.FPDFPageObj_GetMark(handle, marks - 1)
            if mark and raw.FPDFPageObjMark_GetName(
                mark, self._wide, ctypes.sizeof(self._wide), self._length
            ):
                size = min(self._length.value, ctypes.sizeof(self._wide))
                tag = bytes(self._wide)[:size].decode("utf-16-le").rstrip("\x00")
        return (mcid if mcid >= 0 else None), tag

    def _color(self, ok: int) -> Color | None:
        if not ok:
            return None
        return (self._r.value / 255, self._g.value / 255, self._b.value / 255)

    def _chars(
        self,
        textpage: Any,
        items: list[_Item],
        ctm: Matrix,
        limits: Limits,
        budget: _Budget,
    ) -> list[CharRecord]:
        """The page's characters, in the order the page draws them.

        Raises:
            PageRefusedError: There are more than `limits.chars`, or they'd
                pass the budget.
        """
        total = raw.FPDFText_CountChars(textpage)
        generated = raw.FPDFText_IsGenerated
        drawn = []
        for k in range(max(total, 0)):
            if generated(textpage, k) == 0:
                drawn.append(k)
                if len(drawn) > limits.chars:
                    raise PageRefusedError(Refusal.CROWDED)
        budget.charge(len(drawn) * CHAR_BYTES)
        order = {
            _address(item.handle): n
            for n, item in enumerate(items)
            if item.kind == raw.FPDF_PAGEOBJ_TEXT
        }
        rect, m, dx, dy = self._rect, self._matrix, self._dx, self._dy
        found: list[_Glyph] = []
        objects: dict[int, tuple[_Font, int | None, str | None]] = {}
        last: tuple[int, float, float, float, float] | None = None
        # How far each text object's next character is from where pdfium
        # set it, across, where pdfium rounds its font's widths.
        drift: dict[int, float] = {}
        for k in drawn:
            code = raw.FPDFText_GetUnicode(textpage, k)
            text = chr(code) if 0 <= code < 0x110000 else "�"
            if raw.FPDFText_IsHyphen(textpage, k):
                # pdfium marks a hyphen ending a line with a code of its own.
                text = "-"
            elif raw.FPDFText_HasUnicodeMapError(textpage, k):
                # A glyph its font maps to no text: pdfium gives its code,
                # and pdfminer names it by it.
                text = f"(cid:{code})"
            handle = raw.FPDFText_GetTextObject(textpage, k)
            key = _address(handle)
            raw.FPDFText_GetLooseCharBox(textpage, k, rect)
            box = (key, rect.left, rect.bottom, rect.right, rect.top)
            if box == last and found:
                # A ligature's next letter: pdfium gives each letter the
                # glyph's box, from which the glyph's advance is found.
                found[-1] = self._ligature(found[-1], text)
                continue
            last = box
            known = objects.get(key)
            if known is None:
                known = (self._font(handle), *self._mark(handle))
                objects[key] = known
            font, mcid, tag = known
            raw.FPDFText_GetMatrix(textpage, k, m)
            raw.FPDFText_GetCharOrigin(textpage, k, dx, dy)
            size = raw.FPDFText_GetFontSize(textpage, k)
            advance = self._advance(font, code, size) if len(text) == 1 else None
            # pdfium set the characters before this one in its text object a
            # little short where it rounds the font's widths
            # (`FontFacts.widths`).
            shift = drift.get(key, 0.0)
            ox, oy = dx.value + shift * m.a, dy.value + shift * m.b
            exact = font.widths.get(text)
            if exact is not None and advance is not None:
                drift[key] = shift + exact * size - advance
                advance = exact * size
            glyph = _Glyph(
                key=key,
                order=order.get(key, len(order)),
                text=text,
                font=font,
                size=size,
                advance=0.0,
                matrix=(m.a, m.b, m.c, m.d, ox, oy),
                loose=box[1:],
                stroke=self._text_color(raw.FPDFText_GetStrokeColor, textpage, k),
                fill=self._text_color(raw.FPDFText_GetFillColor, textpage, k),
                mcid=mcid,
                tag=tag,
            )
            found.append(
                glyph._replace(
                    advance=self._loose_advance(glyph) if advance is None else advance
                )
            )
        found += self._restored(items, found)
        if len(found) > limits.chars:
            raise PageRefusedError(Refusal.CROWDED)
        budget.charge((len(found) - len(drawn)) * CHAR_BYTES)
        # Stable: a text object's characters keep their order.
        found.sort(key=lambda glyph: glyph.order)
        return [_char(glyph, ctm) for glyph in found]

    def _restored(self, items: list[_Item], found: list[_Glyph]) -> list[_Glyph]:
        """The characters of text objects pdfium's text page leaves out.

        pdfium's text page drops a text object that repeats one of the five
        before it a hair away (as some programs fake bold, and Tonepad prints
        its board art's labels), and one whose glyphs draw nothing (a space
        set on its own). pdfminer reads both, and Star Ground's readers use
        them: a repeat marks the text it repeats as overprinted
        (`document._without_overprint`), a space parts two words. A repeat's
        characters are those of the object it repeats, moved; an object
        drawing nothing is read as one space.
        """
        by_object: dict[int, list[_Glyph]] = {}
        for glyph in found:
            by_object.setdefault(glyph.key, []).append(glyph)
        restored: list[_Glyph] = []
        earlier: list[tuple[_Item, float, list[_Glyph]]] = []
        bounds = (
            ctypes.c_float(),
            ctypes.c_float(),
            ctypes.c_float(),
            ctypes.c_float(),
        )
        for order, item in enumerate(items):
            if item.kind != raw.FPDF_PAGEOBJ_TEXT:
                continue
            raw.FPDFTextObj_GetFontSize(item.handle, self._fx)
            size = float(self._fx.value)
            glyphs = by_object.get(_address(item.handle))
            if glyphs is None:
                left, bottom, right, top = bounds
                raw.FPDFPageObj_GetBounds(item.handle, left, bottom, right, top)
                if right.value - left.value < _EMPTY:
                    glyphs = [self._space(item, size, order)] if size else None
                else:
                    glyphs = self._repeated(item, size, earlier, order)
                restored += glyphs or []
            earlier = [*earlier[-(_REPEATS - 1) :], (item, size, glyphs or [])]
        return restored

    def _repeated(
        self,
        item: _Item,
        size: float,
        earlier: list[tuple[_Item, float, list[_Glyph]]],
        order: int,
    ) -> list[_Glyph] | None:
        """A text object's characters as those of the one it repeats, if any.

        It repeats the nearest of the text objects before it in the same
        font, size and direction (pdfium's `IsSameAsPreTextObject` compares
        their characters too, which it doesn't expose).
        """
        font = raw.FPDFTextObj_GetFont(item.handle)
        a, b, c, d, e, f = item.matrix
        # pdfium's repeats are less than a character apart: an em, at most.
        reach = size * abs(a * d - b * c) ** 0.5
        best: tuple[float, _Item, list[_Glyph]] | None = None
        for other, other_size, glyphs in earlier:
            oa, ob, oc, od, oe, of = other.matrix
            if (
                not glyphs
                or other_size != size
                or _address(raw.FPDFTextObj_GetFont(other.handle)) != _address(font)
                or max(abs(a - oa), abs(b - ob), abs(c - oc), abs(d - od)) > 1e-6
            ):
                continue
            distance = abs(e - oe) + abs(f - of)
            if distance <= reach and (best is None or distance < best[0]):
                best = (distance, other, glyphs)
        if best is None:
            return None
        _, other, glyphs = best
        dx, dy = e - other.matrix[4], f - other.matrix[5]
        key = _address(item.handle)
        return [
            g._replace(
                key=key,
                order=order,
                matrix=(*g.matrix[:4], g.matrix[4] + dx, g.matrix[5] + dy),
            )
            for g in glyphs
        ]

    def _space(self, item: _Item, size: float, order: int) -> _Glyph:
        """The blank a text object whose glyphs draw nothing sets.

        pdfium doesn't say which character it is. It's the first of
        `_BLANKS` the font has a character for: pdfium measures a character
        a font hasn't at the font's default width, which a character of
        its own (almost always) differs from.
        """
        font = self._font(item.handle)
        mcid, tag = self._mark(item.handle)
        r, g, b, a = self._r, self._g, self._b, self._a
        fill = self._color(raw.FPDFPageObj_GetFillColor(item.handle, r, g, b, a))
        stroke = self._color(raw.FPDFPageObj_GetStrokeColor(item.handle, r, g, b, a))
        absent = self._advance(font, _ABSENT, 1.0)
        text = next(
            (c for c in _BLANKS if self._advance(font, ord(c), 1.0) != absent),
            " ",
        )
        width = font.widths.get(text)
        return _Glyph(
            key=_address(item.handle),
            order=order,
            text=text,
            font=font,
            size=size,
            advance=(
                width * size
                if width is not None
                else self._advance(font, ord(text), size) or 0.0
            ),
            matrix=item.matrix,
            loose=(0.0, 0.0, 0.0, 0.0),
            stroke=stroke or (0.0,),
            fill=fill or (0.0,),
            mcid=mcid,
            tag=tag,
        )

    def _text_color(self, get: Any, textpage: Any, k: int) -> Color:
        r, g, b, a = self._r, self._g, self._b, self._a
        if get(textpage, k, r, g, b, a):
            return (r.value / 255, g.value / 255, b.value / 255)
        return (0.0,)

    def _advance(self, font: _Font, code: int, size: float) -> float | None:
        """A character's advance across, before horizontal scaling.

        pdfium measures a character by its Unicode, from the same widths
        pdfminer reads (the font's `/Widths`, else its program's).

        Returns:
            The advance, or None when the font has no character for it.
        """
        if raw.FPDFFont_GetGlyphWidth(font.handle, code, size, self._fx):
            return float(self._fx.value)
        return None

    def _ligature(self, glyph: _Glyph, text: str) -> _Glyph:
        """A glyph with a ligature's next letter.

        pdfium spells a ligature its font maps to one character ('\ufb01')
        with letters ('fi'), as Unicode decomposes it; pdfminer reads the
        one character, and its width, where the font has one. Otherwise the
        glyph's advance is found from its loose box.
        """
        letters = glyph.text + text
        ligature = _LIGATURES.get(letters)
        if ligature is not None:
            absent = self._advance(glyph.font, _ABSENT, glyph.size)
            width = self._advance(glyph.font, ord(ligature), glyph.size)
            if width is not None and width != absent:
                exact = glyph.font.widths.get(ligature)
                advance = exact * glyph.size if exact is not None else width
                return glyph._replace(text=ligature, advance=advance)
        return glyph._replace(text=letters, advance=self._loose_advance(glyph))

    @staticmethod
    def _loose_advance(glyph: _Glyph) -> float:
        """A glyph's advance found from pdfium's loose box.

        The character's matrix's first row carries the advance across the
        box, its second the font's height (pdfium's ascent to descent).
        """
        left, bottom, right, top = glyph.loose
        a, b, c, d = glyph.matrix[:4]
        height = glyph.font.height * glyph.size
        if abs(a) >= abs(b):
            advance = ((right - left) - abs(c) * height) / abs(a) if a else 0.0
        else:
            advance = ((top - bottom) - abs(d) * height) / abs(b)
        return max(advance, 0.0)

    def _segments(self, handle: Any) -> list[tuple[str, list[Point]]]:
        """A path's segments as pdfminer gathers them.

        Each is an operator ('m', 'l', 'c' or 'h') and its points, in the
        path's own coordinates.
        """
        ops: list[tuple[str, list[Point]]] = []
        curve: list[Point] = []
        fx, fy = self._fx, self._fy
        for i in range(max(raw.FPDFPath_CountSegments(handle), 0)):
            segment = raw.FPDFPath_GetPathSegment(handle, i)
            if not segment:
                continue
            kind = raw.FPDFPathSegment_GetType(segment)
            raw.FPDFPathSegment_GetPoint(segment, fx, fy)
            point = (fx.value, fy.value)
            if kind == raw.FPDF_SEGMENT_BEZIERTO:
                curve.append(point)
                if len(curve) < 3:
                    continue
                ops.append(("c", curve))
                curve = []
            elif kind == raw.FPDF_SEGMENT_MOVETO:
                ops.append(("m", [point]))
            else:
                ops.append(("l", [point]))
            if raw.FPDFPathSegment_GetClose(segment):
                ops.append(("h", []))
        return ops

    def _style(
        self, handle: Any
    ) -> tuple[
        float, bool, bool, bool, Color | None, Color | None, tuple[list[float], float]
    ]:
        """A path's width, how it's painted, its colours and its dash."""
        f = self._fx
        width = f.value if raw.FPDFPageObj_GetStrokeWidth(handle, f) else 0.0
        raw.FPDFPath_GetDrawMode(handle, self._fill, self._stroke)
        mode = self._fill.value
        r, g, b, a = self._r, self._g, self._b, self._a
        stroking = self._color(raw.FPDFPageObj_GetStrokeColor(handle, r, g, b, a))
        filling = self._color(raw.FPDFPageObj_GetFillColor(handle, r, g, b, a))
        dashes = max(raw.FPDFPageObj_GetDashCount(handle), 0)
        array: list[float] = []
        if dashes:
            values = (ctypes.c_float * dashes)()
            if raw.FPDFPageObj_GetDashArray(handle, values, dashes):
                array = list(values)
        phase = f.value if raw.FPDFPageObj_GetDashPhase(handle, f) else 0.0
        return (
            width,
            bool(self._stroke.value),
            mode != raw.FPDF_FILLMODE_NONE,
            mode == raw.FPDF_FILLMODE_ALTERNATE,
            stroking,
            filling,
            (array, phase),
        )

    def _shapes(self, item: _Item, ctm: Matrix, budget: _Budget) -> list[PathRecord]:
        """A painted path's shapes, as pdfminer's `paint_path` makes them."""
        ops = self._segments(item.handle)
        shape = "".join(op for op, _ in ops)
        if shape[:1] != "m":
            return []
        # A shape for each move followed by something to draw; `_walk`
        # charged the first.
        starts = [i for i, (op, _) in enumerate(ops) if op == "m"]
        subpaths = (
            [ops]
            if len(starts) == 1
            else [
                ops[s:e]
                for s, e in zip(starts, [*starts[1:], len(ops)], strict=True)
                if e - s > 1
            ]
        )
        budget.charge((len(subpaths) - 1) * SHAPE_BYTES)
        style = self._style(item.handle)
        mcid, tag = self._mark(item.handle)
        matrix = multiply(item.matrix, ctm)
        return [
            record
            for sub in subpaths
            if (record := _shape(sub, matrix, style, mcid, tag)) is not None
        ]

    def _image(self, item: _Item, ctm: Matrix) -> ImageRecord:
        x0, y0, x1, y1 = _apply_rect(multiply(item.matrix, ctm), 0.0, 0.0, 1.0, 1.0)
        width = height = 0
        if raw.FPDFImageObj_GetImagePixelSize(item.handle, self._ux, self._uy):
            width, height = self._ux.value, self._uy.value
        mcid, tag = self._mark(item.handle)
        return ImageRecord(x0, y0, x1, y1, (width, height), mcid, tag)


def _shape(
    ops: list[tuple[str, list[Point]]],
    matrix: Matrix,
    style: tuple[
        float, bool, bool, bool, Color | None, Color | None, tuple[list[float], float]
    ],
    mcid: int | None,
    tag: str | None,
) -> PathRecord | None:
    """One shape as pdfminer paints it: a line, a rectangle or a curve.

    Args:
        ops: The shape's segments, starting with its move.
        matrix: From the path's coordinates to the page's.
        style: The path's width, painting, colours and dash (`_style`).
        mcid: Its marked-content ID.
        tag: Its innermost tag.
    """
    start = ops[0][1][-1]
    pts = [_apply(matrix, *(points[-1] if op != "h" else start)) for op, points in ops]
    path: list[PathSegment] = [
        (op, *(_apply(matrix, *p) for p in points)) for op, points in ops
    ]
    shape = "".join(op for op, _ in ops)
    # A redundant 'l' back to the start of a path closed with 'h'.
    if len(shape) > 3 and shape[-2:] == "lh" and pts[-2] == pts[0]:
        shape = shape[:-2] + "h"
        pts.pop()
    kind = "curve"
    if shape in {"mlh", "ml"}:
        kind = "line"
        pts = pts[:2]
    elif shape in {"mlllh", "mllll"}:
        (x0, y0), (x1, y1), (x2, y2), (x3, y3), _ = pts
        square = (x0 == x1 and y1 == y2 and x2 == x3 and y3 == y0) or (
            y0 == y1 and x1 == x2 and y2 == y3 and x3 == x0
        )
        if pts[0] == pts[4] and square:
            kind = "rect"
            # pdfminer's rectangle runs from the first point to the third.
            left, bottom, right, top = (*pts[0], *pts[2])
            pts = [(left, bottom), (right, bottom), (right, top), (left, top)]
    xs = [x for x, _ in pts]
    ys = [y for _, y in pts]
    box = (min(xs), min(ys), max(xs), max(ys))
    width, stroke, fill, evenodd, stroking, filling, dash = style
    return PathRecord(
        kind,
        *box,
        pts=pts,
        path=path,
        linewidth=width,
        stroke=stroke,
        fill=fill,
        evenodd=evenodd,
        stroking_color=stroking,
        non_stroking_color=filling,
        dash=dash,
        mcid=mcid,
        tag=tag,
    )
