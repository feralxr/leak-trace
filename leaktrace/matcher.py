"""
leaktrace.matcher
===================
Glues together idgen (campaigns/recipients), ecc (codeword encode/decode),
the per-format engines, and the SQLite log. This is the module the CLI
calls into; it has no format-specific logic of its own.

Two operations:

    generate_campaign(...)   master file + recipient list -> N protected
                              output files + a log entry per file.

    investigate_leak(...)    a leaked file -> best-guess recipient, by
                              trying every requested channel and taking
                              whichever one decodes cleanly first
                              (falling back to majority-agreement across
                              channels, then to an exact-hash match
                              against the log as a sanity check).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

from leaktrace import docx_engine, pdf_engine, image_engine
from leaktrace.ecc import RecipientCodec, DecodedID
from leaktrace.idgen import Campaign
from leaktrace.logger import LeakLog, sha256_file
from leaktrace.logging_config import get_logger

logger = get_logger("matcher")

MEDIA_ENGINES = {
    "docx": docx_engine,
    "pdf": pdf_engine,
    "image": image_engine,
}

DEFAULT_DOCX_TECHNIQUES = list(docx_engine.ALL_TECHNIQUES)
DEFAULT_PDF_TECHNIQUES = list(pdf_engine.ALL_TECHNIQUES)
DEFAULT_IMAGE_TECHNIQUES = list(image_engine.ALL_TECHNIQUES)


def detect_media_type(path: str) -> str:
    ext = path.rsplit(".", 1)[-1].lower()
    if ext in ("docx",):
        return "docx"
    if ext in ("pdf",):
        return "pdf"
    if ext in ("png", "jpg", "jpeg", "bmp", "tiff", "webp"):
        return "image"
    raise ValueError(f"Unsupported file extension '.{ext}'. Supported: docx, pdf, png/jpg/jpeg/bmp/tiff/webp")


@dataclass
class GenerationResult:
    recipient_id: int
    recipient_name: str
    output_path: str
    techniques: list[str]
    fully_embedded: Optional[bool]
    detail: dict


def generate_campaign(campaign: Campaign, log: LeakLog, output_dir: str,
                       techniques: Optional[list[str]] = None,
                       codec_profile: str = "standard") -> list[GenerationResult]:
    """
    Produce one protected output file per recipient in `campaign`, log
    each generation, and return a summary per recipient.
    """
    os.makedirs(output_dir, exist_ok=True)
    logger.info("generate_campaign: campaign_id=%s media_type=%s recipients=%d output_dir=%s codec_profile=%s",
                campaign.campaign_id, campaign.media_type, len(campaign.recipients), output_dir, codec_profile)
    log.record_campaign(campaign)

    codec = RecipientCodec(codec_profile)
    results: list[GenerationResult] = []

    base_name = os.path.splitext(os.path.basename(campaign.source_file))[0]
    ext = os.path.splitext(campaign.source_file)[1]

    if campaign.media_type == "docx":
        active = techniques or DEFAULT_DOCX_TECHNIQUES
    elif campaign.media_type == "pdf":
        active = techniques or DEFAULT_PDF_TECHNIQUES
    elif campaign.media_type == "image":
        active = techniques or DEFAULT_IMAGE_TECHNIQUES
    else:
        raise ValueError(f"Unknown media_type '{campaign.media_type}'")
    logger.debug("generate_campaign: active techniques=%s", active)

    seed_hex = None
    if campaign.media_type == "image":
        seed = image_engine.campaign_seed(campaign.campaign_id)
        seed_hex = format(seed, "08x")
        logger.debug("generate_campaign: derived image campaign_seed=%s (0x%s) from campaign_id=%s",
                     seed, seed_hex, campaign.campaign_id)

    for r in campaign.recipients:
        bits = codec.encode_bits(r.recipient_id)
        safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in r.name)
        out_path = os.path.join(output_dir, f"{base_name}__{safe_name}_{r.recipient_id:04d}{ext}")
        logger.debug("generate_campaign: recipient #%d (%s) -> encoding %d bits -> %s",
                     r.recipient_id, r.name, len(bits), out_path)

        if campaign.media_type == "docx":
            detail = docx_engine.embed_docx(campaign.source_file, out_path, bits, active)
            fully = detail.get("fully_embedded")
        elif campaign.media_type == "pdf":
            detail = pdf_engine.embed_pdf(campaign.source_file, out_path, bits, active)
            fully = detail.get("fully_embedded")
        elif campaign.media_type == "image":
            detail = image_engine.embed_image(campaign.source_file, out_path, bits, active, seed)
            fully = None  # image capacity is checked at request time (raises if too small), not "partially embedded"

        logger.info("generate_campaign: recipient #%d (%s) embedded — fully_embedded=%s reports=%s",
                    r.recipient_id, r.name, fully, detail.get("reports"))

        log.record_generation(
            campaign_id=campaign.campaign_id,
            recipient_id=r.recipient_id,
            output_path=out_path,
            techniques=active,
            codec_profile=codec_profile,
            seed_hex=seed_hex,
        )
        results.append(GenerationResult(
            recipient_id=r.recipient_id,
            recipient_name=r.name,
            output_path=out_path,
            techniques=active,
            fully_embedded=fully,
            detail=detail,
        ))

    logger.info("generate_campaign: complete, %d files generated for campaign_id=%s", len(results), campaign.campaign_id)
    return results


def _get_campaign_row(log: LeakLog, campaign_id: str):
    for row in log.list_campaigns():
        if row["campaign_id"] == campaign_id:
            return row
    return None


@dataclass
class ChannelResult:
    technique: str
    decoded: Optional[DecodedID]
    raw_bits: list
    note: str = ""


def _decode_channel(codec: RecipientCodec, technique: str, raw: list, n_bits: int) -> ChannelResult:
    """
    Text-document channels (synonym/whitespace/zero_width) can return
    FEWER than n_bits entries when their available capacity (table
    rows, sentence-ends, long words — whatever the channel's sites are)
    falls short of what the ECC profile demands — e.g. the synonym
    table only has ~24 rows, so a 48-bit 'compact' codec profile will
    always leave half its synonym slots unfillable regardless of
    document content. We pad short results up to n_bits with None
    (meaning "genuinely unknown", not "guess 0") and hand the whole
    thing to decode_bits_with_erasures, which can correct far more
    unknown-position bits than blind error-correction could (Reed-
    Solomon's erasure budget is `nsym`, vs only `nsym // 2` for blind
    errors) — see ecc.py for why this distinction matters.
    """
    padded = list(raw) + [None] * (n_bits - len(raw))
    padded = padded[:n_bits]
    missing = padded.count(None)
    logger.debug("_decode_channel[%s]: raw_len=%d padded_to=%d missing=%d raw_preview=%s",
                 technique, len(raw), n_bits, missing, raw[:16])

    decoded = codec.decode_bits_with_erasures(padded)
    if decoded:
        parts = []
        if missing:
            parts.append(f"{missing} bit(s) were missing from this channel (used as erasures)")
        if decoded.corrected_errors:
            parts.append(f"corrected {decoded.corrected_errors} byte position(s) total")
        note = "; ".join(parts) if parts else "clean, zero corrections"
        logger.info("_decode_channel[%s]: DECODED -> %s (%s)", technique, decoded, note)
        return ChannelResult(technique, decoded, padded, note)

    if missing == n_bits:
        note = "channel found nothing at all in this file — likely wrong format assumption or not from this tool"
    else:
        note = (f"{missing}/{n_bits} bits missing and/or too many wrong bits — "
                f"exceeded this profile's correction budget (try a larger --codec-profile "
                f"next time, or corroborate with other channels)")
    logger.info("_decode_channel[%s]: FAILED — %s", technique, note)
    return ChannelResult(technique, None, padded, note)


@dataclass
class InvestigationResult:
    leaked_file: str
    exact_hash_match: Optional[dict]
    channel_results: list[ChannelResult]
    best_guess: Optional[DecodedID]
    best_guess_technique: Optional[str]
    recipient_name: Optional[str]
    campaign_id: Optional[str]
    confidence_note: str


def investigate_leak(leaked_path: str, log: LeakLog, campaign_id: str,
                      codec_profile: str = "standard",
                      techniques: Optional[list[str]] = None) -> InvestigationResult:
    """
    Try to identify which recipient a leaked file was generated for.

    Order of operations:
      1. Exact SHA-256 match against the log — if the leaked file is
         byte-identical to something we generated, this is a slam dunk,
         skip everything else.
      2. Otherwise, run every requested extraction channel independently
         and decode each with the ECC codec. If multiple channels agree
         on the same recipient_id (or even a single channel decodes
         with `crc_ok=True` and no ECC-corrected errors), that's a
         high-confidence result. Channels that disagree or fail to
         decode are reported too, for transparency — this tool should
         never silently pick a winner without showing its work.
    """
    media_type = detect_media_type(leaked_path)
    codec = RecipientCodec(codec_profile)
    n_bits = codec.codeword_length_bits
    logger.info("investigate_leak: leaked_path=%s campaign_id=%s media_type=%s codec_profile=%s n_bits=%d",
                leaked_path, campaign_id, media_type, codec_profile, n_bits)

    # --- Step 1: exact hash match -------------------------------------
    digest = sha256_file(leaked_path)
    logger.debug("investigate_leak: leaked file sha256=%s", digest)
    exact = log.find_by_hash(digest)
    exact_dict = None
    if exact and exact.campaign_id == campaign_id:
        exact_dict = {
            "recipient_id": exact.recipient_id,
            "output_path": exact.output_path,
            "created_at": exact.created_at,
        }
        logger.info("investigate_leak: EXACT HASH MATCH -> recipient_id=%d (short-circuiting channel analysis)",
                    exact.recipient_id)
    elif exact:
        logger.debug("investigate_leak: hash matched a generation, but from a different campaign (%s != %s) — ignoring",
                     exact.campaign_id, campaign_id)
    else:
        logger.debug("investigate_leak: no exact hash match, proceeding to per-channel analysis")

    # --- Step 2: per-channel decode -------------------------------------
    channel_results: list[ChannelResult] = []

    if media_type == "docx":
        active = techniques or DEFAULT_DOCX_TECHNIQUES
        campaign_row = _get_campaign_row(log, campaign_id)
        reference_path = campaign_row["source_file"] if campaign_row else None
        logger.debug("investigate_leak[docx]: active techniques=%s reference_path=%s", active, reference_path)
        for t in active:
            if t not in docx_engine._EXTRACTORS:
                logger.debug("investigate_leak[docx]: technique '%s' has no independent extractor, skipping", t)
                channel_results.append(ChannelResult(t, None, [], "no independent extractor (reference-assisted only)"))
                continue
            if reference_path and os.path.exists(reference_path) and t in docx_engine._ANCHORED_EXTRACTORS:
                logger.debug("investigate_leak[docx]: using ANCHORED extraction for '%s' (reference=%s)", t, reference_path)
                raw = docx_engine.extract_docx_channel_anchored(leaked_path, reference_path, n_bits, t)
            else:
                logger.debug("investigate_leak[docx]: using PLAIN (non-anchored) extraction for '%s' "
                             "(reference unavailable or technique doesn't support anchoring)", t)
                raw = docx_engine.extract_docx_channel(leaked_path, n_bits, t)
            channel_results.append(_decode_channel(codec, t, raw, n_bits))

    elif media_type == "pdf":
        active = techniques or DEFAULT_PDF_TECHNIQUES
        campaign_row = _get_campaign_row(log, campaign_id)
        reference_path = campaign_row["source_file"] if campaign_row else None
        logger.debug("investigate_leak[pdf]: active techniques=%s reference_path=%s", active, reference_path)
        for t in active:
            if t not in pdf_engine._EXTRACTORS:
                logger.debug("investigate_leak[pdf]: technique '%s' has no independent extractor, skipping", t)
                channel_results.append(ChannelResult(t, None, [], "no independent extractor (reference-assisted only)"))
                continue
            if reference_path and os.path.exists(reference_path) and t in pdf_engine._ANCHORED_EXTRACTORS:
                logger.debug("investigate_leak[pdf]: using ANCHORED extraction for '%s' (reference=%s)", t, reference_path)
                raw = pdf_engine.extract_pdf_channel_anchored(leaked_path, reference_path, n_bits, t)
            else:
                logger.debug("investigate_leak[pdf]: using PLAIN (non-anchored) extraction for '%s'", t)
                raw = pdf_engine.extract_pdf_channel(leaked_path, n_bits, t)
            channel_results.append(_decode_channel(codec, t, raw, n_bits))

    elif media_type == "image":
        active = techniques or DEFAULT_IMAGE_TECHNIQUES
        seed = image_engine.campaign_seed(campaign_id)
        logger.debug("investigate_leak[image]: active techniques=%s campaign_seed=%d", active, seed)
        for t in active:
            raw, confidence = image_engine.extract_image_channel(leaked_path, n_bits, t, seed)
            decoded = codec.decode_bits(raw)
            avg_conf = sum(confidence) / len(confidence) if confidence else 0.0
            logger.debug("investigate_leak[image]: technique='%s' avg_confidence=%.3f decoded=%s", t, avg_conf, decoded)
            note = f"avg per-bit vote confidence: {avg_conf:.2f}" + ("" if decoded else " — ECC could not correct, likely resized or heavily transformed")
            channel_results.append(ChannelResult(t, decoded, raw, note))

    # --- Step 3: pick best guess -----------------------------------------
    clean_decodes = [c for c in channel_results if c.decoded and c.decoded.crc_ok]
    logger.debug("investigate_leak: %d/%d channels produced a clean (crc_ok) decode",
                 len(clean_decodes), len(channel_results))
    best_guess = None
    best_guess_technique = None
    confidence_note = ""

    if exact_dict:
        best_guess = exact_dict["recipient_id"]
        best_guess_technique = "exact_hash"
        confidence_note = "Leaked file is byte-identical to a generated copy — maximum confidence."
    elif clean_decodes:
        ids = [c.decoded.recipient_id for c in clean_decodes]
        agree = len(set(ids)) == 1
        best = clean_decodes[0]
        best_guess = best.decoded
        best_guess_technique = best.technique
        logger.debug("investigate_leak: clean decode recipient_ids by channel=%s agree=%s",
                     dict(zip([c.technique for c in clean_decodes], ids)), agree)
        if agree and len(clean_decodes) > 1:
            confidence_note = f"{len(clean_decodes)} independent channels agree on recipient {ids[0]} — high confidence."
        elif agree:
            corrected = best.decoded.corrected_errors
            confidence_note = (
                f"Single channel ('{best.technique}') decoded cleanly"
                + (f" after correcting {corrected} byte error(s)" if corrected else " with zero corrections")
                + " — treat as a lead, corroborate if possible."
            )
        else:
            logger.warning("investigate_leak: channels DISAGREE on recipient: %s",
                           dict(zip([c.technique for c in clean_decodes], ids)))
            confidence_note = (
                f"Channels DISAGREE on recipient ({dict(zip([c.technique for c in clean_decodes], ids))}) — "
                "do not act on this without manual review."
            )
    else:
        logger.info("investigate_leak: no channel produced a clean decode")

    recipient_name = None
    resolved_id = None
    if exact_dict:
        resolved_id = exact_dict["recipient_id"]
    elif isinstance(best_guess, DecodedID):
        resolved_id = best_guess.recipient_id
    if resolved_id is not None:
        recipient_name = log.get_recipient_name(campaign_id, resolved_id)

    logger.info("investigate_leak: FINAL RESULT recipient_id=%s recipient_name=%s via=%s",
                resolved_id, recipient_name, best_guess_technique)

    return InvestigationResult(
        leaked_file=leaked_path,
        exact_hash_match=exact_dict,
        channel_results=channel_results,
        best_guess=(best_guess if isinstance(best_guess, DecodedID) else None),
        best_guess_technique=best_guess_technique,
        recipient_name=recipient_name,
        campaign_id=campaign_id,
        confidence_note=confidence_note or "No channel produced a clean decode — the leak may be too degraded, or from a different campaign/profile.",
    )
