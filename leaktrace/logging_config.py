"""
leaktrace.logging_config
==========================
Central logging setup. Every module in this package pulls its logger
via `logging.getLogger("leaktrace.<module>")`, so a single call to
`configure_logging()` controls verbosity everywhere at once.

Default (no --logs flag): only WARNING and above reach the terminal —
normal usage stays quiet and just shows the CLI's own printed output.

With --logs: every logger in the package is bumped to DEBUG, and a
formatted handler is attached to stderr (kept separate from the CLI's
stdout output, but both still show up in a normal terminal). This is
deliberately "intense" — every embed/extract decision, every alignment
match, every ECC attempt, every file write — because the point of
--logs is auditability: for a forensic tool, being able to show exactly
why a decode succeeded or failed (which channel, which bytes were
corrected, which paragraph failed to align) matters more than a tidy
log.
"""

from __future__ import annotations

import logging
import sys

_PACKAGE_LOGGER_NAME = "leaktrace"
_configured = False


def configure_logging(intense: bool = False) -> None:
    global _configured

    root = logging.getLogger(_PACKAGE_LOGGER_NAME)
    root.setLevel(logging.DEBUG if intense else logging.WARNING)

    if _configured:
        # allow re-configuration (e.g. tests toggling --logs) without
        # stacking duplicate handlers
        for h in list(root.handlers):
            root.removeHandler(h)

    handler = logging.StreamHandler(sys.stderr)
    if intense:
        fmt = logging.Formatter(
            fmt="%(asctime)s.%(msecs)03d  %(levelname)-7s  %(name)-28s  %(message)s",
            datefmt="%H:%M:%S",
        )
    else:
        fmt = logging.Formatter(fmt="%(levelname)s  %(name)s  %(message)s")
    handler.setFormatter(fmt)
    root.addHandler(handler)
    root.propagate = False
    _configured = True


def get_logger(module_name: str) -> logging.Logger:
    return logging.getLogger(f"{_PACKAGE_LOGGER_NAME}.{module_name}")
