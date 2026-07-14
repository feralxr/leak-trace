# leaktrace

Forensic traitor-tracing watermarking for `.docx`, `.pdf`, and images.
Generate a per-recipient copy of a file with an invisible, robust
identifier embedded in the content itself (not metadata). If a copy
leaks, feed the leaked file back in and get the recipient it was
generated for — even if the leak was edited, recompressed, or
re-saved along the way.

Inspired by the same idea as printed wedding invitations with a guest's
name subtly encoded on every page: the identifying signal lives in the
*content*, so stripping metadata or taking a screenshot doesn't remove it.

## Install

```bash
cd leaktrace
pip install -e .
```

Requires Python 3.10+. Pulls in `python-docx`, `pymupdf`, `pillow`,
`numpy`, `scipy`, `reedsolo`, `pywavelets`.

## Quick start

```bash
# Generate a protected copy for each recipient
leaktrace generate \
  --input contract.docx \
  --recipients "Alice Smith, Bob Jones, Charlie Kim" \
  --output-dir ./protected \
  --codec-profile standard

# ... time passes, a copy leaks ...

leaktrace investigate \
  --leaked suspicious_copy.docx \
  --campaign <campaign-id-from-generate> \
  --codec-profile standard
```

`leaktrace generate` prints a **campaign ID** — save it. You need it to
investigate a leak later (it's also recorded in the log database, see
`leaktrace campaigns`).

Other commands: `leaktrace campaigns` (list all campaigns),
`leaktrace campaign-info <id>` (list every generated file + recipient
for a campaign).

### Logging

By default the CLI is quiet — you get its own printed output plus any
real warnings (e.g. a technique running out of capacity). Pass
`--logs` **before** the subcommand for intense debug-level logging of
every embed/extract decision, sent to stderr with timestamps:

```bash
leaktrace --logs investigate --leaked suspicious.docx --campaign <id>
```

This traces the full decision chain — exact-hash lookup, which
extraction path each channel used (anchored vs. plain), every
paragraph/span alignment match or miss against the master file, every
Reed-Solomon erasure-decode attempt and its result — useful for
auditing *why* a decode succeeded, failed, or disagreed with another
channel, not just what the final answer was.

## How it works

1. **Generate**: each recipient gets a small numeric ID, wrapped in a
   Reed-Solomon error-correcting codeword (so it survives some bit
   corruption from real-world file handling), and embedded into their
   copy using one or more *techniques* — format-specific ways of
   encoding bits into content that look identical to the human eye.
2. **Log**: every generation is recorded in a local SQLite database
   (`~/.leaktrace/leaktrace.db` by default) — recipient, file hash,
   techniques used, timestamp.
3. **Investigate**: feed in a leaked file. The tool tries every
   embedding channel independently, error-corrects each one, and
   reports which recipient(s) they agree on — showing its work rather
   than silently picking a winner.

## Techniques

### docx (4 techniques, all active by default)

| Technique | What it does | Survives | Doesn't survive |
|---|---|---|---|
| `synonym` | Swaps ~24 curated word pairs (e.g. "use"/"utilize") | Screenshots, OCR, retyping — the only technique that survives a *photo of a printed page* | The specific sentence being deleted |
| `whitespace` | One vs. two spaces after sentence-ending punctuation | Copy-paste into most editors | Whitespace-trimming cleanups |
| `zero_width` | Invisible Unicode joiner/non-joiner inside long words | Highest bit density | Copy-paste into plain text / most sanitizers |
| `layout` | Sub-visible character-spacing (kerning) shifts | Printing | Requires the original for comparison (not independently decodable) |

### PDF (3 techniques — **not 4**, see below)

| Technique | Notes |
|---|---|
| `whitespace` | Same idea as docx, adapted to PDF's span/redaction model |
| `zero_width` | Uses PDF invisible-text render mode + a real Unicode font (DejaVu Sans) — Base14 fonts (Helvetica etc.) don't have ZWJ/ZWNJ glyphs and silently draw a *visible* placeholder dot instead, which would defeat the purpose (found via testing, fixed) |
| `layout` | Sub-visible position shifts |
| ~~`synonym`~~ | **Deliberately disabled.** docx can swap a word and keep the exact original font because Word owns rendering. PDF fonts are frequently subsetted/embedded, so inserting a new word means falling back to an approximate Base14 font — a visible mismatch risk that's exactly the kind of artifact a forensic watermark can't have. The implementation is left in the code (commented out) for a future version with real font-subsetting-aware glyph insertion. |

### Images (2 techniques, both active by default)

| Technique | Domain | Notes |
|---|---|---|
| `dct_pair` | Block-DCT coefficient-pair (Zhao-Koch-style) | Primary channel — most robust to JPEG recompression |
| `dwt_pair` | Single-level Haar wavelet coefficient-pair | Independent second channel, different transform domain |

Both are **blind**: no original/reference image needed to decode — the
embedding *positions* are deterministic from the campaign ID, only the
*values* differ per recipient.

**Not included:** a trained neural encoder/decoder (StegaStamp-style),
which would add robustness against someone photographing a screen.
That needs training data, a GPU, and model-serving infra this offline
CLI tool doesn't have — a natural v2 upgrade once you have that infra;
the campaign/log/ECC layers underneath don't change either way.

## Measured robustness (tested, not assumed)

**Images**, 1200×900 test photo, "robust" ECC profile:
- JPEG re-save quality 95/85/70 → `dct_pair`: 0 bit errors, clean decode
- JPEG re-save quality 50 → decode fails (too much requantization)
- **Any resize** (even resized back to original dimensions) →
  decode fails. This is a fundamental limitation of block-based
  watermarking without scale-synchronization, not a tuning issue —
  doubling embedding strength was tested and didn't help, because
  resampling reconstructs the exact block content the scheme depends
  on, regardless of embedding strength within an imperceptible range.
  Fixing this properly needs Fourier-Mellin-domain embedding or a
  multi-scale search at extraction time — flagged as a v1.1 item.

**Documents** (docx/pdf): the real risk isn't corruption, it's
*structural edits* (a paragraph or line deleted before a bit's
position). A naive re-scan of the leaked file miscounts every bit
positioned after the edit, not just the ones in the deleted content —
measured at 23/72 bits corrupted from a single early paragraph
deletion in initial testing. **Fixed**: extraction aligns the leaked
document against the original master (always available via the
campaign record) using sequence alignment, so a deleted paragraph
becomes a clean, correctly-positioned erasure instead of desyncing
everything after it. Combined with Reed-Solomon erasure decoding
(which corrects far more *known-missing* bits than *unknown-wrong*
ones), this recovers cleanly through real edits — verified against
paragraph deletion (docx) and line redaction (PDF) in testing.

The `synonym` channel (docx) doesn't need this fix — it's
content-addressed (looks up specific words, not sequence position), so
it's naturally immune to reordering/deletion elsewhere in the document.

## Codec profiles (`--codec-profile`)

| Profile | Codeword length | Corrects (blind errors / known erasures) | Use for |
|---|---|---|---|
| `compact` | 48 bits | 1 byte / 3 bytes | Short documents, small images |
| `standard` (default) | 72 bits | 3 bytes / 6 bytes | Most documents |
| `robust` | 104 bits | 5 bytes / 10 bytes | Images, long documents |

Pick based on how much capacity your document/image actually has —
`generate` reports `slots_available` per technique so you can judge
this per document. A channel with less capacity than the profile needs
just won't fully carry the payload (reported honestly, not silently).

## Architecture

```
leaktrace/
  ecc.py            Reed-Solomon codeword encode/decode (+ erasure decoding)
  idgen.py          Campaign/recipient ID management
  logger.py         SQLite generation log
  align.py          Sequence alignment for edit-resilient extraction
  logging_config.py Central logging setup, wired to --logs
  docx_engine.py    4 docx techniques
  pdf_engine.py     3 active PDF techniques (+1 disabled, documented)
  image_engine.py   2 image techniques (DCT + DWT coefficient-pair)
  matcher.py        Orchestration: generate campaigns, investigate leaks
  cli.py            Command-line interface
```

Every technique module exposes `apply_*`/`embed_*` and `extract_*`
functions independently and is unit-testable without the CLI —
`matcher.py` is the only place that ties format engines to the log.

## Roadmap (v2+)

- GUI wrapper (this is v1, terminal-first by design)
- Scale-synchronized image embedding (survive resize)
- Neural encoder/decoder option for images (survive phone-photo-of-screen leaks)
- Font-subsetting-aware PDF synonym substitution
- Video support (explicitly out of scope for v1)
