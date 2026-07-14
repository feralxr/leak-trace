"""
leaktrace.pdf_engine
=====================
Three active techniques for PDF (whitespace, zero_width, layout),
adapted from docx_engine's four-technique family to PDF's very
different text model. A PDF page has no "paragraphs and runs" — text is
positioned glyph runs (spans) inside a content stream. To edit text
in-place while preserving visual appearance, the pattern used
throughout this module is:

    1. locate a span containing our target text (via page.get_text("dict"))
    2. redact that span's bounding box (removes the original glyphs)
    3. re-insert new text at the same origin point, in a font/size that
       best-matches the original (PyMuPDF's redaction+reinsert workflow)

WHY SYNONYM SUBSTITUTION IS DISABLED FOR PDF (unlike docx):
    docx's synonym technique only ever touches `run.text` — Word owns
    font rendering, so the replacement word inherits the exact same
    font, kerning, and line-wrap behavior as the original with zero
    extra work. PDF has no equivalent: a page's fonts are frequently
    subsetted/embedded (e.g. "ABCDEF+Calibri" containing only the
    glyphs the original document actually used), so PyMuPDF cannot
    render an arbitrary NEW word into that exact font — it falls back
    to an approximate Base14 substitute (Helvetica/Times/Courier),
    which can visibly mismatch weight, spacing, or letterforms next to
    untouched text. That mismatch is exactly the kind of artifact a
    forensic watermark must not have — if it's detectable by eye, it's
    also the first thing a leaker strips before forwarding a file. The
    implementation is left in place below (unused) for a future version
    that does real font-subsetting-aware glyph embedding, but it is not
    exposed as an active technique here.

    whitespace, zero_width, and layout don't have this problem: they
    never ask PyMuPDF to draw a *different* glyph in a *different*
    font — whitespace and layout re-insert the exact same characters
    (just with a shifted position/spacing), and zero_width only adds
    an invisible marker without touching existing glyphs at all.

Same robustness ranking as docx_engine applies to the active
techniques here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

import fitz  # PyMuPDF

from leaktrace.logging_config import get_logger

logger = get_logger("pdf_engine")

ZWJ = "\u200d"
ZWNJ = "\u200c"

from leaktrace.docx_engine import SYNONYM_TABLE, _pattern_for_pair, _RESERVED_WORDS  # kept for the disabled synonym code path below



@dataclass
class SlotReport:
    technique: str
    slots_available: int
    slots_used: int


def _base14_for(fontname: str) -> str:
    """Map an arbitrary embedded font name to the closest Base14 font
    PyMuPDF can reinsert text with."""
    name = fontname.lower()
    bold = "bold" in name
    italic = "italic" in name or "oblique" in name
    serif = any(k in name for k in ("times", "serif", "georgia", "garamond", "minion"))
    mono = any(k in name for k in ("courier", "mono", "consolas"))

    if mono:
        base = "Courier"
        if bold and italic:
            return "Courier-BoldOblique"
        if bold:
            return "Courier-Bold"
        if italic:
            return "Courier-Oblique"
        return base
    if serif:
        if bold and italic:
            return "Times-BoldItalic"
        if bold:
            return "Times-Bold"
        if italic:
            return "Times-Italic"
        return "Times-Roman"
    if bold and italic:
        return "Helvetica-BoldOblique"
    if bold:
        return "Helvetica-Bold"
    if italic:
        return "Helvetica-Oblique"
    return "Helvetica"


def _iter_spans(doc: fitz.Document):
    """Yield (page_index, page, span_dict) for every text span in the document."""
    for pno in range(len(doc)):
        page = doc[pno]
        raw = page.get_text("dict")
        for block in raw.get("blocks", []):
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    yield pno, page, span


def _redact_and_insert(page: fitz.Page, span: dict, new_text: str) -> None:
    bbox = fitz.Rect(span["bbox"])
    origin = (bbox.x0, span["origin"][1] if "origin" in span else bbox.y1 - 1)
    color = span.get("color", 0)
    # PyMuPDF gives color as an int (sRGB packed); unpack to 0-1 floats.
    r = ((color >> 16) & 255) / 255.0
    g = ((color >> 8) & 255) / 255.0
    b = (color & 255) / 255.0
    fontname = _base14_for(span.get("font", ""))
    fontsize = span.get("size", 10)

    page.add_redact_annot(bbox, fill=None)
    page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE)
    page.insert_text(
        origin,
        new_text,
        fontname=fontname,
        fontsize=fontsize,
        color=(r, g, b),
        render_mode=0,
    )


# ---------------------------------------------------------------------
# 1. SYNONYM SUBSTITUTION — DISABLED for PDF, see module docstring.
#
# Left here (commented, not deleted) as a starting point for a future
# version that does proper font-subsetting-aware glyph insertion
# instead of a Base14 fallback. Do not re-enable by just uncommenting —
# the Base14 substitution-font mismatch problem described above is
# still unsolved in this code.
# ---------------------------------------------------------------------

# def apply_synonym_substitution(doc: fitz.Document, bits: list[int]) -> SlotReport:
#     """See docx_engine.apply_synonym_substitution for why row index must
#     be a fixed, deterministic bit position rather than "count of matches
#     found so far" — the same alignment reasoning applies here."""
#     used = 0
#     available = 0
#
#     for row_index, (form0, form1) in enumerate(SYNONYM_TABLE):
#         if row_index >= len(bits):
#             break
#         pattern = _pattern_for_pair(form0, form1)
#         for pno, page, span in _iter_spans(doc):
#             text = span.get("text", "")
#             m = pattern.search(text)
#             if not m:
#                 continue
#             available += 1
#             bit = bits[row_index]
#             target = form1 if bit else form0
#             original = m.group(0)
#             if original[0].isupper():
#                 target = target[0].upper() + target[1:]
#             new_text = text[:m.start()] + target + text[m.end():]
#             _redact_and_insert(page, span, new_text)
#             used += 1
#             break
#     return SlotReport("synonym", available, used)
#
#
# def extract_synonym_bits(doc: fitz.Document, n_bits: int) -> list[Optional[int]]:
#     haystack = " ".join(page.get_text() for page in doc)
#     bits: list[Optional[int]] = []
#     for row_index, (form0, form1) in enumerate(SYNONYM_TABLE):
#         if row_index >= n_bits:
#             break
#         pattern = _pattern_for_pair(form0, form1)
#         m = pattern.search(haystack)
#         if not m:
#             bits.append(None)
#             continue
#         matched = m.group(0).lower()
#         if matched == form0.lower():
#             bits.append(0)
#         elif matched == form1.lower():
#             bits.append(1)
#         else:
#             bits.append(None)
#     return bits


# ---------------------------------------------------------------------
# 2. WHITESPACE MICRO-VARIANCE
# ---------------------------------------------------------------------

_SENTENCE_END = re.compile(r"([.!?])( +)")


def apply_whitespace_variance(doc: fitz.Document, bits: list[int]) -> SlotReport:
    bit_idx = 0
    used = 0
    available = 0
    for pno, page, span in _iter_spans(doc):
        text = span.get("text", "")
        if not _SENTENCE_END.search(text):
            continue

        # Handle every sentence-end within this span in a single
        # redact+reinsert pass (one regex substitution pass over the
        # whole span, each match consuming the next bit) rather than
        # stopping after the first — a span is often a full line with
        # several sentences in it.
        state = {"available": available, "bit_idx": bit_idx, "used": used}

        def _sub(m):
            state["available"] += 1
            if state["bit_idx"] >= len(bits):
                return m.group(0)
            bit = bits[state["bit_idx"]]
            state["bit_idx"] += 1
            state["used"] += 1
            spacing = " " if bit == 0 else "  "
            return m.group(1) + spacing

        new_text = _SENTENCE_END.sub(_sub, text)
        available, bit_idx, used = state["available"], state["bit_idx"], state["used"]
        if new_text != text:
            _redact_and_insert(page, span, new_text)
    logger.info("apply_whitespace_variance: %d/%d slots used", used, available)
    return SlotReport("whitespace", available, used)


def extract_whitespace_bits(doc: fitz.Document, n_bits: int) -> list[Optional[int]]:
    bits: list[Optional[int]] = []
    for page in doc:
        for m in _SENTENCE_END.finditer(page.get_text()):
            if len(bits) >= n_bits:
                return bits
            bits.append(0 if len(m.group(2)) == 1 else 1)
    return bits


def _all_span_texts(doc: fitz.Document) -> list[str]:
    return [span.get("text", "") for pno, page, span in _iter_spans(doc)]


def _anchored_span_extract(reference_path: str, leaked_path: str, n_bits: int,
                             count_fn, read_fn) -> list[Optional[int]]:
    """
    PDF analogue of docx_engine._anchored_positional_extract. PDF spans
    are already the atomic embedding unit here (no paragraph/run
    nesting to worry about, unlike docx), so a single-level alignment
    across every span in the document — flattened across all pages —
    is enough. See leaktrace.align for why this anchoring matters: a
    naive re-scan of the leaked file desyncs every bit positioned after
    an edit, not just the bits in the edited span/line itself.
    """
    from leaktrace.align import align_paragraphs

    ref_doc = fitz.open(reference_path)
    leaked_doc = fitz.open(leaked_path)
    try:
        ref_texts = _all_span_texts(ref_doc)
        leaked_texts = _all_span_texts(leaked_doc)
        logger.debug("_anchored_span_extract: %d reference spans vs %d leaked spans (reference=%s, leaked=%s)",
                     len(ref_texts), len(leaked_texts), reference_path, leaked_path)
        mapping = align_paragraphs(ref_texts, leaked_texts)

        bits: list[Optional[int]] = []
        for ref_i, ref_text in enumerate(ref_texts):
            n_sites = count_fn(ref_text)
            if n_sites == 0:
                continue
            if ref_i in mapping:
                values = read_fn(leaked_texts[mapping[ref_i]])
                logger.debug("_anchored_span_extract: span %d -> leaked span %d, %d sites, read %d values",
                             ref_i, mapping[ref_i], n_sites, len(values))
            else:
                values = []
                logger.debug("_anchored_span_extract: span %d NOT FOUND in leaked copy -> %d erasures", ref_i, n_sites)
            for k in range(n_sites):
                if len(bits) >= n_bits:
                    return bits
                bits.append(values[k] if k < len(values) else None)
        logger.info("_anchored_span_extract: collected %d/%d bits (%d erasures)",
                    len(bits), n_bits, bits.count(None))
        return bits
    finally:
        ref_doc.close()
        leaked_doc.close()


def extract_whitespace_bits_anchored(reference_path: str, leaked_path: str, n_bits: int) -> list[Optional[int]]:
    return _anchored_span_extract(
        reference_path, leaked_path, n_bits,
        count_fn=lambda text: len(_SENTENCE_END.findall(text)),
        read_fn=lambda text: [(0 if len(m.group(2)) == 1 else 1) for m in _SENTENCE_END.finditer(text)],
    )


# ---------------------------------------------------------------------
# 3. ZERO-WIDTH UNICODE INJECTION
# ---------------------------------------------------------------------

_LONG_WORD = re.compile(r"\b[a-zA-Z]{6,}\b")

# Base14 fonts (Helvetica/Times/Courier) have no glyph for ZWJ/ZWNJ, and
# PyMuPDF silently substitutes a *visible* placeholder glyph when asked
# to draw one with such a font (confirmed by testing) — a correctness
# bug that would leak a visible dot into the document, defeating the
# whole point. DejaVu Sans has real ZWJ/ZWNJ mappings, and combined with
# PDF invisible text (render_mode=3) the marker never paints regardless,
# while still round-tripping correctly through text extraction.
_ZW_FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
_ZW_FONT_ALIAS = "leaktrace-dejavu-zw"


def apply_zero_width(doc: fitz.Document, bits: list[int]) -> SlotReport:
    bit_idx = 0
    used = 0
    available = 0
    for pno, page, span in _iter_spans(doc):
        text = span.get("text", "")
        bbox = fitz.Rect(span["bbox"])
        y = span["origin"][1] if "origin" in span else bbox.y1 - 1
        fontsize = span.get("size", 10)
        # Unlike the single-match-per-span approach used elsewhere in this
        # module, we deliberately embed at EVERY qualifying long-word site
        # within a span, not just the first — a span is frequently an
        # entire line of text, and capping at one marker per line wastes
        # most of a line's capacity. Positions don't overlap or interfere
        # with each other since each marker is its own independent
        # invisible text object.
        for m in _LONG_WORD.finditer(text):
            word = m.group(0)
            if word.lower() in _RESERVED_WORDS:
                continue
            available += 1
            if bit_idx >= len(bits):
                continue
            bit = bits[bit_idx]
            marker = ZWJ if bit else ZWNJ
            frac = (m.start() + len(word) / 2) / max(len(text), 1)
            x = bbox.x0 + frac * (bbox.x1 - bbox.x0)
            page.insert_text(
                (x, y), marker,
                fontname=_ZW_FONT_ALIAS, fontfile=_ZW_FONT_PATH,
                fontsize=fontsize,
                render_mode=3,  # invisible: written to content stream, never painted
            )
            bit_idx += 1
            used += 1
    logger.info("apply_zero_width: %d/%d slots used", used, available)
    return SlotReport("zero_width", available, used)


def extract_zero_width_bits(doc: fitz.Document, n_bits: int) -> list[Optional[int]]:
    bits: list[Optional[int]] = []
    for page in doc:
        text = page.get_text()
        for ch in text:
            if len(bits) >= n_bits:
                return bits
            if ch == ZWJ:
                bits.append(1)
            elif ch == ZWNJ:
                bits.append(0)
    return bits


def _count_zero_width_sites(clean_text: str) -> int:
    count = 0
    for m in _LONG_WORD.finditer(clean_text):
        if m.group(0).lower() not in _RESERVED_WORDS:
            count += 1
    return count


def _read_zero_width_values(leaked_text: str) -> list[int]:
    values = []
    for ch in leaked_text:
        if ch == ZWJ:
            values.append(1)
        elif ch == ZWNJ:
            values.append(0)
    return values


def extract_zero_width_bits_anchored(reference_path: str, leaked_path: str, n_bits: int) -> list[Optional[int]]:
    """
    zero_width can't reuse the generic _anchored_span_extract path: its
    markers are invisible (render_mode=3) text objects, and PyMuPDF's
    structured extraction modes (dict/rawdict/words) unconditionally
    drop invisible text — confirmed by testing; only the plain
    page.get_text('text', ...) path returns it at all. So we align
    spans using dict-mode text (visible content, unaffected by our
    markers, safe to align on) but READ marker values by clipping plain
    text extraction to each matched leaked span's bounding box, which
    does surface invisible text within that region.
    """
    from leaktrace.align import align_paragraphs

    ref_doc = fitz.open(reference_path)
    leaked_doc = fitz.open(leaked_path)
    try:
        ref_spans = list(_iter_spans(ref_doc))    # [(pno, page, span), ...]
        leaked_spans = list(_iter_spans(leaked_doc))
        ref_texts = [s.get("text", "") for _, _, s in ref_spans]
        leaked_texts = [s.get("text", "") for _, _, s in leaked_spans]
        logger.debug("extract_zero_width_bits_anchored: %d reference spans vs %d leaked spans",
                     len(ref_texts), len(leaked_texts))
        mapping = align_paragraphs(ref_texts, leaked_texts)

        bits: list[Optional[int]] = []
        for ref_i, ref_text in enumerate(ref_texts):
            n_sites = _count_zero_width_sites(ref_text)
            if n_sites == 0:
                continue
            if ref_i in mapping:
                _, leaked_page, leaked_span = leaked_spans[mapping[ref_i]]
                bbox = fitz.Rect(leaked_span["bbox"])
                clipped = leaked_page.get_text("text", clip=bbox)
                values = _read_zero_width_values(clipped)
                logger.debug("extract_zero_width_bits_anchored: span %d -> leaked span %d, clip-read %d/%d markers",
                             ref_i, mapping[ref_i], len(values), n_sites)
            else:
                values = []
                logger.debug("extract_zero_width_bits_anchored: span %d NOT FOUND in leaked copy -> %d erasures",
                             ref_i, n_sites)
            for k in range(n_sites):
                if len(bits) >= n_bits:
                    return bits
                bits.append(values[k] if k < len(values) else None)
        logger.info("extract_zero_width_bits_anchored: collected %d/%d bits (%d erasures)",
                    len(bits), n_bits, bits.count(None))
        return bits
    finally:
        ref_doc.close()
        leaked_doc.close()


# ---------------------------------------------------------------------
# 4. LAYOUT MICRO-VARIANCE
# ---------------------------------------------------------------------
# Shift the re-inserted span's x-origin by a sub-visible amount
# (+/- 0.15pt). This is the direct PDF analogue of the wedding-invite
# trick: a genuinely unique physical/geometric layout per recipient,
# invisible at reading scale but measurable if you have the original
# to diff against. Like docx's layout channel, this is
# reference-assisted at extraction time (see matcher.py) rather than
# independently self-decoding, because there's no robust way to tell
# "this glyph is 0.15pt to the left" without a baseline to compare to.

LAYOUT_SHIFT_BIT1 = 0.15  # points


def apply_layout_variance(doc: fitz.Document, bits: list[int]) -> SlotReport:
    bit_idx = 0
    used = 0
    available = 0
    for pno, page, span in _iter_spans(doc):
        text = span.get("text", "").strip()
        if not text:
            continue
        available += 1
        if bit_idx >= len(bits):
            continue
        bit = bits[bit_idx]
        shift = LAYOUT_SHIFT_BIT1 if bit else 0.0
        bbox = fitz.Rect(span["bbox"])
        origin = (bbox.x0 + shift, span["origin"][1] if "origin" in span else bbox.y1 - 1)
        color = span.get("color", 0)
        r = ((color >> 16) & 255) / 255.0
        g = ((color >> 8) & 255) / 255.0
        b = (color & 255) / 255.0
        fontname = _base14_for(span.get("font", ""))
        fontsize = span.get("size", 10)
        page.add_redact_annot(bbox, fill=None)
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE)
        page.insert_text(origin, span.get("text", ""), fontname=fontname,
                          fontsize=fontsize, color=(r, g, b), render_mode=0)
        bit_idx += 1
        used += 1
    logger.info("apply_layout_variance: %d/%d slots used", used, available)
    return SlotReport("layout", available, used)


# No independent extractor for layout — see matcher.py's reference-based comparison.


# ---------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------

ALL_TECHNIQUES = ("whitespace", "zero_width", "layout")  # synonym intentionally excluded — see module docstring

_APPLIERS = {
    # "synonym": apply_synonym_substitution,   # disabled — see module docstring
    "whitespace": apply_whitespace_variance,
    "zero_width": apply_zero_width,
    "layout": apply_layout_variance,
}

_EXTRACTORS = {
    # "synonym": extract_synonym_bits,         # disabled — see module docstring
    "whitespace": extract_whitespace_bits,
    "zero_width": extract_zero_width_bits,
}


def embed_pdf(input_path: str, output_path: str, bits: list[int], techniques: list[str]) -> dict:
    for t in techniques:
        if t not in ALL_TECHNIQUES:
            raise ValueError(f"Unknown pdf technique '{t}'. Choose from {ALL_TECHNIQUES}")

    logger.info("embed_pdf: input=%s output=%s bits=%d techniques=%s", input_path, output_path, len(bits), techniques)

    # IMPORTANT ordering constraint: whitespace/layout work by redacting
    # a text span's bounding box and reinserting new text — and PDF
    # redaction strips EVERYTHING inside that rectangle, visible or
    # invisible. zero_width only ADDS new invisible text objects without
    # touching existing content. If zero_width ran first, a later
    # redaction-based technique touching the same area would silently
    # wipe its markers out (confirmed by testing). So we always run every
    # redaction-based technique first, and zero_width last, regardless of
    # the order the caller passed in.
    redaction_based = [t for t in ("whitespace", "layout") if t in techniques]
    additive = [t for t in ("zero_width",) if t in techniques]
    ordered_techniques = redaction_based + additive
    if ordered_techniques != techniques:
        logger.debug("embed_pdf: reordered techniques %s -> %s (redaction-safety constraint)", techniques, ordered_techniques)

    doc = fitz.open(input_path)
    reports = []
    for t in ordered_techniques:
        report = _APPLIERS[t](doc, bits)
        reports.append(report)
        if report.slots_used < len(bits):
            logger.warning("embed_pdf: technique '%s' only used %d/%d needed bits (document capacity too small "
                           "for this codec profile)", t, report.slots_used, len(bits))
    doc.save(output_path, garbage=4, deflate=True)
    doc.close()
    fully_embedded = all(r.slots_used >= len(bits) for r in reports)
    logger.info("embed_pdf: saved %s (fully_embedded=%s)", output_path, fully_embedded)
    return {
        "techniques": ordered_techniques,
        "reports": [(r.technique, r.slots_available, r.slots_used) for r in reports],
        "bits_needed": len(bits),
        "fully_embedded": fully_embedded,
    }


_ANCHORED_EXTRACTORS = {
    "whitespace": extract_whitespace_bits_anchored,
    "zero_width": extract_zero_width_bits_anchored,
}


def extract_pdf_channel(input_path: str, n_bits: int, technique: str) -> list[Optional[int]]:
    if technique not in _EXTRACTORS:
        raise ValueError(f"'{technique}' has no independent extractor; use reference-based matching")
    logger.debug("extract_pdf_channel: input=%s n_bits=%d technique=%s (non-anchored)", input_path, n_bits, technique)
    doc = fitz.open(input_path)
    try:
        return _EXTRACTORS[technique](doc, n_bits)
    finally:
        doc.close()


def extract_pdf_channel_anchored(leaked_path: str, reference_path: str, n_bits: int,
                                   technique: str) -> list[Optional[int]]:
    """Preferred extraction path when the original master PDF is
    available — see docx_engine.extract_docx_channel_anchored and
    leaktrace.align for why this matters."""
    if technique not in _ANCHORED_EXTRACTORS:
        logger.debug("extract_pdf_channel_anchored: technique '%s' doesn't support anchoring, falling back to plain", technique)
        return extract_pdf_channel(leaked_path, n_bits, technique)
    logger.debug("extract_pdf_channel_anchored: leaked=%s reference=%s n_bits=%d technique=%s",
                 leaked_path, reference_path, n_bits, technique)
    return _ANCHORED_EXTRACTORS[technique](reference_path, leaked_path, n_bits)
