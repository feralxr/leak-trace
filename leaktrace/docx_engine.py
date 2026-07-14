"""
leaktrace.docx_engine
======================
Four independent, stackable techniques for embedding a recipient
codeword into a .docx file. Each technique claims a number of "slots"
(places where it can encode one bit) and the caller decides, per
generation, which techniques to enable and how many bits it needs
(driven by leaktrace.ecc.RecipientCodec).

Robustness ranking (most -> least likely to survive real-world leaking):

    1. SYNONYM      survives screenshots, OCR, retyping, copy-paste into
                     plain text. Changes actual words, so it's the only
                     technique that survives a *photo of a printed page*.
    2. LAYOUT        (margin / line-break micro-shifts) survives PDF export
                     and printing, dies if text is copy-pasted into a new
                     document or reflowed.
    3. WHITESPACE    (double-space vs single-space, non-breaking vs regular
                     space) survives copy-paste into most editors, dies on
                     screenshot->OCR and on "trim whitespace" cleanups.
    4. ZERO_WIDTH    (zero-width joiner/non-joiner between letters) highest
                     bit density, but trivially destroyed by copy-pasting
                     into plain text / Slack / most sanitizers. Treat as a
                     bonus high-confidence layer, never your only layer.

Because docx is just a zip of XML, we operate on python-docx's document
tree directly, walking paragraph runs.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass
from typing import Optional

import docx
from docx.oxml.ns import qn
from docx.shared import Pt

from leaktrace.logging_config import get_logger

logger = get_logger("docx_engine")

ZWJ = "\u200d"   # zero-width joiner       -> bit 1
ZWNJ = "\u200c"  # zero-width non-joiner   -> bit 0
NBSP = "\u00a0"  # non-breaking space
REGULAR_SPACE = " "


# ---------------------------------------------------------------------
# 1. SYNONYM SUBSTITUTION
# ---------------------------------------------------------------------
# A small, hand-curated table of unique synonym-pair "concepts". Each pair
# is used by exactly ONE embedding site in the whole document (the first
# place it's found), which keeps extraction simple and reliable: for each
# concept we just check "which of the two forms is present" rather than
# having to track occurrence-order/position, which would be fragile
# against any editing of the leaked copy.
#
# IMPORTANT: forms must not overlap with each other (e.g. don't pair
# ("use","utilize") AND separately pair "use" with something else) or a
# substitution from one pair could accidentally satisfy/corrupt another
# pair's match. Keep this table's word-forms mutually exclusive.
SYNONYM_TABLE: list[tuple[str, str]] = [
    ("use", "utilize"),
    ("however", "nevertheless"),
    ("in order to", "so as to"),
    ("purchase", "buy"),
    ("additionally", "furthermore"),
    ("approximately", "roughly"),
    ("commence", "begin"),
    ("terminate", "conclude"),
    ("assist", "help"),
    ("regarding", "concerning"),
    ("demonstrate", "show"),
    ("sufficient", "enough"),
    ("obtain", "acquire"),
    ("frequently", "often"),
    ("attempt", "try"),
    ("significant", "considerable"),
    ("prior to", "before"),
    ("subsequent to", "following"),
    ("in the event that", "if"),
    ("at this time", "currently"),
    ("in addition", "also"),
    ("with respect to", "as for"),
    ("a number of", "several"),
    ("in the majority of cases", "in most cases"),
]


def _pattern_for_pair(form0: str, form1: str) -> re.Pattern:
    return re.compile(
        r"\b(" + re.escape(form0) + r"|" + re.escape(form1) + r")\b",
        re.IGNORECASE,
    )


@dataclass
class SlotReport:
    technique: str
    slots_available: int
    slots_used: int


def _iter_paragraphs(document: docx.Document):
    for p in document.paragraphs:
        yield p
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                for p in cell.paragraphs:
                    yield p


def apply_synonym_substitution(document: docx.Document, bits: list[int]) -> SlotReport:
    """
    Walks SYNONYM_TABLE in order, treating each row index as a FIXED bit
    position (row 0 -> bits[0], row 1 -> bits[1], ...) regardless of
    whether that row's words actually appear in this particular
    document. This determinism is essential: if we instead only
    advanced the bit position on a successful match (skipping absent
    rows), a single missing synonym pair would shift every subsequent
    row's bit assignment out of sync with the extractor — which has no
    way to know which rows were "skipped" during embedding. Rows whose
    words aren't present in the document simply can't carry their bit
    (reflected in `used` < `available` in the returned report); every
    row that IS present gets exactly the bit its table index owns.
    """
    used = 0
    available = 0
    paragraphs = list(_iter_paragraphs(document))

    for row_index, (form0, form1) in enumerate(SYNONYM_TABLE):
        if row_index >= len(bits):
            break
        pattern = _pattern_for_pair(form0, form1)
        for p in paragraphs:
            found = False
            for run in p.runs:
                if not run.text:
                    continue
                m = pattern.search(run.text)
                if not m:
                    continue
                found = True
                available += 1
                bit = bits[row_index]
                target = form1 if bit else form0
                original = m.group(0)
                if original[0].isupper():
                    target = target[0].upper() + target[1:]
                run.text = run.text[:m.start()] + target + run.text[m.end():]
                used += 1
                break
            if found:
                break
    logger.info("apply_synonym_substitution: %d/%d slots used (%d table rows available in this document)", used, available, available)
    return SlotReport("synonym", available, used)


def extract_synonym_bits(document: docx.Document, n_bits: int) -> list[Optional[int]]:
    """
    Mirror of apply_synonym_substitution: row index IS the bit position,
    always — a row whose words are absent yields None at that exact
    position rather than shifting later positions, keeping this in
    lockstep with the embedder regardless of which rows happened to
    match in this document.
    """
    haystack = " ".join(
        run.text for p in _iter_paragraphs(document) for run in p.runs if run.text
    )
    bits: list[Optional[int]] = []
    for row_index, (form0, form1) in enumerate(SYNONYM_TABLE):
        if row_index >= n_bits:
            break
        pattern = _pattern_for_pair(form0, form1)
        m = pattern.search(haystack)
        if not m:
            bits.append(None)
            continue
        matched = m.group(0).lower()
        if matched == form0.lower():
            bits.append(0)
        elif matched == form1.lower():
            bits.append(1)
        else:
            bits.append(None)
    return bits


# ---------------------------------------------------------------------
# 2. WHITESPACE MICRO-VARIANCE
# ---------------------------------------------------------------------
# Encode bits using the space AFTER a sentence-ending period: a single
# regular space = bit 0, two regular spaces = bit 1. This is a
# convention some writers already use inconsistently, so it draws zero
# visual attention, and it's trivial to scan back out.

_SENTENCE_END = re.compile(r"([.!?])( +)")


def apply_whitespace_variance(document: docx.Document, bits: list[int]) -> SlotReport:
    bit_idx = 0
    used = 0
    available = 0
    for p in _iter_paragraphs(document):
        for run in p.runs:
            text = run.text
            if not text or " " not in text:
                continue

            def _sub(m):
                nonlocal bit_idx, used, available
                available += 1
                if bit_idx >= len(bits):
                    return m.group(0)
                bit = bits[bit_idx]
                bit_idx += 1
                used += 1
                spacing = " " if bit == 0 else "  "
                return m.group(1) + spacing

            new_text = _SENTENCE_END.sub(_sub, text)
            if new_text != text:
                run.text = new_text
    logger.info("apply_whitespace_variance: %d/%d slots used", used, available)
    return SlotReport("whitespace", available, used)


def extract_whitespace_bits(document: docx.Document, n_bits: int) -> list[Optional[int]]:
    bits: list[Optional[int]] = []
    for p in _iter_paragraphs(document):
        for run in p.runs:
            for m in _SENTENCE_END.finditer(run.text):
                if len(bits) >= n_bits:
                    return bits
                bits.append(0 if len(m.group(2)) == 1 else 1)
    return bits


def extract_whitespace_bits_anchored(reference_document: docx.Document, leaked_document: docx.Document,
                                       n_bits: int) -> list[Optional[int]]:
    """
    Position-drift-safe version of extract_whitespace_bits. See
    leaktrace.align for why this exists: a naive re-scan of the leaked
    document desyncs every bit after an edit point, not just the bits
    that lived in the edited paragraph. This anchors extraction to the
    ORIGINAL master document (always available via the campaign record)
    using two-level alignment — paragraphs first, then runs within each
    matched paragraph pair — so it mirrors exactly how
    apply_whitespace_variance walked the document at embed time, and
    correctly reports an erasure (None) rather than a wrong value for
    any site whose paragraph/run genuinely isn't in the leaked copy.
    """
    return _anchored_positional_extract(
        reference_document, leaked_document, n_bits,
        count_fn=lambda text: len(_SENTENCE_END.findall(text)),
        read_fn=lambda leaked_text: [
            (0 if len(m.group(2)) == 1 else 1) for m in _SENTENCE_END.finditer(leaked_text)
        ],
    )


def _anchored_positional_extract(reference_document: docx.Document, leaked_document: docx.Document,
                                   n_bits: int, count_fn, read_fn) -> list[Optional[int]]:
    """
    Shared alignment machinery for whitespace/zero_width anchored
    extraction. `count_fn(ref_run_text) -> int` determines how many
    bit-slots a reference run owns (evaluated against the CLEAN
    reference text, which yields the same count an untouched embedded
    run would). `read_fn(leaked_run_text) -> list[int]` reads out the
    actual bit values from a matched leaked run's text, in site order.
    """
    from leaktrace.align import align_paragraphs

    ref_paragraphs = list(_iter_paragraphs(reference_document))
    leaked_paragraphs = list(_iter_paragraphs(leaked_document))
    ref_para_texts = ["".join(r.text for r in p.runs) for p in ref_paragraphs]
    leaked_para_texts = ["".join(r.text for r in p.runs) for p in leaked_paragraphs]
    logger.debug("_anchored_positional_extract: %d reference paragraphs vs %d leaked paragraphs",
                 len(ref_paragraphs), len(leaked_paragraphs))

    para_map = align_paragraphs(ref_para_texts, leaked_para_texts)

    bits: list[Optional[int]] = []
    for ref_pi, ref_p in enumerate(ref_paragraphs):
        ref_runs = ref_p.runs
        ref_run_texts = [r.text for r in ref_runs]

        if ref_pi not in para_map:
            logger.debug("_anchored_positional_extract: paragraph %d NOT FOUND in leaked copy -> erasures for its sites", ref_pi)
            # whole paragraph missing from leaked copy — every site it
            # would have owned is an erasure, but positions for every
            # OTHER paragraph stay correctly anchored.
            for run_text in ref_run_texts:
                n_sites = count_fn(run_text)
                for _ in range(n_sites):
                    if len(bits) >= n_bits:
                        return bits
                    bits.append(None)
            continue

        leaked_p = leaked_paragraphs[para_map[ref_pi]]
        leaked_run_texts = [r.text for r in leaked_p.runs]
        run_map = align_paragraphs(ref_run_texts, leaked_run_texts) if ref_run_texts and leaked_run_texts else {}
        logger.debug("_anchored_positional_extract: paragraph %d -> leaked paragraph %d (%d/%d runs matched)",
                     ref_pi, para_map[ref_pi], len(run_map), len(ref_run_texts))

        for ref_ri, run_text in enumerate(ref_run_texts):
            n_sites = count_fn(run_text)
            if n_sites == 0:
                continue
            if ref_ri in run_map:
                values = read_fn(leaked_run_texts[run_map[ref_ri]])
            else:
                values = []
            for k in range(n_sites):
                if len(bits) >= n_bits:
                    return bits
                bits.append(values[k] if k < len(values) else None)
    logger.info("_anchored_positional_extract: collected %d/%d bits (%d erasures)",
                len(bits), n_bits, bits.count(None))
    return bits


# ---------------------------------------------------------------------
# 3. ZERO-WIDTH UNICODE INJECTION
# ---------------------------------------------------------------------
# Insert ZWJ/ZWNJ between two letters inside longer words (>=6 chars),
# one per matched word, up to n_bits words. Highest density, lowest
# survivability (dies on copy-paste-to-plain-text / most sanitizers) —
# use as a bonus/high-confidence layer, not the only layer.

_LONG_WORD = re.compile(r"\b[a-zA-Z]{6,}\b")

# Words that ANY synonym-table pair could rely on must never be touched by
# the zero-width channel, or a ZWJ/ZWNJ inserted mid-word would split the
# exact token the synonym extractor searches for (discovered via testing:
# stacking techniques on the same document isn't free — channels can
# collide on the same substring if you don't explicitly isolate them).
def _synonym_reserved_words() -> set[str]:
    reserved = set()
    for form0, form1 in SYNONYM_TABLE:
        for form in (form0, form1):
            for word in form.split():
                reserved.add(word.lower())
    return reserved


_RESERVED_WORDS = _synonym_reserved_words()


def apply_zero_width(document: docx.Document, bits: list[int]) -> SlotReport:
    bit_idx = 0
    used = 0
    available = 0
    for p in _iter_paragraphs(document):
        for run in p.runs:
            text = run.text
            if not text:
                continue

            def _sub(m):
                nonlocal bit_idx, used, available
                word = m.group(0)
                if word.lower() in _RESERVED_WORDS:
                    return word  # protect other channels' marker words
                available += 1
                if bit_idx >= len(bits):
                    return word
                bit = bits[bit_idx]
                bit_idx += 1
                used += 1
                mid = len(word) // 2
                marker = ZWJ if bit else ZWNJ
                return word[:mid] + marker + word[mid:]

            new_text = _LONG_WORD.sub(_sub, text)
            if new_text != text:
                run.text = new_text
    logger.info("apply_zero_width: %d/%d slots used", used, available)
    return SlotReport("zero_width", available, used)


def extract_zero_width_bits(document: docx.Document, n_bits: int) -> list[Optional[int]]:
    bits: list[Optional[int]] = []
    for p in _iter_paragraphs(document):
        for run in p.runs:
            text = run.text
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


def extract_zero_width_bits_anchored(reference_document: docx.Document, leaked_document: docx.Document,
                                       n_bits: int) -> list[Optional[int]]:
    """Position-drift-safe version of extract_zero_width_bits — see
    extract_whitespace_bits_anchored and leaktrace.align for why this
    exists."""
    return _anchored_positional_extract(
        reference_document, leaked_document, n_bits,
        count_fn=_count_zero_width_sites,
        read_fn=_read_zero_width_values,
    )


# ---------------------------------------------------------------------
# 4. LAYOUT MICRO-VARIANCE
# ---------------------------------------------------------------------
# Vary character spacing (kerning, in the OOXML <w:spacing> attribute
# on run properties) by a sub-visible amount (+/- 0.1pt) on specific
# runs. This nudges line-wrap points very slightly and, combined
# across a document, is recoverable by re-measuring, while remaining
# imperceptible at reading size. This is the closest digital analogue
# to the wedding-invite trick (physically unique print run per guest).
#
# We can't "read back" character-spacing from a rendered/printed copy
# without the original for comparison, so this technique is logged as
# reference-assisted: the extractor needs candidate originals to
# compare against. It's included because it's a genuinely robust
# survives-printing layer, not because it's independently decodable.

SPACING_BIT0_TWIPS = 0      # normal
SPACING_BIT1_TWIPS = 4      # ~0.2pt tighter/looser, imperceptible in reading


def apply_layout_variance(document: docx.Document, bits: list[int]) -> SlotReport:
    bit_idx = 0
    used = 0
    available = 0
    for p in _iter_paragraphs(document):
        for run in p.runs:
            if not run.text.strip():
                continue
            available += 1
            if bit_idx >= len(bits):
                continue
            bit = bits[bit_idx]
            bit_idx += 1
            used += 1
            rPr = run._element.get_or_add_rPr()
            spacing = rPr.find(qn('w:spacing'))
            if spacing is None:
                spacing = rPr.makeelement(qn('w:spacing'), {})
                rPr.append(spacing)
            val = SPACING_BIT1_TWIPS if bit else SPACING_BIT0_TWIPS
            spacing.set(qn('w:val'), str(val))
    logger.info("apply_layout_variance: %d/%d slots used", used, available)
    return SlotReport("layout", available, used)


def extract_layout_bits_reference(document: docx.Document, n_bits: int) -> list[Optional[int]]:
    """Reference-assisted read-back: inspects the <w:spacing> value we
    ourselves set. Only useful if extracting from an UNMODIFIED (not
    re-saved by Word) copy of a file we generated — e.g. verifying our
    own output, or a leak that was passed around as the raw .docx
    without being re-saved. For re-saved / printed copies you must use
    reference-based whole-document comparison instead (see matcher.py)."""
    bits: list[Optional[int]] = []
    for p in _iter_paragraphs(document):
        for run in p.runs:
            if not run.text.strip():
                continue
            if len(bits) >= n_bits:
                return bits
            rPr = run._element.find(qn('w:rPr'))
            val = 0
            if rPr is not None:
                spacing = rPr.find(qn('w:spacing'))
                if spacing is not None:
                    val = int(spacing.get(qn('w:val'), "0"))
            bits.append(1 if val >= (SPACING_BIT1_TWIPS // 2) else 0)
    return bits


# ---------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------

ALL_TECHNIQUES = ("synonym", "whitespace", "zero_width", "layout")

_APPLIERS = {
    "synonym": apply_synonym_substitution,
    "whitespace": apply_whitespace_variance,
    "zero_width": apply_zero_width,
    "layout": apply_layout_variance,
}

_EXTRACTORS = {
    "synonym": extract_synonym_bits,
    "whitespace": extract_whitespace_bits,
    "zero_width": extract_zero_width_bits,
    "layout": extract_layout_bits_reference,
}


def embed_docx(input_path: str, output_path: str, bits: list[int],
                techniques: list[str]) -> dict:
    """
    Embed `bits` (the full ECC codeword) into a copy of input_path,
    using the requested techniques *redundantly* — i.e. the SAME bit
    sequence is written by every enabled technique in its own channel.
    This is deliberate: at extraction time we don't know which channel
    survived the leak, so we try each independently and take the first
    one that decodes cleanly (see matcher.py). Redundancy across
    independent channels, not error-correction across them, is the
    robustness strategy here.
    """
    for t in techniques:
        if t not in ALL_TECHNIQUES:
            raise ValueError(f"Unknown docx technique '{t}'. Choose from {ALL_TECHNIQUES}")

    logger.info("embed_docx: input=%s output=%s bits=%d techniques=%s", input_path, output_path, len(bits), techniques)
    document = docx.Document(input_path)
    reports = []
    for t in techniques:
        report = _APPLIERS[t](document, bits)
        reports.append(report)
        if report.slots_used < len(bits):
            logger.warning("embed_docx: technique '%s' only used %d/%d needed bits (document capacity too small "
                           "for this codec profile)", t, report.slots_used, len(bits))
            reports[-1] = SlotReport(t, report.slots_available, report.slots_used)
    document.save(output_path)
    fully_embedded = all(r.slots_used >= len(bits) for r in reports)
    logger.info("embed_docx: saved %s (fully_embedded=%s)", output_path, fully_embedded)
    return {
        "techniques": techniques,
        "reports": [(r.technique, r.slots_available, r.slots_used) for r in reports],
        "bits_needed": len(bits),
        "fully_embedded": fully_embedded,
    }


_ANCHORED_EXTRACTORS = {
    "whitespace": extract_whitespace_bits_anchored,
    "zero_width": extract_zero_width_bits_anchored,
    # synonym is content-addressed already and doesn't drift with edits;
    # layout has no independent extractor at all — see its docstring.
}


def extract_docx_channel(input_path: str, n_bits: int, technique: str) -> list[Optional[int]]:
    logger.debug("extract_docx_channel: input=%s n_bits=%d technique=%s (non-anchored)", input_path, n_bits, technique)
    document = docx.Document(input_path)
    return _EXTRACTORS[technique](document, n_bits)


def extract_docx_channel_anchored(leaked_path: str, reference_path: str, n_bits: int,
                                    technique: str) -> list[Optional[int]]:
    """
    Preferred extraction path when the original master document is
    available (matcher.py always has it via the campaign record): uses
    leaktrace.align to survive paragraph/run insertion or deletion in
    the leaked copy without desyncing later bit positions. Falls back
    to the plain (non-anchored) extractor for channels that don't need
    or support anchoring.
    """
    if technique not in _ANCHORED_EXTRACTORS:
        logger.debug("extract_docx_channel_anchored: technique '%s' doesn't support anchoring, falling back to plain", technique)
        return extract_docx_channel(leaked_path, n_bits, technique)
    logger.debug("extract_docx_channel_anchored: leaked=%s reference=%s n_bits=%d technique=%s",
                 leaked_path, reference_path, n_bits, technique)
    leaked_document = docx.Document(leaked_path)
    reference_document = docx.Document(reference_path)
    return _ANCHORED_EXTRACTORS[technique](reference_document, leaked_document, n_bits)
