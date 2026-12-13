"""Broad fields a contributor can prefer. Bots never request a paper.

Classification uses the primary OpenAlex field name when that record exists.
Title, journal, and subject text are a fallback, matched on words. A hit on
"physical" or "mathematical" is not physics or math: those words show up in
bone-mass studies and in neuroscience tables.
"""

import re

FIELDS = (
    "biology",
    "medicine",
    "chemistry",
    "physics",
    "math",
    "psychology",
    "social_science",
    "other",
)

ANY = "any"

# Life and health outrank math and physics when a title names both.
_TEXT_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bpsycholog|\banxiety\b"), "psychology"),
    (re.compile(r"\bneuroscien|\bneuro\b|\bbiophys"), "biology"),
    (re.compile(r"\bimmun"), "biology"),
    (re.compile(r"\bgenom"), "biology"),
    (re.compile(r"\bphysiolog|\blactate\b|\bvo2\b|\boxygen uptake\b"), "biology"),
    (re.compile(r"\bbiolog|\bbiomed|\bgenetic|\bbioinformatic|\bbiochem"), "biology"),
    (re.compile(
        r"\bmedic|\bhealth\b|\bclinical\b|\bpatients?\b|\bsurger|"
        r"\bblood\b|"
        r"\btumo[u]?rs?\b|\bcancer\b|\bcarcinoma|\blesions?\b|"
        r"\bradiolog|\bnuclear medicine\b|\bpositron|\bcomputed tomography\b|"
        r"\bmagnetic resonance\b|\bstandardized uptake\b|\bfmri\b|"
        r"\bpet\b|\bsuv\b|\btmtv\b|\bdect\b|\bspect\b|\bmri\b|\bct\b|"
        r"\bdiagnos|\bdiseases?\b|\binfecti|\bleptospir"
    ), "medicine"),
    (re.compile(r"\bchem"), "chemistry"),
    (re.compile(r"\bsocial\b"), "social_science"),
)
_FIELD_RANK = (
    "psychology",
    "biology",
    "medicine",
    "chemistry",
    "social_science",
    "physics",
    "math",
)

# OpenAlex field display names. The domain "Physical Sciences" is not physics:
# it also covers chemistry, earth science, and materials.
_OPENALEX_FIELD = {
    "medicine": "medicine",
    "nursing": "medicine",
    "health professions": "medicine",
    "dentistry": "medicine",
    "pharmacology, toxicology and pharmaceutics": "medicine",
    "biochemistry, genetics and molecular biology": "biology",
    "agricultural and biological sciences": "biology",
    "immunology and microbiology": "biology",
    "neuroscience": "biology",
    "veterinary": "biology",
    "chemistry": "chemistry",
    "chemical engineering": "chemistry",
    "materials science": "chemistry",
    "physics and astronomy": "physics",
    "mathematics": "math",
    "psychology": "psychology",
    "social sciences": "social_science",
    "economics, econometrics and finance": "social_science",
    "business, management and accounting": "social_science",
    "arts and humanities": "other",
    "computer science": "other",
    "engineering": "other",
    "earth and planetary sciences": "other",
    "environmental science": "other",
    "energy": "other",
    "decision sciences": "other",
}


def field_from_text(blob: str) -> str | None:
    """Life, health, and social wording. Title words never assign math or physics.

    "math anxiety" and "statistics" are not mathematics. A paper is math or
    physics only when field_from_openalex sees that primary topic.
    """
    text = blob.casefold()
    if "biograph" in text:
        text = text.replace("biograph", " ")
    hits = {field for pattern, field in _TEXT_RULES if pattern.search(text)}
    for field in _FIELD_RANK:
        if field in hits:
            return field
    return None


def _topic_text(topic: dict) -> str:
    parts = [str(topic.get("display_name") or "")]
    for key in ("subfield", "field"):
        block = topic.get(key) or {}
        if isinstance(block, dict):
            parts.append(str(block.get("display_name") or ""))
    return " ".join(parts)


def field_from_openalex(work: dict | None) -> str | None:
    """The primary topic's field. Later topics do not override it.

    A clinical or biological topic wins over a Physics and Astronomy or
    Mathematics label. Radiology and nuclear medicine are often filed there.
    """
    if not work:
        return None
    topics = [topic for topic in (work.get("topics") or []) if isinstance(topic, dict)]
    if not topics:
        return None
    primary = topics[0]
    # Only the primary topic. A later Mathematics topic must not relabel it.
    text_field = field_from_text(_topic_text(primary))
    block = primary.get("field") or {}
    openalex_field = None
    if isinstance(block, dict):
        name = str(block.get("display_name") or "").strip().casefold()
        openalex_field = _OPENALEX_FIELD.get(name)
    # Clinical, psychology, physiology, blood, and biochemistry wording wins
    # over a Mathematics or Physics and Astronomy label.
    if text_field:
        return text_field
    if openalex_field:
        return openalex_field
    domain = primary.get("domain") or {}
    if not isinstance(domain, dict):
        return None
    name = str(domain.get("display_name") or "").casefold()
    if "life sciences" in name:
        return "biology"
    if "health sciences" in name:
        return "medicine"
    if "social sciences" in name:
        return "social_science"
    return None


def reclassify_field(current: str, *, title: str = "", journal: str = "", subject: str = "") -> str:
    """Field for a stored paper from the text we still have.

    A second call returns the same field. Text that does not name a discipline
    leaves the stored field, except a physics or math label that came from
    the words "physical" or "mathematical" and nothing stronger.
    """
    blob = " ".join(part for part in (subject, title, journal) if part)
    mapped = field_from_text(blob)
    if mapped:
        return mapped
    text = blob.casefold()
    if current == "physics" and re.search(r"physical", text) and not re.search(r"\bphysics\b|\bphysical review\b", text):
        return "other"
    if current == "math" and re.search(r"\bmath\b|mathematical|statistics", text):
        return "other"
    return current if current in FIELDS or current == ANY else current
