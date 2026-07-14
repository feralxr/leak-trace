"""
leaktrace.idgen
===============
Turns a human-facing recipient list into stable numeric IDs for a
"campaign" (one protected document/image distributed to N people).

A campaign is identified by a campaign_id (short random hex string).
Recipient IDs are small integers (0..65535) assigned in the order the
recipient list was given, scoped to that campaign — so the same person
can be recipient #0 in one campaign and recipient #3 in another. This
keeps the numeric ID space small (fits in our 2-byte codeword) and
avoids ever encoding PII directly into the file.
"""

from __future__ import annotations

import secrets
import string
from dataclasses import dataclass, field
from typing import Optional


def new_campaign_id() -> str:
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(10))


@dataclass
class Recipient:
    recipient_id: int
    name: str
    email: Optional[str] = None
    note: Optional[str] = None


@dataclass
class Campaign:
    campaign_id: str
    source_file: str
    media_type: str  # "docx" | "pdf" | "image"
    recipients: list[Recipient] = field(default_factory=list)

    @classmethod
    def create(cls, source_file: str, media_type: str, names: list[str],
               emails: Optional[list[Optional[str]]] = None) -> "Campaign":
        if len(names) == 0:
            raise ValueError("Recipient list is empty")
        if len(names) > 65536:
            raise ValueError("Too many recipients for a single 16-bit ID space (max 65536)")
        emails = emails or [None] * len(names)
        if len(emails) != len(names):
            raise ValueError("names and emails length mismatch")
        recipients = [
            Recipient(recipient_id=i, name=n, email=e)
            for i, (n, e) in enumerate(zip(names, emails))
        ]
        return cls(
            campaign_id=new_campaign_id(),
            source_file=source_file,
            media_type=media_type,
            recipients=recipients,
        )
