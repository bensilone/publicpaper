"""Undo UTF-8 text that was decoded as Latin-1, and prefer UTF-8 when parsing XML.

A minus sign U+2212 is the UTF-8 bytes E2 88 92. Read as Latin-1 those bytes
become the three characters â, \\x88, \\x92. The repair encodes back to Latin-1
and decodes as UTF-8, and it runs only when both steps succeed. A second run
finds a real minus, which does not fit in Latin-1, and leaves the text alone.
"""

from __future__ import annotations

import re

_ENCODING = re.compile(br"""encoding\s*=\s*(['"])([^'"]+)\1""", re.I)


def repair_latin1_utf8(text: str) -> str | None:
    """Return the repaired string, or None when the round trip does not apply."""
    if not text:
        return None
    try:
        raw = text.encode("latin-1")
    except UnicodeEncodeError:
        return None
    try:
        fixed = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if fixed == text:
        return None
    return fixed


def _repair_partial(text: str) -> str:
    """NBSP mojibake and a leftover lead byte after the rest was stripped.

    Â + NBSP is U+00A0 read as Latin-1. Â before whitespace, including after a
    digit ("1Â h") or before a special space, is that byte after the NBSP
    was turned into a space. Â before a letter stays. A lone â between letters
    (GCâMS) or after a number (1.74 â) is an en dash whose continuation
    bytes were dropped. Complete three-byte sequences are left for the
    Latin-1 round trip.
    """
    text = text.replace("\u00c2\u00a0", " ")
    text = text.replace("\u00a0", " ")
    # Â before whitespace is the C2 byte of a NBSP, including "1Â h" and Â
    # before a narrow or thin space. A special space becomes an ordinary
    # space. A line break stays. Â before a letter (Âge) stays.
    def _keep_break(match: re.Match[str]) -> str:
        space = match.group(1)
        if space in {" ", "\n", "\r", "\t", "\f", "\v"}:
            return space
        return " "

    text = re.sub(r"\u00c2(\s)", _keep_break, text)
    text = re.sub(r"(?<!\S)\u00c2(?!\S)", "", text)
    text = re.sub(r"(?<=\|)\u00c2(?=\|)", "", text)
    text = re.sub(r"(?<=[A-Za-z0-9])\u00e2(?=[A-Za-z0-9])", "-", text)
    text = re.sub(r"(?<=\d) ?\u00e2(?![\u0080-\u00bf])", "", text)
    return text


def repair_cp1252_utf8(text: str) -> str | None:
    """UTF-8 read as cp1252, such as childrenâ€™s, humanâ€“machine, and Î³.

    A string that is already Unicode does not survive the round trip.
    """
    if not text or not any(mark in text for mark in ("â", "Ã", "Â", "Î")):
        return None
    try:
        fixed = text.encode("cp1252").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return None
    if fixed == text:
        return None
    return fixed


def repair_text(text: str) -> str:
    """Repair mojibake. A second call returns the same string."""
    current = repair_cp1252_utf8(text) or repair_latin1_utf8(text) or text
    try:
        import ftfy

        current = ftfy.fix_text(current)
    except Exception:
        pass
    # A cp1252 en dash is â € “. If the third character was dropped, â€ remains.
    current = current.replace("\u00e2\u20ac", "–")
    current = _repair_partial(current)
    return current.replace("\u00a0", " ")


def repaired_or_none(text: str) -> str | None:
    """None when repair would not change the text. A second call stays None."""
    fixed = repair_text(text)
    if fixed == text:
        return None
    return fixed


def prepare_xml_bytes(payload: bytes) -> bytes:
    """Parse UTF-8 bytes as UTF-8 even when the declaration says Latin-1.

    Publishers sometimes label a UTF-8 file as ISO-8859-1. ElementTree then
    decodes the minus, the en dash, and Greek letters as mojibake. When the
    bytes are valid UTF-8, the declaration is rewritten before the parse.
    """
    if not payload:
        return payload
    match = _ENCODING.search(payload[:400])
    if match is None:
        return payload
    declared = match.group(2).decode("ascii", "ignore").lower().replace("_", "-")
    if declared in {"utf-8", "utf8"}:
        return payload
    try:
        payload.decode("utf-8")
    except UnicodeDecodeError:
        return payload
    return payload[: match.start(2)] + b"UTF-8" + payload[match.end(2) :]
