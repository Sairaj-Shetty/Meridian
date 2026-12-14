"""Console helpers that keep CLI output from crashing on Windows code pages.

The CLIs print a few typographic characters (``—``, ``…``, ``✓``, ``⚠``) and gate reports use
status emoji. On a UTF-8 terminal those are fine. On Windows, when output is *redirected* (a pipe, a
file, CI job capture) Python encodes stdout with the legacy ANSI code page — ``cp1252`` in many
locales, ``cp850`` in others — where ``✓`` and the emoji are not representable. ``print`` then raises
``UnicodeEncodeError`` and the command fails for a purely cosmetic reason.

:func:`configure_stdio` reconfigures the standard streams with ``errors="replace"`` when — and only
when — their encoding is not already UTF-8. On POSIX and on a modern Windows console this is a no-op,
so output is unchanged there. Nothing is swallowed silently: an unrepresentable character becomes
``?`` in the log instead of aborting the command.
"""

from __future__ import annotations

import sys

#: Encodings that can already represent everything these CLIs print.
_UTF8_NAMES: frozenset[str] = frozenset({"utf8", "utf8mb4", "utf8sig"})


def configure_stdio() -> None:
    """Make ``stdout``/``stderr`` write lossily instead of raising on an unrepresentable character.

    Safe to call at any point, any number of times, and safe when the stream has been replaced by a
    test double that has no ``reconfigure`` (pytest's capture stream, for example).
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        encoding = (getattr(stream, "encoding", "") or "").lower().replace("-", "").replace("_", "")
        if encoding in _UTF8_NAMES:
            continue
        try:
            reconfigure(errors="replace")
        except (OSError, ValueError):  # pragma: no cover - a closed or unusual stream
            continue


__all__ = ["configure_stdio"]
