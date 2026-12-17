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
    "engineering",
    "computer_science",
    "psychology",
    "social_science",
    "other",
)

FIELD_LABELS = {
    "biology": "Biology",
    "medicine": "Medicine",
    "chemistry": "Chemistry",
    "physics": "Physics",
    "math": "Math",
    "engineering": "Engineering",
    "computer_science": "Computer Science",
    "psychology": "Psychology",
    "social_science": "Social science",
    "other": "Other",
}

ANY = "any"

# Life and health outrank math and physics when a title names both.
_TEXT_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(
        r"\bpsycholog|\banxiety\b|\bdepression\b|\bpersonality\b|\bcognitive\b|"
        r"\bbehavioral experiments?\b|\bbehavioural experiments?\b"
    ), "psychology"),
    (re.compile(r"\bneuroscien|\bneuro\b|\bbiophys"), "biology"),
    (re.compile(r"\bimmun"), "biology"),
    (re.compile(r"\bgenom"), "biology"),
    (re.compile(r"\bphysiolog|\blactate\b|\bvo2\b|\boxygen uptake\b"), "biology"),
    (re.compile(
        r"\bbiolog|\bbiomed|\bgenetic|\bbioinformatic|\bbiochem|"
        r"\bcyanobacter|\bpenicillium\b"
    ), "biology"),
    (re.compile(
        r"\bmedic|\bhealth\b|\bclinical\b|\bpatients?\b|\bsurger|"
        r"\bblood\b|"
        r"\btumo[u]?rs?\b|\bcancer\b|\bcarcinoma|\blesions?\b|"
        r"\bradiolog|\bnuclear medicine\b|\bpositron|\bcomputed tomography\b|"
        r"\bmagnetic resonance\b|\bstandardized uptake\b|\bfmri\b|"
        r"\bpet\b|\bsuv\b|\btmtv\b|\bdect\b|\bspect\b|\bmri\b|\bct\b|"
        r"\bdiagnos|\bdiseases?\b|\binfecti|\bleptospir|\bhospital\b|"
        r"\bhypertension\b|\bparkinson|\bretinopath|\bdiabet|"
        r"\bexcess mortality\b|\bcovid-19 pandemic\b|"
        r"\bquality of life\b|\bhealth[- ]care\b|\bhealthcare\b|"
        r"\badolescents?\b|\bcohort\b|\bcommunity\b"
    ), "medicine"),
    (re.compile(r"\bchem"), "chemistry"),
    (re.compile(
        r"\bsocial\b|\beducation\b|\btimss\b|\bpisa\b|\bstudents?\b|\bschools?\b|"
        r"\bcurriculum\b|\bteachers?\b|\bclassrooms?\b|\bachievement tests?\b"
    ), "social_science"),
    (re.compile(
        r"\bmachine learning\b|\bneural networks?\b|\bcnn\b|\bdeep learning\b|\bnlp\b|"
        r"\bnatural language processing\b|\balgorithms?\b|\bsoftware\b|\bdataset benchmarks?\b"
    ), "computer_science"),
    (re.compile(
        r"\bcircuits?\b|\bantennas?\b|\brfid\b|\bsensors?\b|\bmechanical\b|"
        r"\bcivil engineering\b|\bstructural\b|\belectrical\b"
    ), "engineering"),
)
# Medicine and education outrank psychology and computing. Neuroscience stays
# biology. A clinical title that also says "depression" stays medicine.
_FIELD_RANK = (
    "biology",
    "medicine",
    "social_science",
    "chemistry",
    "psychology",
    "computer_science",
    "engineering",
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
    # Veterinary medicine is medicine. Field id 34 is the same fact.
    "veterinary": "medicine",
    "chemistry": "chemistry",
    "chemical engineering": "chemistry",
    # Materials Science stays chemistry. It was already mapped there, and a
    # materials paper is closer to chemistry than to engineering.
    "materials science": "chemistry",
    "physics and astronomy": "physics",
    "mathematics": "math",
    "psychology": "psychology",
    "social sciences": "social_science",
    "education": "social_science",
    "economics, econometrics and finance": "social_science",
    "business, management and accounting": "social_science",
    "arts and humanities": "social_science",
    "computer science": "computer_science",
    "engineering": "engineering",
    # Energy had no closer field than "other". It is engineering.
    "energy": "engineering",
    "earth and planetary sciences": "other",
    "environmental science": "other",
    "decision sciences": "other",
}


_CLINICAL = re.compile(
    r"\bclinical\b|\bpatients?\b|\bhospital\b|\bsurger|\bhypertension\b|"
    r"\bparkinson|\bretinopath|\bdiabet|\bdiagnos|"
    r"\bquality of life\b|\bhealth[- ]care\b|\bhealthcare\b|"
    r"\badolescents?\b|\bcohort\b|\bcommunity\b"
)
_SCHOOL = re.compile(
    r"\bstudents?\b|\bschools?\b|\btimss\b|\bpisa\b|\bcurriculum\b|"
    r"\bteachers?\b|\bclassrooms?\b|\bachievement tests?\b"
)
_EDU_ARTS = re.compile(
    r"\beducation\b|\bpedagog|\bcurriculum\b|\bteachers?\b|\bclassrooms?\b|"
    r"\bstudents?\b|\bschools?\b|\bart education\b|\bvisual arts\b|"
    r"\barts and humanities\b|\bhumanities\b"
)


def field_from_text(blob: str) -> str | None:
    """Life, health, and social wording. Title words never assign math or physics.

    "math anxiety" and "statistics" are not mathematics. A paper is math or
    physics only when field_from_openalex sees that primary topic. An arXiv
    category is classified by field_from_arxiv_metadata, not by this scan.
    """
    text = blob.casefold()
    if "biograph" in text:
        text = text.replace("biograph", " ")
    hits = {field for pattern, field in _TEXT_RULES if pattern.search(text)}
    # fMRI and other imaging words are medicine, but they do not outrank
    # psychology. Disease, diagnosis, patients, and hospital do.
    if "psychology" in hits and "medicine" in hits:
        if _CLINICAL.search(text) is None:
            hits.discard("medicine")
    # "Educational psychology" is psychology. School, students, and tests are not.
    if "psychology" in hits and "social_science" in hits:
        if re.search(r"psycholog", text) and _SCHOOL.search(text) is None:
            hits.discard("social_science")
    # Education and the arts are social science, not medicine or biology,
    # unless the title is also clinical.
    if "social_science" in hits and _EDU_ARTS.search(text) and _CLINICAL.search(text) is None:
        hits.discard("medicine")
        hits.discard("biology")
    for field in _FIELD_RANK:
        if field in hits:
            return field
    return None


# Official arXiv archive codes. A hostname such as cs.ut.ee or math.ox.ac.uk
# is not in this set. Free text and URLs are not scanned.
_CS_CODES = (
    "ai ar cc ce cg cl cr cv cy db dc dl dm ds et fl gl gr gt hc ir it lg lo "
    "ma mm ms na ne ni oh os pf pl ro sc sd se si sy"
).split()
_MATH_CODES = (
    "ac ag ap at ca co ct cv dg ds fa gm gn gr gt ho it kt lo mg na nt oa oc "
    "pr qa ra rt sg sp st"
).split()
_PHYSICS_DOT = (
    "acc-ph app-ph ao-ph atm-clus atom-ph bio-ph chem-ph class-ph comp-ph data-an "
    "ed-ph flu-dyn gen-ph geo-ph hist-ph ins-det med-ph optics plasm-ph pop-ph "
    "soc-ph space-ph"
).split()
_COND_MAT = (
    "dis-nn mes-hall mtrl-sci other quant-gas soft stat-mech str-el supr-con"
).split()
_ASTRO = ("co ep ga he im sr").split()
_QBIO = ("bm cb gn mn nc ot pe qm sc to").split()
_STAT = ("ap co me ml ot th").split()
_ARXIV_FIELDS = {
    **{f"cs.{code}": "computer_science" for code in _CS_CODES},
    **{f"math.{code}": "math" for code in _MATH_CODES},
    **{f"physics.{code}": "physics" for code in _PHYSICS_DOT},
    **{f"cond-mat.{code}": "physics" for code in _COND_MAT},
    **{f"astro-ph.{code}": "physics" for code in _ASTRO},
    **{f"q-bio.{code}": "biology" for code in _QBIO},
    **{f"stat.{code}": "other" for code in _STAT},
    "astro-ph": "physics",
    "cond-mat": "physics",
    "hep-ex": "physics",
    "hep-lat": "physics",
    "hep-ph": "physics",
    "hep-th": "physics",
    "gr-qc": "physics",
    "quant-ph": "physics",
    "nucl-ex": "physics",
    "nucl-th": "physics",
    "nlin": "physics",
    "q-bio": "biology",
}
_ARXIV_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[.-][A-Za-z0-9]+)+")


def field_from_arxiv_metadata(*parts: str | None) -> str | None:
    """Map an arXiv category field. Titles, URLs, and other free text are not read.

    Pass the category or subject string from the arXiv record only.
    """
    for part in parts:
        if not part:
            continue
        for token in _ARXIV_TOKEN.findall(part):
            field = _ARXIV_FIELDS.get(token.casefold())
            if field:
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
        numbered = _bucket_from_openalex_id(ident)
        if numbered == "social_science" and (
            ident.endswith("/fields/33") or "/subfields/33" in ident
        ):
            return "education"
        if numbered == "computer_science":
            return "computer science"
        if numbered == "engineering":
            return "engineering"
        if numbered == "psychology":
            return "psychology"
    return ""


# OpenAlex field ids. Subfield ids use the same two-digit prefix (1702 is field 17).
_FIELD_ID_BUCKET = {
    "11": "biology",
    "12": "other",
    "13": "biology",
    "14": "social_science",
    "15": "chemistry",
    "16": "chemistry",
    "17": "computer_science",
    "18": "other",
    "19": "other",
    "20": "social_science",
    "21": "engineering",
    "22": "engineering",
    "23": "other",
    "24": "biology",
    "25": "chemistry",
    "26": "math",
    "27": "medicine",
    "28": "biology",
    "29": "medicine",
    "30": "medicine",
    "31": "physics",
    "32": "psychology",
    "33": "social_science",
    "34": "medicine",
    "35": "medicine",
    "36": "medicine",
}


def _bucket_from_openalex_id(ident: str) -> str | None:
    """Map OpenAlex field and subfield ids. Names still win when they are set."""
    match = re.search(r"/(fields|subfields)/(\d+)$", ident)
    if not match:
        return None
    kind, number = match.group(1), match.group(2)
    if kind == "subfields" and len(number) >= 4:
        number = number[:2]
    return _FIELD_ID_BUCKET.get(number)


# A health parent keeps medicine even when the subfield name looks biological.
_HEALTH_FIELD_NAMES = frozenset(
    {
        "medicine",
        "nursing",
        "health professions",
        "dentistry",
        "pharmacology, toxicology and pharmaceutics",
        "veterinary",
    }
)
# Biomedical and bioengineering words are biology only under these parents.
_LIFE_FIELD_NAMES = frozenset(
    {
        "biochemistry, genetics and molecular biology",
        "immunology and microbiology",
    }
)


def _from_subfield(name: str, *, parent_name: str = "") -> str | None:
    """Map an OpenAlex subfield or topic label.

    Statistics under Mathematics stays mathematics. Biomedical engineering
    stays engineering unless the parent field is biochemistry or immunology.
    A ``(medical)`` or ``(clinical)`` suffix is medicine.
    """
    key = name.strip().casefold()
    if not key:
        return None
    parent = parent_name.strip().casefold()
    if re.search(r"\(medical\)|\(clinical\)", key):
        return "medicine"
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
    biological = (
        r"biochem|molecular biology|cell biology|genetic|physiolog|biophysic|"
        r"microbiolog|immunolog|biotechnolog|bioinformatic|enzyme"
    )
    if parent in _LIFE_FIELD_NAMES:
        biological += r"|bioengineer|biomedical"
    if re.search(biological, key):
        return "biology"
    if re.search(
        r"surgery|orthopedic|epidemiolog|radiolog|psychiatr|public health|"
        r"oncolog|nursing|dentistry|geriatr|gerontolog|rehabilitation|"
        r"cardiolog|nuclear medicine|internal medicine|clinical",
        key,
    ):
        return "medicine"
    if "statistic" in key:
        if parent in {"mathematics", "math"}:
            return "math"
        return "other"
    if "theoretical computer science" in key:
        return "other"
    if "chemical engineering" in key:
        return "chemistry"
    if re.search(r"\bengineering\b", key):
        return "engineering"
    if re.search(r"computer science|software|information system|artificial intelligence", key):
        return "computer_science"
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
    """Subfield and field decide. The domain does not.

    OpenAlex files Statistics under Mathematics, and Mathematics under
    Physical Sciences. Health Sciences and Life Sciences are domains, so they
    must not turn an engineering or statistics topic into medicine or biology.
    """
    del domain
    field_name = field.strip().casefold()
    if field_name in _HEALTH_FIELD_NAMES:
        parent = "medicine"
    else:
        parent = _OPENALEX_FIELD.get(field_name)
    sub = _from_subfield(subfield, parent_name=field_name)
    if parent == "medicine" and sub in {None, "biology", "medicine", "other"}:
        return "medicine"
    if sub in {"medicine", "biology", "psychology", "social_science", "chemistry", "computer_science", "engineering"}:
        return sub
    if parent == "physics":
        if sub in _CONCRETE and sub != "physics":
            return sub
        return "physics"
    if parent == "math":
        if sub == "other":
            return "other"
        return "math"
    if parent:
        return parent
    if sub in {"math", "physics"}:
        return sub
    return None


_CONCRETE = {
    "medicine",
    "biology",
    "psychology",
    "social_science",
    "chemistry",
    "computer_science",
    "engineering",
}


def _topic_key(topic: dict) -> tuple[str, str, str]:
    return (
        _label(topic.get("field")),
        _label(topic.get("subfield")),
        str(topic.get("display_name") or "").casefold(),
    )


def _topic_sort_key(topic: dict) -> float:
    """Higher OpenAlex score first. Equal scores keep the order they arrived in."""
    try:
        return -float(topic.get("score") or 0)
    except (TypeError, ValueError):
        return 0.0


def _iter_topics(work: dict) -> list[dict]:
    """Primary topic first, then the rest by score. Input order does not matter."""
    listed = [topic for topic in (work.get("topics") or []) if isinstance(topic, dict)]
    listed.sort(key=_topic_sort_key)
    primary = work.get("primary_topic")
    if not isinstance(primary, dict):
        return listed
    key = _topic_key(primary)
    rest = [topic for topic in listed if _topic_key(topic) != key]
    return [primary, *rest]


_TOPIC_LABEL_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\brfid\b", re.I), "engineering"),
    (re.compile(r"art[- ]judg|aesthetic[- ]perception|aesthetic perception|perception and judg", re.I), "psychology"),
    (re.compile(r"hardware reliability", re.I), "engineering"),
    (re.compile(r"natural language|\bnlp\b|time[- ]series classification", re.I), "computer_science"),
    (re.compile(r"quantum comput|quantum algorithm", re.I), "computer_science"),
    (re.compile(r"knee[- ]rehab|total knee arthroplasty|knee rehabilitation", re.I), "medicine"),
    (re.compile(r"face recognition and analysis", re.I), "computer_science"),
    (re.compile(r"rarefied gas", re.I), "physics"),
    (re.compile(r"target trial", re.I), "medicine"),
    (re.compile(r"forecasting techniques|forecasting evaluation", re.I), "computer_science"),
)


def _topic_label_field(name: str) -> str | None:
    """A topic's own name, when OpenAlex filed that name under the wrong parent."""
    blob = name or ""
    for pattern, field in _TOPIC_LABEL_RULES:
        if pattern.search(blob):
            return field
    return None


def _ergonomics_field(name: str) -> str | None:
    """Human-factors ergonomics is engineering. Musculoskeletal ergonomics is medicine.

    OpenAlex moved these topics under Social Sciences in November 2026. The
    earlier home of human factors was biomedical engineering. A musculoskeletal
    disorder topic stays medicine unless the paper's other topics or its title
    are a device, which ``explain_field`` decides.
    """
    key = (name or "").casefold()
    if "ergonomic" not in key:
        return None
    if re.search(r"musculoskeletal|\bwmsd\b", key):
        return "medicine"
    return "engineering"


def _classify_topic(topic: dict) -> str | None:
    """One OpenAlex topic, from its domain, subfield, and its own label."""
    sub_block = topic.get("subfield") if isinstance(topic.get("subfield"), dict) else {}
    field_block = topic.get("field") if isinstance(topic.get("field"), dict) else {}
    display = str(topic.get("display_name") or "")
    topic_blob = " ".join((display, _label(sub_block), _label(field_block)))
    # Education and the arts stay out of the medicine and biology pools.
    if _EDU_ARTS.search(topic_blob) and _CLINICAL.search(topic_blob) is None:
        return "social_science"
    # A topic name outranks a parent field that OpenAlex assigned too broadly.
    # The topic's own name wins over its subfield, so musculoskeletal
    # ergonomics is medicine even when the subfield is Human Factors.
    named_label = _topic_label_field(display) or _topic_label_field(_label(sub_block))
    if named_label:
        return named_label
    if re.search(r"face recognition", display, re.I) and re.search(
        r"computer|engineering",
        f"{_label(sub_block)} {_label(field_block)}",
        re.I,
    ):
        return "computer_science"
    display_ergo = _ergonomics_field(display)
    if display_ergo:
        return display_ergo
    sub_ergo = _ergonomics_field(_label(sub_block))
    if sub_ergo == "engineering":
        return "engineering"
    # Bioinformatics and chemical engineering keep their existing fields even
    # when the numeric id sits under Computer Science or Engineering.
    # A biology-looking subfield does not override a medicine or engineering parent.
    field_name = _label(field_block)
    named_sub = _from_subfield(_label(sub_block), parent_name=field_name)
    if field_name in _HEALTH_FIELD_NAMES and named_sub in {None, "biology", "medicine", "other"}:
        return "medicine"
    if named_sub in {"biology", "medicine", "chemistry"}:
        return named_sub
    levels = _classify_levels(
        field=_label(field_block),
        subfield=_label(sub_block),
        domain=_label(topic.get("domain")),
    )
    id_bucket = _bucket_from_openalex_id(str(sub_block.get("id") or "")) or _bucket_from_openalex_id(
        str(field_block.get("id") or "")
    )
    if id_bucket in {"computer_science", "engineering", "psychology"} and levels in {
        None,
        "other",
        "social_science",
        "math",
        "physics",
    }:
        return id_bucket
    display = str(topic.get("display_name") or "")
    # The topic label is an OpenAlex category, not the paper title.
    named = _from_subfield(display) or _from_domain(display)
    text_field = field_from_text(display)
    # Topic-label words can correct a math or physics filing. Computing and
    # engineering keywords apply to titles with no OpenAlex record, not here,
    # or a method topic named "Algorithms" would hide a later biology topic.
    _label_override = {"medicine", "biology", "psychology", "social_science", "chemistry"}
    if named in _label_override and levels in {None, "math", "physics", "other"}:
        return named
    if text_field in _label_override and levels in {None, "math", "physics", "other"}:
        return text_field
    if levels:
        return levels
    return named or text_field


def _id_digits(value: object) -> str:
    text = str(value or "")
    match = re.search(r"(\d+)$", text.strip())
    return match.group(1) if match else ""


def topic_ids_from_work(work: dict | None) -> dict[str, str | None]:
    """Field and subfield ids and names from the primary topic. Empty when absent."""
    empty = {
        "topic_field_id": None,
        "topic_subfield_id": None,
        "topic_field": None,
        "topic_subfield": None,
    }
    if not isinstance(work, dict):
        return empty
    topic = work.get("primary_topic")
    if not isinstance(topic, dict):
        listed = work.get("topics") or []
        topic = listed[0] if listed and isinstance(listed[0], dict) else None
    if not isinstance(topic, dict):
        return empty
    field = topic.get("field") if isinstance(topic.get("field"), dict) else {}
    sub = topic.get("subfield") if isinstance(topic.get("subfield"), dict) else {}
    field_id = _id_digits(field.get("id"))
    sub_id = _id_digits(sub.get("id"))
    field_name = str(field.get("display_name") or "").strip()[:80]
    sub_name = str(sub.get("display_name") or "").strip()[:160]
    return {
        "topic_field_id": field_id or None,
        "topic_subfield_id": sub_id or None,
        "topic_field": field_name or None,
        "topic_subfield": sub_name or None,
    }


def field_from_stored_topic(
    *,
    field_id: str = "",
    subfield_id: str = "",
    field_name: str = "",
    subfield_name: str = "",
    subject: str = "",
) -> str | None:
    """Field from ids and names already stored on the row. No network call.

    A subject string counts only as an exact topic display name, or as an
    exact OpenAlex field name. A topic title is not scanned for keywords.
    """
    if field_id or subfield_id or field_name or subfield_name:
        work = {
            "primary_topic": {
                "display_name": subfield_name or field_name or subject or "",
                "field": {
                    "id": f"https://openalex.org/fields/{field_id}" if field_id else "",
                    "display_name": field_name,
                },
                "subfield": {
                    "id": f"https://openalex.org/subfields/{subfield_id}" if subfield_id else "",
                    "display_name": subfield_name,
                },
            }
        }
        mapped = field_from_openalex(work)
        if mapped:
            return mapped
    label = subject.strip()
    if not label:
        return None
    from publicpapers.topics import field_for_topic_name

    mapped = field_for_topic_name(label)
    if mapped:
        return mapped
    # Exact field display name only. "Communication" inside a topic title is not social science.
    return _OPENALEX_FIELD.get(label.casefold())


# Title and abstract signals. A hit is a tie-break, not a field by itself.
# Generic words (attention, reading, questionnaire, forecasting, reliability) are
# not rules. A stored field changes only when a phrase agrees with a topic.
_KEYWORD_WEIGHT = 0.15
_FIELD_MARGIN = 0.2
_DISCIPLINE = {"medicine", "biology", "social_science", "chemistry", "psychology"}
_ML_TERMS = re.compile(
    r"\bmachine learning\b|\bneural\b|\bdeep learning\b|\bbenchmark\b|"
    r"\bclassification\b|\balgorithm|\bdataset\b|\bmodel\b",
    re.I,
)
_PARTICIPANTS = re.compile(r"\bparticipants?\b|\bexperiment", re.I)
_ART_EXPERIMENT = re.compile(r"\bart[- ]judg(?:e)?ment\b|\baesthetic[- ]perception\b", re.I)
_SCALE_OR_QUESTIONNAIRE = re.compile(r"\bquestionnaire\b|\bscale\b", re.I)
_KEYWORD_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\brfid\b|\bwind[- ]turbine\b|\bfootwear\b|\bbiomechan|\bjoint kinetics\b",
            re.I,
        ),
        "engineering",
    ),
    (re.compile(r"\bfaers\b|\bknee[- ]rehab\b", re.I), "medicine"),
    (
        re.compile(
            r"\binsight scale\b|\bself[- ]reflection\b|\bart[- ]judg(?:e)?ment\b|"
            r"\battention (?:study|task)\b|\bperception (?:study|task)\b|"
            r"\breading (?:study|task)\b",
            re.I,
        ),
        "psychology",
    ),
    (
        re.compile(
            r"\bnatural language processing\b|\btime[- ]series classification\b|"
            r"\bclassification benchmark\b",
            re.I,
        ),
        "computer_science",
    ),
    (re.compile(r"\btimss\b", re.I), "social_science"),
)


def keyword_field(text: str) -> str | None:
    """One specific title or abstract phrase, or None.

    Bare attention, reading, perception, questionnaire, forecasting, education,
    antenna, yaw, rehab, and adverse-event words are not hits. Time-series
    forecasting counts only next to a machine-learning term. Hardware
    reliability counts only when the text is not a questionnaire or a scale.
    Visual attention counts only with participants or an experiment.
    """
    blob = text or ""
    if _ART_EXPERIMENT.search(blob) and _PARTICIPANTS.search(blob):
        return "psychology"
    if re.search(r"\bvisual attention\b", blob, re.I) and _PARTICIPANTS.search(blob):
        return "psychology"
    if re.search(r"\bhardware reliability\b|\breliability test\b", blob, re.I):
        if _SCALE_OR_QUESTIONNAIRE.search(blob) is None:
            return "engineering"
    if re.search(r"\btime[- ]series forecasting\b", blob, re.I) and _ML_TERMS.search(blob):
        return "computer_science"
    for pattern, field in _KEYWORD_RULES:
        if pattern.search(blob):
            return field
    return None


def _topic_weight(topic: dict, index: int) -> float:
    raw = topic.get("score")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = 0.0
    if value > 0:
        return value
    if index == 0:
        return 1.0
    return 0.5 / index


_MORTALITY_PHRASE = re.compile(r"\bexcess mortality\b|\bcovid-19\b|\btarget trial\b", re.I)


def _math_method_subfield(topic: dict) -> bool:
    """Statistics and Modeling and Simulation are methods filed under Mathematics."""
    subfield = _label(topic.get("subfield") if isinstance(topic.get("subfield"), dict) else {})
    return "statistic" in subfield or "modeling and simulation" in subfield


def _method_primary(topic: dict, classified: str | None) -> bool:
    """Statistics, modeling, and physics methods yield. A pure math primary does not.

    Statistics and Modeling and Simulation are classified as math when they are
    the only topic. They still yield when a later discipline topic is present.
    """
    display = str(topic.get("display_name") or "")
    # Quantum computing filed under physics is computer science, and it is still
    # a method: a later biology or medicine topic keeps the paper.
    if classified == "computer_science" and re.search(r"quantum comput|quantum algorithm", display, re.I):
        return True
    subfield = _label(topic.get("subfield") if isinstance(topic.get("subfield"), dict) else {})
    if _math_method_subfield(topic) or "theoretical computer science" in subfield:
        return True
    if classified == "math":
        return False
    if classified in {"other", "physics"}:
        return True
    return False


def _topic_ref(topic: dict) -> str:
    ident = str(topic.get("id") or "")
    if ident:
        return ident.rstrip("/").rsplit("/", 1)[-1]
    field = topic.get("field") if isinstance(topic.get("field"), dict) else {}
    sub = topic.get("subfield") if isinstance(topic.get("subfield"), dict) else {}
    return _id_digits(sub.get("id")) or _id_digits(field.get("id"))


def _topic_is_arts(topic: dict) -> bool:
    return _label(topic.get("field") if isinstance(topic.get("field"), dict) else {}) == "arts and humanities"


def _topic_is_psych_or_neuro(topic: dict) -> bool:
    field = _label(topic.get("field") if isinstance(topic.get("field"), dict) else {})
    sub = _label(topic.get("subfield") if isinstance(topic.get("subfield"), dict) else {})
    blob = f"{field} {sub}"
    return "psychology" in blob or "neuroscience" in blob


def _language_or_arts(topics: list[dict]) -> bool:
    for topic in topics:
        field = _label(topic.get("field") if isinstance(topic.get("field"), dict) else {})
        sub = _label(topic.get("subfield") if isinstance(topic.get("subfield"), dict) else {})
        if field == "arts and humanities" or "language" in sub or "linguistic" in sub:
            return True
    return False


def personality_anxiety(text: str) -> bool:
    """Personality and anxiety wording that is psychology, not linguistics."""
    blob = text or ""
    if re.search(r"\banxiety sensitivity\b|\bspeaking anxiety\b|\bbig five\b", blob, re.I):
        return True
    return bool(re.search(r"\bpersonality\b", blob, re.I) and re.search(r"\banxiety\b", blob, re.I))


def _art_experiment(text: str) -> bool:
    """Art-judgement and aesthetic-perception studies with participants."""
    return bool(_ART_EXPERIMENT.search(text) and _PARTICIPANTS.search(text))


def _reading_study(text: str) -> bool:
    return bool(re.search(r"\breading (?:study|task)\b", text or "", re.I))


def _neuroscience_topic(topics: list[dict]) -> bool:
    for topic in topics:
        blob = " ".join(
            (
                _label(topic.get("field") if isinstance(topic.get("field"), dict) else {}),
                _label(topic.get("subfield") if isinstance(topic.get("subfield"), dict) else {}),
                str(topic.get("display_name") or ""),
            )
        )
        if "neuroscien" in blob:
            return True
    return False


_CLINICAL_TOPIC = re.compile(
    r"surgery|patient|disease|cancer|clinical|epidemi|cardio|nursing|hospital|ehr\b|health record",
    re.I,
)
# A device, not a measurement method. Activity recognition and pose recognition
# are how WMSD papers measure posture, so they do not count.
_DEVICE_CONTEXT = re.compile(
    r"\b(arduino|\biot\b|desk lamp|sensor device|wearable hardware|wearable device|"
    r"wearable sensor|microcontroller|\bembedded\b)\b",
    re.I,
)


def _topic_blob(topic: dict) -> str:
    field = topic.get("field") if isinstance(topic.get("field"), dict) else {}
    sub = topic.get("subfield") if isinstance(topic.get("subfield"), dict) else {}
    return " ".join((str(topic.get("display_name") or ""), _label(sub), _label(field)))


def _musculoskeletal_topic(topic: dict) -> bool:
    name = str(topic.get("display_name") or "").casefold()
    return "ergonomic" in name and re.search(r"musculoskeletal|\bwmsd\b", name) is not None


def _primary_is_clinical(topics: list[dict]) -> bool:
    """The primary topic name is clinical. A Medicine parent alone is not enough.

    Hardware reliability is filed under Medicine and is not clinical. A clinical
    NLP or knee paper names the clinical topic and must keep it.
    """
    if not topics:
        return False
    return _CLINICAL_TOPIC.search(_topic_blob(topics[0])) is not None


def _device_context(text: str, topics: list[dict]) -> bool:
    """True when the title or a topic names a device.

    An engineering or computer-science sibling is not enough. Activity
    recognition and pose recognition are the measurement method in
    occupational-health papers.
    """
    if _DEVICE_CONTEXT.search(text or ""):
        return True
    return any(_DEVICE_CONTEXT.search(_topic_blob(topic)) for topic in topics)


def _rehome_device_ergonomics(
    text: str,
    scores: dict[str, float],
    scored: list[tuple[str | None, float, dict]],
) -> None:
    """Musculoskeletal ergonomics stays medicine unless the paper is a device."""
    topics = [topic for _field, _weight, topic in scored]
    if not _device_context(text, topics):
        return
    moved = 0.0
    for field, weight, topic in scored:
        if field == "medicine" and _musculoskeletal_topic(topic):
            moved += weight
    if moved <= 0 or "medicine" not in scores:
        return
    scores["medicine"] = scores.get("medicine", 0.0) - moved
    if scores["medicine"] <= 0:
        scores.pop("medicine", None)
    scores["engineering"] = scores.get("engineering", 0.0) + moved


def _apply_title_phrase(
    text: str,
    scores: dict[str, float],
    topics: list[dict],
    primary_field: str | None,
) -> None:
    """A title phrase may correct an engineering primary. A clinical primary stays.

    NLP in a title does not move a medicine topic. Knee rehab does not move a
    clinical topic. Hardware reliability leaves medicine only when the topic
    name itself is not clinical.
    """
    blob = text or ""
    clinical = _primary_is_clinical(topics)
    if (
        re.search(r"\bhardware reliability\b", blob, re.I)
        and scores.get("medicine", 0.0) >= scores.get("engineering", 0.0)
        and scores.get("medicine")
        and not clinical
    ):
        scores["engineering"] = scores.get("engineering", 0.0) + scores.pop("medicine")
    if (
        re.search(r"\bknee[- ]rehab\b|\bknee rehabilitation\b", blob, re.I)
        and primary_field == "engineering"
        and not clinical
        and scores.get("engineering")
    ):
        scores["medicine"] = scores.get("medicine", 0.0) + scores.pop("engineering")
    if (
        re.search(r"\bnatural language\b|\btime[- ]series classification\b", blob, re.I)
        and primary_field == "engineering"
        and not clinical
        and scores.get("engineering")
        and "computer_science" not in scores
    ):
        scores["computer_science"] = scores.pop("engineering")
    # RFID tag antennas under a networks topic are engineering. An unrelated
    # AI topic that merely mentions RFID in the title stays computer science.
    if (
        re.search(r"\brfid\b", blob, re.I)
        and re.search(r"\bantennas?\b", blob, re.I)
        and scores.get("computer_science")
        and "engineering" not in scores
        and any(re.search(r"network", _topic_blob(topic), re.I) for topic in topics)
    ):
        scores["engineering"] = scores.pop("computer_science")
    if re.search(r"art-education|ai-generated paintings", blob, re.I) and scores.get("biology"):
        if _neuroscience_topic(topics):
            scores["psychology"] = scores.get("psychology", 0.0) + scores.pop("biology")
    if (
        re.search(r"electrical stimulation", blob, re.I)
        and re.search(r"\bpain\b|strength training", blob, re.I)
        and scores.get("engineering")
        and any("biomedical" in _topic_blob(topic) for topic in topics)
    ):
        scores["medicine"] = scores.get("medicine", 0.0) + scores.pop("engineering")
    if re.search(r"raman thermometry|milli-flows?", blob, re.I) and scores.get("math"):
        if any("applied mathematics" in _topic_blob(topic) for topic in topics):
            scores["physics"] = scores.pop("math")
    # Quantum computing written as a network: "quantum" plus CNN, convolutional,
    # neural network, or architecture search. "quantum-classical convolutional
    # neural networks" counts. A physics title that only says quantum does not.
    if (
        re.search(r"\bquantum\b", blob, re.I)
        and re.search(r"\bcnn\b|convolutional|neural networks?|architecture search", blob, re.I)
        and scores.get("physics")
        and "computer_science" not in scores
    ):
        scores["computer_science"] = scores.pop("physics")
    if re.search(r"stream-of-consciousness", blob, re.I) and scores.get("social_science"):
        scores["psychology"] = scores.get("psychology", 0.0) + scores.pop("social_science")
    if re.search(r"\bforecasting evaluation\b", blob, re.I) and set(scores) <= {"other", "math"}:
        if scores:
            scores.clear()
        scores["computer_science"] = 1.0


def _keyword_applies(scores: dict[str, float], topics: list[dict], bonus: str | None, current: str | None) -> bool:
    """Keyword weight is a tie-break, or the only signal when no topic exists.

    It does not override a stored field unless a topic subfield already maps
    to that same field.
    """
    if not bonus:
        return False
    if not topics:
        return not current or current not in FIELDS
    if len(scores) < 2:
        return False
    ordered = sorted(scores.values(), reverse=True)
    if ordered[0] - ordered[1] > _FIELD_MARGIN:
        return False
    if current and current in FIELDS and bonus != current:
        return bonus in scores
    return True


def explain_field(
    work: dict | None,
    *,
    title: str = "",
    abstract: str = "",
    current: str | None = None,
) -> dict:
    """Proposed field, score by field, and the top three topics.

    A statistics, modeling, or physics primary yields to a later life, health,
    social, chemistry, or psychology topic. A pure math primary stays. A stored
    math field whose primary is Statistics or Modeling and Simulation yields to
    an "excess mortality" or "COVID-19" phrase when no later discipline topic
    is present. A title phrase adds ``_KEYWORD_WEIGHT`` only when the top two
    topic fields are within ``_FIELD_MARGIN``, or when the work has no topics
    and no stored field.
    Overriding a stored field also needs the phrase to agree with a topic
    subfield. Arts and Humanities is social science only when Psychology and
    Neuroscience are absent from the top three. When ``current`` is set, the
    stored field stays unless the new one leads by ``_FIELD_MARGIN`` or the
    stored field is not among the topics.
    """
    text = " ".join(part for part in (title, abstract) if part)
    topics = _iter_topics(work or {})[:3]
    psych_neuro = any(_topic_is_psych_or_neuro(topic) for topic in topics)
    scored: list[tuple[str | None, float, dict]] = []
    scores: dict[str, float] = {}
    for index, topic in enumerate(topics):
        field = _classify_topic(topic)
        if psych_neuro and _topic_is_arts(topic) and field == "social_science":
            field = None
        weight = _topic_weight(topic, index)
        scored.append((field, weight, topic))
        if field:
            scores[field] = scores.get(field, 0.0) + weight
    later_discipline = any(field in _DISCIPLINE for field, _weight, _topic in scored[1:])
    if scored and _method_primary(topics[0], scored[0][0]):
        primary_field = scored[0][0]
        if primary_field and later_discipline:
            scores[primary_field] = scores.get(primary_field, 0.0) - scored[0][1]
            if scores[primary_field] <= 0:
                scores.pop(primary_field, None)
    # Do not require the stored field to already be math. A second pass would
    # otherwise put the row back, because the phrase only fired on the first.
    if (
        topics
        and _math_method_subfield(topics[0])
        and not later_discipline
        and _MORTALITY_PHRASE.search(text)
    ):
        scores.pop("math", None)
        scores["medicine"] = max(scores.get("medicine", 0.0), 1.0)
    if _art_experiment(text) and scores.get("social_science"):
        scores["psychology"] = scores.get("psychology", 0.0) + scores.pop("social_science")
    elif _art_experiment(text) and scores.get("biology") and _neuroscience_topic(topics):
        scores["psychology"] = scores.get("psychology", 0.0) + scores.pop("biology")
    elif _art_experiment(text) and not scores and (not current or current in {None, "", "social_science", "biology"}):
        scores["psychology"] = 1.0
    elif _reading_study(text) and scores.get("social_science"):
        scores["psychology"] = scores.get("psychology", 0.0) + scores.pop("social_science")
    elif personality_anxiety(text) and _language_or_arts(topics) and scores.get("social_science"):
        scores["psychology"] = scores.get("psychology", 0.0) + scores.pop("social_science")
    _rehome_device_ergonomics(text, scores, scored)
    _apply_title_phrase(text, scores, topics, scored[0][0] if scored else None)
    bonus = keyword_field(text)
    if _keyword_applies(scores, topics, bonus, current):
        scores[bonus] = scores.get(bonus, 0.0) + _KEYWORD_WEIGHT
    proposed = _choose_field(scores, current)
    details = [
        {
            "id": _topic_ref(topic),
            "name": str(topic.get("display_name") or ""),
            "field": field or "",
            "score": weight,
        }
        for field, weight, topic in scored
    ]
    return {"field": proposed, "scores": scores, "topics": details}


def _choose_field(scores: dict[str, float], current: str | None) -> str | None:
    if not scores:
        return None
    winner = max(scores, key=lambda field: (scores[field], field))
    if scores[winner] <= 0:
        return None
    if not current or current not in FIELDS:
        return winner
    held = scores.get(current, 0.0)
    if winner == current:
        return current
    if held <= 0:
        return winner
    if scores[winner] >= held + _FIELD_MARGIN:
        return winner
    return current


def field_from_openalex(
    work: dict | None,
    *,
    title: str = "",
    abstract: str = "",
    current: str | None = None,
) -> str | None:
    """Field from the top OpenAlex topics, weighted by score, plus a title tie-break.

    A pure mathematics primary stays mathematics. Statistics and a physics
    method yield to a later life, health, social, chemistry, or psychology
    topic. The OpenAlex domain is not a field.
    """
    if not work and not title and not abstract:
        return None
    return explain_field(work, title=title, abstract=abstract, current=current)["field"]


def topics_payload(work: dict | None) -> list[dict] | None:
    """Top three OpenAlex topics, with the score OpenAlex sent."""
    topics = _iter_topics(work or {})[:3]
    if not topics:
        return None
    payload = []
    for topic in topics:
        field = topic.get("field") if isinstance(topic.get("field"), dict) else {}
        sub = topic.get("subfield") if isinstance(topic.get("subfield"), dict) else {}
        domain = topic.get("domain") if isinstance(topic.get("domain"), dict) else {}
        payload.append(
            {
                "id": str(topic.get("id") or ""),
                "display_name": str(topic.get("display_name") or ""),
                "score": topic.get("score"),
                "field": {
                    "id": str(field.get("id") or ""),
                    "display_name": str(field.get("display_name") or ""),
                },
                "subfield": {
                    "id": str(sub.get("id") or ""),
                    "display_name": str(sub.get("display_name") or ""),
                },
                "domain": {"display_name": str(domain.get("display_name") or "")},
            }
        )
    return payload


def work_from_row(row) -> dict:
    """A work dict from stored top-3 topics, or from the one stored primary topic."""
    if row is None:
        return {}
    stored = getattr(row, "topics_json", None)
    if isinstance(stored, list) and any(isinstance(topic, dict) for topic in stored):
        return {"topics": [topic for topic in stored if isinstance(topic, dict)][:3]}
    field_id = getattr(row, "topic_field_id", None) or ""
    sub_id = getattr(row, "topic_subfield_id", None) or ""
    field_name = getattr(row, "topic_field", None) or ""
    sub_name = getattr(row, "topic_subfield", None) or ""
    if not any((field_id, sub_id, field_name, sub_name)):
        return {}
    return {
        "primary_topic": {
            "id": field_id,
            "display_name": sub_name or field_name,
            "field": {
                "id": f"https://openalex.org/fields/{field_id}" if field_id else "",
                "display_name": field_name,
            },
            "subfield": {
                "id": f"https://openalex.org/subfields/{sub_id}" if sub_id else "",
                "display_name": sub_name,
            },
        }
    }


def decide_field(
    row=None,
    paper=None,
    work_or_stored_topics=None,
    title: str = "",
    abstract: str = "",
    current: str | None = None,
) -> dict:
    """One field decision for a fetched work or for topics already stored.

    ``apply_topic_fields`` and ``reclassify_stored`` both call this. A second
    call with the same topics, title, and current field returns the same field.
    """
    work = work_or_stored_topics if isinstance(work_or_stored_topics, dict) else {}
    if not work:
        work = work_from_row(row) or work_from_row(paper)
    if not title:
        title = " ".join(
            part
            for part in (
                getattr(row, "title", "") or "" if row is not None else "",
                getattr(paper, "title", "") or "" if paper is not None else "",
            )
            if part
        )
    if not abstract:
        abstract = " ".join(
            part
            for part in (
                getattr(row, "abstract_text", "") or "" if row is not None else "",
                getattr(paper, "abstract_text", "") or "" if paper is not None else "",
            )
            if part
        )
    if current is None:
        current = (getattr(paper, "field", None) if paper is not None else None) or (
            getattr(row, "field", None) if row is not None else None
        )
    return explain_field(work, title=title, abstract=abstract, current=current or None)


def clinical_medicine_text(text: str) -> bool:
    """A clinical, veterinary, or patient-facing case.

    Bowel obstruction, stroke, antibiotics, epidural stimulation, and a fecal
    microbiota study stay medicine. A yeast culture or a mosquito transcriptome
    does not.
    """
    return _CLINICAL_MEDICINE.search(text or "") is not None


def medicine_may_leave(text: str) -> bool:
    """True only for clearly non-clinical basic science.

    Clinical wording wins over a basic-science word in the same text.
    """
    if clinical_medicine_text(text):
        return False
    return _BASIC_SCIENCE.search(text or "") is not None


def hold_medicine(current: str | None, proposed: str | None, text: str) -> str | None:
    """Keep medicine when the text is clinical.

    A clinical title never leaves. A biology OpenAlex topic with no clinical
    signal may move, without a basic-science keyword. A non-clinical move to
    chemistry or psychology, such as a polymer or a hearing topic, still happens.
    """
    if current != "medicine" or not proposed or proposed == "medicine":
        return proposed
    if clinical_medicine_text(text):
        return "medicine"
    return proposed


_CLINICAL_MEDICINE = re.compile(
    r"\bclinical\b|\bpatients?\b|\bcancer\b|\bcarcinoma|\btumou?rs?\b|"
    r"\blymphadenitis\b|\bcreatinine\b|\bveterinary\b|\bdogs?\b|\bcats?\b|"
    r"\bserum\b|\bdiagnos|\bdiseases?\b|\bsurgery\b|\bhospital\b|"
    r"\bbreast cancer\b|\bdental\b|\bdentistry\b|\bregistry trial\b|"
    r"\btherap|\btreatments?\b|\bsyndrome\b|\bobstruction\b|\bstroke\b|"
    r"\binfections?\b|\bantibiotic|\bmicrobiota\b|\bfecal\b|\bepidural\b|"
    r"\bmaternal\b|\bfetal\b|\bdepression\b|\bhemolysis\b|\bred blood\b|"
    r"\bliver cancer\b|\bheart failure\b|\bhyperbaric\b|"
    r"\bgonococc|\bexotropia\b|\bthromboembol|\bcerebrospinal\b|\bcsf\b|"
    r"\bantimicrobial surveillance\b|\bsurveillance programme\b",
    re.I,
)
_BASIC_SCIENCE = re.compile(
    r"\btranscriptom|\bbionomics\b|\bphylogen|\bdrosophila\b|\bmosquito|\byeast\b|"
    r"\barabidopsis\b|\bin vitro\b|\bcell culture\b|\bmolecular cloning\b|"
    r"\bleishmania\b",
    re.I,
)


def reclassify_field(current: str, *, title: str = "", journal: str = "", subject: str = "") -> str:
    """Field for a stored paper from the text we still have.

    A second call returns the same field. Title and subject are the text.
    The journal is ignored: venue names such as Sensors and Education are not
    the paper's field. Text that does not name a discipline leaves the stored
    field, except a physics or math label that came from the words "physical"
    or "mathematical" and nothing stronger.
    """
    del journal
    blob = " ".join(part for part in (subject, title) if part)
    # A dental registry trial filed as math is medicine, not "other".
    if current in {"math", "other", "physics"} and clinical_medicine_text(blob):
        return "medicine"
    mapped = field_from_text(blob)
    result = mapped
    # Subject stores the OpenAlex topic label. The subfield map applies to
    # that label only, not to words in the title.
    if result is None and subject:
        rescued = _from_subfield(subject) or _from_domain(subject)
        if current in {"math", "physics"} and rescued and rescued not in {"math", "physics"}:
            result = rescued
        elif current in {"social_science", "other"} and rescued in {
            "computer_science",
            "engineering",
            "psychology",
        }:
            result = rescued
    if result is None:
        text = blob.casefold()
        if current == "physics" and re.search(r"physical", text) and not re.search(
            r"\bphysics\b|\bphysical review\b", text
        ):
            result = "other"
        elif current == "math" and re.search(r"\bmath\b|mathematical|statistics", text):
            result = "other"
        else:
            result = current if current in FIELDS or current == ANY else current
    held = hold_medicine(current, result, blob)
    return held or result
