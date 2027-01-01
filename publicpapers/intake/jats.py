"""Split JATS XML into tables, reported statistics, and references."""

from __future__ import annotations

import re
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field


@dataclass
class ParsedItem:
    kind: str
    text: str


@dataclass
class ParsedPaper:
    title: str = ""
    trans_title: str = ""
    doi: str | None = None
    pmcid: str | None = None
    year: int | None = None
    authors: list[str] = field(default_factory=list)
    license: str | None = None
    closed: bool = False
    subjects: list[str] = field(default_factory=list)
    abstract: str = ""
    items: list[ParsedItem] = field(default_factory=list)


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def norm_ws(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


_P_T = re.compile(
    r"\bt\s*\(\s*\d+(?:\.\d+)?\s*\)\s*=\s*[-+]?\d*\.?\d+\s*,?\s*p\s*[<>=]\s*\.?\d*\.?\d+",
    re.I,
)
_P_F = re.compile(
    r"\bF\s*\(\s*\d+(?:\.\d+)?\s*,\s*\d+(?:\.\d+)?\s*\)\s*=\s*[-+]?\d*\.?\d+\s*,?\s*p\s*[<>=]\s*\.?\d*\.?\d+",
    re.I,
)
_P_CHI = re.compile(
    r"(?:χ\s*(?:\^?2|²)|chi(?:\s*[- ]?\s*square|\s*2))\s*\(\s*\d+(?:\.\d+)?\s*\)\s*=\s*[-+]?\d*\.?\d+",
    re.I,
)
_P_Z = re.compile(r"\bz\s*=\s*[-+]?\d*\.?\d+\s*,?\s*p\s*[<>=]\s*\.?\d*\.?\d+", re.I)
_P_R = re.compile(
    r"\br\s*(?:\(\s*\d+(?:\.\d+)?\s*\))?\s*=\s*[-+]?\d*\.?\d+\s*,?\s*p\s*[<>=]\s*\.?\d*\.?\d+",
    re.I,
)
_P_MEAN = re.compile(
    r"\b(?:mean|M)\b[^.]{0,80}?\d+\.\d+[^.]{0,60}?\b[Nn]\s*=\s*\d+",
    re.I,
)
_STAT_PATTERNS = (_P_T, _P_F, _P_CHI, _P_Z, _P_R, _P_MEAN)


def is_statistic_sentence(sentence: str) -> bool:
    return any(pattern.search(sentence) for pattern in _STAT_PATTERNS)


_YEAR_IN_CITATION = re.compile(r"\b(?:1[6-9]\d{2}|20\d{2})\b")
_URL_IN_CITATION = re.compile(r"https?://\S+|www\.\S+", re.I)
_DOI_IN_CITATION = re.compile(r"\b(?:doi:\s*)?10\.\d{4,9}/\S+", re.I)
_ACCESSION_IN_CITATION = re.compile(
    r"\[?\s*(?:EMBL|GenBank|GEO|SRA|PDB|UniProt|RefSeq|ArrayExpress|ENA|ENA:|"
    r"DDBJ|BioProject|BioSample|SRR|ERR|DRR|SRP|ERP|DRP|GSE|GSM|GPL|"
    r"PRJ[NED]|SAM[NED])[:\s]*[A-Z]*\d+\b\]?",
    re.I,
)


_PAGE_IN_CITATION = re.compile(r"\bpp?\.\s*\d+(?:\s*[-–—]\s*\d+)?", re.I)
_NOISE_IN_CITATION = re.compile(r"\b(?:coi(?:\s+number)?|pmid|pmcid|pmc|doi|vol|et|al)\b", re.I)
_AUTHOR_THEN_INITIALS = re.compile(r"\b[A-Z][A-Za-z'’-]{1,}\s+[A-Z]{1,4}\b")
_INITIALS_THEN_AUTHOR = re.compile(r"\b[A-Z]{1,4}\.?\s+[A-Z][A-Za-z'’-]{1,}\b")


def reference_title_words(text: str) -> list[str]:
    """Words that can be an article title, after authors, pages, and ids are removed."""
    remainder = _URL_IN_CITATION.sub(" ", text)
    remainder = _DOI_IN_CITATION.sub(" ", remainder)
    remainder = _ACCESSION_IN_CITATION.sub(" ", remainder)
    remainder = _PAGE_IN_CITATION.sub(" ", remainder)
    remainder = _YEAR_IN_CITATION.sub(" ", remainder)
    remainder = _NOISE_IN_CITATION.sub(" ", remainder)
    remainder = re.sub(r"\[[^\]]*\]", " ", remainder)
    remainder = remainder.replace("...", " ")
    remainder = _AUTHOR_THEN_INITIALS.sub(" ", remainder)
    remainder = _INITIALS_THEN_AUTHOR.sub(" ", remainder)
    return re.findall(r"[A-Za-z][A-Za-z'-]{3,}", remainder)


def reference_is_assignable(text: str) -> bool:
    """Keep a citation whose printed title can be checked.

    Skip a bare accession, a bare URL, and a stub that is only authors, a
    journal, a year, and a page, such as "Masala O, Seshadri R. Annu. 2004. p. 41".
    """
    cleaned = norm_ws(text)
    if len(cleaned) < 12:
        return False
    return len(reference_title_words(cleaned)) >= 3


def sentences(text: str) -> list[str]:
    compact = norm_ws(text)
    if not compact:
        return []
    # "P < 0. 01" is one number split by markup or a line break, not two sentences.
    compact = re.sub(r"(?<!\d)(\d{1,2})\.\s+(\d+)", r"\1.\2", compact)
    parts = re.split(r"(?<=[.?!])\s+", compact)
    return [part.strip() for part in parts if part.strip()]


def _parent_map(root: ET.Element) -> dict[ET.Element, ET.Element]:
    return {child: node for node in root.iter() for child in list(node)}


def _skipped(element: ET.Element, parents: dict[ET.Element, ET.Element]) -> bool:
    skip = {"ref-list", "ref", "table", "table-wrap", "fn", "ack", "back"}
    current: ET.Element | None = element
    while current is not None:
        if local(current.tag) in skip:
            return True
        current = parents.get(current)
    return False


def _inside(element: ET.Element, parents: dict[ET.Element, ET.Element], name: str) -> bool:
    current = parents.get(element)
    while current is not None:
        if local(current.tag) == name:
            return True
        current = parents.get(current)
    return False


_FOOTNOTE_XREF = {"fn", "table-fn"}
_SUPERSCRIPT_XREF = {"fn", "table-fn", "bibr"}
_LEADING_FOOTNOTE = re.compile(r"^\s*(\d{1,3})[.)]\s+")
_FOOTNOTE_SYMBOLS = re.compile(r"^[*†‡§¶#∗⋆]+$")
_FOOTNOTE_LETTERS = re.compile(r"^[A-Za-z]{1,3}$")
_FOOTNOTE_DIGITS = re.compile(r"^\d{1,3}$")
_ORDINAL_SUFFIX = re.compile(r"^(st|nd|rd|th)$", re.I)
_SIGNED_EXPONENT = re.compile(r"[-−+]")
_TEN_BASE = re.compile(r"(?<!\d)10$")
_UNIT_BASE = re.compile(
    r"(?:^|[^A-Za-z])(?:mm|cm|dm|km|nm|µm|μm|um|kg|mg|µg|μg|ug|ml|µl|μl|ul|m|g|L|l|s)$"
)
_BARE_TABLE_LABEL = re.compile(r"^\d+[A-Za-z]?\.?$")
_MATH_PREFIX = set("Δ∆δ∂∇")


def _is_footnote_xref(element: ET.Element) -> bool:
    if local(element.tag) != "xref":
        return False
    ref_type = str(element.attrib.get("ref-type") or "").casefold()
    return ref_type in _FOOTNOTE_XREF


def _inner_text(element: ET.Element) -> str:
    return "".join(element.itertext())


def _math_letter(char: str) -> bool:
    """Latin, Greek, and Unicode math-italic letters can carry an exponent."""
    if len(char) != 1:
        return False
    if ("A" <= char <= "Z") or ("a" <= char <= "z"):
        return True
    code = ord(char)
    if 0x0370 <= code <= 0x03FF or 0x1F00 <= code <= 0x1FFF:
        return True
    if 0x1D400 <= code <= 0x1D7FF:
        return True
    return unicodedata.category(char).startswith("L") and not char.isascii()


def _single_letter_base(preceding: str) -> bool:
    text = preceding.rstrip()
    if not text or not _math_letter(text[-1]):
        return False
    if len(text) == 1:
        return True
    previous = text[-2]
    # ΔR, Pη, and ηp are math bases even when another letter sits in front.
    if previous in _MATH_PREFIX:
        return True
    if not text[-1].isascii():
        return True
    if _math_letter(previous) and not previous.isascii():
        return True
    return not (previous.isalnum() or _math_letter(previous))


def _math_superscript(preceding: str, inner: str) -> bool:
    """True when a superscript is an exponent or a unit, not a footnote mark."""
    mark = inner.strip()
    if not mark:
        return False
    if _SIGNED_EXPONENT.search(mark):
        return True
    base = preceding.rstrip()
    if not base:
        return False
    if _TEN_BASE.search(base) or _UNIT_BASE.search(base) or _single_letter_base(base):
        return True
    return False


def _ordinal_superscript(preceding: str, inner: str) -> bool:
    return bool(_ORDINAL_SUFFIX.match(inner.strip()) and re.search(r"\d$", preceding.rstrip()))


def _footnote_superscript(preceding: str, inner: str, labels: set[str] | None = None) -> bool:
    mark = inner.strip()
    if not mark or _math_superscript(preceding, mark) or _ordinal_superscript(preceding, mark):
        return False
    if _FOOTNOTE_SYMBOLS.match(mark) or _FOOTNOTE_LETTERS.match(mark):
        return True
    if not _FOOTNOTE_DIGITS.match(mark):
        return False
    base = preceding.rstrip()
    # Numeric superscripts after printed numbers are footnotes even without a foot.
    if base and base[-1].isdigit():
        return True
    # On a word or label, strip only a number this table declared as a footnote.
    return mark in (labels or set())


def _is_superscript_xref(element: ET.Element) -> bool:
    if local(element.tag) != "xref":
        return False
    ref_type = str(element.attrib.get("ref-type") or "").casefold()
    return ref_type in _SUPERSCRIPT_XREF


def _sup_wraps_marker(element: ET.Element) -> bool:
    """A bibliographic xref is a citation marker only when it sits inside <sup>."""
    return any(_is_superscript_xref(node) for node in element.iter() if node is not element)


def _leading_footnote_sup(node: ET.Element) -> str | None:
    """A numeric superscript counts only when it opens the footnote or paragraph."""
    if (node.text or "").strip():
        return None
    children = list(node)
    if not children or local(children[0].tag) != "sup":
        return None
    text = _inner_text(children[0]).strip()
    if text.isdigit():
        return text
    return None


def _table_footnote_labels(element: ET.Element) -> set[str]:
    """Numeric footnote labels declared in this table's own wrap foot."""
    labels: set[str] = set()
    for foot in element.iter():
        if local(foot.tag) != "table-wrap-foot":
            continue
        for node in foot.iter():
            tag = local(node.tag)
            if tag == "fn":
                for child in list(node):
                    if local(child.tag) != "label":
                        continue
                    text = _inner_text(child).strip().rstrip(".)")
                    if text.isdigit():
                        labels.add(text)
            if tag not in {"fn", "p"}:
                continue
            leading = _leading_footnote_sup(node)
            if leading:
                labels.add(leading)
            match = _LEADING_FOOTNOTE.match("".join(node.itertext()))
            if match:
                labels.add(match.group(1))
    return labels


def _preceding_in_parent(parent: ET.Element, index: int) -> str:
    """Base text for a superscript, taken only from this parent element.

    A subscript between the base and the exponent is skipped so
    η<sub>p</sub><sup>2</sup> still sees η as the base.
    """
    children = list(parent)
    cursor = index - 1
    while cursor >= 0 and local(children[cursor].tag) == "sub":
        tail = children[cursor].tail or ""
        if tail.strip():
            return tail
        cursor -= 1
    if cursor < 0:
        return parent.text or ""
    previous = children[cursor]
    tail = previous.tail or ""
    if tail.strip():
        return tail
    return _inner_text(previous)


def _bibr_wraps_sup(element: ET.Element) -> bool:
    """PMC also writes superscript citations as <xref ref-type="bibr"><sup>54</sup></xref>."""
    if local(element.tag) != "xref":
        return False
    if str(element.attrib.get("ref-type") or "").casefold() != "bibr":
        return False
    return any(local(node.tag) == "sup" for node in element.iter() if node is not element)


def _skip_table_footnote(
    parent: ET.Element,
    index: int,
    child: ET.Element,
    labels: set[str] | None = None,
) -> bool:
    if _is_footnote_xref(child) or _bibr_wraps_sup(child):
        return True
    if local(child.tag) != "sup":
        return False
    if _sup_wraps_marker(child):
        return True
    return _footnote_superscript(_preceding_in_parent(parent, index), _inner_text(child), labels)


_XREF_LABEL_TYPES = {"fig", "table", "boxed-text", "disp-formula", "app", "sec", "supplementary-material"}


def _id_map(root: ET.Element) -> dict[str, ET.Element]:
    found: dict[str, ET.Element] = {}
    for node in root.iter():
        ident = str(node.attrib.get("id") or "").strip()
        if ident and ident not in found:
            found[ident] = node
    return found


def _label_for_rid(rid: str, ids: dict[str, ET.Element] | None) -> str:
    if not rid or not ids:
        return ""
    target = ids.get(rid)
    if target is None:
        return ""
    for child in list(target):
        if local(child.tag) == "label":
            text = norm_ws("".join(child.itertext()))
            if text:
                return text
    name = local(target.tag)
    if name == "fig":
        return "Figure"
    if name in {"table-wrap", "table"}:
        return "Table"
    return ""


def _xref_printed(element: ET.Element, ids: dict[str, ET.Element] | None) -> str:
    printed = norm_ws("".join(element.itertext()))
    if printed:
        return printed
    ref_type = str(element.attrib.get("ref-type") or "").casefold()
    if ref_type not in _XREF_LABEL_TYPES and ref_type:
        return ""
    return _label_for_rid(str(element.attrib.get("rid") or "").strip(), ids)


def _join_text_parts(parts: list[str]) -> str:
    """Join extracted pieces without splitting a decimal or gluing table counts."""
    if not parts:
        return ""
    out = parts[0]
    for part in parts[1:]:
        if not part:
            continue
        if not out:
            out = part
            continue
        left, right = out[-1], part[0]
        if left.isspace() or right.isspace():
            out += part
        elif left.isdigit() and right == ".":
            out += part
        elif left == "." and right.isdigit() and len(out) >= 2 and out[-2].isdigit():
            out += part
        elif left in "([{" or right in ")]},.;:%":
            out += part
        else:
            out += " " + part
    return out


def _drop_empty_parens(text: str) -> str:
    cleaned = re.sub(r"\(\s*\)", "", text)
    cleaned = re.sub(r"\[\s*\]", "", cleaned)
    return norm_ws(cleaned)


def _text(element: ET.Element, ids: dict[str, ET.Element] | None = None) -> str:
    """Plain text. Mojibake is repaired before whitespace is collapsed.

    A Latin-1 misread of UTF-8 leaves NBSP (U+00A0) and NEL (U+0085) inside
    CJK characters. Those code points are Unicode whitespace, so collapsing
    first would destroy the bytes repair_text needs.
    """
    from publicpapers.textrepair import repair_text

    parts: list[str] = []
    for node in element.iter():
        # JATS marks a shortened author list with an empty <etal/>. The tag
        # has no text, so collecting node.text alone drops "et al." and the
        # citation reads as if every author had been printed.
        if local(node.tag) == "etal" and not (node.text or "").strip():
            parts.append("et al.")
        if local(node.tag) == "xref":
            printed = _xref_printed(node, ids)
            if printed and not norm_ws("".join(node.itertext())):
                parts.append(printed)
        if node.text:
            parts.append(node.text)
        if node.tail:
            parts.append(node.tail)
    return _drop_empty_parens(norm_ws(repair_text(_join_text_parts(parts))))


def _table_caption_text(element: ET.Element, labels: set[str] | None = None) -> str:
    """Caption or label text, with footnote markers removed and _text joining kept."""
    parts: list[str] = []

    def add(value: str | None) -> None:
        if value and value.strip():
            parts.append(value.strip())

    def walk(node: ET.Element) -> None:
        add(node.text)
        for index, child in enumerate(list(node)):
            if not _skip_table_footnote(node, index, child, labels):
                walk(child)
            add(child.tail)

    walk(element)
    add(element.tail)
    return norm_ws(" ".join(parts))


_CELL_BLOCKS = {"p", "div", "list", "list-item", "break", "disp-quote", "boxed-text"}


def _cell_text(element: ET.Element, labels: set[str] | None = None) -> str:
    """Cell text in document order, without footnote markers glued onto values."""
    chunks: list[str] = []

    def walk(node: ET.Element) -> None:
        if node.text:
            chunks.append(node.text)
        for index, child in enumerate(list(node)):
            if local(child.tag) in _CELL_BLOCKS and chunks and not str(chunks[-1]).endswith((" ", "\n")):
                chunks.append(" ")
            if not _skip_table_footnote(node, index, child, labels):
                walk(child)
            if child.tail:
                chunks.append(child.tail)
            elif local(child.tag) in _CELL_BLOCKS:
                chunks.append(" ")

    walk(element)
    return norm_ws("".join(chunks))


def _table_label(value: str) -> str:
    """A bare numeric <label> such as 5 is stored as Table 5."""
    cleaned = norm_ws(value)
    if _BARE_TABLE_LABEL.match(cleaned):
        return f"Table {cleaned.rstrip('.')}"
    return cleaned


def _table_text(element: ET.Element) -> str:
    lines: list[str] = []
    labels = _table_footnote_labels(element)
    # Only the table-wrap's own label is a table number. A list-item or
    # footnote label inside a cell is ordinary printed text.
    if local(element.tag) == "table-wrap":
        for child in list(element):
            if local(child.tag) != "label":
                continue
            caption = _table_label(_table_caption_text(child, labels))
            if caption and caption not in lines:
                lines.append(caption)
    for child in element.iter():
        if local(child.tag) != "caption" or child is element:
            continue
        caption = _table_caption_text(child, labels)
        if caption and caption not in lines:
            lines.append(caption)
    for row in element.iter():
        if local(row.tag) not in {"tr", "row"}:
            continue
        cells = [
            _cell_text(cell, labels)
            for cell in list(row)
            if local(cell.tag) in {"td", "th", "cell", "entry"}
        ]
        if any(cells):
            lines.append(" | ".join(cells))
    # OASIS and some publishers store the body as an array rather than HTML rows.
    if not any("|" in line for line in lines):
        for array in element.iter():
            if local(array.tag) != "array":
                continue
            for row in array.iter():
                if local(row.tag) not in {"tr", "row"}:
                    continue
                cells = [
                    _cell_text(cell, labels)
                    for cell in list(row)
                    if local(cell.tag) in {"td", "th", "cell", "entry"}
                ]
                if any(cells):
                    lines.append(" | ".join(cells))
    for child in element.iter():
        if local(child.tag) not in {"table-wrap-foot", "fn"}:
            continue
        note = _text(child)
        if note and note not in lines:
            lines.append(note)
    return "\n".join(lines)


def _license_blob(element: ET.Element) -> str:
    hrefs = " ".join(str(value) for value in element.attrib.values())
    return norm_ws(hrefs + " " + "".join(element.itertext()))


def _xml_lang(element: ET.Element) -> str:
    for key, value in element.attrib.items():
        if key == "lang" or key.endswith("}lang"):
            return str(value or "").strip()
    return ""


def _front_matter(root: ET.Element) -> ET.Element:
    """Paper-level metadata lives in front/article-meta, not sub-article or back."""
    for child in list(root):
        if local(child.tag) != "front":
            continue
        for nested in list(child):
            if local(nested.tag) == "article-meta":
                return nested
        return child
    return root


def _closed_license(root: ET.Element) -> tuple[str | None, bool]:
    blobs: list[str] = []
    open_markers = ("creativecommons", "cc-by", "cc by", "public domain", "open access", "open-access")
    scope = _front_matter(root)
    for element in scope.iter():
        if local(element.tag) != "license":
            continue
        blob = _license_blob(element)
        if blob:
            blobs.append(blob)
    if not blobs:
        return None, False
    joined = " ".join(blobs)
    folded = joined.casefold()
    if any(marker in folded for marker in open_markers):
        return joined[:500], False
    if "all rights reserved" in folded:
        return joined[:500], True
    return joined[:500], False


def _year(root: ET.Element) -> int | None:
    candidates: list[tuple[int, int]] = []
    scope = _front_matter(root)
    for element in scope.iter():
        if local(element.tag) != "pub-date":
            continue
        year_text = ""
        for child in element.iter():
            if local(child.tag) == "year" and child.text:
                year_text = child.text.strip()
                break
        if not year_text.isdigit():
            continue
        kind = str(element.attrib.get("pub-type") or element.attrib.get("date-type") or "")
        rank = 0 if kind in {"epub", "collection", "pmc-release"} else 1
        candidates.append((rank, int(year_text)))
    if not candidates:
        return None
    candidates.sort()
    return candidates[0][1]


def _contrib_own_nodes(element: ET.Element):
    """Walk this contrib, skipping nested contrib subtrees.

    Consortium wrappers sometimes hold a nested <contrib-group>. Reading
    surname nodes from those nested authors would rename the wrapper.
    """
    for child in list(element):
        if local(child.tag) == "contrib":
            continue
        yield child
        yield from _contrib_own_nodes(child)


def _dedupe_authors(names: list[str]) -> list[str]:
    """Keep the first copy of each exact author name and preserve order."""
    seen: set[str] = set()
    unique: list[str] = []
    for name in names:
        if name in seen:
            continue
        seen.add(name)
        unique.append(name)
    return unique


def _authors(root: ET.Element) -> list[str]:
    from publicpapers.textrepair import repair_text

    names: list[str] = []
    scope = _front_matter(root)
    for element in scope.iter():
        if local(element.tag) != "contrib":
            continue
        if element.attrib.get("contrib-type", "author") not in {"author", ""}:
            continue
        surname = ""
        given = ""
        for child in _contrib_own_nodes(element):
            if local(child.tag) == "surname" and child.text:
                surname = repair_text(child.text)
            elif local(child.tag) == "given-names" and child.text:
                given = repair_text(child.text)
        if surname or given:
            names.append(norm_ws(f"{given} {surname}"))
    return _dedupe_authors(names)


def _abstract(root: ET.Element) -> str:
    """Plain abstract text. Graphical and teaser abstracts are left out."""
    from publicpapers.textrepair import repair_text

    chunks: list[str] = []
    scope = _front_matter(root)
    for element in scope.iter():
        if local(element.tag) != "abstract":
            continue
        kind = str(element.attrib.get("abstract-type") or "").casefold()
        if kind in {"graphical", "toc", "teaser"}:
            continue
        text = repair_text(_text(element))
        if text:
            chunks.append(text)
    return norm_ws(" ".join(chunks))[:3000]


def _article_id(root: ET.Element, kind: str) -> str | None:
    scope = _front_matter(root)
    for element in scope.iter():
        if local(element.tag) != "article-id":
            continue
        pub_type = str(element.attrib.get("pub-id-type") or "").casefold()
        if pub_type == kind and element.text:
            from publicpapers.textrepair import repair_text

            return repair_text(element.text).strip()
    return None


def _article_title(root: ET.Element) -> str:
    scope = _front_matter(root)
    for element in scope.iter():
        if local(element.tag) == "article-title":
            return _text(element)
    return ""


def _english_trans_title(root: ET.Element) -> str:
    """English translated title from front/article-meta, when the paper supplies one."""
    scope = _front_matter(root)
    article_lang = _xml_lang(root).casefold()
    for group in scope.iter():
        if local(group.tag) != "trans-title-group":
            continue
        group_lang = _xml_lang(group).casefold()
        for child in list(group):
            if local(child.tag) != "trans-title":
                continue
            lang = _xml_lang(child).casefold() or group_lang
            text = _text(child)
            if not text:
                continue
            if lang.startswith("en"):
                return text
            if not lang and article_lang and not article_lang.startswith("en"):
                return text
    return ""


def _table_has_body(text: str) -> bool:
    """A caption-only table has no row of cells.

    One-column rows have no pipe. A single prose line with printed numbers is
    still a body. Label plus caption alone is not.
    """
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if any("|" in line for line in lines):
        return True
    if len(lines) <= 1:
        return bool(re.search(r"\d", text or ""))
    body = lines[2:] if len(lines) > 2 else []
    return any(re.search(r"\d", line) for line in body)


_TRUNCATED_P = re.compile(r"\b[pP]\s*[<>=≤≥]\s*\d+\.\s*$")
_MALFORMED_P = re.compile(r"\b[pP]\s*=\s*0\d{3,}\b")
_PAIRED_P = re.compile(
    r"\b(?:t|F|z|r|χ|chi)\b.{0,40}?\b[pP]\s*[<>=≤≥]",
    re.I,
)


def _statistic_snippet_complete(sentence: str) -> bool:
    """Keep a statistic with its own p-value. Drop truncated or malformed snippets."""
    text = norm_ws(sentence)
    if _TRUNCATED_P.search(text) or text.endswith("0.") or text.endswith("P < 0."):
        return False
    if _MALFORMED_P.search(text):
        return False
    return True


def parse_jats(xml: bytes) -> ParsedPaper:
    from publicpapers.textrepair import decode_xml_bytes, repair_text

    xml = decode_xml_bytes(xml)
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise ValueError("not_jats") from exc
    if local(root.tag) not in {"article", "pmc-articleset"}:
        # Some responses wrap a single article.
        article = next((node for node in root.iter() if local(node.tag) == "article"), None)
        if article is None:
            raise ValueError("not_jats")
        root = article
    elif local(root.tag) == "pmc-articleset":
        article = next((node for node in list(root) if local(node.tag) == "article"), None)
        if article is None:
            article = next((node for node in root.iter() if local(node.tag) == "article"), None)
        if article is None:
            raise ValueError("not_jats")
        root = article
    parents = _parent_map(root)
    ids = _id_map(root)
    license_text, closed = _closed_license(root)
    meta = _front_matter(root)
    subjects = [
        _text(element)
        for element in meta.iter()
        if local(element.tag) in {"subject", "kwd"} and _text(element)
    ]
    paper = ParsedPaper(
        title=_article_title(root),
        trans_title=_english_trans_title(root),
        doi=_article_id(root, "doi"),
        pmcid=_article_id(root, "pmcid"),
        year=_year(root),
        authors=_authors(root),
        license=license_text,
        closed=closed,
        subjects=subjects,
        abstract=_abstract(root),
    )
    seen: set[str] = set()
    for element in root.iter():
        name = local(element.tag)
        if name == "p" and not _skipped(element, parents):
            for sentence in sentences(repair_text(_text(element, ids))):
                if len(sentence) > 2000 or sentence in seen:
                    continue
                if is_statistic_sentence(sentence) and _statistic_snippet_complete(sentence):
                    paper.items.append(ParsedItem("statistic", sentence))
                    seen.add(sentence)
        elif name == "table-wrap" or (name == "table" and not _inside(element, parents, "table-wrap")):
            text = repair_text(_table_text(element))
            if (
                len(text) >= 20
                and re.search(r"\d", text)
                and text not in seen
                and _table_has_body(text)
            ):
                paper.items.append(ParsedItem("table", text))
                seen.add(text)
        elif name == "ref":
            text = repair_text(_text(element, ids))
            if text not in seen and reference_is_assignable(text):
                paper.items.append(ParsedItem("reference", text))
                seen.add(text)
    return paper
