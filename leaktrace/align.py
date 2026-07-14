"""
leaktrace.align
================
Fixes a real bug class discovered during testing: whitespace/zero_width/
layout channels assign bit positions by walking a document's paragraphs
IN ORDER and consuming the next bit at each site they find. That's fine
for an untouched leak — but if a leaker deletes or inserts a paragraph
BEFORE some of those sites, every site after the edit point shifts by
one position in a naive re-scan of the leaked file, and the extractor
ends up reading bit N's *value* off of what was actually bit N+1's
site. That's not "a few bits missing" — measured on a real test case,
a single early paragraph deletion corrupted 23 of 72 bits (not just the
handful that lived in the deleted paragraph), because everything
downstream silently misaligned.

The fix used here is the standard one for this class of problem:
anchor extraction to the ORIGINAL (unmodified) master document, which
the toolkit always has on hand via the campaign record. We align the
leaked document's paragraphs against the master's paragraphs by text
similarity (a paragraph with a few invisible zero-width characters or
a doubled space is still ~99% textually similar to its clean original,
so this alignment is very reliable even though it's not exact-string
matching). Paragraphs that don't align (because they were deleted from
the leak) contribute explicit erasures (None) at exactly their own bit
positions — every other paragraph's bit positions stay correctly
anchored regardless of what happened elsewhere in the document.

This is a sequence-alignment problem (paragraphs can be deleted or
inserted, but not reordered in the realistic leak scenarios this tool
targets), solved with a standard Needleman-Wunsch-style DP over a
text-similarity scoring function — the same family of algorithm used
for diffs and DNA alignment.
"""

from __future__ import annotations

import difflib
from typing import Optional

from leaktrace.logging_config import get_logger

logger = get_logger("align")


def _similarity(a: str, b: str) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def align_paragraphs(reference_texts: list[str], leaked_texts: list[str],
                      match_threshold: float = 0.70) -> dict[int, int]:
    """
    Returns {reference_index: leaked_index} for paragraphs confidently
    matched between the two lists. Reference paragraphs with no entry
    in the returned dict were not found in the leaked document (deleted,
    or edited beyond recognition) — callers should treat their bit
    positions as erasures, not guesses.

    Assumes paragraph ORDER is preserved (deletions/insertions allowed,
    reordering is not) — true for the vast majority of real "someone
    deleted a paragraph before forwarding this" edits. A leak with
    paragraphs deliberately shuffled would defeat this alignment; that's
    an inherent limit of position-based channels regardless of
    alignment strategy, and the synonym channel's content-addressed
    design (see docx_engine) is the fallback for that scenario since it
    doesn't rely on ordering at all.
    """
    n, m = len(reference_texts), len(leaked_texts)
    logger.debug("align_paragraphs: aligning %d reference items against %d leaked items (threshold=%.2f)",
                 n, m, match_threshold)
    if n == 0 or m == 0:
        logger.debug("align_paragraphs: empty input list, returning empty mapping")
        return {}

    # DP alignment: dp[i][j] = best cumulative similarity score aligning
    # reference[:i] with leaked[:j]. Three moves: match ref[i-1] with
    # leaked[j-1] (gain = similarity), skip a reference paragraph
    # (deleted from leak, gain 0), or skip a leaked paragraph (inserted
    # into leak, not in reference, gain 0).
    dp = [[0.0] * (m + 1) for _ in range(n + 1)]
    choice = [[0] * (m + 1) for _ in range(n + 1)]  # 0=diag(match) 1=up(skip ref) 2=left(skip leaked)

    sim_cache: dict[tuple[int, int], float] = {}

    for i in range(1, n + 1):
        for j in range(1, m + 1):
            key = (i - 1, j - 1)
            if key not in sim_cache:
                sim_cache[key] = _similarity(reference_texts[i - 1], leaked_texts[j - 1])
            sim = sim_cache[key]
            match_score = dp[i - 1][j - 1] + (sim if sim >= match_threshold else -1.0)
            skip_ref = dp[i - 1][j]
            skip_leaked = dp[i][j - 1]
            best = max(match_score, skip_ref, skip_leaked)
            dp[i][j] = best
            if best == match_score:
                choice[i][j] = 0
            elif best == skip_ref:
                choice[i][j] = 1
            else:
                choice[i][j] = 2

    # backtrack
    mapping: dict[int, int] = {}
    i, j = n, m
    while i > 0 and j > 0:
        c = choice[i][j]
        if c == 0:
            sim = sim_cache[(i - 1, j - 1)]
            if sim >= match_threshold:
                mapping[i - 1] = j - 1
                logger.debug("align_paragraphs: MATCH ref[%d] <-> leaked[%d] (similarity=%.3f)", i - 1, j - 1, sim)
            else:
                logger.debug("align_paragraphs: rejected ref[%d]/leaked[%d] (similarity=%.3f < threshold)",
                             i - 1, j - 1, sim)
            i, j = i - 1, j - 1
        elif c == 1:
            logger.debug("align_paragraphs: ref[%d] has no match (deleted from leaked copy)", i - 1)
            i -= 1
        else:
            logger.debug("align_paragraphs: leaked[%d] has no reference match (inserted content)", j - 1)
            j -= 1

    unmatched_ref = n - len(mapping)
    logger.info("align_paragraphs: matched %d/%d reference items (%d unmatched -> will be treated as erasures)",
                len(mapping), n, unmatched_ref)
    return mapping
