"""
leaktrace.ecc
=============
Error-correction wrapper around recipient IDs.

Why this exists:
    Every embedding technique in this toolkit is lossy in the real world —
    JPEG re-compression flips DCT coefficients, copy-pasted text loses
    zero-width characters, screenshots destroy sub-pixel whitespace shifts.
    If we embedded a raw integer ID and a handful of bits got corrupted,
    we'd recover garbage and misattribute a leak (worst possible outcome
    for a forensic tool).

    Reed-Solomon operates over bytes (GF(256)) and can correct up to
    `nsym // 2` corrupted bytes in a codeword of length k + nsym. We wrap
    every recipient ID in RS parity bytes before it ever touches an
    embedder, and strip/correct it on the way out.

Codeword layout:
    [ 2 bytes: recipient ID (big-endian uint16, supports 0-65535 recipients) ]
    [ 1 byte : CRC-8 of the ID, extra sanity check independent of RS      ]
    [ N bytes: Reed-Solomon parity ]

    Total default codeword: 3 data bytes + 10 parity bytes = 13 bytes = 104 bits.
    That's a lot of bits for something like whitespace-steganography, so
    engines are free to request a `compact` profile (fewer parity bytes)
    when their channel capacity is small, trading correction strength for
    payload size. See `CODEC_PROFILES`.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Optional

from reedsolo import RSCodec, ReedSolomonError

from leaktrace.logging_config import get_logger

logger = get_logger("ecc")


def _crc8(data: bytes) -> int:
    """Simple CRC-8 (poly 0x07) — independent sanity check on top of RS."""
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ 0x07) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return crc


# Named profiles: (parity_bytes). Data is always 3 bytes (id + crc8).
CODEC_PROFILES = {
    "robust": 10,   # 13-byte codeword, corrects up to 5 corrupted bytes. Images.
    "standard": 6,  # 9-byte codeword, corrects up to 3 corrupted bytes. Default.
    "compact": 3,   # 6-byte codeword, corrects up to 1 corrupted byte. Low-capacity channels
                    # like whitespace/zero-width text stego where every extra bit costs
                    # visual risk.
}


class RecipientCodecError(Exception):
    pass


@dataclass
class DecodedID:
    recipient_id: int
    corrected_errors: int  # how many byte errors RS had to fix (0 = clean)
    crc_ok: bool


class RecipientCodec:
    """Encodes a recipient_id (0-65535) into a robust byte codeword, and back."""

    def __init__(self, profile: str = "standard"):
        if profile not in CODEC_PROFILES:
            raise ValueError(f"Unknown profile '{profile}'. Choose from {list(CODEC_PROFILES)}")
        self.profile = profile
        self.nsym = CODEC_PROFILES[profile]
        self.rsc = RSCodec(self.nsym)
        logger.debug("RecipientCodec initialized: profile=%s nsym=%d codeword_length_bytes=%d codeword_length_bits=%d "
                     "(corrects up to %d blind errors or %d erasures)",
                     profile, self.nsym, self.codeword_length_bytes, self.codeword_length_bytes * 8,
                     self.nsym // 2, self.nsym)

    @property
    def codeword_length_bytes(self) -> int:
        return 3 + self.nsym

    @property
    def codeword_length_bits(self) -> int:
        return self.codeword_length_bytes * 8

    def encode(self, recipient_id: int) -> bytes:
        if not (0 <= recipient_id <= 0xFFFF):
            raise RecipientCodecError("recipient_id must fit in uint16 (0-65535)")
        payload = struct.pack(">H", recipient_id)  # 2 bytes
        payload += bytes([_crc8(payload)])          # +1 byte crc8 = 3 bytes
        codeword = bytes(self.rsc.encode(payload))
        logger.debug("encode(recipient_id=%d) -> payload=%s codeword=%s (%d bytes)",
                     recipient_id, payload.hex(), codeword.hex(), len(codeword))
        return codeword

    def decode(self, codeword: bytes) -> Optional[DecodedID]:
        """
        Attempt to recover the recipient ID from a (possibly corrupted)
        codeword. Returns None if RS determines the codeword is too
        damaged to trust. Never raises on bad input during normal
        forensic use — a leaked file may be embedded with the wrong
        profile length entirely.
        """
        if len(codeword) != self.codeword_length_bytes:
            logger.debug("decode: length mismatch (got %d bytes, expected %d) -> None",
                         len(codeword), self.codeword_length_bytes)
            return None
        try:
            decoded_msg, decoded_full, errata_pos = self.rsc.decode(bytes(codeword))
        except ReedSolomonError as e:
            logger.debug("decode: ReedSolomonError on codeword=%s -> None (%s)", codeword.hex(), e)
            return None
        except Exception as e:
            logger.debug("decode: unexpected exception on codeword=%s -> None (%s)", codeword.hex(), e)
            return None

        payload = bytes(decoded_msg)
        if len(payload) != 3:
            logger.debug("decode: unexpected payload length %d -> None", len(payload))
            return None
        rid = struct.unpack(">H", payload[:2])[0]
        crc_ok = _crc8(payload[:2]) == payload[2]
        result = DecodedID(
            recipient_id=rid,
            corrected_errors=len(errata_pos) if errata_pos else 0,
            crc_ok=crc_ok,
        )
        logger.debug("decode: codeword=%s -> %s (errata_pos=%s)", codeword.hex(), result, errata_pos)
        return result

    # --- bit-level helpers, used by engines that embed bit-by-bit --------

    def encode_bits(self, recipient_id: int) -> list[int]:
        """Return codeword as a flat list of 0/1 ints, MSB first per byte."""
        cw = self.encode(recipient_id)
        bits = []
        for byte in cw:
            for i in range(7, -1, -1):
                bits.append((byte >> i) & 1)
        return bits

    def decode_bits(self, bits: list[int]) -> Optional[DecodedID]:
        """Decode a fully-known bit list (no unknown positions). If some
        positions are unknown, use decode_bits_with_erasures instead —
        it can correct significantly more missing bits than this method
        could correct *wrong* bits, because Reed-Solomon's correction
        budget is `nsym` erasures (known-bad, unknown-value positions)
        vs only `nsym // 2` unlocated errors (values that are simply
        wrong, with no hint as to which)."""
        if len(bits) != self.codeword_length_bits:
            logger.debug("decode_bits: length mismatch (got %d bits, expected %d) -> None",
                         len(bits), self.codeword_length_bits)
            return None
        by = bytearray(self.codeword_length_bytes)
        for i, bit in enumerate(bits):
            if bit:
                by[i // 8] |= (1 << (7 - (i % 8)))
        logger.debug("decode_bits: reconstructed codeword=%s from %d bits", bytes(by).hex(), len(bits))
        return self.decode(bytes(by))

    def decode_bits_with_erasures(self, bits: list[Optional[int]]) -> Optional[DecodedID]:
        """
        Like decode_bits, but positions may be None ("this channel
        never found this bit" — e.g. the paragraph it lived in got
        deleted from the leaked copy) rather than a wrong guess.

        This matters a lot in practice: a channel that recovers 67 of
        72 bits with those 5 positions correctly flagged as unknown can
        often still be decoded, because Reed-Solomon corrects up to
        `nsym` ERASURES (known missing, any value) but only `nsym // 2`
        blind ERRORS (wrong value, unknown which). Treating "missing"
        the same as "guess 0 and hope RS's blind error correction
        catches it" — which is what naive decode_bits would do if you
        filled gaps with an arbitrary placeholder — wastes most of that
        budget. Marking them as erasures uses the full budget instead.
        """
        if len(bits) != self.codeword_length_bits:
            logger.debug("decode_bits_with_erasures: length mismatch (got %d bits, expected %d) -> None",
                         len(bits), self.codeword_length_bits)
            return None

        by = bytearray(self.codeword_length_bytes)
        erasure_bytes: set[int] = set()
        for i, bit in enumerate(bits):
            byte_i = i // 8
            if bit is None:
                erasure_bytes.add(byte_i)
                continue  # leave that bit as 0 in the placeholder byte
            if bit:
                by[byte_i] |= (1 << (7 - (i % 8)))

        erase_pos = sorted(erasure_bytes)
        logger.debug("decode_bits_with_erasures: %d/%d bits unknown -> erasure byte positions=%s (budget=%d)",
                     bits.count(None), len(bits), erase_pos, self.nsym)
        try:
            decoded_msg, decoded_full, errata_pos = self.rsc.decode(
                bytes(by), erase_pos=erase_pos
            )
        except ReedSolomonError as e:
            logger.debug("decode_bits_with_erasures: ReedSolomonError -> None (%s)", e)
            return None
        except Exception as e:
            logger.debug("decode_bits_with_erasures: unexpected exception -> None (%s)", e)
            return None

        payload = bytes(decoded_msg)
        if len(payload) != 3:
            logger.debug("decode_bits_with_erasures: unexpected payload length %d -> None", len(payload))
            return None
        rid = struct.unpack(">H", payload[:2])[0]
        crc_ok = _crc8(payload[:2]) == payload[2]
        result = DecodedID(
            recipient_id=rid,
            corrected_errors=len(errata_pos) if errata_pos else 0,
            crc_ok=crc_ok,
        )
        logger.debug("decode_bits_with_erasures: -> %s (errata_pos=%s)", result, errata_pos)
        return result

