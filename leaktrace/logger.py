"""
leaktrace.logger
=================
Persistent generation log (SQLite). Every time a protected copy is
generated for a recipient, we record enough information to later match
a leaked file back to them WITHOUT needing to keep the actual output
files around forever (though we do keep hashes + technique metadata).

Schema
------
campaigns(campaign_id PK, source_file, media_type, created_at)
recipients(campaign_id, recipient_id, name, email, note, PRIMARY KEY(campaign_id, recipient_id))
generations(
    id PK,
    campaign_id, recipient_id,
    output_path,
    output_sha256,
    techniques_used   -- JSON list, e.g. ["synonym","whitespace"]
    codec_profile,
    created_at
)

The log is intentionally boring/relational rather than clever — this is
the piece of the system that has to be trustworthy under audit, so it's
plain SQLite with explicit columns, not a pickle blob.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

from leaktrace.logging_config import get_logger

logger = get_logger("db")

DEFAULT_DB_PATH = Path.home() / ".leaktrace" / "leaktrace.db"


SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns (
    campaign_id   TEXT PRIMARY KEY,
    source_file   TEXT NOT NULL,
    media_type    TEXT NOT NULL,
    created_at    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS recipients (
    campaign_id   TEXT NOT NULL,
    recipient_id  INTEGER NOT NULL,
    name          TEXT NOT NULL,
    email         TEXT,
    note          TEXT,
    PRIMARY KEY (campaign_id, recipient_id),
    FOREIGN KEY (campaign_id) REFERENCES campaigns(campaign_id)
);

CREATE TABLE IF NOT EXISTS generations (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id    TEXT NOT NULL,
    recipient_id   INTEGER NOT NULL,
    output_path    TEXT NOT NULL,
    output_sha256  TEXT NOT NULL,
    techniques     TEXT NOT NULL,   -- JSON list
    codec_profile  TEXT NOT NULL,
    seed_hex       TEXT,            -- per-recipient PRNG seed, if applicable (images)
    created_at     REAL NOT NULL,
    FOREIGN KEY (campaign_id) REFERENCES campaigns(campaign_id)
);

CREATE INDEX IF NOT EXISTS idx_gen_campaign ON generations(campaign_id);
CREATE INDEX IF NOT EXISTS idx_gen_hash ON generations(output_sha256);
"""


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class GenerationRecord:
    id: int
    campaign_id: str
    recipient_id: int
    output_path: str
    output_sha256: str
    techniques: list[str]
    codec_profile: str
    seed_hex: Optional[str]
    created_at: float


class LeakLog:
    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = db_path or DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        logger.debug("LeakLog opening database at %s", self.db_path)
        self._init_db()

    def _init_db(self):
        with self._conn() as conn:
            conn.executescript(SCHEMA)
        logger.debug("LeakLog schema ensured at %s", self.db_path)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # --- writes -----------------------------------------------------

    def record_campaign(self, campaign) -> None:
        logger.info("record_campaign: campaign_id=%s media_type=%s source_file=%s recipients=%d",
                    campaign.campaign_id, campaign.media_type, campaign.source_file, len(campaign.recipients))
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO campaigns (campaign_id, source_file, media_type, created_at) "
                "VALUES (?, ?, ?, ?)",
                (campaign.campaign_id, campaign.source_file, campaign.media_type, time.time()),
            )
            for r in campaign.recipients:
                logger.debug("record_campaign: writing recipient row id=%d name=%r", r.recipient_id, r.name)
                conn.execute(
                    "INSERT OR REPLACE INTO recipients (campaign_id, recipient_id, name, email, note) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (campaign.campaign_id, r.recipient_id, r.name, r.email, r.note),
                )

    def record_generation(self, campaign_id: str, recipient_id: int, output_path: str,
                           techniques: list[str], codec_profile: str,
                           seed_hex: Optional[str] = None) -> int:
        digest = sha256_file(output_path)
        logger.debug("record_generation: campaign_id=%s recipient_id=%d output_path=%s sha256=%s techniques=%s profile=%s seed=%s",
                     campaign_id, recipient_id, output_path, digest, techniques, codec_profile, seed_hex)
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO generations "
                "(campaign_id, recipient_id, output_path, output_sha256, techniques, codec_profile, seed_hex, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (campaign_id, recipient_id, output_path, digest, json.dumps(techniques),
                 codec_profile, seed_hex, time.time()),
            )
            logger.debug("record_generation: inserted row id=%d", cur.lastrowid)
            return cur.lastrowid

    # --- reads --------------------------------------------------------

    def get_recipient_name(self, campaign_id: str, recipient_id: int) -> Optional[str]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT name, email FROM recipients WHERE campaign_id=? AND recipient_id=?",
                (campaign_id, recipient_id),
            ).fetchone()
            if not row:
                logger.debug("get_recipient_name: no row for campaign_id=%s recipient_id=%d", campaign_id, recipient_id)
                return None
            name = row["name"] + (f" <{row['email']}>" if row["email"] else "")
            logger.debug("get_recipient_name: campaign_id=%s recipient_id=%d -> %r", campaign_id, recipient_id, name)
            return name

    def find_by_hash(self, sha256_hex: str) -> Optional[GenerationRecord]:
        """Exact-match lookup — catches the case where the leaked file is
        byte-identical to something we generated (untouched forward)."""
        logger.debug("find_by_hash: looking up sha256=%s", sha256_hex)
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM generations WHERE output_sha256=? ORDER BY created_at DESC LIMIT 1",
                (sha256_hex,),
            ).fetchone()
            if not row:
                logger.debug("find_by_hash: no exact match for sha256=%s", sha256_hex)
                return None
            record = self._row_to_record(row)
            logger.info("find_by_hash: EXACT MATCH sha256=%s -> campaign_id=%s recipient_id=%d",
                        sha256_hex, record.campaign_id, record.recipient_id)
            return record

    def get_generations_for_campaign(self, campaign_id: str) -> list[GenerationRecord]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM generations WHERE campaign_id=? ORDER BY recipient_id",
                (campaign_id,),
            ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def list_campaigns(self) -> list[sqlite3.Row]:
        with self._conn() as conn:
            return conn.execute(
                "SELECT * FROM campaigns ORDER BY created_at DESC"
            ).fetchall()

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> GenerationRecord:
        return GenerationRecord(
            id=row["id"],
            campaign_id=row["campaign_id"],
            recipient_id=row["recipient_id"],
            output_path=row["output_path"],
            output_sha256=row["output_sha256"],
            techniques=json.loads(row["techniques"]),
            codec_profile=row["codec_profile"],
            seed_hex=row["seed_hex"],
            created_at=row["created_at"],
        )
