#!/usr/bin/env python3
"""
leaktrace CLI
=============
    leaktrace generate    --input FILE --recipients "A,B,C" --output-dir DIR
    leaktrace investigate --leaked FILE --campaign CAMPAIGN_ID
    leaktrace campaigns    [list all campaigns]
    leaktrace campaign-info CAMPAIGN_ID

Run `leaktrace <command> --help` for details on any command.

Pass --logs before the subcommand for intense debug-level logging of
every embed/extract decision, alignment match, and ECC attempt.
"""

from __future__ import annotations

import argparse
import csv
import datetime
import sys
from pathlib import Path

from leaktrace.idgen import Campaign
from leaktrace.logger import LeakLog, DEFAULT_DB_PATH
from leaktrace.matcher import (
    generate_campaign, investigate_leak, detect_media_type,
    DEFAULT_DOCX_TECHNIQUES, DEFAULT_PDF_TECHNIQUES, DEFAULT_IMAGE_TECHNIQUES,
)
from leaktrace.ecc import CODEC_PROFILES
from leaktrace.logging_config import configure_logging, get_logger

logger = get_logger("cli")


def _hr(char="─", width=70):
    print(char * width)


def _load_recipients(args) -> tuple[list[str], list[str]]:
    names: list[str] = []
    emails: list[str] = []
    if args.recipients:
        for entry in args.recipients.split(","):
            entry = entry.strip()
            if not entry:
                continue
            names.append(entry)
            emails.append(None)
    if args.recipients_file:
        path = Path(args.recipients_file)
        logger.debug("Reading recipients from CSV file %s", path)
        with open(path, newline="", encoding="utf-8") as f:
            reader = csv.reader(f)
            for row_num, row in enumerate(reader, start=1):
                if not row or not row[0].strip():
                    logger.debug("Skipping empty row %d in %s", row_num, path)
                    continue
                name = row[0].strip()
                email = row[1].strip() if len(row) > 1 and row[1].strip() else None
                names.append(name)
                emails.append(email)
                logger.debug("Row %d: name=%r email=%r", row_num, name, email)
    if not names:
        logger.error("No recipients resolved from --recipients or --recipients-file")
        print("Error: no recipients given. Use --recipients 'Alice,Bob' or --recipients-file recipients.csv", file=sys.stderr)
        sys.exit(1)
    return names, emails


def cmd_generate(args):
    logger.info("generate: input=%s recipients=%s recipients_file=%s output_dir=%s codec_profile=%s techniques=%s",
                args.input, args.recipients, args.recipients_file, args.output_dir, args.codec_profile, args.techniques)

    media_type = detect_media_type(args.input)
    logger.debug("detect_media_type(%r) -> %s", args.input, media_type)

    names, emails = _load_recipients(args)
    logger.info("Resolved %d recipients: %s", len(names), names)

    default_techniques = {
        "docx": DEFAULT_DOCX_TECHNIQUES,
        "pdf": DEFAULT_PDF_TECHNIQUES,
        "image": DEFAULT_IMAGE_TECHNIQUES,
    }[media_type]
    techniques = args.techniques.split(",") if args.techniques else default_techniques
    techniques = [t.strip() for t in techniques if t.strip()]
    logger.debug("Active techniques for media_type=%s: %s (default was %s)", media_type, techniques, default_techniques)

    campaign = Campaign.create(args.input, media_type, names, emails)
    logger.info("Campaign created: campaign_id=%s media_type=%s source_file=%s recipient_count=%d",
                campaign.campaign_id, media_type, args.input, len(names))
    for r in campaign.recipients:
        logger.debug("  recipient assignment: id=%d name=%r email=%r", r.recipient_id, r.name, r.email)

    db_path = Path(args.db) if args.db else None
    logger.debug("Opening generation log at %s", db_path or f"default ({DEFAULT_DB_PATH})")
    leak_log = LeakLog(db_path=db_path)
    logger.debug("Log database ready at %s", leak_log.db_path)

    print(f"Campaign {campaign.campaign_id}  ({media_type}, {len(names)} recipients, "
          f"codec profile '{args.codec_profile}', techniques: {', '.join(techniques)})")
    _hr()

    logger.info("Starting per-recipient generation (codec_profile=%s)", args.codec_profile)
    results = generate_campaign(campaign, leak_log, args.output_dir, techniques, args.codec_profile)
    logger.info("Generation finished: %d files written to %s", len(results), args.output_dir)

    for r in results:
        logger.debug("Recipient #%d (%s) -> %s | fully_embedded=%s | reports=%s",
                      r.recipient_id, r.recipient_name, r.output_path, r.fully_embedded, r.detail["reports"])
        status = ""
        if r.fully_embedded is False:
            status = "  [partial capacity — see report below; still usable, just lower redundancy]"
        elif r.fully_embedded is True:
            status = "  [fully embedded across all techniques]"
        print(f"  #{r.recipient_id:<4} {r.recipient_name:<24} -> {r.output_path}{status}")
        for row in r.detail["reports"]:
            if len(row) == 4:
                technique, avail, used, cap = row
                print(f"        {technique:<12} slots_available={avail:<6} slots_used={used:<6} capacity_bits={cap}")
            else:
                technique, avail, used = row
                print(f"        {technique:<12} slots_available={avail:<6} slots_used={used}")
    _hr()
    print(f"Done. {len(results)} files written to {args.output_dir}/")
    print(f"Log: {leak_log.db_path}")
    print(f"Campaign ID (save this — you need it to investigate a leak): {campaign.campaign_id}")


def cmd_investigate(args):
    logger.info("investigate: leaked=%s campaign=%s codec_profile=%s techniques=%s",
                args.leaked, args.campaign, args.codec_profile, args.techniques)

    db_path = Path(args.db) if args.db else None
    logger.debug("Opening generation log at %s", db_path or f"default ({DEFAULT_DB_PATH})")
    leak_log = LeakLog(db_path=db_path)

    requested_techniques = args.techniques.split(",") if args.techniques else None
    logger.debug("Requested technique override: %s", requested_techniques or "(use all defaults for detected media type)")

    result = investigate_leak(args.leaked, leak_log, args.campaign, args.codec_profile, requested_techniques)

    logger.info("Investigation complete: exact_hash_match=%s best_guess_technique=%s recipient_name=%s",
                bool(result.exact_hash_match), result.best_guess_technique, result.recipient_name)
    for c in result.channel_results:
        logger.debug("Channel result: technique=%s decoded=%s note=%r raw_bits=%s",
                      c.technique, c.decoded, c.note, c.raw_bits)

    print(f"Investigating: {result.leaked_file}")
    print(f"Against campaign: {result.campaign_id}")
    _hr()

    if result.exact_hash_match:
        m = result.exact_hash_match
        print(f"EXACT HASH MATCH — this file is byte-identical to a generated copy.")
        print(f"  recipient_id: {m['recipient_id']}")
        print(f"  originally written to: {m['output_path']}")
        _hr()

    print("Per-channel results:")
    for c in result.channel_results:
        status = f"recipient_id={c.decoded.recipient_id}" if c.decoded else "no decode"
        print(f"  {c.technique:<12} {status:<22} {c.note}")
    _hr()

    if result.recipient_name:
        print(f"BEST GUESS: {result.recipient_name}")
        print(f"  via: {result.best_guess_technique}")
        print(f"  {result.confidence_note}")
    else:
        print("NO CONFIDENT MATCH FOUND.")
        print(f"  {result.confidence_note}")
        print("  This can mean: wrong --campaign or --codec-profile, the file isn't from this")
        print("  tool at all, or the leaked copy is too heavily transformed/edited for any")
        print("  channel to recover cleanly.")


def cmd_campaigns(args):
    logger.info("campaigns: listing all recorded campaigns")
    db_path = Path(args.db) if args.db else None
    leak_log = LeakLog(db_path=db_path)
    campaigns = leak_log.list_campaigns()
    logger.debug("Found %d campaigns in %s", len(campaigns), leak_log.db_path)
    if not campaigns:
        print("No campaigns recorded yet.")
        return
    print(f"{'campaign_id':<14} {'media_type':<8} {'source_file':<40} {'created_at'}")
    _hr()
    for c in campaigns:
        ts = datetime.datetime.fromtimestamp(c["created_at"]).strftime("%Y-%m-%d %H:%M")
        logger.debug("Campaign row: %s", dict(c))
        print(f"{c['campaign_id']:<14} {c['media_type']:<8} {c['source_file']:<40} {ts}")


def cmd_campaign_info(args):
    logger.info("campaign-info: campaign_id=%s", args.campaign_id)
    db_path = Path(args.db) if args.db else None
    leak_log = LeakLog(db_path=db_path)
    gens = leak_log.get_generations_for_campaign(args.campaign_id)
    logger.debug("Found %d generation records for campaign %s", len(gens), args.campaign_id)
    if not gens:
        print(f"No generations found for campaign {args.campaign_id}")
        return
    print(f"Campaign: {args.campaign_id}")
    _hr()
    for g in gens:
        name = leak_log.get_recipient_name(args.campaign_id, g.recipient_id) or "?"
        logger.debug("Generation record: id=%d recipient_id=%d sha256=%s techniques=%s profile=%s",
                      g.id, g.recipient_id, g.output_sha256, g.techniques, g.codec_profile)
        print(f"  #{g.recipient_id:<4} {name:<24} {g.output_path}")
        print(f"        sha256={g.output_sha256[:16]}...  techniques={g.techniques}  profile={g.codec_profile}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="leaktrace",
        description="Forensic traitor-tracing watermarking for docx, pdf, and images.",
    )
    p.add_argument("--db", help=f"Path to the generation log database (default: {DEFAULT_DB_PATH})")
    p.add_argument("--logs", action="store_true",
                    help="Show intense debug-level logging in the terminal (every embed/extract "
                         "decision, alignment match, and ECC attempt) — useful for auditing why a "
                         "decode succeeded or failed.")
    sub = p.add_subparsers(dest="command", required=True)

    g = sub.add_parser("generate", help="Generate a per-recipient protected copy for each name in a list")
    g.add_argument("--input", required=True, help="Path to the master .docx/.pdf/image file")
    g.add_argument("--recipients", help="Comma-separated recipient names, e.g. 'Alice Smith,Bob Jones'")
    g.add_argument("--recipients-file", help="CSV file: name[,email] per line")
    g.add_argument("--output-dir", default="./leaktrace_output", help="Where to write protected copies")
    g.add_argument("--techniques", help="Comma-separated technique names (default: all available for this format)")
    g.add_argument("--codec-profile", default="standard", choices=list(CODEC_PROFILES),
                    help="ECC strength: robust (images/long docs), standard (default), compact (short docs, weaker correction)")
    g.set_defaults(func=cmd_generate)

    i = sub.add_parser("investigate", help="Identify which recipient a leaked file came from")
    i.add_argument("--leaked", required=True, help="Path to the suspected leaked file")
    i.add_argument("--campaign", required=True, help="Campaign ID (printed by `generate`, or see `leaktrace campaigns`)")
    i.add_argument("--codec-profile", default="standard", choices=list(CODEC_PROFILES),
                    help="Must match the profile used in `generate` for this campaign")
    i.add_argument("--techniques", help="Comma-separated technique names to try (default: all available for this format)")
    i.set_defaults(func=cmd_investigate)

    c = sub.add_parser("campaigns", help="List all recorded campaigns")
    c.set_defaults(func=cmd_campaigns)

    ci = sub.add_parser("campaign-info", help="Show all generated files/recipients for a campaign")
    ci.add_argument("campaign_id")
    ci.set_defaults(func=cmd_campaign_info)

    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(intense=args.logs)
    logger.debug("leaktrace invoked: command=%s db=%s logs=%s argv=%s",
                 args.command, args.db, args.logs, argv or sys.argv[1:])
    try:
        args.func(args)
        logger.debug("Command '%s' completed successfully", args.command)
    except Exception as e:
        logger.exception("Command '%s' failed with an unhandled exception", args.command)
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
