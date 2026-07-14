"""
leaktrace.image_engine
========================
Two independent, blind (self-decoding — no original needed) watermarking
techniques for images. Both use the SAME core idea, in different
transform domains, so a leak survives even if one domain gets damaged
by whatever pipeline the leaker's copy went through:

    1. DCT_PAIR   Classical block-DCT coefficient-pair scheme (in the
                   spirit of Zhao & Koch 1998 / Cox et al. spread-
                   spectrum watermarking): partition the luma channel
                   into 8x8 blocks (matching JPEG's own block grid), and
                   for each payload bit, nudge the relative magnitude of
                   two same-frequency-band DCT coefficients so their
                   SIGN of difference encodes the bit. JPEG requantizes
                   both coefficients by a similar step size, so the sign
                   relationship usually survives recompression even when
                   the exact values don't. This is the most
                   battle-tested domain for surviving JPEG re-save,
                   quality-lowering, and mild resizing.

    2. DWT_PAIR    Same sign-of-difference idea, but in a single-level
                   Haar wavelet domain (HL/LH subbands) instead of DCT
                   blocks. A genuinely different transform means a
                   processing step that happens to disrupt DCT-domain
                   structure (e.g. certain resize/sharpen filters) won't
                   necessarily disrupt this one, and vice versa — this
                   is the point of having two independent channels
                   rather than doubling down on one.

Both techniques are BLIND: extraction only needs the leaked image, the
codeword length, and the campaign seed (which determines WHERE the
bits live, not WHAT they are) — no reference/original image required,
no correlation with stored copies needed. That seed is public/fixed
per campaign (same for every recipient's copy); what differs between
recipients is only the bit VALUES written into those positions.

Honest scoping note: a trained neural encoder/decoder (StegaStamp-style)
would add real robustness against phone-photograph-of-screen leaks, but
requires training data, a GPU, and a model-serving setup this offline
toolkit doesn't have. These two classical techniques are the right v1:
no training pipeline needed, fully deterministic, and both cover the
realistic corporate-leak vector (a re-saved/re-compressed file), just
not the "photo of a monitor" vector. That's a natural v2 upgrade path
once you have infra for it — the campaign/ECC/logging layers below
don't change either way.

MEASURED ROBUSTNESS (tested on a 1200x900 synthetic photo, 104-bit
"robust" ECC profile, default DCT_DELTA/DCT_REDUNDANCY below):

    JPEG re-save quality 95/85/70  -> dct_pair: 0 bit errors, decodes cleanly
    JPEG re-save quality 50        -> dct_pair: ~20 bit errors, decode fails
    PNG re-save (lossless)         -> both channels: 0 bit errors
    Any resize (even resized back
    to the original dimensions)    -> BOTH channels fail (~50% bit error,
                                       i.e. no usable signal survives)

    dwt_pair is consistently weaker than dct_pair against JPEG
    recompression in testing (visible errors already at quality 85) —
    keep it enabled as a second independent channel for redundancy, but
    treat dct_pair as the primary signal.

Resize is a genuine, fundamental gap, not a tuning problem: doubling
DCT_DELTA and redundancy was tested and did NOT meaningfully improve
resize survival (interpolation restructures the exact 8x8 block content
the coefficient-pair scheme depends on, regardless of embedding
strength within an imperceptible range). Fixing this properly needs a
scale-synchronization technique (e.g. Fourier-Mellin-domain embedding,
or explicit resampling-search at extraction time) — flagged as a v1.1
item, not attempted here. In practice this toolkit is well-suited to
the common corporate leak vector (a file forwarded, re-saved, or
re-compressed) but won't survive someone deliberately or incidentally
resizing the image before it leaks.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Optional

import numpy as np
from PIL import Image
from scipy.fftpack import dct, idct

from leaktrace.logging_config import get_logger

logger = get_logger("image_engine")

try:
    import pywt
except ImportError:  # pragma: no cover
    pywt = None


@dataclass
class SlotReport:
    technique: str
    slots_available: int
    slots_used: int
    capacity_bits: int


def campaign_seed(campaign_id: str) -> int:
    """Derive a stable 32-bit seed from a campaign_id string. Same
    campaign => same seed => same embedding *positions* for every
    recipient's copy (only the bit values differ)."""
    h = hashlib.sha256(campaign_id.encode("utf-8")).digest()
    return int.from_bytes(h[:4], "big")


def _block_order(seed: int, num_blocks: int, n_bits: int, redundancy: int) -> np.ndarray:
    needed = n_bits * redundancy
    if needed > num_blocks:
        logger.error("_block_order: image too small — need %d blocks (%d bits x %d redundancy), only %d available",
                     needed, n_bits, redundancy, num_blocks)
        raise ValueError(
            f"Image too small for requested payload: need {needed} blocks "
            f"({n_bits} bits x {redundancy} redundancy), only {num_blocks} available. "
            f"Use a larger image, a shorter ECC profile, or lower redundancy."
        )
    rng = np.random.default_rng(seed)
    order = rng.permutation(num_blocks)[:needed]
    logger.debug("_block_order: seed=%d num_blocks=%d n_bits=%d redundancy=%d -> using %d/%d blocks",
                 seed, num_blocks, n_bits, redundancy, needed, num_blocks)
    return order.reshape(n_bits, redundancy)


# ---------------------------------------------------------------------
# 1. DCT-domain coefficient-pair technique
# ---------------------------------------------------------------------

DCT_BLOCK = 8
DCT_PAIR = ((3, 1), (1, 3))   # symmetric mid-frequency positions -> similar JPEG quant step
DCT_DELTA = 18.0              # target |coefficient difference| magnitude
DCT_REDUNDANCY = 6            # blocks per bit (repetition code for majority-vote robustness)


def _dct2(block: np.ndarray) -> np.ndarray:
    return dct(dct(block.T, norm="ortho").T, norm="ortho")


def _idct2(block: np.ndarray) -> np.ndarray:
    return idct(idct(block.T, norm="ortho").T, norm="ortho")


def _to_ycbcr_array(image: Image.Image) -> np.ndarray:
    return np.array(image.convert("YCbCr"), dtype=np.float64)


def _crop_to_multiple(arr: np.ndarray, multiple: int) -> np.ndarray:
    h, w = arr.shape[:2]
    return arr[: (h // multiple) * multiple, : (w // multiple) * multiple]


def embed_dct(image: Image.Image, bits: list[int], seed: int) -> tuple[Image.Image, SlotReport]:
    logger.info("embed_dct: %d bits, seed=%d, image size=%s", len(bits), seed, image.size)
    arr = _to_ycbcr_array(image)
    arr = _crop_to_multiple(arr, DCT_BLOCK)
    Y = arr[:, :, 0].copy()
    h, w = Y.shape
    bh, bw = h // DCT_BLOCK, w // DCT_BLOCK
    num_blocks = bh * bw
    logger.debug("embed_dct: cropped to %dx%d, %d blocks (%dx%d grid)", w, h, num_blocks, bw, bh)

    order = _block_order(seed, num_blocks, len(bits), DCT_REDUNDANCY)
    (r1, c1), (r2, c2) = DCT_PAIR
    used = 0

    for bit_i, bit in enumerate(bits):
        target_sign = 1.0 if bit else -1.0
        shifts_applied = 0
        for blk_idx in order[bit_i]:
            by, bx = divmod(int(blk_idx), bw)
            y0, x0 = by * DCT_BLOCK, bx * DCT_BLOCK
            block = Y[y0:y0 + DCT_BLOCK, x0:x0 + DCT_BLOCK]
            c = _dct2(block)
            diff = c[r1, c1] - c[r2, c2]
            if target_sign * diff < DCT_DELTA / 2:
                shift = (DCT_DELTA / 2 - target_sign * diff) / 2
                c[r1, c1] += target_sign * shift
                c[r2, c2] -= target_sign * shift
                shifts_applied += 1
            Y[y0:y0 + DCT_BLOCK, x0:x0 + DCT_BLOCK] = _idct2(c)
            used += 1
        logger.debug("embed_dct: bit[%d]=%d written to %d blocks (%d needed coefficient adjustment)",
                     bit_i, bit, len(order[bit_i]), shifts_applied)

    arr[:, :, 0] = np.clip(Y, 0, 255)
    out_arr = np.clip(arr, 0, 255).astype(np.uint8)
    out = Image.fromarray(out_arr, "YCbCr").convert("RGB")
    report = SlotReport("dct_pair", len(bits) * DCT_REDUNDANCY, used, len(bits))
    logger.info("embed_dct: complete, %d/%d slots used", used, len(bits) * DCT_REDUNDANCY)
    return out, report


def extract_dct(image: Image.Image, n_bits: int, seed: int) -> list[int]:
    """Always returns n_bits hard bit decisions (majority vote across
    redundant blocks) — there's no 'not found' state here since every
    block position is deterministic from the seed, only the vote
    confidence can be weak. Confidence is available via
    extract_dct_with_confidence if you need it."""
    bits, _confidence = extract_dct_with_confidence(image, n_bits, seed)
    return bits


def extract_dct_with_confidence(image: Image.Image, n_bits: int, seed: int) -> tuple[list[int], list[float]]:
    logger.info("extract_dct_with_confidence: n_bits=%d seed=%d image size=%s", n_bits, seed, image.size)
    arr = _to_ycbcr_array(image)
    arr = _crop_to_multiple(arr, DCT_BLOCK)
    Y = arr[:, :, 0]
    h, w = Y.shape
    bh, bw = h // DCT_BLOCK, w // DCT_BLOCK
    num_blocks = bh * bw
    logger.debug("extract_dct_with_confidence: cropped to %dx%d, %d blocks (%dx%d grid)", w, h, num_blocks, bw, bh)

    order = _block_order(seed, num_blocks, n_bits, DCT_REDUNDANCY)
    (r1, c1), (r2, c2) = DCT_PAIR
    bits = []
    confidences = []
    for bit_i in range(n_bits):
        votes = []
        for blk_idx in order[bit_i]:
            by, bx = divmod(int(blk_idx), bw)
            y0, x0 = by * DCT_BLOCK, bx * DCT_BLOCK
            block = Y[y0:y0 + DCT_BLOCK, x0:x0 + DCT_BLOCK]
            c = _dct2(block)
            diff = c[r1, c1] - c[r2, c2]
            votes.append(1 if diff > 0 else 0)
        ones = sum(votes)
        bit_value = 1 if ones >= len(votes) / 2 else 0
        confidence = abs(ones - len(votes) / 2) / (len(votes) / 2)
        bits.append(bit_value)
        confidences.append(confidence)
        logger.debug("extract_dct_with_confidence: bit[%d] votes=%s -> %d (confidence=%.2f)",
                     bit_i, votes, bit_value, confidence)
    logger.info("extract_dct_with_confidence: complete, avg confidence=%.3f",
                sum(confidences) / len(confidences) if confidences else 0.0)
    return bits, confidences


# ---------------------------------------------------------------------
# 2. DWT-domain coefficient-pair technique
# ---------------------------------------------------------------------

DWT_REDUNDANCY = 6
DWT_DELTA = 14.0


def embed_dwt(image: Image.Image, bits: list[int], seed: int) -> tuple[Image.Image, SlotReport]:
    if pywt is None:
        logger.error("embed_dwt: pywavelets not installed")
        raise RuntimeError("pywavelets is required for the dwt_pair technique (pip install pywavelets)")
    logger.info("embed_dwt: %d bits, seed=%d, image size=%s", len(bits), seed, image.size)
    arr = _to_ycbcr_array(image)
    arr = _crop_to_multiple(arr, 2)
    Y = arr[:, :, 0].copy()

    coeffs = pywt.dwt2(Y, "haar")
    LL, (LH, HL, HH) = coeffs
    subband = HL  # mid-energy subband: enough structure to survive requant, less visible than LL edits
    sh, sw = subband.shape
    # operate on disjoint 2x2 cells within the subband, comparing two
    # diagonal cells' mean values (same sign-of-difference idea as DCT_PAIR)
    cell = 2
    ch, cw = sh // cell, sw // cell
    num_cells = ch * cw
    logger.debug("embed_dwt: HL subband %dx%d, %d cells (%dx%d grid)", sw, sh, num_cells, cw, ch)

    order = _block_order(seed, num_cells, len(bits), DWT_REDUNDANCY)
    used = 0
    for bit_i, bit in enumerate(bits):
        target_sign = 1.0 if bit else -1.0
        shifts_applied = 0
        for cell_idx in order[bit_i]:
            cy, cx = divmod(int(cell_idx), cw)
            y0, x0 = cy * cell, cx * cell
            block = subband[y0:y0 + cell, x0:x0 + cell]
            a = block[0, 0]
            b = block[cell - 1, cell - 1]
            diff = a - b
            if target_sign * diff < DWT_DELTA / 2:
                shift = (DWT_DELTA / 2 - target_sign * diff) / 2
                block[0, 0] += target_sign * shift
                block[cell - 1, cell - 1] -= target_sign * shift
                shifts_applied += 1
            subband[y0:y0 + cell, x0:x0 + cell] = block
            used += 1
        logger.debug("embed_dwt: bit[%d]=%d written to %d cells (%d needed coefficient adjustment)",
                     bit_i, bit, len(order[bit_i]), shifts_applied)

    Y_new = pywt.idwt2((LL, (LH, subband, HH)), "haar")
    Y_new = Y_new[: Y.shape[0], : Y.shape[1]]
    arr[:, :, 0] = np.clip(Y_new, 0, 255)
    out_arr = np.clip(arr, 0, 255).astype(np.uint8)
    out = Image.fromarray(out_arr, "YCbCr").convert("RGB")
    report = SlotReport("dwt_pair", len(bits) * DWT_REDUNDANCY, used, len(bits))
    logger.info("embed_dwt: complete, %d/%d slots used", used, len(bits) * DWT_REDUNDANCY)
    return out, report


def extract_dwt(image: Image.Image, n_bits: int, seed: int) -> list[int]:
    bits, _conf = extract_dwt_with_confidence(image, n_bits, seed)
    return bits


def extract_dwt_with_confidence(image: Image.Image, n_bits: int, seed: int) -> tuple[list[int], list[float]]:
    if pywt is None:
        logger.error("extract_dwt_with_confidence: pywavelets not installed")
        raise RuntimeError("pywavelets is required for the dwt_pair technique (pip install pywavelets)")
    logger.info("extract_dwt_with_confidence: n_bits=%d seed=%d image size=%s", n_bits, seed, image.size)
    arr = _to_ycbcr_array(image)
    arr = _crop_to_multiple(arr, 2)
    Y = arr[:, :, 0]
    _LL, (_LH, HL, _HH) = pywt.dwt2(Y, "haar")
    subband = HL
    sh, sw = subband.shape
    cell = 2
    ch, cw = sh // cell, sw // cell
    num_cells = ch * cw
    logger.debug("extract_dwt_with_confidence: HL subband %dx%d, %d cells (%dx%d grid)", sw, sh, num_cells, cw, ch)

    order = _block_order(seed, num_cells, n_bits, DWT_REDUNDANCY)
    bits = []
    confidences = []
    for bit_i in range(n_bits):
        votes = []
        for cell_idx in order[bit_i]:
            cy, cx = divmod(int(cell_idx), cw)
            y0, x0 = cy * cell, cx * cell
            block = subband[y0:y0 + cell, x0:x0 + cell]
            diff = block[0, 0] - block[cell - 1, cell - 1]
            votes.append(1 if diff > 0 else 0)
        ones = sum(votes)
        bit_value = 1 if ones >= len(votes) / 2 else 0
        confidence = abs(ones - len(votes) / 2) / (len(votes) / 2)
        bits.append(bit_value)
        confidences.append(confidence)
        logger.debug("extract_dwt_with_confidence: bit[%d] votes=%s -> %d (confidence=%.2f)",
                     bit_i, votes, bit_value, confidence)
    logger.info("extract_dwt_with_confidence: complete, avg confidence=%.3f",
                sum(confidences) / len(confidences) if confidences else 0.0)
    return bits, confidences


# ---------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------

ALL_TECHNIQUES = ("dct_pair", "dwt_pair")


def embed_image(input_path: str, output_path: str, bits: list[int], techniques: list[str],
                 seed: int, jpeg_quality: int = 92) -> dict:
    for t in techniques:
        if t not in ALL_TECHNIQUES:
            raise ValueError(f"Unknown image technique '{t}'. Choose from {ALL_TECHNIQUES}")

    logger.info("embed_image: input=%s output=%s bits=%d techniques=%s seed=%d",
                input_path, output_path, len(bits), techniques, seed)
    image = Image.open(input_path)
    reports = []
    current = image
    for t in techniques:
        if t == "dct_pair":
            current, report = embed_dct(current, bits, seed)
        elif t == "dwt_pair":
            current, report = embed_dwt(current, bits, seed)
        reports.append(report)

    save_kwargs = {}
    fmt = (output_path.rsplit(".", 1)[-1] or "png").lower()
    if fmt in ("jpg", "jpeg"):
        save_kwargs = {"quality": jpeg_quality, "subsampling": 0}
        logger.debug("embed_image: saving as JPEG quality=%d subsampling=0", jpeg_quality)
    current.save(output_path, **save_kwargs)
    logger.info("embed_image: saved %s", output_path)

    return {
        "techniques": techniques,
        "reports": [(r.technique, r.slots_available, r.slots_used, r.capacity_bits) for r in reports],
        "bits_needed": len(bits),
    }


def extract_image_channel(input_path: str, n_bits: int, technique: str, seed: int) -> tuple[list[int], list[float]]:
    logger.debug("extract_image_channel: input=%s n_bits=%d technique=%s seed=%d", input_path, n_bits, technique, seed)
    image = Image.open(input_path)
    if technique == "dct_pair":
        return extract_dct_with_confidence(image, n_bits, seed)
    elif technique == "dwt_pair":
        return extract_dwt_with_confidence(image, n_bits, seed)
    raise ValueError(f"Unknown image technique '{technique}'")
