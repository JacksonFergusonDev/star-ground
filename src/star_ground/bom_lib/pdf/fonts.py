"""The fonts a page draws with, measured as pdfminer measures them.

pdfplumber's characters carry pdfminer's font name and a box from the font's
descent, both read from the font's dictionary. pdfium reads a font's program
instead, and names it by its `/BaseFont`: a font whose descriptor's
`/FontName` has the subset prefix ('MQUTUQ+TradeGothicLT') and whose
`/BaseFont` hasn't, or a standard font pdfium substitutes a face for, would
otherwise come out with another name and box. `page_fonts` reads each font's
dictionary, as pdfminer does but without loading its program, so pdfium's
characters can be measured the same way (`pdfium_objects.FontFacts`).
"""

import re
from collections.abc import Iterator
from typing import Any

from pdfminer.casting import safe_rect_list
from pdfminer.fontmetrics import FONT_METRICS
from pdfminer.pdffont import PDFFont, PDFUnicodeNotDefined
from pdfminer.pdfinterp import PDFResourceManager
from pdfminer.pdfpage import PDFPage
from pdfminer.pdftypes import PDFStream, dict_value, list_value, num_value, resolve1
from pdfminer.psparser import PSLiteral, literal_name
from pdfminer.utils import apply_matrix_norm

from star_ground.bom_lib.pdf.pdfium_objects import FontFacts

# Forms within forms whose fonts are read, at most this deep, and at most
# this many fonts: a page past them is refused before pdfium reads it
# (`content.content_bytes`), or holds fonts no build document has.
_MAX_DEPTH = 16
_MAX_FONTS = 2_000
# A subset font's prefix: six capitals and a plus ('MQUTUQ+').
_SUBSET = re.compile(r"[A-Z]{6}\+")


def _name(value: Any) -> str:
    """A font name as pdfminer gives one."""
    value = resolve1(value)
    if isinstance(value, PSLiteral):
        return str(literal_name(value))
    if isinstance(value, bytes):
        return value.decode("latin-1")
    return str(value)


def _descent(descriptor: Any) -> float:
    """Pdfminer's descent from a font descriptor, per unit of size."""
    descent = float(num_value(descriptor.get("Descent", 0)))
    return -abs(descent) / 1000


def _facts(spec: dict[str, Any]) -> FontFacts:
    """A font's name and descent as pdfminer's `PDFFont` reads them."""
    subtype = _name(spec["Subtype"]) if "Subtype" in spec else "Type1"
    if subtype == "Type0":
        fonts = list_value(spec.get("DescendantFonts", []))
        spec = dict_value(fonts[0]) if fonts else {}
        descriptor = dict_value(spec.get("FontDescriptor", {}))
        return FontFacts(
            _name(descriptor.get("FontName", "unknown")), _descent(descriptor), {}
        )
    if subtype == "Type3":
        if "FontDescriptor" in spec:
            descriptor = dict_value(spec["FontDescriptor"])
        else:
            descriptor = {"FontBBox": spec.get("FontBBox")}
        bbox = safe_rect_list(resolve1(descriptor.get("FontBBox"))) or (0, 0, 0, 0)
        values = [num_value(v) for v in list_value(spec.get("FontMatrix", []))]
        a, b, c, d, e, f = (values + [0.001, 0, 0, 0.001, 0, 0][len(values) :])[:6]
        _, vscale = apply_matrix_norm((a, b, c, d, e, f), (1, 1))
        return FontFacts(
            _name(descriptor.get("FontName", "unknown")),
            float(bbox[1]) * vscale,
            {},
        )
    basefont = _name(spec.get("BaseFont", "unknown"))
    if basefont in FONT_METRICS:
        descriptor = FONT_METRICS[basefont][0]
    else:
        descriptor = dict_value(spec.get("FontDescriptor", {}))
    return FontFacts(
        _name(descriptor.get("FontName", "unknown")), _descent(descriptor), {}
    )


def _fractional(values: Any) -> bool:
    """Whether a widths array (`/Widths`, or `/W`'s lists) holds a fraction."""
    for value in list_value(values):
        value = resolve1(value)
        if isinstance(value, list):
            if _fractional(value):
                return True
        elif isinstance(value, float) and not value.is_integer():
            return True
    return False


def _widths(spec: dict[str, Any], font: PDFFont) -> dict[str, float]:
    """Each character's advance per unit of size, by its text.

    Read for a font whose widths hold fractions.

    pdfium keeps a font's widths in whole thousandths of an em, pdfminer as
    written: a font of widths like 277.83203 (as LibreOffice writes them)
    sets each character a little short, and a line drifts left as it goes.
    The widths are pdfminer's, so pdfium's characters can be set where
    pdfminer sets them. A text two codes share has the lower code's width.
    """
    if _name(spec.get("Subtype", "")) == "Type0":
        fonts = list_value(spec.get("DescendantFonts", []))
        widths = dict_value(fonts[0]).get("W") if fonts else None
        codes: Iterator[Any] = iter(font.widths)
    else:
        widths = spec.get("Widths")
        codes = iter(range(256))
    if widths is None or not _fractional(widths):
        return {}
    found: dict[str, float] = {}
    for code in sorted(code for code in codes if isinstance(code, int)):
        try:
            text = font.to_unichr(code)
        except PDFUnicodeNotDefined:
            continue
        found.setdefault(text, float(font.char_width(code)))
    return found


def _needs_widths(spec: dict[str, Any]) -> bool:
    """Whether a font's widths hold fractions pdfium rounds (`_widths`)."""
    if _name(spec.get("Subtype", "")) == "Type0":
        fonts = list_value(spec.get("DescendantFonts", []))
        return bool(fonts) and _fractional(dict_value(fonts[0]).get("W", []))
    return _fractional(spec.get("Widths", []))


def _resources(resources: Any, depth: int, seen: set[int]) -> Iterator[Any]:
    """A resource dictionary, then those of the forms it holds, each once."""
    resources = resolve1(resources)
    if not isinstance(resources, dict) or id(resources) in seen:
        return
    seen.add(id(resources))
    yield resources
    if depth >= _MAX_DEPTH:
        return
    for form in dict_value(resources.get("XObject", {})).values():
        form = resolve1(form)
        if isinstance(form, PDFStream) and form.get("Resources") is not None:
            yield from _resources(form.get("Resources"), depth + 1, seen)


def page_fonts(page: PDFPage, manager: PDFResourceManager) -> dict[str, FontFacts]:
    """The page's fonts, and its forms', by the name pdfium gives each.

    pdfium names a font by its `/BaseFont`, sometimes without a subset's
    prefix ('ABCDEF+'), so each is kept under both. Of two fonts of one name,
    a simple font's facts are kept over a composite (Type0) font's: Word
    writes both for one typeface, and sets most text in the simple one.
    Otherwise the first's are kept. A font whose dictionary can't be read is
    left to pdfium.

    Args:
        page: The page.
        manager: The document's resources, which keep the fonts whose
            widths are read (`_widths`).
    """
    fonts: dict[str, FontFacts] = {}
    composite: set[str] = set()
    for resources in _resources(page.resources, 0, set()):
        for ref in dict_value(resources.get("Font", {})).values():
            if len(fonts) >= _MAX_FONTS:
                return fonts
            try:
                spec = dict_value(ref)
                name = _name(spec.get("BaseFont", ""))
                is_composite = _name(spec.get("Subtype", "")) == "Type0"
                if name in fonts and (is_composite or name not in composite):
                    continue
                facts = _facts(spec)
                if _needs_widths(spec):
                    font = manager.get_font(getattr(ref, "objid", None), spec)
                    facts = facts._replace(widths=_widths(spec, font))
            except Exception:
                # A damaged font dictionary: pdfium's own measures stand.
                continue
            names = [name, name[7:]] if _SUBSET.match(name) else [name]
            for each in names:
                if each not in fonts or each in composite:
                    fonts[each] = facts
                    if is_composite:
                        composite.add(each)
                    else:
                        composite.discard(each)
    return fonts
