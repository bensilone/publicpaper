"""Pure parsers for OA manifests, JATS flags, and source metadata.

Nothing in this module opens a network connection.
"""

from __future__ import annotations

import csv
import io
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from urllib.parse import urlsplit

from publicpapers.corpus.dedupe import clean_doi, clean_pmcid, clean_pmid
from publicpapers.corpus.license import classify_license, stricter
from publicpapers.corpus.records import CorpusDraft, cap_abstract
from publicpapers.fields import field_from_arxiv_metadata, field_from_text
from publicpapers.intake.jats import local, parse_jats
from publicpapers.textrepair import decode_xml_bytes, prepare_xml_bytes

_TABLE = re.compile(br"<(?:[\w.-]+:)?table(?:-wrap)?(?:\s|/?>)", re.I)
_SUPPL = re.compile(br"<(?:[\w.-]+:)?supplementary-material(?:\s|/?>)", re.I)
_REF = re.compile(br"<(?:[\w.-]+:)?ref(?:\s[^>]*|/?>)", re.I)
_STAT = re.compile(
    br"(?:\bt\s*\(\s*\d|\bF\s*\(\s*\d|\bp\s*[<>=]\s*\.?\d|chi[\s-]*square|\bz\s*=\s*[-+]?\d|\b(?:mean|M)\b[^.]{0,80}?\d+\.\d+)",
    re.I,
)
_JOURNAL = re.compile(br"<(?:[\w.-]+:)?journal-title[^>]*>([^<]{1,300})", re.I)
_PMID = re.compile(br"pub-id-type\s*=\s*['\"]pmid['\"][^>]*>\s*(\d+)", re.I)
_ARCHIVE = re.compile(r"PMC(\d+)_PMC(\d+)\.xml\.gz", re.I)
# Roots we expect. Any other root still yields its direct <article> children;
# the walker logs the unexpected name so a format change is visible.
_KNOWN_ROOTS = {"pmc-articleset", "article-set", "articles", "article"}
_SUPPL_NAME = re.compile(
    r"(supplement|supp\.|_s\d|-s\d|mmc\d|\.xlsx|\.xls|\.csv|\.tsv|\.zip|\.docx|\.tar|\.gz)",
    re.I,
)
# PMC OA metadata publishes s3:// object URLs. The public bucket is read over
# anonymous HTTPS, matching the ListObjects and GET URLs already used by ingest.
_PMC_OA_BUCKET = "pmc-oa-opendata"
_PMC_OA_HTTPS = "https://pmc-oa-opendata.s3.amazonaws.com/"
_PLOS_JOURNAL = {
    "plos biology": "biology",
    "plos medicine": "medicine",
    "plos genetics": "biology",
    "plos pathogens": "biology",
    "plos neglected tropical diseases": "medicine",
    "plos computational biology": "biology",
    "plos clinical trials": "medicine",
}


def scan_flags(xml: bytes) -> tuple[bool, bool, bool, int]:
    """Return has_tables, has_supplementary, has_statistics, n_refs from raw JATS."""
    has_tables = _TABLE.search(xml) is not None
    has_supplementary = _SUPPL.search(xml) is not None
    has_statistics = _STAT.search(xml) is not None
    n_refs = len(_REF.findall(xml))
    return has_tables, has_supplementary, has_statistics, n_refs


def supplementary_files(xml: bytes) -> list[dict]:
    """Links from supplementary-material elements. Figures are not included."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []
    files: list[dict] = []
    seen: set[str] = set()
    for element in root.iter():
        if local(element.tag) != "supplementary-material":
            continue
        href = _href(element)
        label = ""
        for child in element.iter():
            if local(child.tag) == "label" and child.text:
                label = child.text.strip()
                break
        name = label or _name_from_url(href)
        url = href or ""
        if not url and not name:
            continue
        key = url or name
        if key in seen:
            continue
        seen.add(key)
        files.append({"name": name or "supplementary", "url": url, "role": "supplementary"})
    return files


def supplementary_from_urls(urls: list[str]) -> list[dict]:
    files: list[dict] = []
    for url in urls:
        if not url or not _SUPPL_NAME.search(url):
            continue
        files.append({"name": _name_from_url(url), "url": url, "role": "supplementary"})
    return files


def parse_oa_listing(html: str) -> list[str]:
    """Europe PMC OA archive names, newest PMCID range first."""
    found = {match.group(0) for match in _ARCHIVE.finditer(html)}
    return sorted(found, key=_archive_start, reverse=True)


def parse_archive_cursor(cursor: str | None) -> tuple[str | None, int, bool]:
    """Return archive name, next article index, and whether that archive is finished."""
    text = (cursor or "").strip()
    if not text:
        return None, 0, False
    if "#" not in text:
        return text, 0, False
    name, _, tail = text.partition("#")
    if tail == "done":
        return name, 0, True
    try:
        index = int(tail)
    except ValueError:
        index = 0
    return name or None, max(index, 0), False


def archives_from(names: list[str], cursor: str | None) -> tuple[list[str], int]:
    """Archives still to read, and the article index to start at in the first one."""
    name, index, done = parse_archive_cursor(cursor)
    if name is None:
        return list(names), 0
    if name in names:
        start = names.index(name)
        if done:
            return names[start + 1 :], 0
        return names[start:], index
    start_id = _archive_start(name)
    # The named archive left the listing. Continue with older ranges.
    return [item for item in names if _archive_start(item) < start_id], 0


def iter_article_xml(payload: bytes) -> Iterator[bytes]:
    """Yield each article from a JATS document or a pmc-articleset, gzip or plain."""
    if payload[:2] != b"\x1f\x8b":
        payload = decode_xml_bytes(payload)
    stream = _open_xml_stream(payload)
    try:
        yield from iter_article_xml_stream(stream)
    finally:
        close = getattr(stream, "close", None)
        if close is not None:
            close()


def iter_article_xml_stream(stream) -> Iterator[bytes]:
    """Yield each `<article>` that is the document or a direct child of the root.

    Europe PMC OA gzips use `<articles>`. Older files use `<pmc-articleset>` or
    `<article-set>`. A nested article (inside `sub-article`) is not a separate
    document. Finished articles are detached so the set does not accumulate.
    """
    elements: list[ET.Element] = []
    announced = False
    for event, elem in ET.iterparse(stream, events=("start", "end")):
        if event == "start":
            if not elements and not announced:
                root_name = local(elem.tag) or "unknown"
                if root_name not in _KNOWN_ROOTS:
                    print(
                        f"corpus archive root {root_name!r} is not a known set; "
                        "yielding its article children",
                        flush=True,
                    )
                announced = True
            elements.append(elem)
            continue
        elements.pop()
        if local(elem.tag) != "article":
            continue
        parent = elements[-1] if elements else None
        # After the article is popped, one remaining element means it is the root.
        direct = parent is None or len(elements) == 1
        payload = ET.tostring(elem, encoding="utf-8") if direct else None
        if parent is not None:
            parent.remove(elem)
        else:
            elem.clear()
        if payload is not None:
            yield payload


def iter_archive_members(stream, name: str) -> Iterator[bytes]:
    """Yield one XML document from a gzip XML set or a tar.gz, without reading the next member early.

    `.xml.gz` is a `pmc-articleset`. `.tar.gz` is streamed with tarfile mode `r|gz`;
    non-XML members are discarded in chunks.
    """
    import gzip

    lower = name.lower()
    if lower.endswith(".tar.gz") or lower.endswith(".tgz"):
        yield from _iter_tar_members(stream)
        return
    if lower.endswith(".gz"):
        gz = gzip.GzipFile(fileobj=stream)
        try:
            yield from iter_article_xml_stream(gz)
        finally:
            gz.close()
        return
    yield from iter_article_xml_stream(stream)


def _iter_tar_members(stream) -> Iterator[bytes]:
    import tarfile

    with tarfile.open(fileobj=stream, mode="r|gz") as archive:
        for member in archive:
            extracted = archive.extractfile(member)
            if extracted is None:
                continue
            lower = member.name.lower()
            if member.size > 20_000_000 or not lower.endswith((".xml", ".nxml")):
                _discard(extracted)
                continue
            yield decode_xml_bytes(extracted.read())


def _discard(handle) -> None:
    while handle.read(1024 * 1024):
        pass


def parse_inventory_csv(text: str) -> list[tuple[str, str]]:
    """PMC OA inventory rows as (object key, last-modified)."""
    rows: list[tuple[str, str]] = []
    reader = csv.reader(io.StringIO(text))
    for record in reader:
        if len(record) < 2:
            continue
        key = record[1].strip().strip('"')
        modified = record[2].strip().strip('"') if len(record) > 2 else ""
        if key.startswith("metadata/") and key.endswith(".json"):
            rows.append((key, modified))
    return rows


def parse_list_objects(xml: bytes) -> tuple[list[str], str | None]:
    """S3 ListObjectsV2 keys and the next continuation token."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return [], None
    keys: list[str] = []
    token = None
    truncated = False
    for element in root.iter():
        name = local(element.tag)
        if name == "Key" and element.text:
            keys.append(element.text.strip())
        elif name == "NextContinuationToken" and element.text:
            token = element.text.strip()
        elif name == "IsTruncated" and element.text:
            truncated = element.text.strip().lower() == "true"
    if not truncated:
        token = None
    return keys, token


def draft_from_xml(
    xml: bytes,
    *,
    source: str,
    source_url: str,
    xml_url: str | None,
    source_open: bool,
    default_field: str,
    require_checkable: bool,
    pmcid: str | None = None,
    pmid: str | None = None,
    doi: str | None = None,
    journal: str | None = None,
    license_hint: str | None = None,
    supplementary_hint: bool = False,
    retracted: bool = False,
) -> CorpusDraft | None:
    """Build a draft from JATS. Closed licenses return None."""
    if len(xml) > 20_000_000:
        return None
    has_tables, has_suppl, has_statistics, n_refs = scan_flags(xml)
    has_suppl = has_suppl or supplementary_hint
    checkable = has_tables or has_statistics or has_suppl or n_refs > 0
    if require_checkable and not checkable:
        return None
    try:
        parsed = parse_jats(xml)
    except ValueError:
        return None
    if parsed.closed:
        return None
    decision = classify_license(parsed.license or license_hint, source_open=source_open)
    if license_hint:
        decision = stricter(decision, classify_license(license_hint, source_open=source_open))
    if not decision.keep:
        return None
    has_tables = has_tables or any(item.kind == "table" for item in parsed.items)
    has_statistics = has_statistics or any(item.kind == "statistic" for item in parsed.items)
    if require_checkable and not (has_tables or has_statistics or has_suppl or n_refs > 0):
        return None
    journal_match = _JOURNAL.search(xml)
    journal_text = journal or (journal_match.group(1).decode("utf-8", "replace").strip() if journal_match else None)
    pmid_match = _PMID.search(xml)
    subject = ", ".join(parsed.subjects[:8])[:500] or None
    blob = " ".join(part for part in (parsed.title, journal_text or "", subject or "") if part)
    if source == "arxiv":
        # Category codes live in the subject line. Titles and URLs are not read.
        field = field_from_arxiv_metadata(subject) or default_field
    else:
        field = field_from_text(blob) or default_field
    manifest = supplementary_files(xml)
    return CorpusDraft(
        pmcid=clean_pmcid(pmcid or parsed.pmcid),
        pmid=clean_pmid(pmid or (pmid_match.group(1).decode() if pmid_match else None)),
        doi=clean_doi(doi or parsed.doi),
        title=(parsed.title or "")[:2000],
        trans_title=(parsed.trans_title or None),
        journal=(journal_text or None),
        year=parsed.year,
        field=field,
        subject=subject,
        license_raw=(parsed.license or license_hint or "")[:500] or None,
        license_code=decision.code,
        redistributable=decision.redistributable,
        source=source,
        source_url=source_url,
        xml_url=xml_url,
        xml=xml if decision.redistributable else None,
        manifest=manifest,
        has_tables=has_tables,
        has_supplementary=has_suppl or bool(manifest),
        has_statistics=has_statistics,
        n_refs=n_refs,
        retracted=retracted,
        abstract=(cap_abstract(parsed.abstract) if parsed.abstract else None),
    )


def draft_from_pmc_metadata(payload: dict, *, require_checkable: bool) -> CorpusDraft | None:
    """Index row from a PMC OA version JSON object. XML is fetched separately."""
    if not isinstance(payload, dict):
        return None
    if payload.get("is_retracted") is True:
        retracted = True
    else:
        retracted = False
    license_raw = str(payload.get("license_code") or "")
    source_open = bool(payload.get("is_pmc_openaccess")) or license_raw.casefold() in {"tdm", "cc-by", "cc0", "cc-by-sa"}
    decision = classify_license(license_raw, source_open=source_open or bool(payload.get("is_manuscript")))
    if license_raw.casefold() == "tdm":
        decision = classify_license("tdm", source_open=True)
    if not decision.keep and not retracted:
        return None
    pmcid = clean_pmcid(str(payload.get("pmcid") or ""))
    files = supplementary_from_urls(
        [pmc_oa_https_url(str(item)) for item in payload.get("media_urls") or [] if item]
    )
    citation = str(payload.get("citation") or "")
    year = _year_in(citation) or _year_in(str(payload.get("title") or ""))
    journal = citation.split(".", 1)[0].strip() if "." in citation else None
    title = str(payload.get("title") or "")[:2000]
    field = field_from_text(f"{title} {journal or ''}") or "medicine"
    has_suppl = bool(files)
    xml_url = pmc_oa_https_url(str(payload.get("xml_url") or "")) or None
    if require_checkable and not has_suppl and not xml_url and not retracted:
        return None
    source_url = f"https://www.ncbi.nlm.nih.gov/pmc/articles/{pmcid}/" if pmcid else (xml_url or "")
    return CorpusDraft(
        pmcid=pmcid,
        pmid=clean_pmid(str(payload.get("pmid") or "")) if payload.get("pmid") else None,
        doi=clean_doi(str(payload.get("doi") or "")) if payload.get("doi") else None,
        title=title,
        journal=journal,
        year=year,
        field=field,
        subject=None,
        license_raw=license_raw[:500] or None,
        license_code=decision.code,
        redistributable=decision.redistributable,
        source="pmc_oa",
        source_url=source_url,
        xml_url=xml_url,
        manifest=files,
        has_tables=False,
        has_supplementary=has_suppl,
        has_statistics=False,
        n_refs=0,
        retracted=retracted,
    )


def draft_from_europepmc_result(result: dict) -> dict:
    """Identifiers from one Europe PMC search hit. XML is fetched by the caller."""
    return {
        "pmcid": clean_pmcid(str(result.get("pmcid") or "")),
        "pmid": clean_pmid(str(result.get("pmid") or "")) if result.get("pmid") else None,
        "doi": clean_doi(str(result.get("doi") or "")) if result.get("doi") else None,
        "title": str(result.get("title") or ""),
        "journal": str(result.get("journalTitle") or "") or None,
        "year": _int_year(result.get("pubYear")),
        "license": str(result.get("license") or "") or None,
        "has_suppl": str(result.get("hasSuppl") or "").upper() == "Y",
        "open": str(result.get("isOpenAccess") or "").upper() == "Y",
    }


def draft_from_biorxiv(record: dict, *, server: str) -> CorpusDraft | None:
    if not isinstance(record, dict):
        return None
    decision = classify_license(str(record.get("license") or ""), source_open=False)
    if not decision.keep:
        return None
    doi = clean_doi(str(record.get("doi") or ""))
    if not doi:
        return None
    version = str(record.get("version") or "1")
    jats = str(record.get("jatsxml") or record.get("jats_xml") or "")
    if jats and not jats.startswith("http"):
        host = "www.medrxiv.org" if server == "medrxiv" else "www.biorxiv.org"
        jats = f"https://{host}{jats if jats.startswith('/') else '/' + jats}"
    if not jats:
        jats = f"https://www.{server}.org/content/{doi}v{version}.source.xml"
    category = str(record.get("category") or "")
    title = str(record.get("title") or "")[:2000]
    year = _int_year(str(record.get("date") or "")[:4])
    field = field_from_text(f"{category} {title}") or ("medicine" if server == "medrxiv" else "biology")
    return CorpusDraft(
        pmcid=None,
        pmid=None,
        doi=doi,
        title=title,
        journal=server,
        year=year,
        field=field,
        subject=category[:200] or None,
        license_raw=str(record.get("license") or "")[:500] or None,
        license_code=decision.code,
        redistributable=decision.redistributable,
        source=server,
        source_url=f"https://doi.org/{doi}",
        xml_url=jats,
        manifest=[],
        has_tables=False,
        has_supplementary=False,
        has_statistics=False,
        n_refs=0,
        retracted=False,
        abstract=cap_abstract(str(record.get("abstract") or "")),
    )


def draft_from_plos(doc: dict) -> CorpusDraft | None:
    if not isinstance(doc, dict):
        return None
    doi = clean_doi(str(doc.get("id") or doc.get("doi") or ""))
    if not doi or not doi.startswith("10.1371/"):
        return None
    journal = str(doc.get("journal") or "")
    title = doc.get("title_display") or doc.get("title") or ""
    if isinstance(title, list):
        title = title[0] if title else ""
    title = str(title)[:2000]
    year = _int_year(str(doc.get("publication_date") or "")[:4])
    mapped = _PLOS_JOURNAL.get(journal.casefold())
    field = mapped or field_from_text(f"{journal} {title}") or "other"
    decision = classify_license("CC BY", source_open=True)
    return CorpusDraft(
        pmcid=None,
        pmid=None,
        doi=doi,
        title=title,
        journal=journal or None,
        year=year,
        field=field,
        subject=journal or None,
        license_raw="CC BY",
        license_code=decision.code,
        redistributable=True,
        source="plos",
        source_url=f"https://doi.org/{doi}",
        xml_url=plos_xml_url(doi),
        manifest=[],
        has_tables=False,
        has_supplementary=False,
        has_statistics=False,
        n_refs=0,
        retracted=False,
    )


def plos_xml_url(doi: str) -> str:
    journal = "plosone"
    marker = "journal."
    if marker in doi:
        slug = doi.split(marker, 1)[1].split(".", 1)[0]
        journal = {
            "pbio": "plosbiology",
            "pmed": "plosmedicine",
            "pgen": "plosgenetics",
            "ppat": "plospathogens",
            "pntd": "plosntds",
            "pcbi": "ploscompbiol",
            "pone": "plosone",
            "pctr": "plosclinicaltrials",
        }.get(slug, "plosone")
    return f"https://journals.plos.org/{journal}/article/file?id={doi}&type=manuscript"


def europepmc_article_url(pmcid: str) -> str:
    return f"https://europepmc.org/articles/{pmcid}"


def europepmc_xml_url(pmcid: str) -> str:
    return f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML"


def _archive_start(name: str) -> int:
    match = _ARCHIVE.search(name)
    if not match:
        return 0
    return int(match.group(1))


def _href(element: ET.Element) -> str:
    for key, value in element.attrib.items():
        if key == "href" or key.endswith("}href"):
            return str(value).strip()
    return ""


def _name_from_url(url: str) -> str:
    if not url:
        return "supplementary"
    tail = url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    return tail or "supplementary"


def _open_xml_stream(payload: bytes):
    if payload[:2] == b"\x1f\x8b":
        import gzip

        return gzip.GzipFile(fileobj=io.BytesIO(payload))
    return io.BytesIO(payload)


def pmc_oa_https_url(url: str) -> str:
    """Return a fetchable PMC OA URL. Public s3:// objects become HTTPS."""
    text = _strip_md5((url or "").strip())
    if not text:
        return ""
    parsed = urlsplit(text)
    if parsed.scheme.lower() == "s3" and parsed.netloc.lower() == _PMC_OA_BUCKET:
        key = parsed.path.lstrip("/")
        if key:
            return _PMC_OA_HTTPS + key
    return text


def _strip_md5(url: str) -> str:
    if not url:
        return ""
    return url.split("?", 1)[0]


def _year_in(text: str) -> int | None:
    match = re.search(r"\b(19|20)\d{2}\b", text)
    if not match:
        return None
    return int(match.group(0))


def _int_year(value: object) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if len(text) >= 4 and text[:4].isdigit():
        year = int(text[:4])
        if 1600 <= year <= 2100:
            return year
    return None
