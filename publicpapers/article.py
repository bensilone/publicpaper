"""Turn a stored paper snapshot into readable headings, paragraphs, and tables.

The public paper page reads bytes already saved at intake. It does not fetch
PMC, a publisher, or any other network source while rendering.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from publicpapers.intake.jats import _table_label, _table_text, _text, local, norm_ws
from publicpapers.textrepair import decode_xml_bytes, repair_text

# A stored JATS file can be large. Keep one page parse bounded on a 1-vCPU host.
_MAX_SNAPSHOT_BYTES = 4_000_000
_MAX_BLOCKS = 2500
_MAX_SECTION_DEPTH = 6

_HEADING_LINE = re.compile(
    r"^(abstract|introduction|methods?|materials and methods|results|discussion|"
    r"limitations|conclusions?|references|acknowledgements?|funding)\s*$",
    re.I,
)


def readable_article(raw: bytes | str | None) -> dict | None:
    """Readable sections from stored JATS or plain text. None when empty."""
    return _readable(raw, include_back_matter=False, include_references=True)


def readable_review_article(raw: bytes | str | None) -> dict | None:
    """Layer 2 paper text: body plus back matter, without the reference list."""
    return _readable(raw, include_back_matter=True, include_references=False)


def _readable(
    raw: bytes | str | None,
    *,
    include_back_matter: bool,
    include_references: bool,
) -> dict | None:
    if raw is None:
        return None
    blob = raw.encode("utf-8") if isinstance(raw, str) else raw
    if not blob or not blob.strip():
        return None
    if len(blob) > _MAX_SNAPSHOT_BYTES:
        blob = blob[:_MAX_SNAPSHOT_BYTES]
    head = blob[:4000].lstrip().lower()
    if head.startswith(b"<") or b"<article" in head or b"<sec" in head or b"<body" in head:
        parsed = _from_jats(
            blob,
            include_back_matter=include_back_matter,
            include_references=include_references,
        )
        if parsed and (parsed.get("sections") or parsed.get("abstract")):
            return parsed
    return _from_plain(blob.decode("utf-8", "replace"))


def _from_jats(
    raw: bytes,
    *,
    include_back_matter: bool = False,
    include_references: bool = True,
) -> dict | None:
    try:
        xml = decode_xml_bytes(raw)
        root = ET.fromstring(xml)
    except (ET.ParseError, ValueError):
        return None
    article = root
    if local(root.tag) != "article":
        found = next((node for node in root.iter() if local(node.tag) == "article"), None)
        if found is None:
            return None
        article = found
    abstract = _abstract_text(article)
    sections: list[dict] = []
    budget = {"left": _MAX_BLOCKS}
    if include_back_matter:
        sections.extend(_front_matter_sections(article, budget))
    body = _direct_child(article, "body")
    if body is not None:
        loose, nested = _collect(
            body,
            level=2,
            depth=0,
            budget=budget,
            include_matter=include_back_matter,
        )
        if loose:
            sections.append({"heading": "", "level": 2, "blocks": loose, "sections": []})
        sections.extend(nested)
    floats = _direct_child(article, "floats-group")
    if floats is not None:
        loose, nested = _collect(
            floats,
            level=2,
            depth=0,
            budget=budget,
            include_matter=include_back_matter,
        )
        float_blocks = list(loose)
        for section in nested:
            float_blocks.extend(section.get("blocks") or [])
        if float_blocks or nested:
            sections.append(
                {
                    "heading": "Figures and tables",
                    "level": 2,
                    "blocks": float_blocks,
                    "sections": [],
                }
            )
    back = _direct_child(article, "back")
    if back is not None:
        if include_back_matter:
            loose, nested = _collect(
                back,
                level=2,
                depth=0,
                budget=budget,
                include_matter=True,
            )
            if loose:
                sections.append({"heading": "", "level": 2, "blocks": loose, "sections": []})
            sections.extend(nested)
        apps = _appendices(back, budget)
        if apps:
            sections.append(apps)
        if include_references:
            refs = _references(back, budget)
            if refs:
                sections.append(refs)
    if not sections and not abstract:
        return None
    return {"source": "snapshot", "abstract": abstract, "sections": sections}


def _from_plain(text: str) -> dict | None:
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return None
    sections: list[dict] = []
    current = {"heading": "", "level": 2, "blocks": [], "sections": []}
    paragraphs = re.split(r"\n\s*\n", cleaned)
    used = 0
    for paragraph in paragraphs:
        line = repair_text(norm_ws(paragraph))
        if not line:
            continue
        if _HEADING_LINE.match(line) and len(line) < 40:
            if current["blocks"] or current["heading"]:
                sections.append(current)
            current = {"heading": line.title(), "level": 2, "blocks": [], "sections": []}
            continue
        current["blocks"].append({"kind": "p", "text": line})
        used += 1
        if used >= _MAX_BLOCKS:
            break
    if current["blocks"] or current["heading"]:
        sections.append(current)
    if not sections:
        return None
    abstract = ""
    if sections and sections[0]["heading"].casefold() == "abstract":
        abstract = " ".join(block.get("text") or "" for block in sections[0]["blocks"] if block.get("kind") == "p")
    return {"source": "snapshot", "abstract": abstract, "sections": sections}


def _abstract_text(article: ET.Element) -> str:
    chunks: list[str] = []
    front = _direct_child(article, "front")
    scope = front if front is not None else article
    for element in scope.iter():
        if local(element.tag) != "abstract":
            continue
        kind = str(element.attrib.get("abstract-type") or "").casefold()
        if kind in {"graphical", "toc", "teaser"}:
            continue
        text = repair_text(_text(element))
        if text:
            chunks.append(text)
    return norm_ws(" ".join(chunks))


_MATTER_TAGS = {"notes", "fn-group", "ack", "funding-group", "author-notes"}
_MATTER_SKIP = {"ref-list", "ref", "glossary", "bio"}
_MATTER_HEADINGS = {
    "ack": "Acknowledgments",
    "funding-group": "Funding",
    "author-notes": "Author notes",
    "fn-group": "Notes",
    "notes": "Notes",
}


def _collect(
    element: ET.Element,
    *,
    level: int,
    depth: int,
    budget: dict,
    include_matter: bool = False,
) -> tuple[list[dict], list[dict]]:
    blocks: list[dict] = []
    sections: list[dict] = []
    if depth > _MAX_SECTION_DEPTH or budget["left"] <= 0:
        return blocks, sections
    for child in list(element):
        if budget["left"] <= 0:
            break
        name = local(child.tag)
        if name in {"sec", "section"}:
            sections.append(
                _section(
                    child,
                    level=min(level, 4),
                    depth=depth + 1,
                    budget=budget,
                    include_matter=include_matter,
                )
            )
            continue
        if include_matter and name in _MATTER_SKIP:
            continue
        if include_matter and name in _MATTER_TAGS:
            sections.append(
                _matter_section(child, level=min(level, 4), depth=depth + 1, budget=budget)
            )
            continue
        if include_matter and name in {"fn", "funding-statement", "award-group"}:
            text = repair_text(_text(child))
            if text:
                blocks.append({"kind": "p", "text": text})
                budget["left"] -= 1
            continue
        block = _block(child, budget)
        if block:
            blocks.append(block)
    return blocks, sections


def _section(
    element: ET.Element,
    *,
    level: int,
    depth: int,
    budget: dict,
    include_matter: bool = False,
) -> dict:
    heading = ""
    for child in list(element):
        if local(child.tag) == "title" and not heading:
            heading = repair_text(_text(child))
            break
    blocks, nested = _collect(
        element,
        level=level + 1,
        depth=depth,
        budget=budget,
        include_matter=include_matter,
    )
    return {
        "heading": heading,
        "level": level,
        "blocks": blocks,
        "sections": nested,
    }


def _matter_heading(element: ET.Element) -> str:
    for child in list(element):
        if local(child.tag) == "title":
            heading = repair_text(_text(child))
            if heading:
                return heading
    kind = str(
        element.attrib.get("notes-type")
        or element.attrib.get("fn-type")
        or element.attrib.get("content-type")
        or ""
    ).replace("-", " ").strip()
    if kind:
        return kind[:1].upper() + kind[1:]
    return _MATTER_HEADINGS.get(local(element.tag), "")


def _matter_section(element: ET.Element, *, level: int, depth: int, budget: dict) -> dict:
    heading = _matter_heading(element)
    blocks, nested = _collect(
        element,
        level=level + 1,
        depth=depth,
        budget=budget,
        include_matter=True,
    )
    if not blocks and not nested:
        text = repair_text(_text(element))
        if heading and text.casefold().startswith(heading.casefold()):
            text = text[len(heading) :].strip(" :")
        if text:
            blocks.append({"kind": "p", "text": text})
            budget["left"] -= 1
    return {
        "heading": heading,
        "level": level,
        "blocks": blocks,
        "sections": nested,
    }


def _front_matter_sections(article: ET.Element, budget: dict) -> list[dict]:
    front = _direct_child(article, "front")
    scope = front if front is not None else article
    meta = _direct_child(scope, "article-meta")
    if meta is None:
        return []
    sections: list[dict] = []
    for child in list(meta):
        if budget["left"] <= 0:
            break
        if local(child.tag) in {"author-notes", "funding-group", "notes"}:
            sections.append(_matter_section(child, level=2, depth=1, budget=budget))
    return sections


def _block(element: ET.Element, budget: dict) -> dict | None:
    name = local(element.tag)
    if name in {"title", "label", "caption"}:
        return None
    if name == "p":
        text = repair_text(_text(element))
        if not text:
            return None
        budget["left"] -= 1
        return {"kind": "p", "text": text}
    if name in {"table-wrap", "table"}:
        budget["left"] -= 1
        return _table_block(element)
    if name == "fig":
        text = _figure_text(element)
        if not text:
            return None
        budget["left"] -= 1
        return {"kind": "p", "text": text}
    if name == "list":
        items = []
        for child in list(element):
            if local(child.tag) not in {"list-item", "li"}:
                continue
            text = repair_text(_text(child))
            if text:
                items.append(text)
        if not items:
            return None
        budget["left"] -= 1
        return {"kind": "list", "entries": items}
    if name in {"disp-quote", "boxed-text"}:
        text = repair_text(_text(element))
        if not text:
            return None
        budget["left"] -= 1
        return {"kind": "p", "text": text}
    if name in {"disp-formula", "inline-formula"}:
        text = repair_text(_text(element))
        if not text:
            return None
        budget["left"] -= 1
        return {"kind": "p", "text": text}
    return None


def _table_block(element: ET.Element) -> dict:
    caption = ""
    if local(element.tag) == "table-wrap":
        for child in list(element):
            tag = local(child.tag)
            if tag == "label" and not caption:
                caption = _table_label(repair_text(_text(child)))
            elif tag == "caption":
                piece = repair_text(_text(child))
                caption = f"{caption}. {piece}".strip(". ") if caption else piece
    headers: list[str] = []
    rows: list[list[str]] = []
    for row in element.iter():
        if local(row.tag) not in {"tr", "row"}:
            continue
        cells: list[str] = []
        header_row = True
        saw_cell = False
        for cell in list(row):
            tag = local(cell.tag)
            if tag not in {"td", "th", "cell", "entry"}:
                continue
            saw_cell = True
            cells.append(repair_text(_text(cell)))
            if tag not in {"th"}:
                header_row = False
        if not saw_cell or not any(cells):
            continue
        if header_row and not headers and not rows:
            headers = cells
        else:
            rows.append(cells)
    text = repair_text(_table_text(element))
    return {
        "kind": "table",
        "caption": caption,
        "headers": headers,
        "rows": rows,
        "text": text,
    }


def _figure_text(element: ET.Element) -> str:
    """Label, caption, alt-text, and long-desc for one figure."""
    chunks: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        cleaned = repair_text(value)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            chunks.append(cleaned)

    for child in list(element):
        tag = local(child.tag)
        if tag in {"label", "caption", "long-desc"}:
            add(_text(child))
    for node in element.iter():
        tag = local(node.tag)
        if tag in {"long-desc", "alt-text"}:
            add(_text(node))
    return norm_ws(" ".join(chunks))


def _appendices(back: ET.Element, budget: dict) -> dict | None:
    """Accessibility long descriptions stored as back-matter appendices."""
    blocks: list[dict] = []
    for element in back.iter():
        if local(element.tag) != "app":
            continue
        heading = ""
        pieces: list[str] = []
        for child in list(element):
            tag = local(child.tag)
            if tag in {"title", "label"} and not heading:
                heading = _text(child)
                continue
            if tag in {"sec", "p", "disp-quote"}:
                text = _text(child)
                if text:
                    pieces.append(text)
        text = norm_ws(" ".join(part for part in ([heading] if heading else []) + pieces if part))
        if not text:
            text = _text(element)
        if not text:
            continue
        blocks.append({"kind": "p", "text": text})
        budget["left"] -= 1
        if budget["left"] <= 0:
            break
    if not blocks:
        return None
    group_title = ""
    for child in list(back):
        if local(child.tag) != "app-group":
            continue
        for nested in list(child):
            if local(nested.tag) == "title":
                group_title = _text(nested)
                break
    return {
        "heading": group_title or "Long descriptions",
        "level": 2,
        "blocks": blocks,
        "sections": [],
    }


def _references(back: ET.Element, budget: dict) -> dict | None:
    items: list[str] = []
    for element in back.iter():
        if local(element.tag) != "ref":
            continue
        text = repair_text(_text(element))
        if text:
            items.append(text)
            budget["left"] -= 1
        if budget["left"] <= 0:
            break
    if not items:
        return None
    return {
        "heading": "References",
        "level": 2,
        "blocks": [{"kind": "list", "entries": items}],
        "sections": [],
    }


def _direct_child(element: ET.Element, name: str) -> ET.Element | None:
    for child in list(element):
        if local(child.tag) == name:
            return child
    return None


def _first_child(element: ET.Element, name: str) -> ET.Element | None:
    found = _direct_child(element, name)
    if found is not None:
        return found
    for node in element.iter():
        if node is not element and local(node.tag) == name:
            return node
    return None
