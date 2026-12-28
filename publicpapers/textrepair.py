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


# A bare â between letters is a letter in Vietnamese, Romanian, and French.
# The hyphen and en-dash substitutions run only when the same string also has
# a real mojibake mark: â€, Ã, Â, a C1 control after â, or Î plus a Latin-1 symbol.
_MOJIBAKE_EVIDENCE = re.compile(
    r"\u00e2\u20ac|\u00c3|\u00c2|\u00e2[\u0080-\u009f]|\u00ce[\u00a0-\u00bf]"
)


def _mojibake_evidence(text: str) -> bool:
    return _MOJIBAKE_EVIDENCE.search(text or "") is not None


def _repair_partial(text: str) -> str:
    """NBSP mojibake and a leftover lead byte after the rest was stripped.

    Â + NBSP is U+00A0 read as Latin-1. Â before whitespace, including after a
    digit ("1Â h") or before a special space, is that byte after the NBSP
    was turned into a space. Â before a letter stays. A lone â between letters
    or after a number is replaced only when the string also contains mojibake
    evidence. A bare â in a name is left as written.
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
    return text


def _repair_stripped_dash(text: str) -> str:
    """A dropped en-dash lead byte. Only after mojibake evidence was found."""
    text = re.sub(r"(?<=[A-Za-z0-9])\u00e2(?=[A-Za-z0-9])", "-", text)
    text = re.sub(r"(?<=\d) ?\u00e2(?![\u0080-\u00bf])", "", text)
    return text


def _sloppy_cp1252_bytes(text: str) -> bytes | None:
    """Encode as cp1252. Undefined bytes (0x81 and the other C1 gaps) stay as themselves.

    UTF-8 superscripts use those bytes. A strict cp1252 encode refuses them,
    so a subscript or superscript never round-trips unless the gap is kept.
    """
    out = bytearray()
    for char in text:
        try:
            out.extend(char.encode("cp1252"))
        except UnicodeEncodeError:
            code = ord(char)
            if code <= 0xFF:
                out.append(code)
                continue
            return None
    return bytes(out)


def repair_cp1252_utf8(text: str) -> str | None:
    """UTF-8 read as cp1252, such as childrenâ€™s, kâ‚‚, and Î³.

    A string that is already Unicode does not survive the round trip. A
    truncated sequence such as a lone â‚ is left for the caller to retire.
    """
    if not text or not any(mark in text for mark in ("â", "Ã", "Â", "Î")):
        return None
    raw = _sloppy_cp1252_bytes(text)
    if raw is None:
        return None
    try:
        fixed = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if fixed == text or "\ufffd" in fixed:
        return None
    return fixed


def _mojibake_byte(char: str) -> int | None:
    """One Latin-1 or cp1252 byte, including the C1 bytes Latin-1 leaves in place."""
    code = ord(char)
    if code <= 0xFF:
        return code
    try:
        raw = char.encode("cp1252")
    except UnicodeEncodeError:
        return None
    if len(raw) == 1:
        return raw[0]
    return None


def _utf8_sequence_length(lead: int) -> int:
    if 0xC2 <= lead <= 0xDF:
        return 2
    if 0xE0 <= lead <= 0xEF:
        return 3
    if 0xF0 <= lead <= 0xF4:
        return 4
    return 0


def repair_utf8_mojibake_runs(text: str) -> str:
    """Repair UTF-8 sequences that were decoded as Latin-1 or cp1252, one run at a time.

    A whole-string round trip fails when the same paragraph also has a real
    accented letter such as é. Scanning for a lead byte plus continuation
    bytes leaves José, Müller, and a bare â in château unchanged.
    """
    if not text:
        return text
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        lead = _mojibake_byte(text[index])
        size = _utf8_sequence_length(lead) if lead is not None else 0
        if size and index + size <= length:
            raw = bytearray()
            ok = True
            for offset in range(size):
                value = _mojibake_byte(text[index + offset])
                if value is None or (offset and not 0x80 <= value <= 0xBF):
                    ok = False
                    break
                raw.append(value)
            if ok:
                try:
                    decoded = bytes(raw).decode("utf-8")
                except UnicodeDecodeError:
                    decoded = ""
                if decoded and decoded != text[index : index + size]:
                    out.append(decoded)
                    index += size
                    continue
        out.append(text[index])
        index += 1
    return "".join(out)


# One cp1252 byte, so a subscript elsewhere in the string can still round-trip.
# repair_text puts an en dash back in its place.
_DASH_MARK = "\x1e"


def _prepare_truncated_dash(text: str) -> str:
    """â€ followed by an ASCII letter is a broken dash. A full â€˜ sequence is left to decode."""

    def repl(match: re.Match[str]) -> str:
        nxt = match.group(1)
        if not nxt:
            return _DASH_MARK
        try:
            raw = nxt.encode("cp1252")
        except UnicodeEncodeError:
            return _DASH_MARK + nxt
        if len(raw) == 1 and 0x80 <= raw[0] <= 0xBF:
            return match.group(0)
        return _DASH_MARK + nxt

    return re.sub(r"\u00e2\u20ac(.?)", repl, text)


def repair_text(text: str) -> str:
    """Repair mojibake. A second call returns the same string."""
    prepared = _prepare_truncated_dash(text)
    current = repair_cp1252_utf8(prepared) or repair_latin1_utf8(prepared) or prepared
    current = repair_utf8_mojibake_runs(current)
    current = current.replace(_DASH_MARK, "–")
    try:
        import ftfy
        from ftfy import TextFixerConfig

        current = ftfy.fix_text(
            current,
            config=TextFixerConfig(
                uncurl_quotes=False,
                fix_character_width=False,
                fix_latin_ligatures=False,
            ),
        )
    except Exception:
        pass
    # A cp1252 en dash is â € “. If the third character was dropped, â€ remains.
    # That substitution and the lone-â rule run only when this string still
    # shows mojibake. Evidence is read before either substitution.
    if _mojibake_evidence(current):
        current = current.replace("\u00e2\u20ac", "–")
        current = _repair_stripped_dash(current)
    current = _repair_partial(current)
    return current.replace("\u00a0", " ")


# â plus a cp1252 punctuation mark, or â plus the same byte left as a C1 control
# when the text was decoded as Latin-1 instead of cp1252.
_STILL_GARBLED = re.compile(r"â€|â‚|âˆ|â[\u0080-\u009f]|Ã[\u0080-\u00bf]|Â[\s\u00a0]|\ufffd")


def still_garbled(text: str) -> bool:
    """True when a cp1252/UTF-8 round trip left a mojibake mark behind."""
    return _STILL_GARBLED.search(text or "") is not None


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
    match = _ENCODING.search(payload[:2000])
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


def decode_xml_bytes(payload: bytes) -> bytes:
    """Return XML bytes that parse as UTF-8.

    HTTP clients must keep the raw body. A missing charset is not Latin-1.
    When a stored snapshot is UTF-8 of a Latin-1 misread of the original
    UTF-8 file, the Latin-1 round trip restores the original bytes.
    """
    if not payload:
        return payload
    payload = prepare_xml_bytes(payload)
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return payload
    try:
        recovered = text.encode("latin-1")
    except UnicodeEncodeError:
        return payload
    if recovered == payload:
        return payload
    try:
        recovered.decode("utf-8")
    except UnicodeDecodeError:
        return payload
    head = recovered[:4000].lstrip().lower()
    if b"<" not in head:
        return payload
    return prepare_xml_bytes(recovered)
