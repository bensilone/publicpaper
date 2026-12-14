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
    (re.compile(
        r"\bsocial\b|\beducation\b|\btimss\b|\bpisa\b|\bstudents?\b|\bschools?\b|"
        r"\bcurriculum\b|\bteachers?\b|\bclassrooms?\b|\bachievement tests?\b"
    ), "social_science"),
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
    "education": "social_science",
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


# Subfields that must not inherit Mathematics or Physics and Astronomy.
# Statistics is a Mathematics subfield in OpenAlex, and it is where clinical,
# census, and network papers were landing in the math pool.
_PURE_MATH_SUBFIELDS = {
    "algebra and number theory",
    "geometry and topology",
    "discrete mathematics and combinatorics",
    "mathematical analysis",
    "analysis",
    "logic",
    "number theory",
    "mathematical physics",
}
_PURE_PHYSICS_SUBFIELDS = {
    "astronomy and astrophysics",
    "atomic and molecular physics, and optics",
    "condensed matter physics",
    "nuclear and high energy physics",
    "statistical and nonlinear physics",
    "acoustics and ultrasonics",
}


def _label(block: object) -> str:
    if isinstance(block, dict):
        name = str(block.get("display_name") or "").strip().casefold()
        if name:
            return name
        # OpenAlex field 33 and subfield 3304 are Education, under Social Sciences.
        ident = str(block.get("id") or "").rstrip("/").casefold()
        if ident.endswith("/fields/33") or ident.endswith("/subfields/3304"):
            return "education"
    return ""


def _from_subfield(name: str) -> str | None:
    """Map an OpenAlex subfield or topic label. Statistics is not mathematics."""
    key = name.strip().casefold()
    if not key:
        return None
    if key in _PURE_MATH_SUBFIELDS:
        return "math"
    if key in _PURE_PHYSICS_SUBFIELDS:
        return "physics"
    if re.search(r"psycholog|psychosocial", key):
        return "psychology"
    # Education is its own OpenAlex field. A topic name that mentions
    # mathematics, such as mathematics education, is still education.
    if re.search(r"\beducation\b", key):
        return "social_science"
    if re.search(
        r"sociolog|anthropolog|archaeolog|archeolog|demograph|political science|"
        r"geography|urban studies|communication|leisure|social work|"
        r"census|demograph",
        key,
    ):
        return "social_science"
    if re.search(
        r"biochem|molecular biology|cell biology|genetic|physiolog|biophysic|"
        r"microbiolog|immunolog|bioengineer|biotechnolog|biomedical|bioinformatic|enzyme",
        key,
    ):
        return "biology"
    if re.search(
        r"surgery|orthopedic|epidemiolog|radiolog|psychiatr|public health|"
        r"oncolog|nursing|dentistry|geriatr|gerontolog|rehabilitation|"
        r"cardiolog|nuclear medicine|internal medicine|clinical",
        key,
    ):
        return "medicine"
    if "statistic" in key or "theoretical computer science" in key:
        return "other"
    if re.search(r"computer science|software|information system|artificial intelligence", key):
        return "other"
    if re.search(r"organic chemistry|inorganic chemistry|analytical chemistry|physical chemistry", key):
        return "chemistry"
    return None


def _from_domain(name: str) -> str | None:
    key = name.strip().casefold()
    if "social sciences" in key:
        return "social_science"
    if "health sciences" in key:
        return "medicine"
    if "life sciences" in key:
        return "biology"
    return None


def _classify_levels(*, field: str, subfield: str, domain: str) -> str | None:
    """Domain and subfield override a Mathematics or Physics parent field.

    OpenAlex files Statistics and Probability under Mathematics, and files
    Mathematics under Physical Sciences. A social or clinical paper whose
    primary topic is a statistics method was therefore labeled math.
    """
    sub = _from_subfield(subfield)
    dom = _from_domain(domain)
    parent = _OPENALEX_FIELD.get(field.strip().casefold())
    if sub in {"medicine", "biology", "psychology", "social_science", "chemistry"}:
        return sub
    if dom in {"medicine", "biology", "social_science"} and parent in {None, "math", "physics", "other"}:
        return dom
    if sub == "other" and parent == "math":
        return dom or "other"
    if parent in {"math", "physics"}:
        if sub == "math" and parent == "math":
            return "math"
        if sub == "physics" and parent == "physics":
            return "physics"
        if sub is None and parent == "math" and subfield.strip() == "":
            return "math"
        if sub is None and parent == "physics" and subfield.strip() == "":
            return "physics"
        if sub in {"math", "physics"}:
            return sub
        return dom or "other"
    if parent:
        return parent
    if sub in {"math", "physics"}:
        return sub
    return dom


_CONCRETE = {"medicine", "biology", "psychology", "social_science", "chemistry"}


def _topic_key(topic: dict) -> tuple[str, str, str]:
    return (
        _label(topic.get("field")),
        _label(topic.get("subfield")),
        str(topic.get("display_name") or "").casefold(),
    )


def _iter_topics(work: dict) -> list[dict]:
    """Primary topic first. ``primary_topic`` wins when both are present."""
    listed = [topic for topic in (work.get("topics") or []) if isinstance(topic, dict)]
    primary = work.get("primary_topic")
    if not isinstance(primary, dict):
        return listed
    key = _topic_key(primary)
    rest = [topic for topic in listed if _topic_key(topic) != key]
    return [primary, *rest]


def _classify_topic(topic: dict) -> str | None:
    """One OpenAlex topic, from its domain, subfield, and its own label."""
    levels = _classify_levels(
        field=_label(topic.get("field")),
        subfield=_label(topic.get("subfield")),
        domain=_label(topic.get("domain")),
    )
    display = str(topic.get("display_name") or "")
    # The topic label is an OpenAlex category, not the paper title.
    named = _from_subfield(display) or _from_domain(display)
    text_field = field_from_text(display)
    if named in _CONCRETE and levels in {None, "math", "physics", "other"}:
        return named
    if text_field in _CONCRETE and levels in {None, "math", "physics", "other"}:
        return text_field
    if levels:
        return levels
    return named or text_field


def field_from_openalex(work: dict | None) -> str | None:
    """Field from the OpenAlex topic list.

    A pure mathematics primary stays mathematics, and a later mathematics
    topic does not relabel a medicine, biology, or social-science primary.
    Statistics, applied mathematics, and theoretical computer science are
    filed under Mathematics, and a physics method is often the first topic
    of a biology or archaeology paper. Those method primaries yield to a
    later life, health, social, or chemistry topic.
    """
    if not work:
        return None
    topics = _iter_topics(work)
    if not topics:
        return None
    primary = _classify_topic(topics[0])
    if primary == "math" or primary in _CONCRETE:
        return primary
    for topic in topics[1:]:
        later = _classify_topic(topic)
        if later in _CONCRETE:
            return later
    return primary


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
    # Subject stores the OpenAlex topic label. The subfield map applies to
    # that label only, not to words in the title.
    if current in {"math", "physics"} and subject:
        rescued = _from_subfield(subject) or _from_domain(subject)
        if rescued and rescued not in {"math", "physics"}:
            return rescued
    text = blob.casefold()
    if current == "physics" and re.search(r"physical", text) and not re.search(r"\bphysics\b|\bphysical review\b", text):
        return "other"
    if current == "math" and re.search(r"\bmath\b|mathematical|statistics", text):
        return "other"
    return current if current in FIELDS or current == ANY else current
